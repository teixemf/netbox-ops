"""Explicit, fingerprinted installation of ltree on a verified local database."""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .backups import BackupManager, _sql
from .config import Configuration, migration_configuration_identity, reload_migration_configuration
from .migration_environment import (
    MigrationEnvironmentBinding, MigrationEnvironmentError, MigrationEnvironmentReason,
    resolve_migration_environment,
)
from .plugin_inventory import inventory_plugins
from .i18n import Translator
from .services import ExclusiveLock, upgrade_recovery_pending, write_audit
from .upgrade_discovery import GitNetBoxInstallation, UpgradeDiscoveryError, inspect_git_installation
from .upgrade_execution import UpgradeExecutionError
from .upgrade_messages import UpgradeMessage, render_upgrade_message
from .upgrade_recovery import _private_directory, _private_file
from .upgrade_runtime import (
    LtreeEvidence, MigrationExecutionContext, _IDENTITY_SQL, _ltree_admin_sql,
    migration_environment_message, probe_ltree, validate_upgrade_runtime,
)
from .upgrade_stage import resolve_base_python


# Separate from the plugin executor gate. No user-controlled override.
# Keep both review eligibility and apply disabled until the Phase A gates pass.
_MIGRATION_LTREE_ADMIN_ENABLED = False


@dataclass(frozen=True)
class LtreeInstallReview:
    installation: GitNetBoxInstallation
    evidence: LtreeEvidence
    database: str
    backup_directory: Path
    fingerprint: str | None
    migration_environment_binding: MigrationEnvironmentBinding | None = field(default=None, repr=False)


def _review_ltree(cfg: Configuration, live: GitNetBoxInstallation, root: Path,
                  evidence: LtreeEvidence,
                  binding: MigrationEnvironmentBinding | None = None) -> LtreeInstallReview:
    fingerprint = None
    eligible = (cfg.migration_environment is None or
                (_MIGRATION_LTREE_ADMIN_ENABLED and isinstance(binding, MigrationEnvironmentBinding)))
    if (eligible and root == Path('/opt/netbox')
            and evidence.status == 'permission' and evidence.admin_port):
        payload = (str(live.root), live.commit, live.version, str(live.python), live.python_version,
                   cfg.database, cfg.database_owner, str(cfg.backup_directory),
                   str(cfg.pg_bin_directory), cfg.postgres_port, sorted(cfg.units.items()),
                   evidence.status, evidence.details, evidence.identity, evidence.admin_port)
        if binding is not None:
            payload = (*payload, binding.fingerprint_input())
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    return LtreeInstallReview(live, evidence, cfg.database, cfg.backup_directory, fingerprint, binding)


def _migration_runtime(live: GitNetBoxInstallation) -> tuple[Path, tuple[str, ...]]:
    enabled = inventory_plugins(live).enabled
    if enabled is None:
        raise UpgradeExecutionError('Cannot verify configured plugins for ltree review')
    return resolve_base_python(live, isolated=True), enabled


def build_ltree_review(cfg: Configuration, *, root: Path = Path('/opt/netbox')) -> LtreeInstallReview:
    """Read-only review, never infer an administrative target."""
    options = {'isolated': True} if cfg.migration_environment is not None else {}
    live = inspect_git_installation(root, **options)
    if cfg.migration_environment is None or not _MIGRATION_LTREE_ADMIN_ENABLED:
        return _review_ltree(cfg, live, root, probe_ltree(cfg, live))
    try:
        fresh = reload_migration_configuration(cfg)
        snapshot = resolve_migration_environment(fresh.migration_environment)
        if snapshot is None:
            raise MigrationEnvironmentError(MigrationEnvironmentReason.CONFIG_CHANGED)
        base, enabled = _migration_runtime(live)
        identity = validate_upgrade_runtime(fresh, live, base, enabled, snapshot=snapshot)
        binding = snapshot.approval_binding(migration_configuration_identity(fresh), identity, base)
        evidence = probe_ltree(fresh, live, snapshot=snapshot, base_python=base,
                               allow_migration_admin=True)
        if evidence.identity != identity:
            raise UpgradeExecutionError('PostgreSQL ltree database identity changed')
        current = resolve_migration_environment(reload_migration_configuration(fresh).migration_environment)
        if current is None or not snapshot.matches_revision(current.revision):
            raise MigrationEnvironmentError(MigrationEnvironmentReason.CONFIG_CHANGED)
        return _review_ltree(fresh, live, root, evidence, binding)
    except MigrationEnvironmentError as exc:
        evidence = LtreeEvidence('unknown', (migration_environment_message(exc),),
                                 migration_configuration_failed=True)
    except (UpgradeExecutionError, OSError, TypeError, ValueError):
        evidence = LtreeEvidence('unknown', (UpgradeMessage(
            'Cannot verify migration environment', 'migration_review_failed'),),
            migration_configuration_failed=True)
    return _review_ltree(cfg, live, root, evidence)


def ltree_review_lines(review: LtreeInstallReview, t: Translator, *, localized=False) -> list[str]:
    details = review.evidence.details
    if localized:
        details = tuple(render_upgrade_message(line, t) for line in details)
    lines = [t('upgrade_ltree_status', status=t('upgrade_ltree_' + review.evidence.status)), *details]
    if review.fingerprint:
        lines.extend((t('upgrade_ltree_admin_review', database=review.database,
                        port=review.evidence.admin_port, backup=review.backup_directory),
                      t('upgrade_ltree_admin_fingerprint', fingerprint=review.fingerprint)))
    elif review.evidence.migration_configuration_failed:
        lines.append(t('upgrade_ltree_migration_configuration'))
    elif review.evidence.status not in ('installed', 'available'):
        lines.append(t('upgrade_ltree_admin_unavailable'))
    return lines


