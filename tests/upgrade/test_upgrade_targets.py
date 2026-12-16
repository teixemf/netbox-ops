"""Offline preliminary target selection; never invoke the dependency resolver."""
from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from netbox_ops.config import Configuration, DEFAULT_UNITS
from netbox_ops.migration_environment import MigrationEnvironmentPolicy
from netbox_ops.plugin_compatibility import (
    DependencyPreflight, assess_compatibility, fetch_pypi_json, isolated_metadata_open,
)
from netbox_ops.plugin_inventory import InstalledPackage, PluginInventory
from netbox_ops.upgrade_diagnostics import ReleaseCatalogueError, ReleaseCatalogueReason
from netbox_ops.upgrade_discovery import POSTGRES_PREREQUISITE, GitNetBoxInstallation, GitWorktreeBlocker
from netbox_ops.upgrade_execution import UpgradeExecutionError
from netbox_ops.upgrade_plan import NetBoxPathReason, UpgradePlanError
from netbox_ops.upgrade_targets import (
    MAX_PICKER_ASSESSMENTS, MAX_PICKER_ROWS, ReleaseAvailability, TargetAssessment, TargetModel, TargetSelection,
    discover_target_context,
)
from netbox_ops.upgrade_ui import UpgradeContext


def published(**kwargs):
    return {'packagetype': 'bdist_wheel', 'requires_python': '>=3.12',
            'yanked': False, **kwargs}


