"""A small single-process cache service for a trusted network behind TLS."""
import os
import re
import secrets
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock

from .config import ConfigError
from .remote import LIMITS, RemoteError, digest, encoded, manifest
from .projects import collect, usage, validate


class CacheServer(ThreadingHTTPServer):
    def __init__(self, address, directory, write_token=None, read_token=None, *, projects=None, admin_token=None):
        if projects is not None:
            validate(projects, admin_token)
        elif not write_token or not re.fullmatch(r'[!-~]{1,512}', write_token):
            raise ConfigError('Set BUILDSCOPE_CACHE_TOKEN to a nonempty cache credential')
        if projects is None and read_token is not None and not re.fullmatch(r'[!-~]{1,512}', read_token):
            raise ConfigError('Invalid BUILDSCOPE_CACHE_READ_TOKEN')
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.write_token = f'Bearer {write_token}'.encode()
        self.read_token = f'Bearer {read_token}'.encode() if read_token else None
        self.write_lock = Lock()
        self.metrics_lock = Lock()
        self.projects = projects
        self.admin_token = f'Bearer {admin_token}'.encode() if admin_token else None
        self.metrics = {name: dict.fromkeys(('result_hits', 'result_misses', 'denied', 'corrupt_objects',
                                            'quota_rejected', 'gc_runs'), 0) for name in (projects or {})}
        super().__init__(address, CacheHandler)

    def project_path(self, project):
        target = self.directory if project is None else self.directory / 'projects' / project
        if target.resolve() != target:
            raise RemoteError('invalid cache storage path')
        return target

    def object_path(self, kind, key, project=None):
        target = self.project_path(project) / kind / key
        if target.resolve() != target:
            raise RemoteError('invalid cache storage path')
        return target

    def count(self, project, metric):
        if project in self.metrics:
            with self.metrics_lock:
                self.metrics[project][metric] += 1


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
        if self.server.projects is not None:
            match = re.fullmatch(r'/v2/projects/([a-z0-9][a-z0-9_-]{0,62})/(blobs|results)/([a-f0-9]{64})', self.path)
            if not match:
                self.send_bytes(404)
                return None
            project, kind, key = match.groups()
            if not self.authorize(project, supplied, writing=writing):
                return None
            return project, kind, key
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
        return (None, *match.groups())

    def authorize(self, project, supplied, *, writing=False, admin_only=False, allow_admin=False):
        server = self.server
        policy = server.projects.get(project)
        admin = server.admin_token is not None and secrets.compare_digest(supplied, server.admin_token)
        if policy is not None:
            writer = secrets.compare_digest(supplied, f'Bearer {policy.write_token}'.encode())
            reader = secrets.compare_digest(supplied, f'Bearer {policy.read_token}'.encode())
            if (admin and (admin_only or allow_admin)) or (not admin_only and (writer or (reader and not writing))):
                return True
        server.count(project, 'denied')
        self.send_bytes(403)
        return False

    def management(self, *, apply=False):
        if self.server.projects is None:
            return False
        match = re.fullmatch(r'/v2/projects/([a-z0-9][a-z0-9_-]{0,62})/(metrics|gc)', self.path)
        if not match or (apply and match[2] != 'gc'):
            return False
        project, action = match.groups()
        if not self.authorize(project, self.headers.get('Authorization', '').encode('latin-1'),
                              admin_only=action == 'gc', allow_admin=True):
            return True
        policy = self.server.projects[project]
        try:
            with self.server.write_lock:
                directory = self.server.project_path(project)
                if action == 'gc':
                    data = collect(directory, policy, apply=apply)
                    if apply:
                        self.server.count(project, 'gc_runs')
                else:
                    with self.server.metrics_lock:
                        data = self.server.metrics[project].copy()
                    data.update(stored_bytes=usage(directory), quota_bytes=policy.quota_bytes)
            self.send_bytes(200, encoded(data))
        except (OSError, RemoteError, RuntimeError):
            self.send_bytes(500)
        return True

    def do_POST(self):
        if not self.management(apply=True):
            self.send_bytes(404)

    def do_GET(self):
        if self.management():
            return
        requested = self.checked_target()
        if requested is None:
            return
        project, kind, key = requested
        try:
            with self.server.object_path(kind, key, project).open('rb') as file:
                data = file.read(LIMITS[kind] + 1)
        except FileNotFoundError:
            if kind == 'results':
                self.server.count(project, 'result_misses')
            self.send_bytes(404)
            return
        except (OSError, RuntimeError, RemoteError):
            self.send_bytes(500)
            return
        if project is not None:
            try:
                if len(data) > LIMITS[kind] or (kind == 'blobs' and digest(data) != key):
                    raise RemoteError('corrupt cache object')
                if kind == 'results':
                    manifest(data, key)
                    self.server.count(project, 'result_hits')
            except RemoteError:
                self.server.count(project, 'corrupt_objects')
                self.send_bytes(422)
                return
        self.send_bytes(200, data) if len(data) <= LIMITS[kind] else self.send_bytes(500)

    def do_PUT(self):
        requested = self.checked_target(writing=True)
        if requested is None:
            return
        project, kind, key = requested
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
            target = self.server.object_path(kind, key, project)
            with self.server.write_lock:
                if result and any(not self.server.object_path('blobs', value, project).is_file()
                                  for value in result['outputs'].values()):
                    self.send_bytes(409)
                    return
                if target.is_file():
                    with target.open('rb') as file:
                        before = file.read(LIMITS[kind] + 1)
                    if before == data:
                        if project is not None and kind == 'blobs':
                            os.utime(target)
                        self.send_bytes(200)
                        return
                    if kind == 'results':
                        self.send_bytes(409)
                        return
                if project is not None:
                    prior = target.stat().st_size if target.is_file() else 0
                    policy = self.server.projects[project]
                    if usage(self.server.project_path(project)) + len(data) - prior > policy.quota_bytes:
                        self.server.count(project, 'quota_rejected')
                        self.send_bytes(507)
                        return
                target.parent.mkdir(parents=True, exist_ok=True)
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
