"""Content-based invalidation and a bounded dependency scheduler."""
import hashlib
import json
import os
import platform
import shutil
import sqlite3
import subprocess
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from pathlib import Path

from .artifacts import Artifacts
from .config import ConfigError, plan, workspace_path
from .report import BuildReport, write_report
from .remote import RemoteError


def digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def hashes(root, paths, *, required=False):
    result = {}
    for item in paths:
        path = workspace_path(root, item)
        if not path.is_file():
            if required:
                raise ConfigError(f'Missing file: {item}')
            continue
        with path.open('rb') as stream:
            result[item] = hashlib.file_digest(stream, 'sha256').hexdigest()
    return result


def executable_path(command, root, env):
    search = os.pathsep.join(str(root / entry) for entry in os.get_exec_path(env))
    executable = shutil.which(str(root / command) if os.path.dirname(command) else command, path=search)
    if executable is None:
        raise ConfigError(f'Executable not found: {command}')
    return executable


def probe_tools(root, tasks, order, env):
    tools = {tool.name: tool for name in order for tool in tasks[name].tools}
    versions = {}
    for name, tool in sorted(tools.items()):
        try:
            executable = executable_path(tool.version[0], root, env)
            result = subprocess.run((executable, *tool.version[1:]), cwd=root, env=env, shell=False,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10, check=False)
        except (OSError, subprocess.TimeoutExpired, ConfigError) as error:
            raise ConfigError(f'Tool {name}: version probe failed: {error}') from error
        if result.returncode:
            raise ConfigError(f'Tool {name}: version probe exited {result.returncode}')
        version = result.stdout.decode('utf-8', errors='replace').replace('\r\n', '\n').strip()
        if not version or len(result.stdout) > 8192:
            raise ConfigError(f'Tool {name}: expected nonempty version output of at most 8 KiB')
        versions[name] = {'command': list(tool.version), 'executable': executable, 'version': version}
    return versions


def signature(task, root, dependencies, env, versions):
    current = {
        'command': [*task.command], 'executable': executable_path(task.command[0], root, env),
        'declared_outputs': [*task.outputs],
        'inputs': hashes(root, task.inputs, required=True),
        'dependencies': {name: digest(dependencies[name]) for name in task.deps},
        'environment': {name: digest(env.get(name)) for name in task.env},
    }
    if task.tools:
        current['tools'] = {tool.name: versions[tool.name] for tool in task.tools}
    if task.shared:
        def binary_identity(path):
            with Path(path).open('rb') as executable:
                return hashlib.file_digest(executable, 'sha256').hexdigest()

        current['platform'] = [platform.system(), platform.machine(), *platform.libc_ver()]
        # Only executable locations are normalized. Arguments and version text must be stable.
        current['command'][0] = Path(current['executable']).name
        current['executable'] = binary_identity(current['executable'])
        current['tools'] = {name: {'command': [Path(tool['executable']).name, *tool['command'][1:]],
                                   'executable': binary_identity(tool['executable']), 'version': tool['version']}
                            for name, tool in current['tools'].items()}
    return current


def differences(before, current, outputs):
    if before is None:
        return ['no successful result in cache']
    previous = before['signature']
    reasons = []
    if previous['command'] != current['command'] or previous['executable'] != current['executable']:
        reasons.append('command changed')
    if previous['declared_outputs'] != current['declared_outputs']:
        reasons.append('output declarations changed')
    if previous.get('platform') != current.get('platform'):
        reasons.append('shared execution platform changed')
    for field, label in [('inputs', 'input'), ('dependencies', 'dependency'), ('environment', 'environment')]:
        old, new = previous[field], current[field]
        reasons.extend(f'{label} changed: {key}' for key in sorted(old.keys() | new.keys()) if old.get(key) != new.get(key))
    old_tools, new_tools = previous.get('tools', {}), current.get('tools', {})
    for name in sorted(old_tools.keys() | new_tools.keys()):
        old, new = old_tools.get(name), new_tools.get(name)
        if old != new:
            reason = 'tool version changed' if old and new and old['version'] != new['version'] else 'tool probe changed'
            reasons.append(f'{reason}: {name}')
    for key, value in before['outputs'].items():
        if key not in outputs:
            reasons.append(f'output missing: {key}')
        elif outputs[key] != value:
            reasons.append(f'output changed: {key}')
    return reasons


