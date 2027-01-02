"""Offline plan dependency review and immutable approval regression tests."""
import hashlib
import json
import pickle
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from netbox_ops.restore_environment import NetBoxRuntime
from netbox_ops.config import Configuration, DEFAULT_UNITS
from netbox_ops.i18n import Translator
from netbox_ops.migration_environment import (
    MigrationEnvironmentError, MigrationEnvironmentPolicy, MigrationEnvironmentReason,
    MigrationEnvironmentSnapshot,
)
from netbox_ops.plugin_compatibility import DependencyPreflight, PluginCompatibility, PluginReview
from netbox_ops.plugin_inventory import InstalledPackage, PluginInventory
from netbox_ops.plugin_upgrade import bind_reviewed_dependencies, prepare_plugin_upgrade
from netbox_ops.upgrade_discovery import GitNetBoxInstallation
from netbox_ops.upgrade_execution import UpgradeExecutionError
from netbox_ops.upgrade_git import PinnedStage
from netbox_ops.upgrade_messages import UpgradeMessage
from netbox_ops.upgrade_plan import UpgradePlanError, build_upgrade_plan
from netbox_ops.upgrade_preflight import review_plan_dependencies, target_requirements
from netbox_ops.upgrade_runtime import LtreeEvidence, probe_ltree
from netbox_ops.upgrade_ui import summary_lines


class DependencyReviewTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.live = GitNetBoxInstallation(
            self.root, '4.6.1', 'a' * 40, 'v4.6.1', 'HEAD',
            'https://github.com/netbox-community/netbox.git',
            self.root / 'venv/bin/python', '3.12.3', ('local_requirements.txt',), (),
        )
        self.local = b'# keep\ndisabled-plugin==1.0\n'
        self.core = b'Django==5.2.1'
        self.installed = (InstalledPackage('django', '5.2.1', ()),
                          InstalledPackage('disabled-plugin', '1.0', ()))
        (self.root / 'requirements.txt').write_bytes(self.core)
        (self.root / 'local_requirements.txt').write_bytes(self.local)
        self.pin = Mock(return_value=(PinnedStage('4.7.3', 'b' * 40),))
        self.read = Mock(return_value=b'Django==6.1.0')
        self.resolver = Mock(return_value=DependencyPreflight(
            'passed', 'resolved', True, (('django', '6.1.0'), ('disabled-plugin', '1.0'),
                                         ('transitive', '2.0')),
        ))
        self.download = Mock()
        self.ltree = Mock(return_value=LtreeEvidence('available'))
        self.cfg = Configuration(DEFAULT_UNITS)

    def reviewer(self, package, stages, runtimes, *, version, preflights):
        chosen = version or '2.0'
        return PluginReview(package, chosen, None, tuple(
            PluginCompatibility(package, chosen, stage, runtime, 'compatible', (), ())
            for stage, runtime in zip(stages, runtimes)
        ), (), release_status='verified')

    def build(self, target='4.7.3', selected=None, *, inventory_packages=None, enabled=()):
        local = (self.root / 'local_requirements.txt').read_bytes()
        inventory = PluginInventory(
            self.root, hashlib.sha256(local).hexdigest(), (),
            self.installed if inventory_packages is None else inventory_packages, enabled, (), (),
        )
        return build_upgrade_plan(
            self.live, inventory, target_netbox=target, selected_plugins=selected,
            available_tags=('v4.7.3',), postgres_version='16.2', redis_version='7.2',
            reviewer=self.reviewer,
        )

    def review(self, plan):
        return review_plan_dependencies(
            plan, self.cfg, pin=self.pin, core_reader=self.read, resolver=self.resolver,
            download=self.download, ltree_probe=self.ltree,
            credential_review=lambda plan, *_: plan,
        )

    def test_netbox_only_checks_disabled_local_package_and_core(self):
        plan = self.review(self.build())
        self.assertTrue(plan.can_execute)
        review = plan.dependency_reviews[0]
        self.assertEqual(review.commit, 'b' * 40)
        self.assertEqual(dict(review.exact_pins), {'django': '6.1.0', 'disabled-plugin': '1.0'})
        self.assertIn(('django', '5.2.1', '6.1.0'), review.changes)
        self.assertIn(('transitive', None, '2.0'), review.changes)
        self.assertIn('  django: 5.2.1 -> 6.1.0', summary_lines(plan, Translator('en')))
        self.assertEqual((self.root / 'local_requirements.txt').read_bytes(), self.local)
        self.assertEqual((self.root / 'requirements.txt').read_bytes(), self.core)
        self.ltree.assert_called_once_with(self.cfg, self.live)
        self.assertFalse(self.download.called)

    def test_application_credential_revision_changes_automatic_plan_approval(self):
        signatures = iter(('a' * 64, 'b' * 64))

        def verify(cfg, installation, base, enabled, *, services, credential_key):
            context = NetBoxRuntime('netbox', installation.python, installation.root / 'netbox',
                                    {'NETBOX_DB_PASSWORD': 'synthetic-plan-canary'}, uid=123, gid=124)
            services.observe_runtime('netbox', context)
            services.observe_signature(next(signatures))
            return 'c' * 64

        def review():
            return review_plan_dependencies(
                self.build(), self.cfg, pin=self.pin, core_reader=self.read, resolver=self.resolver,
                download=self.download, ltree_probe=self.ltree, runtime_check=verify,
                base_resolver=Mock(return_value=Path('/usr/bin/python3.12')),
            )

        with (patch('netbox_ops.upgrade_preflight.automatic_binding_key', return_value=bytes(32)),
              patch('netbox_ops.upgrade_preflight.static_destination'),
              patch('netbox_ops.upgrade_preflight._run_git',
                    return_value='fccc9e803e53ffd4e174b407ce57c76adb955466')):
            first, second = review(), review()
        self.assertTrue(first.can_execute and second.can_execute)
        self.assertNotEqual(first.fingerprint, second.fingerprint)
        self.assertNotIn('synthetic-plan-canary', repr(first))
        for language in ('en', 'pt'):
            translator = Translator(language)
            self.assertIn(translator('upgrade_msg_credential_verified'),
                          summary_lines(first, translator, localized=True))

    def test_new_core_package_with_identical_local_pin_is_resolved_and_retained(self):
        self.read.return_value += b'\nDisabled_Plugin==1.0'
        plan = self.review(self.build())
        self.assertTrue(plan.can_execute)
        review = plan.dependency_reviews[0]
        self.assertEqual(review.overlaps[0].status, 'redundant')
        self.assertIn('disabled-plugin==1.0', self.resolver.call_args.args[0])
        self.assertIn('Disabled_Plugin==1.0', self.resolver.call_args.args[1])
        self.assertIn('Redundant identical pin', '\n'.join(summary_lines(plan, Translator('en'))))
        self.assertIn('Pin redundante', '\n'.join(summary_lines(plan, Translator('pt'))))
        self.assertEqual((self.root / 'local_requirements.txt').read_bytes(), self.local)
        # Approval binds the overlapping evidence, not just a package version.
        pins = prepare_plugin_upgrade(plan, self.local, self.read.return_value, stage_index=0)
        with self.assertRaisesRegex(UpgradeExecutionError, 'changed after plan approval'):
            bind_reviewed_dependencies(plan, 0, 'b' * 40, self.read.return_value,
                                       replace(pins, overlaps=()))
        # A redundant pin does not waive the complete dependency resolver.
        self.resolver.return_value = DependencyPreflight('blocked', 'conflict', True)
        self.assertFalse(self.review(self.build()).can_execute)

    def test_conflict_blocks_resolver_but_reports_independent_ltree(self):
        self.read.return_value += b'\nDisabled_Plugin==2.0'
        self.ltree.return_value = LtreeEvidence('permission')
        plan = self.review(self.build())
        self.assertFalse(plan.can_execute)
        review = plan.dependency_reviews[0]
        self.assertEqual(review.overlaps[0].status, 'conflict')
        self.assertEqual(review.resolution.status, 'not-run')
        self.assertEqual(review.ltree, 'permission')
        self.resolver.assert_not_called()
        self.download.assert_not_called()
        self.ltree.assert_called_once()
        summary = '\n'.join(summary_lines(plan, Translator('en')))
        self.assertIn('local disabled-plugin==1.0; core Disabled_Plugin==2.0', summary)
        self.assertIn('not run', summary)
        self.assertEqual((self.root / 'local_requirements.txt').read_bytes(), self.local)

    def test_unpinned_non_plugin_preference_and_reviewed_binding(self):
        local = b'disabled-plugin  # preserve\n'
        (self.root / 'local_requirements.txt').write_bytes(local)
        plan = self.review(self.build())
        self.assertTrue(plan.can_execute)
        self.assertIn('disabled-plugin==1.0', self.resolver.call_args.args[0])
        review = plan.dependency_reviews[0]
        self.assertFalse(review.local_diagnostics)
        self.assertNotIn('disabled-plugin', dict(review.exact_pins))
        self.assertEqual(dict(review.resolution.packages)['disabled-plugin'], '1.0')
        pins = prepare_plugin_upgrade(plan, local, self.read.return_value, stage_index=0)
        bound = bind_reviewed_dependencies(plan, 0, 'b' * 40, self.read.return_value, pins)
        self.assertIn('disabled-plugin==1.0', bound.local_pins)
        self.assertEqual(bound.requirements, local)
        self.assertEqual((self.root / 'local_requirements.txt').read_bytes(), local)

    def test_unpinned_non_plugin_can_change_only_after_reviewed_resolution(self):
        local = b'disabled-plugin[foo]  # preserve\n'
        (self.root / 'local_requirements.txt').write_bytes(local)
        preferred = self.resolver.return_value
        changed = replace(preferred, packages=(('django', '6.1.0'), ('disabled-plugin', '2.0'),
                                               ('transitive', '2.0')))
        self.resolver.side_effect = [DependencyPreflight('blocked', 'conflict', True), changed]
        plan = self.review(self.build())
        self.assertTrue(plan.can_execute)
        self.assertIn('disabled-plugin[foo]==1.0', self.resolver.call_args_list[0].args[0])
        self.assertIn('disabled-plugin[foo]', self.resolver.call_args_list[1].args[0])
        self.assertTrue(self.resolver.call_args_list[1].kwargs['allow_unpinned'])
        self.assertIn(('disabled-plugin', '1.0', '2.0'), plan.dependency_reviews[0].changes)
        pins = prepare_plugin_upgrade(plan, local, self.read.return_value, stage_index=0)
        bound = bind_reviewed_dependencies(plan, 0, 'b' * 40, self.read.return_value, pins)
        self.assertIn('disabled-plugin[foo]==2.0', bound.local_pins)
        self.assertEqual(bound.requirements, local)
        self.assertEqual((self.root / 'local_requirements.txt').read_bytes(), local)

    def test_bare_configured_plugin_remains_a_pin_blocker(self):
        local = b'disabled-plugin\n'
        (self.root / 'local_requirements.txt').write_bytes(local)
        packages = (self.installed[0], replace(self.installed[1], modules=('disabled_plugin',)))
        plan = self.review(self.build(inventory_packages=packages, enabled=('disabled_plugin',)))
        self.assertFalse(plan.can_execute)
        self.assertIn('Pin unselected configured plugins', ' '.join(plan.blockers))
        self.resolver.assert_not_called()
        item, = plan.dependency_reviews[0].local_diagnostics
        self.assertEqual((item.name, item.declaration, item.installed, item.stage, item.reason, item.action),
                         ('disabled-plugin', 'disabled-plugin', '1.0', '4.7.3', 'unpinned', 'review-pin'))
        for language in ('en', 'pt'):
            summary = '\n'.join(summary_lines(plan, Translator(language)))
            self.assertIn('disabled-plugin', summary)
            self.assertIn('1.0', summary)
            self.assertIn('4.7.3', summary)

    def test_local_diagnostics_name_every_blocker_without_leaking_url(self):
        local = b'disabled-plugin==2.0\nmissing-package\nprivate @ https://user:secret@example.invalid/p.whl\n'
        (self.root / 'local_requirements.txt').write_bytes(local)
        plan = self.review(self.build())
        self.assertFalse(plan.can_execute)
        diagnostics = {item.name: item for item in plan.dependency_reviews[0].local_diagnostics}
        self.assertNotIn('disabled-plugin', diagnostics)
        self.assertNotIn('missing-package', diagnostics)
        self.assertEqual(diagnostics['private'].reason, 'ambiguous')
        self.assertTrue(all(item.action == 'manual-review' for item in diagnostics.values()))
        self.assertNotIn('secret', '\n'.join(summary_lines(plan, Translator('en'), details=True)))
        self.resolver.assert_not_called()
        self.download.assert_not_called()
        self.assertEqual((self.root / 'local_requirements.txt').read_bytes(), local)

    def test_compatibility_block_keeps_independent_local_diagnostics_without_resolver(self):
        local = b'disabled-plugin\n'
        (self.root / 'local_requirements.txt').write_bytes(local)
        packages = (self.installed[0], replace(self.installed[1], modules=('disabled_plugin',)))
        base = self.build(inventory_packages=packages, enabled=('disabled_plugin',))
        blocked = replace(base, blockers=('Plugin compatibility conflict',))
        plan = self.review(blocked)
        self.assertFalse(plan.can_execute)
        review = plan.dependency_reviews[0]
        self.assertEqual(review.resolution.status, 'not-run')
        self.assertEqual(review.local_diagnostics[0].name, 'disabled-plugin')
        self.ltree.assert_called_once()
        self.resolver.assert_not_called()
        self.download.assert_not_called()
        self.assertEqual((self.root / 'local_requirements.txt').read_bytes(), local)

    def test_combined_and_plugin_only_review_exact_selection(self):
        local = self.local + b'configured-plugin==1.0\n'
        (self.root / 'local_requirements.txt').write_bytes(local)
        packages = self.installed + (InstalledPackage('configured-plugin', '1.0', ('configured_plugin',)),)
        # Same local package is redundantly pinned in both current and target core.
        (self.root / 'requirements.txt').write_bytes(self.core + b'\ndisabled-plugin==1.0')
        self.read.return_value += b'\ndisabled-plugin==1.0'
        for target, django in ((None, '5.2.1'), ('4.7.3', '6.1.0')):
            with self.subTest(target=target):
                self.resolver.return_value = DependencyPreflight(
                    'passed', 'resolved', True, (('django', django), ('disabled-plugin', '1.0'),
                                                 ('configured-plugin', '2.0')),
                )
                plan = self.review(self.build(target, {'configured-plugin': '2.0'},
                                              inventory_packages=packages, enabled=('configured_plugin',)))
                self.assertTrue(plan.can_execute)
                review = plan.dependency_reviews[0]
                self.assertIn(('configured-plugin', '1.0', '2.0'), review.changes)
                self.assertEqual(review.overlaps[0].status, 'redundant')
                self.assertEqual(dict(review.exact_pins)['disabled-plugin'], '1.0')
                self.assertIn('disabled-plugin==1.0', self.resolver.call_args.args[0])
                self.assertEqual((self.root / 'local_requirements.txt').read_bytes(), local)
        self.assertEqual(self.pin.call_count, 1)

    def test_disabled_plugin_cannot_be_selected_for_dependency_review(self):
        packages = (self.installed[0], replace(self.installed[1], modules=('disabled_plugin',)))
        for target in (None, '4.7.3'):
            with self.subTest(target=target):
                with self.assertRaisesRegex(UpgradePlanError, 'configured plugins'):
                    self.build(target, {'disabled-plugin': '2.0'}, inventory_packages=packages)
        self.pin.assert_not_called()
        self.resolver.assert_not_called()

    def test_conflict_and_unknown_are_distinct_nonexecutable_plans(self):
        self.resolver.return_value = DependencyPreflight('blocked', 'conflict', True)
        blocked = self.review(self.build())
        self.assertFalse(blocked.can_execute)
        self.assertIn('confirmed a conflict', ' '.join(blocked.blockers))
        self.download.assert_not_called()
        self.resolver.return_value = DependencyPreflight('unknown', 'network')
        self.download.side_effect = UpgradeExecutionError('network unavailable')
        unknown = self.review(self.build())
        self.assertFalse(unknown.can_execute)
        self.assertIn('uncertain', ' '.join(unknown.warnings))
        self.assertNotIn('confirmed a conflict', ' '.join(unknown.blockers))

    def test_wheel_only_fallback_resolves_without_live_install(self):
        resolved = self.resolver.return_value
        self.resolver.side_effect = [DependencyPreflight('unknown', 'wheel unavailable'), resolved]
        plan = self.review(self.build())
        self.assertTrue(plan.can_execute)
        self.download.assert_called_once()
        self.assertIn('wheelhouse', self.resolver.call_args.kwargs)

    def test_dependency_drift_invalidates_fingerprint_and_artifacts(self):
        original = self.review(self.build())
        self.resolver.return_value = replace(self.resolver.return_value,
            packages=(('django', '6.1.0'), ('disabled-plugin', '1.0'), ('transitive', '2.1')))
        changed = self.review(self.build())
        self.assertNotEqual(original.fingerprint, changed.fingerprint)
        pins = prepare_plugin_upgrade(original, self.local, self.read.return_value, stage_index=0)
        bound = bind_reviewed_dependencies(original, 0, 'b' * 40, self.read.return_value, pins)
        self.assertIn(('transitive', '2.0'), bound.expected)
        with self.assertRaisesRegex(UpgradeExecutionError, 'changed after plan approval'):
            bind_reviewed_dependencies(original, 0, 'c' * 40, self.read.return_value, pins)

    def test_ltree_missing_or_unverified_blocks_before_approval(self):
        for status in ('missing', 'permission', 'unknown', 'unusable', 'mismatch'):
            with self.subTest(status=status):
                self.ltree.return_value = LtreeEvidence(status)
                plan = self.review(self.build())
                self.assertFalse(plan.can_execute)
                self.assertEqual(plan.dependency_reviews[0].ltree, status)

    def opt_in_review(self, plan, snapshot, *, identity='a' * 64, error=None):
        policy = MigrationEnvironmentPolicy(Path('/etc/netbox/credentials.env'),
                                            ('NETBOX_DB_PASSWORD',), Path('/etc/custom.json'))
        cfg = replace(self.cfg, migration_environment=policy)
        resolve = Mock(return_value=snapshot, side_effect=error)
        runtime = Mock(return_value=identity)
        base = Mock(return_value=Path('/usr/bin/python3'))
        with patch('netbox_ops.upgrade_preflight.reload_migration_configuration', return_value=cfg):
            result = review_plan_dependencies(
                plan, cfg, pin=self.pin, core_reader=self.read, resolver=self.resolver,
                download=self.download, ltree_probe=self.ltree, resolve_environment=resolve,
                runtime_check=runtime, base_resolver=base,
            )
        return result, resolve, runtime

    def plugin_only(self):
        local = self.root / 'local_requirements.txt'
        local.write_bytes(b'example-plugin==1.0\n')
        self.resolver.return_value = DependencyPreflight(
            'passed', 'resolved', True, (('django', '5.2.1'), ('example-plugin', '2.0')))
        return self.build(target=None, selected={'example-plugin': '2.0'},
                          inventory_packages=(*self.installed, InstalledPackage(
                              'example-plugin', '1.0', ('example_plugin',))),
                          enabled=('example_plugin',))

    def test_opt_in_core_blocked_before_resolution(self):
        result, resolve, runtime = self.opt_in_review(self.build(), None)
        self.assertFalse(result.can_execute)
        self.assertIn('Core and combined upgrades with external credentials', ' '.join(result.blockers))
        resolve.assert_not_called()
        runtime.assert_not_called()
        self.pin.assert_not_called()
        self.resolver.assert_not_called()

    def test_opt_in_plugin_review_binds_environment_by_default(self):
        plan = self.plugin_only()
        snapshot = MigrationEnvironmentSnapshot({'NETBOX_DB_PASSWORD': 'synthetic-secret'}, b'a' * 32)
        result, resolve, runtime = self.opt_in_review(plan, snapshot)
        self.assertTrue(result.can_execute)
        self.assertIsNotNone(result.migration_environment_binding)
        self.assertIn('Migration environment verified', result.migration_environment_details)
        self.assertNotIn('Migration environment execution is not yet enabled', result.blockers)
        self.assertEqual(resolve.call_count, 2)
        self.assertIs(runtime.call_args.kwargs['snapshot'], snapshot)
        self.ltree.assert_not_called()  # runtime validation is required even below 4.7.
        self.resolver.assert_called_once()
        self.assertTrue(self.resolver.call_args.kwargs['isolated'])
        self.assertEqual(result.dependency_reviews[0].resolution.status, 'passed')
        self.assertIn(('example-plugin', '2.0'), result.dependency_reviews[0].exact_pins)
        repeated, _, _ = self.opt_in_review(plan, snapshot)
        self.assertEqual(result.fingerprint, repeated.fingerprint)
        rotated = MigrationEnvironmentSnapshot({'NETBOX_DB_PASSWORD': 'synthetic-changed'}, b'b' * 32)
        changed, _, _ = self.opt_in_review(plan, rotated)
        different_db, _, _ = self.opt_in_review(plan, snapshot, identity='b' * 64)
        self.assertNotEqual(result.fingerprint, changed.fingerprint)
        self.assertNotEqual(result.fingerprint, different_db.fingerprint)
        self.resolver.return_value = replace(self.resolver.return_value,
            packages=(('django', '5.2.1'), ('example-plugin', '2.0'), ('transitive', '1.0')))
        changed_dependencies, _, _ = self.opt_in_review(plan, snapshot)
        self.assertNotEqual(result.fingerprint, changed_dependencies.fingerprint)
        rendered = '\n'.join(summary_lines(result, Translator('en'), details=True)) + repr(result)
        self.assertNotIn('synthetic-secret', rendered)
        self.assertNotIn(snapshot.revision.hex(), rendered)
        self.assertNotIn(result.migration_environment_binding.fingerprint_input(), rendered)
        with self.assertRaises(TypeError):
            pickle.dumps(result)

    def test_opt_in_wheel_fallback_and_retry_are_isolated(self):
        plan = self.plugin_only()
        passed = self.resolver.return_value
        self.resolver.side_effect = [DependencyPreflight('unknown', 'network'), passed]
        snapshot = MigrationEnvironmentSnapshot({'NETBOX_DB_PASSWORD': 'synthetic-secret'}, b'a' * 32)
        result, _, _ = self.opt_in_review(plan, snapshot)
        self.assertTrue(result.can_execute)
        self.assertEqual(result.dependency_reviews[0].resolution.status, 'passed')
        self.assertEqual(self.resolver.call_count, 2)
        self.assertTrue(all(call.kwargs['isolated'] for call in self.resolver.call_args_list))
        self.download.assert_called_once()
        self.assertTrue(self.download.call_args.kwargs['isolated'])
        self.assertEqual(self.download.call_args.args[2], self.resolver.call_args.kwargs['wheelhouse'])

    def test_private_plan_gate_allows_only_verified_plugin_plan(self):
        plan = self.plugin_only()
        snapshot = MigrationEnvironmentSnapshot({'NETBOX_DB_PASSWORD': 'synthetic-secret'}, b'a' * 32)
        verified, _, _ = self.opt_in_review(plan, snapshot)
        self.assertTrue(verified.can_execute)
        self.assertIsNotNone(verified.migration_environment_binding)
        combined = self.build(selected={'example-plugin': '2.0'}, inventory_packages=plan.source.inventory.packages,
                              enabled=('example_plugin',))
        for candidate in (self.build(), combined):
            refused, resolve, runtime = self.opt_in_review(candidate, snapshot)
            self.assertFalse(refused.can_execute)
            self.assertIn('Core and combined upgrades with external credentials are not supported', refused.blockers)
            resolve.assert_not_called()
            runtime.assert_not_called()
        with patch('netbox_ops.upgrade_preflight._MIGRATION_PLAN_EXECUTION_ENABLED', False):
            blocked, _, _ = self.opt_in_review(plan, snapshot)
        self.assertFalse(blocked.can_execute)
        self.assertIn('Migration environment execution is not yet enabled', blocked.blockers)

    def test_opt_in_ltree_requires_matching_database_identity(self):
        self.live = replace(self.live, version='4.7.3', tag='v4.7.3')
        plan = self.plugin_only()
        snapshot = MigrationEnvironmentSnapshot({'NETBOX_DB_PASSWORD': 'synthetic-secret'}, b'a' * 32)
        self.ltree.return_value = LtreeEvidence('installed', identity='b' * 64)
        result, _, _ = self.opt_in_review(plan, snapshot)
        self.assertIn('PostgreSQL ltree prerequisites or database identity unverified', result.blockers)
        self.assertIs(self.ltree.call_args.kwargs['snapshot'], snapshot)
        self.assertEqual(self.ltree.call_args.kwargs['base_python'], Path('/usr/bin/python3'))
        self.assertFalse(result.can_execute)
        self.ltree.return_value = LtreeEvidence('installed', identity='a' * 64)
        verified, _, _ = self.opt_in_review(plan, snapshot)
        self.assertNotIn('PostgreSQL ltree prerequisites or database identity unverified', verified.blockers)
        self.assertTrue(verified.can_execute)
        self.assertEqual(verified.dependency_reviews[0].ltree_identity, 'a' * 64)
        self.assertEqual(verified.dependency_reviews[0].resolution.status, 'passed')

    def test_opt_in_rotation_during_dependency_review_discards_binding(self):
        plan = self.plugin_only()
        policy = MigrationEnvironmentPolicy(Path('/etc/netbox/credentials.env'),
                                            ('NETBOX_DB_PASSWORD',), Path('/etc/custom.json'))
        cfg = replace(self.cfg, migration_environment=policy)
        snapshots = [MigrationEnvironmentSnapshot({'NETBOX_DB_PASSWORD': 'synthetic-old'}, b'a' * 32),
                     MigrationEnvironmentSnapshot({'NETBOX_DB_PASSWORD': 'synthetic-new'}, b'b' * 32)]
        with patch('netbox_ops.upgrade_preflight.reload_migration_configuration', return_value=cfg):
            result = review_plan_dependencies(
                plan, cfg, resolver=self.resolver, download=self.download,
                resolve_environment=Mock(side_effect=snapshots), runtime_check=Mock(return_value='a' * 64),
                base_resolver=Mock(return_value=Path('/usr/bin/python3')),
            )
        self.assertFalse(result.can_execute)
        self.assertIsNone(result.migration_environment_binding)
        self.assertEqual(result.migration_environment_details, ())
        self.assertIn('migration environment configuration changed or unavailable', result.blockers)

    def test_opt_in_missing_key_is_specific_blocker(self):
        result, _, runtime = self.opt_in_review(
            self.plugin_only(), None,
            error=MigrationEnvironmentError(MigrationEnvironmentReason.KEY_MISSING))
        self.assertFalse(result.can_execute)
        self.assertIsNone(result.migration_environment_binding)
        self.assertIn('migration environment binding key missing', result.blockers)
        runtime.assert_not_called()
        self.resolver.assert_not_called()

    def test_opt_in_unresolved_snapshot_and_resolver_failures_block_without_disclosure(self):
        plan = self.plugin_only()
        typed = UpgradeMessage('Migration environment must be explicitly resolved', 'migration_unresolved')
        for error, expected in (
                (None, 'Migration environment must be explicitly resolved'),
                (UpgradeExecutionError(typed), str(typed)),
                (UpgradeExecutionError('synthetic-secret'), 'Cannot verify migration environment'),
                (OSError('synthetic-secret'), 'Cannot verify migration environment'),
                (ValueError('synthetic-secret'), 'Cannot verify migration environment'),
                (TypeError('synthetic-secret'), 'Cannot verify migration environment')):
            with self.subTest(error=type(error).__name__):
                result, resolve, runtime = self.opt_in_review(plan, None, error=error)
                self.assertFalse(result.can_execute)
                self.assertIsNone(result.migration_environment_binding)
                self.assertIn(expected, result.blockers)
                self.assertNotIn('synthetic-secret', repr(result))
                resolve.assert_called_once()
                runtime.assert_not_called()
        self.resolver.assert_not_called()
        self.download.assert_not_called()

    def test_opt_in_missing_variable_reports_only_approved_name(self):
        result, _, runtime = self.opt_in_review(
            self.plugin_only(), None,
            error=MigrationEnvironmentError(MigrationEnvironmentReason.REQUIRED_VARIABLE,
                                            'NETBOX_DB_PASSWORD'))
        self.assertFalse(result.can_execute)
        self.assertIsNone(result.migration_environment_binding)
        self.assertIn('required environment variable missing: NETBOX_DB_PASSWORD', result.blockers)
        runtime.assert_not_called()
        self.resolver.assert_not_called()

    def test_ltree_migration_configuration_failure_is_specific_blocker(self):
        diagnostic = UpgradeMessage('required environment variable missing: {variable}',
                                    'probe_missing_variable', variable='NETBOX_DB_PASSWORD')
        self.ltree.return_value = LtreeEvidence(
            'unknown', (diagnostic,), migration_configuration_failed=True)
        result = self.review(self.build())
        self.assertFalse(result.can_execute)
        self.assertEqual(result.dependency_reviews[0].ltree, 'unknown')
        self.assertIn('required environment variable missing: NETBOX_DB_PASSWORD', ' '.join(result.blockers))
        self.assertNotIn('extension prerequisites unverified', ' '.join(result.blockers))

    def test_target_requirements_use_private_git_scratch(self):
        git = Mock(side_effect=['', '', 'b' * 40, 'Django==6.1.0'])
        scratch = self.root / 'scratch'
        data = target_requirements(self.pin.return_value[0], scratch, git=git)
        self.assertEqual(data, b'Django==6.1.0')
        self.assertTrue(all(call.args[0] == scratch for call in git.call_args_list))
        self.assertIn('--depth=1', git.call_args_list[1].args[1])
        self.assertEqual((self.root / 'requirements.txt').read_bytes(), self.core)


