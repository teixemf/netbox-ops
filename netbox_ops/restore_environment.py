"""Discover and replay the credential context of a native NetBox service."""
from __future__ import annotations

import json
import grp
import os
import pwd
import re
import secrets
import shlex
import stat
import subprocess
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path

from .config import Configuration
from .migration_environment import (
    CREDENTIAL_NAMES, MAX_DECLARATIONS, MAX_SOURCE_BYTES, MAX_VALUE_BYTES,
    ServiceCredentials, MigrationEnvironmentError, _UnsafePath, _file_revision, _trusted_parent, clean_tool_environment,
    run_isolated_discovery, trusted_discovery_executable,
)
from .upgrade_process import ManagedOutputError, ManagedProcessError, run_managed

_ASSIGNMENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
_USERNAME = re.compile(r'[A-Za-z_][A-Za-z0-9_.-]*\$?|[0-9]+')
_SAFE_PROPERTY_PATH = re.compile(r'/[A-Za-z0-9_./+-]+')
_CREDENTIAL_ID = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}')
_RUNTIME_OVERRIDES = frozenset({
    'DJANGO_SETTINGS_MODULE', 'NETBOX_CONFIGURATION', 'NETBOX_INSTALL_MODE', 'NETBOX_ROOT',
    'PYTHONHOME', 'PYTHONPATH',
    'CREDENTIALS_DIRECTORY', 'LD_PRELOAD', 'LD_LIBRARY_PATH',
})
_MACHINE = 'org.freedesktop.systemd1'
_SERVICE = _MACHINE + '.Service'
DATABASE_IDENTITY_SQL = (
    "SELECT current_database() || '|' || current_setting('port') || '|' || "
    "extract(epoch from pg_postmaster_start_time())::text"
)
_PROPERTIES = (
    'Id,LoadState,NeedDaemonReload,FragmentPath,DropInPaths,User,Group,SupplementaryGroups,'
    'WorkingDirectory,ExecStart,MainPID,ControlGroup,DynamicUser,PAMName,'
    'RootDirectory,RootImage,BindPaths,BindReadOnlyPaths,PrivateUsers,'
    'NetworkNamespacePath,JoinsNamespaceOf,PrivateNetwork,PrivateTmp,ProtectHome,'
    'SELinuxContext,AppArmorProfile,KeyringMode,ExecSearchPath'
)
APPLICATION_CREDENTIAL_REVISION = """
def configured_credential_material():
    import json
    from netbox import configuration
    return json.dumps([getattr(configuration, 'PLUGINS_CONFIG', {}),
                       getattr(configuration, 'API_TOKEN_PEPPERS', {})],
                      sort_keys=True, separators=(',', ':'))

def credential_revision(key, settings, db, plugin_material):
    import hmac
    import json
    material = [settings.SECRET_KEY, getattr(settings, 'SECRET_KEY_FALLBACKS', ()),
                db.get('PASSWORD'), getattr(settings, 'REDIS', {}), plugin_material]
    packed = json.dumps(material, sort_keys=True, separators=(',', ':')).encode()
    return hmac.digest(bytes.fromhex(key), packed, 'sha256').hex()
"""


class RuntimeErrorSafe(Exception):
    """Fixed diagnostic. Never attach unit output, OS errors or credentials."""


@dataclass(frozen=True)
class NativeCredential:
    directive: str
    name: str
    source: Path
    revision: tuple[int, ...]

    def property_argument(self) -> str:
        # Discovery restricts the grammar before this reaches systemd's parser.
        return f'--property={self.directive}={self.name}:{self.source}'


@dataclass(frozen=True)
class NetBoxRuntime:
    username: str
    python: Path
    working_directory: Path
    environment: dict[str, str] = field(repr=False)
    credentials: tuple[NativeCredential, ...] = ()
    revision: tuple = field(default=(), repr=False)
    uid: int | None = None
    gid: int | None = None
    groups: tuple[int, ...] = ()
    service_directory: Path | None = None
    providers: tuple[str, ...] = ()
    home: str = '/'

    def __reduce_ex__(self, protocol):
        raise TypeError('NetBox runtime credentials cannot be serialized')


