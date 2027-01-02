"""Plugin-only upgrade tests; no package installs, migrations or service changes."""
from __future__ import annotations

import hashlib
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from netbox_ops.plugin_compatibility import (
    DependencyPreflight, PluginCompatibility, PluginReview,
)
from netbox_ops.plugin_inventory import InstalledPackage, PluginInventory
from netbox_ops.restore_environment import NetBoxRuntime, run_application
from netbox_ops.migration_environment import MigrationEnvironmentBinding, ServiceCredentials
from netbox_ops.plugin_upgrade import (
    _apply_requirements, preflight_plugin_upgrade, prepare_plugin_upgrade,
    run_plugin_stage,
)
from netbox_ops.upgrade_discovery import GitNetBoxInstallation
from netbox_ops.upgrade_execution import (
    ExecutionApproval, UpgradeExecutionError, validate_execution_approval,
)
from netbox_ops.upgrade_plan import build_upgrade_plan


LOCAL = b'# keep comment\r\nexample-plugin[extra] == 1.0.0 # selected\r\nother-plugin==2.0.0\r\n'
CORE = b'Django==5.2.6\npsycopg[c,pool]==3.2.10\n'


class _PluginFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.installation = GitNetBoxInstallation(
            self.root, '4.4.1', 'a' * 40, 'v4.4.1', 'HEAD',
            'https://github.com/netbox-community/netbox.git',
            self.root / 'venv/bin/python', '3.12.3', ('local_requirements.txt',), (),
        )
        self.local = LOCAL
        self.packages = (
            InstalledPackage('example-plugin', '1.0.0', ('example_plugin',)),
            InstalledPackage('other-plugin', '2.0.0', ('other_plugin',)),
            InstalledPackage('Django', '5.2.6', ('django',)),
            InstalledPackage('psycopg', '3.2.10', ('psycopg',)),
        )
        self.inventory = PluginInventory(
            self.root, hashlib.sha256(self.local).hexdigest(), (), self.packages,
            ('example_plugin', 'other_plugin'), (), (),
        )
        self.plan = self.build()
        self.approval = ExecutionApproval(self.plan.fingerprint, self.installation.commit,
                                          str(self.root), True)

    def review(self, package, stages, python_versions, *, version, preflights):
        chosen = version or '1.5.0'
        return PluginReview(package, chosen, None, tuple(
            PluginCompatibility(package, chosen, stage, runtime, 'compatible', (), ())
            for stage, runtime in zip(stages, python_versions)
        ), (), release_status='verified')

    def build(self, selection=None, reviewer=None):
        return build_upgrade_plan(
            self.installation, self.inventory,
            selected_plugins=selection or {'example-plugin': None},
            postgres_version='15.2', redis_version='7.2',
            reviewer=reviewer or self.review,
        )

    def prepare(self, plan=None, local=LOCAL, core=CORE):
        return prepare_plugin_upgrade(plan or self.plan, local, core)

