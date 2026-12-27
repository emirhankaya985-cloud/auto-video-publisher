import json
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from googleapiclient.errors import ResumableUploadError
import youtube_main_bridge as bridge


class ExistingBridgeSafetyFixtures(unittest.TestCase):
    def setUp(self):
        mocks = [
            patch.object(bridge, 'growth_receipt_for', side_effect=lambda item, caption: {
                'title': Path(item['name']).stem.replace('_', ' ')[:100]}),
            patch.object(bridge, 'growth_entry_authorized', return_value=True),
            patch.object(bridge, 'growth_media_verified', return_value=True),
        ]
        for mock in mocks:
            mock.start()
            self.addCleanup(mock.stop)


class BridgeTests(ExistingBridgeSafetyFixtures):
    def test_route_allowlist_and_source_deduplication(self):
        item = {'route': 'tarladaki', 'id': 'file1'}
        self.assertEqual(len(list(bridge.selected([item, item, {'route': 'film'}]))), 1)
        self.assertEqual(list(bridge.selected([dict(item, resume_container_id='123')])), [])

    def test_gonle_selected_for_same_source_and_id_verified(self):
        with tempfile.TemporaryDirectory() as temp:
            state, plan = Path(temp) / 'state.json', Path(temp) / 'plan.json'
            state.write_text('{}')
            plan.write_text(json.dumps([{
                'route': 'gonle', 'id': 'file-1', 'name': 'sample.mp4',
                'captions': {'facebook': 'Owner-approved caption'},
            }]))
            expected = 'UCvSvo5WghuXqsjwLRmIz22g'
            with patch.object(bridge, 'STATE', state), patch.object(bridge, 'PLAN', plan), \
                 patch.dict(os.environ, {'GITHUB_RUN_ID': '721', 'TOKEN_GONLE_DUSEN_JSON': 'test-only'}, clear=True), \
                 patch.object(bridge, 'check_channel', return_value={'status': 'verified', 'channel_id': expected}) as check:
                bridge.prepare()
            check.assert_called_once_with('gonle_dusen')
            entry = json.loads(state.read_text())['youtube_entries']['gonle:file-1']
            self.assertEqual(entry['channel_id'], expected)
            self.assertEqual(entry['status'], 'intent')
            self.assertEqual(entry['source_id'], 'file-1')

    def test_missing_gonle_secret_held_no_intent_or_upload(self):
        with tempfile.TemporaryDirectory() as temp:
            state, plan = Path(temp) / 'state.json', Path(temp) / 'plan.json'
            state.write_text('{}')
            plan.write_text(json.dumps([{
                'route': 'gonle', 'id': 'file-1', 'name': 'sample.mp4',
                'captions': {'facebook': 'caption'},
            }]))
            with patch.object(bridge, 'STATE', state), patch.object(bridge, 'PLAN', plan), \
                 patch.dict(os.environ, {'GITHUB_RUN_ID': '721'}, clear=True), \
                 patch.object(bridge, 'check_channel') as check, \
                 patch.object(bridge, 'record_error') as record:
                bridge.prepare()
            saved = json.loads(state.read_text())
            self.assertFalse(saved['youtube_entries'])
            self.assertEqual(saved['youtube_prepare_errors'], ['gonle: missing_secret'])
            check.assert_not_called()
            record.assert_called_once_with('youtube_prepare', 'missing_secret', route='gonle', platform='youtube')

    @staticmethod
    def forbidden_ledger(route="tarladaki", count=4):
        return {f"{route}:source{i}": {
            "route": route, "status": "uncertain", "post_id": None,
            "upload_error": {"http_status": 403, "reasons": ["forbidden"],
                             "unrecognized_reason": False},
        } for i in range(count)}

    def test_three_distinct_insert_forbidden_open_permission_circuit(self):
        rows = self.forbidden_ledger()
        self.assertTrue(bridge.repeated_youtube_insert_forbidden(rows, "tarladaki"))
        self.assertFalse(bridge.repeated_youtube_insert_forbidden(rows, "penguen"))
        self.assertFalse(bridge.repeated_youtube_insert_forbidden(
            self.forbidden_ledger(count=2), "tarladaki"))
        other = dict(rows)
        other["tarladaki:doneafter"] = {"route": "tarladaki", "status": "done",
                                       "post_id": "abcdefghijk"}
        self.assertFalse(bridge.repeated_youtube_insert_forbidden(other, "tarladaki"))
        unknown = dict(rows)
        unknown["tarladaki:unknown"] = {"route": "tarladaki", "status": "uncertain"}
        self.assertFalse(bridge.repeated_youtube_insert_forbidden(unknown, "tarladaki"))

    def test_forbidden_circuit_blocks_new_intents_without_provider_calls(self):
        old_ledger = self.forbidden_ledger()
        sources = [{'route': 'tarladaki', 'id': f'new{i}', 'name': f'{i}.mp4',
                    'captions': {'facebook': f'original caption {i}'}}
                   for i in (1, 2)]
        with tempfile.TemporaryDirectory() as folder:
            state, plan = Path(folder) / 'state.json', Path(folder) / 'plan.json'
            state.write_text(json.dumps({'youtube_entries': old_ledger}))
            plan.write_text(json.dumps(sources))
            with patch.object(bridge, "STATE", state), patch.object(bridge, "PLAN", plan), \
                 patch.dict(os.environ, {"GITHUB_RUN_ID": "300",
                                        "TOKEN_CHANNEL1_JSON": "opaque"}, clear=True), \
                 patch.object(bridge, "check_channel") as check:
                bridge.prepare()
            saved = json.loads(state.read_text())
            self.assertEqual(saved['youtube_entries'], old_ledger)
            self.assertEqual(saved['youtube_prepare_holds'], ['tarladaki'])
            self.assertEqual(saved['youtube_prepare_errors'], [])
            check.assert_not_called()

    def test_owner_reauthorization_release_id_is_one_shot_even_if_flag_persists(self):
        with tempfile.TemporaryDirectory() as folder:
            state, plan = Path(folder) / 'state.json', Path(folder) / 'plan.json'
            state.write_text(json.dumps({'youtube_entries': self.forbidden_ledger()}))
            plan.write_text(json.dumps([
                {'route': 'tarladaki', 'id': f'fresh{i}', 'name': f'fresh{i}.mp4',
                 'captions': {'facebook': 'original'}} for i in (1, 2)]))
            expected = bridge.ROUTES['tarladaki'][2]
            env = {"GITHUB_RUN_ID": "300", "TOKEN_CHANNEL1_JSON": "opaque",
                   "YOUTUBE_FORBIDDEN_RELEASE_ID": "reauth-20261107"}
            with patch.object(bridge, "STATE", state), patch.object(bridge, "PLAN", plan), \
                 patch.dict(os.environ, env, clear=True), \
                 patch.object(bridge, "check_channel", return_value={
                     "status": "verified", "channel_id": expected}) as check:
                bridge.prepare()
                first = json.loads(state.read_text())
                self.assertIn("tarladaki:fresh1", first['youtube_entries'])
                self.assertNotIn("tarladaki:fresh2", first['youtube_entries'])
                self.assertEqual(first['youtube_prepare_holds'], ['tarladaki'])
                self.assertEqual(first['youtube_forbidden_release_ids']['tarladaki'],
                                 'reauth-20261107')
                check.assert_called_once()
                bridge.prepare()
                again = json.loads(state.read_text())
                self.assertEqual(again['youtube_entries'], first['youtube_entries'])
                self.assertEqual(again['youtube_prepare_holds'], ['tarladaki'])
                self.assertEqual(check.call_count, 1)
            self.assertFalse(bridge.authorize_single_recheck({}, 'tarladaki', 'true'))

    def test_no_upload_without_archived_intent(self):
        with patch.dict(os.environ, {'YOUTUBE_PUBLISHING_ENABLED': 'true'}, clear=True):
            with self.assertRaisesRegex(RuntimeError, 'archived'):
                bridge.publish()

    def test_prior_attempt_intent_cannot_upload_on_rerun(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / 'state.json'
            state.write_text(json.dumps({'youtube_entries': {'x': {'status': 'intent', 'run_id': '1', 'attempt': '1'}}}))
            with patch.object(bridge, 'STATE', state), patch.dict(os.environ, {
                'YOUTUBE_PUBLISHING_ENABLED': 'true', 'YOUTUBE_INTENT_ARCHIVED': 'true',
                'GITHUB_RUN_ID': '1', 'GITHUB_RUN_ATTEMPT': '2'}, clear=True), patch.object(bridge, 'check_channel') as check:
                bridge.publish()
                check.assert_not_called()

    def test_identity_checked_before_new_intent(self):
        with tempfile.TemporaryDirectory() as temp:
            state, plan = Path(temp) / 'state.json', Path(temp) / 'plan.json'
            state.write_text('{}')
            plan.write_text(json.dumps([{'route': 'tarladaki', 'id': 'file1', 'name': 'video.mp4', 'captions': {'facebook': 'caption'}}]))
            with patch.object(bridge, 'STATE', state), patch.object(bridge, 'PLAN', plan), \
                 patch.dict(os.environ, {'GITHUB_RUN_ID': '1', 'TOKEN_CHANNEL1_JSON': 'secret'}, clear=True), \
                 patch.object(bridge, 'check_channel', return_value={'status': 'verified', 'channel_id': 'WRONG'}), \
                 patch.object(bridge, 'record_error') as record:
                bridge.prepare()
            saved = json.loads(state.read_text())
            self.assertEqual(saved['youtube_entries'], {})
            self.assertEqual(saved['youtube_prepare_errors'], ['tarladaki: identity_unverified'])
            record.assert_called_once_with('youtube_prepare', 'credentials_or_permissions',
                                           route='tarladaki', platform='youtube')

    def test_bad_channel_identity_does_not_block_other_verified_channel(self):
        with tempfile.TemporaryDirectory() as temp:
            state, plan = Path(temp) / 'state.json', Path(temp) / 'plan.json'
            state.write_text('{}')
            plan.write_text(json.dumps([
                {'route': 'daily_laugh', 'id': 'badSource', 'name': 'bad.mp4',
                 'captions': {'facebook': 'Not publishable without identity'}},
                {'route': 'gonle', 'id': 'goodSource', 'name': 'good.mp4',
                 'captions': {'facebook': 'Authorized caption'}},
            ]))
            expected = bridge.ROUTES['gonle'][2]
            def verify(route):
                if route == 'daily_laugh':
                    return {'status': 'wrong_channel', 'channel_id': 'other'}
                if route == 'gonle_dusen':
                    return {'status': 'verified', 'channel_id': expected}
                raise AssertionError('unexpected route')
            with patch.object(bridge, 'STATE', state), patch.object(bridge, 'PLAN', plan), \
                 patch.dict(os.environ, {'GITHUB_RUN_ID': '1', 'TOKEN_DAILY_LAUGH_LAB_JSON': 'secret',
                                         'TOKEN_GONLE_DUSEN_JSON': 'secret'}, clear=True), \
                 patch.object(bridge, 'check_channel', side_effect=verify), \
                 patch.object(bridge, 'record_error') as record:
                bridge.prepare()
            saved = json.loads(state.read_text())
            self.assertNotIn('daily_laugh:badSource', saved['youtube_entries'])
            self.assertEqual(saved['youtube_entries']['gonle:goodSource']['status'], 'intent')
            self.assertEqual(saved['youtube_prepare_errors'], ['daily_laugh: identity_unverified'])
            record.assert_called_once_with('youtube_prepare', 'credentials_or_permissions',
                                           route='daily_laugh', platform='youtube')

    def test_channel_identity_probe_exception_is_held_without_replay(self):
        with tempfile.TemporaryDirectory() as temp:
            state, plan = Path(temp) / 'state.json', Path(temp) / 'plan.json'
            state.write_text('{}')
            plan.write_text(json.dumps([{'route': 'daily_laugh', 'id': 'source',
                                         'name': 'video.mp4', 'captions': {'facebook': 'caption'}}]))
            with patch.object(bridge, 'STATE', state), patch.object(bridge, 'PLAN', plan), \
                 patch.dict(os.environ, {'GITHUB_RUN_ID': '1',
                                         'TOKEN_DAILY_LAUGH_LAB_JSON': 'secret'}, clear=True), \
                 patch.object(bridge, 'check_channel', side_effect=RuntimeError('PRIVATE-TOKEN')), \
                 patch.object(bridge, 'record_error'):
                bridge.prepare()
            saved = json.loads(state.read_text())
            self.assertFalse(saved['youtube_entries'])
            self.assertEqual(saved['youtube_prepare_errors'], ['daily_laugh: identity_unverified'])
            self.assertNotIn('PRIVATE', json.dumps(saved))

    def test_existing_title_blocks_duplicate_upload(self):
        youtube = Mock()
        youtube.channels().list().execute.return_value = {'items': [{'id': 'expected', 'contentDetails': {'relatedPlaylists': {'uploads': 'pl'}}}]}
        youtube.playlistItems().list().execute.return_value = {'items': [{'snippet': {'title': 'Same title'}}]}
        with self.assertRaisesRegex(RuntimeError, 'reconciliation'):
            bridge.previous_upload(youtube, 'expected', '[source]', 'Same title')

    def test_accepted_id_saved_before_verification_and_never_reuploaded(self):
        expected = bridge.ROUTES['tarladaki'][2]
        post = 'abcdefghijk'
        entry = {'status': 'intent', 'run_id': '1', 'attempt': '1', 'route': 'tarladaki',
                 'source_id': 'source', 'channel_id': expected, 'title': 'title', 'caption': 'caption'}
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / 'state.json'
            state.write_text(json.dumps({'youtube_entries': {'tarladaki:source': entry}}))
            youtube = Mock()
            def fail_read(**kwargs):
                saved = json.loads(state.read_text())['youtube_entries']['tarladaki:source']
                self.assertEqual((saved['status'], saved['post_id']), ('accepted', post))
                raise RuntimeError('temporary GET failure')
            youtube.videos().list().execute.side_effect = fail_read
            with patch.object(bridge, 'STATE', state), patch.dict(os.environ, {
                'YOUTUBE_PUBLISHING_ENABLED':'true','YOUTUBE_INTENT_ARCHIVED':'true',
                'GITHUB_RUN_ID':'1','TOKEN_CHANNEL1_JSON':'{}'}, clear=True), \
                patch.object(bridge, 'check_channel', return_value={'status':'verified','channel_id':expected}), \
                patch.object(bridge.Credentials, 'from_authorized_user_info'), \
                patch.object(bridge, 'build', return_value=youtube), \
                patch.object(bridge, 'previous_upload', return_value=None), \
                patch.object(bridge, 'download', return_value=Path(tmp)/'video.mp4'), \
                patch.object(bridge, 'verify_source_video'), \
                patch.object(bridge, 'record_error'), \
                patch.object(bridge, 'upload_video', return_value=post) as upload:
                with self.assertRaises(SystemExit):
                    bridge.publish()
                with self.assertRaises(SystemExit):
                    bridge.publish()
                upload.assert_called_once()

    def test_normal_processing_is_pending_and_wrong_identity_is_failure(self):
        youtube = Mock()
        entry = {'post_id':'abcdefghijk','route':'tarladaki','status':'accepted'}
        youtube.videos().list().execute.return_value = {'items':[{'id':'abcdefghijk',
            'snippet':{'channelId':'expected'},'status':{'privacyStatus':'public','uploadStatus':'uploaded'}}]}
        bridge.verify_saved_upload(youtube, entry, 'expected')
        self.assertEqual(entry['status'], 'accepted')
        youtube.videos().list().execute.return_value['items'][0]['id'] = 'wrong-video'
        with self.assertRaisesRegex(RuntimeError, 'identity'):
            bridge.verify_saved_upload(youtube, entry, 'expected')

    def test_terminal_provider_result_keeps_id_and_holds_without_reupload(self):
        for status in ('failed', 'rejected', 'deleted'):
            youtube = Mock()
            entry = {'post_id': 'abcdefghijk', 'route': 'tarladaki', 'status': 'accepted'}
            youtube.videos().list().execute.return_value = {'items': [{
                'id': entry['post_id'], 'snippet': {'channelId': 'expected'},
                'status': {'privacyStatus': 'public', 'uploadStatus': status}}]}
            with self.assertRaisesRegex(RuntimeError, 'terminal'):
                bridge.verify_saved_upload(youtube, entry, 'expected')
            self.assertEqual(entry['status'], 'held')
            self.assertEqual(entry['post_id'], 'abcdefghijk')
            self.assertEqual(entry['verification_status'], 'upload_' + status)
            youtube.videos().insert.assert_not_called()

    def test_missing_saved_video_is_neither_done_nor_permission_to_reupload(self):
        youtube = Mock()
        youtube.videos().list().execute.return_value = {'items': []}
        entry = {'post_id': 'abcdefghijk', 'route': 'tarladaki', 'status': 'accepted'}
        with self.assertRaisesRegex(RuntimeError, 'unavailable'):
            bridge.verify_saved_upload(youtube, entry, 'expected')
        self.assertEqual(entry['status'], 'held')
        self.assertEqual(entry['verification_status'], 'video_unavailable')
        youtube.videos().insert.assert_not_called()

    def test_malformed_saved_video_response_remains_a_failure_without_reclassification(self):
        youtube = Mock()
        youtube.videos().list().execute.return_value = {}
        entry = {'post_id': 'abcdefghijk', 'route': 'tarladaki', 'status': 'accepted'}
        with self.assertRaisesRegex(RuntimeError, 'identity'):
            bridge.verify_saved_upload(youtube, entry, 'expected')
        self.assertEqual(entry['status'], 'accepted')

    def test_unavailable_id_rechecked_without_reupload_or_repeated_error_and_can_recover(self):
        expected = bridge.ROUTES['tarladaki'][2]
        entry = {'status': 'accepted', 'route': 'tarladaki', 'post_id': 'abcdefghijk',
                 'channel_id': expected}
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)/'state.json'
            state.write_text(json.dumps({'youtube_entries': {'tarladaki:source': entry}}))
            youtube = Mock()
            youtube.videos().list().execute.return_value = {'items': []}
            with patch.object(bridge, 'STATE', state), patch.dict(os.environ, {
                'YOUTUBE_PUBLISHING_ENABLED': 'true', 'YOUTUBE_INTENT_ARCHIVED': 'true',
                'GITHUB_RUN_ID': '1', 'TOKEN_CHANNEL1_JSON': '{}'}, clear=True), \
                patch.object(bridge, 'check_channel', return_value={'status':'verified','channel_id':expected}), \
                patch.object(bridge.Credentials, 'from_authorized_user_info'), \
                patch.object(bridge, 'build', return_value=youtube), \
                patch.object(bridge, 'record_error') as journal, \
                patch.object(bridge, 'upload_video') as upload:
                with self.assertRaises(SystemExit):
                    bridge.publish()
                bridge.publish()
                journal.assert_called_once()
                youtube.videos().list().execute.return_value = {'items': [{
                    'id':'abcdefghijk', 'snippet':{'channelId':expected},
                    'status':{'privacyStatus':'public','uploadStatus':'uploaded'}}]}
                bridge.publish()
                self.assertEqual(json.loads(state.read_text())['youtube_entries']['tarladaki:source']['status'], 'accepted')
                youtube.videos().list().execute.return_value = {'items': [{
                    'id':'abcdefghijk', 'snippet':{'channelId':expected},
                    'status':{'privacyStatus':'public','uploadStatus':'processed'}}]}
                bridge.publish()
                self.assertEqual(json.loads(state.read_text())['youtube_entries']['tarladaki:source']['status'], 'done')
                upload.assert_not_called()



