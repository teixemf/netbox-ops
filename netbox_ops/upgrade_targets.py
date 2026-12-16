"""Read-only exact upgrade intent and bounded preliminary evidence for the TUI.

A TargetModel belongs to one discovered inventory. Only its worker evaluates
requests; the UI owns request/edit/accept and replaces the model on refresh.
Neither suggestions nor preliminary support authorize execution.
"""
from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import CancelledError
from dataclasses import dataclass, replace
from functools import partial
from typing import Callable
from urllib.error import HTTPError, URLError

from .upgrade_messages import UpgradeMessage, diagnostic_prefix
from .config import Configuration
from .plugin_compatibility import (
    CompatibilityError, CompatibilityEvidence, PythonFeasibility, PythonRequirements, ReleaseCatalog,
    _published_files, _release_key, assess_python_feasibility, discover_stable_releases, fetch_pypi_json,
    fetch_release_declaration, isolated_metadata_open, review_plugin_upgrade,
)
from .plugin_upgrade_paths import PathAdvisory, PluginPathReview
from .upgrade_diagnostics import ReleaseCatalogueError
from .upgrade_discovery import LTREE_PREREQUISITE, POSTGRES_PREREQUISITE, Prerequisite, check_prerequisites
from .upgrade_execution import UpgradeExecutionError
from .upgrade_plan import (
    NetBoxPathError, NetBoxPathFinding, NetBoxPathReason, UpgradePlanError, _number,
    required_netbox_path,
)
from .upgrade_runtime import LtreeEvidence, LtreeObservation, observe_backup_ltree, probe_ltree
from .upgrade_ui import UpgradeContext, discover_context, official_tags

# One evaluation is bounded; the caller can continue with another request.
# A documentation lookup may try two release tags.
MAX_REMOTE_LOOKUPS = 12
MAX_PICKER_ROWS = 8
MAX_PICKER_ASSESSMENTS = 128


class _BudgetExhausted(Exception):
    pass


class _Budget:
    def __init__(self, limit: int, cancelled: Callable[[], bool] | None = None):
        self.cancelled = cancelled
        self.remaining = limit
        self.failed = {}
        self.failed_attempts = 0
        self.completed_lookups = 0
        self.diagnostics = []

    def take(self, cost: int) -> None:
        if self.cancelled is not None and self.cancelled():
            raise CancelledError
        if self.remaining < cost:
            raise _BudgetExhausted
        self.remaining -= cost


@dataclass(frozen=True)
class TargetSelection:
    netbox: str
    plugins: tuple[tuple[str, str], ...]

    def plan_arguments(self, installed: TargetSelection) -> tuple[str | None, str | None, dict[str, str]]:
        """Derive existing planner mode and only the exact changed plugin pins."""
        current = dict(installed.plugins)
        proposed = dict(self.plugins)
        if current.keys() != proposed.keys() or len(proposed) != len(self.plugins):
            raise UpgradePlanError('Target selection does not match configured inventory')
        if _number(self.netbox) < _number(installed.netbox):
            raise UpgradePlanError('NetBox downgrades are not supported')
        changed = {}
        for package, target in proposed.items():
            if target == current[package]:
                continue
            original_key, target_key = _release_key(current[package]), _release_key(target)
            if original_key is None or target_key is None or target_key <= original_key:
                raise UpgradePlanError('Select a stable newer plugin release')
            changed[package] = target
        netbox = self.netbox if self.netbox != installed.netbox else None
        operation = ('stack' if netbox and changed else 'netbox' if netbox
                     else 'plugins' if changed else None)
        return operation, netbox, changed


@dataclass(frozen=True)
class StagePythonAssessment:
    netbox: str
    installed: str
    feasibility: PythonFeasibility

    @property
    def status(self) -> str:
        return {'installed': 'supported', 'disjoint': 'conflict'}.get(self.feasibility.status, 'warning')


@dataclass(frozen=True)
class TargetEvidence(CompatibilityEvidence):
    """Presentation provenance for a preliminary assessment only."""

    kind: str
    stage: str | None


@dataclass(frozen=True)
class TargetAssessment:
    status: str  # supported | warning | conflict | unchecked
    availability: str  # installed | verified | unavailable | unknown
    evidence: tuple[CompatibilityEvidence, ...] = ()
    pending: bool = False
    prerequisites: tuple[tuple[str, Prerequisite], ...] = ()
    ltree: LtreeEvidence | None = None
    python_requirements: PythonRequirements | None = None
    python_stages: tuple[StagePythonAssessment, ...] = ()
    path_finding: NetBoxPathFinding | None = None
    deferred: bool = False
    backup_postgres_checks: tuple[tuple[str, str], ...] = ()  # stage, numeric status


@dataclass(frozen=True)
class TargetRow:
    component: str | None  # None is NetBox, otherwise an eligible distribution
    current: str
    target: str
    assessment: TargetAssessment
    retryable: bool = False
    progressed: bool = False
    plugin_path: PathAdvisory | None = None


@dataclass(frozen=True)
class TargetRequest:
    session: object
    revision: int
    selection: TargetSelection
    action: str  # assess | suggest | listing | relist | catalogue
    component: str | None = None
    offset: int = 0
    limit: int = MAX_PICKER_ROWS
    focus: str | None = None
    skip: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReleaseAvailability:
    component: str | None
    installed: str | None
    newer: str | None
    coverage: str  # checked, partial, unavailable, uncomparable
    diagnostics: tuple[str, ...] = ()


