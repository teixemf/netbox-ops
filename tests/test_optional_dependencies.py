"""Git optional dependency review and guarded mutation, without production services."""
from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

from netbox_ops import optional_dependencies as dep
from netbox_ops import optional_dependency_ui as ui
from netbox_ops.cli import build_parser, dispatch
from netbox_ops.config import Configuration, DEFAULT_UNITS
from netbox_ops.i18n import Translator
from netbox_ops.upgrade_discovery import GitNetBoxInstallation

CORE = b'django==5.2.9\n'
WHEEL = ('dulwich', '0.24.1', 'a' * 64)
CFG = Configuration(DEFAULT_UNITS)


def snapshot(local=None, installed=False, consumers=()):
    root = Path('/opt/netbox')
    installation = GitNetBoxInstallation(root, '4.7.5', 'a' * 40, 'v4.7.5', 'HEAD',
                                         'https://github.com/netbox-community/netbox',
                                         root / 'venv/bin/python', '3.12.1', (), ())
    packages = (('django', '5.2.9'), ('dulwich', '0.24.1')) if installed else (('django', '5.2.9'),)
    return dep.Snapshot(installation, CORE, local, packages, consumers, installed)


class PlanningTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.inspect = stack.enter_context(patch.object(dep, 'inspect'))
        self.resolve = stack.enter_context(patch.object(dep, '_resolve', return_value=(WHEEL,)))
        self.sources = stack.enter_context(patch.object(dep, '_verify_no_sources'))
        stack.enter_context(patch.object(dep, '_runtimes', return_value=()))

    def test_create_and_preserve_unrelated_lines(self):
        for raw, expected in ((None, b'dulwich==0.24.1\n'),
                              (b'# local\r\ndjango==5.2.9', b'# local\r\ndjango==5.2.9\r\ndulwich==0.24.1\r\n')):
            with self.subTest(raw=raw):
                self.inspect.return_value = snapshot(raw)
                plan = dep.plan('install', CFG)
                self.assertEqual(plan.requirements, expected)
                self.assertEqual(plan.wheels, (WHEEL,))
                self.assertTrue(plan.changed)

    def test_existing_bare_and_pin_preserved(self):
        for raw in (b'dulwich # operator\n', b'dulwich==0.24.1 # operator\n'):
            with self.subTest(raw=raw):
                self.inspect.return_value = snapshot(raw, installed=True)
                self.assertFalse(dep.plan('install', CFG).changed)
        self.resolve.assert_not_called()

    def test_persist_an_already_installed_package_without_pip(self):
        self.inspect.return_value = snapshot(installed=True)
        self.assertEqual(dep.plan('install', CFG).requirements, b'dulwich==0.24.1\n')
        self.resolve.assert_not_called()

    def test_conflicting_pin_duplicate_or_include_blocked(self):
        for raw in (b'dulwich==0.24.2\n', b'dulwich\ndulwich\n', b'-r other.txt\n', b'dulwich[extra]\n'):
            self.inspect.return_value = snapshot(raw, installed=True)
            with self.subTest(raw=raw), self.assertRaises(dep.OptionalDependencyError):
                dep.plan('install', CFG)

    def test_remove_preserves_other_lines_and_is_idempotent(self):
        raw = b'# comment\r\ndulwich==0.24.1\r\ndjango==5.2.9\r\n'
        self.inspect.return_value = snapshot(raw, installed=True)
        review = dep.plan('remove', CFG)
        self.assertEqual(review.requirements, b'# comment\r\ndjango==5.2.9\r\n')
        self.sources.assert_called_once()
        self.inspect.return_value = snapshot(review.requirements)
        self.assertFalse(dep.plan('remove', CFG).changed)

    def test_remove_local_only_and_absent_file(self):
        self.inspect.return_value = snapshot(b'dulwich\n')
        self.assertEqual(dep.plan('remove', CFG).requirements, b'')
        self.inspect.return_value = snapshot()
        self.assertFalse(dep.plan('remove', CFG).changed)

    def test_remove_blocks_shared_and_configured_sources(self):
        self.inspect.return_value = snapshot(b'dulwich\n', True, ('plugin',))
        with self.assertRaisesRegex(dep.OptionalDependencyError, 'optional_shared_dependency'):
            dep.plan('remove', CFG)
        self.sources.assert_not_called()
        self.inspect.return_value = snapshot(b'dulwich\n', True)
        for key in ('optional_sources_present', 'optional_sources_unknown'):
            self.sources.side_effect = dep.OptionalDependencyError(key)
            with self.assertRaisesRegex(dep.OptionalDependencyError, key):
                dep.plan('remove', CFG)

    def test_fingerprint_changes_with_requirements_and_resolution(self):
        self.inspect.return_value = snapshot()
        first = dep.plan('install', CFG)
        self.inspect.return_value = snapshot(b'# changed\n')
        second = dep.plan('install', CFG)
        self.assertNotEqual(first.fingerprint, second.fingerprint)
        self.resolve.return_value = (('dulwich', '0.24.1', 'b' * 64),)
        self.assertNotEqual(second.fingerprint, dep.plan('install', CFG).fingerprint)


