"""Run in the shadow image to check the pinned CLI panel recovery patch."""
import tests  # Explicit notification isolation before production imports.
import unittest
import sys
import os
import tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/scripts'))
from unittest.mock import AsyncMock, MagicMock, patch

try:
    from gflow_cli.api.transports.migrated_composer import MigratedComposer
except ImportError:
    MigratedComposer = None


@unittest.skipIf(MigratedComposer is None, "Requires the shadow image's pinned gflow")
class PanelRecoveryTest(unittest.IsolatedAsyncioTestCase):
    def test_browser_runtime_matches_its_validated_constraints(self):
        from importlib.metadata import version
        root = Path(__file__).resolve().parents[1]
        constraints = root / "ops/flow-runtime-constraints.txt"
        dockerfile = (root / "Dockerfile.flow-shadow").read_text(encoding="utf-8")
        self.assertEqual(dockerfile.count("pip install --no-cache-dir -c ops/flow-runtime-constraints.txt"), 2)
        for line in constraints.read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#"):
                name, expected = line.split("==")
                with self.subTest(package=name):
                    self.assertEqual(version(name), expected)

    def test_daily_model_aliases_are_accepted_by_the_real_cli_parser(self):
        from click import BadParameter
        from click.testing import CliRunner
        from flow_media_client import FlowMediaClient
        from gflow_cli.cli import main
        from state_zero_models import FLOW_VIDEO_ALIAS

        client = FlowMediaClient(profile='fixture')
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                'FLOW_PREFLIGHT_PROJECT_ID': '11111111-1111-4111-8111-111111111111'}):
            directory = Path(tmp)
            art = directory / 'frame.png'
            art.touch()
            commands = []
            for alias in ('nano2', 'nano3'):
                with patch('flow_media_client.FLOW_IMAGE_ALIAS', alias):
                    commands.append((alias, client.image_command({}, art)))
            commands.append((FLOW_VIDEO_ALIAS, client.video_command('fixture', art, directory / 'clip.mp4')))
            for alias, argv in commands:
                with self.subTest(alias=alias):
                    group = main.commands[argv[1]]
                    command = group.commands[argv[2]]
                    with patch.object(command, 'callback') as callback:
                        result = CliRunner().invoke(main, argv[1:], standalone_mode=False)
                        self.assertIsNone(result.exception)
                        self.assertEqual(result.exit_code, 0, result.output)
                        callback.assert_called_once()
                        self.assertEqual(callback.call_args.kwargs['model'], alias)

                        callback.reset_mock()
                        argv[argv.index('--model') + 1] = 'unsupported-model'
                        rejected = CliRunner().invoke(main, argv[1:], standalone_mode=False)
                        self.assertIsInstance(rejected.exception, BadParameter)
                        callback.assert_not_called()

    async def test_image_identity_is_saved_before_download_failure(self):
        import json
        from types import SimpleNamespace
        from gflow_cli.cli_image import _generate_verify_download
        client = MagicMock()
        client.generate_image = AsyncMock(return_value=SimpleNamespace(
            media_name='exact-media', model_name_type=None,
            aspect_ratio='IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR'))
        client.download_image = AsyncMock(side_effect=OSError('Original download failed'))
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'flow_image_attempt_1.submit'
            marker.write_text('{"state":"forwarded"}')
            with patch.dict(os.environ, {'GFLOW_SHADOW_SUBMIT_MARKER': str(marker),
                                         'GFLOW_SHADOW_REQUEST_HASH': 'original-request'}):
                with self.assertRaisesRegex(OSError, 'Original download failed'):
                    await _generate_verify_download(client, recorder=MagicMock(), profile_name='profile',
                        project_id='project', req=SimpleNamespace(model=SimpleNamespace(value='NARWHAL')),
                        count=1, out=None, output_root=Path(directory), output_file=Path(directory) / 'art.png')
            receipt = marker.with_suffix('.result.json')
            saved = json.loads(receipt.read_text())
            self.assertEqual(saved['images'][0]['media_name'], 'exact-media')
            self.assertEqual(saved['request_hash'], 'original-request')
            self.assertEqual(saved['profile'], 'profile')
            self.assertEqual(saved['project_id'], 'project')
            self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
            self.assertNotIn('prompt', receipt.read_text())
            client.generate_image.assert_awaited_once()
            self.assertEqual(marker.read_text(), '{"state":"forwarded"}')

    async def test_original_recovery_requires_exact_attempt_context_before_browser(self):
        from ops.flow_media_recover import download_existing
        from flow_readback import ReadbackIdentityError
        project='11111111-1111-4111-8111-111111111111'
        media='22222222-2222-4222-8222-222222222222'
        with patch('gflow_cli.api.client.FlowApiClient') as browser:
            for identity in (media,'33333333-3333-4333-8333-333333333333'):
                with self.assertRaises(ReadbackIdentityError):
                    await download_existing(project,identity,Path('/tmp/original.png'))
            browser.assert_not_called()

    async def test_submit_boundary_creates_one_private_marker(self):
        from gflow_cli.api.transports.migrated_composer import _mark_shadow_submit_attempt
        with tempfile.TemporaryDirectory() as tmpdir:
            marker = Path(tmpdir) / "submit"
            with patch.dict(os.environ, {"GFLOW_SHADOW_SUBMIT_MARKER": str(marker)}):
                _mark_shadow_submit_attempt()
                from gflow_cli.errors import WireFormatError
                with self.assertRaisesRegex(WireFormatError, 'reconcile before retry'):
                    _mark_shadow_submit_attempt()
            self.assertEqual(marker.read_text(), "submit_attempted\n")
            self.assertEqual(marker.stat().st_mode & 0o777, 0o600)

    async def test_forwarded_transport_failure_does_not_retry_or_mask_original(self):
        from gflow_cli.api.client import FlowApiClient
        from gflow_cli.errors import NetworkError, WireFormatError
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {
                'GFLOW_SHADOW_SUBMIT_MARKER': str(Path(tmpdir) / 'submit')}):
            marker = Path(tmpdir) / 'submit'
            original = NetworkError(status=503, detail='Service unavailable')
            async def submit(**kwargs):
                marker.write_text('{"state":"forwarded"}')
                raise original
            client = object.__new__(FlowApiClient)
            client.transport = MagicMock()
            client.transport.uses_page_owned_image_recaptcha.return_value = True
            client.transport.generate_images = AsyncMock(side_effect=submit)
            with self.assertRaisesRegex(WireFormatError, 'NetworkError.*Service unavailable') as error:
                await client._drive_images_generation(project_id='project', req=MagicMock(), recaptcha_action='image')
            client.transport.generate_images.assert_awaited_once()
            self.assertIs(error.exception.__cause__, original)
            self.assertEqual(marker.read_text(), '{"state":"forwarded"}')

    async def test_pre_submit_retry_still_uses_existing_bounded_retry_loop(self):
        from gflow_cli.api.client import FlowApiClient
        from gflow_cli.api._retry import _make_retrying
        from gflow_cli.errors import NetworkError
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {
                'GFLOW_SHADOW_SUBMIT_MARKER': str(Path(tmpdir) / 'absent')}), patch(
                'gflow_cli.api.client.post_with_retry', side_effect=lambda: _make_retrying(wait_seconds=lambda _: 0).__aiter__()):
            client = object.__new__(FlowApiClient)
            client.transport = MagicMock()
            client.transport.uses_page_owned_image_recaptcha.return_value = True
            client.transport.generate_images = AsyncMock(side_effect=[NetworkError(status=503), [MagicMock()]])
            result = await client._drive_images_generation(project_id='project', req=MagicMock(), recaptcha_action='image')
            self.assertEqual(len(result), 1)
            self.assertEqual(client.transport.generate_images.await_count, 2)

    async def test_blocked_marker_allows_pre_submit_error_but_unknown_marker_does_not(self):
        from gflow_cli.api.transports.migrated_composer import _raise_after_shadow_submission
        from gflow_cli.errors import WireFormatError
        with tempfile.TemporaryDirectory() as tmpdir, patch.dict(os.environ, {
                'GFLOW_SHADOW_SUBMIT_MARKER': str(Path(tmpdir) / 'submit')}):
            marker = Path(tmpdir) / 'submit'
            marker.write_text('{"state":"blocked_before_submission"}')
            with self.assertRaisesRegex(WireFormatError, 'blocked_before_submission'):
                _raise_after_shadow_submission(OSError('not sent'))
            marker.write_text('unreadable')
            with self.assertRaisesRegex(WireFormatError, 'OSError'):
                _raise_after_shadow_submission(OSError('private prompt must not leak'))

    async def test_download_failure_recovers_same_clip_without_generation(self):
        from pathlib import Path
        from types import SimpleNamespace
        record = SimpleNamespace(video_url="https://flow-content.google/video/workflow",
            poster_url=None, project_id="project", media_id="media")
        composer = object.__new__(MigratedComposer)
        with patch.object(MigratedComposer, "_fetch_mp4", side_effect=OSError), patch(
            "gflow_cli.api.transports.migrated_recover.recover_clip",
            new_callable=AsyncMock, return_value=SimpleNamespace(path=Path("/tmp/original.mp4"))) as recover:
            result = await composer.download(MagicMock(), record, Path("/tmp"))
        self.assertEqual(result, Path("/tmp/original.mp4"))
        self.assertEqual(recover.call_args.kwargs["media_id"], "media")
        self.assertEqual(recover.call_args.kwargs["project_id"], "project")

    async def test_original_download_allows_only_exact_flow_editor(self):
        from gflow_cli.api.transports.migrated_recover import _download_original_verified
        from gflow_cli.errors import WireFormatError
        for address in ('https://evil.example/project/p/edit/media',
                        'https://flow.google.com.evil.example/project/p/edit/media',
                        'http://flow.google.com/project/p/edit/media',
                        'https://flow.google.com/project/p/edit/other'):
            page=MagicMock(url=address)
            with self.assertRaises(WireFormatError):
                await _download_original_verified(page,expected=16,media_id='media')
            page.get_by_role.assert_not_called()

    async def test_original_download_refuses_missing_record_size(self):
        from gflow_cli.api.transports.migrated_recover import _download_original_verified
        from gflow_cli.exceptions import WireFormatError
        page = MagicMock()
        with self.assertRaises(WireFormatError):
            await _download_original_verified(page, expected=None, media_id="media")
        page.get_by_role.assert_not_called()

    async def test_original_download_rejects_wrong_size(self):
        from gflow_cli.api.transports.migrated_recover import _verify
        from gflow_cli.exceptions import WireFormatError
        with self.assertRaises(WireFormatError):
            _verify(b"0000ftyp00000000", expected=17, media_id="media")

    async def test_recovery_uses_original_menu_without_request_context(self):
        from types import SimpleNamespace
        from gflow_cli.api.transports.migrated_recover import recover_clip
        with tempfile.TemporaryDirectory() as tmpdir, patch(
            "gflow_cli.api.transports.migrated_recover._await_signed_record",
            new_callable=AsyncMock, return_value={"url": "https://flow-content.google/video/workflow", "size": 16, "workflow_id": "workflow"}), patch(
            "gflow_cli.api.transports.migrated_recover._fetch_verified",
            new_callable=AsyncMock) as request, patch(
            "gflow_cli.api.transports.migrated_recover._download_original_verified",
            new_callable=AsyncMock, return_value=b"0000ftyp00000000") as download:
            result = await recover_clip(MagicMock(), project_id="project", media_id="media", out_dir=Path(tmpdir))
            self.assertEqual(result.path.read_bytes(), b"0000ftyp00000000")
            self.assertEqual(download.call_args.kwargs, {"expected": 16, "media_id": "media"})
            request.assert_not_awaited()

    async def test_recovery_uses_original_video_for_the_matching_workflow(self):
        from gflow_cli.api.transports.migrated_recover import _await_signed_record
        callbacks = {}
        page = MagicMock()
        page.on.side_effect = lambda event, callback: callbacks.update({event: callback})
        page.wait_for_timeout = AsyncMock()

        async def navigate(*args, **kwargs):
            callbacks["request"](MagicMock(url="https://flow-content.google/video/other"))
            callbacks["request"](MagicMock(url="https://flow-content.google/video/workflow?signature=test"))
            response = MagicMock(url="https://flow.google.com/batchexecute")
            response.text = AsyncMock(return_value="status payload")
            await callbacks["response"](response)

        page.goto = AsyncMock(side_effect=navigate)
        def collect(text, *, media_id, into):
            into.update(url="https://lh3.googleusercontent.com/preview", workflow_id="workflow", size=123)
        with patch("gflow_cli.api.transports.migrated_recover._collect", side_effect=collect):
            found = await _await_signed_record(page, media_id="media", project_id="project", wait_s=1)
        self.assertEqual(found["url"], "https://flow-content.google/video/workflow?signature=test")
        self.assertEqual(found["size"], 123)
        self.assertEqual(page.remove_listener.call_count, 2)

    async def test_close_panel_before_probing_hidden_chip(self):
        closed = False

        async def close_panel(**kwargs):
            nonlocal closed
            closed = True

        async def pressed(page):
            return closed  # The chip is absent until the expanded panel closes.

        panel = MagicMock()
        panel.count = AsyncMock(return_value=1)
        panel.is_visible = AsyncMock(return_value=True)
        panel.click = AsyncMock(side_effect=close_panel)
        chip = MagicMock()
        chip.click = AsyncMock()
        page = MagicMock()
        panel_list = MagicMock()
        panel_list.filter.return_value.first = panel
        chip_list = MagicMock()
        chip_list.first = chip
        page.locator.side_effect = lambda css: panel_list if css == "flow-agent-panel button" else chip_list
        with patch.object(MigratedComposer, "_agent_chip_pressed", side_effect=pressed):
            state, error = await MigratedComposer._exit_agent_mode(page)
        self.assertEqual(state, "clicked")
        self.assertIsNone(error)
        panel.click.assert_awaited_once()
        chip.click.assert_awaited_once()

