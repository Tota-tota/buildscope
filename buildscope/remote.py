"""Authenticated HTTP transport and validation for a trusted shared cache."""
import hashlib
import json
import re
import stat
import tempfile
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .config import ConfigError, workspace_path

LIMITS = {'blobs': 8 * 1024 * 1024, 'results': 64 * 1024}
HEX = re.compile(r'[a-f0-9]{64}')


class RemoteError(Exception):
    pass


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode('utf-8')


def manifest(data, key):
    try:
        value = json.loads(data)
    except (ValueError, RecursionError) as error:
        raise RemoteError('invalid manifest JSON') from error
    if not isinstance(value, dict) or set(value) != {'key', 'outputs', 'modes'} or value['key'] != key:
        raise RemoteError('manifest identity mismatch')
    outputs, modes = value['outputs'], value['modes']
    if (not isinstance(outputs, dict) or not outputs or not isinstance(modes, dict) or outputs.keys() != modes.keys()
            or any(not isinstance(item, str) or not HEX.fullmatch(item) for item in outputs.values())
            or any(type(mode) is not int or not 0 <= mode <= 0o777 for mode in modes.values())):
        raise RemoteError('invalid manifest outputs or modes')
    return value


class RemoteCache:
    def __init__(self, url, namespace, token, *, read_only=False, project=None):
        address = urlsplit(url)
        loopback_http = address.scheme == 'http' and address.hostname in {'127.0.0.1', '::1'}
        if (not (address.scheme == 'https' or loopback_http) or not address.hostname
                or address.username is not None or address.query or address.fragment):
            raise ConfigError('Remote cache requires HTTPS or a literal loopback HTTP URL')
        if not namespace or not re.fullmatch(r'[A-Za-z0-9_.-]{1,80}', namespace):
            raise ConfigError('Provide a project cache namespace (1–80 letters, digits, dots, underscores or dashes)')
        if not token or not re.fullmatch(r'[!-~]{1,512}', token):
            raise ConfigError('Set BUILDSCOPE_CACHE_TOKEN to the cache credential')
        self.url = url.rstrip('/')
        if project is not None and not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,62}', project):
            raise ConfigError('Invalid cache project name')
        self.prefix = '/v1' if project is None else f'/v2/projects/{project}'
        self.namespace = namespace
        self.token = token
        self.read_only = read_only
        self.opener = build_opener(NoRedirects())

    def key(self, name, signature):
        return digest(encoded([1, self.namespace, name, signature]))

    def request(self, kind, identity, data=None):
        if not HEX.fullmatch(identity):
            raise RemoteError('invalid cache object address')
        if data is not None and len(data) > LIMITS[kind]:
            raise RemoteError(f'{kind} object exceeds cache size limit')
        return self.exchange(f'/{kind}/{identity}', kind, LIMITS[kind], data=data, method='GET' if data is None else 'PUT')

    def exchange(self, path, kind, limit, *, data=None, method='GET'):
        request = Request(f'{self.url}{self.prefix}{path}', data=data,
                          headers={'Authorization': f'Bearer {self.token}', 'Content-Type': 'application/octet-stream'},
                          method=method)
        try:
            with self.opener.open(request, timeout=3) as response:
                body = response.read(limit + 1)
        except HTTPError as error:
            with error:
                if error.code == 404 and method == 'GET':
                    return None
                raise RemoteError(f'HTTP {error.code} for {kind}') from error
        except (URLError, OSError, HTTPException) as error:
            raise RemoteError(f'cache transport failed: {error}') from error
        if len(body) > limit:
            raise RemoteError(f'{kind} response exceeds cache size limit')
        return body

    def management(self, action, *, apply=False):
        if action not in {'metrics', 'gc'} or not self.prefix.startswith('/v2/') or (apply and action != 'gc'):
            raise ConfigError('Management requires a scoped project and a valid action')
        body = self.exchange(f'/{action}', action, 16 * 1024, data=b'' if apply else None,
                             method='POST' if apply else 'GET')
        if body is None:
            raise RemoteError('cache management endpoint not found')
        try:
            return json.loads(body)
        except (ValueError, RecursionError) as error:
            raise RemoteError('invalid management response') from error

    def restore(self, root, artifacts, task, signature, present):
        key = self.key(task.name, signature)
        data = self.request('results', key)
        if data is None:
            return None
        value = manifest(data, key)
        outputs, modes = value['outputs'], value['modes']
        if set(outputs) != set(task.outputs):
            raise RemoteError('manifest differs from the declared output list')
        if any(outputs.get(name) != checksum for name, checksum in present.items()):
            raise RemoteError('existing output differs; remote result will not replace it')
        if any(stat.S_IMODE(workspace_path(root, name).stat().st_mode) & 0o777 != modes[name] for name in present):
            raise RemoteError('existing output mode differs; remote result will not replace it')
        missing = [name for name in task.outputs if name not in present]
        for name in missing:
            target = workspace_path(root, name)
            if target.exists() or target.is_symlink():
                raise RemoteError('declared output path is occupied')
        # Validate every downloaded blob before exposing any output to the task graph.
        for checksum in dict.fromkeys(outputs[name] for name in missing):
            body = self.request('blobs', checksum)
            if body is None or digest(body) != checksum:
                raise RemoteError(f'blob checksum mismatch or missing: {checksum}')
            blob = artifacts.blob(checksum)
            with tempfile.TemporaryDirectory() as directory:
                staged = Path(directory) / checksum
                staged.write_bytes(body)
                artifacts.copy(staged, blob, checksum)
        result = {'signature': signature, 'outputs': outputs, 'modes': modes}
        # Keep valid files that were already in the worktree available to local restoration.
        if present:
            artifacts.save(present)
        artifacts.restore(result, missing)
        return result

    def publish(self, artifacts, task, result):
        if self.read_only:
            return
        key = self.key(task.name, result['signature'])
        for checksum in dict.fromkeys(result['outputs'].values()):
            with artifacts.blob(checksum).open('rb') as blob:
                data = blob.read(LIMITS['blobs'] + 1)
            if digest(data) != checksum:
                raise RemoteError('local artifact no longer matches its checksum')
            self.request('blobs', checksum, data)
        self.request('results', key, encoded({'key': key, 'outputs': result['outputs'], 'modes': result['modes']}))
