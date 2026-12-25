"""Measure scheduler overlap with a controlled, I/O-like synthetic workload."""
import argparse
import json
import statistics
import tempfile
from pathlib import Path
from time import perf_counter

from buildscope.config import load_config
from buildscope.engine import run


def sample(root, jobs):
    script = '\n'.join((
        'import sys, time', 'from pathlib import Path',
        'time.sleep(0.2)', "Path(sys.argv[1]).write_text('ok', encoding='utf-8')",
    ))
    (root / 'step.py').write_text(script, encoding='utf-8')
    nodes = [f'''[tasks.branch{i}]
command = ["{{python}}", "step.py", "result-{i}.txt"]
inputs = ["step.py"]
outputs = ["result-{i}.txt"]
''' for i in range(8)]
    config = root / 'buildscope.toml'
    config.write_text('\n'.join(nodes), encoding='utf-8')
    _, tasks = load_config(config)
    started = perf_counter()
    if not run(root, tasks, tuple(tasks), config.name, jobs=jobs, force=False, timeout=20, emit=lambda _: None):
        raise RuntimeError('Benchmark task failed')
    elapsed = perf_counter() - started
    if any((root / f'result-{i}.txt').read_text(encoding='utf-8') != 'ok' for i in range(8)):
        raise RuntimeError('Unexpected benchmark output')
    return elapsed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    samples = {1: [], 4: []}
    for trial in range(3):
        for jobs in ((1, 4) if trial % 2 == 0 else (4, 1)):
            with tempfile.TemporaryDirectory() as directory:
                samples[jobs].append(sample(Path(directory).resolve(), jobs))
    serial, parallel = (statistics.median(samples[jobs]) for jobs in (1, 4))
    result = {'workload': '8 independent tasks with 200 ms of simulated wait per task; 3 cold runs per setting',
              'seconds': {jobs: [round(value, 3) for value in values] for jobs, values in samples.items()},
              'median_speedup': round(serial / parallel, 2)}
    result_text = json.dumps(result, indent=2) + '\n'
    print(result_text, end='')
    if args.output:
        args.output.write_text(result_text, encoding='utf-8')


if __name__ == '__main__':
    main()
