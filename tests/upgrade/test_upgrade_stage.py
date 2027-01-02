"""Exercise stage execution without running NetBox or systemd."""
import hashlib
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from netbox_ops.migration_environment import ServiceCredentials
from netbox_ops.restore_environment import NetBoxRuntime
from netbox_ops.upgrade_execution import UpgradeExecutionError
from netbox_ops.upgrade_git import PinnedStage
from netbox_ops.upgrade_stage import run_stage


class StageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / 'upgrade.sh').write_text('# test fixture\n')
        self.old = SimpleNamespace(root=root, commit='a' * 40,
                                   python=root / 'venv/bin/python',
                                   python_version='3.12.1', version='4.3.9')
        self.stage = PinnedStage('4.4.1', 'b' * 40)
        self.live = SimpleNamespace(**vars(self.old))
        self.live.commit = self.stage.commit
        self.live.version = self.stage.version
        self.inspector = Mock(return_value=self.live)
        self.checkout = Mock()
        self.base_python = Mock(return_value=Path('/usr/bin/python3.12'))
        self.runner = Mock(return_value=SimpleNamespace(returncode=0))
        self.systemd = Mock()
        self.systemd.status.return_value = [
            SimpleNamespace(name=name, loaded='loaded', active='inactive')
            for name in ('netbox', 'netbox-rq')
        ]

        self.runtime = NetBoxRuntime('netbox', self.old.python, root / 'netbox', {},
                                     uid=1001, gid=1001, groups=(1001,))
        self.services = ServiceCredentials()
        self.services.observe_runtime('netbox', self.runtime)

    def script_blob(self):
        raw = (self.old.root / 'upgrade.sh').read_bytes()
        return hashlib.sha1(f'blob {len(raw)}\0'.encode() + raw, usedforsecurity=False).hexdigest()

    def run_upgrade(self):
        with (patch('netbox_ops.upgrade_stage._management_socket', return_value=nullcontext('/run/test')),
             patch('netbox_ops.upgrade_stage.trusted_discovery_executable', return_value=sys.executable),
             patch('netbox_ops.upgrade_stage.reviewed_upgrade_commands', return_value=()),
              patch('netbox_ops.upgrade_stage._verified_script_bytes', side_effect=Path.read_bytes)):
            return run_stage(self.old, self.stage, systemd=self.systemd, script_blob=self.script_blob(),
                             services=self.services, runner=self.runner, inspector=self.inspector,
                             checkout=self.checkout, base_python=self.base_python)

    def test_success_uses_selected_python_and_checks_migrations(self):
        self.assertIs(self.run_upgrade(), self.live)
        calls = self.runner.call_args_list
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[0].kwargs['env']['PYTHON'], '/usr/bin/python3.12')
        self.assertEqual(calls[1].args[0][0], str(self.old.python))
        self.assertEqual(calls[2].args[0][-2:], ['migrate', '--check'])
        self.systemd.start.assert_not_called()

    @unittest.skipUnless(os.geteuid() == 0, 'real upstream launcher requires a root-owned control socket')
    def test_real_bash_scopes_literal_credentials_to_manage_commands(self):
        from dataclasses import replace
        root = self.old.root
        services = ServiceCredentials()
        secret = 'a b=$(touch unintended) "$HOME" ; *'
        services.observe_runtime('netbox', replace(self.runtime, environment={'NETBOX_DB_PASSWORD': secret}))
        (root / 'upgrade.sh').write_text("""
set -eu
cd "$(dirname "$0")"
test -z "${NETBOX_DB_PASSWORD-}"
python3 -c 'import os; assert "NETBOX_DB_PASSWORD" not in os.environ'
python3 netbox/manage.py migrate
python3 netbox/manage.py collectstatic
test -z "${NETBOX_DB_PASSWORD-}"
""")
        observed = []

        def runner(command, **kwargs):
            self.assertNotIn(secret, repr(command))
            self.assertNotIn('NETBOX_DB_PASSWORD', kwargs['env'])
            return subprocess.run(command, **kwargs)

        def manage(runtime, app_root, args, environment, **kwargs):
            self.assertEqual(runtime.uid, 1001)
            self.assertEqual(environment, {'NETBOX_DB_PASSWORD': secret})
            observed.append(args)

        with (patch('netbox_ops.upgrade_stage.management_command', side_effect=manage),
              patch('netbox_ops.upgrade_stage.trusted_discovery_executable', return_value=sys.executable),
              patch('netbox_ops.upgrade_stage.reviewed_upgrade_commands',
                    return_value=(('migrate',), ('collectstatic',)))):
            run_stage(self.old, self.stage, systemd=self.systemd, services=services, runner=runner,
                      inspector=self.inspector, checkout=self.checkout, base_python=self.base_python,
                      script_blob=self.script_blob())
        self.assertFalse((root / 'unintended').exists())
        self.assertEqual(observed, [['migrate'], ['collectstatic'], ['check'], ['migrate', '--check']])

    def test_missing_base_python_blocks_checkout(self):
        self.base_python.side_effect = UpgradeExecutionError('base Python unavailable')
        with self.assertRaises(UpgradeExecutionError):
            self.run_upgrade()
        self.checkout.assert_not_called()
        self.runner.assert_not_called()

    def test_active_writer_blocks_checkout(self):
        self.systemd.status.return_value[0].active = 'active'
        with self.assertRaises(UpgradeExecutionError):
            self.run_upgrade()
        self.checkout.assert_not_called()
        self.runner.assert_not_called()

    def test_python_drift_blocks_script(self):
        self.live.python_version = '3.13.1'
        with self.assertRaises(UpgradeExecutionError):
            self.run_upgrade()
        self.runner.assert_not_called()

    def test_script_failure_blocks_checks(self):
        self.runner.return_value.returncode = 1
        with self.assertRaisesRegex(UpgradeExecutionError, 'upgrade script failed'):
            self.run_upgrade()
        self.assertEqual(self.runner.call_count, 1)
        self.systemd.start.assert_not_called()

    def test_timeout_redacts_command(self):
        self.runner.side_effect = subprocess.TimeoutExpired('secret', 3600)
        with self.assertRaises(UpgradeExecutionError) as caught:
            self.run_upgrade()
        self.assertNotIn('secret', str(caught.exception))

    def test_offline_check_failure_blocks_migration_check(self):
        self.runner.side_effect = [
            SimpleNamespace(returncode=0), SimpleNamespace(returncode=1),
        ]
        with self.assertRaisesRegex(UpgradeExecutionError, 'Django system check failed'):
            self.run_upgrade()
        self.assertEqual(self.runner.call_count, 2)

    def test_symlinked_script_blocks_execution(self):
        script = self.old.root / 'upgrade.sh'
        script.unlink()
        script.symlink_to('/bin/true')
        with self.assertRaises(UpgradeExecutionError):
            self.run_upgrade()
        self.runner.assert_not_called()
