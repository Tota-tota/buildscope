"""Policies and storage for project-isolated cache servers."""
import os
import re
import time
import tomllib
from dataclasses import dataclass

from .config import ConfigError
from .remote import HEX, LIMITS, RemoteError, manifest

PROJECT = re.compile(r'[a-z0-9][a-z0-9_-]{0,62}')


@dataclass(frozen=True)
class Policy:
    write_token: str
    read_token: str
    quota_bytes: int
    retention_seconds: int
    grace_seconds: int = 300


def load_projects(path):
    with path.open('rb') as file:
        document = tomllib.load(file)
    if set(document) != {'projects'} or not isinstance(document['projects'], dict) or not document['projects']:
        raise ConfigError('Expected at least one [projects.NAME] table')
    policies = {}
    for name, data in document['projects'].items():
        try:
            values = dict(data)
            writer = values.pop('write_token_env')
            reader = values.pop('read_token_env')
            policies[name] = Policy(os.environ[writer], os.environ[reader], **values)
        except (KeyError, TypeError, ValueError) as error:
            raise ConfigError(f'{name}: invalid policy or missing credential environment variable') from error
    return policies


def validate(projects, admin):
    if not projects:
        raise ConfigError('Configure at least one project')
    tokens = set()
    if admin is not None:
        if not re.fullmatch(r'[!-~]{1,512}', admin):
            raise ConfigError('Invalid cache admin credential')
        tokens.add(admin)
    for name, policy in projects.items():
        if not PROJECT.fullmatch(name):
            raise ConfigError(f'Invalid project name: {name}')
        for value in (policy.quota_bytes, policy.retention_seconds, policy.grace_seconds):
            if type(value) is not int or value < 1:
                raise ConfigError(f'{name}: quota, retention and grace must be positive integers')
        for token in (policy.read_token, policy.write_token):
            if not re.fullmatch(r'[!-~]{1,512}', token) or token in tokens:
                raise ConfigError('Scoped read, write and admin credentials must be valid and distinct')
            tokens.add(token)


def entries(directory, kind):
    folder = directory / kind
    if folder.resolve() != folder:
        raise RemoteError('invalid cache storage path')
    if not folder.exists():
        return []
    return sorted(path for path in folder.iterdir() if HEX.fullmatch(path.name)
                  and not path.is_symlink() and path.is_file() and path.resolve() == path)


def usage(directory):
    return sum(path.stat().st_size for kind in LIMITS for path in entries(directory, kind))


def collect(directory, policy, *, apply=False, now=None):
    now = time.time() if now is None else now
    expired, orphaned, live = [], [], set()
    for path in entries(directory, 'results'):
        if now - path.stat().st_mtime >= policy.retention_seconds:
            expired.append(path)
            continue
        with path.open('rb') as stream:
            content = stream.read(LIMITS['results'] + 1)
        if len(content) > LIMITS['results']:
            raise RemoteError('oversized retained manifest; cleanup stopped')
        live.update(manifest(content, path.name)['outputs'].values())
    for path in entries(directory, 'blobs'):
        if path.name not in live and now - path.stat().st_mtime >= policy.grace_seconds:
            orphaned.append(path)
    reclaimable = sum(path.stat().st_size for path in expired + orphaned)
    if apply:
        for path in expired + orphaned:
            path.unlink()
    return {'expired_results': len(expired), 'orphan_blobs': len(orphaned),
            'reclaimable_bytes': reclaimable, 'applied': apply}
