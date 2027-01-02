"""Shared upgrade controller for the CLI and the terminal interface."""
from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, replace
from functools import partial
from typing import Callable

from .backups import observe_backup_postgres_version
from .config import Configuration
from .migration_environment import clean_tool_environment, run_isolated_discovery
from .i18n import Translator
from .plugin_inventory import (
    PluginInventory, PluginInventoryError, inventory_plugins, normalize_name, resolve_plugin_package,
)
from .plugin_compatibility import (
    CompatibilityError, ReleaseChoice, discover_stable_releases, fetch_pypi_json,
    fetch_release_declaration, isolated_metadata_open, review_plugin_upgrade,
)
from .services import redis_binary_version
from .upgrade_combined import probe_server_versions
from .upgrade_messages import render_upgrade_evidence, render_upgrade_message
from .upgrade_diagnostics import (
    CommandFailure, ReleaseCatalogueError, ReleaseCatalogueReason, discovery_error_lines,
    execution_error_lines, inventory_diagnostic_rows, netbox_path_lines, release_catalogue_lines,
    run_checked,
)
from .upgrade_discovery import (
    LTREE_PREREQUISITE, GitNetBoxInstallation, GitWorktreeBlocker, UpgradeDiscoveryError, check_prerequisites,
    inspect_git_installation, inspect_git_inventory, require_clean_worktree, reviewed_python_range,
)
from .upgrade_execution import ExecutionApproval, UpgradeExecutionError
from .upgrade_git import OFFICIAL_REMOTE
from .upgrade_health import _validate_url
from .upgrade_orchestration import (
    execute_combined_upgrade, execute_netbox_upgrade, execute_plugin_upgrade,
)
from .plugin_upgrade_paths import PluginPathReview, path_lines
from .upgrade_plan import NetBoxPathError, UpgradePlan, _configured_packages, _number, build_upgrade_plan
from .upgrade_preflight import review_plan_dependencies
from .upgrade_runtime import observe_backup_ltree

_TAG_REF = re.compile(r'[0-9a-f]{40}\trefs/tags/(\S+)')
_STABLE_TAG = re.compile(r'v([0-9]+)\.([0-9]+)\.([0-9]+)')
DATABASE_UPGRADE_GUIDE = 'https://netboxlabs.com/docs/netbox/installation/upgrading/#verify-database-permissions'


def official_tags(*, runner: Callable = subprocess.run, isolated: bool = False) -> tuple[str, ...]:
    """Discover stable releases without fetching or modifying the checkout."""
    env = clean_tool_environment()
    env['PATH'] = '/usr/sbin:/usr/bin:/sbin:/bin'
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT='0')
    if isolated:
        runner = partial(run_isolated_discovery, runner=runner)
    try:
        response = run_checked(
            'git.release_lookup',
            ['git', '-C', '/', 'ls-remote', '--tags', '--refs', '--', OFFICIAL_REMOTE],
            runner=runner, cwd='/', env=env, capture_output=True, text=True, timeout=60,
        )
    except CommandFailure as exc:
        reason = {
            'timeout': ReleaseCatalogueReason.TIMEOUT,
            'exit': ReleaseCatalogueReason.COMMAND_FAILED,
            'output': ReleaseCatalogueReason.INVALID,
        }.get(exc.reason, ReleaseCatalogueReason.UNAVAILABLE)
        raise ReleaseCatalogueError(reason) from None
    output = getattr(response, 'stdout', None)
    if not isinstance(output, str):
        raise ReleaseCatalogueError(ReleaseCatalogueReason.INVALID)
    tags = {}
    for line in output.removesuffix('\n').split('\n') if output else ():
        ref = _TAG_REF.fullmatch(line)
        if ref is None or not ref[1].isprintable():
            raise ReleaseCatalogueError(ReleaseCatalogueReason.INVALID)
        if match := _STABLE_TAG.fullmatch(ref[1]):
            try:
                version = tuple(map(int, match.groups()))
            except ValueError:
                raise ReleaseCatalogueError(ReleaseCatalogueReason.INVALID) from None
            if version[0] >= 4:
                tags[ref[1]] = version
    if not tags:
        raise ReleaseCatalogueError(ReleaseCatalogueReason.EMPTY)
    return tuple(sorted(tags, key=tags.__getitem__, reverse=True))


