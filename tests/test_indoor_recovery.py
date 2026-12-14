"""Combined failures on disposable loopback Git remotes; no production requests."""
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_indoor_publication as support
import run_indoor_session as session
import collect_indoor_emos as collector
from indoor_state import atomic_json, read_json


class RecoveryTests(unittest.TestCase):
    def fixture(self):
        temporary = tempfile.TemporaryDirectory(prefix='meteo-recovery-', dir=support.ROOT.parent)
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name)
        remote, a, b = base/'remote.git', base/'a', base/'b'
        subprocess.run(['git', 'init', '--bare', '--initial-branch=main', str(remote)], check=True, capture_output=True)
        session.git(remote, 'config', 'http.receivepack', 'true')
        url = support.PublicationTests.git_http(self, base)
        def clone(path):
            subprocess.run(['git', '-c', 'core.autocrlf=false', 'clone', url, str(path)], check=True, capture_output=True)
            session.git(path, 'config', 'user.name', 'Isolated test')
            session.git(path, 'config', 'user.email', 'test@example.invalid')
            session.git(path, 'config', 'core.autocrlf', 'false')
        clone(a)
        self.measure(a, 0)
        self.commit_push(a)
        clone(b)
        return a, b, session.Publisher(a, base/'spool', sleep=lambda _:None)

    def measure(self, root, n):
        folder = root/'data/indoor-cloud'; folder.mkdir(parents=True, exist_ok=True)
        stamp = f'2026-12-14T12:{n:02d}:00Z'
        rows = {'events-2026-12.jsonl': {'timeStamp': 1800000000000+n*60000, 'dpId':24, 'value':70+n},
                '2026-12.jsonl': {'fetched_at':stamp, 'timestamp_local':stamp, 'indoor_c':7+n/10, 'source':'fixture'}}
        for name, row in rows.items():
            with (folder/name).open('ab') as handle: handle.write((json.dumps(row)+'\n').encode())
        history = root/'data/indoor-history.json'
        payload = read_json(history); payload.setdefault('points', []).append({'timestamp_local':stamp, 'indoor_c':7+n/10})
        atomic_json(history, payload)

    def commit_push(self, root):
        session.git(root, 'add', '.')
        session.git(root, 'commit', '-m', 'isolated data')
        session.git(root, 'push', 'origin', 'HEAD:main')

    def test_failed_refresh_blocks_initial_and_next_collection(self):
        for outcomes, expected in [([False], 0), ([True, False], 1)]:
            with self.subTest(outcomes=outcomes), tempfile.TemporaryDirectory() as directory:
                root=Path(directory); publisher=Mock(); publisher.refresh.side_effect=outcomes
                collect=Mock(return_value=0)
                with patch.object(collector,'ROOT',root),patch.object(collector,'DATA',root/'data'),patch('sys.stdout',new=io.StringIO()):
                    result=session.run_session(root,root/'spool',cycles=2,collect=collect,publisher=publisher,sleep=lambda _:None)
                self.assertEqual(collect.call_count,expected)
                self.assertNotEqual(result,0)

    def test_repeated_push_failure_partial_reset_and_next_capture_preserve_all_rows(self):
        a,b,publisher=self.fixture()
        self.measure(a,1)
        real_git=session.git
        def unavailable(root,*args,**kwargs):
            if args[0]=='push':return subprocess.CompletedProcess(['git'],1,stdout='',stderr='HTTP 503')
            return real_git(root,*args,**kwargs)
        with patch.object(session,'git',side_effect=unavailable),patch('sys.stdout',new=io.StringIO()):
            self.assertFalse(publisher.publish());self.assertFalse(publisher.publish())
        self.measure(b,9);self.commit_push(b)
        real_merge=session.merge_pending
        def interrupted(path,value):
            if path.name=='2026-12.jsonl':raise OSError('simulated partial replay after reset')
            return real_merge(path,value)
        with patch.object(session,'merge_pending',side_effect=interrupted),patch('sys.stdout',new=io.StringIO()):
            self.assertFalse(publisher.refresh())
        # Defensive capture must remain lossless even if a caller writes another
        # measurement into the partially restored checkout (run_session must not).
        self.measure(a,2);publisher.capture()
        snapshots=[json.loads(line) for line in publisher.pending['data/indoor-cloud/2026-12.jsonl'].splitlines()]
        self.assertEqual({row['indoor_c'] for row in snapshots},{7,7.1,7.2,7.9})
        self.assertTrue(publisher.refresh());self.assertTrue(publisher.publish())
        for name in ['2026-12.jsonl','events-2026-12.jsonl']:
            rows=(a/'data/indoor-cloud'/name).read_bytes().splitlines()
            self.assertEqual(len(rows),4);self.assertEqual(len(set(rows)),4)
        self.assertEqual(len(read_json(a/'data/indoor-history.json')['points']),4)

    def test_partial_refresh_cannot_publish_until_replay_completes(self):
        a,b,publisher=self.fixture();self.measure(a,1);publisher.capture()
        before=dict(publisher.pending)
        real_git=session.git;pushes=[]
        def commands(root,*args,**kwargs):
            if args[0]=='push':pushes.append(args)
            return real_git(root,*args,**kwargs)
        with patch.object(session,'git',side_effect=commands),patch.object(session,'merge_pending',side_effect=OSError('replay blocked')),patch('sys.stdout',new=io.StringIO()):
            self.assertFalse(publisher.refresh())
            self.assertFalse(publisher.publish())
            self.assertFalse(publisher.publish())
        self.assertEqual(pushes,[])
        self.assertEqual(publisher.pending,before)
        recovered=session.Publisher(a,publisher.spool,sleep=lambda _:None)
        self.assertEqual(recovered.pending,before)
        self.assertTrue(recovered.publish())
        self.assertEqual(read_json(recovered.pending_file),{})
        self.assertEqual(len((a/'data/indoor-cloud/2026-12.jsonl').read_bytes().splitlines()),2)

    def test_three_conflicts_exhaust_budget_then_next_cycle_recovers(self):
        a,b,publisher=self.fixture();self.measure(a,1)
        originals={name:(a/'data/indoor-cloud'/name).read_bytes().splitlines()[0] for name in ['2026-12.jsonl','events-2026-12.jsonl']}
        real_git=session.git;conflicts=[]
        def competing_writer(root,*args,**kwargs):
            if args[0]=='push' and root==a:
                n=10+len(conflicts);self.measure(b,n);self.commit_push(b);conflicts.append(n)
            return real_git(root,*args,**kwargs)
        with patch.object(session,'git',side_effect=competing_writer),patch('sys.stdout',new=io.StringIO()):
            self.assertFalse(publisher.publish())
        self.assertEqual(len(conflicts),3)
        self.assertEqual(publisher.receipt['last_error']['category'],'publication_conflict')
        self.assertTrue(publisher.refresh());self.measure(a,2)
        self.assertTrue(publisher.publish())
        self.assertTrue(publisher.refresh());self.assertTrue(publisher.publish())
        for name,old in originals.items():
            lines=(a/'data/indoor-cloud'/name).read_bytes().splitlines()
            self.assertEqual(lines[0],old);self.assertEqual(len(lines),6);self.assertEqual(len(set(lines)),6)
        self.assertEqual(len(read_json(a/'data/indoor-history.json')['points']),6)
        self.assertEqual(session.git(a,'rev-parse','HEAD').stdout,session.git(b,'ls-remote','origin','refs/heads/main').stdout.split('\t')[0]+'\n')

    def test_unchanged_index_does_not_acknowledge_unpushed_commit(self):
        a,b,publisher=self.fixture();self.measure(a,1)
        real_git=session.git;pushes=[];fixed=session.utc_now()
        def unavailable(root,*args,**kwargs):
            if args[0]=='push':
                pushes.append(args)
                return subprocess.CompletedProcess(['git'],1,stdout='',stderr='HTTP 503')
            return real_git(root,*args,**kwargs)
        with patch.object(session,'utc_now',return_value=fixed),patch.object(session,'git',side_effect=unavailable),patch('sys.stdout',new=io.StringIO()):
            for _ in range(3):self.assertFalse(publisher.publish())
        self.assertEqual(len(pushes),18)
        self.assertIsNone(publisher.receipt.get('last_success_at'))
        self.assertTrue(publisher.publish())

    def test_capture_is_atomic_when_a_later_read_fails(self):
        a,b,publisher=self.fixture();publisher.capture();before=dict(publisher.pending)
        self.measure(a,1);real_read=Path.read_bytes
        def fail(path):
            if path.name=='2026-12.jsonl':raise OSError('read interrupted')
            return real_read(path)
        with patch.object(Path,'read_bytes',fail):
            with self.assertRaises(OSError):publisher.capture()
        self.assertEqual(publisher.pending,before)
        real_atomic=session.atomic_json
        def checkpoint_failure(path,payload):
            if path==publisher.pending_file:raise OSError('checkpoint interrupted')
            return real_atomic(path,payload)
        with patch.object(session,'atomic_json',side_effect=checkpoint_failure),patch.object(session,'git') as command,patch('sys.stdout',new=io.StringIO()):
            self.assertFalse(publisher.refresh())
            command.assert_not_called()  # No reset before a durable capture.
        self.assertEqual(publisher.pending,before)
        self.assertTrue(publisher.refresh());self.assertTrue(publisher.publish())
        self.assertEqual(len(read_json(a/'data/indoor-history.json')['points']),2)

    def test_indoor_push_and_manual_share_one_group_without_self_dispatch(self):
        workflow=(support.ROOT/'.github/workflows/collect-indoor-live.yml').read_text(encoding='utf-8')
        self.assertIn('branches: [main]',workflow)
        self.assertIn("'scripts/run_indoor_session.py'",workflow)
        self.assertIn('workflow_dispatch:',workflow)
        self.assertIn("github.ref == 'refs/heads/main' && 'meteo-indoor-live-session'",workflow)
        self.assertIn('cancel-in-progress: false',workflow)
        source=(support.ROOT/'scripts/run_indoor_session.py').read_text(encoding='utf-8')
        self.assertNotIn('"collect-indoor-live.yml"',source)
        self.assertIn('"deploy-pages.yml"',source)  # Existing hook dispatches Pages only.


if __name__=='__main__':unittest.main()
