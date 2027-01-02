#!/usr/bin/env python3
"""Real Phase A tests, only inside an independently provisioned CI overlay.

No credential, runtime identity tag or exception text is emitted. Positive
paths use the shipped defaults. Only refusal checks disable a gate in process.
Failure scenarios wrap real maintenance boundaries and preserve their results.
The host discards the overlay.
"""
from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import os
import pwd
import re
import secrets
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

ROOT = Path('/opt/netbox')
CONFIG = ROOT / 'netbox/netbox/configuration.py'
MARKER = Path('/run/netbox-ops-ci-e2e')
STATE = Path('/var/lib/netbox-ops')
PENDING = STATE / 'upgrade.pending'
CI_ROOT = Path('/etc/netbox-ops/migration-ci')
SERVICE_SOURCE = CI_ROOT / 'service.env'
MIGRATION_SOURCE = CI_ROOT / 'migration.env'
POLICY = CI_ROOT / 'config.json'
URL = 'http://127.0.0.1/api/status/'
PLUGIN = 'netbox-inventory'
OLD = '2.7.0'
NEW = '2.7.1'
MODES = ('internal', 'external', 'hybrid', 'rotate-stop', 'rotate-backup', 'pre47-admin')
UNITS = ('netbox.service', 'netbox-rq.service')
PHASE = 'guard'
CANARIES: set[bytes] = set()
EXTERNAL_CANARIES: set[bytes] = set()
MILESTONES: list[str] = []
CALLER_CANARIES: set[bytes] = set()
COMMAND_VIOLATIONS: list[str] = []
COMMAND_COUNTS = {'application': 0, 'auxiliary': 0}
ROCKY_APPROVED = {}
ROCKY_WRITES = []
MEDIA_NAME = 'migration-ci-sentinel.txt'
MEDIA_CONTENT = b'netbox-ops disposable migration environment sentinel\n'
DATA_SLUG = 'migration-ci-sentinel'
DATA_NAME = 'Migration CI sentinel'


class FixtureFailure(Exception):
    """Fixed test label, never subprocess output."""


def require(condition, label):
    if not condition:
        raise FixtureFailure(label)


def run(*args, timeout=60, **kwargs):
    return subprocess.run(
        args, check=True, capture_output=True, timeout=timeout,
        env={'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': '/root', 'LANG': 'C.UTF-8'},
        **kwargs).stdout


def guard(mode, *, rocky=False):
    require(mode in (('external', 'hybrid') if rocky else MODES)
            and os.geteuid() == 0, 'disposable root guard')
    info = MARKER.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0
            and not info.st_mode & 0o022 and MARKER.read_text().strip() == 'netbox-ci-e2e',
            'disposable marker')
    require(run('/usr/bin/systemd-detect-virt', '--vm').strip() in (b'qemu', b'kvm'), 'disposable VM')
    if rocky:
        require(run('/usr/sbin/getenforce').strip() == b'Enforcing', 'Rocky SELinux enforcing')
    require(ROOT.resolve() == ROOT and not PENDING.exists() and not CI_ROOT.exists(), 'fresh fixture')
    version, plugin, installed = (('4.4.10', 'netbox-reorder-rack', '1.1.4')
                                  if mode == 'pre47-admin' else ('4.7.2', PLUGIN, OLD))
    require(run('/usr/bin/git', '-C', str(ROOT), 'describe', '--tags', '--exact-match').strip()
            == ('v' + version).encode(), 'pinned source tag')
    require(run(str(ROOT / 'venv/bin/python'), '-I', '-c',
                f'import importlib.metadata as m; print(m.version({plugin!r}))').strip()
            == installed.encode(), 'pinned plugin source')
    require(run('/usr/sbin/runuser', '-u', 'postgres', '--', '/usr/bin/psql', '-XAtw',
                '-h', '/var/run/postgresql', '-d', 'netbox', '-c',
                "SELECT current_setting('server_version_num')::int / 10000").strip() == b'16',
            'PostgreSQL 16')
    require(all(active(unit) for unit in UNITS), 'live writers')


def active(unit):
    return run('/usr/bin/systemctl', 'show', '-p', 'ActiveState', '--value', unit).strip() == b'active'


def timestamps():
    return tuple(run('/usr/bin/systemctl', 'show', '-p', 'ActiveEnterTimestampMonotonic',
                     '--value', unit) for unit in UNITS)


def private_write(path, data):
    fd, name = tempfile.mkstemp(prefix='.fixture-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        require(stat.S_IMODE(path.stat().st_mode) == 0o600 and path.stat().st_uid == 0,
                'private fixture file')
    finally:
        Path(name).unlink(missing_ok=True)


def assignment(tree, name):
    nodes = [node for node in tree.body if isinstance(node, ast.Assign)
             and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name)
             and node.targets[0].id == name]
    require(len(nodes) == 1, 'expected fixture assignment')
    return nodes[0]


def dict_value(node, name):
    require(isinstance(node, ast.Dict), 'expected fixture dictionary')
    indices = [index for index, key in enumerate(node.keys)
               if isinstance(key, ast.Constant) and key.value == name]
    require(len(indices) == 1, 'expected fixture dictionary key')
    return indices[0]


def env_node(name):
    return ast.parse(f'os.environ[{name!r}]', mode='eval').body


def source_bytes(values):
    require(all(re.fullmatch(r'[0-9a-f]{48,64}', value) for value in values.values()),
            'hex-only disposable credentials')
    return ''.join(f'{name}={value}\n' for name, value in sorted(values.items())).encode()


