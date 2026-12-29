"""Read-only checks that the backup and upgrade target the running installation."""
from __future__ import annotations

import hashlib
import json
import os
import pwd
import re
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path
from functools import partial
from typing import Callable

from .upgrade_messages import UpgradeMessage, diagnostic_prefix
from .backups import LTREE_AVAILABLE_SQL, LTREE_INSTALLED_SQL, _isolated_pg_binary, _sql, observe_backup_ltree_catalogue
from .config import (
    Configuration, DATABASE_PATTERN, migration_configuration_identity, reload_migration_configuration,
)
from .migration_environment import (
    CREDENTIAL_NAMES, ServiceCredentials, MigrationEnvironmentError, MigrationEnvironmentReason,
    MigrationEnvironmentBinding, MigrationEnvironmentSnapshot, clean_tool_environment, clean_upgrade_environment,
    resolve_migration_environment, run_isolated_discovery,
)
from .platform import pg_binary
from .restore_environment import RuntimeErrorSafe, netbox_runtime
from .upgrade_discovery import GitNetBoxInstallation
from .upgrade_execution import UpgradeExecutionError

# Compare the real database connection with the local postgres backup connection.
# The identity is not logged and contains no password or connection string.
_IDENTITY_SQL = (
    "SELECT current_database() || '|' || current_setting('port') || '|' || "
    "extract(epoch from pg_postmaster_start_time())::text"
)

_PROBE = """
import json
import os
from pathlib import Path
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'netbox.settings')
from django.conf import settings
from django.db import connections
databases = settings.DATABASES
if set(databases) != {'default'}:
    raise SystemExit(1)
db = databases['default']
if db.get('ENGINE') != 'django.db.backends.postgresql':
    raise SystemExit(1)
if db.get('NAME') != os.environ.pop('NBO_EXPECTED_DB'):
    raise SystemExit(1)
if Path(settings.MEDIA_ROOT).resolve(strict=True) != Path(os.environ.pop('NBO_EXPECTED_MEDIA')):
    raise SystemExit(1)
if sorted(settings.PLUGINS) != json.loads(os.environ.pop('NBO_EXPECTED_PLUGINS')):
    raise SystemExit(1)
verify_role = os.environ.pop('NBO_VERIFY_MIGRATION_ROLE') == '1'
if verify_role and (not db.get('USER') or not db.get('HOST')
                    or str(db['HOST']).startswith('/')):
    raise SystemExit(1)
with connections['default'].cursor() as cursor:
    if verify_role:
        cursor.execute('SELECT session_user::text')
        if cursor.fetchone()[0] != db['USER']:
            raise SystemExit(1)
    cursor.execute(%r)
    print(cursor.fetchone()[0])
""" % _IDENTITY_SQL


def upgrade_environment(base_python: Path) -> dict[str, str]:
    """Do not pass inherited service, Git or Python overrides to the root script."""
    return clean_upgrade_environment(base_python)


def verify_service_credentials(cfg: Configuration, services: ServiceCredentials) -> None:
    """Check that the same values will be available with the writers stopped."""
    if not services.selected():
        return
    try:
        for name in ('netbox', 'netbox-rq'):
            unit = replace(cfg, units={**cfg.units, 'netbox': cfg.units[name]})
            runtime = netbox_runtime(unit, runner=partial(run_isolated_discovery, runner=subprocess.run),
                                     configured_only=True)
            services.observe(runtime.environment)
    except (RuntimeErrorSafe, MigrationEnvironmentError):
        raise UpgradeExecutionError(UpgradeMessage(
            'NetBox service credentials differ or changed during upgrade', 'migration_service_changed')) from None


def _application_environment(base_python: Path, snapshot: MigrationEnvironmentSnapshot | None,
                             services: ServiceCredentials, environment: dict[str, str]) -> dict[str, str]:
    if snapshot is None:
        services.observe(environment)
        application = upgrade_environment(base_python) | services.selected()
    else:
        application = snapshot.application_environment(base_python)
    # Both probes drop privileges. libpq consults HOME for .postgresql
    # certificates even with an explicit password. Avoid root's private home.
    application['HOME'] = '/'
    return application