class LtreeProbeTests(unittest.TestCase):
    def test_catalog_probe_distinguishes_extension_and_privileges(self):
        root = Path('/opt/netbox')
        live = SimpleNamespace(root=root, python=root / 'venv/bin/python')
        runtime = NetBoxRuntime(python=live.python, working_directory=root / 'netbox',
                                uid=1001, gid=1001,
                                  username='nobody', environment={})
        discover = Mock(return_value=runtime)
        runner = Mock()
        for values, status in (
            ([True, True, True, False], 'installed'),
            ([True, False, True, True], 'unusable'),
            ([False, False, True, True], 'available'),
            ([False, False, True, False], 'permission'),
            ([False, False, False, True], 'missing'),
            ([False, False, 'invalid', True], 'unknown'),
        ):
            with self.subTest(status=status):
                identity = 'netbox|5432|1234'
                row = [identity, '160015', 'netbox', 'netbox', 'public',
                       'public', 'public' if values[0] else '', *values, True, '127.0.0.1']
                runner.return_value = SimpleNamespace(returncode=0, stdout=json.dumps(row))
                self.assertEqual(probe_ltree(Configuration(DEFAULT_UNITS), live, runner=runner,
                                             discover=discover, sql=Mock(return_value=identity),
                                             admin_probe=Mock(return_value=False)).status, status)
                self.assertNotEqual(runner.call_args.kwargs['user'], 0)
                self.assertEqual(runner.call_args.kwargs['cwd'], root / 'netbox')
                self.assertNotIn('CREATE EXTENSION', runner.call_args.args[0][-1])
                self.assertIn('SET TRANSACTION READ ONLY', runner.call_args.args[0][-1])
        runner.return_value = SimpleNamespace(returncode=0, stdout=json.dumps(
            ['other|5432|1234', '160015', 'netbox', 'netbox', 'public', 'public', '',
             False, False, True, True, True, '127.0.0.1']))
        self.assertEqual(probe_ltree(Configuration(DEFAULT_UNITS), live, runner=runner,
                                     discover=discover, sql=Mock(return_value=identity)).status, 'mismatch')

    def test_admin_offer_requires_local_matching_public_schema_and_verified_admin(self):
        root = Path('/opt/netbox')
        live = SimpleNamespace(root=root, python=root / 'venv/bin/python')
        runtime = NetBoxRuntime(python=live.python, working_directory=root / 'netbox',
                                uid=1001, gid=1001,
                                  username='nobody', environment={})
        identity = 'netbox|5432|1234'
        local = [identity, '160015', 'netbox', 'netbox', 'public', 'public', '',
                 False, False, True, False, True, '127.0.0.1']
        for address, schema, approved, expected in (
            ('127.0.0.1', 'public', True, 5432),
            ('10.0.0.8', 'public', True, None),
            ('127.0.0.1', 'custom', True, None),
            ('127.0.0.1', 'public', False, None),
        ):
            with self.subTest(address=address, schema=schema, approved=approved):
                row = list(local)
                row[4], row[12] = schema, address
                admin = Mock(return_value=approved)
                result = probe_ltree(
                    Configuration(DEFAULT_UNITS), live,
                    runner=Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps(row))),
                    discover=Mock(return_value=runtime), sql=Mock(return_value=identity),
                    admin_probe=admin,
                )
                self.assertEqual(result.status, 'permission')
                self.assertEqual(result.admin_port, expected)
                if address != '127.0.0.1' or schema != 'public':
                    admin.assert_not_called()

    def test_native_installability_uses_migration_not_service_create_privilege(self):
        root = Path('/opt/netbox')
        live = SimpleNamespace(root=root, python=root / 'venv/bin/python')
        runtime = NetBoxRuntime(python=live.python, working_directory=root / 'netbox',
                                uid=1001, gid=1001,
                                  username='nobody', environment={})
        identity = 'netbox|5432|1234'
        service = [identity, '160015', 'netbox', 'netbox', 'public', 'public', '',
                   False, False, True, False, True, '127.0.0.1']
        migration = list(service)
        migration[10] = True
        runner = Mock(side_effect=[SimpleNamespace(returncode=0, stdout=json.dumps(row))
                                   for row in (service, migration, service, migration)])
        admin = Mock()
        result = probe_ltree(Configuration(DEFAULT_UNITS), live, runner=runner,
                             discover=Mock(return_value=runtime), sql=Mock(return_value=identity),
                             admin_probe=admin)
        self.assertEqual(result.status, 'available')
        self.assertIsNone(result.admin_port)
        admin.assert_not_called()
