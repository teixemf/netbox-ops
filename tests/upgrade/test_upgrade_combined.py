"""Combined upgrade tests with no network, migrations or service mutations."""
import hashlib
import io
import subprocess
import tarfile
import tempfile
import zipfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from netbox_ops.plugin_compatibility import DependencyPreflight, PluginCompatibility, PluginReview
from netbox_ops.plugin_inventory import InstalledPackage, PluginInventory
from netbox_ops.migration_environment import ServiceCredentials
from netbox_ops.upgrade_combined import (
    _build_ldap_wheel, _stop_ldap_builder, download_stage_wheels, prepare_combined_stages,
    recheck_combined_stage, run_combined_stage,
    probe_server_versions, verify_combined_credential_preview,
)
from netbox_ops.restore_environment import NetBoxRuntime
from netbox_ops.config import Configuration, DEFAULT_UNITS
from netbox_ops.migration_environment import MigrationEnvironmentPolicy
from netbox_ops.upgrade_discovery import GitNetBoxInstallation
from netbox_ops.upgrade_diagnostics import CommandFailure
from netbox_ops.upgrade_execution import (
    ExecutionApproval, UpgradeExecutionError, validate_execution_approval,
)
from netbox_ops.upgrade_git import PinnedStage
from netbox_ops.upgrade_plan import build_upgrade_plan
from netbox_ops.upgrade_preflight import review_plan_dependencies
from netbox_ops.upgrade_process import ManagedOutputError, ManagedProcessError, UpgradeInterrupted
from netbox_ops.upgrade_runtime import LtreeEvidence

LOCAL = b'# preserve\nexample-plugin==1.0.0\nother-plugin==2.0.0\n'
CORE = 'Django==4.2.15\npsycopg[c,pool]==3.2.1'


