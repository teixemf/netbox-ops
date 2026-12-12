"""Exercise explicit local ltree approval and backup gates without real mutations."""
import hashlib
import os
import sys
import unittest
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from netbox_ops import upgrade_ltree as ltree
from netbox_ops.config import Configuration, DEFAULT_UNITS
from netbox_ops.i18n import Translator
from netbox_ops.migration_environment import (
    MigrationEnvironmentBinding, MigrationEnvironmentPolicy, MigrationEnvironmentSnapshot,
)
from netbox_ops.upgrade_discovery import GitWorktreeBlocker, UpgradeDiscoveryError
from netbox_ops.upgrade_execution import UpgradeExecutionError
from netbox_ops.upgrade_runtime import LtreeEvidence, _ltree_admin_sql


class LtreeInstallTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Configuration(DEFAULT_UNITS)
        self.live = SimpleNamespace(root=Path('/opt/netbox'), version='4.4.10', commit='a' * 40,
                                    python=Path('/opt/netbox/venv/bin/python'), python_version='3.12.3')
        self.identity = 'netbox|5432|1234'
        self.digest = hashlib.sha256(self.identity.encode()).hexdigest()
        self.evidence = LtreeEvidence('permission', ('public schema, local role',), self.digest, 5432)
        self.calls = Mock()
        for name in ('inspect_git_installation', 'probe_ltree', 'upgrade_recovery_pending',
                     'BackupManager', '_private_directory', '_private_file', '_sql',
                     '_ltree_admin_sql', 'write_audit'):
            self.enterContext(patch.object(ltree, name, getattr(self.calls, name)))
        self.enterContext(patch.object(ltree, 'ExclusiveLock', nullcontext))
        self.enterContext(patch.object(ltree.os, 'geteuid', return_value=0))
        self.calls.inspect_git_installation.return_value = self.live
        self.calls.probe_ltree.return_value = self.evidence
        self.calls.upgrade_recovery_pending.return_value = False
        self.calls._sql.return_value = self.identity
        self.calls._ltree_admin_sql.return_value = 'installed'
        self.backup = self.cfg.backup_directory / 'netbox-db-test.dump'
        self.manager = self.calls.BackupManager.return_value
        self.manager._backup.return_value = SimpleNamespace(kind='db', path=self.backup)
        self.manager.verify.return_value = {'kind': 'db', 'database': self.cfg.database,
                                            'netbox_version': self.live.version}
        self.review = ltree.build_ltree_review(self.cfg)

    def apply(self):
        return ltree.apply_ltree_review(self.cfg, self.review, self.review.fingerprint)

    def test_read_only_review_and_exact_approval(self):
        self.assertTrue(self.review.fingerprint)
        self.manager._backup.assert_not_called()
        self.calls._ltree_admin_sql.assert_not_called()
        with self.assertRaisesRegex(UpgradeExecutionError, 'exact ltree installation approval'):
            ltree.apply_ltree_review(self.cfg, self.review, 'wrong')
        self.manager._backup.assert_not_called()

    def test_unverified_admin_not_eligible(self):
        self.calls.probe_ltree.return_value = replace(self.evidence, admin_port=None)
        self.assertIsNone(ltree.build_ltree_review(self.cfg).fingerprint)
        with self.assertRaisesRegex(UpgradeExecutionError, 'changed after approval'):
            self.apply()
        self.manager._backup.assert_not_called()

    def test_migration_configuration_failure_does_not_recommend_extension_install(self):
        self.calls.probe_ltree.return_value = LtreeEvidence(
            'unknown', ('migration configuration failure',), self.digest,
            migration_configuration_failed=True,
        )
        review = ltree.build_ltree_review(self.cfg)
        self.assertIsNone(review.fingerprint)
        for language in ('en', 'pt'):
            t = Translator(language)
            lines = ltree.ltree_review_lines(review, t, localized=True)
            self.assertIn(t('upgrade_ltree_migration_configuration'), lines)
            self.assertNotIn(t('upgrade_ltree_admin_unavailable'), lines)

    def test_opt_in_review_never_authorizes_administrative_mutation(self):
        cfg = replace(self.cfg, migration_environment=MigrationEnvironmentPolicy(
            Path('/etc/netbox/credentials.env'), ('NETBOX_DB_PASSWORD',), Path('/etc/custom.json')))
        review = ltree.build_ltree_review(cfg)
        self.assertIsNone(review.fingerprint)
        with self.assertRaisesRegex(UpgradeExecutionError, 'not yet enabled'):
            ltree.apply_ltree_review(cfg, self.review, self.review.fingerprint)
        self.manager._backup.assert_not_called()
        self.calls._ltree_admin_sql.assert_not_called()

    def prepare_gated_admin(self):
        # Synthetic candidate only: the production gate remains false.
        self.enterContext(patch.object(ltree, '_MIGRATION_LTREE_ADMIN_ENABLED', True))
        cfg = replace(self.cfg, migration_environment=MigrationEnvironmentPolicy(
            Path('/etc/netbox/credentials.env'), ('NETBOX_DB_PASSWORD',), Path('/etc/custom.json')))
        for name in ('reload_migration_configuration', 'resolve_migration_environment',
                     'inventory_plugins', 'resolve_base_python', 'validate_upgrade_runtime',
                     'MigrationExecutionContext'):
            self.enterContext(patch.object(ltree, name, getattr(self.calls, name)))
        self.calls.reload_migration_configuration.return_value = cfg
        self.snapshot = MigrationEnvironmentSnapshot({'NETBOX_DB_PASSWORD': 'synthetic-canary'}, b'a' * 32)
        self.calls.resolve_migration_environment.return_value = self.snapshot
        self.calls.inventory_plugins.return_value = SimpleNamespace(enabled=('example_plugin',))
        self.calls.resolve_base_python.return_value = Path('/usr/bin/python3.12')
        self.calls.validate_upgrade_runtime.return_value = self.digest
        context = self.calls.MigrationExecutionContext.return_value
        context.ltree_evidence.side_effect = [
            self.evidence, LtreeEvidence('installed', (), self.digest),
        ]
        review = ltree.build_ltree_review(cfg)
        self.assertTrue(review.fingerprint)
        self.assertIsInstance(review.migration_environment_binding, MigrationEnvironmentBinding)
        return cfg, review, context

    def test_gated_admin_review_binds_revision_without_exposing_tag(self):
        cfg, review, _ = self.prepare_gated_admin()
        self.assertNotIn('synthetic-canary', repr(review))
        self.assertNotIn(review.migration_environment_binding.fingerprint_input(), repr(review))
        self.calls.probe_ltree.assert_called_with(
            cfg, self.live, snapshot=self.snapshot, base_python=Path('/usr/bin/python3.12'),
            allow_migration_admin=True)
        self.calls.resolve_migration_environment.return_value = MigrationEnvironmentSnapshot(
            {'NETBOX_DB_PASSWORD': 'synthetic-rotated'}, b'b' * 32)
        rotated = ltree.build_ltree_review(cfg)
        self.assertNotEqual(review.fingerprint, rotated.fingerprint)
        self.assertNotEqual(review.migration_environment_binding, rotated.migration_environment_binding)
        self.manager._backup.assert_not_called()
        self.calls._ltree_admin_sql.assert_not_called()

    def test_gated_admin_rotation_during_review_suppresses_approval(self):
        cfg, _, _ = self.prepare_gated_admin()
        self.calls.resolve_migration_environment.side_effect = [
            self.snapshot, MigrationEnvironmentSnapshot({'NETBOX_DB_PASSWORD': 'new'}, b'b' * 32)]
        review = ltree.build_ltree_review(cfg)
        self.assertIsNone(review.fingerprint)
        self.assertIsNone(review.migration_environment_binding)
        self.assertTrue(review.evidence.migration_configuration_failed)

    def test_gated_admin_unresolved_snapshot_inventory_and_identity_never_authorize(self):
        cfg, _, _ = self.prepare_gated_admin()
        cases = (
            (self.calls.resolve_migration_environment, None, self.snapshot),
            (self.calls.inventory_plugins, SimpleNamespace(enabled=None),
             SimpleNamespace(enabled=('example_plugin',))),
            (self.calls.probe_ltree, replace(self.evidence, identity='b' * 64), self.evidence),
        )
        for index, (mock, rejected, original) in enumerate(cases):
            with self.subTest(case=index):
                mock.return_value = rejected
                review = ltree.build_ltree_review(cfg)
                self.assertIsNone(review.fingerprint)
                self.assertIsNone(review.migration_environment_binding)
                self.assertTrue(review.evidence.migration_configuration_failed)
                mock.return_value = original
        self.manager._backup.assert_not_called()
        self.calls._ltree_admin_sql.assert_not_called()

    def test_gated_admin_worktree_changes_after_verified_backup_refuse_ddl(self):
        cfg, review, context = self.prepare_gated_admin()
        verified = self.manager.verify.return_value

        def verify_then_change(*args, **kwargs):
            self.calls.inspect_git_installation.return_value = SimpleNamespace(
                **{**vars(self.live), 'commit': 'b' * 40})
            return verified

        self.manager.verify.side_effect = verify_then_change
        with self.assertRaisesRegex(UpgradeExecutionError, 'backup:.*no automatic rollback'):
            ltree.apply_ltree_review(cfg, review, review.fingerprint)
        self.manager.verify.assert_called_once_with('db', self.backup, isolated=True)
        context.ltree_evidence.assert_not_called()
        self.calls._ltree_admin_sql.assert_not_called()

    def test_gated_admin_success_uses_isolated_clients_and_context(self):
        cfg, review, context = self.prepare_gated_admin()
        self.assertEqual(ltree.apply_ltree_review(cfg, review, review.fingerprint), self.backup)
        self.manager._backup.assert_called_once_with('db', isolated=True)
        self.manager.verify.assert_called_once_with('db', self.backup, isolated=True)
        self.calls._sql.assert_called_once_with(
            ltree._IDENTITY_SQL, database=cfg.database, cfg=cfg, isolated=True)
        self.calls._ltree_admin_sql.assert_called_once_with(
            cfg, self.identity, 5432, install=True, isolated=True)
        self.calls.MigrationExecutionContext.assert_called_once_with(
            cfg, self.live, Path('/usr/bin/python3.12'), ('example_plugin',),
            review.migration_environment_binding)
        self.assertEqual(context.ltree_evidence.call_count, 2)
        self.assertEqual(context.ltree_evidence.call_args_list[0].kwargs, {'administrative': True})
        self.assertEqual(context.ltree_evidence.call_args_list[1].kwargs, {})
        self.assertEqual(context.revalidate.call_count, 2)
        names = [item[0] for item in self.calls.mock_calls]
        ordered = ('MigrationExecutionContext', 'MigrationExecutionContext().revalidate',
                   'BackupManager()._backup', 'BackupManager().verify',
                   'MigrationExecutionContext().ltree_evidence', '_sql', '_ltree_admin_sql')
        self.assertEqual([names.index(name) for name in ordered],
                         sorted(names.index(name) for name in ordered))

    def test_gated_admin_rejects_rotated_approval_before_backup(self):
        cfg, review, _ = self.prepare_gated_admin()
        self.calls.resolve_migration_environment.return_value = MigrationEnvironmentSnapshot(
            {'NETBOX_DB_PASSWORD': 'synthetic-rotated'}, b'b' * 32)
        with self.assertRaisesRegex(UpgradeExecutionError, 'changed after approval'):
            ltree.apply_ltree_review(cfg, review, review.fingerprint)
        self.manager._backup.assert_not_called()
        self.calls._ltree_admin_sql.assert_not_called()

    def test_gated_admin_refuses_unbound_or_policy_removed(self):
        cfg, review, _ = self.prepare_gated_admin()
        for candidate_cfg, candidate in ((cfg, self.review), (self.cfg, review)):
            with self.assertRaisesRegex(UpgradeExecutionError, 'changed after approval'):
                ltree.apply_ltree_review(candidate_cfg, candidate, candidate.fingerprint)
        self.manager._backup.assert_not_called()
        self.calls._ltree_admin_sql.assert_not_called()

    def test_gated_admin_rotation_after_backup_refuses_ddl(self):
        cfg, review, context = self.prepare_gated_admin()
        context.ltree_evidence.side_effect = UpgradeExecutionError(
            'Migration environment changed after approval')
        with self.assertRaisesRegex(UpgradeExecutionError, 'backup:.*no automatic rollback'):
            ltree.apply_ltree_review(cfg, review, review.fingerprint)
        self.manager.verify.assert_called_once_with('db', self.backup, isolated=True)
        self.calls._ltree_admin_sql.assert_not_called()

    def test_gated_admin_rotation_immediately_before_ddl_refuses_install(self):
        cfg, review, context = self.prepare_gated_admin()
        context.revalidate.side_effect = [None, UpgradeExecutionError(
            'Migration environment changed after approval')]
        with self.assertRaisesRegex(UpgradeExecutionError, 'backup:'):
            ltree.apply_ltree_review(cfg, review, review.fingerprint)
        self.calls._ltree_admin_sql.assert_not_called()

    def test_gated_admin_post_ddl_rotation_reports_unverified_backup(self):
        cfg, review, context = self.prepare_gated_admin()
        context.ltree_evidence.side_effect = [self.evidence, UpgradeExecutionError(
            'Migration environment changed after approval')]
        with self.assertRaisesRegex(UpgradeExecutionError, 'backup:.*no automatic rollback'):
            ltree.apply_ltree_review(cfg, review, review.fingerprint)
        self.calls._ltree_admin_sql.assert_called_once()
        self.assertFalse(any('LTREE INSTALL OK' in str(item) for item in self.calls.write_audit.call_args_list))

    def test_recovery_pending_blocks_mutation(self):
        self.calls.upgrade_recovery_pending.return_value = True
        with self.assertRaisesRegex(UpgradeExecutionError, 'recovery is pending'):
            self.apply()
        self.manager._backup.assert_not_called()

    def test_unverified_backup_never_creates_extension(self):
        self.manager.verify.return_value = {'kind': 'db', 'database': 'other'}
        with self.assertRaisesRegex(UpgradeExecutionError, 'backup:'):
            self.apply()
        self.calls._ltree_admin_sql.assert_not_called()

    def test_changed_database_after_backup_never_creates_extension(self):
        self.calls.probe_ltree.side_effect = [self.evidence, replace(self.evidence, identity='other')]
        with self.assertRaisesRegex(UpgradeExecutionError, 'backup:'):
            self.apply()
        self.calls._ltree_admin_sql.assert_not_called()

    def test_worktree_drift_refuses_ltree_apply_before_and_after_backup(self):
        blocker = UpgradeDiscoveryError('Unrecognized file', reason='worktree', blockers=(
            GitWorktreeBlocker('untracked', 1, ('"configuration.py.bak"',)),))
        self.calls.probe_ltree.reset_mock()
        self.calls.inspect_git_installation.side_effect = blocker
        with self.assertRaises(UpgradeDiscoveryError):
            self.apply()
        self.calls.probe_ltree.assert_not_called()
        self.manager._backup.assert_not_called()
        self.calls.inspect_git_installation.side_effect = [self.live, blocker]
        with self.assertRaisesRegex(UpgradeExecutionError, 'backup:') as error:
            self.apply()
        self.assertIs(error.exception.__cause__, blocker)
        self.manager.verify.assert_called_once()
        self.calls._ltree_admin_sql.assert_not_called()

    def test_success_requires_verified_backup_and_post_install_probe(self):
        installed = LtreeEvidence('installed', (), self.digest)
        self.calls.probe_ltree.side_effect = [self.evidence, self.evidence, installed]
        self.assertEqual(self.apply(), self.backup)
        self.calls._ltree_admin_sql.assert_called_once_with(self.cfg, self.identity, 5432, install=True)
        names = [call[0] for call in self.calls.mock_calls]
        ordered = ['BackupManager()._backup', 'BackupManager().verify', '_ltree_admin_sql']
        self.assertEqual([names.index(n) for n in ordered], sorted(names.index(n) for n in ordered))
        self.assertEqual(self.calls.probe_ltree.call_count, 4)

    def test_unusable_post_install_reports_backup_no_rollback(self):
        self.calls.probe_ltree.side_effect = [
            self.evidence, self.evidence, LtreeEvidence('unusable', (), self.digest),
        ]
        with self.assertRaisesRegex(UpgradeExecutionError, 'no automatic rollback'):
            self.apply()
        self.calls._ltree_admin_sql.assert_called_once()


