"""Use the real release task to demonstrate a cross-workspace hit and integrity fallback."""
import argparse
import hashlib
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import tomllib
from pathlib import Path

from buildscope.cache_server import CacheServer
from buildscope.projects import Policy
from buildscope.remote import RemoteCache, RemoteError, digest


ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--transcript', type=Path)
    parser.add_argument('--runner', type=Path)
    args = parser.parse_args()
    runner = [str(args.runner.resolve())] if args.runner else ['-m', 'buildscope']
    lines = []

    def show(line):
        print(line)
        lines.append(line)

    write_token, read_token = secrets.token_urlsafe(), secrets.token_urlsafe()
    beta_write, beta_read, admin_token = (secrets.token_urlsafe() for _ in range(3))
    policies = {'alpha': Policy(write_token, read_token, 2_000_000, 3600, 10),
                'beta': Policy(beta_write, beta_read, 16, 3600, 10)}
    with (ROOT / 'buildscope.toml').open('rb') as file:
        inputs = tomllib.load(file)['tasks']['package']['inputs']
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory).resolve()
        with CacheServer(('127.0.0.1', 0), base / 'server', projects=policies, admin_token=admin_token) as server:
            worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05})
            worker.start()

            url = f'http://127.0.0.1:{server.server_port}'

            def build(name, token, *, read_only=False, project='alpha'):
                workspace = base / name
                for filename in inputs:
                    target = workspace / filename
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(ROOT / filename, target)
                options = ['--remote', url, '--cache-project', project]
                if read_only:
                    options.append('--remote-read-only')
                show(f'\n=== {name}: starts without a local cache or package ===')
                command = [sys.executable, *runner, '-f', str(workspace / 'buildscope.toml'), 'run', 'package', *options]
                process = subprocess.run(command, cwd=ROOT, env={**os.environ, 'BUILDSCOPE_CACHE_TOKEN': token},
                                         capture_output=True, text=True, check=False)
                show(process.stdout.rstrip())
                if process.returncode:
                    raise SystemExit(process.stderr or process.returncode)
                return (workspace / 'dist' / 'buildscope.pyz').read_bytes(), process.stdout

            try:
                fresh, built = build('publisher', write_token)
                fetched, received = build('clean-reader', read_token, read_only=True)
                if '1 executed' not in built or '[REMOTE HIT] package' not in received or '0 executed' not in received:
                    raise SystemExit('Expected one build and a remote hit without executing the package task')
                checksum = hashlib.sha256(fresh).hexdigest()
                alpha = RemoteCache(url, 'alpha', write_token, project='alpha')
                admin = RemoteCache(url, 'alpha', admin_token, project='alpha')
                foreign = RemoteCache(url, 'alpha', beta_read, project='alpha')
                try:
                    foreign.request('blobs', checksum)
                except RemoteError as error:
                    if 'HTTP 403' not in str(error):
                        raise
                    show('\nBeta reader requesting the known Alpha blob: HTTP 403')
                else:
                    raise SystemExit('Cross-project read unexpectedly succeeded')
                beta_result, beta_log = build('beta-under-quota-pressure', beta_write, project='beta')
                if 'HTTP 507' not in beta_log or beta_result != fresh:
                    raise SystemExit('Quota rejection must leave the local build usable')
                (server.project_path('alpha') / 'blobs' / checksum).write_bytes(b'deliberately corrupted demo bytes')
                show('\nCorrupted one object in the temporary server storage.')
                repaired, recovered = build('reader-after-corruption', read_token, read_only=True)
                if '[REMOTE REJECT] package: HTTP 422 for blobs' not in recovered or '1 executed' not in recovered:
                    raise SystemExit('Expected corrupt cache data to be rejected and rebuilt locally')
                if fetched != fresh or repaired != fresh:
                    raise SystemExit('Package bytes differ')
                alpha.request('blobs', checksum, fresh)
                orphan = digest(b'unreferenced output')
                alpha.request('blobs', orphan, b'unreferenced output')
                os.utime(server.object_path('blobs', orphan, 'alpha'), (1, 1))
                preview = admin.management('gc')
                applied = admin.management('gc', apply=True)
                if preview['orphan_blobs'] != 1 or not applied['applied'] or alpha.request('blobs', checksum) != fresh:
                    raise SystemExit('Cleanup must preserve live output and reclaim the orphan')
                show(f'\nGC preview: {preview}; applied: {applied}')
                stats = admin.management('metrics')
                if not (stats['result_hits'] and stats['denied'] and stats['corrupt_objects'] and stats['gc_runs']):
                    raise SystemExit('Missing expected project counters')
                show(f'Alpha metrics: {stats}')
                show(f'\nPublisher, verified download and local rebuild are byte-identical: {checksum}')
            finally:
                server.shutdown()
                worker.join()
    if args.transcript:
        args.transcript.write_text('\n'.join(lines) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
