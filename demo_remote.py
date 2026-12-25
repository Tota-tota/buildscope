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
    with (ROOT / 'buildscope.toml').open('rb') as file:
        inputs = tomllib.load(file)['tasks']['package']['inputs']
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory).resolve()
        with CacheServer(('127.0.0.1', 0), base / 'server', write_token, read_token) as server:
            worker = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05})
            worker.start()

            def build(name, token, *, read_only=False):
                workspace = base / name
                for filename in inputs:
                    target = workspace / filename
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(ROOT / filename, target)
                options = ['--remote', f'http://127.0.0.1:{server.server_port}', '--cache-namespace', 'buildscope-demo']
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
                (server.directory / 'blobs' / checksum).write_bytes(b'deliberately corrupted demo bytes')
                show('\nCorrupted one object in the temporary server storage.')
                repaired, recovered = build('reader-after-corruption', read_token, read_only=True)
                if '[REMOTE REJECT] package: blob checksum mismatch' not in recovered or '1 executed' not in recovered:
                    raise SystemExit('Expected corrupt cache data to be rejected and rebuilt locally')
                if fetched != fresh or repaired != fresh:
                    raise SystemExit('Package bytes differ')
                show(f'\nPublisher, verified download and local rebuild are byte-identical: {checksum}')
            finally:
                server.shutdown()
                worker.join()
    if args.transcript:
        args.transcript.write_text('\n'.join(lines) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
