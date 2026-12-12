"""Offline tests: no systemd or PostgreSQL changes."""
import io
import json
import os
import stat
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from netbox_ops.backups import (BackupError, BackupManager, _create_archive, _db_dump,
                                _isolated_pg_binary, _pg, _sql,
                                _validate_archive, _services_stop_for_restore, _services_restart_after)
from netbox_ops.config import DEFAULT_UNITS, Configuration, ConfigError, load_config
from netbox_ops.cli import build_parser, perform_backup_action
from netbox_ops.i18n import Translator


class FileBackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.configfile = self.base / 'configuration.py'
        self.configfile.write_text("SECRET_KEY = 'EXAMPLE'\n")
        self.configfile.chmod(0o600)
        self.media = self.base / 'media'
        self.media.mkdir()
        self.photo = self.media / 'photo.txt'
        self.photo.write_text('original')
        self.store = self.base / 'backups'
        self.cfg = Configuration(DEFAULT_UNITS.copy(), self.store, 'netbox', 'netbox', self.media)
        self.ops = BackupManager(self.cfg)

    def _mock_ops(self):
        # Suppress actual external services and audit, not file-system changes
        sys = MagicMock()
        sys.status.return_value = []
        return (patch('netbox_ops.backups.SystemdServices', return_value=sys),
                patch('netbox_ops.backups._django_check'),
                patch('netbox_ops.backups.write_audit'),
                patch('netbox_ops.backups._version', return_value='4.4.1'))

    def test_files_archive_and_restore(self):
        events = []
        with patch('netbox_ops.backups.write_audit'), patch('netbox_ops.backups._version', return_value='4.4.1'):
            result = self.ops.backup('media', task_progress=events.append)
        states = {e.task.phase: e.state for e in events}
        self.assertEqual(states['dump_db'], 'not_applicable')
        self.assertEqual(states['archive_media'], 'done')
        self.assertEqual(states['verify'], 'done')
        self.assertEqual(events[-1].done, events[-1].total)
        events.clear()
        self.assertTrue(result.path.name.endswith('.media.tar.gz'))
        self.assertEqual(stat.S_IMODE(result.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.store.stat().st_mode), 0o700)
        manifest = self.ops.verify('media', result.path)
        self.assertEqual(manifest['netbox_version'], '4.4.1')
        self.assertIn('payload/media/photo.txt', manifest['files'])
        self.assertNotIn('payload/configuration', manifest['files'])
        self.configfile.write_text('modified')
        self.photo.write_text('changed')
        with self._mock_ops()[0], self._mock_ops()[1], self._mock_ops()[2], self._mock_ops()[3]:
            report = self.ops.restore('media', result.path, task_progress=events.append)
        states = {e.task.phase: e.state for e in events}
        self.assertEqual(states['extract_media'], 'done')
        self.assertEqual(states['stage_db'], 'not_applicable')
        self.assertEqual(states['verify_application'], 'not_applicable')
        self.assertEqual(states['restart_services'], 'skipped')
        self.assertEqual(events[-1].done, events[-1].total)
        self.assertEqual(report.kind, 'media')
        self.assertEqual(self.configfile.read_text(), 'modified')
        self.assertEqual(self.photo.read_text(), 'original')
        self.assertEqual(stat.S_IMODE(self.configfile.stat().st_mode), 0o600)
        self.assertEqual(len(self.ops.list_backups('media')), 2)  # includes pre-restore safety copy

    def test_recovery_restore_preserves_marker_and_stopped_writers(self):
        marker = self.base / 'upgrade.pending'
        marker.write_text('recovery evidence')
        systemd = MagicMock()
        systemd.status.return_value = [
            SimpleNamespace(name='netbox', loaded='loaded', active='inactive'),
            SimpleNamespace(name='netbox-rq', loaded='loaded', active='inactive'),
        ]
        with patch('netbox_ops.services.UPGRADE_PENDING_PATH', marker), \
             patch('netbox_ops.backups.SystemdServices', return_value=systemd), \
             patch('netbox_ops.backups.write_audit'), \
             patch('netbox_ops.backups._version', return_value='4.4.1'):
            result = self.ops.backup('media')
            self.photo.write_text('changed')
            report = self.ops.restore('media', result.path)
        self.assertEqual(self.photo.read_text(), 'original')
        self.assertIn('recovery remains pending', report.detail)
        self.assertEqual(marker.read_text(), 'recovery evidence')
        systemd.start.assert_not_called()

    def test_sha_tamper_is_rejected_before_changes(self):
        with patch('netbox_ops.backups.write_audit'), patch('netbox_ops.backups._version', return_value='4.4.1'):
            result = self.ops.backup('media')
        altered = self.base / 'altered.tar.gz'
        with tarfile.open(result.path, 'r:gz') as src, tarfile.open(altered, 'w:gz') as dst:
            for info in src:
                if info.name == 'payload/media/photo.txt':
                    data = b'corrupt!'
                    dst.addfile(info, io.BytesIO(data))
                else:
                    dst.addfile(info, src.extractfile(info) if info.isfile() else None)
        with self.assertRaisesRegex(BackupError, 'Checksum mismatch'):
            self.ops.verify('media', altered)
        self.assertIn('EXAMPLE', self.configfile.read_text())

    def test_refuses_symlink_artifacts(self):
        (self.media / 'link').symlink_to(self.configfile)
        with patch('netbox_ops.backups.write_audit'), patch('netbox_ops.backups._version', return_value='4.4.1'):
            with self.assertRaisesRegex(BackupError, 'Symlink'):
                self.ops.backup('media')
        self.assertEqual(self.ops.list_backups('media'), [])

    def test_archive_rejects_path_traversal(self):
        malicious = self.base / 'malicious.tar.gz'
        manifest = {'tool': 'netbox-ops', 'format': 1, 'kind': 'media',
                    'artifacts': [{'id': 'media', 'kind': 'dir'}], 'files': {}}
        payload = json.dumps(manifest).encode()
        with tarfile.open(malicious, 'w:gz') as archive:
            entry = tarfile.TarInfo('payload/media/../../etc/passwd')
            entry.size = 0
            archive.addfile(entry, io.BytesIO(b''))
            note = tarfile.TarInfo('manifest.json')
            note.size = len(payload)
            archive.addfile(note, io.BytesIO(payload))
        with self.assertRaisesRegex(BackupError, 'Unsafe'):
            _validate_archive(malicious, 'media', self.cfg)

    def test_unknown_artifacts_are_blocked(self):
        with patch('netbox_ops.backups.write_audit'), patch('netbox_ops.backups._version', return_value='4.4.1'):
            archive = self.ops.backup('media').path
        # A valid archive does not depend on any secret configuration artifact.
        self.assertEqual({a['id'] for a in self.ops.verify('media', archive)['artifacts']}, {'media'})

    def test_rejects_untrusted_root_and_no_extra_backups(self):
        self.store.mkdir(mode=0o777)
        self.store.chmod(0o777)
        with self.assertRaisesRegex(BackupError, '0700'):
            self.ops.backup('media')

    def test_media_restore_skips_django_migration_check(self):
        with patch('netbox_ops.backups.write_audit'), patch('netbox_ops.backups._version', return_value='4.4.1'):
            source = self.ops.backup('media').path
        self.configfile.write_text('before restore')
        self.photo.write_text('before file')
        systemd = MagicMock()
        systemd.status.return_value = []
        with patch('netbox_ops.backups.SystemdServices', return_value=systemd), \
             patch('netbox_ops.backups._django_check', side_effect=AssertionError('must skip migration check')), \
             patch('netbox_ops.backups.write_audit'), \
             patch('netbox_ops.backups._version', return_value='4.4.1'):
            self.ops.restore('media', source)
        self.assertEqual(self.configfile.read_text(), 'before restore')
        self.assertEqual(self.photo.read_text(), 'original')

    def test_combined_backup_restarts_services_after_archive_failure(self):
        events, legacy = [], []
        active = MagicMock()
        active.name, active.active = 'netbox', 'active'
        inactive = MagicMock()
        inactive.name, inactive.active = 'netbox-rq', 'inactive'
        systemd = MagicMock()
        systemd.status.return_value = [active, inactive]
        with patch('netbox_ops.backups.SystemdServices', return_value=systemd), \
             patch('netbox_ops.backups._db_dump', side_effect=BackupError('disk full')), \
             patch('netbox_ops.backups._version', return_value='4.4.1'), \
             patch('netbox_ops.backups.write_audit'):
            with self.assertRaisesRegex(BackupError, 'disk full'):
                self.ops.backup('combined', progress=lambda *args: legacy.append(args),
                                task_progress=events.append)
        states = {e.task.phase: e.state for e in events}
        self.assertEqual(states['dump_db'], 'failed')
        self.assertEqual(states['archive_media'], 'not_run')
        self.assertEqual(states['cleanup_backup'], 'done')
        self.assertEqual(states['restart_services'], 'done')
        self.assertFalse(any(event[0] == 'complete' for event in legacy))
        systemd.stop.assert_called_once_with(['netbox'])
        systemd.start.assert_called_once_with(['netbox'])
        self.assertFalse(self.ops.list_backups('combined'))

    def test_combined_backup_quiesces_writers_and_restores_original_service_state(self):
        events, legacy = [], []
        active = MagicMock(name='netbox')
        active.name, active.active = 'netbox', 'active'
        inactive = MagicMock(name='netbox-rq')
        inactive.name, inactive.active = 'netbox-rq', 'inactive'
        systemd = MagicMock()
        systemd.status.return_value = [active, inactive]
        def fake_dump(cfg, target):
            target.write_bytes(b'PGDMP_FAKE_ARCHIVE')
        with patch('netbox_ops.backups.SystemdServices', return_value=systemd), \
             patch('netbox_ops.backups._db_dump', side_effect=fake_dump), \
             patch('netbox_ops.backups._version', return_value='4.4.1'), \
             patch('netbox_ops.backups.write_audit'):
            result = self.ops.backup('combined', progress=lambda *args: legacy.append(args),
                                     task_progress=events.append)
        self.assertEqual(events[-1].task.phase, 'restart_services')
        self.assertEqual(events[-1].state, 'done')
        self.assertEqual(events[-1].done, events[-1].total)
        self.assertEqual(legacy[-1][0], 'complete')
        self.assertEqual(result.kind, 'combined')
        systemd.stop.assert_called_once_with(['netbox'])
        systemd.start.assert_called_once_with(['netbox'])
        self.assertIn('database/netbox.dump', self.ops.verify('combined', result.path)['files'])

    def test_combined_backup_restart_failure_does_not_emit_complete(self):
        active = MagicMock()
        active.name, active.active = 'netbox', 'active'
        systemd = MagicMock()
        systemd.status.return_value = [active]
        systemd.start.side_effect = BackupError('restart failed')
        events, legacy = [], []

        def fake_dump(cfg, target):
            target.write_bytes(b'PGDMP_FAKE_ARCHIVE')

        with (patch('netbox_ops.backups.SystemdServices', return_value=systemd),
              patch('netbox_ops.backups._db_dump', side_effect=fake_dump),
              patch('netbox_ops.backups._version', return_value='4.4.1'),
              patch('netbox_ops.backups.write_audit')):
            with self.assertRaisesRegex(BackupError, 'restart failed'):
                self.ops.backup('combined', progress=lambda *args: legacy.append(args),
                                task_progress=events.append)
        states = {e.task.phase: e.state for e in events}
        self.assertEqual(states['finalize'], 'done')
        self.assertEqual(states['restart_services'], 'failed')
        self.assertFalse(any(event[0] == 'complete' for event in legacy))

    def test_combined_archive_metadata_and_listing(self):
        def fake_dump(cfg, target):
            target.write_bytes(b'PGDMP_FAKE_ARCHIVE')
        systemd = MagicMock()
        systemd.status.return_value = []
        with patch('netbox_ops.backups.SystemdServices', return_value=systemd), \
             patch('netbox_ops.backups._db_dump', side_effect=fake_dump), \
             patch('netbox_ops.backups._version', return_value='4.4.1'), \
             patch('netbox_ops.backups.write_audit'):
            report = self.ops.backup('combined')
        self.assertTrue(report.path.name.endswith('.combined.tar.gz'))
        self.assertTrue(report.path.name.startswith('netbox-combined-'))
        self.assertEqual(self.ops.classify(report.path), 'combined')
        self.assertEqual(self.ops.list_backups('combined'), [report.path])
        self.assertEqual(self.ops.verify('combined', report.path)['kind'], 'combined')
        sidecar = json.loads(Path(str(report.path) + '.json').read_text())
        self.assertEqual(sidecar['kind'], 'combined')
        self.assertFalse(self.ops.describe_one(self.ops.quick_list()[0]).legacy)
        with self.assertRaisesRegex(BackupError, 'compatible'):
            self.ops.verify('full', report.path)

    def test_historical_full_archive_remains_readable_and_verifiable(self):
        self.store.mkdir(mode=0o700)
        dump = self.base / 'db.dump'
        dump.write_bytes(b'PGDMP_FAKE_ARCHIVE')
        old = self.store / 'netbox-full-pre-restore-20261120T120000Z-abc123.full.tar.gz'
        with patch('netbox_ops.backups._version', return_value='4.4.1'):
            _create_archive(self.cfg, old, 'full', dump, 'pre_restore')
        self.assertEqual(self.ops.classify(old), 'full')
        self.assertEqual(self.ops.backup_purpose(old), 'pre_restore')
        self.assertEqual(self.ops.list_backups('full'), [old])
        self.assertIn(old, self.ops.list_backups())
        self.assertEqual(self.ops.verify('full', old)['kind'], 'full')
        entry = self.ops.describe_one(self.ops.quick_list()[0])
        self.assertEqual(entry.kind, 'full')
        self.assertEqual(entry.purpose, 'pre_restore')
        self.assertFalse(entry.legacy)
        with self.assertRaisesRegex(BackupError, 'compatible'):
            self.ops.verify('combined', old)

    def test_full_creation_is_disabled_but_restore_kind_remains_supported(self):
        with patch('netbox_ops.backups._require_root'):
            with self.assertRaisesRegex(BackupError, 'Invalid backup kind'):
                self.ops.backup('full')
        with patch('netbox_ops.backups._require_root'):
            with self.assertRaises(FileNotFoundError):
                self.ops.restore('full', self.base / 'missing.full.tar.gz', only='db')

    def test_db_restore_preserves_previous_database(self):
        events = []
        source = self.base / 'external.dump'
        source.write_bytes(b'PGDMP_FAKE_ARCHIVE')
        systemd = MagicMock()
        systemd.status.return_value = []
        def fake_dump(cfg, target):
            target.write_bytes(b'PGDMP_SAFETY_DUMP')
        with patch('netbox_ops.backups.SystemdServices', return_value=systemd), \
             patch('netbox_ops.backups._db_dump', side_effect=fake_dump), \
             patch('netbox_ops.backups._check_dump'), \
             patch('netbox_ops.backups._preflight_db'), \
             patch('netbox_ops.backups._stage_db', return_value='nbo_stage_fake'), \
             patch('netbox_ops.backups._rename_db') as rename, \
             patch('netbox_ops.backups._terminate'), \
             patch('netbox_ops.backups._django_check'), \
             patch('netbox_ops.backups._version', return_value='4.4.1'), \
             patch('netbox_ops.backups.write_audit'):
            report = self.ops.restore('db', source, accept_unknown=True, task_progress=events.append)
        states = {e.task.phase: e.state for e in events}
        self.assertEqual(states['extract_media'], 'not_applicable')
        self.assertFalse(any(e.task.phase == 'extract_media' and e.state == 'done' for e in events))
        self.assertEqual(states['stage_db'], 'done')
        self.assertEqual(states['verify_application'], 'done')
        self.assertEqual(events[-1].done, events[-1].total)
        self.assertIn('Previous database preserved', report.detail)
        self.assertEqual(rename.call_count, 2)
        self.assertEqual(rename.call_args_list[0].args[0], 'netbox')
        self.assertEqual(rename.call_args_list[1].args[1], 'netbox')
        self.assertEqual(len(self.ops.list_backups('db')), 1)

    def test_failed_migrations_leave_active_database_unchanged(self):
        events = []
        source = self.base / 'external.dump'
        source.write_bytes(b'PGDMP_FAKE_ARCHIVE')
        systemd = MagicMock()
        systemd.status.return_value = []
        def fake_dump(cfg, target):
            target.write_bytes(b'PGDMP_SAFETY_DUMP')
        with patch('netbox_ops.backups.SystemdServices', return_value=systemd), \
             patch('netbox_ops.backups._db_dump', side_effect=fake_dump), \
             patch('netbox_ops.backups._check_dump'), \
             patch('netbox_ops.backups._preflight_db'), \
             patch('netbox_ops.backups._stage_db', return_value='nbo_stage_fake'), \
             patch('netbox_ops.backups._rename_db') as rename, \
             patch('netbox_ops.backups._terminate') as terminate, \
             patch('netbox_ops.backups._drop_db') as drop, \
             patch('netbox_ops.backups._django_check', side_effect=BackupError('migration mismatch')) as django, \
             patch('netbox_ops.backups._version', return_value='4.4.1'), \
             patch('netbox_ops.backups.write_audit'):
            with self.assertRaisesRegex(BackupError, 'migration mismatch'):
                self.ops.restore('db', source, accept_unknown=True, task_progress=events.append)
        states = {e.task.phase: e.state for e in events}
        self.assertEqual(states['verify_application'], 'failed')
        self.assertEqual(states['stop_services'], 'not_run')
        self.assertEqual(states['replace'], 'not_run')
        self.assertEqual(states['cleanup_db'], 'done')
        django.assert_called_once_with(self.cfg, 'nbo_stage_fake')
        rename.assert_not_called()
        terminate.assert_not_called()
        systemd.stop.assert_not_called()
        drop.assert_called_once_with('nbo_stage_fake', cfg=self.cfg)
        self.assertEqual(self.ops.list_backups('db'), [])

    def test_isolated_backup_and_identity_clients_share_clean_local_target(self):
        cfg = Configuration(DEFAULT_UNITS, self.store, postgres_port=5544)
        target = self.base / 'synthetic.dump'

        def run(argv, **kwargs):
            if '/usr/bin/pg_dump' in argv:
                kwargs['stdout'].write(b'PGDMP' + b'x' * 16)
            return SimpleNamespace(returncode=0, stdout=b'netbox|5544|1234.5', stderr=b'')

        with patch.dict(os.environ, {'NETBOX_DB_PASSWORD': 'caller-canary', 'PGHOST': 'caller-host',
                                    'PGPORT': '1111', 'PGPASSWORD': 'caller-password'}), \
                patch('netbox_ops.backups._isolated_pg_binary',
                      side_effect=lambda name, cfg: '/usr/bin/' + name), \
                patch('netbox_ops.backups.subprocess.run', side_effect=run) as runner:
            self.assertEqual(_sql('SELECT 1', database='netbox', cfg=cfg, isolated=True),
                             'netbox|5544|1234.5')
            _db_dump(cfg, target, isolated=True)
            self.assertEqual(len(runner.call_args_list), 3)
            for call in runner.call_args_list:
                self.assertEqual(set(call.kwargs['env']), {'PATH', 'HOME', 'LANG'})
                self.assertNotIn('caller-', repr(call))
            for call in runner.call_args_list[:2]:
                command = call.args[0]
                self.assertEqual(command[:6], ['/usr/sbin/runuser', '-u', 'postgres', '--',
                                                '/usr/bin/env', '-i'])
                self.assertIn('--host=/var/run/postgresql', command)
                self.assertIn('--username=postgres', command)
                self.assertIn('--no-password', command)
                self.assertEqual(command[command.index('--port') + 1], '5544')
                self.assertIn('netbox', command)
            self.assertEqual(runner.call_args_list[2].args[0][:2], ['/usr/bin/pg_restore', '--list'])
            self.assertEqual(os.environ['PGPASSWORD'], 'caller-password')

    def test_isolated_database_client_failure_does_not_disclose_output(self):
        with patch('netbox_ops.backups._isolated_pg_binary', return_value='/usr/bin/psql'), \
                patch('netbox_ops.backups.subprocess.run',
                      return_value=SimpleNamespace(returncode=1, stderr=b'synthetic-canary')):
            with self.assertRaisesRegex(BackupError, '^Isolated PostgreSQL client failed$'):
                _sql('SELECT 1', cfg=self.cfg, isolated=True)

    def test_isolated_database_spawn_failures_redact_exception_details(self):
        for failure in (OSError('synthetic-private-exception'),
                        subprocess.TimeoutExpired(['synthetic-private-argument'], 1,
                                                  stderr=b'synthetic-private-stderr')):
            with self.subTest(failure=type(failure).__name__), patch(
                    'netbox_ops.backups._isolated_pg_binary', return_value='/usr/bin/psql'), patch(
                    'netbox_ops.backups.subprocess.run', side_effect=failure):
                with self.assertRaises(BackupError) as error:
                    _sql('SELECT 1', cfg=self.cfg, isolated=True)
                self.assertEqual(str(error.exception), 'Isolated PostgreSQL client unavailable or timed out')
                self.assertTrue(error.exception.__suppress_context__)
                self.assertNotIn('synthetic-private', repr(error.exception))

    def test_isolated_database_refuses_restore_and_relative_executable(self):
        with patch('netbox_ops.backups.subprocess.run') as run, patch(
                'netbox_ops.backups.pg_binary', return_value='synthetic-private-psql') as resolve:
            with self.assertRaises(BackupError) as unsupported:
                _pg('pg_restore', '--version', cfg=self.cfg, isolated=True)
            self.assertEqual(str(unsupported.exception), 'Unsupported isolated PostgreSQL client')
            resolve.assert_not_called()
            with self.assertRaises(BackupError) as error:
                _sql('SELECT 1', cfg=self.cfg, isolated=True)
            self.assertEqual(str(error.exception), 'Cannot verify isolated PostgreSQL client executable')
            run.assert_not_called()

    @unittest.skipUnless(os.geteuid() == 0, 'disposable root fixture required')
    def test_isolated_database_executable_checks_resolved_path_and_ancestors(self):
        with tempfile.TemporaryDirectory(dir='/root', prefix='nbo-pg-client-') as temp:
            root = Path(temp)
            directory = root / 'bin'
            directory.mkdir(mode=0o700)
            binary = directory / 'psql'
            binary.write_text('fixture only; never executed')
            binary.chmod(0o700)
            alias = root / 'psql'
            alias.symlink_to(binary)
            with patch('netbox_ops.backups.pg_binary', return_value=str(alias)) as resolve, patch(
                    'netbox_ops.backups.subprocess.run') as run:
                self.assertEqual(_isolated_pg_binary('psql', self.cfg), str(alias))
                self.assertNotIn('synthetic-caller', resolve.call_args.kwargs['search_path'])
                for target, mode in ((binary, 0o600), (binary, 0o722), (directory, 0o770)):
                    original = stat.S_IMODE(target.stat().st_mode)
                    try:
                        target.chmod(mode)
                        with self.assertRaises(BackupError) as error:
                            _isolated_pg_binary('psql', self.cfg)
                        self.assertEqual(str(error.exception), 'Cannot verify isolated PostgreSQL client executable')
                    finally:
                        target.chmod(original)
                binary.unlink()
                with self.assertRaises(BackupError):
                    _isolated_pg_binary('psql', self.cfg)
                run.assert_not_called()

    def test_db_archive_format_guard_precedes_psql(self):
        bad = self.base / 'bad.dump'
        bad.write_bytes(b'not-a-postgres-dump')
        with patch('netbox_ops.backups._run') as run:
            with self.assertRaisesRegex(BackupError, 'PGDMP'):
                self.ops.verify('db', bad)
            run.assert_not_called()


class PendingRecoveryBackupTests(unittest.TestCase):
    def test_pending_recovery_requires_stopped_writers_and_does_not_restart(self):
        systemd = MagicMock()
        systemd.status.return_value = [
            SimpleNamespace(name='netbox', loaded='loaded', active='inactive'),
            SimpleNamespace(name='netbox-rq', loaded='loaded', active='inactive'),
        ]
        with patch('netbox_ops.backups.upgrade_recovery_pending', return_value=True):
            self.assertEqual(_services_stop_for_restore(systemd), [])
            systemd.status.return_value[0].active = 'active'
            with self.assertRaisesRegex(BackupError, 'stop both writers'):
                _services_stop_for_restore(systemd)
        systemd.start.assert_not_called()
        systemd.stop.assert_not_called()

    def test_restore_restart_cannot_bypass_pending_recovery(self):
        systemd = MagicMock()
        with patch('netbox_ops.services.upgrade_recovery_pending', return_value=True):
            with self.assertRaisesRegex(BackupError, 'recovery is pending'):
                _services_restart_after(systemd, ['netbox'])
        systemd.start.assert_not_called()
