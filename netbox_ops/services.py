"""Read systemd state and journal; control configured services with explicit actions."""
from __future__ import annotations

import fcntl
import os
import stat
import subprocess
import re
import time
import concurrent.futures
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Sequence

from .config import Configuration, SERVICE_NAMES
from .migration_environment import run_isolated_discovery
from .netbox_version import read_netbox_version
from .platform import pg_binary, PlatformError

LOCK_PATH = Path('/run/lock/netbox-ops.lock')
LOG_DIR = Path('/var/log/netbox-ops')
LOG_PATH = LOG_DIR / 'operations.log'
UPGRADE_PENDING_PATH = Path('/var/lib/netbox-ops/upgrade.pending')
MAX_LOG_LINES = 10_000
NETBOX_WRITERS = frozenset({'netbox', 'netbox-rq'})


class ServiceError(Exception):
    pass


@dataclass(frozen=True)
class ServiceState:
    name: str
    unit: str
    loaded: str
    active: str
    substate: str
    enabled: str
    main_pid: str = "0"
    cpu_usage_nsec: int | None = None
    memory_current: int | None = None
    active_enter_usec: int | None = None

    @property
    def healthy(self) -> bool:
        return self.loaded == 'loaded' and self.active == 'active'

    @property
    def uptime_seconds(self) -> int | None:
        """Time elapsed since the unit entered active state, from boot clock."""
        if not self.healthy or not self.active_enter_usec:
            return None
        elapsed = time.monotonic() - self.active_enter_usec / 1_000_000
        return max(0, int(elapsed)) if elapsed >= 0 else None