@dataclass(frozen=True)
class UpgradeContext:
    installation: GitNetBoxInstallation
    inventory: PluginInventory | None
    tags: tuple[str, ...]
    postgres: str | None
    redis: str | None
    cfg: Configuration | None = None
    read_only: bool = False
    worktree_blockers: tuple[GitWorktreeBlocker, ...] = ()
    inventory_reasons: tuple[str, ...] = ()
    release_failure: ReleaseCatalogueReason | None = None
    backup_postgres: str | None = None
    redis_binary: str | None = None
    credential_providers: tuple[str, ...] | None = None

    @property
    def plugins(self) -> tuple[tuple[str, str | None], ...]:
        """Only reliably mapped installed configured plugins are offered."""
        return _configured_packages(self.inventory) if self.inventory is not None else ()

    @property
    def plugin_selection_incomplete(self) -> bool:
        return self.inventory is None or self.inventory.enabled is None or any(
            resolve_plugin_package(self.inventory.packages, module) is None
            for module in self.inventory.enabled
        )

    @property
    def inventory_state(self) -> str:
        if self.plugin_selection_incomplete or 'servers' in self.inventory_reasons:
            return 'partial'
        return 'review' if self.worktree_blockers else 'done'

    @property
    def can_validate(self) -> bool:
        return not self.worktree_blockers and self.inventory_state == 'done'

    @property
    def can_observe_local_services(self) -> bool:
        # A Git blocker never authorizes imports from the checkout. These
        # independent observations use the configured backup target and OS tools.
        return bool(self.worktree_blockers and self.cfg is not None and not self.plugin_selection_incomplete)

    def local_service_rows(self, t: Translator) -> dict[str, tuple[str, str]]:
        rows = {}
        if self.can_observe_local_services:
            for key, name, value in (('prerequisite_postgres', 'backup_postgres', self.backup_postgres),
                                     ('prerequisite_redis', 'redis_binary', self.redis_binary)):
                label = 'upgrade_inventory_' + name
                rows[key] = (t(label, version=value), '') if value is not None else (t(label + '_unknown'), 'warning')
        return rows

    def diagnostic_rows(self, t: Translator, *, cli: bool = False, include_local: bool = True,
                        guidance: bool = True) -> list[tuple[str, str]]:
        reasons = self.inventory_reasons
        if self.inventory is not None and self.plugin_selection_incomplete:
            reasons += ('plugin_mapping',)
        if self.inventory_state == 'partial':
            reasons = ('partial', *reasons)
        rows = inventory_diagnostic_rows(t, blockers=self.worktree_blockers, reasons=reasons, cli=cli,
                                         guidance=guidance)
        if include_local and self.can_observe_local_services:
            rows.extend(self.local_service_rows(t).values())
            rows.append((t('upgrade_inventory_servers_worktree'), 'warning'))
        if self.credential_providers is not None:
            if self.credential_providers:
                rows.append((t('upgrade_credential_detected', providers=', '.join(self.credential_providers)), ''))
            if self.postgres is not None and self.redis is not None:
                rows.append((t('upgrade_credential_web_verified'), ''))
            else:
                rows.append((t('upgrade_msg_credential_runtime_unverified'), 'warning'))
        return rows

    @property
    def targets(self) -> tuple[str, ...]:
        current = tuple(map(int, self.installation.version.split('.')))
        return tuple(tag[1:] for tag in self.tags
                     if tuple(map(int, tag[1:].split('.'))) > current)


