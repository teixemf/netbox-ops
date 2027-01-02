"""Coordinate approved NetBox, plugin and combined upgrades under the shared lock."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from dataclasses import replace
from typing import Callable

from .config import Configuration, migration_configuration_identity
from .migration_environment import (
    MigrationEnvironmentBinding, MigrationEnvironmentError, ServiceCredentials, automatic_binding_key,
)
from .services import ExclusiveLock, SystemdServices, write_audit
from .upgrade_execution import (
    ExecutionApproval, UpgradeExecutionError, validate_execution_approval,
    validate_netbox_only_pins,
)
from .upgrade_combined import download_stage_wheels, prepare_combined_stages, recheck_combined_stage, run_combined_stage
from .upgrade_combined import verify_combined_credential_preview
from .upgrade_discovery import UpgradeDiscoveryError
from .upgrade_git import PinnedStage, pin_release_stages
from .upgrade_health import read_netbox_health, wait_for_netbox_health
from .plugin_inventory import inventory_plugins
from .plugin_upgrade import preflight_plugin_upgrade, run_plugin_stage
from .upgrade_maintenance import begin_maintenance, finish_maintenance
from .upgrade_plan import UpgradePlan
from .upgrade_recovery import UpgradeRecovery, _capture_quiesced_recovery, _private_directory
from .upgrade_runtime import MigrationExecutionContext, probe_ltree, validate_upgrade_runtime, verify_service_credentials
from .upgrade_services import (
    require_quiesced_writers, start_upgrade_writers, stop_upgrade_writers,
)
from .upgrade_stage import resolve_base_python
from .upgrade_process import ManagedProcessError, UpgradeInterrupted, check_cancelled, upgrade_signals
from .upgrade_diagnostics import CommandFailure


# Enforce plugin-only opt-in execution independently of plan eligibility.
# No CLI, configuration or environment override is provided.
_MIGRATION_EXECUTION_ENABLED = True


# Only fixed, reviewed backend messages may be included in a recovery diagnostic.
# Never pass through arbitrary exception text or subprocess output.
_SAFE_STAGE_ERRORS = frozenset({
    'NetBox Git command unavailable or timed out',
    'NetBox Git command failed',
    'Pinned NetBox commit is not available locally',
    'NetBox Git checkout changed before stage',
    'Tracked NetBox files changed before checkout',
    'NetBox checkout did not reach the approved revision',
    'Stage checkout or selected Python changed',
    'Cannot verify a matching base Python outside the NetBox venv',
    'NetBox upgrade script is missing or unsafe',
    'NetBox stage changed during upgrade',
    'Prepared combined wheel directory is unavailable',
    'Combined stage local requirements or configured plugins changed',
    'Checked out core requirements differ from preflight',
    'Local requirements changed after checkout',
    'Combined stage installed versions differ from approved pins',
    'Installed plugin or core versions differ from approved pins',
    'Plugin dependency check failed',
    'Cannot verify the configured plugin registry',
    'PostgreSQL ltree prerequisites changed after approval',
    'PostgreSQL ltree not usable after migrations',
    'Migration environment changed after approval',
    *(
        f'NetBox {label} {reason}'
        for label in ('upgrade script', 'Django system check', 'migration check')
        for reason in ('failed', 'unavailable or timed out')
    ),
})


def execute_netbox_upgrade(
    cfg: Configuration, plan: UpgradePlan, approval: ExecutionApproval, *,
    rebuild_plan: Callable[[], UpgradePlan],
    health_url: str,
    authorization: str | None = None,
    progress: Callable[[str, int, int], None] | None = None,
) -> UpgradeRecovery:
    """Run approved NetBox-only stages under the shared operation lock."""
    return _execute_upgrade(cfg, plan, approval, rebuild_plan=rebuild_plan,
                            health_url=health_url, authorization=authorization, progress=progress,
                            operation='netbox')


def execute_plugin_upgrade(
    cfg: Configuration, plan: UpgradePlan, approval: ExecutionApproval, *,
    rebuild_plan: Callable[[], UpgradePlan],
    health_url: str,
    authorization: str | None = None,
    progress: Callable[[str, int, int], None] | None = None,
) -> UpgradeRecovery:
    """Upgrade only selected plugin packages, without checking out NetBox."""
    return _execute_upgrade(cfg, plan, approval, rebuild_plan=rebuild_plan,
                            health_url=health_url, authorization=authorization, progress=progress,
                            operation='plugins')


def execute_combined_upgrade(
    cfg: Configuration, plan: UpgradePlan, approval: ExecutionApproval, *,
    rebuild_plan: Callable[[], UpgradePlan],
    health_url: str,
    authorization: str | None = None,
    progress: Callable[[str, int, int], None] | None = None,
) -> UpgradeRecovery:
    """Execute NetBox and selected plugin stages in one maintenance window."""
    return _execute_upgrade(cfg, plan, approval, rebuild_plan=rebuild_plan,
                            health_url=health_url, authorization=authorization, progress=progress,
                            operation='combined')


@upgrade_signals()
def _execute_upgrade(
    cfg: Configuration, plan: UpgradePlan, approval: ExecutionApproval, *,
    rebuild_plan: Callable[[], UpgradePlan],
    health_url: str, authorization: str | None, operation: str,
    progress: Callable[[str, int, int], None] | None = None,
) -> UpgradeRecovery:
    """Share approval, maintenance, backup, health and failure handling."""
    def report(phase: str, done: int = 0) -> None:
        if progress is not None:
            try:
                progress(phase, done, len(plan.stages))
            except Exception:
                pass  # A display failure must not interrupt maintenance.

    configured = isinstance(cfg, Configuration) and cfg.migration_environment is not None
    binding = getattr(plan, 'migration_environment_binding', None)
    automatic = getattr(plan, 'service_credential_binding', None)
    if configured or binding is not None:
        # Even after Phase A validation, core/combined opt-in must remain
        # independently blocked until the upstream script boundary is reviewed.
        if not _MIGRATION_EXECUTION_ENABLED or operation != 'plugins':
            raise UpgradeExecutionError('Migration environment execution is not yet enabled')
        if not configured or not isinstance(binding, MigrationEnvironmentBinding):
            raise UpgradeExecutionError('Migration environment changed after approval')
    elif isinstance(plan, UpgradePlan) and not isinstance(automatic, MigrationEnvironmentBinding):
        raise UpgradeExecutionError('NetBox credential compatibility must be verified before approval')
    check_cancelled()
    report('preflight')
    if os.geteuid() != 0:
        raise UpgradeExecutionError('Root privileges required for upgrade')
    with ExclusiveLock(), tempfile.TemporaryDirectory(prefix='netbox-ops-upgrade-') as wheel_root:
        fresh = rebuild_plan()
        validate_execution_approval(plan, approval, fresh_plan=fresh, operation=operation)
        if configured and fresh.migration_environment_binding != binding:
            raise UpgradeExecutionError('Migration environment changed after approval')
        live = plan.source.installation
        # All executors use the currently selected interpreter.
        # An explicitly different runtime requires a separately approved workflow.
        if any(version != live.python_version for _, version in plan.source.python_by_stage):
            raise UpgradeExecutionError('Changing the selected Python runtime is not supported')
        prepared = None
        if operation == 'netbox':
            validate_netbox_only_pins(plan)
        if inventory_plugins(live) != plan.source.inventory:
            raise UpgradeExecutionError('Plugin inventory changed before dependency preflight')
        migration = None
        if configured:
            # Construct exactly one approved snapshot under the same lock as
            # plan revalidation, before preparing wheels or entering maintenance.
            base_python = resolve_base_python(live, isolated=True)
            service_options = {'service_binding': automatic} if automatic is not None else {}
            migration = MigrationExecutionContext(
                cfg, live, base_python, plan.source.inventory.enabled, binding, **service_options,
            )
        if operation == 'plugins':
            prepared = preflight_plugin_upgrade(
                plan, approval, wheelhouse=Path(wheel_root) / 'plugins', download=download_stage_wheels,
            )
        services = ServiceCredentials(cfg.application_environment_allow if isinstance(cfg, Configuration) else ())
        credential_key = None
        if migration is None:
            base_python = resolve_base_python(live, **({'isolated': True} if automatic else {}))
            if automatic is not None:
                try:
                    credential_key = automatic_binding_key()
                except MigrationEnvironmentError:
                    raise UpgradeExecutionError('NetBox credential approval key is unavailable') from None
            else:
                validate_upgrade_runtime(cfg, live, base_python, plan.source.inventory.enabled, services=services)

        def revalidate_migration(installation=None) -> None:
            if migration is not None:
                migration.revalidate()
            elif automatic is not None:
                identity = validate_upgrade_runtime(cfg, installation or live, base_python,
                                                    plan.source.inventory.enabled, services=services,
                                                    credential_key=credential_key)
                if services.binding(credential_key, identity, migration_configuration_identity(cfg)) != automatic:
                    raise UpgradeExecutionError('NetBox credential sources changed after approval; rediscover')
            else:
                verify_service_credentials(cfg, services)

        if automatic is not None:
            revalidate_migration()
        def verify_ltree(index: int, *, after_migration: bool = False) -> None:
            planned = plan.stages[index]
            if tuple(map(int, planned.netbox_version.split('.')[:2])) < (4, 7):
                return
            review = plan.dependency_reviews[index]
            evidence = (probe_ltree(cfg, live, services=services) if migration is None
                        else migration.ltree_evidence())
            allowed = ('installed',) if after_migration or review.ltree == 'installed' or operation == 'plugins' else ('installed', 'available')
            if evidence.status not in allowed or evidence.identity != review.ltree_identity:
                raise UpgradeExecutionError(
                    'PostgreSQL ltree not usable after migrations' if after_migration
                    else 'PostgreSQL ltree prerequisites changed after approval'
                )
        if operation == 'plugins':
            verify_ltree(0)
        _private_directory(cfg.backup_directory)
        baseline = read_netbox_health(health_url, authorization=authorization)
        if baseline.version != plan.current_netbox:
            raise UpgradeExecutionError('HTTP status does not match the installed NetBox release')
        stages = (pin_release_stages(plan) if operation != 'plugins' else
                  (PinnedStage(live.version, live.commit),))
        combined = (prepare_combined_stages(cfg, plan, approval, stages, wheel_root=Path(wheel_root))
                    if operation != 'plugins' else ())
        if automatic is not None and combined:
            verify_combined_credential_preview(cfg, plan, combined, base_python, services, credential_key)
        systemd = SystemdServices(cfg, isolated=True) if migration is not None or automatic else SystemdServices(cfg)
        recovery = None
        phase = 'stop writers'
        completed = 0
        check_cancelled()
        revalidate_migration()
        check_cancelled()
        write_audit(f'NetBox {operation} upgrade maintenance requested')
        begin_maintenance()
        try:
            check_cancelled()
            report('stop')
            revalidate_migration()
            check_cancelled()
            stop_upgrade_writers(systemd)
            check_cancelled()
            phase = 'capture recovery'
            report('backup')
            revalidate_migration()
            check_cancelled()
            recovery = _capture_quiesced_recovery(cfg, plan, systemd=systemd, pinned_stages=stages)
            write_audit(f'NetBox upgrade recovery={recovery.directory.name}')
            revalidate_migration()
            check_cancelled()
            expected_health = baseline
            if operation == 'plugins':
                phase = 'plugin installation and migration'
                report('stage', completed)
                if prepared is None:
                    raise UpgradeExecutionError('Plugin preflight was not completed')
                if migration is not None:
                    require_quiesced_writers(systemd)
                    verify_ltree(0)
                    revalidate_migration()
                    check_cancelled()
                    loaded = run_plugin_stage(live, plan, prepared, base_python,
                                              systemd=systemd, migration=migration)
                    revalidate_migration()
                else:
                    options = {'revalidate_runtime': revalidate_migration} if automatic is not None else {}
                    loaded = run_plugin_stage(live, plan, prepared, base_python, systemd=systemd,
                                              services=services, **options)
                verify_ltree(0, after_migration=True)
                if {name for name, _ in loaded} != {name for name, _ in baseline.plugins}:
                    raise UpgradeExecutionError('Configured plugin registry changed during installation')
                expected_health = replace(baseline, plugins=loaded)
                completed = 1
                report('validated', completed)
                write_audit('NetBox plugin stage completed')
            for index, (stage, planned) in enumerate(zip(stages, plan.stages, strict=True), 1):
                if operation == 'plugins':
                    break
                check_cancelled()
                report('stage', completed)
                phase = f'stage {index} preflight'
                require_quiesced_writers(systemd)
                validate_upgrade_runtime(cfg, live, base_python, plan.source.inventory.enabled, services=services)
                verify_ltree(index - 1)
                recheck_combined_stage(
                    cfg, live, planned, combined[index - 1], approval,
                    approved_warnings=plan.warnings,
                )
                require_quiesced_writers(systemd)
                write_audit(f'NetBox upgrade starting stage={index} version={stage.version} commit={stage.commit}')
                phase = f'stage {index} checkout and upgrade script'
                # Git objects and the offline wheelhouse are already prepared.
                live, loaded = run_combined_stage(
                    live, plan, combined[index - 1], base_python, systemd=systemd, services=services,
                    **({'revalidate': revalidate_migration} if automatic is not None else {}),
                )
                verify_ltree(index - 1, after_migration=True)
                if {name for name, _ in loaded} != {name for name, _ in baseline.plugins}:
                    raise UpgradeExecutionError('Configured plugin registry changed during upgrade')
                if (operation == 'netbox' or index < len(stages)) and loaded != baseline.plugins:
                    raise UpgradeExecutionError('Unselected plugin registry changed during upgrade')
                expected_health = replace(baseline, plugins=loaded)
                completed = index
                report('validated', completed)
                write_audit(f'NetBox upgrade completed stage={index} version={stage.version} commit={stage.commit}')
            check_cancelled()
            phase = 'start writers'
            report('start', completed)
            revalidate_migration()
            try:
                check_cancelled()
                start_upgrade_writers(systemd)
                check_cancelled()
                phase = 'functional health check'
                revalidate_migration()
                check_cancelled()
                report('health', completed)
                wait_for_netbox_health(
                    health_url, plan.target_netbox, expected_health, authorization=authorization,
                )
                revalidate_migration()
                check_cancelled()
            except (Exception, KeyboardInterrupt):
                # Try both writers independently: one failed unit must not
                # prevent an attempt to stop the other.
                phase += '; maintenance unverified'
                for name in ('netbox-rq', 'netbox'):
                    try:
                        systemd.stop([name])
                    except Exception:
                        pass
                require_quiesced_writers(systemd)
                phase = phase.replace('maintenance unverified', 'writers stopped')
                raise
            phase = 'finish maintenance'
            write_audit('NetBox upgrade completed')
            finish_maintenance()
            report('complete', completed)
            return recovery
        except (Exception, KeyboardInterrupt) as exc:
            # Do not include command output or arbitrary exception text.
            # A partial stop/start may require manual service inspection.
            location = recovery.directory.name if recovery else 'not verified'

            last = stages[completed - 1].version if completed else 'none'
            target = stages[min(completed, len(stages) - 1)].version
            detail = str(exc) if type(exc) is UpgradeExecutionError and str(exc) in _SAFE_STAGE_ERRORS else ''
            if type(exc) is CommandFailure:
                detail = exc.safe_message()
            elif isinstance(exc, (UpgradeInterrupted, KeyboardInterrupt)):
                detail = 'Upgrade interruption requested'
            elif isinstance(exc, ManagedProcessError):
                detail = 'Upgrade command left active descendants; managed group stopped'
            diagnostic = f'detail: {detail}; ' if detail else ''
            try:
                write_audit(f'NetBox upgrade failed phase={phase} target={target} completed={completed} '
                            f'recovery={location} {diagnostic}')
            except Exception:
                pass
            report('failed', completed)
            raise UpgradeExecutionError(
                f'Upgrade failed during {phase}; recovery: {location}; '
                f'completed stages: {completed}/{len(stages)}; last completed release: {last}; '
                f'target stage release: {target}; {diagnostic}'
                'inspect service state and recovery.json before manual recovery; no automatic rollback'
            ) from (exc if isinstance(exc, UpgradeDiscoveryError) else None)