def apply_ltree_review(cfg: Configuration, review: LtreeInstallReview, fingerprint: str, *,
                       progress: Callable[[str, int, int], None] | None = None) -> Path:
    """Verify the exact local target and backup before the single fixed DDL operation."""
    configured = cfg.migration_environment is not None
    binding = review.migration_environment_binding
    if configured or binding is not None:
        if not _MIGRATION_LTREE_ADMIN_ENABLED:
            raise UpgradeExecutionError('Migration environment execution is not yet enabled')
        if not configured or not isinstance(binding, MigrationEnvironmentBinding):
            raise UpgradeExecutionError('Migration environment changed after approval')
    if os.geteuid() != 0 or not review.fingerprint or fingerprint != review.fingerprint:
        raise UpgradeExecutionError('Root and exact ltree installation approval are required')

    def report(phase, done):
        if progress:
            try:
                progress(phase, done, 3)
            except Exception:
                pass

    with ExclusiveLock():
        if upgrade_recovery_pending():
            raise UpgradeExecutionError('NetBox upgrade recovery is pending; inspect recovery first')
        report('preflight', 0)
        fresh = build_ltree_review(cfg, root=review.installation.root)
        if fresh != review or fresh.fingerprint != fingerprint:
            raise UpgradeExecutionError('PostgreSQL ltree target changed after approval')
        live = fresh.installation
        migration = None
        isolated = {}
        if configured:
            base, enabled = _migration_runtime(live)
            migration = MigrationExecutionContext(cfg, live, base, enabled, binding)
            isolated = {'isolated': True}
        backup = cfg.backup_directory
        if (backup.is_relative_to(live.root) or live.root.is_relative_to(backup)
                or backup.is_relative_to(cfg.media_directory)
                or cfg.media_directory.is_relative_to(backup)):
            raise UpgradeExecutionError('Unsafe ltree backup directory')
        _private_directory(backup)
        manager = BackupManager(cfg)
        path = None
        try:
            report('backup', 1)
            if migration is not None:
                migration.revalidate()
            result = manager._backup('db', **isolated)
            path = result.path
            if result.kind != 'db' or path.parent != backup:
                raise UpgradeExecutionError('Unexpected ltree database backup result')
            _private_file(path)
            _private_file(Path(str(path) + '.json'))
            verified = manager.verify('db', path, **isolated)
            if (not isinstance(verified, dict) or verified.get('kind') != 'db'
                    or verified.get('database') != cfg.database
                    or verified.get('netbox_version') != live.version):
                raise UpgradeExecutionError('ltree database backup did not match the installation')
            # The operation lock does not prevent an external DBA changing the
            # database. Re-probe after backup and guard inside the DDL transaction.
            if migration is None:
                observed_review = build_ltree_review(cfg, root=live.root)
            else:
                if inspect_git_installation(live.root, isolated=True) != live:
                    raise UpgradeExecutionError('PostgreSQL ltree target changed after backup')
                observed_review = _review_ltree(
                    cfg, live, live.root, migration.ltree_evidence(administrative=True), binding)
            if observed_review != review:
                raise UpgradeExecutionError('PostgreSQL ltree target changed after backup')
            identity = _sql(_IDENTITY_SQL, database=cfg.database, cfg=cfg, **isolated)
            if hashlib.sha256(identity.encode()).hexdigest() != review.evidence.identity:
                raise UpgradeExecutionError('PostgreSQL ltree database identity changed')
            write_audit(f'LTREE INSTALL requested database={cfg.database} backup={path.name}')
            report('stage', 2)
            if migration is not None:
                migration.revalidate()
            if _ltree_admin_sql(cfg, identity, review.evidence.admin_port, install=True, **isolated) != 'installed':
                raise UpgradeExecutionError('PostgreSQL ltree administrative guard refused installation')
            observed = (probe_ltree(cfg, live) if migration is None else migration.ltree_evidence())
            if observed.status != 'installed' or observed.identity != review.evidence.identity:
                raise UpgradeExecutionError('PostgreSQL ltree installation could not be verified')
            write_audit(f'LTREE INSTALL OK database={cfg.database} backup={path.name}')
            report('validated', 3)
            return path
        except (Exception, KeyboardInterrupt) as exc:
            # Never remove an extension or grant privileges on failure.
            try:
                write_audit(f'LTREE INSTALL not verified database={cfg.database}')
            except Exception:
                pass
            if path is None:
                raise UpgradeExecutionError('Cannot prepare verified database backup for ltree installation') from None
            raise UpgradeExecutionError(
                f'ltree installation not verified; backup: {path}; inspect database; no automatic rollback'
            ) from (exc if isinstance(exc, UpgradeDiscoveryError) else None)


def run_ltree_cli(args, cfg: Configuration, t: Translator) -> int:
    review = build_ltree_review(cfg)
    for line in ltree_review_lines(review, t):
        print(line)
    if not args.install:
        if args.approve_ltree:
            raise UpgradeExecutionError('Use --install with the exact ltree review fingerprint')
        return 0 if review.fingerprint or review.evidence.status in ('installed', 'available') else 1
    backup = apply_ltree_review(cfg, review, args.approve_ltree or '')
    print(t('upgrade_ltree_admin_success', backup=backup))
    return 0
