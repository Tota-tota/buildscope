import os
import secrets
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from buildscope.cache_server import CacheServer
from buildscope.config import ConfigError
from buildscope.projects import Policy, validate
from buildscope.remote import RemoteCache, RemoteError, digest, encoded


class ProjectTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.policies = {name: Policy(secrets.token_urlsafe(), secrets.token_urlsafe(), quota, 60, 10)
                         for name, quota in [('alpha', 2048), ('beta', 8)]}
        self.admin = secrets.token_urlsafe()
        self.server = CacheServer(('127.0.0.1', 0), Path(workspace.name), projects=self.policies, admin_token=self.admin)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.05})
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.url = f'http://127.0.0.1:{self.server.server_port}'

    def client(self, project, token):
        return RemoteCache(self.url, project, token, project=project)

    def test_isolation_quota_and_metrics(self):
        alpha = self.client('alpha', self.policies['alpha'].write_token)
        beta = self.client('beta', self.policies['beta'].write_token)
        outsider = self.client('alpha', self.policies['beta'].read_token)
        reader = self.client('alpha', self.policies['alpha'].read_token)
        data = b'alpha classified sample'
        checksum = digest(data)
        alpha.request('blobs', checksum, data)
        with self.assertRaisesRegex(RemoteError, '403'):
            outsider.request('blobs', checksum)
        with self.assertRaisesRegex(RemoteError, '403'):
            outsider.request('results', 'f' * 64, b'{}')
        with self.assertRaisesRegex(RemoteError, '403'):
            reader.request('blobs', checksum, data)
        with self.assertRaisesRegex(RemoteError, '507'):
            beta.request('blobs', checksum, data)
        self.assertIsNone(beta.request('blobs', checksum))
        self.assertEqual(alpha.request('blobs', checksum), data)
        self.assertEqual(beta.management('metrics')['quota_rejected'], 1)
        self.assertEqual(alpha.management('metrics')['denied'], 3)
        legacy = RemoteCache(self.url, 'alpha', self.policies['alpha'].write_token)
        self.assertIsNone(legacy.request('blobs', checksum))

    def test_gc_dry_run_expiration_grace_and_live_references(self):
        alpha = self.client('alpha', self.policies['alpha'].write_token)
        admin = self.client('alpha', self.admin)
        live, dead, young = (digest(data) for data in (b'live', b'dead', b'young'))
        for key, data in ((live, b'live'), (dead, b'dead'), (young, b'young')):
            alpha.request('blobs', key, data)
        for id_, checksum in [('1' * 64, live), ('2' * 64, dead)]:
            alpha.request('results', id_, encoded({'key': id_, 'outputs': {'file': checksum}, 'modes': {'file': 420}}))
        for kind, key in [('blobs', live), ('blobs', dead), ('results', '2' * 64)]:
            os.utime(self.server.object_path(kind, key, 'alpha'), (1, 1))
        with self.assertRaisesRegex(RemoteError, '403'):
            alpha.management('gc', apply=True)
        preview = admin.management('gc')
        self.assertEqual((preview['expired_results'], preview['orphan_blobs'], preview['applied']), (1, 1, False))
        self.assertEqual(alpha.request('blobs', dead), b'dead')
        self.assertTrue(admin.management('gc', apply=True)['applied'])
        self.assertIsNone(alpha.request('blobs', dead))
        self.assertEqual(alpha.request('blobs', live), b'live')
        self.assertEqual(alpha.request('blobs', young), b'young')
        self.assertEqual(admin.management('metrics')['gc_runs'], 1)

    def test_credentials_cannot_be_reused_across_projects(self):
        with self.assertRaisesRegex(ConfigError, 'distinct'):
            validate({'alpha': self.policies['alpha'], 'beta': self.policies['alpha']}, self.admin)

    def test_concurrent_writes_cannot_exceed_project_quota(self):
        def upload(payload):
            client = self.client('beta', self.policies['beta'].write_token)
            try:
                client.request('blobs', digest(payload), payload)
            except RemoteError as error:
                self.assertIn('507', str(error))
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(upload, (b'first', b'other')))
        self.assertEqual(sum(outcomes), 1)
        stats = self.client('beta', self.policies['beta'].read_token).management('metrics')
        self.assertEqual((stats['stored_bytes'], stats['quota_rejected']), (5, 1))

    def test_management_cli_outputs_json_and_enforces_credentials(self):
        args = [sys.executable, '-m', 'buildscope', 'cache-admin']
        options = ['--remote', self.url, '--cache-project', 'alpha']

        def command(action, token, *flags):
            return subprocess.run([*args, action, *options, *flags],
                                  env={**os.environ, 'BUILDSCOPE_CACHE_TOKEN': token},
                                  capture_output=True, text=True, timeout=10)

        denied = command('gc', self.policies['alpha'].read_token, '--apply')
        self.assertEqual(denied.returncode, 2)
        self.assertIn('HTTP 403', denied.stderr)
        preview = command('gc', self.admin)
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn('"applied":false', preview.stdout)
        applied = command('gc', self.admin, '--apply')
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertIn('"applied":true', applied.stdout)
