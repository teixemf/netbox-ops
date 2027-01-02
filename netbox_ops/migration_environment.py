"""Migration credential selection for application commands.

Automatic selection compares supported names across local services.
An explicit root-managed source instead binds its revision to approval.
Neither path imports caller variables or executes configuration.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

CREDENTIAL_NAMES = frozenset({
    'NETBOX_DB_PASSWORD', 'NETBOX_SECRET_KEY', 'NETBOX_REDIS_PASSWORD',
})
BINDING_KEY_PATH = Path('/var/lib/netbox-ops/migration-environment.key')
AUTOMATIC_BINDING_KEY_PATH = Path('/var/lib/netbox-ops/service-credentials.key')
MAX_SOURCE_BYTES = 65536
MAX_DECLARATIONS = 128
MAX_VALUE_BYTES = 8192
_KEY_BYTES = 32
_NAME = re.compile(r'[A-Za-z_][A-Za-z0-9_]{0,127}')
_CONTROL_PREFIXES = (
    'BASH', 'CARGO_', 'CREDENTIALS_', 'DJANGO_', 'DYLD_', 'GIT', 'LD_', 'MALLOC_', 'NBO_',
    'NETBOX_CONFIG', 'NETBOX_INSTALL', 'NODE_', 'PERL', 'PG', 'PIP', 'PYTHON', 'PYENV', 'RUBY', 'SUDO_',
    'SYSTEMD_', 'VIRTUAL_ENV', 'XDG_',
)
_CONTROL_NAMES = frozenset({
    'BUNDLE', 'CC', 'CDPATH', 'CFLAGS', 'COMSPEC', 'CPPFLAGS', 'CXX', 'CXXFLAGS', 'ENV',
    'GCONV_PATH', 'GLIBC_TUNABLES', 'HOME', 'LDFLAGS',
    'IFS', 'LANG', 'LOCPATH', 'NETBOX_ROOT', 'NLSPATH', 'PATH', 'SHELL', 'SHELLOPTS', 'TZ', 'TZDIR',
    'SSL_CERT_DIR', 'SSL_CERT_FILE', 'TMP', 'TMPDIR', 'USER', 'USERNAME',
})


def parse_application_allowlist(data: object) -> tuple[str, ...]:
    if (not isinstance(data, list) or len(data) > MAX_DECLARATIONS
            or any(not isinstance(name, str) or not re.fullmatch(r'[A-Z][A-Z0-9_]{0,127}', name)
                   or name in _CONTROL_NAMES or name.startswith(_CONTROL_PREFIXES)
                   for name in data) or len(set(data)) != len(data)):
        raise ValueError('Invalid upgrade.application_environment_allow names')
    return tuple(sorted(data))


class MigrationEnvironmentReason(str, Enum):
    INVALID_POLICY = 'invalid migration environment policy'
    SOURCE_MISSING = 'migration environment source missing'
    SOURCE_UNSAFE = 'migration environment source unsafe or unavailable'
    SOURCE_SYNTAX = 'unsupported migration environment source syntax'
    REQUIRED_VARIABLE = 'required migration environment variable missing or empty'
    KEY_MISSING = 'migration environment binding key missing'
    KEY_UNSAFE = 'migration environment binding key unsafe or unavailable'
    KEY_ROOT_REQUIRED = 'root required to initialize migration environment binding key'
    INVALID_SNAPSHOT = 'invalid migration environment snapshot'
    SERVICE_CHANGED = 'NetBox service credentials differ or changed during upgrade'
    CONFIG_CHANGED = 'migration environment configuration changed or unavailable'


class MigrationEnvironmentError(Exception):
    """Fixed diagnostic only; never attach source text, values or raw errors."""

    def __init__(self, reason: MigrationEnvironmentReason, variable: str | None = None):
        self.reason = reason
        self.variable = variable if (
            reason is MigrationEnvironmentReason.REQUIRED_VARIABLE
            and variable in CREDENTIAL_NAMES
        ) else None
        super().__init__(reason.value + (': ' + self.variable if self.variable else ''))


def _absolute_path(path: Path) -> bool:
    return (isinstance(path, Path) and path.anchor == '/'
            and path != Path('/') and '..' not in path.parts
            and all(part.isprintable() for part in path.parts))


@dataclass(frozen=True)
class MigrationEnvironmentPolicy:
    """Nonsecret policy only; the config loader must establish origin trust."""

    source: Path
    names: tuple[str, ...]
    config_origin: Path

    def __post_init__(self):
        if (not _absolute_path(self.source) or not _absolute_path(self.config_origin)
                or not isinstance(self.names, tuple) or not self.names
                or any(not isinstance(name, str) or name not in CREDENTIAL_NAMES
                       for name in self.names)
                or len(set(self.names)) != len(self.names)):
            raise MigrationEnvironmentError(MigrationEnvironmentReason.INVALID_POLICY)
        object.__setattr__(self, 'names', tuple(sorted(self.names)))


def parse_policy(data: object, config_origin: Path) -> MigrationEnvironmentPolicy:
    """Parse only the optional migration_environment object, not secret values."""
    if (not isinstance(data, dict) or set(data) != {'file', 'allow'}
            or not isinstance(data['file'], str) or not isinstance(data['allow'], list)):
        raise MigrationEnvironmentError(MigrationEnvironmentReason.INVALID_POLICY)
    return MigrationEnvironmentPolicy(Path(data['file']), tuple(data['allow']), config_origin)


class _UnsafePath(Exception):
    pass


def _check_directory(info: os.stat_result) -> None:
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise _UnsafePath


@contextmanager
def _trusted_parent(path: Path):
    """Walk trusted directories using descriptors; never follow symlinks."""
    if not _absolute_path(path):
        raise _UnsafePath
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open('/', flags)
    try:
        _check_directory(os.fstat(fd))
        for part in path.parts[1:-1]:
            next_fd = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = next_fd
            _check_directory(os.fstat(fd))
        yield fd
    finally:
        os.close(fd)


def _check_private_file(info: os.stat_result, limit: int) -> None:
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
            or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)
            or not 0 <= info.st_size <= limit):
        raise _UnsafePath


def _file_revision(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink)


def _read_private_at(directory_fd: int, name: str, limit: int) -> bytes:
    # Reject known special files before opening, then verify the opened object.
    # Trusted ancestors exclude unprivileged replacement; an administrator
    # changing files concurrently can still cause a safe refusal.
    initial = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    _check_private_file(initial, limit)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    fd = os.open(name, flags, dir_fd=directory_fd)
    try:
        before = os.fstat(fd)
        _check_private_file(before, limit)
        if _file_revision(before) != _file_revision(initial):
            raise _UnsafePath
        raw = bytearray()
        while len(raw) <= limit:
            chunk = os.read(fd, min(8192, limit + 1 - len(raw)))
            if not chunk:
                break
            raw.extend(chunk)
        after = os.fstat(fd)
        current = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        if (len(raw) != before.st_size or len(raw) > limit
                or _file_revision(before) != _file_revision(after)
                or _file_revision(before) != _file_revision(current)):
            raise _UnsafePath
        return bytes(raw)
    finally:
        os.close(fd)


def _read_private(path: Path, limit: int, *, missing: MigrationEnvironmentReason,
                  unsafe: MigrationEnvironmentReason) -> bytes:
    try:
        with _trusted_parent(path) as fd:
            return _read_private_at(fd, path.name, limit)
    except FileNotFoundError:
        raise MigrationEnvironmentError(missing) from None
    except (OSError, _UnsafePath):
        raise MigrationEnvironmentError(unsafe) from None


def _parse_values(raw: bytes, names: tuple[str, ...]) -> dict[str, str]:
    """Restricted literal EnvironmentFile subset, not shell or full systemd syntax."""
    try:
        text = raw.decode('utf-8')
    except UnicodeError:
        raise MigrationEnvironmentError(MigrationEnvironmentReason.SOURCE_SYNTAX) from None
    seen = set()
    selected = {}
    for line in text.split('\n'):
        if any(not char.isprintable() for char in line):
            raise MigrationEnvironmentError(MigrationEnvironmentReason.SOURCE_SYNTAX)
        if not line.strip() or line.lstrip().startswith(('#', ';')):
            continue
        name, sep, value = line.partition('=')
        if (not sep or not _NAME.fullmatch(name) or name in seen
                or len(seen) >= MAX_DECLARATIONS):
            raise MigrationEnvironmentError(MigrationEnvironmentReason.SOURCE_SYNTAX)
        seen.add(name)
        if value.startswith(("'", '"')):
            quote = value[0]
            if len(value) < 2 or not value.endswith(quote) or quote in value[1:-1] or '\\' in value:
                raise MigrationEnvironmentError(MigrationEnvironmentReason.SOURCE_SYNTAX)
            value = value[1:-1]
        elif any(char.isspace() or char in "'\"\\" for char in value):
            raise MigrationEnvironmentError(MigrationEnvironmentReason.SOURCE_SYNTAX)
        if len(value.encode('utf-8')) > MAX_VALUE_BYTES:
            raise MigrationEnvironmentError(MigrationEnvironmentReason.SOURCE_SYNTAX)
        if name in names:
            selected[name] = value
    for name in names:
        if not selected.get(name):
            raise MigrationEnvironmentError(MigrationEnvironmentReason.REQUIRED_VARIABLE, name)
    return selected


def _validate_key(raw: bytes) -> bytes:
    if len(raw) != _KEY_BYTES:
        raise MigrationEnvironmentError(MigrationEnvironmentReason.KEY_UNSAFE)
    return raw


def _read_key(path: Path) -> bytes:
    return _validate_key(_read_private(path, _KEY_BYTES,
                                      missing=MigrationEnvironmentReason.KEY_MISSING,
                                      unsafe=MigrationEnvironmentReason.KEY_UNSAFE))


def initialize_binding_key(path: Path = BINDING_KEY_PATH) -> bool:
    """Explicit administrative setup only; return False for a valid existing key.

    Publish a fully written private file with no-clobber link creation. A
    malformed existing key is refused, never overwritten or repaired.
    """
    if os.geteuid() != 0:
        raise MigrationEnvironmentError(MigrationEnvironmentReason.KEY_ROOT_REQUIRED)
    try:
        with _trusted_parent(path) as directory_fd:
            try:
                _validate_key(_read_private_at(directory_fd, path.name, _KEY_BYTES))
                return False
            except FileNotFoundError:
                pass
            temporary = '.migration-environment-key-' + secrets.token_hex(16)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
            fd = os.open(temporary, flags, 0o600, dir_fd=directory_fd)
            try:
                with os.fdopen(fd, 'wb') as stream:
                    os.fchmod(stream.fileno(), 0o600)
                    stream.write(secrets.token_bytes(_KEY_BYTES))
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    os.link(temporary, path.name, src_dir_fd=directory_fd,
                            dst_dir_fd=directory_fd, follow_symlinks=False)
                except FileExistsError:
                    _validate_key(_read_private_at(directory_fd, path.name, _KEY_BYTES))
                    return False
                return True
            finally:
                os.unlink(temporary, dir_fd=directory_fd)
                os.fsync(directory_fd)
    except (OSError, _UnsafePath):
        raise MigrationEnvironmentError(MigrationEnvironmentReason.KEY_UNSAFE) from None


def clean_tool_environment() -> dict[str, str]:
    """Fixed administrative client environment, without application credentials."""
    return {
        'PATH': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin',
        'HOME': '/root', 'LANG': 'C.UTF-8',
    }


def trusted_discovery_executable(command: str) -> str:
    """Use only the system tool or a root-controlled absolute interpreter."""
    fixed = {
        'git': '/usr/bin/git', 'systemctl': '/usr/bin/systemctl',
        'journalctl': '/usr/bin/journalctl', 'pg_lsclusters': '/usr/bin/pg_lsclusters',
        'systemd-run': '/usr/bin/systemd-run',
        'busctl': '/usr/bin/busctl',
    }
    try:
        path = Path(fixed.get(command, command))
        if not path.is_absolute() or '..' in path.parts:
            raise ValueError
        resolved = path.resolve(strict=True)
        for candidate in (path, *path.parents, resolved, *resolved.parents):
            info = candidate.stat()
            if info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError
        if not stat.S_ISREG(resolved.stat().st_mode) or not os.access(resolved, os.X_OK):
            raise ValueError
        return str(path)
    except (OSError, RuntimeError, TypeError, ValueError):
        raise OSError('Cannot verify isolated discovery executable') from None


def run_isolated_discovery(command, *, runner, **kwargs):
    """Fixed environment for a discovery/service client, never application probes."""
    executable = trusted_discovery_executable(command[0])
    environment = clean_tool_environment()
    environment['PATH'] = '/usr/sbin:/usr/bin:/sbin:/bin'
    if command[0] == 'git':
        environment.update(GIT_OPTIONAL_LOCKS='0', GIT_CONFIG_NOSYSTEM='1',
                           GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0',
                           GIT_NO_REPLACE_OBJECTS='1', GIT_ALLOW_PROTOCOL='https')
    kwargs.pop('env', None)
    return runner([executable, *command[1:]], env=environment, **kwargs)


def isolated_dependency_environment() -> dict[str, str]:
    """Minimal environment for pip and its compiler/tool subprocesses."""
    return {
        **clean_tool_environment(), 'PATH': '/usr/sbin:/usr/bin:/sbin:/bin',
        'PIP_CONFIG_FILE': os.devnull, 'PIP_NO_CACHE_DIR': '1',
        'PIP_NO_INPUT': '1', 'PYTHONNOUSERSITE': '1',
    }


def clean_upgrade_environment(base_python: Path) -> dict[str, str]:
    """Fixed tool environment; never inherit caller or service variables."""
    return {
        **clean_tool_environment(), 'PYTHON': str(base_python),
        'PIP_NO_INPUT': '1', 'GIT_TERMINAL_PROMPT': '0',
    }


class ServiceCredentials:
    """Pin only supported application values for one probe or locked operation."""

    __slots__ = ('_values', '_names', '_runtimes', '_signature')

    def __init__(self, names: tuple[str, ...] = ()):
        self._values = None
        self._names = CREDENTIAL_NAMES.union(names)
        self._runtimes = {}
        self._signature = None

    def observe(self, environment: Mapping[str, str]) -> None:
        values = {key: environment[key] for key in self._names if key in environment}
        if any('\x00' in value or len(value.encode('utf-8')) > MAX_VALUE_BYTES
               for value in values.values()):
            raise MigrationEnvironmentError(MigrationEnvironmentReason.INVALID_SNAPSHOT)
        if self._values is None:
            self._values = MappingProxyType(values)
        elif self._values != values:
            raise MigrationEnvironmentError(MigrationEnvironmentReason.SERVICE_CHANGED)

    def selected(self) -> dict[str, str]:
        return dict(self._values or {})

    def observe_runtime(self, name, runtime) -> None:
        self.observe(runtime.environment)
        self.pin_runtime(name, runtime)

    def pin_runtime(self, name, runtime) -> None:
        previous = self._runtimes.get(name)
        if (previous is not None and previous != runtime) or any(
                item.credentials != runtime.credentials for item in self._runtimes.values()):
            raise MigrationEnvironmentError(MigrationEnvironmentReason.SERVICE_CHANGED)
        self._runtimes[name] = runtime

    def runtime(self, name='netbox'):
        return self._runtimes.get(name)

    def revision(self):
        return tuple((name, runtime.revision, runtime.uid, runtime.gid, runtime.groups, runtime.home,
                      str(runtime.python), str(runtime.working_directory), str(runtime.service_directory))
                     for name, runtime in sorted(self._runtimes.items()))

    def observe_signature(self, signature: str) -> None:
        if not isinstance(signature, str) or not re.fullmatch(r'[0-9a-f]{64}', signature):
            raise MigrationEnvironmentError(MigrationEnvironmentReason.INVALID_SNAPSHOT)
        if self._signature is None:
            self._signature = signature
        elif not hmac.compare_digest(self._signature, signature):
            raise MigrationEnvironmentError(MigrationEnvironmentReason.SERVICE_CHANGED)

    def binding(self, key: bytes, identity: str, config: tuple) -> MigrationEnvironmentBinding:
        payload = json.dumps([
            config, identity, self.revision(), self.selected(), self._signature,
            [(name, [(item.directive, item.name, str(item.source), item.revision)
                      for item in runtime.credentials])
             for name, runtime in sorted(self._runtimes.items())],
        ], sort_keys=True).encode()
        return MigrationEnvironmentBinding(hmac.digest(key, b'netbox-ops-service-approval-v1\x00' + payload, 'sha256'))


def automatic_binding_key(*, provision: bool = False) -> bytes:
    try:
        return _read_key(AUTOMATIC_BINDING_KEY_PATH)
    except MigrationEnvironmentError as exc:
        if not provision or exc.reason is not MigrationEnvironmentReason.KEY_MISSING:
            raise
    initialize_binding_key(AUTOMATIC_BINDING_KEY_PATH)
    return _read_key(AUTOMATIC_BINDING_KEY_PATH)

    def __reduce_ex__(self, protocol):
        raise TypeError('service credentials cannot be serialized')


class MigrationEnvironmentBinding:
    """Opaque approval input, not a credential snapshot or serializable record."""

    __slots__ = ('_digest',)

    def __init__(self, digest: bytes):
        if type(digest) is not bytes or len(digest) != 32:
            raise MigrationEnvironmentError(MigrationEnvironmentReason.INVALID_SNAPSHOT)
        object.__setattr__(self, '_digest', digest)

    def __setattr__(self, name, value):
        raise AttributeError('migration environment binding is immutable')

    def __delattr__(self, name):
        raise AttributeError('migration environment binding is immutable')

    def __repr__(self):
        return '<MigrationEnvironmentBinding redacted>'

    def __reduce_ex__(self, protocol):
        raise TypeError('migration environment binding cannot be serialized')

    def __eq__(self, other):
        return (isinstance(other, MigrationEnvironmentBinding)
                and hmac.compare_digest(self._digest, other._digest))

    def fingerprint_input(self) -> str:
        """For incorporation into the existing plan fingerprint only."""
        return self._digest.hex()


class MigrationEnvironmentSnapshot:
    """Short-lived immutable container; do not store on a plan or UI model."""

    __slots__ = ('_values', '_revision')

    def __init__(self, values: Mapping[str, str], revision: bytes):
        copied = dict(values)
        if (not copied or not set(copied) <= CREDENTIAL_NAMES
                or any(not isinstance(value, str) or not value
                       or not value.isprintable() or len(value.encode('utf-8')) > MAX_VALUE_BYTES
                       for value in copied.values())
                or type(revision) is not bytes or len(revision) != 32):
            raise MigrationEnvironmentError(MigrationEnvironmentReason.INVALID_SNAPSHOT)
        object.__setattr__(self, '_values', MappingProxyType(copied))
        object.__setattr__(self, '_revision', revision)

    def __setattr__(self, name, value):
        raise AttributeError('migration environment snapshot is immutable')

    def __delattr__(self, name):
        raise AttributeError('migration environment snapshot is immutable')

    def __repr__(self):
        return '<MigrationEnvironmentSnapshot redacted>'

    def __reduce_ex__(self, protocol):
        raise TypeError('migration environment snapshot cannot be serialized')

    @property
    def revision(self) -> bytes:
        """Opaque approval input; never render or persist as a standalone tag."""
        return self._revision

    def matches_revision(self, revision: bytes) -> bool:
        return isinstance(revision, bytes) and hmac.compare_digest(self._revision, revision)

    def approval_binding(self, configuration_identity: tuple, database_identity: str,
                         base_python: Path) -> MigrationEnvironmentBinding:
        """Bind the nonsecret runtime identity to this resolved credential revision."""
        if (not _absolute_path(base_python) or not isinstance(database_identity, str)
                or not re.fullmatch(r'[0-9a-f]{64}', database_identity)):
            raise MigrationEnvironmentError(MigrationEnvironmentReason.INVALID_SNAPSHOT)
        payload = json.dumps(
            ['netbox-ops-migration-approval-v1', configuration_identity,
             database_identity, str(base_python)],
            ensure_ascii=False, separators=(',', ':'),
        ).encode('utf-8')
        return MigrationEnvironmentBinding(hmac.digest(self._revision, payload, hashlib.sha256))

    def application_environment(self, base_python: Path) -> dict[str, str]:
        """Only extend the fixed baseline; never accept an arbitrary mapping."""
        if not _absolute_path(base_python):
            raise MigrationEnvironmentError(MigrationEnvironmentReason.INVALID_SNAPSHOT)
        return clean_upgrade_environment(base_python) | self._values


def resolve_migration_environment(
    policy: MigrationEnvironmentPolicy | None, *, key_path: Path = BINDING_KEY_PATH,
) -> MigrationEnvironmentSnapshot | None:
    """Read without writes; legacy policy requires neither source nor key."""
    if policy is None:
        return None
    raw = _read_private(policy.source, MAX_SOURCE_BYTES,
                        missing=MigrationEnvironmentReason.SOURCE_MISSING,
                        unsafe=MigrationEnvironmentReason.SOURCE_UNSAFE)
    values = _parse_values(raw, policy.names)
    key = _read_key(key_path)
    payload = json.dumps(
        ['netbox-ops-migration-environment-v1', str(policy.config_origin),
         str(policy.source), sorted(values.items())],
        ensure_ascii=False, separators=(',', ':'),
    ).encode('utf-8')
    revision = hmac.digest(key, payload, hashlib.sha256)
    return MigrationEnvironmentSnapshot(values, revision)