class TargetModelTests(unittest.TestCase):
    def setUp(self):
        root = Path('/opt/netbox')
        installation = GitNetBoxInstallation(
            root, '4.4.0', 'a' * 40, 'v4.4.0', 'HEAD',
            'https://github.com/netbox-community/netbox.git',
            root / 'venv/bin/python', '3.12.3', (), (),
        )
        inventory = PluginInventory(root, 'hash', (), (
            InstalledPackage('demo-plugin', '1.0.0', ('demo_plugin',)),
            InstalledPackage('django', '5.2.6', ('django',)),
        ), ('demo_plugin',), (), ())
        self.context = UpgradeContext(installation, inventory,
                                      ('v4.6.2', 'v4.5.0', 'v4.4.0'), '15.2', '7.2')
        self.versions = {
            'demo-plugin': {
                '3.0.0': ('netbox>=4.4,<4.6', published()),
                '2.0.0': ('netbox>=4.6,<4.7', published()),
                '1.0.0': ('netbox>=4.4,<4.6', published()),
                '0.9.0': ('netbox>=4.4', published()),
                '4.0.0rc1': ('netbox>=4.4', published()),
                '5.0.0': ('netbox>=4.4', published(yanked=True)),
            },
        }
        self.exact = {}
        self.fetcher = Mock(side_effect=self.fetch)
        self.docs = Mock(return_value=None)
        self.enterContext(patch('netbox_ops.plugin_compatibility.isolated_dependency_preflight',
                                side_effect=AssertionError('Navigation must not resolve dependencies')))

    def fetch(self, name, version=None):
        releases = self.versions[name]
        if version is None:
            return {'releases': {number: [file] for number, (_, file) in releases.items()}}
        if (name, version) in self.exact:
            result = self.exact[name, version]
            if isinstance(result, Exception):
                raise result
            return result
        requirement, file = releases[version]
        return {'info': {'name': name, 'version': version, 'requires_python': '>=3.12',
                         'requires_dist': [requirement] if requirement else []},
                'urls': [file]}

    def model(self, **kwargs):
        return TargetModel(self.context, fetcher=self.fetcher, docs_fetcher=self.docs, **kwargs)

    def run_request(self, model, action='assess', component=None, **kwargs):
        result = model.evaluate(model.request(action, component, **kwargs))
        self.assertTrue(model.accept(result))
        return result

    def issue_282_fixture(self):
        from netbox_ops.upgrade_discovery import Prerequisite

        name = 'netbox-reorder-rack'
        self.context = replace(
            self.context, installation=replace(self.context.installation, version='4.4.9'),
            tags=('v4.7.7', 'v4.4.10', 'v4.4.9'),
            inventory=replace(self.context.inventory, enabled=('netbox_reorder_rack',), packages=(
                InstalledPackage(name, '1.1.4', ('netbox_reorder_rack',)),)))
        self.versions = {name: {
            '1.1.4': ('netbox>=4.4,<4.5', published()),
            '1.1.5': ('netbox>=4.7,<4.8', published()),
        }}
        model = self.model()

        def prerequisites(stage, *_args, **_kwargs):
            blocked = stage == '4.7.7'
            return (Prerequisite('PostgreSQL', '>=16' if blocked else '>=15', '15.2',
                                 'blocked' if blocked else 'ok', 'controlled runtime finding'),)

        return model, name, prerequisites

    def test_issue_282_core_first_three_transitions(self):
        model, name, prerequisites = self.issue_282_fixture()
        with patch('netbox_ops.upgrade_targets.check_prerequisites', side_effect=prerequisites):
            self.run_request(model, 'listing', name)
            model.select(name, '1.1.5')
            self.fetcher.reset_mock()
            with patch.object(model, 'review_paths', return_value=()) as paths:
                blocked = self.run_request(model)
                self.assertEqual([row.assessment.status for row in blocked.rows], ['conflict', 'unchecked'])
                self.assertTrue(blocked.rows[1].assessment.deferred)
                self.assertEqual(blocked.status, 'conflict')
                self.fetcher.assert_not_called()
                paths.assert_not_called()
                model.select(None, '4.4.10')
                self.assertIsNone(model.accepted_core)
                incompatible = self.run_request(model)
                self.assertEqual([row.assessment.status for row in incompatible.rows], ['supported', 'conflict'])
                self.assertEqual(incompatible.status, 'conflict')
                core = model.accepted_core
                model.select(name, '1.1.4')
                self.assertIs(model.accepted_core, core)
                compatible = self.run_request(model)
                self.assertEqual([row.assessment.status for row in compatible.rows], ['supported', 'supported'])
                self.assertEqual(compatible.status, 'supported')
                self.assertEqual(compatible.rows[0], incompatible.rows[0])
                self.assertFalse(compatible.rows[1].assessment.deferred)

    def test_unready_core_defers_all_plugins_in_assessment_suggestion_and_picker(self):
        for status, pending in (('warning', False), ('conflict', False), ('unchecked', True), ('supported', True)):
            with self.subTest(status=status, pending=pending):
                model = self.model()
                core = TargetAssessment(status, 'verified', pending=pending)
                self.fetcher.reset_mock()
                with patch.object(model, '_core', return_value=core), patch.object(
                        model, '_plugin', side_effect=AssertionError('dependent compatibility before core OK')), patch.object(
                        model, 'review_paths', side_effect=AssertionError('dependent paths before core OK')):
                    assessed = self.run_request(model)
                    self.assertTrue(all(row.assessment.deferred for row in assessed.rows[1:]))
                    self.assertEqual(assessed.partial, pending)
                    self.assertNotEqual(assessed.status, 'supported')
                    suggested = self.run_request(model, 'suggest')
                    self.assertEqual(suggested.selection, assessed.selection)
                    self.assertEqual(suggested.releases[1].coverage, 'checked')
                    picker = self.run_request(model, 'catalogue', 'demo-plugin')
                    self.assertTrue(all(row.assessment.deferred for row in picker.rows))
                    self.fetcher.assert_called_once_with('demo-plugin')
                    self.docs.assert_not_called()

    def test_accepted_core_survives_plugin_edit_but_not_core_edit_or_refresh(self):
        model = self.model()
        accepted = self.run_request(model, 'suggest')
        core = model.accepted_core
        self.assertIs(core, accepted.rows[0])
        stale = model.evaluate(model.request())
        model.select('demo-plugin', '1.0.0')
        self.assertIs(model.accepted_core, core)
        self.assertFalse(model.accept(stale))
        model.select(None, '4.5.0')
        self.assertIsNone(model.accepted_core)
        self.run_request(model)
        self.assertIsNone(model.refreshed(self.context).accepted_core)
        self.run_request(model, 'relist', 'demo-plugin')
        self.assertIsNone(model.accepted_core)

    def test_cancelled_evaluation_does_not_fetch_remote_metadata(self):
        from concurrent.futures import CancelledError

        model = self.model()
        with self.assertRaises(CancelledError):
            model.evaluate(model.request('suggest'), cancelled=lambda: True)
        self.fetcher.assert_not_called()
        self.docs.assert_not_called()

    def test_initial_latest_netbox_and_highest_supported_plugin_not_downgrades(self):
        model = self.model()
        result = self.run_request(model, 'suggest')
        self.assertEqual(model.selection.netbox, '4.6.2')
        self.assertEqual(dict(model.selection.plugins), {'demo-plugin': '2.0.0'})
        self.assertEqual([r.component for r in result.rows], [None, 'demo-plugin'])
        self.assertEqual([r.assessment.status for r in result.rows], ['supported', 'supported'])
        self.assertFalse(result.partial)
        self.assertEqual(model.selection.plan_arguments(model.installed),
                         ('stack', '4.6.2', {'demo-plugin': '2.0.0'}))
        self.assertEqual([call.args for call in self.fetcher.call_args_list],
                         [('demo-plugin',), ('demo-plugin', '3.0.0'), ('demo-plugin', '2.0.0')])

    def test_release_availability_uses_publication_independent_of_suggestion(self):
        for tags, change_plugin in ((('v4.6.2',), True), (('v4.4.0',), True),
                                    (('v4.6.2',), False), (('v4.4.0',), False)):
            with self.subTest(tags=tags, change_plugin=change_plugin):
                self.context = replace(self.context, tags=tags)
                original = self.versions['demo-plugin']
                if not change_plugin:
                    self.versions['demo-plugin'] = {'1.0.0': original['1.0.0']}
                self.fetcher.reset_mock()
                result = self.run_request(self.model(), 'suggest')
                self.assertEqual(result.releases, (
                    ReleaseAvailability(None, '4.4.0', '4.6.2' if tags[0] == 'v4.6.2' else None, 'checked'),
                    ReleaseAvailability('demo-plugin', '1.0.0', '3.0.0' if change_plugin else None, 'checked'),
                ))
                self.assertEqual(sum(call.args == ('demo-plugin',) for call in self.fetcher.call_args_list), 1)
                self.versions['demo-plugin'] = original

    def test_release_availability_keeps_incomplete_sources_and_confirmed_newer(self):
        self.versions['demo-plugin']['custom-beta'] = ('', published())
        result = self.run_request(self.model(), 'suggest')
        self.assertEqual((result.releases[1].coverage, result.releases[1].newer), ('partial', '3.0.0'))
        self.context = replace(self.context, tags=(), release_failure=ReleaseCatalogueReason.EMPTY)
        self.fetcher.side_effect = TimeoutError('secret not for display')
        result = self.run_request(self.model(), 'suggest')
        self.assertEqual([item.coverage for item in result.releases], ['unavailable', 'unavailable'])
        self.assertIn('PyPI release listing: request timed out', ' '.join(result.releases[1].diagnostics))
        self.assertNotIn('secret', str(result))

    def test_release_availability_for_uncomparable_unmapped_and_no_plugins(self):
        inventory = self.context.inventory
        packages = (replace(inventory.packages[0], version='custom'), inventory.packages[1])
        self.context = replace(self.context, inventory=replace(inventory, packages=packages,
                                                                enabled=('demo_plugin', 'unknown_plugin')))
        result = self.run_request(self.model(), 'suggest')
        self.assertEqual(result.releases[1], ReleaseAvailability('demo-plugin', 'custom', None, 'uncomparable'))
        self.assertTrue(result.unmapped_releases)
        self.context = replace(self.context, tags=('v4.4.0',), inventory=replace(inventory, enabled=()))
        self.fetcher.reset_mock()
        result = self.run_request(self.model(), 'suggest')
        self.assertEqual(result.releases, (ReleaseAvailability(None, '4.4.0', None, 'checked'),))
        self.assertFalse(result.unmapped_releases)
        self.fetcher.assert_not_called()

    def test_completed_missing_evidence_is_review_not_partial(self):
        self.versions['demo-plugin']['3.0.0'] = ('', published())
        self.versions['demo-plugin']['2.0.0'] = ('netbox<4.6', published())
        model = self.model()
        progress = Mock()
        result = model.evaluate(model.request('suggest'), progress=progress)
        self.assertFalse(result.partial)
        self.assertEqual(result.rows[1].assessment.status, 'warning')
        progress.assert_any_call('suggestions', 'review', None)
        progress.assert_any_call('assessment', 'review', None)

    def test_failed_metadata_retrieval_is_partial_and_retryable(self):
        model = self.model()
        self.exact['demo-plugin', '1.0.0'] = TimeoutError('secret not for display')
        progress = Mock()
        result = model.evaluate(model.request('assess'), progress=progress)
        self.assertTrue(model.accept(result))
        progress.assert_any_call('assessment', 'partial', None)
        self.assertNotIn('secret not for display', str(result))
        self.assertIn('demo-plugin 1.0.0: PyPI release metadata: request timed out',
                      result.retrieval_diagnostics)
        self.exact.clear()
        progress.reset_mock()
        result = model.evaluate(model.request('assess'), progress=progress)
        self.assertTrue(model.accept(result))
        progress.assert_any_call('assessment', 'review', None)

    def test_definitively_absent_metadata_is_completed_finding(self):
        from urllib.error import HTTPError

        model = self.model()
        self.exact['demo-plugin', '1.0.0'] = HTTPError('https://example.invalid/secret', 404, 'missing', None, None)
        progress = Mock()
        result = model.evaluate(model.request('assess'), progress=progress)
        self.assertTrue(model.accept(result))
        progress.assert_any_call('assessment', 'review', None)
        self.assertFalse(result.partial)
        self.assertIn('demo-plugin 1.0.0: PyPI release metadata: HTTP 404', result.retrieval_diagnostics)
        self.assertNotIn('example.invalid', str(result))

    def test_suggestion_considers_upward_and_downward_supported_python(self):
        for installed, required in (('3.12.3', '>=3.13'), ('3.14.1', '<3.14,>=3.12')):
            with self.subTest(installed=installed, required=required):
                self.context = replace(self.context, installation=replace(self.context.installation,
                                                                          python_version=installed))
                self.exact['demo-plugin', '2.0.0'] = {
                    'info': {'name': 'demo-plugin', 'version': '2.0.0',
                             'requires_python': required, 'requires_dist': ['netbox>=4.6,<4.7']},
                    'urls': [published(requires_python=required)],
                }
                model = self.model()
                result = self.run_request(model, 'suggest')
                self.assertEqual(dict(result.selection.plugins), {'demo-plugin': '2.0.0'})
                self.assertEqual(result.rows[1].assessment.status, 'supported')
        self.exact['demo-plugin', '2.0.0']['info']['requires_python'] = '>=3.15'
        self.exact['demo-plugin', '2.0.0']['urls'] = [published(requires_python='>=3.15')]
        model = self.model()
        result = self.run_request(model, 'suggest')
        self.assertNotEqual(dict(result.selection.plugins), {'demo-plugin': '2.0.0'})

    def test_uncertain_newer_candidate_does_not_claim_latest_compatible(self):
        self.versions['demo-plugin']['3.0.0'] = ('', published())
        model = self.model()
        result = self.run_request(model, 'suggest')
        self.assertEqual(dict(result.selection.plugins), {'demo-plugin': '2.0.0'})
        self.assertTrue(any('newer releases were not fully assessed' in note for note in result.warnings))

    def test_keep_supported_installed_version_when_newer_candidates_uncertain(self):
        self.versions['demo-plugin']['3.0.0'] = ('', published())
        self.versions['demo-plugin']['2.0.0'] = ('', published())
        self.versions['demo-plugin']['1.0.0'] = ('netbox>=4.4,<4.7', published())
        model = self.model()
        result = self.run_request(model, 'suggest')
        self.assertEqual(result.selection.plugins, model.installed.plugins)
        self.assertEqual(result.rows[1].assessment.status, 'supported')

    def test_verified_uncertain_release_may_be_suggested_but_never_green(self):
        self.versions['demo-plugin']['3.0.0'] = ('', published())
        self.versions['demo-plugin']['2.0.0'] = ('netbox<4.6', published())
        model = self.model()
        result = self.run_request(model, 'suggest')
        self.assertEqual(dict(result.selection.plugins), {'demo-plugin': '3.0.0'})
        self.assertEqual(result.rows[1].assessment.status, 'warning')
        self.assertEqual(result.rows[1].assessment.availability, 'verified')

    def test_no_updates_or_missing_release_still_shows_installed_version(self):
        self.context = replace(self.context, tags=('v4.4.0',))
        self.versions['demo-plugin'] = {'0.9.0': ('netbox>=4.4', published())}
        self.exact['demo-plugin', '1.0.0'] = OSError('network unavailable')
        model = self.model()
        result = self.run_request(model, 'suggest')
        self.assertEqual(model.selection, model.installed)
        self.assertEqual(model.selection.plan_arguments(model.installed), (None, None, {}))
        self.assertEqual(result.rows[1].assessment.status, 'supported')
        self.assertEqual(result.rows[1].assessment.availability, 'installed')
        self.assertNotIn(('demo-plugin', '1.0.0'), [call.args for call in self.fetcher.call_args_list])
        picker = self.run_request(model, 'catalogue', 'demo-plugin')
        self.assertEqual([row.target for row in picker.rows], ['1.0.0'])

    def configure_python_pair(self, first, second):
        self.context = replace(self.context, inventory=replace(
            self.context.inventory, enabled=('demo_plugin', 'other_plugin'),
            packages=self.context.inventory.packages + (InstalledPackage('other-plugin', '1.0.0', ('other_plugin',)),)))
        netbox = 'netbox>=4.4,<4.7'
        self.versions['demo-plugin'] = {'1.0.0': (netbox, published()),
                                        '2.0.0': (netbox, published(requires_python=first))}
        self.versions['other-plugin'] = {'1.0.0': (netbox, published(requires_python=second)),
                                         '2.0.0': (netbox, published(requires_python=second))}

    def test_disjoint_selected_plugins_keep_individual_support_and_invalidate_on_refresh(self):
        self.configure_python_pair('==3.12.*', '==3.13.*')
        model = self.model()
        disjoint = self.run_request(model, 'suggest')
        core, *plugins = disjoint.rows
        self.assertEqual(disjoint.status, 'conflict')
        self.assertEqual(core.assessment.status, 'supported')
        self.assertEqual(disjoint.overall.python_stages[0].feasibility.status, 'disjoint')
        self.assertTrue(all(row.assessment.status == 'supported' for row in plugins))
        calls = self.fetcher.call_args_list[:]
        self.assertEqual(self.run_request(model).rows, disjoint.rows)
        self.assertEqual(self.fetcher.call_args_list, calls)

        pending = model.evaluate(model.request())
        self.versions['other-plugin']['2.0.0'] = ('netbox>=4.6', published(requires_python='>=3.12.3'))
        refreshed = model.refreshed(self.context)
        self.assertFalse(refreshed.accept(pending))
        installed = self.run_request(refreshed)
        self.assertEqual(installed.selection, disjoint.selection)
        self.assertEqual(installed.status, 'supported')
        self.assertEqual(installed.overall.python_stages[0].feasibility.status, 'installed')

    def test_plugin_only_alternative_checks_other_configured_plugins_without_recertifying_baseline(self):
        self.configure_python_pair('>=3.12.4', '<3.12.4')
        model = self.model()
        model.reset()
        self.run_request(model, 'listing', 'demo-plugin')
        model.select('demo-plugin', '2.0.0')
        result = self.run_request(model)
        self.assertEqual(result.status, 'conflict')
        self.assertEqual(result.overall.python_stages[0].feasibility.status, 'disjoint')
        self.assertIn(('other-plugin', '1.0.0'), [call.args for call in self.fetcher.call_args_list])
        self.assertEqual(result.rows[2].assessment.status, 'supported')
        model.reset()
        self.fetcher.reset_mock()
        baseline = self.run_request(model)
        self.assertEqual(baseline.status, 'supported')
        self.assertEqual(baseline.overall.python_stages, ())
        self.fetcher.assert_not_called()

    def test_intermediate_stage_uses_installed_pins_for_joint_python(self):
        self.configure_python_pair('>=3.13', '>=3.13')
        self.versions['demo-plugin']['1.0.0'] = ('netbox>=4.4', published(requires_python='<3.13'))
        model = self.model()
        for package in ('demo-plugin', 'other-plugin'):
            self.run_request(model, 'listing', package)
            model.select(package, '2.0.0')
        with patch('netbox_ops.upgrade_targets.required_netbox_path', return_value=('4.5.0', '4.6.2')):
            result = self.run_request(model)
        stages = result.overall.python_stages
        self.assertEqual([(item.netbox, item.feasibility.status) for item in stages],
                         [('4.5.0', 'disjoint'), ('4.6.2', 'alternative')])
        self.assertEqual(stages[1].feasibility.witness, '3.13.0')
        self.assertEqual(result.status, 'conflict')

    def test_malformed_eligible_file_makes_joint_evidence_unknown(self):
        self.configure_python_pair('>=3.12', '>=3.12')
        self.exact['other-plugin', '2.0.0'] = {
            'info': {'name': 'other-plugin', 'version': '2.0.0', 'requires_python': '>=3.12',
                     'requires_dist': ['netbox>=4.4,<4.7']},
            'urls': [published(requires_python='<3.12'), None],
        }
        model = self.model()
        self.run_request(model, 'listing', 'other-plugin')
        model.select('other-plugin', '2.0.0')
        result = self.run_request(model)
        self.assertEqual(result.status, 'warning')
        self.assertEqual(result.overall.python_stages[0].feasibility.status, 'unknown')

    def test_unchanged_baseline_requires_no_remote_compatibility_lookup(self):
        model = self.model()
        model.reset()
        result = self.run_request(model)
        self.assertEqual(result.rows[1].assessment.status, 'supported')
        self.assertIn('not revalidated', result.rows[1].assessment.evidence[0].detail)
        self.fetcher.assert_not_called()
        self.docs.assert_not_called()
        self.fetcher.side_effect = OSError('private failure')
        progress = Mock()
        result = model.evaluate(model.request('suggest'), progress=progress)
        self.assertEqual(result.status, 'supported')
        self.assertTrue(result.retrieval_diagnostics)
        progress.assert_any_call('suggestions', 'partial', None)
        progress.assert_any_call('assessment', 'done', None)
        self.fetcher.assert_called_once_with('demo-plugin')
        self.docs.assert_not_called()

    def test_only_changed_plugin_is_checked_when_core_and_python_are_unchanged(self):
        self.context = replace(self.context, inventory=replace(
            self.context.inventory, enabled=('demo_plugin', 'other_plugin'),
            packages=self.context.inventory.packages + (InstalledPackage('other-plugin', '1.0.0', ('other_plugin',)),)))
        self.versions['other-plugin'] = {'1.0.0': ('netbox>=4.6', published())}
        model = self.model()
        model.reset()
        self.run_request(model, 'listing', 'demo-plugin')
        model.select('demo-plugin', '3.0.0')
        self.fetcher.reset_mock()
        result = self.run_request(model)
        self.assertEqual(result.rows[1].assessment.status, 'supported')
        self.assertEqual(result.rows[2].assessment.status, 'supported')
        self.assertEqual([call.args for call in self.fetcher.call_args_list], [('demo-plugin', '3.0.0')])
        model.select(None, '4.6.2')
        result = self.run_request(model)
        self.assertIn(('other-plugin', '1.0.0'), [call.args for call in self.fetcher.call_args_list])

    def test_refresh_runtime_change_reassesses_all_active_plugins(self):
        self.context = replace(self.context, installation=replace(self.context.installation, version='4.6.2'),
                               tags=('v4.6.2',))
        model = self.model()
        self.run_request(model)
        self.fetcher.assert_not_called()
        refreshed = model.refreshed(replace(self.context, installation=replace(self.context.installation,
                                                                               python_version='3.13.1')))
        result = self.run_request(refreshed)
        self.assertTrue(refreshed.runtime_changed)
        self.assertEqual(result.rows[1].assessment.status, 'conflict')
        self.assertIn(('demo-plugin', '1.0.0'), [call.args for call in self.fetcher.call_args_list])

    def test_observed_python_change_checks_actual_installed_combination(self):
        self.context = replace(self.context, installation=replace(self.context.installation, version='4.6.2'),
                               tags=('v4.6.2',))
        self.versions['demo-plugin']['1.0.0'] = ('netbox>=4.6', published(requires_python='<3.13'))
        model = self.model()
        self.run_request(model)
        self.fetcher.assert_not_called()
        refreshed = model.refreshed(replace(self.context, installation=replace(
            self.context.installation, python_version='3.13.1')))
        result = self.run_request(refreshed)
        self.assertEqual(result.rows[1].assessment.status, 'conflict')
        self.assertTrue(any(e.status == 'blocks' and e.source == 'PyPI Requires-Python'
                            for e in result.rows[1].assessment.evidence))
        again = refreshed.refreshed(refreshed.context)
        self.assertTrue(again.runtime_changed)
        self.assertEqual(self.run_request(again).rows[1].assessment.status, 'conflict')

    def test_intermediate_stages_assess_installed_plugin_even_when_final_target_changes(self):
        model = self.model()
        self.run_request(model, 'listing', 'demo-plugin')
        model.select('demo-plugin', '2.0.0')
        # Exercise the intermediate-stage contract without changing the
        # production policy that currently disallows major transitions.
        with patch('netbox_ops.upgrade_targets.required_netbox_path', return_value=('4.5.0', '4.6.2')):
            self.versions['demo-plugin']['1.0.0'] = ('netbox<4.5', published())
            result = self.run_request(model)
        self.assertEqual(result.rows[1].assessment.status, 'supported')
        self.assertEqual(result.rows[0].assessment.status, 'supported')
        self.assertEqual(result.status, 'conflict')
        self.assertIn(('demo-plugin', '1.0.0'), [call.args for call in self.fetcher.call_args_list])
        self.assertTrue(any(e.status == 'blocks' and '1.0.0' in e.detail
                            for e in result.overall.evidence))

    def test_baseline_keeps_local_inventory_and_runtime_findings(self):
        context = replace(self.context, tags=('v4.4.0',), postgres='12.0',
                          inventory=replace(self.context.inventory, warnings=('Installed pin differs',)))
        model = TargetModel(context, fetcher=self.fetcher, docs_fetcher=self.docs)
        result = self.run_request(model)
        self.assertEqual(result.rows[0].assessment.status, 'conflict')
        self.assertTrue(any('Installed pin differs' in e.detail for e in result.overall.evidence))
        self.assertEqual(result.rows[1].assessment.status, 'unchecked')
        self.assertTrue(result.rows[1].assessment.deferred)
        self.fetcher.assert_not_called()

    def test_exact_release_yanked_not_suggested_and_not_mislabeled_conflict(self):
        self.exact['demo-plugin', '2.0.0'] = {
            'info': {'name': 'demo-plugin', 'version': '2.0.0',
                     'requires_python': '>=3.12', 'requires_dist': ['netbox>=4.6']},
            'urls': [published(yanked=True)],
        }
        model = self.model()
        result = self.run_request(model, 'suggest')
        self.assertEqual(result.selection.plugins, model.installed.plugins)
        picker = self.run_request(model, 'catalogue', 'demo-plugin')
        row = next(row for row in picker.rows if row.target == '2.0.0')
        self.assertEqual(row.assessment.availability, 'unavailable')
        self.assertEqual(row.assessment.status, 'warning')
        with self.assertRaisesRegex(UpgradePlanError, 'no longer available'):
            model.select('demo-plugin', '2.0.0')

    def test_target_edits_reassess_unchanged_plugins_and_preserve_explicit_choices(self):
        inventory = replace(self.context.inventory, enabled=('demo_plugin', 'other_plugin'),
                            packages=self.context.inventory.packages + (
                                InstalledPackage('other-plugin', '1.0.0', ('other_plugin',)),))
        self.context = replace(self.context, inventory=inventory)
        self.versions['other-plugin'] = {'1.0.0': ('netbox>=4.6,<4.7', published())}
        model = self.model()
        picker = self.run_request(model, 'catalogue', 'demo-plugin')
        self.assertIn('2.0.0', [row.target for row in picker.rows])
        model.select('demo-plugin', '2.0.0')
        model.select(None, '4.5.0')
        result = self.run_request(model)
        self.assertEqual(dict(model.selection.plugins),
                         {'demo-plugin': '2.0.0', 'other-plugin': '1.0.0'})
        self.assertEqual([row.assessment.status for row in result.rows], ['supported', 'conflict', 'conflict'])
        self.assertEqual(result.status, 'conflict')
        self.assertEqual(model.selection.plan_arguments(model.installed),
                         ('stack', '4.5.0', {'demo-plugin': '2.0.0'}))
        model.select(None, model.installed.netbox)
        self.assertEqual(model.selection.plan_arguments(model.installed),
                         ('plugins', None, {'demo-plugin': '2.0.0'}))
        model.reset()
        model.select(None, '4.5.0')
        self.assertEqual(model.selection.plan_arguments(model.installed), ('netbox', '4.5.0', {}))

    def test_listing_is_complete_and_does_not_assess_versions(self):
        self.context = replace(self.context, tags=tuple(f'v4.4.{n}' for n in range(32)))
        model = self.model()
        listing = self.run_request(model, 'listing')
        self.assertEqual(listing.total, 32)
        self.assertEqual([r.target for r in listing.rows], ['4.4.0'] + [
            f'4.4.{n}' for n in range(31, 0, -1)])
        self.assertTrue(all(r.assessment.status == 'unchecked' for r in listing.rows))
        self.fetcher.assert_not_called()
        plugin = self.run_request(model, 'listing', 'demo-plugin')
        self.assertEqual([r.target for r in plugin.rows], ['1.0.0', '3.0.0', '2.0.0'])
        self.assertTrue(all(r.assessment.status == 'unchecked' for r in plugin.rows))
        self.fetcher.assert_called_once_with('demo-plugin')

    def test_failed_listing_keeps_installed_and_refresh_retries(self):
        model = self.model()
        self.fetcher.side_effect = OSError('offline')
        result = self.run_request(model, 'listing', 'demo-plugin')
        self.assertEqual([r.target for r in result.rows], ['1.0.0'])
        self.assertTrue(result.warnings)
        self.assertEqual(result.rows[0].assessment.status, 'unchecked')
        self.fetcher.side_effect = self.fetch
        result = self.run_request(model, 'relist', 'demo-plugin')
        self.assertEqual([r.target for r in result.rows], ['1.0.0', '3.0.0', '2.0.0'])

    def test_pickers_assess_target_context_and_installed_prerequisites(self):
        model = self.model()
        plugin = self.run_request(model, 'catalogue', 'demo-plugin')
        self.assertEqual([r.target for r in plugin.rows], ['1.0.0', '3.0.0', '2.0.0'])
        self.assertEqual([r.assessment.status for r in plugin.rows],
                         ['conflict', 'conflict', 'supported'])
        model.select('demo-plugin', '2.0.0')
        picker = self.run_request(model, 'catalogue', None, limit=2)
        self.assertEqual(picker.total, 3)
        self.assertEqual([r.target for r in picker.rows], ['4.4.0', '4.6.2'])
        self.assertEqual(picker.rows[1].assessment.status, 'supported')
        self.assertEqual(picker.rows[0].assessment.status, 'supported')
        page = self.run_request(model, 'catalogue', None, offset=2)
        self.assertEqual([r.target for r in page.rows], ['4.5.0'])
        self.assertEqual(page.rows[0].assessment.status, 'supported')
        model.select(None, '4.5.0')
        assessed = self.run_request(model)
        self.assertEqual(assessed.status, 'conflict')
        self.assertEqual(assessed.rows[0].assessment.status, 'supported')
        with self.assertRaises(ValueError):
            model.request('catalogue', limit=MAX_PICKER_ROWS + 1)
        model = TargetModel(replace(self.context, postgres='12.0'),
                            fetcher=self.fetcher, docs_fetcher=self.docs)
        result = self.run_request(model, 'suggest')
        self.assertEqual(result.rows[0].assessment.status, 'conflict')

    def test_core_picker_has_intrinsic_evidence_without_plugin_lookups(self):
        model = self.model(max_remote_lookups=2)
        first = self.run_request(model, 'catalogue', focus='4.4.0')
        self.assertEqual([row.assessment.pending for row in first.rows], [False, False, False])
        self.assertTrue(all(row.assessment.status == 'supported' for row in first.rows))
        self.fetcher.assert_not_called()
        self.docs.assert_not_called()
        resumed = self.run_request(model, 'catalogue', offset=2, limit=1, focus='4.5.0')
        row, = resumed.rows
        self.assertEqual(row.target, '4.5.0')
        self.assertEqual(row.assessment.python_stages[0].netbox, row.target)
        self.assertTrue(row.assessment.prerequisites)
        self.fetcher.assert_not_called()
        self.docs.assert_not_called()

    def test_plugin_picker_does_not_replay_completed_rows_after_metadata_eviction(self):
        model = self.model(max_remote_lookups=2)
        model.reset()
        package = 'demo-plugin'
        versions = [f'{major}.1.0' for major in range(MAX_PICKER_ASSESSMENTS + 5, 1, -1)]
        self.versions[package] = {'1.0.0': self.versions[package]['1.0.0'],
                                  **{version: ('', published()) for version in versions}}
        self.run_request(model, 'listing', package)

        def assess(index):
            before = self.fetcher.call_count + 2 * self.docs.call_count
            result = self.run_request(model, 'catalogue', package, offset=index + 1,
                                      limit=1, focus=versions[index])
            self.assertLessEqual(self.fetcher.call_count + 2 * self.docs.call_count - before, 2)
            return result.rows[0]

        for index in range(len(versions)):
            self.assertTrue(assess(index).assessment.pending)
            row = assess(index)
            self.assertFalse(row.assessment.pending)
            self.assertFalse(row.retryable)
            self.assertEqual(row.assessment.status, 'warning')  # completed unknown
        self.assertEqual(len(model._picker_assessments), MAX_PICKER_ASSESSMENTS)
        self.assertEqual(self.fetcher.call_count, len(versions) + 1)
        self.assertEqual(self.docs.call_count, len(versions))
        # This version has fallen out of the raw, docs and plugin assessment LRUs.
        model._assessments.clear()
        index = 5
        self.assertFalse(assess(index).assessment.pending)
        self.assertEqual(self.fetcher.call_count, len(versions) + 1)
        self.assertEqual(self.docs.call_count, len(versions))
        # The older completed row was evicted and is assessed lazily again.
        self.assertTrue(assess(0).assessment.pending)
        self.assertFalse(assess(0).assessment.pending)
        self.assertEqual(self.fetcher.call_count, len(versions) + 2)
        self.assertEqual(self.docs.call_count, len(versions) + 1)

    def test_plugin_picker_prioritizes_focus_and_relist_rejects_stale_findings(self):
        model = self.model(max_remote_lookups=2)
        model.reset()
        package = 'demo-plugin'
        self.run_request(model, 'listing', package)
        first = self.run_request(model, 'catalogue', package, focus='2.0.0')
        self.assertTrue(first.partial)
        self.assertEqual([r.target for r in first.rows], ['1.0.0', '3.0.0', '2.0.0'])
        self.assertEqual([call.args for call in self.fetcher.call_args_list],
                         [(package,), (package, '2.0.0'), (package, '3.0.0')])
        request = model.request('catalogue', package, offset=2, limit=1, focus='2.0.0')
        stale = model.evaluate(request)
        self.assertFalse(stale.rows[0].assessment.pending)
        self.exact[package, '2.0.0'] = TimeoutError('private upstream details')
        self.run_request(model, 'relist', package)
        self.assertFalse(model.accept(stale))
        failed, = self.run_request(model, 'catalogue', package, offset=2, limit=1).rows
        self.assertFalse(failed.assessment.pending)
        self.assertTrue(failed.retryable)
        self.assertNotIn('private upstream details', str(failed))
        self.exact[package, '2.0.0'] = {
            'info': {'name': package, 'version': '2.0.0'}, 'urls': [published(yanked=True)],
        }
        self.run_request(model, 'relist', package)
        absent, = self.run_request(model, 'catalogue', package, offset=2, limit=1).rows
        self.assertEqual(absent.assessment.availability, 'unavailable')
        self.assertFalse(absent.assessment.pending)
        self.assertFalse(absent.retryable)
        with self.assertRaises(UpgradePlanError):
            model.select(package, absent.target)

    def test_stale_results_rejected_after_edit_request_or_refresh(self):
        model = self.model()
        first = model.evaluate(model.request('suggest'))
        model.select(None, '4.5.0')
        self.assertFalse(model.accept(first))
        self.assertEqual(model.selection.netbox, '4.5.0')
        second = model.evaluate(model.request())
        third = model.request('suggest')
        self.assertFalse(model.accept(second))
        third_result = model.evaluate(third)
        refreshed = model.refreshed(replace(self.context, tags=('v4.4.0',)))
        self.assertFalse(refreshed.accept(third_result))
        self.assertEqual(refreshed.selection.netbox, '4.5.0')
        fresh = self.run_request(refreshed)
        self.assertEqual(fresh.rows[0].assessment.availability, 'unavailable')
        self.assertEqual(fresh.rows[0].assessment.status, 'conflict')
        self.assertIs(fresh.rows[0].assessment.path_finding.reason, NetBoxPathReason.TARGET_MISSING)

    def test_bounded_queries_cache_and_partial_continuation(self):
        model = self.model(max_remote_lookups=3)
        for _ in range(6):
            before = self.fetcher.call_count + 2 * self.docs.call_count
            result = self.run_request(model, 'suggest')
            after = self.fetcher.call_count + 2 * self.docs.call_count
            self.assertLessEqual(after - before, 3)
            if not result.partial:
                break
        self.assertFalse(result.partial)
        self.assertEqual(dict(result.selection.plugins), {'demo-plugin': '2.0.0'})
        calls = self.fetcher.call_count + self.docs.call_count
        self.run_request(model)
        self.assertEqual(self.fetcher.call_count + self.docs.call_count, calls)

    def test_long_completed_search_is_not_replayed_during_other_plugin_continuation(self):
        inventory = replace(self.context.inventory, enabled=('demo_plugin', 'other_plugin'),
                            packages=self.context.inventory.packages + (
                                InstalledPackage('other-plugin', '1.0.0', ('other_plugin',)),))
        self.context = replace(self.context, inventory=inventory)
        # More candidates than the exact assessment LRU can retain.
        for name, count in (('demo-plugin', 140), ('other-plugin', 16)):
            self.versions[name] = {
                f'{major}.0.0': ('netbox<4.6', published())
                for major in range(2, count + 2)
            }
            self.versions[name]['1.0.0'] = ('netbox>=4.6,<4.7', published())
        model = self.model()
        for _ in range(60):
            before = self.fetcher.call_count + 2 * self.docs.call_count
            result = self.run_request(model, 'suggest')
            self.assertLessEqual(self.fetcher.call_count + 2 * self.docs.call_count - before, 12)
            if not result.partial:
                break
        self.assertFalse(result.partial)
        self.assertEqual(result.selection.plugins, model.installed.plugins)
        first = [call.args for call in self.fetcher.call_args_list
                 if call.args == ('demo-plugin', '141.0.0')]
        self.assertEqual(len(first), 1)

    def test_failed_listing_retry_and_unknown_mapping(self):
        context = replace(self.context, inventory=replace(
            self.context.inventory, enabled=('demo_plugin', 'unmapped_plugin')))
        model = TargetModel(context, fetcher=self.fetcher, docs_fetcher=self.docs)
        self.fetcher.side_effect = OSError('private error')
        result = self.run_request(model, 'suggest')
        self.assertEqual(result.status, 'warning')
        self.assertTrue(any('not be reliably mapped' in note for note in result.warnings))
        self.assertNotIn('private error', repr(result))
        self.fetcher.side_effect = self.fetch
        retry = self.run_request(model, 'suggest')
        self.assertEqual(dict(retry.selection.plugins), {'demo-plugin': '2.0.0'})

    def test_reject_noneligible_downgrade_or_unpublished_selection(self):
        model = self.model()
        self.run_request(model, 'catalogue', 'demo-plugin')
        for component, version in ((None, '4.3.9'), ('django', '6.0'),
                                   ('demo-plugin', '0.9.0'), ('demo-plugin', '5.0.0'),
                                   ('demo-plugin', '4.0.0rc1')):
            with self.subTest(component=component, version=version), self.assertRaises(UpgradePlanError):
                model.select(component, version)
        with self.assertRaises(UpgradePlanError):
            TargetSelection('4.4.0', (('demo-plugin', '0.9.0'),)).plan_arguments(model.installed)

    def test_backup_postgres_compatibility_is_scoped_per_stage_and_refreshed(self):
        from netbox_ops.upgrade_runtime import LtreeEvidence

        stages = ('4.6.2', '4.7.3', '4.8.0')
        self.context = replace(
            self.context, tags=tuple(f'v{stage}' for stage in reversed(stages)),
            cfg=Configuration(DEFAULT_UNITS), postgres=None, redis=None,
            worktree_blockers=(GitWorktreeBlocker('untracked', 1, ('"configuration.py.bak"',)),),
            backup_postgres='14.20', redis_binary='7.2.1',
        )
        with (patch('netbox_ops.upgrade_targets.required_netbox_path', return_value=stages),
              patch('netbox_ops.upgrade_targets.observe_backup_ltree', return_value=LtreeEvidence('unknown'))):
            model = self.model()
            model.select(None, stages[-1])
            core = self.run_request(model).rows[0].assessment
            self.assertEqual(core.backup_postgres_checks, tuple(zip(stages, ('ok', 'blocked', 'unknown'))))
            self.assertEqual(core.status, 'warning')
            application_checks = [(stage, item.status, item.installed) for stage, item in core.prerequisites
                                  if item.name == POSTGRES_PREREQUISITE]
            self.assertEqual(application_checks, [(stage, 'unknown', None) for stage in stages[:2]])
            self.assertFalse(any(item.installed == '7.2.1' for _, item in core.prerequisites))
            self.assertEqual(self.run_request(model).rows[0].assessment.backup_postgres_checks,
                             core.backup_postgres_checks)

            refreshed = model.refreshed(replace(self.context, backup_postgres=None))
            self.assertEqual(refreshed.selection, model.selection)
            self.assertEqual(self.run_request(refreshed).rows[0].assessment.backup_postgres_checks,
                             tuple((stage, 'unknown') for stage in stages))

            clean = model.refreshed(replace(self.context, worktree_blockers=(), backup_postgres=None,
                                            postgres='16.4', redis='7.2.1'))
            self.assertEqual(self.run_request(clean).rows[0].assessment.backup_postgres_checks, ())

    def test_ltree_probe_is_lazy_reused_and_invalidated_on_refresh(self):
        from netbox_ops.upgrade_runtime import LtreeEvidence

        self.context = replace(self.context, tags=('v4.7.3', 'v4.6.2', 'v4.5.0', 'v4.4.0'),
                               cfg=Mock(), postgres='16.0')
        probe = Mock(return_value=LtreeEvidence('installed', ('service and migration usable',), 'private identity'))
        model = self.model(ltree_probe=probe)
        model.select(None, '4.6.2')
        self.run_request(model)
        probe.assert_not_called()
        model.select(None, '4.7.3')
        result = self.run_request(model)
        self.assertEqual(result.rows[0].assessment.ltree.status, 'installed')
        checks = [item for _, item in result.rows[0].assessment.prerequisites if 'ltree' in item.name]
        self.assertTrue(checks)
        self.assertTrue(all(item.status == 'ok' for item in checks))
        self.assertTrue(any('service and migration usable' in item.detail for item in result.rows[0].assessment.evidence))
        probe.assert_called_once_with(self.context.cfg, self.context.installation)
        self.run_request(model)
        probe.assert_called_once()
        refreshed = model.refreshed(self.context)
        self.run_request(refreshed)
        self.assertEqual(probe.call_count, 2)

    def test_ltree_discovery_distinguishes_actual_prerequisite_states(self):
        from netbox_ops.upgrade_runtime import LtreeEvidence

        self.context = replace(self.context, tags=('v4.7.3', 'v4.6.2', 'v4.5.0', 'v4.4.0'),
                               cfg=Mock(), postgres='16.0')
        for status, expected, reason in (
            ('installed', 'ok', 'installed and usable'),
            ('available', 'unknown', 'native NetBox migration'),
            ('missing', 'blocked', 'extension package'),
            ('permission', 'blocked', 'creation privileges'),
            ('unusable', 'blocked', 'schema/search path'),
            ('mismatch', 'blocked', 'backup target'),
            ('unknown', 'unknown', 'unverified'),
        ):
            with self.subTest(status=status):
                probe = Mock(return_value=LtreeEvidence(status, ('observed detail',)))
                result = self.run_request(self.model(ltree_probe=probe))
                assessment = result.rows[0].assessment
                self.assertEqual(assessment.ltree.status, status)
                checks = [item for _, item in assessment.prerequisites if 'ltree' in item.name]
                self.assertTrue(checks)
                self.assertTrue(all(item.status == expected and reason in item.detail for item in checks))
                probe.assert_called_once()
        probe = Mock(side_effect=UpgradeExecutionError('secret failure'))
        result = self.run_request(self.model(ltree_probe=probe))
        self.assertEqual(result.rows[0].assessment.ltree.status, 'unknown')
        self.assertNotIn('secret failure', str(result))
        self.assertIn('Read-only database/runtime probe failed', result.rows[0].assessment.ltree.details)

    def test_ltree_available_does_not_authorize_plugin_only_creation(self):
        from netbox_ops.upgrade_runtime import LtreeEvidence

        self.context = replace(self.context, installation=replace(self.context.installation, version='4.7.3'),
                               tags=('v4.7.3',), cfg=Mock(), postgres='16.0')
        result = self.run_request(self.model(ltree_probe=Mock(return_value=LtreeEvidence('available'))))
        checks = [item for _, item in result.rows[0].assessment.prerequisites if 'ltree' in item.name]
        self.assertTrue(checks)
        self.assertTrue(all(item.status == 'blocked' and 'plugin-only' in item.detail for item in checks))

    def test_worktree_blocker_only_reads_local_ltree_catalogue_when_applicable(self):
        from netbox_ops.upgrade_discovery import GitWorktreeBlocker
        from netbox_ops.upgrade_runtime import LtreeEvidence, LtreeObservation

        self.context = replace(self.context, tags=('v4.7.3', 'v4.6.2', 'v4.4.0'), cfg=Mock(),
                               worktree_blockers=(GitWorktreeBlocker('tracked', 1, ('"script.py"',)),))
        probe = Mock()
        observed = LtreeEvidence('unknown', (LtreeObservation('Local backup database: ltree installed.'),))
        with patch('netbox_ops.upgrade_targets.observe_backup_ltree', return_value=observed) as local:
            model = self.model(ltree_probe=probe)
            model.select(None, '4.6.2')
            self.run_request(model)
            local.assert_not_called()
            model.select(None, '4.7.3')
            result = self.run_request(model)
            self.assertEqual(result.rows[0].assessment.ltree, observed)
            checks = [item for _, item in result.rows[0].assessment.prerequisites if 'ltree' in item.name]
            self.assertTrue(checks)
            self.assertTrue(all(item.status == 'unknown' and item.installed is None for item in checks))
            self.assertIn('ltree installed', str(result.rows[0].assessment.evidence))
            self.run_request(model)
            local.assert_called_once_with(self.context.cfg)
            self.run_request(model.refreshed(self.context))
            self.assertEqual(local.call_count, 2)
            partial = replace(self.context, inventory=None)
            result = self.run_request(model.refreshed(partial))
            self.assertEqual(result.rows[0].assessment.ltree.details, ())
            self.assertEqual(local.call_count, 2)
        probe.assert_not_called()

    def test_discovery_failure_keeps_installed_inventory(self):
        with (patch('netbox_ops.upgrade_targets.discover_context', return_value=self.context),
              patch('netbox_ops.upgrade_targets.official_tags',
                    side_effect=ReleaseCatalogueError(ReleaseCatalogueReason.TIMEOUT))):
            context = discover_target_context(Mock())
        self.assertEqual(context.tags, ())
        self.assertEqual(context.plugins, self.context.plugins)
        model = TargetModel(context, fetcher=self.fetcher, docs_fetcher=self.docs)
        result = self.run_request(model)
        self.assertEqual(model.selection.netbox, model.installed.netbox)
        self.assertEqual(result.rows[0].assessment.availability, 'installed')
        self.assertIs(context.release_failure, ReleaseCatalogueReason.TIMEOUT)

    def test_discovery_events_publish_inventory_before_release_lookup(self):
        events = []
        def notify(task, state, context):
            events.append((task, state, context))
        def releases():
            self.assertEqual(events[-2][:2], ('inventory', 'done'))
            self.assertEqual(events[-2][2].plugins, self.context.plugins)
            self.assertEqual(events[-1][:2], ('releases', 'running'))
            raise ReleaseCatalogueError(ReleaseCatalogueReason.COMMAND_FAILED)
        with (patch('netbox_ops.upgrade_targets.discover_context', return_value=self.context),
              patch('netbox_ops.upgrade_targets.official_tags', side_effect=releases)):
            context = discover_target_context(Configuration(DEFAULT_UNITS), progress=notify)
        self.assertEqual(context.tags, ())
        self.assertEqual([event[:2] for event in events],
                         [('inventory', 'running'), ('inventory', 'done'),
                          ('releases', 'running'), ('releases', 'failed')])
        self.assertIs(events[-1][2].release_failure, ReleaseCatalogueReason.COMMAND_FAILED)

    def test_opt_in_target_discovery_uses_isolated_remote_lookup(self):
        cfg = replace(Configuration(DEFAULT_UNITS), migration_environment=MigrationEnvironmentPolicy(
            Path('/etc/netbox/credentials.env'), ('NETBOX_DB_PASSWORD',), Path('/etc/custom.json')))
        with patch('netbox_ops.upgrade_targets.discover_context', return_value=self.context), patch(
                'netbox_ops.upgrade_targets.official_tags', return_value=('v4.4.2',)) as releases:
            context = discover_target_context(cfg)
        releases.assert_called_once_with(isolated=True)
        self.assertEqual(context.tags, ('v4.4.2',))

    def test_target_refresh_reselects_metadata_transport_on_policy_change(self):
        legacy = replace(self.context, cfg=Configuration(DEFAULT_UNITS))
        configured = replace(legacy, cfg=replace(
            legacy.cfg, migration_environment=MigrationEnvironmentPolicy(
                Path('/etc/netbox/credentials.env'), ('NETBOX_DB_PASSWORD',), Path('/etc/custom.json'))))
        original = TargetModel(legacy)
        self.assertIs(original._fetcher, fetch_pypi_json)
        self.assertNotIn('opener', original._docs_fetcher.keywords)
        isolated = original.refreshed(configured)
        self.assertIs(isolated._fetcher.keywords['opener'], isolated_metadata_open)
        self.assertIs(isolated._docs_fetcher.keywords['opener'], isolated_metadata_open)
        self.assertTrue(isolated._docs_fetcher.keywords['preliminary'])
        self.assertIs(isolated._path_review._open, isolated_metadata_open)
        restored = isolated.refreshed(legacy)
        self.assertIs(restored._fetcher, fetch_pypi_json)
        self.assertNotIn('opener', restored._docs_fetcher.keywords)
        self.assertIsNot(restored._path_review._open, isolated_metadata_open)

    def test_target_refresh_preserves_explicit_test_transport_injection(self):
        opener = Mock()
        model = self.model(path_opener=opener)
        cfg = replace(Configuration(DEFAULT_UNITS), migration_environment=MigrationEnvironmentPolicy(
            Path('/etc/netbox/credentials.env'), ('NETBOX_DB_PASSWORD',), Path('/etc/custom.json')))
        updated = model.refreshed(replace(self.context, cfg=cfg))
        self.assertIs(updated._fetcher, self.fetcher)
        self.assertIs(updated._docs_fetcher, self.docs)
        self.assertIs(updated._path_review._open, opener)

    def test_discovery_cancellation_before_remote_lookup(self):
        from concurrent.futures import CancelledError

        cancelled = False
        def notify(task, state, context):
            nonlocal cancelled
            cancelled = task == 'inventory' and state == 'done'
        with (patch('netbox_ops.upgrade_targets.discover_context', return_value=self.context),
              patch('netbox_ops.upgrade_targets.official_tags') as releases):
            with self.assertRaises(CancelledError):
                discover_target_context(Mock(), progress=notify, cancelled=lambda: cancelled)
        releases.assert_not_called()

    def test_preliminary_support_never_changes_full_compatibility_contract(self):
        meta = self.fetch('demo-plugin', '2.0.0')
        args = ('demo-plugin', '2.0.0', '4.6.2', '3.12.3', meta)
        result = assess_compatibility(*args, published_files=meta['urls'])
        self.assertEqual((result.preliminary_status, result.status), ('supported', 'uncertain'))
        full = assess_compatibility(*args, published_files=meta['urls'],
                                    preflight=DependencyPreflight('passed', 'ok', True))
        self.assertEqual(full.status, 'compatible')
        malformed = {**meta, 'info': {**meta['info'], 'requires_python': {'unexpected': 1}}}
        unknown = assess_compatibility(*args[:-1], malformed, published_files=meta['urls'])
        self.assertEqual((unknown.preliminary_status, unknown.status), ('warning', 'uncertain'))
