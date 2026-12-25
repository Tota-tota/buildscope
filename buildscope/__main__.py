import argparse
import sqlite3
import sys
import tomllib
from pathlib import Path

from . import __version__
from .config import ConfigError, load_config, plan
from .engine import explain, garbage_collect, run
from .report import report_path


def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError('must be a positive integer')
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(description='Explainable incremental task runner')
    parser.add_argument('--version', action='version', version=f'BuildScope {__version__}')
    parser.add_argument('-f', '--file', type=Path, default=Path('buildscope.toml'))
    commands = parser.add_subparsers(dest='action', required=True)
    gc = commands.add_parser('cache-gc', help='find unused local artifacts')
    gc.add_argument('--apply', action='store_true', help='delete only unreferenced artifact blobs')
    for action in ('plan', 'explain', 'run'):
        command = commands.add_parser(action)
        command.add_argument('targets', nargs='+')
        if action == 'run':
            command.add_argument('-j', '--jobs', type=positive, default=4)
            command.add_argument('--force', action='store_true')
            command.add_argument('--timeout', type=positive, default=120, help='per task, in seconds')
            command.add_argument('--report', type=Path, metavar='FILE.json', help='write task timings and trace events')
    args = parser.parse_args(argv)
    try:
        if args.action == 'cache-gc':
            count, size = garbage_collect(args.file.resolve().parent, apply=args.apply)
            verb = 'Removed' if args.apply else 'Would remove'
            print(f'{verb} {count} unreferenced artifacts ({size} bytes)')
            return 0
        root, tasks = load_config(args.file)
        if args.action == 'plan':
            print('\n'.join(plan(tasks, args.targets)))
        elif args.action == 'explain':
            for name, reasons in explain(root, tasks, args.targets, args.file.resolve().name).items():
                print(f'[RUN] {name}: {"; ".join(reasons)}' if reasons else f'[HIT] {name}')
        else:
            output = report_path(args.report, args.file, root, tasks) if args.report is not None else None
            return 0 if run(root, tasks, args.targets, args.file.resolve().name, jobs=args.jobs,
                            force=args.force, timeout=args.timeout, report_path=output) else 1
    except (ConfigError, OSError, sqlite3.Error, tomllib.TOMLDecodeError, RecursionError) as error:
        print(f'buildscope: {error}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