@unittest.skipIf(MigratedComposer is None, "Requires the shadow image's pinned gflow")
class VideoRecordTest(unittest.TestCase):
    def record(self, model="macaron_cookie_i2v_8s_portrait", marker=None):
        ids = ["11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222", "33333333-3333-4333-8333-333333333333"]
        details = [None] * 14
        details[6] = [None, [[model, 2, [1], None, 1, 1]]]
        details[8] = [3]
        details[13] = 1718989
        media = [None] * 13
        media[8] = "https://flow-content.google/video/workflow"
        media[12] = model
        return ids + [marker, None, details, None, [media, [None, None, [8]]]]

    def test_null_marker_video_reply_is_decoded(self):
        from gflow_cli.api.transports.batchexecute import generation_record
        result = generation_record("as29s", self.record())
        self.assertEqual(result.status, 3)
        self.assertEqual(result.size_bytes, 1718989)
        self.assertEqual(result.video_url, "https://flow-content.google/video/workflow")

    def test_null_marker_without_video_model_is_rejected(self):
        from gflow_cli.api.transports.batchexecute import generation_record
        from gflow_cli.exceptions import WireFormatError
        with self.assertRaises(WireFormatError):
            generation_record("as29s", self.record(model="image-model"))

    def test_original_cae_reply_still_decodes(self):
        from gflow_cli.api.transports.batchexecute import generation_record
        self.assertEqual(generation_record("as29s", self.record(marker="CAE")).status, 3)