def configure(mode, *, pre47=False):
    """Move real fixture values, not the database role, to two private sources."""
    from netbox_ops.config import CONFIG_PATH, load_config
    from netbox_ops.migration_environment import initialize_binding_key

    def systemctl(action, *units):
        global PHASE
        previous = PHASE
        if pre47:
            PHASE = f'pre-4.7 fixture configuration systemctl {action}'
        # Allow systemd's standard 90-second stop deadline to elapse.
        run('/usr/bin/systemctl', action, *units, timeout=120 if action == 'stop' else 60)
        if pre47:
            PHASE = previous

    tree = ast.parse(CONFIG.read_text())
    databases = assignment(tree, 'DATABASES').value
    default = databases.values[dict_value(databases, 'default')]
    index = dict_value(default, 'PASSWORD')
    password = ast.literal_eval(default.values[index])
    secret_key = ast.literal_eval(assignment(tree, 'SECRET_KEY').value)
    peppers = ast.literal_eval(assignment(tree, 'API_TOKEN_PEPPERS').value)
    require(all(isinstance(value, str) and len(value) >= 48
                for value in (password, secret_key, *peppers.values())), 'synthetic fixture values')
    CANARIES.update(value.encode() for value in (password, secret_key, *peppers.values()))
    if mode == 'internal':
        return load_config(), {}, b''
    values = {'NETBOX_DB_PASSWORD': password}
    default.values[index] = env_node('NETBOX_DB_PASSWORD')
    # External moves both supported nonempty fixture secrets. Hybrid keeps
    # SECRET_KEY internal. Empty Redis passwords and API token peppers are
    # not moved: the latter are outside the approved variable registry.
    if mode == 'external':
        secret = assignment(tree, 'SECRET_KEY')
        values['NETBOX_SECRET_KEY'] = ast.literal_eval(secret.value)
        secret.value = env_node('NETBOX_SECRET_KEY')
    EXTERNAL_CANARIES.update(value.encode() for value in values.values())
    original = source_bytes(values)
    CI_ROOT.mkdir(mode=0o700)
    private_write(SERVICE_SOURCE, original)
    private_write(MIGRATION_SOURCE, original)
    data = json.loads(CONFIG_PATH.read_text()) if CONFIG_PATH.exists() else {}
    require('upgrade' not in data, 'fresh legacy configuration')
    data['upgrade'] = {'migration_environment': {
        'file': str(MIGRATION_SOURCE), 'allow': sorted(values),
    }}
    private_write(POLICY, json.dumps(data).encode())
    require(initialize_binding_key(), 'explicit binding key provisioning')
    tree.body.insert(0, ast.Import(names=[ast.alias(name='os')]))
    rewritten = ast.unparse(ast.fix_missing_locations(tree)) + '\n'
    require(all(value not in rewritten for value in values.values()), 'removed external literals')
    systemctl('stop', *reversed(UNITS))
    # Preserve the fixture's existing root:netbox ownership and mode.
    CONFIG.write_text(rewritten)
    for unit in UNITS:
        directory = Path('/etc/systemd/system') / (unit + '.d')
        directory.mkdir(mode=0o755, exist_ok=True)
        dropin = directory / '90-migration-ci.conf'
        require(not dropin.exists(), 'fresh unit drop-in')
        private_write(dropin, f'[Service]\nEnvironmentFile={SERVICE_SOURCE}\n'.encode())
    systemctl('daemon-reload')
    systemctl('start', *UNITS)
    return load_config(POLICY), values, original


def wait_health(version='4.7.2'):
    from netbox_ops.upgrade_execution import UpgradeExecutionError
    from netbox_ops.upgrade_health import read_netbox_health

    for _ in range(60):
        try:
            health = read_netbox_health(URL)
            if health.version == version:
                return health
        except UpgradeExecutionError:
            pass
        time.sleep(2)
    raise FixtureFailure('real health')


def no_leak(data, *, external_only=False):
    selected = EXTERNAL_CANARIES if external_only else CANARIES
    require(not any(value in data for value in selected), 'credential exposure')


def audit_subprocess(event, arguments):
    """Observe actual Python spawn boundaries, not only surviving processes."""
    if event != 'subprocess.Popen':
        return
    executable, command, _cwd, environment = arguments
    # All tested credentials are printable hexadecimal. Do not retain arguments
    # or environment values, and never print them even on failure.
    argv = repr((executable, command)).encode()
    if any(value in argv for value in CANARIES):
        COMMAND_VIOLATIONS.append('credential in command arguments')
        raise FixtureFailure('credential in command arguments')
    env = os.environ if environment is None else environment
    payload = repr(dict(env)).encode()
    if any(value in payload for value in CALLER_CANARIES):
        COMMAND_VIOLATIONS.append('caller credential inherited')
        raise FixtureFailure('caller credential inherited')
    application = False
    operation = None
    if isinstance(command, (tuple, list)) and len(command) >= 3:
        if os.fsdecode(command[0]) == str(ROOT / 'venv/bin/python'):
            if os.fsdecode(command[1]) == str(ROOT / 'netbox/manage.py'):
                operation = os.fsdecode(command[2])
                application = operation in ('check', 'migrate', 'collectstatic', 'shell')
            elif os.fsdecode(command[1]) == '-c':
                code = os.fsdecode(command[2])
                application = any(marker in code for marker in (
                    '<netbox-ops-probe>', 'get_installed_plugins', 'SHOW server_version',
                    'settings.STATIC_ROOT', "call_command('collectstatic'"))
                if "call_command('collectstatic'" in code:
                    operation = 'collectstatic'
    COMMAND_COUNTS['application' if application else 'auxiliary'] += 1
    if not application and any(value in payload for value in EXTERNAL_CANARIES):
        COMMAND_VIOLATIONS.append('external credential reached auxiliary process')
        raise FixtureFailure('external credential reached auxiliary process')
    if ROCKY_APPROVED and application and operation is not None:
        if operation in ('check', 'migrate', 'collectstatic'):
            from netbox_ops.migration_environment import CREDENTIAL_NAMES

            if {name: env[name] for name in CREDENTIAL_NAMES if name in env} != ROCKY_APPROVED:
                COMMAND_VIOLATIONS.append('unexpected credential names or values in managed writer')
                raise FixtureFailure('unexpected credential names or values in managed writer')
            ROCKY_WRITES.append(operation)