class SystemdServices:
    def __init__(self, config: Configuration, runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
                 *, isolated: bool = False):
        self.config = config
        self.runner = runner
        self._isolated = isolated

    def _run(self, args: list[str], timeout: int = 20) -> subprocess.CompletedProcess[str]:
        # Only the opted-in caller chooses the isolated client. This does not
        # modify the environment configured for the units managed by systemd.
        try:
            if self._isolated:
                return run_isolated_discovery(args, runner=self.runner, capture_output=True,
                                              text=True, check=False, timeout=timeout)
            return self.runner(args, capture_output=True, text=True, check=False, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            if self._isolated:
                raise ServiceError('Isolated systemd client unavailable or timed out') from None
            raise ServiceError(f'{args[0]}: {exc}') from exc

    def status(self, names: list[str] | tuple[str, ...] = SERVICE_NAMES) -> list[ServiceState]:
        states = []
        for name in names:
            if name not in self.config.units:
                raise ServiceError(f'Unknown service: {name}')
            unit = self.config.units[name]
            result = self._run(['systemctl', 'show', '--no-pager',
                                '--property=LoadState,ActiveState,SubState,UnitFileState,MainPID,CPUUsageNSec,MemoryCurrent,ControlGroup,ActiveEnterTimestampMonotonic', unit])
            if result.returncode:
                if self._isolated:
                    raise ServiceError(f'{unit}: isolated systemd command failed')
                raise ServiceError(f'{unit}: {result.stderr.strip() or result.stdout.strip()}')
            values = {}
            for line in result.stdout.splitlines():
                if '=' in line:
                    k, v = line.split('=', 1)
                    values[k] = v
            def metric(key: str) -> int | None:
                value = values.get(key, '')
                try:
                    number = int(value)
                    return number if 0 <= number < (1 << 63) else None
                except (TypeError, ValueError):
                    return None
            cpu_ns, memory_bytes = metric('CPUUsageNSec'), metric('MemoryCurrent')
            # RHEL with cgroup v2 may expose live metrics even when systemd
            # CPU/MemoryAccounting properties are unset. Never trust path
            # traversal supplied in a unit's ControlGroup field.
            if cpu_ns is None or memory_bytes is None:
                cg = values.get('ControlGroup', '')
                base = Path('/sys/fs/cgroup')
                if cg.startswith('/') and '..' not in PurePosixPath(cg).parts:
                    try:
                        root = (base / cg.lstrip('/')).resolve(strict=True)
                        if root.is_relative_to(base) and root.is_dir():
                            if memory_bytes is None:
                                raw = (root / 'memory.current').read_text().strip()
                                memory_bytes = int(raw) if raw.isdigit() else None
                            if cpu_ns is None:
                                for line in (root / 'cpu.stat').read_text().splitlines():
                                    if line.startswith('usage_usec '):
                                        cpu_ns = int(line.split()[1]) * 1000
                                        break
                    except (OSError, ValueError, OverflowError):
                        pass
            states.append(ServiceState(name, unit,
                                       values.get('LoadState', 'unknown'),
                                       values.get('ActiveState', 'unknown'),
                                       values.get('SubState', 'unknown'),
                                       values.get('UnitFileState', 'unknown'),
                                       values.get('MainPID', '0'), cpu_ns, memory_bytes, metric('ActiveEnterTimestampMonotonic')))
        return states

    def logs(self, name: str, lines: int = 20) -> list[str]:
        """Return up to `lines` recent journal records without opening a pager."""
        if name not in self.config.units:
            raise ServiceError(f'Unknown service: {name}')
        if type(lines) is not int or not 1 <= lines <= MAX_LOG_LINES:
            raise ServiceError(f'Log lines must be between 1 and {MAX_LOG_LINES}')
        result = self._run(['journalctl', '--no-pager', '--quiet',
                            '--output=short-iso', '--unit', self.config.units[name],
                            '--lines', str(lines)], timeout=30)
        if result.returncode:
            if self._isolated:
                raise ServiceError('Isolated journal client failed')
            raise ServiceError(f'{self.config.units[name]} journal: '
                               f'{result.stderr.strip() or result.stdout.strip()}')
        return [''.join(char if char.isprintable() else ' ' for char in record)
                for record in result.stdout.splitlines()]

    def _change(self, action: str, names: list[str]) -> list[ServiceState]:
        if action not in ('start', 'stop', 'restart', 'enable', 'disable'):
            raise ServiceError(f'Invalid service action: {action}')
        if not names:
            raise ServiceError('No services selected')
        for name in names:
            if name not in self.config.units:
                raise ServiceError(f'Unknown service: {name}')
        states = []
        for name in dict.fromkeys(names):
            unit = self.config.units[name]
            result = self._run(['systemctl', action, unit], timeout=120)
            if result.returncode:
                if self._isolated:
                    raise ServiceError(f'{unit}: isolated systemd command failed')
                raise ServiceError(f'{unit}: {result.stderr.strip() or result.stdout.strip()}')
            state = self.status([name])[0]
            states.append(state)
            if action == 'stop':
                if state.active != 'inactive':
                    raise ServiceError(f'{unit}: stop returned success but state is {state.active}')
            elif action in ('start', 'restart') and not state.healthy:
                raise ServiceError(f'{unit}: {action} returned success but state is {state.active}')
            elif action == 'enable' and state.enabled not in ('enabled', 'enabled-runtime'):
                raise ServiceError(f'{unit}: enable returned success but startup is {state.enabled}')
            elif action == 'disable' and state.enabled != 'disabled':
                raise ServiceError(f'{unit}: disable returned success but startup is {state.enabled}')
        return states

    def start(self, names: list[str]) -> list[ServiceState]:
        return self._change('start', names)

    def stop(self, names: list[str]) -> list[ServiceState]:
        return self._change('stop', names)

    def restart(self, names: list[str]) -> list[ServiceState]:
        return self._change('restart', names)

    def enable(self, names: list[str]) -> list[ServiceState]:
        # Never use --now: enabling at boot must not start a service.
        return self._change('enable', names)

    def disable(self, names: list[str]) -> list[ServiceState]:
        # Never use --now: disabling at boot must not stop a service.
        return self._change('disable', names)


def write_audit(message: str, path: Path = LOG_PATH) -> None:
    """Require a root-owned log location for service changes; never silently skip logging."""
    import datetime

    directory = path.parent
    if directory.is_symlink():
        raise ServiceError(f'Unsafe log directory: {directory}')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        raise ServiceError(f'Unsafe log directory permissions: {directory}')
    flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
            raise ServiceError(f'Unsafe log file permissions: {path}')
        date = datetime.datetime.now(datetime.timezone.utc).isoformat()
        os.write(fd, f'{date} {message}\n'.encode('utf-8'))
    finally:
        os.close(fd)


class ExclusiveLock:
    def __init__(self, path: Path = LOCK_PATH):
        self.path = path
        self.fd: int | None = None

    def __enter__(self):
        flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0)
        self.fd = os.open(self.path, flags, 0o600)
        info = os.fstat(self.fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
            os.close(self.fd)
            self.fd = None
            raise ServiceError('Unsafe lock file')
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            os.close(self.fd)
            self.fd = None
            raise ServiceError('Another netbox-ops operation is running') from exc
        return self

    def __exit__(self, *unused):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def upgrade_recovery_pending() -> bool:
    """Inspect the persistent marker without following links or changing state.

    Any marker entry, even a broken symlink, blocks writers. An inaccessible
    or unsafe state directory must never be interpreted as a clear marker.
    Call under the operation lock when authorizing a mutation.
    """
    path = UPGRADE_PENDING_PATH
    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    except OSError:
        raise ServiceError('Cannot verify NetBox upgrade recovery state') from None
    try:
        info = os.fstat(directory)
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise ServiceError('Unsafe NetBox upgrade recovery directory')
        try:
            os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return False
        return True
    except OSError:
        raise ServiceError('Cannot verify NetBox upgrade recovery state') from None
    finally:
        os.close(directory)


def require_service_action_allowed(action: str, names: Sequence[str]) -> None:
    """Guard operator service changes under the shared operation lock."""
    if action in ('start', 'restart') and NETBOX_WRITERS.intersection(names):
        if upgrade_recovery_pending():
            raise ServiceError('NetBox upgrade recovery is pending; inspect recovery before starting writers')


CRITICAL_SERVICES = frozenset({'postgresql', 'redis'})


def challenge(action: str, names: Sequence[str]) -> str:
    """Require a more specific confirmation for critical system dependencies."""
    verb = action.upper()
    critical = [name for name in dict.fromkeys(names) if name in CRITICAL_SERVICES]
    if critical:
        return f'{verb} {",".join(critical)}'
    return verb


# Stop dependants before databases; start/restart databases before the web workers.
START_ORDER = ('postgresql', 'redis', 'nginx', 'netbox', 'netbox-rq')
STOP_ORDER = tuple(reversed(START_ORDER))


def order_services(action: str, names: Sequence[str]) -> list[str]:
    unique = list(dict.fromkeys(names))
    if action not in ('start', 'stop', 'restart', 'enable', 'disable'):
        raise ValueError(f'Unsupported action: {action}')
    if any(name not in SERVICE_NAMES for name in unique):
        raise ServiceError('Unknown service')
    if action in ('enable', 'disable'):
        return unique
    priority = STOP_ORDER if action == 'stop' else START_ORDER
    return sorted(unique, key=priority.index)


def perform_service_batch(systemd: SystemdServices, action: str,
                          names: Sequence[str], on_progress: Callable[[str, int, int, str, str], None]
                          | None = None) -> tuple[list[tuple[str, str]], str | None]:
    '''One exclusive lock, per-service audit and real completed-step progress.

    Abort on the first failure; no implicit rollback or extra services.
    on_progress receives (stage, completed, total, service, details).
    '''
    if os.geteuid() != 0:
        raise ServiceError('Root privileges required')
    ordered = order_services(action, names)
    if not ordered:
        raise ServiceError('No services selected')
    results: list[tuple[str, str]] = []
    total = len(ordered)
    who = f'uid={os.getuid()} sudo_user={os.environ.get("SUDO_USER", "unknown")}'
    with ExclusiveLock():
        write_audit(f'{action.upper()} batch requested services={",".join(ordered)} {who}')
        try:
            require_service_action_allowed(action, ordered)
        except ServiceError as exc:
            write_audit(f'{action.upper()} batch blocked error={exc}')
            raise
        for name in ordered:
            if on_progress:
                on_progress('running', len(results), total, name, '')
            try:
                state = getattr(systemd, action)([name])[0]
                detail = state.enabled if action in ('enable', 'disable') else state.active
                write_audit(f'{action.upper()} success service={name} state={detail}')
            except (ServiceError, OSError) as exc:
                write_audit(f'{action.upper()} failure service={name} error={exc}')
                if on_progress:
                    on_progress('error', len(results), total, name, str(exc))
                return results, f'{name}: {exc}'
            results.append((name, detail))
            if on_progress:
                on_progress('done', len(results), total, name, detail)
        write_audit(f'{action.upper()} batch finished services={",".join(ordered)}')
    return results, None


class ServiceVersionCache:
    """Query installed versions once per netbox-ops process, not per TUI redraw.

    Lookup is asynchronous, so slow NetBox/Django imports cannot freeze navigation.
    Reset after a future successful upgrade implementation changes a component.
    """

    def __init__(self, runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
                 config: Configuration | None = None):
        self.runner = runner
        self.config = config
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix='nbo-version')
        self._futures: dict[str, concurrent.futures.Future[str]] = {}

    @staticmethod
    def _canonical(name: str) -> str:
        return 'netbox' if name == 'netbox-rq' else name

    def request(self, name: str) -> None:
        key = self._canonical(name)
        if key not in self._futures:
            self._futures[key] = self._executor.submit(self._lookup, key)

    def get(self, name: str) -> str | None:
        """None means fetching; '—' indicates unavailable."""
        key = self._canonical(name)
        self.request(key)
        future = self._futures[key]
        if not future.done():
            return None
        try:
            return future.result() or '—'
        except Exception:
            return '—'

    def reset(self, names: list[str] | None = None) -> None:
        """Invalidate cached version(s) after a successful upgrade."""
        targets = (list(self._futures) if names is None else [self._canonical(n) for n in names])
        for key in targets:
            self._futures.pop(key, None)

    def _lookup(self, name: str) -> str:
        commands = {
            'nginx': ['nginx', '-v'],
            'postgresql': ['runuser', '-u', 'postgres', '--', 'psql', '-X', '-A', '-t',
                           '-d', 'postgres', '-c', 'SHOW server_version'],
        }
        if name == 'netbox':
            return read_netbox_version() or '—'
        if name == 'redis':
            return redis_binary_version(runner=self.runner) or '—'
        if name not in commands:
            return '—'
        if name == 'postgresql':
            try:
                commands[name][4] = pg_binary('psql', self.config.pg_bin_directory if self.config else None)
            except PlatformError:
                return '—'
        if name == 'postgresql' and self.config and self.config.postgres_port:
            commands[name].extend(['--port', str(self.config.postgres_port)])
        try:
            cp = self.runner(commands[name], text=True, capture_output=True, timeout=12,
                             check=False)
        except (OSError, subprocess.TimeoutExpired):
            return '—'
        if cp.returncode:
            return '—'
        output = (cp.stdout or cp.stderr or '').strip()
        if name == 'nginx':
            match = re.search(r'nginx/([\w.\-]+)', output)
            return match.group(1) if match else '—'
        return output.splitlines()[0][:50] if output else '—'


def redis_binary_version(*, runner: Callable = subprocess.run, isolated: bool = False) -> str | None:
    """Read the installed Redis binary version without connecting to a Redis instance."""
    try:
        if isolated:
            result = run_isolated_discovery(['/usr/bin/redis-server', '--version'], runner=runner, cwd='/',
                                            text=True, capture_output=True, timeout=12, check=False)
        else:
            result = runner(['redis-server', '--version'], text=True, capture_output=True,
                            timeout=12, check=False)
    except (OSError, UnicodeError, subprocess.TimeoutExpired):
        return None
    if result.returncode:
        return None
    match = re.search(r'\bv=([\w.\-]+)', result.stdout or result.stderr or '')
    version = match[1] if match else None
    if isolated and (version is None or not re.fullmatch(r'[0-9]{1,3}(?:\.[0-9]{1,3}){1,2}', version)):
        return None
    return version
