"""Read-only, fingerprinted dependency evidence for every editable upgrade plan."""
from __future__ import annotations

import hashlib
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Callable

from .upgrade_messages import UpgradeMessage, diagnostic_error_message, diagnostic_prefix
from .config import Configuration, migration_configuration_identity, reload_migration_configuration
from .migration_environment import (
    MigrationEnvironmentError, MigrationEnvironmentReason, ServiceCredentials, automatic_binding_key,
    resolve_migration_environment,
)
from .plugin_compatibility import CompatibilityError, DependencyPreflight, isolated_dependency_preflight
from .plugin_inventory import normalize_name
from .plugin_upgrade import PluginUpgrade, RequirementOverlapError, diagnose_local_requirements, prepare_plugin_upgrade
from .upgrade_checkout import _run_git
from .upgrade_combined import download_stage_wheels
from .upgrade_execution import UpgradeExecutionError
from .upgrade_diagnostics import CommandFailure
from .upgrade_git import OFFICIAL_REMOTE, PinnedStage, pin_release_stages
from .upgrade_plan import StageDependencyReview, UpgradePlan, _fingerprint
from .upgrade_recovery import _read_config
from .upgrade_runtime import (
    LtreeEvidence, migration_environment_message, probe_ltree, validate_upgrade_runtime,
)
from .upgrade_application import static_destination
from .upgrade_stage import resolve_base_python, reviewed_upgrade_commands


# Keep the plan and execution gates independent. Only disposable tests may
# patch these module-private constants in process, never through CLI/config/env.
_MIGRATION_PLAN_EXECUTION_ENABLED = True


def target_requirements(pinned: PinnedStage, scratch: Path, *, git: Callable = _run_git) -> bytes:
    """Fetch a shallow official tag into private scratch, not the active repo."""
    scratch.mkdir(mode=0o700)
    git(scratch, ['init', '--bare'])
    git(scratch, ['fetch', '--depth=1', '--no-tags', '--', OFFICIAL_REMOTE,
                  'refs/tags/v' + pinned.version], timeout=180)
    if git(scratch, ['rev-parse', '--verify', 'FETCH_HEAD^{commit}']) != pinned.commit:
        raise UpgradeExecutionError(UpgradeMessage(
            'Target release commit changed during dependency review',
            'preflight_commit_changed'))
    return git(scratch, ['show', pinned.commit + ':requirements.txt']).encode('utf-8')


def _review_resolution(pins: PluginUpgrade, live, scratch: Path, resolver, download, *,
                       isolated: bool = False) -> DependencyPreflight:
    """Prefer installed bare local versions; retry the actual declaration if necessary."""
    preferred = {pin.split('==', 1)[0]: pin for pin in pins.preferred_local}
    candidates = []
    if preferred:
        candidates.append(replace(pins, local_pins=tuple(preferred.get(pin, pin) for pin in pins.local_pins)))
    candidates.append(pins)
    for attempt, candidate in enumerate(candidates):
        options = {'allow_unpinned': True} if any('==' not in pin for pin in candidate.local_pins) else {}
        isolation = {'isolated': True} if isolated else {}
        options.update(isolation)
        result = resolver(candidate.local_pins, candidate.core_pins, live.python_version,
                          interpreter=live.python, **options)
        if result.status == 'unknown':
            wheelhouse = scratch / f'wheels-{attempt}'
            try:
                download(candidate, live, wheelhouse, **isolation)
            except CommandFailure as exc:
                if exc.command_id == 'wheel.ldap':
                    result = DependencyPreflight('unknown', exc.safe_message())
            except UpgradeExecutionError:
                pass
            else:
                result = resolver(candidate.local_pins, candidate.core_pins, live.python_version,
                                  interpreter=live.python, wheelhouse=wheelhouse, **options)
        if result.status == 'passed' and result.checked_core:
            return result
    return result


