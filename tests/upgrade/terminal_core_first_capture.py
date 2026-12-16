"""Real curses captures of the issue #282 controlled metadata transitions."""
from __future__ import annotations

import curses
import json
import sys
from pathlib import Path
from unittest.mock import patch

from netbox_ops.i18n import Translator
from netbox_ops.tui import CursesMenu
from netbox_ops.upgrade_dashboard import UpgradeDashboard
from tests.upgrade.test_upgrade_targets import TargetModelTests


def capture(screen, language):
    fixture = TargetModelTests()
    fixture.setUp()
    try:
        model, name, prerequisites = fixture.issue_282_fixture()
        menu = CursesMenu(screen, Translator(language))
        menu._init_screen()
        dashboard = UpgradeDashboard(menu)
        dashboard.model = model
        frames = []

        def lines(height):
            return [screen.instr(y, 0).decode('utf-8', errors='replace').rstrip()
                    for y in range(height)]

        with (patch('netbox_ops.upgrade_targets.check_prerequisites', side_effect=prerequisites),
              patch.object(model, 'review_paths', return_value=())):
            fixture.run_request(model, 'listing', name)
            model.select(name, '1.1.5')
            for core, plugin, expected in (
                ('4.7.7', '1.1.5', ('conflict', 'unchecked')),
                ('4.4.10', '1.1.5', ('supported', 'conflict')),
                ('4.4.10', '1.1.4', ('supported', 'supported')),
            ):
                model.select(None, core)
                model.select(name, plugin)
                dashboard.snapshot = fixture.run_request(model)
                rows = dashboard._rows()
                assert tuple(row.assessment.status for row in rows) == expected
                assert not dashboard._enabled('execute')
                for height, width in ((34, 140), (16, 50), (34, 140)):
                    curses.resizeterm(height, width)
                    for index, row in enumerate(rows):
                        dashboard.cursor = index
                        assert dashboard._draw()
                        widths, gap = dashboard._table_widths(rows, width - 6)
                        # The selected row is always visible; at minimum size
                        # the plugin group can scroll independently.
                        y = 8 if index == 1 and dashboard.scroll == 0 else 5
                        target_x = 3 + sum(widths[:2]) + 2 * gap
                        status_x = 3 + sum(widths[:3]) + 3 * gap
                        status = '-' if row.assessment.deferred else menu.t('ut_' + expected[index])
                        target = ('*' if row.target != row.current else '') + row.target
                        style = {'conflict': 'failure', 'supported': 'success', 'unchecked': 'muted'}[expected[index]]
                        attr = menu.colors.get(style + '_panel', menu.colors.get(style, 0)) & curses.A_COLOR
                        frames.append(dict(
                            scenario=f'{core}/{plugin}/{index}', height=height, width=width,
                            color=bool(menu.colors), lines=lines(height),
                            actual_status=screen.instr(y, status_x, len(status)).decode(),
                            expected_status=status,
                            actual_target=screen.instr(y, target_x, len(target)).decode(),
                            expected_target=target,
                            actual_attr=screen.inch(y, status_x) & curses.A_COLOR, expected_attr=attr,
                        ))
                if rows[1].assessment.deferred:
                    # Actual read-only expanded component evidence, dismissed by Escape.
                    curses.ungetch(27)
                    curses.ungetch(10)
                    curses.ungetch(curses.KEY_END)
                    dashboard._details(rows[1])
                    frames.append(dict(scenario='details', height=34, width=140,
                                       color=bool(menu.colors), lines=lines(34)))
        return frames
    finally:
        fixture.doCleanups()


if __name__ == '__main__':
    Path(sys.argv[1]).write_text(json.dumps(curses.wrapper(capture, sys.argv[2]), ensure_ascii=False),
                                 encoding='utf-8')
