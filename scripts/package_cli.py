"""Pack the source inputs declared by BuildScope into a deterministic zipapp."""
import sys
import tomllib
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile, ZipInfo


def main():
    output = Path(sys.argv[1])
    with Path('buildscope.toml').open('rb') as file:
        sources = tomllib.load(file)['tasks']['package']['inputs']
    names = [name for name in sources if name.startswith('buildscope/') and name.endswith('.py')]
    tracked = set(names)
    actual = {path.as_posix() for path in Path('buildscope').rglob('*.py')}
    if tracked != actual:
        raise SystemExit('Declare every package module in buildscope.toml')
    entries = {name: Path(name).read_bytes().replace(b'\r\n', b'\n') for name in (*names, 'LICENSE')}
    entries['__main__.py'] = b'from buildscope.__main__ import main\nraise SystemExit(main())\n'
    output.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(output, 'w', compression=ZIP_STORED) as archive:
        for name, data in sorted(entries.items()):
            info = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)


if __name__ == '__main__':
    main()
