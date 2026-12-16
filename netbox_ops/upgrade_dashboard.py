"""Version-target upgrade management; the shared planner owns execution."""
from __future__ import annotations

import curses
from collections import OrderedDict
from concurrent.futures import CancelledError, ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, replace
from pathlib import Path
from queue import SimpleQueue
from threading import Event
from typing import TYPE_CHECKING

from .config import ConfigError, load_config
from .plugin_inventory import PluginInventoryError, configured_plugin_packages, inventory_plugins
from .tui import move_action_focus, move_selection, safe_text, task_marker
from .upgrade_diagnostics import (
    ReleaseCatalogueError, discovery_error_rows, netbox_path_lines, release_catalogue_lines,
)
from .upgrade_discovery import LTREE_PREREQUISITE, UpgradeDiscoveryError, inspect_git_installation
from .upgrade_messages import UpgradeMessage, diagnostic_error_message, render_upgrade_evidence, render_upgrade_message
from .upgrade_plan import NetBoxPathError, NetBoxPathReason, UpgradePlanError
from .upgrade_runtime import LtreeObservation
from .upgrade_targets import (
    MAX_PICKER_ASSESSMENTS, MAX_PICKER_ROWS, TargetAssessment, TargetCatalogue, TargetEvidence, TargetModel,
    TargetRow, TargetSelection, TargetSnapshot, core_ready, deferred_plugin, discover_target_context,
)
from .plugin_upgrade_paths import path_heading, path_importance, path_lines
from .upgrade_ui import make_plan, summary_lines

if TYPE_CHECKING:
    from .config import Configuration
    from .tui import CursesMenu

_ENTER = (10, 13, curses.KEY_ENTER)
_MOVE = (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_HOME, curses.KEY_END,
         curses.KEY_NPAGE, curses.KEY_PPAGE, ord('j'), ord('k'))
_ACTIONS = ('suggest', 'reset', 'validate', 'refresh', 'execute')
_STYLES = {'supported': 'success', 'warning': 'warning', 'conflict': 'failure', 'unchecked': 'muted'}
_MAX_PICKER_CONTINUATIONS = 3


def _calculate_validation(context, operation, target, pins):
    """Keep the same result contract for the dashboard worker and VM harness."""
    try:
        return make_plan(context, operation, target, pins)
    except (UpgradeDiscoveryError, ReleaseCatalogueError, NetBoxPathError) as exc:
        return exc
    except Exception:
        return None


def _validate_with_paths(model, snapshot, selection, operation, target, pins, cancelled):
    plan = _calculate_validation(model.context, operation, target, pins)
    if plan is None or isinstance(plan, Exception):
        return plan
    if (snapshot is not None and snapshot.selection == selection
            and core_ready(snapshot.rows[0].assessment)):
        paths = tuple(row.plugin_path for row in snapshot.rows if row.plugin_path is not None)
    else:
        paths = model.review_paths(selection, cancelled=cancelled)
    return replace(plan, plugin_paths=paths) if paths else plan


def _clip(value, width):
    value = safe_text(value)
    return value if len(value) <= width else value[:max(0, width - 1)] + '…'


@dataclass(frozen=True)
class _ValidationFailure:
    reason: str
    action: str
    target_availability: str | None = None


def _path_stamps(paths, *, required=()):
    """Check local path identity without discovering services or querying Git."""
    stamps = []
    try:
        for path in paths:
            resolved = path.resolve()
            try:
                info = resolved.stat()
            except FileNotFoundError:
                if path in required:
                    return None
                stamps.append((path, resolved, None))
            else:
                stamps.append((path, resolved, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns))
    except (OSError, RuntimeError):
        return None
    return tuple(stamps)


def _session_binding(config_path, installation=None):
    config_path = Path(config_path).absolute()
    if installation is None:
        return _path_stamps((config_path,))
    root, python = installation.root, installation.python
    return _path_stamps((config_path, root, root / '.git' / 'HEAD', python,
                         root / 'netbox' / 'netbox' / 'configuration.py'), required=(root, python))


def _binding_matches(binding, config_path):
    return (binding is not None and binding[0][0] == Path(config_path).absolute()
            and binding == _path_stamps(stamp[0] for stamp in binding))


@dataclass(frozen=True)
class _DiscoverySession:
    epoch: int
    binding: tuple | None
    intent: TargetSelection | None
    cfg: Configuration | None = None
    model: TargetModel | None = None
    snapshot: TargetSnapshot | None = None
    suggested: TargetSelection | None = None
    states: tuple[tuple[str, str], ...] = ()
    screen: str | None = None
    request: str = 'suggest'
    cursor: int = 0
    scroll: int = 0
    stale: bool = False
    interrupted: bool = False
    failed: bool = False