def _diagnostic_probe(script: str) -> str:
    """Classify a small fixed set of child failures without echoing exceptions."""
    return """
import json
import os
import re
import sys
import traceback
try:
    exec(compile(%r, '<netbox-ops-probe>', 'exec'))
except Exception as exc:
    allowed = %r
    diagnostic = {'status': 'unknown', 'reason': 'probe_failed'}
    visited = set()
    for _ in range(8):
        if exc is None or id(exc) in visited:
            break
        visited.add(id(exc))
        if isinstance(exc, PermissionError):
            diagnostic['reason'] = 'file_access'
        elif getattr(exc, 'sqlstate', None) == '42501':
            diagnostic['reason'] = 'query_denied'
        elif type(exc).__name__ == 'OperationalError':
            # libpq can reject the connection before a SQLSTATE is available.
            # Only a fixed classification may leave this process.
            if 'password authentication failed for user' in str(exc):
                diagnostic['reason'] = 'authentication'
                break
            diagnostic['reason'] = 'connection'
        elif type(exc).__name__ == 'ImproperlyConfigured':
            diagnostic['reason'] = 'configuration'
        if isinstance(exc, KeyError):
            for frame, _line in traceback.walk_tb(exc.__traceback__):
                if frame.f_code is type(os.environ).__getitem__.__code__:
                    name = frame.f_locals.get('key')
                    if (isinstance(name, str) and name not in os.environ
                            and (name in allowed or re.fullmatch(r'NETBOX_[A-Z0-9_]{1,63}', name))):
                        reason = 'missing_variable' if name in allowed else 'unsupported_variable'
                        diagnostic = {'status': 'unknown', 'reason': reason, 'variable': name}
                        break
        if diagnostic['reason'] in ('missing_variable', 'unsupported_variable'):
            break
        if getattr(exc, 'sqlstate', None) in ('28P01', '28000'):
            diagnostic = {'status': 'unknown', 'reason': 'authentication'}
        exc = exc.__cause__ or exc.__context__
    print(json.dumps(diagnostic))
    sys.exit(1)
""" % (script, tuple(sorted(CREDENTIAL_NAMES)))


def _probe_failure(result) -> UpgradeMessage:
    """Untrusted subprocess output can select fixed messages, not their text."""
    raw = getattr(result, 'stdout', None)
    if isinstance(raw, str) and len(raw) <= 1024:
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError):
            value = None
        if isinstance(value, dict) and value.get('status') == 'unknown':
            if (set(value) == {'status', 'reason', 'variable'}
                    and value['reason'] == 'missing_variable'
                    and isinstance(value['variable'], str) and value['variable'] in CREDENTIAL_NAMES):
                return UpgradeMessage('required environment variable missing: {variable}',
                                      'probe_missing_variable', variable=value['variable'])
            if (set(value) == {'status', 'reason', 'variable'}
                    and value['reason'] == 'unsupported_variable'
                    and isinstance(value['variable'], str)
                    and re.fullmatch(r'NETBOX_[A-Z0-9_]{1,63}', value['variable'])
                    and value['variable'] not in CREDENTIAL_NAMES):
                return UpgradeMessage(
                    'Migration environment is missing {variable}. NetBox Ops does not copy this variable from the service.',
                    'probe_unsupported_variable', variable=value['variable'])
            for reason, message in (
                ('connection', 'PostgreSQL connection failed. Check the host, port and TLS settings.'),
                ('file_access', 'Access denied reading local configuration or certificates.'),
                ('query_denied', 'PostgreSQL denied the read-only query. Check the database role.'),
                ('configuration', 'NetBox configuration failed to load. Check the required service variables.'),
            ):
                if value == {'status': 'unknown', 'reason': reason}:
                    return UpgradeMessage(message, 'probe_settings_load' if reason == 'configuration' else 'probe_' + reason)
            if value == {'status': 'unknown', 'reason': 'authentication'}:
                return UpgradeMessage('database authentication failed', 'probe_authentication')
    return UpgradeMessage('read-only database probe failed', 'probe_database_failed')