@unittest.skipIf(MigratedComposer is None, 'Requires pinned gflow')
class ImageSubmissionGuardTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def body(model, prompt='cloud'):
        import json
        row = [None, None, None, 123, 4, model, None, None, [[[prompt]]]]
        return 'f.req=' + json.dumps([[['ogiZ0b', json.dumps([None, [row], 1]), None, 'generic']]])

    @staticmethod
    def nano3_body(model='BELUGA_THINKING_MED', aspect=4, count=1, thinking=2, resolution=2):
        import json

        row = [None, None, None, 123, aspect, model, None, None, [[['cloud']]],
               '12345678-1234-4234-8234-123456789012', '12345678-1234-4234-8234-123456789013',
               thinking, None, None, resolution]
        return 'f.req=' + json.dumps([[['ogiZ0b', json.dumps([None, [row], count]), None, 'generic']]])

    async def test_nano3_guard_hard_blocks_identity_and_records_soft_drift(self):
        import json
        from gflow_cli.api.image import Model
        from gflow_cli.api.transports.migrated_composer import _guard_image_submit

        for fields, label, refs, forwards in (
            ({}, 'Nano Banana 3', (), True),
            ({'resolution': 1, 'thinking': 3}, 'Nano Banana 3', (), True),
            ({'model': 'BELUGA'}, 'Nano Banana 3', (), False),
            ({'aspect': 1}, 'Nano Banana 3', (), False),
            ({'count': 2}, 'Nano Banana 3', (), False),
            ({}, 'Nano Banana 3 Lite', (), False),
            ({}, 'Nano Banana 3', ('missing-reference',), False),
        ):
            with self.subTest(fields=fields, label=label, refs=refs), tempfile.TemporaryDirectory() as tmp:
                marker = Path(tmp) / 'submit'
                marker.write_text('submit_attempted\n')
                route = MagicMock(abort=AsyncMock(), continue_=AsyncMock())
                with patch.dict(os.environ, {'GFLOW_SHADOW_SUBMIT_MARKER': str(marker)}):
                    await _guard_image_submit(route, MagicMock(post_data=self.nano3_body(**fields)),
                                              refs, Model.BELUGA_THINKING_MED, label)
                evidence = json.loads(marker.read_text())
                self.assertEqual(evidence['state'], 'forwarded' if forwards else 'blocked_before_submission')
                self.assertEqual(evidence['thinking_actual'], fields.get('thinking', 2))
                self.assertEqual(evidence['resolution_actual'], fields.get('resolution', 2))
                self.assertEqual(route.continue_.await_count, int(forwards))
                self.assertEqual(route.abort.await_count, int(not forwards))

    async def test_nano3_preflight_aborts_before_reading_wire(self):
        from gflow_cli.api.image import Model
        from ops.flow_shadow_preflight import inspect_nano3_wire

        for fields in ({}, {'thinking': 3, 'resolution': 1}):
            with self.subTest(fields=fields):
                page = MagicMock(close=AsyncMock())
                page.context.route = AsyncMock()
                page.context.unroute = AsyncMock()
                route = MagicMock(abort=AsyncMock(), continue_=AsyncMock())
                recaptcha = MagicMock(abort=AsyncMock(), continue_=AsyncMock())
                recaptcha.request.url = 'https://www.google.com/recaptcha/enterprise/reload'
                unknown = MagicMock(abort=AsyncMock(), continue_=AsyncMock())
                unknown.request.url = 'https://flow.google.com/batchexecute?rpcids=unknown'
                route.request.url = 'https://flow.google.com/batchexecute?rpcids=ogiZ0b'
                route.request.post_data = self.nano3_body(**fields)
                composer = MagicMock(send_prompt=AsyncMock(), _pre_submit_gate=AsyncMock(),
                                     _click=AsyncMock(), _shadow_image_model_label='Nano Banana 3')

                async def click(*args, **kwargs):
                    capture = page.context.route.await_args.args[1]
                    await capture(recaptcha)
                    await capture(unknown)
                    await capture(route)

                composer._click.side_effect = click
                wire = await inspect_nano3_wire(page, composer,
                    MagicMock(model=Model.BELUGA_THINKING_MED, prompt='fixture'))
                self.assertEqual(wire, {'model_key': 'BELUGA_THINKING_MED', 'aspect': 4, 'count': 1,
                                       'resolution_int': fields.get('resolution', 2),
                                       'thinking_int': fields.get('thinking', 2), 'guard_passed': True})
                route.abort.assert_awaited_once()
                route.continue_.assert_not_awaited()
                recaptcha.continue_.assert_awaited_once()
                recaptcha.abort.assert_not_awaited()
                unknown.abort.assert_awaited_once()
                unknown.continue_.assert_not_awaited()
                page.close.assert_awaited_once()
                page.context.unroute.assert_awaited_once()

    def test_model_is_validated_at_request_field_not_in_prompt(self):
        from gflow_cli.api.image import Model
        from gflow_cli.api.transports.migrated_composer import _image_body_problem
        for model in ('BELUGA',):
            self.assertIsNone(_image_body_problem(self.body(model), (), Model.NARWHAL))
        for body in (self.body('GEM_PIX_2', 'NARWHAL BELUGA'), '', 'NARWHAL', self.body('UNKNOWN'), self.body('NARWHAL')):
            self.assertIsNotNone(_image_body_problem(body, (), Model.NARWHAL))

    async def test_unmanaged_guard_does_not_require_app_telemetry(self):
        from gflow_cli.api.image import Model
        from gflow_cli.api.transports.migrated_composer import _guard_image_submit
        route=MagicMock(abort=AsyncMock(),continue_=AsyncMock())
        with patch.dict(os.environ,{},clear=True),patch.dict(sys.modules,{'flow_readback':None}):
            self.assertIsNone(await _guard_image_submit(route,MagicMock(post_data=self.body('BELUGA')),
                                                       (),Model.NARWHAL,"Nano Banana 2.1"))
        route.continue_.assert_awaited_once()

    async def test_guard_aborts_mismatch_before_forwarding(self):
        from gflow_cli.api.image import Model
        from gflow_cli.api.transports.migrated_composer import _guard_image_submit
        route = MagicMock(abort=AsyncMock(), continue_=AsyncMock())
        raw = MagicMock(post_data=self.body('GEM_PIX_2'))
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / 'submit'
            marker.write_text('submit_attempted\n')
            with patch.dict(os.environ, {'GFLOW_SHADOW_SUBMIT_MARKER':str(marker)}):
                self.assertIsNotNone(await _guard_image_submit(route, raw, (), Model.NARWHAL, "Nano Banana 2.1"))
            import json
            self.assertEqual(json.loads(marker.read_text())['state'], 'blocked_before_submission')
        route.abort.assert_awaited_once()
        route.continue_.assert_not_awaited()

    async def test_guard_records_forwarded_before_continuing(self):
        from gflow_cli.api.image import Model
        from gflow_cli.api.transports.migrated_composer import _guard_image_submit
        route = MagicMock(abort=AsyncMock(), continue_=AsyncMock())
        raw = MagicMock(post_data=self.body('BELUGA'))
        with tempfile.TemporaryDirectory() as tmp:
            marker=Path(tmp)/'submit';marker.write_text('submit_attempted\n')
            with patch.dict(os.environ, {'GFLOW_SHADOW_SUBMIT_MARKER':str(marker)}):
                self.assertIsNone(await _guard_image_submit(route,raw,(),Model.NARWHAL,"Nano Banana 2.1"))
            import json
            self.assertEqual(json.loads(marker.read_text())['state'],'forwarded')
        route.continue_.assert_awaited_once()
        route.abort.assert_not_awaited()

    async def test_managed_guard_aborts_without_pre_click_marker(self):
        from gflow_cli.api.image import Model
        from gflow_cli.api.transports.migrated_composer import _guard_image_submit
        route = MagicMock(abort=AsyncMock(), continue_=AsyncMock())
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                'GFLOW_SHADOW_SUBMIT_MARKER': str(Path(tmp)/'absent.submit')}):
            self.assertIsNotNone(await _guard_image_submit(route,
                MagicMock(post_data=self.body('BELUGA')), (), Model.NARWHAL, 'Nano Banana 2.1'))
        route.abort.assert_awaited_once(); route.continue_.assert_not_awaited()

    async def test_required_context_write_failure_prevents_forwarding(self):
        from gflow_cli.api.image import Model
        from gflow_cli.api.transports.migrated_composer import _guard_image_submit
        route = MagicMock(abort=AsyncMock(), continue_=AsyncMock())
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / 'flow_image_attempt_1.submit'
            marker.write_text('submit_attempted\n')
            with patch.dict(os.environ, {'GFLOW_SHADOW_SUBMIT_MARKER': str(marker)}), \
                    patch('flow_readback.bind_request', side_effect=OSError('disk full')):
                problem = await _guard_image_submit(route, MagicMock(post_data=self.body('BELUGA')),
                    (), Model.NARWHAL, 'Nano Banana 2.1', {}, 'cloud')
            self.assertIn('could not be persisted', problem)
        route.abort.assert_awaited_once()
        route.continue_.assert_not_awaited()

    async def test_same_attempt_cannot_forward_two_generation_requests(self):
        from gflow_cli.api.image import Model
        from gflow_cli.api.transports.migrated_composer import _guard_image_submit
        route = MagicMock(abort=AsyncMock(), continue_=AsyncMock())
        raw = MagicMock(post_data=self.body('BELUGA'))
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / 'submit'
            marker.write_text('submit_attempted\n')
            with patch.dict(os.environ, {'GFLOW_SHADOW_SUBMIT_MARKER': str(marker)}):
                await _guard_image_submit(route, raw, (), Model.NARWHAL, 'Nano Banana 2.1')
                before = marker.read_bytes()
                await _guard_image_submit(route, raw, (), Model.NARWHAL, 'Nano Banana 2.1')
            self.assertEqual(marker.read_bytes(), before)
        route.continue_.assert_awaited_once()
        route.abort.assert_awaited_once()

    async def test_wrong_aspect_or_count_is_aborted_before_forwarding(self):
        import json
        from gflow_cli.api.image import Model
        from gflow_cli.api.transports.migrated_composer import _guard_image_submit
        for aspect, count in ((1, 1), (4, 2)):
            row = [None, None, None, 123, aspect, 'BELUGA', None, None, [[['cloud']]]]
            body = 'f.req=' + json.dumps([[['ogiZ0b', json.dumps([None, [row], count]), None, 'generic']]])
            route = MagicMock(abort=AsyncMock(), continue_=AsyncMock())
            self.assertIsNotNone(await _guard_image_submit(route, MagicMock(post_data=body), (), Model.NARWHAL, "Nano Banana 2.1"))
            route.abort.assert_awaited_once()
            route.continue_.assert_not_awaited()

    async def test_image_guard_covers_alternate_batched_and_body_only_submits(self):
        from gflow_cli.api.transports.migrated_composer import _image_route_kind
        body = self.nano3_body()
        base = 'https://flow.google.com/data/batchexecute'
        for query, post, expected in [
            ('ogiZ0b', body, 'legacy'),
            ('Z9cAtf', 'f.req=[[["Z9cAtf","[]"]]]', 'alternate'),
            ('status%2CZ9cAtf', '', 'ambiguous'),
            ('', body.replace('ogiZ0b','Z9cAtf'), 'alternate'),
            ('status,ogiZ0b', body, 'ambiguous'),
            ('', body, 'legacy'),
            ('future',body.replace('ogiZ0b','future'),None),
            ('ogiZ0b',body.replace('[[[','[[["noise","[]"],[',1),'ambiguous'),
            ('iFxMud', 'f.req=[[["iFxMud","[]"]]]', None),
            ('unrelated', 'f.req=[[["unrelated","[]"]]]', None),
        ]:
            with self.subTest(query=query):
                self.assertEqual(_image_route_kind(base+'?rpcids='+query,post),expected)

    async def test_single_managed_nano3_alternate_records_before_forward_and_refuses_repeat(self):
        import json
        from gflow_cli.api.image import Model
        from gflow_cli.api.transports.migrated_composer import _guard_image_submit
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp)/'flow_image_attempt_1.submit'
            marker.write_bytes(b'submit_attempted\n')
            async def continued():
                evidence = json.loads(marker.read_text())
                self.assertEqual(evidence['state'], 'forwarded_unverified')
                self.assertEqual(evidence['rpc'], 'Z9cAtf')
                self.assertIsNone(evidence['actual_model'])
            route = MagicMock(continue_=AsyncMock(side_effect=continued), abort=AsyncMock())
            context = dict(request_hash='a'*64, baseline=[])
            with patch.dict(os.environ, {'GFLOW_SHADOW_SUBMIT_MARKER':str(marker)},clear=True):
                for _ in range(2):
                    await _guard_image_submit(route, MagicMock(post_data='f.req=[[["Z9cAtf","[]"]]]'), (),
                        Model.BELUGA_THINKING_MED, 'Nano Banana 3', context, 'fixture',
                        kind='alternate', single_portrait=True)
            route.continue_.assert_awaited_once()
            route.abort.assert_awaited_once()

    async def test_prompt_bearing_background_rpc_before_and_after_submit_never_claims_marker(self):
        import json
        from gflow_cli.api.image import Aspect, GenerateImageRequest, Model
        from gflow_cli.exceptions import WireFormatError
        page = MagicMock(route=AsyncMock(), unroute=AsyncMock())
        composer = MigratedComposer()
        composer._shadow_image_model_label = 'Nano Banana 3'
        context = dict(request_hash='a'*64, baseline=[])

        async def click(*args, **kwargs):
            _, guard = page.route.await_args.args

            async def send(rpc, *, abort=False):
                route = MagicMock(abort=AsyncMock(), continue_=AsyncMock())
                body = 'f.req=' + json.dumps([[[rpc, 'cloud BELUGA ogiZ0b Z9cAtf']]])
                await guard(route, MagicMock(url='https://flow.google.com/batchexecute?rpcids='+rpc, post_data=body))
                if abort:
                    route.abort.assert_awaited_once()
                    route.continue_.assert_not_awaited()
                else:
                    route.continue_.assert_awaited_once()
                    route.abort.assert_not_awaited()

            self.assertEqual(marker.read_bytes(), b'submit_attempted\n')
            await send('WuwhI')
            self.assertEqual(marker.read_bytes(), b'submit_attempted\n')
            await send('Z9cAtf')
            forwarded = marker.read_bytes()
            self.assertEqual(json.loads(forwarded)['state'], 'forwarded_unverified')
            await send('WuwhI')
            self.assertEqual(marker.read_bytes(), forwarded)
            await send('Z9cAtf', abort=True)
            self.assertEqual(marker.read_bytes(), forwarded)

        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp)/'flow_image_attempt_1.submit'
            with patch.dict(os.environ, {'GFLOW_SHADOW_SUBMIT_MARKER':str(marker),
                                         'GFLOW_SHADOW_REQUEST_HASH':context['request_hash']}, clear=True), \
                    patch('flow_readback.prepare_image', return_value=context), \
                    patch('flow_readback.observe_rpc'), patch('flow_readback.note_video_lifecycle'), \
                    patch.object(MigratedComposer,'_pre_submit_gate',new=AsyncMock(return_value=AsyncMock())), \
                    patch.object(MigratedComposer,'_click',new=AsyncMock(side_effect=click)), \
                    self.assertRaises(WireFormatError):
                await composer.submit_images_and_observe(page, GenerateImageRequest(
                    prompt='cloud',model=Model.BELUGA_THINKING_MED,aspect=Aspect.PORTRAIT_THREE_FOUR))

    async def test_unmanaged_alternate_aborts_without_blocking_other_rpcs(self):
        import json
        from gflow_cli.api.image import Model, GenerateImageRequest
        from gflow_cli.exceptions import WireFormatError
        page = MagicMock(route=AsyncMock(), unroute=AsyncMock())
        blocked = MagicMock(abort=AsyncMock(), continue_=AsyncMock())
        background = MagicMock(abort=AsyncMock(), continue_=AsyncMock())
        async def click(*args, **kwargs):
            predicate, guard = page.route.await_args.args
            base = 'https://flow.google.com/data/batchexecute?rpcids='
            self.assertTrue(predicate(base+'Z9cAtf'))
            await guard(background, MagicMock(url=base+'status', post_data='f.req=[[["status","[]"]]]'))
            await guard(blocked, MagicMock(url=base+'Z9cAtf', post_data='f.req=[[["Z9cAtf","[]"]]]'))
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp)/'flow_image_attempt_1.submit'
            with patch.dict(os.environ, {'GFLOW_SHADOW_SUBMIT_MARKER':str(marker)},clear=True), \
                    patch.object(MigratedComposer,'_pre_submit_gate',new=AsyncMock(return_value=AsyncMock())), \
                    patch.object(MigratedComposer,'_click',new=AsyncMock(side_effect=click)), \
                    self.assertRaises(WireFormatError):
                await MigratedComposer().submit_images_and_observe(page,
                    GenerateImageRequest(prompt='cloud',model=Model.BELUGA_THINKING_MED))
            evidence = json.loads(marker.read_text())
            self.assertEqual(evidence['state'],'blocked_before_submission')
            self.assertIn('Z9cAtf',evidence['reason'])
        blocked.abort.assert_awaited_once()
        blocked.continue_.assert_not_awaited()
        background.continue_.assert_awaited_once()

    async def test_text_to_image_registers_guard_and_blocks_wrong_model(self):
        import json
        from gflow_cli.api.image import Model, GenerateImageRequest
        from gflow_cli.exceptions import WireFormatError
        handlers = {}
        page = MagicMock(route=AsyncMock(), unroute=AsyncMock())
        async def register(predicate, callback):
            handlers['guard'] = callback
        page.route.side_effect = register
        submit = MagicMock(is_enabled=AsyncMock(return_value=True))
        route = MagicMock(abort=AsyncMock(), continue_=AsyncMock())
        async def click(*args, **kwargs):
            self.assertIn('guard', handlers, 'T2I must install the network guard before clicking')
            await handlers['guard'](route, MagicMock(post_data=self.body('GEM_PIX_2')))
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
            'GFLOW_SHADOW_SUBMIT_MARKER': str(Path(tmp) / 'submit')
        }), patch.object(MigratedComposer, '_pre_submit_gate', new=AsyncMock(return_value=submit)), patch.object(
            MigratedComposer, '_click', new=AsyncMock(side_effect=click)):
            with self.assertRaises(WireFormatError):
                await MigratedComposer().submit_images_and_observe(page,
                    GenerateImageRequest(prompt='NARWHAL BELUGA', model=Model.NARWHAL))
            state = json.loads((Path(tmp) / 'submit').read_text())
            self.assertEqual(state['state'], 'blocked_before_submission')
        route.abort.assert_awaited_once()
        route.continue_.assert_not_awaited()
        page.unroute.assert_awaited_once()

