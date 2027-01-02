"""v0.3.5: pre-restore labels, aligned table, responsive journal and live mode."""
from __future__ import annotations

import curses
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from netbox_ops import __version__
from netbox_ops.backups import BackupManager
from netbox_ops.config import DEFAULT_UNITS, Configuration
from netbox_ops.i18n import Translator
from netbox_ops.journal import JournalPanel, JournalViewport
from netbox_ops.services import ServiceState
from netbox_ops.tui import CursesMenu
from tests.helpers.fake_screen import FakeScreen


class RestoreTagTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.media = self.root/'media'
        self.media.mkdir()
        (self.media/'one.txt').write_text('old')
        self.cfg = Configuration(DEFAULT_UNITS.copy(), self.root/'backups',
                                 'netbox', 'netbox', self.media)
        self.manager = BackupManager(self.cfg)

    def test_restore_creates_labeled_media_safety_backup_with_manifest(self):
        with patch('netbox_ops.backups._version',return_value='4.4.2'), \
             patch('netbox_ops.backups.write_audit'):
            source = self.manager.backup('media').path
        (self.media/'one.txt').write_text('before restore')
        systemd=MagicMock()
        systemd.status.return_value=[]
        with patch('netbox_ops.backups.SystemdServices',return_value=systemd), \
             patch('netbox_ops.backups._django_check'), \
             patch('netbox_ops.backups.write_audit'), \
             patch('netbox_ops.backups._version',return_value='4.4.2'):
            self.manager.restore('media',source)
        self.assertEqual((self.media/'one.txt').read_text(),'old')
        backup_files=self.manager.list_backups('media')
        self.assertEqual(len(backup_files),2)
        safety=next(p for p in backup_files if '-pre-restore-' in p.name)
        with patch('netbox_ops.backups._read_archive_metadata',side_effect=AssertionError('Must use sidecar')):
            described=self.manager.describe_one(next(e for e in self.manager.quick_list() if e.path==safety))
        self.assertEqual(described.purpose,'pre_restore')
        self.assertFalse(described.legacy)
        self.assertEqual(self.manager.verify('media',safety)['purpose'],'pre_restore')
        self.assertEqual(json.loads(Path(str(safety)+'.json').read_text())['purpose'],'pre_restore')
        normal=next(e for e in self.manager.quick_list() if e.path==source)
        self.assertEqual(normal.purpose,'manual')

    def test_db_backup_explicit_safety_purpose_and_filename(self):
        def fake_dump(cfg,target):
            target.write_bytes(b'PGDMP'+b'x'*50)
        with patch('netbox_ops.backups._db_dump',side_effect=fake_dump), \
             patch('netbox_ops.backups._check_dump'), \
             patch('netbox_ops.backups.write_audit'), \
             patch('netbox_ops.backups._version',return_value='4.4.2'):
            report=self.manager._backup('db',purpose='pre_restore')
        self.assertIn('db-pre-restore-', report.path.name)
        meta=json.loads(Path(str(report.path)+'.json').read_text())
        self.assertEqual(meta['purpose'],'pre_restore')
        self.assertEqual(self.manager.quick_list()[0].purpose,'pre_restore')

    def test_rejects_unknown_purpose(self):
        with self.assertRaisesRegex(Exception,'purpose'):
            self.manager._backup('media',purpose='danger')
        self.assertFalse(self.cfg.backup_directory.exists())

    def test_backup_table_centers_headers_and_displays_tag(self):
        with patch('netbox_ops.backups._version',return_value='4.4.2'), \
             patch('netbox_ops.backups.write_audit'):
            report=self.manager._backup('media', purpose='pre_restore')
        screen=FakeScreen([curses.KEY_DOWN,27,27],dimensions=(40,160))
        menu=CursesMenu(screen,Translator('pt'))
        with patch('netbox_ops.tui.load_config',return_value=self.cfg):
            menu._backups()
        shown=' '.join(x for _,_,x,_ in screen.writes)
        self.assertIn('ETIQUETA',shown)
        self.assertIn('PRÉ-REST.',shown)
        self.assertIn('Pré-restauro',shown)
        self.assertIn(report.path.name,shown)
        self.assertTrue(any('    TIPO' in x or '    TIPO ' in x for _,_,x,_ in screen.writes))