def _systemd_environment_file(raw: bytes, names: frozenset[str]) -> dict[str, str]:
    """Parse systemd's unquoted, single-quoted and double-quoted value forms."""
    try:
        text = raw.decode('utf-8')
        if any(c in text for c in ('\x00', '\ufeff')) or any(
                0xfdd0 <= ord(c) <= 0xfdef or ord(c) & 0xffff in (0xfffe, 0xffff)
                for c in text):
            raise ValueError
        index = 0
        result = {}
        newline = '\n\r'
        while index < len(text):
            start = index
            while index < len(text) and text[index] not in newline + '=':
                index += 1
            prefix = text[start:index].strip(' \t')
            if prefix.startswith(('#', ';')):
                while index < len(text):
                    char = text[index]
                    index += 1
                    if char in newline:
                        break
                    if char == '\\' and index < len(text):
                        index += 1
                continue
            if index == len(text) or text[index] in newline:
                index += 1
                continue
            index += 1
            value = []
            trailing = 0
            quote = ''
            unquoted = False
            while index < len(text):
                char = text[index]
                index += 1
                if quote:
                    if char == quote:
                        quote = ''
                        continue
                elif char in newline:
                    break
                elif not unquoted:
                    if char in ' \t':
                        continue
                    if char in ("'", '"'):
                        quote = char
                        continue
                    unquoted = True
                if char == '\\' and quote != "'":
                    if index == len(text):
                        break
                    escaped = text[index]
                    if (escaped == '\n' if quote else escaped in newline):
                        index += 1
                        continue
                    if not quote or escaped in '\\"$`':
                        index += 1
                        char = escaped
                        trailing = 0
                        value.append(char)
                        continue
                value.append(char)
                trailing = trailing + 1 if not quote and char in ' \t' else 0
            if quote:
                raise ValueError
            if prefix in names:
                result[prefix] = ''.join(value[:-trailing] if trailing else value)
        return result
    except (UnicodeError, ValueError):
        raise RuntimeErrorSafe('Unsupported systemd EnvironmentFile syntax') from None


def _source(path: Path, *, read: bool = False, optional: bool = False):
    """Read or fingerprint a root-controlled source without following links."""
    try:
        if not path.is_absolute() or '..' in path.parts or path == Path('/'):
            raise _UnsafePath
        with _trusted_parent(path) as directory:
            initial = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
            if (not stat.S_ISREG(initial.st_mode) or initial.st_uid != 0
                    or initial.st_mode & 0o022 or initial.st_nlink != 1):
                raise _UnsafePath
            revision = _file_revision(initial)
            if not read:
                return revision, None
            if initial.st_size > MAX_SOURCE_BYTES:
                raise _UnsafePath
            flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(path.name, flags, dir_fd=directory), 'rb') as stream:
                if _file_revision(os.fstat(stream.fileno())) != revision:
                    raise _UnsafePath
                raw = stream.read(MAX_SOURCE_BYTES + 1)
                if (len(raw) != initial.st_size or _file_revision(os.fstat(stream.fileno())) != revision
                        or _file_revision(os.stat(path.name, dir_fd=directory, follow_symlinks=False)) != revision):
                    raise _UnsafePath
            return revision, raw
    except FileNotFoundError:
        if optional:
            return (), None
        raise RuntimeErrorSafe('Required NetBox credential source is unavailable') from None
    except (OSError, _UnsafePath):
        raise RuntimeErrorSafe('Unsafe NetBox credential source; check the file and its parent directories') from None