def _review_opt_in_environment(plan: UpgradePlan, cfg: Configuration, *, resolve, runtime,
                               base_resolver, ltree_probe, review_dependencies) -> UpgradePlan:
    """Bind the exact read-only runtime and dependency evidence to one revision."""
    blockers = list(plan.blockers)
    details = []
    binding = None
    service_binding = None
    reviewed = plan
    observed = LtreeEvidence('not-required')
    if any(stage.kind != 'plugins' for stage in plan.stages):
        blockers.append(UpgradeMessage(
            'Core and combined upgrades with external credentials are not supported',
            'migration_core_unsupported'))
    else:
        try:
            fresh = reload_migration_configuration(cfg)
            snapshot = resolve(fresh.migration_environment)
            if snapshot is None:
                raise UpgradeExecutionError(UpgradeMessage(
                    'Migration environment must be explicitly resolved', 'migration_unresolved'))
            base_python = base_resolver(plan.source.installation, isolated=True)
            services = ServiceCredentials(fresh.application_environment_allow)
            identity = runtime(fresh, plan.source.installation, base_python,
                               plan.source.inventory.enabled, snapshot=snapshot, services=services)
            binding = snapshot.approval_binding(
                migration_configuration_identity(fresh), identity, base_python)
            if services.runtime() is not None:
                from .migration_environment import CREDENTIAL_NAMES
                application = {name: value for name, value in snapshot.application_environment(base_python).items()
                               if name in CREDENTIAL_NAMES}
                static_destination(services.runtime(), plan.source.installation.root, application)
                service_binding = services.binding(snapshot.revision, identity, migration_configuration_identity(fresh))
            details.append(UpgradeMessage('Migration environment verified', 'migration_verified'))
            if tuple(map(int, plan.current_netbox.split('.')[:2])) >= (4, 7):
                observed = ltree_probe(fresh, plan.source.installation, snapshot=snapshot,
                                       base_python=base_python)
                details.extend(observed.details)
                if observed.status != 'installed' or observed.identity != identity:
                    blockers.append(UpgradeMessage(
                        'PostgreSQL ltree prerequisites or database identity unverified',
                        'migration_ltree_unverified'))
            if not blockers:
                # The common dependency review consumes the very same ltree
                # observation; it must not resolve a second credential snapshot.
                reviewed = review_dependencies(plan, fresh, lambda *_: observed)
                blockers.extend(reviewed.blockers)
                # Do not publish a verified binding if the source changed while
                # the wheel-only resolver was running.
                reloaded = reload_migration_configuration(fresh)
                current = resolve(reloaded.migration_environment)
                if current is None or not snapshot.matches_revision(current.revision):
                    binding = None
                    raise MigrationEnvironmentError(MigrationEnvironmentReason.CONFIG_CHANGED)
            if not _MIGRATION_PLAN_EXECUTION_ENABLED:
                blockers.append(UpgradeMessage(
                    'Migration environment execution is not yet enabled', 'migration_execution_pending'))
        except MigrationEnvironmentError as exc:
            binding = None
            service_binding = None
            details = []
            blockers.append(migration_environment_message(exc))
        except UpgradeExecutionError as exc:
            # Only typed, locally constructed diagnostics may escape this boundary.
            message = exc.args[0] if exc.args else None
            blockers.append(message if isinstance(message, UpgradeMessage) else UpgradeMessage(
                'Cannot verify migration environment', 'migration_review_failed'))
        except (OSError, ValueError, TypeError):
            blockers.append(UpgradeMessage(
                'Cannot verify migration environment', 'migration_review_failed'))
    draft = replace(reviewed, blockers=tuple(dict.fromkeys(blockers)),
                    migration_environment_binding=binding,
                    service_credential_binding=service_binding,
                    migration_environment_details=tuple(details))
    return replace(draft, fingerprint=_fingerprint(draft))


def review_plan_dependencies(plan: UpgradePlan, cfg: Configuration | None, *,
                             pin: Callable = pin_release_stages, core_reader: Callable = target_requirements,
                             resolver: Callable = isolated_dependency_preflight,
                             download: Callable = download_stage_wheels,
                             ltree_probe: Callable = probe_ltree,
                             resolve_environment: Callable = resolve_migration_environment,
                             runtime_check: Callable = validate_upgrade_runtime,
                             base_resolver: Callable = resolve_base_python,
                             credential_review: Callable | None = None) -> UpgradePlan:
    """Resolve all core and local pins and expose changes before approval.

    Build a temporary wheelhouse if the wheel-only dry run cannot handle the
    upstream psycopg[c] source-build requirement. No live checkout, install,
    service action or requirements modification is allowed here.
    """
    if not plan.stages:
        return plan
    def review_dependencies(candidate, configuration, observe):
        return _review_dependencies(candidate, configuration, pin=pin, core_reader=core_reader,
                                    resolver=resolver, download=download, ltree_probe=observe)

    if cfg is not None and cfg.migration_environment is not None:
        return _review_opt_in_environment(
            plan, cfg, resolve=resolve_environment, runtime=runtime_check,
            base_resolver=base_resolver, ltree_probe=ltree_probe,
            review_dependencies=review_dependencies)
    if cfg is None:
        return review_dependencies(plan, cfg, ltree_probe)
    review_credentials = credential_review or _review_service_credentials
    reviewed = review_credentials(plan, cfg, base_resolver, runtime_check)
    if plan.can_execute and not reviewed.can_execute:
        return reviewed
    return review_dependencies(reviewed, cfg, ltree_probe)