@unittest.skipIf(MigratedComposer is None, 'Requires pinned gflow')
class NanoBanana21SelectionTests(unittest.TestCase):
    def test_only_version_21_matches(self):
        from gflow_cli.api.image import Model
        from gflow_cli.api.transports.migrated_composer import IMAGE_MODEL_MENU_MATCHERS
        matcher = IMAGE_MODEL_MENU_MATCHERS[Model.NARWHAL]
        labels = ['Nano Banana 2', '🍌 Nano Banana 2.1 arrow_drop_down', 'Nano Banana 2 Lite', 'Nano Banana 2.1 Lite', 'Nano Banana 2.10', 'Nano Banana 2.1 [Lower Priority]']
        self.assertEqual([label for label in labels if matcher.matches(label)], [labels[1]])

    def test_nano3_matcher_accepts_only_exact_label(self):
        from gflow_cli.api.image import Model
        from gflow_cli.api.transports.migrated_composer import IMAGE_MODEL_MENU_MATCHERS

        matcher = IMAGE_MODEL_MENU_MATCHERS[Model.BELUGA_THINKING_MED]
        labels = ['Nano Banana 3', '🍌 Nano Banana 3 arrow_drop_down', 'Nano Banana 3.1',
                  'Nano Banana 3 Lite', 'Nano Banana 3 Pro', 'Nano Banana 2', 'Nano Banana 2.1',
                  'Nano Banana 3 [Lower Priority]']
        self.assertEqual([label for label in labels if matcher.matches(label)], labels[:2])