def _bus_values(client, unit: str, properties: dict[str, str]):
    # Unit object labels are systemd bus_label_escape() output. Query individual
    # non-executable service properties rather than parsing systemctl's pretty
    # printing, which cannot represent all values and credential tuples.
    label = ''.join(char if char.isascii() and char.isalnum() and (i or not char.isdigit())
                    else f'_{ord(char):02x}' for i, char in enumerate(unit))
    result = client(
        ['busctl', '--system', '--json=short', 'get-property', _MACHINE,
         '/org/freedesktop/systemd1/unit/' + label, _SERVICE, *properties],
        capture_output=True, text=True, timeout=20, check=False,
    )
    if result.returncode or len(result.stdout) > 1024 * 1024:
        raise RuntimeErrorSafe('Cannot verify effective systemd credential properties')
    try:
        lines = result.stdout.splitlines()
        if len(lines) != len(properties):
            raise ValueError
        values = {}
        for (name, signature), line in zip(properties.items(), lines, strict=True):
            entry = json.loads(line)
            if entry['type'] != signature:
                raise ValueError
            values[name] = entry['data']
        return values
    except (ValueError, KeyError, TypeError, RecursionError):
        raise RuntimeErrorSafe('Cannot verify effective systemd credential properties') from None


def _configured_context(client, unit, names, unit_paths=()):
    version = client(['systemctl', '--version'], capture_output=True, text=True, timeout=10, check=False)
    match = re.match(r'systemd (\d+)\b', version.stdout)
    if version.returncode or match is None:
        raise RuntimeErrorSafe('Cannot verify the installed systemd version')
    major = int(match[1])
    unavailable = set()
    if major < 247:
        unavailable.update((b'LoadCredential', b'SetCredential'))
    if major < 250:
        unavailable.update((b'LoadCredentialEncrypted', b'SetCredentialEncrypted'))
    if major < 254:
        unavailable.add(b'ImportCredential')
    if unavailable and any(
            name.partition(b'=')[0].strip() in unavailable
            for path in unit_paths if path
            for name in _source(Path(path).resolve(strict=True), read=True)[1].splitlines()):
        raise RuntimeErrorSafe('The installed systemd version cannot deliver a declared NetBox credential')
    fields = {
        'Environment': 'as', 'EnvironmentFiles': 'a(sb)', 'UnsetEnvironment': 'as',
        'PassEnvironment': 'as', 'ExecMainStartTimestamp': 't',
    }
    if major >= 247:
        fields.update(LoadCredential='a(ss)', SetCredential='a(say)')
    if major >= 250:
        fields.update(LoadCredentialEncrypted='a(ss)', SetCredentialEncrypted='a(say)')
    if major >= 254:
        fields['ImportCredential'] = 'as'
    values = _bus_values(client, unit, fields)
    if any(values.get(name) for name in ('PassEnvironment', 'SetCredential', 'SetCredentialEncrypted',
                                        'ImportCredential')):
        raise RuntimeErrorSafe('Unsupported systemd credential directive; use file-backed LoadCredential or EnvironmentFile')
    environment = {}
    inspected_names = names | _RUNTIME_OVERRIDES
    for entry in values['Environment']:
        name, sep, value = entry.partition('=')
        if not sep or not _ASSIGNMENT.fullmatch(name):
            raise RuntimeErrorSafe('Invalid effective NetBox service environment')
        if name in inspected_names:
            environment[name] = value
    revisions = []
    for path, optional in values['EnvironmentFiles']:
        if not isinstance(path, str) or type(optional) is not bool or any(c in path for c in '*?[%'):
            raise RuntimeErrorSafe('Unsupported systemd EnvironmentFile path')
        revision, raw = _source(Path(path), read=True, optional=optional)
        revisions.append((path, optional, revision))
        if raw is not None:
            environment.update(_systemd_environment_file(raw, inspected_names))
    for entry in values['UnsetEnvironment']:
        name, equals, value = entry.partition('=')
        if not equals or environment.get(name) == value:
            environment.pop(name, None)
    if environment.pop('DJANGO_SETTINGS_MODULE', 'netbox.settings') != 'netbox.settings' or any(
            name in environment for name in _RUNTIME_OVERRIDES):
        raise RuntimeErrorSafe('Unsupported NetBox service interpreter or settings override')
    if len(environment) > MAX_DECLARATIONS or any(
            '\x00' in value or len(value.encode('utf-8')) > MAX_VALUE_BYTES for value in environment.values()):
        raise RuntimeErrorSafe('NetBox service environment exceeds credential limits')

    credentials = {}
    for directive in ('LoadCredential', 'LoadCredentialEncrypted'):
        for name, path in values.get(directive, ()):
            if (not _CREDENTIAL_ID.fullmatch(name) or not _SAFE_PROPERTY_PATH.fullmatch(path)
                    or name in credentials):
                raise RuntimeErrorSafe('Unsupported systemd credential mapping; use unique IDs and absolute regular files')
            source = Path(path)
            revision, _ = _source(source)
            credentials[name] = NativeCredential(directive, name, source, revision)
    if credentials and any(entry.partition('=')[0] == 'CREDENTIALS_DIRECTORY'
                           for entry in values['UnsetEnvironment']):
        raise RuntimeErrorSafe('Unsupported systemd credential delivery setting for CREDENTIALS_DIRECTORY')
    providers = tuple(sorted(
        {entry.directive for entry in credentials.values()}
        | ({'EnvironmentFile'} if revisions else set())
        | ({'Environment'} if any(entry.partition('=')[0] in names
                                 for entry in values['Environment']) else set())
    ))
    return environment, tuple(sorted(credentials.values(), key=lambda entry: entry.name)), tuple(revisions), providers, values