def state_path(root: Path):
    path = root / '.buildscope' / 'state.sqlite3'
    if path.parent.is_symlink() or path.is_symlink() or path.resolve() != path:
        raise ConfigError('Build state must be a regular path inside .buildscope')
    return path


def records(db, namespace):
    return {name: json.loads(data) for name, data in db.execute(
        'SELECT task, data FROM results WHERE config = ?', (namespace,))}


@contextmanager
def transaction(root):
    path = state_path(root)
    path.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(path, timeout=0)) as db, db:
        try:
            db.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                raise ConfigError('A build already holds the workspace cache lock') from error
            raise
        db.execute('''CREATE TABLE IF NOT EXISTS results (
            config TEXT NOT NULL, task TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (config, task))''')
        yield db


def read_records(root, namespace):
    path = state_path(root)
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        table = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'results'").fetchone()
        return records(db, namespace) if table else {}


def garbage_collect(root, *, apply=False):
    path = state_path(root)
    artifacts = Artifacts(root)

    def scan(db):
        table = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'results'").fetchone()
        rows = db.execute('SELECT data FROM results') if table else ()
        live = {digest for (value,) in rows for digest in json.loads(value)['outputs'].values()}
        entries = [(entry, entry.stat().st_size) for entry in artifacts.unreferenced(live)]
        if apply:
            for entry, _ in entries:
                entry.unlink()
        return len(entries), sum(size for _, size in entries)

    if not path.is_file():
        return 0, 0
    if apply:
        with transaction(root) as db:
            return scan(db)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
        return scan(db)


def explain(root, tasks, targets, namespace):
    saved = read_records(root, namespace)
    env, pending, report = dict(os.environ), set(), {}
    order = plan(tasks, targets)
    versions = probe_tools(root, tasks, order, env)
    artifacts = Artifacts(root)
    for name in order:
        task = tasks[name]
        dirty = [item for item in task.deps if item in pending]
        if dirty:
            reasons = [f'dependency scheduled: {item}' for item in dirty]
        else:
            try:
                current = signature(task, root, saved, env, versions)
                outputs = hashes(root, task.outputs)
                missing = artifacts.candidates(saved.get(name), current, outputs)
                reasons = ([f'can restore missing output: {item}' for item in missing]
                           if missing else differences(saved.get(name), current, outputs))
            except (ConfigError, OSError) as error:
                reasons = [str(error)]
        if reasons:
            pending.add(name)
        report[name] = reasons
    return report


def execute(task, root, env, timeout, current, executable):
    completed = subprocess.run((executable, *task.command[1:]), cwd=root, env=env, shell=False, check=False,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               errors='replace', timeout=timeout)
    if completed.returncode:
        raise ConfigError(f'exit {completed.returncode}\n{completed.stdout.rstrip()}')
    try:
        if hashes(root, task.inputs, required=True) != current['inputs']:
            raise ConfigError('Declared inputs changed while the task was running')
        return hashes(root, task.outputs, required=True), completed.stdout.rstrip()
    except ConfigError as error:
        raise ConfigError(f'{error}\n{completed.stdout.rstrip()}'.rstrip()) from error