def service_runtimes(cfg, values):
    """Check both actual service environments; never pass them to root tools."""
    from netbox_ops.migration_environment import run_isolated_discovery
    from netbox_ops.restore_environment import netbox_runtime

    result = []
    for name in ('netbox', 'netbox-rq'):
        runtime = netbox_runtime(
            replace(cfg, units={**cfg.units, 'netbox': cfg.units[name]}),
            runner=lambda args, **kwargs: run_isolated_discovery(
                args, runner=subprocess.run, **kwargs))
        require(runtime.python == ROOT / 'venv/bin/python'
                and runtime.working_directory == ROOT / 'netbox', 'service runtime identity')
        require(all(runtime.environment.get(key) == value for key, value in values.items()),
                'actual service credential environment')
        result.append(runtime)
    return tuple(result)


def django_sentinel(runtime, *, create=False):
    """Write/read a real DB row as the service account, not as the operator."""
    account = pwd.getpwnam(runtime.username)
    require(account.pw_uid != 0, 'non-root sentinel account')
    code = ('from extras.models import Tag; '
            f'Tag.objects.create(name={DATA_NAME!r},slug={DATA_SLUG!r},color="123456")'
            if create else
            'from extras.models import Tag; '
            f'assert Tag.objects.get(slug={DATA_SLUG!r}).name=={DATA_NAME!r}')
    subprocess.run(
        [str(runtime.python), str(ROOT / 'netbox/manage.py'), 'shell', '-c', code],
        cwd=runtime.working_directory, env=dict(runtime.environment),
        user=account.pw_uid, group=account.pw_gid,
        extra_groups=os.getgrouplist(account.pw_name, account.pw_gid),
        check=True, capture_output=True, timeout=60)


def create_media_sentinel(cfg, runtime):
    account = pwd.getpwnam(runtime.username)
    path = cfg.media_directory / MEDIA_NAME
    with path.open('xb') as stream:
        stream.write(MEDIA_CONTENT)
    os.chown(path, account.pw_uid, account.pw_gid)
    path.chmod(0o640)
    return path


def verify_media_sentinel(path, runtime):
    account = pwd.getpwnam(runtime.username)
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == account.pw_uid
            and info.st_gid == account.pw_gid and stat.S_IMODE(info.st_mode) == 0o640
            and path.read_bytes() == MEDIA_CONTENT, 'live media sentinel preserved')


def render_dashboard(cfg, plan, *, executable):
    """Render the actual dashboard and localized review from real metadata."""
    from netbox_ops.config import CONFIG_PATH
    from netbox_ops.i18n import Translator
    from netbox_ops.tui import CursesMenu
    from netbox_ops.upgrade_dashboard import UpgradeDashboard
    from netbox_ops.upgrade_targets import TargetModel
    from netbox_ops.upgrade_ui import discover_context
    from tests.helpers.fake_screen import FakeScreen

    model = TargetModel(discover_context(cfg, releases=False))
    model.reset()
    listing = model.evaluate(model.request('listing', PLUGIN))
    require(model.accept(listing), 'real plugin catalogue accepted')
    model.select(PLUGIN, NEW)
    snapshot = model.evaluate(model.request('assess'))
    require(model.accept(snapshot), 'real target assessment accepted')
    for language in ('en', 'pt'):
        for size in ((16, 50), (34, 140)):
            screen = FakeScreen(dimensions=size)
            menu = CursesMenu(screen, Translator(language),
                              config_path=POLICY if cfg.migration_environment else CONFIG_PATH)
            dashboard = UpgradeDashboard(menu)
            dashboard.cfg, dashboard.model, dashboard.snapshot = cfg, model, snapshot
            dashboard._accept_validation(plan, model.selection)
            require(dashboard._plan_matches() and dashboard._enabled('execute') == executable,
                    'actual dashboard execution readiness')
            require(dashboard._draw(), 'dashboard rendered')
            frame = screen.frames[-1]
            headers = ' '.join(text for y, _, text, _ in frame if y == 4)
            require(menu.t('ut_group_core') in headers
                    and all(menu.t('ut_col_' + name) in headers
                            for name in ('current', 'target', 'status')),
                    'compact and wide localized dashboard headings')
            no_leak(repr(screen.frames).encode())
            # Escape the actual review before the URL or execution prompt.
            screen.keys = iter([27])
            require(not menu._execute_reviewed_upgrade(dashboard.title, cfg, 'plugins', plan),
                    'review cancelled before execution')
            no_leak(repr(screen.frames).encode())


def review(cfg):
    from netbox_ops.upgrade_ui import discover_context, make_plan, summary_lines
    from netbox_ops.i18n import Translator

    plan = make_plan(discover_context(cfg, releases=False), 'plugins', None, {PLUGIN: NEW})
    for language in ('en', 'pt'):
        no_leak(('\n'.join(summary_lines(plan, Translator(language), details=True, localized=True)) + repr(plan)).encode())
    if plan.migration_environment_binding is not None:
        tag = plan.migration_environment_binding.fingerprint_input()
        require(tag not in repr(plan), 'opaque binding representation')
    return plan


