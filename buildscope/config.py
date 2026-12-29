"""Read a trusted workspace configuration and validate its task graph."""
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Tool:
    name: str
    version: tuple[str, ...]


@dataclass(frozen=True)
class Task:
    name: str
    command: tuple[str, ...]
    deps: tuple[str, ...]
    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    env: tuple[str, ...]
    tools: tuple[Tool, ...] = ()
    shared: bool = False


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
    if field not in {'command', 'version'} and len(set(value)) != len(value):
        raise ConfigError(f'{task}.{field} contains duplicate entries')
    return tuple(value)


def expand_python(command):
    return (sys.executable, *command[1:]) if command[0] == '{python}' else command


def load_config(path: Path):
    root = path.resolve().parent
    with path.open('rb') as file:
        document = tomllib.load(file)
    tables = document.get('tasks')
    if set(document) - {'tasks', 'tools'} or not isinstance(tables, dict) or not tables:
        raise ConfigError('Expected at least one [tasks.NAME] table')

    definitions = document.get('tools', {})
    if not isinstance(definitions, dict):
        raise ConfigError('Expected [tools.NAME] tables')
    tools = {}
    for name, table in definitions.items():
        if not re.fullmatch(r'[A-Za-z0-9_-]+', name) or not isinstance(table, dict) or set(table) != {'version'}:
            raise ConfigError(f'Invalid tool definition: {name!r}; expected a version command')
        tools[name] = Tool(name, expand_python(strings(name, 'version', table, required=True)))

    tasks = {}
    owners = {}
    for name, table in tables.items():
        if not re.fullmatch(r'[A-Za-z0-9_-]+', name) or not isinstance(table, dict):
            raise ConfigError(f'Invalid task: {name!r}')
        if extras := set(table) - {'command', 'deps', 'inputs', 'outputs', 'env', 'tools', 'shared'}:
            raise ConfigError(f'{name}: unknown fields {", ".join(sorted(extras))}')
        command = expand_python(strings(name, 'command', table, required=True))
        tool_names = strings(name, 'tools', table)
        if unknown := set(tool_names) - tools.keys():
            raise ConfigError(f'{name}: unknown tools {", ".join(sorted(unknown))}')
        shared = table.get('shared', False)
        if type(shared) is not bool or (shared and not tool_names):
            raise ConfigError(f'{name}: shared must be boolean and shared tasks must declare tools')
        task = Task(name, command, strings(name, 'deps', table), strings(name, 'inputs', table),
                    strings(name, 'outputs', table, required=True), strings(name, 'env', table),
                    tuple(tools[tool] for tool in tool_names), shared)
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
    for name in order:
        task = tasks[name]
        if task.shared and any(not tasks[dep].shared for dep in task.deps):
            raise ConfigError(f'{name}: every dependency of a shared task must also be shared')
        required = set()
        for item in task.inputs:
            identity = workspace_path(root, item).resolve().relative_to(root).as_posix().casefold()
            producer = owners.get(identity)
            if producer is not None and producer not in task.deps:
                required.add(producer)
        visited = set()
        pending = list(task.deps)
        while required and pending:
            dep = pending.pop()
            if dep not in visited:
                visited.add(dep)
                required.discard(dep)
                pending.extend(tasks[dep].deps)
        if required:
            raise ConfigError(f'{name}: generated input requires a dependency on {min(required)}')
    return root, tasks


def plan(tasks, targets):
    """Return a dependency-first list or report a cycle with its exact path."""
    complete = set()
    visiting = set()
    trail = []
    order = []

    def enter(name):
        if name not in tasks:
            raise ConfigError(f'Unknown task: {name}')
        visiting.add(name)
        trail.append(name)
        return name, iter(tasks[name].deps)

    for name in targets:
        if name in complete:
            continue
        stack = [enter(name)]
        while stack:
            current, deps = stack[-1]
            dependency = next(deps, None)
            if dependency is None:
                stack.pop()
                trail.pop()
                visiting.remove(current)
                complete.add(current)
                order.append(current)
            elif dependency in visiting:
                cycle = trail[trail.index(dependency):] + [dependency]
                raise ConfigError('Dependency cycle: ' + ' -> '.join(cycle))
            elif dependency not in complete:
                stack.append(enter(dependency))
    return order
