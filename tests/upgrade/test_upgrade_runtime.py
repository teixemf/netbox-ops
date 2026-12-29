"""Read-only runtime preflight tests with all external processes mocked."""
import json
import os
import pickle

import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from netbox_ops.backups import BackupError, observe_backup_postgres_version
from netbox_ops.config import Configuration, migration_configuration_identity
from netbox_ops.upgrade_execution import UpgradeExecutionError, validate_netbox_only_pins
from netbox_ops.migration_environment import (
    MigrationEnvironmentPolicy, MigrationEnvironmentSnapshot, MigrationEnvironmentError,
    MigrationEnvironmentReason, ServiceCredentials,
)
from netbox_ops.upgrade_runtime import (
    LtreeObservation, MigrationExecutionContext, _diagnostic_probe, _probe_failure, observe_backup_ltree,
    probe_ltree, validate_upgrade_runtime, verify_service_credentials,
)


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        base = Path(directory.name).resolve()
        media = base / 'media'
        media.mkdir()
        backups = base / 'backups'
        backups.mkdir()
        self.cfg = Configuration(
            units={name: name + '.service' for name in
                   ('netbox', 'netbox-rq', 'nginx', 'postgresql', 'redis')},
            media_directory=media, backup_directory=backups,
        )
        root = Path('/opt/netbox')
        self.installation = SimpleNamespace(root=root, python=root / 'venv/bin/python')
        self.runtime = SimpleNamespace(
            python=self.installation.python, working_directory=root / 'netbox',
            username='netbox', environment={'SECRET': 'never log this'},
        )
        self.discover = Mock(return_value=self.runtime)
        self.sql = Mock(return_value='netbox|5432|1234.5')
        self.runner = Mock(return_value=SimpleNamespace(
            returncode=0, stdout='netbox|5432|1234.5',
        ))
        self.enterContext(patch('netbox_ops.upgrade_runtime.pwd.getpwnam', return_value=
                                SimpleNamespace(pw_uid=1001, pw_gid=1001, pw_name='netbox')))
        self.enterContext(patch('netbox_ops.upgrade_runtime.os.getgrouplist', return_value=[1001]))

    def test_local_backup_observations_only_use_fixed_read_only_catalogue_queries(self):
        cfg = replace(self.cfg, database='backup_target', postgres_port=55432)
        with patch('netbox_ops.backups._pg', side_effect=[
            'backup_target|16.4 (fixture)', 'backup_target|t|t',
            'backup_target|f|t', 'backup_target|f|f', 'other_database|t|t',
            BackupError('private output\x1b[2J'), 'backup_target|16.4\nprivate',
            'other_database|16.4', BackupError('authentication unavailable'),
        ]) as sql:
            self.assertEqual(observe_backup_postgres_version(cfg), '16.4')
            for expected in ('installed', 'available', 'missing', 'unknown', 'unknown'):
                evidence = observe_backup_ltree(cfg)
                self.assertEqual((evidence.details[0].key, evidence.status, evidence.identity, evidence.admin_port),
                                 ('backup_ltree_' + expected, 'unknown', '', None))
                self.assertNotIn('private', str(evidence))
            for _ in range(3):
                self.assertIsNone(observe_backup_postgres_version(cfg))
        for args, kwargs in sql.call_args_list:
            self.assertEqual(args[:7], ('psql', '-X', '-qAt', '-v', 'ON_ERROR_STOP=1', '-d', cfg.database))
            self.assertEqual(kwargs, {'cfg': cfg, 'timeout': 12, 'isolated': True})
            self.assertEqual(args[7::2], ('-c',) * 5)
            self.assertEqual(args[8:14:2], ('BEGIN READ ONLY', 'SET LOCAL search_path = pg_catalog',
                                            "SET LOCAL statement_timeout = '5s'"))
            self.assertTrue(args[14].startswith('SELECT current_database(), '))
            self.assertEqual(args[-1], 'ROLLBACK')
            self.assertNotIn('CREATE EXTENSION', args[14])

    def verify(self):
        validate_upgrade_runtime(
            self.cfg, self.installation, Path('/usr/bin/python3.12'), ('example_plugin',),
            runner=self.runner, discover=self.discover, sql=self.sql,
        )

    def migration_context_fixture(self):
        policy = MigrationEnvironmentPolicy(Path('/etc/netbox/credentials.env'),
                                            ('NETBOX_DB_PASSWORD',), Path('/etc/custom.json'))
        cfg = replace(self.cfg, migration_environment=policy)
        base = Path('/usr/bin/python3.12')
        snapshot = MigrationEnvironmentSnapshot({'NETBOX_DB_PASSWORD': 'synthetic-canary'}, b'a' * 32)
        binding = snapshot.approval_binding(migration_configuration_identity(cfg), 'a' * 64, base)
        resolve = Mock(return_value=snapshot)
        runtime = Mock(return_value='a' * 64)
        reload = self.enterContext(patch('netbox_ops.upgrade_runtime.reload_migration_configuration',
                                         return_value=cfg))
        context = MigrationExecutionContext(
            cfg, self.installation, base, ('example_plugin',), binding, resolve=resolve, runtime=runtime,
        )
        return context, binding, base, resolve, runtime, reload

    def test_execution_context_retains_approved_snapshot(self):
        context, binding, base, resolve, runtime, _ = self.migration_context_fixture()
        self.assertTrue(context.matches_plan(binding, self.installation, base))
        self.assertFalse(context.matches_plan(None, self.installation, base))
        self.assertFalse(context.matches_plan(binding, self.installation, Path('/usr/bin/python3')))
        self.assertEqual(context.application_environment()['NETBOX_DB_PASSWORD'], 'synthetic-canary')
        self.assertNotIn('synthetic-canary', repr(context))
        self.assertGreaterEqual(resolve.call_count, 5)
        self.assertEqual(runtime.call_count, 2)

    def test_execution_context_ltree_uses_approved_snapshot_and_checks_rotation(self):
        context, _, base, resolve, _, _ = self.migration_context_fixture()
        original = resolve.return_value
        evidence = SimpleNamespace(status='installed')
        with patch('netbox_ops.upgrade_runtime.probe_ltree', return_value=evidence) as probe:
            self.assertIs(context.ltree_evidence(), evidence)
            self.assertIs(probe.call_args.kwargs['snapshot'], original)
            self.assertEqual(probe.call_args.kwargs['base_python'], base)

            def rotate(*args, **kwargs):
                resolve.return_value = MigrationEnvironmentSnapshot(
                    {'NETBOX_DB_PASSWORD': 'synthetic-new'}, b'b' * 32)
                return evidence

            probe.side_effect = rotate
            with self.assertRaisesRegex(UpgradeExecutionError, 'changed after approval'):
                context.ltree_evidence()

    def test_execution_context_refuses_rotation_configuration_and_identity_drift(self):
        context, _, _, resolve, runtime, reload = self.migration_context_fixture()
        original = resolve.return_value
        resolve.return_value = MigrationEnvironmentSnapshot(
            {'NETBOX_DB_PASSWORD': 'synthetic-new'}, b'b' * 32)
        with self.assertRaisesRegex(UpgradeExecutionError, 'changed after approval'):
            context.application_environment()
        resolve.return_value = original
        runtime.return_value = 'b' * 64
        with self.assertRaisesRegex(UpgradeExecutionError, 'changed after approval'):
            context.revalidate()
        runtime.return_value = 'a' * 64
        resolve.side_effect = [original, MigrationEnvironmentSnapshot(
            {'NETBOX_DB_PASSWORD': 'synthetic-new'}, b'b' * 32)]
        with self.assertRaisesRegex(UpgradeExecutionError, 'changed after approval'):
            context.revalidate()
        resolve.side_effect = None
        reload.side_effect = MigrationEnvironmentError(MigrationEnvironmentReason.CONFIG_CHANGED)
        with self.assertRaisesRegex(UpgradeExecutionError, 'changed after approval'):
            context.revalidate()

    def test_execution_context_rejects_removed_snapshot_and_serialization(self):
        context, _, _, resolve, runtime, _ = self.migration_context_fixture()
        with self.assertRaisesRegex(TypeError, 'cannot be serialized'):
            pickle.dumps(context)
        runtime.reset_mock()
        resolve.return_value = None
        with self.assertRaisesRegex(UpgradeExecutionError, 'changed after approval'):
            context.application_environment()
        runtime.assert_not_called()

    def test_opt_in_runtime_refuses_missing_snapshot_before_probes(self):
        cfg = replace(self.cfg, migration_environment=MigrationEnvironmentPolicy(
            Path('/etc/netbox/credentials.env'), ('NETBOX_DB_PASSWORD',), Path('/etc/custom.json')))
        with self.assertRaisesRegex(UpgradeExecutionError, 'must be explicitly resolved'):
            validate_upgrade_runtime(cfg, self.installation, Path('/usr/bin/python3.12'),
                                     ('example_plugin',), runner=self.runner, discover=self.discover,
                                     sql=self.sql)
        self.sql.assert_not_called()
        self.discover.assert_not_called()
        self.runner.assert_not_called()

    def test_runtime_unclassified_failure_redacts_child_output(self):
        self.runner.return_value = SimpleNamespace(
            returncode=1, stdout='synthetic-secret', stderr='synthetic-secret')
        with self.assertRaisesRegex(UpgradeExecutionError, 'could not be matched') as caught:
            self.verify()
        self.assertNotIn('synthetic-secret', str(caught.exception))
        self.assertEqual(self.runner.call_count, 1)

    def test_checks_both_writers_and_exact_upgrade_environment(self):
        self.verify()
        self.assertEqual(self.discover.call_count, 2)
        self.assertEqual(self.discover.call_args_list[1].args[0].units['netbox'],
                         'netbox-rq.service')
        self.assertEqual(self.runner.call_count, 4)
        for call in self.runner.call_args_list:
            self.assertEqual(call.kwargs['user'], 1001)
            self.assertEqual(call.kwargs['env']['NBO_EXPECTED_DB'], 'netbox')
            self.assertEqual(call.kwargs['env']['NBO_EXPECTED_MEDIA'], str(self.cfg.media_directory))
            self.assertEqual(call.kwargs['env']['NBO_EXPECTED_PLUGINS'], '["example_plugin"]')
        self.assertIn('SECRET', self.runner.call_args_list[0].kwargs['env'])
        self.assertNotIn('SECRET', self.runner.call_args_list[1].kwargs['env'])
        self.assertEqual(self.runner.call_args_list[1].kwargs['env']['PYTHON'],
                         '/usr/bin/python3.12')

    def test_mismatched_database_identity_blocks_upgrade(self):
        self.runner.return_value.stdout = 'netbox|5432|different-server'
        with self.assertRaises(UpgradeExecutionError):
            self.verify()
        self.assertEqual(self.runner.call_count, 1)

    def test_unexpected_service_python_blocks_probe(self):
        self.runtime.python = Path('/usr/bin/python3')
        with self.assertRaises(UpgradeExecutionError):
            self.verify()
        self.runner.assert_not_called()

    def test_duplicate_unit_blocks_all_probes(self):
        self.cfg.units['netbox-rq'] = self.cfg.units['postgresql']
        with self.assertRaises(UpgradeExecutionError):
            self.verify()
        self.sql.assert_not_called()
        self.discover.assert_not_called()

    def test_nonstandard_root_blocks_mismatched_backup_version_detection(self):
        self.installation.root = Path('/srv/netbox')
        with self.assertRaises(UpgradeExecutionError):
            self.verify()
        self.sql.assert_not_called()

    def test_root_service_user_rejected(self):
        with patch('netbox_ops.upgrade_runtime.pwd.getpwnam',
                   return_value=SimpleNamespace(pw_uid=0, pw_gid=0, pw_name='root')):
            with self.assertRaises(UpgradeExecutionError):
                self.verify()
        self.runner.assert_not_called()

    def test_ltree_missing_uses_agreed_server_version_and_marks_only_observations(self):
        for versions, expected in ((['160016'] * 4, '16.16'),
                                   (['150001'] * 3 + ['160016'], None),
                                   (['malformed'] * 4, None)):
            with self.subTest(versions=versions):
                self.runner.reset_mock()
                self.runner.side_effect = [
                    SimpleNamespace(returncode=0, stdout=json.dumps([
                        'netbox|5432|1234.5', version, 'role', 'role', 'public',
                        'public', '', False, False, False, False, True, '127.0.0.1',
                    ]))
                    for version in versions
                ]
                administrative = Mock()
                result = probe_ltree(self.cfg, self.installation, runner=self.runner,
                                     discover=self.discover, sql=self.sql, admin_probe=administrative)
                self.assertEqual(result.status, 'missing')
                self.assertEqual(result.server_version, expected)
                self.assertEqual(len(result.details), 4)
                self.assertTrue(all(isinstance(line, LtreeObservation) for line in result.details))
                self.assertEqual(result, replace(result, server_version_num=None))
                self.assertEqual(self.runner.call_count, 4)
                administrative.assert_not_called()

    def test_service_values_are_selected_for_both_migration_probes_only(self):
        self.runtime.environment.update(NETBOX_DB_PASSWORD='service-only', NETBOX_SECRET_KEY='synthetic',
                                        PYTHONPATH='untrusted', NETBOX_REDIS_PASSWORD='')
        with patch.dict(os.environ, {'NETBOX_DB_PASSWORD': 'caller-only'}):
            self.verify()
            row = ['netbox|5432|1234.5', '160016', 'role', 'role', 'public',
                   'public', 'public', True, True, True, True, True, '127.0.0.1']
            self.runner.return_value = SimpleNamespace(returncode=0, stdout=json.dumps(row))
            evidence = probe_ltree(self.cfg, self.installation, runner=self.runner,
                                   discover=self.discover, sql=self.sql)
        self.assertEqual(evidence.status, 'installed')
        self.assertNotIn('service-only', repr(evidence))
        self.assertEqual(self.runner.call_count, 8)
        for call in self.runner.call_args_list[1::2]:
            env = call.kwargs['env']
            self.assertEqual(env['HOME'], '/')
            self.assertEqual(env['NETBOX_DB_PASSWORD'], 'service-only')
            self.assertEqual(env['NETBOX_SECRET_KEY'], 'synthetic')
            self.assertFalse({'SECRET', 'PYTHONPATH', 'NETBOX_REDIS_PASSWORD'} & env.keys())

    def test_restart_configuration_must_match_before_stopping_writers(self):
        services = ServiceCredentials()
        services.observe({'NETBOX_DB_PASSWORD': 'service-only'})
        self.runtime.environment.update(services.selected())
        with patch('netbox_ops.upgrade_runtime.netbox_runtime', return_value=self.runtime) as discover:
            verify_service_credentials(self.cfg, services)
            self.assertEqual([call.args[0].units['netbox'] for call in discover.call_args_list],
                             ['netbox.service', 'netbox-rq.service'])
            self.assertTrue(all(call.kwargs['configured_only'] for call in discover.call_args_list))
            del self.runtime.environment['NETBOX_DB_PASSWORD']
            with self.assertRaisesRegex(UpgradeExecutionError, 'service credentials differ'):
                verify_service_credentials(self.cfg, services)

    def test_service_mismatch_or_rotation_blocks_without_exposing_values(self):
        self.runtime.environment['NETBOX_DB_PASSWORD'] = 'service-only'
        other = SimpleNamespace(**vars(self.runtime))
        other.environment = {'NETBOX_DB_PASSWORD': 'other-only'}
        self.discover.side_effect = [self.runtime, other]
        with self.assertRaisesRegex(UpgradeExecutionError, 'service credentials differ') as caught:
            self.verify()
        self.assertNotIn('service-only', str(caught.exception))
        services = ServiceCredentials()
        services.observe(self.runtime.environment)
        self.assertNotIn('service-only', repr(services))
        with self.assertRaises(TypeError):
            pickle.dumps(services)
        self.discover.side_effect = [other]
        evidence = probe_ltree(self.cfg, self.installation, runner=self.runner,
                               discover=self.discover, sql=self.sql, services=services)
        self.assertTrue(evidence.migration_configuration_failed)
        self.assertEqual(evidence.status, 'unknown')
        self.assertNotIn('other-only', repr(evidence))

    def test_explicit_snapshot_only_used_for_migration_context(self):
        snapshot = MigrationEnvironmentSnapshot({'NETBOX_DB_PASSWORD': 'synthetic-secret'}, bytes(32))
        identity = validate_upgrade_runtime(self.cfg, self.installation, Path('/usr/bin/python3.12'),
                                            ('example_plugin',), runner=self.runner, discover=self.discover,
                                            sql=self.sql, snapshot=snapshot)
        self.assertRegex(identity, r'^[0-9a-f]{64}$')
        for index, call in enumerate(self.runner.call_args_list):
            self.assertEqual(call.kwargs['env']['NBO_VERIFY_MIGRATION_ROLE'], str(index % 2))
            self.assertEqual(call.kwargs['user'], 1001)
            self.assertEqual('NETBOX_DB_PASSWORD' in call.kwargs['env'], index % 2 == 1)
            self.assertEqual('SECRET' in call.kwargs['env'], index % 2 == 0)
        self.runner.reset_mock()
        row = ['netbox|5432|1234.5', '160016', 'role', 'role', 'public',
               'public', 'public', True, True, True, True, True, '127.0.0.1']
        self.runner.return_value = SimpleNamespace(returncode=0, stdout=json.dumps(row))
        observed = probe_ltree(self.cfg, self.installation, runner=self.runner,
                               discover=self.discover, sql=self.sql, snapshot=snapshot)
        self.assertEqual(observed.status, 'installed')
        self.assertEqual(self.runner.call_count, 4)
        for index, call in enumerate(self.runner.call_args_list):
            self.assertEqual('NETBOX_DB_PASSWORD' in call.kwargs['env'], index % 2 == 1)
            self.assertEqual('SECRET' in call.kwargs['env'], index % 2 == 0)

    def test_opt_in_service_discovery_client_isolated_from_application_probes(self):
        snapshot = MigrationEnvironmentSnapshot({'NETBOX_DB_PASSWORD': 'approved-canary'}, bytes(32))

        def discover(cfg, runner):
            runner(['systemctl', 'show', cfg.units['netbox']])
            return self.runtime

        with patch.dict(os.environ, {'NETBOX_DB_PASSWORD': 'caller-canary',
                                    'DBUS_SYSTEM_BUS_ADDRESS': 'caller-override'}), patch(
                'netbox_ops.migration_environment.trusted_discovery_executable',
                return_value='/usr/bin/systemctl'):
            validate_upgrade_runtime(self.cfg, self.installation, Path('/usr/bin/python3.12'),
                                     ('example_plugin',), runner=self.runner, discover=discover,
                                     sql=self.sql, snapshot=snapshot)
            self.assertTrue(self.sql.call_args.kwargs['isolated'])
            calls = self.runner.call_args_list
            self.assertEqual(len(calls), 6)
            for offset in (0, 3):
                self.assertEqual(calls[offset].args[0][0], '/usr/bin/systemctl')
                self.assertEqual(set(calls[offset].kwargs['env']), {'PATH', 'HOME', 'LANG'})
                self.assertEqual(calls[offset + 1].kwargs['env']['SECRET'], 'never log this')
                self.assertEqual(calls[offset + 2].kwargs['env']['NETBOX_DB_PASSWORD'], 'approved-canary')
            self.assertNotIn('caller-canary', repr(calls))
            self.assertEqual(os.environ['NETBOX_DB_PASSWORD'], 'caller-canary')

    def test_real_child_missing_variable_diagnostic_is_bounded(self):
        scripts = (
            ("import os; os.environ['NETBOX_DB_PASSWORD']", 'probe_missing_variable'),
            ("raise KeyError('NETBOX_DB_PASSWORD')", 'probe_database_failed'),
            ("import os; os.environ['UNAPPROVED_SECRET_NAME']", 'probe_database_failed'),
            ("raise RuntimeError('synthetic-secret')", 'probe_database_failed'),
            ("raise PermissionError('synthetic-secret')", 'probe_file_access'),
            ("import os; os.environ['NETBOX_PRIVATE_TEST']", 'probe_unsupported_variable'),
            ("class OperationalError(Exception): pass\nraise OperationalError('synthetic-secret')",
             'probe_connection'),
            ("class OperationalError(Exception): pass\n"
             "raise OperationalError('password authentication failed for user synthetic-secret')",
             'probe_authentication'),
            ("class Failure(Exception): sqlstate='42501'\nraise Failure()", 'probe_query_denied'),
            ("class Failure(Exception):\n sqlstate='28P01'\nraise Failure('synthetic-secret')",
             'probe_authentication'),
        )
        for script, key in scripts:
            with self.subTest(key=key):
                result = subprocess.run([sys.executable, '-I', '-c', _diagnostic_probe(script)],
                                        env={'PATH': '/usr/bin:/bin'}, capture_output=True,
                                        text=True, timeout=5, check=False)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, '')
                failure = _probe_failure(result)
                self.assertEqual(failure.key, key)
                self.assertNotIn('synthetic-secret', result.stdout)
                self.assertNotIn('UNAPPROVED_SECRET_NAME', result.stdout)
                if key == 'probe_missing_variable':
                    self.assertIn('NETBOX_DB_PASSWORD', str(failure))

    def test_invalid_child_diagnostic_is_never_rendered(self):
        for raw in ('not json', 'x' * 1025,
                    '{"status":"unknown","reason":"missing_variable","variable":"synthetic-secret"}',
                    '{"status":"unknown","reason":"missing_variable","variable":[]}',
                    '{"status":"unknown","reason":"authentication","detail":"synthetic-secret"}'):
            failure = _probe_failure(SimpleNamespace(stdout=raw))
            self.assertEqual(failure.key, 'probe_database_failed')
            self.assertNotIn('synthetic-secret', str(failure))

    def test_opt_in_admin_eligibility_requires_explicit_snapshot_and_local_schema(self):
        cfg = replace(self.cfg, migration_environment=MigrationEnvironmentPolicy(
            Path('/etc/netbox/credentials.env'), ('NETBOX_DB_PASSWORD',), Path('/etc/custom.json')))
        snapshot = MigrationEnvironmentSnapshot({'NETBOX_DB_PASSWORD': 'synthetic-canary'}, b'a' * 32)
        base = Path('/usr/bin/python3.12')
        admin = Mock(return_value=True)
        for allowed, supplied, schema, address, expected in (
                (False, True, 'public', '127.0.0.1', None),
                (True, False, 'public', '127.0.0.1', None),
                (True, True, 'private', '127.0.0.1', None),
                (True, True, 'public', '192.0.2.1', None),
                (True, True, 'public', '127.0.0.1', 5432)):
            with self.subTest(allowed=allowed, supplied=supplied, schema=schema, address=address):
                admin.reset_mock()
                self.runner.return_value = SimpleNamespace(returncode=0, stdout=json.dumps([
                    'netbox|5432|1234.5', '160016', 'role', 'role', schema,
                    'public', '', False, False, True, False, True, address,
                ]))
                with patch('netbox_ops.upgrade_runtime.reload_migration_configuration', return_value=cfg), patch(
                        'netbox_ops.upgrade_runtime.resolve_migration_environment', return_value=snapshot):
                    evidence = probe_ltree(
                        cfg, self.installation, runner=self.runner, discover=self.discover, sql=self.sql,
                        admin_probe=admin, snapshot=snapshot if supplied else None, base_python=base,
                        allow_migration_admin=allowed)
                self.assertEqual(evidence.status, 'permission')
                self.assertEqual(evidence.admin_port, expected)
                if expected is None:
                    admin.assert_not_called()
                else:
                    admin.assert_called_once_with(cfg, 'netbox|5432|1234.5', 5432, isolated=True)
                    self.assertNotIn('synthetic-canary', repr(admin.call_args))

    def test_migration_configuration_failure_preserves_service_observation(self):
        row = ['netbox|5432|1234.5', '160016', 'role', 'role', 'public',
               'public', 'public', True, True, True, True, True, '127.0.0.1']
        failure = SimpleNamespace(returncode=1, stdout=json.dumps({
            'status': 'unknown', 'reason': 'missing_variable', 'variable': 'NETBOX_DB_PASSWORD',
        }), stderr='synthetic-secret')
        self.runner.side_effect = [SimpleNamespace(returncode=0, stdout=json.dumps(row)), failure]
        admin = Mock()
        result = probe_ltree(self.cfg, self.installation, runner=self.runner,
                             discover=self.discover, sql=self.sql, admin_probe=admin)
        self.assertEqual(result.status, 'unknown')
        self.assertTrue(result.migration_configuration_failed)
        self.assertIsInstance(result.details[0], LtreeObservation)
        self.assertIn('installed=True, usable=True', result.details[0])
        self.assertIn('NETBOX_DB_PASSWORD', result.details[1])
        self.assertNotIn('synthetic-secret', str(result.details))
        self.assertIsNone(result.admin_port)
        admin.assert_not_called()
        self.assertEqual(self.runner.call_count, 2)
        self.runner.side_effect = [SimpleNamespace(returncode=0, stdout='netbox|5432|1234.5'), failure]
        with self.assertRaisesRegex(UpgradeExecutionError, 'NETBOX_DB_PASSWORD'):
            self.verify()

    def test_ltree_unresolved_opt_in_and_invalid_probe_responses_fail_closed(self):
        cfg = replace(self.cfg, migration_environment=MigrationEnvironmentPolicy(
            Path('/etc/netbox/credentials.env'), ('NETBOX_DB_PASSWORD',), Path('/etc/custom.json')))
        admin = Mock()
        with patch('netbox_ops.upgrade_runtime.reload_migration_configuration', return_value=cfg), patch(
                'netbox_ops.upgrade_runtime.resolve_migration_environment', return_value=None):
            result = probe_ltree(cfg, self.installation, runner=self.runner,
                                 discover=self.discover, sql=self.sql, admin_probe=admin)
        self.assertEqual(result.status, 'unknown')
        self.assertTrue(result.migration_configuration_failed)
        self.assertIsNone(result.admin_port)
        self.sql.assert_not_called()
        self.runner.assert_not_called()
        for raw in (None, 'synthetic-secret' * 2048):
            with self.subTest(kind=type(raw).__name__):
                self.runner.reset_mock()
                self.runner.return_value = SimpleNamespace(returncode=0, stdout=raw)
                result = probe_ltree(self.cfg, self.installation, runner=self.runner,
                                     discover=self.discover, sql=self.sql, admin_probe=admin)
                self.assertEqual(result.status, 'unknown')
                self.assertIsNone(result.admin_port)
                self.assertIn('invalid database probe response', str(result.details))
                self.assertNotIn('synthetic-secret', str(result.details))
                self.runner.assert_called_once()
        admin.assert_not_called()

    def test_ltree_admin_availability_uses_isolated_guard_and_refuses_errors(self):
        from netbox_ops.upgrade_runtime import _ltree_admin_available

        identity = 'netbox|5432|1234.5'
        with patch('netbox_ops.upgrade_runtime._ltree_admin_sql') as guard:
            guard.return_value = 't'
            self.assertTrue(_ltree_admin_available(self.cfg, identity, 5432, isolated=True))
            guard.assert_called_once_with(self.cfg, identity, 5432, isolated=True)
            guard.reset_mock()
            guard.return_value = 'f'
            self.assertFalse(_ltree_admin_available(self.cfg, identity, 5432))
            guard.assert_called_once_with(self.cfg, identity, 5432)
            guard.side_effect = UpgradeExecutionError('synthetic-secret')
            self.assertFalse(_ltree_admin_available(self.cfg, identity, 5432, isolated=True))

    def test_probe_failure_does_not_disclose_environment(self):
        self.runner.side_effect = OSError('never log this')
        with self.assertRaises(UpgradeExecutionError) as caught:
            self.verify()
        self.assertNotIn('never log this', str(caught.exception))
        self.runner.side_effect = UpgradeExecutionError('synthetic-secret')
        with self.assertRaises(UpgradeExecutionError) as caught:
            self.verify()
        self.assertNotIn('synthetic-secret', str(caught.exception))
        self.assertEqual(_probe_failure(SimpleNamespace()).key, 'probe_database_failed')