def verified_review(cfg):
    plan = review(cfg)
    require(plan.can_execute and plan.current_netbox == plan.target_netbox == '4.7.2',
            'executable plugin-only plan')
    require(bool(plan.dependency_reviews) and all(
        item.resolution.status == 'passed' and item.resolution.checked_core
        and item.ltree == 'installed' for item in plan.dependency_reviews),
        'verified dependencies and real ltree')
    require((plan.migration_environment_binding is not None) == (cfg.migration_environment is not None),
            'expected binding')
    return plan


def execute(cfg, plan):
    from netbox_ops.upgrade_ui import execute_plan

    return execute_plan(cfg, 'plugins', plan, fingerprint=plan.fingerprint,
                        acknowledge_unknowns=True, health_url=URL)


def expect_rejection(cfg, plan):
    from netbox_ops.upgrade_execution import UpgradeExecutionError

    try:
        execute(cfg, plan)
    except UpgradeExecutionError as exc:
        no_leak(str(exc).encode())
        return str(exc)
    raise FixtureFailure('unexpected upgrade acceptance')


def verify_recovery(cfg, plan, recovery, original_config, *, rocky=False):
    from netbox_ops.backups import BackupManager

    directory = recovery.directory
    require(directory.parent == cfg.backup_directory and directory.stat().st_uid == 0
            and stat.S_IMODE(directory.stat().st_mode) == 0o700, 'private recovery directory')
    for path in directory.iterdir():
        require(path.is_file() and not path.is_symlink() and path.stat().st_uid == 0
                and stat.S_IMODE(path.stat().st_mode) == 0o600, 'private recovery files')
        # Configuration may legitimately hold internal credentials; only the
        # externalized values and caller canaries are forbidden here.
        if path.suffix in ('.json', '.py', '.txt'):
            content = path.read_bytes()
            no_leak(content, external_only=path.name == 'configuration.py')
            if rocky:
                no_leak(content, external_only=True)
        require(path.name not in (SERVICE_SOURCE.name, MIGRATION_SOURCE.name, 'migration-environment.key'),
                'external source excluded from recovery')
    record = json.loads(recovery.manifest.read_text())
    require(record['git_commit'] == plan.source.installation.commit
            and record['plan_fingerprint'] == plan.fingerprint
            and record['current_netbox'] == record['target_netbox'] == '4.7.2'
            and [PLUGIN, OLD] in record['plugin_versions'], 'exact recovery identity')
    require((directory / 'configuration.py').read_bytes() == original_config, 'original configuration backup')
    metadata = BackupManager(replace(cfg, backup_directory=directory)).verify('combined', recovery.archive)
    require(metadata['kind'] == 'combined' and metadata['database'] == cfg.database
            and metadata['netbox_version'] == '4.7.2', 'real archive verification')
    with tarfile.open(recovery.archive, 'r:gz') as archive:
        require(all(Path(member.name).name not in (
            SERVICE_SOURCE.name, MIGRATION_SOURCE.name, 'migration-environment.key')
            for member in archive), 'no external source in archive')
        manifest = archive.extractfile('manifest.json')
        require(manifest is not None, 'archive manifest')
        no_leak(manifest.read())
        media = archive.extractfile('payload/media/' + MEDIA_NAME)
        require(media is not None and media.read() == MEDIA_CONTENT, 'media sentinel in verified archive')
        # Inspect the decompressed members incrementally. Overlap preserves
        # canary matches across chunk boundaries, without retaining payloads.
        overlap = max((len(value) for value in EXTERNAL_CANARIES), default=1) - 1
        for member in archive:
            if not member.isfile():
                continue
            stream = archive.extractfile(member)
            require(stream is not None, 'readable archive member')
            tail = b''
            while chunk := stream.read(1024 * 1024):
                data = tail + chunk
                no_leak(data, external_only=True)
                tail = data[-overlap:] if overlap else b''