def migration_environment_message(error: MigrationEnvironmentError) -> UpgradeMessage:
    if error.reason is MigrationEnvironmentReason.REQUIRED_VARIABLE and error.variable:
        return UpgradeMessage('required environment variable missing: {variable}',
                              'probe_missing_variable', variable=error.variable)
    # Only the enum's fixed text is used. Never render an exception, path or source.
    return UpgradeMessage(error.reason.value, 'migration_' + error.reason.name.lower())


class _ClassifiedProbeFailure(Exception):
    """Internal signal carrying only a locally constructed diagnostic."""


def validate_upgrade_runtime(
    cfg: Configuration, installation: GitNetBoxInstallation, base_python: Path,
    enabled_plugins: tuple[str, ...],
    *, runner: Callable = subprocess.run, discover: Callable = netbox_runtime,
    sql: Callable = _sql, snapshot: MigrationEnvironmentSnapshot | None = None,
    services: ServiceCredentials | None = None,
) -> str | None:
    """Verify both writers and the upgrade script will use the backed-up DB/media.

    Support the standard Git layout, as the existing backup version detection
    reads /opt/netbox. A mismatched service, database, media path or environment
    is a blocker, not an unverified compatibility warning.
    """
    if cfg.migration_environment is not None and snapshot is None:
        raise UpgradeExecutionError(UpgradeMessage(
            'Migration environment must be explicitly resolved', 'migration_unresolved'))
    try:
        root = installation.root
        if root != Path('/opt/netbox'):
            raise ValueError
        units = [cfg.units[name] for name in ('netbox', 'netbox-rq', 'nginx', 'postgresql', 'redis')]
        if len(set(units)) != len(units):
            raise ValueError
        media = cfg.media_directory.resolve(strict=True)
        if media != cfg.media_directory or not media.is_dir():
            raise ValueError
        # The recovery point must not live in the worktree or media being copied.
        backup = cfg.backup_directory.resolve()
        if (backup != cfg.backup_directory or backup.is_relative_to(root)
                or root.is_relative_to(backup) or backup.is_relative_to(media)
                or media.is_relative_to(backup)):
            raise ValueError
        expected = sql(_IDENTITY_SQL, database=cfg.database, cfg=cfg,
                       **({'isolated': True} if snapshot is not None else {}))
        if not expected.startswith(cfg.database + '|'):
            raise ValueError
        services = services or ServiceCredentials()
        for name in ('netbox', 'netbox-rq'):
            service_cfg = replace(cfg, units={**cfg.units, 'netbox': cfg.units[name]})
            runtime = discover(service_cfg, runner=partial(run_isolated_discovery, runner=runner))
            if (runtime.python != installation.python
                    or runtime.working_directory != root / 'netbox'):
                raise ValueError
            account = (pwd.getpwuid(int(runtime.username)) if runtime.username.isdigit()
                       else pwd.getpwnam(runtime.username))
            if account.pw_uid == 0:
                raise ValueError
            # Probe the actual service environment and the restricted script
            # environment as the non-root NetBox user. Never execute a
            # root-owned helper with environment read from a service process.
            application = _application_environment(base_python, snapshot, services, runtime.environment)
            verify_role = snapshot is not None or bool(services.selected())
            for migration, environment in ((False, runtime.environment), (True, application)):
                env = dict(environment)
                env['NBO_VERIFY_MIGRATION_ROLE'] = str(int(migration and verify_role))
                env['NBO_EXPECTED_DB'] = cfg.database
                env['NBO_EXPECTED_MEDIA'] = str(media)
                env['NBO_EXPECTED_PLUGINS'] = json.dumps(sorted(enabled_plugins))
                result = runner(
                    [str(runtime.python), '-c', _diagnostic_probe(_PROBE)], cwd=runtime.working_directory,
                    env=env, user=account.pw_uid, group=account.pw_gid,
                    extra_groups=os.getgrouplist(account.pw_name, account.pw_gid),
                    capture_output=True, text=True, timeout=60, check=False,
                )
                if result.returncode:
                    failure = _probe_failure(result)
                    if failure.key != 'probe_database_failed':
                        raise _ClassifiedProbeFailure(failure)
                    raise ValueError
                if result.stdout.strip() != expected:
                    raise ValueError
        return hashlib.sha256(expected.encode()).hexdigest() if snapshot is not None else None
    except MigrationEnvironmentError as exc:
        raise UpgradeExecutionError(migration_environment_message(exc)) from None
    except _ClassifiedProbeFailure as exc:
        raise UpgradeExecutionError(exc.args[0]) from None
    except Exception:
        raise UpgradeExecutionError(
            'NetBox services, upgrade environment and local database/media backup targets '
            'could not be matched'
        ) from None