def _running_service_environment(pid: str, uid: int, gid: int, cgroup: str, names) -> dict[str, str]:
    """Compare only initial service variables. Python's later changes stay in Python."""
    try:
        process = Path('/proc') / pid
        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_DIRECTORY
        fd = os.open(process, flags)
        try:
            if os.fstat(fd).st_uid != uid or not cgroup.startswith('/'):
                raise ValueError
            def read(name):
                with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd), 'rb') as stream:
                    contents = stream.read(1024 * 1024 + 1)
                if not contents or len(contents) > 1024 * 1024:
                    raise ValueError
                return contents
            groups = tuple(line.split(b':', 2)[-1] for line in read('cgroup').splitlines())
            if cgroup.encode() not in groups:
                raise ValueError
            status = dict(line.split(b':', 1) for line in read('status').splitlines() if b':' in line)
            if (int(status[b'Uid'].split()[1]) != uid or int(status[b'Gid'].split()[1]) != gid):
                raise ValueError
            values = {}
            for entry in read('environ').split(b'\0'):
                key, _, value = entry.partition(b'=')
                if key in names:
                    if key.decode() in values:
                        raise ValueError
                    values[key.decode()] = value.decode('utf-8')
            if os.fstat(fd).st_uid != uid:
                raise ValueError
        finally:
            os.close(fd)
        return values
    except (OSError, ValueError, KeyError, IndexError, UnicodeError):
        raise RuntimeErrorSafe('Cannot verify the running NetBox service environment; restart both services and rediscover') from None


def _paths(properties: dict[str, str]) -> tuple[Path, Path, Path]:
    working = properties.get('WorkingDirectory', '')
    command = properties.get('ExecStart', '')
    paths = re.findall(r'(?:^|[ {;])path=([^ ;}]+)', command)
    if not working.startswith('/') or len(paths) != 1:
        raise RuntimeErrorSafe('Cannot discover the NetBox runtime from its service')
    service_directory = Path(working)
    executable = Path(paths[0])
    python = executable.parent / 'python'
    manage = service_directory / 'manage.py'
    if not manage.is_file():
        manage = service_directory / 'netbox' / 'manage.py'
    try:
        trusted_discovery_executable(str(executable))
        trusted_discovery_executable(str(python))
        if not manage.is_file():
            raise ValueError
        for path in (manage, *manage.parents, manage.resolve(strict=True)):
            info = path.stat()
            if info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError
    except (OSError, ValueError, RuntimeError):
        raise RuntimeErrorSafe('Cannot verify NetBox Python and manage.py from its service') from None
    return python, manage.parent, service_directory


