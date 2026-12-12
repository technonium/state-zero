"""Synthetic current-host listing and lost-response recovery boundaries."""
import tests  # Explicit notification isolation before production imports.
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/scripts'))
from flow_readback import (ReadbackIdentityError, ReadbackUnavailable, bind_request, context_path, decode_listing,
                           fingerprint, prepare_image, recover_upload, select_image, snapshot)

PROJECT = '11111111-1111-4111-8111-111111111111'
MEDIA = '22222222-2222-4222-8222-222222222222'
WORKFLOW = '33333333-3333-4333-8333-333333333333'


def listing(media=MEDIA, seed=123, prompt='synthetic', model=36, aspect=4, fields=15, dimensions=(768, 1024)):
    details = [None] * fields
    details[1] = seed; details[7] = prompt; details[8] = model
    details[13] = 'https://flow-content.google/original'; details[14] = aspect
    return [None, [[WORKFLOW, None, None, ['unique.png', [], None, None, media, None, []], PROJECT]],
            [[media, PROJECT, WORKFLOW, None, None, [], [details, None, list(dimensions)]]], [], None, None, None, []]


def upload_listing():
    payload = listing()
    payload[2][0][6] = [None, [None] * 7, [768, 1024], None, None, []]
    return payload


class ReadbackTests(unittest.IsolatedAsyncioTestCase):
    def context(self):
        return dict(version=1, baseline=[], project_id=PROJECT, model='BELUGA', aspect=4, count=1,
                    seed=123, prompt_hash=fingerprint('synthetic'))

    def test_exact_new_image_and_all_identity_refusals(self):
        parsed = decode_listing(listing(), PROJECT)
        self.assertEqual(select_image(parsed, self.context()).media_id, MEDIA)
        for update in [{'baseline': [MEDIA]}, {'seed': 124}, {'prompt_hash': fingerprint('other')},
                       {'project_id': WORKFLOW}, {'baseline': None}, {'version': 2}, {'count': 2}]:
            with self.subTest(update=update), self.assertRaises(ReadbackUnavailable):
                select_image(parsed, self.context() | update)
        for model, aspect in [(35, 4), (36, 1)]:
            with self.assertRaises(ReadbackUnavailable):
                select_image(decode_listing(listing(model=model, aspect=aspect), PROJECT), self.context())

    def test_current_host_trailing_image_fields_keep_model_and_aspect_exact(self):
        # 18 Nov 2026: Flow lists new images with 19 detail fields.
        parsed = decode_listing(listing(fields=19), PROJECT)
        self.assertEqual(select_image(parsed, self.context()).media_id, MEDIA)
        for model, aspect in [(35, 4), (36, 1)]:
            with self.subTest(model=model, aspect=aspect), self.assertRaises(ReadbackUnavailable):
                select_image(decode_listing(listing(model=model, aspect=aspect, fields=19), PROJECT),
                             self.context())

    def test_nano3_measured_listing_requires_its_model_code(self):
        from flow_readback import ReadbackIdentityError, ReadbackImageSettingsMismatch

        context = self.context() | {'model': 'BELUGA_THINKING_MED'}
        with patch.multiple('flow_readback', FLOW_IMAGE_WIRE='BELUGA_THINKING_MED',
                            FLOW_IMAGE_LISTING_CODE=38):
            measured = decode_listing(listing(model=38, fields=19, dimensions=(1752, 2336)), PROJECT)
            image = select_image(measured, context)
            self.assertEqual((image.media_id, image.dimensions, context['candidate_count']),
                             (MEDIA, (1752, 2336), 1))
            for model, aspect in ((36, 4), (38, 1)):
                with self.subTest(model=model, aspect=aspect):
                    wrong = decode_listing(listing(model=model, aspect=aspect, fields=19,
                                                   dimensions=(1752, 2336)), PROJECT)
                    with self.assertRaisesRegex(ReadbackImageSettingsMismatch, 'Recovered image settings differ'):
                        select_image(wrong, context)
                    with self.assertRaisesRegex(ReadbackIdentityError, 'Known image result conflicts'):
                        select_image(wrong, context, media_id=WORKFLOW)
                    candidate = {'result': {'images': [{'media_name': MEDIA, 'workflow_id': MEDIA}]},
                                 'dimensions': [1752, 2336]}
                    with self.assertRaisesRegex(ReadbackIdentityError, 'Completed candidate changed'):
                        select_image(wrong, context, candidate=candidate)

    def test_unobserved_nb3_requires_unique_prompt_time_workflow_and_settings(self):
        data = self.context() | dict(model='BELUGA_THINKING_MED', unobserved_since=1000)
        del data['seed']
        with patch.multiple('flow_readback', FLOW_IMAGE_WIRE='BELUGA_THINKING_MED', FLOW_IMAGE_LISTING_CODE=38):
            for change in ('baseline', 'prompt', 'too early', 'too late', 'no timestamp', 'model',
                           'aspect', 'dimensions', 'ambiguous', 'workflow', 'known conflict'):
                with self.subTest(change=change):
                    payload = listing(fields=19, model=36 if change=='model' else 38,
                                      aspect=1 if change=='aspect' else 4,
                                      dimensions=(864,1152) if change=='dimensions' else (1752,2336))
                    row = payload[2][0]
                    row[5] = [[{'too early':999,'too late':1181,'no timestamp':None}.get(change,1001)]]
                    parsed = decode_listing(payload,PROJECT)
                    if change=='ambiguous':
                        parsed['images'] *= 2
                    if change=='workflow':
                        row[2] = MEDIA
                    request = data.copy()
                    if change=='baseline':
                        request['baseline'] = [MEDIA]
                    if change=='prompt':
                        request['prompt_hash'] = fingerprint('something else')
                    with self.assertRaises(ReadbackUnavailable):
                        select_image(parsed, request, media_id=WORKFLOW if change=='known conflict' else None)

    def test_exact_match_missing_listing_fields_is_settings_mismatch(self):
        from flow_readback import ReadbackImageSettingsMismatch
        for bad in ([], {}, None, [None]):
            parsed = decode_listing(listing(), PROJECT)
            parsed['media'][MEDIA][6] = bad
            with self.subTest(bad=bad), self.assertRaises(ReadbackImageSettingsMismatch):
                select_image(parsed, self.context())

    def test_worker_distinguishes_exact_image_settings_mismatch(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from flow_readback import ReadbackIdentityError, ReadbackImageSettingsMismatch
        from ops.flow_media_recover import main

        args = ['recover', PROJECT, '--context', 'context.json', 'image.png', '1', 'identity', '--mode', 'search']
        for error, status in ((ReadbackImageSettingsMismatch('Recovered image settings differ'), 'image_settings_mismatch'),
                              (ReadbackIdentityError('Wrong media'), 'identity_unverified')):
            with self.subTest(status=status), patch.object(sys, 'argv', args), \
                    patch('ops.flow_media_recover.download_existing', new=AsyncMock(side_effect=error)), \
                    redirect_stdout(StringIO()) as stream:
                self.assertEqual(main(), 3)
                self.assertEqual(json.loads(stream.getvalue())['status'], status)

    def test_ambiguous_results_do_not_choose_newest(self):
        payload = listing()
        second = listing(media='44444444-4444-4444-8444-444444444444')
        payload[2] += second[2]
        parsed = decode_listing(payload, PROJECT)
        with self.assertRaisesRegex(ReadbackUnavailable, 'ambiguous') as error:
            select_image(parsed, self.context())
        self.assertIs(type(error.exception), ReadbackUnavailable)

    def test_unreadable_settings_on_exact_match_are_settings_mismatches(self):
        from flow_readback import ReadbackImageSettingsMismatch

        for label, transform in (
            ('short details', lambda row: row.pop()),
            ('non-integer model', lambda row: row.__setitem__(8, '36')),
            ('non-integer aspect', lambda row: row.__setitem__(14, 4.0)),
        ):
            with self.subTest(case=label):
                payload = listing()
                transform(payload[2][0][6][0])
                parsed = decode_listing(payload, PROJECT)
                with self.assertRaisesRegex(ReadbackImageSettingsMismatch, 'settings could not be read'):
                    select_image(parsed, self.context())
                with self.assertRaisesRegex(ReadbackIdentityError, 'Known image result conflicts'):
                    select_image(parsed, self.context(), media_id=WORKFLOW)
                candidate = {'result': {'images': [{'media_name': MEDIA, 'workflow_id': MEDIA}]},
                             'dimensions': [768, 1024]}
                with self.assertRaisesRegex(ReadbackIdentityError, 'Completed candidate changed'):
                    select_image(parsed, self.context(), candidate=candidate)

    def test_partial_unknown_and_cross_project_listings_are_rejected(self):
        for change in ('cursor', 'project', 'duplicate', 'shape'):
            payload = listing()
            if change == 'cursor': payload[0] = 'continuation'
            elif change == 'project': payload[2][0][1] = WORKFLOW
            elif change == 'duplicate': payload[2].append(payload[2][0])
            else: payload.pop()
            with self.subTest(change=change), self.assertRaises(ReadbackUnavailable):
                decode_listing(payload, PROJECT)

    def test_generated_artwork_cannot_be_mistaken_for_an_uploaded_frame(self):
        self.assertEqual(decode_listing(listing(), PROJECT)['uploads'], [])
        payload = upload_listing()
        payload[2][0][2] = MEDIA
        self.assertEqual(decode_listing(payload, PROJECT)['uploads'], [])

    def test_measured_empty_project_is_complete_but_missing_one_field_is_not(self):
        payload = [None, None, None, [], None, None, None, []]
        self.assertEqual(decode_listing(payload, PROJECT)['ids'], [])
        payload[1] = []
        with self.assertRaises(ReadbackUnavailable): decode_listing(payload, PROJECT)

    async def test_actual_request_is_persisted_privately_before_forwarding(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / 'flow_image_attempt_1.submit'
            (Path(tmp) / 'flow_inputs.json').write_text('{}')
            page = Mock(url='https://flow.google.com/project/' + PROJECT)
            with patch.dict(os.environ, {'GFLOW_SHADOW_SUBMIT_MARKER': str(marker),
                    'GFLOW_SHADOW_REQUEST_HASH': 'a' * 64, 'FLOW_PREFLIGHT_PROJECT_ID': PROJECT}, clear=True), \
                    patch('flow_readback.snapshot', new=AsyncMock(return_value={'ids': [WORKFLOW]})):
                context = await prepare_image(page)
                row = [None, None, None, 123, 4, 'BELUGA', None, None, [[['synthetic']]]]
                bind_request(context, marker, [None, [row], 1], 'synthetic')
            path = context_path(marker)
            saved = json.loads(path.read_text())
            self.assertEqual(saved['seed'], 123)
            self.assertEqual(saved['baseline'], [WORKFLOW])
            self.assertEqual(saved['prompt_hash'], fingerprint('synthetic'))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertNotIn('synthetic', path.read_text())
            with self.assertRaises(ReadbackUnavailable):
                bind_request(context, marker, [None, [row], 1], 'changed')

    async def test_unavailable_baseline_does_not_invent_identity(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                'GFLOW_SHADOW_SUBMIT_MARKER': str(Path(tmp) / 'attempt.submit'),
                'GFLOW_SHADOW_REQUEST_HASH': 'a' * 64, 'FLOW_PREFLIGHT_PROJECT_ID': PROJECT}, clear=True), \
                patch('flow_readback.snapshot', new=AsyncMock(side_effect=ReadbackUnavailable)):
            (Path(tmp) / 'flow_inputs.json').write_text('{}')
            data = await prepare_image(Mock(url='https://flow.google.com/project/' + PROJECT))
            self.assertIsNone(data['baseline'])
            self.assertEqual(data['readback'], 'baseline_unavailable')

    async def test_safe_pre_submit_retry_reuses_context_without_new_baseline_budget(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                'GFLOW_SHADOW_SUBMIT_MARKER': str(Path(tmp) / 'flow_image_attempt_1.submit'),
                'GFLOW_SHADOW_REQUEST_HASH': 'a' * 64, 'FLOW_PREFLIGHT_PROJECT_ID': PROJECT}, clear=True), \
                patch('flow_readback.snapshot', new=AsyncMock(return_value={'ids': [MEDIA]})) as read:
            (Path(tmp) / 'flow_inputs.json').write_text('{}')
            page = Mock(url='https://flow.google.com/project/' + PROJECT)
            first = await prepare_image(page)
            second = await prepare_image(page)
            self.assertEqual(first, second)
            read.assert_awaited_once()

    async def test_recovered_upload_survives_restart_without_another_read_or_upload(self):
        import hashlib
        from flow_readback import prepare_upload, recover_saved_upload, upload_path, save
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                'GFLOW_SHADOW_SUBMIT_MARKER': str(Path(tmp) / 'flow_video_attempt_1.submit'),
                'GFLOW_SHADOW_REQUEST_HASH': 'a' * 64}, clear=True):
            source = Path(tmp) / 'frame.png'; source.write_bytes(b'original')
            data = prepare_upload(PROJECT, source, 'unique.png')
            data.update(state='recovered', media_id=MEDIA, readback_deadline=1)
            save(upload_path(), data)
            restored = prepare_upload(PROJECT, source, 'different-name-must-not-be-used.png')
            with patch('flow_readback.snapshot', new=AsyncMock()) as read:
                self.assertEqual(await recover_saved_upload(Mock(), PROJECT, source, restored), MEDIA)
                read.assert_not_awaited()
            self.assertEqual(restored['readback_deadline'], 1)

    def saved_attempt(self, root):
        from flow_readback import save, identity_hash
        marker = root / 'flow_image_attempt_1.submit'
        (root / 'flow_inputs.json').write_text('{}')
        data = self.context() | {'attempt': 1, 'profile': 'shadow', 'request_hash': 'a' * 64,
                                'frozen_inputs_sha256': fingerprint('{}'), 'recovery_deadline': None}
        save(context_path(marker), data)
        marker.write_text(json.dumps({'state': 'forwarded', 'actual_model': 'BELUGA',
            'expected_model': 'NARWHAL', 'selected_model': 'Nano Banana 2.1', 'readback_hash': identity_hash(data)}))
        return marker

    async def test_corrupt_context_cannot_enable_readback(self):
        from flow_readback import recover_context, ReadbackIdentityError
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); marker = self.saved_attempt(root)
            data = json.loads(context_path(marker).read_text()); data['seed'] += 1
            context_path(marker).write_text(json.dumps(data))
            with patch('flow_readback.snapshot', new=AsyncMock()) as read, self.assertRaises(ReadbackIdentityError):
                await recover_context(Mock(), context_path(marker), PROJECT, 'a' * 64, 999, root / 'art.png', mode='search')
            read.assert_not_awaited()

    async def test_missing_or_changed_frozen_evidence_requires_reconciliation(self):
        import time
        from flow_readback import recover_context, ReadbackIdentityError
        for changed in (False, True):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp); marker = self.saved_attempt(root)
                frozen = root / 'flow_inputs.json'
                if changed: frozen.write_text('{"changed":true}')
                else: frozen.unlink()
                with patch('flow_readback.snapshot', new=AsyncMock()) as read, self.assertRaises(ReadbackIdentityError):
                    await recover_context(Mock(), context_path(marker), PROJECT, 'a' * 64, time.time() + 30, root / 'art.png', mode='search')
                read.assert_not_awaited()

    async def test_expired_parent_budget_never_opens_browser_or_changes_child_context(self):
        import time
        from flow_readback import recover_context
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            root = Path(tmp); marker = self.saved_attempt(root)
            original = context_path(marker).read_bytes(); deadline = time.time() - 1
            with patch('flow_readback.snapshot', new=AsyncMock()) as read:
                for _ in range(2):
                    with self.assertRaises(ReadbackUnavailable):
                        await recover_context(Mock(), context_path(marker), PROJECT, 'a' * 64, deadline, root / 'art.png', mode='search')
                read.assert_not_awaited()
            self.assertEqual(context_path(marker).read_bytes(), original)

    async def test_download_failure_keeps_exact_parent_candidate_and_child_records(self):
        import time
        from flow_readback import recover_context
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            root = Path(tmp); marker = self.saved_attempt(root); ctx = context_path(marker)
            original = ctx.read_bytes(); client = Mock()
            client._context.request.get = AsyncMock(side_effect=OSError('download failed'))
            with patch('flow_readback.snapshot', new=AsyncMock(return_value=decode_listing(listing(), PROJECT))):
                candidate = await recover_context(client, ctx, PROJECT, 'a' * 64, time.time()+30, root/'art.png', mode='search')
                before = json.dumps(candidate, sort_keys=True)
                with self.assertRaises(OSError):
                    await recover_context(client, ctx, PROJECT, 'a'*64, time.time()+30, root/'art.png', mode='retrieve', candidate=candidate)
            self.assertEqual(candidate['result']['images'][0]['media_name'], MEDIA)
            self.assertEqual(json.dumps(candidate, sort_keys=True), before)
            self.assertNotIn('https://', before)
            self.assertEqual(ctx.read_bytes(), original)
            self.assertFalse((root/'art.png').exists())

    async def test_corrupt_download_does_not_replace_valid_original(self):
        from flow_readback import download_image
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'original.png'; output.write_bytes(b'valid-original-evidence')
            client = Mock()
            client._context.request.get = AsyncMock(return_value=Mock(status=200, body=AsyncMock(return_value=b'broken')))
            with self.assertRaises(OSError):
                await download_image(client, decode_listing(listing(), PROJECT)['images'][0], output)
            self.assertEqual(output.read_bytes(), b'valid-original-evidence')
            self.assertFalse(output.with_name('original.download.png').exists())

    async def test_current_listing_cdn_download_follows_only_verified_google_hosts(self):
        import io
        from PIL import Image
        from dataclasses import replace
        from flow_readback import download_image
        content = io.BytesIO();Image.new('RGB', (768, 1024)).save(content, 'PNG')
        image = replace(decode_listing(listing(), PROJECT)['images'][0], image_url='https://lh3.googleusercontent.com/exact-original')
        response = Mock(status=200, body=AsyncMock(return_value=content.getvalue()))
        client = Mock(download_image=AsyncMock())
        client._context.request.get = AsyncMock(return_value=response)
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'original.png'
            await download_image(client, image, output)
            self.assertTrue(output.is_file())
            self.assertEqual(client._context.request.get.call_args.args[0], image.image_url + '=s0')
            self.assertEqual(client._context.request.get.call_args.kwargs['max_redirects'], 0)
            redirect = Mock(status=302, headers={'location': 'https://lh3.google.com/exact-original'})
            client._context.request.get.side_effect = [redirect, response]
            await download_image(client, image, output)
            self.assertEqual(client._context.request.get.call_args.args[0], redirect.headers['location'])
            redirect.headers['location'] = 'https://untrusted.example/original'
            client._context.request.get.side_effect = [redirect]
            from flow_readback import ReadbackIdentityError
            with self.assertRaises(ReadbackIdentityError): await download_image(client, image, output)
            self.assertEqual(output.read_bytes(), content.getvalue())

    async def test_thumbnail_is_never_promoted_as_the_original(self):
        import io
        from PIL import Image
        from flow_readback import download_image
        data = io.BytesIO();Image.new('RGB', (384, 512)).save(data, 'PNG')
        client = Mock()
        client._context.request.get = AsyncMock(return_value=Mock(status=200, body=AsyncMock(return_value=data.getvalue())))
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'original.png'
            with self.assertRaises(ReadbackUnavailable): await download_image(client, decode_listing(listing(), PROJECT)['images'][0], output)
            self.assertFalse(output.exists())

    async def test_original_size_url_normalization_is_idempotent_and_preserves_queries(self):
        import io
        from PIL import Image
        from types import SimpleNamespace
        from flow_readback import download_image
        data = io.BytesIO(); Image.new('RGB', (768, 1024)).save(data, 'PNG')
        for host in ('lh3.googleusercontent.com', 'lh3.google.com'):
            for suffix in ('', '=s0', '=s512', '=w384-h512'):
                with self.subTest(host=host, suffix=suffix), tempfile.TemporaryDirectory() as tmp:
                    query = '?synthetic=a%2Fb&value=one%3Dtwo'
                    original = f'https://{host}/original{suffix}{query}'
                    expected = f'https://{host}/original=s0{query}'
                    client = Mock()
                    client._context.request.get = AsyncMock(return_value=Mock(
                        status=200, body=AsyncMock(return_value=data.getvalue())))
                    for url in (original, expected):
                        await download_image(client, SimpleNamespace(image_url=url, dimensions=(768, 1024)), Path(tmp) / 'art.png')
                    self.assertEqual([call.args[0] for call in client._context.request.get.call_args_list], [expected, expected])

    async def test_upload_matches_unique_name_and_unchanged_source(self):
        import hashlib, time
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'frame.png'; source.write_bytes(b'original')
            record = dict(project_id=PROJECT, profile='shadow', name='unique.png',
                          source_hash=hashlib.sha256(source.read_bytes()).hexdigest(), readback_deadline=time.time() + 30)
            parsed = decode_listing(upload_listing(), PROJECT)
            with patch('flow_readback.snapshot', new=AsyncMock(return_value=parsed)), patch.dict(os.environ, {}, clear=True):
                self.assertEqual(await recover_upload(Mock(), PROJECT, source, record), MEDIA)
                parsed['uploads'] *= 2
                with self.assertRaises(ReadbackUnavailable): await recover_upload(Mock(), PROJECT, source, record)
                source.write_bytes(b'changed')
                with self.assertRaises(ReadbackUnavailable): await recover_upload(Mock(), PROJECT, source, record)

    async def test_project_read_closes_page_and_never_writes(self):
        import time
        handlers = {}
        page = Mock(close=AsyncMock())
        page.on.side_effect = lambda event, handler: handlers.update({event: handler})
        text = json.dumps([["wrb.fr", "Zzl0ze", json.dumps(listing()), None]])
        async def navigate(*args, **kwargs):
            handlers['response'](Mock(url='https://flow.google.com/data/batchexecute?rpcids=Zzl0ze',
                                      request=Mock(post_data=PROJECT), status=200, finished=AsyncMock(return_value=None), text=AsyncMock(return_value=text)))
        page.goto = AsyncMock(side_effect=navigate)
        context = Mock(new_page=AsyncMock(return_value=page))
        result = await snapshot(context, PROJECT, time.time() + 2)
        self.assertIn(MEDIA, result['ids'])
        page.close.assert_awaited_once()
        page.click.assert_not_called()
        page.route.assert_not_called()

    async def test_lost_read_response_retries_only_reads_under_same_deadline(self):
        import time
        pages = []
        text = json.dumps([["wrb.fr", "Zzl0ze", json.dumps(listing()), None]])
        for index in range(2):
            handlers = {}
            page = Mock(close=AsyncMock())
            page.on.side_effect = lambda event, handler, h=handlers: h.update({event: handler})
            response = Mock(url='https://flow.google.com/data/batchexecute?rpcids=Zzl0ze', status=200,
                request=Mock(post_data=PROJECT),
                finished=AsyncMock(return_value=None), text=AsyncMock(**({'side_effect': RuntimeError('body lost')}
                    if index == 0 else {'return_value': text})))
            async def navigate(*args, h=handlers, r=response, **kwargs): h['response'](r)
            page.goto = AsyncMock(side_effect=navigate)
            pages.append(page)
        result = await snapshot(Mock(new_page=AsyncMock(side_effect=pages)), PROJECT, time.time() + 2)
        self.assertIn(MEDIA, result['ids'])
        for page in pages:
            page.close.assert_awaited_once()
            page.click.assert_not_called()