def discover_context(cfg: Configuration, *, releases: bool = True, read_only: bool = False) -> UpgradeContext:
    options = {'isolated': True} if cfg.migration_environment is not None else {}
    if read_only:
        observed = inspect_git_inventory(**options)
        installation, blockers = observed.installation, observed.blockers
    else:
        installation, blockers = inspect_git_installation(**options), ()
    reasons = []
    try:
        inventory = inventory_plugins(installation)
    except (PluginInventoryError, OSError, UnicodeError):
        if not read_only:
            raise UpgradeDiscoveryError('Cannot safely read installed plugins', reason='plugins',
                                        version=installation.version) from None
        inventory = None
        reasons.append('plugins')
    context = UpgradeContext(installation, inventory, (), None, None, cfg, read_only, blockers)
    postgres = redis = backup_postgres = redis_binary = None
    credential_providers = []
    if context.can_observe_local_services:
        backup_postgres = observe_backup_postgres_version(cfg)
        redis_binary = redis_binary_version(isolated=True)
    elif context.plugin_selection_incomplete:
        reasons.append('servers_skipped')
    else:
        try:
            postgres, redis = probe_server_versions(cfg, installation, report_providers=credential_providers.append)
        except UpgradeExecutionError:
            if not read_only:
                raise UpgradeDiscoveryError('Cannot verify live server versions', reason='servers') from None
            reasons.append('servers')
    tags = ()
    release_failure = None
    if releases:
        try:
            tags = official_tags(**options)
        except ReleaseCatalogueError as exc:
            if not read_only:
                raise
            release_failure = exc.reason
    return replace(context, tags=tags, postgres=postgres, redis=redis, inventory_reasons=tuple(reasons),
                   release_failure=release_failure, backup_postgres=backup_postgres, redis_binary=redis_binary,
                   credential_providers=credential_providers[0] if credential_providers else None)


def require_complete_inventory(context: UpgradeContext) -> PluginInventory:
    require_clean_worktree(context.worktree_blockers)
    if context.inventory is None:
        raise UpgradeDiscoveryError('Cannot safely read installed plugins', reason='plugins')
    if context.plugin_selection_incomplete:
        raise UpgradeDiscoveryError('Cannot identify all configured plugins', reason='plugin_mapping')
    if 'servers' in context.inventory_reasons:
        raise UpgradeDiscoveryError('Cannot verify live server versions', reason='servers')
    return context.inventory


def alternative_release_choices(context: UpgradeContext, package: str) -> tuple[ReleaseChoice, ...]:
    """Published stable candidates, not a claim of NetBox compatibility."""
    name = normalize_name(package)
    if name not in dict(context.plugins):
        raise UpgradeExecutionError('Select a reliably mapped installed configured plugin')
    options = ({'opener': isolated_metadata_open}
               if context.cfg is not None and context.cfg.migration_environment is not None else {})
    try:
        listing = discover_stable_releases(
            name, fetch_pypi_json(name, **options), context.installation.python_version)
    except (CompatibilityError, OSError, ValueError):
        raise UpgradeExecutionError('Cannot retrieve alternative plugin releases') from None
    return listing.stable


def parse_plugins(values: list[str], version: str | None = None) -> dict[str, str | None]:
    selected = {}
    if version is not None and len(values) != 1:
        raise UpgradeExecutionError('A separate version requires exactly one plugin')
    for value in values:
        name, separator, pin = value.partition('==')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', name):
            raise UpgradeExecutionError('Invalid plugin selection')
        name = normalize_name(name)
        if name in selected or (separator and (version is not None or not pin)):
            raise UpgradeExecutionError('Duplicate or invalid plugin version selection')
        selected[name] = pin if separator else version
    return selected


