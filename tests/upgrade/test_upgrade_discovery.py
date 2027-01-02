"""Use a real disposable Git checkout, never an installed NetBox instance."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from netbox_ops.config import Configuration, DEFAULT_UNITS
from netbox_ops.i18n import Translator
from netbox_ops.migration_environment import run_isolated_discovery, trusted_discovery_executable
from netbox_ops.plugin_inventory import PluginInventory
from netbox_ops.services import redis_binary_version
from netbox_ops.upgrade_diagnostics import discovery_error_lines
from netbox_ops.upgrade_discovery import (
    UpgradeDiscoveryError, _run, _worktree_blockers, check_prerequisites,
    inspect_git_installation, inspect_git_inventory,
)
from netbox_ops.upgrade_ui import discover_context


class DiscoveryEnvironmentTests(unittest.TestCase):
    def test_discovery_excludes_migration_credentials(self):
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, 'ok', ''))
        with patch.dict(os.environ, {'NETBOX_DB_PASSWORD': 'synthetic-parent',
                                     'NETBOX_REDIS_PASSWORD': 'synthetic-parent'}):
            self.assertEqual(_run(['git', 'status'], cwd=Path('/'), runner=runner), 'ok')
        self.assertNotIn('NETBOX_DB_PASSWORD', runner.call_args.kwargs['env'])
        self.assertNotIn('NETBOX_REDIS_PASSWORD', runner.call_args.kwargs['env'])


    def test_isolated_discovery_ignores_caller_and_supplied_environment(self):
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, 'ok', ''))
        with patch.dict(os.environ, {'PATH': '/untrusted', 'NETBOX_DB_PASSWORD': 'canary',
                                    'LD_PRELOAD': '/untrusted.so', 'GIT_EXEC_PATH': '/untrusted'}), patch(
                'netbox_ops.migration_environment.trusted_discovery_executable',
                return_value='/usr/bin/git') as trusted:
            result = run_isolated_discovery(['git', 'status'], runner=runner,
                                            env={'NETBOX_DB_PASSWORD': 'other-canary'}, cwd='/')
        self.assertEqual(result.stdout, 'ok')
        trusted.assert_called_once_with('git')
        self.assertEqual(runner.call_args.args[0], ['/usr/bin/git', 'status'])
        env = runner.call_args.kwargs['env']
        self.assertEqual(env['PATH'], '/usr/sbin:/usr/bin:/sbin:/bin')
        self.assertEqual(env['GIT_CONFIG_GLOBAL'], os.devnull)
        self.assertEqual(env['GIT_ALLOW_PROTOCOL'], 'https')
        for name in ('NETBOX_DB_PASSWORD', 'LD_PRELOAD', 'GIT_EXEC_PATH'):
            self.assertNotIn(name, env)

    def test_untrusted_or_missing_discovery_executable_is_rejected(self):
        runner = Mock()
        for name in ('relative-command', '/does-not-exist/netbox-ops-tool'):
            with self.subTest(name=name), self.assertRaisesRegex(OSError, 'Cannot verify isolated'):
                run_isolated_discovery([name], runner=runner)
        runner.assert_not_called()
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'tool'
            path.write_text('fixture')
            path.chmod(0o777)
            with self.assertRaisesRegex(OSError, 'Cannot verify isolated'):
                trusted_discovery_executable(str(path))

    def test_both_discovery_modes_route_all_commands_through_isolation(self):
        root = Path('/opt/netbox')
        runner = Mock()
        with patch('netbox_ops.upgrade_discovery._inspect_git') as inspect:
            for entry, read_only in ((inspect_git_installation, False), (inspect_git_inventory, True)):
                entry(root, runner=runner, isolated=True)
                args, kwargs = inspect.call_args
                self.assertEqual(args[0], root)
                self.assertEqual(kwargs, {'read_only': read_only})
                with patch('netbox_ops.migration_environment.trusted_discovery_executable',
                           return_value='/usr/bin/git'):
                    args[1](['git', 'status'], env={'NETBOX_DB_PASSWORD': 'canary'})
                self.assertNotIn('NETBOX_DB_PASSWORD', runner.call_args.kwargs['env'])

    def test_isolated_redis_binary_probe_ignores_checkout_path_and_environment(self):
        executable = '/usr/bin/redis-server'
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, 'Redis server v=7.2.1', ''))
        with (patch.dict(os.environ, {'PATH': '/untrusted', 'REDISCLI_AUTH': 'sentinel'}),
              patch('netbox_ops.migration_environment.trusted_discovery_executable',
                    return_value=executable) as trusted):
            self.assertEqual(redis_binary_version(runner=runner, isolated=True), '7.2.1')
            trusted.assert_called_once_with(executable)
            self.assertEqual(runner.call_args.args[0], [executable, '--version'])
            self.assertEqual(runner.call_args.kwargs['cwd'], '/')
            self.assertNotIn('REDISCLI_AUTH', runner.call_args.kwargs['env'])
            runner.return_value.stdout = 'v=private-text\x1b[2J'
            self.assertIsNone(redis_binary_version(runner=runner, isolated=True))


class GitInstallationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'netbox'
        self.root.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.name', 'Test')
        self.git('config', 'user.email', 'test@example.org')
        self.git('remote', 'add', 'origin', 'https://github.com/netbox-community/netbox.git')
        (self.root / '.gitignore').write_text('venv/\nlocal_requirements.txt\nnetbox/media/\nnetbox/netbox/configuration.py\n')
        (self.root / 'netbox').mkdir()
        (self.root / 'netbox/release.yaml').write_text('version: 4.5.3\n')
        (self.root / 'netbox/netbox').mkdir()
        (self.root / 'venv/bin').mkdir(parents=True)
        (self.root / 'venv/pyvenv.cfg').write_text('home = /usr/bin\n')
        candidates = [Path(sys.executable).resolve(), Path('/usr/local/bin/python3'),
                      Path('/usr/bin/python3')]
        trusted = next((p for p in candidates if p.is_file() and p.stat().st_uid == 0
                        and not p.stat().st_mode & 0o022), None)
        if trusted is None:
            self.skipTest('No root-owned Python interpreter available')
        (self.root / 'venv/bin/python').symlink_to(trusted.resolve())
        self.git('add', '.gitignore', 'netbox/release.yaml')
        self.git('commit', '-qm', 'Fixture')
        self.git('tag', 'v4.5.3')

    def git(self, *args):
        subprocess.run(['git', '-C', str(self.root), *args], check=True,
                       capture_output=True, text=True)

    def test_valid_tagged_install_reports_git_and_python(self):
        state = inspect_git_installation(self.root)
        self.assertEqual(state.version, '4.5.3')
        self.assertEqual(state.tag, 'v4.5.3')
        self.assertEqual(len(state.commit), 40)
        self.assertTrue(state.python_version.startswith('3.'))
        self.assertEqual(state.local_paths, ())

    def test_expected_ignored_local_files_are_inspected_not_rejected(self):
        (self.root / 'local_requirements.txt').write_text('plugin==1.0\n')
        (self.root / 'netbox/netbox/configuration.py').write_text('SECRET_KEY = "example"\n')
        (self.root / 'netbox/media').mkdir()
        state = inspect_git_installation(self.root)
        self.assertEqual(set(state.local_paths), {'local_requirements.txt',
                                                   'netbox/netbox/configuration.py', 'netbox/media'})

    def test_tracked_change_is_blocked_even_if_local_files_exist(self):
        (self.root / 'local_requirements.txt').write_text('plugin==1.0\n')
        (self.root / 'netbox/release.yaml').write_text('version: 4.5.4\n')
        with self.assertRaisesRegex(UpgradeDiscoveryError, 'Tracked'):
            inspect_git_installation(self.root)

    def test_unrecognized_untracked_file_is_blocked(self):
        (self.root / 'custom-entrypoint.sh').write_text('echo test\n')
        with self.assertRaisesRegex(UpgradeDiscoveryError, 'Unrecognized'):
            inspect_git_installation(self.root)

    def test_inventory_preserves_observations_and_reports_configuration_backups(self):
        suffixes = ('.bak', '.bak.20261121-200231-486925238', '.bak.20261121-200403',
                    '.bak.20261121_100722', '.bak.20261121-200404', '.bak.20261121_100723')
        backups = [self.root / ('netbox/netbox/configuration.py' + suffix) for suffix in suffixes]
        for path in backups:
            path.write_text('SECRET_KEY = "sensitive-backup-content"\n')
        index = (self.root / '.git/index').read_bytes()
        result = inspect_git_inventory(self.root)
        self.assertEqual(result.installation.version, '4.5.3')
        self.assertRegex(result.installation.python_version, r'^3\.\d+\.\d+$')
        blocker, = result.blockers
        self.assertEqual((blocker.kind, blocker.count), ('untracked', 6))
        self.assertEqual(set(blocker.paths), {f'"{path.relative_to(self.root)}"' for path in backups})
        runner = Mock(wraps=subprocess.run)
        with self.assertRaises(UpgradeDiscoveryError) as error:
            inspect_git_installation(self.root, runner=runner)
        self.assertEqual(error.exception.blockers, result.blockers)
        self.assertTrue(all(call.args[0][0] == 'git' for call in runner.call_args_list))
        self.assertNotIn('sensitive-backup-content', '\n'.join(discovery_error_lines(error.exception, Translator('en'))))
        self.assertEqual((self.root / '.git/index').read_bytes(), index)
        for path in backups:
            self.assertIn('sensitive-backup-content', path.read_text())
            path.rename(self.root.parent / path.name)
        refreshed = inspect_git_inventory(self.root)
        self.assertFalse(refreshed.blockers)
        self.assertEqual(refreshed.installation, inspect_git_installation(self.root))

    def test_tracked_changes_preserve_only_unchanged_release_evidence(self):
        (self.root / '.gitignore').write_text('# tracked edit\n')
        result = inspect_git_inventory(self.root)
        self.assertEqual(result.installation.version, '4.5.3')
        self.assertEqual(result.blockers[0].paths, ('".gitignore"',))
        (self.root / 'netbox/release.yaml').write_text('version: 4.5.4\n')
        runner = Mock(wraps=subprocess.run)
        with self.assertRaises(UpgradeDiscoveryError) as error:
            inspect_git_inventory(self.root, runner=runner)
        self.assertEqual(error.exception.reason, 'release')
        self.assertIsNone(error.exception.version)
        self.assertEqual(error.exception.blockers[0].count, 2)
        self.assertTrue(all(call.args[0][0] == 'git' for call in runner.call_args_list))

    def test_hidden_tracked_release_edit_cannot_supply_a_version(self):
        self.git('update-index', '--assume-unchanged', 'netbox/release.yaml')
        (self.root / 'netbox/release.yaml').write_text('version: 4.5.4\n')
        with self.assertRaises(UpgradeDiscoveryError) as error:
            inspect_git_inventory(self.root)
        self.assertEqual(error.exception.reason, 'release')

    @unittest.skipUnless(os.geteuid() == 0, 'Requires a root-owned disposable Git checkout')
    def test_backup_suffix_cannot_authorize_application_probes(self):
        app = self.root / 'netbox/netbox'
        backup = app / 'configuration.py.bak-20261214'
        code = app / 'diagnostic_fixture.py'
        code.write_text('# pristine fixture\n')
        self.git('add', str(code))
        self.git('commit', '-qm', 'Fixture source')
        inventory = PluginInventory(self.root, 'hash', (), (), (), (), ())
        cfg = Configuration(DEFAULT_UNITS)
        with (patch('netbox_ops.upgrade_ui.inspect_git_inventory', side_effect=lambda: inspect_git_inventory(self.root)),
              patch('netbox_ops.upgrade_ui.inventory_plugins', return_value=inventory),
              patch('netbox_ops.upgrade_ui.probe_server_versions') as probe,
              patch('netbox_ops.upgrade_ui.observe_backup_postgres_version', return_value='16.4'),
              patch('netbox_ops.upgrade_ui.redis_binary_version', return_value='7.2.1')):
            backup.write_text('# fixture configuration backup\n')
            benign = discover_context(cfg, read_only=True, releases=False)
            self.assertEqual(benign.worktree_blockers[0].paths, ('"netbox/netbox/configuration.py.bak-20261214"',))
            backup.unlink()
            backup.symlink_to(code)
            ambiguous = discover_context(cfg, read_only=True, releases=False)
            self.assertEqual(ambiguous.worktree_blockers, benign.worktree_blockers)
            backup.unlink()
            code.write_text('raise RuntimeError("unexpected import")\n')
            tracked = discover_context(cfg, read_only=True, releases=False)
            self.assertEqual(tracked.worktree_blockers[0].kind, 'tracked')
            for context in (benign, ambiguous, tracked):
                self.assertFalse(context.can_validate)
                self.assertEqual((context.postgres, context.redis), (None, None))
                self.assertEqual((context.backup_postgres, context.redis_binary), ('16.4', '7.2.1'))
            probe.assert_not_called()
            code.write_text('# pristine fixture\n')
            def observed_versions(config, installation, *, report_providers):
                report_providers(('EnvironmentFile',))
                return '16.4', '7.2.1'

            probe.side_effect = observed_versions
            refreshed = discover_context(cfg, read_only=True, releases=False)
            self.assertTrue(refreshed.can_validate)
            self.assertIsNone(refreshed.backup_postgres)
            self.assertEqual(refreshed.credential_providers, ('EnvironmentFile',))
            probe.assert_called_once()
            self.assertEqual(probe.call_args.args, (cfg, refreshed.installation))

    def test_porcelain_rename_copy_counts_paths_and_escapes_hostile_names(self):
        status = ('R  renamed\n\x1b[2J\u202e\0?? old name\0C  new copy\0old copy\0'
                  '?? credential https:/user:secret@example.com\0'
                  + ''.join(f'?? extra{i}\0' for i in range(8)))
        (tracked, untracked), _ = _worktree_blockers(status)
        self.assertEqual((tracked.count, untracked.count), (2, 9))
        self.assertEqual(tracked.paths, ('"?? old name" -> "renamed\\n\\u001b[2J\\u202e"',
                                         '"old copy" -> "new copy"'))
        self.assertEqual(len(untracked.paths), 6)
        self.assertEqual(untracked.paths[0], '[redacted]')
        with self.assertRaises(UpgradeDiscoveryError):
            _worktree_blockers('R  new name\x00')

    def test_blocked_inventory_will_not_run_checkout_local_python(self):
        python = self.root / 'venv/bin/python'
        python.unlink()
        python.write_text('#!/bin/sh\ntouch executed-python\necho 3.12.3\n')
        python.chmod(0o755)
        (self.root / 'custom-entrypoint.sh').touch()
        runner = Mock(wraps=subprocess.run)
        with self.assertRaises(UpgradeDiscoveryError) as error:
            inspect_git_inventory(self.root, runner=runner)
        self.assertEqual((error.exception.reason, error.exception.version), ('python', '4.5.3'))
        self.assertEqual(error.exception.blockers[0].kind, 'untracked')
        self.assertTrue(all(call.args[0][0] == 'git' for call in runner.call_args_list))
        self.assertFalse((self.root / 'executed-python').exists())

    def test_writable_git_root_is_rejected_before_commands(self):
        self.root.chmod(0o775)
        runner = Mock()
        with self.assertRaises(UpgradeDiscoveryError) as error:
            inspect_git_inventory(self.root, runner=runner)
        self.assertEqual(error.exception.reason, 'identity')
        runner.assert_not_called()

    def test_inventory_rejects_external_git_clean_filters_before_status(self):
        self.git('config', 'filter.custom.clean', './checkout-controlled-command')
        runner = Mock(wraps=subprocess.run)
        with self.assertRaises(UpgradeDiscoveryError) as error:
            inspect_git_inventory(self.root, runner=runner)
        self.assertEqual(error.exception.reason, 'git_filters')
        self.assertTrue(all('status' not in call.args[0] for call in runner.call_args_list))

    def test_git_failure_keeps_stderr_and_terminal_controls_private(self):
        failed = subprocess.CompletedProcess(['git'], 1, '', 'secret-credential\x1b[2J')
        with self.assertRaises(UpgradeDiscoveryError) as error:
            inspect_git_inventory(self.root, runner=Mock(return_value=failed))
        self.assertNotIn('secret', str(error.exception))
        self.assertNotIn('secret', '\n'.join(discovery_error_lines(error.exception, Translator('en'))))

    def test_inventory_does_not_follow_local_configuration_symlink(self):
        outside = self.root.parent / 'secret-config'
        outside.write_text('SECRET_KEY = "sensitive"\n')
        (self.root / 'netbox/netbox/configuration.py').symlink_to(outside)
        runner = Mock(wraps=subprocess.run)
        with self.assertRaises(UpgradeDiscoveryError) as error:
            inspect_git_inventory(self.root, runner=runner)
        self.assertEqual((error.exception.reason, error.exception.version), ('configuration', '4.5.3'))
        self.assertTrue(all(call.args[0][0] == 'git' for call in runner.call_args_list))

    def test_unofficial_origin_is_rejected(self):
        self.git('remote', 'set-url', 'origin', 'https://github.com/evil/netbox.git')
        with self.assertRaisesRegex(UpgradeDiscoveryError, 'origin'):
            inspect_git_installation(self.root)

    def test_origin_host_lookalike_is_rejected(self):
        self.git('remote', 'set-url', 'origin', 'https://github.com.evil.example/netbox-community/netbox.git')
        with self.assertRaisesRegex(UpgradeDiscoveryError, 'origin'):
            inspect_git_installation(self.root)

    def test_symlinked_install_or_git_directory_is_rejected(self):
        alias = Path(self.temp.name) / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaisesRegex(UpgradeDiscoveryError, 'real directory'):
            inspect_git_installation(alias)

    def test_symlinked_local_config_rejected_without_following(self):
        outside = Path(self.temp.name) / 'outside-secret'
        outside.write_text('SECRET')
        (self.root / 'netbox/netbox/configuration.py').symlink_to(outside)
        with self.assertRaisesRegex(UpgradeDiscoveryError, 'Unsafe local symlink'):
            inspect_git_installation(self.root)
        self.assertEqual(outside.read_text(), 'SECRET')

    def test_bad_tag_disagrees_with_release_yaml(self):
        self.git('tag', '-d', 'v4.5.3')
        self.git('tag', 'v4.4.1')
        with self.assertRaisesRegex(UpgradeDiscoveryError, 'tag'):
            inspect_git_installation(self.root)

    def test_pre_v4_installation_is_unsupported(self):
        (self.root / 'netbox/release.yaml').write_text('version: 3.7.8\n')
        self.git('add', 'netbox/release.yaml')
        self.git('commit', '-qm', 'Unsupported fixture')
        with self.assertRaisesRegex(UpgradeDiscoveryError, '4.0 or newer'):
            inspect_git_installation(self.root)

    def test_no_release_tag_requires_manual_review(self):
        self.git('tag', '-d', 'v4.5.3')
        state = inspect_git_installation(self.root)
        self.assertIsNone(state.tag)
        self.assertTrue(state.warnings)

    def test_missing_python_is_not_accepted(self):
        (self.root / 'venv/bin/python').unlink()
        with self.assertRaisesRegex(UpgradeDiscoveryError, 'Python'):
            inspect_git_installation(self.root)

    def test_git_checkout_is_not_modified(self):
        self.git('status', '--porcelain')
        before = (self.root / '.git/index').stat().st_mtime_ns
        inspect_git_installation(self.root)
        self.assertEqual((self.root / '.git/index').stat().st_mtime_ns, before)


class PrerequisiteTests(unittest.TestCase):
    def test_supported_target_and_actual_service_versions(self):
        results = check_prerequisites('4.5.0', '3.12.7', postgres_version='15.2', redis_version='7.0.11')
        self.assertEqual([r.status for r in results], ['ok', 'ok', 'ok'])

    def test_incompatible_versions_block(self):
        results = check_prerequisites('4.7.1', '3.11.5', postgres_version='14.12', redis_version='5.0.14')
        self.assertEqual([r.status for r in results], ['blocked', 'blocked', 'blocked', 'unknown'])

    def test_unverified_server_versions_not_assumed(self):
        results = check_prerequisites('4.6.0', '3.12.2')
        self.assertEqual([r.status for r in results], ['ok', 'unknown', 'unknown'])

    def test_pre_v4_prerequisite_is_blocked(self):
        result, = check_prerequisites('3.7.8', '3.11.0')
        self.assertEqual(result.status, 'blocked')

    def test_unreviewed_release_is_unknown(self):
        result, = check_prerequisites('4.8.0', '3.14.2')
        self.assertEqual(result.status, 'unknown')
        self.assertIn('readthedocs', result.detail)

    def test_target_must_be_stable_exact(self):
        for version in ('4.7', 'v4.7.0-beta', 'whatever', '4.7.0rc1'):
            with self.subTest(version=version), self.assertRaises(ValueError):
                check_prerequisites(version, '3.12.1')


if __name__ == '__main__':
    unittest.main()