class InstalledObserverTests(unittest.IsolatedAsyncioTestCase):
    async def test_lost_image_response_recovers_one_exact_result_without_second_click(self):
        import time
        from unittest.mock import MagicMock
        from types import SimpleNamespace
        from PIL import Image
        from flow_readback import recover_context, receipt_path
        from gflow_cli.api.image import GenerateImageRequest, Model
        from gflow_cli.api.transports.migrated_composer import MigratedComposer
        handlers = {}
        page = MagicMock(url='https://flow.google.com/project/' + PROJECT,
                         route=AsyncMock(), unroute=AsyncMock())
        page.on.side_effect = lambda event, callback: handlers.update({event: callback})
        submit = Mock(is_enabled=AsyncMock(return_value=True))
        route = Mock(abort=AsyncMock(), continue_=AsyncMock())
        row = [None, None, None, 123, 4, 'BELUGA', None, None, [[['synthetic']]]]
        body = 'f.req=' + json.dumps([[['ogiZ0b', json.dumps([None, [row], 1]), None, 'generic']]])
        guard = None
        async def register(predicate, callback):
            nonlocal guard
            guard = callback
        page.route.side_effect = register
        async def click(*args, **kwargs):
            await guard(route, Mock(post_data=body))
            await handlers['response'](Mock(url='https://flow.google.com/data/batchexecute?rpcids=ogiZ0b',
                status=200, finished=AsyncMock(return_value=None), text=AsyncMock(side_effect=RuntimeError('response body unavailable'))))
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                'GFLOW_SHADOW_SUBMIT_MARKER': str(Path(tmp) / 'flow_image_attempt_1.submit'),
                'GFLOW_SHADOW_REQUEST_HASH': 'a' * 64, 'FLOW_PREFLIGHT_PROJECT_ID': PROJECT}, clear=True):
            marker = Path(os.environ['GFLOW_SHADOW_SUBMIT_MARKER'])
            (Path(tmp) / 'flow_inputs.json').write_text('{}')
            composer = MigratedComposer(); composer._shadow_image_model_label = 'Nano Banana 2.1'
            with patch('flow_readback.snapshot', new=AsyncMock(return_value={'ids': []})), \
                    patch.object(composer, '_pre_submit_gate', new=AsyncMock(return_value=submit)), \
                    patch.object(composer, '_click', new=AsyncMock(side_effect=click)) as clicks:
                with self.assertRaisesRegex(RuntimeError, 'body unavailable'):
                    await composer.submit_images_and_observe(page, GenerateImageRequest(prompt='synthetic', model=Model.NARWHAL))
            clicks.assert_awaited_once(); route.continue_.assert_awaited_once()
            context = context_path(marker)
            async def download(url, **kwargs):
                import io
                self.assertEqual(url, 'https://flow-content.google/original')
                self.assertEqual(candidate['result']['images'][0]['media_name'], MEDIA)
                content = io.BytesIO(); Image.new('RGB', (768, 1024), 'white').save(content, 'PNG')
                return Mock(status=200, body=AsyncMock(return_value=content.getvalue()))
            client = SimpleNamespace(_context=Mock())
            client._context.request.get = AsyncMock(side_effect=download)
            original_context = context.read_bytes()
            with patch('flow_readback.snapshot', new=AsyncMock(return_value=decode_listing(listing(), PROJECT))):
                candidate = await recover_context(client, context, PROJECT, 'a'*64, time.time()+5, Path(tmp)/'art.png', mode='search')
                result = await recover_context(client, context, PROJECT, 'a'*64, time.time()+5, Path(tmp)/'art.png', mode='retrieve', candidate=candidate)
            self.assertEqual(result['images'][0]['media_name'], MEDIA)
            self.assertTrue(Path(result['images'][0]['local_path']).is_file())
            self.assertEqual(context.read_bytes(), original_context)
            self.assertNotIn('https://', context.read_text())

    async def test_lost_upload_response_recovers_without_uploading_twice(self):
        from unittest.mock import MagicMock
        from types import SimpleNamespace
        from gflow_cli.api.transports.migrated_composer import MigratedComposer
        handlers = {}
        page = MagicMock()
        page.on.side_effect = lambda event, callback: handlers.update({event: callback})
        locator = page.locator.return_value
        locator.count = AsyncMock(return_value=0)
        locator.first.count = AsyncMock(return_value=1)
        locator.first.click = AsyncMock(); locator.first.wait_for = AsyncMock()
        chooser = SimpleNamespace(set_files=AsyncMock())
        async def chosen(): return chooser
        page.expect_file_chooser.return_value.__aenter__ = AsyncMock(return_value=SimpleNamespace(value=chosen()))
        page.expect_file_chooser.return_value.__aexit__ = AsyncMock(return_value=False)
        async def upload(*args):
            handlers['request'](Mock(url='https://flow.google.com/data/batchexecute?rpcids=maseQ'))
            await handlers['response'](Mock(url='https://flow.google.com/data/batchexecute?rpcids=maseQ',
                status=200, finished=AsyncMock(return_value=None), text=AsyncMock(side_effect=RuntimeError('body unavailable'))))
        chooser.set_files.side_effect = upload
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                'GFLOW_SHADOW_SUBMIT_MARKER': str(Path(tmp) / 'flow_video_attempt_1.submit'),
                'GFLOW_SHADOW_REQUEST_HASH': 'a' * 64}, clear=True), \
                patch('gflow_cli.api.transports.migrated_composer._unique_display_name', return_value='unique.png'), \
                patch('flow_readback.snapshot', new=AsyncMock(return_value=decode_listing(upload_listing(), PROJECT))):
            source = Path(tmp) / 'frame.png';source.write_bytes(b'original')
            result = await MigratedComposer()._upload_via_toolbar(page, PROJECT, source)
            self.assertEqual(result, (MEDIA, 'unique.png'))
            chooser.set_files.assert_awaited_once()
            data = json.loads((Path(tmp) / 'flow_video_attempt_1.upload.json').read_text())
            self.assertEqual(data['state'], 'recovered')
            self.assertFalse(data['response']['routing_active'])