# NetBox 4.7+: catalogue availability is distinct from installation privileges.
# Use a read-only transaction; never create extensions during plan review.
_LTREE_SQL = f"""
SELECT
    ({_IDENTITY_SQL}),
    current_setting('server_version_num'), current_user::text,
    session_user::text, COALESCE(current_schema(), ''), current_setting('search_path'),
    COALESCE((SELECT n.nspname FROM pg_extension e JOIN pg_namespace n
              ON n.oid = e.extnamespace WHERE e.extname = 'ltree'), ''),
    {LTREE_INSTALLED_SQL},
    EXISTS (
        SELECT 1 FROM pg_extension e
        JOIN pg_type t ON t.typnamespace = e.extnamespace AND t.typname = 'ltree'
        WHERE e.extname = 'ltree' AND pg_type_is_visible(t.oid)
          AND has_schema_privilege(e.extnamespace, 'USAGE')
          AND has_type_privilege(t.oid, 'USAGE')
    ),
    {LTREE_AVAILABLE_SQL},
    EXISTS (
        SELECT 1 FROM pg_available_extensions a
        JOIN pg_available_extension_versions v
          ON v.name = a.name AND v.version = a.default_version
        WHERE a.name = 'ltree' AND (v.trusted OR NOT v.superuser
              OR EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user AND rolsuper))
    ) AND has_database_privilege(current_database(), 'CREATE')
      AND COALESCE(has_schema_privilege(current_schema(), 'CREATE'), false),
    COALESCE(has_schema_privilege(current_schema(), 'USAGE'), false),
    COALESCE(host(inet_server_addr()), '')
"""

_LTREE_PROBE = """
import json, os
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'netbox.settings')
from django.conf import settings
from django.db import connections, transaction
db = settings.DATABASES.get('default', {})
if (set(settings.DATABASES) != {'default'}
        or db.get('ENGINE') != 'django.db.backends.postgresql'
        or db.get('NAME') != os.environ.pop('NBO_EXPECTED_DB')):
    print(json.dumps({'status': 'mismatch'}))
else:
    migration = os.environ.pop('NBO_MIGRATION_CONTEXT') == '1'
    # Do not assume the root upgrade script can use a service account's
    # peer/OS-user-dependent database authentication.
    if migration and (not db.get('USER') or not db.get('HOST')
                      or str(db['HOST']).startswith('/')):
        print(json.dumps({'status': 'unknown'}))
    else:
        with transaction.atomic(using='default'):
            with connections['default'].cursor() as cursor:
                cursor.execute('SET TRANSACTION READ ONLY')
                cursor.execute(%r)
                row = cursor.fetchone()
        if migration and row[3] != db['USER']:
            print(json.dumps({'status': 'mismatch'}))
        else:
            print(json.dumps(row))
""" % _LTREE_SQL


class LtreeObservation(UpgradeMessage):
    """A successful catalogue observation, separate from a probe failure."""


@dataclass(frozen=True)
class LtreeEvidence:
    status: str
    details: tuple[str, ...] = ()
    identity: str = ''
    admin_port: int | None = None
    server_version_num: int | None = field(default=None, compare=False, repr=False)
    migration_configuration_failed: bool = False

    @property
    def server_version(self) -> str | None:
        version = self.server_version_num
        if type(version) is not int or not 10000 <= version <= 999999:
            return None
        major, minor = divmod(version, 10000)
        if major < 10:
            middle, patch = divmod(minor, 100)
            return f'{major}.{middle}.{patch}'
        return f'{major}.{minor}'


