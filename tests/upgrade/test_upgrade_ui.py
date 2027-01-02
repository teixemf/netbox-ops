"""Offline tests for the shared upgrade interface."""
from __future__ import annotations

import curses
import io
import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from netbox_ops.cli import build_parser, dispatch
from netbox_ops.config import Configuration, DEFAULT_UNITS
from netbox_ops.migration_environment import MigrationEnvironmentPolicy
from netbox_ops.i18n import LANGUAGES, Translator
from netbox_ops.plugin_compatibility import (
    DependencyPreflight, PluginCompatibility, PluginReview, isolated_metadata_open, review_plugin_upgrade,
)
from netbox_ops.plugin_inventory import (
    DeclaredRequirement, InstalledPackage, PinProposal, PluginInventory, PluginInventoryError,
)
from netbox_ops.tui import CursesMenu
from netbox_ops.upgrade_diagnostics import ReleaseCatalogueError, ReleaseCatalogueReason
from netbox_ops.upgrade_discovery import (
    GitInstallationInventory, GitNetBoxInstallation, GitWorktreeBlocker, UpgradeDiscoveryError,
)
from netbox_ops.upgrade_execution import UpgradeExecutionError
from netbox_ops.upgrade_git import OFFICIAL_REMOTE
from netbox_ops.upgrade_plan import StageDependencyReview, _fingerprint, build_upgrade_plan
from netbox_ops.upgrade_runtime import LtreeEvidence, LtreeObservation
from netbox_ops.upgrade_tui import netbox_overview
from netbox_ops.upgrade_ui import (
    UpgradeContext, alternative_release_choices, discover_context, execute_plan, make_plan, official_tags,
    parse_plugins, review_plan_paths, summary_lines,
)
from tests.helpers.fake_screen import FakeScreen


