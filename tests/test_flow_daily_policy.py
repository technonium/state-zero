"""Daily retry policy uses temporary state and mocked provider boundaries."""
import tests  # Explicit notification isolation before production imports.
import hashlib
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src/scripts'))
from flow_media_client import FlowCommandError, FlowMediaClient


class DailyFlowPolicyTests(unittest.TestCase):
    def setUp(self):
        scene = patch('google_video_client.first_video_cut', return_value=None)  # Synthetic video bytes.
        scene.start(); self.addCleanup(scene.stop)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.env = patch.dict(os.environ, {'FLOW_API_FALLBACK_ENABLED': 'true'}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        clock = patch.object(FlowMediaClient, '_generation_seconds', return_value=7200)
        clock.start()
        self.addCleanup(clock.stop)
        morning=patch('utils.get_pipeline_now',return_value=datetime(2026,10,23,10))
        morning.start();self.addCleanup(morning.stop)

    def freeze(self):
        for name in ('daily_data.json', 'whoop_snapshot.json', 'card_metadata.json',
                     'image_prompt.json', 'video_prompt.txt', 'blend_option.txt',
                     'creature_selected.txt', 'environment_selected.txt'):
            (self.root / name).write_text('{}' if name.endswith('.json') else 'original')
        FlowMediaClient.freeze_inputs(self.root)

    def save_image(self, request, output):
        Image.new('RGB', (768, 1024), 'white').save(output)
        return output

    def image_marker(self, number=1):
        marker = self.root / f'flow_image_attempt_{number}.submit'
        marker.with_suffix('.context.json').write_text('{}')
        marker.write_text(json.dumps({'state': 'forwarded', 'selected_model': 'Nano Banana 2.1',
                                     'expected_model': 'NARWHAL', 'actual_model': 'BELUGA'}))
        return marker

    def test_nano3_native_2k_art_fits_card_and_start_frame_without_upscale(self):
        from io import BytesIO
        from composite import process_image_card
        from google_video_client import GoogleVideoClient

        client = FlowMediaClient()
        model = 'BELUGA_THINKING_MED'
        output = self.root / 'generated_art.png'
        raw = self.root / 'flow_art_attempt_1.png'
        Image.new('RGB', (1752, 2336), 'blue').save(raw)

        def submit(command, timeout, marker):
            self.assertIn('nano3', command)
            marker.write_text(json.dumps({'state': 'forwarded', 'selected_model': 'Nano Banana 3',
                                          'expected_model': model, 'actual_model': model,
                                          'resolution_actual': 2, 'thinking_actual': 2}))
            return {'count': 1, 'model': model,
                    'images': [{'media_name': 'exact', 'local_path': str(raw), 'model_name_type': None}]}

        with patch.multiple('flow_media_client', FLOW_IMAGE_ALIAS='nano3', FLOW_IMAGE_LABEL='Nano Banana 3',
                            FLOW_IMAGE_ENUM=model, FLOW_IMAGE_WIRE=model), \
                patch.dict(os.environ, {'FLOW_IMAGE_UPSCALE_2K': 'true'}), \
                patch.object(client, '_run_json', side_effect=submit), \
                patch('flow_media_client.run_bounded') as upscale:
            self.freeze()
            self.assertEqual(client.generate_image({}, output), output)
        upscale.assert_not_called()
        diagnostics = json.loads((self.root / 'flow_image_diagnostics.json').read_text())
        self.assertEqual(diagnostics['model'], 'Nano Banana 3')
        self.assertEqual((diagnostics['source_width'], diagnostics['source_height']), (1752, 2336))
        self.assertEqual((diagnostics['resolution_actual'], diagnostics['thinking_actual']), (2, 2))

        card = self.root / 'card.png'
        with patch('composite.build_ui_overlay', return_value=Image.new('RGBA', (1080, 1920))):
            process_image_card(output, {}, card)
        with Image.open(card) as image:
            self.assertEqual(image.size, (1080, 1920))
            self.assertEqual(image.getpixel((0, 416)), (255, 255, 255))
            self.assertEqual(image.getpixel((1079, 417)), (0, 0, 255))
            self.assertEqual(image.getpixel((1079, 1856)), (0, 0, 255))
            self.assertEqual(image.getpixel((0, 1857)), (255, 255, 255))
        encoded, _ = GoogleVideoClient._to_letterboxed_png_bytes(output)
        with Image.open(BytesIO(encoded)) as frame:
            self.assertEqual(frame.size, (1080, 1920))

    def test_frozen_flow_inputs_include_effective_image_model(self):
        self.freeze()
        saved = json.loads((self.root / 'flow_inputs.json').read_text())
        self.assertEqual(saved['settings']['FLOW_IMAGE_MODEL'], 'nano2')
        with patch.dict(os.environ, {'FLOW_IMAGE_MODEL': 'nano2'}):
            self.assertTrue(FlowMediaClient.validate_inputs(self.root))
        with patch.dict(os.environ, {'FLOW_IMAGE_MODEL': 'nano3'}):
            with self.assertRaisesRegex(FlowCommandError, 'request_identity_unverified'):
                FlowMediaClient.validate_inputs(self.root)

    def test_nb3_settings_drift_alerts_once_without_blocking_recovery(self):
        client = FlowMediaClient()
        target = self.root / 'generated_art.png'
        raw = self.root / 'flow_art_attempt_1.png'
        self.save_image({}, raw)
        model = 'BELUGA_THINKING_MED'
        notices = []

        def notice(day, status, message):
            notices.append(status)
            return True

        def submit(command, timeout, marker):
            marker.write_text(json.dumps({'state': 'forwarded', 'actual_model': model,
                                          'expected_model': model, 'selected_model': 'Nano Banana 3',
                                          'resolution_actual': 1, 'thinking_actual': 3}))
            marker.with_suffix('.context.json').write_text('{}')
            raise FlowCommandError('image', 'post_submit_error', submission_state='forwarded')

        payload = {'count': 1, 'model': model, 'images': [
            {'media_name': 'exact', 'local_path': str(raw), 'model_name_type': model}]}
        with patch.multiple('flow_media_client', FLOW_IMAGE_ALIAS='nano3', FLOW_IMAGE_LABEL='Nano Banana 3',
                            FLOW_IMAGE_ENUM=model, FLOW_IMAGE_WIRE=model), \
                patch.dict(os.environ, {'FLOW_IMAGE_MODEL': 'nano3'}), \
                patch.object(client, '_run_json', side_effect=submit) as generation, \
                patch.object(client, '_readback_media', return_value=payload), \
                patch('notifier.safe_notify_status', side_effect=notice), \
                patch('flow_media_client.GoogleImageClient') as api:
            self.freeze()
            self.assertEqual(client.generate_image({}, target), target)
            self.assertEqual(client.generate_image({}, target), target)
        generation.assert_called_once()
        api.assert_not_called()
        self.assertEqual(notices.count('FLOW_IMAGE_NB3_SETTINGS_DRIFT'), 1)

    def test_corrupt_image_recovers_exact_original_without_another_submission(self):
        self.freeze()
        client = FlowMediaClient()
        recovered = self.save_image({}, self.root / 'recovered.png')
        def submit(command, timeout, marker):
            self.image_marker()
            raw = Path(command[command.index('--output') + 1])
            raw.write_bytes(b'corrupt download')
            return {'count': 1, 'model': 'NARWHAL', 'images': [{'media_name': 'exact', 'local_path': str(raw)}]}
        with patch.object(client, '_run_json', side_effect=submit) as submit_mock, \
                patch.object(client, '_readback_media', return_value={'count': 1, 'model': 'NARWHAL', 'images': [{'media_name': 'exact', 'local_path': str(recovered)}]}) as recover, \
                patch('flow_media_client.GoogleImageClient') as api:
            client.generate_image({}, self.root / 'generated_art.png')
        submit_mock.assert_called_once()
        recover.assert_called_once()
        self.assertEqual(recover.call_args.kwargs['known']['images'][0]['media_name'], 'exact')
        api.assert_not_called()
        saved = json.loads((self.root / 'flow_image_diagnostics.json').read_text())
        self.assertEqual(saved['attempts'][0]['failure']['category'], 'asset_download_failed')
        self.assertIsNone(saved['failure'])

    def test_invalid_retrieval_never_proves_generation_failure(self):
        self.freeze()
        client = FlowMediaClient()
        def submit(command, timeout, marker):
            self.image_marker()
            raw = Path(command[command.index('--output') + 1]); raw.write_bytes(b'corrupt')
            return {'count': 1, 'model': 'NARWHAL', 'images': [{'media_name': 'exact', 'local_path': str(raw)}]}
        with patch.object(client, '_run_json', side_effect=submit) as calls, \
                patch.object(client, '_readback_media', side_effect=FlowCommandError('image', 'asset_download_failed')), \
                patch('flow_media_client.GoogleImageClient') as api:
            with self.assertRaises(FlowCommandError) as error:
                client.generate_image({}, self.root / 'generated_art.png')
        self.assertEqual(error.exception.category, 'asset_download_failed')
        calls.assert_called_once(); api.assert_not_called()
        self.assertEqual(len(json.loads((self.root / 'flow_image_diagnostics.json').read_text())['attempts']), 1)

    def test_corrupt_video_recovers_without_resubmission_or_upscale(self):
        import subprocess
        self.freeze()
        client = FlowMediaClient()
        art = self.save_image({}, self.root / 'generated_art.png')
        recovered = self.root / 'recovered.mp4'
        recovered.write_bytes(b'valid recovered video')
        def submit(command, timeout, marker):
            marker.with_suffix('.context.json').write_text('{}')
            marker.write_text('submit_attempted\n')
            raw = Path(command[command.index('--output') + 1])
            raw.write_bytes(b'corrupt')
            return {'succeeded': True, 'media_id': 'exact-video', 'local_path': str(raw),
                    'request': {'count': 1, 'model': 'omni_1_2_flash', 'mode': 'i2v', 'aspect': 'portrait'}}
        def probe(path):
            if path.read_bytes() == b'corrupt':
                raise subprocess.CalledProcessError(1, 'ffprobe')
            return 1080, 1920, 8, True
        with patch.object(client, '_run_json', side_effect=submit) as submit_mock, \
                patch.object(client, '_probe_video', side_effect=probe), \
                patch.object(client, '_readback_media', return_value={'succeeded': True, 'media_id': 'exact-video', 'local_path': str(recovered), 'request': {'count': 1, 'model': 'omni_1_2_flash', 'mode': 'i2v', 'aspect': 'portrait'}}) as recover, \
                patch('flow_media_client.run_bounded') as upscale, \
                patch('flow_media_client.GoogleVideoClient.generate_from_image') as api:
            client.generate_video('original', art, self.root / 'generated_video.mp4')
        submit_mock.assert_called_once()
        recover.assert_called_once()
        self.assertEqual(recover.call_args.kwargs['known']['media_id'], 'exact-video')
        upscale.assert_not_called()
        api.assert_not_called()

    def test_video_reply_without_download_recovers_same_result(self):
        self.freeze()
        client = FlowMediaClient()
        art = self.save_image({}, self.root / 'generated_art.png')
        recovered = self.root / 'recovered.mp4'; recovered.write_bytes(b'original video')
        result = {'succeeded': True, 'media_id': 'exact-video',
                  'request': {'count': 1, 'model': 'omni_1_2_flash', 'mode': 'i2v', 'aspect': 'portrait'}}
        def submit(command, timeout, marker):
            marker.write_text('submit_attempted\n')
            marker.with_suffix('.context.json').write_text('{}')
            return result
        with patch.object(client, '_run_json', side_effect=submit) as generate, \
                patch.object(client, '_readback_media', return_value=result | {'local_path': str(recovered)}) as read, \
                patch.object(client, '_probe_video', return_value=(1080, 1920, 8, True)), \
                patch('flow_media_client.run_bounded') as upscale, \
                patch('flow_media_client.GoogleVideoClient.generate_from_image') as api:
            output = client.generate_video('original', art, self.root / 'generated_video.mp4')
        self.assertEqual(output.read_bytes(), b'original video')
        generate.assert_called_once(); read.assert_called_once()
        upscale.assert_not_called(); api.assert_not_called()
        self.assertEqual(read.call_args.kwargs['known']['media_id'], 'exact-video')

    def test_bad_markers_cannot_enable_replacement_and_keep_original_context(self):
        for raw in ('broken', '[]', '{"state":"unknown"}', '{"state":"attempted"}',
                    '{"state":"forwarded"}', '{"state":"blocked_before_submission"}'):
            with self.subTest(raw=raw), tempfile.TemporaryDirectory() as directory:
                original = self.root
                self.root = Path(directory)
                self.freeze()
                def submit(*args):
                    (self.root / 'flow_image_attempt_1.submit').write_text(raw)
                    raise FlowCommandError('image', 'post_submit_error', error_class='NetworkError',
                        detail='Original transport error', operation_id='original', submission_state='forwarded')
                with patch.object(FlowMediaClient, '_generate_image', side_effect=submit) as flow, \
                        patch.object(FlowMediaClient, '_recover_pending') as recover, \
                        patch('flow_media_client.GoogleImageClient') as api:
                    with self.assertRaises(FlowCommandError) as error:
                        FlowMediaClient().generate_image({}, self.root / 'generated_art.png')
                self.assertEqual(error.exception.category, 'request_identity_unverified')
                self.assertEqual(error.exception.operation_id, 'original')
                self.assertIn('Original transport error', error.exception.detail)
                flow.assert_called_once()
                recover.assert_not_called()
                api.assert_not_called()
                self.assertEqual((self.root / 'flow_image_attempt_1.submit').read_text(), raw)
                self.root = original

    def test_original_checksum_violation_blocks_recovery_replacement_and_api(self):
        self.freeze()
        with patch.object(FlowMediaClient, '_generate_image', side_effect=FlowCommandError(
                'image', 'original_asset_changed')) as flow, \
                patch.object(FlowMediaClient, '_recover_pending') as recover, \
                patch('flow_media_client.GoogleImageClient') as api:
            with self.assertRaises(FlowCommandError):
                FlowMediaClient().generate_image({}, self.root / 'generated_art.png')
        flow.assert_called_once()
        recover.assert_not_called()
        api.assert_not_called()

    def test_empty_reservation_and_gaps_in_attempt_history_fail_closed(self):
        diagnostic = self.root / 'flow_image_diagnostics.json'
        for record in ({'pending_attempt': {}}, {'attempts': [{'number': 2, 'submit_attempted': True}]}):
            diagnostic.write_text(json.dumps(record))
            with self.subTest(record=record), self.assertRaises(FlowCommandError) as error:
                FlowMediaClient._daily_attempts('image', diagnostic)
            self.assertEqual(error.exception.category, 'request_identity_unverified')

    def test_receipt_requires_exact_request_profile_project_and_settings(self):
        diagnostic = self.root / 'flow_image_diagnostics.json'
        diagnostic.write_text(json.dumps({'record_version':2, 'request_hash': 'original'}))
        self.image_marker()
        receipt = self.root / 'flow_image_attempt_1.result.json'
        result = {'request_hash': 'original', 'profile': 'shadow', 'project_id': '', 'count': 1,
                  'model': 'NARWHAL', 'images': [{'media_name': 'exact', 'model_name_type': None,
                  'aspect_ratio': 'IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR'}]}
        receipt.write_text(json.dumps(result))
        self.assertEqual(FlowMediaClient()._image_receipt(diagnostic, {'number': 1})['images'][0]['media_name'], 'exact')
        for key, wrong in (('request_hash', 'changed'), ('profile', 'other'), ('project_id', 'other'), ('count', 2)):
            receipt.write_text(json.dumps(result | {key: wrong}))
            with self.subTest(key=key), self.assertRaises(FlowCommandError):
                FlowMediaClient()._image_receipt(diagnostic, {'number': 1})

    def test_image_receipt_survives_crash_and_recovers_without_a_new_submission(self):
        self.freeze()
        client = FlowMediaClient()
        target = self.root / 'generated_art.png'
        recovered = self.save_image({}, self.root / 'recovered.png')
        def crash(command, timeout, marker):
            self.image_marker()
            request_hash = json.loads((self.root / 'flow_image_diagnostics.json').read_text())['request_hash']
            marker.with_suffix('.result.json').write_text(json.dumps({
                'request_hash': request_hash, 'profile': 'shadow', 'project_id': '',
                'count': 1, 'model': 'NARWHAL', 'images': [{'media_name': 'exact', 'model_name_type': None,
                'aspect_ratio': 'IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR'}]}))
            raise KeyboardInterrupt
        with patch.object(client, '_run_json', side_effect=crash):
            with self.assertRaises(KeyboardInterrupt):
                client.generate_image({}, target)
        with patch.object(FlowMediaClient, '_run_json') as generate, \
                patch.object(FlowMediaClient, '_readback_media', return_value={'count': 1, 'model': 'NARWHAL', 'images': [{'media_name': 'exact', 'local_path': str(recovered)}]}) as recover, \
                patch('flow_media_client.GoogleImageClient') as api:
            FlowMediaClient().generate_image({}, target)
        generate.assert_not_called()
        recover.assert_called_once()
        self.assertEqual(recover.call_args.kwargs['known']['images'][0]['media_name'], 'exact')
        api.assert_not_called()

    def test_corrupt_image_upscale_keeps_the_valid_original(self):
        import subprocess
        client = FlowMediaClient()
        def submit(command, timeout, marker):
            self.image_marker()
            raw = self.save_image({}, Path(command[command.index('--output') + 1]))
            return {'count': 1, 'model': 'NARWHAL', 'project_id': 'project',
                    'images': [{'media_name': 'exact', 'local_path': str(raw)}]}
        def upscale(command, **kwargs):
            folder = Path(command[command.index('--out') + 1])
            (folder / 'exact_2k.png').write_bytes(b'corrupt upscale')
            return subprocess.CompletedProcess(command, 0)
        with patch.dict(os.environ, {'FLOW_IMAGE_UPSCALE_2K': 'true'}):
            self.freeze()
            with patch.object(client, '_run_json', side_effect=submit), \
                    patch('flow_media_client.run_bounded', side_effect=upscale):
                client.generate_image({}, self.root / 'generated_art.png')
        saved = json.loads((self.root / 'flow_image_diagnostics.json').read_text())
        self.assertFalse(saved['flow_2k_upscaled'])

    def test_telegram_flow_handoff_preserves_earlier_deadline_and_api_default(self):
        from datetime import datetime
        from pipeline import WHOOPPipeline
        pipeline = WHOOPPipeline.__new__(WHOOPPipeline)
        pipeline.deadline_dt = datetime(2026, 10, 17, 14)
        with patch.dict(os.environ, {'MEDIA_GENERATION_PROVIDER': 'flow'}):
            self.assertEqual(pipeline._get_session_deadline({}).strftime('%H:%M'), '12:55')
            self.assertEqual(pipeline._get_session_deadline({'deadline_local': '2026-10-17T12:00:00'}).hour, 12)
        self.assertEqual(pipeline._get_session_deadline({}).hour, 14)

    def test_telegram_image_only_is_reused_for_flow_video(self):
        from pipeline import WHOOPPipeline
        pipeline = WHOOPPipeline.__new__(WHOOPPipeline)
        pipeline.output_dir = self.root
        session = {'telegram': {'image_file_id': 'image'}}
        video = self.root / 'generated_video.mp4'
        with patch.object(pipeline, '_download_telegram_file', side_effect=lambda file_id, path: self.save_image({}, path.with_suffix('.png')).replace(path)), \
                patch.object(pipeline, '_validate_image_file'), \
                patch.object(pipeline, 'step_7_generate_image') as image, \
                patch.object(pipeline, 'step_9_generate_video', return_value=video) as generate_video:
            art, result = pipeline._manual_fallback_media({}, session)
        image.assert_not_called()
        generate_video.assert_called_once_with(art, self.root / 'video_prompt.txt')
        self.assertTrue(art.is_file())
        self.assertEqual(result, video)

    def test_video_upscale_toggle_does_not_change_frozen_generation_identity(self):
        with patch.dict(os.environ, {'FLOW_VIDEO_UPSCALE_1080P': 'true'}):
            self.freeze()
        manifest = (self.root / 'flow_inputs.json').read_bytes()
        with patch.dict(os.environ, {'FLOW_VIDEO_UPSCALE_1080P': 'false'}):
            self.assertTrue(FlowMediaClient.validate_inputs(self.root))
            with patch.dict(os.environ, {'GOOGLE_VIDEO_MODEL': 'different-generation-model'}):
                with self.assertRaises(FlowCommandError):
                    FlowMediaClient.validate_inputs(self.root)
        self.assertEqual((self.root / 'flow_inputs.json').read_bytes(), manifest)

    def test_frozen_inputs_detect_changes_without_rewriting_manifest(self):
        self.freeze()
        manifest = self.root / 'flow_inputs.json'
        before = manifest.read_bytes()
        self.assertTrue(FlowMediaClient.validate_inputs(self.root))
        (self.root / 'video_prompt.txt').write_text('changed')
        with self.assertRaises(FlowCommandError):
            FlowMediaClient.validate_inputs(self.root)
        self.assertEqual(manifest.read_bytes(), before)

    def test_confirmed_failed_flow_uses_two_submits_then_one_api(self):
        self.freeze()
        target = self.root / 'generated_art.png'
        client = FlowMediaClient()
        calls = []
        def uncertain(request, output, recovered=None):
            calls.append('flow')
            self.image_marker(calls.count('flow'))
            raise FlowCommandError('image', 'generation_failed', retryable=True, submission_state='uncertain')
        api = Mock()
        api.generate_from_json.side_effect = self.save_image
        def recover(*args):
            calls.append('recover')
            return None
        with patch.object(client, '_generate_image', side_effect=uncertain), \
                patch.object(client, '_recover_pending', side_effect=recover, create=True), \
                patch('flow_media_client.GoogleImageClient', return_value=api):
            self.assertEqual(client.generate_image({}, target), target)
            self.assertEqual(calls, ['flow', 'recover', 'flow', 'recover'])
            client.generate_image({}, target)
        api.generate_from_json.assert_called_once()
        saved = json.loads((self.root / 'flow_image_diagnostics.json').read_text())
        self.assertEqual(len(saved['attempts']), 2)
        self.assertEqual(saved['provider'], 'google_api')

    def test_recovery_reuses_result_without_replacement(self):
        self.freeze()
        client = FlowMediaClient()
        target = self.root / 'generated_art.png'
        def generate(request, output, recovered=None):
            if recovered:
                self.save_image(request, output)
                return output
            self.image_marker()
            raise FlowCommandError('image', 'submission_uncertain')
        with patch.object(client, '_generate_image', side_effect=generate) as generate, \
                patch.object(client, '_recover_pending', return_value={'media': 'known'}, create=True), \
                patch('flow_media_client.GoogleImageClient') as api:
            client.generate_image({}, target)
        self.assertEqual(generate.call_count, 2)
        api.assert_not_called()

    def test_pipeline_resumes_without_lookups_or_prompt_generation(self):
        from pipeline import WHOOPPipeline
        self.freeze()
        pipeline = WHOOPPipeline.__new__(WHOOPPipeline)
        pipeline.output_dir = self.root
        with patch.dict(os.environ, {'MEDIA_GENERATION_PROVIDER': 'flow'}):
            self.assertTrue(pipeline._check_flow_submission_state())

    def test_corrupt_marker_keeps_original_policy_verdict(self):
        diagnostic = self.root / 'flow_image_diagnostics.json'
        diagnostic.write_text(json.dumps({'record_version':2, 'failure': {'category': 'provider_rejected',
            'error_class': 'ContentPolicyError', 'detail': 'SAFETY rejected', 'operation_id': 'original'}}))
        (self.root / 'flow_image_attempt_1.submit').write_text('broken')
        error = FlowMediaClient._pending_submission(self.root)
        self.assertEqual(error.operation_id, 'original')
        self.assertIn('SAFETY', error.detail)

    def test_legacy_api_operation_cannot_authorize_an_omni_creation(self):
        from google_video_client import GoogleVideoClient
        from google_key_router import GoogleAPIError
        target = self.root / 'video.mp4'
        (self.root / 'google_video_diagnostics.json').write_text(json.dumps({'record_version':2,
            'operation_name':'models/veo-3.1-fast-generate-preview/operations/existing','key_label':'primary'}))
        with patch.dict(os.environ,{'GOOGLE_API_KEY_PRIMARY':'mock-key'}):
            client=GoogleVideoClient()
        with patch('google_video_client.requests.post') as create,patch('google_video_client.requests.get') as get:
            with self.assertRaises(GoogleAPIError):client.resume_operation(target)
        create.assert_not_called();get.assert_not_called()

    def test_real_image_adapter_uses_distinct_markers_and_preserves_first_failure(self):
        self.freeze()
        target = self.root / 'generated_art.png'
        client = FlowMediaClient()
        markers = []
        def submit(command, timeout, marker):
            markers.append(marker.name)
            marker.with_suffix('.context.json').write_text('{}')
            marker.write_text(json.dumps({'state': 'forwarded', 'selected_model': 'Nano Banana 2.1',
                                         'expected_model': 'NARWHAL', 'actual_model': 'BELUGA'}))
            if len(markers) == 1:
                raise FlowCommandError('image', 'generation_failed', retryable=True, detail='Original transport error',
                                       submission_state='forwarded', operation_id='original-operation')
            raw = Path(command[command.index('--output') + 1])
            self.save_image({}, raw)
            return {'count': 1, 'model': 'NARWHAL', 'images': [{'local_path': str(raw), 'media_name': 'second'}]}
        with patch.object(client, '_run_json', side_effect=submit), \
                patch.object(client, '_recover_pending', return_value=None):
            client.generate_image({}, target)
        self.assertEqual(markers, ['flow_image_attempt_1.submit', 'flow_image_attempt_2.submit'])
        saved = json.loads((self.root / 'flow_image_diagnostics.json').read_text())
        self.assertIn('Original transport error', saved['attempts'][0]['failure']['detail'])
        self.assertEqual(saved['provider'], 'flow')

    def test_attempt_limits_survive_api_timeout_and_a_new_client(self):
        import requests
        self.freeze()
        target = self.root / 'generated_art.png'
        api = Mock()
        api.generate_from_json.side_effect = requests.Timeout('uncertain API response')
        with patch.object(FlowMediaClient, '_generate_image', side_effect=FlowCommandError('image', 'generation_failed', retryable=True)) as flow, \
                patch.object(FlowMediaClient, '_recover_pending', return_value=None), \
                patch('flow_media_client.GoogleImageClient', return_value=api):
            with self.assertRaises(requests.Timeout):
                FlowMediaClient().generate_image({}, target)
            with self.assertRaises(FlowCommandError):
                FlowMediaClient().generate_image({}, target)
        self.assertEqual(flow.call_count, 2)
        api.generate_from_json.assert_called_once()

    def test_recorded_pending_reservation_consumes_a_submission_after_crash(self):
        self.freeze()
        target = self.root / 'generated_art.png'
        client = FlowMediaClient()
        def crash(*args):
            self.image_marker()
            raise KeyboardInterrupt
        with patch.object(client, '_generate_image', side_effect=crash):
            with self.assertRaises(KeyboardInterrupt):
                client.generate_image({}, target)
        api = Mock()
        api.generate_from_json.side_effect = self.save_image
        with patch.object(client, '_generate_image', side_effect=FlowCommandError('image', 'submission_uncertain')) as flow, \
                patch.object(client, '_recover_pending', return_value=None), \
                patch('flow_media_client.GoogleImageClient', return_value=api):
            with self.assertRaises(FlowCommandError) as error:
                client.generate_image({}, target)
        self.assertEqual(error.exception.category,'awaiting_final_slot')
        flow.assert_not_called()
        api.generate_from_json.assert_not_called()

    def test_recovery_deadline_is_five_minutes_and_does_not_restart(self):
        self.freeze()
        diagnostic = self.root / 'flow_image_diagnostics.json'
        diagnostic.write_text(json.dumps({'record_version':2, 'request_hash': 'original', 'attempts': [{'number': 1}]}))
        (self.root / 'flow_image_attempt_1.context.json').write_text('{}')
        client = FlowMediaClient(); attempt = {'number': 1}; now = [100.0]
        def read(*args, **kwargs):
            self.assertEqual(args[3], 400)
            now[0] = 400
        with patch('flow_media_client.time.time', side_effect=lambda: now[0]), \
                patch.object(client, '_readback_media', side_effect=read) as lookup, \
                patch.object(client, '_notify_transition'):
            for _ in range(2):
                self.assertIsNone(client._recover_pending('image', diagnostic, attempt, self.root / 'art.png'))
            self.assertEqual(lookup.call_count, 2)
        self.assertEqual(json.loads(diagnostic.read_text())['attempts'][0]['recovery_deadline'], 400)

    def test_existing_exact_result_precedes_project_readback(self):
        self.freeze()
        target = self.root / 'art.png'
        self.save_image({}, target)
        result = {'images': [{'media_name': 'exact', 'local_path': str(target)}]}
        diagnostic = self.root / 'flow_image_diagnostics.json'
        diagnostic.write_text(json.dumps({'record_version':2, 'attempts': [{'number': 1}], 'result': result}))
        (self.root / 'flow_image_attempt_1.context.json').write_text('{}')
        client = FlowMediaClient()
        with patch.object(client, '_notify_transition'), patch.object(client, '_readback_media') as read:
            self.assertEqual(client._recover_pending('image', diagnostic, {'number': 1}, target), result)
            read.assert_not_called()

    def saved_local_work(self, stage, *, exhausted=False, receipt_only=False):
        root = Path(tempfile.mkdtemp(dir=self.root))
        for name in FlowMediaClient._input_names(root):
            (root / name).write_text('{}' if name.endswith('.json') else 'original')
        FlowMediaClient.freeze_inputs(root)
        image = self.save_image({}, root / 'input_art.png')
        asset = root / ('recovered.png' if stage == 'image' else 'recovered.mp4')
        if stage == 'image':
            self.save_image({}, asset)
        else:
            asset.write_bytes(b'validated-video')
        request = {} if stage == 'image' else {
            'prompt': 'original', 'start_frame_sha256': hashlib.sha256(image.read_bytes()).hexdigest()}
        identity = {'request': request, 'profile': 'shadow', 'project': '',
                    'settings': 'Nano Banana 2.1/3:4/x1' if stage == 'image' else 'omni-1.2-flash/i2v/9:16/x1/8s/720p'}
        request_hash = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        result = ({'count': 1, 'model': 'NARWHAL', 'images': [{'media_name': 'exact',
                   'local_path': str(asset), 'model_name_type': 'BELUGA',
                   'aspect_ratio': 'IMAGE_ASPECT_RATIO_PORTRAIT_THREE_FOUR'}]}
                  if stage == 'image' else {'succeeded': True, 'media_id': '22222222-2222-4222-8222-222222222222', 'local_path': str(asset),
                   'request': {'count': 1, 'model': 'omni_1_2_flash', 'mode': 'i2v', 'aspect': 'portrait'}})
        attempt = {'number': 1, 'failure': {'category': 'post_submit_error'}, 'recovery_deadline': 1}
        diagnostic = root / f'flow_{stage}_diagnostics.json'
        diagnostic.write_text(json.dumps({'record_version':2, 'request_hash': request_hash, 'daily_policy': True,
            'attempts': [attempt], 'result': None if receipt_only else {k:v for k,v in result.items() if k!='succeeded'},
            'original_sha256': hashlib.sha256(asset.read_bytes()).hexdigest()}))
        (root / f'flow_{stage}_attempt_1.submit').write_text(
            json.dumps({'state': 'forwarded', 'selected_model': 'Nano Banana 2.1',
                        'expected_model': 'NARWHAL', 'actual_model': 'BELUGA'})
            if stage == 'image' else 'submit_attempted\n')
        if stage == 'video':
            from flow_fixture import video_receipt
            video_receipt(root, request_hash, result['media_id'])
        if exhausted:
            context = root / f'flow_{stage}_attempt_1.context.json'
            if not context.exists(): context.write_text('{}')
            saved = json.loads(diagnostic.read_text())
            saved['retrieval'] = {'version':1, 'context_file':context.name, 'attempts':3, 'deadline':1,
                'candidate': {'kind':stage, 'context_sha256':hashlib.sha256(context.read_bytes()).hexdigest(), 'result':{}}}
            diagnostic.write_text(json.dumps(saved))
        if receipt_only:
            (root / 'flow_image_attempt_1.result.json').write_text(json.dumps(result | {
                'request_hash': request_hash, 'profile': 'shadow', 'project_id': ''}))
        return root, diagnostic, attempt, result, asset

    def test_expired_and_exhausted_recovery_reuses_saved_image_and_video(self):
        from contextlib import ExitStack
        import shutil
        for stage, receipt_only in (('image', False), ('image', True), ('video', False)):
            for exhausted in (False, True):
                with self.subTest(stage=stage, receipt=receipt_only, exhausted=exhausted), ExitStack() as stack:
                    root, diagnostic, attempt, result, asset = self.saved_local_work(
                        stage, exhausted=exhausted, receipt_only=receipt_only)
                    target = root / ('generated_art.png' if stage == 'image' else 'generated_video.mp4')
                    frozen = (root / 'flow_inputs.json').read_bytes()
                    client = FlowMediaClient()
                    for name in ('_run_json', '_readback_media', '_recovery_command'):
                        stack.enter_context(patch.object(client, name, side_effect=AssertionError('Remote work forbidden')))
                    stack.enter_context(patch.object(client, '_notify_transition'))
                    stack.enter_context(patch.object(client, '_probe_video', return_value=(1080, 1920, 8, True)))
                    for name in ('GoogleImageClient', 'GoogleVideoClient'):
                        stack.enter_context(patch('flow_media_client.' + name, side_effect=AssertionError('API forbidden')))
                    def finish(*args):
                        self.assertIsNotNone(args[-1], 'A new submission was selected instead of saved work')
                        for key, value in result.items():
                            self.assertEqual(args[-1][key], value)
                        shutil.copyfile(asset, target)
                    generate = stack.enter_context(patch.object(client, '_generate_' + stage, side_effect=finish))
                    if stage == 'image':
                        client.generate_image({}, target)
                    else:
                        client.generate_video('original', root / 'input_art.png', target)
                    generate.assert_called_once()
                    self.assertEqual(target.read_bytes(), asset.read_bytes())
                    self.assertEqual((root / 'flow_inputs.json').read_bytes(), frozen)
                    self.assertEqual(json.loads(diagnostic.read_text())['attempts'], [attempt])
                    self.assertEqual(len(list(root.glob('*.submit'))), 1)

    def test_expired_recovery_does_not_read_remote_for_missing_or_damaged_files(self):
        for state in ('missing', 'damaged'):
            with self.subTest(state=state):
                root, diagnostic, attempt, result, asset = self.saved_local_work('image')
                saved = json.loads(diagnostic.read_text()); saved.pop('original_sha256')
                diagnostic.write_text(json.dumps(saved))
                asset.unlink() if state == 'missing' else asset.write_bytes(b'damaged')
                client = FlowMediaClient()
                with patch.object(client, '_recovery_command') as download, \
                        patch.object(client, '_readback_media') as read:
                    self.assertIsNone(client._recover_pending('image', diagnostic, attempt, root / 'art.png'))
                download.assert_not_called(); read.assert_not_called()
                self.assertEqual(json.loads(diagnostic.read_text())['attempts'], [attempt])

    def test_expired_recovery_still_blocks_changed_checksum_or_receipt(self):
        for state in ('checksum', 'receipt'):
            with self.subTest(state=state):
                root, diagnostic, attempt, result, asset = self.saved_local_work('image', receipt_only=state == 'receipt')
                if state == 'checksum':
                    asset.write_bytes(b'changed-original')
                else:
                    path = root / 'flow_image_attempt_1.result.json'
                    saved = json.loads(path.read_text()); saved['profile'] = 'other'; path.write_text(json.dumps(saved))
                with self.assertRaises(FlowCommandError) as error:
                    FlowMediaClient()._recover_pending('image', diagnostic, attempt, root / 'art.png')
                self.assertEqual(error.exception.category,
                                 'original_asset_changed' if state == 'checksum' else 'request_identity_unverified')

    def test_earlier_attempt_receipt_cannot_displace_latest_attempt(self):
        root, diagnostic, first, result, asset = self.saved_local_work('image', receipt_only=True)
        latest = first | {'number': 2}
        saved = json.loads(diagnostic.read_text()); saved.update(attempts=[first, latest], original_sha256=None)
        diagnostic.write_text(json.dumps(saved))
        (root / 'flow_image_attempt_2.submit').write_bytes((root / 'flow_image_attempt_1.submit').read_bytes())
        client = FlowMediaClient()
        with patch.dict(os.environ, {'FLOW_API_FALLBACK_ENABLED': 'false'}), \
                patch.object(client, '_generate_image') as generate, self.assertRaises(FlowCommandError) as error:
            client.generate_image({}, root / 'generated_art.png')
        self.assertEqual(error.exception.category, 'request_identity_unverified')
        generate.assert_not_called()
        self.assertTrue(asset.is_file())

    def test_api_reservation_precedes_expired_local_flow_result(self):
        root, diagnostic, attempt, result, asset = self.saved_local_work('image')
        saved = json.loads(diagnostic.read_text()); saved['api_reserved'] = True
        diagnostic.write_text(json.dumps(saved))
        client = FlowMediaClient()
        with patch.object(client, '_recover_pending') as recover, \
                patch.object(client, '_generate_image') as generate, self.assertRaises(FlowCommandError) as error:
            client.generate_image({}, root / 'generated_art.png')
        self.assertEqual(error.exception.submission_state, 'api_attempted')
        recover.assert_not_called(); generate.assert_not_called()

    def test_saved_receipt_is_promoted_after_crash_without_remote_work(self):
        for stage in ('image', 'video'):
            with self.subTest(stage=stage):
                root, diagnostic, attempt, result, asset = self.saved_local_work(stage, receipt_only=stage == 'image')
                target = root / ('generated_art.png' if stage == 'image' else 'generated_video.mp4')
                client = FlowMediaClient()
                with patch.object(client, '_generation_seconds', return_value=0), \
                        patch.object(client, '_run_json', side_effect=AssertionError('Submission forbidden')), \
                        patch.object(client, '_readback_media', side_effect=AssertionError('Readback forbidden')), \
                        patch.object(client, '_probe_video', return_value=(1080, 1920, 8, True)), \
                        patch('flow_media_client.run_bounded', side_effect=AssertionError('Download/upscale forbidden')):
                    if stage == 'image':
                        client.generate_image({}, target)
                    else:
                        client.generate_video('original', root / 'input_art.png', target)
                self.assertTrue(target.is_file())
                self.assertEqual(json.loads(diagnostic.read_text())['attempts'], [attempt])

    def test_file_disappearing_during_handoff_cannot_reopen_remote_recovery(self):
        for stage in ('image', 'video'):
            for exhausted in (False, True):
                with self.subTest(stage=stage, exhausted=exhausted):
                    root, diagnostic, attempt, result, asset = self.saved_local_work(stage, exhausted=exhausted)
                    if exhausted:
                        attempt['recovery_deadline'] = 10**12
                    client = FlowMediaClient()
                    with patch.object(client, '_probe_video', return_value=(1080, 1920, 8, True)):
                        recovered = client._recover_pending(stage, diagnostic, attempt, root / 'generated.png')
                    self.assertIsNotNone(recovered)
                    asset.unlink()
                    with patch('flow_media_client.subprocess.run') as run, \
                            patch('flow_media_client.subprocess.Popen') as spawn, self.assertRaises(FlowCommandError):
                        if stage == 'image':
                            client._generate_image({}, root / 'generated_art.png', recovered)
                        else:
                            client._generate_video('original', root / 'input_art.png', root / 'generated_video.mp4', recovered)
                    run.assert_not_called(); spawn.assert_not_called()

    def test_conflicting_receipt_and_result_block_local_reuse(self):
        root, diagnostic, attempt, result, asset = self.saved_local_work('image', receipt_only=True)
        saved = json.loads(diagnostic.read_text())
        saved['result'] = result | {'images': [result['images'][0] | {'media_name': 'different'}]}
        diagnostic.write_text(json.dumps(saved))
        with self.assertRaises(FlowCommandError) as error:
            FlowMediaClient()._recover_pending('image', diagnostic, attempt, root / 'art.png')
        self.assertEqual(error.exception.category, 'request_identity_unverified')

    def test_local_reuse_rejects_unowned_or_malformed_paths(self):
        for state in ('outside', 'symlink', 'malformed'):
            with self.subTest(state=state):
                root, diagnostic, attempt, result, asset = self.saved_local_work('image')
                outside = self.save_image({}, self.root / 'outside.png')
                saved = json.loads(diagnostic.read_text())
                if state == 'symlink':
                    asset.unlink(); asset.symlink_to(outside)
                else:
                    saved['result']['images'][0]['local_path'] = str(outside) if state == 'outside' else 7
                    diagnostic.write_text(json.dumps(saved))
                with self.assertRaises(FlowCommandError) as error:
                    FlowMediaClient()._recover_pending('image', diagnostic, attempt, root / 'art.png')
                self.assertEqual(error.exception.category, 'request_identity_unverified')

    def test_missing_or_damaged_expired_asset_cannot_enable_replacement(self):
        for state in ('missing', 'damaged'):
            with self.subTest(state=state):
                root, diagnostic, attempt, result, asset = self.saved_local_work('image')
                saved = json.loads(diagnostic.read_text()); saved.pop('original_sha256'); diagnostic.write_text(json.dumps(saved))
                asset.unlink() if state == 'missing' else asset.write_bytes(b'damaged')
                client = FlowMediaClient()
                target = root / 'generated_art.png'
                def replace(request, output, recovered):
                    self.assertIsNone(recovered)
                    (root / 'flow_image_attempt_2.submit').write_bytes((root / 'flow_image_attempt_1.submit').read_bytes())
                    self.save_image({}, output)
                with patch.object(client, '_generate_image', side_effect=replace) as generate, \
                        patch.object(client, '_recovery_command', side_effect=AssertionError('Expired download forbidden')), \
                        patch.object(client, '_readback_media', side_effect=AssertionError('Expired readback forbidden')), \
                        patch.object(client, '_notify_transition'):
                    with self.assertRaises(FlowCommandError):
                        client.generate_image({}, target)
                generate.assert_not_called()
                attempts = json.loads(diagnostic.read_text())['attempts']
                self.assertEqual([a['number'] for a in attempts], [1])
                self.assertEqual(attempts[0]['recovery_deadline'], attempt['recovery_deadline'])

    def test_short_window_skips_flow_for_api_then_stops_all_generation(self):
        self.freeze()
        api = Mock()
        api.generate_from_json.side_effect = self.save_image
        with patch.object(FlowMediaClient, '_generation_seconds', return_value=1600), \
                patch.object(FlowMediaClient, '_generate_image') as flow, \
                patch('flow_media_client.GoogleImageClient', return_value=api):
            FlowMediaClient().generate_image({}, self.root / 'generated_art.png')
        flow.assert_not_called()
        api.generate_from_json.assert_called_once()
        (self.root / 'generated_art.png').unlink()
        with patch.object(FlowMediaClient, '_generation_seconds', return_value=0), \
                patch('flow_media_client.GoogleImageClient') as create:
            with self.assertRaises(FlowCommandError):
                FlowMediaClient().generate_image({}, self.root / 'generated_art.png')
        create.assert_not_called()

    def test_policy_rejection_does_not_replace_or_call_api(self):
        self.freeze()
        with patch.object(FlowMediaClient, '_generate_image', side_effect=FlowCommandError(
                'image', 'provider_rejected', detail='SAFETY policy rejection')) as flow, \
                patch.object(FlowMediaClient, '_recover_pending') as recover, \
                patch('flow_media_client.GoogleImageClient') as api:
            with self.assertRaises(FlowCommandError):
                FlowMediaClient().generate_image({}, self.root / 'generated_art.png')
        flow.assert_called_once()
        recover.assert_not_called()
        api.assert_not_called()

    def test_two_pre_click_auth_failures_exhaust_free_retries(self):
        self.freeze()
        with patch.object(FlowMediaClient, '_generate_image', side_effect=FlowCommandError(
                'image', 'auth_required', submission_state='not_attempted')) as flow, \
                patch.dict(os.environ, {'FLOW_API_FALLBACK_ENABLED': 'false'}), \
                patch('flow_media_client.GoogleImageClient') as api:
            with self.assertRaises(FlowCommandError) as error:
                FlowMediaClient().generate_image({}, self.root / 'generated_art.png')
        self.assertEqual(error.exception.category, 'attempts_exhausted')
        self.assertEqual(flow.call_count, 2); api.assert_not_called()

    def test_wrong_request_cannot_use_an_unrelated_frozen_manifest(self):
        self.freeze()
        with patch.object(FlowMediaClient, '_generate_image') as flow:
            with self.assertRaises(FlowCommandError):
                FlowMediaClient().generate_image({'different': 'prompt'}, self.root / 'generated_art.png')
        flow.assert_not_called()

    def test_resume_path_skips_lookups_and_prompts_before_media(self):
        from pipeline import WHOOPPipeline, PipelineStageError
        self.freeze()
        pipeline = WHOOPPipeline.__new__(WHOOPPipeline)
        pipeline.output_dir = self.root
        pipeline.mode, pipeline.post_to_instagram = 'automatic', False
        pipeline.media_mode, pipeline.run_token = 'local_test', 'test'
        with patch.dict(os.environ, {'MEDIA_GENERATION_PROVIDER': 'flow', 'STATE_ZERO_PRIVATE_ROOT':str(self.root)}), \
                patch.object(pipeline, '_claim_daily_run_or_exit'), \
                patch.object(pipeline, '_ensure_owner_runtime_dirs'), \
                patch.object(pipeline, '_stop_heartbeat_thread'), \
                patch.object(pipeline, '_cleanup_non_authoritative_daily_state'), \
                patch('pipeline._setup_global_exception_handler'), \
                patch.object(pipeline, '_handle_runtime_stage_error', return_value=True), \
                patch.object(pipeline, 'step_1_validate'), patch.object(pipeline,'_is_terminal_rescue_run',return_value=False), \
                patch.object(pipeline, '_revalidate_whoop_checkpoint'), \
                patch.object(pipeline, 'step_2_3_lookups') as lookups, \
                patch.object(pipeline, 'step_4_6_prompts') as prompts, \
                patch.object(pipeline, 'step_7_generate_image', side_effect=PipelineStageError('stop', 'test stop')) as image:
            pipeline.run()
        lookups.assert_not_called()
        prompts.assert_not_called()
        image.assert_called_once()

    def test_attempt_failure_verdict_survives_crash_before_summary_write(self):
        self.freeze()
        target = self.root / 'generated_art.png'
        client = FlowMediaClient()
        def policy(*args):
            raise FlowCommandError('image', 'provider_rejected', detail='SAFETY rejection')
        original = client._write_diagnostics
        def crash(path, data):
            if set(data) == {'failure'}:
                raise KeyboardInterrupt
            return original(path, data)
        with patch.object(client, '_generate_image', side_effect=policy), \
                patch.object(client, '_write_diagnostics', side_effect=crash):
            with self.assertRaises(KeyboardInterrupt):
                client.generate_image({}, target)
        with patch.object(client, '_generate_image') as flow, \
                patch.object(client, '_recover_pending') as recover, \
                patch('flow_media_client.GoogleImageClient') as api:
            with self.assertRaises(FlowCommandError):
                client.generate_image({}, target)
        flow.assert_not_called()
        recover.assert_not_called()
        api.assert_not_called()

    def test_provider_failure_reasons_block_even_when_generic_error_is_retryable(self):
        import subprocess
        for reasons in (['SAFETY'], ['RECAPTCHA_FAILED'], ['QUOTA', 'PUBLIC_ERROR_UNSAFE_CONTENT']):
            with self.subTest(reasons=reasons):
                payload = {'status': 'error', 'failure_reasons': reasons,
                           'error': {'class': 'ServiceError', 'detail': 'Unavailable', 'retryable': True}}
                with patch('flow_media_client.run_bounded', return_value=subprocess.CompletedProcess(
                        ['gflow'], 1, json.dumps(payload), '')):
                    with self.assertRaises(FlowCommandError) as caught:
                        FlowMediaClient._run_json(['gflow', 'image', 'test'], 10)
                self.assertTrue(FlowMediaClient._stops_replacement(caught.exception))
                self.assertIn('provider reason', caught.exception.detail)

    def test_no_marker_retry_cap_survives_later_invocations(self):
        self.freeze()
        with patch.object(FlowMediaClient, '_generate_image', side_effect=FlowCommandError(
                'image', 'pre_submit_timeout', submission_state='not_attempted')) as flow, \
                patch.dict(os.environ, {'FLOW_API_FALLBACK_ENABLED': 'false'}), \
                patch('flow_media_client.GoogleImageClient') as api:
            for _ in range(3):
                with self.assertRaises(FlowCommandError) as error:
                    FlowMediaClient().generate_image({}, self.root / 'generated_art.png')
                self.assertEqual(error.exception.category, 'attempts_exhausted')
        self.assertEqual(flow.call_count, 2); api.assert_not_called()
        saved = json.loads((self.root / 'flow_image_diagnostics.json').read_text())
        self.assertEqual(len(saved['attempts']), 2)
        self.assertNotIn('submit_attempted', saved['attempts'][0])

    def block_image(self, *args, category='blocked_before_submission'):
        (self.root / 'flow_image_attempt_1.submit').write_text(json.dumps({
            'state': 'blocked_before_submission', 'reason': 'Requested aspect differs',
        }))
        raise FlowCommandError('image', category, submission_state='blocked_before_submission')

    def test_nano3_guard_block_with_lost_cli_reply_defers_to_final_slot_api(self):
        self.freeze()
        target = self.root / 'generated_art.png'
        with patch('flow_media_client.FLOW_IMAGE_LABEL', 'Nano Banana 3'), \
                patch.object(FlowMediaClient, '_generate_image',
                             side_effect=lambda *args: self.block_image(category='pre_submit_timeout')) as flow, \
                patch.object(FlowMediaClient, '_omni_final_slot', side_effect=[False, True]), \
                patch('flow_media_client.GoogleImageClient') as api, \
                patch('notifier.safe_notify_status', return_value=True):
            api.return_value.generate_from_json.side_effect = self.save_image
            with self.assertRaisesRegex(FlowCommandError, 'awaiting_final_slot'):
                FlowMediaClient().generate_image({}, target)
            api.assert_not_called()
            self.assertEqual(FlowMediaClient().generate_image({}, target), target)
        flow.assert_called_once()
        api.return_value.generate_from_json.assert_called_once()
        saved = FlowMediaClient._read_diagnostics(self.root / 'flow_image_diagnostics.json')
        self.assertEqual(saved['provider'], 'google_api')

    def test_image_guard_block_preserves_frozen_inputs_and_alerts_once(self):
        self.freeze()
        target = self.root / 'generated_art.png'
        with patch.object(FlowMediaClient, '_generate_image', side_effect=self.block_image) as flow, \
                patch.object(FlowMediaClient, '_omni_final_slot', side_effect=[False] * 4 + [True]), \
                patch('flow_media_client.GoogleImageClient') as api, \
                patch('notifier.safe_notify_status', return_value=True) as notice:
            api.return_value.generate_from_json.side_effect = self.save_image
            for _ in range(4):
                with self.assertRaisesRegex(FlowCommandError, 'awaiting_final_slot'):
                    FlowMediaClient().generate_image({}, target)
                self.assertIsNone(FlowMediaClient._pending_submission(self.root))
                self.assertTrue(FlowMediaClient.validate_inputs(self.root))
                api.assert_not_called()
            self.assertEqual(FlowMediaClient().generate_image({}, target), target)
        flow.assert_called_once()
        self.assertEqual(len(list(self.root.glob('flow_image_attempt_*.submit'))), 1)
        api.return_value.generate_from_json.assert_called_once()
        saved = FlowMediaClient._read_diagnostics(self.root / 'flow_image_diagnostics.json')
        self.assertEqual(saved['provider'], 'google_api')
        self.assertEqual(saved['fallback_reason'], 'blocked_before_submission')
        self.assertEqual(saved['notification_events']['FLOW_IMAGE_SETTINGS_BLOCKED']['channel'], 'telegram')
        self.assertEqual(sum(call.args[1] == 'FLOW_IMAGE_SETTINGS_BLOCKED' for call in notice.call_args_list), 1)

    def test_exact_recovery_settings_mismatch_defers_once_until_13(self):
        self.freeze()
        client = FlowMediaClient()
        target = self.root / 'generated_art.png'
        now = [datetime(2026, 10, 23, 10)]

        def submit(*args):
            self.image_marker()
            raise FlowCommandError('image', 'post_submit_error', submission_state='forwarded')

        worker = {'status': 'image_settings_mismatch', 'error_class': 'ReadbackImageSettingsMismatch',
                  'worker': {'processes': {'cleanup_verified': True}}}
        with patch.object(client, '_generate_image', side_effect=submit) as flow, \
                patch.object(client, '_recovery_command', return_value=(3, worker)) as recovery, \
                patch('utils.get_pipeline_now', side_effect=lambda: now[0]), \
                patch('flow_media_client.GoogleImageClient') as api, \
                patch('notifier.safe_notify_status', return_value=True) as notice:
            for now[0] in (datetime(2026, 10, 23, 10), datetime(2026, 10, 23, 12, 30)):
                with self.assertRaisesRegex(FlowCommandError, 'awaiting_final_slot'):
                    client.generate_image({}, target)
                api.assert_not_called()
            now[0] = datetime(2026, 10, 23, 13)
            api.return_value.generate_from_json.side_effect = self.save_image
            self.assertEqual(client.generate_image({}, target), target)
        flow.assert_called_once()
        recovery.assert_called_once()
        api.return_value.generate_from_json.assert_called_once()
        saved = client._read_diagnostics(self.root / 'flow_image_diagnostics.json')
        self.assertEqual(saved['fallback_reason'], 'recovered_image_settings_mismatch')
        self.assertEqual(sum(c.args[1] == 'FLOW_IMAGE_READBACK_SETTINGS_MISMATCH' for c in notice.call_args_list), 1)

    def test_alternate_submit_recovers_exact_nb3_without_second_submit(self):
        self._replay_nb3(alternate=True)

    def test_bare_marker_recovers_exact_nb3_without_second_submit(self):
        self._replay_nb3(alternate=False)

    def _replay_nb3(self, alternate):
        import asyncio
        import time
        import flow_readback as read
        from tests.test_flow_readback import listing, PROJECT, MEDIA

        os.environ.update(FLOW_IMAGE_MODEL='nano3', FLOW_PREFLIGHT_PROJECT_ID=PROJECT)
        self.freeze()
        target = self.root / 'generated_art.png'
        marker = self.root / 'flow_image_attempt_1.submit'
        context = marker.with_suffix('.context.json')
        diagnostic = self.root / 'flow_image_diagnostics.json'
        client = FlowMediaClient()
        def submit(command, timeout, path):
            self.assertEqual(path, marker)
            marker.write_bytes(b'submit_attempted\n')
            os.utime(marker,(1000.42,1000.42))
            saved = client._read_diagnostics(diagnostic)
            if alternate:
                marker.write_text(json.dumps(dict(state='forwarded_unverified', rpc='Z9cAtf', attempted_at=1000.42,
                    expected_model='BELUGA_THINKING_MED', selected_model='Nano Banana 3', request_hash=saved['request_hash'])))
            context.write_text(json.dumps(dict(version=1, attempt=1, project_id=PROJECT, profile='shadow',
                request_hash=saved['request_hash'], baseline=[], baseline_deadline=1026,
                frozen_inputs_sha256=hashlib.sha256((self.root/'flow_inputs.json').read_bytes()).hexdigest(),
                observer={'events': [{'event':'routing_active','at':1000.4},
                                     {'event':'routing_removed','at':1181}]})))
            raise FlowCommandError('image', 'post_submit_error', error_class='WireFormatError',
                                   detail='submitted_request_uncertain')
        calls = []
        def worker(command, timeout):
            mode = command[command.index('--mode')+1]
            calls.append(mode)
            saved = client._read_diagnostics(diagnostic)
            result = asyncio.run(read.recover_context(Mock(), context, PROJECT, saved['request_hash'],
                time.time()+2, Path(command[5]), mode=mode, candidate=saved.get('retrieval',{}).get('candidate')))
            return (0, {'candidate':result} if mode=='search' else {'status':'downloaded','result':result})
        async def download(_, image, path):
            Image.new('RGB', image.dimensions).save(path)
        payload = listing(model=38, fields=19, dimensions=(1752,2336), prompt='{}')
        payload[2][0][5] = [[1001, 0]]
        with patch.multiple(read, FLOW_IMAGE_LABEL='Nano Banana 3', FLOW_IMAGE_ENUM='BELUGA_THINKING_MED', FLOW_IMAGE_WIRE='BELUGA_THINKING_MED',
                            FLOW_IMAGE_LISTING_CODE=38), \
                patch.multiple('flow_media_client', FLOW_IMAGE_ENUM='BELUGA_THINKING_MED',
                    FLOW_IMAGE_LABEL='Nano Banana 3', FLOW_IMAGE_WIRE='BELUGA_THINKING_MED', FLOW_IMAGE_ALIAS='nano3'), \
                patch.object(read, 'snapshot', return_value=read.decode_listing(payload, PROJECT)), \
                patch.object(read, 'download_image', side_effect=download), \
                patch.object(client,'_recovery_command',side_effect=worker), \
                patch.object(client,'_run_json',side_effect=submit) as cli, \
                patch('flow_media_client.GoogleImageClient.generate_from_json') as api:
            self.assertEqual(client.generate_image({}, target), target)
            self.assertEqual(FlowMediaClient().generate_image({}, target), target)
        cli.assert_called_once()
        api.assert_not_called()
        self.assertEqual(calls, ['search','retrieve'])
        if alternate:
            self.assertEqual(json.loads(marker.read_text())['state'], 'forwarded_unverified')
        else:
            self.assertEqual(marker.read_bytes(), b'submit_attempted\n')
        self.assertEqual(client._read_diagnostics(diagnostic)['result']['images'][0]['media_name'], MEDIA)
        self.assertIsNone(client._pending_submission(self.root))

    def test_uncertain_image_never_resubmits_and_reserves_final_api_once(self):
        self.freeze()
        target = self.root / 'generated_art.png'
        def submit(*args):
            (self.root/'flow_image_attempt_1.submit').write_bytes(b'submit_attempted\n')
            raise FlowCommandError('image', 'post_submit_error', error_class='WireFormatError')
        with patch.object(FlowMediaClient, '_generate_image', side_effect=submit) as flow, \
                patch('flow_media_client.GoogleImageClient') as api, patch('notifier.safe_notify_status',return_value=True):
            api.return_value.generate_from_json.side_effect = self.save_image
            for minute in (0,30):
                with patch('utils.get_pipeline_now',return_value=datetime(2026,12,12,12,minute)), \
                        self.assertRaisesRegex(FlowCommandError,'awaiting_final_slot'):
                    FlowMediaClient().generate_image({},target)
            api.assert_not_called()
            with patch('utils.get_pipeline_now',return_value=datetime(2026,12,12,13)):
                FlowMediaClient().generate_image({},target)
                FlowMediaClient().generate_image({},target)
            api.return_value.generate_from_json.assert_called_once()
            flow.assert_called_once()

    def test_corrupt_child_marker_cannot_veto_final_api_or_reopen_flow(self):
        self.freeze()
        target = self.root / 'generated_art.png'
        def submit(*args):
            (self.root/'flow_image_attempt_1.submit').write_bytes(b'{broken')
            raise FlowCommandError('image','post_submit_error')
        with patch.object(FlowMediaClient, '_generate_image', side_effect=submit) as flow, \
                patch('flow_media_client.GoogleImageClient') as api, patch('notifier.safe_notify_status', return_value=True):
            with self.assertRaises(FlowCommandError):
                FlowMediaClient().generate_image({},target)
            with patch('utils.get_pipeline_now',return_value=datetime(2026,12,12,14)), \
                    patch.dict(os.environ,{'PIPELINE_TERMINAL_RESCUE_RUN':'true'}), self.assertRaises(FlowCommandError):
                FlowMediaClient().generate_image({},target)
            api.assert_not_called()
            with patch('utils.get_pipeline_now',return_value=datetime(2026,12,12,13)):
                api.return_value.generate_from_json.side_effect = TimeoutError()
                with self.assertRaises(TimeoutError):
                    FlowMediaClient().generate_image({},target)
                with self.assertRaises(FlowCommandError):
                    FlowMediaClient().generate_image({},target)
            api.return_value.generate_from_json.assert_called_once()
            flow.assert_called_once()

    def test_final_search_cannot_consume_image_and_video_api_budget(self):
        self.freeze()
        clock = [1000.]
        def submit(*args):
            self.image_marker()
            raise FlowCommandError('image', 'post_submit_error')
        def search(command, timeout):
            self.assertLessEqual(timeout,210)
            clock[0] += timeout
            return -1, {'error_class':'RecoveryWorkerTimeout'}
        client = FlowMediaClient()
        with patch('utils.get_pipeline_now',return_value=datetime(2026,12,12,13)), \
                patch('flow_media_client.time.time',side_effect=lambda:clock[0]), \
                patch.object(client,'_generation_seconds',side_effect=lambda:2800-clock[0]), \
                patch.object(client,'_generate_image',side_effect=submit) as flow, \
                patch.object(client,'_recovery_command',side_effect=search) as worker, \
                patch('flow_media_client.GoogleImageClient') as api:
            api.return_value.generate_from_json.side_effect = self.save_image
            target = self.root/'generated_art.png'
            with patch.object(client,'_generation_seconds',return_value=7200), \
                    patch('utils.get_pipeline_now',return_value=datetime(2026,12,12,12,30)), \
                    patch.object(client,'_recover_pending',return_value=None), self.assertRaises(FlowCommandError):
                client.generate_image({},target)
            client.generate_image({},target)
            self.assertGreaterEqual(client._generation_seconds(),1560)
            worker.assert_called_once()
            api.return_value.generate_from_json.assert_called_once()
            flow.assert_called_once()

    def test_identity_conflict_stops_flow_but_allows_one_final_api(self):
        self.freeze()
        client = FlowMediaClient()
        target = self.root / 'generated_art.png'

        def submit(*args):
            self.image_marker()
            raise FlowCommandError('image', 'post_submit_error', submission_state='forwarded')

        worker = {'status': 'identity_unverified', 'error_class': 'ReadbackIdentityError'}
        with patch.object(client, '_generate_image', side_effect=submit) as flow, \
                patch.object(client, '_recovery_command', return_value=(3, worker)), \
                patch('utils.get_pipeline_now', return_value=datetime(2026, 10, 23, 13)), \
                patch('flow_media_client.GoogleImageClient') as api, \
                patch('notifier.safe_notify_status') as notice:
            api.return_value.generate_from_json.side_effect = self.save_image
            client.generate_image({}, target)
            client.generate_image({}, target)
        flow.assert_called_once()
        api.return_value.generate_from_json.assert_called_once()
        self.assertEqual(sum(call.args[1]=='FLOW_IMAGE_API_FALLBACK' for call in notice.call_args_list), 1)

    def test_unobserved_video_identity_failure_uses_final_api_once_and_never_at_rescue(self):
        self.freeze()
        art = self.save_image({}, self.root/'generated_art.png')
        target = self.root/'generated_video.mp4'
        marker = self.root/'flow_video_attempt_1.submit'
        def submit(*args):
            marker.write_bytes(b'submit_attempted\n')
            marker.with_suffix('.context.json').write_text('{}')
            raise FlowCommandError('video', 'post_submit_error', error_class='WireFormatError')
        worker = {'status':'identity_unverified', 'error_class':'ReadbackIdentityError'}
        with patch.object(FlowMediaClient, '_generate_video', side_effect=submit) as flow, \
                patch.object(FlowMediaClient, '_recovery_command', return_value=(3, worker)), \
                patch.object(FlowMediaClient, '_probe_video', return_value=(1080,1920,8,True)), \
                patch('flow_media_client.GoogleVideoClient') as api, patch('notifier.safe_notify_status',return_value=True):
            with patch('utils.get_pipeline_now',return_value=datetime(2026,12,12,12,30)), self.assertRaises(FlowCommandError):
                FlowMediaClient().generate_video('original',art,target)
            api.assert_not_called()
            with patch('utils.get_pipeline_now',return_value=datetime(2026,12,12,13)):
                api.return_value.generate_from_image.side_effect = TimeoutError()
                with self.assertRaises(TimeoutError):
                    FlowMediaClient().generate_video('original',art,target)
            with patch('utils.get_pipeline_now',return_value=datetime(2026,12,12,14)), \
                    patch.dict(os.environ,{'PIPELINE_TERMINAL_RESCUE_RUN':'true'}), self.assertRaises(FlowCommandError):
                FlowMediaClient().generate_video('original',art,target)
            api.return_value.resume_operation.assert_not_called()
            with patch('utils.get_pipeline_now',return_value=datetime(2026,12,12,13,1)):
                api.return_value.resume_operation.side_effect = lambda path:path.write_bytes(b'video')
                self.assertEqual(FlowMediaClient().generate_video('original',art,target),target)
            api.return_value.generate_from_image.assert_called_once()
            api.return_value.resume_operation.assert_called_once()
            flow.assert_called_once()
            self.assertEqual(marker.read_bytes(),b'submit_attempted\n')

    def test_video_guard_block_defers_and_reuses_flow_image_for_api(self):
        from flow_readback import identity_hash

        self.freeze()
        art = self.root / 'generated_art.png'
        target = self.root / 'generated_video.mp4'
        with patch.object(FlowMediaClient, '_generate_image',
                          side_effect=lambda request, output, recovered: self.save_image(request, output)):
            self.assertEqual(FlowMediaClient().generate_image({}, art), art)

        def block_video(*args):
            marker = self.root / 'flow_video_attempt_1.submit'
            context = {'version': 1, 'request_hash': 'request', 'profile': 'shadow', 'project_id': 'project',
                       'baseline': [], 'seed': 1, 'prompt_hash': 'prompt', 'model': 'macaron_cookie_i2v_8s',
                       'aspect': 'portrait', 'count': 1, 'attempt': 1, 'frozen_inputs_sha256': 'frozen',
                       'kind': 'video', 'source_hash': 'source', 'frame_id': 'frame', 'duration': 8,
                       'wire_verified': False}
            marker.with_suffix('.context.json').write_text(json.dumps(context))
            marker.write_text(json.dumps({'state': 'blocked_before_submission', 'reason': 'video_request_settings_mismatch',
                                          'readback_hash': identity_hash(context)}))
            raise FlowCommandError('video', 'blocked_before_submission', submission_state='blocked_before_submission')

        with patch.object(FlowMediaClient, '_generate_video', side_effect=block_video) as flow, \
                patch.object(FlowMediaClient, '_omni_final_slot', side_effect=[False, True]), \
                patch.object(FlowMediaClient, '_probe_video', return_value=(1080, 1920, 8, True)), \
                patch('flow_media_client.GoogleVideoClient') as api, \
                patch('notifier.safe_notify_status', return_value=True):
            api.return_value.generate_from_image.side_effect = lambda prompt, image, path: path.write_bytes(b'video')
            with self.assertRaisesRegex(FlowCommandError, 'awaiting_final_slot'):
                FlowMediaClient().generate_video('original', art, target)
            api.assert_not_called()
            self.assertEqual(FlowMediaClient().generate_video('original', art, target), target)
        flow.assert_called_once()
        api.return_value.generate_from_image.assert_called_once_with('original', art, self.root / '.generated_video.api.mp4')

    def test_fresh_final_slot_guard_block_uses_api_in_same_call(self):
        self.freeze()
        target = self.root / 'generated_art.png'
        with patch.object(FlowMediaClient, '_generate_image', side_effect=self.block_image) as flow, \
                patch.object(FlowMediaClient, '_omni_final_slot', return_value=True), \
                patch('flow_media_client.GoogleImageClient') as api, \
                patch('notifier.safe_notify_status', return_value=True):
            api.return_value.generate_from_json.side_effect = self.save_image
            self.assertEqual(FlowMediaClient().generate_image({}, target), target)
        flow.assert_called_once()
        api.return_value.generate_from_json.assert_called_once()

    def test_terminal_rescue_after_guard_block_stays_local_only(self):
        import time

        self.freeze()
        target = self.root / 'generated_art.png'
        client = FlowMediaClient()
        with patch.object(FlowMediaClient, '_generate_image', side_effect=self.block_image) as flow, \
                patch('flow_media_client.GoogleImageClient') as api, \
                patch('notifier.safe_notify_status', return_value=True):
            with self.assertRaisesRegex(FlowCommandError, 'awaiting_final_slot'):
                client.generate_image({}, target)
            with patch.dict(os.environ, {'PIPELINE_TERMINAL_RESCUE_RUN': 'true',
                                         'STATE_ZERO_LOCAL_ONLY_DEADLINE': str(time.time() + 60)}), \
                    patch('utils.get_pipeline_now', return_value=datetime(2026, 12, 11, 14)):
                self.assertFalse(client.local_pair_available(self.root))
                with self.assertRaisesRegex(FlowCommandError, 'local_completion_unavailable'):
                    client.generate_image({}, target)
        flow.assert_called_once()
        api.assert_not_called()

    def test_blocked_reason_skips_bad_markers_and_sanitizes_reason(self):
        (self.root / 'flow_image_attempt_1.submit').write_text('submit_attempted\n')
        (self.root / 'flow_image_attempt_2.submit').write_text('{invalid')
        marker = self.root / 'flow_image_attempt_3.submit'
        marker.write_text(json.dumps({'state': 'blocked_before_submission'}))
        self.assertEqual(FlowMediaClient._blocked_reason(self.root, 'image'), 'settings mismatch')
        marker.write_text(json.dumps({'state': 'blocked_before_submission',
                                      'reason': 'Bearer fixture-secret ' + 'mismatch ' * 20}))
        reason = FlowMediaClient._blocked_reason(self.root, 'image')
        self.assertEqual(len(reason), 120)
        self.assertTrue(reason.startswith('[redacted] mismatch'))
        self.assertNotIn('fixture-secret', reason)

    def test_guard_block_alert_mentions_emergency_when_paid_fallback_is_disabled(self):
        with patch.dict(os.environ, {'FLOW_API_FALLBACK_ENABLED': 'false'}):
            self.freeze()
            with patch.object(FlowMediaClient, '_generate_image', side_effect=self.block_image) as flow, \
                    patch.object(FlowMediaClient, '_omni_final_slot', return_value=True), \
                    patch('flow_media_client.GoogleImageClient') as api, \
                    patch('notifier.safe_notify_status', return_value=True) as notice:
                with self.assertRaisesRegex(FlowCommandError, 'attempts_exhausted'):
                    FlowMediaClient().generate_image({}, self.root / 'generated_art.png')
        flow.assert_called_once()
        api.assert_not_called()
        notice.assert_called_once()
        self.assertIn('emergency reel', notice.call_args.args[2])

    @patch.object(FlowMediaClient, '_omni_final_slot', return_value=True)
    def test_video_budget_and_start_frame_identity_survive_later_invocation(self, _final_slot):
        self.freeze()
        art = self.save_image({}, self.root / 'generated_art.png')
        target = self.root / 'generated_video.mp4'
        before = art.read_bytes()
        api = Mock()
        api.generate_from_image.side_effect = lambda prompt, image, path: path.write_bytes(b'validated video')
        with patch.object(FlowMediaClient, '_generate_video', side_effect=FlowCommandError('video', 'generation_failed', retryable=True)) as flow, \
                patch.object(FlowMediaClient, '_recover_pending', return_value=None), \
                patch.object(FlowMediaClient, '_probe_video', return_value=(1080, 1920, 8, True)), \
                patch('flow_media_client.GoogleVideoClient', return_value=api):
            FlowMediaClient().generate_video('original', art, target)
            FlowMediaClient().generate_video('original', art, target)
            Image.new('RGB', (768, 1024), 'red').save(art)
            with self.assertRaises(FlowCommandError):
                FlowMediaClient().generate_video('original', art, target)
        self.assertEqual(flow.call_count, 2)
        api.generate_from_image.assert_called_once()
        self.assertNotEqual(art.read_bytes(), before)
        self.assertEqual((self.root / 'video_prompt.txt').read_text(), 'original')

    def test_catalog_operation_without_exact_context_cannot_recover_other_media(self):
        diagnostic = self.root / 'flow_image_diagnostics.json'
        attempt = {'number': 1, 'catalog_position': 0, 'catalog_operation_id': 'unrelated'}
        diagnostic.write_text(json.dumps({'record_version':2, 'attempts': [attempt]}))
        client = FlowMediaClient()
        with patch.object(client, '_readback_media') as browser:
            self.assertIsNone(client._recover_pending('image', diagnostic, attempt, self.root / 'art.png'))
        browser.assert_not_called()

    def test_selected_api_bytes_survive_crash_during_atomic_promotion(self):
        self.freeze()
        target = self.root / 'generated_art.png'
        candidate = self.save_image({}, self.root / '.generated_art.api.png')
        client = FlowMediaClient()
        def crash(*args):
            self.image_marker()
            raise KeyboardInterrupt
        with patch.object(client, '_generate_image', side_effect=crash):
            with self.assertRaises(KeyboardInterrupt):
                client.generate_image({}, target)
        diagnostic = self.root / 'flow_image_diagnostics.json'
        replace = Path.replace
        def fail_promotion(path, destination):
            if path == candidate:
                raise KeyboardInterrupt
            return replace(path, destination)
        with patch.object(Path, 'replace', autospec=True, side_effect=fail_promotion):
            with self.assertRaises(KeyboardInterrupt):
                client._finish_daily('image', target, diagnostic, 'google_api', candidate)
        saved = json.loads(diagnostic.read_text())
        self.assertEqual(saved['selected_sha256'], hashlib.sha256(candidate.read_bytes()).hexdigest())
        with patch.object(client, '_generate_image') as flow, patch('flow_media_client.GoogleImageClient') as api:
            client.generate_image({}, target)
        flow.assert_not_called()
        api.assert_not_called()
        self.assertTrue(target.is_file())

    def ui_block(self):
        return FlowCommandError('image', 'pre_submit_ui_blocked', error_class='UiSelectorDriftError',
                                submission_state='not_attempted')

    def test_popup_block_waits_for_next_slot_and_never_uses_up_retries_or_api(self):
        self.freeze()
        with patch.object(FlowMediaClient, '_generate_image', side_effect=self.ui_block()) as flow, \
                patch('flow_media_client.GoogleImageClient') as api, \
                patch('notifier.safe_notify_status', return_value=True) as notice:
            for _ in range(5):  # Every morning slot meets the same popup.
                with self.assertRaises(FlowCommandError) as error:
                    FlowMediaClient().generate_image({}, self.root / 'generated_art.png')
                self.assertEqual(error.exception.category, 'pre_submit_ui_blocked')
        self.assertEqual(flow.call_count, 5)  # One try per slot, no same-run repeat.
        api.assert_not_called()
        self.assertEqual([c.args[1] for c in notice.call_args_list], ['FLOW_IMAGE_UI_BLOCKED'])
        saved = json.loads((self.root / 'flow_image_diagnostics.json').read_text())
        self.assertEqual(saved.get('attempts', []), [])  # Attempt history and its caps stay untouched.
        self.assertEqual(saved['ui_blocks'], 5)
        self.assertIsNone(saved['pending_attempt'])

    def test_popup_block_then_success_logs_the_recovering_try(self):
        self.freeze()
        target = self.root / 'generated_art.png'
        outcomes = [self.ui_block(), self.ui_block(), None]
        def generate(request, output, recovered=None):
            outcome = outcomes.pop(0)
            if outcome:
                raise outcome
            return self.save_image(request, output)
        with patch.object(FlowMediaClient, '_generate_image', side_effect=generate), \
                patch('flow_media_client.GoogleImageClient') as api, \
                patch('notifier.safe_notify_status', return_value=True) as notice, \
                patch('builtins.print') as printed:
            for _ in range(2):
                with self.assertRaises(FlowCommandError):
                    FlowMediaClient().generate_image({}, target)
            self.assertEqual(FlowMediaClient().generate_image({}, target), target)
        api.assert_not_called()
        lines = [str(c.args[0]) for c in printed.call_args_list if c.args]
        self.assertTrue(any(l.startswith('FLOW_IMAGE_UI_BLOCKED_1:') for l in lines))
        self.assertTrue(any(l.startswith('FLOW_IMAGE_UI_BLOCKED_2:') for l in lines))
        self.assertIn('FLOW_IMAGE_UI_BLOCK_CLEARED: Flow image: succeeded after 2 popup block(s).', lines)
        self.assertEqual([c.args[1] for c in notice.call_args_list],
                         ['FLOW_IMAGE_UI_BLOCKED', 'FLOW_IMAGE_UI_BLOCK_CLEARED'])

    def test_popup_covering_a_control_is_classified_separately_from_real_selector_drift(self):
        def cli_error(detail):
            payload = {'status': 'error', 'error': {'class': 'UiSelectorDriftError', 'detail': detail}}
            result = Mock(returncode=1, stdout=json.dumps(payload))
            with patch('flow_media_client.run_bounded', return_value=result):
                with self.assertRaises(FlowCommandError) as error:
                    FlowMediaClient._run_json(['gflow', 'image', 't2i', 'x', '--json'], 60)
            return error.exception.category
        self.assertEqual(cli_error('migrated host: .settings-trigger-button did not accept a click within 5000 ms '
                                   '— it is covered by div.cdk-overlay-backdrop.cdk-overlay-backdrop-showing (host=migrated)'),
                         'pre_submit_ui_blocked')
        self.assertEqual(cli_error('migrated host: .settings-trigger-button not found'), 'pre_submit_unknown')

    def test_unknown_cli_error_classification_preserves_submission_and_named_failures(self):
        marker = self.root / 'flow_image_attempt_1.submit'
        diagnostics = self.root / 'flow_image_diagnostics.json'
        command = ['gflow', 'image', 't2i', 'x', '--json']
        for name, error, extra, marked, expected in (
            ('unknown', {'class': 'UnexpectedError'}, {}, False, 'pre_submit_unknown'),
            ('no JSON', None, {}, False, 'pre_submit_unknown'),
            ('marked', {'class': 'UnexpectedError'}, {}, True, 'post_submit_error'),
            ('media ID', {'class': 'UnexpectedError'}, {'media_id': 'media'}, False, 'post_submit_error'),
            ('selector', {'class': 'UiSelectorDriftError', 'detail': 'settings not found'}, {}, False, 'pre_submit_unknown'),
            ('selector after click', {'class': 'UiSelectorDriftError'}, {}, True, 'post_submit_error'),
            ('model', {'class': 'ConfigurationError', 'detail': 'expected_model_not_offered:'}, {}, False, 'pre_submit_unknown'),
            ('credits', {'class': 'InsufficientCreditsError'}, {}, False, 'credits_exhausted'),
            ('auth', {'class': 'AuthExpiredError'}, {}, False, 'auth_required'),
            ('retryable', {'class': 'SomeNamedError', 'retryable': True}, {}, False, 'pre_submit_transient'),
        ):
            with self.subTest(name=name):
                marker.unlink(missing_ok=True)
                if marked:
                    self.image_marker()
                stdout = 'not JSON' if error is None else json.dumps({'status': 'fail', 'error': error, **extra})
                with patch('flow_media_client.run_bounded', return_value=Mock(returncode=1, stdout=stdout)), \
                        patch.object(FlowMediaClient, '_notify_transition') as notify:
                    with self.assertRaises(FlowCommandError) as caught:
                        FlowMediaClient._run_json(command, 60, marker)
                self.assertEqual(caught.exception.category, expected)
                self.assertEqual(FlowMediaClient._read_diagnostics(diagnostics)['last_cli_error']['incident'], '')
                if name == 'model':
                    self.assertEqual(notify.call_args.args[1], 'FLOW_IMAGE_MODEL_CHANGED')
                else:
                    notify.assert_not_called()

    def test_unknown_cli_incident_only_records_safe_reference(self):
        marker = self.root / 'flow_image_attempt_1.submit'
        diagnostics = self.root / 'flow_image_diagnostics.json'
        with patch.dict(os.environ, {'GFLOW_CLI_HOME': str(self.root)}):
            for reference, expected in (
                ({'path': str(self.root / 'incidents/2026-12-05/incident-1')}, 'incidents/2026-12-05/incident-1'),
                ({'id': 'incident-1'}, 'incident-1'),
                ({'path': '../../etc/passwd'}, ''),
                ({'path': 'https://example.invalid/value'}, ''),
                ({'path': str(self.root / 'other/incident-1')}, ''),
            ):
                with self.subTest(reference=reference):
                    stdout = json.dumps({'status': 'fail', 'error': {'class': 'UnexpectedError', 'incident': reference}})
                    with patch('flow_media_client.run_bounded', return_value=Mock(returncode=1, stdout=stdout)):
                        with self.assertRaises(FlowCommandError):
                            FlowMediaClient._run_json(['gflow', 'image', 't2i', 'x', '--json'], 60, marker)
                    self.assertEqual(FlowMediaClient._read_diagnostics(diagnostics)['last_cli_error']['incident'], expected)

    def test_popup_then_unknown_then_success_replays_december_fifth(self):
        self.freeze()
        target = self.root / 'generated_art.png'
        diagnostics = self.root / 'flow_image_diagnostics.json'
        unknown = FlowCommandError('image', 'pre_submit_unknown', error_class='UnexpectedError',
                                   submission_state='not_attempted',
                                   detail='Traceback https://example.invalid/secret prolonged private prompt text')
        outcomes = iter((self.ui_block(), unknown, None))

        def generate(request, output, recovered=None):
            outcome = next(outcomes)
            if outcome:
                if outcome is unknown:
                    FlowMediaClient._write_diagnostics(diagnostics, {'last_cli_error': {'incident': 'incidents/day/incident-1'}})
                raise outcome
            return self.save_image(request, output)

        with patch.object(FlowMediaClient, '_generate_image', side_effect=generate) as flow, \
                patch('flow_media_client.GoogleImageClient') as api, \
                patch('notifier.safe_notify_status', return_value=True) as notice:
            for _ in range(2):
                with self.assertRaises(FlowCommandError):
                    FlowMediaClient().generate_image({}, target)
            saved = FlowMediaClient._read_diagnostics(diagnostics)
            self.assertIsNone(saved.get('failure'))  # Reservations already clear the field to null.
            self.assertNotIn('api_reserved', saved)
            self.assertEqual(saved['last_unknown_error']['incident'], 'incidents/day/incident-1')
            self.assertEqual(FlowMediaClient().generate_image({}, target), target)
        self.assertEqual(flow.call_count, 3)
        self.assertEqual(len(FlowMediaClient._read_diagnostics(diagnostics)['attempts']), 1)
        self.assertTrue(target.is_file())
        api.assert_not_called()
        self.assertEqual([call.args[1] for call in notice.call_args_list], [
            'FLOW_IMAGE_UI_BLOCKED', 'FLOW_IMAGE_UNKNOWN_ERROR',
            'FLOW_IMAGE_UI_BLOCK_CLEARED', 'FLOW_IMAGE_UNKNOWN_ERROR_CLEARED'])
        self.assertEqual(notice.call_args_list[1].args[2], 'Flow image: UnexpectedError (incident incident-1)')
        for sent in notice.call_args_list:
            for private in ('Traceback', 'https://', 'prolonged private prompt text'):
                self.assertNotIn(private, sent.args[2])

    def test_unknown_image_errors_defer_every_slot_and_leave_rescue_eligible(self):
        self.freeze()
        diagnostic = self.root / 'flow_image_diagnostics.json'
        unknown = FlowCommandError('image', 'pre_submit_unknown')
        with patch.object(FlowMediaClient, '_generate_image', side_effect=unknown) as flow, \
                patch('flow_media_client.GoogleImageClient') as api, \
                patch('notifier.safe_notify_status', return_value=True) as notice:
            for hour, minute in ((10, 0), (10, 30), (11, 0), (11, 30), (12, 0)):
                with patch('utils.get_pipeline_now', return_value=datetime(2026, 12, 5, hour, minute)):
                    with self.assertRaisesRegex(FlowCommandError, 'pre_submit_unknown'):
                        FlowMediaClient().generate_image({}, self.root / 'generated_art.png')
                self.assertNotIn('api_reserved', FlowMediaClient._read_diagnostics(diagnostic))
        self.assertEqual(flow.call_count, 5)
        api.assert_not_called()
        notice.assert_called_once()
        self.assertEqual(notice.call_args.args[1], 'FLOW_IMAGE_UNKNOWN_ERROR')
        saved = FlowMediaClient._read_diagnostics(diagnostic)
        self.assertEqual(saved.get('attempts', []), [])
        self.assertEqual(saved['unknown_errors'], 5)
        self.assertIsNone(saved['pending_attempt'])
        self.assertFalse(FlowMediaClient().local_pair_available(self.root))

    def test_pre_submit_drift_all_morning_still_allows_final_slot_api_image(self):
        self.freeze()
        target = self.root / 'generated_art.png'
        diagnostics = self.root / 'flow_image_diagnostics.json'
        payload = json.dumps({'status': 'fail', 'error': {
            'class': 'UiSelectorDriftError', 'detail': 'image aspect menu did not open'}})

        def save_api_result(request, output):
            self.assertIs(FlowMediaClient._read_diagnostics(diagnostics)['api_reserved'], True)
            self.save_image(request, output)

        with patch('flow_media_client.run_bounded', return_value=Mock(returncode=1, stdout=payload)) as flow, \
                patch('flow_media_client.GoogleImageClient') as api, \
                patch('notifier.safe_notify_status', return_value=True):
            api.return_value.generate_from_json.side_effect = save_api_result
            for hour in (10, 11, 12):
                for minute in (0, 30):
                    with patch('utils.get_pipeline_now', return_value=datetime(2026, 12, 7, hour, minute)):
                        with self.assertRaisesRegex(FlowCommandError, 'pre_submit_unknown'):
                            FlowMediaClient().generate_image({}, target)
                    api.assert_not_called()
            with patch('utils.get_pipeline_now', return_value=datetime(2026, 12, 7, 13)), \
                    patch.object(FlowMediaClient, '_generation_seconds', return_value=1800):
                self.assertEqual(FlowMediaClient().generate_image({}, target), target)
        self.assertEqual(flow.call_count, 6)
        api.return_value.generate_from_json.assert_called_once()
        saved = FlowMediaClient._read_diagnostics(diagnostics)
        self.assertEqual(saved.get('attempts', []), [])
        self.assertEqual(saved['unknown_errors'], 6)
        self.assertEqual(saved['provider'], 'google_api')

    def test_unknown_video_error_defers_without_consuming_an_attempt(self):
        self.freeze()
        art = self.save_image({}, self.root / 'generated_art.png')
        with patch.object(FlowMediaClient, '_generate_video', side_effect=FlowCommandError('video', 'pre_submit_unknown')) as flow, \
                patch('flow_media_client.GoogleVideoClient') as api, \
                patch('notifier.safe_notify_status', return_value=True) as notice:
            with self.assertRaisesRegex(FlowCommandError, 'pre_submit_unknown'):
                FlowMediaClient().generate_video('original', art, self.root / 'generated_video.mp4')
        flow.assert_called_once()
        api.assert_not_called()
        self.assertEqual(notice.call_args.args[1], 'FLOW_VIDEO_UNKNOWN_ERROR')
        saved = FlowMediaClient._read_diagnostics(self.root / 'flow_video_diagnostics.json')
        self.assertEqual(saved.get('attempts', []), [])
        self.assertEqual(saved['unknown_errors'], 1)
        self.assertIsNone(saved['pending_attempt'])

    def test_emergency_rescue_survives_notification_exception(self):
        from pipeline import WHOOPPipeline, PipelineStageError
        pipeline = WHOOPPipeline.__new__(WHOOPPipeline)
        pipeline.run_date = '2026-10-17'
        pipeline.post_to_instagram, pipeline.in_emergency_fallback = True, False
        notifier = Mock()
        notifier.notify_warning.side_effect = RuntimeError('Telegram unavailable')
        with patch.dict(os.environ, {'EMERGENCY_FALLBACK_ENABLED': 'true'}), \
                patch.object(pipeline, '_is_terminal_rescue_run', return_value=True), \
                patch.object(pipeline, '_run_emergency_fallback', return_value=True) as rescue, \
                patch('pipeline.get_notifier', return_value=notifier):
            self.assertTrue(pipeline._handle_runtime_stage_error(PipelineStageError('Flow', 'failed', fallback_eligible=True)))
        rescue.assert_called_once()
