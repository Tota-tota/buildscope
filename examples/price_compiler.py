"""A versioned demo compiler whose behavior changes at the same command path."""
import sys
from pathlib import Path

version = Path(__file__).with_name('price-compiler.version').read_text(encoding='utf-8').strip()
if sys.argv[1:] == ['--version']:
    print(f'price-compiler {version}')
else:
    source, target = map(Path, sys.argv[1:])
    lines = sorted(source.read_text(encoding='utf-8').splitlines(), reverse=version == '2.0')
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(('\n'.join(lines) + '\n').encode('utf-8'))