def observe_backup_ltree(cfg: Configuration) -> LtreeEvidence:
    """Report local catalogue facts without checking or inferring application privileges."""
    status = observe_backup_ltree_catalogue(cfg)
    if status == 'installed':
        observation = LtreeObservation('Local backup database: ltree installed.', 'backup_ltree_installed')
    elif status == 'available':
        observation = LtreeObservation('Local backup database: ltree available, but not installed.',
                                       'backup_ltree_available')
    elif status == 'missing':
        observation = LtreeObservation('Local backup database: ltree files unavailable.',
                                       'backup_ltree_missing')
    else:
        observation = UpgradeMessage('Local backup database: could not read the ltree catalogue.',
                                     'backup_ltree_unknown')
    return LtreeEvidence('unknown', (observation,))


# A narrow administrative path: explicit local Unix socket, postgres peer
# login, same database/instance, no untrusted CREATE privileges in public.
# Never run DDL in a remotely inferred or writable extension schema.
_LTREE_ADMIN_GUARD = f"""
    ({_IDENTITY_SQL}) = :'nbo_identity'
    AND current_database() = :'nbo_database'
    AND current_user = 'postgres' AND session_user = 'postgres'
    AND EXISTS (SELECT 1 FROM pg_roles WHERE rolname = current_user AND rolsuper)
    AND NOT pg_is_in_recovery()
    AND EXISTS (SELECT 1 FROM pg_available_extensions
                WHERE name = 'ltree' AND default_version IS NOT NULL)
    AND NOT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'ltree')
    AND EXISTS (
        SELECT 1 FROM pg_namespace n
        JOIN pg_roles owner ON owner.oid = n.nspowner
        WHERE n.nspname = 'public'
          AND (owner.rolsuper OR (owner.rolname = 'pg_database_owner'
               AND EXISTS (SELECT 1 FROM pg_database d JOIN pg_roles o ON o.oid = d.datdba
                           WHERE d.datname = current_database() AND o.rolsuper)))
          AND NOT EXISTS (SELECT 1 FROM aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) a
                          WHERE a.grantee = 0 AND a.privilege_type = 'CREATE')
          AND NOT EXISTS (SELECT 1 FROM pg_roles r WHERE NOT r.rolsuper
                          AND r.rolname <> 'pg_database_owner'
                          AND has_schema_privilege(r.oid, n.oid, 'CREATE'))
    )
"""


def _ltree_admin_sql(cfg: Configuration, identity: str, port: int, *, install: bool = False,
                     runner: Callable = subprocess.run, isolated: bool = False) -> str:
    """Run only the fixed local catalogue check or extension transaction."""
    if (not DATABASE_PATTERN.fullmatch(cfg.database) or not 1 <= port <= 65535
            or cfg.postgres_port not in (None, port)
            or not re.fullmatch(re.escape(cfg.database) + r'\|' + str(port) + r'\|[0-9]+(?:\.[0-9]+)?', identity)
            or (not isolated and any(name.startswith('PG') for name in os.environ))):
        raise UpgradeExecutionError('Cannot verify a local PostgreSQL administrative connection')
    try:
        binary = Path(_isolated_pg_binary('psql', cfg) if isolated
                      else pg_binary('psql', cfg.pg_bin_directory))
        if not binary.is_absolute():
            raise ValueError
        for path in (binary, *binary.parents, binary.resolve(strict=True), *binary.resolve(strict=True).parents):
            info = path.stat()
            if info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError
        command = [
            '/usr/sbin/runuser', '-u', 'postgres', '--', '/usr/bin/env', '-i',
            'PATH=/usr/sbin:/usr/bin:/sbin:/bin', 'LANG=C.UTF-8', str(binary),
            '-X', '-w', '-qAt', '-v', 'ON_ERROR_STOP=1',
            '-h', '/var/run/postgresql', '-p', str(port), '-U', 'postgres',
            '-d', cfg.database, '-v', 'nbo_identity=' + identity,
            '-v', 'nbo_database=' + cfg.database, '-f', '-',
        ]
        transaction = "BEGIN;\n" if install else "BEGIN READ ONLY;\n"
        transaction += ("SET LOCAL search_path = pg_catalog;\n"
                        "SET LOCAL lock_timeout = '5s';\n"
                        "SET LOCAL statement_timeout = '30s';\n")
        if install:
            transaction += (f"SELECT ({_LTREE_ADMIN_GUARD}) AS safe\n"
                            "\\gset\n"
                            "\\if :safe\n"
                            "CREATE EXTENSION IF NOT EXISTS ltree WITH SCHEMA public;\n"
                            "COMMIT;\nSELECT 'installed';\n"
                            "\\else\nROLLBACK;\nSELECT 'blocked';\n\\endif\n")
        else:
            transaction += f"SELECT ({_LTREE_ADMIN_GUARD});\nROLLBACK;\n"
        environment = clean_tool_environment() if isolated else upgrade_environment(binary)
        result = runner(command, input=transaction, cwd='/', env=environment,
                        capture_output=True, text=True, timeout=60, check=False)
        if result.returncode:
            raise ValueError
        return result.stdout.strip()
    except Exception:
        raise UpgradeExecutionError('Cannot verify or use the local PostgreSQL administrative connection') from None