def netbox_runtime(cfg: Configuration, runner=subprocess.run, *, configured_only: bool = False) -> NetBoxRuntime:
    unit = cfg.units.get('netbox')
    if not unit:
        raise RuntimeErrorSafe('NetBox service is not configured')
    client = (partial(run_isolated_discovery, runner=runner) if runner is subprocess.run else runner)
    names = CREDENTIAL_NAMES.union(cfg.application_environment_allow)
    try:
        response = client(['systemctl', 'show', '--no-pager', '--property=' + _PROPERTIES, unit],
                          capture_output=True, text=True, timeout=20, check=False)
        if response.returncode:
            raise RuntimeErrorSafe('Cannot inspect the configured NetBox service')
        properties = dict(line.split('=', 1) for line in response.stdout.splitlines() if '=' in line)
        if properties.get('LoadState') != 'loaded' or properties.get('NeedDaemonReload') == 'yes':
            raise RuntimeErrorSafe('NetBox service configuration is unavailable or needs a systemd daemon-reload')
        if (any(properties.get(name) for name in (
                'PAMName', 'RootDirectory', 'RootImage', 'NetworkNamespacePath', 'JoinsNamespaceOf',
                'SELinuxContext', 'AppArmorProfile', 'BindPaths', 'BindReadOnlyPaths', 'ExecSearchPath'))
                or any(properties.get(name) == 'yes' for name in ('DynamicUser', 'PrivateUsers', 'PrivateNetwork'))
                or properties.get('ProtectHome', 'no') not in ('', 'no')):
            raise RuntimeErrorSafe('Unsupported NetBox service execution context; verify unit isolation settings')
        username = properties.get('User', '')
        if not _USERNAME.fullmatch(username):
            raise RuntimeErrorSafe('NetBox service must have a non-root service user')
        account = pwd.getpwuid(int(username)) if username.isdigit() else pwd.getpwnam(username)
        if account.pw_uid == 0:
            raise RuntimeErrorSafe('NetBox service must have a non-root service user')
        primary = properties.get('Group')
        gid = (int(primary) if primary.isdecimal() else grp.getgrnam(primary).gr_gid) if primary else account.pw_gid
        groups = set(os.getgrouplist(account.pw_name, gid))
        for group in shlex.split(properties.get('SupplementaryGroups', '')):
            groups.add(int(group) if group.isdecimal() else grp.getgrnam(group).gr_gid)
        python, cwd, service_directory = _paths(properties)
        unit_paths = (properties['FragmentPath'], *shlex.split(properties.get('DropInPaths', '')))
        environment, credentials, files, providers, values = _configured_context(
            client, properties.get('Id') or unit, names, unit_paths,
        )
        unit_revisions = tuple(
            _source(Path(path).resolve(strict=True))[0] for path in unit_paths if path
        )
        config_path = cwd / 'netbox/configuration.py'
        config_revision = _source(config_path.resolve(strict=True))[0]
        pid = properties.get('MainPID', '0')
        if not configured_only and pid.isdecimal() and int(pid) > 0:
            live = _running_service_environment(
                pid, account.pw_uid, gid, properties.get('ControlGroup', ''), {name.encode() for name in names},
            )
            if live != environment:
                raise RuntimeErrorSafe('NetBox service credentials changed; restart both services and rediscover')
            started = values['ExecMainStartTimestamp'] * 1000
            if started and config_revision[6] > started:
                raise RuntimeErrorSafe('NetBox configuration changed; restart both services and rediscover')
            if credentials and (not started or any(rev[6] > started for rev in (
                    *unit_revisions, *(entry.revision for entry in credentials)))):
                raise RuntimeErrorSafe('Systemd credential source changed; restart both services and rediscover')
        return NetBoxRuntime(account.pw_name, python, cwd, environment, credentials,
                             (unit_revisions, files, config_revision), account.pw_uid, gid,
                             tuple(sorted(groups)), service_directory, providers, account.pw_dir)
    except RuntimeErrorSafe:
        raise
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        raise RuntimeErrorSafe('Cannot verify NetBox service credentials and account') from None


_NATIVE_BOOTSTRAP = """
import json
import os
import sys
try:
    data = json.loads(sys.stdin.buffer.read(2 * 1024 * 1024))
    env = data['environment']
    if data['credentials']:
        directory = os.environ['CREDENTIALS_DIRECTORY']
        if not os.path.isabs(directory):
            raise ValueError
        if not all(os.path.isfile(os.path.join(directory, name)) for name in data['credentials']):
            raise ValueError
        env['CREDENTIALS_DIRECTORY'] = directory
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    os.execve(sys.argv[1], sys.argv[1:], env)
except Exception:
    sys.exit(125)
"""


