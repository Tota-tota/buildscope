"""A small single-process cache service for a trusted network behind TLS."""
import os
import re
import secrets
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock

from .config import ConfigError
from .remote import LIMITS, RemoteError, digest, manifest


class CacheServer(ThreadingHTTPServer):
    def __init__(self, address, directory, write_token, read_token=None):
        if not write_token or not re.fullmatch(r'[!-~]{1,512}', write_token):
            raise ConfigError('Set BUILDSCOPE_CACHE_TOKEN to a nonempty cache credential')
        if read_token is not None and not re.fullmatch(r'[!-~]{1,512}', read_token):
            raise ConfigError('Invalid BUILDSCOPE_CACHE_READ_TOKEN')
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.write_token = f'Bearer {write_token}'.encode()
        self.read_token = f'Bearer {read_token}'.encode() if read_token else None
        self.write_lock = Lock()
        super().__init__(address, CacheHandler)

    def object_path(self, kind, key):
        target = self.directory / kind / key
        if target.resolve() != target:
            raise RemoteError('invalid cache storage path')
        return target


class CacheHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def log_message(self, *args):
        return  # Never log credentials, payloads, or names supplied by clients.

    def send_bytes(self, status, data=b''):
        self.send_response(status)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Content-Type', 'application/octet-stream')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        if data:
            self.wfile.write(data)

    def checked_target(self, writing=False):
        supplied = self.headers.get('Authorization', '').encode('latin-1')
        can_write = secrets.compare_digest(supplied, self.server.write_token)
        can_read = self.server.read_token is not None and secrets.compare_digest(supplied, self.server.read_token)
        if not can_write and not can_read:
            self.send_bytes(401)
            return None
        if writing and not can_write:
            self.send_bytes(403)
            return None
        match = re.fullmatch(r'/v1/(blobs|results)/([a-f0-9]{64})', self.path)
        if not match:
            self.send_bytes(404)
            return None
        return match.groups()

    def do_GET(self):
        requested = self.checked_target()
        if requested is None:
            return
        kind, key = requested
        try:
            with self.server.object_path(kind, key).open('rb') as file:
                data = file.read(LIMITS[kind] + 1)
        except FileNotFoundError:
            self.send_bytes(404)
            return
        except (OSError, RuntimeError, RemoteError):
            self.send_bytes(500)
            return
        self.send_bytes(200, data) if len(data) <= LIMITS[kind] else self.send_bytes(500)

    def do_PUT(self):
        requested = self.checked_target(writing=True)
        if requested is None:
            return
        kind, key = requested
        lengths = self.headers.get_all('Content-Length', [])
        if (self.headers.get('Transfer-Encoding') is not None or len(lengths) != 1
                or not re.fullmatch(r'[0-9]{1,9}', lengths[0])):
            self.send_bytes(411)
            return
        length = int(lengths[0])
        if length > LIMITS[kind]:
            self.send_bytes(413)
            return
        temporary = None
        try:
            data = self.rfile.read(length)
            if len(data) != length or (kind == 'blobs' and digest(data) != key):
                self.send_bytes(422)
                return
            result = manifest(data, key) if kind == 'results' else None
            target = self.server.object_path(kind, key)
            with self.server.write_lock:
                if result and any(not self.server.object_path('blobs', value).is_file()
                                  for value in result['outputs'].values()):
                    self.send_bytes(409)
                    return
                if target.is_file():
                    with target.open('rb') as file:
                        before = file.read(LIMITS[kind] + 1)
                    if before == data:
                        self.send_bytes(200)
                        return
                    if kind == 'results':
                        self.send_bytes(409)
                        return
                target.parent.mkdir(exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as staged:
                    temporary = Path(staged.name)
                    staged.write(data)
                os.replace(temporary, target)
            self.send_bytes(201)
        except RemoteError:
            self.send_bytes(422)
        except (OSError, RuntimeError):
            self.send_bytes(500)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