def make_plan(context: UpgradeContext, operation: str, target: str | None,
              selected: dict[str, str | None]) -> UpgradePlan:
    if operation not in ('netbox', 'plugins', 'stack'):
        raise UpgradeExecutionError('Unknown upgrade operation')
    inventory = require_complete_inventory(context)
    if operation != 'plugins' and not target:
        raise UpgradeExecutionError('Select a target NetBox version')
    if operation != 'netbox' and not selected:
        if not context.plugins:
            raise UpgradeExecutionError('No reliably identified configured plugins; review PLUGINS and distribution metadata')
        raise UpgradeExecutionError('Select at least one plugin')
    if (operation == 'netbox' and selected) or (operation == 'plugins' and target):
        raise UpgradeExecutionError('Selection does not match the upgrade operation')
    if context.read_only:
        # Preliminary discovery cannot authorize a plan. Reinspect the current
        # checkout before building one, and require refresh on changed inventory.
        if context.cfg is None:
            raise UpgradeDiscoveryError('Missing upgrade configuration', reason='configuration')
        fresh = discover_context(context.cfg, releases=operation != 'plugins')
        if (fresh.installation, fresh.inventory) != (context.installation, inventory):
            raise UpgradeDiscoveryError('Installed inventory changed', reason='stale')
        context = fresh
    if operation != 'plugins' and target is not None and target.removeprefix('v') == context.installation.version:
        raise UpgradeExecutionError('Select a newer NetBox release')
    if set(selected) - set(dict(context.plugins)):
        raise UpgradeExecutionError('Select only reliably mapped installed configured plugins')
    if operation != 'plugins' and not context.tags:
        raise ReleaseCatalogueError(context.release_failure or ReleaseCatalogueReason.EMPTY)
    options = {}
    if context.cfg is not None and context.cfg.migration_environment is not None:
        options['reviewer'] = partial(
            review_plugin_upgrade,
            fetcher=partial(fetch_pypi_json, opener=isolated_metadata_open),
            docs_fetcher=partial(fetch_release_declaration, opener=isolated_metadata_open),
        )
    plan = build_upgrade_plan(
        context.installation, inventory, target_netbox=target,
        # Plugin-only plans do not use the NetBox release catalogue. Match
        # CLI preview and locked rebuild even when the TUI has discovered tags.
        selected_plugins=selected, available_tags=() if operation == 'plugins' else context.tags,
        postgres_version=context.postgres, redis_version=context.redis, **options,
    )
    return review_plan_dependencies(plan, context.cfg)


def review_plan_paths(plan: UpgradePlan, *, isolated: bool = False) -> UpgradePlan:
    """Attach documentary evidence for display, outside the locked planner."""
    inventory = plan.source.inventory
    current = dict(_configured_packages(inventory))
    selected = tuple((item.package, item.proposed_version if item.selected else item.installed_version)
                     for item in plan.plugins if item.enabled)
    options = {'opener': isolated_metadata_open} if isolated else {}
    review = PluginPathReview(inventory, **options)
    paths = review.assess(plan.current_netbox, plan.target_netbox, plan.source.installation.python_version,
                          current, selected, target_python=dict(plan.source.python_by_stage).get(plan.target_netbox))
    return replace(plan, plugin_paths=paths) if paths else plan


def prerequisite_action(name: str, status: str, t: Translator) -> str:
    key = getattr(name, 'key', None)
    if key not in ('prerequisite_python', 'prerequisite_postgres', 'prerequisite_redis'):
        return ''
    if status == 'blocked':
        return t('upgrade_action_' + key)
    if status == 'unknown':
        return t('upgrade_action_runtime_unknown', name=render_upgrade_message(name, t))
    return ''


def ltree_action_review(plan: UpgradePlan):
    """Return the shared candidate for the existing exact administrative review."""
    reviews = [item for item in plan.dependency_reviews if item.ltree != 'not-required']
    if not reviews or any(item.ltree != 'permission' or item.ltree_admin_port is None for item in reviews):
        return None
    first = reviews[0]
    if any((item.ltree_identity, item.ltree_admin_port, item.ltree_details) !=
           (first.ltree_identity, first.ltree_admin_port, first.ltree_details) for item in reviews):
        return None
    return first


def ltree_guidance(status: str, t: Translator, *, core: bool) -> str:
    key = {'installed': 'extension_installed', 'available': 'extension_native' if core else 'extension_plugin_only',
           'missing': 'extension_missing', 'permission': 'extension_permission', 'unusable': 'extension_unusable',
           'mismatch': 'extension_mismatch', 'unknown': 'extension_unknown_action'}.get(status)
    return t('upgrade_msg_' + key) if key else ''


def review_warnings(plan: UpgradePlan) -> tuple[str, ...]:
    """Replace the planning reminder only when every applicable stage has a result."""
    def ltree_reminder(warning):
        return (getattr(warning, 'key', None) == 'plan_prerequisite_unknown'
                and getattr(dict(warning.params)['name'], 'key', None) == LTREE_PREREQUISITE.key)

    stages = {stage.netbox_version for stage in plan.stages if any(map(ltree_reminder, stage.warnings))}
    reviewed = {review.version for review in plan.dependency_reviews if review.ltree != 'not-required'}
    if stages and stages <= reviewed:
        return tuple(warning for warning in plan.warnings if not ltree_reminder(warning))
    return plan.warnings


