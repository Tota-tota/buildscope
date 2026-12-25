"""Generate a shareable transcript by running the real CLI in two temporary workspaces."""
import argparse
import hashlib
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent
FIXTURE = ('buildscope.toml', 'build.py', 'catalog.txt', 'prices.txt', 'price_compiler.py', 'price-compiler.version')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--transcript', type=Path)
    parser.add_argument('--report', type=Path, help='save timings from the cold build')
    parser.add_argument('--runner', type=Path, help='execute a built .pyz instead of the source module')
    args = parser.parse_args()
    transcript = []
    runner = [str(args.runner.resolve())] if args.runner else ['-m', 'buildscope']
    runner_label = args.runner.name if args.runner else '-m buildscope'

    def show(line):
        print(line)
        transcript.append(line)

    def call(title, workspace, *options):
        show(f'\n=== {title} ===')
        display = list(options)
        if '--report' in display:
            position = display.index('--report') + 1
            display[position] = Path(display[position]).name
        show(f'$ python {runner_label} -f {workspace.name}/buildscope.toml {" ".join(display)}')
        result = subprocess.run([sys.executable, *runner, '-f', str(workspace / 'buildscope.toml'),
                                 *options], cwd=ROOT, text=True, capture_output=True, check=False)
        show(result.stdout.rstrip())
        if result.returncode:
            raise SystemExit(result.stderr or result.returncode)
        return result.stdout

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        incremental, clean = base / 'incremental', base / 'clean'
        incremental.mkdir()
        clean.mkdir()
        for name in FIXTURE:
            shutil.copyfile(ROOT / 'examples' / name, incremental / name)
        report_args = ('--report', str(args.report.resolve())) if args.report else ()
        call('Cold build', incremental, 'run', 'bundle', '-j', '2', *report_args)
        warm = call('Unchanged inputs', incremental, 'run', 'bundle', '-j', '2')
        if '0 executed, 3 cached' not in warm:
            raise SystemExit('Expected all tasks to be cached')
        (incremental / 'prices.txt').write_text('notebook=1400\npen=300\n', encoding='utf-8')
        call('Change only prices.txt and explain', incremental, 'explain', 'bundle')
        update = call('Incremental build', incremental, 'run', 'bundle', '-j', '2')
        if '2 executed, 1 cached' not in update or '[HIT] catalog' not in update:
            raise SystemExit('Expected the catalog branch to be a cache hit')
        (incremental / 'out/store.json').unlink()
        restored = call('Delete store.json and restore it from the artifact cache', incremental, 'run', 'bundle', '-j', '2')
        if '0 executed, 2 cached, 1 restored' not in restored:
            raise SystemExit('Expected the missing bundle to be restored without execution')
        before_upgrade = (incremental / 'out/store.json').read_bytes()
        (incremental / 'price-compiler.version').write_text('2.0\n', encoding='utf-8')
        version_report = call('Upgrade price-compiler 1.0 -> 2.0 at the same command path', incremental, 'explain', 'bundle')
        if 'tool version changed: price-compiler' not in version_report:
            raise SystemExit('Expected explain to detect the compiler version change')
        upgraded = call('Rebuild after the tool upgrade', incremental, 'run', 'bundle', '-j', '2')
        if '2 executed, 1 cached' not in upgraded or '[HIT] catalog' not in upgraded:
            raise SystemExit('Expected only prices and bundle to rebuild after the upgrade')
        for name in FIXTURE:
            shutil.copyfile(incremental / name, clean / name)
        call('Full build in a separate empty workspace', clean, 'run', 'bundle', '-j', '2')
        first = (incremental / 'out/store.json').read_bytes()
        second = (clean / 'out/store.json').read_bytes()
        if first != second:
            raise SystemExit('Incremental and clean output differ')
        if first == before_upgrade:
            raise SystemExit('Expected the new compiler version to change the output')
        show(f'\nIdentical output bytes: SHA-256 {hashlib.sha256(first).hexdigest()}')
    if args.transcript is not None:
        args.transcript.write_text('\n'.join(transcript) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