def _ltree_admin_available(cfg: Configuration, identity: str, port: int, *,
                           isolated: bool = False) -> bool:
    try:
        options = {'isolated': True} if isolated else {}
        return _ltree_admin_sql(cfg, identity, port, **options) == 't'
    except UpgradeExecutionError:
        return False


class MigrationExecutionContext:
    """Operation-local approved snapshot; caller must hold the exclusive lock.

    Re-resolve on every check, but never switch to a different snapshot.
    This is not a substitute for the existing plan or recovery checks.
    """

    __slots__ = ('_cfg', '_live', '_base', '_enabled', '_binding', '_snapshot', '_resolve', '_runtime')

    def __init__(self, cfg: Configuration, live: GitNetBoxInstallation, base_python: Path,
                 enabled: tuple[str, ...], binding: MigrationEnvironmentBinding, *,
                 resolve: Callable = resolve_migration_environment,
                 runtime: Callable = validate_upgrade_runtime):
        self._cfg, self._live, self._base = cfg, live, base_python
        self._enabled, self._binding = enabled, binding
        self._resolve, self._runtime = resolve, runtime
        self._snapshot = self._checked_snapshot()
        self.revalidate()

    def _checked_snapshot(self) -> MigrationEnvironmentSnapshot:
        try:
            fresh = reload_migration_configuration(self._cfg)
            snapshot = self._resolve(fresh.migration_environment)
            if (fresh.migration_environment is None or snapshot is None
                    or not isinstance(self._binding, MigrationEnvironmentBinding)):
                raise MigrationEnvironmentError(MigrationEnvironmentReason.CONFIG_CHANGED)
            return snapshot
        except MigrationEnvironmentError:
            raise UpgradeExecutionError('Migration environment changed after approval') from None

    def revalidate(self) -> None:
        current = self._checked_snapshot()
        if not self._snapshot.matches_revision(current.revision):
            raise UpgradeExecutionError('Migration environment changed after approval')
        try:
            identity = self._runtime(self._cfg, self._live, self._base, self._enabled,
                                     snapshot=self._snapshot)
            actual = self._snapshot.approval_binding(
                migration_configuration_identity(self._cfg), identity, self._base)
            if (actual != self._binding
                    or not self._snapshot.matches_revision(self._checked_snapshot().revision)):
                raise MigrationEnvironmentError(MigrationEnvironmentReason.CONFIG_CHANGED)
        except (MigrationEnvironmentError, UpgradeExecutionError, OSError, ValueError, TypeError):
            raise UpgradeExecutionError('Migration environment changed after approval') from None

    def matches_plan(self, binding: MigrationEnvironmentBinding | None,
                     live: GitNetBoxInstallation, base_python: Path) -> bool:
        return (binding == self._binding and live == self._live and base_python == self._base)

    def ltree_evidence(self, *, administrative: bool = False) -> LtreeEvidence:
        """Observe ltree using the same snapshot as the approved migration commands."""
        self.revalidate()
        options = {'allow_migration_admin': True} if administrative else {}
        evidence = probe_ltree(self._cfg, self._live, snapshot=self._snapshot,
                               base_python=self._base, **options)
        self.revalidate()
        return evidence

    def application_environment(self) -> dict[str, str]:
        self.revalidate()
        return self._snapshot.application_environment(self._base)

    def __reduce_ex__(self, protocol):
        raise TypeError('migration execution context cannot be serialized')


