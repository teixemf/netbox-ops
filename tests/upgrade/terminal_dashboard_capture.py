"""Capture the real curses dashboard using offline, synthetic plan data.

Run from the repository root in a terminal:
    python -m tests.upgrade.terminal_dashboard_capture /tmp/dashboard.json en
Set NO_COLOR=1 for the monochrome variant. No NetBox or network access.
"""
from __future__ import annotations

import curses
import json
import sys
from concurrent.futures import Future
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from netbox_ops.i18n import Translator
from netbox_ops.plugin_compatibility import CompatibilityEvidence
from netbox_ops.tui import CursesMenu
from netbox_ops.upgrade_dashboard import UpgradeDashboard
from netbox_ops.upgrade_discovery import Prerequisite
from netbox_ops.upgrade_targets import ReleaseAvailability, TargetAssessment, TargetRow, TargetSnapshot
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
        plugin = replace(plugin, assessment=TargetAssessment('conflict', 'verified', (
            CompatibilityEvidence('PluginConfig', 'Incompatible plugin: requires another NetBox release', 'blocks'),)))
        dashboard.snapshot = TargetSnapshot(request, request.selection, (core, plugin), 'conflict', (), False)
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