def summary_lines(plan: UpgradePlan, t: Translator, *, details: bool = False,
                  localized: bool = False, cli: bool = False) -> list[str]:
    def present(message):
        key = getattr(message, 'key', None)
        if key == 'plan_prerequisite_unknown' and dict(message.params)['name'] == LTREE_PREREQUISITE:
            return render_upgrade_message(message, t)
        return render_upgrade_message(message, t) if localized else message

    lines = [
        t('upgrade_versions', current=plan.current_netbox, target=plan.target_netbox),
        t('upgrade_plan_status', status=t('upgrade_status_' + plan.status)),
    ]
    if any(stage.kind == 'netbox' and _number(stage.previous_netbox) < (4, 7, 0) <= _number(stage.netbox_version)
           and reviewed_python_range(stage.netbox_version) is not None for stage in plan.stages):
        lines.append(t('upgrade_47_maintenance'))
    reviews = {review.version: review.ltree for review in plan.dependency_reviews}
    action_review = ltree_action_review(plan)
    for plugin in plan.plugins:
        if plugin.selected:
            lines.append(f'{plugin.package}: {plugin.installed_version} -> {plugin.proposed_version or "?"}')
        elif details:
            lines.append(f'{plugin.package}: {plugin.installed_version} ({t("upgrade_unchanged")})')
    for advisory in plan.plugin_paths:
        lines.extend(path_lines(advisory, t, details=details))
    core_stages = {stage.netbox_version for stage in plan.stages if stage.kind == 'netbox'}
    for index, stage in enumerate(plan.stages, 1):
        lines.append(t('upgrade_stage', index=index, total=len(plan.stages),
                       version=stage.netbox_version))
        for item in stage.prerequisites:
            if item.name == LTREE_PREREQUISITE and reviews.get(stage.netbox_version, 'not-required') != 'not-required':
                continue
            action = prerequisite_action(item.name, item.status, t)
            if details or action:
                status = t('ut_check_' + item.status) if localized else item.status
                lines.append(f'  {render_upgrade_message(item.name, t)}: {item.installed or "?"} / '
                             f'{render_upgrade_message(item.required, t)} [{status}]')
            if action:
                lines.append('    ' + action)
        if details:
            for check in stage.plugin_checks:
                lines.append(f'  {check.package}=={check.version}: {t("ut_plan_plugin_" + check.status) if localized else check.status}')
                lines.extend('    ' + (render_upgrade_evidence(e.source, e.detail, t) if localized
                                        else f'{e.source}: {e.detail}') for e in check.evidence)
                if check.alternatives:
                    lines.append('    ' + t('upgrade_alternative_hint'))
                    lines.extend(f'      {version}' for version in check.alternatives)
            lines.extend('  ' + present(instruction) for instruction in stage.instructions)
    for review in plan.dependency_reviews:
        lines.append(t('upgrade_dependency_status', version=review.version,
                       status=t('upgrade_dependency_' + review.resolution.status)))
        if review.ltree != 'not-required':
            lines.append(t('upgrade_ltree_status', status=t('upgrade_ltree_' + review.ltree)))
            guidance = ltree_guidance(review.ltree, t, core=review.version in core_stages)
            if guidance:
                lines.append(guidance)
            if review is action_review:
                lines.append(t('upgrade_ltree_review_cli' if cli else 'ut_ltree_review_from_plan'))
            if details:
                lines.extend(map(present, review.ltree_details))
        for overlap in review.overlaps:
            lines.append(t('upgrade_overlap_' + overlap.status, name=overlap.name,
                           local=overlap.local_pin, core=overlap.core_pin))
        for diagnostic in review.local_diagnostics:
            lines.append(t('upgrade_local_diagnostic', name=diagnostic.name,
                           declared=diagnostic.declaration, installed=diagnostic.installed or '?',
                           stage=diagnostic.stage, reason=t('upgrade_local_' + diagnostic.reason),
                           action=t('upgrade_local_action_' + diagnostic.action.replace('-', '_'))))
        for name, before, after in review.changes:
            lines.append(f'  {name}: {before or "-"} -> {after}')
        if details:
            lines.append('  ' + present(review.resolution.detail))
            lines.extend(f'  {name}=={version}' for name, version in review.exact_pins)
    lines.extend(map(present, plan.migration_environment_details))
    warnings = review_warnings(plan)
    lines.extend(t('upgrade_warning', message=present(warning)) for warning in warnings)
    if plan.requires_strong_confirmation and plan.warnings and not warnings:
        lines.append(t('upgrade_review_confirmation'))
    lines.extend(t('upgrade_blocker', message=present(blocker)) for blocker in plan.blockers)
    if details:
        if plan.release_notes:
            lines.append(t('upgrade_release_review_range', current=plan.current_netbox, target=plan.target_netbox))
            lines.extend(plan.release_notes)
        if any(state in ('permission', 'available') for state in reviews.values()):
            lines.append(DATABASE_UPGRADE_GUIDE)
        lines.extend(map(present, plan.safeguards))
    lines.append(t('upgrade_fingerprint', fingerprint=plan.fingerprint))
    # External metadata and error details must never inject terminal controls.
    return [''.join(c if c.isprintable() else ' ' for c in line) for line in lines]