def _review_service_credentials(plan, cfg, base_resolver, runtime_check):
    installation = plan.source.installation
    services = ServiceCredentials(cfg.application_environment_allow)
    try:
        key = automatic_binding_key(provision=True)
        base_python = base_resolver(installation, isolated=True)
        identity = runtime_check(cfg, installation, base_python, plan.source.inventory.enabled,
                                 services=services, credential_key=key)
        static_destination(services.runtime(), installation.root, services.selected())
        binding = services.binding(key, identity, migration_configuration_identity(cfg))
        provider_keys = {
            'Environment': 'environment', 'EnvironmentFile': 'environment_file',
            'LoadCredential': 'native', 'LoadCredentialEncrypted': 'encrypted',
        }
        providers = services.runtime().providers
        summary = [UpgradeMessage('Web, RQ, maintenance and PostgreSQL identity verified', 'credential_verified')]
        for provider in providers:
            summary.append(UpgradeMessage(provider, 'credential_' + provider_keys[provider]))
        if len(set(providers) - {'Environment'}) > 1:
            summary.append(UpgradeMessage('Hybrid credential delivery verified', 'credential_hybrid'))
        if not providers:
            summary.append(UpgradeMessage('Application-managed credentials', 'credential_application'))
        draft = replace(plan, service_credential_binding=binding, migration_environment_details=tuple(summary))
    except (UpgradeExecutionError, MigrationEnvironmentError) as exc:
        diagnostic = (migration_environment_message(exc) if isinstance(exc, MigrationEnvironmentError)
                      else diagnostic_error_message(exc))
        draft = replace(plan, blockers=tuple(dict.fromkeys((*plan.blockers, diagnostic))))
    return replace(draft, fingerprint=_fingerprint(draft))