class MetadataTests(unittest.TestCase):
    def test_conditional_reverse_dependencies_conservatively_counted(self):
        payload = {'version': '1', 'installed': [
            {'metadata': {'name': 'Dulwich', 'version': '0.24.1'}},
            {'metadata': {'name': 'My_Plugin', 'version': '1.0', 'requires_dist': ['dulwich>=0.1; extra == "git"']}},
        ]}
        with patch.object(dep, '_pip', return_value=json.dumps(payload)):
            self.assertEqual(dep._metadata(snapshot().installation),
                             ((('dulwich', '0.24.1'), ('my-plugin', '1.0')), ('my-plugin',)))

    def test_reject_duplicate_metadata(self):
        payload = {'version': '1', 'installed': [
            {'metadata': {'name': 'Dulwich', 'version': '1.0'}},
            {'metadata': {'name': 'dulwich', 'version': '2.0'}},
        ]}
        with patch.object(dep, '_pip', return_value=json.dumps(payload)):
            with self.assertRaisesRegex(dep.OptionalDependencyError, 'optional_metadata_unknown'):
                dep._metadata(snapshot().installation)

    def test_resolution_does_not_replace_installed_package(self):
        def pip(_installation, *args):
            report = Path(args[args.index('--report') + 1])
            report.write_text(json.dumps({'version': '1', 'install': [
                {'metadata': {'name': 'django', 'version': '5.2.10'},
                 'download_info': {'url': 'https://files.pythonhosted.org/django.whl',
                                   'archive_info': {'hashes': {'sha256': 'a' * 64}}}},
            ]}))
            return ''
        with patch.object(dep, '_pip', side_effect=pip):
            with self.assertRaisesRegex(dep.OptionalDependencyError, 'optional_resolution_failed'):
                dep._resolve(snapshot(), dep.PACKAGE)


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.fresh = stack.enter_context(patch.object(dep, 'plan'))
        self.pip = stack.enter_context(patch.object(dep, '_pip'))
        self.metadata = stack.enter_context(patch.object(dep, '_metadata'))
        self.importable = stack.enter_context(patch.object(dep, '_can_import'))
        self.publish = stack.enter_context(patch.object(dep, '_publish'))
        self.read = stack.enter_context(patch.object(dep, '_read_requirements'))
        self.sources = stack.enter_context(patch.object(dep, '_verify_no_sources'))
        self.systemd = stack.enter_context(patch.object(dep, 'SystemdServices')).return_value
        self.active = {'netbox', 'netbox-rq'}
        from netbox_ops.services import ServiceState
        self.systemd.status.side_effect = lambda names: [
            ServiceState(n, n, 'loaded', 'active' if n in self.active else 'inactive', '', '') for n in names]
        self.systemd.stop.side_effect = lambda names: self.active.difference_update(names)
        self.systemd.start.side_effect = lambda names: self.active.update(names)
        stack.enter_context(patch.object(dep, 'ExclusiveLock'))
        stack.enter_context(patch.object(dep.os, 'geteuid', return_value=0))
        self.pending = stack.enter_context(patch.object(dep, 'upgrade_recovery_pending', return_value=False))
        self.begin = stack.enter_context(patch.object(dep, 'begin_maintenance'))
        self.finish = stack.enter_context(patch.object(dep, 'finish_maintenance'))
        stack.enter_context(patch.object(dep, 'write_audit'))

    def prepare(self, action):
        old = snapshot(b'dulwich==0.24.1\n', True) if action == 'remove' else snapshot()
        target = b'' if action == 'remove' else b'dulwich==0.24.1\n'
        review = dep.Plan(action, old, target, (WHEEL,) if action == 'install' else (),
                          (WHEEL,) if action == 'remove' else ())
        self.fresh.return_value = review
        self.read.return_value = target
        self.metadata.return_value = (snapshot(installed=action == 'install').packages, ())
        self.importable.return_value = action == 'install'
        return review

    def test_exact_install_and_remove_restore_active_subset(self):
        for action, active in (('install', {'netbox', 'netbox-rq'}),
                               ('remove', {'netbox'}), ('install', set()), ('remove', {'netbox-rq'})):
            with self.subTest(action=action, active=active):
                self.active = set(active)
                for mock in (self.begin, self.finish, self.pip, self.publish, self.systemd):
                    mock.reset_mock()
                review = self.prepare(action)
                self.assertTrue(dep.execute(review, CFG, review.fingerprint))
                self.assertEqual(self.active, active)
                self.begin.assert_called_once()
                self.finish.assert_called_once()
                self.publish.assert_called_once_with(review)
                args = [call.args[1:] for call in self.pip.call_args_list]
                self.assertEqual(args[0], ('check',))
                self.assertEqual(args[1][0], 'download')
                self.assertIn('--require-hashes', args[1])
                self.assertEqual(args[-1], ('check',))
                if action == 'install':
                    self.assertIn('--no-index', args[2])
                    self.assertIn('--require-hashes', args[2])
                    self.assertIn('--no-deps', args[2])
                else:
                    self.assertEqual(args[2], ('uninstall', '--yes', 'dulwich'))
                if active:
                    self.systemd.stop.assert_called_once_with(dep.order_services('stop', active))
                    self.systemd.start.assert_called_once_with(dep.order_services('start', active))
                else:
                    self.systemd.stop.assert_not_called()
                    self.systemd.start.assert_not_called()

    def test_stale_review_and_download_failure_never_mutate(self):
        review = self.prepare('install')
        self.fresh.return_value = replace(review, requirements=b'# changed\n')
        with self.assertRaisesRegex(dep.OptionalDependencyError, 'optional_stale'):
            dep.execute(review, CFG, review.fingerprint)
        self.fresh.return_value = review
        self.pip.side_effect = [None, dep.OptionalDependencyError('optional_pip_failed')]
        with self.assertRaisesRegex(dep.OptionalDependencyError, 'optional_pip_failed'):
            dep.execute(review, CFG, review.fingerprint)
        self.begin.assert_not_called()
        self.systemd.stop.assert_not_called()
        self.publish.assert_not_called()

    def test_failed_install_rolls_back_and_restarts(self):
        review = self.prepare('install')
        self.pip.side_effect = [None, None, RuntimeError('private output'), None, None]
        self.metadata.return_value = (review.snapshot.packages, ())
        self.importable.return_value = False
        self.read.return_value = None
        with self.assertRaisesRegex(dep.OptionalDependencyError, 'optional_rolled_back'):
            dep.execute(review, CFG, review.fingerprint)
        self.assertIn(('uninstall', '--yes', 'dulwich'), [c.args[1:] for c in self.pip.call_args_list])
        self.assertEqual(self.active, {'netbox', 'netbox-rq'})
        self.finish.assert_called_once()

    def test_failed_remove_recovers_cached_wheel_and_original_requirements(self):
        review = self.prepare('remove')
        self.pip.side_effect = [None, None, None, RuntimeError('verification'), None, None]
        self.metadata.return_value = (review.snapshot.packages, ())
        self.importable.return_value = True
        self.read.side_effect = [review.requirements, review.snapshot.local]
        with self.assertRaisesRegex(dep.OptionalDependencyError, 'optional_rolled_back'):
            dep.execute(review, CFG, review.fingerprint)
        args = [c.args[1:] for c in self.pip.call_args_list]
        self.assertIn('--force-reinstall', args[4])
        self.assertIn('--no-index', args[4])
        self.assertEqual(self.publish.call_args.args[0].requirements, review.snapshot.local)
        self.assertEqual(self.active, {'netbox', 'netbox-rq'})
        self.finish.assert_called_once()

    def test_service_restart_failure_rolls_back_after_persistence(self):
        review = self.prepare('install')
        def start(names):
            if self.systemd.start.call_count == 1:
                self.active.add('netbox')
                raise RuntimeError('RQ start failed')
            self.active.update(names)
        self.systemd.start.side_effect = start
        self.metadata.side_effect = [(snapshot(installed=True).packages, ()),
                                     (review.snapshot.packages, ())]
        self.importable.side_effect = [True, False]
        self.read.side_effect = [review.requirements, review.requirements, None]
        with self.assertRaisesRegex(dep.OptionalDependencyError, 'optional_rolled_back'):
            dep.execute(review, CFG, review.fingerprint)
        self.assertEqual(self.active, {'netbox', 'netbox-rq'})
        self.assertIsNone(self.publish.call_args.args[0].requirements)
        self.assertEqual(self.systemd.start.call_count, 2)
        self.finish.assert_called_once()

    def test_stop_failure_restores_partially_stopped_services(self):
        review = self.prepare('install')
        def stop(names):
            self.active.remove('netbox-rq')
            raise RuntimeError('netbox stop failed')
        self.systemd.stop.side_effect = stop
        with self.assertRaisesRegex(dep.OptionalDependencyError, 'optional_rolled_back'):
            dep.execute(review, CFG, review.fingerprint)
        self.assertEqual(self.active, {'netbox', 'netbox-rq'})
        self.systemd.start.assert_called_once_with(['netbox-rq'])
        self.publish.assert_not_called()
        self.finish.assert_called_once()

    def test_no_change_does_not_touch_services(self):
        old = snapshot(b'dulwich==0.24.1\n', True)
        review = dep.Plan('install', old, old.local)
        self.fresh.return_value = review
        self.assertFalse(dep.execute(review, CFG, review.fingerprint))
        self.begin.assert_not_called()
        self.pip.assert_not_called()
        self.systemd.status.assert_not_called()

    def test_unverified_rollback_retains_marker(self):
        review = self.prepare('remove')
        self.pip.side_effect = [None, None, RuntimeError('private output'), RuntimeError('rollback')]
        with self.assertRaisesRegex(dep.OptionalDependencyError, 'optional_partial_failure'):
            dep.execute(review, CFG, review.fingerprint)
        self.begin.assert_called_once()
        self.finish.assert_not_called()
        self.systemd.start.assert_not_called()
        self.assertEqual(self.active, set())

    def test_source_created_after_approval_restores_services_without_mutation(self):
        review = self.prepare('remove')
        self.sources.side_effect = dep.OptionalDependencyError('optional_sources_present')
        with self.assertRaisesRegex(dep.OptionalDependencyError, 'optional_sources_present'):
            dep.execute(review, CFG, review.fingerprint)
        self.assertEqual(self.active, {'netbox', 'netbox-rq'})
        self.assertEqual([c.args[1] for c in self.pip.call_args_list], ['check', 'download'])
        self.finish.assert_called_once()


