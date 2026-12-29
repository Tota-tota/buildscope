"""Generate a runnable, deterministic layered workload in a new directory."""
import argparse
import json
from pathlib import Path


WORKER = '''import hashlib, sys, time
from pathlib import Path

output, delay, *inputs = sys.argv[1:]
time.sleep(int(delay) / 1000)
digests = [hashlib.sha256(Path(source).read_bytes()).hexdigest() for source in inputs]
target = Path(output)
target.parent.mkdir(exist_ok=True)
target.write_bytes(('\\n'.join(digests) + '\\n').encode())
'''


def generate(directory, *, layers, width, delay_ms, input_kib):
    if not 1 <= layers <= 5000 or not 1 <= width <= 256 or layers * width > 10_000:
        raise ValueError('Choose 1–5000 layers, width 1–256, and at most 10,000 layer tasks')
    if not 0 <= delay_ms <= 1000 or not 1 <= input_kib <= 4096:
        raise ValueError('Use delay 0–1000 ms and input size 1–4096 KiB')
    directory.mkdir(parents=True)
    (directory / 'worker.py').write_text(WORKER, encoding='utf-8')
    (directory / 'seed.bin').write_bytes(b'x' * 1024 * input_kib)
    graph = {}
    blocks = []

    def add(name, deps):
        graph[name] = deps
        inputs = [f'out/{dep}.txt' for dep in deps] or ['seed.bin']
        output = f'out/{name}.txt'
        command = ['{python}', 'worker.py', output, str(delay_ms), *inputs]
        blocks.append('\n'.join((f'[tasks.{name}]', f'command = {json.dumps(command)}',
                                 f'deps = {json.dumps(deps)}', f'inputs = {json.dumps(["worker.py", *inputs])}',
                                 f'outputs = {json.dumps([output])}')))

    for layer in range(layers):
        for column in range(width):
            deps = [] if not layer else list(dict.fromkeys((f'l{layer-1}-n{column}',
                                                           f'l{layer-1}-n{(column+1) % width}')))
            add(f'l{layer}-n{column}', deps)
    add('bundle', [f'l{layers-1}-n{column}' for column in range(width)])
    (directory / 'graph.json').write_text(json.dumps(graph, indent=2) + '\n', encoding='utf-8')
    (directory / 'buildscope.toml').write_text('\n\n'.join(blocks) + '\n', encoding='utf-8')
    return len(graph)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('directory', type=Path)
    parser.add_argument('--layers', type=int, default=10)
    parser.add_argument('--width', type=int, default=8)
    parser.add_argument('--delay-ms', type=int, default=20)
    parser.add_argument('--input-kib', type=int, default=64)
    args = parser.parse_args()
    try:
        count = generate(args.directory, layers=args.layers, width=args.width,
                         delay_ms=args.delay_ms, input_kib=args.input_kib)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    print(f'Generated {count} tasks. Target: bundle')


if __name__ == '__main__':
    main()