class PluginUpgradeTests(_PluginFixture):
    def test_latest_selection_retains_its_own_compatibility_evidence(self):
        checks = {item.package: item.version for item in self.plan.stages[0].plugin_checks}
        self.assertEqual(checks['example-plugin'], '1.5.0')
        self.assertEqual(checks['other-plugin'], '2.0.0')
        prepared = self.prepare()
        self.assertEqual(prepared.selected, (('example-plugin', '1.5.0'),))
        self.assertIn(b'example-plugin[extra]==1.5.0 # selected\r\n', prepared.requirements)
        self.assertTrue(prepared.requirements.endswith(b'other-plugin==2.0.0\r\n'))
        self.assertTrue(prepared.requirements.startswith(b'# keep comment\r\n'))
        self.assertIn('psycopg[c,pool]==3.2.10', prepared.core_pins)

    def test_explicit_multiple_selection(self):
        plan = self.build({'example-plugin': '1.2.0', 'other-plugin': '2.3.0'})
        prepared = self.prepare(plan)
        self.assertEqual(dict(prepared.selected), {'example-plugin': '1.2.0', 'other-plugin': '2.3.0'})
        self.assertIn(b'other-plugin==2.3.0', prepared.requirements)

    def test_selected_conflict_is_not_overwritten_by_old_compatible_version(self):
        def review(package, stages, python_versions, *, version, preflights):
            outcome = self.review(package, stages, python_versions, version=version, preflights=preflights)
            if package == 'example-plugin' and outcome.selected_version == '1.5.0':
                return replace(outcome, stages=tuple(replace(x, status='blocked') for x in outcome.stages))
            return outcome
        plan = self.build(reviewer=review)
        self.assertFalse(plan.can_execute)
        with self.assertRaises(UpgradeExecutionError):
            self.prepare(plan)

    def test_stale_requirements_never_prepare(self):
        with self.assertRaises(UpgradeExecutionError):
            self.prepare(local=LOCAL + b'# changed\n')

    def test_core_dependency_cannot_be_selected(self):
        # Even a configured module that maps to core must not bypass the core guard.
        self.inventory = replace(self.inventory, enabled=self.inventory.enabled + ('django',))
        plan = self.build({'django': '5.2.7'})
        with self.assertRaisesRegex(UpgradeExecutionError, 'core dependencies'):
            self.prepare(plan)

    def test_backend_rejects_plan_with_ineligible_selected_package(self):
        inventory = replace(self.inventory, enabled=('other_plugin',))
        forged = replace(self.plan, source=replace(self.plan.source, inventory=inventory))
        with self.assertRaisesRegex(UpgradeExecutionError, 'configured plugins'):
            self.prepare(forged)
        with self.assertRaisesRegex(UpgradeExecutionError, 'configured plugins'):
            validate_execution_approval(
                forged, self.approval, operation='plugins',
                inspector=Mock(return_value=self.installation), fresh_plan=forged)

    def test_additional_local_pin_is_preserved(self):
        raw = LOCAL + b'tomli-w==1.2.0\r\n'
        inventory = replace(
            self.inventory, requirements_hash=hashlib.sha256(raw).hexdigest(),
            packages=self.packages + (InstalledPackage('tomli-w', '1.2.0', ('tomli_w',)),))
        plan = replace(self.plan, source=replace(self.plan.source, inventory=inventory))
        prepared = self.prepare(plan, local=raw)
        self.assertIn(b'tomli-w==1.2.0\r\n', prepared.requirements)
        self.assertIn('tomli-w==1.2.0', prepared.local_pins)
        self.assertEqual(dict(prepared.expected)['tomli-w'], '1.2.0')

    def test_identical_core_pin_is_retained_in_plugin_only_upgrade(self):
        raw = LOCAL + b'dJango==5.2.6 # local reason\r\n'
        inventory = replace(self.inventory, requirements_hash=hashlib.sha256(raw).hexdigest())
        plan = replace(self.plan, source=replace(self.plan.source, inventory=inventory))
        pins = self.prepare(plan, local=raw)
        self.assertTrue(pins.requirements.endswith(b'dJango==5.2.6 # local reason\r\n'))
        self.assertIn('dJango==5.2.6', pins.local_pins)
        self.assertEqual(dict(pins.expected)['django'], '5.2.6')
        self.assertEqual(pins.overlaps[0].status, 'redundant')

    def test_conflicting_or_ambiguous_core_pin_never_prepares(self):
        for pin, status in ((b'django==5.2.5', 'conflict'),):
            with self.subTest(pin=pin):
                raw = LOCAL + pin + b'\r\n'
                inventory = replace(self.inventory, requirements_hash=hashlib.sha256(raw).hexdigest())
                plan = replace(self.plan, source=replace(self.plan.source, inventory=inventory))
                with self.assertRaisesRegex(UpgradeExecutionError, 'django: local .*core Django==5.2.6.*' + status):
                    self.prepare(plan, local=raw)

    def test_bare_and_extra_core_declarations_are_preserved_and_resolved(self):
        for declaration in (b'django', b'django[extra]==5.2.6'):
            with self.subTest(declaration=declaration):
                raw = LOCAL + declaration + b' # local reason\r\n'
                inventory = replace(self.inventory, requirements_hash=hashlib.sha256(raw).hexdigest())
                plan = replace(self.plan, source=replace(self.plan.source, inventory=inventory))
                pins = self.prepare(plan, local=raw)
                self.assertTrue(pins.requirements.endswith(declaration + b' # local reason\r\n'))
                self.assertIn(declaration.decode(), pins.local_pins)
                self.assertEqual(pins.overlaps[0].status, 'review')
                self.assertEqual(dict(pins.expected)['django'], '5.2.6')
        inventory = replace(self.inventory, requirements_hash=hashlib.sha256(LOCAL).hexdigest())
        plan = replace(self.plan, source=replace(self.plan.source, inventory=inventory))
        with self.assertRaisesRegex(UpgradeExecutionError, 'overlap'):
            self.prepare(plan, local=LOCAL, core=CORE + b'other-plugin==2.0.0\n')

    def test_non_plugin_declarations_do_not_require_matching_installed_pins(self):
        raw = LOCAL + b'django-auth-ldap[extra]  # keep bare\r\ntomli-w==1.2.0\r\n'
        inventory = replace(self.inventory, requirements_hash=hashlib.sha256(raw).hexdigest(),
                            packages=self.packages + (InstalledPackage('django-auth-ldap', '5.0.0', ()),
                                                      InstalledPackage('tomli-w', '1.1.0', ())))
        plan = replace(self.plan, source=replace(self.plan.source, inventory=inventory))
        prepared = self.prepare(plan, local=raw)
        self.assertTrue(prepared.requirements.endswith(raw[len(LOCAL):]))
        self.assertIn('django-auth-ldap[extra]', prepared.local_pins)
        self.assertIn('django-auth-ldap[extra]==5.0.0', prepared.preferred_local)
        self.assertNotIn('django-auth-ldap', dict(prepared.expected))
        self.assertEqual(dict(prepared.expected)['tomli-w'], '1.2.0')
        from netbox_ops.plugin_upgrade import bind_reviewed_dependencies
        with self.assertRaisesRegex(UpgradeExecutionError, 'approved full dependency report'):
            bind_reviewed_dependencies(plan, 0, self.installation.commit, CORE, prepared)

    def test_ldap_source_exception_requires_declared_ldap_and_known_version(self):
        raw = LOCAL + b'django-auth-ldap  # preserve\r\n'
        packages = self.packages + (InstalledPackage('django-auth-ldap', '5.4.0', ()),
                                    InstalledPackage('python-ldap', '3.4.8', ()))
        inventory = replace(self.inventory, requirements_hash=hashlib.sha256(raw).hexdigest(),
                            packages=packages)
        plan = replace(self.plan, source=replace(self.plan.source, inventory=inventory))
        pins = self.prepare(plan, local=raw)
        self.assertEqual(pins.ldap_source_pin, 'python-ldap==3.4.8')
        self.assertTrue(pins.requirements.endswith(raw[len(LOCAL):]))
        self.assertNotIn('python-ldap', dict(pins.expected))
        unrelated = replace(inventory, requirements_hash=hashlib.sha256(LOCAL).hexdigest())
        unrelated_plan = replace(plan, source=replace(plan.source, inventory=unrelated))
        self.assertIsNone(self.prepare(unrelated_plan).ldap_source_pin)

    def test_core_versions_must_match_installed_release(self):
        with self.assertRaises(UpgradeExecutionError):
            self.prepare(core=b'Django==5.2.7\n')

    def test_unselected_bare_or_unsafe_requirements_rejected(self):
        for raw in (b'other-plugin\n', b'other-plugin==2.0.0\n-r secret.txt\n',
                    b'other-plugin==2.0.0\nother-plugin==2.0.0\n',
                    b'other-plugin @ https://example.org/package.whl\n'):
            with self.subTest(raw=raw):
                inventory = replace(self.inventory, requirements_hash=hashlib.sha256(raw).hexdigest())
                plan = replace(self.plan, source=replace(self.plan.source, inventory=inventory))
                with self.assertRaises(UpgradeExecutionError):
                    self.prepare(plan, local=raw)

    def test_append_selected_package_without_rewriting_unselected_pin(self):
        raw = b'other-plugin==2.0.0\n'
        inventory = replace(self.inventory, requirements_hash=hashlib.sha256(raw).hexdigest())
        plan = replace(self.plan, source=replace(self.plan.source, inventory=inventory))
        prepared = self.prepare(plan, local=raw)
        self.assertEqual(prepared.requirements, raw + b'example-plugin==1.5.0\n')

    def test_plugin_only_approval_preserves_checkout(self):
        inspector = Mock(return_value=self.installation)
        validate_execution_approval(self.plan, self.approval, operation='plugins',
                                    inspector=inspector, fresh_plan=self.plan)
        with self.assertRaises(UpgradeExecutionError):
            validate_execution_approval(self.plan, self.approval, inspector=inspector,
                                        fresh_plan=self.plan)
        stale = replace(self.plan, source=replace(
            self.plan.source, inventory=replace(self.inventory, enabled=('other_plugin',)),
        ))
        with self.assertRaises(UpgradeExecutionError):
            validate_execution_approval(self.plan, self.approval, operation='plugins',
                                        inspector=inspector, fresh_plan=stale)

    def test_joint_resolution_and_unknown_confirmation(self):
        (self.root / 'requirements.txt').write_bytes(CORE)
        (self.root / 'local_requirements.txt').write_bytes(LOCAL)
        resolver = Mock(return_value=DependencyPreflight('blocked', 'conflict', True))
        with self.assertRaisesRegex(UpgradeExecutionError, 'confirmed a conflict'):
            preflight_plugin_upgrade(self.plan, self.approval, resolver=resolver)
        resolver.return_value = DependencyPreflight('unknown', 'network', False)
        with self.assertRaisesRegex(UpgradeExecutionError, 'Explicit confirmation'):
            preflight_plugin_upgrade(self.plan, replace(self.approval, approved_unknowns=False),
                                     resolver=resolver)
        prepared = preflight_plugin_upgrade(self.plan, self.approval, resolver=resolver)
        self.assertEqual(resolver.call_args.args[:2], (prepared.local_pins, prepared.core_pins))
        self.assertEqual(resolver.call_args.kwargs['interpreter'], self.installation.python)

    def test_bound_preflight_isolates_wheel_download_and_resolver(self):
        (self.root / 'requirements.txt').write_bytes(CORE)
        (self.root / 'local_requirements.txt').write_bytes(LOCAL)
        plan = replace(self.plan, migration_environment_binding=MigrationEnvironmentBinding(bytes(32)))
        resolver = Mock(return_value=DependencyPreflight('passed', 'resolved', True))
        download = Mock()
        wheelhouse = self.root / 'wheels'
        prepared = preflight_plugin_upgrade(
            plan, self.approval, resolver=resolver, download=download, wheelhouse=wheelhouse)
        self.assertEqual(prepared.wheelhouse, wheelhouse)
        self.assertEqual(download.call_args.args[1:], (self.installation, wheelhouse))
        self.assertEqual(download.call_args.kwargs, {'isolated': True})
        self.assertEqual(resolver.call_args.kwargs, {
            'interpreter': self.installation.python, 'wheelhouse': wheelhouse, 'isolated': True,
        })

    @unittest.skipUnless(os.geteuid() == 0, 'Root ownership required for atomic pin update')
    def test_atomic_write_and_stale_source(self):
        path = self.root / 'local_requirements.txt'
        path.write_bytes(LOCAL)
        prepared = self.prepare()
        _apply_requirements(self.root, prepared)
        self.assertEqual(path.read_bytes(), prepared.requirements)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(UpgradeExecutionError):
            _apply_requirements(self.root, prepared)


