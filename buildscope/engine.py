"""Content-based invalidation and a bounded dependency scheduler."""
import hashlib
import json
import os
import platform
import stat
import shutil
import sqlite3
import subprocess
from collections import defaultdict
from heapq import heappop, heappush
from time import perf_counter_ns
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import closing, contextmanager
from pathlib import Path

from .artifacts import Artifacts
from .config import ConfigError, plan, workspace_path
from .report import BuildReport, write_report
from .remote import HEX, RemoteError


def digest(value):
    encoded = json.dumps(value, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def file_hash(path, timing):
    started = perf_counter_ns()
    try:
        with path.open('rb') as stream:
            return hashlib.file_digest(stream, 'sha256').hexdigest()
    finally:
        if timing is not None:
            timing['hashing_us'] += (perf_counter_ns() - started) // 1_000


def hashes(root, paths, *, required=False, timing=None):
    result = {}
    for item in paths:
        path = workspace_path(root, item)
        if not path.is_file():
            if required:
                raise ConfigError(f'Missing file: {item}')
            continue
        result[item] = file_hash(path, timing)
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


def signature(task, root, dependencies, env, versions, timing=None):
    current = {
        'command': [*task.command], 'executable': executable_path(task.command[0], root, env),
        'declared_outputs': [*task.outputs],
        'inputs': hashes(root, task.inputs, required=True, timing=timing),
        'dependencies': {name: digest(dependencies[name]) for name in task.deps},
        'environment': {name: digest(env.get(name)) for name in task.env},
    }
    if task.tools:
        current['tools'] = {tool.name: versions[tool.name] for tool in task.tools}
    if task.shared:
        def binary_identity(path):
            return file_hash(Path(path), timing)

        current['platform'] = [platform.system(), platform.machine(), *platform.libc_ver()]
        # Only executable locations are normalized. Arguments and version text must be stable.
        current['command'][0] = Path(current['executable']).name
        current['executable'] = binary_identity(current['executable'])
        current['tools'] = {name: {'command': [Path(tool['executable']).name, *tool['command'][1:]],
                                   'executable': binary_identity(tool['executable']), 'version': tool['version']}
                            for name, tool in current['tools'].items()}
    return current


def output_modes(root, outputs):
    return {item: stat.S_IMODE(workspace_path(root, item).stat().st_mode) & 0o777 for item in outputs}


def differences(before, current, outputs, modes=()):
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
        elif key in modes and key in before.get('modes', {}) and modes[key] != before['modes'][key]:
            reasons.append(f'output mode changed: {key}')
    return reasons


def state_path(root: Path):
    path = root / '.buildscope' / 'state.sqlite3'
    if path.parent.is_symlink() or path.is_symlink() or path.resolve() != path:
        raise ConfigError('Build state must be a regular path inside .buildscope')
    return path


def read_result(data):
    try:
        record = json.loads(data)
        signature = record['signature']
        outputs = record['outputs']
        if (not isinstance(signature, dict) or not isinstance(outputs, dict) or not outputs
                or not all(field in signature for field in ('command', 'executable', 'declared_outputs'))
                or not isinstance(signature['declared_outputs'], list)
                or set(signature['declared_outputs']) != outputs.keys()
                or not all(isinstance(signature.get(field), dict) for field in ('inputs', 'dependencies', 'environment'))
                or not isinstance(signature.get('tools', {}), dict)
                or any(not isinstance(tool, dict) or 'version' not in tool for tool in signature.get('tools', {}).values())
                or any(not isinstance(checksum, str) or not HEX.fullmatch(checksum) for checksum in outputs.values())):
            return None
        if 'modes' in record:
            modes = record['modes']
            if (not isinstance(modes, dict) or modes.keys() != outputs.keys()
                    or any(type(mode) is not int or not 0 <= mode <= 0o777 for mode in modes.values())):
                return None
        return record
    except (ValueError, TypeError, KeyError, RecursionError):
        return None


def records(db, namespace):
    return {name: parsed for name, data in db.execute(
        'SELECT task, data FROM results WHERE config = ?', (namespace,))
            if (parsed := read_result(data)) is not None}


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
        live = set()
        for (value,) in rows:
            result = read_result(value)
            if result is None:
                raise ConfigError('Local cache metadata is invalid; cleanup stopped. Rebuild affected tasks first.')
            live.update(result['outputs'].values())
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
                modes = output_modes(root, outputs)
                missing = artifacts.candidates(saved.get(name), current, outputs, modes)
                reasons = ([f'can restore missing output: {item}' for item in missing]
                           if missing else differences(saved.get(name), current, outputs, modes))
            except (ConfigError, OSError) as error:
                reasons = [str(error)]
        if reasons:
            pending.add(name)
        report[name] = reasons
    return report


def execute(task, root, env, timeout, current, executable, timing):
    completed = subprocess.run((executable, *task.command[1:]), cwd=root, env=env, shell=False, check=False,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               errors='replace', timeout=timeout)
    if completed.returncode:
        raise ConfigError(f'exit {completed.returncode}\n{completed.stdout.rstrip()}')
    try:
        if hashes(root, task.inputs, required=True, timing=timing) != current['inputs']:
            raise ConfigError('Declared inputs changed while the task was running')
        return hashes(root, task.outputs, required=True, timing=timing), completed.stdout.rstrip()
    except ConfigError as error:
        raise ConfigError(f'{error}\n{completed.stdout.rstrip()}'.rstrip()) from error


def run(root, tasks, targets, namespace, *, jobs, force, timeout, emit=print, report_path=None, remote=None):
    report = BuildReport()
    names = plan(tasks, targets)
    report.planning_us = report.now()
    env = dict(os.environ)
    done, active, errors = {}, {}, []
    executed = cached = restored = remote_hits = 0
    artifacts = Artifacts(root)
    index = {name: position for position, name in enumerate(names)}
    counts = {name: len(tasks[name].deps) for name in names}
    consumers = defaultdict(list)
    ready = []
    ready_at = {}
    for name in names:
        for dep in tasks[name].deps:
            consumers[dep].append(name)
        if not counts[name]:
            heappush(ready, (index[name], name))

    def finish(name, result):
        done[name] = result
        finished = report.now()
        for consumer in consumers[name]:
            counts[consumer] -= 1
            if not counts[consumer]:
                ready_at[consumer] = finished
                heappush(ready, (index[consumer], consumer))

    with transaction(root) as db, ThreadPoolExecutor(max_workers=jobs) as pool:
        saved = records(db, namespace)
        versions = probe_tools(root, tasks, names, env)
        remaining = dict.fromkeys(names)
        scheduled_at = report.now()
        while remaining or active:
            if not errors:
                while ready and len(active) < jobs:
                    _, name = heappop(ready)
                    task = tasks[name]
                    del remaining[name]
                    started = report.now()
                    available = ready_at.get(name, scheduled_at)
                    timing = {'dependency_wait_us': available - scheduled_at,
                              'worker_wait_us': started - available, 'hashing_us': 0}
                    try:
                        current = signature(task, root, done, env, versions, timing)
                        outputs = hashes(root, task.outputs, timing=timing)
                        modes = output_modes(root, outputs)
                        reasons = ['forced rebuild'] if force else differences(saved.get(name), current, outputs, modes)
                        missing = [] if force else artifacts.candidates(saved.get(name), current, outputs, modes)
                    except (ConfigError, OSError, RuntimeError) as error:
                        errors.append(f'{name}: {error}')
                        report.record(name, 'failed', started, timing=timing)
                        break
                    if not reasons:
                        finish(name, saved[name])
                        cached += 1
                        report.record(name, 'cached', started, timing=timing)
                        emit(f'[HIT] {name}')
                        continue
                    if missing:
                        try:
                            artifacts.restore(saved[name], missing)
                        except (ConfigError, OSError) as error:
                            reasons.append(f'restore unavailable: {error}')
                        else:
                            finish(name, saved[name])
                            restored += 1
                            report.record(name, 'restored', started, reasons, timing)
                            emit(f'[RESTORE] {name}: {", ".join(missing)}')
                            continue
                    if remote and task.shared and not force:
                        try:
                            result = remote.restore(root, artifacts, task, current, outputs)
                        except (RemoteError, ConfigError, OSError, RuntimeError) as error:
                            emit(f'[REMOTE REJECT] {name}: {error}')
                        else:
                            if result is not None:
                                finish(name, result)
                                db.execute('INSERT OR REPLACE INTO results VALUES (?, ?, ?)',
                                           (namespace, name, json.dumps(result)))
                                remote_hits += 1
                                report.record(name, 'remote-hit', started, reasons, timing)
                                emit(f'[REMOTE HIT] {name}')
                                continue
                    emit(f'[RUN] {name}: {"; ".join(reasons)}')
                    db.execute('DELETE FROM results WHERE config = ? AND task = ?', (namespace, name))
                    executable = executable_path(task.command[0], root, env) if task.shared else current['executable']
                    future = pool.submit(execute, task, root, env, timeout, current, executable, timing)
                    active[future] = (name, current, started, reasons, timing)
                    executed += 1
            if active:
                completed, _ = wait(active, return_when=FIRST_COMPLETED)
                for future in sorted(completed, key=lambda item: active[item][0]):
                    name, current, started, reasons, timing = active.pop(future)
                    try:
                        outputs, messages = future.result()
                        modes = artifacts.save(outputs)
                    except (ConfigError, OSError, subprocess.TimeoutExpired) as error:
                        errors.append(f'{name}: {error}')
                        report.record(name, 'failed', started, reasons, timing)
                        continue
                    if messages:
                        emit(f'[{name}] {messages}')
                    result = {'signature': current, 'outputs': outputs, 'modes': modes}
                    report.record(name, 'executed', started, reasons, timing)
                    finish(name, result)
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