def exercise_pre47_admin():
    """Prove pre-4.7 runtime matching and the separate opt-in ltree gate."""
    global PHASE
    from netbox_ops import upgrade_ltree as admin
    from netbox_ops.backups import BackupManager
    from netbox_ops.config import migration_configuration_identity
    from netbox_ops.i18n import Translator
    from netbox_ops.migration_environment import resolve_migration_environment
    from netbox_ops.plugin_inventory import inventory_plugins
    from netbox_ops.services import LOG_PATH
    from netbox_ops.upgrade_discovery import inspect_git_installation
    from netbox_ops.upgrade_execution import UpgradeExecutionError
    from netbox_ops.upgrade_runtime import MigrationExecutionContext, validate_upgrade_runtime
    from netbox_ops.upgrade_stage import resolve_base_python

    PHASE = 'pre-4.7 fixture configuration'
    cfg, values, original = configure('hybrid', pre47=True)
    PHASE = 'pre-4.7 fixture health'
    wait_health('4.4.10')
    PHASE = 'pre-4.7 fixture timestamps'
    initial = timestamps()
    original_config = CONFIG.read_bytes()
    sys.addaudithook(audit_subprocess)
    PHASE = 'pre-4.7 fixture service runtime'
    runtimes = service_runtimes(cfg, values)
    PHASE = 'pre-4.7 fixture sentinels'
    django_sentinel(runtimes[0], create=True)
    media_path = create_media_sentinel(cfg, runtimes[0])
    caller = secrets.token_hex(24)
    wrong = {**values, 'NETBOX_DB_PASSWORD': secrets.token_hex(24)}
    CANARIES.update((caller.encode(), wrong['NETBOX_DB_PASSWORD'].encode()))
    EXTERNAL_CANARIES.update((caller.encode(), wrong['NETBOX_DB_PASSWORD'].encode()))
    CALLER_CANARIES.add(caller.encode())

    def sql(statement, database='netbox'):
        return run('/usr/sbin/runuser', '-u', 'postgres', '--', '/usr/bin/psql',
                   '-XAtw', '-v', 'ON_ERROR_STOP=1', '-h', '/var/run/postgresql',
                   '-d', database, '-c', statement).strip()

    def extension_count():
        return sql("SELECT count(*) FROM pg_extension WHERE extname='ltree'")

    def denied(review, fingerprint):
        try:
            admin.apply_ltree_review(cfg, review, fingerprint)
        except UpgradeExecutionError as exc:
            no_leak(str(exc).encode())
            return str(exc)
        raise FixtureFailure('unexpected administrative acceptance')

    PHASE = 'pre-4.7 runtime without ltree'
    require(extension_count() == b'0', 'pre-4.7 has no ltree')
    with patch.dict(os.environ, {'NETBOX_DB_PASSWORD': caller, 'NETBOX_SECRET_KEY': caller}):
        live = inspect_git_installation(isolated=True)
        enabled = inventory_plugins(live).enabled
        require(enabled is not None and live.version == '4.4.10', 'pre-4.7 real inventory')
        base = resolve_base_python(live, isolated=True)
        snapshot = resolve_migration_environment(cfg.migration_environment)
        require(snapshot is not None, 'pre-4.7 source snapshot')
        identity = validate_upgrade_runtime(cfg, live, base, enabled, snapshot=snapshot)
        binding = snapshot.approval_binding(migration_configuration_identity(cfg), identity, base)
        context = MigrationExecutionContext(cfg, live, base, enabled, binding)
        context.revalidate()
        require(extension_count() == b'0' and timestamps() == initial,
                'pre-4.7 runtime needs no extension or downtime')
        MILESTONES.append('real pre-4.7 opt-in runtime verified without ltree')

        PHASE = 'disposable denied extension role'
        # Same restricted role fixture as the existing cross-minor case,
        # only in this separately guarded disposable overlay.
        sql('ALTER DATABASE netbox OWNER TO postgres', database='postgres')
        sql('REVOKE CREATE ON DATABASE netbox FROM netbox; '
            'REVOKE CREATE ON SCHEMA public FROM PUBLIC, netbox; '
            'GRANT USAGE ON SCHEMA public TO netbox')
        privileges = (
            "SELECT pg_get_userbyid(datdba),datacl::text FROM pg_database WHERE datname='netbox'",
            "SELECT nspacl::text FROM pg_namespace WHERE nspname='public'",
        )
        before = tuple(sql(statement) for statement in privileges)
        require(admin._MIGRATION_LTREE_ADMIN_ENABLED, 'shipped administrative gate enabled')
        with patch.object(admin, '_MIGRATION_LTREE_ADMIN_ENABLED', False):
            dormant = admin.build_ltree_review(cfg)
            require(dormant.evidence.status == 'permission' and dormant.fingerprint is None
                    and dormant.migration_environment_binding is None, 'disabled admin review')
            require('Migration environment execution is not yet enabled' in denied(dormant, 'disabled'),
                    'independent admin refusal')
        PHASE = 'real opt-in administrative review'
        review = admin.build_ltree_review(cfg)
        require(review.evidence.status == 'permission' and review.fingerprint
                and review.evidence.admin_port and review.migration_environment_binding is not None,
                'exact local administrative eligibility')
        for language in ('en', 'pt'):
            no_leak(('\n'.join(admin.ltree_review_lines(
                review, Translator(language), localized=True)) + repr(review)).encode())
        require('Root and exact ltree installation approval' in denied(review, 'incorrect'),
                'wrong administrative fingerprint refused')
        private_write(MIGRATION_SOURCE, source_bytes(wrong))
        try:
            require('PostgreSQL ltree target changed after approval' in denied(review, review.fingerprint),
                    'rotated administrative approval refused')
        finally:
            private_write(MIGRATION_SOURCE, original)
        require(extension_count() == b'0' and not list(cfg.backup_directory.iterdir())
                and timestamps() == initial, 'no DDL or backup before approval')
        require(admin.build_ltree_review(cfg) == review, 'restored administrative approval stable')
        PHASE = 'real opt-in administrative installation'
        backup = admin.apply_ltree_review(cfg, review, review.fingerprint)
        require(backup.parent == cfg.backup_directory and backup.is_file(), 'actual DB backup')
        for path in (backup, Path(str(backup) + '.json')):
            info = path.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_uid == info.st_gid == 0
                    and stat.S_IMODE(info.st_mode) == 0o600, 'private administrative backup')
        metadata = BackupManager(cfg).verify('db', backup, isolated=True)
        require(metadata['kind'] == 'db' and metadata['database'] == cfg.database
                and metadata['netbox_version'] == live.version, 'verified administrative backup')
        no_leak(Path(str(backup) + '.json').read_bytes())
        observed = admin.build_ltree_review(cfg)
        require(observed.evidence.status == 'installed' and observed.fingerprint is None
                and observed.evidence.identity == identity and extension_count() == b'1',
                'real ltree installed on approved database')
        require('PostgreSQL ltree target changed after approval' in denied(review, review.fingerprint),
                'stale completed administrative approval refused')
        require(tuple(sql(statement) for statement in privileges) == before,
                'no additional privilege or ownership changes')
        require(admin._MIGRATION_LTREE_ADMIN_ENABLED, 'administrative default restored')
        require(not PENDING.exists() and timestamps() == initial and all(active(unit) for unit in UNITS),
                'administrative path did not interrupt writers')
        require(SERVICE_SOURCE.read_bytes() == original and MIGRATION_SOURCE.read_bytes() == original
                and CONFIG.read_bytes() == original_config, 'credential sources and configuration unchanged')
        require(inspect_git_installation(isolated=True) == live, 'source checkout unchanged')
        django_sentinel(runtimes[0])
        verify_media_sentinel(media_path, runtimes[0])
        wait_health('4.4.10')
        require(not COMMAND_VIOLATIONS and all(COMMAND_COUNTS.values()), 'subprocess isolation observed')
        if LOG_PATH.exists():
            no_leak(LOG_PATH.read_bytes())
        no_leak(run('/usr/bin/journalctl', '--no-pager', '-n', '5000', '-u', UNITS[0], '-u', UNITS[1]))
    MILESTONES.append('backup, installation, stale approval and preservation passed with shipped admin default')


