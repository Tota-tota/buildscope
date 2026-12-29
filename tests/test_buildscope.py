import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from buildscope.config import ConfigError, load_config, plan
from buildscope.engine import explain, garbage_collect, read_records, run, transaction
from buildscope.report import report_path
from generate_graph import generate


CONFIG = '''
[tasks.a]
command = ["{python}", "task.py", "a.txt", "a.out"]
inputs = ["task.py", "a.txt"]
outputs = ["a.out"]

[tasks.b]
command = ["{python}", "task.py", "b.txt", "b.out"]
inputs = ["task.py", "b.txt"]
outputs = ["b.out"]

[tasks.bundle]
command = ["{python}", "-c", "from pathlib import Path; Path('bundle.txt').write_bytes(Path('a.out').read_bytes() + Path('b.out').read_bytes())"]
deps = ["a", "b"]
inputs = ["a.out", "b.out"]
outputs = ["bundle.txt"]
'''


class BuildTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.file = self.root / 'buildscope.toml'
        self.write('a.txt', 'hello')
        self.write('b.txt', 'world')
        self.write('task.py', "import sys\nfrom pathlib import Path\nPath(sys.argv[2]).write_bytes(Path(sys.argv[1]).read_bytes().upper())\n")

    def write(self, name, content):
        (self.root / name).write_text(content, encoding='utf-8')

    def configure(self, content=CONFIG):
        self.write(self.file.name, content)
        _, tasks = load_config(self.file)
        return tasks

    def build(self, tasks, target='bundle', *, force=False, jobs=2, report=None):
        lines = []
        success = run(self.root, tasks, [target], self.file.name, jobs=jobs,
                      force=force, timeout=10, emit=lines.append, report_path=report)
        return success, '\n'.join(lines)

    def test_incremental_matches_full_and_explain_is_read_only(self):
        tasks = self.configure()
        self.assertEqual(plan(tasks, ['bundle']), ['a', 'b', 'bundle'])
        self.assertIn('no successful result', explain(self.root, tasks, ['bundle'], self.file.name)['a'][0])
        self.assertFalse((self.root / '.buildscope').exists())
        self.assertTrue(self.build(tasks)[0])
        self.assertIn('0 executed, 3 cached', self.build(tasks)[1])
        self.write('a.txt', 'changed')
        report = explain(self.root, tasks, ['bundle'], self.file.name)
        self.assertIn('input changed: a.txt', report['a'])
        self.assertEqual(report['b'], [])
        self.assertIn('dependency scheduled: a', report['bundle'])
        success, log = self.build(tasks)
        self.assertTrue(success, log)
        self.assertIn('2 executed, 1 cached', log)
        incremental = (self.root / 'bundle.txt').read_bytes()
        self.assertTrue(self.build(tasks, force=True)[0])
        self.assertEqual(incremental, (self.root / 'bundle.txt').read_bytes())

    def test_missing_or_edited_outputs_and_undeclared_dependency(self):
        tasks = self.configure()
        self.assertTrue(self.build(tasks)[0])
        self.write('a.out', 'tampered')
        (self.root / 'b.out').unlink()
        report = explain(self.root, tasks, ['bundle'], self.file.name)
        self.assertIn('output changed: a.out', report['a'])
        self.assertIn('can restore missing output: b.out', report['b'])
        success, log = self.build(tasks)
        self.assertTrue(success, log)
        self.assertIn('1 executed, 1 cached, 1 restored', log)
        with self.assertRaisesRegex(ConfigError, 'requires a dependency on b'):
            self.configure(CONFIG.replace('deps = ["a", "b"]', 'deps = ["a"]'))

    def test_restore_without_execution_and_corrupt_blob_rebuilds(self):
        tasks = self.configure()
        self.assertTrue(self.build(tasks)[0])
        (self.root / 'bundle.txt').unlink()
        success, log = self.build(tasks)
        self.assertTrue(success, log)
        self.assertIn('0 executed, 2 cached, 1 restored', log)
        self.assertEqual((self.root / 'bundle.txt').read_bytes(), b'HELLOWORLD')
        record = read_records(self.root, self.file.name)['bundle']
        blob = self.root / '.buildscope' / 'blobs' / record['outputs']['bundle.txt']
        blob.write_bytes(b'CORRUPTED')
        (self.root / 'bundle.txt').unlink()
        success, log = self.build(tasks)
        self.assertTrue(success, log)
        self.assertIn('restore unavailable: Artifact checksum mismatch', log)
        self.assertEqual(blob.read_bytes(), b'HELLOWORLD')

    def test_cycle_and_workspace_escape_are_rejected(self):
        with self.assertRaisesRegex(ConfigError, r'a -> b -> a'):
            self.configure(CONFIG.replace('[tasks.a]', '[tasks.a]\ndeps = ["b"]')
                                 .replace('[tasks.b]', '[tasks.b]\ndeps = ["a"]'))
        with self.assertRaisesRegex(ConfigError, 'Invalid workspace path'):
            self.configure(CONFIG.replace('outputs = ["a.out"]', 'outputs = ["../a.out"]'))
        with self.assertRaisesRegex(ConfigError, 'output already owned'):
            self.configure(CONFIG.replace('outputs = ["b.out"]', 'outputs = ["a.out"]'))

    def test_failure_blocks_dependents_and_invalidates_previous_result(self):
        tasks = self.configure()
        self.assertTrue(self.build(tasks)[0])
        original = (self.root / 'task.py').read_text(encoding='utf-8')
        self.write('task.py', original + 'raise SystemExit(7)\n')
        success, log = self.build(tasks, jobs=1)
        self.assertFalse(success)
        self.assertIn('[FAIL] a: exit 7', log)
        self.assertNotIn('[RUN] bundle', log)
        self.write('task.py', original)
        success, log = self.build(tasks)
        self.assertTrue(success, log)
        self.assertIn('[RUN] a: no successful result', log)

    def test_parallel_execution_and_workspace_lock(self):
        script = """import sys, time
from pathlib import Path
mine, other = map(Path, sys.argv[1:])
mine.write_bytes(b'done')
deadline = time.monotonic() + 4
while not other.exists():
    if time.monotonic() > deadline:
        raise SystemExit('peer never started')
    time.sleep(.01)
"""
        self.write('peer.py', script)
        tasks = self.configure(CONFIG.replace('"task.py", "a.txt", "a.out"', '"peer.py", "a.out", "b.out"')
                               .replace('"task.py", "b.txt", "b.out"', '"peer.py", "b.out", "a.out"'))
        self.assertTrue(self.build(tasks, jobs=2)[0])
        with transaction(self.root):
            with self.assertRaisesRegex(ConfigError, 'already holds'):
                self.build(tasks)

    def test_declared_environment_and_mutating_inputs(self):
        tasks = self.configure(CONFIG.replace('[tasks.a]', '[tasks.a]\nenv = ["BUILDSCOPE_TEST_INPUT"]'))
        with patch.dict('os.environ', {'BUILDSCOPE_TEST_INPUT': 'first'}):
            self.assertTrue(self.build(tasks)[0])
        with patch.dict('os.environ', {'BUILDSCOPE_TEST_INPUT': 'second'}):
            report = explain(self.root, tasks, ['bundle'], self.file.name)
            self.assertIn('environment changed: BUILDSCOPE_TEST_INPUT', report['a'])
        task = self.configure('''[tasks.edit]
command = ["{python}", "-c", "from pathlib import Path; Path('a.txt').write_bytes(b'new'); Path('a.out').write_bytes(b'old')"]
inputs = ["a.txt"]
outputs = ["a.out"]
''')
        success, log = self.build(task, target='edit')
        self.assertFalse(success)
        self.assertIn('Declared inputs changed', log)

    def test_report_tracks_dependencies_failures_and_safe_destination(self):
        tasks = self.configure()
        destination = self.root / 'trace.json'
        success, log = self.build(tasks, report=destination)
        self.assertTrue(success, log)
        data = json.loads(destination.read_text(encoding='utf-8'))
        self.assertEqual(data['schema_version'], 2)
        self.assertEqual([entry['status'] for entry in data['tasks']], ['executed'] * 3)
        self.assertEqual(len(data['traceEvents']), 3)
        self.assertEqual(data['critical_path']['tasks'][-1], 'bundle')
        entries = {entry['task']: entry for entry in data['tasks']}
        self.assertEqual(entries['a']['timing']['dependency_wait_us'], 0)
        self.assertGreater(entries['bundle']['timing']['dependency_wait_us'], 0)
        self.assertGreater(data['timing_totals']['hashing_us'], 0)
        self.assertTrue(self.build(tasks, jobs=1, force=True, report=destination)[0])
        serial = json.loads(destination.read_text(encoding='utf-8'))
        self.assertGreater(serial['tasks'][1]['timing']['worker_wait_us'], 0)
        for dep in ('a', 'b'):
            self.assertLessEqual(entries[dep]['start_us'] + entries[dep]['duration_us'], entries['bundle']['start_us'])
        self.assertLessEqual(data['critical_path']['duration_us'], data['elapsed_us'])
        self.write('task.py', 'raise SystemExit(7)')
        self.assertFalse(self.build(tasks, jobs=1, report=destination)[0])
        failure = json.loads(destination.read_text(encoding='utf-8'))
        self.assertEqual([entry['status'] for entry in failure['tasks']], ['failed', 'blocked', 'blocked'])
        with self.assertRaisesRegex(ConfigError, 'regular .json'):
            report_path(self.root / 'a.txt', self.file, self.root, tasks)
        with self.assertRaisesRegex(ConfigError, 'overlaps'):
            report_path(self.root / '.buildscope' / 'trace.json', self.file, self.root, tasks)

    def test_gc_preserves_live_artifacts_and_ignores_unrelated_files(self):
        tasks = self.configure()
        self.assertEqual(garbage_collect(self.root), (0, 0))
        self.assertTrue(self.build(tasks)[0])
        self.write('a.txt', 'new')
        self.assertTrue(self.build(tasks)[0])
        unrelated = self.root / '.buildscope' / 'blobs' / 'notes.txt'
        unrelated.write_text('keep', encoding='utf-8')
        expected = garbage_collect(self.root)
        self.assertEqual(expected[0], 2)
        self.assertEqual(garbage_collect(self.root), expected)
        self.assertEqual(garbage_collect(self.root, apply=True), expected)
        self.assertEqual(garbage_collect(self.root), (0, 0))
        self.assertTrue(unrelated.is_file())
        (self.root / 'bundle.txt').unlink()
        self.assertIn('[RESTORE] bundle', self.build(tasks)[1])

    def test_tool_version_change_is_selective_and_probe_runs_once(self):
        self.write('version.txt', '1.0')
        self.write('probe.py', "from pathlib import Path\nwith Path('calls.txt').open('a') as calls:\n    calls.write('probe\\n')\nprint(Path('version.txt').read_text())\n")
        tasks = self.configure('[tools.compiler]\nversion = ["{python}", "probe.py"]\n' +
                               CONFIG.replace('[tasks.a]', '[tasks.a]\ntools = ["compiler"]')
                               .replace('[tasks.bundle]', '[tasks.bundle]\ntools = ["compiler"]'))
        self.assertTrue(self.build(tasks)[0])
        self.assertEqual((self.root / 'calls.txt').read_text().splitlines(), ['probe'])
        self.assertIn('0 executed, 3 cached', self.build(tasks)[1])
        self.write('version.txt', '2.0')
        reasons = explain(self.root, tasks, ['bundle'], self.file.name)
        self.assertIn('tool version changed: compiler', reasons['a'])
        self.assertEqual(reasons['b'], [])
        rebuilt, log = self.build(tasks)
        self.assertTrue(rebuilt, log)
        self.assertIn('[RUN] a: tool version changed: compiler', log)
        self.assertIn('2 executed, 1 cached', log)
        self.assertEqual(len((self.root / 'calls.txt').read_text().splitlines()), 4)
        self.write('probe.py', 'raise SystemExit(7)')
        with self.assertRaisesRegex(ConfigError, 'version probe exited 7'):
            self.build(tasks)
        self.assertIn('1 cached', self.build(tasks, target='b')[1])

    def test_undeclared_tool_is_rejected(self):
        with self.assertRaisesRegex(ConfigError, 'unknown tools missing'):
            self.configure(CONFIG.replace('[tasks.a]', '[tasks.a]\ntools = ["missing"]'))

    def test_generated_deep_graph_plans_without_recursion(self):
        workspace = self.root / 'load'
        count = generate(workspace, layers=1500, width=1, delay_ms=0, input_kib=1)
        _, tasks = load_config(workspace / 'buildscope.toml')
        order = plan(tasks, ['bundle'])
        self.assertEqual(len(order), count)
        self.assertEqual(order[0], 'l0-n0')
        self.assertEqual(order[-1], 'bundle')
        with self.assertRaises(FileExistsError):
            generate(workspace, layers=1, width=1, delay_ms=0, input_kib=1)

    def test_invalid_cache_metadata_rebuilds_and_gc_refuses_to_delete(self):
        tasks = self.configure()
        self.assertTrue(self.build(tasks)[0])
        before = sorted((self.root / '.buildscope' / 'blobs').iterdir())
        with transaction(self.root) as db:
            db.execute("UPDATE results SET data = ? WHERE task = 'a'", ('{"signature":{}',))
        with self.assertRaisesRegex(ConfigError, 'metadata is invalid'):
            garbage_collect(self.root, apply=True)
        self.assertEqual(sorted((self.root / '.buildscope' / 'blobs').iterdir()), before)
        self.assertIn('no successful result', explain(self.root, tasks, ['a'], self.file.name)['a'][0])
        success, log = self.build(tasks)
        self.assertTrue(success, log)
        self.assertIn('[RUN] a', log)
        self.assertIn('0 executed, 3 cached', self.build(tasks)[1])

    def test_output_mode_change_invalidates_the_cache(self):
        self.write('task.py', """import os, sys
from pathlib import Path
dest = Path(sys.argv[2])
if dest.exists():
    os.chmod(dest, 0o644)
dest.write_bytes(Path(sys.argv[1]).read_bytes().upper())
os.chmod(dest, 0o644)
""")
        tasks = self.configure()
        target = self.root / 'a.out'
        self.assertTrue(self.build(tasks, target='a')[0])
        self.addCleanup(lambda: target.chmod(0o644) if target.exists() else None)
        os.chmod(target, 0o444)
        self.assertIn('output mode changed: a.out', explain(self.root, tasks, ['a'], self.file.name)['a'])
        success, log = self.build(tasks, target='a')
        self.assertTrue(success, log)
        self.assertIn('[RUN] a: output mode changed', log)
        self.assertIn('[HIT] a', self.build(tasks, target='a')[1])


if __name__ == '__main__':
    unittest.main()