def execute_plan(cfg: Configuration, operation: str, plan: UpgradePlan, *,
                 fingerprint: str, acknowledge_unknowns: bool, health_url: str,
                 authorization: str | None = None,
                 progress: Callable[[str, int, int], None] | None = None):
    """Never approve a rebuilt or edited plan implicitly."""
    if not plan.can_execute or fingerprint != plan.fingerprint:
        raise UpgradeExecutionError('Approved fingerprint does not match an executable plan')
    if plan.requires_strong_confirmation and not acknowledge_unknowns:
        raise UpgradeExecutionError('Explicit confirmation of uncertain compatibility is required')
    _validate_url(health_url)
    target = None if operation == 'plugins' else plan.target_netbox
    selection = dict(plan.selected_plugins)

    def rebuild() -> UpgradePlan:
        context = discover_context(cfg, releases=operation != 'plugins')
        return make_plan(context, operation, target, selection)

    executor = {'netbox': execute_netbox_upgrade, 'plugins': execute_plugin_upgrade,
                'stack': execute_combined_upgrade}[operation]
    approval = ExecutionApproval(fingerprint, plan.source.installation.commit,
                                 str(plan.source.installation.root), acknowledge_unknowns)
    return executor(cfg, plan, approval, rebuild_plan=rebuild, health_url=health_url,
                    authorization=authorization, progress=progress)


