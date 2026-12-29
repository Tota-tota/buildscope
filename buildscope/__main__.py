import argparse
import os
import sqlite3
import sys
import tomllib
from pathlib import Path

from . import __version__
from .cache_server import CacheServer
from .config import ConfigError, load_config, plan
from .engine import explain, garbage_collect, run
from .report import report_path
from .remote import RemoteCache, RemoteError, encoded
from .projects import load_projects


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
    cache_server = commands.add_parser('cache-serve', help='serve a trusted shared cache')
    cache_server.add_argument('--directory', type=Path, required=True)
    cache_server.add_argument('--projects', type=Path, help='TOML with project credentials and limits')
    cache_server.add_argument('--bind', default='127.0.0.1')
    cache_server.add_argument('--port', type=int, default=8500, choices=range(1, 65536), metavar='1..65535')
    gc = commands.add_parser('cache-gc', help='find unused local artifacts')
    gc.add_argument('--apply', action='store_true', help='delete only unreferenced artifact blobs')
    management = commands.add_parser('cache-admin', help='inspect a project or run retention cleanup')
    management.add_argument('operation', choices=('metrics', 'gc'))
    management.add_argument('--remote', required=True)
    management.add_argument('--cache-project', required=True)
    management.add_argument('--apply', action='store_true')
    for action in ('plan', 'explain', 'run'):
        command = commands.add_parser(action)
        command.add_argument('targets', nargs='+')
        if action == 'run':
            command.add_argument('-j', '--jobs', type=positive, default=4)
            command.add_argument('--force', action='store_true')
            command.add_argument('--timeout', type=positive, default=120, help='per task, in seconds')
            command.add_argument('--report', type=Path, metavar='FILE.json', help='write task timings and trace events')
            command.add_argument('--remote', metavar='URL', help='shared cache address')
            command.add_argument('--cache-namespace', help='shared project identifier')
            command.add_argument('--cache-project', help='project on a scoped cache server')
            command.add_argument('--remote-read-only', action='store_true', help='never upload build results')
    args = parser.parse_args(argv)
    try:
        if args.action == 'cache-serve':
            with CacheServer((args.bind, args.port), args.directory, os.getenv('BUILDSCOPE_CACHE_TOKEN'),
                             os.getenv('BUILDSCOPE_CACHE_READ_TOKEN'),
                             projects=load_projects(args.projects) if args.projects else None,
                             admin_token=os.getenv('BUILDSCOPE_CACHE_ADMIN_TOKEN')) as server:
                print(f'BuildScope cache listening on {args.bind}:{args.port}', flush=True)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
            return 0
        if args.action == 'cache-admin':
            client = RemoteCache(args.remote, args.cache_project, os.getenv('BUILDSCOPE_CACHE_TOKEN'),
                                 project=args.cache_project)
            print(encoded(client.management(args.operation, apply=args.apply)).decode())
            return 0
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
            if args.remote is None and (args.cache_namespace or args.remote_read_only or args.cache_project):
                raise ConfigError('Cache project, namespace and read-only mode require --remote')
            remote = RemoteCache(args.remote, args.cache_namespace or args.cache_project, os.getenv('BUILDSCOPE_CACHE_TOKEN'),
                                 read_only=args.remote_read_only, project=args.cache_project) if args.remote else None
            output = report_path(args.report, args.file, root, tasks) if args.report is not None else None
            return 0 if run(root, tasks, args.targets, args.file.resolve().name, jobs=args.jobs,
                            force=args.force, timeout=args.timeout, report_path=output, remote=remote) else 1
    except (ConfigError, RemoteError, OSError, sqlite3.Error, tomllib.TOMLDecodeError, RecursionError) as error:
        print(f'buildscope: {error}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
