#!/usr/bin/env python3
"""Inspect the shadow Flow editor without submitting or spending credits."""

import argparse
import asyncio
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit


def classify_editor(
    url: str, trigger_present: bool, trigger_visible: bool,
    chip_present: bool, chip_pressed: bool | None, panel_open: bool,
) -> str:
    parsed = urlsplit(url)
    if parsed.hostname != "flow.google.com" or parsed.path in {"/about", "/unavailable"}:
        return "reauth_required"
    if not parsed.path.startswith("/project/"):
        return "unknown_editor"
    if trigger_visible:
        return "ready"
    if chip_present and chip_pressed:
        return "agent_toggle_on"
    if trigger_present and not chip_present:
        return "agent_panel_only" if panel_open else "unsupported_agent_view"
    return "unknown_editor"


async def inspect_nano3_wire(page, composer, request) -> dict:
    from gflow_cli.api.transports.migrated_composer import (
        IMAGE_SUBMIT_RPC, _image_submit_evidence, _image_submit_payload, _post_data, _rpcid,
    )

    captured = asyncio.get_running_loop().create_future()

    async def capture(route):
        raw = route.request
        # Flow needs reCAPTCHA before it builds the submit payload.
        url = urlsplit(raw.url)
        if (url.scheme == 'https' and url.hostname in {'www.google.com', 'www.recaptcha.net', 'www.gstatic.com'}
                and url.path.startswith('/recaptcha/')):
            await route.continue_()
            return
        await route.abort()
        if captured.done() or _rpcid(raw.url) != IMAGE_SUBMIT_RPC:
            return
        body = _post_data(raw)
        payload = _image_submit_payload(body)
        evidence = _image_submit_evidence(
            body, (), request.model, composer._shadow_image_model_label, payload)
        aspect = payload[1][0][4] if payload else None
        count = payload[2] if payload else None
        captured.set_result({
            'model_key': evidence['actual_model'],
            'aspect': aspect if type(aspect) is int else None,
            'count': count if type(count) is int else None,
            'resolution_int': evidence['resolution_actual'],
            'thinking_int': evidence['thinking_actual'],
            'guard_passed': evidence['reason'] is None,
        })

    await page.context.route("**/*", capture)
    try:
        await composer.send_prompt(page, request.prompt)
        submit = await composer._pre_submit_gate(page)
        await composer._click(page, submit, named="unsent Nano Banana 3 wire preflight", timeout=5000)
        return await asyncio.wait_for(captured, timeout=15)
    finally:
        # Keep the route armed until the page has closed, including on timeout.
        await page.close()
        await page.context.unroute("**/*", capture)


