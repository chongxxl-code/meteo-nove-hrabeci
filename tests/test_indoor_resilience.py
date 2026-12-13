"""Offline regression tests: every EMOS operation is mocked; no production account."""
import copy
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import collect_indoor_emos as c
import emos_resilience as transport
import indoor_state as state
import run_indoor_session as session
import send_critical_push as push

NOW = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)
SECRETS = {name: 'isolated-test-value' for name in ('EMOS_USERNAME', 'EMOS_PASSWORD', 'EMOS_APP_ID', 'EMOS_APP_SECRET', 'EMOS_BMP_KEY', 'EMOS_CERT_SHA256')}


def sample(now=NOW):
    stamp = state.iso(now)
    return ({'schema_version': 2, 'latest_indoor_c': 7.0, 'measured_at': stamp, 'fetched_at': stamp},
            {'schema_version': 2, 'ok': True, 'last_attempt_at': stamp, 'last_success_at': stamp,
             'device': {'state': 'online', 'checked_at': stamp}})


class TransportTests(unittest.TestCase):
    def test_http_503_retries_without_login(self):
        op = Mock(side_effect=[urllib.error.HTTPError('https://test.invalid', 503, 'unavailable', {}, None), {'success': True}])
        sleep = Mock()
        self.assertTrue(transport.read_with_retry(op, sleep=sleep, jitter=lambda *_: .5)['success'])
        sleep.assert_called_once_with(2.5)
        self.assertEqual(op.call_count, 2)

    def test_http_429_respects_retry_after(self):
        op = Mock(side_effect=[urllib.error.HTTPError('https://test.invalid', 429, '', {'Retry-After': '12'}, None), {'success': True}])
        sleep = Mock()
        transport.read_with_retry(op, sleep=sleep)
        sleep.assert_called_once_with(12)

    def test_long_retry_after_is_deferred_not_truncated(self):
        op = Mock(side_effect=urllib.error.HTTPError('https://test.invalid', 429, '', {'Retry-After': '3600'}, None))
        sleep = Mock()
        with self.assertRaises(transport.EmosError) as caught:
            transport.read_with_retry(op, sleep=sleep)
        self.assertEqual(caught.exception.retry_after, 3600)
        self.assertEqual(op.call_count, 1); sleep.assert_not_called()

    def test_retry_after_http_date(self):
        self.assertEqual(transport.retry_after_seconds('Sun, 13 Dec 2026 12:01:00 GMT', NOW), 60)
        self.assertIsNone(transport.retry_after_seconds('NaN'))
        self.assertIsNone(transport.retry_after_seconds('Infinity'))

    def test_timeout_and_network_have_bounded_retries(self):
        for error in (TimeoutError(), urllib.error.URLError('simulated network')):
            with self.subTest(error=type(error).__name__):
                op, sleep = Mock(side_effect=error), Mock()
                with self.assertRaises(transport.EmosError):
                    transport.read_with_retry(op, sleep=sleep, jitter=lambda *_: 0)
                self.assertEqual(op.call_count, 3)
                self.assertEqual([x.args[0] for x in sleep.call_args_list], [2, 4])

    def test_authorization_and_session_limit_never_retry(self):
        for response, category in [({'success': False, 'errorCode': 'USER_SESSION_INVALID'}, 'authorization'),
                                   ({'success': False, 'errorCode': 'USER_SESSION_LIMIT'}, 'session_limit')]:
            op = Mock(return_value=response)
            with self.assertRaises(transport.EmosError) as caught:
                transport.read_with_retry(op)
            self.assertEqual(caught.exception.category, category); self.assertEqual(op.call_count, 1)

    def test_invalid_response_is_sanitized(self):
        for bad in ([], {'success': 'true'}, {'success': False, 'errorMsg': 'PRIVATE-CREDENTIAL'}):
            with self.assertRaises(transport.EmosError) as caught:
                transport.read_with_retry(lambda: bad)
            self.assertNotIn('PRIVATE', str(caught.exception))

    def test_login_is_not_replayed_on_503(self):
        api = c.EmosMobileApi.__new__(c.EmosMobileApi)
        api._request_once = Mock(side_effect=urllib.error.HTTPError('https://test.invalid', 503, '', {}, None))
        with self.assertRaises(transport.EmosError):
            api.request('thing.m.user.email.password.login', '3.0')
        self.assertEqual(api._request_once.call_count, 1)


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name); self.data = self.root / 'data'; self.data.mkdir()
        self.patches = [patch.object(c, 'ROOT', self.root), patch.object(c, 'DATA', self.data),
                        patch.dict(os.environ, {}, clear=True), patch('urllib.request.urlopen', side_effect=AssertionError('Network forbidden in tests'))]
        for item in self.patches: item.start(); self.addCleanup(item.stop)

    def read(self, name):
        return state.read_json(self.data / name)

    def collect(self, now=NOW, *, history=True, offline=False):
        api = Mock()
        api.homes.return_value = [{'homeId': 1}]
        api.devices.return_value = [{'name': 'Nové hraběcí', 'devId': 'test-device', 'online': not offline}]
        api.request.return_value = {'success': True, 'result': {'online': not offline, 'dps': {'24': 70, '3': 70, '2': 'manual', '32': 'off'}}}
        api.checked.side_effect = lambda value, _: transport.checked(value)
        rows = [{'timeStamp': int(now.timestamp() * 1000), 'dpId': 24, 'value': 70}] if history else []
        with patch.dict(os.environ, {**SECRETS, 'EMOS_LIVE_MODE': '1'}), patch.object(c, 'utc_now', return_value=now), patch.object(c, 'EmosMobileApi', return_value=api), patch.object(c, 'fetch_cloud_history', return_value=(rows, {'ok': history})), patch('sys.stdout', new=io.StringIO()):
            return c.run(), api

    def test_missing_credentials_is_failure_and_preserves_last_good(self):
        latest, _ = sample(); state.atomic_json(self.data/'indoor-latest.json', latest)
        original = (self.data/'indoor-latest.json').read_bytes()
        with patch('sys.stdout', new=io.StringIO()): self.assertEqual(c.run(), 1)
        self.assertFalse(self.read('indoor-collector-status.json')['ok'])
        self.assertEqual(self.read('indoor-collector-status.json')['last_error']['category'], 'configuration')
        self.assertEqual((self.data/'indoor-latest.json').read_bytes(), original)

    def test_invalid_certificate_is_configuration_failure_without_login(self):
        with patch.dict(os.environ,SECRETS),patch.object(c.EmosMobileApi,'login') as login,patch('sys.stdout',new=io.StringIO()):
            self.assertEqual(c.run(),1)
            login.assert_not_called()
        self.assertEqual(self.read('indoor-collector-status.json')['last_error']['category'],'configuration')

    def test_success_and_error_are_both_retained_after_recovery(self):
        self.collect()
        with patch.dict(os.environ, {}, clear=True), patch('sys.stdout', new=io.StringIO()): c.run()
        error = self.read('indoor-collector-status.json')['last_error']
        self.collect(NOW + timedelta(minutes=7))
        result = self.read('indoor-collector-status.json')
        self.assertTrue(result['ok']); self.assertEqual(result['last_error'], error)
        self.assertEqual(result['last_success_at'], state.iso(NOW + timedelta(minutes=7)))

    def test_unknown_measurement_time_never_becomes_poll_time(self):
        self.collect(history=False)
        latest = self.read('indoor-latest.json')
        self.assertIsNone(latest['measured_at']); self.assertIsNone(latest['last_timestamp'])
        self.assertEqual(latest['fetched_at'], state.iso(NOW))
        self.assertEqual(state.evaluate(latest, self.read('indoor-collector-status.json'), now=NOW)['state'], 'unverified')

    def test_constant_temperature_is_archived_by_durable_heartbeat(self):
        for n in range(19): self.collect(NOW + timedelta(minutes=7*n))
        archived = [json.loads(line) for line in (self.data/'indoor-cloud/2026-12.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len(archived), 4)
        self.assertEqual([state.parse_instant(p['fetched_at']) for p in archived], [NOW + timedelta(minutes=m) for m in (0, 35, 70, 105)])
        self.assertEqual(state.evaluate(self.read('indoor-latest.json'), self.read('indoor-collector-status.json'), now=NOW + timedelta(minutes=126))['state'], 'current')

    def test_offline_preserves_temperature_and_records_confirmation(self):
        self.collect(); old = (self.data/'indoor-latest.json').read_bytes()
        rc, _ = self.collect(NOW+timedelta(minutes=7), offline=True)
        self.assertEqual(rc, 76); self.assertEqual((self.data/'indoor-latest.json').read_bytes(), old)
        self.assertEqual(self.read('indoor-collector-status.json')['device']['state'], 'offline')

    def test_cached_session_network_failure_does_not_login(self):
        cache = self.root/'session.sid'; cache.write_text('test-sid')
        api = Mock(); api.homes.side_effect = transport.EmosError('network', retryable=True)
        with patch.dict(os.environ, {**SECRETS, 'EMOS_SESSION_FILE': str(cache)}), patch.object(c, 'EmosMobileApi', return_value=api), patch('sys.stdout', new=io.StringIO()):
            self.assertEqual(c.run(), 76)
        api.login.assert_not_called(); self.assertEqual(cache.read_text(), 'test-sid')

    def test_login_guard_prevents_auth_storm(self):
        cache = self.root/'session.sid'
        state.atomic_json(cache.with_suffix('.guard.json'), {'attempts': 2})
        api = Mock()
        with patch.dict(os.environ, {**SECRETS, 'EMOS_SESSION_FILE': str(cache)}), patch.object(c, 'EmosMobileApi', return_value=api), patch('sys.stdout', new=io.StringIO()):
            self.assertEqual(c.run(), 1)
        api.login.assert_not_called()

    def test_retry_after_survives_next_cycle_without_network(self):
        state.atomic_json(self.data/'indoor-collector-status.json', {'next_attempt_not_before': state.iso(NOW+timedelta(hours=1))})
        with patch.object(c, 'utc_now', return_value=NOW), patch.object(c, 'main') as collect:
            self.assertEqual(c.run(), 76)
        collect.assert_not_called()

    def test_nonfinite_temperature_is_rejected(self):
        for value in ('NaN', 'Infinity', '-Infinity', True, 99999): self.assertIsNone(c.temp_c(value))

    def test_existing_archive_is_byte_preserved_and_cross_month_deduplicated(self):
        archive = self.data/'indoor-cloud'; archive.mkdir()
        row = {'timeStamp': int(NOW.timestamp()*1000), 'dpId': '24', 'value': 70}
        original = json.dumps(row).encode()+b'\n'
        old = archive/'events-2026-11.jsonl'; old.write_bytes(original)
        _, count = c.append_raw_history_events(archive, NOW, [row, {**row, 'dpId':24}])
        self.assertEqual(count, 0); self.assertEqual(old.read_bytes(), original)

    def test_interrupted_atomic_append_can_be_replayed_without_duplication(self):
        archive = self.data/'indoor-cloud'; archive.mkdir(); path=archive/'events-2026-12.jsonl'
        old = b'{"timeStamp":1,"dpId":24,"value":60}\n'; path.write_bytes(old)
        row = {'timeStamp': int(NOW.timestamp()*1000), 'dpId':24, 'value':70}
        with patch.object(Path, 'replace', side_effect=OSError('simulated interruption')):
            with self.assertRaises(OSError): c.append_raw_history_events(archive, NOW, [row])
        self.assertEqual(path.read_bytes(), old)
        c.append_raw_history_events(archive, NOW, [row]); c.append_raw_history_events(archive, NOW, [row])
        self.assertTrue(path.read_bytes().startswith(old)); self.assertEqual(len(path.read_bytes().splitlines()),2)


class HistoryTests(unittest.TestCase):
    def test_history_retry_after_stops_alias_fallback_and_is_propagated(self):
        api=Mock();api.sid='isolated-session'
        api.request.side_effect=transport.EmosError('rate_limited',retryable=True,retry_after=3600)
        with self.assertRaises(transport.EmosError) as caught:
            c.request_history_window(api,'test-device',1,0,1000)
        self.assertEqual(caught.exception.retry_after,3600)
        self.assertEqual(api.request.call_count,1)

    def api(self, responses):
        return SimpleNamespace(sid='test', request=Mock(side_effect=responses), checked=c.EmosMobileApi.checked)

    def test_multi_page_history_keeps_every_unique_event(self):
        rows=[{'timeStamp':1700000000000+i*1000,'dpId':24,'value':70} for i in range(1500)]
        api=self.api([{'success':True,'result':{'dps':rows[:999],'total':1500,'hasNext':True}}, {'success':True,'result':{'dps':rows[999:],'total':1500,'hasNext':False}}])
        found, status=c.request_history_window(api,'test',1,0,1800000000000)
        self.assertEqual(len(found),1500); self.assertTrue(status['complete'])
        self.assertEqual(api.request.call_args_list[1].args[2]['offset'],999)

    def test_repeated_page_cannot_claim_completion(self):
        result={'success':True,'result':{'dps':[{'timeStamp':1700000000000,'dpId':24,'value':70}],'hasNext':True}}
        rows,status=c.request_history_window(self.api([result,result]),'test',1,0,1800000000000)
        self.assertEqual(len(rows),1); self.assertFalse(status['complete']); self.assertEqual(status['category'],'pagination_no_progress')

    def test_interrupted_page_keeps_partial_history_for_safe_replay(self):
        result={'success':True,'result':{'dps':[{'timeStamp':1700000000000,'dpId':24,'value':70}],'hasNext':True}}
        rows,status=c.request_history_window(self.api([result,transport.EmosError('timeout',retryable=True)]),'test',1,0,1800000000000)
        self.assertEqual(len(rows),1); self.assertFalse(status['ok'])

    def test_dst_instants_remain_unambiguous(self):
        spring=['2026-03-29T01:55:00+01:00','2026-03-29T03:05:00+02:00']
        autumn=['2026-10-25T02:55:00+02:00','2026-10-25T02:05:00+01:00']
        for pair in (spring,autumn):
            self.assertEqual((state.parse_instant(pair[1])-state.parse_instant(pair[0])).total_seconds(),600)
        self.assertIsNone(state.parse_instant('2026-10-25T02:30:00'))


class TruthTests(unittest.TestCase):
    def test_six_hour_outage_then_recovery(self):
        latest,collector=sample()
        self.assertEqual(state.evaluate(latest,collector,now=NOW)['state'],'current')
        old=copy.deepcopy(latest)
        self.assertEqual(state.evaluate(latest,collector,now=NOW+timedelta(hours=6))['state'],'collection_outage')
        self.assertEqual(latest,old)
        latest,collector=sample(NOW+timedelta(hours=6))
        self.assertTrue(state.evaluate(latest,collector,now=NOW+timedelta(hours=6))['can_assess'])

    def test_old_offline_report_does_not_claim_current_disconnect(self):
        latest,collector=sample(); collector['device']['state']='offline'
        result=state.evaluate(latest,collector,now=NOW+timedelta(hours=6))
        self.assertEqual(result['device_state'],'unknown'); self.assertEqual(result['state'],'collection_outage')

    def test_legacy_poll_time_is_not_a_measurement(self):
        latest,collector=sample(); latest.pop('schema_version');latest['last_timestamp']=state.iso(NOW)
        self.assertEqual(state.evaluate(latest,collector,now=NOW)['state'],'unverified')

    def test_stale_push_does_not_send_or_clear_prior_warning(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); alert=root/'alerts.json'; saved=root/'push-state.json'
            state.atomic_json(alert,{'computed_at_local':'2020-01-01T00:00:00Z','alerts':[]})
            state.atomic_json(saved,{'active_critical_ids':['frost']}); old=saved.read_bytes()
            with patch.object(push,'ALERTS',alert),patch.object(push,'STATE',saved),patch.object(push,'send') as send,patch('sys.stdout',new=io.StringIO()): push.main()
            send.assert_not_called();self.assertEqual(saved.read_bytes(),old)


class SessionTests(unittest.TestCase):
    def test_75_and_76_are_published_before_stop_or_continue(self):
        for codes in ([75],[76,0],[1]):
            with self.subTest(codes=codes),tempfile.TemporaryDirectory() as directory:
                root=Path(directory); (root/'data').mkdir(); calls=[]; remaining=iter(codes)
                publisher=Mock();publisher.publish.side_effect=lambda: calls.append('publish') or True
                def collect():
                    rc=next(remaining);calls.append(rc)
                    state.atomic_json(root/'data/indoor-collector-status.json',{'ok':rc==0,'last_result':{'category':'session_limit' if rc==75 else 'timeout'}})
                    return rc
                with patch.object(c,'ROOT',root),patch.object(c,'DATA',root/'data'),patch('sys.stdout',new=io.StringIO()):
                    result=session.run_session(root,root/'spool',cycles=len(codes),collect=collect,publisher=publisher,sleep=lambda _:None)
                self.assertEqual(calls[:2],[codes[0],'publish'])
                if 76 in codes:self.assertEqual(calls[2],0)
                record=state.read_json(root/'data/indoor-session-status.json')['current']
                self.assertEqual(record['failed_cycles'],1);self.assertIsNotNone(record['ended_at'])
                self.assertNotEqual(result,0) if codes[0]!=76 else self.assertEqual(result,0)

    def test_gap_and_run_queue_delay_are_separate(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'session.json'
            state.atomic_json(path,{'current':{'id':'prior','ended_at':state.iso(NOW-timedelta(hours=8))}})
            record=session.SessionDiagnostics(path,'next',now=NOW,run_created_at=state.iso(NOW-timedelta(seconds=32)),job_started_at=state.iso(NOW-timedelta(seconds=30))).current
            self.assertEqual(record['gap_from_previous_end_seconds'],8*3600)
            self.assertEqual(record['run_creation_to_job_start_seconds'],2)
            self.assertEqual(record['run_creation_to_collector_start_seconds'],32)

    def test_unknown_hard_kill_end_remains_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'session.json';state.atomic_json(path,{'current':{'id':'prior','ended_at':None}})
            self.assertIsNone(session.SessionDiagnostics(path,'next',now=NOW).current['gap_from_previous_end_seconds'])

    def test_development_entry_point_has_no_side_effects(self):
        with patch.dict(os.environ,{'GITHUB_REF':'refs/heads/stabilizace/2.1-etapa-1'},clear=True),patch.object(session,'run_session') as run,patch('sys.stdout',new=io.StringIO()):
            self.assertEqual(session.main(),2);run.assert_not_called()


if __name__ == '__main__': unittest.main()