def exercise(mode, *, rocky=False):
    global PHASE
    sys.path.insert(0, '/opt/netbox-ops')
    if mode == 'pre47-admin':
        exercise_pre47_admin()
        return
    from netbox_ops import upgrade_orchestration as executor, upgrade_preflight as planner
    from netbox_ops.services import LOG_PATH

    PHASE = 'fixture configuration'
    cfg, values, original = configure(mode)
    service_source = original
    if rocky:
        unselected = secrets.token_hex(24)
        CANARIES.add(unselected.encode())
        EXTERNAL_CANARIES.add(unselected.encode())
        CALLER_CANARIES.add(unselected.encode())
        original = source_bytes({**values, 'NETBOX_REDIS_PASSWORD': unselected})
        private_write(MIGRATION_SOURCE, original)
    before = wait_health()
    require(OLD in dict(before.plugins).values(), 'old loaded plugin')
    sys.addaudithook(audit_subprocess)
    PHASE = 'data and media sentinels'
    runtimes = service_runtimes(cfg, values)
    if mode == 'external' and not rocky:
        from netbox_ops.migration_environment import ServiceCredentials
        from netbox_ops.upgrade_discovery import inspect_git_installation
        from netbox_ops.upgrade_runtime import probe_ltree, verify_service_credentials

        PHASE = 'automatic service credentials'
        automatic = replace(cfg, migration_environment=None)
        services = ServiceCredentials()
        observed = probe_ltree(automatic, inspect_git_installation(isolated=True), services=services)
        require(observed.status == 'installed' and services.selected() == values,
                'live service credentials verify migration ltree without a separate source')
        verify_service_credentials(automatic, services)
        no_leak(repr((services, observed)).encode())
        MILESTONES.append('automatic service credentials matched running units and EnvironmentFile')
        PHASE = 'data and media sentinels'
    django_sentinel(runtimes[0], create=True)
    media_path = create_media_sentinel(cfg, runtimes[0])
    verify_media_sentinel(media_path, runtimes[0])
    initial = timestamps()
    if rocky:
        from netbox_ops import upgrade_ltree
        from netbox_ops.migration_environment import BINDING_KEY_PATH

        require(upgrade_ltree._MIGRATION_LTREE_ADMIN_ENABLED, 'shipped administrative gate enabled')
        require(all(runtime.username == 'netbox' for runtime in runtimes), 'discovered netbox service role')
        key = BINDING_KEY_PATH.read_bytes()
        EXTERNAL_CANARIES.update((key, key.hex().encode()))
    commit = run('/usr/bin/git', '-C', str(ROOT), 'rev-parse', 'HEAD')
    requirements = ROOT / 'local_requirements.txt'
    old_requirements = requirements.read_bytes()
    original_config = CONFIG.read_bytes()
    require(not list(cfg.backup_directory.iterdir()), 'empty recovery inventory')
    require(planner._MIGRATION_PLAN_EXECUTION_ENABLED and executor._MIGRATION_EXECUTION_ENABLED,
            'shipped plan and executor gates enabled')
    caller_canary = secrets.token_hex(24)
    if values:
        CANARIES.add(caller_canary.encode())
        EXTERNAL_CANARIES.add(caller_canary.encode())
        CALLER_CANARIES.add(caller_canary.encode())
    wrong = dict(values)
    if values:
        wrong['NETBOX_DB_PASSWORD'] = secrets.token_hex(24)
        CANARIES.add(wrong['NETBOX_DB_PASSWORD'].encode())
        EXTERNAL_CANARIES.add(wrong['NETBOX_DB_PASSWORD'].encode())
    with contextlib.ExitStack() as stack:
        if values:
            stack.enter_context(patch.dict(os.environ, {'NETBOX_DB_PASSWORD': caller_canary,
                                                        'NETBOX_SECRET_KEY': caller_canary}))
            with patch.object(planner, '_MIGRATION_PLAN_EXECUTION_ENABLED', False):
                PHASE = 'disabled plan gate'
                dormant = review(cfg)
                require(not dormant.can_execute and dormant.migration_environment_binding is not None
                        and 'Migration environment execution is not yet enabled' in dormant.blockers,
                        'independent plan refusal')
                if mode == 'external':
                    PHASE = 'disabled dashboard review'
                    render_dashboard(cfg, dormant, executable=False)
        PHASE = 'real approval'
        plan = verified_review(cfg)
        if rocky:
            binding = plan.migration_environment_binding.fingerprint_input().encode()
            EXTERNAL_CANARIES.add(binding)
        if mode in ('internal', 'external', 'hybrid'):
            PHASE = 'approved dashboard review'
            render_dashboard(cfg, plan, executable=True)
            MILESTONES.append('EN/PT compact and wide dashboard and review cancellation passed')
        if values:
            with patch.object(executor, '_MIGRATION_EXECUTION_ENABLED', False):
                require('Migration environment execution is not yet enabled' in expect_rejection(cfg, plan),
                        'independent executor refusal')
            if mode == 'external' or rocky:
                PHASE = 'bad missing and unsafe source'
                for kind in ('wrong', 'missing-variable', 'missing-file', 'unsafe-mode'):
                    try:
                        if kind == 'wrong':
                            private_write(MIGRATION_SOURCE, source_bytes(wrong))
                        elif kind == 'missing-variable':
                            private_write(MIGRATION_SOURCE, source_bytes({
                                key: value for key, value in values.items() if key != 'NETBOX_DB_PASSWORD'}))
                        elif kind == 'missing-file':
                            MIGRATION_SOURCE.unlink()
                        else:
                            MIGRATION_SOURCE.chmod(0o644)
                        rejected = review(cfg)
                        require(not rejected.can_execute, 'invalid source blocks review')
                        reasons = {
                            'wrong': ('database authentication failed',
                                      'Cannot verify migration environment'),
                            'missing-variable': ('required environment variable missing: NETBOX_DB_PASSWORD',),
                            'missing-file': ('migration environment source missing',),
                            'unsafe-mode': ('migration environment source unsafe or unavailable',),
                        }
                        require(any(reason in str(blocker) for blocker in rejected.blockers
                                    for reason in reasons[kind]), 'expected invalid-source diagnostic')
                    finally:
                        private_write(MIGRATION_SOURCE, original)
                    require(timestamps() == initial and not PENDING.exists()
                            and not list(cfg.backup_directory.iterdir()), 'no downtime for invalid source')
                PHASE = 'rotation before downtime'
                private_write(MIGRATION_SOURCE, source_bytes(wrong))
                try:
                    expect_rejection(cfg, plan)
                finally:
                    private_write(MIGRATION_SOURCE, original)
                require(timestamps() == initial and all(active(unit) for unit in UNITS)
                        and not PENDING.exists() and not list(cfg.backup_directory.iterdir()),
                        'stale approval before downtime')
                require(verified_review(cfg).fingerprint == plan.fingerprint, 'restored revision stable')
                MILESTONES.append('invalid sources and stale approval rejected before downtime')
            if rocky:
                require(timestamps() == initial and all(active(unit) for unit in UNITS)
                        and not PENDING.exists() and not list(cfg.backup_directory.iterdir()),
                        'cancelled and rejected reviews precede downtime')
        PHASE = 'real execution'
        captured = []
        if mode in ('rotate-stop', 'rotate-backup'):
            stop = executor.stop_upgrade_writers
            capture = executor._capture_quiesced_recovery

            def rotate_after_stop(*args, **kwargs):
                stop(*args, **kwargs)
                require(not any(active(unit) for unit in UNITS), 'real writers stopped')
                private_write(MIGRATION_SOURCE, source_bytes(wrong))

            def rotate_after_backup(*args, **kwargs):
                recovery = capture(*args, **kwargs)
                captured.append(recovery)
                require(not any(active(unit) for unit in UNITS), 'real writers quiesced at backup')
                private_write(MIGRATION_SOURCE, source_bytes(wrong))
                return recovery

            if mode == 'rotate-stop':
                stack.enter_context(patch.object(executor, 'stop_upgrade_writers', rotate_after_stop))
            else:
                stack.enter_context(patch.object(executor, '_capture_quiesced_recovery', rotate_after_backup))
            message = expect_rejection(cfg, plan)
            require('Migration environment changed after approval' in message
                    and 'no automatic rollback' in message and 'completed stages: 0/1' in message,
                    'explicit rotation failure')
            require(PENDING.is_file() and stat.S_IMODE(PENDING.stat().st_mode) == 0o600
                    and not any(active(unit) for unit in UNITS), 'maintenance retained with writers stopped')
            require(requirements.read_bytes() == old_requirements, 'no plugin mutation on rotation')
            if mode == 'rotate-stop':
                require(not list(cfg.backup_directory.iterdir()) and 'recovery: not verified' in message,
                        'rotation before recovery capture')
            else:
                require(len(captured) == 1 and captured[0].directory.name in message,
                        'verified recovery retained')
                verify_recovery(cfg, plan, captured[0], original_config)
            MILESTONES.append('real rotation stopped execution; maintenance evidence preserved')
        else:
            with contextlib.ExitStack() as observations:
                if rocky:
                    from netbox_ops.services import ExclusiveLock, ServiceError

                    capture = executor._capture_quiesced_recovery
                    preflight = executor.preflight_plugin_upgrade

                    def observe_plugin_wheel(*args, **kwargs):
                        prepared = preflight(*args, **kwargs)
                        wheel = prepared.wheelhouse / 'netbox_inventory-2.7.1-py3-none-any.whl'
                        with wheel.open('rb') as stream:
                            require(hashlib.file_digest(stream, 'sha256').hexdigest()
                                    == '7bc88a3b84aa77557a237039c6a5e75f58edb0b854bf782d98955695e921f717',
                                    'verified wheel used by actual plugin upgrade')
                        return prepared

                    def observe_capture(*args, **kwargs):
                        require(not any(active(unit) for unit in UNITS), 'real writers quiesced at backup')
                        try:
                            with ExclusiveLock():
                                pass
                        except ServiceError as exc:
                            require(str(exc) == 'Another netbox-ops operation is running',
                                    'operation lock held at backup')
                        else:
                            raise FixtureFailure('operation lock absent at backup')
                        point = capture(*args, **kwargs)
                        captured.append(point)
                        return point

                    observations.enter_context(patch.object(executor, '_capture_quiesced_recovery',
                                                            observe_capture))
                    observations.enter_context(patch.object(executor, 'preflight_plugin_upgrade',
                                                            observe_plugin_wheel))
                    ROCKY_APPROVED.update(values)
                try:
                    recovery = execute(cfg, plan)
                finally:
                    ROCKY_APPROVED.clear()
            if rocky:
                require(captured == [recovery], 'observed protected backup with writers stopped')
                require(ROCKY_WRITES == ['check', 'migrate', 'collectstatic', 'migrate'],
                        'observed approved-only application commands')
                MILESTONES.append('actual writers stopped under lock; approved-only application credential names')
            PHASE = 'real recovery verification'
            verify_recovery(cfg, plan, recovery, original_config, rocky=rocky)
            require(not PENDING.exists() and all(active(unit) for unit in UNITS), 'successful restart')
            after = wait_health()
            require(NEW in dict(after.plugins).values() and OLD not in dict(after.plugins).values(),
                    'new loaded plugin and RQ worker')
            require(run(str(ROOT / 'venv/bin/python'), '-I', '-c',
                        'import importlib.metadata as m; print(m.version("netbox-inventory"))').strip()
                    == NEW.encode(), 'new installed plugin')
            require(f'{PLUGIN}=={NEW}'.encode() in requirements.read_bytes(), 'exact pin updated')
            MILESTONES.append('real upgrade, backup verification and restart passed')
    PHASE = 'invariants and credential redaction'
    require(planner._MIGRATION_PLAN_EXECUTION_ENABLED and executor._MIGRATION_EXECUTION_ENABLED,
            'shipped plan and executor defaults restored')
    if values:
        MILESTONES.append('shipped plan and executor defaults exercised, disabled gates refused')
    if rocky:
        require(upgrade_ltree._MIGRATION_LTREE_ADMIN_ENABLED, 'administrative gate remains enabled')
        MILESTONES.append('service and migration database identity verified with all three gates enabled')
    require(run('/usr/bin/git', '-C', str(ROOT), 'rev-parse', 'HEAD') == commit
            and CONFIG.read_bytes() == original_config, 'core and configuration unchanged')
    PHASE = 'data and media preservation'
    django_sentinel(runtimes[0])
    verify_media_sentinel(media_path, runtimes[0])
    MILESTONES.append('real database row and media sentinel preserved')
    if values:
        require(SERVICE_SOURCE.read_bytes() == service_source, 'service source unchanged')
        require(not COMMAND_VIOLATIONS and all(COMMAND_COUNTS.values()),
                'observed application and auxiliary subprocess boundaries')
        MILESTONES.append('observed subprocess arguments and environment isolation passed')
    if LOG_PATH.exists():
        no_leak(LOG_PATH.read_bytes())
        if rocky:
            no_leak(LOG_PATH.read_bytes(), external_only=True)
    journal = run('/usr/bin/journalctl', '--no-pager', '-n', '5000', '-u', UNITS[0], '-u', UNITS[1])
    no_leak(journal)
    if rocky:
        no_leak(journal, external_only=True)
    for path in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            no_leak(path.read_bytes())
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    MILESTONES.append('core/configuration unchanged; credential redaction checks passed')