async def inspect_editor(project_id: str, profile: str,
                         nano3_wire: dict | None = None) -> tuple[str, str | None, str | None]:
    from state_zero_models import FLOW_IMAGE_ENUM, FLOW_VIDEO_ENUM
    from gflow_cli.api.image import Aspect as ImageAspect, GenerateImageRequest, Model as ImageModel
    from gflow_cli.api.video import Aspect as VideoAspect, GenerateVideoRequest, Mode, VideoModel
    from gflow_cli.browser_manager import channel_for_profile
    from gflow_cli.config import get_settings
    from gflow_cli.profile_lease import ProfileLease
    from gflow_cli.api.transports.migrated_composer import MigratedComposer
    from playwright.async_api import async_playwright

    profile_dir = get_settings().profile_subdir(profile)
    if not profile_dir.is_dir() or channel_for_profile(profile_dir) != "chrome":
        return "chrome_profile_missing", None, None
    async with ProfileLease(profile_dir), async_playwright() as playwright:
        context = await playwright.chromium.launch_persistent_context(
            str(profile_dir), channel="chrome", headless=False,
            viewport={"width": 1280, "height": 720}, locale="en-US",
            **({"service_workers": "block"} if nano3_wire is not None else {}),
            ignore_default_args=["--enable-automation", "--no-sandbox"],
            args=["--password-store=basic", "--disable-blink-features=AutomationControlled",
                  "--disable-dev-shm-usage"],
        )
        try:
            async def ready_page() -> tuple[object | None, str | None]:
                page = await context.new_page()
                await page.goto(f"https://flow.google.com/project/{project_id}",
                                wait_until="domcontentloaded", timeout=45000)
                recovery_attempted = False
                for _ in range(40):
                    trigger = page.locator(".settings-trigger-button").first
                    chip = page.locator("button.agent-mode-chip").first
                    trigger_present = bool(await trigger.count())
                    trigger_visible = trigger_present and await trigger.is_visible()
                    chip_present = bool(await chip.count())
                    chip_pressed = await chip.get_attribute("aria-pressed") == "true" if chip_present else None
                    panel_open = bool(await page.locator("flow-agent-panel").count())
                    status = classify_editor(page.url, trigger_present, trigger_visible,
                                             chip_present, chip_pressed, panel_open)
                    if status in {"agent_panel_only", "agent_toggle_on"} and not recovery_attempted:
                        recovery_attempted = True
                        await MigratedComposer._exit_agent_mode(page)
                        try:
                            await trigger.wait_for(state="visible", timeout=5000)
                        except Exception:
                            pass  # Reclassify the actual state; never submit from this gate.
                        continue
                    if status == "ready":
                        return page, None
                    if status != "unknown_editor":
                        await page.close()
                        return None, status
                    await page.wait_for_timeout(500)
                await page.close()
                return None, "unknown_editor"

            # Flow retains composer mode between operations in one editor. Probe each
            # mode from a fresh project page, as the image and video CLI steps do.
            async def image_settings(page):
                composer = MigratedComposer()
                request = GenerateImageRequest(prompt="preflight only", aspect=ImageAspect.PORTRAIT_THREE_FOUR,
                                               model=getattr(ImageModel, FLOW_IMAGE_ENUM), count=1)
                await composer.apply_image_settings(page, request)
                if nano3_wire is not None:
                    nano3_wire.update(await inspect_nano3_wire(page, composer, request))
                    if nano3_wire != {'model_key': 'BELUGA_THINKING_MED', 'aspect': 4, 'count': 1,
                                      'resolution_int': 2, 'thinking_int': 2, 'guard_passed': True}:
                        raise ValueError("Nano Banana 3 wire settings differ")

            checks = (
                ("image_settings", image_settings),
                ("video_settings", lambda page: MigratedComposer().apply_video_settings(
                    page, GenerateVideoRequest(prompt="preflight only", mode=Mode.I2V,
                                               aspect=VideoAspect.PORTRAIT,
                                               model=getattr(VideoModel, FLOW_VIDEO_ENUM), count=1, duration=8, resolution="720p",
                                               start_image=Path("/preflight/no-upload.png")))),
            )
            for check_name, check in checks:
                page, status = await ready_page()
                if status is not None:
                    return status, check_name, None
                try:
                    await check(page)
                except Exception as exc:
                    return "controls_unavailable", check_name, type(exc).__name__
                finally:
                    if not page.is_closed():
                        await page.close()
            return "ready", None, None
        finally:
            await context.close()


def main(argv=None) -> int:
    os.umask(0o077)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/scripts"))
    from utils import get_state_root
    from state_zero_models import FLOW_IMAGE_ALIAS

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-nano3-wire", action="store_true",
                        help="Capture and abort an image submit to verify actual Nano Banana 3 settings.")
    args = parser.parse_args(argv)
    if args.check_nano3_wire and FLOW_IMAGE_ALIAS != 'nano3':
        parser.error("--check-nano3-wire requires FLOW_IMAGE_MODEL=nano3")
    nano3_wire = {} if args.check_nano3_wire else None
    project_id = os.getenv("FLOW_PREFLIGHT_PROJECT_ID", "").strip()
    profile = os.getenv("GFLOW_PROFILE", "shadow").strip()
    report_path = get_state_root() / "flow_shadow" / "preflight.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    if not project_id:
        status, failed_check, error_type = "project_id_missing", None, None
    elif not re.fullmatch(r"[A-Za-z0-9_-]+", project_id) or not re.fullmatch(r"[A-Za-z0-9_-]+", profile):
        status, failed_check, error_type = "invalid_configuration", None, None
    else:
        try:
            status, failed_check, error_type = asyncio.run(inspect_editor(project_id, profile, nano3_wire))
        except Exception as exc:
            status = "browser_error"
            failed_check = None
            error_type = type(exc).__name__
    report = {"checked_at": datetime.now(timezone.utc).isoformat(), "status": status}
    if nano3_wire is not None:
        report["nano3_wire"] = nano3_wire
    if failed_check:
        report["failed_check"] = failed_check
    if error_type:
        report["error_type"] = error_type
    report_path.write_text(json.dumps(report, sort_keys=True), encoding="utf-8")
    report_path.chmod(0o600)
    print(f"Flow shadow preflight: {status}")
    return 0 if status == "ready" else 3


if __name__ == "__main__":
    sys.exit(main())