def probe_ltree(cfg: Configuration, live: GitNetBoxInstallation, *,
                runner: Callable = subprocess.run, discover: Callable = netbox_runtime,
                sql: Callable = _sql, admin_probe: Callable = _ltree_admin_available,
                snapshot: MigrationEnvironmentSnapshot | None = None,
                base_python: Path | None = None,
                services: ServiceCredentials | None = None,
                allow_migration_admin: bool = False) -> LtreeEvidence:
    """Match the backup database and check the service and migration roles."""
    # Do not silently upgrade an implicitly resolved diagnostic snapshot into
    # an administrative review. The dedicated caller supplies both inputs.
    migration_admin_requested = (cfg.migration_environment is not None
                                 and allow_migration_admin
                                 and snapshot is not None and base_python is not None)
    rows = []
    details = []
    versions = set()
    identity = ''
    try:
        if cfg.migration_environment is not None and snapshot is None:
            cfg = reload_migration_configuration(cfg)
            snapshot = resolve_migration_environment(cfg.migration_environment)
            if snapshot is None:
                raise MigrationEnvironmentError(MigrationEnvironmentReason.INVALID_SNAPSHOT)
        expected = sql(_IDENTITY_SQL, database=cfg.database, cfg=cfg,
                       **({'isolated': True} if snapshot is not None else {}))
        if not expected.startswith(cfg.database + '|'):
            return LtreeEvidence('mismatch', (UpgradeMessage(
                'Backup database identity does not match the configured database',
                'probe_backup_identity'),))
        identity = hashlib.sha256(expected.encode()).hexdigest()
        services = services or ServiceCredentials()
        for name in ('netbox', 'netbox-rq'):
            service_cfg = replace(cfg, units={**cfg.units, 'netbox': cfg.units[name]})
            runtime = discover(service_cfg, runner=partial(run_isolated_discovery, runner=runner))
            if runtime.python != live.python or runtime.working_directory != live.root / 'netbox':
                return LtreeEvidence('mismatch', (*details, UpgradeMessage(
                    '{name}: service runtime differs from the inspected installation',
                    'probe_runtime_mismatch', name=name)), identity)
            account = (pwd.getpwuid(int(runtime.username)) if runtime.username.isdigit()
                       else pwd.getpwnam(runtime.username))
            if account.pw_uid == 0:
                return LtreeEvidence('unknown', (*details, UpgradeMessage(
                    '{name}: service runs as root; probe refused',
                    'probe_root_refused', name=name)), identity)
            application = _application_environment(base_python or live.python, snapshot, services, runtime.environment)
            for migration, environment in ((False, runtime.environment), (True, application)):
                env = dict(environment)
                env['NBO_EXPECTED_DB'] = cfg.database
                env['NBO_MIGRATION_CONTEXT'] = str(int(migration))
                result = runner(
                    [str(runtime.python), '-c', _diagnostic_probe(_LTREE_PROBE)], cwd=runtime.working_directory,
                    env=env, user=account.pw_uid, group=account.pw_gid,
                    extra_groups=os.getgrouplist(account.pw_name, account.pw_gid),
                    capture_output=True, text=True, timeout=30, check=False,
                )
                context = UpgradeMessage('migration', 'probe_migration') if migration else UpgradeMessage('service', 'probe_service')
                prefix = UpgradeMessage('{name} / {context}', 'probe_context', name=name, context=context)
                if result.returncode:
                    failure = _probe_failure(result)
                    return LtreeEvidence(
                        'unknown', (*details, diagnostic_prefix(prefix, failure)), identity,
                        migration_configuration_failed=(migration and failure.key != 'probe_database_failed'),
                    )
                if not isinstance(result.stdout, str) or len(result.stdout) > 16384:
                    return LtreeEvidence('unknown', (*details, diagnostic_prefix(prefix, UpgradeMessage(
                        'invalid database probe response', 'probe_database_response'))), identity)
                values = json.loads(result.stdout)
                if isinstance(values, dict) and values.get('status') in ('unknown', 'mismatch'):
                    return LtreeEvidence(values['status'], (*details, diagnostic_prefix(prefix, UpgradeMessage('database settings or role could not be verified', 'probe_database_settings'))), identity)
                if (not isinstance(values, list) or len(values) != 13
                        or any(type(x) is not str for x in (*values[:7], values[12]))
                        or any(type(x) is not bool for x in values[7:12])):
                    return LtreeEvidence('unknown', (*details, diagnostic_prefix(prefix, UpgradeMessage('invalid database probe response', 'probe_database_response'))), identity)
                actual, version, role, session, schema, search, extension, installed, usable, available, permitted, usage, address = values
                if actual != expected:
                    return LtreeEvidence('mismatch', (*details, diagnostic_prefix(prefix, UpgradeMessage('database identity differs from backup target', 'probe_database_identity'))), identity)
                # Only catalogue fields; never subprocess errors or connection strings.
                fields = tuple(''.join(c if c.isprintable() else '?' for c in x)[:160]
                               for x in (version, role, session, schema, search, extension))
                observation = (f'PostgreSQL={fields[0]}, role={fields[1]}, session={fields[2]}, '
                               f'schema={fields[3]}, search_path={fields[4]}, extension_schema={fields[5]}, '
                               f'installed={installed}, usable={usable}, available={available}, install_allowed={permitted}')
                details.append(LtreeObservation('{prefix}: {message}', 'prefix', prefix=prefix, message=observation,
                                                service_usable=not migration and installed and usable))
                versions.add(int(version) if re.fullmatch(r'[0-9]{5,6}', version) else None)
                rows.append((migration, schema, installed, usable, available, permitted, usage, address))
    except MigrationEnvironmentError as exc:
        return LtreeEvidence('unknown', (*details, migration_environment_message(exc)), identity,
                             migration_configuration_failed=True)
    except subprocess.TimeoutExpired:
        return LtreeEvidence('unknown', (*details, UpgradeMessage('Read-only database/runtime probe timed out', 'probe_timeout')), identity)
    except Exception:
        return LtreeEvidence('unknown', (*details, UpgradeMessage(
            'Cannot complete database/runtime probe; check service and database access',
            'probe_unavailable')), identity)
    if not rows:
        status = 'unknown'
    elif all(row[2] for row in rows):
        status = 'installed' if all(row[3] for row in rows) else 'unusable'
    elif any(row[2] for row in rows):
        status = 'unknown'
    elif not all(row[4] for row in rows):
        status = 'missing' if not any(row[4] for row in rows) else 'unknown'
    elif not all(row[5] for row in rows if row[0]):
        status = 'permission'
    elif len({row[1] for row in rows}) != 1 or not all(row[1] and row[6] for row in rows):
        status = 'unusable'
    else:
        status = 'available'
    admin_port = None
    # Only the dedicated, environment-bound review may request an opt-in
    # administrative eligibility check. The probe itself never executes DDL.
    admin_allowed = cfg.migration_environment is None or migration_admin_requested
    if (admin_allowed and status == 'permission' and all(row[1] == 'public' and row[6]
            and row[7] in ('127.0.0.1', '::1') for row in rows)):
        try:
            port = int(expected.split('|')[1])
            options = {'isolated': True} if snapshot is not None else {}
            if admin_probe(cfg, expected, port, **options):
                admin_port = port
        except (ValueError, IndexError, UpgradeExecutionError):
            pass  # The native path remains blocked; no speculative admin action.
    version = next(iter(versions)) if len(versions) == 1 else None
    return LtreeEvidence(status, tuple(details), identity, admin_port, version)