class NetBoxOnlyPinsTests(unittest.TestCase):
    def setUp(self):
        self.package = SimpleNamespace(name='example-plugin', version='1.2.3',
                                       modules=('example_plugin',))
        self.requirement = SimpleNamespace(name='example-plugin', version='1.2.3', kind='pinned')
        self.inventory = SimpleNamespace(enabled=('example_plugin',), packages=(self.package,),
                                         requirements=(self.requirement,))
        self.plan = SimpleNamespace(
            source=SimpleNamespace(inventory=self.inventory),
            stages=(SimpleNamespace(plugin_versions=(('example-plugin', '1.2.3'),)),),
        )

    def test_matching_pins_allow_netbox_only_upgrade(self):
        validate_netbox_only_pins(self.plan)

    def test_unpinned_plugin_is_not_implicitly_upgraded(self):
        self.requirement.kind = 'bare'
        with self.assertRaisesRegex(UpgradeExecutionError, 'Pin configured plugins'):
            validate_netbox_only_pins(self.plan)

    def test_wrong_pin_and_unmapped_plugin_are_rejected(self):
        self.requirement.version = '2.0.0'
        with self.assertRaises(UpgradeExecutionError):
            validate_netbox_only_pins(self.plan)
        self.inventory.packages = ()
        with self.assertRaises(UpgradeExecutionError):
            validate_netbox_only_pins(self.plan)

    def test_unknown_dynamic_configuration_requires_review(self):
        self.inventory.enabled = None
        with self.assertRaises(UpgradeExecutionError):
            validate_netbox_only_pins(self.plan)


if __name__ == '__main__':
    unittest.main()