@unittest.skipIf(MigratedComposer is None, 'Requires pinned gflow')
class NanoBanana21ReadbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_model_fails_before_submit(self):
        from gflow_cli.api.image import Model
        from gflow_cli.api.video import VideoModel
        from gflow_cli.exceptions import ConfigurationError
        for method, model, offered in (
                ('_select_image_model', Model.NARWHAL, ['Nano Banana 2', 'Nano Banana 2 Lite']),
                ('_select_model', VideoModel.OMNI_1_2_FLASH, ['Veo 3.1 - Lite'])):
            with self.subTest(method=method):
                button = MagicMock(wait_for=AsyncMock(), text_content=AsyncMock(return_value='Other'), click=AsyncMock())
                pane = MagicMock(); pane.locator.return_value.filter.return_value.first = button
                items = MagicMock(all_text_contents=AsyncMock(return_value=offered))
                items.first.wait_for = AsyncMock()
                page = MagicMock(); page.locator.return_value = items; page.keyboard.press = AsyncMock()
                with self.assertRaises(ConfigurationError) as error:
                    await getattr(MigratedComposer(), method)(page, pane, model)
                self.assertIn('expected_model_not_offered:', str(error.exception))
                items.nth.assert_not_called()

    async def test_failed_readback_is_rejected(self):
        from gflow_cli.api.image import Model
        from gflow_cli.exceptions import UiSelectorDriftError
        button = MagicMock(wait_for=AsyncMock(), text_content=AsyncMock(return_value='Nano Banana 2'), click=AsyncMock())
        pane = MagicMock(); pane.locator.return_value.filter.return_value.first = button
        items = MagicMock(all_text_contents=AsyncMock(return_value=['Nano Banana 2', 'Nano Banana 2.1']))
        items.first.wait_for = AsyncMock(); items.nth.return_value.click = AsyncMock()
        page = MagicMock(); page.locator.return_value = items
        with patch('gflow_cli.api.transports.migrated_composer.time.monotonic', side_effect=[0, 6]):
            with self.assertRaises(UiSelectorDriftError):
                await MigratedComposer()._select_image_model(page, pane, Model.NARWHAL)
        items.nth.assert_called_once_with(1)

    async def test_unconfirmed_label_cannot_forward(self):
        from gflow_cli.api.image import Model
        from gflow_cli.api.transports.migrated_composer import _guard_image_submit
        route = MagicMock(abort=AsyncMock(), continue_=AsyncMock())
        self.assertIsNotNone(await _guard_image_submit(route, MagicMock(post_data=ImageSubmissionGuardTests.body('BELUGA')), (), Model.NARWHAL))
        route.abort.assert_awaited_once(); route.continue_.assert_not_awaited()