class PluginStageTests(_PluginFixture):
    def setUp(self):
        super().setUp()
        self.prepared = self.prepare()
        self.systemd = Mock()
        self.systemd.status.return_value = [
            SimpleNamespace(name=name, loaded='loaded', active='inactive')
            for name in ('netbox', 'netbox-rq')
        ]
        final = replace(self.inventory, requirements_hash=hashlib.sha256(self.prepared.requirements).hexdigest(),
                        packages=(replace(self.packages[0], version='1.5.0'), *self.packages[1:]))
        self.inventory_reader = Mock(side_effect=[self.inventory, final])
        self.inspector = Mock(return_value=self.installation)
        self.runner = Mock(side_effect=self.respond)
        self.apply = self.enterContext(patch('netbox_ops.plugin_upgrade._apply_requirements'))
        self.runtime = NetBoxRuntime('netbox', self.installation.python, self.root / 'netbox',
                                     {}, uid=1001, gid=1001, groups=(1001,))
        def collect(runtime, root, env, operation, runner):
            run_application(runtime, [str(root / 'netbox/manage.py'), 'collectstatic', '--no-input'],
                            environment=env, runner=runner, capture=False)
        self.enterContext(patch('netbox_ops.upgrade_application._collect_static', side_effect=collect))

    def respond(self, command, **kwargs):
        return SimpleNamespace(returncode=0, stdout='{"example_plugin":"1.5.0","other_plugin":"2.0.0"}')

    def run_stage(self, **kwargs):
        if 'migration' not in kwargs:
            if 'services' not in kwargs:
                kwargs['services'] = ServiceCredentials()
            services = kwargs['services']
            services.observe_runtime('netbox', replace(self.runtime, environment=services.selected()))
        return run_plugin_stage(
            self.installation, self.plan, self.prepared, Path('/usr/bin/python3.12'),
            systemd=self.systemd, runner=self.runner, inspector=self.inspector,
            inventory_reader=self.inventory_reader, **kwargs,
        )

    def test_install_migrate_and_load_without_checkout(self):
        loaded = self.run_stage()
        self.assertEqual(loaded, (('example_plugin', '1.5.0'), ('other_plugin', '2.0.0')))
        commands = [call.args[0] for call in self.runner.call_args_list]
        self.assertIn('example-plugin[extra]==1.5.0', commands[0])
        self.assertIn('other-plugin==2.0.0', commands[0])
        self.assertIn('Django==5.2.6', commands[0])
        self.assertIn('--only-binary=:all:', commands[0])
        self.assertEqual(commands[1][-1], 'check')
        self.assertEqual(commands[3][-2:], ['migrate', '--no-input'])
        self.assertEqual(commands[4][-2:], ['collectstatic', '--no-input'])
        self.assertEqual(commands[5][-2:], ['migrate', '--check'])
        self.assertTrue(all(cmd[0] == str(self.installation.python) for cmd in commands))
        self.systemd.start.assert_not_called()

    def test_automatic_service_credentials_never_reach_pip(self):
        services = ServiceCredentials()
        services.observe({'NETBOX_DB_PASSWORD': 'service-only', 'PATH': 'untrusted'})
        self.run_stage(services=services)
        for index, call in enumerate(self.runner.call_args_list):
            self.assertEqual(call.kwargs['env'].get('NETBOX_DB_PASSWORD'),
                             None if index < 2 else 'service-only')
            self.assertNotIn('untrusted', repr(call))

    def test_bound_stage_requires_matching_migration_context(self):
        self.plan = replace(self.plan, migration_environment_binding=MigrationEnvironmentBinding(bytes(32)))
        with self.assertRaisesRegex(UpgradeExecutionError, 'changed after approval'):
            self.run_stage()
        self.apply.assert_not_called()
        self.runner.assert_not_called()
        migration = Mock()
        migration.matches_plan.return_value = False
        with self.assertRaisesRegex(UpgradeExecutionError, 'changed after approval'):
            self.run_stage(migration=migration)
        self.apply.assert_not_called()

    def test_credentials_only_reach_application_commands(self):
        self.plan = replace(self.plan, migration_environment_binding=MigrationEnvironmentBinding(bytes(32)))
        migration = Mock()
        migration.matches_plan.return_value = True
        migration.service_runtime.return_value = self.runtime
        migration.application_environment.return_value = {'NETBOX_DB_PASSWORD': 'synthetic-canary'}
        with patch.dict(os.environ, {'NETBOX_DB_PASSWORD': 'synthetic-parent'}):
            self.run_stage(migration=migration)
        calls = self.runner.call_args_list
        self.assertEqual(len(calls), 7)
        for call in calls[:2]:
            self.assertNotIn('NETBOX_DB_PASSWORD', call.kwargs['env'])
        for call in calls[2:]:
            self.assertEqual(call.kwargs['env']['NETBOX_DB_PASSWORD'], 'synthetic-canary')
        self.assertEqual([item.kwargs for item in self.inspector.call_args_list],
                         [{'isolated': True}] * 2)
        self.assertEqual(migration.revalidate.call_count, 8)
        self.assertEqual(migration.application_environment.call_count, 5)

    def test_revalidation_failure_prevents_next_mutation(self):
        self.plan = replace(self.plan, migration_environment_binding=MigrationEnvironmentBinding(bytes(32)))
        migration = Mock()
        migration.matches_plan.return_value = True
        migration.service_runtime.return_value = self.runtime
        migration.revalidate.side_effect = UpgradeExecutionError('Migration environment changed after approval')
        with self.assertRaisesRegex(UpgradeExecutionError, 'changed after approval'):
            self.run_stage(migration=migration)
        self.apply.assert_not_called()
        self.runner.assert_not_called()
        migration.revalidate.side_effect = None
        migration.application_environment.side_effect = [
            {'NETBOX_DB_PASSWORD': 'synthetic-canary'},
            UpgradeExecutionError('Migration environment changed after approval'),
        ]
        self.inventory_reader.side_effect = [self.inventory, replace(
            self.inventory, requirements_hash=hashlib.sha256(self.prepared.requirements).hexdigest(),
            packages=(replace(self.packages[0], version='1.5.0'), *self.packages[1:]))]
        with self.assertRaisesRegex(UpgradeExecutionError, 'changed after approval'):
            self.run_stage(migration=migration)
        self.assertEqual(self.runner.call_count, 3)  # pip twice, Django check, no migrate

    def test_failed_install_never_migrates(self):
        self.runner.side_effect = None
        self.runner.return_value = SimpleNamespace(returncode=1, stdout='secret')
        with self.assertRaisesRegex(UpgradeExecutionError, 'installation failed') as caught:
            self.run_stage()
        self.assertNotIn('secret', str(caught.exception))
        self.assertEqual(self.runner.call_count, 1)
        self.systemd.start.assert_not_called()

    def test_unselected_plugin_drift_blocks_migrations(self):
        final = replace(self.inventory, requirements_hash=hashlib.sha256(self.prepared.requirements).hexdigest(),
                        packages=(replace(self.packages[0], version='1.5.0'),
                                  replace(self.packages[1], version='9.0.0'), *self.packages[2:]))
        self.inventory_reader.side_effect = [self.inventory, final]
        with self.assertRaisesRegex(UpgradeExecutionError, 'differ from approved pins'):
            self.run_stage()
        self.assertEqual(self.runner.call_count, 2)

    def test_changed_plugin_ownership_blocks_migrations(self):
        final = replace(
            self.inventory, requirements_hash=hashlib.sha256(self.prepared.requirements).hexdigest(),
            packages=(replace(self.packages[0], version='1.5.0', modules=()), *self.packages[1:]))
        self.inventory_reader.side_effect = [self.inventory, final]
        with self.assertRaisesRegex(UpgradeExecutionError, 'differ from approved pins'):
            self.run_stage()
        self.assertEqual(self.runner.call_count, 2)

    def test_active_writer_blocks_pin_update(self):
        self.systemd.status.return_value[0].active = 'active'
        with self.assertRaises(UpgradeExecutionError):
            self.run_stage()
        self.apply.assert_not_called()
        self.runner.assert_not_called()

    def test_timeout_does_not_expose_package_output(self):
        self.runner.side_effect = subprocess.TimeoutExpired('secret', 120)
        with self.assertRaises(UpgradeExecutionError) as caught:
            self.run_stage()
        self.assertNotIn('secret', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