def run_cli(args, cfg: Configuration, t: Translator) -> int:
    """Read-only by default; execution requires the exact displayed fingerprint."""
    import getpass
    import sys
    from .upgrade_process import UpgradeInterrupted
    try:
        if args.action == 'environment':
            from .config import reload_migration_configuration
            from .migration_environment import MigrationEnvironmentError, initialize_binding_key
            from .services import ExclusiveLock
            from .upgrade_runtime import migration_environment_message

            if cfg.migration_environment is None:
                print(t('upgrade_environment_policy_required'), file=sys.stderr)
                return 1
            if os.geteuid() != 0:
                print(t('upgrade_msg_migration_key_root_required'), file=sys.stderr)
                return 1
            try:
                with ExclusiveLock():
                    reload_migration_configuration(cfg)
                    created = initialize_binding_key()
            except MigrationEnvironmentError as exc:
                print(render_upgrade_message(migration_environment_message(exc), t), file=sys.stderr)
                return 1
            print(t('upgrade_environment_key_created' if created else 'upgrade_environment_key_exists'))
            return 0
        if args.action == 'pins':
            from .plugin_pin_ui import run_pin_cli
            return run_pin_cli(args, t)
        if args.action == 'ltree':
            from .upgrade_ltree import run_ltree_cli
            return run_ltree_cli(args, cfg, t)
        if args.action in ('inspect', 'versions'):
            context = discover_context(cfg, releases=args.action == 'inspect', read_only=True)
            for line, _ in context.diagnostic_rows(t, cli=True):
                print(line, file=sys.stderr)
            if context.release_failure is not None:
                for line in release_catalogue_lines(context.release_failure, t, action='cli'):
                    print(line, file=sys.stderr)
        else:
            context = discover_context(cfg, releases=args.action != 'plugins')
        if args.action == 'versions':
            choices = alternative_release_choices(context, args.package)
            print(t('upgrade_alternative_hint'))
            for choice in choices:
                print(f'{choice.version}: {t("upgrade_python_" + choice.status)}')
            return 0 if choices and context.inventory_state != 'partial' else 1
        if args.action == 'inspect':
            print(t('upgrade_versions', current=context.installation.version,
                    target=context.targets[0] if context.targets else '-'))
            print(f'Python: {context.installation.python_version}')
            if context.can_observe_local_services:
                # With no selected target, only check ltree if the installed release requires it.
                if any(item.name == LTREE_PREREQUISITE for item in
                       check_prerequisites(context.installation.version, context.installation.python_version)):
                    for detail in observe_backup_ltree(cfg).details:
                        print(render_upgrade_message(detail, t), file=sys.stderr)
                    print(t('upgrade_msg_extension_worktree_unknown'), file=sys.stderr)
            else:
                print(f'PostgreSQL: {context.postgres or "?"}; Redis: {context.redis or "?"}')
            for name, version in context.plugins:
                print(f'{name}: {version}')
            for target in context.targets:
                print(target)
            return 1 if context.inventory_state == 'partial' or context.release_failure is not None else 0
        selected = parse_plugins(getattr(args, 'plugin', None) or [], getattr(args, 'version', None)
                                 if args.action == 'plugins' else None)
        if getattr(args, 'all', False) or getattr(args, 'plugins', None) == 'all':
            selected = dict.fromkeys(name for name, _ in context.plugins)
        target = (args.version if args.action == 'netbox' else
                  args.netbox_version if args.action == 'stack' else None)
        if args.action != 'plugins' and target is None:
            target = context.targets[0] if context.targets else None
        options = {'isolated': True} if cfg.migration_environment is not None else {}
        plan = review_plan_paths(make_plan(context, args.action, target, selected), **options)
        for line in summary_lines(plan, t, details=args.details, localized=True, cli=True):
            print(line)
        if not args.execute:
            return 0 if plan.can_execute else 1
        if not args.approve_plan or not args.health_url:
            raise UpgradeExecutionError('Execution requires --approve-plan and --health-url')
        if not plan.can_execute or args.approve_plan != plan.fingerprint:
            raise UpgradeExecutionError('Approved fingerprint does not match an executable plan')
        if plan.requires_strong_confirmation and not args.accept_unknowns:
            raise UpgradeExecutionError('Explicit confirmation of uncertain compatibility is required')
        authorization = None
        if args.prompt_authorization:
            if not sys.stdin.isatty():
                raise UpgradeExecutionError('Authorization prompt requires an interactive terminal')
            authorization = getpass.getpass(t('upgrade_auth_prompt')) or None
        recovery = execute_plan(
            cfg, args.action, plan, fingerprint=args.approve_plan,
            acknowledge_unknowns=args.accept_unknowns, health_url=args.health_url,
            authorization=authorization,
            progress=lambda phase, done, total: print(
                t('upgrade_progress', phase=t('upgrade_phase_' + phase),
                  done=done, total=total), flush=True),
        )
        print(t('upgrade_success', recovery=recovery.directory))
        return 0
    except UpgradeDiscoveryError as exc:
        for line in discovery_error_lines(exc, t):
            print(line, file=sys.stderr)
    except ReleaseCatalogueError as exc:
        for line in release_catalogue_lines(exc.reason, t, action='cli'):
            print(line, file=sys.stderr)
    except NetBoxPathError as exc:
        for line in netbox_path_lines(exc.finding, t, cli=True):
            print(line, file=sys.stderr)
    except UpgradeExecutionError as exc:
        for line in execution_error_lines(exc, t):
            print(line, file=sys.stderr)
    except (KeyboardInterrupt, EOFError, UpgradeInterrupted):
        print(t('upgrade_cancelled'), file=sys.stderr)
    except Exception:
        print(t('upgrade_discovery_error'), file=sys.stderr)
    return 1