def _stop_credential_unit(unit: str):
    client = partial(run_isolated_discovery, runner=subprocess.run)
    try:
        stopped = client(['systemctl', 'stop', unit], timeout=25, capture_output=True, check=False)
        if stopped.returncode == 0:
            return
        state = client(['systemctl', 'show', '--property=LoadState,ActiveState', unit],
                       timeout=15, capture_output=True, text=True, check=False)
        lines = state.stdout.splitlines()
        if 'LoadState=not-found' in lines or (state.returncode == 0 and 'ActiveState=inactive' in lines):
            return
    except (OSError, subprocess.SubprocessError):
        pass
    raise RuntimeErrorSafe('Cannot verify cleanup of the temporary NetBox credential unit')


def run_application(runtime, arguments, *, environment=None, runner=run_managed,
                    timeout=60, capture=True, text=True, cwd=None, mounts=()):
    """Run verified Django code as the service user, with only application data."""
    env = clean_tool_environment()
    env['HOME'] = runtime.home
    env.update(runtime.environment if environment is None else environment)
    working = cwd or runtime.service_directory or runtime.working_directory
    args = [str(runtime.python), *arguments]
    if working != runtime.working_directory and arguments[:1] == ['-c']:
        args[2] = f'import sys; sys.path.insert(0, {str(runtime.working_directory)!r})\n' + args[2]
    output = dict(stdout=subprocess.PIPE if capture else subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if runtime.uid is None or runtime.uid == 0 or runtime.gid is None:
        raise RuntimeErrorSafe('Cannot run NetBox without a verified unprivileged service account')
    if not runtime.credentials and not mounts:
        if capture and runner is run_managed:
            output = dict(capture_output=True, capture_pipes=True)
        return runner(args, cwd=working, env=env, user=runtime.uid, group=runtime.gid,
                      extra_groups=list(runtime.groups), stdin=subprocess.DEVNULL,
                      timeout=timeout, check=False, text=text, **output)
    if (not _SAFE_PROPERTY_PATH.fullmatch(str(working))
            or any('$' in arg or '%' in arg for arg in args)):
        raise RuntimeErrorSafe('Unsupported command or execution path for systemd credentials')
    for credential in runtime.credentials:
        if _source(credential.source)[0] != credential.revision:
            raise RuntimeErrorSafe('Systemd credential source changed; rediscover before retrying')
    unit = 'netbox-ops-credentials-' + secrets.token_hex(12) + '.service'
    argv = [
        'systemd-run', '--quiet', '--wait', '--pipe', '--collect', '--unit=' + unit,
        '--service-type=exec',
        f'--property=User={runtime.uid}', f'--property=Group={runtime.gid}',
        '--property=WorkingDirectory=' + str(working), '--property=NoNewPrivileges=yes',
        '--property=PrivateDevices=yes', '--property=KillMode=control-group',
        '--property=TimeoutStopSec=10', f'--property=RuntimeMaxSec={timeout}',
        '--property=LimitCORE=0',
        '--property=UnsetEnvironment=LD_PRELOAD LD_LIBRARY_PATH PYTHONHOME PYTHONPATH',
    ]
    if runtime.groups:
        argv.append('--property=SupplementaryGroups=' + ' '.join(map(str, runtime.groups)))
    argv.extend(credential.property_argument() for credential in runtime.credentials)
    if mounts:
        if any(not _SAFE_PROPERTY_PATH.fullmatch(str(path)) for pair in mounts for path in pair):
            raise RuntimeErrorSafe('Cannot verify the read-only NetBox preflight paths')
        argv.append('--property=ProtectSystem=strict')
        argv.extend(f'--property=BindReadOnlyPaths={source}:{target}' for source, target in mounts)
    argv.extend(('--', str(runtime.python), '-I', '-S', '-c', _NATIVE_BOOTSTRAP, *args))
    if capture:
        # systemd forwards the actual descriptors into the non-root service.
        # Pipes avoid root-owned regular file descriptors rejected by SELinux.
        output = dict(capture_output=True, capture_pipes=True)
    with os.fdopen(os.memfd_create('netbox-ops-application'), 'w+b') as stream:
        stream.write(json.dumps({'credentials': [entry.name for entry in runtime.credentials],
                                 'environment': env}).encode())
        stream.seek(0)
        try:
            client = partial(run_isolated_discovery, runner=run_managed)
            result = client(argv, stdin=stream, timeout=timeout + 20, check=False, text=text, **output)
        except (OSError, subprocess.SubprocessError, ManagedProcessError, ManagedOutputError):
            raise RuntimeErrorSafe('Systemd credential command failed; verify host support and credential access') from None
        finally:
            _stop_credential_unit(unit)
    if result.returncode in (125, 243):
        raise RuntimeErrorSafe('Required systemd credential unavailable in the maintenance unit')
    # systemd's service setup exit statuses describe the failed boundary
    # without forwarding the unit's output or the invocation to the caller.
    setup_phase = {
        200: 'working directory', 203: 'executable', 208: 'standard input',
        209: 'standard output', 216: 'group', 217: 'user', 222: 'standard error',
        226: 'mount namespace', 227: 'no-new-privileges', 229: 'SELinux context',
    }.get(result.returncode)
    if setup_phase:
        raise RuntimeErrorSafe(f'Cannot start the NetBox maintenance unit ({setup_phase})')
    if result.returncode == 1:
        error = result.stderr
        if isinstance(error, bytes):
            error = error.decode('utf-8', 'replace')
        if error:
            for marker, phase in (
                ('Unknown assignment', 'unsupported transient unit property'),
                ('Failed to connect to bus', 'system bus connection'),
                ('Failed to start transient service unit', 'transient unit support'),
                ('Failed to start transient service', 'transient unit support'),
            ):
                if marker in error:
                    raise RuntimeErrorSafe(f'Cannot start the NetBox maintenance unit; verify {phase}')
    return result


# This code runs under the NetBox virtualenv and user, not the netbox-ops venv.
# It changes in-memory Django settings only; it cannot apply migrations.
DJANGO_STAGE_CHECK = APPLICATION_CREDENTIAL_REVISION + """
import io
import os
import sys

stage = os.environ.pop('NBO_STAGE_DATABASE')
active = os.environ.pop('NBO_ACTIVE_DATABASE')
expected = os.environ.pop('NBO_EXPECTED_IDENTITY', '')
revision_key = os.environ.pop('NBO_RESTORE_CREDENTIAL_KEY', '')
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'netbox.settings')

# Reject unexpected Django database connections, including during app setup.
from django.db.backends.base.base import BaseDatabaseWrapper
original_ensure = BaseDatabaseWrapper.ensure_connection

def stage_only(self):
    if self.settings_dict.get('NAME') != stage:
        raise RuntimeError('Database access outside staged restore is blocked')
    return original_ensure(self)

BaseDatabaseWrapper.ensure_connection = stage_only

failure = 11
try:
    if revision_key:
        plugin_material = configured_credential_material()
    from django.conf import settings
    databases = settings.DATABASES
    if set(databases) != {'default'}:
        raise RuntimeError('Unsupported multiple database aliases')
    db = databases['default']
    if db.get('ENGINE') != 'django.db.backends.postgresql' or db.get('NAME') != active:
        raise RuntimeError('NetBox database settings do not match the configured backup')
    db['NAME'] = stage

    failure = 12
    import django
    django.setup()

    failure = 13
    from django.db import connections
    with connections['default'].cursor() as cursor:
        cursor.execute(%r)
        identity = cursor.fetchone()[0]
        if (not identity.startswith(stage + '|')) or (expected and identity != expected):
            raise RuntimeError('Staged database connection verification failed')

    failure = 14
    from django.db.migrations.executor import MigrationExecutor
    executor = MigrationExecutor(connections['default'])
    if executor.migration_plan(executor.loader.graph.leaf_nodes()):
        sys.exit(10)

    from django.core.management import call_command
    call_command('migrate', check=True, interactive=False, verbosity=0,
                 stdout=io.StringIO(), stderr=io.StringIO())
    failure = 15
    if revision_key:
        print(credential_revision(revision_key, settings, db, plugin_material))
except SystemExit as error:
    sys.exit(10 if error.code == 10 else failure)
except BaseException:
    sys.exit(failure)
""" % DATABASE_IDENTITY_SQL

_RESTORE_CREDENTIAL_CHECK = APPLICATION_CREDENTIAL_REVISION + """
import os
revision_key = os.environ.pop('NBO_RESTORE_CREDENTIAL_KEY')
os.environ['DJANGO_SETTINGS_MODULE'] = 'netbox.settings'
plugin_material = configured_credential_material()
from django.conf import settings
print(credential_revision(revision_key, settings, settings.DATABASES['default'], plugin_material))
"""


@dataclass(frozen=True)
class RestoreCredentialCheck:
    services: ServiceCredentials = field(repr=False)
    key: str = field(repr=False)


def check_staged_migrations(cfg: Configuration, database: str, runner=run_managed, *,
                            expected_identity: str = '') -> RestoreCredentialCheck:
    """Check core and enabled plugin migrations without touching the active DB."""
    if not re.fullmatch(r'nbo_stage_[0-9a-f]{16}', database):
        raise RuntimeErrorSafe('Invalid staged database name')
    services = ServiceCredentials(cfg.application_environment_allow)
    key = secrets.token_hex(32)
    try:
        for name in ('netbox', 'netbox-rq'):
            runtime = netbox_runtime(replace(cfg, units={**cfg.units, 'netbox': cfg.units[name]}))
            services.observe_runtime(name, runtime)
        for name in ('netbox', 'netbox-rq'):
            runtime = services.runtime(name)
            env = dict(runtime.environment, NBO_STAGE_DATABASE=database, NBO_ACTIVE_DATABASE=cfg.database,
                       NBO_EXPECTED_IDENTITY=expected_identity, NBO_RESTORE_CREDENTIAL_KEY=key)
            result = run_application(runtime, ['-c', DJANGO_STAGE_CHECK], environment=env,
                                     runner=runner, timeout=300)
            if result.returncode == 10:
                raise RuntimeErrorSafe('Restored database has unapplied NetBox or plugin migrations')
            if result.returncode:
                phase = {
                    11: 'settings loading', 12: 'application initialization', 13: 'database identity',
                    14: 'migration graph', 15: 'credential consistency', 226: 'systemd mount namespace',
                }.get(result.returncode, 'application command launch')
                raise RuntimeErrorSafe(f'Cannot validate NetBox and plugin migrations on staged database ({phase})')
            services.observe_signature(result.stdout.strip())
    except MigrationEnvironmentError:
        raise RuntimeErrorSafe('NetBox web and RQ credential sources differ') from None
    except (OSError, subprocess.SubprocessError, ManagedProcessError, ManagedOutputError):
        raise RuntimeErrorSafe('Cannot execute the staged Django migration check') from None
    return RestoreCredentialCheck(services, key)


def revalidate_restore_credentials(cfg: Configuration, checked: RestoreCredentialCheck) -> None:
    try:
        for name in ('netbox', 'netbox-rq'):
            runtime = netbox_runtime(replace(cfg, units={**cfg.units, 'netbox': cfg.units[name]}))
            checked.services.observe_runtime(name, runtime)
            environment = dict(runtime.environment, NBO_RESTORE_CREDENTIAL_KEY=checked.key)
            result = run_application(runtime, ['-c', _RESTORE_CREDENTIAL_CHECK], environment=environment)
            if result.returncode:
                raise RuntimeErrorSafe('Cannot revalidate NetBox application credentials during restore')
            checked.services.observe_signature(result.stdout.strip())
    except MigrationEnvironmentError:
        raise RuntimeErrorSafe('NetBox credential sources changed during restore') from None
    except (OSError, ValueError, TypeError, subprocess.SubprocessError, ManagedProcessError, ManagedOutputError):
        raise RuntimeErrorSafe('Cannot revalidate NetBox application credentials during restore') from None