class RecoveryCommandTests(unittest.TestCase):
    def test_timed_out_recovery_terminates_and_reaps_its_browser_group(self):
        import signal, subprocess
        from flow_media_client import FlowMediaClient
        process = Mock(pid=1234)
        process.communicate.side_effect = [subprocess.TimeoutExpired('recover', 1), ('', '')]
        process.__enter__ = Mock(return_value=process)
        process.__exit__ = Mock(return_value=False)
        with patch('flow_media_client.subprocess.Popen', return_value=process), \
                patch('flow_media_client.os.killpg') as kill:
            code,payload=FlowMediaClient._recovery_command(['recover'], 1)
            self.assertEqual(code,-1)
            self.assertEqual(payload['error_class'],'RecoveryWorkerTimeout')
            self.assertTrue(payload['worker']['processes']['cleanup_verified'])
        self.assertEqual(kill.call_args_list, [unittest.mock.call(1234, signal.SIGTERM)])
        self.assertEqual(process.communicate.call_count, 2)

    def test_sdk_logging_cannot_corrupt_machine_readable_result(self):
        from contextlib import redirect_stdout, redirect_stderr
        import io
        from ops import flow_media_recover
        async def download(*args, **kwargs):
            print('synthetic SDK diagnostic')
            print(json.dumps({'status':'downloaded','result':None}),file=kwargs['result_stream'],flush=True)
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(sys, 'argv', ['recover', PROJECT, '--context', '/tmp/attempt.context.json', '/tmp/original.png', '9999999999', 'a'*64, '--mode', 'retrieve', '--record', '/tmp/flow_image_diagnostics.json']), \
                patch.object(flow_media_recover, 'download_existing', new=AsyncMock(side_effect=download)), \
                redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(flow_media_recover.main(), 0)
        self.assertEqual(json.loads(output.getvalue())['status'], 'downloaded')
        self.assertIn('synthetic SDK diagnostic', errors.getvalue())


if __name__ == '__main__':
    unittest.main()