@dataclass(frozen=True)
class TargetSnapshot:
    request: TargetRequest
    selection: TargetSelection
    rows: tuple[TargetRow, ...]
    status: str
    warnings: tuple[str, ...]
    partial: bool
    retrieval_diagnostics: tuple[str, ...] = ()
    releases: tuple[ReleaseAvailability, ...] = ()
    unmapped_releases: bool = False
    plan_assessment: TargetAssessment | None = None

    @property
    def overall(self) -> TargetAssessment:
        """Aggregate preliminary findings; never execution authorization."""
        return self.plan_assessment if self.plan_assessment is not None else self.rows[0].assessment


@dataclass(frozen=True)
class TargetCatalogue:
    request: TargetRequest
    rows: tuple[TargetRow, ...]
    total: int
    latest: str | None
    warnings: tuple[str, ...]
    partial: bool
    listing_failed: bool = False


@dataclass(frozen=True)
class _SuggestionProgress:
    offset: int = 0
    uncertain: str | None = None
    unresolved_newer: bool = False
    choice: str | None = None


def discover_target_context(cfg: Configuration, *, progress=None,
                            cancelled: Callable[[], bool] | None = None) -> UpgradeContext:
    """Report installed inventory separately from bounded remote release discovery."""
    def notify(task, state, context=None):
        if progress is not None:
            progress(task, state, context)

    def check_cancelled():
        if cancelled is not None and cancelled():
            raise CancelledError

    check_cancelled()
    notify('inventory', 'running')
    context = discover_context(cfg, releases=False, read_only=True)
    notify('inventory', context.inventory_state, context)
    check_cancelled()
    notify('releases', 'running')
    try:
        options = {'isolated': True} if cfg.migration_environment is not None else {}
        tags = official_tags(**options)
    except ReleaseCatalogueError as exc:
        context = replace(context, tags=(), release_failure=exc.reason)
    else:
        context = replace(context, tags=tags, release_failure=None)
    notify('releases', 'done' if context.tags else 'failed', context)
    check_cancelled()
    return context


def _evidence(source: str, detail: str, status: str, *, kind=None, stage=None) -> CompatibilityEvidence:
    # Evidence is untrusted text, not terminal markup or an instruction.
    def clean(value):
        sanitized = ''.join(c if c.isprintable() else ' ' for c in value)[:512]
        return value if sanitized == value else sanitized
    args = (clean(source), clean(detail), status)
    return TargetEvidence(*args, kind, stage) if kind else CompatibilityEvidence(*args)


def _status(items) -> str:
    statuses = set(items)
    for status in ('conflict', 'warning', 'unchecked'):
        if status in statuses:
            return status
    return 'supported'


def _unchecked(detail=UpgradeMessage('Metadata lookup budget reached; continue or retry', 'lookup_budget')) -> TargetAssessment:
    return TargetAssessment('unchecked', 'unknown', (_evidence(UpgradeMessage('Discovery', 'discovery_source'), detail, 'unknown'),), True)


def core_ready(assessment: TargetAssessment) -> bool:
    return assessment.status == 'supported' and not assessment.pending


def deferred_plugin(current: str, target: str) -> TargetAssessment:
    return TargetAssessment('unchecked', 'installed' if current == target else 'unknown', deferred=True)