class UploadErrorEvidenceTests(ExistingBridgeSafetyFixtures):
    @staticmethod
    def error(content, status=403):
        return ResumableUploadError(Mock(status=status, reason='PRIVATE-HEADER'), content,
                                    uri='https://private.invalid/?access_token=PRIVATE-TOKEN')

    @staticmethod
    def body(*reasons):
        return json.dumps({'error': {'message': 'PRIVATE-BODY', 'errors': [
            {'reason': reason, 'message': 'PRIVATE-MESSAGE', 'location': 'PRIVATE-URL'}
            for reason in reasons]}}).encode()

    def test_canonical_quota_auth_limit_reasons_only(self):
        for status, reason in ((403, 'quotaExceeded'), (401, 'authError'),
                               (403, 'uploadLimitExceeded'), (429, 'rateLimitExceeded'),
                               (500, 'backendError')):
            with self.subTest(reason=reason):
                self.assertEqual(bridge.sanitized_upload_error(self.error(self.body(reason), status)),
                                 {'http_status': status, 'reasons': [reason],
                                  'unrecognized_reason': False})

    def test_mixed_reasons_retain_only_exact_allowlist_and_flag_unknown(self):
        proof = bridge.sanitized_upload_error(self.error(self.body(
            'quotaExceeded', 'PRIVATE-TOKEN', 'quotaExceeded PRIVATE-URL',
            'authError', 'quotaExceeded', {'reason': 'forbidden'})))
        self.assertEqual(proof, {'http_status': 403, 'reasons': ['authError', 'quotaExceeded'],
                                 'unrecognized_reason': True})
        self.assertNotIn('PRIVATE', json.dumps(proof))

    def test_malformed_unknown_oversized_content_never_leaks(self):
        contents = [self.body('PRIVATE-TOKEN'), self.body('invalidCredentials'),
                    b'PRIVATE-NOT-JSON', b'\xff', b'[]',
                    b'{"error":null}', b'{"error":{"errors":{}}}',
                    b'{"error":{"errors":[]}}',
                    b'{"error":{"errors":[null,{"reason":false}]}}',
                    b' ' * bridge.UPLOAD_ERROR_CONTENT_LIMIT + self.body('quotaExceeded'),
                    '\u00e9' * bridge.UPLOAD_ERROR_CONTENT_LIMIT,
                    b'[' * 2000 + b']' * 2000, None]
        for content in contents:
            # The library constructor itself parses content; malformed values
            # are assigned afterward to exercise the diagnostic boundary.
            error = self.error(self.body('quotaExceeded'))
            error.content = content
            with self.subTest(content_type=type(content).__name__):
                proof = bridge.sanitized_upload_error(error)
                self.assertEqual(proof, {'http_status': 403, 'reasons': [],
                                         'unrecognized_reason': True})
                self.assertNotIn('PRIVATE', json.dumps(proof))

    def test_status_must_be_exact_error_integer_and_metadata_access_is_safe(self):
        for status in ('403', True, 399, 600, None):
            proof = bridge.sanitized_upload_error(self.error(self.body('quotaExceeded'), status))
            self.assertNotIn('http_status', proof)
        class UnreadableError(Exception):
            @property
            def resp(self):
                raise RuntimeError('PRIVATE-RESP')
            @property
            def content(self):
                raise RuntimeError('PRIVATE-CONTENT')
        self.assertEqual(bridge.sanitized_upload_error(UnreadableError('PRIVATE')),
                         {'reasons': [], 'unrecognized_reason': True})

    def run_failure(self, phase, error=None):
        expected = bridge.ROUTES['tarladaki'][2]
        entry = {'status': 'intent', 'run_id': '1', 'attempt': '1', 'route': 'tarladaki',
                 'source_id': 'source', 'file': 'video.mp4', 'channel_id': expected,
                 'title': 'title', 'caption': 'caption'}
        if error is None:
            error = self.error(self.body('quotaExceeded', 'PRIVATE-TOKEN'))
        if phase == 'saved_get':
            entry.update(status='accepted', post_id='abcdefghijk')
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)/'state.json'
            old = {'status': 'uncertain', 'run_id': 'old', 'route': 'tarladaki',
                   'source_id': 'old-source'}
            state.write_text(json.dumps({'youtube_entries': {
                'tarladaki:source': entry, 'tarladaki:old-source': old}}))
            output = io.StringIO()
            youtube = Mock()
            youtube.videos().list().execute.side_effect = error
            with patch.object(bridge, 'STATE', state), patch.dict(os.environ, {
                'YOUTUBE_PUBLISHING_ENABLED': 'true', 'YOUTUBE_INTENT_ARCHIVED': 'true',
                'GITHUB_RUN_ID': '1', 'TOKEN_CHANNEL1_JSON': '{}'}, clear=True), \
                patch.object(bridge, 'check_channel', side_effect=error if phase == 'identity' else None,
                             return_value={'status': 'verified', 'channel_id': expected}), \
                patch.object(bridge.Credentials, 'from_authorized_user_info'), \
                patch.object(bridge, 'build', return_value=youtube), \
                patch.object(bridge, 'previous_upload', return_value=None), \
                patch.object(bridge, 'download', side_effect=error if phase == 'download' else None,
                             return_value=Path(tmp)/'video.mp4'), \
                patch.object(bridge, 'verify_source_video'), \
                patch.object(bridge, 'record_error') as record, \
                patch.object(bridge, 'upload_video', side_effect=error if phase == 'upload' else None,
                             return_value='abcdefghijk') as upload, \
                patch('sys.stdout', output):
                with self.assertRaises(SystemExit):
                    bridge.publish()
                first = json.loads(state.read_text())['youtube_entries']['tarladaki:source']
                if phase == 'upload':
                    bridge.publish()  # uncertain is skipped even in the same run
                    with patch.dict(os.environ, {'GITHUB_RUN_ATTEMPT': '2'}):
                        bridge.publish()
                    self.assertEqual(first, json.loads(state.read_text())['youtube_entries']['tarladaki:source'])
                upload_calls = upload.call_count
                journal = str(record.call_args_list)
                self.assertEqual(json.loads(state.read_text())['youtube_entries']['tarladaki:old-source'], old)
        self.assertNotIn('PRIVATE', json.dumps(first) + output.getvalue() + journal)
        return first, output.getvalue(), upload_calls

    def test_permission_403_is_preserved_in_incident_journal_without_provider_body(self):
        import publisher_error_journal
        proof = bridge.sanitized_upload_error(self.error(self.body('forbidden')))
        err = bridge.YouTubeUploadHttpEvidence(proof)
        record = publisher_error_journal.error_event(
            'youtube_publish', 'youtube_publication_unverified',
            route='tarladaki', platform='youtube', error=err, status='uncertain')
        self.assertEqual(record['http_status'], 403)
        self.assertEqual(record['http_failure_class'], 'permission_denied')
        self.assertEqual(record['meta_stage'], 'videos.insert_resumable')
        self.assertEqual(record['outcome'], 'uncertain')
        self.assertEqual(record['retry_policy'], 'never_blindly_retry_meta_post')
        self.assertNotIn('PRIVATE', json.dumps(record))

    def test_actual_failed_upload_persists_sanitized_proof_uncertain_and_never_replays(self):
        saved, output, calls = self.run_failure('upload')
        self.assertEqual(saved['status'], 'uncertain')
        self.assertNotIn('post_id', saved)
        self.assertEqual(saved['upload_error'], {'http_status': 403, 'reasons': ['quotaExceeded'],
                                                'unrecognized_reason': True})
        summary = json.loads(output)
        self.assertEqual(summary['verification_status'], 'upload_unverified')
        self.assertEqual(summary['upload_error'], saved['upload_error'])
        self.assertEqual(calls, 1)

    def test_unknown_upload_exception_stays_uncertain_with_no_cause_or_replay(self):
        saved, output, calls = self.run_failure('upload', RuntimeError('PRIVATE-TOKEN'))
        self.assertEqual(saved['status'], 'uncertain')
        self.assertNotIn('post_id', saved)
        self.assertEqual(saved['upload_error'], {'reasons': [], 'unrecognized_reason': True})
        self.assertEqual(json.loads(output)['verification_status'], 'upload_unverified')
        self.assertEqual(calls, 1)

    def test_identity_download_and_saved_id_get_errors_are_not_upload_failures(self):
        for phase in ('identity', 'download', 'saved_get', 'new_upload_get'):
            with self.subTest(phase=phase):
                saved, output, calls = self.run_failure(phase)
                self.assertNotIn('upload_error', saved)
                self.assertNotIn('upload_error', json.loads(output))
                self.assertNotIn('upload_unverified', output)
                self.assertEqual(calls, int(phase == 'new_upload_get'))
                self.assertEqual(saved['status'], 'accepted' if phase.endswith('get') else 'intent')