class UpgradeDashboard:
    """UI-thread state and one bounded read-only worker per discovered session."""

    def __init__(self, menu: CursesMenu):
        self.menu = menu
        self.t = menu.t
        self.title = self.t('ut_title')
        self.cfg = None
        self.model = None
        self.snapshot = None
        self.plan = None
        self.plan_selection = None
        self.suggested = None
        self.future = None
        self.cancel = Event()
        self.error = ''
        self.cursor = self.scroll = self.action = 0
        self.actions_focused = False
        self.positions = []
        self._drawn_actions = _ACTIONS
        self._validation_selection = None
        self._validation_failure = None
        self._inventory_valid = True
        self._discovery_action = None
        self._discovery_screen = None
        self._discovery_request = 'suggest'
        self._discovery_error_detail = ''
        self._discovery_result_offset = 0
        self._discovery_result_limit = 0
        self._discovery_result_page = 1
        self._discovery_states = {}
        self._discovery_events = SimpleQueue()
        self._preview_context = None
        self._discovery_diagnostics = []
        self._revalidate_after_pins = False
        self._epoch = menu._upgrade_epoch
        self._binding = None
        self._intent = None
        self._stale = self._interrupted = self._failed = False

    def _mark_stale(self, *, interrupted=False, failed=False):
        self._intent = self.model.selection if self.model is not None else self._intent
        if not _binding_matches(self._binding, self.menu.config_path):
            self._binding = self._intent = None
        self.model = self.cfg = self.snapshot = self.suggested = None
        self._preview_context = None
        self._invalidate_plan()
        self._inventory_valid = False
        self._discovery_screen = None
        self._discovery_states.clear()
        self._discovery_diagnostics.clear()
        self._stale, self._interrupted, self._failed = True, interrupted, failed
        key = ('ut_discovery_interrupted' if interrupted else
               'ut_session_failed' if failed else 'ut_session_stale')
        self.error = self.t(key)

    def _restore_session(self, state):
        self._binding, self._intent = state.binding, state.intent
        if state.stale or state.epoch != self._epoch or not _binding_matches(state.binding, self.menu.config_path):
            self._mark_stale(interrupted=state.interrupted and state.epoch == self._epoch,
                             failed=state.failed and state.epoch == self._epoch)
            return
        self.cfg, self.model, self.snapshot = state.cfg, state.model, state.snapshot
        self.suggested = state.suggested
        self._discovery_states = dict(state.states)
        self._discovery_screen, self._discovery_request = state.screen, state.request
        self.cursor, self.scroll = state.cursor, state.scroll

    def _save_session(self):
        # A future can still be releasing an I/O resource after cancellation.
        # Quarantine it on the menu without transferring its mutable model.
        intent = self.model.selection if self.model is not None else self._intent
        epoch = self.menu._upgrade_epoch
        binding = self._binding if _binding_matches(self._binding, self.menu.config_path) else None
        if self.future is not None and not self.future.done():
            self.menu._upgrade_worker = self.future
        if (binding is None or self.future is not None or self._stale or self._epoch != epoch or self._discovery_diagnostics
                or self.snapshot is None or self.model is None or not self._inventory_valid
                or self.snapshot.selection != self.model.selection):
            return _DiscoverySession(epoch, binding, intent if binding else None, stale=True,
                                     interrupted=self.future is not None or self._interrupted,
                                     failed=self._failed or self._discovery_screen is not None and bool(self.error))
        return _DiscoverySession(
            epoch, self._binding, intent, self.cfg, self.model, self.snapshot, self.suggested,
            tuple(self._discovery_states.items()), self._discovery_screen, self._discovery_request,
            self.cursor, self.scroll,
        )

    def _invalidate_plan(self):
        self.plan = self.plan_selection = None
        self._validation_failure = None

    def _rows(self):
        if not self._inventory_valid or self.model is None:
            assessment = TargetAssessment('unchecked', 'unknown', pending=self.future is not None)
            context = self._preview_context
            if context is None:
                return (TargetRow(None, '?', '?', assessment),)
            return (TargetRow(None, context.installation.version, '?', assessment),
                    *(TargetRow(name, version, '?', deferred_plugin(version, '?'))
                      for name, version in sorted(context.plugins) if isinstance(version, str)))
        selection = self.model.selection
        if self.snapshot is not None and self.snapshot.selection == selection:
            rows = self.snapshot.rows
        else:
            current = dict(self.model.installed.plugins)
            unchecked = TargetAssessment('unchecked', 'unknown', pending=self.future is not None)
            core = self.model.accepted_core or TargetRow(None, self.model.installed.netbox, selection.netbox, unchecked)
            rows = (core, *(TargetRow(name, current[name], version, unchecked if core_ready(core.assessment)
                                      else deferred_plugin(current[name], version)) for name, version in selection.plugins))
        core = rows[0]
        failure = self._validation_failure
        if failure and failure.target_availability and core.target != core.current:
            availability = failure.target_availability
            # A failed lookup supersedes a cached tag finding. Independently
            # observed prerequisite and compatibility blockers still apply.
            blocked = (availability != 'unknown'
                       or any(item.status == 'blocks' for item in core.assessment.evidence)
                       or any(stage.status == 'conflict' for stage in core.assessment.python_stages))
            assessment = replace(core.assessment, status='conflict' if blocked else 'warning',
                                 availability=availability, path_finding=None)
        elif core.assessment.path_finding and self._plan_matches():
            assessment = TargetAssessment('unchecked', 'verified')
        else:
            assessment = core.assessment
        core = replace(core, assessment=assessment)
        if not core_ready(assessment):
            return (core, *(replace(row, assessment=deferred_plugin(row.current, row.target),
                                    plugin_path=None, retryable=False, progressed=False) for row in rows[1:]))
        return (core, *rows[1:])

    def _plan_matches(self):
        if (not self._inventory_valid or self.model is None or self.plan is None
                or not self.model.context.can_validate or self._discovery_diagnostics
                or self.plan_selection != self.model.selection):
            return False
        operation, target, pins = self.model.selection.plan_arguments(self.model.installed)
        return (operation is not None
                and self.plan.current_netbox == self.model.installed.netbox
                and self.plan.target_netbox == (target or self.model.installed.netbox)
                and dict(self.plan.selected_plugins) == pins)

    def _actions(self):
        contextual = (('pins',) if self._correctable_pins() else ())
        if self._ltree_action_review() is not None:
            contextual += ('ltree',)
        return (*_ACTIONS[:-1], *contextual, _ACTIONS[-1])

    def _enabled(self, action):
        if self.future is not None or self.menu._upgrade_worker is not None:
            return False
        if self.model is None or not self._inventory_valid:
            return action == 'refresh'
        if action == 'execute':
            return self._plan_matches() and self.plan.can_execute
        if action == 'pins':
            return bool(self._correctable_pins())
        if action == 'ltree':
            return self._ltree_action_review() is not None
        if action == 'validate':
            return (self.model.context.can_validate and not self._discovery_diagnostics
                    and self.model.selection != self.model.installed)
        return True

    def _discover(self, pool, action='assess'):
        """Start read-only inventory discovery in the dedicated progress view."""
        self._invalidate_plan()
        if self._binding is not None and not _binding_matches(self._binding, self.menu.config_path):
            self._mark_stale()
        self.snapshot = self.suggested = None
        self._inventory_valid = False
        self._preview_context = None
        self.error = ''
        self._stale = self._interrupted = self._failed = False
        self._epoch = self.menu._upgrade_epoch
        config_path = self.menu.config_path
        config_binding = _session_binding(config_path)
        if config_binding is None:
            self._mark_stale()
            return
        self._discovery_action = action
        self._discovery_screen = 'full'
        self._discovery_request = action
        self._discovery_error_detail = ''
        self._discovery_diagnostics = []
        self._discovery_result_offset = 0
        self._discovery_states = {'inventory': 'pending', 'releases': 'pending',
                                  'suggestions': 'pending' if action == 'suggest' else 'not_applicable',
                                  'assessment': 'pending'}
        self._discovery_events = SimpleQueue()

        def worker():
            try:
                cfg = load_config(config_path)
            except (ConfigError, OSError):
                raise UpgradeDiscoveryError('Cannot load upgrade configuration', reason='operator_config') from None
            inventory_seen = False
            observed_binding = None

            def progress(task, state, context):
                nonlocal inventory_seen, observed_binding
                if task == 'inventory' and context is not None:
                    inventory_seen = True
                    observed_binding = _session_binding(config_path, context.installation)
                self._discovery_event(task, state, context)

            context = discover_target_context(cfg, progress=progress, cancelled=self.cancel.is_set)
            if not inventory_seen:
                observed_binding = _session_binding(config_path, context.installation)
            if observed_binding is not None and observed_binding[:1] != config_binding:
                observed_binding = None
            return cfg, context, observed_binding

        self.future = pool.submit(copy_context().run, worker)

    def _discovery_event(self, task, state, context):
        # Only the UI thread consumes these events or updates the model.
        self._discovery_events.put((task, state, context))

    def _drain_discovery(self):
        while not self._discovery_events.empty():
            task, state, context = self._discovery_events.get_nowait()
            self._discovery_states[task] = state
            if context is not None:
                self._preview_context = context

    def _start(self, pool, action):
        self._invalidate_plan()
        self.snapshot = None
        self.error = ''
        request = self.model.request(action)
        self._discovery_error_detail = ''
        self._discovery_result_offset = 0
        if action == 'suggest' and self._discovery_screen is None:
            self._discovery_screen = 'suggest'
            self._discovery_request = action
        if not self._discovery_states:
            self._discovery_states = {'suggestions': 'pending' if action == 'suggest' else 'not_applicable',
                                      'assessment': 'pending'}
        else:
            self._discovery_states.update(suggestions='pending' if action == 'suggest' else 'not_applicable',
                                          assessment='pending')
        self.future = pool.submit(copy_context().run, self.model.evaluate, request,
                                  cancelled=self.cancel.is_set, progress=self._discovery_event)

    def _poll(self, pool=None):
        self._drain_discovery()
        while self.future is not None and self.future.done():
            future, self.future = self.future, None
            discovering = self._discovery_action is not None
            if self._validation_selection is not None:
                selection, self._validation_selection = self._validation_selection, None
                try:
                    result = future.result()
                except Exception:
                    result = None
                self._accept_validation(result, selection)
                continue
            try:
                result = future.result()
                self._drain_discovery()
                if discovering:
                    cfg, context, observed_binding = result
                    action, self._discovery_action = self._discovery_action, None
                    if not _binding_matches(observed_binding, self.menu.config_path):
                        self._mark_stale()
                        continue
                    if self._binding is not None and self._binding != observed_binding:
                        self._binding = None
                        self._mark_stale()
                        continue
                    self.cfg = cfg
                    self._discovery_states.update(
                        inventory=context.inventory_state,
                        releases='done' if context.tags else 'failed')
                    if self._binding == observed_binding and self.model is not None:
                        self.model = self.model.refreshed(context)
                    elif self._binding == observed_binding and self._intent is not None:
                        self.model = TargetModel(context, previous=self._intent, runtime_changed=True)
                    else:
                        self.model = TargetModel(context)
                    self._binding = observed_binding
                    self._intent = None
                    self._inventory_valid = True
                    self._preview_context = None
                    self.cursor = min(self.cursor, len(self.model.installed.plugins))
                    self._start(pool, action)
                elif self._binding is not None and not _binding_matches(self._binding, self.menu.config_path):
                    self._mark_stale()
                elif isinstance(result, TargetSnapshot) and self.model.accept(result):
                    self.snapshot = result
                    if result.request.action == 'suggest':
                        self.suggested = result.selection
                    if result.partial and all(state != 'partial' for state in self._discovery_states.values()):
                        self._discovery_states['assessment'] = 'partial'
                    if (not result.partial
                            and not (self._discovery_screen == 'full' and result.request.action == 'suggest')
                            and all(state in ('done', 'not_applicable')
                                    for state in self._discovery_states.values())):
                        self._discovery_states.clear()
                        self._discovery_screen = None
                else:
                    # Never report a rejected/stale request as completed discovery.
                    self.error = self.t('upgrade_discovery_error')
                    for task in ('suggestions', 'assessment'):
                        if self._discovery_states.get(task) != 'not_applicable':
                            self._discovery_states[task] = 'not_run'
            except CancelledError:
                self._discovery_action = None
                self.error = self.t('upgrade_discovery_error')
                self._discovery_error_detail = self.t('ut_discovery_interrupted')
                for task, state in self._discovery_states.items():
                    if state in ('running', 'pending'):
                        self._discovery_states[task] = 'not_run'
            except Exception as exc:
                self._discovery_action = None
                self.error = self.t('upgrade_discovery_error')
                # Expose known discovery diagnostics, not arbitrary exception
                # representations that could contain configuration values.
                if isinstance(exc, UpgradeDiscoveryError):
                    self._discovery_diagnostics = discovery_error_rows(exc, self.t)
                    self._discovery_error_detail = self._discovery_diagnostics[0][0]
                running = [task for task, state in self._discovery_states.items() if state == 'running']
                for task in running or ['inventory' if discovering else 'assessment']:
                    self._discovery_states[task] = ('partial' if task == 'inventory'
                                                      and isinstance(exc, UpgradeDiscoveryError)
                                                      and exc.version is not None else 'failed')
                for task, state in self._discovery_states.items():
                    if state == 'pending':
                        self._discovery_states[task] = 'not_run'

    def _status(self, assessment):
        if assessment.deferred:
            return '-'
        if assessment.pending and assessment.status == 'supported':
            return self.t('ut_checking' if self.future is not None else 'ut_unchecked')
        if assessment.status == 'unchecked' and self.future is not None:
            return self.t('ut_checking')
        return self.t('ut_' + assessment.status)

    def _no_changes(self):
        return (self._inventory_valid and self.model is not None
                and self.model.selection == self.model.installed)

    def _row_status(self, row):
        """Use neutral Unchanged only for a current, supported baseline."""
        assessment = row.assessment
        if assessment.pending and assessment.status == 'supported':
            return self._status(assessment), 'muted'
        neutral = (self._inventory_valid and self.model is not None and self.future is None
                   and self.snapshot is not None and self.snapshot.selection == self.model.selection
                   and self.model.selection.netbox == self.model.installed.netbox
                   and not self.model.runtime_changed and row.current == row.target and row.current != '?'
                   and assessment.status == 'supported'
                   and not any(item.status in ('blocks', 'warns', 'unknown') for item in assessment.evidence)
                   and all(item.status == 'ok' for _, item in assessment.prerequisites))
        if neutral:
            return self.t('ut_unchanged'), 'muted'
        return self._status(assessment), _STYLES[assessment.status]

    def _discovery_incomplete(self):
        return bool(self._discovery_states and any(
            state not in ('done', 'review', 'not_applicable') for state in self._discovery_states.values()))

    def _name(self, component):
        return component or 'NetBox'

    def _row_text(self, values, widths):
        return ' '.join(_clip(value, width).ljust(width) for value, width in zip(values, widths))

    def _readiness(self):
        if self._validation_selection is not None:
            return self.t('ut_validating'), 'title'
        if self.model is not None and self._inventory_valid:
            path = self._rows()[0].assessment.path_finding
            if (not self.model.context.can_validate or self._discovery_diagnostics
                    or self._validation_failure or path):
                return self.t('upgrade_plan_status', status=self.t('upgrade_status_blocked')), 'failure'
            if self._no_changes():
                return self.t('ut_no_changes'), 'muted'
            if self._plan_matches():
                status = self.plan.status
                if not self.plan.can_execute:
                    status = 'blocked'
                return (self.t('upgrade_plan_status', status=self.t('upgrade_status_' + status)),
                        {'ready': 'success', 'blocked': 'failure', 'needs_confirmation': 'warning'}[status])
        return self.t('upgrade_plan_status', status=self.t('upgrade_status_not_checked')), 'muted'

    def _catalogue_lines(self, *, action='refresh'):
        if self._plan_matches() and self.plan.current_netbox != self.plan.target_netbox:
            return []
        context = self.model.context if self._inventory_valid and self.model is not None else self._preview_context
        if context is not None and context.release_failure is not None:
            reason, guidance = release_catalogue_lines(context.release_failure, self.t, action=action)
            return [(reason, 'warning'), (guidance, 'muted')]
        return []

    def _plan_diagnostic(self, rows):
        failure = self._validation_failure
        path = rows[0].assessment.path_finding
        if failure:
            return [(failure.reason, 'failure'), (failure.action, 'muted')]
        if path and not self._plan_matches():
            reason, action = netbox_path_lines(path, self.t)
            return [(reason, 'failure'), (action, 'muted')]
        return []

    def _python_stage_line(self, stage, *, compact=False):
        status = stage.feasibility.status
        suffix = '_short' if compact and status in ('installed', 'alternative') else ''
        return (self.t('ut_python_stage_' + status + suffix, stage=stage.netbox,
                       installed=stage.installed, witness=stage.feasibility.witness),
                _STYLES[stage.status])

    def _python_stage_finding(self, stages):
        return next((stage for status in ('disjoint', 'alternative', 'limit', 'unknown', 'unreviewed')
                     for stage in stages if stage.feasibility.status == status), None)

    def _python_next(self, stage):
        status = stage.feasibility.status
        action = status if status in ('disjoint', 'alternative', 'limit') else 'unknown'
        return self.t('ut_python_next_' + action), 'muted'

    def _message(self, value):
        return render_upgrade_message(value, self.t)

    def _evidence_text(self, item, *, include_source=True):
        return render_upgrade_evidence(item.source, item.detail, self.t, include_source=include_source)

    def _report_target(self, row):
        status, style = self._row_status(row)
        return f'[{status}]  {self._name(row.component)}  {row.current} → {row.target}', 'status_' + style

    def _report_check(self, stage, item, *, local=False):
        status = self.t('ut_check_' + item.status)
        style = {'ok': 'success', 'blocked': 'failure', 'unknown': 'warning'}[item.status]
        required = self._message(item.required)
        if local:
            # The status belongs to the application check, never the nearby local version.
            return f'  [{status}]  NetBox {stage} · {required}', 'status_' + style
        name = self._message(item.name)
        return f'[{status}]  {name}  {item.installed or "?"} / {required}  ·  NetBox {stage}', 'status_' + style

    def _plan_lines(self):
        t = self.t
        if not self._plan_matches():
            inventory = self._inventory_lines(modal=True, include_local=not self._local_context(self._rows()[0]))
            return self._overview_lines(inventory=inventory)
        lines = [self._readiness()]
        plan = self.plan
        if plan.blockers or plan.warnings:
            lines.append((t('ut_required_actions'), 'section'))
            lines.extend((self._message(blocker), 'failure') for blocker in dict.fromkeys(plan.blockers))
            if self._correctable_pins():
                lines.append((t('ut_pin_review_from_plan'), 'warning'))
            if self._ltree_action_review() is not None:
                lines.append((t('ut_ltree_review_from_plan'), 'title'))
        for review in plan.dependency_reviews:
            for item in review.local_diagnostics:
                lines.append((t('upgrade_local_diagnostic', name=item.name, declared=item.declaration,
                                installed=item.installed or '?', stage=item.stage,
                                reason=t('upgrade_local_' + item.reason),
                                action=t('upgrade_local_action_' + item.action.replace('-', '_'))), 'failure'))
        lines.extend((self._message(warning), 'warning') for warning in dict.fromkeys(plan.warnings))
        lines.extend((self._message(detail), 'muted') for detail in plan.migration_environment_details)
        lines.append((t('ut_validation'), 'section'))
        reviews = {review.version: review for review in plan.dependency_reviews}
        for stage in plan.stages:
            review = reviews.get(stage.netbox_version)
            status = review.resolution.status if review else 'not-run'
            if review and status == 'passed' and not review.resolution.checked_core:
                status = 'unknown'
            lines.append((t('upgrade_dependency_status', version=stage.netbox_version,
                            status=t('upgrade_dependency_' + status)),
                          {'passed': 'success', 'blocked': 'failure', 'unknown': 'warning'}.get(status, 'muted')))
            for item in stage.prerequisites:
                if item.name == LTREE_PREREQUISITE and review and review.ltree != 'not-required':
                    continue  # Actual extension evidence below replaces the placeholder.
                lines.append(self._report_check(stage.netbox_version, item))
            if review and review.ltree != 'not-required':
                lines.append((t('upgrade_ltree_status', status=t('upgrade_ltree_' + review.ltree)),
                              'success' if review.ltree == 'installed' else 'warning'))
        return lines

    def _inventory_lines(self, *, modal=False, include_local=True, guidance=True):
        if self._discovery_diagnostics:
            lines = list(self._discovery_diagnostics)
        elif self._inventory_valid and self.model is not None:
            lines = self.model.context.diagnostic_rows(self.t, include_local=include_local, guidance=guidance)
        else:
            return []
        if modal:
            refresh = self.t('upgrade_worktree_refresh')
            lines = [(self.t('ut_refresh_after') if text == refresh else text, style) for text, style in lines]
        if (include_local and not self._discovery_diagnostics and self.model.context.can_observe_local_services
                and self.snapshot is not None and self.snapshot.selection == self.model.selection and self.snapshot.rows):
            ltree = self.snapshot.rows[0].assessment.ltree
            if ltree is not None:
                lines.extend((self._message(detail), '' if isinstance(detail, LtreeObservation) else 'warning')
                             for detail in ltree.details)
                lines.append((self.t('upgrade_msg_extension_worktree_unknown'), 'warning'))
        return lines

    def _local_observations(self, core):
        """Keep local evidence separate from versions checked through NetBox."""
        context = self._local_context(core)
        if not context or self._discovery_diagnostics:
            return {}
        observations = {key: [line] for key, line in context.local_service_rows(self.t).items()}
        if core.assessment.ltree:
            observations[LTREE_PREREQUISITE.key] = [
                (self._message(detail), '' if isinstance(detail, LtreeObservation) else 'warning')
                for detail in core.assessment.ltree.details]
        return observations

    def _local_report(self, core, observations, *, technical=False):
        t = self.t
        if not observations:
            return []
        lines = [(t('ut_technical_checks' if technical else 'ut_local_requirements'), 'section'),
                 (t('ut_local_scope' if core.assessment.ltree else 'upgrade_inventory_servers_worktree'), 'warning')]
        if technical:
            lines.append((t('ut_source_limits'), 'muted'))
        context = self.model.context
        backup_checks = dict(core.assessment.backup_postgres_checks)
        for key, facts in observations.items():
            checks = {stage: item for stage, item in core.assessment.prerequisites
                      if getattr(item.name, 'key', None) == key}
            scoped_checks = backup_checks if key == 'prerequisite_postgres' else {}
            if not checks:
                lines.extend((f'• {text}', style) for text, style in facts)
            else:
                lines.append((f'• {self._message(next(iter(checks.values())).name)}', ''))
                if key == 'prerequisite_postgres' and context.backup_postgres:
                    facts = [(t('ut_backup_version', version=context.backup_postgres), '')]
                elif key == 'prerequisite_redis' and context.redis_binary:
                    facts = [(t('ut_binary_version', version=context.redis_binary), '')]
                lines.extend((f'  {text}', style) for text, style in facts)
            for stage in dict.fromkeys((*scoped_checks, *checks)):
                if item := checks.get(stage):
                    lines.append(self._report_check(stage, item, local=True))
                if status := scoped_checks.get(stage):
                    label = t('ut_backup_version_' + status)
                    style = {'ok': 'success', 'blocked': 'warning', 'unknown': 'muted'}[status]
                    scope = t('ut_backup_version_scope')
                    if item is None:
                        scope += f' · NetBox {stage}'
                    lines.append((f'    [{label}] {scope}', 'status_' + style))
        return lines

    def _overview_lines(self, *, inventory=()):
        """Always expose overall readiness before allocating space to evidence."""
        t = self.t
        lines = [self._readiness()]
        if inventory:
            lines.extend([(t('ut_required_actions'), 'section'), *inventory])
        if diagnostic := self._plan_diagnostic(self._rows()):
            lines.extend(diagnostic)
        elif self.error:
            if self._discovery_incomplete() and self.error == t('upgrade_discovery_error'):
                lines.append((t('ut_discovery_failed_retry'), 'failure'))
            else:
                lines.append((self.error, 'failure'))
        elif self._plan_matches():
            plan = self.plan
            if plan.blockers:
                lines.append((self._message(plan.blockers[0]), 'failure'))
            elif plan.warnings:
                lines.append((self._message(plan.warnings[0]), 'warning'))
            elif plan.can_execute:
                lines.append((t('ut_review_next'), 'muted'))
            if self._correctable_pins():
                lines.append((t('ut_pin_review_from_plan'), 'warning'))
        elif self.snapshot is not None and self.model is not None and self.snapshot.selection == self.model.selection:
            status = self.snapshot.status
            preliminary = (t('ut_preliminary_status', status=t('ut_' + status)), _STYLES[status])
            no_changes = self._no_changes()
            stages = self.snapshot.overall.python_stages
            stage_finding = self._python_stage_finding(stages)
            aggregate = replace(self.snapshot.rows[0], assessment=self.snapshot.overall)
            for row in (*self.snapshot.rows, aggregate):
                reasons = [e for e in row.assessment.evidence if e.status == 'blocks']
                if reasons:
                    name = t('ut_plan') if row is aggregate else self._name(row.component)
                    lines.extend(self._finding_lines(row, reasons[0], include_source=row is aggregate,
                                                     prefix=f'{name}: '))
                    break
            else:
                material = next((row for row in self.snapshot.rows
                                 if self._row_status(row)[1] in ('warning', 'failure')), None)
                if no_changes and material is not None:
                    lines.append((f'{self._name(material.component)}: {self._row_status(material)[0]}',
                                  self._row_status(material)[1]))
                elif self.snapshot.warnings and not no_changes:
                    lines.append((self._message(self.snapshot.warnings[0]), 'warning'))
                elif self.snapshot.overall.status == 'warning' and not self._local_context(aggregate):
                    if reason := self._primary_reason(aggregate):
                        lines.append(reason)
            # The operator report already lists the observed Python version
            # and range. E retains the full stage assessment.
            if stage_finding or not self._local_context(aggregate):
                lines.extend(self._python_stage_line(stage) for stage in stages)
            if stage_finding:
                lines.append(self._python_next(stage_finding))
            if self._discovery_incomplete() or self.snapshot.partial:
                lines.append((t('ut_discovery_incomplete_retry'), 'warning'))
            if not no_changes:
                lines.insert(1, preliminary)
            if self._enabled('validate') and stage_finding is None:
                lines.append((t('ut_validate_next'), 'muted'))
        elif self._discovery_incomplete() and self.future is None:
            lines.append((t('ut_discovery_incomplete_retry'), 'warning'))
        elif self._enabled('validate'):
            lines.append((t('ut_validate_next'), 'muted'))
        if not self._validation_failure:
            lines.extend(self._catalogue_lines())
        return lines

    @staticmethod
    def _evidence_kind(item):
        return item.kind if isinstance(item, TargetEvidence) else None

    def _ltree_missing(self, row, item):
        return (self._evidence_kind(item) == LTREE_PREREQUISITE and item.status == 'blocks'
                and row.assessment.ltree is not None and row.assessment.ltree.status == 'missing')

    def _finding_lines(self, row, item, *, prefix='', discovery=False, picker=False, include_source=True):
        if self._ltree_missing(row, item):
            version = row.assessment.ltree.server_version
            label = self.t('ut_ltree_missing_version' if version else 'ut_ltree_missing',
                           stage=item.stage, version=version)
            action = self.t('ut_ltree_after_continue' if discovery else
                            'ut_ltree_picker_action' if picker else 'ut_ltree_after_repair')
            server_major = row.assessment.ltree.server_version_num // 10000 if version is not None else None
            guidance = self.t('ut_ltree_provider_hint' if not picker and server_major == 16
                              else 'ut_ltree_provider_fallback')
            return [(f'{label} {guidance} {action}', 'failure')]
        style = {'blocks': 'failure', 'warns': 'warning', 'unknown': 'warning'}.get(item.status, 'muted')
        if (self._evidence_kind(item) == LTREE_PREREQUISITE and item.status == 'unknown'
                and any(self._evidence_kind(other) == 'ltree_diagnostic' for other in row.assessment.evidence)):
            return []
        if self._evidence_kind(item) == 'ltree_diagnostic':
            detail = item.detail
            probe_failed = False
            if isinstance(detail, UpgradeMessage) and detail.key == 'prefix':
                parts = dict(detail.params)
                message, context = parts['message'], parts['prefix']
                probe_failed = getattr(message, 'key', None) == 'probe_database_failed'
                if getattr(message, 'key', None) in ('probe_missing_variable', 'probe_authentication'):
                    return [(self._message(detail), style)]
                if probe_failed and not include_source:
                    role = dict(context.params).get('context') if isinstance(context, UpgradeMessage) else None
                    key = ('ut_ltree_migration_probe_short' if getattr(role, 'key', None) == 'probe_migration'
                           else 'ut_ltree_probe_failed_short')
                    return [(self.t(key), style)]
            lines = [(self.t('ut_ltree_diagnostic', stage=row.target, detail=self._message(detail)), style)]
            if probe_failed:
                lines.append((self.t('ut_ltree_check_dba'), 'muted'))
            return lines
        if self._evidence_kind(item) == 'ltree_observation':
            style = 'muted'
        # Observed prerequisites already include their exact stage prefix.
        if isinstance(item, TargetEvidence) and item.stage is not None:
            prefix, include_source = '', True
        return [(prefix + self._evidence_text(item, include_source=include_source), style)]

    def _report_finding(self, row, item):
        lines = self._finding_lines(row, item)
        # Keep specialised guidance and scoped diagnostics intact.
        if (lines and isinstance(item, TargetEvidence) and item.stage is not None
                and getattr(item.detail, 'key', None) == 'prerequisite_observation'
                and not self._ltree_missing(row, item)):
            return [(f'• {self._message(item.source)}', ''),
                    ('  ' + self._message(item.detail), lines[0][1])]
        return lines

    def _path_diagnostic(self, finding, *, discovery=False, picker=False):
        reason, action = netbox_path_lines(finding, self.t)
        if finding.reason is NetBoxPathReason.TARGET_MISSING:
            if discovery:
                action = self.t('ut_discovery_target_action')
            elif picker:
                action = self.t('ut_picker_target_action')
        return reason, action

    def _component_lines(self, row, *, discovery=False, picker=False, report=False):
        header = [self._report_target(row)] if report else [
            (self._name(row.component), ''),
            (f'{self.t("ut_col_current")}: {row.current}', 'muted'),
            (f'{self.t("ut_col_target")}: {row.target}', 'muted'),
            (self._status(row.assessment), _STYLES[row.assessment.status])]
        if row.assessment.deferred:
            return [*header, (self.t('ut_plugin_deferred'), 'muted')]
        stages = row.assessment.python_stages
        finding = self._python_stage_finding(stages)
        actions = [self._python_next(finding)] if finding else []
        path = row.assessment.path_finding
        if path:
            reason, action = self._path_diagnostic(path, discovery=discovery, picker=picker)
            actions.extend([(reason, 'failure'), (action, 'muted')])
        return [*header,
                *([(path_heading(row.plugin_path, self.t), 'warning')] if row.plugin_path and not report else []),
                *(self._python_stage_line(stage) for stage in stages),
                *actions,
                *([(self.t('ut_prerequisites_short'), 'section')]
                  if row.assessment.prerequisites and row.assessment.evidence else []),
                *(line for item in row.assessment.evidence
                  for line in (self._report_finding(row, item) if report else
                               self._finding_lines(row, item, discovery=discovery, picker=picker))),
                *self._ltree_provider_lines(row)]

    def _ltree_provider_lines(self, row):
        ltree = row.assessment.ltree
        if ltree is not None and ltree.status == 'missing' and ltree.server_version_num is not None:
            if ltree.server_version_num // 10000 == 16:
                return [(self.t('ut_ltree_provider_examples'), 'muted')]
        return []

    def _primary_reason(self, row, *, include_source=True, include_component=False):
        """Prefer confirmed conflicts, then observed uncertainty, over generic status."""
        if path := row.assessment.path_finding:
            return netbox_path_lines(path, self.t)[0], 'failure'
        evidence = row.assessment.evidence
        for status in ('blocks', 'unknown', 'warns'):
            for item in evidence:
                if item.status == status and self._evidence_kind(item) != 'ltree_observation':
                    prefix = f'{self._name(row.component)}: ' if include_component else ''
                    if lines := self._finding_lines(row, item, prefix=prefix, include_source=include_source):
                        return lines[0]
        return None

    def _local_context(self, row):
        if (row.component is None and self._inventory_valid and self.model is not None
                and self.model.context.can_observe_local_services and self.snapshot is not None
                and self.snapshot.selection == self.model.selection and not self._plan_matches()):
            return self.model.context
        return None

    def _compact_component_lines(self, row, width):
        t = self.t
        name = self._name(row.component)
        version = row.current if row.current == row.target else f'{row.current} → {row.target}'
        state, style = self._row_status(row)
        result = [(f'{name}  {version}', ''), (state, style)]
        if row.assessment.deferred:
            result.append((t('ut_plugin_deferred'), 'muted'))
        if row.plugin_path is not None:
            result.append((path_heading(row.plugin_path, t), 'warning'))
        stage_finding = self._python_stage_finding(row.assessment.python_stages)
        reason = self._primary_reason(row) if style in ('warning', 'failure') else None
        local = self._local_context(row)
        if stage_finding and (stage_finding.status == 'conflict' or not reason or reason[1] != 'failure'):
            result.append(self._python_stage_line(stage_finding))
        elif reason and (not local or reason[1] == 'failure'):
            result.append(reason)
        checks = row.assessment.prerequisites
        # Exact validated prerequisites replace preliminary runtime checks only
        # for a matching plan. Preliminary ltree evidence is read-only and
        # cannot authorize a contextual action.
        if row.component is None and self._plan_matches():
            checks = tuple((stage.netbox_version, item) for stage in self.plan.stages
                           for item in stage.prerequisites) or checks
        validated_ltree = ({review.version: review.ltree for review in self.plan.dependency_reviews
                            if review.ltree != 'not-required'}
                           if row.component is None and self._plan_matches() else {})
        if checks or validated_ltree:
            if not local:
                result.append(('', ''))
            result.append((t('ut_prerequisites_short'), 'section'))
            if local:
                result.append((t('ut_scope' if row.assessment.ltree else 'ut_connections'), 'warning'))
            multiple = len({stage for stage, _ in checks}) > 1
            entries = []
            for stage, item in checks:
                if item.name == LTREE_PREREQUISITE:
                    if stage in validated_ltree:
                        continue  # Render actual validation evidence, not the placeholder.
                    observed = row.assessment.ltree
                    value = t('upgrade_ltree_' + (observed.status if observed else 'unknown'))
                    check = ('required' if observed and observed.status == 'available' and item.status != 'blocked'
                             else item.status)
                    name = 'ltree'
                else:
                    name, value, check = self._message(item.name), f'{item.installed or "?"} / {self._message(item.required)}', item.status
                    if local and item.installed is None:
                        key = getattr(item.name, 'key', None)
                        if key == 'prerequisite_postgres' and local.backup_postgres:
                            value = f"{self._message(item.required)} · " + t('ut_backup_version', version=local.backup_postgres)
                        elif key == 'prerequisite_redis' and local.redis_binary:
                            value = f"{self._message(item.required)} · " + t('ut_binary_version', version=local.redis_binary)
                entries.append((f'{stage}: {name}' if multiple else name, value, check))
            for stage, observed in validated_ltree.items():
                label = f'{stage}: ltree' if multiple else 'ltree'
                status = ('ok' if observed == 'installed' else 'unknown' if observed == 'unknown' else
                          'required' if observed == 'available' and stage != self.plan.current_netbox else 'blocked')
                entries.append((label, t('upgrade_ltree_' + observed), status))
            name_width = min(max((len(name) for name, _, _ in entries), default=0), max(8, width // 3))
            status_width = max(len(t('ut_check_' + state)) for state in ('ok', 'blocked', 'unknown', 'required'))
            for label, value, check in entries:
                # Render the status separately from neutral names/values.
                prefix = f'● {t("ut_check_" + check):<{status_width}}  '
                content = f'{label:<{name_width}}  {value}'
                available = max(1, width - len(prefix))
                for index, part in enumerate(self.menu._backup_wrap(content, available)):
                    result.append((prefix + part, 'check_' + check) if index == 0 else
                                  (' ' * len(prefix) + part, ''))
            if local and row.assessment.ltree:
                result.extend((self._message(detail), '') for detail in row.assessment.ltree.details)
        if self.future is None:
            result.append((t('ut_evidence_hint'), 'muted'))
        return result

    def _material_plan_path(self):
        advisory = max(self.plan.plugin_paths, key=path_importance, default=None)
        return advisory if advisory is not None and path_importance(advisory) else None

    def _summary_lines(self, rows, *, compact=False):
        """Stable global readiness, actual primary reason and next action."""
        t = self.t
        lines = [self._readiness()]
        reason = None
        next_step = None
        affected_count = 0
        path_notice = None
        diagnostic = self._plan_diagnostic(rows) if self.future is None else []
        if not diagnostic and self.future is None and not self._plan_matches() and not self._inventory_lines():
            diagnostic = self._catalogue_lines()
        if diagnostic:
            lines.extend(diagnostic)
            if not compact:
                lines.append((t('ut_plan_review_hint'), 'muted'))
            return lines
        if self.future is not None:
            if self._validation_selection is None:
                reason = (t('ut_checking'), 'title')
        elif self.error:
            reason = (self._discovery_error_detail or self.error, 'failure')
            if self._stale:
                next_step = (t('ut_worker_finishing' if self.menu._upgrade_worker is not None
                               else 'ut_key_refresh'), 'muted')
            else:
                next_step = (t('ut_discovery_retry'), 'muted')
        elif inventory_lines := self._inventory_lines():
            reason = inventory_lines[0]
            if compact and self._inventory_valid and self.model and self.model.context.worktree_blockers:
                reason = (t('ut_git_review'), 'failure')
            refresh = t('ut_key_refresh')
            next_step = (f"{t('ut_details_key')} / {refresh}" if compact else refresh, 'muted')
        elif self._plan_matches():
            if advisory := self._material_plan_path():
                path_notice = (path_heading(advisory, t, compact=compact), 'warning')
            if self.plan.blockers:
                reason = (self._message(self.plan.blockers[0]), 'failure')
            elif self.plan.warnings:
                reason = (self._message(self.plan.warnings[0]), 'warning')
            if self._correctable_pins():
                next_step = (t('ut_pin_review_from_plan'), 'warning')
            elif self._ltree_action_review() is not None:
                next_step = (t('ut_ltree_review_from_plan'), 'title')
            elif self.plan.can_execute:
                next_step = (t('ut_review_next'), 'muted')
            else:
                next_step = (t('ut_plan_review_hint'), 'muted')
            if compact and reason is None:
                reason = path_notice
        elif self.snapshot is not None and self.model is not None and self.snapshot.selection == self.model.selection:
            affected = [row for row in rows if self._row_status(row)[1] in ('failure', 'warning')]
            affected_count = len(affected)
            # Prefer specific plugin reasons over duplicate aggregated core evidence.
            affected.sort(key=lambda row: (self._row_status(row)[1] != 'failure', row.component is None))
            for row in affected:
                detail = self._primary_reason(row, include_source=False, include_component=True)
                if detail:
                    reason = detail
                    if detail[0] in (t('ut_ltree_migration_probe_short'), t('ut_ltree_probe_failed_short')):
                        next_step = (t('ut_ltree_review_dba'), 'muted')
                    break
            aggregate = replace(rows[0], assessment=self.snapshot.overall)
            aggregate_reason = self._primary_reason(aggregate, include_source=True)
            if aggregate_reason and (reason is None or
                                     aggregate_reason[1] == 'failure' and reason[1] != 'failure'):
                reason = (f'{t("ut_plan")}: {aggregate_reason[0]}', aggregate_reason[1])
            stages = self.snapshot.overall.python_stages
            stage_finding = self._python_stage_finding(stages)
            if stage_finding and (stage_finding.status == 'conflict' or not reason or reason[1] != 'failure'):
                reason = self._python_stage_line(stage_finding, compact=compact)
                next_step = self._python_next(stage_finding)
            if reason is None and self.snapshot.retrieval_diagnostics:
                reason = (self._message(self.snapshot.retrieval_diagnostics[0]), 'warning')
            if reason is None and self.snapshot.warnings and (not self._no_changes() or self._discovery_incomplete()):
                reason = (self._message(self.snapshot.warnings[0]), 'warning')
            if reason is None and affected:
                reason = (f'{self._name(affected[0].component)}: {t("ut_discovery_reason_unavailable")}',
                          self._row_status(affected[0])[1])
            advisory = rows[min(self.cursor, len(rows) - 1)].plugin_path or next(
                (row.plugin_path for row in rows if row.plugin_path is not None), None)
            if advisory is not None:
                path_notice = (path_heading(advisory, t, compact=compact), 'warning')
            if compact and reason is None:
                reason = path_notice
            if reason is None and stages:
                reason = self._python_stage_line(stages[-1], compact=compact)
            if next_step is None and (self._discovery_incomplete() or self.snapshot.partial):
                next_step = (t('ut_discovery_retry'), 'muted')
        if next_step is None and self._discovery_incomplete() and self.future is None:
            next_step = (t('ut_discovery_retry'), 'muted')
        if next_step is None and self._enabled('validate') and not self._plan_matches():
            next_step = (t('ut_validate_next'), 'muted')
        if compact:
            return lines + [item for item in (reason, next_step) if item]
        if self._inventory_valid and self.model is not None:
            core = sum(row.component is None and row.target != row.current and row.target != '?' for row in rows)
            plugins = sum(row.component is not None and row.target != row.current and row.target != '?' for row in rows)
            lines.append((t('ut_change_summary', core=core, plugins=plugins), ''))
        if affected_count:
            lines.append((t('ut_affected_summary', count=affected_count), 'warning'))
        if reason:
            lines.extend([('', ''), reason])
        if path_notice:
            lines.append(path_notice)
        if next_step:
            lines.extend([('', ''), next_step])
        hint = (t('ut_plan_review_hint'), 'muted')
        if self.future is None and hint not in lines:
            lines.append(hint)
        return lines

    def _fit_detail_lines(self, lines, width, height, hint):
        """Wrap details, retaining an explicit route to full evidence if clipped."""
        wrapped = [(part, style if index == 0 or not style.startswith('check_') else '')
                   for line, style in lines for index, part in
                   enumerate(self.menu._backup_wrap(line, width))]
        if len(wrapped) <= height:
            return wrapped
        if height < 2 or not hint:
            return wrapped[:height]
        return wrapped[:height - 1] + [(_clip(hint, width), 'muted')]

    def _draw_detail_lines(self, y, x, lines):
        for index, (line, style) in enumerate(lines):
            if style.startswith('check_'):
                status = style.removeprefix('check_')
                self.menu._put(y + index, x, line)
                self.menu._put(y + index, x, '● ' + self.t('ut_check_' + status),
                               {'ok': 'success', 'blocked': 'failure', 'unknown': 'warning', 'required': 'warning'}[status])
            else:
                self.menu._put(y + index, x, line, style)

    def _path_lines(self, rows):
        lines = []
        for row in rows:
            if row.plugin_path is not None:
                heading, *details = path_lines(row.plugin_path, self.t)
                lines.append(('• ' + heading, 'warning'))
                lines.extend(('  ' + detail, '') for detail in details)
        return lines

    def _details(self, row):
        t = self.t
        rows = self._rows()
        core = rows[0]
        local = self._local_observations(core)
        lines = self._plan_lines()
        if not local:
            lines.insert(0, (t('ut_plan'), 'section'))
        if any(component.current != component.target for component in rows):
            lines.append((t('ut_available'), 'section'))
        lines.extend(self._report_target(component) for component in rows if component.current != component.target)
        lines.extend(self._path_lines(rows))
        checks = [(stage, item) for stage, item in core.assessment.prerequisites
                  if getattr(item.name, 'key', None) not in local]
        lines.extend(self._local_report(core, local))
        if not self._plan_matches() and checks:
            lines.append((t('ut_requirements'), 'section'))
            lines.extend(self._report_check(stage, item) for stage, item in checks)
        if not (local and core.assessment.ltree):
            for item in core.assessment.evidence:
                if self._evidence_kind(item) in (LTREE_PREREQUISITE, 'ltree_diagnostic', 'ltree_observation'):
                    lines.extend(line for line in self._finding_lines(core, item) if line not in lines)
        lines.extend(self._ltree_provider_lines(core))
        if self.snapshot and self.model and self.snapshot.selection == self.model.selection:
            coverage = self._release_details(self.snapshot, gaps_only=True)
            if self.snapshot.unmapped_releases:
                coverage.append((t('ut_release_unmapped'), 'warning'))
            warnings = [(self._message(note), 'warning') for note in self.snapshot.warnings]
            if coverage:
                diagnostics = {(text.strip(), style) for text, style in coverage}
                lines = [line for line in lines if line not in diagnostics]
                lines.extend([(t('ut_coverage'), 'section'), *coverage])
            shown = {(text.strip(), style) for text, style in lines}
            remaining = [line for line in warnings if line not in shown]
            if remaining:
                lines.extend([(t('ut_overall'), 'section'), *remaining])
        if self._discovery_incomplete():
            lines.extend([(t('ut_discovery_heading'), 'section'),
                          *self._discovery_lines(100, compact=False)])
        if self._plan_matches():
            lines.extend(self._catalogue_lines())
        self.menu._show_lines(t('ut_plan_title'), lines, t('ut_read_evidence_hint'),
                              allow_quit=True, grouped=True)

    def _evidence(self, row):
        rows = self._rows()
        diagnostic = self._plan_diagnostic(rows) or self._catalogue_lines()
        t = self.t
        core = rows[0]
        local = self._local_observations(core)
        inventory = self._inventory_lines(modal=True, include_local=not local, guidance=False)
        focused = row.assessment
        # Only subtract evidence actually presented in this report. With plugin
        # focus, the overall assessment can be the sole source of core findings.
        paired = [item for item in core.assessment.evidence if local and (
            getattr(self._evidence_kind(item), 'key', None) in local
            or self._evidence_kind(item) in ('ltree_observation', 'ltree_diagnostic'))]
        if paired and row.component is None:
            focused = replace(focused, evidence=tuple(item for item in focused.evidence if item not in paired))
        lines = [line for line in diagnostic if line not in inventory]
        if inventory:
            lines.extend([(t('ut_technical_git' if local else 'ut_inventory_title'), 'section'), *inventory])
        lines.extend([(t('ut_preliminary'), 'section'),
                      *self._component_lines(replace(row, assessment=focused), report=True),
                      *self._path_lines((row,))])
        lines.extend(self._local_report(core, local, technical=True))
        if (not self._plan_matches() and self.snapshot is not None and self.model is not None
                and self.snapshot.selection == self.model.selection):
            aggregate = replace(core, assessment=self.snapshot.overall)
            overall = [line for item in aggregate.assessment.evidence
                       if item not in paired and item not in focused.evidence
                       for line in self._report_finding(aggregate, item)]
            stages = [stage for stage in aggregate.assessment.python_stages
                      if stage not in focused.python_stages]
            overall.extend(self._python_stage_line(stage) for stage in stages)
            finding = self._python_stage_finding(stages)
            if finding:
                overall.append(self._python_next(finding))
            if overall:
                lines.extend([(t('ut_overall'), 'section'), *overall])
        if self._discovery_incomplete():
            lines.extend([(self.t('ut_discovery_heading'), 'section'),
                          *self._discovery_lines(100, compact=False)])
        if self._plan_matches():
            lines.extend([(self.t('ut_plan'), 'section'),
                          *((line, '') for line in summary_lines(self.plan, self.t, details=True, localized=True))])
        self.menu._show_lines(t('ut_evidence_title'), lines, t('ut_read_evidence_hint'),
                              allow_quit=True, grouped=True)

    def _correctable_pins(self):
        if not self._plan_matches():
            return set()
        diagnostics = [item for review in self.plan.dependency_reviews for item in review.local_diagnostics]
        manual = {item.name for item in diagnostics if item.action != 'review-pin'}
        eligible = set(dict(configured_plugin_packages(self.model.context.inventory)))
        return ({item.name for item in diagnostics if item.action == 'review-pin'} - manual) & eligible

    def _ltree_action_review(self):
        if not self._plan_matches():
            return None
        reviews = [item for item in self.plan.dependency_reviews if item.ltree != 'not-required']
        if not reviews or any(item.ltree != 'permission' or item.ltree_admin_port is None for item in reviews):
            return None
        first = reviews[0]
        if any((item.ltree_identity, item.ltree_admin_port, item.ltree_details) !=
               (first.ltree_identity, first.ltree_admin_port, first.ltree_details) for item in reviews):
            return None
        return first

    def _review_ltree(self, pool):
        from .upgrade_ltree import apply_ltree_review, build_ltree_review, ltree_review_lines

        planned = self._ltree_action_review()
        if planned is None:
            return
        review = self.menu._upgrade_job(self.title, lambda _: build_ltree_review(self.cfg))
        if review is None:
            self._invalidate_plan()
            return
        if (not review.fingerprint or review.installation != self.plan.source.installation
                or (review.evidence.identity, review.evidence.admin_port, review.evidence.details) !=
                (planned.ltree_identity, planned.ltree_admin_port, planned.ltree_details)):
            self._invalidate_plan()
            self.menu._show_lines(self.title, [(self.t('ut_plan_mismatch'), 'failure')])
            self._discover(pool)
            return
        lines = [(line, '') for line in ltree_review_lines(review, self.t, localized=True)]
        hint = self._key_hint('scroll', 'page', 'continue', 'cancel')
        if not self.menu._show_lines(self.title, lines, hint, allow_quit=True):
            return
        if not self.menu._confirm_token(self.title, self.t('upgrade_ltree_admin_confirm'), 'INSTALL LTREE',
                                        target_names=(review.database,), summary=lines):
            return
        # Once the operator attempts installation, always invalidate and
        # rediscover, even when verification fails after the fixed DDL.
        self._revalidate_after_pins = True
        self.menu._invalidate_upgrade_session()
        self._invalidate_plan()
        result = self.menu._upgrade_job(
            self.title, lambda progress: apply_ltree_review(self.cfg, review, review.fingerprint, progress=progress))
        if result is not None:
            self.menu._show_lines(self.title, [(self.t('upgrade_ltree_admin_success', backup=result), 'success')])
        self._discover(pool)

    def _review_plan_pins(self, pool):
        menu = self.menu
        context = self.model.context
        if context.worktree_blockers or context.plugin_selection_incomplete or self._discovery_diagnostics:
            menu._show_lines(self.title, self._inventory_lines(modal=True), allow_quit=True)
            return
        names = self._correctable_pins()
        if (not names and self._plan_matches()
                and any(review.local_diagnostics for review in self.plan.dependency_reviews)):
            menu._show_lines(self.title, [(self.t('upgrade_local_action_manual_review'), 'warning')],
                             allow_quit=True)
            return
        try:
            live = inspect_git_installation(context.installation.root)
            inventory = (inventory_plugins(live, local_pin_names=tuple(sorted(names))) if names
                         else inventory_plugins(live))
            if (inventory.requirements_hash, inventory.enabled, inventory.packages) != (
                    context.inventory.requirements_hash, context.inventory.enabled, context.inventory.packages
            ) or live != context.installation:
                raise UpgradeDiscoveryError('Installed inventory changed', reason='stale')
            applied = menu._review_plugin_pins(self.title, inventory, eligible=names or None)
        except UpgradeDiscoveryError as exc:
            self._invalidate_plan()
            self._discovery_diagnostics = discovery_error_rows(exc, self.t)
            menu._show_lines(self.title, self._inventory_lines(modal=True), allow_quit=True)
            return
        except (PluginInventoryError, OSError, UnicodeError):
            self._invalidate_plan()
            self._discovery_diagnostics = [(self.t('upgrade_inventory_plugins'), 'failure')]
            menu._show_lines(self.title, self._inventory_lines(modal=True), allow_quit=True)
            return
        if applied:
            self._revalidate_after_pins = self._plan_matches()
            self._invalidate_plan()
            self._discover(pool)

    def _table_widths(self, rows, width):
        t = self.t
        names = [t('ut_group_core'), t('ut_group_plugins'),
                 *('  ' + self._name(row.component) for row in rows)]
        headers = [t('ut_col_' + key) for key in ('current', 'target', 'status')]
        minimum = [max(8, len(t('ut_group_plugins'))), len(headers[0]), len(headers[1]), len(headers[2])]
        preferred = [max(map(len, names)), max(len(headers[0]), *(len(row.current) for row in rows)),
                     max(len(headers[1]), *(len(row.target) + 1 for row in rows)),
                     max(len(headers[2]), *(len(self._row_status(row)[0]) for row in rows))]
        widths = [max(low, high) for low, high in zip(minimum, preferred)]
        gap = 3 if sum(widths) + 9 <= width else 1
        excess = max(0, sum(widths) + 3 * gap - width)
        for index in (0, 1, 2, 3):
            reduction = min(excess, widths[index] - minimum[index])
            widths[index] -= reduction
            excess -= reduction
        return widths, gap

    @staticmethod
    def _visible_components(rows, start, budget):
        """Group labels consume screen rows, not selectable component indices."""
        visible = []
        remaining = budget
        for index in range(start, len(rows)):
            cost = 3 if index == 1 and start == 0 else 1
            if remaining < cost:
                break
            visible.append(index)
            remaining -= cost
        return visible

    def _key_hint(self, *keys, priority=()):
        labels = [self.t('ut_key_' + key) for key in keys]
        width = self.menu.stdscr.getmaxyx()[1] - 3
        if sum(len(label) + 2 for label in labels) <= width + 2:
            return ' | '.join(labels)
        tokens = [label.partition(' ')[0].removesuffix('/jk') for label in labels]
        if priority:
            for omit in ((), ('ends', 'page')):
                parts = [label if key in priority else token
                         for key, label, token in zip(keys, labels, tokens) if key not in omit]
                if sum(len(part) + 2 for part in parts) <= width + 2:
                    return ' | '.join(parts)
        if sum(len(token) + 2 for token in tokens) <= width + 2:
            return ' | '.join(tokens)
        return ' '.join(tokens)

    def _dashboard_hint(self, actions):
        keys = ['quit', 'components' if self.actions_focused else 'back',
                'actions_move' if self.actions_focused else 'rows_move', 'ends']
        if not self.actions_focused:
            keys.append('page')
        keys.append('toggle_rows' if self.actions_focused else 'toggle_actions')
        if self.future is None:
            can_enter = (self._enabled(actions[self.action]) if self.actions_focused else
                         self._inventory_valid and self.model is not None)
            if can_enter:
                keys.append('choose' if self.actions_focused else 'open')
            keys.extend(('plan', 'evidence'))
            if self._inventory_valid and self.model is not None:
                keys.append('pins')
            if self._enabled('refresh'):
                keys.append('refresh')
        return self._key_hint(*keys)

    def _draw(self):
        if self._discovery_screen is not None:
            return self._draw_discovery()
        menu, t = self.menu, self.t
        rows = self._rows()
        self.cursor = min(self.cursor, len(rows) - 1)
        actions = self._actions()
        previous = self._drawn_actions[min(self.action, len(self._drawn_actions) - 1)]
        self.action = actions.index(previous) if previous in actions else actions.index('validate')
        self._drawn_actions = actions
        hint = self._dashboard_hint(actions)
        frame = menu._frame(self.title, hint)
        if not frame:
            return False
        h, w = frame
        width = w - 6
        compact = w < 76
        labels = [t('ut_action_' + a + ('_short' if compact else '')) for a in actions]
        self.positions = menu._backup_action_positions(labels, width - 1)
        action_height = 2 + self.positions[-1][1]
        gap = 1 if h >= 22 else 0
        side_by_side = w >= 100 and h >= 24
        summary = self._summary_lines(rows, compact=not side_by_side)
        detail_height = min(16, max(6, (h - 12) // 2)) if side_by_side else max(3, len(summary) + 1)
        # Reserve operations, readiness/evidence and footer before table rows.
        counts_gap = gap
        budget = max(1, h - 8 - action_height - detail_height - 2 * gap - counts_gap)
        self.scroll = max(0, min(self.scroll, self.cursor, len(rows) - 1))
        visible = self._visible_components(rows, self.scroll, budget)
        while self.cursor not in visible:
            self.scroll += 1
            visible = self._visible_components(rows, self.scroll, budget)
        # Reclaim earlier rows when a resize gives us more room.
        while self.scroll > 0:
            earlier = self._visible_components(rows, self.scroll - 1, budget)
            if self.cursor not in earlier:
                break
            self.scroll -= 1
            visible = earlier
        table_rows = len(visible) + (2 if 0 in visible and 1 in visible else 0)
        counts_y = 5 + table_rows + counts_gap
        action_y = counts_y + 1 + gap
        detail_y = action_y + action_height + gap
        menu._paint(3, 2, w - 4, counts_y - 2)
        menu._put(3, 3, t('ut_available'), 'section')
        widths, column_gap = self._table_widths(rows, width)
        offsets = [0]
        for cell in widths[:-1]:
            offsets.append(offsets[-1] + cell + column_gap)
        table_width = offsets[-1] + widths[-1]
        group = t('ut_group_core' if self.scroll == 0 else 'ut_group_plugins')
        menu._put(4, 3, group, 'section')
        for i, key in enumerate(('current', 'target', 'status'), 1):
            menu._put(4, 3 + offsets[i], t('ut_col_' + key), 'muted')
        y = 5
        for index in visible:
            row = rows[index]
            if index == 1 and self.scroll == 0:
                y += 1
                menu._put(y, 3, t('ut_group_plugins'), 'section')
                y += 1
            selected = index == self.cursor and not self.actions_focused
            target = ('*' if row.target != '?' and row.target != row.current else '') + row.target
            status, status_style = self._row_status(row)
            values = ('  ' + self._name(row.component), row.current, target, status)
            if selected:
                menu._put(y, 3, ' ' * table_width, 'selected')
            for i, value in enumerate(values):
                style = 'selected' if selected else ''
                if i in (2, 3) and (not selected or menu.colors):
                    style = status_style
                menu._put(y, 3 + offsets[i], _clip(value, widths[i]), style)
            y += 1
        count = sum(row.target != '?' and row.current != row.target for row in rows)
        counts = (t('ut_counts', count=len(rows), changed=count) if self._inventory_valid and self.model
                  else t('ut_inventory_pending'))
        position = f'{self.cursor + 1}/{len(rows)} | ' if len(visible) < len(rows) else ''
        menu._put(counts_y, 3, _clip(f'{position}{counts}', width), 'muted')
        heading = t('ut_operations')
        # On short terminals share separators with headings to retain the
        # readiness and primary-blocker rows instead of consuming two rows.
        if gap:
            menu._put(action_y - 1, 3, '─' * (w - 7), 'muted')
        else:
            menu._put(action_y, 4 + len(heading), '─' * max(0, width - len(heading) - 2), 'muted')
        menu._put(action_y, 3, heading, 'section')
        for i, (x, line) in enumerate(self.positions):
            enabled = self._enabled(actions[i])
            label = f'[{labels[i]}]' if enabled else f' {labels[i]} '
            focused = self.actions_focused and i == self.action
            menu._put(action_y + 1 + line, 4 + x, label,
                      'selected' if focused and enabled else
                      'warning' if enabled and actions[i] == 'pins' else 'title' if enabled else 'muted')
            if focused and not enabled:
                menu._put(action_y + 1 + line, 3 + x, '›', 'section')
        if gap:
            menu._put(detail_y - 1, 3, '─' * (w - 7), 'muted')
        row = rows[self.cursor]
        if detail_y < h - 2:
            if side_by_side:
                split = min(w - 43, max(50, w * 3 // 5))
                component_width, plan_width = split - 5, w - split - 5
                # Short component lists leave more room for real details.
                available = min(h - 2 - detail_y, 16)
                component = self._fit_detail_lines(self._compact_component_lines(row, component_width),
                                                   component_width, available - 1, t('ut_evidence_hint') if self.future is None else None)
                plan = self._fit_detail_lines(summary, plan_width, available - 1, t('ut_plan_review_hint') if self.future is None else None)
                panels = ((component, t('ut_evidence_hint')), (plan, t('ut_plan_review_hint')))
                body_height = max(len(lines) - bool(lines and lines[-1][0] == footer)
                                  for lines, footer in panels)
                footer_row = min(available - 2, body_height + 1)
                for lines, footer in panels:
                    if lines and lines[-1][0] == footer:
                        hint_line = lines.pop()
                        lines.extend([('', '')] * max(0, footer_row - len(lines)))
                        lines.append(hint_line)
                height = max(len(component), len(plan)) + 1
                menu._paint(detail_y, 2, split - 3, height)
                menu._paint(detail_y, split + 1, w - split - 3, height)
                menu._put(detail_y, 3, t('ut_component_details'), 'section')
                menu._put(detail_y, split + 2, t('ut_plan'), 'section')
                self._draw_detail_lines(detail_y + 1, 3, component)
                self._draw_detail_lines(detail_y + 1, split + 2, plan)
            else:
                height = min(detail_height, h - 2 - detail_y)
                menu._paint(detail_y, 2, w - 4, height)
                heading = t('ut_plan')
                if self.future is None:
                    if (self._plan_matches() and (self.plan.blockers or self.plan.warnings)
                            and self._material_plan_path()):
                        heading += ' | ' + t('ut_path_details_key')
                    elif gap and not self._inventory_lines():
                        heading += ' | ' + t('ut_details_key')
                menu._put(detail_y, 3, _clip(heading, width), 'section')
                if not gap or self.future is not None:
                    menu._put(detail_y, 4 + len(heading), '─' * max(0, width - len(heading) - 2), 'muted')
                for i, (line, style) in enumerate(summary[:height - 1]):
                    menu._put(detail_y + 1 + i, 3, _clip(line, width), style)
        menu.stdscr.refresh()
        return True

    def _discovery_can_continue(self):
        return (self.future is None and not self.error and self._inventory_valid
                and self.model is not None and self.snapshot is not None
                and self.snapshot.selection == self.model.selection)

    def _release_details(self, snapshot, *, gaps_only=False):
        lines = []
        for item in snapshot.releases:
            if not gaps_only or item.coverage != 'checked':
                key = 'partial_coverage' if item.coverage == 'partial' else item.coverage
                lines.append((self.t('ut_release_detail', component=self._name(item.component),
                                     installed=item.installed or '?', coverage=self.t('ut_release_' + key)),
                              'muted' if item.coverage == 'checked' else 'warning'))
            lines.extend(('  ' + self._message(note), 'warning') for note in dict.fromkeys(item.diagnostics))
        return lines

    def _discovery_result_lines(self, *, full=False, width=None):
        if self.future is not None:
            return self._catalogue_lines(action='wait') or [('—', 'muted')]
        if self.error:
            lines = self._inventory_lines(modal=full) or [(self._discovery_error_detail or self.error, 'failure')]
            if not self._discovery_error_detail:
                lines.append((self.t('ut_discovery_reason_unavailable'), 'warning'))
            return lines
        t = self.t
        snapshot = self.snapshot
        core = snapshot.rows[0] if snapshot and snapshot.rows else None
        local = self._local_observations(core) if core else {}
        lines = self._inventory_lines(modal=full, include_local=not local)
        if local:
            lines.append((t('ut_local_heading'), 'section'))
            facts = [fact for group in local.values() for fact in group]
            if width and all(not style for _, style in facts[:2]):
                versions = '  ·  '.join(text for text, _ in facts[:2])
                if len(versions) <= width:
                    facts[:2] = [(versions, '')]
            lines.extend(facts)
            lines.append((t('ut_local_scope' if core.assessment.ltree else 'upgrade_inventory_servers_worktree'), 'warning'))
        if snapshot and snapshot.releases and (lines or full):
            lines.append((t('ut_coverage'), 'section'))
        lines.extend(self._catalogue_lines())
        if snapshot is None or not snapshot.releases:
            return lines or [(t('ut_release_undetermined'), 'warning')]
        unchecked = [item for item in snapshot.releases if item.coverage != 'checked']
        incomplete = snapshot.unmapped_releases or bool(unchecked)
        newer = [item for item in snapshot.releases if item.newer is not None]
        if incomplete:
            lines.append((t('ut_release_partial' if newer else 'ut_release_undetermined'), 'warning'))
            if unchecked:
                label = t('ut_release_unchecked_count', count=len(unchecked))
                if len(unchecked) == 1:
                    label += ' · ' + self._name(unchecked[0].component)
                lines.append((label, 'muted'))
            if snapshot.unmapped_releases:
                lines.append((t('ut_release_unmapped'), 'warning'))
        release_start = len(lines)
        if newer:
            count = len(newer)
            summary = ('ut_release_count_observed' if incomplete else 'ut_release_count')
            lines.append((t(summary + ('_one' if count == 1 else ''), count=count), ''))
            entries = [(self._name(item.component),
                        t('ut_release_versions' if item.coverage == 'checked' else 'ut_release_versions_observed',
                          installed=item.installed, newer=item.newer)) for item in newer]
            name_width = max(len(name) for name, _ in entries)
            aligned = width is not None and name_width + 2 + max(len(value) for _, value in entries) <= width
            for name, value in entries:
                if aligned:
                    lines.append((f'{name:<{name_width}}  {value}', ''))
                elif width is not None and len(name) + 2 + len(value) > width:
                    lines.extend([(name, ''), ('  ' + value, '')])
                else:
                    lines.append((f'{name}: {value}', ''))
        release_end = len(lines)
        if not incomplete and not newer:
            lines.append((t('ut_release_up_to_date'), 'muted'))
        if snapshot.rows:
            lines.extend((self._evidence_text(item), 'warning') for item in snapshot.overall.evidence
                         if getattr(item.source, 'key', None) == 'local_inventory_source')
        # Identical wrapped version rows may belong to different components.
        # Deduplicate diagnostics, never the release rows themselves.
        result = []
        seen = set()
        for index, line in enumerate(lines):
            if release_start <= index < release_end or line not in seen:
                result.append(line)
            seen.add(line)
        if full:
            result.append((t('ut_release_sources'), 'section'))
            result.extend(self._release_details(snapshot))
        return result

    def _discovery_tasks(self):
        states = self._discovery_states
        tasks = [(task, state) for task, state in states.items()
                 if task in ('inventory', 'releases') and self._discovery_screen != 'suggest']
        preparation = {states[task] for task in ('suggestions', 'assessment') if task in states}
        preparation.discard('not_applicable')
        if preparation:
            if self.snapshot is not None and states.get('suggestions') in ('done', 'review') and any(
                    item.component is not None and item.coverage in ('partial', 'unavailable')
                    for item in self.snapshot.releases):
                preparation.add('partial')
            state = next((state for state in ('running', 'failed', 'pending', 'not_run', 'partial')
                          if state in preparation), 'done')
            key = 'assessment' if states.get('suggestions') == 'not_applicable' else 'prepare'
            tasks.append((key, state))
        return tasks

    def _draw_discovery(self):
        """Show observed read-only phases; never infer success from a finished worker."""
        menu, t = self.menu, self.t
        busy = self.future is not None
        tasks = self._discovery_tasks()
        incomplete = self._discovery_incomplete() or any(state == 'partial' for _, state in tasks)
        keys = ['quit', 'back']
        if not busy:
            keys.extend(('scroll', 'ends', 'page', 'details'))
            if self._discovery_can_continue():
                keys.append('review_releases' if self._discovery_screen == 'full'
                            and self._discovery_request == 'suggest' else 'continue')
            if self._discovery_can_retry():
                keys.append('refresh' if self._discovery_needs_inventory() else 'retry')
        hint = self._key_hint(*keys, priority=('details', 'continue', 'review_releases'))
        frame = menu._frame(t('ut_discovery_title'), hint)
        if not frame:
            return False
        h, w = frame
        width = w - 6
        # A settled partial result records work completed, not a successful check.
        done = sum(state in ('done', 'review') or (state == 'partial' and not busy and not self.error)
                   for _, state in tasks)
        count = f'{done}/{len(tasks)}' if tasks else '—'
        gap = 1 if h >= 22 else 0
        menu._paint(3, 2, w - 4, 3)
        menu._put(3, 3, t('nbo_progress_heading'), 'section')
        current = next((t('ut_discovery_' + task) for task, state in tasks if state == 'running'),
                       t('ut_checking') if busy else
                       t('nbo_task_state_failed') if self.error or any(state == 'failed' for _, state in tasks) else
                       t('ut_finished_partial') if incomplete and tasks and done == len(tasks) else
                       t('ut_discovery_partial') if incomplete else
                       t('ut_discovery_complete_review' if self._discovery_screen == 'full'
                         and self._discovery_request == 'suggest' else 'ut_discovery_finished'))
        menu._put(4, 3, _clip(current, width),
                  'failure' if self.error else 'warning' if incomplete and not busy else 'title' if busy else '')
        length = min(50, width - len(count) - 3)
        filled = length * done // len(tasks) if tasks else 0
        menu._put(5, 3, '[' + '█' * filled + '░' * (length - filled) + '] ' + count,
                  'failure' if self.error else 'title')
        task_y = 6 + gap
        menu._paint(task_y, 2, w - 4, len(tasks) + 1)
        menu._put(task_y, 3, t('nbo_task_header'), 'section')
        labels = {state: t('nbo_task_state_' + state) for state in ('running', 'done', 'failed', 'not_run')}
        labels.update(pending='', partial=t('ut_discovery_partial'), review=t('ut_discovery_review'))
        status_width = max(map(len, labels.values()))
        styles = {'done': 'success', 'running': 'title', 'failed': 'failure',
                  'partial': 'warning', 'review': 'warning'}
        for y, (task, state) in enumerate(tasks, task_y + 1):
            label = labels[state]
            menu._put(y, 3, task_marker(state) + ' ' + label.ljust(status_width),
                      styles.get(state, 'muted'))
            if busy and state == 'running':
                menu._pulse_task_marker(y, 3)
            x = 3 + status_width + 4
            label = t('ut_discovery_' + task)
            if task in ('assessment', 'prepare') and len(label) > w - x - 3:
                label = t('ut_discovery_' + task + '_short')
            menu._put(y, x, _clip(label, w - x - 3))
        result_y = task_y + len(tasks) + 1 + gap
        lines = menu._wrap_report_lines(self._discovery_result_lines(width=width - 2), width, compact=True)
        result_height = min(len(lines) + 1, h - 2 - result_y)
        page = max(1, result_height - 1)
        self._discovery_result_page = page
        self._discovery_result_limit = max(0, len(lines) - page)
        self._discovery_result_offset = min(self._discovery_result_offset, self._discovery_result_limit)
        offset = self._discovery_result_offset
        menu._paint(result_y, 2, w - 4, result_height)
        menu._put(result_y, 3, t('nbo_result_heading'), 'section')
        if self._discovery_result_limit:
            indicator = f'↑↓ {offset + 1}-{min(offset + page, len(lines))}/{len(lines)}'
            menu._put(result_y, w - len(indicator) - 3, indicator, 'muted')
        for y, (line, style) in enumerate(lines[offset:offset + page], result_y + 1):
            menu._put_report_line(y, 3, line, style)
        menu.stdscr.refresh()
        return True

    def _discovery_can_retry(self):
        return self.future is None and (self._discovery_incomplete() or bool(self._inventory_lines()))

    def _discovery_needs_inventory(self):
        states = [self._discovery_states.get(task) for task in ('inventory', 'releases')]
        if any(state in ('partial', 'failed', 'not_run') for state in states):
            return True
        return self._discovery_screen == 'full' and not (self._discovery_can_continue() and states == ['done', 'done'])

    def _discovery_key(self, key, pool):
        """Return True to leave the read-only screen/session."""
        if key in (27, 3):
            return True
        if self.future is not None:
            return False
        if key in _MOVE:
            page = self._discovery_result_page
            offset = self._discovery_result_offset
            if key == curses.KEY_HOME:
                offset = 0
            elif key == curses.KEY_END:
                offset = self._discovery_result_limit
            elif key in (curses.KEY_UP, ord('k'), curses.KEY_PPAGE):
                offset -= page if key == curses.KEY_PPAGE else 1
            else:
                offset += page if key == curses.KEY_NPAGE else 1
            self._discovery_result_offset = max(0, min(offset, self._discovery_result_limit))
        elif key == curses.KEY_F5 and self._discovery_can_retry():
            # A bounded assessment/suggestion can continue with the current
            # model's caches. Refresh inventory when it or releases failed.
            if self._discovery_needs_inventory():
                self._discover(pool, self._discovery_request)
            else:
                self._start(pool, self._discovery_request)
        elif key in (ord('d'), ord('D')):
            self.menu._show_lines(self.t('ut_discovery_title'),
                                  self._discovery_result_lines(full=True),
                                  self.t('ut_read_evidence_hint'), allow_quit=True, grouped=True)
        elif key in _ENTER and self._discovery_can_continue():
            self._discovery_screen = None
        return False

    def _discovery_lines(self, width, *, compact):
        styles = {'done': 'success', 'running': 'title', 'failed': 'failure',
                  'partial': 'warning', 'review': 'warning'}
        tasks = self._discovery_tasks()
        if not compact:
            labels = [((self.t('ut_discovery_' + state) if state in ('partial', 'review')
                        else self.t('nbo_task_state_' + state)) if state != 'pending' else '',
                       self.t('ut_discovery_' + task), styles.get(state, 'muted'), task_marker(state))
                      for task, state in tasks]
            state_width = max((len(state) for state, _, _, _ in labels), default=0)
            # Reserve the column even when every task is still unstarted.
            state_width = max(state_width, *(len(self.t('nbo_task_state_' + state))
                                             for state in ('running', 'done', 'failed', 'not_run')))
            lines = [(f'{marker} {state:<{state_width}}  {task}', style)
                     for state, task, style, marker in labels]
            return lines
        # Compact layout keeps unstarted tasks visible without a status label.
        labels = [(task_marker(state) + ' ')
                  + ((self.t('ut_discovery_state_' + state) + ' ') if state != 'pending' else '')
                  + self.t('ut_discovery_short_' + task) for task, state in tasks]
        return [(' | '.join(labels[i:i + 2]), 'muted')
                for i in range(0, len(labels), 2)]

    def _picker_findings(self, row):
        priority = {'blocks': 0, 'warns': 1, 'unknown': 2}
        return sorted((item for item in row.assessment.evidence if item.status in priority
                       and self._evidence_kind(item) != 'ltree_observation'),
                      key=lambda item: priority[item.status])

    def _picker_reason(self, row, item):
        kind = self._evidence_kind(item)
        if self._ltree_missing(row, item):
            return self.t('ut_note_ltree_missing')
        if self._runtime_range(item) is not None:
            return self.t('ut_note_netbox_range')
        if kind == LTREE_PREREQUISITE:
            return self.t('ut_note_ltree')
        if item.source in ('Python', 'PostgreSQL', 'Redis'):
            kind = item.source
        if kind in ('Python', 'PostgreSQL', 'Redis'):
            return self.t('ut_note_runtime_' + item.status, name=kind)
        key = getattr(item.detail, 'key', None)
        if key is not None and key.startswith('python_'):
            return self.t('ut_note_runtime_' + item.status, name='Python')
        return self.t('ut_note_reason_' + item.status)

    def _picker_notes(self, row, latest, suggested, selected):
        """Show localized reason categories and markers; D retains their evidence."""
        t = self.t
        notes = [self._picker_reason(row, item) for item in self._picker_findings(row)]
        if row.assessment.deferred:
            notes.append(t('ut_plugin_deferred'))
        if stage := self._python_stage_finding(row.assessment.python_stages):
            notes.append(t('ut_note_runtime_' + ('blocks' if stage.status == 'conflict' else 'unknown'),
                           name='Python'))
        if row.assessment.path_finding or row.assessment.availability == 'unavailable':
            notes.insert(0, t('ut_unavailable') if row.assessment.availability == 'unavailable'
                         else t('ut_note_path'))
        if row.assessment.pending or row.retryable:
            notes.insert(0, t('ut_note_retry' if row.retryable else 'ut_checking'))
        notes.extend(t('ut_note_' + name) for name, match in (
            ('installed', row.target == row.current), ('latest', row.target == latest),
            ('suggested', row.target == suggested), ('target', row.target == selected),
        ) if match)
        return ' | '.join(dict.fromkeys(notes))

    @staticmethod
    def _runtime_range(item):
        detail = item.detail
        if isinstance(detail, UpgradeMessage) and detail.key == 'netbox_runtime_conflict':
            return dict(detail.params)
        return None

    def _picker_finding_lines(self, row, item, *, full):
        if not full and self._ltree_missing(row, item):
            version = row.assessment.ltree.server_version
            label = self.t('ut_picker_ltree_version' if version else 'ut_note_ltree_missing', version=version)
            return [(label, 'failure'), (self.t('ut_note_ltree_dba'), 'failure')]
        bounds = self._runtime_range(item)
        if bounds is not None:
            minimum, maximum = bounds['minimum'], bounds['maximum']
            if getattr(maximum, 'key', None) == 'range_unbounded':
                key = 'ut_picker_netbox_minimum'
            elif getattr(minimum, 'key', None) == 'range_unbounded':
                key = 'ut_picker_netbox_maximum'
            else:
                key = 'ut_picker_netbox_range'
            return [(self.t(key, **bounds), 'failure')]
        return self._finding_lines(row, item, picker=True, include_source=False)

    def _picker_detail_lines(self, row, *, full=False):
        if row.assessment.deferred:
            return [(self.t('ut_plugin_deferred'), 'muted')]
        findings = self._picker_findings(row)
        lines = []
        if path := row.assessment.path_finding:
            reason, action = self._path_diagnostic(path, picker=True)
            lines.extend([(reason, 'failure'), (action, 'failure')])
        if findings:
            for severity in ('blocks', 'warns', 'unknown'):
                relevant = [item for item in findings if item.status == severity]
                for item in relevant:
                    lines.extend(self._picker_finding_lines(row, item, full=full))
                if any(not self._ltree_missing(row, item) for item in relevant):
                    blocker = severity == 'blocks'
                    key = ('ut_picker_block_action' if blocker else 'ut_picker_warn_action') if full else (
                        'ut_picker_block_short' if blocker else 'ut_picker_warn_short')
                    lines.append((self.t(key), 'failure' if blocker else 'warning'))
        if stage := self._python_stage_finding(row.assessment.python_stages):
            line = self._python_stage_line(stage)
            lines.extend([line, (self._python_next(stage)[0], line[1])])
        if note := self._picker_assessment_note(row):
            lines.append((note, 'warning'))
        if not lines:
            lines = [(self._evidence_text(item, include_source=full), 'muted') for item in row.assessment.evidence
                     if self._evidence_kind(item) != 'ltree_observation']
        return lines or [(self.t('ut_' + row.assessment.status), _STYLES[row.assessment.status])]

    def _picker_assessment_note(self, row):
        if row.retryable:
            return self.t('ut_picker_retry' if row.assessment.pending else 'ut_picker_lookup_retry')
        if row.assessment.pending:
            return self.t('ut_picker_pending')
        return ''

    def _draw_picker(self, title, rows, cursor, scroll, latest, suggested, selected,
                     busy, warnings, *, leaving=False, details=True, refresh=True):
        menu, t = self.menu, self.t
        focused = rows[cursor]
        keys = ['quit', 'cancel', 'rows_move', 'ends', 'page']
        if details:
            if focused.assessment.availability != 'unavailable':
                keys.append('select')
            keys.append('details')
        if refresh:
            keys.append('picker_refresh')
        hint = t('ut_picker_returning') if leaving else self._key_hint(*keys)
        frame = menu._frame(title, hint)
        if not frame:
            return None, scroll, 1
        h, w = frame
        width = w - 6
        labels = [t('ut_keep_installed') if row.target == row.current else row.target for row in rows]
        compatibility_heading = t('ut_col_compatibility_short' if width < 60 else 'ut_col_compatibility')
        headers = (t('ut_col_version'), compatibility_heading, t('ut_col_notes'))
        status_width = max(len(headers[1]), *(len(t('ut_' + state)) for state in _STYLES),
                           len(t('ut_checking')))
        installed_short = t('ut_keep_installed_short')
        version_width = min(max(len(headers[0]), *map(len, labels)),
                            max(len(headers[0]), len(installed_short), width - status_width - 19))
        if version_width < len(labels[0]):
            labels[0] = installed_short
        notes_width = width - version_width - status_width - 2
        # Reserve a distinct focus panel before assigning the table viewport.
        detail_height = min(12, max(0, (h - 8) // 2)) if details and not leaving else 0
        visible = max(1, h - 7 - detail_height)
        scroll = max(0, min(scroll, len(rows) - visible))
        if cursor < scroll:
            scroll = cursor
        elif cursor >= scroll + visible:
            scroll = cursor - visible + 1
        shown = min(visible, len(rows) - scroll)
        count_y = 4 + shown
        menu._paint(3, 2, w - 4, shown + 2)
        menu._put(3, 3, self._row_text(headers, (version_width, status_width, notes_width)), 'muted')
        for index in range(scroll, scroll + shown):
            row = rows[index]
            y = 4 + index - scroll
            label = _clip(labels[index], version_width)
            # Only the VERSION cell carries focus. The status retains its own
            # semantic foreground and neutral notes remain on the panel.
            menu._put(y, 3, label.ljust(version_width) if index == cursor else label,
                      'selected' if index == cursor else '')
            status = '-' if row.assessment.deferred else t('ut_' + row.assessment.status)
            menu._put(y, 4 + version_width, _clip(status, status_width), _STYLES[row.assessment.status])
            notes = self._picker_notes(row, latest, suggested, selected)
            menu._put(y, 5 + version_width + status_width, _clip(notes, notes_width))
        note = '' if leaving else t('ut_checking') if busy else self._picker_assessment_note(focused)
        if not note and warnings and not leaving:
            note = t('ut_picker_discovery_warning')
        count = f'{cursor + 1}/{len(rows)}'
        menu._put(count_y, 3, _clip(f'{count} | {note}' if note else count, width), 'muted')
        if detail_height:
            detail_y = count_y + 1
            heading = t('ut_component_details')
            menu._paint(detail_y, 2, w - 4, detail_height)
            menu._put(detail_y, 3, heading, 'section')
            menu._put(detail_y, 4 + len(heading), '─' * max(0, width - len(heading) - 2), 'muted')
            detail_lines = self._picker_detail_lines(focused)
            lines = self._fit_detail_lines(detail_lines, width, detail_height - 1, t('ut_key_details'))
            self._draw_detail_lines(detail_y + 1, 3, lines)
        menu.stdscr.refresh()
        return frame, scroll, visible

    def _picker(self, component, pool=None):
        """Assess the focused window lazily, then continue its pending focus alone."""
        menu, t = self.menu, self.t
        own_pool = pool is None
        if own_pool:
            pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='nbo-upgrade-picker')
        current = self.model.installed.netbox if component is None else dict(self.model.installed.plugins)[component]
        selected = self.model.selection.netbox if component is None else dict(self.model.selection.plugins)[component]
        suggested = (self.suggested.netbox if component is None else dict(self.suggested.plugins).get(component)
                     ) if self.suggested else None
        core = self.model.accepted_core
        wait_for_core = component is not None and (core is None or not core_ready(core.assessment))
        initial = deferred_plugin(current, current) if wait_for_core else TargetAssessment('unchecked', 'installed')
        rows = [TargetRow(component, current, current, initial)]
        unassessed = tuple(rows)
        positions = {current: 0}
        retained = OrderedDict()
        title = t('ut_picker', component=self._name(component))
        cursor = scroll = 0
        latest = None
        warnings = ()
        cancel = Event()
        future = None
        request = None
        choice = None
        listing = True
        restore_version = None
        refresh_version = None

        def submit(action, offset=0, limit=MAX_PICKER_ROWS):
            nonlocal request, future, cancel
            focus = rows[cursor].target if action == 'catalogue' else None
            skip = tuple(row.target for i, row in enumerate(rows[offset:offset + limit], offset)
                         if i in retained and i != cursor)
            cancel = Event()
            request = self.model.request(action, component, offset=offset, limit=limit, focus=focus,
                                         skip=skip)
            future = pool.submit(copy_context().run, self.model.evaluate, request, cancelled=cancel.is_set)

        def retain(row, *, continuations=0):
            index = positions.get(row.target)
            if index is None:
                return
            previous = rows[index]
            if index in retained and not previous.assessment.pending and row.assessment.pending:
                return
            rows[index] = row
            retained[index] = continuations
            retained.move_to_end(index)
            if len(retained) > MAX_PICKER_ASSESSMENTS:
                evicted, _ = retained.popitem(last=False)
                rows[evicted] = unassessed[evicted]

        try:
            submit('listing')
            while True:
                if future is not None and future.done():
                    finished, future = future, None
                    try:
                        if refresh_version is not None:
                            continue
                        result = finished.result()
                        if not isinstance(result, TargetCatalogue) or not self.model.accept(result):
                            return None
                        warnings = tuple(dict.fromkeys((*warnings, *result.warnings)))
                        if request.action in ('listing', 'relist'):
                            rows = list(result.rows) or rows
                            core = self.model.accepted_core
                            if component is not None and (core is None or not core_ready(core.assessment)):
                                rows = [replace(row, assessment=replace(row.assessment, deferred=True)) for row in rows]
                            unassessed = tuple(rows)
                            positions = {row.target: i for i, row in enumerate(rows)}
                            retained.clear()
                            latest = result.latest
                            listing = False
                            cursor = positions.get(restore_version, 0)
                            restore_version = None
                            if result.listing_failed:
                                retain(replace(rows[0], retryable=True))
                            if choice is not None:
                                cursor = positions.get(choice, cursor)
                        else:
                            for row in result.rows:
                                continuations = 0
                                if request.limit == 1 and row.assessment.pending:
                                    continuations = retained.get(positions.get(row.target), 0) + 1
                                    if not row.progressed or continuations >= _MAX_PICKER_CONTINUATIONS:
                                        row = replace(row, retryable=True)
                                retain(row, continuations=continuations)
                            if not any(row.target == request.focus for row in result.rows):
                                retain(replace(rows[positions[request.focus]], retryable=True))
                    except Exception:
                        warnings = (*warnings, t('upgrade_discovery_error'))
                        if listing:
                            listing = False
                        index = positions.get(request.focus, cursor)
                        retain(replace(rows[index], retryable=True))
                if future is None and refresh_version is not None:
                    restore_version, refresh_version = refresh_version, None
                    listing = True
                    warnings = ()
                    submit('relist')
                if future is None and not listing:
                    row = rows[cursor]
                    if cursor in retained:
                        retained.move_to_end(cursor)
                    if cursor not in retained:
                        submit('catalogue', cursor // MAX_PICKER_ROWS * MAX_PICKER_ROWS)
                    elif choice is not None:
                        if row.target == choice and row.assessment.availability != 'unavailable':
                            return choice
                        choice = None
                        if row.assessment.availability == 'unavailable':
                            menu.stdscr.timeout(-1)
                            menu._show_lines(title, [(t('ut_unavailable'), 'warning')], allow_quit=True)
                    elif row.assessment.pending and not row.retryable:
                        submit('catalogue', cursor, limit=1)
                menu.stdscr.timeout(150 if future is not None else -1)
                details = refresh_version is None and not (listing and request.action == 'relist')
                frame, scroll, visible = self._draw_picker(title, rows, cursor, scroll, latest,
                                                          suggested, selected, future is not None, warnings,
                                                          details=details, refresh=not listing)
                key = menu.stdscr.getch()
                menu._check_quit(key)
                if key in (27, 3):
                    return None
                if not frame or key == -1:
                    continue
                if key in _ENTER:
                    if not details:
                        continue
                    if rows[cursor].assessment.availability == 'unavailable':
                        menu.stdscr.timeout(-1)
                        menu._show_lines(title, [(t('ut_unavailable'), 'warning')], allow_quit=True)
                    else:
                        choice = rows[cursor].target
                elif key in (ord('d'), ord('D')):
                    if not details:
                        continue
                    menu.stdscr.timeout(-1)
                    row = rows[cursor]
                    menu._show_lines(title, [*self._picker_detail_lines(row, full=True), ('', ''),
                                            *self._component_lines(row, picker=True),
                                            *((self._message(line), 'warning') for line in warnings)],
                                     t('ut_read_evidence_hint'), allow_quit=True)
                elif key == curses.KEY_F5 and not listing:
                    self._invalidate_plan()
                    self.snapshot = self.suggested = suggested = None
                    choice = None
                    # Refresh release metadata and retry evidence in this inventory session.
                    refresh_version = rows[cursor].target
                    rows = list(unassessed)
                    retained.clear()
                    cancel.set()
                elif key in _MOVE:
                    choice = None
                    if key == curses.KEY_NPAGE:
                        cursor = min(len(rows) - 1, cursor + visible)
                    elif key == curses.KEY_PPAGE:
                        cursor = max(0, cursor - visible)
                    else:
                        cursor = move_selection(cursor, key, len(rows))
                    if refresh_version is not None:
                        refresh_version = rows[cursor].target
                    elif listing and request.action == 'relist':
                        restore_version = rows[cursor].target
        finally:
            cancel.set()
            if request is not None:
                self.model.discard(request)
            if future is not None:
                # This model's caches have one owner. Do not return to a caller
                # that could mutate/evaluate them while a lookup is still running.
                if not future.done():
                    self._draw_picker(title, rows, cursor, scroll, latest, suggested, selected,
                                      True, warnings, leaving=True)
                try:
                    future.result()
                except Exception:
                    pass
            if own_pool:
                pool.shutdown(wait=False, cancel_futures=True)
            menu.stdscr.timeout(-1)

    def _accept_validation(self, plan, selection):
        if selection != self.model.selection:
            self._invalidate_plan()
            self.error = self.t('ut_plan_mismatch')
            return
        if isinstance(plan, Exception) or plan is None:
            self._record_validation_failure(plan)
            return
        self.plan = plan
        self.plan_selection = selection
        if not self._plan_matches():
            self._record_validation_failure(None, generic_key='ut_plan_mismatch')
        elif plan.current_netbox != plan.target_netbox and self._discovery_states.get('releases') == 'failed':
            self._discovery_states['releases'] = 'done'

    def _record_validation_failure(self, error, *, generic_key='ut_validation_error'):
        self._invalidate_plan()
        availability = None
        if isinstance(error, NetBoxPathError):
            reason, action = netbox_path_lines(error.finding, self.t)
            availability = 'unavailable' if error.finding.reason is NetBoxPathReason.TARGET_MISSING else 'verified'
        elif isinstance(error, ReleaseCatalogueError):
            reason, action = release_catalogue_lines(error.reason, self.t, action='validate')
            availability = 'unknown'
        elif isinstance(error, UpgradeDiscoveryError):
            self._discovery_diagnostics = discovery_error_rows(error, self.t)
            reason, action = self._discovery_diagnostics[0][0], self.t('ut_discovery_failed_retry')
        else:
            reason, action = self.t(generic_key), self.t('ut_validate_retry')
        self._validation_failure = _ValidationFailure(reason, action, availability)
        self.error = reason

    def _validate(self, pool=None):
        if not self._enabled('validate'):
            return
        self._invalidate_plan()
        self.error = ''
        try:
            operation, target, pins = self.model.selection.plan_arguments(self.model.installed)
        except UpgradePlanError:
            self._accept_validation(None, self.model.selection)
            return
        if operation is None:
            return
        selection = self.model.selection
        args = (self.model, self.snapshot, selection, operation, target, pins, self.cancel.is_set)
        if pool is None:
            # Synchronous invocation retained for offline tests and the VM harness.
            self._accept_validation(self.menu._upgrade_job(
                self.title, lambda _: _validate_with_paths(*args)), selection)
            return
        self._validation_selection = selection
        self.future = pool.submit(copy_context().run, _validate_with_paths, *args)

    def run(self):
        menu = self.menu
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='nbo-upgrade-targets')
        try:
            state, menu._upgrade_session = menu._upgrade_session, None
            if state is None:
                self._discover(pool, 'suggest')
            else:
                self._restore_session(state)
            self._draw()
            while True:
                if menu._upgrade_worker is not None and menu._upgrade_worker.done():
                    menu._upgrade_worker = None
                if self._epoch != menu._upgrade_epoch:
                    self._epoch = menu._upgrade_epoch
                    self._mark_stale()
                self._poll(pool)
                if self.future is None and self._discovery_screen is None and self._revalidate_after_pins:
                    self._revalidate_after_pins = False
                    if self._inventory_valid and self.model is not None and not self.error:
                        self._validate(pool)
                menu.stdscr.timeout(150 if self.future is not None else -1)
                if menu._upgrade_worker is not None:
                    menu.stdscr.timeout(150)
                frame = self._draw()
                key = menu.stdscr.getch()
                menu._check_quit(key)
                if self._discovery_screen is not None:
                    if (frame or key in (27, 3)) and self._discovery_key(key, pool):
                        return
                    continue
                if key in (27, 3):
                    if self.actions_focused and key == 27:
                        self.actions_focused = False
                        continue
                    return
                if not frame or key == -1:
                    continue
                if key in (9, curses.KEY_BTAB):
                    self.actions_focused = not self.actions_focused
                    self.action = 0
                elif key in (ord('d'), ord('D')):
                    if self.future is None:
                        self._details(self._rows()[self.cursor])
                elif key in (ord('e'), ord('E')):
                    if self.future is None:
                        self._evidence(self._rows()[self.cursor])
                elif key in (ord('p'), ord('P')):
                    if self.future is None and self._inventory_valid and self.model is not None:
                        self._review_plan_pins(pool)
                elif key == curses.KEY_F5:
                    if self._enabled('refresh'):
                        self._discover(pool, 'assess' if self.model or self._intent else 'suggest')
                elif key in _ENTER:
                    if self.future is not None:
                        continue
                    if not self.actions_focused:
                        if not self._inventory_valid or self.model is None:
                            continue
                        component = self._rows()[self.cursor].component
                        selection = self.model.selection
                        version = self._picker(component, pool)
                        if version is not None:
                            try:
                                self.model.select(component, version)
                            except UpgradePlanError as exc:
                                menu._show_lines(self.title, [(safe_text(self._message(diagnostic_error_message(exc))), 'failure')])
                                continue
                        if selection != self.model.selection or self.snapshot is None:
                            self.suggested = None
                            self._start(pool, 'assess')
                    else:
                        action = self._actions()[self.action]
                        if not self._enabled(action):
                            continue
                        if action == 'suggest':
                            self._start(pool, 'suggest')
                        elif action == 'reset':
                            self.model.reset()
                            self.suggested = None
                            self._start(pool, 'assess')
                        elif action == 'validate':
                            self._validate(pool)
                        elif action == 'refresh':
                            self._discover(pool, 'assess' if self.model or self._intent else 'suggest')
                        elif action == 'pins':
                            self._review_plan_pins(pool)
                        elif action == 'ltree':
                            self._review_ltree(pool)
                        elif action == 'execute':
                            operation, _, _ = self.model.selection.plan_arguments(self.model.installed)
                            if menu._execute_reviewed_upgrade(self.title, self.cfg, operation, self.plan):
                                return
                elif self.actions_focused:
                    self.action = move_action_focus(self.action, key, self.positions)
                    if key == curses.KEY_HOME:
                        self.action = 0
                    elif key == curses.KEY_END:
                        self.action = len(self._actions()) - 1
                elif key in _MOVE:
                    self.cursor = move_selection(self.cursor, key, len(self._rows()))
        except Exception:
            menu.stdscr.timeout(-1)
            menu._show_lines(self.title, [(self.t('upgrade_discovery_error'), 'failure')])
        finally:
            self.cancel.set()
            pool.shutdown(wait=False, cancel_futures=True)
            menu._upgrade_session = self._save_session()
            self._invalidate_plan()
            menu.stdscr.timeout(-1)