class TargetModel:
    """Worker-backed read-only session with immutable requests/results.

    A fresh request invalidates previous ones; accept() never installs a stale
    response. Raw metadata and assessed combinations use bounded LRU caches.
    A failed fetch may be retried on the next request.
    """
    def __init__(self, context: UpgradeContext, *, fetcher: Callable | None = None,
                 docs_fetcher: Callable | None = None,
                 max_remote_lookups: int = MAX_REMOTE_LOOKUPS,
                 previous: TargetSelection | None = None,
                 ltree_probe: Callable = probe_ltree, runtime_changed: bool = False,
                 path_opener=None):
        if not 2 <= max_remote_lookups <= MAX_REMOTE_LOOKUPS:
            raise ValueError('Invalid metadata lookup budget')
        self.context = context
        self.runtime_changed = runtime_changed
        self.installed = TargetSelection(context.installation.version, tuple(sorted(
            (name, version) for name, version in context.plugins if isinstance(version, str))))
        self.netbox_versions = tuple(sorted(set(context.targets), key=_number, reverse=True))
        self.selection = TargetSelection(
            self.netbox_versions[0] if self.netbox_versions else self.installed.netbox,
            self.installed.plugins,
        )
        self._refresh_warnings = []
        if previous is not None:
            target = previous.netbox
            if _number(target) < _number(self.installed.netbox):
                target = self.installed.netbox
                self._refresh_warnings.append(UpgradeMessage(
                    'Previous NetBox target is older than the installed version',
                    'previous_netbox'))
            old = dict(previous.plugins)
            plugins = []
            for name, installed in self.installed.plugins:
                version = old.get(name, installed)
                original_key, target_key = _release_key(installed), _release_key(version)
                if version != installed and (original_key is None or target_key is None or target_key <= original_key):
                    version = installed
                    self._refresh_warnings.append(UpgradeMessage('{name}: previous target no longer valid', 'previous_plugin', name=name))
                plugins.append((name, version))
            if set(old) - set(dict(plugins)):
                self._refresh_warnings.append(UpgradeMessage('Previously selected plugins are no longer eligible', 'previous_ineligible'))
            self.selection = TargetSelection(target, tuple(plugins))
        # Save only explicit injection overrides. Recompute the defaults on
        # refresh so a newly opted-in configuration cannot retain legacy transport.
        self._fetcher_override, self._docs_fetcher_override = fetcher, docs_fetcher
        self._path_opener = path_opener
        isolated = context.cfg is not None and context.cfg.migration_environment is not None
        options = {'opener': isolated_metadata_open} if isolated else {}
        self._fetcher = fetcher if fetcher is not None else (
            partial(fetch_pypi_json, **options) if isolated else fetch_pypi_json)
        self._docs_fetcher = docs_fetcher if docs_fetcher is not None else partial(
            fetch_release_declaration, preliminary=True, **options)
        self._path_review = PluginPathReview(
            context.inventory, opener=path_opener if path_opener is not None else options.get('opener'))
        self._ltree_probe = ltree_probe
        self._ltree_evidence: LtreeEvidence | None = None
        self._limit = max_remote_lookups
        self._session = object()
        self._revision = 0
        self._active: TargetRequest | None = None
        self._accepted_core: TargetRow | None = None
        self._projects = OrderedDict()
        self._releases = OrderedDict()
        self._documents = OrderedDict()
        self._assessments = OrderedDict()
        self._catalogues: dict[str, ReleaseCatalog] = {}
        self._suggestions = OrderedDict()
        self._picker_assessments = OrderedDict()

    def refreshed(self, context: UpgradeContext) -> TargetModel:
        return TargetModel(context, fetcher=self._fetcher_override, docs_fetcher=self._docs_fetcher_override,
                           max_remote_lookups=self._limit, previous=self.selection,
                           ltree_probe=self._ltree_probe, path_opener=self._path_opener,
                           runtime_changed=(self.runtime_changed or
                                            context.installation.version != self.context.installation.version
                                            or context.installation.python_version != self.context.installation.python_version
                                            or context.installation.python != self.context.installation.python))

    def _invalidate(self) -> None:
        self._revision += 1
        self._active = None

    @property
    def accepted_core(self) -> TargetRow | None:
        row = self._accepted_core
        return row if row is not None and row.target == self.selection.netbox else None

    def reset(self) -> None:
        if self.selection.netbox != self.installed.netbox:
            self._accepted_core = None
        self.selection = self.installed
        self._invalidate()

    def select(self, component: str | None, version: str) -> None:
        if component is None:
            if version not in (*self.netbox_versions, self.installed.netbox):
                raise UpgradePlanError(UpgradeMessage('Select an installed or discovered stable NetBox version', 'target_select_netbox'))
            if version != self.selection.netbox:
                self._accepted_core = None
            self.selection = replace(self.selection, netbox=version)
        else:
            current = dict(self.installed.plugins)
            if component not in current:
                raise UpgradePlanError(UpgradeMessage('Select an eligible configured plugin', 'target_select_plugin'))
            listing = self._catalogues.get(component)
            if version != current[component] and (
                listing is None or version not in self._plugin_versions(component, listing)
            ):
                raise UpgradePlanError(UpgradeMessage('Select an installed or published newer stable plugin version', 'target_select_plugin_version'))
            known = self._assessments.get((component, version, self.selection.netbox,
                                           self.context.installation.python_version))
            if known is None:
                cached = self._picker_assessments.get((component, version, self.selection.netbox))
                known = cached.assessment if cached is not None else None
            if version != current[component] and known is not None and known.availability == 'unavailable':
                raise UpgradePlanError(UpgradeMessage('Selected plugin release is no longer available', 'target_plugin_unavailable'))
            targets = dict(self.selection.plugins)
            targets[component] = version
            self.selection = replace(self.selection, plugins=tuple(sorted(targets.items())))
        self._invalidate()

    def request(self, action='assess', component: str | None = None,
                *, offset=0, limit=MAX_PICKER_ROWS, focus: str | None = None,
                skip: tuple[str, ...] = ()) -> TargetRequest:
        if action not in ('assess', 'suggest', 'listing', 'relist', 'catalogue'):
            raise ValueError('Unknown target request')
        if component is not None and component not in dict(self.installed.plugins):
            raise UpgradePlanError(UpgradeMessage('Select an eligible configured plugin', 'target_select_plugin'))
        if not 0 <= offset or not 1 <= limit <= MAX_PICKER_ROWS:
            raise ValueError('Invalid catalogue window')
        if action == 'relist':
            self._accepted_core = None
        self._revision += 1
        request = TargetRequest(self._session, self._revision, self.selection, action,
                                component, offset, limit, focus, skip)
        self._active = request
        return request

    def accept(self, result: TargetSnapshot | TargetCatalogue) -> bool:
        if result.request is not self._active or result.request.session is not self._session:
            return False
        if isinstance(result, TargetSnapshot):
            self.selection = result.selection
            self._accepted_core = result.rows[0]
        self._active = None
        return True

    def discard(self, request: TargetRequest) -> None:
        if self._active is request:
            self._active = None

    @staticmethod
    def _cache_put(cache, key, value, limit):
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)
        return value

    def _lookup(self, cache, key, loader, budget, *, source, limit, cost=1):
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
        identity = (id(cache), key)
        if identity in budget.failed:
            budget.failed_attempts += budget.failed[identity]
            raise CompatibilityError('Metadata retrieval failed in this request')
        budget.take(cost)
        try:
            value = loader()
        except (CompatibilityError, OSError, URLError, TimeoutError, ValueError) as exc:
            # Report only known categories, never arbitrary exception text or URLs.
            retryable = not (isinstance(exc, HTTPError) and exc.code in (404, 410))
            budget.failed[identity] = retryable
            budget.failed_attempts += retryable
            if isinstance(exc, HTTPError):
                reason = f'HTTP {exc.code}'
            elif isinstance(exc, TimeoutError) or (isinstance(exc, URLError)
                                                   and isinstance(exc.reason, TimeoutError)):
                reason = UpgradeMessage('request timed out', 'lookup_timeout')
            elif isinstance(exc, (CompatibilityError, ValueError)):
                reason = UpgradeMessage('metadata retrieval or validation failed', 'lookup_metadata')
            else:
                reason = UpgradeMessage('connection or retrieval failed', 'lookup_connection')
            component = ' '.join(key) if isinstance(key, tuple) else key
            budget.diagnostics.append(diagnostic_prefix(component, diagnostic_prefix(source, reason)))
            raise
        budget.completed_lookups += 1
        return self._cache_put(cache, key, value, limit)

    def _fetch(self, package, version, budget):
        if version is None:
            return self._lookup(self._projects, package, lambda: self._fetcher(package),
                                budget, source=UpgradeMessage('PyPI release listing', 'pypi_listing_source'), limit=6)
        return self._lookup(self._releases, (package, version),
                            lambda: self._fetcher(package, version), budget,
                            source=UpgradeMessage('PyPI release metadata', 'pypi_metadata_source'), limit=12)

    def _catalogue(self, package, budget) -> ReleaseCatalog:
        if package not in self._catalogues:
            listing = discover_stable_releases(
                package, self._fetch(package, None, budget), self.context.installation.python_version)
            self._catalogues[package] = listing
        return self._catalogues[package]

    def _plugin_versions(self, package, listing: ReleaseCatalog) -> tuple[str, ...]:
        installed = dict(self.installed.plugins)[package]
        key = _release_key(installed)
        newer = tuple(item.version for item in listing.stable
                      if key is not None and _release_key(item.version) > key)
        return (*newer, installed)

    def _plugin(self, package, version, netbox, budget, *, assess_baseline=False) -> TargetAssessment:
        installed = dict(self.installed.plugins)[package]
        python = self.context.installation.python_version
        if not assess_baseline and version == installed and netbox == self.installed.netbox and not self.runtime_changed:
            # The observed installed combination is a baseline, not a fresh
            # compatibility certification. Do not spend remote requests on it.
            return TargetAssessment('supported', 'installed', (
                _evidence(UpgradeMessage('Installed combination', 'combination_source'), UpgradeMessage('Unchanged installed combination; not revalidated', 'combination_unchanged'), 'supports'),))
        key = (package, version, netbox, python)
        if key in self._assessments:
            self._assessments.move_to_end(key)
            return self._assessments[key]
        if _release_key(version) is None:
            return TargetAssessment('warning', 'installed' if version == installed else 'unknown',
                                    (_evidence(UpgradeMessage('Release', 'release_source'), UpgradeMessage('Installed version cannot be compared safely', 'installed_compare'), 'unknown'),))
        def docs(metadata, selected):
            # An exact, unpublished alternative has a definitive finding.
            files = metadata.get('urls')
            if (version != installed and isinstance(files, list)
                    and all(isinstance(item, dict) for item in files) and not _published_files(files)):
                return None
            return self._lookup(self._documents, (package, selected),
                                lambda: self._docs_fetcher(metadata, selected),
                                budget, source=UpgradeMessage('Release documentation', 'release_docs_source'), limit=32, cost=2)
        try:
            review = review_plugin_upgrade(
                package, [netbox], [python], version=version,
                fetcher=lambda name, selected=None: self._fetch(name, selected, budget),
                # Check the actual interpreter of an observed changed running
                # combination. Alternative targets retain range feasibility.
                docs_fetcher=docs, potential_python=not (
                    self.runtime_changed and version == installed and netbox == self.installed.netbox),
            )
        except _BudgetExhausted:
            return _unchecked()
        except (CompatibilityError, OSError, URLError, TimeoutError, ValueError):
            return TargetAssessment('warning', 'unknown',
                                    (_evidence(UpgradeMessage('Discovery', 'discovery_source'), UpgradeMessage('Plugin compatibility unavailable', 'plugin_unavailable'), 'unknown'),))
        availability = 'installed' if version == installed else review.release_status
        evidence = [_evidence(UpgradeMessage('Release', 'release_source'), warning, 'warns') for warning in review.warnings]
        requirements = None
        if review.stages:
            stage = review.stages[0]
            requirements = stage.python_requirements
            evidence.extend(_evidence(item.source, item.detail, item.status) for item in stage.evidence)
            status = stage.preliminary_status
        else:
            status = 'warning'
        if status != 'conflict' and availability not in ('verified', 'installed'):
            status = 'warning'
        result = TargetAssessment(status, availability, tuple(evidence), python_requirements=requirements)
        # Cache completed evidence, but allow network failures to be retried.
        if review.release_status in ('verified', 'unavailable') and not any(
            isinstance(item, UpgradeMessage)
            and item.key in ('listing_retrieval', 'metadata_retrieval', 'docs_retrieval')
            for item in review.warnings
        ):
            self._cache_put(self._assessments, key, result, 128)
        return result

    def _observed_ltree(self, budget) -> LtreeEvidence:
        # One read-only probe per discovered inventory; refresh creates a new
        # model. Never reuse this preliminary observation to authorize DDL.
        if self._ltree_evidence is None:
            budget.take(0)
            if self.context.can_observe_local_services:
                self._ltree_evidence = observe_backup_ltree(self.context.cfg)
            elif not self.context.can_validate:
                # The inventory diagnostic explains why probes are unavailable.
                self._ltree_evidence = LtreeEvidence('unknown')
            else:
                try:
                    self._ltree_evidence = (self._ltree_probe(self.context.cfg, self.context.installation)
                                            if self.context.cfg is not None else LtreeEvidence('unknown', (
                                                UpgradeMessage('Database configuration unavailable', 'probe_configuration'),)))
                except (UpgradeExecutionError, OSError, ValueError):
                    self._ltree_evidence = LtreeEvidence('unknown', (UpgradeMessage('Read-only database/runtime probe failed', 'probe_failed'),))
            budget.take(0)
        return self._ltree_evidence

    def _ltree_prerequisite(self, budget, *, native_creation):
        observed = self._observed_ltree(budget)
        status = observed.status
        if self.context.worktree_blockers:
            return Prerequisite(LTREE_PREREQUISITE, UpgradeMessage('installed and usable', 'extension_required'),
                                None, 'unknown', UpgradeMessage(
                                    'ltree usability for NetBox and migration roles was not checked because Git blocks upgrades.',
                                    'extension_worktree_unknown'))
        detail = {
            'installed': UpgradeMessage(
                'Extension installed and usable by the service and migration roles',
                'extension_installed'),
            'available': (UpgradeMessage(
                'Extension not installed; native NetBox migration can create it',
                'extension_native') if native_creation else
                          UpgradeMessage(
                              'Extension not installed; plugin-only operations cannot create core extensions',
                              'extension_plugin_only')),
            'missing': UpgradeMessage(
                'Extension files unavailable; ask the DBA to install the matching PostgreSQL extension package',
                'extension_missing'),
            'permission': (UpgradeMessage(
                'Migration role lacks creation privileges; local administrative path available after validation',
                'extension_local_admin')
                           if observed.admin_port is not None else UpgradeMessage(
                               'Migration role lacks creation privileges; ask the DBA',
                               'extension_permission')),
            'unusable': UpgradeMessage(
                'Extension type or schema/search path unusable; ask the DBA',
                'extension_unusable'),
            'mismatch': UpgradeMessage('Database or runtime does not match the backup target', 'extension_mismatch'),
            'unknown': UpgradeMessage(
                'Extension prerequisites unverified; inspect database connection and permissions',
                'extension_unknown_action'),
        }.get(status, UpgradeMessage('Extension prerequisites unverified', 'extension_unknown'))
        check = ('ok' if status == 'installed' else 'unknown' if status == 'unknown' or
                 status == 'available' and native_creation else 'blocked')
        return Prerequisite(LTREE_PREREQUISITE, UpgradeMessage('installed and usable', 'extension_required'), status, check, detail)

    def _stage_python(self, stage, plugin_rows, *, incomplete_inventory):
        installed = self.context.installation.python_version
        requirements = [row.assessment.python_requirements for row in plugin_rows]
        if incomplete_inventory:
            requirements.append(None)
        return StagePythonAssessment(stage, installed, assess_python_feasibility(stage, installed, requirements))

    def _core(self, target, budget) -> TargetAssessment:
        """Assess intrinsic NetBox evidence before looking at any plugin."""
        availability = ('installed' if target == self.installed.netbox else
                        'verified' if target in self.netbox_versions else
                        'unavailable' if self.context.tags else 'unknown')
        evidence = []
        statuses = []
        prerequisites = []
        backup_postgres_checks = []
        python_stages = []
        ltree = None
        path_finding = None
        if availability not in ('installed', 'verified'):
            if availability == 'unavailable':
                statuses.append('conflict')
                path_finding = NetBoxPathFinding(NetBoxPathReason.TARGET_MISSING, f'v{target}')
            else:
                statuses.append('warning')
            path = (target,)
        else:
            try:
                path = required_netbox_path(self.installed.netbox, target, self.context.tags) or (target,)
            except NetBoxPathError as exc:
                path = (target,)
                statuses.append('conflict')
                path_finding = exc.finding
            except UpgradePlanError:
                path = (target,)
                statuses.append('conflict')
        for stage in path:
            budget.take(0)
            if self.context.can_observe_local_services:
                # The backup server is independent of the application connection.
                # Its numeric result never contributes to readiness or plan validation.
                local_checks = check_prerequisites(stage, None, postgres_version=self.context.backup_postgres)
                backup_status = next((item.status for item in local_checks if item.name == POSTGRES_PREREQUISITE),
                                     'unknown')
                backup_postgres_checks.append((stage, backup_status))
            for item in check_prerequisites(
                stage, self.context.installation.python_version,
                postgres_version=self.context.postgres, redis_version=self.context.redis,
            ):
                if item.name == LTREE_PREREQUISITE:
                    item = self._ltree_prerequisite(budget, native_creation=target != self.installed.netbox)
                    ltree = self._ltree_evidence
                prerequisites.append((stage, item))
                statuses.append({'ok': 'supported', 'blocked': 'conflict', 'unknown': 'warning'}[item.status])
                detail = UpgradeMessage('{detail} ({installed}; {required})', 'prerequisite_observation',
                                        detail=item.detail, installed=item.installed or '?', required=item.required)
                source = diagnostic_prefix(stage, item.name)
                status = {'ok': 'supports', 'blocked': 'blocks', 'unknown': 'unknown'}[item.status]
                evidence.append(_evidence(source, detail, status, kind=item.name, stage=stage))
        if ltree is not None:
            for detail in ltree.details:
                evidence.append(_evidence('PostgreSQL ltree', detail,
                                          'supports' if ltree.status == 'installed' else 'unknown',
                                          kind='ltree_observation' if isinstance(detail, LtreeObservation) else 'ltree_diagnostic'))
        if target != self.installed.netbox or self.runtime_changed:
            python_stages = [self._stage_python(stage, (), incomplete_inventory=False) for stage in path]
            statuses.extend(item.status for item in python_stages)
        for finding in self.context.installation.warnings:
            statuses.append('warning')
            evidence.append(_evidence(UpgradeMessage('Local inventory', 'local_inventory_source'), finding, 'warns'))
        return TargetAssessment(_status(statuses), availability, tuple(evidence),
                                prerequisites=tuple(prerequisites), ltree=ltree,
                                python_stages=tuple(python_stages), path_finding=path_finding,
                                backup_postgres_checks=tuple(backup_postgres_checks))

    def _plan_assessment(self, selection, core, plugin_rows, budget) -> TargetAssessment:
        """Keep staged and shared findings independent of component status."""
        target = selection.netbox
        evidence = list(core.evidence)
        statuses = [core.status, 'unchecked'] if core.pending else [core.status]
        python_stages = []
        pending = core.pending
        path = tuple(dict.fromkeys(stage for stage, _ in core.prerequisites)) or (target,)
        assess_python = selection != self.installed or self.runtime_changed
        incomplete_inventory = self.context.plugin_selection_incomplete
        if core_ready(core):
            unchanged_runtime = target == self.installed.netbox and not self.runtime_changed
            baseline = tuple(row for row in plugin_rows if unchanged_runtime and row.current == row.target)
            for stage in path:
                final = stage == path[-1]
                # Installed pins stay active until the final stage.
                rows = plugin_rows if final else tuple(
                    TargetRow(name, version, version, self._plugin(name, version, stage, budget))
                    for name, version in self.installed.plugins)
                if final and baseline:
                    affected = tuple(row for row in rows if row.current != row.target)
                else:
                    affected = rows
                if assess_python:
                    python = self._stage_python(stage, affected, incomplete_inventory=incomplete_inventory)
                    if final and baseline and python.feasibility.status == 'alternative':
                        # An alternative interpreter would also affect unchanged plugins.
                        affected += tuple(replace(row, assessment=self._plugin(
                            row.component, row.target, stage, budget, assess_baseline=True))
                            for row in baseline)
                        python = self._stage_python(stage, affected, incomplete_inventory=incomplete_inventory)
                    python_stages.append(python)
                    statuses.append(python.status)
                for row in affected:
                    pending |= row.assessment.pending
                    statuses.append(row.assessment.status)
                    if row.assessment.status == 'supported':
                        continue
                    source = row.component if final else f'{stage}: {row.component}'
                    reasons = [item for item in row.assessment.evidence
                               if item.status in ('blocks', 'warns', 'unknown')]
                    for item in reasons:
                        detail = diagnostic_prefix(row.target, diagnostic_prefix(item.source, item.detail))
                        evidence.append(_evidence(source, detail, item.status))
                    if not reasons:
                        evidence.append(_evidence(source, diagnostic_prefix(row.target, UpgradeMessage(
                            row.assessment.status, 'target_state_' + row.assessment.status)),
                                                  'blocks' if row.assessment.status == 'conflict' else 'warns'))
        else:
            python_stages.extend(core.python_stages)
        inventory_warnings = self.context.inventory.warnings if self.context.inventory else ()
        for finding in inventory_warnings:
            statuses.append('warning')
            evidence.append(_evidence(UpgradeMessage('Local inventory', 'local_inventory_source'), finding, 'warns'))
        if incomplete_inventory:
            statuses.append('warning')
            evidence.append(_evidence(UpgradeMessage('Inventory', 'inventory_source'), UpgradeMessage('Some configured plugins could not be reliably mapped', 'inventory_unmapped'), 'unknown'))
        return replace(core, status=_status(statuses), evidence=tuple(evidence), pending=pending,
                       python_stages=tuple(python_stages))

    def _rows(self, selection, budget, core):
        current = dict(self.installed.plugins)
        plugins = tuple(TargetRow(name, current[name], target,
                                  self._plugin(name, target, selection.netbox, budget)
                                  if core_ready(core) else deferred_plugin(current[name], target))
                        for name, target in selection.plugins)
        netbox = TargetRow(None, self.installed.netbox, selection.netbox, core)
        return (netbox, *plugins), self._plan_assessment(selection, core, plugins, budget)

    def review_paths(self, selection, *, cancelled=None):
        return self._path_review.assess(
            self.installed.netbox, selection.netbox, self.context.installation.python_version,
            dict(self.installed.plugins), selection.plugins, cancelled=cancelled, metadata=self._releases,
        )

    def _suggest(self, selection, budget, *, assess_plugins=True):
        proposed = dict(selection.plugins)
        notes = []
        partial = False
        for name, installed in self.installed.plugins:
            try:
                listing = self._catalogue(name, budget)
            except _BudgetExhausted:
                partial = True
                notes.append(UpgradeMessage(
                    '{name}: release listing not yet checked',
                    'listing_unchecked_plugin', name=name))
                continue
            except (CompatibilityError, OSError, URLError, TimeoutError, ValueError):
                notes.append(UpgradeMessage(
                    '{name}: release discovery unavailable; target unchanged',
                    'listing_unavailable_plugin', name=name))
                continue
            notes.extend(diagnostic_prefix(name, note) for note in listing.warnings)
            if not assess_plugins:
                continue  # Publication facts are independent of compatibility.
            versions = self._plugin_versions(name, listing)
            key = (name, selection.netbox)
            progress = self._suggestions.get(key, _SuggestionProgress(unresolved_newer=bool(listing.warnings)))
            # Continue after previous completed candidates instead of replaying
            # the first page after the bounded metadata cache has evicted it.
            if progress.choice is None:
                for index in range(progress.offset, len(versions)):
                    version = versions[index]
                    check = self._plugin(name, version, selection.netbox, budget)
                    if check.pending:
                        break
                    progress = replace(progress, offset=index + 1)
                    if check.status == 'supported' and check.availability in ('verified', 'installed'):
                        progress = replace(progress, choice=version)
                        break
                    if version != installed and check.status == 'warning':
                        progress = replace(progress, unresolved_newer=True,
                                           uncertain=progress.uncertain or (
                                               version if check.availability == 'verified' else None))
                    if version == installed:
                        progress = replace(progress, choice=progress.uncertain or installed)
            if progress.choice is None:
                self._cache_put(self._suggestions, key, progress, 64)
                partial = True
                notes.append(UpgradeMessage(
                    '{name}: suggestion incomplete; target unchanged, continue to assess more releases',
                    'suggestion_incomplete', name=name))
            else:
                # Retain completed searches until the entire suggestion request
                # finishes. Otherwise a later plugin can force an evicted long
                # catalogue to be scanned again on every continuation.
                self._cache_put(self._suggestions, key, progress, 64)
                selected = self._plugin(name, progress.choice, selection.netbox, budget)
                if selected.pending:
                    partial = True
                if progress.choice != installed and (
                    selected.pending or selected.availability != 'verified' or selected.status == 'conflict'
                ):
                    if not selected.pending:
                        self._suggestions.pop(key, None)
                    notes.append(UpgradeMessage(
                        '{name}: suggested release could not be reconfirmed; target unchanged',
                        'suggestion_unconfirmed', name=name))
                    continue
                proposed[name] = progress.choice
                if selected.status == 'supported' and progress.unresolved_newer:
                    notes.append(UpgradeMessage(
                        '{name}: supported target found, but newer releases were not fully assessed',
                        'suggestion_supported', name=name))
                elif selected.status == 'warning' and progress.choice != installed:
                    notes.append(UpgradeMessage(
                        '{name}: no supported target found; suggested release remains uncertain',
                        'suggestion_uncertain', name=name))
        return replace(selection, plugins=tuple(sorted(proposed.items()))), notes, partial

    def _release_availability(self, diagnostics) -> tuple[ReleaseAvailability, ...]:
        """Freeze only catalogue facts already obtained by the existing worker."""
        rows = [ReleaseAvailability(None, self.installed.netbox, next(iter(self.netbox_versions), None),
                                    'checked' if self.context.tags and not self.context.release_failure
                                    else 'unavailable')]
        for name, installed in sorted(self.context.plugins):
            installed_key = _release_key(installed)
            listing = self._catalogues.get(name)
            listing_diagnostics = tuple(note for note in diagnostics
                                        if isinstance(note, UpgradeMessage) and (
                                            note.key == 'prefix' and dict(note.params).get('prefix') == name
                                            or note.key in ('listing_unchecked_plugin', 'listing_unavailable_plugin')
                                            and dict(note.params).get('name') == name))
            if installed_key is None:
                rows.append(ReleaseAvailability(name, installed, None, 'uncomparable', listing_diagnostics))
            elif listing is None:
                rows.append(ReleaseAvailability(name, installed, None, 'unavailable', listing_diagnostics))
            else:
                newer = (listing.latest if listing.latest
                         and _release_key(listing.latest) > installed_key else None)
                rows.append(ReleaseAvailability(name, installed, newer,
                                                'checked' if listing.coverage_complete else 'partial', listing_diagnostics))
        return tuple(rows)

    def evaluate(self, request: TargetRequest, *, cancelled: Callable[[], bool] | None = None,
                 progress=None) -> TargetSnapshot | TargetCatalogue:
        """Call in one worker; accept only on the UI thread for the active request."""
        if request.session is not self._session:
            raise ValueError('Request belongs to another inventory')
        budget = _Budget(self._limit, cancelled)
        budget.take(0)
        selection = request.selection
        notes = list(self._refresh_warnings)
        if self.context.plugin_selection_incomplete:
            notes.append(UpgradeMessage('Some configured plugins could not be reliably mapped', 'inventory_unmapped'))
        if request.action == 'relist':
            # F5 explicitly retries remote metadata inside this inventory
            # session; official NetBox tags are refreshed by dashboard F5.
            self._assessments.clear()
            self._documents.clear()
            self._releases.clear()
            self._projects.clear()
            self._catalogues.clear()
            self._suggestions.clear()
            self._picker_assessments.clear()
        if request.action in ('listing', 'relist', 'catalogue'):
            return self._picker(request, budget, notes)
        core = self._core(selection.netbox, budget)
        partial = core.pending
        if request.action == 'suggest':
            if progress is not None:
                progress('suggestions', 'running', None)
            selection, warnings, partial = self._suggest(selection, budget, assess_plugins=core_ready(core))
            notes.extend(warnings)
            if progress is not None:
                progress('suggestions', 'partial' if partial or budget.failed_attempts else
                         'review' if warnings or budget.diagnostics or not core_ready(core) else 'done', None)
        budget.take(0)
        if progress is not None:
            progress('assessment', 'running', None)
        failures_before = budget.failed_attempts
        diagnostics_before = len(budget.diagnostics)
        rows, overall = self._rows(selection, budget, core)
        paths = ({item.transition.package: item for item in self.review_paths(selection, cancelled=cancelled)}
                 if core_ready(core) else {})
        if paths:
            rows = tuple(replace(row, plugin_path=paths[row.component]) if row.component in paths else row
                         for row in rows)
        pending = overall.pending or any(row.assessment.pending for row in rows)
        partial = partial or pending
        if progress is not None:
            # Missing compatibility declarations are findings, not unfinished work.
            # Keep actual failed retrievals and exhausted lookup budgets distinct.
            incomplete = pending or budget.failed_attempts > failures_before
            findings = (overall.status != 'supported' or any(row.assessment.status != 'supported' for row in rows)
                        or len(budget.diagnostics) > diagnostics_before)
            progress('assessment', 'partial' if incomplete else 'review' if findings else 'done', None)
        if request.action == 'suggest' and not partial:
            # A subsequent explicit suggestion can retry uncertain evidence;
            # only continuations reuse the completed search decisions.
            for name, _ in self.installed.plugins:
                self._suggestions.pop((name, selection.netbox), None)
        notes.extend(budget.diagnostics)
        return TargetSnapshot(request, selection, rows,
                              overall.status,
                              tuple(dict.fromkeys(notes)), partial, tuple(dict.fromkeys(budget.diagnostics)),
                              self._release_availability(notes), self.context.plugin_selection_incomplete, overall)

    def _picker(self, request, budget, notes):
        name = request.component
        selection = request.selection
        current = self.installed.netbox if name is None else dict(self.installed.plugins)[name]
        latest = None
        listing_failed = False
        if name is None:
            versions = (current, *self.netbox_versions)
            latest = self.netbox_versions[0] if self.netbox_versions else None
        else:
            try:
                listing = self._catalogue(name, budget)
                versions = (current, *self._plugin_versions(name, listing)[:-1])
                latest = listing.latest
                notes.extend(listing.warnings)
            except _BudgetExhausted:
                versions = (current,)
                listing_failed = True
                notes.append(UpgradeMessage('Release listing not yet checked', 'listing_unchecked'))
            except (CompatibilityError, OSError, URLError, TimeoutError, ValueError):
                versions = (current,)
                listing_failed = True
                notes.append(UpgradeMessage('Plugin release discovery unavailable', 'plugin_listing_unavailable'))
        if request.action in ('listing', 'relist'):
            rows = tuple(TargetRow(name, current, version, TargetAssessment(
                'unchecked', 'installed' if version == current else 'verified')) for version in versions)
            return TargetCatalogue(request, rows, len(rows), latest, tuple(dict.fromkeys(notes)),
                                   False, listing_failed)
        window = tuple(version for version in versions[request.offset:request.offset + request.limit]
                       if version not in request.skip)
        # Spend the fresh request's budget on the operator's focus first.
        ordered = sorted(window, key=lambda version: version != request.focus)
        assessed = {version: self._picker_row(name, current, version, selection, budget)
                    for version in ordered}
        rows = tuple(assessed[version] for version in window)
        return TargetCatalogue(request, rows, len(versions), latest,
                               tuple(dict.fromkeys(notes)),
                               any(row.assessment.pending for row in rows), listing_failed)

    def _picker_row(self, name, current, version, selection, budget):
        candidate = replace(selection, netbox=version) if name is None else selection
        context = None if name is None else selection.netbox
        key = (name, version, context)
        budget.take(0)
        if name is not None and not core_ready(self._core(selection.netbox, budget)):
            return TargetRow(name, current, version, deferred_plugin(current, version))
        if key in self._picker_assessments:
            self._picker_assessments.move_to_end(key)
            return self._picker_assessments[key]
        failures = budget.failed_attempts
        completed = budget.completed_lookups
        assessment = (self._core(candidate.netbox, budget) if name is None else
                      self._plugin(name, version, selection.netbox, budget))
        retryable = budget.failed_attempts > failures and assessment.availability != 'unavailable'
        progressed = assessment.pending and budget.completed_lookups > completed
        row = TargetRow(name, current, version, assessment, retryable, progressed)
        if not assessment.pending and not retryable:
            self._cache_put(self._picker_assessments, key, row, MAX_PICKER_ASSESSMENTS)
        return row
