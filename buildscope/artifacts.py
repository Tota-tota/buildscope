"""Local, content-addressed storage for successfully built files."""
import hashlib
import os
import re
import shutil
import stat
import tempfile
from pathlib import Path

from .config import ConfigError, workspace_path


class Artifacts:
    def __init__(self, root):
        self.root = root
        self.directory = root / '.buildscope' / 'blobs'

    def blob(self, digest):
        if not re.fullmatch(r'[a-f0-9]{64}', digest):
            raise ConfigError('Invalid artifact digest')
        path = self.directory / digest
        if path.resolve() != path:
            raise ConfigError('Artifact cache must use ordinary paths')
        return path

    @staticmethod
    def copy(source, destination, expected, mode=None, *, only_missing=False):
        destination.parent.mkdir(parents=True, exist_ok=True)
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as staged:
                temp_path = Path(staged.name)
                with source.open('rb') as original:
                    shutil.copyfileobj(original, staged)
            with temp_path.open('rb') as staged:
                actual = hashlib.file_digest(staged, 'sha256').hexdigest()
            if actual != expected:
                raise ConfigError(f'Artifact checksum mismatch: {source.name}')
            if mode is not None:
                os.chmod(temp_path, mode)
            if only_missing and (destination.exists() or destination.is_symlink()):
                raise ConfigError(f'Output appeared while restoring: {destination.name}')
            os.replace(temp_path, destination)
        finally:
            if temp_path is not None and temp_path.exists():
                os.chmod(temp_path, stat.S_IREAD | stat.S_IWRITE)
                temp_path.unlink()

    def save(self, outputs):
        modes = {}
        for item, checksum in outputs.items():
            original = workspace_path(self.root, item)
            modes[item] = stat.S_IMODE(original.stat().st_mode) & 0o777
            blob = self.blob(checksum)
            # Replace a corrupted entry when a fresh build produces the bytes again.
            valid = False
            if blob.is_file():
                with blob.open('rb') as stream:
                    valid = hashlib.file_digest(stream, 'sha256').hexdigest() == checksum
            if not valid:
                self.copy(original, blob, checksum)
        return modes

    def candidates(self, before, current, outputs, modes):
        if before is None or before['signature'] != current or 'modes' not in before:
            return []
        expected = before['outputs']
        if any(expected.get(item) != value for item, value in outputs.items()):
            return []
        if any(before['modes'].get(item) != mode for item, mode in modes.items()):
            return []
        missing = [item for item in expected if item not in outputs]
        if all(self.blob(expected[item]).is_file() for item in missing):
            return missing
        return []

    def restore(self, result, missing):
        for item in missing:
            checksum = result['outputs'][item]
            self.copy(self.blob(checksum), workspace_path(self.root, item), checksum,
                      result['modes'][item], only_missing=True)

    def unreferenced(self, live):
        if self.directory.resolve() != self.directory:
            raise ConfigError('Artifact cache must use ordinary paths')
        if not self.directory.exists():
            return []
        return sorted(path for path in self.directory.iterdir()
                      if re.fullmatch(r'[a-f0-9]{64}', path.name) and path.name not in live
                      and not path.is_symlink() and path.is_file() and path.resolve() == path)