class InterfaceFixture(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        python = root / 'venv/bin/python'
        python.parent.mkdir(parents=True)
        python.touch()
        self.installation = GitNetBoxInstallation(
            root, '4.4.0', 'a' * 40, 'v4.4.0', 'HEAD',
            'https://github.com/netbox-community/netbox.git',
            python, '3.12.3', (), (),
        )
        self.inventory = PluginInventory(
            root, 'hash', (DeclaredRequirement(1, 'django', 'pinned', '5.2.6'),), (
                InstalledPackage('example-plugin', '1.0.0', ('example_plugin',)),
                InstalledPackage('django', '5.2.6', ('django',)),
            ), ('example_plugin',), (), (),
        )
        self.context = UpgradeContext(self.installation, self.inventory,
                                      ('v4.4.2', 'v4.4.1', 'v4.4.0'), '15.2', '7.2')
        self.cfg = Configuration(DEFAULT_UNITS)
        self.t = Translator('en')
        self.blocker = GitWorktreeBlocker('untracked', 1, ('"netbox/netbox/configuration.py.bak"',))
        self.enterContext(patch('netbox_ops.upgrade_ui.review_plan_dependencies', side_effect=lambda plan, cfg: plan))
        self.enterContext(patch('netbox_ops.plugin_upgrade_paths.build_opener',
                                return_value=SimpleNamespace(open=Mock(side_effect=OSError('offline fixture')))))

    def reviewer(self, package, stages, python_versions, *, version, preflights):
        version = version or '2.0.0'
        return PluginReview(package, version, None, tuple(
            PluginCompatibility(package, version, stage, runtime, 'compatible', (), ())
            for stage, runtime in zip(stages, python_versions)
        ), (), release_status='verified')

    def build(self, operation='netbox', target='4.4.2', selected=None):
        with patch('netbox_ops.upgrade_ui.build_upgrade_plan',
                   side_effect=lambda *args, **kwargs: build_upgrade_plan(
                       *args, **kwargs, reviewer=self.reviewer)):
            return make_plan(self.context, operation, target, selected or {})


class SharedInterfaceTests(InterfaceFixture):
    def test_stable_official_tags_are_sorted_and_prereleases_excluded(self):
        runner = Mock(return_value=SimpleNamespace(returncode=0, stdout='\n'.join(
            f'{"a" * 40}\trefs/tags/{tag}' for tag in
            ('v4.4.2', 'v4.4.10', 'v4.5.0-beta1', 'other', 'v4.4.2')
        )))
        self.assertEqual(official_tags(runner=runner), ('v4.4.10', 'v4.4.2'))
        self.assertIn('ls-remote', runner.call_args.args[0])

    def test_isolated_release_lookup_uses_trusted_git_without_caller_credentials(self):
        tag = f'{"a" * 40}\trefs/tags/v4.4.2\n'
        runner = Mock(return_value=SimpleNamespace(returncode=0, stdout=tag))
        with patch('netbox_ops.migration_environment.trusted_discovery_executable',
                   return_value='/usr/bin/git') as trusted, patch.dict(os.environ, {
                       'NETBOX_DB_PASSWORD': 'synthetic-secret', 'GIT_CONFIG_COUNT': '1',
                       'HTTPS_PROXY': 'https://example.invalid', 'PATH': '/untrusted',
                   }):
            self.assertEqual(official_tags(runner=runner, isolated=True), ('v4.4.2',))
            trusted.assert_called_once_with('git')
            self.assertEqual(runner.call_args.args[0][0], '/usr/bin/git')
            env = runner.call_args.kwargs['env']
            self.assertEqual(env['PATH'], '/usr/sbin:/usr/bin:/sbin:/bin')
            self.assertEqual(env['GIT_ALLOW_PROTOCOL'], 'https')
            self.assertFalse({'NETBOX_DB_PASSWORD', 'GIT_CONFIG_COUNT', 'HTTPS_PROXY'} & env.keys())

    def test_opt_in_discovery_routes_inspection_and_release_lookup_to_isolation(self):
        cfg = replace(self.cfg, migration_environment=MigrationEnvironmentPolicy(
            Path('/etc/netbox/credentials.env'), ('NETBOX_DB_PASSWORD',), Path('/etc/custom.json')))
        with patch('netbox_ops.upgrade_ui.inspect_git_inventory',
                   return_value=GitInstallationInventory(self.installation, ())) as observed, patch(
                'netbox_ops.upgrade_ui.inspect_git_installation', return_value=self.installation) as strict, patch(
                'netbox_ops.upgrade_ui.inventory_plugins', return_value=self.inventory), patch(
                'netbox_ops.upgrade_ui.probe_server_versions', return_value=('15.2', '7.2')), patch(
                'netbox_ops.upgrade_ui.official_tags', return_value=('v4.4.2',)) as tags:
            discover_context(cfg, read_only=True)
            discover_context(cfg)
        observed.assert_called_once_with(isolated=True)
        strict.assert_called_once_with(isolated=True)
        self.assertEqual([item.kwargs for item in tags.call_args_list], [{'isolated': True}] * 2)

    def test_release_lookup_failure_categories_and_safe_command(self):
        private = 'token=https://user:secret@example.invalid/\x1b[2J'
        tag = f'{"a" * 40}\trefs/tags/v4.4.2\n'
        cases = (
            (ReleaseCatalogueReason.TIMEOUT, subprocess.TimeoutExpired(private, 60, stderr=private)),
            (ReleaseCatalogueReason.UNAVAILABLE, FileNotFoundError(private)),
            (ReleaseCatalogueReason.COMMAND_FAILED, subprocess.CompletedProcess([], 128, tag, private)),
            (ReleaseCatalogueReason.EMPTY, subprocess.CompletedProcess([], 0, '', private)),
            (ReleaseCatalogueReason.EMPTY,
             subprocess.CompletedProcess([], 0, tag.replace('v4.4.2', 'v4.4.2-beta1'), private)),
            (ReleaseCatalogueReason.INVALID, subprocess.CompletedProcess([], 0, tag + private, private)),
            (ReleaseCatalogueReason.INVALID, subprocess.CompletedProcess([], 0, None, private)),
            (ReleaseCatalogueReason.INVALID, UnicodeDecodeError('utf-8', b'\xff', 0, 1, private)),
        )
        for reason, result in cases:
            with self.subTest(reason=reason, result_type=type(result)):
                runner = Mock(side_effect=result) if isinstance(result, Exception) else Mock(return_value=result)
                with patch.dict(os.environ, {'GIT_CONFIG_COUNT': '1', 'GIT_DIR': private,
                                             'NETBOX_DB_PASSWORD': 'synthetic-parent'}):
                    with self.assertRaises(ReleaseCatalogueError) as error:
                        official_tags(runner=runner)
                self.assertIs(error.exception.reason, reason)
                self.assertNotIn(private, str(error.exception))
                (command,), options = runner.call_args
                self.assertEqual(command, ['git', '-C', '/', 'ls-remote', '--tags', '--refs', '--', OFFICIAL_REMOTE])
                self.assertEqual(options['timeout'], 60)
                self.assertEqual(options['cwd'], '/')
                self.assertFalse(options['check'])
                self.assertNotIn('NETBOX_DB_PASSWORD', options['env'])
                self.assertEqual({key: value for key, value in options['env'].items() if key.startswith('GIT_')},
                                 {'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': os.devnull,
                                  'GIT_TERMINAL_PROMPT': '0'})

    def test_cli_inspect_preserves_inventory_and_strict_preview_stops_on_failed_catalogue(self):
        error = ReleaseCatalogueError(ReleaseCatalogueReason.INVALID)
        with (patch('netbox_ops.cli.load_config', return_value=self.cfg),
              patch('netbox_ops.upgrade_ui.inspect_git_inventory',
                    return_value=GitInstallationInventory(self.installation, ())),
              patch('netbox_ops.upgrade_ui.inspect_git_installation', return_value=self.installation),
              patch('netbox_ops.upgrade_ui.inventory_plugins', return_value=self.inventory),
              patch('netbox_ops.upgrade_ui.probe_server_versions', return_value=('15.2', '7.2')),
              patch('netbox_ops.upgrade_ui.official_tags', side_effect=error),
              patch('netbox_ops.upgrade_ui.build_upgrade_plan') as build):
            context = discover_context(self.cfg, read_only=True)
            self.assertEqual(context.inventory_state, 'done')
            self.assertEqual(context.release_failure, error.reason)
            self.assertEqual(context.tags, ())
            with self.assertRaises(ReleaseCatalogueError) as strict:
                discover_context(self.cfg)
            self.assertIs(strict.exception.reason, error.reason)
            for action in ('inspect', 'netbox'):
                with (self.subTest(action=action), redirect_stdout(io.StringIO()) as out,
                      redirect_stderr(io.StringIO()) as err):
                    args = build_parser().parse_args(['upgrade', action])
                    self.assertEqual(dispatch(args, self.t), 1)
                    self.assertEqual(err.getvalue().splitlines(), [
                        self.t('upgrade_catalogue_invalid'), self.t('upgrade_catalogue_cli')])
                    if action == 'inspect':
                        self.assertIn('example-plugin: 1.0.0', out.getvalue())
                    else:
                        self.assertEqual(out.getvalue(), '')
            build.assert_not_called()

    def test_cli_verified_missing_target_has_actionable_nonzero_result(self):
        args = build_parser().parse_args(['upgrade', 'netbox', '--version', '4.4.9'])
        with (patch('netbox_ops.cli.load_config', return_value=self.cfg),
              patch('netbox_ops.upgrade_ui.discover_context', return_value=self.context),
              redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
            self.assertEqual(dispatch(args, self.t), 1)
        self.assertEqual(out.getvalue(), '')
        self.assertEqual(err.getvalue().splitlines(), [
            self.t('upgrade_path_target_missing', version='v4.4.9'), self.t('upgrade_path_review_target_cli')])

    def test_plugin_selection_excludes_unrelated_installed_packages(self):
        self.assertEqual(self.context.plugins, (('example-plugin', '1.0.0'),))
        self.assertEqual(parse_plugins(['example_plugin==2.0.0']), {'example-plugin': '2.0.0'})
        with self.assertRaises(UpgradeExecutionError):
            parse_plugins(['example-plugin', 'example_plugin'])
        with self.assertRaises(UpgradeExecutionError):
            self.build('plugins', None, {'django': '6.0'})

    def test_non_plugin_alternative_release_discovery_is_rejected(self):
        with patch('netbox_ops.upgrade_ui.fetch_pypi_json') as fetch:
            with self.assertRaisesRegex(UpgradeExecutionError, 'configured plugin'):
                alternative_release_choices(self.context, 'django')
        fetch.assert_not_called()

    def test_dynamic_and_ambiguous_plugin_configuration_is_reported(self):
        for inventory in (
            replace(self.inventory, enabled=None),
            replace(self.inventory, packages=self.inventory.packages + (
                InstalledPackage('ambiguous', '1.0.0', ('example_plugin',)),)),
        ):
            context = replace(self.context, inventory=inventory)
            self.assertTrue(context.plugin_selection_incomplete)
            self.assertEqual(context.plugins, ())
            with self.assertRaisesRegex(UpgradeDiscoveryError, 'configured plugins'):
                make_plan(context, 'plugins', None, {'example-plugin': None})

    def test_inventory_preserves_scoped_observations_and_skips_application_probes_when_blocked(self):
        with (patch('netbox_ops.upgrade_ui.inspect_git_inventory', return_value=GitInstallationInventory(
                  self.installation, (self.blocker,))),
              patch('netbox_ops.upgrade_ui.inventory_plugins', return_value=self.inventory),
              patch('netbox_ops.upgrade_ui.official_tags', return_value=self.context.tags),
              patch('netbox_ops.upgrade_ui.probe_server_versions') as probe,
              patch('netbox_ops.upgrade_ui.observe_backup_postgres_version', return_value='16.4') as database,
              patch('netbox_ops.upgrade_ui.redis_binary_version', return_value='7.2.1') as redis,
              patch('netbox_ops.upgrade_ui.build_upgrade_plan') as build):
            context = discover_context(self.cfg, read_only=True)
            self.assertEqual(context.targets[0], '4.4.2')
            self.assertEqual(context.plugins, self.context.plugins)
            self.assertEqual(context.inventory_state, 'review')
            self.assertEqual((context.backup_postgres, context.redis_binary), ('16.4', '7.2.1'))
            self.assertEqual((context.postgres, context.redis), (None, None))
            self.assertFalse(context.can_validate)
            for operation, target, plugins in (
                ('netbox', '4.4.2', {}), ('plugins', None, {'example-plugin': '2.0.0'}),
                ('stack', '4.4.2', {'example-plugin': '2.0.0'}),
            ):
                with self.subTest(operation=operation), self.assertRaises(UpgradeDiscoveryError) as error:
                    make_plan(context, operation, target, plugins)
                self.assertEqual(error.exception.blockers, (self.blocker,))
            probe.assert_not_called()
            database.assert_called_once_with(self.cfg)
            redis.assert_called_once_with(isolated=True)
            build.assert_not_called()

    def test_clean_preliminary_inventory_needs_fresh_strict_validation(self):
        context = replace(self.context, cfg=self.cfg, read_only=True)
        with (patch('netbox_ops.upgrade_ui.discover_context', return_value=self.context) as fresh,
              patch('netbox_ops.upgrade_ui.build_upgrade_plan', return_value='review') as build):
            self.assertEqual(make_plan(context, 'netbox', '4.4.2', {}), 'review')
            fresh.assert_called_once_with(self.cfg, releases=True)
            self.assertEqual(build.call_args.kwargs['available_tags'], context.tags)
            build.reset_mock()
            fresh.return_value = replace(self.context, inventory=replace(self.inventory, requirements_hash='changed'))
            with self.assertRaises(UpgradeDiscoveryError) as error:
                make_plan(context, 'netbox', '4.4.2', {})
            self.assertEqual(error.exception.reason, 'stale')
            build.assert_not_called()

    def test_plugin_plan_fingerprint_matches_locked_rebuild_without_netbox_tags(self):
        selection = {'example-plugin': '2.0.0'}
        context = self.context
        with patch('netbox_ops.upgrade_ui.build_upgrade_plan',
                   side_effect=lambda *args, **kwargs: build_upgrade_plan(
                       *args, **kwargs, reviewer=self.reviewer)):
            reviewed = make_plan(context, 'plugins', None, selection)
            fresh = replace(context, tags=())
            with (patch('netbox_ops.upgrade_ui.discover_context', return_value=fresh) as discover,
                  patch('netbox_ops.upgrade_ui.execute_plugin_upgrade') as executor):
                execute_plan(self.cfg, 'plugins', reviewed, fingerprint=reviewed.fingerprint,
                             acknowledge_unknowns=True, health_url='https://host/api/status/')
                rebuilt = executor.call_args.kwargs['rebuild_plan']()
                discover.assert_called_once_with(self.cfg, releases=False)
            self.assertTrue(reviewed.can_execute)
            self.assertEqual(reviewed.fingerprint, rebuilt.fingerprint)
            self.assertEqual(reviewed.source.available_tags, ())
            self.assertEqual(reviewed.selected_plugins, tuple(selection.items()))
            changed = replace(fresh, inventory=replace(fresh.inventory, requirements_hash='changed'))
            self.assertNotEqual(reviewed.fingerprint,
                                make_plan(changed, 'plugins', None, selection).fingerprint)
            # Real NetBox upgrades still bind verified release tags.
            for operation, pins in (('netbox', {}), ('stack', selection)):
                first = make_plan(context, operation, '4.4.2', pins)
                later = make_plan(replace(context, tags=(*context.tags, 'v4.4.3')),
                                  operation, '4.4.2', pins)
                self.assertNotEqual(first.fingerprint, later.fingerprint)

    def test_plan_fingerprint_binds_runtime_and_inventory(self):
        first = self.build()
        self.context = replace(self.context, installation=replace(
            self.installation, python=Path('/opt/netbox/venv/bin/python3'),
        ))
        second = self.build()
        self.assertNotEqual(first.fingerprint, second.fingerprint)

    def test_alternative_versions_are_read_only_published_candidates(self):
        project = {'releases': {
            '3.0.0': [{'packagetype': 'bdist_wheel', 'requires_python': '>=3.13'}],
            '2.0.0': [{'packagetype': 'bdist_wheel', 'requires_python': '>=3.12'}],
            '2.1.0': [{'packagetype': 'bdist_wheel', 'yanked': True}],
        }}
        with patch('netbox_ops.upgrade_ui.fetch_pypi_json', return_value=project):
            choices = alternative_release_choices(self.context, 'example-plugin')
        self.assertEqual([(c.version, c.status) for c in choices], [('3.0.0', 'blocked'), ('2.0.0', 'ok')])

    def test_opt_in_metadata_routes_alternative_choices_and_full_review(self):
        cfg = replace(self.cfg, migration_environment=MigrationEnvironmentPolicy(
            Path('/etc/netbox/credentials.env'), ('NETBOX_DB_PASSWORD',), Path('/etc/custom.json')))
        context = replace(self.context, cfg=cfg)
        project = {'releases': {
            '2.0.0': [{'packagetype': 'bdist_wheel', 'requires_python': '>=3.12'}],
        }}
        with patch('netbox_ops.upgrade_ui.fetch_pypi_json', return_value=project) as fetch:
            choices = alternative_release_choices(context, 'example-plugin')
        self.assertEqual([choice.version for choice in choices], ['2.0.0'])
        fetch.assert_called_once_with('example-plugin', opener=isolated_metadata_open)
        plan = self.build('plugins', None, {'example-plugin': '2.0.0'})
        with patch('netbox_ops.upgrade_ui.build_upgrade_plan', return_value=plan) as build:
            self.assertIs(make_plan(context, 'plugins', None, {'example-plugin': '2.0.0'}), plan)
        reviewer = build.call_args.kwargs['reviewer']
        self.assertIs(reviewer.func, review_plugin_upgrade)
        self.assertIs(reviewer.keywords['fetcher'].keywords['opener'], isolated_metadata_open)
        self.assertIs(reviewer.keywords['docs_fetcher'].keywords['opener'], isolated_metadata_open)

    def test_opt_in_path_advisories_use_isolated_opener_even_without_binding(self):
        plan = self.build('plugins', None, {'example-plugin': '2.0.0'})
        self.assertIsNone(plan.migration_environment_binding)
        with patch('netbox_ops.upgrade_ui.PluginPathReview') as review:
            review.return_value.assess.return_value = ()
            self.assertIs(review_plan_paths(plan, isolated=True), plan)
            review.assert_called_once_with(plan.source.inventory, opener=isolated_metadata_open)
            review.reset_mock()
            self.assertIs(review_plan_paths(plan), plan)
            review.assert_called_once_with(plan.source.inventory)

    def test_wrong_fingerprint_or_unknown_confirmation_never_executes(self):
        plan = replace(self.build(), requires_strong_confirmation=True)
        with patch('netbox_ops.upgrade_ui.execute_netbox_upgrade') as executor:
            for fingerprint, unknowns in (('wrong', True), (plan.fingerprint, False)):
                with self.subTest(fingerprint=fingerprint), self.assertRaises(UpgradeExecutionError):
                    execute_plan(self.cfg, 'netbox', plan, fingerprint=fingerprint,
                                 acknowledge_unknowns=unknowns, health_url='https://host/api/status/')
            executor.assert_not_called()

    def test_unverified_target_is_displayed_but_never_executed(self):
        def unavailable(*args, **kwargs):
            return replace(self.reviewer(*args, **kwargs), release_status='unknown')

        with patch('netbox_ops.upgrade_ui.build_upgrade_plan',
                   side_effect=lambda *args, **kwargs: build_upgrade_plan(
                       *args, **kwargs, reviewer=unavailable)):
            plan = make_plan(self.context, 'plugins', None, {'example-plugin': '9.0.0'})
        self.assertIn('example-plugin: 1.0.0 -> 9.0.0', summary_lines(plan, self.t))
        with patch('netbox_ops.upgrade_ui.execute_plugin_upgrade') as executor:
            with self.assertRaises(UpgradeExecutionError):
                execute_plan(self.cfg, 'plugins', plan, fingerprint=plan.fingerprint,
                             acknowledge_unknowns=True, health_url='https://host/api/status/')
            executor.assert_not_called()

    def test_dispatches_all_three_executors_and_rebuilds_exact_selection(self):
        for operation, target, selected, name in (
            ('netbox', '4.4.2', {}, 'execute_netbox_upgrade'),
            ('plugins', None, {'example-plugin': '2.0.0'}, 'execute_plugin_upgrade'),
            ('stack', '4.4.2', {'example-plugin': '2.0.0'}, 'execute_combined_upgrade'),
        ):
            plan = self.build(operation, target, selected)
            with patch('netbox_ops.upgrade_ui.' + name) as executor, patch(
                'netbox_ops.upgrade_ui.discover_context', return_value=self.context,
            ), patch('netbox_ops.upgrade_ui.make_plan', return_value=plan) as rebuild:
                execute_plan(self.cfg, operation, plan, fingerprint=plan.fingerprint,
                             acknowledge_unknowns=True, health_url='https://host/api/status/')
                args, kwargs = executor.call_args
                self.assertEqual(args[2].fingerprint, plan.fingerprint)
                self.assertIs(kwargs['rebuild_plan'](), plan)
                self.assertEqual(rebuild.call_args.args[1:], (operation, target, selected))


class UpgradeCliTests(InterfaceFixture):
    def invoke(self, argv, plan):
        args = build_parser().parse_args(['upgrade', *argv])
        with patch('netbox_ops.cli.load_config', return_value=self.cfg), patch(
            'netbox_ops.upgrade_ui.discover_context', return_value=self.context,
        ), patch('netbox_ops.upgrade_ui.make_plan', return_value=plan), patch(
            'netbox_ops.upgrade_ui.execute_plan',
            return_value=SimpleNamespace(directory=Path('/backup/pre-upgrade-test')),
        ) as execute, redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            result = dispatch(args, self.t)
        return result, out.getvalue(), execute

    def test_release_review_crossing_47_is_display_only_and_covers_each_minor(self):
        release_notes = 'https://netboxlabs.com/docs/netbox/release-notes/version-4.'
        for current, target, operation, minors, advisory in (
            ('4.4.0', '4.7.3', 'netbox', (4, 5, 6, 7), True),
            ('4.6.1', '4.7.0', 'stack', (6, 7), True),
            ('4.4.0', '4.6.1', 'netbox', (4, 5, 6), False),
            ('4.7.0', '4.7.3', 'netbox', (7,), False),
            ('4.7.3', '4.8.0', 'netbox', (7, 8), False),
            ('4.7.3', None, 'plugins', (), False),
        ):
            with self.subTest(current=current, target=target, operation=operation):
                self.context = replace(self.context, installation=replace(self.installation, version=current),
                                       tags=tuple(f'v{version}' for version in (current, target) if version))
                pins = {'example-plugin': '2.0.0'} if operation != 'netbox' else None
                plan = self.build(operation, target, pins)
                self.assertEqual(plan.release_notes, tuple(release_notes + str(minor) for minor in minors))
                self.assertEqual(_fingerprint(replace(plan, release_notes=())), plan.fingerprint)
                argv = {'netbox': ['netbox', '--version', target], 'stack': ['stack', '--netbox-version', target],
                        'plugins': ['plugins', '--all']}[operation]
                for language in LANGUAGES:
                    self.t = Translator(language)
                    result, output, execute = self.invoke([*argv, '--details'], plan)
                    self.assertEqual(result, 0 if plan.can_execute else 1)
                    self.assertEqual(output.count(self.t('upgrade_47_maintenance')), int(advisory))
                    self.assertEqual(tuple(line for line in output.splitlines() if release_notes in line),
                                     plan.release_notes)
                    self.assertIn(plan.fingerprint, output)
                    execute.assert_not_called()
        self.context = replace(self.context, installation=self.installation, tags=('v4.7.0', 'v4.7.3'))
        self.assertNotEqual(self.build(target='4.7.0').fingerprint, self.build(target='4.7.3').fingerprint)

    def test_exact_ltree_and_server_guidance_uses_observed_scope(self):
        self.context = replace(self.context, tags=('v4.7.3',), redis=None, postgres='14.2')
        plan = self.build(target='4.7.3')
        report = StageDependencyReview('4.7.3', 'a' * 40, 'b' * 64, (),
                                       DependencyPreflight('not-run', 'fixture'), (), 'installed')
        for language in LANGUAGES:
            self.t = Translator(language)
            for operation, status, admin_port, message in (
                ('netbox', 'installed', None, 'extension_installed'),
                ('netbox', 'available', None, 'extension_native'),
                ('netbox', 'permission', None, 'extension_permission'),
                ('netbox', 'permission', 5432, 'extension_permission'),
                ('netbox', 'missing', None, 'extension_missing'),
                ('netbox', 'unusable', None, 'extension_unusable'),
                ('netbox', 'mismatch', None, 'extension_mismatch'),
                ('netbox', 'unknown', None, 'extension_unknown_action'),
                ('plugins', 'available', None, 'extension_plugin_only'),
            ):
                with self.subTest(language=language, operation=operation, status=status, admin_port=admin_port):
                    if operation == 'plugins':
                        context = replace(self.context, installation=replace(self.installation, version='4.7.3'))
                        with patch.object(self, 'context', context):
                            candidate = self.build(operation, None, {'example-plugin': '2.0.0'})
                    else:
                        candidate = plan
                    candidate = replace(candidate, dependency_reviews=(
                        replace(report, ltree=status, ltree_admin_port=admin_port),))
                    argv = ['netbox', '--version', '4.7.3'] if operation == 'netbox' else ['plugins', '--all']
                    result, output, execute = self.invoke(argv, candidate)
                    self.assertEqual(result, 1)
                    self.assertIn(self.t('upgrade_msg_' + message), output)
                    self.assertIn(self.t('upgrade_action_prerequisite_postgres'), output)
                    self.assertIn(self.t('upgrade_action_runtime_unknown',
                                         name=self.t('upgrade_msg_prerequisite_redis')), output)
                    self.assertEqual(self.t('upgrade_ltree_review_cli') in output, admin_port is not None)
                    self.assertNotIn('ltree available and CREATE privilege', output)
                    execute.assert_not_called()

    def test_exact_ltree_result_replaces_only_the_covered_reminder(self):
        import hashlib

        from netbox_ops.upgrade_git import PinnedStage
        from netbox_ops.upgrade_preflight import review_plan_dependencies

        requirements = b'Django==5.2.6\n'
        local = b'example-plugin==1.0.0\n'
        (self.installation.root / 'requirements.txt').write_bytes(requirements)
        (self.installation.root / 'local_requirements.txt').write_bytes(local)

        def exact(plan, status):
            pinned = PinnedStage(plan.target_netbox, 'a' * 40)
            resolved = DependencyPreflight('passed', 'fixture', True, (
                ('django', '5.2.6'), ('example-plugin', '2.0.0' if plan.selected_plugins else '1.0.0')))
            return review_plan_dependencies(
                plan, self.cfg, pin=Mock(return_value=(pinned,)),
                core_reader=Mock(return_value=requirements), resolver=Mock(return_value=resolved),
                ltree_probe=Mock(return_value=LtreeEvidence(status)), credential_review=lambda plan, *_: plan)

        inventory = replace(self.inventory, requirements_hash=hashlib.sha256(local).hexdigest(),
                            requirements=(DeclaredRequirement(1, 'example-plugin', 'pinned', '1.0.0'),))
        self.context = replace(self.context, installation=replace(self.installation, version='4.7.3'), inventory=inventory,
                               tags=('v4.7.3', 'v4.7.4'))
        plan = self.build('plugins', None, {'example-plugin': '2.0.0'})
        stage, = plan.stages
        warning, = plan.warnings
        installed = exact(plan, 'installed')
        for language in LANGUAGES:
            self.t = Translator(language)
            for status, guidance in (
                ('installed', 'extension_installed'), ('available', 'extension_plugin_only'),
                ('unknown', 'extension_unknown_action'), ('mismatch', 'extension_mismatch'),
            ):
                with self.subTest(language=language, status=status):
                    reviewed = exact(plan, status)
                    result, output, execute = self.invoke(['plugins', '--all', '--details'], reviewed)
                    self.assertEqual(result, 0 if status == 'installed' else 1, output)
                    self.assertIn(self.t('upgrade_msg_' + guidance), output)
                    self.assertNotIn(self.t('upgrade_msg_prerequisite_ltree_check'), output)
                    self.assertIn(self.t('upgrade_review_confirmation'), output)
                    self.assertIn(reviewed.fingerprint, output)
                    self.assertEqual(reviewed.warnings, (warning,))
                    self.assertTrue(reviewed.requires_strong_confirmation)
                    execute.assert_not_called()
            partial = replace(installed, stages=(stage, replace(stage, netbox_version='4.7.4')))
            _, partial_output, _ = self.invoke(['plugins', '--all', '--details'], partial)
            self.assertEqual(partial_output.count(self.t('upgrade_msg_prerequisite_ltree_check')), 1)
            core = exact(self.build('netbox', '4.7.4'), 'available')
            core_result, core_output, _ = self.invoke(['netbox', '--version', '4.7.4', '--details'], core)
            self.assertEqual(core_result, 0, core_output)
            self.assertIn(self.t('upgrade_msg_extension_native'), core_output)
            self.assertNotIn(self.t('upgrade_msg_prerequisite_ltree_check'), core_output)

    def test_cli_select_all_uses_only_configured_plugins(self):
        cases = (
            (['plugins', '--all'], 'plugins', None),
            (['stack', '--netbox-version', '4.4.2', '--plugins', 'all'], 'stack', '4.4.2'),
        )
        for argv, operation, target in cases:
            with self.subTest(operation=operation):
                args = build_parser().parse_args(['upgrade', *argv])
                plan = self.build(operation, target, {'example-plugin': None})
                with patch('netbox_ops.cli.load_config', return_value=self.cfg), patch(
                    'netbox_ops.upgrade_ui.discover_context', return_value=self.context,
                ), patch('netbox_ops.upgrade_ui.make_plan', return_value=plan) as build, \
                     redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    self.assertEqual(dispatch(args, self.t), 0)
                build.assert_called_once_with(self.context, operation, target, {'example-plugin': None})

    def test_blocked_inspect_succeeds_with_exact_localized_worktree_guidance(self):
        expected = {
            'en': 'Upgrade blocked: 1 unexpected path in the NetBox installation.',
            'pt': 'Atualização bloqueada: 1 caminho inesperado na instalação do NetBox.',
        }
        for language, diagnostic in expected.items():
            args = build_parser().parse_args(['upgrade', 'inspect'])
            with (self.subTest(language=language),
                  patch('netbox_ops.cli.load_config', return_value=self.cfg),
                  patch('netbox_ops.upgrade_ui.inspect_git_inventory', return_value=GitInstallationInventory(
                        self.installation, (self.blocker,))),
                  patch('netbox_ops.upgrade_ui.inventory_plugins', return_value=self.inventory),
                  patch('netbox_ops.upgrade_ui.official_tags', return_value=self.context.tags),
                  patch('netbox_ops.upgrade_ui.probe_server_versions') as probe,
                  patch('netbox_ops.upgrade_ui.observe_backup_postgres_version', return_value=None),
                  patch('netbox_ops.upgrade_ui.redis_binary_version', return_value='7.2.1'),
                  patch('netbox_ops.upgrade_ui.observe_backup_ltree') as ltree,
                  redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
                self.assertEqual(dispatch(args, Translator(language)), 0)
            probe.assert_not_called()
            ltree.assert_not_called()
            self.assertIn('example-plugin: 1.0.0', out.getvalue())
            self.assertIn('4.4.0 -> 4.4.2', out.getvalue())
            messages = err.getvalue().splitlines()
            self.assertEqual(messages[:2], [diagnostic, '  ' + self.blocker.paths[0]])
            t = Translator(language)
            self.assertIn(t('upgrade_worktree_refresh_cli'), messages)
            self.assertIn(t('upgrade_inventory_backup_postgres_unknown'), messages)
            self.assertIn(t('upgrade_inventory_redis_binary', version='7.2.1'), messages)
            self.assertIn(t('upgrade_inventory_servers_worktree'), messages)

    def test_partial_plugin_inventory_is_reported_without_probing_or_leaking_errors(self):
        args = build_parser().parse_args(['upgrade', 'inspect'])
        with (patch('netbox_ops.cli.load_config', return_value=self.cfg),
              patch('netbox_ops.upgrade_ui.inspect_git_inventory', return_value=GitInstallationInventory(
                    self.installation, ())),
              patch('netbox_ops.upgrade_ui.inventory_plugins', side_effect=PluginInventoryError('private\x1b[2J')),
              patch('netbox_ops.upgrade_ui.official_tags', return_value=self.context.tags),
              patch('netbox_ops.upgrade_ui.probe_server_versions') as probe,
              redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
            self.assertEqual(dispatch(args, self.t), 1)
        probe.assert_not_called()
        self.assertIn('4.4.0 -> 4.4.2', out.getvalue())
        self.assertIn(self.t('upgrade_inventory_partial'), err.getvalue())
        self.assertIn(self.t('upgrade_inventory_plugins'), err.getvalue())
        self.assertNotIn('private', err.getvalue())

    def test_blocked_inspect_reports_only_local_ltree_observation_for_applicable_installed_release(self):
        context = replace(self.context, cfg=self.cfg, postgres=None, redis=None,
                          installation=replace(self.installation, version='4.7.3'),
                          worktree_blockers=(self.blocker,))
        evidence = LtreeEvidence('unknown', (LtreeObservation(
            'Local backup database: ltree installed.', 'backup_ltree_installed'),))
        with (patch('netbox_ops.cli.load_config', return_value=self.cfg),
              patch('netbox_ops.upgrade_ui.discover_context', return_value=context),
              patch('netbox_ops.upgrade_ui.observe_backup_ltree', return_value=evidence) as ltree,
              redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err):
            args = build_parser().parse_args(['upgrade', 'inspect'])
            self.assertEqual(dispatch(args, self.t), 0)
        ltree.assert_called_once_with(self.cfg)
        self.assertIn(self.t('upgrade_msg_backup_ltree_installed'), err.getvalue())
        self.assertIn(self.t('upgrade_msg_extension_worktree_unknown'), err.getvalue())

    def test_blocked_checkout_cannot_review_or_apply_any_cli_operation(self):
        cases = (
            ('netbox', (), ('--execute', '--approve-plan', 'previous')),
            ('plugins', ('--plugin', 'example-plugin'), ('--execute', '--approve-plan', 'previous')),
            ('stack', ('--plugin', 'example-plugin'), ('--execute', '--approve-plan', 'previous')),
            ('pins', ('--all',), ('--apply', '--approve-pins', 'previous')),
            ('ltree', (), ('--install', '--approve-ltree', 'previous')),
        )
        error = UpgradeDiscoveryError('private\x1b[2J', reason='worktree', blockers=(self.blocker,))
        for action, selected, approval in cases:
            for flags in ((), approval):
                args = build_parser().parse_args(['upgrade', action, *selected, *flags])
                with (self.subTest(action=action, flags=flags),
                      patch('netbox_ops.cli.load_config', return_value=self.cfg),
                      patch('netbox_ops.upgrade_ui.inspect_git_installation', side_effect=error),
                      patch('netbox_ops.plugin_pin_ui.inspect_git_installation', side_effect=error),
                      patch('netbox_ops.upgrade_ltree.inspect_git_installation', side_effect=error),
                      patch('netbox_ops.upgrade_ui.probe_server_versions') as servers,
                      patch('netbox_ops.upgrade_ui.make_plan') as plan,
                      patch('netbox_ops.upgrade_ui.execute_plan') as execute,
                      patch('netbox_ops.plugin_pin_ui.apply_pin_review') as pin,
                      patch('netbox_ops.upgrade_ltree.probe_ltree') as ltree_probe,
                      patch('netbox_ops.upgrade_ltree.apply_ltree_review') as ltree_apply,
                      redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err):
                    self.assertEqual(dispatch(args, self.t), 1)
                self.assertFalse(out.getvalue())
                self.assertEqual(err.getvalue().splitlines()[0], self.t('upgrade_worktree_untracked_one'))
                self.assertNotIn('private', err.getvalue())
                for operation in (servers, plan, execute, pin, ltree_probe, ltree_apply):
                    operation.assert_not_called()

    def test_preview_default_and_details_are_read_only(self):
        plan = self.build()
        result, output, execute = self.invoke(['netbox', '--version', '4.4.2', '--details'], plan)
        self.assertEqual(result, 0)
        self.assertIn(plan.fingerprint, output)
        self.assertIn('4.4.0 -> 4.4.2', output)
        execute.assert_not_called()

    def test_path_advisory_in_cli_preview_preserves_execution_identity(self):
        plan = self.build('plugins', None, {'example-plugin': '2.0.0'})
        for lang in LANGUAGES:
            with self.subTest(language=lang):
                self.t = Translator(lang)
                result, output, execute = self.invoke(
                    ['plugins', '--plugin', 'example-plugin==2.0.0', '--details'], plan)
                self.assertEqual(result, 0)
                self.assertIn(plan.fingerprint, output)
                self.assertIn(self.t('plugin_path_kind_unknown'), output)
                self.assertIn(self.t('plugin_path_limit_unavailable'), output)
                execute.assert_not_called()

    def test_execute_requires_exact_fingerprint_and_url(self):
        plan = self.build()
        for options in ([], ['--approve-plan', 'wrong', '--health-url', 'https://host/api/status/']):
            result, _, execute = self.invoke(['netbox', '--execute', *options], plan)
            self.assertEqual(result, 1)
            execute.assert_not_called()

    def test_blocked_and_uncertain_plan_cannot_be_implicitly_approved(self):
        for plan in (replace(self.build(), blockers=('conflict',)),
                     replace(self.build(), requires_strong_confirmation=True)):
            result, _, execute = self.invoke([
                'netbox', '--execute', '--approve-plan', plan.fingerprint,
                '--health-url', 'https://host/api/status/',
            ], plan)
            self.assertEqual(result, 1)
            execute.assert_not_called()

    def test_explicit_execution_uses_the_displayed_plan(self):
        plan = self.build()
        result, output, execute = self.invoke([
            'netbox', '--execute', '--approve-plan', plan.fingerprint,
            '--accept-unknowns', '--health-url', 'https://host/api/status/',
        ], plan)
        self.assertEqual(result, 0)
        self.assertIn('/backup/pre-upgrade-test', output)
        self.assertIs(execute.call_args.args[2], plan)
        self.assertEqual(execute.call_args.kwargs['fingerprint'], plan.fingerprint)


class UpgradeTuiTests(InterfaceFixture):
    def _mixed_ltree_plan(self, evidence):
        from netbox_ops.upgrade_git import PinnedStage
        from netbox_ops.upgrade_preflight import review_plan_dependencies

        installed = replace(self.installation, version='4.7.3')
        self.context = replace(self.context, installation=installed, tags=('v4.7.3',), redis='5.0')
        (installed.root / 'requirements.txt').write_text('Django==5.2.6\n')
        (installed.root / 'local_requirements.txt').write_text('example-plugin==1.0.0\n')
        plan = self.build('plugins', None, {'example-plugin': '2.0.0'})
        probe = Mock(return_value=evidence)
        reviewed = review_plan_dependencies(
            plan, self.cfg, pin=Mock(return_value=(PinnedStage('4.7.3', 'a' * 40),)), ltree_probe=probe,
            credential_review=lambda plan, *_: plan,
        )
        probe.assert_called_once_with(self.cfg, installed)
        return reviewed

    def _target_model(self):
        from netbox_ops.upgrade_targets import TargetModel

        file = {'packagetype': 'bdist_wheel', 'requires_python': '>=3.12'}
        def fetch(name, version=None):
            self.assertEqual(name, 'example-plugin')
            if version is None:
                return {'releases': {v: [file] for v in ('1.0.0', '2.0.0')}}
            return {'info': {'name': name, 'version': version, 'requires_python': '>=3.12',
                             'requires_dist': ['netbox>=4.4,<4.5']}, 'urls': [file]}
        return TargetModel(self.context, fetcher=fetch, docs_fetcher=lambda *_: None)

    def _dashboard(self, keys=(), dimensions=(24, 100), language='en'):
        from netbox_ops.upgrade_dashboard import UpgradeDashboard, _session_binding

        menu = CursesMenu(FakeScreen(keys, dimensions=dimensions), Translator(language))
        dashboard = UpgradeDashboard(menu)
        dashboard.cfg = self.cfg
        dashboard.model = self._target_model()
        dashboard._binding = _session_binding(menu.config_path, self.installation)
        return dashboard, menu

    def _run_dashboard(self, dashboard, menu):
        from concurrent.futures import Future

        def submit(fn, *args, **kwargs):
            future = Future()
            try:
                future.set_result(fn(*args, **kwargs))
            except Exception as exc:
                future.set_exception(exc)
            return future

        pool = Mock()
        pool.submit.side_effect = submit
        model = dashboard.model
        dashboard.model = None
        with (patch('netbox_ops.upgrade_dashboard.load_config', return_value=self.cfg),
              patch('netbox_ops.upgrade_dashboard.discover_target_context', return_value=self.context),
              patch('netbox_ops.upgrade_dashboard.TargetModel', return_value=model),
              patch('netbox_ops.upgrade_dashboard.ThreadPoolExecutor', return_value=pool),
              patch.object(menu, '_upgrade_job', side_effect=lambda title, worker: worker(Mock()))):
            dashboard.run()
        pool.shutdown.assert_called_once_with(wait=False, cancel_futures=True)

    def test_dashboard_initial_targets_and_compact_table_in_both_languages(self):
        for language in LANGUAGES:
            for dimensions in ((16, 50), (34, 140)):
                with self.subTest(language=language, dimensions=dimensions):
                    dashboard, menu = self._dashboard([10, 27], dimensions, language)
                    self._run_dashboard(dashboard, menu)
                    self.assertEqual(dashboard.model.selection.netbox, '4.4.2')
                    self.assertEqual(dict(dashboard.model.selection.plugins), {'example-plugin': '2.0.0'})
                    self.assertIsNone(dashboard.plan)
                    self.assertFalse(dashboard._enabled('execute'))
                    screen = menu.stdscr
                    frame = screen.frames[-1]
                    header = ' '.join(text for y, _, text, _ in frame if y == 4)
                    self.assertIn(menu.t('ut_group_core'), header)
                    self.assertNotIn(menu.t('ut_col_component'), header)
                    for key in ('current', 'target', 'status'):
                        self.assertIn(menu.t('ut_col_' + key), header)
                    self.assertIn('*4.4.2', ' '.join(text for _, _, text, _ in frame))
                    self.assertNotIn('django', ' '.join(text for _, _, text, _ in frame))
                    self.assertTrue(any(attr == curses.A_REVERSE for _, _, _, attr in frame))
                    self.assertEqual(screen.wait_ms, -1)

    def test_stage_python_finding_and_action_render_in_both_languages(self):
        from netbox_ops.plugin_compatibility import PythonFeasibility
        from netbox_ops.upgrade_targets import StagePythonAssessment

        for language in LANGUAGES:
            for finding, status, witness, style in (
                ('installed', 'supported', '3.12.3', 'success'),
                ('alternative', 'warning', '3.12.4', 'warning'),
                ('disjoint', 'conflict', None, 'failure'),
                ('unknown', 'warning', None, 'warning'),
                ('limit', 'warning', None, 'warning'),
            ):
                with self.subTest(language=language, finding=finding):
                    dashboard, menu = self._dashboard(language=language)
                    model = dashboard.model
                    result = model.evaluate(model.request('suggest'))
                    self.assertTrue(model.accept(result))
                    core, plugin = result.rows
                    stage = StagePythonAssessment(core.target, '3.12.3', PythonFeasibility(finding, witness))
                    overall = replace(result.overall, status=status, python_stages=(stage,))
                    dashboard.snapshot = replace(result, plan_assessment=overall, status=status)
                    message = menu.t('ut_python_stage_' + finding, stage=core.target, installed='3.12.3',
                                     witness=witness)
                    if finding != 'installed':
                        self.assertIn(dashboard._python_stage_line(stage, compact=True),
                                      dashboard._summary_lines(dashboard._rows()))
                    if finding != 'installed':
                        self.assertNotIn((message, style), dashboard._component_lines(core))
                    self.assertEqual(core.assessment.status, 'supported')
                    self.assertIn((message, style), dashboard._overview_lines())
                    if finding != 'installed':
                        next_action = menu.t('ut_python_next_' + finding)
                        self.assertIn((next_action, 'muted'), dashboard._overview_lines())
                    lines, folds, _ = dashboard._report(plugin)
                    self.assertIn(message, str((lines, folds)))
                    if finding != 'installed':
                        self.assertIn((next_action, 'muted'), lines)
                    model.reset()
                    self.assertNotIn(message, str(dashboard._report(dashboard._rows()[1])))
                    self.assertIsNone(dashboard.plan)
                    self.assertFalse(dashboard._enabled('execute'))

    def test_grouped_dashboard_uses_content_width_and_keeps_group_navigation(self):
        from netbox_ops.upgrade_targets import TargetAssessment, TargetRow

        for language in LANGUAGES:
            dashboard, menu = self._dashboard(dimensions=(45, 140), language=language)
            rows = (TargetRow(None, '4.4.0', '4.4.2', TargetAssessment('supported', 'verified')),
                    TargetRow('example-plugin', '1.0.0', '2.0.0',
                              TargetAssessment('warning', 'verified')))
            with patch.object(dashboard, '_rows', return_value=rows):
                dashboard._draw()
                frame = menu.stdscr.frames[-1]
                heading = next(y for y, _, text, _ in frame if text == menu.t('ut_group_plugins'))
                netbox = next(y for y, _, text, _ in frame if text == '  NetBox')
                plugin = next(y for y, _, text, _ in frame if text == '  example-plugin')
                self.assertEqual((heading, plugin), (netbox + 2, netbox + 3))
                counts = next(y for y, _, text, _ in frame if menu.t('ut_counts', count=2, changed=2) in text)
                self.assertEqual(counts, plugin + 2)
                self.assertTrue(any(y == netbox and attr == curses.A_REVERSE and len(text) < 100
                                    for y, _, text, attr in frame))
                self.assertLess(next(y for y, _, text, _ in frame if text == menu.t('ut_operations')), 15)
                menu.stdscr.dimensions = (16, 50)
                dashboard.cursor = 1
                dashboard._draw()
                frame = menu.stdscr.frames[-1]
                self.assertTrue(any(y == 4 and text == menu.t('ut_group_plugins') for y, _, text, _ in frame))
                self.assertTrue(any(text.strip().startswith('example') for _, _, text, _ in frame))
                self.assertEqual(dashboard.cursor, 1)
                self.assertTrue(any(menu.t('ut_operations') in text for _, _, text, _ in frame))

    def test_dashboard_scrolls_many_plugins_without_selecting_group_labels(self):
        from netbox_ops.upgrade_targets import TargetAssessment, TargetRow

        dashboard, menu = self._dashboard(dimensions=(24, 100))
        rows = tuple(TargetRow(None if i == 0 else f'plugin-{i:02}', '1.0.0', '2.0.0',
                               TargetAssessment('unchecked', 'unknown')) for i in range(25))
        with patch.object(dashboard, '_rows', return_value=rows):
            dashboard.cursor = 24
            dashboard._draw()
            frame = menu.stdscr.frames[-1]
            self.assertTrue(any('plugin-24' in text for _, _, text, _ in frame))
            self.assertTrue(any(y == 4 and text == menu.t('ut_group_plugins') for y, _, text, _ in frame))
            dashboard.cursor = 0
            dashboard._draw()
            self.assertEqual(dashboard.scroll, 0)
            self.assertTrue(any(text == '  NetBox' for _, _, text, _ in menu.stdscr.frames[-1]))
            with patch.object(dashboard, '_rows', return_value=rows[:1]):
                dashboard._draw()
                self.assertFalse(any(text == menu.t('ut_group_plugins')
                                     for _, _, text, _ in menu.stdscr.frames[-1]))

    def test_initial_discovery_panel_keeps_unknown_versions_and_disabled_actions(self):
        from concurrent.futures import Future

        for language in LANGUAGES:
            for dimensions in ((16, 50), (34, 140)):
                with self.subTest(language=language, dimensions=dimensions):
                    dashboard, menu = self._dashboard(dimensions=dimensions, language=language)
                    dashboard.model = None
                    pool = Mock()
                    pool.submit.return_value = Future()
                    dashboard._discover(pool, 'suggest')
                    self.assertTrue(dashboard._draw())
                    frame = menu.stdscr.frames[-1]
                    for heading in ('nbo_progress_heading', 'nbo_task_header', 'nbo_result_heading'):
                        self.assertTrue(any(text == menu.t(heading) for _, _, text, _ in frame))
                    self.assertEqual(len(menu._panels), 3)
                    self.assertIn('0/3', ' '.join(text for _, _, text, _ in frame))
                    self.assertEqual(sum(text.strip() == '○' for _, _, text, _ in frame), 3)
                    self.assertFalse(any(text == menu.t('ut_operations') for _, _, text, _ in frame))
                    self.assertNotIn('0/0', ' '.join(text for _, _, text, _ in frame))
                    self.assertEqual(dashboard._rows()[0].current, '?')
                    self.assertEqual(dashboard._rows()[0].target, '?')
                    self.assertFalse(any(dashboard._enabled(action)
                                         for action in ('suggest', 'reset', 'validate', 'refresh', 'execute')))
                    dashboard._discovery_event('inventory', 'done', self.context)
                    dashboard._discovery_event('releases', 'running', None)
                    dashboard._poll(pool)
                    self.assertEqual(dashboard._rows()[0].current, '4.4.0')
                    self.assertEqual(dashboard._rows()[0].target, '?')
                    self.assertEqual(dashboard._rows()[1].component, 'example-plugin')
                    self.assertEqual(dashboard._discovery_states['inventory'], 'done')
                    self.assertEqual(dashboard._discovery_states['releases'], 'running')

    def test_discovery_pulses_only_running_marker(self):
        from concurrent.futures import Future

        for language in LANGUAGES:
            dashboard, menu = self._dashboard(dimensions=(16, 50), language=language)
            menu.colors.update(title=11, pulse_low=21, pulse_high=31, pulse_peak=41)
            dashboard._discovery_screen = 'full'
            dashboard._discovery_states = {'inventory': 'done', 'releases': 'running',
                                           'suggestions': 'pending', 'assessment': 'pending'}
            dashboard.future = Future()
            with patch('netbox_ops.tui.time.monotonic', return_value=1.4):
                dashboard._draw()
            frame = menu.stdscr.frames[-1]
            self.assertEqual([attr for _, _, text, attr in frame if text == '●'], [41])
            dashboard.future = None
            dashboard._discovery_states['releases'] = 'failed'
            dashboard.error = menu.t('upgrade_discovery_error')
            dashboard._draw()
            self.assertFalse(any(text == '●' for _, _, text, _ in menu.stdscr.frames[-1]))

    def test_discovery_omits_not_applicable_and_leaves_pending_status_blank(self):
        for language in LANGUAGES:
            dashboard, menu = self._dashboard(language=language)
            dashboard._discovery_states = {'inventory': 'done', 'releases': 'running',
                                           'suggestions': 'not_applicable', 'assessment': 'pending'}
            for compact in (False, True):
                lines = dashboard._discovery_lines(44 if compact else 100, compact=compact)
                text = ' '.join(line for line, _ in lines)
                self.assertNotIn('N/A', text)
                self.assertNotIn(menu.t('nbo_task_state_pending'), text)
                self.assertNotIn(menu.t('ut_discovery_short_suggestions' if compact
                                       else 'ut_discovery_suggestions'), text)
                self.assertIn(menu.t('ut_discovery_short_assessment' if compact
                                     else 'ut_discovery_assessment'), text)
                self.assertIn(menu.t('nbo_task_state_running'), text)
                self.assertEqual(text.count('○'), 1)
                self.assertEqual(text.count('●'), 2)
            self.assertEqual(dashboard._discovery_states['suggestions'], 'not_applicable')

    def test_failed_inventory_refresh_disables_stale_targets_and_allows_retry(self):
        from concurrent.futures import Future

        dashboard, menu = self._dashboard(dimensions=(16, 50))
        dashboard.plan = self.build()
        dashboard.plan_selection = dashboard.model.selection
        old = dashboard.model
        pool = Mock()
        future = Future()
        pool.submit.return_value = future
        dashboard._discover(pool)
        future.set_exception(UpgradeDiscoveryError('inventory unavailable'))
        dashboard._poll(pool)
        self.assertIs(dashboard.model, old)
        self.assertIsNone(dashboard.plan)
        self.assertFalse(dashboard._inventory_valid)
        self.assertEqual(dashboard._rows()[0].current, '?')
        self.assertEqual(dashboard._discovery_states['inventory'], 'failed')
        self.assertTrue(dashboard._enabled('refresh'))
        self.assertFalse(dashboard._enabled('validate'))
        self.assertFalse(dashboard._enabled('execute'))
        self.assertTrue(dashboard._draw())
        self.assertTrue(any('Cannot verify the NetBox Git checkout.' in text
                            for _, _, text, _ in menu.stdscr.frames[-1]))
        self.assertFalse(dashboard._discovery_can_continue())
        dashboard._discovery_key(10, pool)
        self.assertEqual(dashboard._discovery_screen, 'full')
        self.assertTrue(dashboard._discovery_key(27, pool))
        self.assertFalse(any(text == menu.t('ut_operations')
                             for _, _, text, _ in menu.stdscr.frames[-1]))
        pool.submit.return_value = Future()
        dashboard._discovery_key(curses.KEY_F5, pool)
        self.assertTrue(all(state in ('pending', 'not_applicable')
                            for state in dashboard._discovery_states.values()))

    def test_blocked_dashboard_keeps_targets_and_rejects_stale_approval_until_refresh(self):
        from concurrent.futures import Future

        for language in LANGUAGES:
            with self.subTest(language=language):
                dashboard, menu = self._dashboard(language=language)
                dashboard.model.select(None, '4.4.1')
                dashboard.plan = self.build(target='4.4.1')
                dashboard.plan_selection = dashboard.model.selection
                self.assertTrue(dashboard._enabled('execute'))
                blocked = replace(self.context, cfg=self.cfg, worktree_blockers=(self.blocker,),
                                  postgres=None, redis=None, backup_postgres='16.4', redis_binary='7.2.1')
                pool = Mock()
                pool.submit.return_value = Future()
                dashboard._discover(pool)
                pool.submit.return_value.set_result((self.cfg, blocked, dashboard._binding))
                pool.submit.return_value = Future()
                dashboard._poll(pool)
                self.assertEqual(dashboard.model.selection.netbox, '4.4.1')
                self.assertEqual(dashboard._rows()[0].current, '4.4.0')
                self.assertEqual(dashboard._discovery_states['inventory'], 'review')
                self.assertIsNone(dashboard.plan)
                self.assertFalse(dashboard._enabled('execute'))
                dashboard.future = None
                self.assertFalse(dashboard._enabled('validate'))
                self.assertFalse(dashboard._enabled('ltree'))
                self.assertIn((menu.t('upgrade_worktree_untracked_one'), 'failure'),
                              dashboard._plan_lines())
                self.assertIn(('  ' + self.blocker.paths[0], ''), dashboard._discovery_result_lines(full=True))
                with (patch.object(menu, '_show_lines') as show,
                      patch.object(menu, '_review_plugin_pins') as pins,
                      patch('netbox_ops.upgrade_dashboard.inspect_git_installation') as strict):
                    dashboard._review_plan_pins(pool)
                show.assert_called_once()
                pins.assert_not_called()
                strict.assert_not_called()
                pool.submit.return_value = Future()
                dashboard._discovery_key(curses.KEY_F5, pool)
                pool.submit.return_value.set_result((self.cfg, self.context, dashboard._binding))
                pool.submit.return_value = Future()
                dashboard._poll(pool)
                dashboard.future = None
                self.assertEqual(dashboard.model.selection.netbox, '4.4.1')
                self.assertTrue(dashboard._enabled('validate'))
                self.assertFalse(dashboard._enabled('execute'))

    def test_completed_discovery_returns_to_plan_with_explicit_partial_continue(self):
        from concurrent.futures import Future
        from netbox_ops.upgrade_targets import TargetSnapshot

        dashboard, menu = self._dashboard()
        for partial in (False, True):
            request = dashboard.model.request('assess')
            result = TargetSnapshot(request, request.selection, dashboard._rows(), 'supported', (), partial)
            dashboard._discovery_states = {'inventory': 'done', 'releases': 'done',
                                           'suggestions': 'not_applicable', 'assessment': 'done'}
            dashboard._discovery_screen = 'full'
            dashboard.future = Future()
            dashboard.future.set_result(result)
            dashboard._poll()
            self.assertEqual(bool(dashboard._discovery_states), partial)
            if partial:
                self.assertEqual(dashboard._discovery_screen, 'full')
                self.assertTrue(dashboard._discovery_can_continue())
                dashboard._draw()
                self.assertFalse(any(text == menu.t('ut_operations')
                                     for _, _, text, _ in menu.stdscr.frames[-1]))
                with patch.object(dashboard, '_start') as start, patch.object(dashboard, '_discover') as discover:
                    pool = Mock()
                    dashboard._discovery_key(curses.KEY_F5, pool)
                    start.assert_called_once_with(pool, dashboard._discovery_request)
                    discover.assert_not_called()
                dashboard._discovery_key(10, Mock())
            self.assertIsNone(dashboard._discovery_screen)
            if partial:
                self.assertEqual(dashboard._discovery_states['assessment'], 'partial')
            self.assertTrue(dashboard._draw())
            self.assertFalse(any(text == menu.t('ut_discovery_heading')
                                 for _, _, text, _ in menu.stdscr.frames[-1]))
            if partial:
                self.assertIn((menu.t('ut_discovery_incomplete_retry'), 'warning'),
                              dashboard._overview_lines())
            self.assertFalse(dashboard._enabled('execute'))

    def test_discovery_prepare_projects_only_completed_underlying_work(self):
        dashboard, _ = self._dashboard()
        dashboard._discovery_screen = 'full'
        for suggestion, assessment, expected in (
                ('running', 'pending', 'running'), ('done', 'pending', 'pending'),
                ('review', 'running', 'running'), ('partial', 'review', 'partial'),
                ('failed', 'not_run', 'failed'), ('done', 'not_run', 'not_run'),
                ('partial', 'pending', 'pending'), ('partial', 'not_run', 'not_run'),
                ('done', 'review', 'done'), ('review', 'review', 'done')):
            with self.subTest(suggestion=suggestion, assessment=assessment):
                dashboard._discovery_states = dict(inventory='done', releases='done',
                                                   suggestions=suggestion, assessment=assessment)
                self.assertEqual(dashboard._discovery_tasks(),
                                 [('inventory', 'done'), ('releases', 'done'), ('prepare', expected)])
        dashboard._discovery_states.update(suggestions='not_applicable', assessment='running')
        self.assertEqual(dashboard._discovery_tasks()[-1], ('assessment', 'running'))

    def test_discovery_counts_settled_phases_separately_from_quality(self):
        for language in LANGUAGES:
            dashboard, menu = self._dashboard(language=language)
            dashboard._discovery_screen = 'full'
            for state, count in (('partial', 3), ('done', 3), ('running', 2),
                                 ('failed', 2), ('not_run', 2), ('pending', 2)):
                with self.subTest(language=language, state=state):
                    dashboard._discovery_states = dict(inventory='review', releases='done',
                                                       suggestions='done', assessment=state)
                    dashboard._draw()
                    frame = [text for _, _, text, _ in menu.stdscr.frames[-1]]
                    self.assertTrue(any(f'{count}/3' in text for text in frame))
                    # The inventory still needs review even when preparation finishes cleanly.
                    self.assertEqual(menu.t('ut_finished_partial') in frame, count == 3)

    def test_cancelled_discovery_never_counts_unfinished_work(self):
        from concurrent.futures import Future

        dashboard, menu = self._dashboard()
        dashboard._discovery_screen = 'full'
        dashboard._discovery_states = dict(inventory='done', releases='done',
                                           suggestions='partial', assessment='running')
        dashboard.future = Future()
        dashboard.future.cancel()
        dashboard._poll()
        dashboard._draw()
        frame = [text for _, _, text, _ in menu.stdscr.frames[-1]]
        self.assertIn(('prepare', 'not_run'), dashboard._discovery_tasks())
        self.assertTrue(any('2/3' in text for text in frame))
        self.assertNotIn(menu.t('ut_finished_partial'), frame)
        self.assertFalse(dashboard._discovery_can_continue())

    def test_grouped_reports_keep_sections_and_wrapped_children_distinct(self):
        for language in LANGUAGES:
            _, menu = self._dashboard(language=language)
            title = menu.t('ut_required_actions')
            detail = '  "netbox/netbox/configuration.py.bak-pre-docflow-long-example"'
            lines = [(menu.t('ut_plan'), 'section'), ('Plan: Blocked', 'failure'),
                     (title, 'section'), ('• PostgreSQL', ''), (detail, 'warning')]
            for width in (42, 112):
                wrapped = menu._wrap_report_lines(lines, width)
                self.assertEqual(wrapped[:5], [(lines[0][0], 'section'), ('  Plan: Blocked', 'failure'),
                                              ('', ''), (title, 'section'), ('  • PostgreSQL', '')])
                self.assertTrue(all(len(line) <= width for line, _ in wrapped))
                self.assertTrue(all(line.startswith('    ') and style == 'warning'
                                    for line, style in wrapped[5:]))
                self.assertEqual(''.join(line.strip() for line, _ in wrapped[5:]), detail.strip())

    def test_local_observations_keep_unverified_scope_in_dashboard_and_reports(self):
        from netbox_ops.upgrade_runtime import LtreeEvidence, LtreeObservation
        from netbox_ops.upgrade_targets import ReleaseAvailability

        for language in LANGUAGES:
            dashboard, menu = self._dashboard(language=language)
            context = replace(self.context, cfg=self.cfg, worktree_blockers=(self.blocker,),
                              postgres=None, redis=None, backup_postgres='16.16', redis_binary='6.2.24',
                              tags=('v4.7.7', *self.context.tags))
            model = dashboard.model = dashboard.model.refreshed(context)
            model.select(None, '4.7.7')
            local = LtreeObservation('Local backup database: ltree files unavailable.', 'backup_ltree_missing')
            with patch('netbox_ops.upgrade_targets.observe_backup_ltree',
                       return_value=LtreeEvidence('unknown', (local,))) as probe:
                snapshot = model.evaluate(model.request('assess'))
                release = ReleaseAvailability('example-plugin', '1.0', None, 'unavailable', ('HTTP 404',))
                dashboard.snapshot = replace(snapshot, warnings=('HTTP 404',), releases=(release,))
                core = dashboard._rows()[0]
                panel = str(dashboard._compact_component_lines(core, 70))
                self.assertEqual(panel.count(menu.t('ut_col_status')), 2)
                self.assertIn(menu.t('ut_connection_warning'), panel)
                self.assertIn(menu.t('ut_binary'), panel)
                self.assertNotIn('backup', panel.lower())
                self.assertFalse(dashboard._enabled('review'))
                self.assertEqual(dashboard._readiness(), (menu.t('upgrade_status_blocked'), 'failure'))
                self.assertFalse(dashboard._enabled('validate'))
                self.assertFalse(dashboard._enabled('execute'))
                discovery = dashboard._discovery_result_lines(width=114)
                self.assertEqual(discovery[0], (menu.t('upgrade_worktree_untracked_one'), 'failure'))
                self.assertLess(discovery.index((menu.t('ut_local_heading'), 'section')),
                                discovery.index((menu.t('ut_coverage'), 'section')))
                self.assertEqual(discovery.count((menu.t('ut_local_scope'), 'warning')), 1)
                self.assertIn((menu.t('upgrade_worktree_refresh'), ''), discovery)
                self.assertNotIn('F5', str(dashboard._discovery_result_lines(full=True)))
                for row in dashboard._rows():
                    lines, folds, focus = dashboard._report(row)
                    texts = [text for text, _ in lines]
                    self.assertLess(texts.index(menu.t('ut_available')), texts.index(menu.t('ut_issues')))
                    self.assertIn(menu.t('upgrade_worktree_untracked_action'), texts)
                    self.assertIn(self.blocker.paths[0], str(lines))
                    self.assertIn(menu.t('ut_technical_git'), str(folds[focus]))
                    self.assertIn(menu.t('ut_local_missing'), texts)
                    self.assertNotIn('F5', str(lines))
                    self.assertNotIn('HTTP 404', texts)
                    self.assertIn('HTTP 404', str(folds))
                    technical = folds[texts.index('NetBox')]
                    self.assertIn(menu.t('ut_source_limits'), str(technical))
                    self.assertIn(menu.t('ut_local_scope'), str(technical))
                    self.assertEqual(str(technical).count(menu.t('upgrade_msg_backup_ltree_missing')), 1)
                    self.assertNotIn('backup', str(technical).lower())
                    for value, required in (('16.16', '>= 15.0'), ('6.2.24', '>= 6.0')):
                        for group in (technical, dashboard._compact_component_lines(core, 70)):
                            matches = [text for text, style in group if value in text and style == 'check_ok']
                            self.assertEqual(len(matches), 1)
                            self.assertIn(required, matches[0])
                            self.assertIn('● OK', matches[0])
                    self.assertIn(menu.t('ut_match_blocked'), str(technical))
                    self.assertNotIn('?; >=', str(technical))
                self.assertEqual(model.selection, snapshot.selection)
                self.assertFalse(dashboard._enabled('execute'))
                probe.assert_called_once()

    def test_report_keeps_catalogue_errors_with_each_affected_component(self):
        from netbox_ops.upgrade_targets import ReleaseAvailability

        for language in LANGUAGES:
            dashboard, menu = self._dashboard(language=language)
            snapshot = dashboard.model.evaluate(dashboard.model.request('assess'))
            releases = tuple(ReleaseAvailability(name, '1.0', None, 'unavailable', ('HTTP 404',))
                             for name in ('one-plugin', 'two-plugin'))
            dashboard.snapshot = replace(snapshot, warnings=('HTTP 404',), releases=releases)
            report, folds, focus = dashboard._report(dashboard._rows()[0])
            self.assertIn((menu.t('ut_discovery_incomplete_retry'), 'warning'), report)
            for lines in (folds[focus], dashboard._discovery_result_lines(full=True)):
                parents = [lines[i - 1][0] for i, (text, _) in enumerate(lines) if text.strip() == 'HTTP 404']
                self.assertEqual(len(parents), 2)
                for parent, release in zip(parents, releases):
                    self.assertIn(release.component, parent)

    def test_discovery_availability_details_and_scroll(self):
        from netbox_ops.upgrade_targets import ReleaseAvailability

        for language in LANGUAGES:
            dashboard, menu = self._dashboard(dimensions=(16, 50), language=language)
            model = dashboard.model
            result = model.evaluate(model.request('suggest'))
            result = replace(result, releases=(
                ReleaseAvailability(None, '4.4.0', '4.4.2', 'checked'),
                ReleaseAvailability('demo-plugin', '1.0.0', '3.0.0', 'partial'),
                ReleaseAvailability('other-plugin', 'custom', None, 'uncomparable'),
            ))
            self.assertTrue(model.accept(result))
            dashboard.snapshot = result
            dashboard._discovery_screen = 'full'
            dashboard._discovery_states = dict(inventory='done', releases='done',
                                               suggestions='done', assessment='review')
            self.assertTrue(dashboard._discovery_can_continue())
            self.assertTrue(dashboard._draw())
            self.assertTrue(any('3/3' in text for _, _, text, _ in menu.stdscr.frames[-1]))
            lines = dashboard._discovery_result_lines()
            self.assertTrue(any('demo-plugin: 1.0.0 → 3.0.0' in line and style == ''
                                for line, style in lines))
            self.assertIn((menu.t('ut_release_count_observed', count=2), ''), lines)
            self.assertLess(lines.index((menu.t('ut_release_partial'), 'warning')),
                            lines.index((menu.t('ut_release_count_observed', count=2), '')))
            self.assertEqual(dashboard._discovery_result_limit, 0)
            footer = ' '.join(text for y, _, text, _ in menu.stdscr.frames[-1] if y == 15)
            self.assertEqual(footer, menu.t('ut_key_continue'))
            with patch.object(menu, '_show_lines') as show:
                dashboard._discovery_key(ord('d'), Mock())
                show.assert_not_called()
            dashboard._discovery_key(10, Mock())
            details = str(dashboard._report(dashboard._rows()[0])[1])
            self.assertIn('demo-plugin', details)
            self.assertIn(menu.t('ut_release_uncomparable'), details)
            self.assertIn(menu.t('ut_release_sources'), details)
            dashboard._discovery_key(10, Mock())
            self.assertIs(dashboard.snapshot, result)
            self.assertIsNone(dashboard._discovery_screen)
            self.assertFalse(dashboard._enabled('execute'))

    def test_discovery_complete_results_use_neutral_data_and_common_ok(self):
        from netbox_ops.upgrade_targets import ReleaseAvailability

        for language in LANGUAGES:
            dashboard, menu = self._dashboard(dimensions=(45, 160), language=language)
            model = dashboard.model
            result = model.evaluate(model.request('suggest'))
            long_name = 'netboxlabs-netbox-custom-objects'
            result = replace(result, releases=(
                ReleaseAvailability(None, '4.4.0', '4.4.2', 'checked'),
                ReleaseAvailability(long_name, '0.7.0', '1.0.1', 'checked'),
            ))
            self.assertTrue(model.accept(result))
            dashboard.snapshot = result
            dashboard._discovery_screen = 'full'
            dashboard._discovery_states = dict(inventory='done', releases='done',
                                               suggestions='done', assessment='done')
            menu.colors.update(text=40, title=50, success=60)
            wide = dashboard._discovery_result_lines(width=154)
            self.assertIn((menu.t('ut_release_count', count=2), ''), wide)
            self.assertIn((f'{long_name}  0.7.0 → 1.0.1', ''), wide)
            narrow = dashboard._discovery_result_lines(width=44)
            self.assertIn((long_name, ''), narrow)
            self.assertIn(('  0.7.0 → 1.0.1', ''), narrow)
            same_versions = ReleaseAvailability('another-long-plugin-name-for-layout', '0.7.0', '1.0.1', 'checked')
            dashboard.snapshot = replace(result, releases=(*result.releases, same_versions))
            narrow = dashboard._discovery_result_lines(width=44)
            self.assertEqual(narrow.count(('  0.7.0 → 1.0.1', '')), 2)
            dashboard.snapshot = result
            self.assertTrue(dashboard._draw())
            frame = menu.stdscr.frames[-1]
            self.assertEqual(sum(menu.t('nbo_task_state_done') in text and attr == 60
                                 for _, _, text, attr in frame), 3)
            self.assertFalse(any(long_name in text for _, _, text, _ in frame))
            self.assertIn(long_name, str(dashboard._report(dashboard._rows()[0])[1]))
            dashboard.snapshot = replace(result, releases=result.releases[:1])
            self.assertIn((menu.t('ut_release_count_one', count=1), ''),
                          dashboard._discovery_result_lines())

    def test_picker_scrolls_continuous_catalogue_and_keeps_status_colors(self):
        from concurrent.futures import Future
        from netbox_ops.upgrade_targets import TargetModel

        for language in LANGUAGES:
            for dimensions in ((16, 50), (34, 140)):
                with self.subTest(language=language, dimensions=dimensions):
                    dashboard, menu = self._dashboard(
                        [curses.KEY_END, curses.KEY_HOME, curses.KEY_NPAGE, 27],
                        dimensions, language)
                    model = dashboard.model
                    context = replace(self.context, tags=tuple(f'v4.4.{n}' for n in range(32)))
                    dashboard.model = TargetModel(context, fetcher=model._fetcher,
                                                  docs_fetcher=model._docs_fetcher)
                    menu.colors.update(selected=101, warning=102, failure=103, muted=104, title=105)

                    def submit(fn, *args, **kwargs):
                        future = Future()
                        future.set_result(fn(*args, **kwargs))
                        return future

                    pool = Mock()
                    pool.submit.side_effect = submit
                    self.assertIsNone(dashboard._picker(None, pool))
                    frames = menu.stdscr.frames
                    self.assertTrue(any('32/32' in text for frame in frames for _, _, text, _ in frame))
                    self.assertTrue(any('4.4.31' in text for frame in frames for _, _, text, _ in frame))
                    self.assertTrue(any('4.4.1' == text.strip() for frame in frames for _, _, text, _ in frame))
                    self.assertTrue(any(menu.t('ut_keep_installed_short') in text
                                        or menu.t('ut_keep_installed') in text
                                        for frame in frames for _, _, text, _ in frame))
                    self.assertTrue(any(y == dimensions[0] - 1 and text == 'F5' and attr == 105
                                        for frame in frames for y, _, text, attr in frame))
                    self.assertTrue(all(len(text) < dimensions[1] - 10
                                        for frame in frames for _, _, text, attr in frame if attr == 101))
                    self.assertGreaterEqual(pool.submit.call_count, 3)

    def test_contextual_footer_uses_active_controls_in_both_sizes_and_languages(self):
        from concurrent.futures import Future

        for language in LANGUAGES:
            for dimensions in ((16, 50), (45, 160)):
                with self.subTest(language=language, dimensions=dimensions):
                    dashboard, menu = self._dashboard(dimensions=dimensions, language=language)
                    t = menu.t

                    def footer():
                        frame = menu.stdscr.frames[-1]
                        return ' '.join(text for y, _, text, _ in frame if y == dimensions[0] - 1).split()

                    dashboard._draw()
                    self.assertTrue({'D', 'P', 'F5', 'Enter'} <= set(footer()))
                    self.assertNotIn('E', footer())
                    dashboard.future = Future()
                    dashboard._draw()
                    self.assertFalse({'D', 'E', 'P', 'F5', 'Enter'} & set(footer()))
                    dashboard.future = None
                    dashboard.actions_focused = True
                    dashboard.action = dashboard._actions().index('review')
                    dashboard.model.reset()
                    dashboard._draw()
                    self.assertNotIn('Enter', footer())

                    rows = dashboard._rows()
                    arguments = (t('ut_picker', component='NetBox'), [rows[0]], 0, 0,
                                 None, None, None, True, ())
                    dashboard._draw_picker(*arguments, refresh=False)
                    self.assertIn('D', footer())
                    self.assertNotIn('E', footer())
                    self.assertNotIn('F5', footer())
                    dashboard._draw_picker(*arguments, details=False)
                    self.assertFalse({'D', 'E', 'Enter'} & set(footer()))
                    self.assertIn('F5', footer())
                    dashboard._draw_picker(*arguments, leaving=True)
                    self.assertEqual(' '.join(footer()), t('ut_picker_returning'))

    def test_ltree_credential_diagnostics_retain_specific_safe_context_in_both_languages(self):
        from netbox_ops.upgrade_messages import UpgradeMessage, diagnostic_prefix, render_upgrade_message
        from netbox_ops.upgrade_targets import TargetEvidence

        context = UpgradeMessage('{name} / {context}', 'probe_context', name='netbox',
                                 context=UpgradeMessage('migration', 'probe_migration'))
        for language in LANGUAGES:
            dashboard, menu = self._dashboard(language=language)
            for message in (
                    UpgradeMessage('required environment variable missing: {variable}',
                                   'probe_missing_variable', variable='NETBOX_DB_PASSWORD'),
                    UpgradeMessage('database authentication failed', 'probe_authentication')):
                detail = diagnostic_prefix(context, message)
                item = TargetEvidence('PostgreSQL ltree', detail, 'blocks', 'ltree_diagnostic', '4.7.3')
                for include_source in (True, False):
                    with self.subTest(language=language, key=message.key, source=include_source):
                        lines = dashboard._finding_lines(SimpleNamespace(target='4.7.3'), item,
                                                         include_source=include_source)
                        self.assertEqual(lines, [(render_upgrade_message(detail, menu.t), 'failure')])
                        if message.key == 'probe_missing_variable':
                            self.assertIn('NETBOX_DB_PASSWORD', lines[0][0])

    def test_details_links_keep_the_complete_destination_and_skip_plain_terminals(self):
        from netbox_ops.upgrade_dashboard import _draw_links
        from netbox_ops.upgrade_ui import DATABASE_UPGRADE_GUIDE

        links = [(3, 11, 'https://netboxlabs.com', DATABASE_UPGRADE_GUIDE)]
        with patch('sys.stdout') as output, patch.dict(os.environ, {'TERM': 'dumb'}):
            output.isatty.return_value = True
            _draw_links(links)
            output.write.assert_not_called()
            os.environ['TERM'] = 'xterm-256color'
            _draw_links(links)
            data = output.write.call_args.args[0]
            self.assertIn('\x1b]8;;' + DATABASE_UPGRADE_GUIDE + '\x1b\\https://netboxlabs.com\x1b]8;;\x1b\\', data)

    def test_arrow_only_details_scroll_and_return_with_full_links(self):
        from netbox_ops.upgrade_ui import DATABASE_UPGRADE_GUIDE
        from netbox_ops.upgrade_dashboard import _documentation_url

        for language in LANGUAGES:
            for size in ((16, 50), (36, 140)):
                keys = [curses.KEY_DOWN, curses.KEY_RIGHT] + [curses.KEY_DOWN] * 41 + [curses.KEY_LEFT] * 3
                dashboard, menu = self._dashboard(keys, dimensions=size, language=language)
                evidence = [(str(i), '') for i in range(40)] + [(DATABASE_UPGRADE_GUIDE, 'muted')]
                with patch('netbox_ops.upgrade_dashboard._draw_links') as draw:
                    dashboard._show_details([('First', ''), ('Second', '')], {0: [], 1: evidence}, 0)
                frames = menu.stdscr.frames
                self.assertIn(menu.t('ut_details_arrows'), str(frames[0]))
                self.assertIn('39', str(frames[-3]))
                self.assertIn('[-]', str(frames[-2]))
                self.assertIn('[+]', str(frames[-1]))
                self.assertTrue(any(link[-1] == DATABASE_UPGRADE_GUIDE
                                    for call in draw.call_args_list for link in call.args[0]))
        self.assertIsNone(_documentation_url('https://example.invalid'))
        self.assertIsNone(_documentation_url(DATABASE_UPGRADE_GUIDE + '\x1b[2J'))

    def test_preliminary_ltree_issue_groups_probe_failure_with_service_observation(self):
        from netbox_ops.upgrade_messages import UpgradeMessage, diagnostic_prefix

        for language in LANGUAGES:
            dashboard, menu = self._dashboard(language=language)
            model = dashboard.model
            model.context = replace(model.context, tags=('v4.7.3', 'v4.4.0'), cfg=self.cfg, postgres='16.16')
            model.netbox_versions = ('4.7.3',)
            model.select(None, '4.7.3')
            context = UpgradeMessage('{name} / {context}', 'probe_context', name='netbox',
                                     context=UpgradeMessage('migration', 'probe_migration'))
            detail = diagnostic_prefix(context, UpgradeMessage('read-only database probe failed',
                                                               'probe_database_failed'))
            observation = LtreeObservation('{prefix}: {message}', 'prefix', prefix='netbox / service',
                                           message='installed=True, usable=True', service_usable=True)
            model._ltree_probe = Mock(return_value=LtreeEvidence('unknown', (observation, detail)))
            dashboard.snapshot = model.evaluate(model.request())
            self.assertTrue(model.accept(dashboard.snapshot))
            groups = dashboard._issue_groups(dashboard._rows(), dashboard.snapshot, [])
            self.assertFalse(any('installed=True' in title for (title, _), _, _ in groups))
            group, = [group for group in groups if group[0][0] == menu.t('ut_ltree_migration_probe_short')]
            self.assertFalse(group[1])
            self.assertIn((menu.t('ut_ltree_service_confirmed'), 'muted'), group[2])
            self.assertIn((str(observation), 'muted'), group[2])
            self.assertNotIn('verify-database-permissions', str(group))
            missing = UpgradeMessage('Migration environment is missing {variable}', 'probe_unsupported_variable',
                                     variable='NETBOX_DB_HOST')
            model._ltree_evidence = None
            model._ltree_probe.return_value = LtreeEvidence('unknown', (observation, diagnostic_prefix(context, missing)))
            model._invalidate()
            dashboard.snapshot = model.evaluate(model.request())
            self.assertTrue(model.accept(dashboard.snapshot))
            lines, folds, _ = dashboard._report(dashboard._rows()[0])
            index, = [i for i, (line, _) in enumerate(lines) if 'NETBOX_DB_HOST' in line]
            self.assertNotIn(menu.t('ut_ltree_service_confirmed'), str(lines))
            self.assertIn(menu.t('ut_ltree_service_confirmed'), str(folds[index]))
            self.assertNotIn(lines[index][0], str(folds[index]))


    def test_missing_ltree_summary_uses_one_failure_and_keeps_context(self):
        from netbox_ops.upgrade_runtime import LtreeEvidence, LtreeObservation

        for language in LANGUAGES:
            dashboard, menu = self._dashboard(dimensions=(16, 50), language=language)
            model = dashboard.model
            model.context = replace(model.context, tags=('v4.7.3', 'v4.4.0'), cfg=self.cfg, postgres='16.16')
            model.netbox_versions = ('4.7.3',)
            model.select(None, '4.7.3')
            observations = tuple(LtreeObservation('{prefix}: {message}', 'prefix', prefix=name,
                                                   message='installed=False')
                                 for name in ('service 1', 'migration 1', 'service 2', 'migration 2'))
            model._ltree_probe = Mock(return_value=LtreeEvidence(
                'missing', observations, server_version_num=160016))
            dashboard.snapshot = model.evaluate(model.request())
            self.assertTrue(model.accept(dashboard.snapshot))
            dashboard._discovery_screen = 'full'
            dashboard._discovery_states = dict.fromkeys(('inventory', 'releases', 'suggestions', 'assessment'), 'done')
            dashboard._discovery_states['assessment'] = 'review'
            self.assertFalse(dashboard._discovery_can_retry())
            self.assertNotIn('ltree', str(dashboard._discovery_result_lines(full=True)))
            dashboard._discovery_key(10, Mock())
            core = dashboard._rows()[0]
            full = dashboard._component_lines(core)
            blockers = [(line, style) for line, style in full if 'ltree.control' in line and style == 'failure']
            self.assertEqual(len(blockers), 1)
            text, style = blockers[0]
            self.assertIn('16.16', text)
            self.assertIn(menu.t('ut_ltree_after_repair'), text)
            self.assertIn(menu.t('ut_ltree_provider_hint'), text)
            self.assertEqual(sum('installed=False' in line and style == 'muted' for line, style in full), 4)
            model._ltree_probe.assert_called_once()
            for version_num in (None, 150001):
                with self.subTest(version=version_num):
                    core, *others = dashboard.snapshot.rows
                    ltree = replace(core.assessment.ltree, server_version_num=version_num)
                    row = replace(core, assessment=replace(core.assessment, ltree=ltree))
                    dashboard.snapshot = replace(dashboard.snapshot, rows=(row, *others))
                    lines = dashboard._component_lines(row)
                    self.assertTrue(any(menu.t('ut_ltree_provider_fallback') in line and style == 'failure'
                                        for line, style in lines))
                    self.assertNotIn('postgresql16-contrib', str(lines))

    def test_menu_roundtrip_reuses_only_quiescent_preliminary_state(self):
        from concurrent.futures import Future
        from netbox_ops.upgrade_dashboard import UpgradeDashboard

        initial, menu = self._dashboard()
        model = initial.model
        model.context = replace(model.context, cfg=self.cfg)
        observed = Mock(wraps=model.evaluate)
        model.evaluate = observed

        def submit(fn, *args, **kwargs):
            result = Future()
            result.set_result(fn(*args, **kwargs))
            return result

        with (patch('netbox_ops.upgrade_dashboard.load_config', return_value=self.cfg) as config,
              patch('netbox_ops.upgrade_dashboard.discover_target_context', return_value=model.context) as discovery,
              patch('netbox_ops.upgrade_dashboard.TargetModel', return_value=model),
              patch('netbox_ops.upgrade_dashboard.ThreadPoolExecutor', return_value=Mock(submit=submit))):
            for attempt in range(3):
                menu.stdscr.getch = Mock(return_value=27)
                dashboard = UpgradeDashboard(menu)
                dashboard.run()
                self.assertIsNone(dashboard.plan)
                self.assertFalse(dashboard._enabled('execute'))
                self.assertIs(menu._upgrade_session.model, model)
                if attempt == 0:
                    first_snapshot = menu._upgrade_session.snapshot
                else:
                    self.assertIs(menu._upgrade_session.snapshot, first_snapshot)
            discovery.assert_called_once()
            config.assert_called_once()
            observed.assert_called_once()
            state = menu._upgrade_session
            restored = UpgradeDashboard(menu)
            restored._restore_session(state)
            restored.plan = self.build(*restored.model.selection.plan_arguments(restored.model.installed))
            restored.plan_selection = restored.model.selection
            self.assertTrue(restored._enabled('execute'))
            fresh = UpgradeDashboard(menu)
            fresh._restore_session(restored._save_session())
            self.assertFalse(fresh._enabled('execute'))
            self.assertTrue(fresh._enabled('validate'))
            self.assertIs(fresh.snapshot, first_snapshot)
            previous_path = menu.config_path
            menu.config_path = previous_path.with_name('different-fixture.json')
            fresh = UpgradeDashboard(menu)
            fresh._restore_session(state)
            self.assertTrue(fresh._stale)
            self.assertIsNone(fresh._intent)
            menu.config_path = previous_path
            menu._invalidate_upgrade_session()
            menu._upgrade_menu()
            self.assertTrue(menu._upgrade_session.stale)
            self.assertIsNone(menu._upgrade_session.snapshot)
            discovery.assert_called_once()

    def test_pending_discovery_is_not_reused_or_overlapped(self):
        from concurrent.futures import Future
        from netbox_ops.upgrade_dashboard import UpgradeDashboard

        _, menu = self._dashboard()
        pending = Future()
        pending.set_running_or_notify_cancel()
        pool = Mock()
        pool.submit.return_value = pending
        with patch('netbox_ops.upgrade_dashboard.ThreadPoolExecutor', return_value=pool):
            menu.stdscr.getch = Mock(return_value=27)
            first = UpgradeDashboard(menu)
            first.run()
            self.assertTrue(first.cancel.is_set())
            self.assertTrue(menu._upgrade_session.interrupted)
            self.assertIsNone(menu._upgrade_session.model)
            self.assertIs(menu._upgrade_worker, pending)
            menu.stdscr.getch = Mock(side_effect=[curses.KEY_F5, 27])
            menu._upgrade_menu()
            pool.submit.assert_called_once()
            pending.set_result((None, self.context))
            menu.stdscr.getch = Mock(return_value=27)
            menu._upgrade_menu()
            self.assertIsNone(menu._upgrade_worker)
            self.assertIsNone(menu._upgrade_session.snapshot)
            pool.submit.assert_called_once()

    def test_discovery_rejects_changed_or_unverifiable_results_before_assessment(self):
        from netbox_ops.upgrade_dashboard import UpgradeDashboard

        for transition in ('config before observation', 'config after observation',
                           'checkout after observation', 'missing checkout'):
            with self.subTest(transition=transition):
                _, menu = self._dashboard()
                with tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary).resolve()
                    config = root / 'config.json'
                    config.write_text('fixture')
                    checkout = root / 'netbox'
                    checkout.mkdir()
                    python = checkout / 'python'
                    python.touch()
                    menu.config_path = config
                    installation = replace(self.installation, root=checkout, python=python)
                    context = replace(self.context, installation=installation)

                    def discover(_cfg, *, progress, cancelled):
                        if transition == 'config before observation':
                            config.write_text('changed config')
                        if transition == 'missing checkout':
                            python.unlink()
                            checkout.rmdir()
                        progress('inventory', 'done', context)
                        if transition == 'config after observation':
                            config.write_text('changed config')
                        if transition == 'checkout after observation':
                            (checkout / 'new-file').touch()
                        return context

                    dashboard = UpgradeDashboard(menu)
                    with (patch('netbox_ops.upgrade_dashboard.load_config', return_value=self.cfg),
                          patch('netbox_ops.upgrade_dashboard.discover_target_context', side_effect=discover),
                          patch('netbox_ops.upgrade_dashboard.TargetModel') as create,
                          ThreadPoolExecutor(max_workers=1) as pool):
                        dashboard._discover(pool, 'suggest')
                        dashboard.future.result()
                        dashboard._poll(pool)
                    create.assert_not_called()
                    self.assertIsNone(dashboard.model)
                    self.assertIsNone(dashboard.snapshot)
                    self.assertTrue(dashboard._enabled('refresh'))
                    self.assertFalse(dashboard._enabled('validate'))
                    self.assertFalse(dashboard._enabled('execute'))

    def test_stale_and_cancelled_intent_is_only_remapped_on_same_binding(self):
        from concurrent.futures import Future
        from netbox_ops.upgrade_dashboard import UpgradeDashboard, _session_binding
        from netbox_ops.upgrade_targets import TargetModel

        cases = ('same binding mutation', 'same binding cancel', 'changed while away',
                 'changed before explicit rediscovery', 'different installation')
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temporary:
                initial, menu = self._dashboard()
                template = initial.model
                menu.config_path = Path(temporary).resolve() / 'config.json'
                menu.config_path.write_text('initial')
                initial._binding = _session_binding(menu.config_path, self.installation)
                initial.model.select(None, '4.4.1')
                if case != 'same binding mutation':
                    initial.future = Future()
                    initial.future.set_running_or_notify_cancel()
                else:
                    menu._invalidate_upgrade_session()
                state = initial._save_session()
                self.assertTrue(state.stale)
                self.assertEqual(state.intent.netbox, '4.4.1')
                self.assertIsNotNone(state.binding)
                if initial.future:
                    initial.future.set_result(None)
                    menu._upgrade_worker = None
                if case == 'changed while away':
                    menu.config_path.write_text('new config while away')
                dashboard = UpgradeDashboard(menu)
                dashboard._restore_session(state)
                self.assertFalse(dashboard._enabled('validate'))
                self.assertFalse(dashboard._enabled('execute'))
                if case == 'changed while away':
                    self.assertIsNone(dashboard._intent)
                if case == 'changed before explicit rediscovery':
                    menu.config_path.write_text('new config after re-entry')

                context = self.context
                if case == 'different installation':
                    different = Path(temporary).resolve() / 'other'
                    different.mkdir()
                    interpreter = different / 'python'
                    interpreter.touch()
                    context = replace(context, installation=replace(
                        context.installation, root=different, python=interpreter))

                def create(ctx, **kwargs):
                    return TargetModel(ctx, fetcher=template._fetcher, docs_fetcher=template._docs_fetcher, **kwargs)

                with (patch('netbox_ops.upgrade_dashboard.load_config', return_value=self.cfg),
                      patch('netbox_ops.upgrade_dashboard.discover_target_context', return_value=context),
                      patch('netbox_ops.upgrade_dashboard.TargetModel', side_effect=create) as factory,
                      ThreadPoolExecutor(max_workers=1) as pool):
                    dashboard._discover(pool)
                    dashboard.future.result()
                    dashboard._poll(pool)
                    if case == 'different installation':
                        factory.assert_not_called()
                        self.assertTrue(dashboard._stale)
                        self.assertIsNone(dashboard._intent)
                        dashboard._discover(pool)
                        dashboard.future.result()
                        dashboard._poll(pool)
                    if dashboard.future is not None:
                        dashboard.future.result()
                        dashboard._poll(pool)
                expected = '4.4.1' if case.startswith('same binding') else '4.4.2'
                self.assertEqual(dashboard.model.selection.netbox, expected)
                self.assertFalse(dashboard._enabled('execute'))

    def test_picker_renders_runtime_bounds_before_provenance(self):
        from netbox_ops.plugin_compatibility import CompatibilityEvidence
        from netbox_ops.upgrade_messages import UpgradeMessage
        from netbox_ops.upgrade_targets import TargetAssessment, TargetRow

        unbounded = UpgradeMessage('unbounded', 'range_unbounded')
        for language in LANGUAGES:
            for dimensions in ((16, 50), (45, 160)):
                for minimum, maximum, key in (
                    ('4.5.0', unbounded, 'minimum'), (unbounded, '4.4.1', 'maximum'),
                    ('4.5.0', '4.7.0', 'range'),
                ):
                    with self.subTest(language=language, dimensions=dimensions, key=key):
                        dashboard, menu = self._dashboard(dimensions=dimensions, language=language)
                        message = UpgradeMessage(
                            'Runtime constraint for {netbox_version}: {minimum} to {maximum}',
                            'netbox_runtime_conflict', netbox_version='4.4.2', minimum=minimum, maximum=maximum)
                        source = 'https://example.invalid/release'
                        assessment = TargetAssessment('conflict', 'verified', (
                            CompatibilityEvidence(source, message, 'blocks'),
                            CompatibilityEvidence('Release', 'Separate synthetic warning', 'warns'),
                            CompatibilityEvidence('Metadata', 'Independent unknown', 'unknown'),
                        ))
                        row = TargetRow('example-plugin', '1.0.0', '3.0.0', assessment)
                        dashboard._draw_picker('Plugin', [row], 0, 0, None, None, None, False, ())
                        frame = ' '.join(text for _, _, text, _ in menu.stdscr.frames[-1])
                        expected = menu.t('ut_picker_netbox_' + key, netbox_version='4.4.2',
                                          minimum=minimum, maximum=maximum)
                        self.assertIn(expected, frame)
                        self.assertNotIn(source, frame)
                        self.assertIn(menu.t('ut_note_netbox_range'), frame)
                        full = str(dashboard._component_lines(row, picker=True))
                        self.assertIn(source, full)
                        self.assertIn('Separate synthetic warning', full)
                        self.assertIn('Independent unknown', full)

    def test_picker_notes_prioritize_real_blocking_reason(self):
        from netbox_ops.plugin_compatibility import CompatibilityEvidence
        from netbox_ops.upgrade_targets import TargetAssessment, TargetRow

        dashboard, _ = self._dashboard()
        assessment = TargetAssessment('conflict', 'verified', (
            CompatibilityEvidence('PyPI', 'metadata missing', 'unknown'),
            CompatibilityEvidence('Python', 'requires >=3.14', 'blocks'),
        ))
        row = TargetRow(None, '4.4.0', '4.4.2', assessment)
        notes = dashboard._picker_notes(row, '4.4.2', None, '4.4.2')
        self.assertTrue(notes.startswith(dashboard.t('ut_note_runtime_blocks', name='Python')))
        self.assertIn(dashboard.t('ut_note_reason_unknown'), notes)
        self.assertNotIn('requires >=3.14', notes)
        self.assertIn('requires >=3.14', str(dashboard._picker_detail_lines(row)))
        self.assertIn('metadata missing', str(dashboard._picker_detail_lines(row)))
        self.assertIn(dashboard.t('ut_note_latest'), notes)

    def test_pickers_continue_same_window_and_confirm_the_focused_version(self):
        from concurrent.futures import Future
        from netbox_ops.upgrade_targets import TargetModel

        for component, version in ((None, '4.4.1'), ('example-plugin', '2.0.0')):
            with self.subTest(component=component):
                dashboard, menu = self._dashboard([-1, curses.KEY_END, -1, 10])
                template = dashboard.model
                fetch = Mock(wraps=template._fetcher)
                docs = Mock(return_value=None)
                model = dashboard.model = TargetModel(self.context, fetcher=fetch, docs_fetcher=docs,
                                                      max_remote_lookups=2)
                model.reset()
                requests = []

                def submit(fn, evaluate, request, **kwargs):
                    requests.append(request)
                    result = Future()
                    result.set_result(fn(evaluate, request, **kwargs))
                    return result

                self.assertEqual(dashboard._picker(component, Mock(submit=submit)), version)
                if component is None:
                    # Core candidates require intrinsic evidence only; no
                    # dependent metadata lookup or continuation is needed.
                    self.assertEqual([r.action for r in requests], ['listing', 'catalogue'])
                    fetch.assert_not_called()
                    docs.assert_not_called()
                else:
                    self.assertEqual([r.action for r in requests], ['listing', 'catalogue', 'catalogue'])
                    self.assertEqual((requests[-1].focus, requests[-1].limit), (version, 1))
                    self.assertEqual(fetch.call_count, 2)
                    self.assertEqual(docs.call_count, 1)
                    self.assertTrue(any(menu.t('ut_picker_pending') in text for _, _, text, _ in menu.stdscr.writes))
                menu.stdscr.keys = iter([-1, curses.KEY_END, 10])
                self.assertEqual(dashboard._picker(component, Mock(submit=submit)), version)
                if component is None:
                    fetch.assert_not_called()
                    docs.assert_not_called()
                else:
                    self.assertEqual(fetch.call_count, 2)
                    self.assertEqual(docs.call_count, 1)

    def test_picker_stops_no_progress_and_f5_resumes_same_focus(self):
        from concurrent.futures import Future
        from netbox_ops.upgrade_targets import TargetAssessment, TargetRow

        keys = [-1, curses.KEY_END, -1, -1, curses.KEY_F5, -1, -1, -1, 10]
        dashboard, menu = self._dashboard(keys, (16, 50), 'pt')
        model = dashboard.model
        evaluate_row = model._picker_row
        calls = []
        requests = []
        retried = False

        def assess(name, current, version, selection, budget):
            if version == '4.4.1':
                calls.append(version)
                if not retried:
                    return TargetRow(name, current, version,
                                     TargetAssessment('unchecked', 'verified', pending=True))
            return evaluate_row(name, current, version, selection, budget)

        def submit(fn, evaluate, request, **kwargs):
            nonlocal retried
            requests.append((request.action, request.focus, request.limit))
            retried |= request.action == 'relist'
            result = Future()
            result.set_result(fn(evaluate, request, **kwargs))
            return result

        dashboard.plan = self.build()
        dashboard.plan_selection = model.selection
        with patch.object(model, '_picker_row', side_effect=assess):
            self.assertEqual(dashboard._picker(None, Mock(submit=submit)), '4.4.1')
        self.assertEqual(calls, ['4.4.1'] * 3)
        self.assertEqual([action for action, _, _ in requests],
                         ['listing', 'catalogue', 'catalogue', 'relist', 'catalogue'])
        self.assertEqual(requests[-1][1], '4.4.1')
        self.assertTrue(any(menu.t('ut_picker_retry') in text for _, _, text, _ in menu.stdscr.writes))
        self.assertIsNone(dashboard.plan)

    def test_picker_caps_progressing_continuations_for_one_candidate(self):
        from concurrent.futures import Future
        from netbox_ops.upgrade_targets import TargetAssessment, TargetRow

        dashboard, menu = self._dashboard([-1, curses.KEY_END, -1, -1, -1, -1, 10])
        model = dashboard.model
        evaluate_row = model._picker_row
        requests = []

        def assess(name, current, version, selection, budget):
            if version == '4.4.1':
                return TargetRow(name, current, version, TargetAssessment(
                    'unchecked', 'verified', pending=True), progressed=True)
            return evaluate_row(name, current, version, selection, budget)

        def submit(fn, evaluate, request, **kwargs):
            requests.append(request)
            result = Future()
            result.set_result(fn(evaluate, request, **kwargs))
            return result

        with patch.object(model, '_picker_row', side_effect=assess):
            self.assertEqual(dashboard._picker(None, Mock(submit=submit)), '4.4.1')
        self.assertEqual([request.focus for request in requests[2:]], ['4.4.1'] * 3)
        self.assertTrue(any(menu.t('ut_picker_retry') in text for _, _, text, _ in menu.stdscr.writes))

    def test_picker_escape_waits_for_worker_and_rejects_late_result(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        dashboard, menu = self._dashboard()
        model = dashboard.model
        entered = Event()
        observed = []
        evaluate = model.evaluate

        def worker(request, *, cancelled):
            result = evaluate(request)
            if request.action == 'catalogue':
                entered.set()
                self.assertTrue(finish.wait(5))
                observed.append((cancelled(), result))
            return result

        finish = Event()

        def read_key():
            return 27 if entered.wait(0.01) else -1

        def draw(*args, **kwargs):
            if kwargs.get('leaving'):
                finish.set()
            return original_draw(*args, **kwargs)

        original_draw = dashboard._draw_picker
        with (ThreadPoolExecutor(max_workers=1) as pool,
              patch.object(model, 'evaluate', side_effect=worker),
              patch.object(menu.stdscr, 'getch', side_effect=read_key),
              patch.object(dashboard, '_draw_picker', side_effect=draw)):
            self.assertIsNone(dashboard._picker(None, pool))
        [(cancelled, result)] = observed
        self.assertTrue(cancelled)
        self.assertFalse(model.accept(result))
        self.assertEqual(menu.stdscr.wait_ms, -1)

    def test_picker_refresh_discards_in_flight_choice_for_removed_release(self):
        from concurrent.futures import Future

        dashboard, menu = self._dashboard()
        model = dashboard.model
        fetch = model._fetcher
        removed = False
        old_future = Future()
        stale = None

        def fetch_listing(name, version=None):
            data = fetch(name, version)
            if removed and version is None:
                del data['releases']['2.0.0']
            return data

        def submit(fn, evaluate, request, **kwargs):
            nonlocal stale, removed
            if request.action == 'relist':
                removed = True
            result = fn(evaluate, request, **kwargs)
            if request.action == 'catalogue' and not removed:
                stale = result
                return old_future
            finished = Future()
            finished.set_result(result)
            return finished

        def keys():
            yield -1
            yield curses.KEY_END
            yield 10  # Request the old version while its catalogue is in flight.
            yield curses.KEY_F5
            old_future.set_result(stale)
            yield 10  # Enter while refresh is pending cannot confirm a stale version.
            yield -1
            yield 27

        menu.stdscr.keys = keys()
        with patch.object(model, '_fetcher', side_effect=fetch_listing):
            self.assertIsNone(dashboard._picker('example-plugin', Mock(submit=submit)))
        self.assertTrue(removed)
        self.assertFalse(model.accept(stale))
        self.assertTrue(any('1/1' in text for _, _, text, _ in menu.stdscr.writes))

    def test_read_only_reports_ignore_refresh_and_return_to_the_same_selection(self):
        for language in LANGUAGES:
            keys = [ord('d'), 10, curses.KEY_DOWN, ord('e'), ord('d'), curses.KEY_F5, 10,
                    curses.KEY_NPAGE, curses.KEY_PPAGE, curses.KEY_RESIZE, 27, 27]
            dashboard, menu = self._dashboard(keys, (16, 50), language)
            with patch.object(dashboard, '_show_details', wraps=dashboard._show_details) as reports:
                self._run_dashboard(dashboard, menu)
            reports.assert_called_once()
            self.assertIn('[-]', str(menu.stdscr.frames))
            self.assertNotIn('F5', str(reports.call_args.args[0]))
            self.assertEqual(dashboard.cursor, 1)
            self.assertEqual(dashboard.model.selection.netbox, '4.4.2')
            self.assertEqual(dict(dashboard.model.selection.plugins), {'example-plugin': '2.0.0'})
            self.assertIsNone(dashboard.plan)
            self.assertFalse(dashboard._enabled('execute'))

    def test_dashboard_picker_cancel_and_confirm_preserve_other_targets(self):
        for picker_keys, expected in (([27], '4.4.2'), ([curses.KEY_DOWN, curses.KEY_DOWN, 10], '4.4.1'), ([10], '4.4.0')):
            with self.subTest(expected=expected):
                dashboard, menu = self._dashboard([10, 10, *picker_keys, 27], (16, 50))
                self._run_dashboard(dashboard, menu)
                self.assertEqual(dashboard.model.selection.netbox, expected)
                self.assertEqual(dict(dashboard.model.selection.plugins), {'example-plugin': '2.0.0'})
                self.assertEqual(dashboard.cursor, 0)
                self.assertIsNone(dashboard.plan)

    def test_dashboard_reset_and_noop_disable_validation_and_execution(self):
        dashboard, menu = self._dashboard([10, 9, curses.KEY_RIGHT, 10, 27, 27])
        self._run_dashboard(dashboard, menu)
        self.assertEqual(dashboard.model.selection, dashboard.model.installed)
        self.assertFalse(dashboard._enabled('validate'))
        self.assertFalse(dashboard._enabled('execute'))
        self.assertIsNone(dashboard.plan)
        self.assertIn(menu.t('ut_no_changes'), [line for line, _ in dashboard._plan_lines()])

    def test_noop_presentation_does_not_change_compatibility_or_hide_real_conflict(self):
        from netbox_ops.plugin_compatibility import CompatibilityEvidence
        from netbox_ops.upgrade_targets import TargetAssessment, TargetRow, TargetSnapshot

        for language in LANGUAGES:
            dashboard, menu = self._dashboard(language=language)
            dashboard.model.reset()
            request = dashboard.model.request('assess')
            warning = TargetAssessment('warning', 'installed', (
                CompatibilityEvidence('PyPI', 'Release metadata unavailable', 'unknown'),
                CompatibilityEvidence('NetBox compatibility', 'No source establishes support', 'unknown'),
            ))
            baseline = TargetAssessment('supported', 'installed', (
                CompatibilityEvidence('Installed combination', 'Unchanged installed combination; not revalidated', 'supports'),))
            rows = tuple(TargetRow(row.component, row.current, row.current, baseline)
                         for row in dashboard._rows())
            dashboard.snapshot = TargetSnapshot(request, request.selection, rows, 'supported', (), False)
            for dimensions in ((16, 50), (45, 160)):
                menu.stdscr.dimensions = dimensions
                dashboard._draw()
                self.assertIn(menu.t('ut_no_changes'), ' '.join(text for _, _, text, _ in menu.stdscr.frames[-1]))
                for row in rows:
                    self.assertEqual(dashboard._row_status(row), (menu.t('ut_unchanged'), 'muted'))
                    self.assertEqual(row.assessment.status, 'supported')
                    details = dashboard._compact_component_lines(row, 55)
                    self.assertNotIn('E ', str(details))
                    self.assertEqual(details[0], (f'{dashboard._name(row.component)}  {row.current}', ''))
                    self.assertFalse(any(line.startswith('NetBox: ') for line, _ in details))
            conflict = replace(warning, status='conflict', evidence=(
                CompatibilityEvidence('PluginConfig', 'Known incompatibility', 'blocks'),))
            blocked = replace(rows[1], assessment=conflict)
            dashboard.snapshot = replace(dashboard.snapshot, rows=(rows[0], blocked),
                                         status='conflict')
            self.assertEqual(dashboard._row_status(blocked)[1], 'failure')
            self.assertTrue(any(style == 'failure' and 'Known incompatibility' in line
                                for line, style in dashboard._overview_lines()))
            prereq = SimpleNamespace(status='unknown')
            core = replace(rows[0], assessment=replace(warning, prerequisites=(('4.4.0', prereq),)))
            dashboard.snapshot = replace(dashboard.snapshot, rows=(core, rows[1]), status='warning')
            self.assertEqual(dashboard._row_status(core)[1], 'warning')
            advisory = replace(rows[1], assessment=replace(warning, evidence=(
                CompatibilityEvidence('publisher', 'Outside declared range', 'warns'),)))
            core_warning = replace(rows[0], assessment=warning)
            dashboard.snapshot = replace(dashboard.snapshot, rows=(core_warning, advisory))
            self.assertEqual(dashboard._row_status(dashboard._rows()[1]), ('-', 'muted'))
            self.assertEqual(dashboard._row_status(core_warning)[1], 'warning')
            rows = tuple(replace(row, assessment=warning) for row in rows)
            dashboard.snapshot = replace(dashboard.snapshot, rows=rows, status='warning')
            dashboard.model.selection = replace(dashboard.model.selection, netbox='4.4.2')
            self.assertEqual(dashboard._row_status(rows[1])[1], 'warning')
            dashboard.model.selection = replace(dashboard.model.installed,
                                                plugins=(('example-plugin', '2.0.0'),))
            self.assertEqual(dashboard._row_status(rows[0])[1], 'warning')
            self.assertFalse(dashboard._enabled('execute'))

    def test_dashboard_stale_worker_result_does_not_replace_reset_intent(self):
        from concurrent.futures import Future

        dashboard, _ = self._dashboard()
        result = dashboard.model.evaluate(dashboard.model.request('suggest'))
        dashboard.model.reset()
        dashboard.future = Future()
        dashboard.future.set_result(result)
        dashboard._poll()
        self.assertEqual(dashboard.model.selection, dashboard.model.installed)
        self.assertIsNone(dashboard.snapshot)
        self.assertEqual(dashboard._discovery_states['assessment'], 'not_run')
        self.assertTrue(dashboard.error)
        self.assertFalse(dashboard._enabled('execute'))

    def test_review_action_validates_once_and_requires_explicit_review(self):
        plan = self.build('stack', '4.4.2', {'example-plugin': '2.0.0'})
        self.assertTrue(plan.can_execute)
        for result, opens_review in ((plan, True), (replace(plan, blockers=('Blocked',)), False),
                                     (self.build(), False), (None, False)):
            with self.subTest(opens_review=opens_review, result=result and result.status):
                dashboard, menu = self._dashboard([10, 9, curses.KEY_END, 10, 27, 27])
                self.assertNotIn('validate', dashboard._actions())
                self.assertEqual(dashboard._actions()[-1], 'review')
                with (patch('netbox_ops.upgrade_dashboard.make_plan', return_value=result) as validate,
                      patch.object(menu, '_show_lines', return_value=False) as review,
                      patch.object(menu, '_upgrade_input') as url,
                      patch('netbox_ops.upgrade_ui.execute_plan') as execute):
                    self._run_dashboard(dashboard, menu)
                validate.assert_called_once_with(self.context, 'stack', '4.4.2', {'example-plugin': '2.0.0'})
                if opens_review:
                    review.assert_called_once()
                    self.assertIn(plan.fingerprint, str(review.call_args.args[1]))
                else:
                    review.assert_not_called()
                url.assert_not_called()
                execute.assert_not_called()

    def test_cancel_or_invalidate_pending_review_never_opens_approval(self):
        from concurrent.futures import Future

        for action in ('cancel', 'epoch', 'target'):
            with self.subTest(action=action):
                dashboard, menu = self._dashboard()
                future = Future()
                plan = self.build()

                def keys():
                    yield 9
                    yield curses.KEY_END
                    yield 10
                    self.assertIs(dashboard.future, future)
                    if action == 'cancel':
                        yield 27
                    elif action == 'epoch':
                        menu._upgrade_epoch += 1
                    else:
                        dashboard.model.reset()
                    future.set_result(plan)
                    yield -1
                    yield 27
                    yield 27

                menu.stdscr.keys = keys()
                pool = Mock()
                pool.submit.return_value = future
                with (patch.object(dashboard, '_discover'),
                      patch('netbox_ops.upgrade_dashboard.ThreadPoolExecutor', return_value=pool),
                      patch.object(menu, '_show_lines') as error,
                      patch.object(menu, '_execute_reviewed_upgrade') as execute):
                    dashboard.run()
                pool.submit.assert_called_once()
                error.assert_not_called()
                execute.assert_not_called()

    def test_binary_digits_are_scoped_to_the_reviewed_release(self):
        from netbox_ops.upgrade_discovery import check_prerequisites, redis_binary_match

        for value, expected in (('6.0', 'ok'), ('6.2.24', 'ok'), ('5.9.9', 'blocked'),
                                (None, 'unknown'), ('unknown', 'unknown')):
            self.assertEqual(redis_binary_match('4.7.7', value), expected)
        self.assertEqual(redis_binary_match('99.9.9', '7.0.0'), 'unknown')
        server = next(item for item in check_prerequisites('4.7.7', '3.12.3')
                      if item.name.key == 'prerequisite_redis')
        self.assertEqual(server.status, 'unknown')
        self.assertIsNone(server.installed)

    def test_unchanged_conflict_visible_outside_fold_and_focus_survives_resize(self):
        from netbox_ops.plugin_compatibility import CompatibilityEvidence

        for language in LANGUAGES:
            dashboard, menu = self._dashboard(language=language)
            snapshot = dashboard.model.evaluate(dashboard.model.request('assess'))
            core, plugin = snapshot.rows
            conflict = CompatibilityEvidence('PluginConfig', 'Target not supported', 'blocks')
            plugin = replace(plugin, assessment=replace(plugin.assessment, status='conflict', evidence=(conflict,)))
            dashboard.snapshot = replace(snapshot, status='conflict', rows=(core, plugin))
            self.assertEqual(dashboard._readiness(), (menu.t('upgrade_status_blocked'), 'failure'))
            lines, folds, focus = dashboard._report(plugin)
            group = lines.index((menu.t('ut_unchanged_count', count=1), 'muted'))
            self.assertLess(group, focus)
            self.assertIn('Target not supported', lines[focus][0])
            self.assertIn(plugin.component, str(folds[group]))
            self.assertNotIn(dashboard._report_target(plugin), lines)

            def keys():
                yield 10
                menu.stdscr.dimensions = (16, 50)
                yield curses.KEY_RESIZE
                yield 10
                yield curses.KEY_HOME
                yield 10
                yield 27

            menu.stdscr.keys = keys()
            dashboard._details(plugin)
            markers = [next(text for _, _, text, _ in frame if text.startswith('▸'))
                       for frame in menu.stdscr.frames]
            self.assertEqual(markers, ['▸ [+]', '▸ [-]', '▸ [-]', '▸ [+]', '▸ [+]', '▸ [-]'])
            self.assertIn(plugin.component, str(menu.stdscr.frames[-1]))
            self.assertEqual(dashboard.model.selection, snapshot.selection)

    def test_dashboard_validates_exact_modes_and_disables_stale_or_blocked_plan(self):
        from netbox_ops.upgrade_targets import TargetSelection

        for operation, target, pins in (
            ('netbox', '4.4.2', {}), ('plugins', None, {'example-plugin': '2.0.0'}),
            ('stack', '4.4.2', {'example-plugin': '2.0.0'}),
        ):
            with self.subTest(operation=operation):
                dashboard, menu = self._dashboard()
                dashboard.model.selection = TargetSelection(
                    target or '4.4.0', (('example-plugin', pins.get('example-plugin', '1.0.0')),))
                plan = self.build(operation, target, pins)
                with (patch('netbox_ops.upgrade_dashboard.make_plan', return_value=plan) as build,
                      patch.object(menu, '_upgrade_job', side_effect=lambda title, worker: worker(Mock()))):
                    dashboard._validate()
                build.assert_called_once_with(self.context, operation, target, pins)
                self.assertEqual(dashboard._enabled('execute'), plan.can_execute)
                dashboard.plan = replace(plan, blockers=('Blocked',))
                self.assertFalse(dashboard._enabled('execute'))
                dashboard.plan = plan
                dashboard.model.reset()
                self.assertFalse(dashboard._enabled('execute'))

    def test_reviewed_execution_preserves_tokens_and_exact_fingerprint(self):
        plan = replace(self.build('plugins', None, {'example-plugin': '2.0.0'}),
                       requires_strong_confirmation=True)
        menu = CursesMenu(FakeScreen(), self.t)
        for confirm, expected in (([True, False], False), ([True, True], True)):
            with (self.subTest(confirm=confirm),
                patch.object(menu, '_show_lines', return_value=True),
                patch.object(menu, '_upgrade_input', side_effect=['https://netbox.example/api/status/', 'token']),
                patch.object(menu, '_confirm_token', side_effect=confirm) as tokens,
                patch.object(menu, '_upgrade_job', side_effect=lambda title, worker: worker(Mock())),
                patch('netbox_ops.upgrade_ui.execute_plan', return_value=SimpleNamespace(directory='/recovery')) as execute,
            ):
                self.assertEqual(menu._execute_reviewed_upgrade('Upgrade', self.cfg, 'plugins', plan), expected)
                self.assertEqual([call.args[2] for call in tokens.call_args_list], ['UPGRADE', 'UNCERTAIN'])
                if expected:
                    self.assertEqual(execute.call_args.args, (self.cfg, 'plugins', plan))
                    self.assertEqual(execute.call_args.kwargs['fingerprint'], plan.fingerprint)
                    self.assertTrue(execute.call_args.kwargs['acknowledge_unknowns'])
                else:
                    execute.assert_not_called()

    def run_menu(self, plan, confirmations):
        menu = CursesMenu(FakeScreen(), self.t)
        with (patch('netbox_ops.upgrade_ui.execute_plan',
                    return_value=SimpleNamespace(directory=Path('/backup/pre-upgrade-test'))) as execute,
              patch.object(menu, '_upgrade_job', side_effect=lambda title, worker: worker(Mock())),
              patch.object(menu, '_show_lines', return_value=True),
              patch.object(menu, '_upgrade_input', side_effect=['https://host/api/status/', '']),
              patch.object(menu, '_confirm_token', side_effect=confirmations) as confirm):
            menu._execute_reviewed_upgrade('Upgrade', self.cfg, 'netbox', plan)
        return execute, confirm

    def test_tui_validation_uses_exact_eligible_plugin_target(self):
        from netbox_ops.upgrade_dashboard import UpgradeDashboard
        from netbox_ops.upgrade_targets import TargetModel, TargetSelection

        menu = CursesMenu(FakeScreen(), self.t)
        dashboard = UpgradeDashboard(menu)
        dashboard.model = TargetModel(self.context)
        dashboard.model.selection = TargetSelection('4.4.0', (('example-plugin', '2.0.0'),))
        plan = self.build('plugins', None, {'example-plugin': '2.0.0'})
        with patch('netbox_ops.upgrade_dashboard.make_plan', return_value=plan) as build, patch.object(
            menu, '_upgrade_job', side_effect=lambda title, worker: worker(Mock()),
        ):
            dashboard._validate()
        build.assert_called_once_with(self.context, 'plugins', None, {'example-plugin': '2.0.0'})
        self.assertTrue(dashboard._enabled('execute'))

    def test_cancel_confirmation_never_executes(self):
        execute, confirm = self.run_menu(self.build(), [False])
        confirm.assert_called_once()
        execute.assert_not_called()

    def test_uncertain_plan_needs_second_confirmation(self):
        plan = replace(self.build(), requires_strong_confirmation=True)
        execute, confirm = self.run_menu(plan, [True, False])
        self.assertEqual([call.args[2] for call in confirm.call_args_list], ['UPGRADE', 'UNCERTAIN'])
        execute.assert_not_called()

    def test_approved_plan_executes_once(self):
        plan = replace(self.build(), requires_strong_confirmation=True)
        execute, confirm = self.run_menu(plan, [True, True])
        self.assertEqual(confirm.call_count, 2)
        execute.assert_called_once()
        self.assertEqual(execute.call_args.kwargs['fingerprint'], plan.fingerprint)

    def test_target_edit_invalidates_old_plan(self):
        from netbox_ops.upgrade_targets import TargetSelection

        dashboard, menu = self._dashboard()
        first = self.build()
        second = self.build(target='4.4.1')
        dashboard.model.selection = TargetSelection('4.4.2', dashboard.model.installed.plugins)
        with (patch('netbox_ops.upgrade_dashboard.make_plan', side_effect=[first, second]) as build,
              patch.object(menu, '_upgrade_job', side_effect=lambda title, worker: worker(Mock())),
              patch('netbox_ops.upgrade_ui.execute_plan') as execute):
            dashboard._validate()
            self.assertTrue(dashboard._enabled('execute'))
            dashboard.model.select(None, '4.4.1')
            self.assertFalse(dashboard._enabled('execute'))
            dashboard._validate()
            self.assertTrue(dashboard._enabled('execute'))
        self.assertEqual(build.call_count, 2)
        self.assertEqual(build.call_args.args[2], '4.4.1')
        execute.assert_not_called()

    def test_alternative_selection_rebuilds_plan(self):
        dashboard, menu = self._dashboard([curses.KEY_DOWN, 10])
        dashboard.model.reset()
        plan = self.build('plugins', None, {'example-plugin': '2.0.0'})
        with (patch('netbox_ops.upgrade_dashboard.make_plan', return_value=plan) as build,
              patch.object(menu, '_upgrade_job', side_effect=lambda title, worker: worker(Mock()))):
            from concurrent.futures import Future

            def submit(fn, *args, **kwargs):
                future = Future()
                future.set_result(fn(*args, **kwargs))
                return future

            pool = Mock()
            pool.submit.side_effect = submit
            target = dashboard._picker('example-plugin', pool)
            self.assertEqual(target, '2.0.0')
            dashboard.model.select('example-plugin', target)
            dashboard._validate()
        build.assert_called_once_with(self.context, 'plugins', None, {'example-plugin': '2.0.0'})

    def test_overview_uses_actual_versions_and_explicit_unverified_states(self):
        for language in LANGUAGES:
            t = Translator(language)
            for key in ('upgrade_status_not_checked', 'upgrade_overview_counts',
                        'upgrade_overview_more', 'upgrade_overview_hint',
                        'upgrade_overview_details', 'upgrade_refresh', 'upgrade_review_hint'):
                self.assertIn(key, t.messages)
            for operation, target, selected in (
                ('netbox', '4.4.2', {}),
                ('plugins', None, {'example-plugin': '2.0.0'}),
                ('stack', '4.4.2', {'example-plugin': '2.0.0'}),
            ):
                with self.subTest(language=language, operation=operation):
                    rows = netbox_overview(self.context, target, selected, None, t, operation=operation)
                    lines = [line for line, _ in rows]
                    self.assertIn(t('upgrade_plan_status', status=t('upgrade_status_not_checked')), lines)
                    self.assertIn('4.4.0', lines[0])
                    self.assertIn('example-plugin: 1.0.0', ' '.join(lines))
                    self.assertNotIn('django:', ' '.join(lines))
                    self.assertNotIn('success', [style for _, style in rows])
                    plan = self.build(operation, target, selected)
                    checked = netbox_overview(self.context, target, selected, plan, t, operation=operation)
                    self.assertIn(t('upgrade_dependency_not-run'), ' '.join(line for line, _ in checked))
                    self.assertIn(t('upgrade_stage', index=1, total=len(plan.stages),
                                    version=plan.stages[0].netbox_version), [line for line, _ in checked])

    def test_blocked_plan_never_offers_execute(self):
        dashboard, menu = self._dashboard()
        plan = replace(self.build(), blockers=('incompatible dependency',))
        with (patch('netbox_ops.upgrade_dashboard.make_plan', return_value=plan),
              patch.object(menu, '_upgrade_job', side_effect=lambda title, worker: worker(Mock())),
              patch.object(dashboard, '_show_details') as show,
              patch('netbox_ops.upgrade_ui.execute_plan') as execute):
            dashboard._validate()
            self.assertFalse(dashboard._enabled('execute'))
            self.assertIn(self.t('upgrade_status_blocked'), str(dashboard._plan_lines()))
            dashboard._details(dashboard._rows()[0])
        self.assertIn('incompatible dependency', str(show.call_args_list))
        execute.assert_not_called()

    def test_refresh_invalidates_review_and_unavailable_target(self):
        dashboard, menu = self._dashboard()
        fresh = replace(self.context, tags=('v4.4.1',))
        with (patch('netbox_ops.upgrade_dashboard.load_config', return_value=self.cfg),
              patch('netbox_ops.upgrade_dashboard.discover_target_context', return_value=fresh) as discover,
              patch('netbox_ops.upgrade_dashboard.make_plan', return_value=self.build()),
              patch.object(menu, '_upgrade_job', side_effect=lambda title, worker: worker(Mock())),
              patch('netbox_ops.upgrade_ui.execute_plan') as execute):
            dashboard._validate()
            self.assertTrue(dashboard._enabled('execute'))
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=1) as pool:
                dashboard._discover(pool)
                self.assertFalse(dashboard._enabled('execute'))
                dashboard.future.result()
                dashboard._poll(pool)
                if dashboard.future is not None:
                    dashboard.future.result()
                    dashboard._poll(pool)
            result = dashboard.snapshot
        discover.assert_called_once()
        self.assertEqual(discover.call_args.args, (self.cfg,))
        self.assertEqual(dashboard.model.selection.netbox, '4.4.2')
        self.assertEqual(result.rows[0].assessment.availability, 'unavailable')
        self.assertIsNone(dashboard.plan)
        self.assertFalse(dashboard._enabled('execute'))
        execute.assert_not_called()

    def test_contextual_pin_review_filters_manual_blockers_and_invalidates_plan(self):
        from netbox_ops.plugin_compatibility import DependencyPreflight
        from netbox_ops.upgrade_plan import LocalRequirementDiagnostic, StageDependencyReview

        dashboard, menu = self._dashboard()
        plan = self.build()
        items = (LocalRequirementDiagnostic('example-plugin', 'example-plugin', '1.0.0',
                                            '4.4.2', 'unpinned', 'review-pin'),
                 LocalRequirementDiagnostic('django', 'django==5.2.6', '5.2.6',
                                            '4.4.2', 'overlap', 'manual-review'))
        report = StageDependencyReview('4.4.2', 'b' * 40, 'hash', (),
                                       DependencyPreflight('not-run', 'Blocked'), (), 'not-required',
                                       local_diagnostics=items)
        dashboard.plan = replace(plan, blockers=('Review requirements',), dependency_reviews=(report,))
        dashboard.plan_selection = dashboard.model.selection
        self.assertEqual(dashboard._correctable_pins(), {'example-plugin'})
        self.assertIn('pins', dashboard._actions())
        self.assertTrue(dashboard._enabled('pins'))
        self.assertIn((menu.t('ut_pin_review_from_plan'), 'warning'), dashboard._overview_lines())
        inventory = replace(self.inventory, local_pin_names=('example-plugin',))
        pool = Mock()
        with (patch('netbox_ops.upgrade_dashboard.inspect_git_installation', return_value=self.installation),
              patch('netbox_ops.upgrade_dashboard.inventory_plugins', return_value=inventory) as read,
              patch.object(menu, '_review_plugin_pins', return_value=False) as review,
              patch.object(dashboard, '_discover') as discover):
            dashboard._review_plan_pins(pool)
            review.assert_called_once_with(dashboard.title, inventory, eligible={'example-plugin'})
            read.assert_called_once_with(self.installation, local_pin_names=('example-plugin',))
            discover.assert_not_called()
            self.assertIsNotNone(dashboard.plan)
            review.return_value = True
            dashboard._review_plan_pins(pool)
            discover.assert_called_once_with(pool)
            self.assertTrue(dashboard._revalidate_after_pins)
        self.assertFalse(dashboard._enabled('execute'))

    def test_dashboard_details_enter_is_read_only_and_pin_actions_are_explicit(self):
        from netbox_ops.plugin_compatibility import DependencyPreflight
        from netbox_ops.upgrade_plan import LocalRequirementDiagnostic, StageDependencyReview

        diagnostic = LocalRequirementDiagnostic('example-plugin', 'example-plugin', '1.0.0',
                                                '4.4.2', 'unpinned', 'review-pin')
        report = StageDependencyReview('4.4.2', 'b' * 40, 'hash', (),
                                       DependencyPreflight('not-run', 'Blocked'), (), 'not-required',
                                       local_diagnostics=(diagnostic,))
        for language in LANGUAGES:
            for keys, expected_reviews in (([ord('d'), 10, 27, 27], 0),
                                           ([ord('p'), 27], 1),
                                           ([9, curses.KEY_END, curses.KEY_LEFT, 10, 27, 27], 1)):
                with self.subTest(language=language, keys=keys):
                    dashboard, menu = self._dashboard(keys, (45, 160), language)
                    dashboard.plan = replace(self.build(), blockers=('Review requirements',),
                                             dependency_reviews=(report,))
                    dashboard.plan_selection = dashboard.model.selection
                    self.assertTrue(dashboard._enabled('pins'))
                    self.assertFalse(dashboard._enabled('execute'))
                    with (patch.object(dashboard, '_discover'),
                          patch('netbox_ops.upgrade_dashboard.ThreadPoolExecutor', return_value=Mock()),
                          patch.object(dashboard, '_review_plan_pins') as review,
                          patch.object(dashboard, '_show_details', wraps=dashboard._show_details) as show,
                          patch.object(menu, '_execute_reviewed_upgrade') as execute):
                        dashboard.run()
                    self.assertEqual(review.call_count, expected_reviews)
                    execute.assert_not_called()
                    if keys[0] == ord('d'):
                        show.assert_called_once()
                        self.assertIn(('Review requirements', 'failure'), show.call_args.args[0])
                        self.assertIn('[-]', str(menu.stdscr.frames))
                    else:
                        show.assert_not_called()

    def test_preliminary_ltree_status_is_visible_but_does_not_enable_admin_action(self):
        from netbox_ops.upgrade_discovery import LTREE_PREREQUISITE, Prerequisite
        from netbox_ops.upgrade_runtime import LtreeEvidence
        from netbox_ops.upgrade_targets import TargetAssessment

        for language in LANGUAGES:
            dashboard, menu = self._dashboard(language=language)
            row = dashboard._rows()[0]
            for status, check, marker in (('installed', 'ok', 'ok'), ('available', 'unknown', 'required'),
                                          ('permission', 'blocked', 'blocked'), ('unknown', 'unknown', 'unknown')):
                item = Prerequisite(LTREE_PREREQUISITE, 'installed and usable', status, check, 'observed reason')
                assessment = TargetAssessment('warning', 'verified', prerequisites=((row.target, item),),
                                              ltree=LtreeEvidence(status, admin_port=5432))
                lines = dashboard._compact_component_lines(replace(row, assessment=assessment), 80)
                self.assertTrue(any(menu.t('upgrade_ltree_' + status) in line and style == 'check_' + marker
                                    for line, style in lines))
                self.assertFalse(dashboard._enabled('ltree'))
                self.assertFalse(dashboard._enabled('execute'))

    def test_ltree_contextual_action_requires_verified_admin_and_explicit_confirmation(self):
        from netbox_ops.plugin_compatibility import DependencyPreflight
        from netbox_ops.upgrade_ltree import LtreeInstallReview
        from netbox_ops.upgrade_plan import StageDependencyReview
        from netbox_ops.upgrade_runtime import LtreeEvidence

        dashboard, menu = self._dashboard(dimensions=(16, 50))
        report = StageDependencyReview('4.7.3', 'b' * 40, 'hash', (),
                                       DependencyPreflight('not-run', 'Blocked'), (), 'permission',
                                       ltree_details=('role lacks permission',), ltree_identity='db',
                                       ltree_admin_port=5432)
        plan = replace(self.build(), blockers=('ltree permission',), dependency_reviews=(report,))
        dashboard.plan = plan
        dashboard.plan_selection = dashboard.model.selection
        self.assertTrue(dashboard._enabled('ltree'))
        self.assertFalse(dashboard._enabled('execute'))
        self.assertIn('ltree', dashboard._actions())
        review = LtreeInstallReview(self.installation,
                                   LtreeEvidence('permission', report.ltree_details, 'db', 5432),
                                   'netbox', Path('/backup'), 'fingerprint')
        pool = Mock()
        with (patch('netbox_ops.upgrade_ltree.build_ltree_review', return_value=review),
              patch('netbox_ops.upgrade_ltree.apply_ltree_review', return_value=Path('/backup/db.dump')) as apply,
              patch.object(menu, '_upgrade_job', side_effect=lambda title, worker: worker(Mock())),
              patch.object(menu, '_show_lines', return_value=True),
              patch.object(menu, '_confirm_token', return_value=False) as confirm,
              patch.object(dashboard, '_discover') as discover):
            dashboard._review_ltree(pool)
            apply.assert_not_called()
            discover.assert_not_called()
            self.assertIs(dashboard.plan, plan)
            confirm.return_value = True
            dashboard._review_ltree(pool)
            self.assertEqual(confirm.call_args.args[2], 'INSTALL LTREE')
            apply.assert_called_once()
            discover.assert_called_once_with(pool)
            self.assertIsNone(dashboard.plan)
            self.assertTrue(dashboard._revalidate_after_pins)
        dashboard.plan = replace(plan, dependency_reviews=(replace(report, ltree_admin_port=None),))
        dashboard.plan_selection = dashboard.model.selection
        self.assertNotIn('ltree', dashboard._actions())
        self.assertFalse(dashboard._enabled('ltree'))

    def test_exact_details_keep_mixed_redis_and_ltree_actions_with_their_findings(self):
        for language in LANGUAGES:
            for port in (None, 5432):
                with self.subTest(language=language, port=port):
                    plan = self._mixed_ltree_plan(LtreeEvidence(
                        'permission', ('Synthetic role observation',), 'synthetic-db', port))
                    self.assertEqual(len(plan.blockers), 2)
                    self.assertTrue(plan.requires_strong_confirmation)
                    unrelated = 'Independent dependency blocker'
                    dashboard, menu = self._dashboard(language=language)
                    model = dashboard.model
                    model.accept(model.evaluate(model.request('listing', 'example-plugin')))
                    model.select('example-plugin', '2.0.0')
                    dashboard.plan = replace(plan, blockers=(*plan.blockers, unrelated))
                    dashboard.plan_selection = dashboard.model.selection
                    self.assertTrue(dashboard._plan_matches())

                    rows = dashboard._rows()
                    groups = dashboard._issue_groups(rows, None, dashboard._plan_lines())
                    text = [summary for (summary, _), _, _ in groups]
                    redis_name = menu.t('upgrade_msg_prerequisite_redis')
                    redis_groups = [group for group in groups if redis_name in group[0][0]]
                    ltree_groups = [group for group in groups if 'ltree' in group[0][0]]
                    self.assertEqual(len(redis_groups), 1)
                    self.assertEqual(len(ltree_groups), 1)
                    redis, ltree = redis_groups[0], ltree_groups[0]
                    self.assertIn('5.0 / >= 6.0', redis[0][0])
                    self.assertEqual([line for line, _ in redis[1]], [menu.t('upgrade_action_prerequisite_redis')])
                    self.assertIn(menu.t('upgrade_msg_extension_permission'), [line for line, _ in ltree[1]])
                    self.assertIn('Synthetic role observation', [line for line, _ in ltree[2]])
                    hint = menu.t('ut_ltree_review_from_plan')
                    self.assertEqual([line for _, guide, _ in groups for line, _ in guide].count(hint), int(port is not None))
                    self.assertEqual(hint in [line for line, _ in ltree[1]], port is not None)
                    self.assertEqual(dashboard._enabled('ltree'), port is not None)
                    self.assertIn(unrelated, text)
                    self.assertFalse(dashboard._enabled('execute'))
                    self.assertEqual(_fingerprint(plan), plan.fingerprint)
                    dashboard.model.reset()
                    self.assertFalse(dashboard._plan_matches())
                    self.assertFalse(dashboard._enabled('ltree'))

    def test_exact_details_keep_specific_ltree_connection_blockers(self):
        from netbox_ops.upgrade_messages import UpgradeMessage, diagnostic_prefix

        auth = diagnostic_prefix('migration',
                                 UpgradeMessage('database authentication failed', 'probe_authentication'))
        plan = self._mixed_ltree_plan(LtreeEvidence('unknown', (auth,), migration_configuration_failed=True))
        for language in LANGUAGES:
            dashboard, menu = self._dashboard(language=language)
            model = dashboard.model
            model.accept(model.evaluate(model.request('listing', 'example-plugin')))
            model.select('example-plugin', '2.0.0')
            dashboard.plan = plan
            dashboard.plan_selection = model.selection
            overview, folds, _ = dashboard._report(dashboard._rows()[0])
            self.assertTrue(any(menu.t('upgrade_msg_probe_authentication') in line and style == 'failure'
                                for line, style in overview))
            ltree, = [index for index, (line, _) in enumerate(overview)
                      if 'ltree:' in line and menu.t('upgrade_msg_probe_authentication') in line]
            self.assertNotIn(menu.t('upgrade_msg_probe_authentication'), str(folds[ltree]))
            self.assertFalse(dashboard._enabled('ltree'))
            self.assertFalse(dashboard._enabled('execute'))

    def test_plan_review_prioritizes_blockers_and_keeps_evidence_separate(self):
        for language in LANGUAGES:
            for dimensions in ((16, 50), (34, 140)):
                dashboard, menu = self._dashboard(dimensions=dimensions, language=language)
                dashboard.plan = replace(self.build(), blockers=('Incompatible plugin',),
                                         warnings=('Advisory range',))
                dashboard.plan_selection = dashboard.model.selection
                self.assertTrue(dashboard._plan_matches())
                lines = dashboard._plan_lines()
                self.assertEqual(lines[0][1], 'failure')
                self.assertLess(lines.index(('Incompatible plugin', 'failure')),
                                lines.index(('Advisory range', 'warning')))
                self.assertFalse(dashboard._enabled('execute'))
                self.assertTrue(dashboard._draw())
                if dimensions[1] >= 100:
                    count_line = next(text for _, _, text, _ in menu.stdscr.frames[-1]
                                      if menu.t('ut_counts', count=2, changed=1) in text)
                    self.assertEqual(count_line, menu.t('ut_counts', count=2, changed=1))
                    self.assertNotIn(menu.t('ut_preliminary_short'), count_line)
                overview, folds, _ = dashboard._report(dashboard._rows()[0])
                self.assertIn(('Incompatible plugin', 'failure'), overview)
                self.assertNotIn(dashboard.plan.fingerprint, str(overview))
                index = overview.index((menu.t('ut_validation'), 'title'))
                evidence = [text for text, _ in folds[index]]
                exact = list(summary_lines(dashboard.plan, menu.t, details=True, localized=True))
                self.assertEqual(evidence[-len(exact):], exact)
                self.assertIn(dashboard.plan.fingerprint, str(evidence))
                dashboard.model.reset()
                self.assertFalse(dashboard._enabled('execute'))
                self.assertNotIn(('Incompatible plugin', 'failure'), dashboard._plan_lines())

    def test_adaptive_dashboard_reserves_operations_readiness_and_primary_blocker(self):
        from netbox_ops.upgrade_targets import TargetAssessment, TargetRow

        for language in LANGUAGES:
            dashboard, menu = self._dashboard(language=language)
            dashboard.plan = replace(self.build(), blockers=('Incompatible plugin: exact runtime gate',))
            dashboard.plan_selection = dashboard.model.selection
            rows = tuple(TargetRow(None if i == 0 else f'plugin-{i:02}-very-long-name',
                                   '1.0.0', '2.0.0', TargetAssessment('warning', 'verified'))
                         for i in range(25))
            with patch.object(dashboard, '_rows', return_value=rows):
                dashboard.cursor = 24
                for dimensions in ((60, 240), (45, 160), (30, 120), (24, 80), (16, 50), (45, 160)):
                    menu.stdscr.dimensions = dimensions
                    self.assertTrue(dashboard._draw())
                    frame = menu.stdscr.frames[-1]
                    ops = next(y for y, _, text, _ in frame if text == menu.t('ut_operations'))
                    readiness = next(y for y, _, text, _ in frame if menu.t('upgrade_status_blocked') in text)
                    self.assertLess(ops, readiness)
                    self.assertLess(readiness, dimensions[0] - 2)
                    self.assertTrue(any('Incompatible plugin:' in text for _, _, text, _ in frame))
                    self.assertTrue(any('plugin-24' in text for _, _, text, _ in frame))
                    self.assertEqual(dashboard.cursor, 24)
                    self.assertFalse(dashboard._enabled('execute'))

    def test_validated_compact_path_priority_and_blocker_visibility(self):
        from netbox_ops.plugin_compatibility import DependencyPreflight
        from netbox_ops.plugin_migrations import MigrationAdvisory, MigrationCoverage, MigrationFinding, MigrationKind
        from netbox_ops.plugin_upgrade_paths import Coverage, PathAdvisory, PathFinding, PathKind, Transition
        from netbox_ops.upgrade_plan import LocalRequirementDiagnostic, StageDependencyReview

        for language in LANGUAGES:
            dashboard, menu = self._dashboard(dimensions=(16, 50), language=language)
            transition = Transition('example-plugin', ('example_plugin',), '1.0.0', '2.0.0',
                                    '4.4.0', '4.4.2', '3.12.3', '3.12.3')
            documentary = PathAdvisory(transition, (PathFinding(PathKind.CONDITIONAL, 'dns_coupling', 'review'),),
                                       Coverage.INSPECTED, 'inspected')
            static = replace(documentary, migrations=MigrationAdvisory(
                MigrationCoverage.STATIC, (MigrationFinding(MigrationKind.MISSING, 1),)))
            dashboard.plan = replace(self.build(), warnings=(), requires_strong_confirmation=False,
                                     plugin_paths=(documentary, static))
            dashboard.plan_selection = dashboard.model.selection
            self.assertTrue(dashboard._draw())
            frame = ' '.join(text for _, _, text, _ in menu.stdscr.frames[-1])
            self.assertIn(menu.t('migration_headline_gap'), frame)
            self.assertIn(menu.t('ut_action_review_short'), frame)
            self.assertNotIn(menu.t('ut_path_details_key'), frame)
            self.assertTrue(dashboard._enabled('execute'))

            warning = 'Compatibility needs manual review'
            dashboard.plan = replace(dashboard.plan, warnings=(warning,), requires_strong_confirmation=True)
            fingerprint = dashboard.plan.fingerprint
            for paths in ((documentary, static), ()):
                dashboard.plan = replace(dashboard.plan, plugin_paths=paths)
                self.assertTrue(dashboard._draw())
                frame = ' '.join(text for _, _, text, _ in menu.stdscr.frames[-1])
                self.assertIn(warning, frame)
                self.assertIn(menu.t('upgrade_status_needs_confirmation'), frame)
                self.assertIn(menu.t('ut_action_review_short'), frame)
                self.assertIn(menu.t('ut_key_details'), frame)
                self.assertTrue(dashboard._enabled('execute'))
                self.assertTrue(dashboard.plan.requires_strong_confirmation)
                self.assertEqual(dashboard.plan.fingerprint, fingerprint)

            diagnostic = LocalRequirementDiagnostic('example-plugin', 'example-plugin', '1.0.0',
                                                    '4.4.2', 'unpinned', 'review-pin')
            report = StageDependencyReview('4.4.2', 'b' * 40, 'hash', (),
                                           DependencyPreflight('not-run', 'Blocked'), (), 'not-required',
                                           local_diagnostics=(diagnostic,))
            dashboard.snapshot = dashboard.model.evaluate(dashboard.model.request())
            core, plugin = dashboard.snapshot.rows
            dashboard.snapshot = replace(dashboard.snapshot, rows=(core, replace(plugin, plugin_path=static)))
            dashboard.plan = replace(dashboard.plan, blockers=('Exact compatibility blocker',),
                                     plugin_paths=(static,), dependency_reviews=(report,))
            self.assertTrue(dashboard._draw())
            frame = ' '.join(text for _, _, text, _ in menu.stdscr.frames[-1])
            self.assertIn('Exact compatibility blocker', frame)
            self.assertIn(menu.t('ut_key_details'), frame)
            self.assertIn(f"[{menu.t('ut_action_pins_short')}]", frame)
            self.assertTrue(dashboard._enabled('pins'))
            self.assertFalse(dashboard._enabled('execute'))
            overview, folds, focus = dashboard._report(dashboard._rows()[0])
            details = [line for line, _ in overview]
            self.assertEqual(details[focus], 'Exact compatibility blocker')
            pin = next(index for index, line in enumerate(details) if menu.t('upgrade_local_action_review_pin') in line)
            self.assertNotEqual(details[focus + 1], menu.t('ut_pin_review_from_plan'))
            self.assertEqual(details[pin + 1], menu.t('ut_pin_review_from_plan'))
            self.assertIn(pin, folds)
            self.assertIn(warning, details)
            self.assertTrue(any(menu.t('migration_headline_gap') in line for line in details))
            dashboard.model.reset()
            self.assertTrue(dashboard._draw())
            frame = ' '.join(text for _, _, text, _ in menu.stdscr.frames[-1])
            self.assertIn(menu.t('ut_no_changes'), frame)
            self.assertNotIn(menu.t('ut_path_details_key'), frame)
            self.assertNotIn(warning, frame)

    def test_dashboard_summary_and_prerequisite_columns_are_stable(self):
        from netbox_ops.plugin_compatibility import CompatibilityEvidence
        from netbox_ops.upgrade_discovery import Prerequisite
        from netbox_ops.upgrade_targets import TargetAssessment, TargetSnapshot

        for language in LANGUAGES:
            dashboard, menu = self._dashboard(dimensions=(60, 240), language=language)
            request = dashboard.model.request('assess')
            core, plugin = dashboard._rows()
            prereqs = (('4.4.2', Prerequisite('Python', '>=3.12', '3.12.3', 'ok', 'Supported')),
                       ('4.4.2', Prerequisite('PostgreSQL', '>=15, with an additional requirement',
                                              None, 'unknown', 'Cannot determine version')))
            core = replace(core, assessment=TargetAssessment('warning', 'verified', (
                CompatibilityEvidence('PostgreSQL', 'Cannot determine version', 'unknown'),),
                prerequisites=prereqs))
            from netbox_ops.upgrade_targets import deferred_plugin

            plugin = replace(plugin, assessment=deferred_plugin(plugin.current, plugin.target))
            rows = (core, plugin)
            dashboard.snapshot = TargetSnapshot(request, request.selection, rows, 'warning', (), False)
            menu.colors.update(success=10, failure=20, warning=30, text=40, muted=50)
            self.assertTrue(dashboard._draw())
            frame = menu.stdscr.frames[-1]
            panel_y = next(y for y, _, text, _ in frame if text == dashboard._plan_heading())
            plan_x = next(x for _, x, text, _ in frame if text == dashboard._plan_heading())
            summary = [(y, x, text, attr) for y, x, text, attr in frame
                       if y == panel_y + 1 and x == plan_x]
            self.assertTrue(any('Cannot determine version' in text for _, _, text, _ in summary))
            for row, expected in ((core, 30), (plugin, 50)):
                row_y = next(y for y, _, text, _ in frame
                             if text.strip() == dashboard._name(row.component))
                target = ('*' if row.target != row.current else '') + row.target
                self.assertTrue(any(y == row_y and text == target and attr == expected
                                    for y, _, text, attr in frame))
            self.assertTrue(any('PostgreSQL' in text and '?' in text and attr == 40
                                for _, _, text, attr in frame))
            self.assertTrue(any('additional requirement' in text for _, _, text, _ in frame))
            self.assertTrue(any(text == '● ' + menu.t('ut_match_unknown') and attr == 30
                                for _, _, text, attr in frame))
            dashboard.cursor = 1
            self.assertTrue(dashboard._draw())
            self.assertEqual(summary, [(y, x, text, attr) for y, x, text, attr in menu.stdscr.frames[-1]
                                       if y == panel_y + 1 and x == plan_x])
            self.assertFalse(dashboard._enabled('execute'))

    def test_upgrade_operations_use_frame_background_and_distinct_disabled_focus(self):
        for language in LANGUAGES:
            for dimensions in ((16, 50), (34, 140)):
                dashboard, menu = self._dashboard(dimensions=dimensions, language=language)
                dashboard.model.reset()
                dashboard.actions_focused = True
                dashboard.action = dashboard._actions().index('review')
                self.assertTrue(dashboard._draw())
                frame = menu.stdscr.frames[-1]
                ops_y = next(y for y, _, text, _ in frame if text == menu.t('ut_operations'))
                self.assertFalse(any(y0 <= ops_y < y1 for _, y0, _, y1 in menu._panels))
                self.assertTrue(any(text == '›' and y > ops_y for y, _, text, _ in frame))
                self.assertFalse(dashboard._enabled('validate'))
                label = menu.t('ut_action_review' + ('_short' if dimensions[1] < 76 else ''))
                self.assertTrue(any(text == f' {label} ' and attr != curses.A_REVERSE
                                    for _, _, text, attr in frame))
                self.assertTrue(any('─' in text and y in (ops_y - 1, ops_y)
                                    for y, _, text, _ in frame))

    def test_real_curses_dashboard_capture(self):
        import errno
        import json
        import os
        import pty
        import select
        import subprocess
        import sys
        import tempfile
        import time

        with tempfile.TemporaryDirectory() as tmp:
            for language, monochrome in (('en', False), ('pt', False), ('en', True), ('pt', True)):
                with self.subTest(language=language, monochrome=monochrome):
                    output = Path(tmp) / f'{language}-{monochrome}.json'
                    master, slave = pty.openpty()
                    env = dict(os.environ, TERM='xterm-256color', LINES='45', COLUMNS='160')
                    env.pop('NO_COLOR', None)
                    if monochrome:
                        env['NO_COLOR'] = '1'
                    proc = None
                    terminal_output = bytearray()
                    try:
                        proc = subprocess.Popen(
                            [sys.executable, '-m', 'tests.upgrade.terminal_dashboard_capture',
                             str(output), language], stdin=slave, stdout=slave, stderr=slave, env=env)
                        os.close(slave)
                        slave = None
                        deadline = time.monotonic() + 20
                        while proc.poll() is None:
                            self.assertLess(time.monotonic(), deadline, 'curses capture timed out')
                            if select.select([master], [], [], 0.1)[0]:
                                try:
                                    terminal_output.extend(os.read(master, 65536))
                                except OSError as exc:
                                    if exc.errno != errno.EIO:
                                        raise
                        while select.select([master], [], [], 0)[0]:
                            try:
                                chunk = os.read(master, 65536)
                            except OSError as exc:
                                if exc.errno != errno.EIO:
                                    raise
                                break
                            if not chunk:
                                break
                            terminal_output.extend(chunk)
                        self.assertEqual(proc.returncode, 0, terminal_output.decode(errors='replace'))
                    finally:
                        if proc is not None and proc.poll() is None:
                            proc.kill()
                            proc.wait()
                        if slave is not None:
                            os.close(slave)
                        os.close(master)
                    frames = json.loads(output.read_text())
                    t = Translator(language)
                    self.assertEqual([(f['height'], f['width']) for f in frames],
                                     [(60, 240), (45, 160), (30, 120), (24, 80), (16, 50), (45, 160),
                                      (60, 240), (30, 120),
                                      (30, 120), (16, 50), (30, 120), (16, 50), (30, 120),
                                      (16, 50), (30, 120), (45, 160), (16, 50), (45, 160),
                                      (16, 50), (30, 120),
                                      (16, 50), (16, 50), (45, 160), (45, 160),
                                      *((16, 50), (30, 120)) * 3,
                                      (16, 50), (30, 120),
                                      (16, 50), (16, 50), (30, 120), (30, 120),
                                      (16, 50), (30, 120), (16, 50), (30, 120),
                                      (30, 120), (30, 120)])
                    low, peak = frames[-2:]
                    self.assertEqual((low['scenario'], peak['scenario']), ('pulse', 'pulse'))
                    self.assertEqual(low['lines'], peak['lines'])
                    running_y = next(y for y, line in enumerate(low['lines'])
                                     if t('nbo_task_state_running') in line)
                    differences = [(y, x) for y, (before, after) in
                                   enumerate(zip(low['attributes'], peak['attributes']))
                                   for x, (a, b) in enumerate(zip(before, after)) if a != b]
                    # inch() is a narrow-character API: on some ncurses builds
                    # the Unicode glyph's bits alias the A_COLOR bits. Require
                    # unchanged attributes everywhere except the live marker,
                    # and verify the actual xterm foreground escapes for it.
                    self.assertEqual([cell for cell in differences if cell != (running_y, 3)], [])
                    if monochrome:
                        self.assertEqual(differences, [])
                    for foreground in (37, 80):
                        pattern = (rb'\x1b\[38;5;' + str(foreground).encode()
                                   + rb'(?:;48;5;234)?m(?:\x1b\[[0-9;]*m)*'
                                   + '●'.encode())
                        if monochrome:
                            self.assertNotRegex(bytes(terminal_output), pattern)
                        else:
                            self.assertRegex(bytes(terminal_output), pattern)
                    for frame in frames[:-2]:
                        self.assertEqual(frame['color'], not monochrome)
                        lines = frame['lines']
                        if frame['scenario'] == 'prerequisites':
                            self.assertTrue(any(t('ut_services') in line for line in lines))
                            self.assertTrue(any('PostgreSQL' in line and '?' in line for line in lines))
                            self.assertFalse(any('Incompatible plugin:' in line for line in lines))
                            self.assertTrue(any('Cannot determine version' in line for line in lines))
                            print(f"Actual prerequisite capture: {language} {frame['width']}x{frame['height']}\\n"
                                  + '\\n'.join(lines))
                            continue
                        if frame['scenario'] == 'findings':
                            self.assertTrue(any('3/3' in line for line in lines))
                            self.assertIn(t('ut_key_continue'), lines[-1])
                            self.assertFalse(any('4.4.0 → 4.4.2' in line for line in lines))
                            self.assertFalse(any('PyPI' in line for line in lines))
                            self.assertFalse(any(t('ut_operations') in line for line in lines))
                            print(f"Actual discovery findings: {language} {frame['width']}x{frame['height']}\\n"
                                  + '\\n'.join(lines))
                            continue
                        if frame['scenario'] == 'release-layout':
                            names = ('netboxlabs-netbox-custom-objects', 'another-long-plugin-name-for-layout')
                            combined = '\n'.join(line for page in frame['pages'] for line in page)
                            self.assertTrue(all(name not in combined for name in names))
                            self.assertIn(t('ut_key_continue'), lines[-1])
                            self.assertEqual(frame['status_attrs'], [frame['expected_status']] * 3)
                            self.assertEqual(frame['offset'], 0)
                            self.assertEqual(len(frame['pages']), 1)
                            print(f"Actual release layout: {language} {frame['width']}x{frame['height']} "
                                  f"status={frame['status_attrs']} data={frame['data_attrs']}\n" + combined)
                            continue
                        if frame['scenario'].startswith('report-'):
                            report = [line for page in frame['pages'] for line in page[3:-3]]
                            self.assertIn(t('ut_issues'), ' '.join(report))
                            self.assertIn('configuration.py.bak', ''.join(line.strip() for line in report))
                            if frame['scenario'] == 'report-evidence':
                                self.assertIn('16.4', ' '.join(report))
                                self.assertIn('>= 15.0', ' '.join(report))
                                self.assertIn('7.2.1', ' '.join(report))
                                if frame['width'] == 160:
                                    self.assertTrue(frame['bold_heading'])
                                    self.assertEqual(frame['status_color'] == frame['value_color'], monochrome)
                            if frame['width'] == 50:
                                self.assertGreater(len(frame['pages']), 1)
                            print(f"Actual report capture: {language} {frame['width']}x{frame['height']} "
                                  f"{frame['scenario']} color={frame['color']}\n"
                                  + '\n'.join(line for page in frame['pages'] for line in page))
                            continue
                        if frame['scenario'].startswith('review-'):
                            body = [line.strip() for page in frame['pages'] for line in page[3:-3]]
                            joined = ' '.join(body)
                            crossing = frame['scenario'] == 'review-crossing'
                            self.assertEqual('NetBox 4.7:' in ' '.join(lines), crossing)
                            self.assertIn(t('upgrade_msg_extension_installed').split('.')[0],
                                          ' '.join(joined.split()))
                            self.assertIn('version-4.7', ''.join(body))
                            self.assertEqual('version-4.4' in ''.join(body), crossing)
                            if frame['width'] == 50:
                                self.assertGreater(len(frame['pages']), 1)
                            continue
                        if frame['scenario'] in ('ltree-guidance', 'mixed-redis-ltree'):
                            body = {}
                            mixed = frame['scenario'] == 'mixed-redis-ltree'
                            for page in frame['pages'][3 if mixed else 2:]:
                                offset = page[-3].partition('-')[0].strip()
                                start = int(offset) if offset.isdigit() else 1
                                body.update((index, line.strip()) for index, line in enumerate(page[3:-3], start))
                            joined = ' '.join(body[index] for index in sorted(body))
                            self.assertIn(t('upgrade_ltree_permission'), joined)
                            self.assertIn(t('upgrade_msg_extension_permission'), joined)
                            observation = ('Synthetic role observation' if mixed else
                                           'Synthetic service and migration role observation')
                            self.assertIn(observation, joined)
                            hint = t('ut_ltree_review_from_plan')
                            self.assertEqual(joined.count(hint), int(frame.get('admin', False)))
                            if mixed:
                                self.assertEqual(joined.count(t('upgrade_msg_prerequisite_redis')), 1)
                                self.assertIn('5.0 / >= 6.0', ' '.join(joined.split()))
                                if frame['admin']:
                                    self.assertLess(joined.index(t('upgrade_ltree_permission')), joined.index(hint))
                                    self.assertLess(joined.index(hint), joined.index(observation))
                            continue
                        if frame['scenario'].startswith('worktree-'):
                            self.assertIn(t('ut_key_continue'), lines[-1])
                            self.assertNotIn(t('ut_key_details'), lines[-1])
                            self.assertNotIn(frame['path'], ' '.join(lines))
                            joined = ' '.join(frame['details'])
                            self.assertIn(frame['path'], joined)
                            self.assertIn(t('ut_refresh_after'), joined)
                            self.assertIn(t('upgrade_inventory_redis_binary', version='7.2.1'), joined)
                            self.assertIn(t('ut_local_scope'), joined)
                            if frame['scenario'] == 'worktree-unavailable':
                                self.assertIn(t('ut_local_pg_unknown'), joined)
                                self.assertIn(t('upgrade_msg_backup_ltree_unknown'), joined)
                            else:
                                self.assertIn(t('ut_backup_version', version='16.4'), joined)
                                self.assertIn(t('upgrade_msg_backup_ltree_installed'), joined)
                            if frame['width'] == 120:
                                path, blocker = (frame['roles'][role] for role in ('path', 'blocker'))
                                self.assertEqual(path == blocker, monochrome)
                            continue
                        if frame['scenario'] == 'discovery':
                            for key in ('nbo_progress_heading', 'nbo_task_header', 'nbo_result_heading'):
                                self.assertTrue(any(t(key) in line for line in lines))
                            self.assertTrue(any('1/3' in line for line in lines))
                            self.assertFalse(any(t('ut_operations') in line for line in lines))
                            self.assertEqual(sum(line.count('○') for line in lines), 1)
                            print(f"Actual discovery capture: {language} {frame['width']}x{frame['height']}"
                                  f" color={frame['color']}\\n" + '\\n'.join(lines))
                            continue
                        operations = next(i for i, line in enumerate(lines) if t('ut_operations') in line)
                        if frame['scenario'] == 'blocked':
                            readiness = next(i for i, line in enumerate(lines)
                                             if t('upgrade_status_blocked') in line)
                            self.assertTrue(any('Incompatible plugin:' in line for line in lines))
                            self.assertTrue(any('plugin-24' in line for line in lines))
                        else:
                            readiness = next(i for i, line in enumerate(lines) if t('ut_no_changes') in line)
                            self.assertTrue(any(t('ut_unchanged') in line for line in lines))
                            self.assertFalse(any('Warning' in line or 'Aviso' in line for line in lines))
                        self.assertLess(operations, readiness)
                        self.assertLess(readiness, frame['height'] - 2)
                        if frame['width'] in (50, 80, 120, 160, 240):
                            print(f"Actual curses capture: {language} {frame['width']}x{frame['height']}"
                                  f" color={frame['color']} scenario={frame['scenario']}\n" + '\n'.join(lines))

    def test_core_first_dashboard_preserves_valid_core_during_plugin_edit(self):
        from concurrent.futures import Future

        dashboard, menu = self._dashboard()
        model = dashboard.model
        result = model.evaluate(model.request('suggest'))
        self.assertTrue(model.accept(result))
        dashboard.snapshot = result
        core = dashboard._rows()[0]
        self.assertEqual(core.assessment.status, 'supported')
        model.select('example-plugin', '1.0.0')
        dashboard.snapshot = None
        dashboard.future = Future()
        self.assertEqual(dashboard._rows()[0], core)
        self.assertEqual(dashboard._rows()[1].assessment.status, 'unchecked')
        model.select(None, model.installed.netbox)
        self.assertEqual(dashboard._rows()[0].assessment.status, 'unchecked')
        self.assertEqual(dashboard._row_status(dashboard._rows()[1]), ('-', 'muted'))
        self.assertFalse(dashboard._enabled('execute'))
        dashboard.future = None
        self.assertIn((menu.t('ut_plugin_deferred'), 'muted'),
                      dashboard._component_lines(dashboard._rows()[1]))

    def test_real_curses_core_first_transitions(self):
        import json
        import tempfile

        from tests.helpers.terminal_capture import run_capture

        with tempfile.TemporaryDirectory() as tmp:
            for language in LANGUAGES:
                for monochrome in (False, True):
                    with self.subTest(language=language, monochrome=monochrome):
                        output = Path(tmp) / f'{language}-{monochrome}.json'
                        run_capture('tests.upgrade.terminal_core_first_capture', output, language, monochrome)
                        frames = json.loads(output.read_text())
                        self.assertEqual(len(frames), 19)
                        for frame in frames:
                            self.assertEqual(frame['color'], not monochrome)
                            if frame['scenario'] == 'details':
                                self.assertIn(Translator(language)('ut_plugin_deferred'), '\\n'.join(frame['lines']))
                            else:
                                self.assertEqual(frame['actual_status'], frame['expected_status'])
                                self.assertEqual(frame['actual_target'], frame['expected_target'])
                                self.assertEqual(frame['actual_attr'], frame['expected_attr'])
                            print(f"Actual core-first capture: {language} {frame['width']}x{frame['height']} "
                                  f"color={frame['color']} scenario={frame['scenario']}\\n" + '\\n'.join(frame['lines']))

    def test_dashboard_validation_stays_on_screen_and_rejects_stale_result(self):
        from concurrent.futures import Future

        dashboard, menu = self._dashboard(dimensions=(16, 50))
        pool = Mock()
        future = Future()
        pool.submit.return_value = future
        dashboard._validate(pool)
        self.assertIs(dashboard.future, future)
        self.assertFalse(dashboard._enabled('execute'))
        self.assertTrue(dashboard._draw())
        self.assertTrue(any(menu.t('ut_validating') in text for _, _, text, _ in menu.stdscr.frames[-1]))
        dashboard.model.reset()
        future.set_result(self.build())
        dashboard._poll(pool)
        self.assertIsNone(dashboard.plan)
        self.assertFalse(dashboard._enabled('execute'))
        self.assertEqual(dashboard.error, menu.t('ut_plan_mismatch'))

    def test_exact_validation_failure_replaces_preliminary_success_and_retry_recovers(self):
        from netbox_ops.plugin_upgrade_paths import Coverage, PathAdvisory, PathFinding, PathKind, Transition

        unknown_path = PathAdvisory(
            Transition('example-plugin', ('example_plugin',), '1.0.0', '2.0.0',
                       '4.4.0', '4.4.2', '3.12.3', '3.12.3'),
            (PathFinding(PathKind.UNKNOWN, 'unknown', 'review'),), Coverage.UNKNOWN, 'identity',
        )
        private = 'config=https://user:secret@example.invalid/\x1b[2J'
        ready = self.build()
        for language in LANGUAGES:
            for dimensions in ((16, 50), (30, 120)):
                for tags, availability, reason_key, action_key, tokens in (
                    (('v4.4.1',), 'unavailable', 'upgrade_path_target_missing',
                     'upgrade_path_review_target', {'version': 'v4.4.2'}),
                    (ReleaseCatalogueError(ReleaseCatalogueReason.TIMEOUT), 'unknown',
                     'upgrade_catalogue_timeout', 'upgrade_catalogue_validate_access', {}),
                    (RuntimeError(private), 'verified', 'ut_validation_error', 'ut_validate_retry', {}),
                ):
                    with self.subTest(language=language, dimensions=dimensions, reason=reason_key):
                        dashboard, menu = self._dashboard(dimensions=dimensions, language=language)
                        model = dashboard.model
                        model.context = replace(model.context, cfg=self.cfg, read_only=True)
                        dashboard.snapshot = model.evaluate(model.request())
                        self.assertTrue(model.accept(dashboard.snapshot))
                        core, plugin = dashboard.snapshot.rows
                        dashboard.snapshot = replace(dashboard.snapshot,
                                                     rows=(core, replace(plugin, plugin_path=unknown_path)))
                        wanted = model.selection
                        self.assertEqual(dashboard._rows()[0].assessment.status, 'supported')
                        dashboard._accept_validation(ready, wanted)
                        self.assertTrue(dashboard._enabled('execute'))

                        with (patch('netbox_ops.upgrade_ui.inspect_git_installation',
                                    return_value=self.installation),
                              patch('netbox_ops.upgrade_ui.inventory_plugins', return_value=self.inventory),
                              patch('netbox_ops.upgrade_ui.probe_server_versions', return_value=('15.2', '7.2')),
                              patch('netbox_ops.upgrade_ui.official_tags', side_effect=[tags, self.context.tags]),
                              patch('netbox_ops.upgrade_ui.build_upgrade_plan',
                                    side_effect=lambda *args, **kwargs: build_upgrade_plan(
                                        *args, **kwargs, reviewer=self.reviewer)),
                              ThreadPoolExecutor(max_workers=1) as pool):
                            dashboard._validate(pool)
                            dashboard.future.result()
                            dashboard._poll(pool)
                            self.assertIsNone(dashboard.plan)
                            self.assertIsNone(dashboard.plan_selection)
                            self.assertFalse(dashboard._enabled('execute'))
                            self.assertEqual(model.selection, wanted)
                            self.assertEqual(dashboard._rows()[0].assessment.availability, availability)
                            reason, action = menu.t(reason_key, **tokens), menu.t(action_key)
                            self.assertEqual(dashboard._readiness()[0], menu.t('upgrade_status_blocked'))
                            self.assertTrue(dashboard._draw())
                            lines = '\n'.join(text for _, _, text, _ in menu.stdscr.frames[-1])
                            self.assertIn(reason, lines)
                            self.assertNotIn('secret', lines)
                            report, folds, focus = dashboard._report(dashboard._rows()[0])
                            detail_lines = [text for text, _ in report]
                            self.assertEqual(detail_lines[focus:focus + 2], [reason, action])
                            self.assertNotIn('secret', str((report, folds)))
                            if availability == 'verified':
                                self.assertIn('example_plugin', str((report, folds)))
                            else:
                                self.assertEqual(dashboard._row_status(dashboard._rows()[1]), ('-', 'muted'))

                            dashboard._validate(pool)
                            dashboard.future.result()
                            dashboard._poll(pool)
                        self.assertEqual(model.selection, wanted)
                        self.assertTrue(dashboard._enabled('execute'))
                        self.assertNotIn(reason, str(dashboard._summary_lines(dashboard._rows())))

    def test_missing_intermediate_has_same_stage_diagnostic_in_async_and_sync_validation(self):
        from netbox_ops.upgrade_targets import TargetModel

        for synchronous in (False, True):
            with self.subTest(synchronous=synchronous):
                dashboard, menu = self._dashboard()
                catalogue = ('v5.0.0', 'v4.7.3', 'v4.4.0')
                context = replace(self.context, tags=catalogue, cfg=self.cfg, read_only=True)
                dashboard.model = TargetModel(context)
                with (patch.dict('netbox_ops.upgrade_plan._LAST_MINOR_BEFORE_MAJOR', {4: 7}),
                      patch('netbox_ops.upgrade_ui.inspect_git_installation', return_value=self.installation),
                      patch('netbox_ops.upgrade_ui.inventory_plugins', return_value=self.inventory),
                      patch('netbox_ops.upgrade_ui.probe_server_versions', return_value=('15.2', '7.2')),
                      patch('netbox_ops.upgrade_ui.official_tags', return_value=('v5.0.0', 'v4.4.0')),
                      patch.object(menu, '_upgrade_job', side_effect=lambda title, worker: worker(Mock())),
                      ThreadPoolExecutor(max_workers=1) as pool):
                    dashboard._validate(None if synchronous else pool)
                    if not synchronous:
                        dashboard.future.result()
                        dashboard._poll(pool)
                self.assertEqual(dashboard.model.selection.netbox, '5.0.0')
                self.assertFalse(dashboard._enabled('execute'))
                self.assertIn((menu.t('upgrade_path_intermediate_missing', version='v4.7.x'), 'failure'),
                              dashboard._overview_lines())
                self.assertIn((menu.t('upgrade_path_review_intermediate'), 'muted'),
                              dashboard._overview_lines())

    def test_edit_clears_previous_validation_failure_and_keeps_noop_neutral(self):
        dashboard, menu = self._dashboard()
        error = ReleaseCatalogueError(ReleaseCatalogueReason.TIMEOUT)
        with (patch('netbox_ops.upgrade_dashboard.make_plan', side_effect=error),
              ThreadPoolExecutor(max_workers=1) as pool):
            dashboard._validate(pool)
            dashboard.future.result()
            dashboard._poll(pool)
            self.assertIn((menu.t('upgrade_catalogue_timeout'), 'failure'),
                          dashboard._overview_lines())
            dashboard.model.reset()
            dashboard._start(pool, 'assess')
            dashboard.future.result()
            dashboard._poll(pool)
        self.assertIn((menu.t('ut_no_changes'), 'muted'), dashboard._overview_lines())
        self.assertNotIn(menu.t('upgrade_catalogue_timeout'), str(dashboard._overview_lines()))
        self.assertFalse(dashboard._enabled('validate'))
        self.assertFalse(dashboard._enabled('execute'))

    def test_failed_release_lookup_keeps_independent_preliminary_blockers(self):
        from netbox_ops.plugin_compatibility import CompatibilityEvidence

        dashboard, menu = self._dashboard()
        model = dashboard.model
        snapshot = model.evaluate(model.request())
        self.assertTrue(model.accept(snapshot))
        core, *plugins = snapshot.rows
        blocker = CompatibilityEvidence('Runtime', 'Installed interpreter outside the supported range', 'blocks')
        assessment = replace(core.assessment, status='conflict', evidence=(blocker,))
        dashboard.snapshot = replace(snapshot, rows=(replace(core, assessment=assessment), *plugins))

        with (patch('netbox_ops.upgrade_dashboard.make_plan',
                    side_effect=ReleaseCatalogueError(ReleaseCatalogueReason.TIMEOUT)),
              patch.object(menu, '_upgrade_job', side_effect=lambda title, worker: worker(Mock()))):
            dashboard._validate()
        core = dashboard._rows()[0]
        self.assertEqual(core.assessment.availability, 'unknown')
        self.assertEqual(core.assessment.status, 'conflict')
        self.assertIn(blocker, core.assessment.evidence)
        self.assertIn((menu.t('upgrade_catalogue_timeout'), 'failure'), dashboard._overview_lines())
        self.assertFalse(dashboard._enabled('execute'))

    def test_catalogue_result_matches_discovery_retry_availability(self):
        from concurrent.futures import Future

        for language in LANGUAGES:
            for failure, suffix in ((ReleaseCatalogueReason.COMMAND_FAILED, '_access'),
                                    (ReleaseCatalogueReason.INVALID, '')):
                with self.subTest(language=language, failure=failure):
                    dashboard, menu = self._dashboard(dimensions=(16, 50), language=language)
                    dashboard.model = dashboard.model.refreshed(replace(self.context, tags=(), release_failure=failure))
                    dashboard._discovery_screen = 'full'
                    dashboard._discovery_states = {'inventory': 'done', 'releases': 'failed', 'assessment': 'running'}
                    reason = (menu.t('upgrade_catalogue_' + failure.value), 'warning')
                    wait = (menu.t('upgrade_catalogue_wait' + suffix), 'muted')
                    retry = (menu.t('upgrade_catalogue_refresh' + suffix), 'muted')
                    pool = Mock()

                    def footer():
                        dashboard._draw_discovery()
                        return ' '.join(text for y, _, text, _ in menu.stdscr.frames[-1] if y == 15).split()

                    dashboard.future = Future()
                    self.assertEqual(dashboard._discovery_result_lines(), [reason, wait])
                    self.assertNotIn('F5', wait[0])
                    self.assertNotIn('F5', footer())
                    self.assertFalse(dashboard._discovery_key(curses.KEY_F5, pool))
                    pool.submit.assert_not_called()

                    dashboard.future = None
                    dashboard._discovery_states['assessment'] = 'done'
                    self.assertEqual(dashboard._discovery_result_lines(full=True), [reason, retry])
                    self.assertIn('F5', footer())
                    self.assertEqual(dashboard._catalogue_lines(), [reason, retry])
                    self.assertIn(retry, dashboard._summary_lines(dashboard._rows()))
                    dashboard._discovery_key(curses.KEY_F5, pool)
                    pool.submit.assert_called_once()

    def test_discovery_retry_retrieves_tags_again_and_preserves_intended_target(self):
        dashboard, menu = self._dashboard()
        dashboard.model.select(None, '4.4.1')
        previous = dashboard.model.selection

        def finish(pool):
            while dashboard.future is not None:
                dashboard.future.result()
                dashboard._poll(pool)

        with (ThreadPoolExecutor(max_workers=1) as pool,
              patch('netbox_ops.upgrade_dashboard.load_config', return_value=self.cfg),
              patch('netbox_ops.upgrade_targets.discover_context', return_value=self.context),
              patch('netbox_ops.upgrade_targets.official_tags', side_effect=[
                  ReleaseCatalogueError(ReleaseCatalogueReason.COMMAND_FAILED), self.context.tags]) as tags):
            dashboard._discover(pool)
            finish(pool)
            self.assertEqual(dashboard._discovery_states['releases'], 'failed')
            self.assertEqual(dashboard.model.selection, previous)
            self.assertEqual(dashboard._rows()[0].assessment.availability, 'unknown')
            self.assertTrue(dashboard._discovery_can_continue())
            expected = (menu.t('upgrade_catalogue_command_failed'), 'warning')
            self.assertIn(expected, dashboard._discovery_result_lines(full=True))
            self.assertFalse(dashboard._discovery_key(curses.KEY_F5, pool))
            finish(pool)

        self.assertEqual(tags.call_count, 2)
        self.assertEqual(dashboard.model.selection, previous)
        self.assertEqual(dashboard._rows()[0].assessment.availability, 'verified')
        self.assertNotIn(expected, dashboard._overview_lines())
        self.assertIsNone(dashboard._discovery_screen)
        self.assertFalse(dashboard._enabled('execute'))

    def test_failed_recalculation_does_not_reuse_previous_review(self):
        dashboard, menu = self._dashboard()
        with (patch('netbox_ops.upgrade_dashboard.make_plan', side_effect=[self.build(), None]),
              patch.object(menu, '_upgrade_job', side_effect=lambda title, worker: worker(Mock())),
              patch('netbox_ops.upgrade_ui.execute_plan') as execute):
            dashboard._validate()
            self.assertTrue(dashboard._enabled('execute'))
            dashboard._validate()
        self.assertIsNone(dashboard.plan)
        self.assertFalse(dashboard._enabled('execute'))
        execute.assert_not_called()

    def test_escape_from_full_review_never_requests_token_or_url(self):
        menu = CursesMenu(FakeScreen(), self.t)
        with (patch.object(menu, '_show_lines', return_value=False) as show,
              patch.object(menu, '_upgrade_input') as prompt,
              patch.object(menu, '_confirm_token') as confirm,
              patch('netbox_ops.upgrade_ui.execute_plan') as execute):
            self.assertFalse(menu._execute_reviewed_upgrade('Upgrade', self.cfg, 'netbox', self.build()))
        self.assertIn('manual recovery', str(show.call_args_list))
        prompt.assert_not_called()
        confirm.assert_not_called()
        execute.assert_not_called()

    def test_minimum_terminal_overview_remains_visible_while_actions_scroll(self):
        for language in LANGUAGES:
            t = Translator(language)
            screen = FakeScreen([curses.KEY_DOWN, curses.KEY_END, 10], dimensions=(16, 50))
            menu = CursesMenu(screen, t)
            overview = netbox_overview(self.context, '4.4.2', {}, self.build(), t, operation='netbox')
            entries = [(f'Action {i}', '') for i in range(12)]
            self.assertEqual(menu._choose('Upgrade', entries, t('upgrade_overview_hint'),
                                          overview=overview), 11)
            for frame in screen.frames:
                self.assertTrue(any('4.4.0' in line and '4.4.2' in line for _, _, line, _ in frame))
                self.assertTrue(any(t('upgrade_plan_status', status='').strip() in line
                                    for _, _, line, _ in frame))
            self.assertTrue(any('Action 11' in line and attr == curses.A_REVERSE
                                for _, _, line, attr in screen.frames[-1]))

    def test_pin_review_cancel_does_not_write(self):
        menu = CursesMenu(FakeScreen(), self.t)
        inventory = replace(self.inventory, proposals=(
            PinProposal('example-plugin', '1.0.0', 1, 'example-plugin\\n', 'example-plugin==1.0.0\\n'),
        ))
        with patch.object(menu, '_choose', side_effect=[0, 2]), patch.object(
            menu, '_show_lines',
        ) as show, patch.object(menu, '_confirm_token', return_value=False), patch(
            'netbox_ops.plugin_pin_ui.apply_pin_review',
        ) as apply:
            self.assertFalse(menu._review_plugin_pins('Pins', inventory))
        apply.assert_not_called()
        self.assertIn('example-plugin==1.0.0', str(show.call_args_list))

    def test_pin_review_applies_only_selected_proposal(self):
        menu = CursesMenu(FakeScreen(), self.t)
        inventory = replace(self.inventory, proposals=(
            PinProposal('example-plugin', '1.0.0', 1, 'example-plugin\\n', 'example-plugin==1.0.0\\n'),
            PinProposal('other-plugin', '2.0.0', None, '', 'other-plugin==2.0.0\\n'),
        ))
        with patch.object(menu, '_choose', side_effect=[4, 2]), patch.object(
            menu, '_show_lines',
        ), patch.object(menu, '_confirm_token', return_value=True), patch(
            'netbox_ops.plugin_pin_ui.apply_pin_review',
        ) as apply:
            self.assertTrue(menu._review_plugin_pins('Pins', inventory))
        review, fingerprint = apply.call_args.args
        self.assertEqual(review.selected, ('other-plugin',))
        self.assertEqual(fingerprint, review.fingerprint)

    def test_authorization_input_is_not_echoed(self):
        screen = FakeScreen([*(ord(c) for c in 'secret'), 10])
        menu = CursesMenu(screen, self.t)
        self.assertEqual(menu._upgrade_input('Upgrade', 'Auth', secret=True), 'secret')
        self.assertFalse(any('secret' in entry[2] for entry in screen.writes))


if __name__ == '__main__':
    unittest.main()



class MigrationEnvironmentCLITests(unittest.TestCase):
    def test_binding_key_failure_reports_safe_diagnostic_and_does_not_claim_success(self):
        from netbox_ops.migration_environment import MigrationEnvironmentError, MigrationEnvironmentReason
        from netbox_ops.upgrade_messages import render_upgrade_message
        from netbox_ops.upgrade_runtime import migration_environment_message

        args = build_parser().parse_args(['upgrade', 'environment', 'init'])
        cfg = replace(Configuration(DEFAULT_UNITS), migration_environment=MigrationEnvironmentPolicy(
            Path('/etc/netbox/credentials.env'), ('NETBOX_DB_PASSWORD',), Path('/etc/custom.json')))
        failure = MigrationEnvironmentError(MigrationEnvironmentReason.KEY_UNSAFE)
        for language in LANGUAGES:
            t = Translator(language)
            with self.subTest(language=language), patch('netbox_ops.cli.load_config', return_value=cfg), patch(
                    'netbox_ops.migration_environment.initialize_binding_key', side_effect=failure) as init, patch(
                    'netbox_ops.services.ExclusiveLock'), patch(
                    'netbox_ops.config.reload_migration_configuration', return_value=cfg), patch(
                    'netbox_ops.upgrade_ui.os.geteuid', return_value=0), redirect_stdout(io.StringIO()) as out, \
                    redirect_stderr(io.StringIO()) as error:
                self.assertEqual(dispatch(args, t), 1)
                init.assert_called_once_with()
                self.assertEqual(out.getvalue(), '')
                self.assertEqual(error.getvalue().strip(),
                                 render_upgrade_message(migration_environment_message(failure), t))

    def test_explicit_key_setup_requires_policy_and_root(self):
        args = build_parser().parse_args(['upgrade', 'environment', 'init'])
        cfg = Configuration(DEFAULT_UNITS)
        policy = MigrationEnvironmentPolicy(Path('/etc/netbox/credentials.env'),
                                            ('NETBOX_DB_PASSWORD',), Path('/etc/custom.json'))
        configured = replace(cfg, migration_environment=policy)
        with patch('netbox_ops.cli.load_config', return_value=cfg) as loader, \
                patch('netbox_ops.migration_environment.initialize_binding_key') as init, \
                patch('netbox_ops.services.ExclusiveLock'), \
                patch('netbox_ops.config.reload_migration_configuration') as reload, \
                patch('netbox_ops.upgrade_ui.os.geteuid', return_value=0) as uid, \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as error:
            self.assertEqual(dispatch(args, Translator('en')), 1)
            init.assert_not_called()
            self.assertIn(Translator('en')('upgrade_environment_policy_required'), error.getvalue())
            loader.return_value = configured
            uid.return_value = 1001
            self.assertEqual(dispatch(args, Translator('en')), 1)
            init.assert_not_called()
            uid.return_value = 0
            init.return_value = True
            self.assertEqual(dispatch(args, Translator('en')), 0)
            reload.assert_called_once_with(configured)
            init.assert_called_once_with()
            init.return_value = False
            self.assertEqual(dispatch(args, Translator('pt')), 0)
            self.assertIn(Translator('en')('upgrade_environment_key_created'), out.getvalue())
            self.assertIn(Translator('pt')('upgrade_environment_key_exists'), out.getvalue())
