"""Build a tiny deterministic store artifact without external tools."""
import json
import sys
from pathlib import Path

kind, *paths = sys.argv[1:]
inputs = [Path(path) for path in paths[:-1]]
output = Path(paths[-1])
output.parent.mkdir(parents=True, exist_ok=True)

if kind == 'bundle':
    items = {path.stem: path.read_text(encoding='utf-8').splitlines() for path in inputs}
    output.write_bytes((json.dumps(items, sort_keys=True, indent=2) + '\n').encode())
else:
    lines = sorted(line.strip() for line in inputs[0].read_text(encoding='utf-8').splitlines() if line.strip())
    output.write_bytes(('\n'.join(lines) + '\n').encode())