def pre47_setup_outcome(error):
    if isinstance(error, subprocess.TimeoutExpired):
        return ' outcome=timeout'
    if isinstance(error, subprocess.CalledProcessError) and type(error.returncode) is int:
        if -255 <= error.returncode <= 255:
            return f' status={error.returncode}'
    return ''


def main():
    rocky = len(sys.argv) == 3 and sys.argv[2] == '--rocky'
    mode = sys.argv[1] if len(sys.argv) == 2 or rocky else ''
    try:
        guard(mode, rocky=rocky)
    except Exception:
        print('FAIL: migration environment disposable guard', file=sys.stderr)
        return 1
    # Capture even direct subprocess output on protected descriptors. Never
    # send unreviewed output or exception text to CI logs/artifacts.
    with tempfile.TemporaryFile(mode='w+b', dir=STATE) as captured:
        saved = (os.dup(1), os.dup(2))
        failure = False
        outcome = ''
        try:
            sys.stdout.flush()
            sys.stderr.flush()
            os.dup2(captured.fileno(), 1)
            os.dup2(captured.fileno(), 2)
            try:
                exercise(mode, rocky=rocky)
            except Exception as error:
                failure = True
                if mode == 'pre47-admin' and PHASE.startswith('pre-4.7 fixture '):
                    outcome = pre47_setup_outcome(error)
            finally:
                sys.stdout.flush()
                sys.stderr.flush()
                captured.seek(0)
                try:
                    output = captured.read(16 * 1024 * 1024 + 1)
                    require(len(output) <= 16 * 1024 * 1024, 'bounded fixture output')
                    no_leak(output)
                    if rocky:
                        no_leak(output, external_only=True)
                except FixtureFailure:
                    failure = True
        finally:
            os.dup2(saved[0], 1)
            os.dup2(saved[1], 2)
            for fd in saved:
                os.close(fd)
    if COMMAND_VIOLATIONS:
        failure = True
        print('FAIL: migration environment subprocess boundary', file=sys.stderr)
    if failure:
        print(f'::error::Migration environment {mode} failed at {PHASE}{outcome}')
        return 1
    for milestone in MILESTONES:
        print(f'PASS: {mode}: {milestone}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