class LocalAdminSqlTests(unittest.TestCase):
    def test_fixed_local_connection_and_read_only_review(self):
        cfg = Configuration(DEFAULT_UNITS, postgres_port=5432)
        runner = Mock(return_value=SimpleNamespace(returncode=0, stdout='t'))
        with patch.dict(os.environ, {}, clear=True), patch('netbox_ops.upgrade_runtime.pg_binary', return_value=sys.executable):
            self.assertEqual(_ltree_admin_sql(cfg, 'netbox|5432|1234', 5432, runner=runner), 't')
            command = runner.call_args.args[0]
            self.assertIn('/var/run/postgresql', command)
            self.assertIn('nbo_identity=netbox|5432|1234', command)
            self.assertIn('BEGIN READ ONLY', runner.call_args.kwargs['input'])
            self.assertNotIn('CREATE EXTENSION', runner.call_args.kwargs['input'])
            runner.return_value.stdout = 'installed'
            self.assertEqual(_ltree_admin_sql(cfg, 'netbox|5432|1234', 5432, install=True, runner=runner), 'installed')
            script = runner.call_args.kwargs['input']
            self.assertIn('CREATE EXTENSION IF NOT EXISTS ltree WITH SCHEMA public;', script)
            self.assertIn('has_schema_privilege', script)
            self.assertNotIn('GRANT ', script)
            self.assertNotIn('DROP EXTENSION', script)

    def test_isolated_admin_scrubs_caller_and_uses_verified_client(self):
        cfg = Configuration(DEFAULT_UNITS, postgres_port=5432)
        runner = Mock(return_value=SimpleNamespace(returncode=0, stdout='installed'))
        with patch.dict(os.environ, {'PGHOST': 'other-server', 'NETBOX_DB_PASSWORD': 'synthetic-canary',
                                     'PATH': '/untrusted'}, clear=True), patch(
                'netbox_ops.upgrade_runtime._isolated_pg_binary', return_value=sys.executable) as binary:
            self.assertEqual(_ltree_admin_sql(
                cfg, 'netbox|5432|1234', 5432, install=True, isolated=True, runner=runner), 'installed')
        binary.assert_called_once_with('psql', cfg)
        args, kwargs = runner.call_args
        self.assertEqual(set(kwargs['env']), {'PATH', 'HOME', 'LANG'})
        self.assertNotIn('/untrusted', kwargs['env']['PATH'])
        self.assertIn('-i', args[0])
        self.assertIn('/var/run/postgresql', args[0])
        self.assertNotIn('synthetic-canary', repr(runner.call_args))
        self.assertNotIn('other-server', repr(runner.call_args))
        self.assertIn('CREATE EXTENSION IF NOT EXISTS ltree WITH SCHEMA public;', kwargs['input'])

    def test_remote_environment_or_wrong_identity_never_runs_psql(self):
        cfg = Configuration(DEFAULT_UNITS, postgres_port=5432)
        runner = Mock()
        with patch.dict(os.environ, {'PGHOST': 'other-server'}, clear=True):
            with self.assertRaises(UpgradeExecutionError):
                _ltree_admin_sql(cfg, 'netbox|5432|1234', 5432, install=True, runner=runner)
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(UpgradeExecutionError):
                _ltree_admin_sql(cfg, 'other|5432|1234', 5432, install=True, runner=runner)
        runner.assert_not_called()
