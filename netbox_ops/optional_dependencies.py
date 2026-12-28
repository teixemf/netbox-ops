"""Reviewed management of the Git Data Source dependency in NetBox's own venv."""
from __future__ import annotations

import hashlib
import json
import os
import pwd
import re
import stat
import subprocess
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from functools import partial
from urllib.parse import urlsplit

from .config import Configuration
from .migration_environment import isolated_dependency_environment, run_isolated_discovery
from .plugin_inventory import normalize_name, _read_regular, _installed_packages
from .plugin_upgrade import _parse
from .restore_environment import netbox_runtime
from .services import ExclusiveLock, SystemdServices, order_services, upgrade_recovery_pending, write_audit
from .upgrade_discovery import GitNetBoxInstallation, inspect_git_installation
from .upgrade_maintenance import begin_maintenance, finish_maintenance
from .upgrade_process import check_cancelled, run_managed, upgrade_signals
from .upgrade_services import require_quiesced_writers

PACKAGE = 'dulwich'
_INDEX = 'https://pypi.org/simple'
_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*')
_VERSION = re.compile(r'[0-9][A-Za-z0-9.!+_-]*')
_LIMIT = 1024 * 1024


class OptionalDependencyError(Exception):
    """Fixed diagnostic key, never raw pip output or service credentials."""


@dataclass(frozen=True)
class Snapshot:
    installation: GitNetBoxInstallation
    core: bytes
    local: bytes | None
    packages: tuple[tuple[str, str], ...]
    consumers: tuple[str, ...]
    importable: bool

    @property
    def version(self):
        return dict(self.packages).get(PACKAGE)

    @property
    def declaration(self):
        _, records = _parse(self.local or b'')
        record = records.get(PACKAGE)
        if record is None:
            return None
        match = record[1]
        return PACKAGE + (f'=={match[4]}' if match[4] else '')


@dataclass(frozen=True)
class Plan:
    action: str
    snapshot: Snapshot
    requirements: bytes | None
    wheels: tuple[tuple[str, str, str], ...] = ()
    rollback_wheels: tuple[tuple[str, str, str], ...] = ()

    @property
    def changed(self):
        return self.requirements != self.snapshot.local or bool(self.wheels) or (
            self.action == 'remove' and self.snapshot.version is not None)

    @property
    def fingerprint(self):
        source = self.snapshot
        data = (self.action, str(source.installation.root), source.installation.commit,
                source.installation.version, source.installation.python_version,
                hashlib.sha256(source.core).hexdigest(),
                None if source.local is None else hashlib.sha256(source.local).hexdigest(),
                source.packages, source.consumers, source.importable,
                None if self.requirements is None else hashlib.sha256(self.requirements).hexdigest(),
                self.wheels, self.rollback_wheels)
        return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def _pip(installation, *args, timeout=120):
    result = run_managed(
        [str(installation.python), '-I', '-m', 'pip', '--isolated',
         '--disable-pip-version-check', *args], cwd=installation.root,
        env=isolated_dependency_environment(), stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=timeout)
    if result.returncode:
        raise OptionalDependencyError('optional_pip_failed')
    return result.stdout


def _metadata(installation):
    """Read pip's installed metadata; count even conditional reverse dependencies."""
    try:
        report = json.loads(_pip(installation, 'inspect', '--local'))
        if report['version'] != '1':
            raise ValueError
        packages, consumers = {}, []
        for entry in report['installed']:
            meta = entry['metadata']
            name, version = meta['name'], meta['version']
            if not _NAME.fullmatch(name) or not _VERSION.fullmatch(version):
                raise ValueError
            name = normalize_name(name)
            if name in packages:
                raise ValueError
            packages[name] = version
            for requirement in meta.get('requires_dist', []):
                match = _NAME.match(requirement.strip())
                if match is None:
                    raise ValueError
                if normalize_name(match[0]) == PACKAGE and name != PACKAGE:
                    consumers.append(name)
        return tuple(sorted(packages.items())), tuple(sorted(set(consumers)))
    except (KeyError, TypeError, ValueError):
        raise OptionalDependencyError('optional_metadata_unknown') from None