class PublishTests(unittest.TestCase):
    def test_atomic_publish_rejects_stale_then_preserves_other_bytes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            old = b'# comment\n'
            path = root / 'local_requirements.txt'
            path.write_bytes(old)
            snap = snapshot(old)
            snap = replace(snap, installation=replace(snap.installation, root=root))
            review = dep.Plan('install', snap, old + b'dulwich==0.24.1\n', (WHEEL,))
            # Root ownership is independently enforced by _read_requirements.
            with patch.object(dep, '_read_requirements', side_effect=[b'stale', old]):
                with self.assertRaisesRegex(dep.OptionalDependencyError, 'optional_stale'):
                    dep._publish(review)
                with patch.object(dep.os, 'fchown'):
                    dep._publish(review)
            self.assertEqual(path.read_bytes(), review.requirements)


    def test_publish_restores_absence(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            raw = b'dulwich==0.24.1\n'
            path = root / 'local_requirements.txt'
            path.write_bytes(raw)
            snap = snapshot(raw, True)
            snap = replace(snap, installation=replace(snap.installation, root=root))
            with patch.object(dep, '_read_requirements', return_value=raw):
                dep._publish(dep.Plan('remove', snap, None))
            self.assertFalse(path.exists())


class UITests(unittest.TestCase):
    def test_cli_preview_never_applies(self):
        review = dep.Plan('install', snapshot(), b'dulwich==0.24.1\n', (WHEEL,))
        with patch.object(ui.os, 'geteuid', return_value=0), patch.object(dep, 'plan', return_value=review), \
                patch.object(dep, 'execute') as execute, patch('netbox_ops.cli.load_config', return_value=CFG):
            with redirect_stdout(io.StringIO()) as output:
                result = dispatch(build_parser().parse_args(['optional-features', 'install']), Translator('en'))
            self.assertEqual(result, 0)
            self.assertIn(review.fingerprint, output.getvalue())
            execute.assert_not_called()

    def test_legacy_cli_alias_and_menu_names(self):
        self.assertEqual(build_parser().parse_args(['optional-dependencies', 'status']).action, 'status')
        self.assertEqual(Translator('en')('optional_title'), 'Optional features')
        self.assertEqual(Translator('pt')('optional_title'), 'Funcionalidades opcionais')

    def test_review_only_lists_dulwich_once_and_hides_fingerprint(self):
        review = dep.Plan('install', snapshot(), b'dulwich==0.24.1\n', (WHEEL,))
        for lang in ('en', 'pt'):
            lines = '\n'.join(line for line, _ in ui.plan_lines(review, Translator(lang)))
            self.assertEqual(lines.count('dulwich==0.24.1'), 1)
            self.assertNotIn(review.fingerprint, lines)

    def test_tui_cancel_never_applies(self):
        cases = (
            ('en', 0, 'YES', dep.Plan('install', snapshot(), b'dulwich==0.24.1\n', (WHEEL,))),
            ('pt', 1, 'SIM', dep.Plan('remove', snapshot(b'dulwich\n', True), b'')),
        )
        for language, choice, token, review in cases:
            with self.subTest(action=review.action):
                t = Translator(language)
                menu = MagicMock(t=t)
                menu._choose.side_effect = [choice, None]
                menu._confirm_token.return_value = False
                menu._progress_job.side_effect = lambda title, worker, *, waiting: worker(None)
                with patch.object(ui.os, 'geteuid', return_value=0), \
                        patch.object(dep, 'inspect', return_value=review.snapshot), \
                        patch.object(dep, 'plan', return_value=review) as plan, \
                        patch.object(dep, 'execute') as execute:
                    ui.run_tui(menu, CFG)
                plan.assert_called_once_with(review.action, CFG)
                execute.assert_not_called()
                self.assertEqual([call.kwargs['waiting'] for call in menu._progress_job.call_args_list], [
                    t('optional_loading_status'),
                    t('optional_loading_plan', action=t('optional_' + review.action)),
                    t('optional_loading_status'),
                ])
                self.assertEqual(menu._confirm_token.call_args.args[2], token)
                self.assertNotIn(review.fingerprint, str(menu._confirm_token.call_args))
