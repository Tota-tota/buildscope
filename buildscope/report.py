"""Build reports with task intervals and a dependency-chain estimate."""
import json
import os
import tempfile
from pathlib import Path
from time import perf_counter_ns

from .config import ConfigError, workspace_path


class BuildReport:
    def __init__(self):
        self.start = perf_counter_ns()
        self.entries = {}

    def now(self):
        return (perf_counter_ns() - self.start) // 1_000

    def record(self, task, status, start, reasons=()):
        self.entries[task] = {'status': status, 'start_us': start, 'duration_us': self.now() - start,
                              'reasons': list(reasons)}

    def data(self, order, tasks):
        chains = {}
        events = []
        slots = []
        elapsed = self.now()
        for name in order:
            entry = self.entries[name]
            ancestors = [chains[dep] for dep in tasks[name].deps]
            length, chain = max(ancestors, key=lambda pair: pair[0], default=(0, []))
            own = entry['duration_us'] if entry['status'] in {'executed', 'restored', 'remote-hit'} else 0
            chains[name] = (length + own, [*chain, name] if own else chain)
        duration, chain = max(chains.values(), key=lambda pair: pair[0], default=(0, []))
        intervals = sorted(((name, self.entries[name]) for name in order
                            if self.entries[name]['status'] in {'executed', 'restored', 'remote-hit', 'failed'}),
                           key=lambda item: item[1]['start_us'])
        for name, entry in intervals:
            start = entry['start_us']
            end = start + entry['duration_us']
            lane = next((index for index, free in enumerate(slots) if free <= start), len(slots))
            if lane == len(slots):
                slots.append(end)
            else:
                slots[lane] = end
            events.append({'name': name, 'cat': entry['status'], 'ph': 'X', 'ts': start,
                           'dur': entry['duration_us'], 'pid': 1, 'tid': lane + 1})
        return {'schema_version': 1, 'elapsed_us': elapsed,
                'critical_path': {'tasks': chain, 'duration_us': duration},
                'tasks': [{'task': name, 'dependencies': list(tasks[name].deps), **self.entries[name]} for name in order],
                'traceEvents': events}


def report_path(path, config, root, tasks):
    target = path.resolve()
    if target.suffix.lower() != '.json' or path.is_symlink():
        raise ConfigError('Build report must be a regular .json path')
    reserved = [root / '.git', root / '.buildscope']
    if target == config.resolve() or any(target.is_relative_to(directory) for directory in reserved):
        raise ConfigError('Report path overlaps build configuration or state')
    for task in tasks.values():
        for item in task.inputs + task.outputs:
            used = workspace_path(root, item).resolve()
            if target == used or target.is_relative_to(used) or used.is_relative_to(target):
                raise ConfigError('Report path overlaps a declared input or output')
    return target


def write_report(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(report, stream, indent=2)
            stream.write('\n')
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