class GenericSubmissionErrorTests(unittest.TestCase):
    def test_generic_browser_error_retains_sanitized_reason(self):
        import json
        from gflow_cli.api.transports.migrated_composer import _raise_after_shadow_submission
        from gflow_cli.errors import WireFormatError
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / 'submit'
            marker.write_text(json.dumps({'state': 'forwarded'}))
            with patch.dict(os.environ, {'GFLOW_SHADOW_SUBMIT_MARKER': str(marker)}):
                with self.assertRaises(WireFormatError) as caught:
                    _raise_after_shadow_submission(RuntimeError('Response.body: protocol error reading response'))
        self.assertIn('protocol error reading response', str(caught.exception))


@unittest.skipIf(MigratedComposer is None, 'Requires the shadow image runtime')
class ImageAspectMenuTests(unittest.IsolatedAsyncioTestCase):
    FIXTURE_PROMPT = 'fixture-not-sent'
    aspect_items = (
        '8:1 Wide banner', '4:1 Panoramic', '21:9 Cinematic', '16:9 Widescreen',
        '3:2 Photo', '4:3 TV', '5:4 Print', '1:8 Skyscraper', '1:4 Tall banner',
        '9:16 Stories', '2:3 Poster', '3:4 Portrait', '4:5 Social', '1:1 Profile',
    )

    async def asyncSetUp(self):
        import shutil

        from gflow_cli.api.image import Aspect, GenerateImageRequest, Model
        from playwright.async_api import async_playwright

        browser_path = shutil.which('google-chrome')
        self.assertIsNotNone(browser_path)
        playwright = await async_playwright().start()
        self.addAsyncCleanup(playwright.stop)
        browser = await playwright.chromium.launch(executable_path=browser_path)
        self.addAsyncCleanup(browser.close)
        self.page = await browser.new_page()
        self.composer = MigratedComposer()
        self.request = GenerateImageRequest(prompt=self.FIXTURE_PROMPT, aspect=Aspect.PORTRAIT_THREE_FOUR,
                                            model=Model.NARWHAL)

    async def fixture(self, *, aspect='9:16', dropdown=True, missing=False, opens=True, video=False, nano3=False, nano3_controls=True):
        import json

        config = json.dumps({
            'aspect': aspect, 'dropdown': dropdown, 'opens': opens, 'video': video, 'nano3_controls': nano3_controls and nano3,
            'aspects': [item for item in self.aspect_items if not (missing and item.startswith('3:4 '))],
            'models': (['Omni 1.2 Flash', 'Omni 1.1 Flash Leaving 7 Dec', 'Veo 3.1 - Lite'] if video
                       else ['🍌 Nano Banana Pro', '🍌 Nano Banana 2 Lite', '🍌 Nano Banana 2.1']
                       + (['🍌 Nano Banana 3'] if nano3 else [])),
        })
        await self.page.set_content('''<button class="settings-trigger-button">Settings</button>
        <div contenteditable="true"></div>
        <div id="settings" class="cdk-overlay-pane" hidden></div>
        <script>
        const cfg = ''' + config + ''';
        const pane = document.querySelector('#settings');
        const icon = value => '<mat-icon>' + value + '</mat-icon>';
        const trace = window.clicks = [];
        const radio = (label, selected) =>
          '<button class="mat-button-toggle-button mat-focus-indicator" role="radio" aria-checked="'
          + selected + '">' + label + '</button>';
        const group = (...items) => '<div role="radiogroup">' + items.join('') + '</div>';
        const picker = (id, label, extra = '') =>
          '<button id="' + id + '" class="mdc-button mat-mdc-button-base mat-mdc-menu-trigger '
          + extra + '" aria-haspopup="menu">' + label + ' ' + icon('arrow_drop_down') + '</button>';
        pane.innerHTML = group(radio(icon('image') + ' Image', !cfg.video),
          radio(icon('videocam') + ' Video', cfg.video))
          + (cfg.video ? group(radio(icon('crop_free') + ' Frames', true),
                                  radio(icon('chrome_extension') + ' Ingredients', false)) : '')
          + (cfg.video ? group(radio(icon('crop_16_9') + ' 16:9', false), radio(icon('crop_9_16') + ' 9:16', true))
                       : cfg.dropdown ? picker('aspect', cfg.aspect, 'aspect-ratio-menu-trigger') : '')
          + picker('model', cfg.video ? 'Veo 3.1 - Lite' : '🍌 Nano Banana Pro')
          + (cfg.nano3_controls ? group(radio('1k', true), radio('2k', false)) : '')
          + (cfg.video ? group(radio('360p', false), radio('720p', true))
                       : group(radio('Low', false), radio('Medium', false), radio('High', true)))
          + (!cfg.video && !cfg.dropdown
            ? group(radio(icon('crop_9_16') + ' 9:16', true), radio(icon('crop_portrait') + ' 3:4', false)) : '')
          + group(radio('x1', false), radio('x2', true), radio('x3', false), radio('x4', false));
        document.querySelector('.settings-trigger-button').onclick = () => { pane.hidden = false; };
        pane.querySelectorAll('[role=radio]').forEach(r => r.onclick = () => {
          trace.push(r.innerText.trim());
          r.parentElement.querySelectorAll('[role=radio]').forEach(b => b.setAttribute('aria-checked', b === r));
        });
        const menu = (trigger, role, labels) => {
          trace.push(trigger.id);
          if (trigger.id === 'model' && !cfg.opens) return;
          const overlay = document.createElement('div');
          overlay.className = 'cdk-overlay-pane';
          labels.forEach(label => {
            const item = document.createElement('button');
            item.setAttribute('role', role);
            item.textContent = label;
            item.onclick = () => {
              trace.push(label);
              trigger.innerHTML = (role === 'menuitemradio' ? label.split(' ')[0] : label)
                + ' ' + icon('arrow_drop_down');
              overlay.remove();
            };
            overlay.append(item);
          });
          document.body.append(overlay);
        };
        const aspect = document.querySelector('#aspect');
        if (aspect) aspect.onclick = () => menu(aspect, 'menuitemradio', cfg.aspects);
        const model = document.querySelector('#model');
        model.onclick = () => menu(model, 'menuitem', cfg.models);
        document.addEventListener('keydown', event => {
          if (event.key !== 'Escape') return;
          trace.push('Escape');
          const menuOverlay = document.querySelector('.cdk-overlay-pane:not(#settings)');
          if (menuOverlay) menuOverlay.remove();
          else pane.hidden = true;
        });
        </script>''')

    async def clicks(self):
        return await self.page.evaluate('window.clicks')

    async def test_measured_dropdown_selects_model_aspect_and_count(self):
        await self.fixture()
        self.assertEqual(await self.page.locator('#settings button').nth(2).get_attribute('id'), 'aspect')
        self.assertEqual(await self.page.locator('#settings button').nth(3).get_attribute('id'), 'model')
        await self.composer.apply_image_settings(self.page, self.request)
        self.assertEqual(await self.page.locator('[contenteditable=true]').text_content(), '')
        self.assertEqual((await self.clicks())[:5], ['model', '🍌 Nano Banana 2.1', 'aspect', '3:4 Portrait', 'x1'])
        self.assertIn('3:4', await self.page.locator('#aspect').text_content())
        radio = self.page.locator('[role=radio]').filter(has_text='x1')
        self.assertEqual(await radio.get_attribute('aria-checked'), 'true')

    async def test_nano3_settings_order_and_missing_resolution_is_soft(self):
        from dataclasses import replace
        from gflow_cli.api.image import Model
        request = replace(self.request, model=Model.BELUGA_THINKING_MED)
        for controls in (True, False):
            with self.subTest(controls=controls):
                if not controls:
                    await self.page.goto('data:text/html,')
                await self.fixture(nano3=True, nano3_controls=controls)
                await self.composer.apply_image_settings(self.page, request)
                self.assertEqual((await self.clicks())[:-1],
                                 ['model', '🍌 Nano Banana 3', 'aspect', '3:4 Portrait']
                                 + (['2k'] if controls else []) + ['Low', 'x1'])

    async def test_nano3_missing_model_is_hard(self):
        from dataclasses import replace
        from gflow_cli.api.image import Model
        from gflow_cli.exceptions import ConfigurationError

        request = replace(self.request, model=Model.BELUGA_THINKING_MED)
        await self.fixture()
        with self.assertRaisesRegex(ConfigurationError, 'expected_model_not_offered'):
            await self.composer.apply_image_settings(self.page, request)
        self.assertNotIn('x1', await self.clicks())

    async def test_dropdown_already_selected_does_not_click(self):
        await self.fixture(aspect='3:4')
        await self.composer.apply_image_settings(self.page, self.request)
        self.assertNotIn('aspect', await self.clicks())

    async def test_old_cohort_uses_portrait_radio(self):
        await self.fixture(dropdown=False)
        await self.composer.apply_image_settings(self.page, self.request)
        self.assertEqual((await self.clicks())[0], 'model')
        radio = self.page.locator('[role=radio]').filter(has_text='crop_portrait')
        self.assertEqual(await radio.get_attribute('aria-checked'), 'true')

    async def test_missing_portrait_refuses_and_escapes_without_selecting(self):
        from gflow_cli.exceptions import UiSelectorDriftError

        await self.fixture(missing=True)
        with self.assertRaisesRegex(UiSelectorDriftError, 'matched 0 entries; offered:'):
            await self.composer.apply_image_settings(self.page, self.request)
        self.assertEqual((await self.clicks())[2:], ['aspect', 'Escape', 'Escape'])
        self.assertIn('9:16', await self.page.locator('#aspect').text_content())

    async def test_model_menu_timeout_has_named_error(self):
        from gflow_cli.exceptions import UiSelectorDriftError

        await self.fixture(opens=False)
        with self.assertRaisesRegex(UiSelectorDriftError, 'image model menu .* did not open'):
            await self.composer.apply_image_settings(self.page, self.request)

    def test_match_only_whole_aspect_token(self):
        from gflow_cli.api.transports.migrated_composer import aspect_token_pattern

        square = aspect_token_pattern('1:1')
        self.assertIsNone(square.search('21:1'))
        self.assertIsNone(square.search('1:16'))
        portrait = aspect_token_pattern('3:4')
        self.assertEqual([item for item in self.aspect_items if portrait.search(item)], ['3:4 Portrait'])

    async def test_close_pane_recognizes_menuitemradio_overlay(self):
        await self.fixture()
        await self.page.locator('.settings-trigger-button').click()
        await self.page.locator('#aspect').click()
        self.assertEqual(await self.composer._blocking_overlays(self.page).count(), 2)
        await self.composer._close_pane(self.page, strict=True)
        self.assertEqual(await self.composer._blocking_overlays(self.page).count(), 0)
        self.assertEqual(await self.clicks(), ['aspect', 'Escape', 'Escape'])

    async def test_video_model_picker_preserves_aspect_radios(self):
        from gflow_cli.api.video import VideoModel

        await self.fixture(video=True)
        await self.page.locator('.settings-trigger-button').click()
        await self.composer._select_model(self.page, self.page.locator('#settings'), VideoModel.OMNI_1_2_FLASH)
        self.assertEqual(await self.clicks(), ['model', 'Omni 1.2 Flash'])
        self.assertEqual(await self.page.get_by_role('radio', name='crop_9_16 9:16').get_attribute('aria-checked'), 'true')
