"""Capture the real curses dashboard using offline, synthetic plan data.

Run from the repository root in a terminal:
    python -m tests.upgrade.terminal_dashboard_capture /tmp/dashboard.json en
Set NO_COLOR=1 for the monochrome variant. No NetBox or network access.
"""
from __future__ import annotations

import curses
import json
import re
import sys
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from netbox_ops.i18n import Translator
from netbox_ops.plugin_compatibility import CompatibilityEvidence, DependencyPreflight
from netbox_ops.tui import CursesMenu
from netbox_ops.upgrade_dashboard import UpgradeDashboard
from netbox_ops.upgrade_discovery import GitWorktreeBlocker, Prerequisite, check_prerequisites
from netbox_ops.upgrade_messages import UpgradeMessage
from netbox_ops.upgrade_plan import StageDependencyReview
from netbox_ops.upgrade_runtime import LtreeEvidence, LtreeObservation
from netbox_ops.upgrade_targets import ReleaseAvailability, TargetAssessment, TargetRow, TargetSnapshot, deferred_plugin
from tests.upgrade.test_upgrade_ui import UpgradeTuiTests


def capture(screen, language):
    fixture = UpgradeTuiTests()
    fixture.setUp()
    try:
        menu = CursesMenu(screen, Translator(language))
        menu._init_screen()
        dashboard = UpgradeDashboard(menu)
        dashboard.cfg = fixture.cfg
        dashboard.model = fixture._target_model()
        dashboard.plan = replace(fixture.build(), blockers=('Incompatible plugin: requires NetBox 4.7.0',))
        dashboard.plan_selection = dashboard.model.selection
        rows = (TargetRow(None, '4.4.0', '4.4.2', TargetAssessment('supported', 'verified')),
                *(TargetRow(f'plugin-{i:02}-long-name', '1.0.0', '2.0.0',
                            TargetAssessment('warning', 'verified')) for i in range(1, 25)))
        dashboard.cursor = 24
        result = []
        def report_pages(*, expand=None, review=None):
            pages = []

            class Window:
                def __getattr__(self, name):
                    return getattr(screen, name)

                def getch(self):
                    lines = [screen.instr(y, 0).decode().rstrip() for y in range(screen.getmaxyx()[0])]
                    pages.append(lines)
                    assert len(pages) < 60
                    if expand == 'focused' and len(pages) == 1:
                        return 10
                    if expand == 'focused' and len(pages) == 2:
                        return curses.KEY_HOME
                    if expand is True and len(pages) == 1:
                        return curses.KEY_DOWN
                    if expand is True and len(pages) == 2:
                        return 10
                    if expand is True and len(pages) == 3:
                        return curses.KEY_HOME
                    match = re.fullmatch(r'\s*\d+-(\d+)/(\d+)', lines[-3])
                    return curses.KEY_NPAGE if match and match[1] != match[2] else 27

            with patch.object(menu, 'stdscr', Window()):
                if review is None:
                    dashboard._details(dashboard._rows()[0])
                else:
                    assert not menu._execute_reviewed_upgrade(dashboard.title, fixture.cfg, 'netbox', review)
            return pages

        with patch.object(dashboard, '_rows', return_value=rows):
            for h, w in ((60, 240), (45, 160), (30, 120), (24, 80), (16, 50), (45, 160)):
                curses.resizeterm(h, w)
                assert dashboard._draw()
                assert dashboard.cursor == 24 and not dashboard._enabled('execute')
                result.append(dict(scenario='blocked', height=h, width=w, color=bool(menu.colors),
                                   lines=[screen.instr(y, 0).decode('utf-8', errors='replace').rstrip()
                                          for y in range(h)]))
        dashboard._invalidate_plan()
        request = dashboard.model.request('assess')
        core, plugin = dashboard._rows()
        checks = (('4.4.2', Prerequisite('Python', '>=3.12', '3.12.3', 'ok', 'Supported')),
                  ('4.4.2', Prerequisite('PostgreSQL', '>=15 with a long requirement', None,
                                         'unknown', 'Cannot determine version')),
                  ('4.4.2', Prerequisite('Redis', '>=4.0', '7.2', 'ok', 'Supported')))
        core = replace(core, assessment=TargetAssessment('warning', 'verified', (
            CompatibilityEvidence('PostgreSQL', 'Cannot determine version', 'unknown'),),
            prerequisites=checks))
        plugin = replace(plugin, assessment=deferred_plugin(plugin.current, plugin.target))
        dashboard.snapshot = TargetSnapshot(request, request.selection, (core, plugin), 'warning', (), False)
        dashboard.cursor = dashboard.scroll = 0
        for h, w in ((60, 240), (30, 120)):
            curses.resizeterm(h, w)
            assert dashboard._draw()
            result.append(dict(scenario='prerequisites', height=h, width=w, color=bool(menu.colors),
                               lines=[screen.instr(y, 0).decode('utf-8', errors='replace').rstrip()
                                      for y in range(h)]))
        dashboard.model.reset()
        dashboard._invalidate_plan()
        dashboard.cursor = dashboard.scroll = 0
        request = dashboard.model.request('assess')
        warning = TargetAssessment('warning', 'installed', (
            CompatibilityEvidence('PyPI', 'Release metadata unavailable', 'unknown'),
        ))
        baseline = TargetAssessment('supported', 'installed', (
            CompatibilityEvidence('Installed combination', 'Unchanged installed combination; not revalidated', 'supports'),))
        rows = tuple(TargetRow(row.component, row.current, row.current, baseline)
                     for row in dashboard._rows())
        dashboard.snapshot = TargetSnapshot(request, request.selection, rows, 'supported', (), False)
        for h, w in ((30, 120), (16, 50)):
            curses.resizeterm(h, w)
            assert dashboard._draw()
            assert not dashboard._enabled('validate') and not dashboard._enabled('execute')
            result.append(dict(scenario='unchanged', height=h, width=w, color=bool(menu.colors),
                               lines=[screen.instr(y, 0).decode('utf-8', errors='replace').rstrip()
                                      for y in range(h)]))
        dashboard._discovery_screen = 'full'
        dashboard.future = Future()
        dashboard._discovery_states = {'inventory': 'done', 'releases': 'running',
                                       'suggestions': 'pending', 'assessment': 'pending'}
        for h, w in ((30, 120), (16, 50), (30, 120)):
            curses.resizeterm(h, w)
            assert dashboard._draw()
            result.append(dict(scenario='discovery', height=h, width=w, color=bool(menu.colors),
                               lines=[screen.instr(y, 0).decode('utf-8', errors='replace').rstrip()
                                      for y in range(h)]))
        # Completed evidence can contain unresolved findings. Capture a narrow
        # diagnostic panel and its scroll indicator before returning to progress.
        dashboard.future = None
        dashboard.snapshot = replace(dashboard.snapshot, rows=tuple(replace(row, assessment=warning) for row in rows),
                                     status='warning', releases=(ReleaseAvailability(None, '4.4.0', '4.4.2', 'checked'),))
        dashboard._discovery_states.update(releases='done', suggestions='done', assessment='review')
        for h, w in ((16, 50), (30, 120)):
            curses.resizeterm(h, w)
            assert dashboard._draw()
            result.append(dict(scenario='findings', height=h, width=w, color=bool(menu.colors),
                               lines=[screen.instr(y, 0).decode('utf-8', errors='replace').rstrip()
                                      for y in range(h)]))
        # Exercise the approved multi-component result in actual curses.
        names = ('netboxlabs-netbox-custom-objects', 'another-long-plugin-name-for-layout')
        dashboard.snapshot = replace(dashboard.snapshot, releases=(
            ReleaseAvailability(None, '4.4.0', '4.4.2', 'checked'),
            *(ReleaseAvailability(name, '0.7.0', '1.0.1', 'checked') for name in names),
        ))
        dashboard._discovery_states.update(releases='done', suggestions='done', assessment='done')
        for h, w in ((45, 160), (16, 50), (45, 160)):
            curses.resizeterm(h, w)
            assert dashboard._draw()
            pages = []
            while True:
                lines = [screen.instr(y, 0).decode('utf-8', errors='replace').rstrip()
                         for y in range(h)]
                pages.append(lines)
                if dashboard._discovery_result_offset >= dashboard._discovery_result_limit:
                    break
                curses.ungetch(curses.KEY_NPAGE)
                dashboard._discovery_key(screen.getch(), None)
                assert dashboard._draw()
            status_attrs = [screen.inch(y, line.index('OK')) & curses.A_COLOR
                            for y, line in enumerate(lines) if '● OK' in line]
            data_attrs = [screen.inch(y, line.index(name)) & curses.A_COLOR
                          for y, line in enumerate(lines) for name in names if name in line]
            result.append(dict(scenario='release-layout', height=h, width=w, color=bool(menu.colors),
                               lines=pages[0], pages=pages, status_attrs=status_attrs, data_attrs=data_attrs,
                               expected_status=menu.colors.get('success_panel', menu.colors.get('success', 0)),
                               expected_data=menu.colors.get('text_panel', menu.colors.get('text', 0)),
                               offset=dashboard._discovery_result_offset))
        clean_model, clean_snapshot = dashboard.model, dashboard.snapshot
        backup = GitWorktreeBlocker('untracked', 1, ('"netbox/netbox/configuration.py.bak-20261214"',))
        tracked = GitWorktreeBlocker('tracked', 1, ('"netbox/netbox/settings.py"',))
        ambiguous = GitWorktreeBlocker('untracked', 1, ('"netbox/django.py"',))
        local = LtreeEvidence('unknown', (LtreeObservation('Local backup database: ltree installed.',
                                                         'backup_ltree_installed'),))
        failed = LtreeEvidence('unknown', (UpgradeMessage('Local backup database: could not read the ltree catalogue.',
                                                         'backup_ltree_unknown'),))
        for scenario, blocker, postgres, redis, ltree in (
            ('worktree-backup', backup, '16.4', '7.2.1', local),
            ('worktree-tracked', tracked, '16.4', '7.2.1', local),
            ('worktree-ambiguous', ambiguous, '16.4', '7.2.1', local),
            ('worktree-unavailable', backup, None, '7.2.1', failed),
        ):
            context = replace(clean_model.context, cfg=fixture.cfg, worktree_blockers=(blocker,),
                              postgres=None, redis=None, backup_postgres=postgres, redis_binary=redis,
                              tags=('v4.7.3', *clean_model.context.tags))
            dashboard.model = clean_model.refreshed(context)
            dashboard.model.select(None, '4.7.3')
            core = clean_snapshot.rows[0]
            dashboard.snapshot = replace(
                clean_snapshot, selection=dashboard.model.selection,
                rows=(replace(core, target='4.7.3', assessment=replace(core.assessment, ltree=ltree)),
                      *clean_snapshot.rows[1:]),
                releases=(replace(clean_snapshot.releases[0], newer='4.7.3'), *clean_snapshot.releases[1:]),
            )
            dashboard._discovery_states['inventory'] = 'review'
            for h, w in ((16, 50), (30, 120)):
                curses.resizeterm(h, w)
                dashboard._discovery_result_offset = 0
                assert dashboard._draw()
                assert not dashboard._enabled('validate') and not dashboard._enabled('execute')
                pages = []
                while True:
                    lines = [screen.instr(y, 0).decode('utf-8', errors='replace').rstrip() for y in range(h)]
                    pages.append(lines)
                    if dashboard._discovery_result_offset >= dashboard._discovery_result_limit:
                        break
                    dashboard._discovery_key(curses.KEY_NPAGE, None)
                    assert dashboard._draw()
                details = report_pages()[0]
                roles = {}
                for name, needle in (('path', blocker.paths[0]), ('blocker', menu.t(
                        'upgrade_worktree_' + blocker.kind + '_one'))):
                    for y, line in enumerate(details):
                        if needle in line:
                            roles[name] = screen.inch(y, line.index(needle)) & curses.A_COLOR
                result.append(dict(scenario=scenario, height=h, width=w, color=bool(menu.colors),
                                   lines=pages[0], pages=pages, path=blocker.paths[0], roles=roles,
                                   details=[line for line, _ in dashboard._discovery_result_lines(full=True)]))
            if scenario == 'worktree-backup':
                core = dashboard.snapshot.rows[0]
                checks = tuple(('4.7.3', item) for item in check_prerequisites(
                    '4.7.3', context.installation.python_version))
                core = replace(core, assessment=replace(core.assessment, prerequisites=checks,
                                                        backup_postgres_checks=(('4.7.3', 'ok'),)))
                dashboard.snapshot = replace(dashboard.snapshot, rows=(core, *dashboard.snapshot.rows[1:]))
                for h, w in ((16, 50), (45, 160)):
                    curses.resizeterm(h, w)
                    for name in ('report-plan', 'report-evidence'):
                        pages = report_pages(expand=name == 'report-evidence')
                        frame = dict(scenario=name, height=h, width=w, color=bool(menu.colors),
                                     lines=pages[0], pages=pages)
                        if w == 160 and name == 'report-evidence':
                            heading = menu.t('ut_technical_checks')
                            y, line = next((i, line) for i, line in enumerate(pages[-1]) if heading in line)
                            frame['bold_heading'] = bool(screen.inch(y, line.index(heading)) & curses.A_BOLD)
                            y, line = next((i, line) for i, line in enumerate(pages[-1]) if '>= 15.0' in line)
                            frame['status_color'] = screen.inch(y, line.index('●') + 2) & curses.A_COLOR
                            frame['value_color'] = screen.inch(y, line.index('>=')) & curses.A_COLOR
                        result.append(frame)
        fixture.context = replace(fixture.context, tags=('v4.7.3', 'v4.7.2', *fixture.context.tags))
        plan = fixture.build(target='4.7.3')
        dependency = StageDependencyReview('4.7.3', 'a' * 40, 'b' * 64, (),
                                           DependencyPreflight('passed', 'fixture', True), (), 'installed')
        plan = replace(plan, dependency_reviews=(dependency,))
        dashboard._discovery_screen = None
        dashboard.model = fixture._target_model()
        dashboard.model.select(None, '4.7.3')
        dashboard.plan_selection = dashboard.model.selection
        dashboard.plan = replace(plan, blockers=('PostgreSQL ltree: migration role cannot create the extension',),
                                 dependency_reviews=(replace(dependency, ltree='permission',
                                     ltree_details=('Synthetic service and migration role observation',)),))
        dashboard.snapshot = None
        for h, w in ((16, 50), (30, 120)):
            curses.resizeterm(h, w)
            assert dashboard._plan_matches()
            pages = report_pages(expand='focused')
            result.append(dict(scenario='ltree-guidance', height=h, width=w, color=bool(menu.colors),
                               lines=pages[0], pages=pages))
        dashboard._invalidate_plan()
        fixture.context = replace(fixture.context,
                                  installation=replace(fixture.installation, version='4.7.2'))
        patch_plan = replace(fixture.build(target='4.7.3'), dependency_reviews=(dependency,))
        for h, w in ((16, 50), (30, 120)):
            curses.resizeterm(h, w)
            for name, reviewed in (('review-crossing', plan), ('review-patch', patch_plan)):
                pages = report_pages(review=reviewed)
                result.append(dict(scenario=name, height=h, width=w, color=bool(menu.colors),
                                   lines=pages[0], pages=pages))
        for port in (None, 5432):
            dashboard.plan = fixture._mixed_ltree_plan(LtreeEvidence(
                'permission', ('Synthetic role observation',), 'synthetic-db', port))
            model = dashboard.model = fixture._target_model()
            assert model.accept(model.evaluate(model.request('listing', 'example-plugin')))
            model.select('example-plugin', '2.0.0')
            dashboard.plan_selection = model.selection
            assert dashboard._plan_matches() and not dashboard._enabled('execute')
            for h, w in ((16, 50), (30, 120)):
                curses.resizeterm(h, w)
                pages = report_pages(expand=True)
                result.append(dict(scenario='mixed-redis-ltree', height=h, width=w, color=bool(menu.colors),
                                   admin=port is not None, lines=pages[0], pages=pages))
        dashboard._invalidate_plan()
        dashboard.model, dashboard.snapshot = clean_model, clean_snapshot
        dashboard._discovery_screen = 'full'
        dashboard._discovery_states['inventory'] = 'done'
        dashboard.future = Future()
        dashboard._discovery_states.update(releases='running', suggestions='pending', assessment='pending')
        # Read actual curses cell attributes, not only the FakeScreen calls.
        # Compare low/peak phases at the same size so only the marker can vary.
        curses.resizeterm(30, 120)
        for instant in (0.2, 1.4):
            with patch('netbox_ops.tui.time.monotonic', return_value=instant):
                assert dashboard._draw()
            result.append(dict(scenario='pulse', height=30, width=120, color=bool(menu.colors),
                               lines=[screen.instr(y, 0).decode('utf-8', errors='replace').rstrip()
                                      for y in range(30)],
                               attributes=[[screen.inch(y, x) & curses.A_COLOR for x in range(119)]
                                           for y in range(30)]))
        return result
    finally:
        fixture.doCleanups()


if __name__ == '__main__':
    output = Path(sys.argv[1])
    output.write_text(json.dumps(curses.wrapper(capture, sys.argv[2]), ensure_ascii=False),
                      encoding='utf-8')