def run(root, tasks, targets, namespace, *, jobs, force, timeout, emit=print, report_path=None, remote=None):
    names = plan(tasks, targets)
    env = dict(os.environ)
    done, active, errors = {}, {}, []
    executed = cached = restored = remote_hits = 0
    artifacts = Artifacts(root)
    report = BuildReport()
    with transaction(root) as db, ThreadPoolExecutor(max_workers=jobs) as pool:
        saved = records(db, namespace)
        versions = probe_tools(root, tasks, names, env)
        remaining = dict.fromkeys(names)
        while remaining or active:
            if not errors:
                for name in tuple(remaining):
                    if len(active) >= jobs:
                        break
                    task = tasks[name]
                    if not all(dep in done for dep in task.deps):
                        continue
                    del remaining[name]
                    started = report.now()
                    try:
                        current = signature(task, root, done, env, versions)
                        outputs = hashes(root, task.outputs)
                        reasons = ['forced rebuild'] if force else differences(saved.get(name), current, outputs)
                        missing = [] if force else artifacts.candidates(saved.get(name), current, outputs)
                    except (ConfigError, OSError, RuntimeError) as error:
                        errors.append(f'{name}: {error}')
                        report.record(name, 'failed', started)
                        break
                    if not reasons:
                        done[name] = saved[name]
                        cached += 1
                        report.record(name, 'cached', started)
                        emit(f'[HIT] {name}')
                        continue
                    if missing:
                        try:
                            artifacts.restore(saved[name], missing)
                        except (ConfigError, OSError) as error:
                            reasons.append(f'restore unavailable: {error}')
                        else:
                            done[name] = saved[name]
                            restored += 1
                            report.record(name, 'restored', started, reasons)
                            emit(f'[RESTORE] {name}: {", ".join(missing)}')
                            continue
                    if remote and task.shared and not force:
                        try:
                            result = remote.restore(root, artifacts, task, current, outputs)
                        except (RemoteError, ConfigError, OSError, RuntimeError) as error:
                            emit(f'[REMOTE REJECT] {name}: {error}')
                        else:
                            if result is not None:
                                done[name] = result
                                db.execute('INSERT OR REPLACE INTO results VALUES (?, ?, ?)',
                                           (namespace, name, json.dumps(result)))
                                remote_hits += 1
                                report.record(name, 'remote-hit', started, reasons)
                                emit(f'[REMOTE HIT] {name}')
                                continue
                    emit(f'[RUN] {name}: {"; ".join(reasons)}')
                    db.execute('DELETE FROM results WHERE config = ? AND task = ?', (namespace, name))
                    executable = executable_path(task.command[0], root, env) if task.shared else current['executable']
                    future = pool.submit(execute, task, root, env, timeout, current, executable)
                    active[future] = (name, current, started, reasons)
                    executed += 1
            if active:
                completed, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in sorted(completed, key=lambda item: active[item][0]):
                    name, current, started, reasons = active.pop(future)
                    try:
                        outputs, messages = future.result()
                        modes = artifacts.save(outputs)
                    except (ConfigError, OSError, subprocess.TimeoutExpired) as error:
                        errors.append(f'{name}: {error}')
                        report.record(name, 'failed', started, reasons)
                        continue
                    if messages:
                        emit(f'[{name}] {messages}')
                    result = {'signature': current, 'outputs': outputs, 'modes': modes}
                    done[name] = result
                    report.record(name, 'executed', started, reasons)
                    db.execute('INSERT INTO results VALUES (?, ?, ?)', (namespace, name, json.dumps(result)))
                    if remote and tasks[name].shared:
                        try:
                            remote.publish(artifacts, tasks[name], result)
                        except (RemoteError, ConfigError, OSError) as error:
                            emit(f'[REMOTE SKIP] {name}: {error}')
            elif errors:
                break
    for error in errors:
        emit(f'[FAIL] {error}')
    if report_path is not None:
        for name in remaining:
            report.record(name, 'blocked', report.now())
        write_report(report_path, report.data(names, tasks))
    emit(f'{executed} executed, {cached} cached, {restored} restored, {len(errors)} failed, {len(remaining)} blocked'
         + (f', {remote_hits} remote hits' if remote else ''))
    return not errors
