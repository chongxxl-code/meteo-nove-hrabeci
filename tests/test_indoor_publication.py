"""Local Git-only publication test; feature branches never call a production service."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
from run_indoor_session import Publisher, git, merge_pending
from indoor_state import atomic_json


class PublicationTests(unittest.TestCase):
    def test_publication_local_failure_preserves_success_and_can_recover(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);publisher=Publisher(root,root/'spool',sleep=lambda _:None)
            publisher.receipt={'last_success_at':'2026-12-13T10:00:00Z'}
            with patch('run_indoor_session.git',side_effect=subprocess.CalledProcessError(1,['git'],stderr='private payload')),patch('sys.stdout'):
                self.assertFalse(publisher.publish())
            self.assertEqual(publisher.receipt['last_success_at'],'2026-12-13T10:00:00Z')
            self.assertEqual(publisher.receipt['last_error']['category'],'publication_local')
            self.assertNotIn('private payload',json.dumps(publisher.receipt))
            with patch('run_indoor_session.git',return_value=subprocess.CompletedProcess(['git'],0,stdout='abc123',stderr='')):
                # staged diff is nonempty, other commands succeed
                def command(_, *args, **kwargs):
                    return subprocess.CompletedProcess(['git'],1 if args[:2]==('diff','--cached') else 0,stdout='abc123',stderr='')
                with patch('run_indoor_session.git',side_effect=command):
                    self.assertTrue(publisher.publish())
            self.assertEqual(publisher.receipt['status'],'ok')
            self.assertIsNotNone(publisher.receipt['last_error'])

    def test_publication_timeout_and_fetch_failure_are_safe_categories(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);publisher=Publisher(root,root/'spool')
            with patch('run_indoor_session.git',side_effect=subprocess.TimeoutExpired(['git'],90)),patch('sys.stdout'):
                self.assertFalse(publisher.publish())
                self.assertEqual(publisher.receipt['last_error']['category'],'publication_timeout')
                self.assertFalse(publisher.refresh())
                self.assertEqual(publisher.receipt['last_error']['category'],'publication_sync')

    def test_derived_history_merge_orders_repeated_dst_hour_by_instant(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'indoor-history.json'
            atomic_json(path,{'points':[{'timestamp_local':'2026-10-25T02:55:00+02:00','indoor_c':7}]})
            merge_pending(path,json.dumps({'points':[{'timestamp_local':'2026-10-25T02:05:00+01:00','indoor_c':8}]}).encode())
            self.assertEqual([p['indoor_c'] for p in json.loads(path.read_text())['points']],[7,8])

    def git_http(self, directory):
        # Native Git smart HTTP avoids MSYS sh.exe for local transports in Windows
        # sandboxes. Only this disposable repository is served, on loopback.
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self): self.respond()
            def do_POST(self): self.respond()
            def log_message(self, *_): pass
            def respond(self):
                path, _, query=self.path.partition('?')
                body=self.rfile.read(int(self.headers.get('Content-Length',0)))
                if self.headers.get('Content-Encoding')=='gzip':
                    import gzip
                    body=gzip.decompress(body)
                env={**os.environ,'GIT_PROJECT_ROOT':str(directory),'GIT_HTTP_EXPORT_ALL':'1',
                     'REQUEST_METHOD':self.command,'PATH_INFO':path,'QUERY_STRING':query,
                     'CONTENT_TYPE':self.headers.get('Content-Type',''),'CONTENT_LENGTH':str(len(body)),
                     'REMOTE_ADDR':'127.0.0.1','SERVER_PROTOCOL':'HTTP/1.1'}
                response=subprocess.run(['git','http-backend'],input=body,capture_output=True,env=env,check=True).stdout
                headers,content=response.split(b'\r\n\r\n',1)
                self.send_response(200)
                for header in headers.split(b'\r\n'):
                    name,value=header.decode().split(':',1)
                    if name.lower()!='status':self.send_header(name,value.strip())
                self.send_header('Content-Length',str(len(content)));self.end_headers();self.wfile.write(content)
        server=HTTPServer(('127.0.0.1',0),Handler)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{server.server_port}/remote.git'

    def test_conflicting_writer_preserves_both_archives_without_recollection(self):
        # Windows sandbox TEMP paths can exceed Git's path limit. Keep this isolated
        # fixture beside the checkout; TemporaryDirectory removes it after the test.
        with tempfile.TemporaryDirectory(prefix='meteo-git-test-',dir=ROOT.parent) as directory:
            base=Path(directory);remote=base/'remote.git';a=base/'a';b=base/'b'
            subprocess.run(['git','init','--bare','--initial-branch=main',str(remote)],check=True,capture_output=True)
            git(remote,'config','http.receivepack','true')
            url=self.git_http(base)
            subprocess.run(['git','-c','core.autocrlf=false','clone',url,str(a)],check=True,capture_output=True)
            for repo in [a]:
                git(repo,'config','user.name','Isolated test');git(repo,'config','user.email','test@example.invalid')
                git(repo,'config','core.autocrlf','false')
            archive=a/'data/indoor-cloud/events-2026-12.jsonl';archive.parent.mkdir(parents=True)
            old=b'{"timeStamp":1700000000000,"dpId":24,"value":70}\n';archive.write_bytes(old)
            atomic_json(a/'data/indoor-history.json',{'points':[{'timestamp_local':'2026-12-13T10:00:00Z','indoor_c':7}]})
            git(a,'add','.');git(a,'commit','-m','fixture');git(a,'push','origin','HEAD:main')
            subprocess.run(['git','-c','core.autocrlf=false','clone',url,str(b)],check=True,capture_output=True)
            git(b,'config','user.name','Isolated test');git(b,'config','user.email','test@example.invalid')
            git(b,'config','core.autocrlf','false')
            with archive.open('ab') as handle:handle.write(b'{"timeStamp":1700000001000,"dpId":24,"value":71}\n')
            other=b/'data/indoor-cloud/events-2026-12.jsonl'
            with other.open('ab') as handle:handle.write(b'{"timeStamp":1700000002000,"dpId":24,"value":72}\n')
            git(b,'add','.');git(b,'commit','-m','concurrent fixture');git(b,'push','origin','HEAD:main')
            publisher=Publisher(a,base/'spool',sleep=lambda _:None)
            self.assertTrue(publisher.publish())
            content=archive.read_bytes();self.assertTrue(content.startswith(old));self.assertEqual(len(content.splitlines()),3)
            values={json.loads(line)['value'] for line in content.splitlines()};self.assertEqual(values,{70,71,72})
            committed=json.loads(git(a,'show','HEAD:data/indoor-publication-status.json').stdout)
            self.assertIsNone(committed.get('last_success_at'))  # No optimistic pre-push success.
            self.assertIsNotNone(publisher.receipt['last_success_at'])
            self.assertTrue(publisher.publish())
            committed=json.loads(git(a,'show','HEAD:data/indoor-publication-status.json').stdout)
            self.assertIsNotNone(committed['last_success_at'])

    def test_all_production_jobs_are_main_only_and_concurrency_is_branch_scoped(self):
        files=list((ROOT/'.github/workflows').glob('*.yml'))
        checked=0
        for path in files:
            if path.name=='test-stabilization.yml':continue
            text=path.read_text(encoding='utf-8');jobs=text.split('jobs:',1)[1]
            for job in re.finditer(r'^  [\w-]+:\n([^\n]*\n)',jobs,re.M):
                self.assertIn("github.ref == 'refs/heads/main'",job[1],path.name)
                self.assertIn("github.repository == 'chongxxl-code/meteo-nove-hrabeci'",job[1],path.name)
                checked+=1
            for group in re.findall(r'^  group: (.+)$',text,re.M):
                self.assertIn("github.ref == 'refs/heads/main'",group,path.name)
        self.assertGreaterEqual(checked,49)


if __name__=='__main__':unittest.main()