def _review_dependencies(plan: UpgradePlan, cfg: Configuration | None, *,
                         pin, core_reader, resolver, download, ltree_probe) -> UpgradePlan:
    warnings, blockers = list(plan.warnings), list(plan.blockers)
    reviews = []
    live = plan.source.installation
    previous = {normalize_name(p.name): p.version for p in plan.source.inventory.packages}
    try:
        local = _read_config(live.root, 'local_requirements.txt')
        stages = (pin(plan) if plan.stages[0].kind == 'netbox' else
                  (PinnedStage(live.version, live.commit),))
        with tempfile.TemporaryDirectory(prefix='netbox-ops-plan-') as temp:
            for index, (stage, pinned) in enumerate(zip(plan.stages, stages, strict=True)):
                prefix = f'NetBox {stage.netbox_version}'
                if pinned.version != stage.netbox_version:
                    raise UpgradeExecutionError(UpgradeMessage('Dependency review release mismatch', 'preflight_release_mismatch'))
                stage_scratch = Path(temp) / f'git-{index}'
                core = (core_reader(pinned, stage_scratch) if stage.kind == 'netbox'
                        else _read_config(live.root, 'requirements.txt'))
                if core is None:
                    raise UpgradeExecutionError(UpgradeMessage('NetBox core requirements are missing', 'preflight_core_missing'))
                evidence = LtreeEvidence('not-required')
                if tuple(map(int, stage.netbox_version.split('.')[:2])) >= (4, 7):
                    evidence = ltree_probe(cfg, live) if cfg is not None else LtreeEvidence('unknown')
                    if evidence.status != 'installed' and (evidence.status != 'available' or stage.kind != 'netbox'):
                        guidance = {
                            'missing': UpgradeMessage(
                                'extension files unavailable; ask the DBA to install the matching PostgreSQL extension package',
                                'preflight_extension_files'),
                            'permission': UpgradeMessage(
                                'migration role lacks extension creation privileges; ask the DBA',
                                'preflight_extension_privileges'),
                            'unusable': UpgradeMessage(
                                'extension type or schema/search path unusable; ask the DBA',
                                'preflight_extension_schema'),
                            'mismatch': UpgradeMessage(
                                'database or runtime does not match the backup target',
                                'preflight_extension_target'),
                            'available': UpgradeMessage(
                                'extension not installed; plugin-only operation cannot create core extensions',
                                'preflight_extension_plugins'),
                            'unknown': UpgradeMessage(
                                'extension prerequisites unverified; inspect database connection and permissions',
                                'preflight_extension_unknown'),
                        }
                        if evidence.migration_configuration_failed and evidence.details:
                            blockers.append(diagnostic_prefix(prefix, evidence.details[-1]))
                        else:
                            blockers.append(diagnostic_prefix(prefix, diagnostic_prefix(
                                'PostgreSQL ltree', guidance.get(evidence.status, UpgradeMessage('unverified', 'preflight_unverified')))))
                ltree = evidence.status
                ltree_fields = dict(ltree_details=evidence.details, ltree_identity=evidence.identity,
                                    ltree_admin_port=evidence.admin_port)
                if plan.service_credential_binding is not None and stage.kind == 'netbox':
                    blob = _run_git(stage_scratch, ['rev-parse', '--verify', pinned.commit + ':upgrade.sh'])
                    reviewed_upgrade_commands(blob)
                    ltree_fields['upgrade_script_blob'] = blob
                # A blocked requirements stage must not hide independent
                # prerequisite checks or the remaining targets' evidence.
                diagnostics = diagnose_local_requirements(plan, local, core, index)
                if not plan.can_execute:
                    reviews.append(StageDependencyReview(
                        stage.netbox_version, pinned.commit, hashlib.sha256(core).hexdigest(), (),
                        DependencyPreflight('not-run', UpgradeMessage(
                            'Plan has independent compatibility or prerequisite blockers',
                            'preflight_plan_blocked')),
                        (), ltree, local_diagnostics=diagnostics, **ltree_fields,
                    ))
                    continue
                try:
                    pins = prepare_plugin_upgrade(plan, local, core,
                                                  stage_index=index if stage.kind == 'netbox' else None)
                except UpgradeExecutionError as exc:
                    blockers.append(diagnostic_prefix(prefix, diagnostic_error_message(exc)))
                    overlaps = exc.overlaps if isinstance(exc, RequirementOverlapError) else ()
                    reviews.append(StageDependencyReview(
                        stage.netbox_version, pinned.commit, hashlib.sha256(core).hexdigest(), (),
                        DependencyPreflight('not-run', UpgradeMessage('Requirements could not be safely prepared', 'preflight_requirements')),
                        (), ltree, overlaps, diagnostics, **ltree_fields,
                    ))
                    continue
                scratch = Path(temp) / f'resolver-{index}'
                scratch.mkdir(mode=0o700)
                result = _review_resolution(
                    pins, live, scratch, resolver, download,
                    isolated=cfg is not None and (cfg.migration_environment is not None
                                                  or plan.service_credential_binding is not None))
                if result.status == 'blocked':
                    blockers.append(diagnostic_prefix(prefix, UpgradeMessage('Python dependency resolution confirmed a conflict', 'preflight_conflict')))
                elif result.status != 'passed' or not result.checked_core:
                    warnings.append(diagnostic_prefix(prefix, UpgradeMessage(
                        'Full dependency resolution is uncertain; refresh before executing',
                        'preflight_uncertain')))
                    # No approved full dependency set means execution cannot safely
                    # choose additional versions later, even with compatibility consent.
                    blockers.append(diagnostic_prefix(prefix, UpgradeMessage('Cannot verify the complete dependency set', 'preflight_incomplete')))
                    if result.detail.startswith('Isolated python-ldap wheel build'):
                        blockers.append(diagnostic_prefix(prefix, result.detail))
                expected = dict(result.packages if result.status == 'passed' and result.checked_core else pins.expected)
                changes = tuple(sorted((name, previous.get(name), version)
                                       for name, version in expected.items() if previous.get(name) != version))
                reviews.append(StageDependencyReview(stage.netbox_version, pinned.commit,
                                                     hashlib.sha256(core).hexdigest(), pins.expected,
                                                     result, changes, ltree, pins.overlaps, **ltree_fields))
                previous.update(expected)
    except UpgradeExecutionError as exc:
        # These helpers raise fixed local messages; never display arbitrary
        # subprocess output, URLs, or requirements content.
        blockers.append(diagnostic_error_message(exc))
    except (CompatibilityError, OSError, ValueError, TypeError):
        blockers.append(UpgradeMessage('Cannot complete read-only dependency review', 'preflight_failed'))
    draft = replace(plan, dependency_reviews=tuple(reviews), warnings=tuple(dict.fromkeys(warnings)),
                    blockers=tuple(dict.fromkeys(blockers)),
                    requires_strong_confirmation=bool(warnings) or plan.requires_strong_confirmation)
    return replace(draft, fingerprint=_fingerprint(draft))