class LocalPreparationGateTests(ExistingBridgeSafetyFixtures):
    def fixture(self, platforms=('instagram',)):
        route, source, filename, run = 'tarladaki', 'source278', '278.mp4', '42207238768'
        entry = {'status': 'intent', 'run_id': run, 'attempt': '1', 'route': route,
                 'source_id': source, 'file': filename, 'channel_id': bridge.ROUTES[route][2],
                 'title': '278', 'caption': 'approved caption'}
        item = {'route': route, 'id': source, 'name': filename, 'platforms': list(platforms)}
        state = {'entries': {f'{route}:{p}:{source}': {
            'route': route, 'platform': p, 'file': filename, 'run_id': run, 'status': 'ready',
            'failure': {'reason': 'source_or_cover_preparation_failed', 'safe_to_repost': True},
        } for p in platforms}, 'youtube_entries': {f'{route}:{source}': entry}}
        return state, item, entry, run

    def test_new_fanout_stays_held_before_google_or_upload_and_preserves_meta_and_old_uncertain(self):
        state, item, entry, run = self.fixture()
        state['youtube_entries']['tarladaki:old'] = {'status': 'uncertain', 'run_id': '10'}
        before = json.loads(json.dumps(state))
        with tempfile.TemporaryDirectory() as tmp:
            path, plan = Path(tmp)/'state.json', Path(tmp)/'plan.json'
            path.write_text(json.dumps(state)); plan.write_text(json.dumps([item]))
            with patch.object(bridge, 'STATE', path), patch.object(bridge, 'PLAN', plan), \
                 patch.dict(os.environ, {'YOUTUBE_PUBLISHING_ENABLED': 'true',
                     'YOUTUBE_INTENT_ARCHIVED': 'true', 'GITHUB_RUN_ID': run}, clear=True), \
                 patch.object(bridge, 'check_channel') as check, \
                 patch.object(bridge, 'build') as build, \
                 patch.object(bridge, 'download') as download, \
                 patch.object(bridge, 'upload_video') as upload:
                bridge.publish()
            saved = json.loads(path.read_text())
        result = saved['youtube_entries']['tarladaki:source278']
        self.assertEqual(result['status'], 'held')
        self.assertEqual(result['verification_status'], 'source_local_preparation_failed')
        self.assertIs(result['external_post_attempted'], False)
        self.assertEqual(result['source_local_preparation_proof'], {
            'run_id': run, 'route': 'tarladaki', 'source_id': 'source278',
            'file': '278.mp4', 'platforms': ['instagram']})
        self.assertNotIn('post_id', result)
        self.assertEqual(saved['entries'], before['entries'])
        self.assertEqual(saved['youtube_entries']['tarladaki:old'], before['youtube_entries']['tarladaki:old'])
        for mock in (check, build, download, upload): mock.assert_not_called()

    def test_all_active_platforms_must_have_exact_current_local_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = Path(tmp)/'plan.json'
            for change in ({'status': 'uncertain'}, {'status': 'done'}, {'run_id': 'old'},
                           {'file': '279.mp4'}, {'route': 'penguen'}, {'platform': 'instagram'},
                           {'post_id': '123'}, {'failure': {'reason': 'upload_failed', 'safe_to_repost': True}},
                           {'failure': {'reason': 'source_or_cover_preparation_failed', 'safe_to_repost': False}}):
                state, item, entry, run = self.fixture(('facebook', 'instagram'))
                plan.write_text(json.dumps([item]))
                state['entries']['tarladaki:facebook:source278'].update(change)
                before = json.loads(json.dumps(state))
                with patch.object(bridge, 'PLAN', plan):
                    self.assertIsNone(bridge.current_local_preparation_failure(
                        'tarladaki:source278', entry, state, run), change)
                self.assertEqual(state, before)

    def test_mismatched_youtube_binding_or_old_local_failure_does_not_create_hold(self):
        for change in ({'run_id': 'old'}, {'file': '279.mp4'}, {'source_id': 'other'},
                       {'channel_id': 'other'}, {'post_id': 'abcdefghijk'}, {'status': 'uncertain'}):
            state, item, entry, run = self.fixture()
            entry.update(change)
            with patch.object(bridge.PLAN.__class__, 'read_text') as read:
                self.assertIsNone(bridge.current_local_preparation_failure('tarladaki:source278', entry, state, run))
                read.assert_not_called()

    def test_positive_local_failure_with_unverified_plan_fails_closed(self):
        state, item, entry, run = self.fixture()
        with tempfile.TemporaryDirectory() as tmp:
            plan = Path(tmp)/'plan.json'
            for value in ({}, [], [dict(item, name='other.mp4')], [item, item],
                          [dict(item, platforms=[])], [dict(item, platforms=['youtube'])],
                          [dict(item, platforms=['instagram', 'instagram'])],
                          [dict(item, resume_container_id='123')]):
                plan.write_text(json.dumps(value))
                with patch.object(bridge, 'PLAN', plan), self.assertRaisesRegex(RuntimeError, 'plan unverified'):
                    bridge.current_local_preparation_failure('tarladaki:source278', entry, state, run)

    def test_saved_id_reconciliation_remains_get_only_without_needing_current_plan(self):
        state, item, entry, run = self.fixture()
        entry.update(status='accepted', post_id='abcdefghijk')
        youtube = Mock()
        youtube.videos().list().execute.return_value = {'items': [{
            'id': 'abcdefghijk', 'snippet': {'channelId': entry['channel_id']},
            'status': {'privacyStatus': 'public', 'uploadStatus': 'processed'}}]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'state.json'; path.write_text(json.dumps(state))
            with patch.object(bridge, 'STATE', path), patch.object(bridge, 'PLAN', Path(tmp)/'absent'), \
                 patch.dict(os.environ, {'YOUTUBE_PUBLISHING_ENABLED': 'true', 'YOUTUBE_INTENT_ARCHIVED': 'true',
                     'GITHUB_RUN_ID': run, 'TOKEN_CHANNEL1_JSON': '{}'}, clear=True), \
                 patch.object(bridge, 'check_channel', return_value={'status': 'verified', 'channel_id': entry['channel_id']}), \
                 patch.object(bridge.Credentials, 'from_authorized_user_info'), \
                 patch.object(bridge, 'build', return_value=youtube), \
                 patch.object(bridge, 'upload_video') as upload:
                bridge.publish()
            self.assertEqual(json.loads(path.read_text())['youtube_entries']['tarladaki:source278']['status'], 'done')
        upload.assert_not_called()
        youtube.videos().insert.assert_not_called()


if __name__ == '__main__':
    unittest.main()
