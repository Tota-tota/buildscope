import secrets
import shutil
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from buildscope.cache_server import CacheServer
from buildscope.config import ConfigError, load_config
from buildscope.engine import read_records, run, signature
from buildscope.remote import RemoteCache, RemoteError, digest, encoded


CONFIG = '''
[tools.python]
version = ["{python}", "--version"]
[tasks.part]
command = ["{python}", "-c", "from pathlib import Path; Path('part.txt').write_bytes(Path('source.txt').read_bytes().upper())"]
inputs = ["source.txt"]
outputs = ["part.txt"]
tools = ["python"]
shared = true
[tasks.bundle]
command = ["{python}", "-c", "from pathlib import Path; Path('bundle.txt').write_bytes(Path('part.txt').read_bytes()+b'!')"]
deps = ["part"]
inputs = ["part.txt"]
outputs = ["bundle.txt"]
tools = ["python"]
shared = true
'''


class RemoteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.cas = self.root / 'server-cache'
        self.write_token = secrets.token_urlsafe()
        self.read_token = secrets.token_urlsafe()
        server = CacheServer(('127.0.0.1', 0), self.cas, self.write_token, self.read_token)
        self.url = f'http://127.0.0.1:{server.server_port}'
        worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05})
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        self.writer = RemoteCache(self.url, 'example', self.write_token)
        self.reader = RemoteCache(self.url, 'example', self.read_token, read_only=True)

    def workspace(self, name, config=CONFIG):
        root = self.root / name
        root.mkdir()
        (root / 'buildscope.toml').write_text(config, encoding='utf-8')
        (root / 'source.txt').write_bytes(b'hello')
        return root

    def build(self, root, remote):
        _, tasks = load_config(root / 'buildscope.toml')
        lines = []
        success = run(root, tasks, ['bundle'], 'buildscope.toml', jobs=2, force=False, timeout=10,
                      emit=lines.append, remote=remote)
        self.assertTrue(success, '\n'.join(lines))
        return '\n'.join(lines)

    def test_clean_workspace_reuses_the_graph_and_corrupt_blob_is_rebuilt(self):
        publisher = self.workspace('publisher')
        self.assertIn('2 executed', self.build(publisher, self.writer))
        clean = self.workspace('clean')
        log = self.build(clean, self.reader)
        self.assertIn('[REMOTE HIT] part', log)
        self.assertIn('[REMOTE HIT] bundle', log)
        self.assertIn('0 executed', log)
        self.assertEqual((clean / 'bundle.txt').read_bytes(), b'HELLO!')
        self.assertIn('0 executed, 2 cached', self.build(clean, self.reader))
        outputs = read_records(publisher, 'buildscope.toml')['bundle']['outputs']
        (self.cas / 'blobs' / outputs['bundle.txt']).write_bytes(b'CORRUPT')
        recovery = self.workspace('recovery')
        log = self.build(recovery, self.reader)
        self.assertIn('[REMOTE REJECT] bundle: blob checksum mismatch', log)
        self.assertIn('[RUN] bundle', log)
        self.assertEqual((recovery / 'bundle.txt').read_bytes(), b'HELLO!')

    def test_authentication_immutability_and_namespace(self):
        self.build(self.workspace('publisher'), self.writer)
        payload = b'new object'
        connection = HTTPConnection(urlsplit(self.url).netloc, timeout=3)
        try:
            connection.request('PUT', f'/v1/blobs/{digest(payload)}', headers={
                'Authorization': f'Bearer {self.write_token}', 'Content-Length': str(8 * 1024 * 1024 + 1)})
            self.assertEqual(connection.getresponse().status, 413)
        finally:
            connection.close()
        with self.assertRaisesRegex(RemoteError, '403'):
            self.reader.request('blobs', digest(payload), payload)
        with self.assertRaisesRegex(RemoteError, '422'):
            self.writer.request('blobs', digest(payload), b'other bytes')
        outsider = RemoteCache(self.url, 'example', 'invalid-token')
        with self.assertRaisesRegex(RemoteError, '401'):
            outsider.request('blobs', digest(payload))
        key = '1' * 64
        checksum = digest(payload)
        self.writer.request('blobs', checksum, payload)
        first = {'key': key, 'outputs': {'out': checksum}, 'modes': {'out': 0o644}}
        self.writer.request('results', key, encoded(first))
        self.writer.request('results', key, encoded(first))
        with self.assertRaisesRegex(RemoteError, '409'):
            self.writer.request('results', key, encoded(first | {'modes': {'out': 0o755}}))
        other = RemoteCache(self.url, 'another-project', self.read_token, read_only=True)
        self.assertIn('2 executed', self.build(self.workspace('another'), other))

    def test_invalid_manifest_never_installs_an_unexpected_output(self):
        root = self.workspace('publisher')
        self.build(root, self.writer)
        result = read_records(root, 'buildscope.toml')['bundle']
        key = self.writer.key('bundle', result['signature'])
        checksum = result['outputs']['bundle.txt']
        tampered = {'key': key, 'outputs': {'unexpected.txt': checksum}, 'modes': {'unexpected.txt': 0o644}}
        (self.cas / 'results' / key).write_bytes(encoded(tampered))
        clean = self.workspace('clean')
        log = self.build(clean, self.reader)
        self.assertIn('manifest differs from the declared output list', log)
        self.assertFalse((clean / 'unexpected.txt').exists())
        self.assertEqual((clean / 'bundle.txt').read_bytes(), b'HELLO!')

    def test_shared_tasks_require_explicit_tools_and_shared_dependencies(self):
        with self.assertRaisesRegex(ConfigError, 'shared tasks must declare tools'):
            load_config(self.workspace('missing-tool', CONFIG.replace('tools = ["python"]', '', 1)) / 'buildscope.toml')
        with self.assertRaisesRegex(ConfigError, 'dependency of a shared task must also be shared'):
            load_config(self.workspace('local-dep', CONFIG.replace('shared = true', '', 1)) / 'buildscope.toml')
        with self.assertRaisesRegex(ConfigError, 'requires HTTPS'):
            RemoteCache('http://cache.example.test', 'example', self.read_token)

    def test_portable_key_ignores_install_path_but_checks_executable_bytes(self):
        keys = []
        for machine in ('machine-a', 'machine-b'):
            root = self.workspace(machine)
            folder = root / 'tools'
            folder.mkdir()
            binary = folder / Path(sys.executable).name
            shutil.copy2(sys.executable, binary)
            _, tasks = load_config(root / 'buildscope.toml')
            task = replace(tasks['part'], command=(str(binary), *tasks['part'].command[1:]))
            versions = {'python': {'command': [str(binary), '--version'], 'executable': str(binary), 'version': 'fixture'}}
            key = self.writer.key(task.name, signature(task, root, {}, {}, versions))
            keys.append(key)
        self.assertEqual(*keys)
        with binary.open('ab') as stream:
            stream.write(b'changed in test fixture')
        different = self.writer.key(task.name, signature(task, root, {}, {}, versions))
        self.assertNotEqual(keys[0], different)
