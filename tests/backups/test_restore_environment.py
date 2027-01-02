"""Offline tests for service environment discovery and staged Django checks."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from netbox_ops.config import Configuration, DEFAULT_UNITS
from netbox_ops.restore_environment import (
    DJANGO_STAGE_CHECK, NetBoxRuntime, RuntimeErrorSafe,
    check_staged_migrations, netbox_runtime,
)


class ServiceEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Configuration({**DEFAULT_UNITS, 'netbox': 'custom-netbox.service'})
        self.cwd = Path('/opt/netbox/netbox')
        self.python = Path('/opt/netbox/venv/bin/python')
        self.account = self.enterContext(patch('netbox_ops.restore_environment.pwd.getpwnam'))
        self.account.return_value = type('Account', (), {
            'pw_name': 'netbox', 'pw_uid': 123, 'pw_gid': 124, 'pw_dir': '/',
        })()
        self.enterContext(patch('netbox_ops.restore_environment.os.getgrouplist', return_value=[124]))
        self.enterContext(patch('netbox_ops.restore_environment._paths',
                                return_value=(self.python, self.cwd, self.cwd)))
        self.enterContext(patch('netbox_ops.restore_environment._source', return_value=((1,), None)))
        self.enterContext(patch.object(Path, 'resolve', autospec=True, side_effect=lambda path, **_: path))
        self.context = self.enterContext(patch('netbox_ops.restore_environment._configured_context',
            return_value=({'NETBOX_DB_PASSWORD': 'configured'}, (), (), (), {'ExecMainStartTimestamp': 10})))

    def _runner(self, **overrides):
        values = {'Id': 'custom-netbox.service', 'LoadState': 'loaded', 'User': 'netbox',
                  'FragmentPath': __file__, 'MainPID': '0'}
        values.update(overrides)
        output = '\n'.join(f'{name}={value}' for name, value in values.items())
        return lambda argv, **_: subprocess.CompletedProcess(argv, 0, output, '')

    def test_service_environment_and_paths_are_discovered(self):
        runtime = netbox_runtime(self.cfg, runner=self._runner())
        self.assertEqual((runtime.uid, runtime.gid), (123, 124))
        self.assertEqual(runtime.python, self.python)
        self.assertEqual(runtime.working_directory, self.cwd)
        self.assertEqual(runtime.environment, {'NETBOX_DB_PASSWORD': 'configured'})

    def test_running_service_environment_mismatch_is_refused(self):
        runner = self._runner(MainPID='4321', ControlGroup='/system.slice/custom-netbox.service')
        with patch('netbox_ops.restore_environment._running_service_environment',
                   return_value={'NETBOX_DB_PASSWORD': 'outdated'}) as get_env:
            with self.assertRaisesRegex(RuntimeErrorSafe, 'credentials changed') as error:
                netbox_runtime(self.cfg, runner=runner)
            self.assertNotIn('outdated', str(error.exception))
            self.assertEqual(get_env.call_args.args[:4], ('4321', 123, 124, '/system.slice/custom-netbox.service'))
            self.assertEqual(netbox_runtime(self.cfg, runner=runner, configured_only=True).environment,
                             {'NETBOX_DB_PASSWORD': 'configured'})

    def test_root_service_and_unsupported_pam_are_refused(self):
        self.account.return_value.pw_uid = 0
        with self.assertRaisesRegex(RuntimeErrorSafe, 'non-root'):
            netbox_runtime(self.cfg, runner=self._runner(User='root'))
        with self.assertRaisesRegex(RuntimeErrorSafe, 'execution context'):
            netbox_runtime(self.cfg, runner=self._runner(PAMName='login'))

    def test_service_errors_never_reveal_credentials(self):
        def runner(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, '', 'password=LEAKED_SECRET')
        with self.assertRaises(RuntimeErrorSafe) as failure:
            netbox_runtime(self.cfg, runner=runner)
        self.assertNotIn('LEAKED_SECRET', str(failure.exception))


class StagedMigrationTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Configuration(DEFAULT_UNITS.copy())
        self.stage = 'nbo_stage_0123456789abcdef'
        self.runtime = NetBoxRuntime(
            'netbox', Path('/custom/venv/bin/python'), Path('/custom/netbox'),
            {'NETBOX_DB_PASSWORD': 'SECRET_NEVER_LOG'}, uid=123, gid=124, groups=(124,),
        )

    def test_runs_as_service_user_and_overrides_only_database_in_child(self):
        calls = []

        def runner(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, 'a' * 64, '')
        with patch('netbox_ops.restore_environment.netbox_runtime', return_value=self.runtime):
            check_staged_migrations(self.cfg, self.stage, runner=runner)
        argv, options = calls[0]
        self.assertEqual(len(calls), 2)
        self.assertEqual(argv[0], '/custom/venv/bin/python')
        self.assertEqual((options['user'], options['group']), (123, 124))
        self.assertEqual(options['cwd'], Path('/custom/netbox'))
        self.assertEqual(options['env']['NBO_STAGE_DATABASE'], self.stage)
        self.assertEqual(options['env']['NBO_ACTIVE_DATABASE'], 'netbox')
        self.assertEqual(options['env']['NETBOX_DB_PASSWORD'], 'SECRET_NEVER_LOG')
        self.assertNotIn('SECRET_NEVER_LOG', ' '.join(argv))

    def test_plugin_migrations_fail_without_disclosing_child_output(self):
        def runner(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 10, b'', b'SECRET_NEVER_LOG')
        with patch('netbox_ops.restore_environment.netbox_runtime', return_value=self.runtime):
            with self.assertRaisesRegex(RuntimeErrorSafe, 'unapplied') as failure:
                check_staged_migrations(self.cfg, self.stage, runner=runner)
        self.assertNotIn('SECRET_NEVER_LOG', str(failure.exception))

    def test_django_startup_failure_is_sanitized(self):
        def runner(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 11, b'', b'password=SECRET_NEVER_LOG')
        with patch('netbox_ops.restore_environment.netbox_runtime', return_value=self.runtime):
            with self.assertRaisesRegex(RuntimeErrorSafe, 'settings loading') as failure:
                check_staged_migrations(self.cfg, self.stage, runner=runner)
        self.assertNotIn('SECRET_NEVER_LOG', str(failure.exception))

    def test_rejects_unexpected_stage_name_before_execution(self):
        with patch('netbox_ops.restore_environment.netbox_runtime') as runtime:
            with self.assertRaisesRegex(RuntimeErrorSafe, 'Invalid staged'):
                check_staged_migrations(self.cfg, 'netbox')
        runtime.assert_not_called()

    def test_wrapper_checks_django_plugin_migration_graph_without_writing(self):
        # A minimal fake Django environment tests the actual embedded Python
        # wrapper's exit statuses without installing NetBox or PostgreSQL.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths = {
                'django/__init__.py': 'def setup(): pass\n',
                'django/db/__init__.py': (
                    'from django.db.backends.base.base import BaseDatabaseWrapper\n'
                    'from django.conf import settings\n'
                    'class Cursor:\n'
                    '    def __enter__(self):\n'
                    '        connections["default"].ensure_connection()\n'
                    '        return self\n'
                    '    def __exit__(self, *args): pass\n'
                    '    def execute(self, sql):\n'
                    '        assert sql.startswith("SELECT current_database()")\n'
                    '    def fetchone(self):\n'
                    '        return (settings.DATABASES["default"]["NAME"] + "|5432|1234",)\n'
                    'class Connection(BaseDatabaseWrapper):\n'
                    '    def __init__(self):\n'
                    '        self.settings_dict = settings.DATABASES["default"]\n'
                    '    def cursor(self): return Cursor()\n'
                    'connections = {"default": Connection()}\n'
                ),
                'django/db/backends/__init__.py': '',
                'django/db/backends/base/__init__.py': '',
                'django/db/backends/base/base.py': (
                    'class BaseDatabaseWrapper:\n'
                    '    def ensure_connection(self): pass\n'
                ),
                'django/conf/__init__.py': (
                    'import os\n'
                    'class Settings:\n'
                    '    DATABASES = {"default": {"ENGINE": "django.db.backends.postgresql",\n'
                    '                            "NAME": "netbox"}}\n'
                    'settings = Settings()\n'
                ),
                'django/db/migrations/__init__.py': '',
                'django/db/migrations/executor.py': (
                    'import os\n'
                    'class Graph:\n'
                    '    def leaf_nodes(self): return ["netbox.0001", "plugin.0002"]\n'
                    'class Loader:\n'
                    '    graph = Graph()\n'
                    'class MigrationExecutor:\n'
                    '    loader = Loader()\n'
                    '    def __init__(self, connection): pass\n'
                    '    def migration_plan(self, targets):\n'
                    '        return ["plugin.0002"] if os.getenv("PENDING_PLUGIN") else []\n'
                ),
                'django/core/__init__.py': '',
                'django/core/management/__init__.py': (
                    'def call_command(name, **kwargs):\n'
                    '    assert name == "migrate" and kwargs["check"] is True\n'
                ),
            }
            for name, body in paths.items():
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body)
            environment = {
                **os.environ,
                'PYTHONPATH': str(root),
                'NBO_STAGE_DATABASE': self.stage,
                'NBO_ACTIVE_DATABASE': 'netbox',
            }
            okay = subprocess.run(
                [sys.executable, '-c', DJANGO_STAGE_CHECK],
                env=environment, capture_output=True, check=False,
            )
            self.assertEqual(okay.returncode, 0, okay.stderr)
            pending = subprocess.run(
                [sys.executable, '-c', DJANGO_STAGE_CHECK],
                env={**environment, 'PENDING_PLUGIN': 'yes'},
                capture_output=True, check=False,
            )
            self.assertEqual(pending.returncode, 10, pending.stderr)
            mismatched = subprocess.run(
                [sys.executable, '-c', DJANGO_STAGE_CHECK],
                env={**environment, 'NBO_EXPECTED_IDENTITY': self.stage + '|9999|5678'},
                capture_output=True, check=False,
            )
            self.assertEqual(mismatched.returncode, 13)
            self.assertEqual((mismatched.stdout, mismatched.stderr), (b'', b''))


if __name__ == '__main__':
    unittest.main()