class CombinedStageTests(unittest.TestCase):
    def setUp(self):
        # Synthetic reviewed boundary for a future major, not a production rule.
        self.enterContext(patch.dict('netbox_ops.upgrade_plan._LAST_MINOR_BEFORE_MAJOR', {4: 7}))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.install = GitNetBoxInstallation(
            self.root, '4.6.2', 'a' * 40, 'v4.6.2', 'HEAD',
            'https://github.com/netbox-community/netbox.git',
            self.root / 'venv/bin/python', '3.12.12', ('local_requirements.txt',), (),
        )
        self.packages = (
            InstalledPackage('example-plugin', '1.0.0', ('example_plugin',)),
            InstalledPackage('other-plugin', '2.0.0', ('other_plugin',)),
        )
        self.inventory = PluginInventory(
            self.root, hashlib.sha256(LOCAL).hexdigest(), (), self.packages,
            ('example_plugin', 'other_plugin'), (), (),
        )
        (self.root / 'local_requirements.txt').write_bytes(LOCAL)
        self.plan = build_upgrade_plan(
            self.install, self.inventory, target_netbox='5.0.1',
            selected_plugins={'example-plugin': '1.5.0'},
            available_tags=('v4.7.3', 'v5.0.1'), postgres_version='15.2',
            redis_version='7.2', reviewer=self.reviewer,
        )
        self.approval = ExecutionApproval(self.plan.fingerprint, self.install.commit,
                                          str(self.root), True)
        self.stages = (PinnedStage('4.7.3', 'b' * 40), PinnedStage('5.0.1', 'c' * 40))
        self.fetch = Mock()
        self.git = Mock(return_value=CORE)
        self.resolver = Mock(return_value=DependencyPreflight('passed', 'resolved', True))
        self.probe = Mock(return_value=('15.2', '7.2'))
        self.wheel_root = self.root / 'wheels'
        self.wheel_root.mkdir()
        def download(pins, live, path):
            path.mkdir()
            (path / 'fixture.whl').touch()
        self.download = Mock(side_effect=download)

    def reviewer(self, package, stages, python_versions, *, version, preflights):
        return PluginReview(package, version, None, tuple(
            PluginCompatibility(package, version, stage, runtime, 'compatible', (), ())
            for stage, runtime in zip(stages, python_versions)
        ), (), release_status='verified')

    def prepare(self):
        return prepare_combined_stages(
            Mock(), self.plan, self.approval, self.stages,
            fetch=self.fetch, git=self.git, resolver=self.resolver, probe=self.probe,
            wheel_root=self.wheel_root, download=self.download,
        )

    def test_required_intermediate_and_final_pins(self):
        stages = self.prepare()
        self.assertEqual(stages[0].pins.requirements, LOCAL)
        self.assertEqual(stages[0].pins.selected, ())
        self.assertIn('example-plugin==1.0.0', stages[0].pins.local_pins)
        self.assertEqual(stages[1].pins.selected, (('example-plugin', '1.5.0'),))
        self.assertIn('example-plugin==1.5.0', stages[1].pins.local_pins)
        self.assertTrue(stages[1].pins.requirements.endswith(b'other-plugin==2.0.0\n'))
        self.assertEqual(self.resolver.call_count, 2)
        self.assertIn('psycopg[c,pool]==3.2.1', self.resolver.call_args.args[1])
        self.assertEqual((self.root / 'local_requirements.txt').read_bytes(), LOCAL)
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(self.download.call_count, 2)
        self.assertNotEqual(stages[0].wheelhouse, stages[1].wheelhouse)
        self.assertEqual(self.git.call_args.args[1], ['show', 'c' * 40 + ':requirements.txt'])

    def test_preview_uses_private_wheel_staging_and_offline_pip_bootstrap(self):
        cfg = Configuration(DEFAULT_UNITS)
        config = self.root / 'netbox/netbox/configuration.py'
        config.parent.mkdir(parents=True)
        config.touch()
        stage = replace(self.prepare()[0], resolution=DependencyPreflight(
            'passed', 'resolved', True, packages=(('django', '4.2.15'),),
        ))
        services = ServiceCredentials()
        services.pin_runtime('netbox', NetBoxRuntime('netbox', self.install.python, self.root / 'netbox', {}))

        def archive(root, args, **kwargs):
            with tarfile.open(args[2].removeprefix('--output='), 'w') as stream:
                for name in ('netbox', 'netbox/netbox'):
                    entry = tarfile.TarInfo(name)
                    entry.type = tarfile.DIRTYPE
                    stream.addfile(entry)

        actual_lstat = Path.lstat

        def verify_fixture_config(path):
            if path == config:
                return SimpleNamespace(st_uid=0, st_mode=0o100644)
            return actual_lstat(path)

        with (patch('netbox_ops.upgrade_combined._run_git', side_effect=archive),
              patch('netbox_ops.upgrade_combined.run_checked') as command,
              patch('netbox_ops.upgrade_combined.validate_upgrade_runtime') as validate,
              patch('netbox_ops.upgrade_combined.static_destination'),
              patch.object(Path, 'lstat', autospec=True, side_effect=verify_fixture_config)):
            verify_combined_credential_preview(cfg, self.plan, (stage,), Path('/usr/bin/python3'), services, b'key')

        self.assertEqual(command.call_count, 4)
        prepare, pip, wheel, install = command.call_args_list
        self.assertEqual(prepare.kwargs['cwd'].parent, self.wheel_root)
        self.assertFalse(prepare.kwargs['cwd'].exists())
        self.assertEqual(pip.args[1][-2:], ['--upgrade', 'pip'])
        self.assertEqual(wheel.args[1][-1], 'wheel')
        self.assertEqual(install.args[1][-1], 'django==4.2.15')
        original, candidate, _, configuration = validate.call_args.kwargs['mounts']
        alias = original[1]
        self.assertEqual(original[0], self.root / 'netbox')
        self.assertEqual(alias.parent, self.root.parent)
        self.assertLess(alias, candidate[1])
        self.assertEqual(configuration, (alias / 'netbox/configuration.py', config))
        self.assertFalse(alias.exists())
        for call in (pip, wheel, install):
            self.assertIn('--no-index', call.args[1])
            self.assertIn(str(stage.wheelhouse), call.args[1])

    def test_conflicting_intermediate_overlap_does_not_hide_final_review(self):
        raw = LOCAL + b'additional==1.0\n'
        (self.root / 'local_requirements.txt').write_bytes(raw)
        inventory = replace(self.inventory, requirements_hash=hashlib.sha256(raw).hexdigest(),
                            packages=self.packages + (InstalledPackage('additional', '1.0', ()),))
        plan = build_upgrade_plan(
            self.install, inventory, target_netbox='5.0.1',
            selected_plugins={'example-plugin': '1.5.0'},
            available_tags=('v4.7.3', 'v5.0.1'), postgres_version='15.2',
            redis_version='7.2', reviewer=self.reviewer,
        )
        core_reader = Mock(side_effect=[(CORE + '\nadditional==2.0').encode(),
                                       (CORE + '\nadditional==1.0').encode()])
        ltree = Mock(return_value=LtreeEvidence('available'))
        resolver = Mock(return_value=DependencyPreflight('passed', 'resolved', True, (
            ('additional', '1.0'), ('django', '4.2.15'), ('psycopg', '3.2.1'),
            ('example-plugin', '1.5.0'), ('other-plugin', '2.0.0'))))
        reviewed = review_plan_dependencies(
            plan, Configuration(DEFAULT_UNITS), pin=Mock(return_value=self.stages),
            core_reader=core_reader, resolver=resolver, ltree_probe=ltree,
            credential_review=lambda plan, *_: plan,
        )
        self.assertFalse(reviewed.can_execute)
        self.assertEqual([r.resolution.status for r in reviewed.dependency_reviews], ['not-run', 'passed'])
        self.assertEqual([r.overlaps[0].status for r in reviewed.dependency_reviews], ['conflict', 'redundant'])
        self.assertEqual(ltree.call_count, 2)
        resolver.assert_called_once()
        self.assertEqual((self.root / 'local_requirements.txt').read_bytes(), raw)

    def test_download_uses_joint_pins_and_bootstrap_packages(self):
        pins = self.prepare()[1].pins
        directory = self.root / 'downloaded'
        def fetch(command, **kwargs):
            (directory / 'fixture.whl').touch()
            return SimpleNamespace(returncode=0)
        runner = Mock(side_effect=fetch)
        download_stage_wheels(pins, self.install, directory, runner=runner)
        command = runner.call_args.args[0]
        for pin in ('pip', 'wheel', *pins.core_pins, *pins.local_pins):
            self.assertIn(pin, command)
        self.assertIn('--only-binary=:all:', command)
        self.assertIn('--no-binary=psycopg-c', command)
        self.assertIn('--wheel-dir', command)
        self.assertEqual(command[5], 'wheel')
        self.assertEqual(directory.stat().st_mode & 0o777, 0o700)

    def test_only_upstream_psycopg_c_pin_allows_source_build(self):
        pins = replace(self.prepare()[1].pins, core_pins=('Django==4.2.15',),
                       local_pins=('example-plugin==1.5.0', 'psycopg[c]==3.2.1'))
        directory = self.root / 'binary-only'

        def fetch(command, **kwargs):
            (directory / 'fixture.whl').touch()
            return SimpleNamespace(returncode=0)

        runner = Mock(side_effect=fetch)
        download_stage_wheels(pins, self.install, directory, runner=runner)
        command = runner.call_args.args[0]
        self.assertIn('--only-binary=:all:', command)
        self.assertFalse(any(arg.startswith('--no-binary') for arg in command))

    def test_ldap_wheel_uses_isolated_exact_source_build_only(self):
        pins = replace(self.prepare()[1].pins, ldap_source_pin='python-ldap==3.4.8',
                       local_pins=('example-plugin==1.5.0', 'django-auth-ldap'))
        directory = self.root / 'ldap-wheels'
        raw = io.BytesIO()
        with zipfile.ZipFile(raw, 'w') as archive:
            archive.writestr('python_ldap-3.4.8.dist-info/METADATA', 'Name: python-ldap')
        filename = 'python_ldap-3.4.8-cp312-cp312-linux_x86_64.whl'
        def run(command, **kwargs):
            if command[0] == 'systemd-run':
                self.assertIn('--property=DynamicUser=yes', command)
                self.assertIn('--property=ProtectSystem=strict', command)
                self.assertIn('--property=PrivateTmp=yes', command)
                self.assertIn('--property=NoNewPrivileges=yes', command)
                self.assertIn('python-ldap==3.4.8', command)
                self.assertTrue(kwargs['capture_pipes'])
                return SimpleNamespace(returncode=0, stdout=filename.encode() + b'\n' + raw.getvalue())
            self.assertIn('--find-links', command)
            self.assertNotIn('capture_pipes', kwargs)
            self.assertIn('python-ldap==3.4.8', command)
            self.assertNotIn('--no-binary=python-ldap', command)
            self.assertIn('--only-binary=:all:', command)
            self.assertEqual((directory / filename).read_bytes(), raw.getvalue())
            (directory / 'fixture.whl').touch()
            return SimpleNamespace(returncode=0)
        runner = Mock(side_effect=run)
        download_stage_wheels(pins, self.install, directory, runner=runner)
        self.assertEqual(runner.call_count, 2)

    def test_ldap_wheel_refuses_unsafe_pin_or_filename(self):
        runner = Mock(return_value=SimpleNamespace(returncode=0, stdout=b'../unexpected.whl\ninvalid'))
        with self.assertRaisesRegex(UpgradeExecutionError, 'exact verified'):
            _build_ldap_wheel('arbitrary==1.0', self.install, self.root, runner=runner)
        runner.assert_not_called()
        with self.assertRaisesRegex(UpgradeExecutionError, 'Isolated python-ldap wheel build'):
            _build_ldap_wheel('python-ldap==3.4.8', self.install, self.root, runner=runner)
        self.assertFalse(list(self.root.glob('*.whl')))

    def test_ldap_wheel_failure_stops_transient_unit(self):
        for reason, error in (
            ('exit', None),
            ('output', ManagedOutputError('synthetic-secret')),
            ('descendants', ManagedProcessError('synthetic-secret')),
            ('interrupted', UpgradeInterrupted('synthetic-secret')),
            ('timeout', subprocess.TimeoutExpired('synthetic-secret', 330)),
        ):
            runner = Mock(return_value=SimpleNamespace(returncode=1), side_effect=error)
            with self.subTest(reason=reason), patch('netbox_ops.upgrade_combined._stop_ldap_builder') as stop:
                with self.assertRaisesRegex(CommandFailure, 'Isolated python-ldap wheel build') as raised:
                    _build_ldap_wheel('python-ldap==3.4.8', self.install, self.root, runner=runner)
                self.assertEqual(raised.exception.reason, reason)
                self.assertNotIn('synthetic-secret', str(raised.exception))
                unit = next(arg.split('=', 1)[1] for arg in runner.call_args.args[0] if arg.startswith('--unit='))
                stop.assert_called_once_with(unit)

    def test_opt_in_wheel_build_checks_executable_and_uses_minimal_environment(self):
        pins = self.prepare()[1].pins
        directory = self.root / 'isolated-wheel-download'

        def fetch(command, **kwargs):
            (directory / 'fixture.whl').touch()
            return SimpleNamespace(returncode=0)

        runner = Mock(side_effect=fetch)
        with patch('netbox_ops.upgrade_combined.trusted_discovery_executable',
                   return_value=str(self.install.python)) as trusted:
            download_stage_wheels(pins, self.install, directory, runner=runner, isolated=True)
        trusted.assert_called_once_with(str(self.install.python))
        self.assertEqual(runner.call_args.args[0][0], str(self.install.python))
        self.assertEqual(runner.call_args.kwargs['env']['PATH'], '/usr/sbin:/usr/bin:/sbin:/bin')
        self.assertNotIn('NETBOX_DB_PASSWORD', runner.call_args.kwargs['env'])

    def test_opt_in_ldap_launcher_and_failure_cleanup_are_isolated(self):
        runner = Mock(return_value=SimpleNamespace(returncode=1))
        with patch('netbox_ops.upgrade_combined.trusted_discovery_executable',
                   side_effect=[str(self.install.python), '/usr/bin/systemd-run']), patch(
                'netbox_ops.upgrade_combined._stop_ldap_builder') as stop:
            with self.assertRaisesRegex(UpgradeExecutionError, 'Isolated python-ldap wheel build'):
                _build_ldap_wheel('python-ldap==3.4.8', self.install, self.root,
                                  runner=runner, isolated=True)
        command = runner.call_args.args[0]
        self.assertEqual(command[0], '/usr/bin/systemd-run')
        self.assertIn('PATH=/usr/bin:/bin', command)
        self.assertIn(str(self.install.python), command)
        self.assertTrue(runner.call_args.kwargs['capture_pipes'])
        unit = next(arg.split('=', 1)[1] for arg in command if arg.startswith('--unit='))
        stop.assert_called_once_with(unit, isolated=True)
        cleanup = Mock(return_value=SimpleNamespace(returncode=0))
        with patch('netbox_ops.migration_environment.trusted_discovery_executable',
                   return_value='/usr/bin/systemctl'):
            _stop_ldap_builder(unit, cleanup=cleanup, isolated=True)
        self.assertEqual(cleanup.call_args.args[0], ['/usr/bin/systemctl', 'stop', unit])
        self.assertEqual(cleanup.call_args.kwargs['env']['PATH'], '/usr/sbin:/usr/bin:/sbin:/bin')

    def test_opt_in_ldap_refuses_untrusted_interpreter_or_launcher(self):
        runner = Mock()
        directory = self.root / 'rejected-ldap-build'
        for responses in ([OSError('synthetic-secret')],
                          [str(self.install.python), OSError('synthetic-secret')]):
            with self.subTest(checks=len(responses)), patch(
                    'netbox_ops.upgrade_combined.trusted_discovery_executable',
                    side_effect=responses), patch('netbox_ops.upgrade_combined._stop_ldap_builder') as stop:
                with self.assertRaisesRegex(UpgradeExecutionError,
                                            'Cannot verify isolated LDAP wheel executables') as error:
                    _build_ldap_wheel('python-ldap==3.4.8', self.install, directory,
                                      runner=runner, isolated=True)
                self.assertNotIn('synthetic-secret', str(error.exception))
                stop.assert_not_called()
                runner.assert_not_called()
                self.assertFalse(directory.exists())

    def test_opt_in_wheel_build_refuses_untrusted_interpreter_before_writes(self):
        pins = self.prepare()[1].pins
        directory = self.root / 'rejected-wheel-download'
        runner = Mock()
        with patch('netbox_ops.upgrade_combined.trusted_discovery_executable',
                   side_effect=OSError('synthetic-secret')):
            with self.assertRaisesRegex(UpgradeExecutionError, 'Cannot verify isolated wheel interpreter') as error:
                download_stage_wheels(pins, self.install, directory, runner=runner, isolated=True)
        self.assertNotIn('synthetic-secret', str(error.exception))
        self.assertFalse(directory.exists())
        runner.assert_not_called()

    def test_psycopg_build_failure_has_safe_prerequisite_hint(self):
        pins = self.prepare()[1].pins
        runner = Mock(return_value=SimpleNamespace(returncode=1))
        with self.assertRaisesRegex(UpgradeExecutionError, 'check Python headers, C compiler'):
            download_stage_wheels(pins, self.install, self.root / 'failed-build', runner=runner)

    def test_download_failure_does_not_prepare_stage(self):
        self.download.side_effect = UpgradeExecutionError('wheel download failed')
        with self.assertRaisesRegex(UpgradeExecutionError, 'wheel download failed'):
            self.prepare()
        self.assertEqual((self.root / 'local_requirements.txt').read_bytes(), LOCAL)

    def test_approval_rejects_skipping_mandatory_release(self):
        inspector = Mock(return_value=self.install)
        validate_execution_approval(self.plan, self.approval, operation='combined',
                                    fresh_plan=self.plan, inspector=inspector)
        invalid = replace(self.plan, stages=(replace(self.plan.stages[-1],
                                                    previous_netbox=self.plan.current_netbox),))
        with self.assertRaisesRegex(UpgradeExecutionError, 'required release stage'):
            validate_execution_approval(invalid, self.approval, operation='combined',
                                        fresh_plan=invalid, inspector=inspector)

    def test_final_dependency_conflict_blocks_all_mutations(self):
        self.resolver.side_effect = [DependencyPreflight('passed', 'ok', True),
                                     DependencyPreflight('blocked', 'conflict', True)]
        with self.assertRaisesRegex(UpgradeExecutionError, 'conflicting Python'):
            self.prepare()
        self.assertEqual((self.root / 'local_requirements.txt').read_bytes(), LOCAL)

    def test_recheck_rejects_new_unknown_resolution(self):
        prepared = self.prepare()[0]
        self.resolver.return_value = DependencyPreflight('unknown', 'network', False)
        with self.assertRaisesRegex(UpgradeExecutionError, 'became uncertain'):
            recheck_combined_stage(Mock(), self.install, self.plan.stages[0], prepared,
                                   self.approval, resolver=self.resolver, probe=self.probe,
                                   reviewer=self.reviewer)

    def test_recheck_rejects_new_release_warning(self):
        prepared = self.prepare()[0]

        def warning(*args, **kwargs):
            return replace(self.reviewer(*args, **kwargs), warnings=('New release warning',))

        with self.assertRaisesRegex(UpgradeExecutionError, 'new unvalidated plugin warnings'):
            recheck_combined_stage(Mock(), self.install, self.plan.stages[0], prepared,
                                   self.approval, resolver=self.resolver, probe=self.probe,
                                   reviewer=warning)

    def test_recheck_rejects_new_plugin_conflict(self):
        prepared = self.prepare()[0]

        def blocked(*args, **kwargs):
            review = self.reviewer(*args, **kwargs)
            return replace(review, stages=(replace(review.stages[0], status='blocked'),))

        with self.assertRaisesRegex(UpgradeExecutionError, 'incompatible plugin'):
            recheck_combined_stage(Mock(), self.install, self.plan.stages[0], prepared,
                                   self.approval, resolver=self.resolver, probe=self.probe,
                                   reviewer=blocked)

    def test_recheck_reads_real_server_prerequisites(self):
        prepared = self.prepare()[0]
        self.probe.return_value = ('10.0', '7.2')
        with self.assertRaisesRegex(UpgradeExecutionError, 'incompatible server'):
            recheck_combined_stage(Mock(), self.install, self.plan.stages[0], prepared,
                                   self.approval, resolver=self.resolver, probe=self.probe,
                                   reviewer=self.reviewer)

    def test_stage_applies_final_pins_before_script_with_constraints(self):
        prepared = self.prepare()[1]
        final = replace(self.install, commit='c' * 40, version='5.0.1')
        (self.root / 'requirements.txt').write_text(CORE + '\n')
        inventory = replace(
            self.inventory,
            requirements_hash=hashlib.sha256(prepared.pins.requirements).hexdigest(),
            packages=(replace(self.packages[0], version='1.5.0'), self.packages[1],
                      InstalledPackage('Django', '4.2.15', ()),
                      InstalledPackage('psycopg', '3.2.1', ())),
        )
        systemd = Mock()
        systemd.status.return_value = [
            SimpleNamespace(name=name, loaded='loaded', active='inactive')
            for name in ('netbox', 'netbox-rq')
        ]
        reader = Mock(side_effect=[self.inventory, inventory])
        runner = Mock(return_value=SimpleNamespace(
            returncode=0, stdout='{"example_plugin":"1.5.0","other_plugin":"2.0.0"}',
        ))
        services = ServiceCredentials()
        services.observe_runtime('netbox', NetBoxRuntime(
            'netbox', self.install.python, self.root / 'netbox', {'NETBOX_DB_PASSWORD': 'service-only'},
            uid=1001, gid=1001, groups=(1001,)))
        with patch('netbox_ops.upgrade_combined._apply_requirements') as apply:
            def stage_runner(live, pinned, **kwargs):
                self.assertIs(kwargs['services'], services)
                self.assertEqual(pinned, prepared.pinned)
                env = kwargs['prepare_script'](final)
                apply.assert_called_once_with(self.root, prepared.pins)
                constraints = Path(env['PIP_CONSTRAINT']).read_text()
                self.assertIn('example-plugin==1.5.0', constraints)
                self.assertIn('other-plugin==2.0.0', constraints)
                self.assertIn('django==4.2.15', constraints)
                self.assertEqual(env['PIP_ONLY_BINARY'], ':all:')
                self.assertEqual(env['PIP_NO_INDEX'], '1')
                self.assertEqual(env['PIP_FIND_LINKS'], str(prepared.wheelhouse))
                self.assertNotIn('PIP_INDEX_URL', env)
                return final
            result, loaded = run_combined_stage(
                self.install, self.plan, prepared, Path('/usr/bin/python3.12'),
                systemd=systemd, stage_runner=stage_runner, inventory_reader=reader, services=services,
                runner=runner,
            )
        self.assertEqual(result, final)
        self.assertEqual(loaded, (('example_plugin', '1.5.0'), ('other_plugin', '2.0.0')))
        self.assertEqual(runner.call_args_list[0].args[0][-1], 'check')
        self.assertNotIn('NETBOX_DB_PASSWORD', runner.call_args_list[0].kwargs['env'])
        self.assertEqual(runner.call_args_list[-1].kwargs['env']['NETBOX_DB_PASSWORD'], 'service-only')

    def test_changed_plugin_before_stage_blocks_checkout(self):
        prepared = self.prepare()[0]
        systemd = Mock()
        systemd.status.return_value = [
            SimpleNamespace(name=name, loaded='loaded', active='inactive')
            for name in ('netbox', 'netbox-rq')
        ]
        reader = Mock(return_value=replace(
            self.inventory, packages=(replace(self.packages[0], version='9.0.0'), self.packages[1]),
        ))
        stage_runner = Mock()
        with self.assertRaises(UpgradeExecutionError):
            run_combined_stage(self.install, self.plan, prepared, Path('/usr/bin/python3.12'),
                               systemd=systemd, stage_runner=stage_runner, inventory_reader=reader)
        stage_runner.assert_not_called()

    def test_changed_plugin_ownership_before_stage_blocks_checkout(self):
        prepared = self.prepare()[0]
        systemd = Mock()
        systemd.status.return_value = [
            SimpleNamespace(name=name, loaded='loaded', active='inactive')
            for name in ('netbox', 'netbox-rq')
        ]
        reader = Mock(return_value=replace(
            self.inventory, packages=(replace(self.packages[0], modules=()), self.packages[1]),
        ))
        stage_runner = Mock()
        with self.assertRaisesRegex(UpgradeExecutionError, 'configured plugins changed'):
            run_combined_stage(self.install, self.plan, prepared, Path('/usr/bin/python3.12'),
                               systemd=systemd, stage_runner=stage_runner, inventory_reader=reader)
        stage_runner.assert_not_called()

    def test_opt_in_server_probe_isolates_only_systemd_discovery(self):
        cfg = replace(Configuration(DEFAULT_UNITS), migration_environment=MigrationEnvironmentPolicy(
            Path('/etc/netbox/credentials.env'), ('NETBOX_DB_PASSWORD',), Path('/etc/custom.json')))
        runtime = NetBoxRuntime(uid=1001, gid=1001, python=self.install.python, working_directory=self.root / 'netbox',
                                  username='netbox', environment={'NETBOX_DB_PASSWORD': 'service-canary'})
        runner = Mock(return_value=SimpleNamespace(returncode=0, stdout='["15.2", "7.2.1", "6.2.5"]'))

        def discover(config, runner):
            runner(['systemctl', 'show', config.units['netbox']])
            return runtime

        with patch(
                'netbox_ops.migration_environment.trusted_discovery_executable',
                return_value='/usr/bin/systemctl'):
            self.assertEqual(probe_server_versions(cfg, self.install, runner=runner, discover=discover),
                             ('15.2', '6.2.5'))
        systemd, app = runner.call_args_list
        self.assertEqual(systemd.args[0][0], '/usr/bin/systemctl')
        self.assertEqual(set(systemd.kwargs['env']), {'PATH', 'HOME', 'LANG'})
        self.assertEqual(app.kwargs['env']['NETBOX_DB_PASSWORD'], 'service-canary')
        self.assertEqual(app.kwargs['user'], 1001)

    def test_probe_uses_lowest_redis_version_and_nonroot_user(self):
        runtime = NetBoxRuntime(uid=1001, gid=1001, python=self.install.python,
                                  working_directory=self.root / 'netbox',
                                  username='netbox', environment={})
        runner = Mock(return_value=SimpleNamespace(returncode=0, stdout='["15.2", "7.2.1", "6.2.5"]'))
        result = probe_server_versions(Mock(), self.install, runner=runner,
                                       discover=Mock(return_value=runtime))
        self.assertEqual(result, ('15.2', '6.2.5'))
        self.assertEqual(runner.call_args.kwargs['user'], 1001)


if __name__ == '__main__':
    unittest.main()
