"""Read a trusted workspace configuration and validate its task graph."""
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Task:
    name: str
    command: tuple[str, ...]
    deps: tuple[str, ...]
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    env: tuple[str, ...]


def workspace_path(root: Path, relative: str) -> Path:
    path = Path(relative)
    windows = PureWindowsPath(relative)
    if (not relative or '\\' in relative or ':' in relative or path.is_absolute() or windows.drive
            or any(part in {'', '.', '..'} for part in relative.split('/'))
            or path.parts[0].casefold() in {'.buildscope', '.git'}):
        raise ConfigError(f'Invalid workspace path: {relative!r}')
    target = root / path
    resolved = target.resolve()
    if not resolved.is_relative_to(root):
        raise ConfigError(f'Path escapes the workspace: {relative!r}')
    canonical = resolved.relative_to(root).parts
    if not canonical or canonical[0].casefold() in {'.buildscope', '.git'}:
        raise ConfigError(f'Path resolves to reserved workspace data: {relative!r}')
    return target


def strings(task, field, data, *, required=False):
    value = data.get(field, [])
    if (not isinstance(value, list) or (required and not value)
            or any(not isinstance(item, str) or not item or '\x00' in item for item in value)):
        raise ConfigError(f'{task}.{field} must be a list of nonempty strings')
    if field != 'command' and len(set(value)) != len(value):
        raise ConfigError(f'{task}.{field} contains duplicate entries')
    return tuple(value)


def load_config(path: Path):
    root = path.resolve().parent
    with path.open('rb') as file:
        document = tomllib.load(file)
    tables = document.get('tasks')
    if set(document) != {'tasks'} or not isinstance(tables, dict) or not tables:
        raise ConfigError('Expected at least one [tasks.NAME] table')

    tasks = {}
    owners = {}
    for name, table in tables.items():
        if not re.fullmatch(r'[A-Za-z0-9_-]+', name) or not isinstance(table, dict):
            raise ConfigError(f'Invalid task: {name!r}')
        if extras := set(table) - {'command', 'deps', 'inputs', 'outputs', 'env'}:
            raise ConfigError(f'{name}: unknown fields {", ".join(sorted(extras))}')
        command = strings(name, 'command', table, required=True)
        if command[0] == '{python}':
            command = (sys.executable, *command[1:])
        task = Task(name, command, strings(name, 'deps', table), strings(name, 'inputs', table),
                    strings(name, 'outputs', table, required=True), strings(name, 'env', table))
        for relative in task.inputs + task.outputs:
            workspace_path(root, relative)
        for output in task.outputs:
            target = workspace_path(root, output).resolve().relative_to(root).as_posix().casefold()
            if target in owners:
                raise ConfigError(f'{output}: output already owned by {owners[target]}')
            owners[target] = name
        tasks[name] = task

    for output in owners:
        if any(parent.as_posix() in owners for parent in Path(output).parents):
            raise ConfigError(f'{output}: output paths overlap')
    order = plan(tasks, tuple(tasks))
    ancestors = {}
    for name in order:
        task = tasks[name]
        ancestors[name] = set(task.deps).union(*(ancestors[dep] for dep in task.deps))
        for item in task.inputs:
            identity = workspace_path(root, item).resolve().relative_to(root).as_posix().casefold()
            producer = owners.get(identity)
            if producer is not None and producer not in ancestors[name]:
                raise ConfigError(f'{name}: input {item} requires a dependency on {producer}')
    return root, tasks


def plan(tasks, targets):
    """Return a dependency-first list or report a cycle with its exact path."""
    complete = set()
    visiting = set()
    trail = []
    order = []

    def visit(name):
        if name in complete:
            return
        if name in visiting:
            cycle = trail[trail.index(name):] + [name]
            raise ConfigError('Dependency cycle: ' + ' -> '.join(cycle))
        if name not in tasks:
            raise ConfigError(f'Unknown task: {name}')
        visiting.add(name)
        trail.append(name)
        for dependency in tasks[name].deps:
            visit(dependency)
        trail.pop()
        visiting.remove(name)
        complete.add(name)
        order.append(name)

    for name in targets:
        visit(name)
    return order