class JournalUiTests(unittest.TestCase):
    def setUp(self):
        self.service=ServiceState('netbox','netbox.service','loaded','active','running',
                                  'enabled','1234',0,200 * 1024**2,1)
        self.states=[self.service,*[ServiceState(n,n+'.service','loaded','active','running',
                                                  'enabled','200',0,1024**2,1)
                                     for n in ('netbox-rq','nginx','postgresql','redis')]]

    def test_manage_has_operations_above_logs(self):
        screen=FakeScreen([curses.KEY_DOWN,-1,27,27],dimensions=(44,165))
        menu=CursesMenu(screen,Translator('pt'))
        systemd=MagicMock()
        systemd.status.return_value=self.states
        systemd.logs.return_value=['exemplo do journal']
        with patch('netbox_ops.tui.SystemdServices',return_value=systemd), \
             patch('netbox_ops.tui.load_config'):
            menu._manage()
        shown=' '.join(v for _,_,v,_ in screen.writes)
        self.assertIn('ÚLTIMOS LOGS',shown)
        self.assertIn('L: Live log OFF',shown)
        self.assertIn('Iniciar',shown)
        self.assertIn('Desactivar',shown)
        # Service actions are above the read-only log preview.
        log_lines=[y for y,x,v,_ in screen.writes if 'ÚLTIMOS LOGS' in v]
        action_lines=[y for y,x,v,_ in screen.writes if 'OPERAÇÕES SOBRE SERVIÇOS' in v]
        self.assertTrue(log_lines and action_lines)
        self.assertLess(min(action_lines), min(log_lines))
        systemd.logs.assert_called_once_with('netbox',50)

    def test_disabled_service_action_has_visible_focus(self):
        screen = FakeScreen([9, 27, 27, 27], dimensions=(24, 80))
        menu = CursesMenu(screen, Translator('en'))
        systemd = MagicMock()
        systemd.status.return_value = self.states
        systemd.logs.return_value = ['journal entry']
        with patch('netbox_ops.tui.SystemdServices', return_value=systemd), \
             patch('netbox_ops.tui.load_config'):
            menu._manage()
        focused = screen.frames[1]
        self.assertTrue(any(text == '›' for _, _, text, _ in focused))
        self.assertIn('Selected: 0', ' '.join(text for _, _, text, _ in focused))
        self.assertFalse(any('Marked targets:' in text for _, _, text, _ in focused))

    def test_service_marked_target_remains_clear_when_preview_moves(self):
        screen = FakeScreen([curses.KEY_DOWN, 32, curses.KEY_DOWN, 27, 27, 27],
                            dimensions=(40, 130))
        menu = CursesMenu(screen, Translator('en'))
        systemd = MagicMock()
        systemd.status.return_value = self.states
        systemd.logs.return_value = ['journal entry']
        with patch('netbox_ops.tui.SystemdServices', return_value=systemd), \
             patch('netbox_ops.tui.load_config'):
            menu._manage()
        focused = screen.frames[3]
        rows = [text for _, _, text, _ in focused if text.startswith('[x] ')]
        self.assertEqual(len(rows), 1)
        self.assertIn('netbox', rows[0])
        self.assertNotIn('netbox-rq', rows[0])
        self.assertFalse(any('Marked targets:' in text for _, _, text, _ in focused))
        self.assertIn('netbox-rq.service',
                      ' '.join(text for _, _, text, _ in focused))

    def test_enter_from_manage_focuses_integrated_log_view(self):
        screen=FakeScreen([curses.KEY_DOWN, 10, 27, 27, 27],dimensions=(44,145))
        menu=CursesMenu(screen,Translator('pt'))
        systemd=MagicMock()
        systemd.status.return_value=self.states
        systemd.logs.return_value=['exemplo']
        with patch('netbox_ops.tui.SystemdServices',return_value=systemd), \
             patch('netbox_ops.tui.load_config'):
            menu._manage()
        shown=' '.join(v for _,_,v,_ in screen.writes)
        self.assertIn('LIVE LOG',shown.upper())
        self.assertIn('netbox.service',shown)
        self.assertTrue(any('Últimos logs' in value for _, _, value, _ in screen.frames[2]))
        self.assertTrue(any('OPERAÇÕES SOBRE SERVIÇOS' in value for _, _, value, _ in screen.frames[2]))

    def test_tab_reverse_tab_and_escape_keep_services_screen(self):
        screen = FakeScreen([curses.KEY_DOWN, 9, 9, curses.KEY_BTAB, 27, 27, 27],
                            dimensions=(40, 130))
        menu = CursesMenu(screen, Translator('en'))
        systemd = MagicMock()
        systemd.status.return_value = self.states
        systemd.logs.return_value = ['line']
        with patch('netbox_ops.tui.SystemdServices', return_value=systemd), \
             patch('netbox_ops.tui.load_config'):
            menu._manage()
        self.assertTrue(any('At newest logs' in value for _, _, value, _ in screen.frames[3]))
        self.assertTrue(any('Enter Run' in value or value == 'Run'
                            for _, _, value, _ in screen.frames[4]))
        systemd.start.assert_not_called()

    def test_short_terminal_keeps_journal_accessible(self):
        screen = FakeScreen([curses.KEY_DOWN, 10, 27, 27, 27], dimensions=(16, 60))
        menu = CursesMenu(screen, Translator('en'))
        systemd = MagicMock()
        systemd.status.return_value = self.states
        systemd.logs.return_value = ['line']
        with patch('netbox_ops.tui.SystemdServices', return_value=systemd), \
             patch('netbox_ops.tui.load_config'):
            menu._manage()
        self.assertTrue(any('At newest logs' in value for _, _, value, _ in screen.frames[2]))
        self.assertTrue(any('netbox' in value for _, _, value, _ in screen.frames[2]))

    def test_viewport_preserves_reading_position_when_live_buffer_advances(self):
        from collections import deque
        panel = MagicMock()
        panel.lines = deque((str(i) for i in range(10)), maxlen=10)
        panel.sequence = 10
        viewport = JournalViewport()
        self.assertEqual(viewport.bounds(panel, 3), (7, 10))
        viewport.move(panel, 3, -3)
        self.assertEqual(list(panel.lines)[slice(*viewport.bounds(panel, 3))], ['4', '5', '6'])
        panel.lines.append('10')
        panel.sequence += 1
        self.assertEqual(list(panel.lines)[slice(*viewport.bounds(panel, 3))], ['4', '5', '6'])
        viewport.end = None
        self.assertEqual(list(panel.lines)[slice(*viewport.bounds(panel, 3))], ['8', '9', '10'])
        panel.lines.append('a long line')
        panel.sequence += 1
        viewport.horizontal(panel, 4, 8)
        self.assertEqual(viewport.column, 7)
        viewport.horizontal(panel, 4, -8)
        self.assertEqual(viewport.column, 0)

    def test_journal_preview_loads_more_than_500_records(self):
        screen = FakeScreen([*map(ord, '10000'), 10], dimensions=(24, 80))
        menu = CursesMenu(screen, Translator('en'))
        count = menu._read_number(50)
        self.assertEqual(count, 10_000)
        systemd = MagicMock()
        records = [f'record {number}' for number in range(10_000)]
        systemd.logs.return_value = records
        with JournalPanel(systemd, count=count) as panel:
            panel.select('netbox')
            panel._future.result(timeout=2)
            panel.poll()
            systemd.logs.assert_called_once_with('netbox', 10_000)
            self.assertEqual(list(panel.lines), records)

    def test_live_follower_nonblocking_reads_and_closes(self):
        read_fd,write_fd=os.pipe()
        stream=os.fdopen(read_fd,'rb',buffering=0)
        class FakePopen:
            def __init__(self):
                self.stdout=stream
                self.returncode=None
                self.terminated=False
            def poll(self):
                return None if not self.terminated else 0
            def terminate(self):
                self.terminated=True
            def wait(self,timeout=0):
                return 0
            def kill(self):
                self.terminated=True
        child=FakePopen()
        sd=MagicMock()
        sd.config.units=DEFAULT_UNITS.copy()
        sd.logs.return_value=['initial']
        try:
            with JournalPanel(sd,popen=lambda *a,**k:child) as panel:
                panel.select('netbox')
                self.assertTrue(panel.set_live(True))
                os.write(write_fd, b'2026-11-20 hello\n' + b'entry\n' * 600 + b'2026-11-20 world\n')
                panel.poll()
                self.assertEqual(len(panel.lines), 602)
                self.assertIn('2026-11-20 hello',panel.lines)
                self.assertIn('2026-11-20 world',panel.lines)
                self.assertFalse(panel.set_live(False))
            self.assertTrue(child.terminated)
        finally:
            os.close(write_fd)

    def test_locales_cover_new_labels(self):
        for lang in ('en','pt'):
            t=Translator(lang)
            for key in ('nbo_live_action','nbo_manage_hint_035','nbo_expanded_hint',
                        'nbo_tag_header','nbo_pre_restore','nbo_purpose'):
                self.assertNotIn('<',t(key))

    def test_version_format(self):
        self.assertRegex(__version__, r"^\d+\.\d+\.\d+$")


if __name__=='__main__':
    unittest.main()