def _can_import(installation):
    result = run_managed(
        [str(installation.python), '-I', '-c', 'from dulwich import porcelain; from dulwich.config import ConfigDict'],
        cwd=installation.root, env=isolated_dependency_environment(),
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    return result.returncode == 0


def _read_requirements(root, name):
    path = root / name
    raw = _read_regular(path, _LIMIT, root_controlled=True)
    if raw is not None and path.lstat().st_nlink != 1:
        raise OptionalDependencyError('optional_unsafe_requirements')
    return raw


def _parse_files(core, local):
    """Reuse the upgrade parser: no includes, URLs, duplicate or ambiguous pins."""
    try:
        _, core_entries = _parse(core)
        lines, entries = _parse(local or b'')
    except Exception:
        raise OptionalDependencyError('optional_complex_requirements') from None
    if not core_entries or PACKAGE in core_entries:
        raise OptionalDependencyError('optional_core_requirement')
    if PACKAGE in entries and entries[PACKAGE][1][3]:
        raise OptionalDependencyError('optional_complex_requirements')
    return lines, entries, core_entries


def inspect() -> Snapshot:
    try:
        installation = inspect_git_installation(isolated=True)
        if not re.fullmatch(r'4\.[0-7]\.\d+', installation.version):
            raise OptionalDependencyError('optional_unsupported_version')
        core = _read_requirements(installation.root, 'requirements.txt')
        local = _read_requirements(installation.root, 'local_requirements.txt')
        if core is None:
            raise OptionalDependencyError('optional_unsafe_requirements')
        _parse_files(core, local)
        # Reject a system-site-enabled venv and reuse the root-controlled
        # site-packages/distribution checks used by plugin inventory.
        config = _read_regular(installation.root / 'venv/pyvenv.cfg', _LIMIT, root_controlled=True)
        if config is None or not re.search(
                rb'^include-system-site-packages[ \t]*=[ \t]*false[ \t]*\r?$', config,
                re.MULTILINE | re.IGNORECASE):
            raise OptionalDependencyError('optional_inspection_failed')
        _installed_packages(installation.root, installation.python_version)
        packages, consumers = _metadata(installation)
        importable = _can_import(installation) if PACKAGE in dict(packages) else False
        return Snapshot(installation, core, local, packages, consumers, importable)
    except OptionalDependencyError:
        raise
    except Exception:
        raise OptionalDependencyError('optional_inspection_failed') from None


# Probe through the configured service user/environment, never run Django as root.
# Query all rows, including disabled sources. Do not output source URLs or credentials.
_SOURCE_PROBE = """
import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'netbox.settings'
import django
from django.conf import settings
if set(settings.DATABASES) != {'default'}:
    raise SystemExit(1)
django.setup()
from django.db import connection, transaction
from core.models import DataSource
with transaction.atomic():
    with connection.cursor() as cursor:
        cursor.execute('SET TRANSACTION READ ONLY')
        cursor.execute('SELECT current_database()')
        if cursor.fetchone()[0] != os.environ['NBO_OPTIONAL_DB']:
            raise SystemExit(1)
    print('git-present' if DataSource.objects.filter(type='git').exists() else 'git-absent')
"""


def _runtimes(cfg: Configuration, installation):
    for unit in ('netbox', 'netbox-rq'):
        runtime = netbox_runtime(replace(cfg, units={**cfg.units, 'netbox': cfg.units[unit]}),
                                 runner=partial(run_isolated_discovery, runner=subprocess.run))
        if runtime.python != installation.python or runtime.working_directory != installation.root / 'netbox':
            raise OptionalDependencyError('optional_inspection_failed')
        yield runtime


def _verify_no_sources(cfg: Configuration, installation):
    try:
        for runtime in _runtimes(cfg, installation):
            account = (pwd.getpwuid(int(runtime.username)) if runtime.username.isdigit()
                       else pwd.getpwnam(runtime.username))
            if account.pw_uid == 0:
                raise ValueError
            result = run_managed(
                [str(runtime.python), '-c', _SOURCE_PROBE], cwd=runtime.working_directory,
                env={**runtime.environment, 'NBO_OPTIONAL_DB': cfg.database},
                user=account.pw_uid, group=account.pw_gid,
                extra_groups=os.getgrouplist(account.pw_name, account.pw_gid),
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
            if result.returncode or result.stdout.strip() not in ('git-present', 'git-absent'):
                raise ValueError
            if result.stdout.strip() == 'git-present':
                raise OptionalDependencyError('optional_sources_present')
    except OptionalDependencyError:
        raise
    except Exception:
        raise OptionalDependencyError('optional_sources_unknown') from None


def _resolve(snapshot, requirement, *, rollback=False):
    """Resolve wheels with every already-installed distribution constrained.

    No upgrades, downgrades, source builds or unreviewed download locations.
    """
    with tempfile.TemporaryDirectory(prefix='netbox-ops-optional-') as folder:
        folder = Path(folder)
        constraints = folder / 'constraints.txt'
        constraints.write_text(''.join(f'{name}=={version}\n' for name, version in snapshot.packages))
        report = folder / 'report.json'
        _pip(snapshot.installation, 'install', '--dry-run', '--report', str(report),
             '--only-binary=:all:', '--index-url', _INDEX, '-c', str(constraints),
             *(['--ignore-installed', '--no-deps'] if rollback else []), requirement)
        try:
            if report.stat().st_size > _LIMIT:
                raise ValueError
            data = json.loads(report.read_text())
            if data['version'] != '1':
                raise ValueError
            wheels = {}
            for entry in data['install']:
                name = normalize_name(entry['metadata']['name'])
                version = entry['metadata']['version']
                url = urlsplit(entry['download_info']['url'])
                digest = entry['download_info']['archive_info']['hashes']['sha256']
                if (not _NAME.fullmatch(name) or not _VERSION.fullmatch(version)
                        or (name in dict(snapshot.packages) and not rollback) or name in wheels
                        or url.scheme != 'https' or url.netloc != 'files.pythonhosted.org'
                        or not url.path.endswith('.whl') or not re.fullmatch(r'[0-9a-f]{64}', digest)):
                    raise ValueError
                wheels[name] = (name, version, digest)
            if PACKAGE not in wheels or (rollback and (set(wheels) != {PACKAGE}
                    or wheels[PACKAGE][1] != snapshot.version)):
                raise ValueError
            return tuple(sorted(wheels.values()))
        except (OSError, KeyError, TypeError, ValueError):
            raise OptionalDependencyError('optional_resolution_failed') from None


def plan(action: str, cfg: Configuration) -> Plan:
    snapshot = inspect()
    lines, entries, core = _parse_files(snapshot.core, snapshot.local)
    installed = dict(snapshot.packages)
    # Check release pins and local exact pins rather than upgrading other packages.
    for name, (_, match) in (*core.items(), *entries.items()):
        if name != PACKAGE and (name not in installed or match[4] and installed[name] != match[4]):
            raise OptionalDependencyError('optional_existing_conflict')
    if action == 'install':
        tuple(_runtimes(cfg, snapshot.installation))
        requirement = snapshot.declaration or PACKAGE
        if snapshot.version and (not snapshot.importable or
                requirement != PACKAGE and requirement != f'{PACKAGE}=={snapshot.version}'):
            raise OptionalDependencyError('optional_existing_conflict')
        wheels = () if snapshot.version else _resolve(snapshot, requirement)
        version = snapshot.version or next(v for n, v, _ in wheels if n == PACKAGE)
        if requirement not in (PACKAGE, f'{PACKAGE}=={version}'):
            raise OptionalDependencyError('optional_existing_conflict')
        if PACKAGE in entries:
            requirements = snapshot.local  # Never rewrite the operator's existing pin or comment.
        else:
            local = snapshot.local or b''
            newline = b'\r\n' if b'\r\n' in local else b'\n'
            requirements = local + (newline if local and not local.endswith(b'\n') else b'')
            requirements += f'{PACKAGE}=={version}'.encode() + newline
        return Plan(action, snapshot, requirements, wheels)
    if action != 'remove':
        raise ValueError('unsupported optional dependency action')
    if snapshot.version is None and PACKAGE not in entries:
        return Plan(action, snapshot, snapshot.local)
    if snapshot.consumers:
        raise OptionalDependencyError('optional_shared_dependency')
    _verify_no_sources(cfg, snapshot.installation)
    if PACKAGE in entries:
        del lines[entries[PACKAGE][0]]
    if snapshot.version and not snapshot.importable:
        raise OptionalDependencyError('optional_existing_conflict')
    rollback = _resolve(snapshot, f'{PACKAGE}=={snapshot.version}', rollback=True) if snapshot.version else ()
    return Plan(action, snapshot, ''.join(lines).encode() if snapshot.local is not None else None,
                rollback_wheels=rollback)


def _publish(plan):
    root = plan.snapshot.installation.root
    path = root / 'local_requirements.txt'
    if _read_requirements(root, path.name) != plan.snapshot.local:
        raise OptionalDependencyError('optional_stale')
    if plan.requirements == plan.snapshot.local:
        return
    if plan.requirements is None:
        path.unlink()
        _sync_directory(root)
        return
    info = path.stat() if plan.snapshot.local is not None else None
    fd, temporary = tempfile.mkstemp(prefix='.netbox-ops-optional-', dir=root)
    try:
        with os.fdopen(fd, 'wb') as stream:
            if info is not None:
                os.fchown(stream.fileno(), info.st_uid, info.st_gid)
                os.fchmod(stream.fileno(), stat.S_IMODE(info.st_mode))
            stream.write(plan.requirements)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _sync_directory(root)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _sync_directory(root):
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


_WRITERS = ('netbox', 'netbox-rq')


def _active_writers(systemd):
    states = systemd.status(_WRITERS)
    if (len(states) != len(_WRITERS) or {s.name for s in states} != set(_WRITERS)
            or any(s.loaded != 'loaded' or s.active not in ('active', 'inactive') for s in states)):
        raise OptionalDependencyError('optional_service_state')
    return {s.name for s in states if s.active == 'active'}


def _stop_writers(systemd, *, recovery=False):
    # A failed start may leave a unit in the failed state. Explicitly stop
    # both units in recovery before touching the venv again.
    active = set(_WRITERS) if recovery else _active_writers(systemd)
    if active:
        systemd.stop(order_services('stop', active))
    require_quiesced_writers(systemd)


def _restore_writers(systemd, original):
    active = _active_writers(systemd)
    if active - original:
        systemd.stop(order_services('stop', active - original))
    if original - active:
        systemd.start(order_services('start', original - active))
    if _active_writers(systemd) != original:
        raise OptionalDependencyError('optional_service_state')


def _stage_wheels(installation, folder, wheels):
    if not wheels:
        return None
    pins = folder / 'wheels.txt'
    pins.write_text(''.join(f'{n}=={v} --hash=sha256:{h}\n' for n, v, h in wheels))
    _pip(installation, 'download', '--only-binary=:all:', '--no-deps',
         '--require-hashes', '--index-url', _INDEX, '--dest', str(folder),
         '-r', str(pins), timeout=600)
    return pins


def _install_wheels(installation, pins, *, rollback=False):
    _pip(installation, 'install', '--only-binary=:all:', '--no-deps',
         '--require-hashes', '--no-index', '--find-links', str(pins.parent),
         *(['--force-reinstall'] if rollback else []), '-r', str(pins), timeout=600)


def _verify(installation, packages, importable):
    _pip(installation, 'check')
    actual, _ = _metadata(installation)
    if dict(actual) != dict(packages) or _can_import(installation) != importable:
        raise OptionalDependencyError('optional_verification_failed')


def _rollback(review, pins):
    snapshot = review.snapshot
    installation = snapshot.installation
    if review.wheels:
        # Only distributions absent in the original reviewed environment.
        _pip(installation, 'uninstall', '--yes', *(n for n, _, _ in review.wheels))
    elif review.action == 'remove' and snapshot.version:
        _install_wheels(installation, pins, rollback=True)
    _verify(installation, snapshot.packages, snapshot.importable)
    current = _read_requirements(installation.root, 'local_requirements.txt')
    if current != snapshot.local:
        if current != review.requirements:
            raise OptionalDependencyError('optional_stale')
        _publish(replace(review, snapshot=replace(snapshot, local=current), requirements=snapshot.local))
    if _read_requirements(installation.root, 'local_requirements.txt') != snapshot.local:
        raise OptionalDependencyError('optional_verification_failed')


def _finish_verified_maintenance():
    try:
        finish_maintenance()
    except Exception:
        raise OptionalDependencyError('optional_marker_cleanup_failed') from None


def execute(review: Plan, cfg: Configuration, approval: str, *, progress=lambda stage: None) -> bool:
    """Apply the exact reviewed plan, restoring the original writers on success or verified rollback."""
    def report(stage):
        # A terminal resize or closed output pipe must not interrupt recovery.
        try:
            progress(stage)
        except Exception:
            pass

    if os.geteuid() != 0:
        raise OptionalDependencyError('root_required_actions')
    if approval != review.fingerprint:
        raise OptionalDependencyError('optional_stale')
    with ExclusiveLock(), upgrade_signals() as cancellation:
        if upgrade_recovery_pending():
            raise OptionalDependencyError('optional_recovery_pending')
        report('optional_progress_prepare')
        fresh = plan(review.action, cfg)
        if fresh.fingerprint != approval:
            raise OptionalDependencyError('optional_stale')
        if not fresh.changed:
            return False
        installation = fresh.snapshot.installation
        systemd = SystemdServices(cfg, isolated=True)
        _pip(installation, 'check')
        with tempfile.TemporaryDirectory(prefix='netbox-ops-optional-') as folder:
            pins = _stage_wheels(installation, Path(folder), fresh.wheels or fresh.rollback_wheels)
            original = _active_writers(systemd)
            check_cancelled()
            write_audit(f'optional git {fresh.action} begin {approval}; active writers: {sorted(original)}')
            begin_maintenance()
            mutating = False
            try:
                report('optional_progress_stop')
                _stop_writers(systemd)
                if fresh.action == 'remove':
                    _verify_no_sources(cfg, installation)
                check_cancelled()
                require_quiesced_writers(systemd)
                report('optional_progress_apply')
                mutating = True
                if fresh.wheels:
                    _install_wheels(installation, pins)
                elif fresh.action == 'remove' and fresh.snapshot.version:
                    _pip(installation, 'uninstall', '--yes', PACKAGE)
                expected = dict(fresh.snapshot.packages)
                expected.update((n, v) for n, v, _ in fresh.wheels)
                if fresh.action == 'remove':
                    expected.pop(PACKAGE, None)
                report('optional_progress_verify')
                _verify(installation, expected, fresh.action == 'install')
                require_quiesced_writers(systemd)
                _publish(fresh)
                if _read_requirements(installation.root, 'local_requirements.txt') != fresh.requirements:
                    raise OptionalDependencyError('optional_verification_failed')
                check_cancelled()
                report('optional_progress_restore')
                _restore_writers(systemd, original)
                write_audit(f'optional git {fresh.action} verified {approval}')
            except BaseException as exc:
                # A cancelled mutation still needs recovery; a second signal can
                # interrupt it, in which case the persistent marker is retained.
                cancellation.requested = False
                try:
                    report('optional_progress_rollback')
                    if mutating:
                        _stop_writers(systemd, recovery=True)
                        _rollback(fresh, pins)
                        require_quiesced_writers(systemd)
                    _restore_writers(systemd, original)
                    write_audit(f'optional git {fresh.action} rolled back {approval}')
                except BaseException:
                    try:
                        _stop_writers(systemd, recovery=True)
                    except BaseException:
                        pass
                    try:
                        write_audit(f'optional git {fresh.action} incomplete {approval}')
                    finally:
                        raise OptionalDependencyError('optional_partial_failure') from None
                _finish_verified_maintenance()
                if not mutating and isinstance(exc, OptionalDependencyError):
                    raise exc
                raise OptionalDependencyError('optional_rolled_back') from None
            _finish_verified_maintenance()
        return True
