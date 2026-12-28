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
        self.stop = stack.enter_context(patch.object(dep, 'require_quiesced_writers'))
        stack.enter_context(patch.object(dep, 'SystemdServices'))
        stack.enter_context(patch.object(dep, 'ExclusiveLock'))
        stack.enter_context(patch.object(dep.os, 'geteuid', return_value=0))
        self.pending = stack.enter_context(patch.object(dep, 'upgrade_recovery_pending', return_value=False))
        self.begin = stack.enter_context(patch.object(dep, 'begin_maintenance'))
        self.finish = stack.enter_context(patch.object(dep, 'finish_maintenance'))
        stack.enter_context(patch.object(dep, 'write_audit'))

    def test_exact_install_and_remove(self):
        for action, old, target, wheels in (
                ('install', snapshot(), b'dulwich==0.24.1\n', (WHEEL,)),
                ('remove', snapshot(b'dulwich==0.24.1\n', True), b'', ())):
            with self.subTest(action=action):
                self.begin.reset_mock()
                self.finish.reset_mock()
                self.pip.reset_mock()
                self.publish.reset_mock()
                review = dep.Plan(action, old, target, wheels)
                self.fresh.return_value = review
                self.read.return_value = target
                self.metadata.return_value = (snapshot(installed=action == 'install').packages, ())
                self.importable.return_value = action == 'install'
                self.assertTrue(dep.execute(review, CFG, review.fingerprint))
                self.begin.assert_called_once()
                self.finish.assert_called_once()
                self.publish.assert_called_once_with(review)
                args = [call.args[1:] for call in self.pip.call_args_list]
                self.assertEqual(args[0], ('check',))
                self.assertEqual(args[-1], ('check',))
                if action == 'install':
                    self.assertIn('--require-hashes', args[1])
                    self.assertIn('--no-deps', args[1])
                else:
                    self.assertEqual(args[1], ('uninstall', '--yes', 'dulwich'))

    def test_stale_review_and_running_service_never_mutate(self):
        review = dep.Plan('install', snapshot(), b'dulwich==0.24.1\n', (WHEEL,))
        self.fresh.return_value = replace(review, requirements=b'# changed\n')
        with self.assertRaisesRegex(dep.OptionalDependencyError, 'optional_stale'):
            dep.execute(review, CFG, review.fingerprint)
        self.fresh.return_value = review
        self.stop.side_effect = RuntimeError
        with self.assertRaisesRegex(dep.OptionalDependencyError, 'optional_stop_writers'):
            dep.execute(review, CFG, review.fingerprint)
        self.begin.assert_not_called()
        self.pip.assert_not_called()
        self.publish.assert_not_called()

    def test_partial_failure_retains_marker_and_requirements(self):
        review = dep.Plan('remove', snapshot(b'dulwich\n', True), b'')
        self.fresh.return_value = review
        self.pip.side_effect = [None, RuntimeError('private output')]
        with self.assertRaisesRegex(dep.OptionalDependencyError, 'optional_partial_failure'):
            dep.execute(review, CFG, review.fingerprint)
        self.begin.assert_called_once()
        self.finish.assert_not_called()
        self.publish.assert_not_called()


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


class UITests(unittest.TestCase):
    def test_cli_preview_never_applies(self):
        review = dep.Plan('install', snapshot(), b'dulwich==0.24.1\n', (WHEEL,))
        with patch.object(ui.os, 'geteuid', return_value=0), patch.object(dep, 'plan', return_value=review), \
                patch.object(dep, 'execute') as execute, patch('netbox_ops.cli.load_config', return_value=CFG):
            with redirect_stdout(io.StringIO()) as output:
                result = dispatch(build_parser().parse_args(['optional-dependencies', 'install']), Translator('en'))
            self.assertEqual(result, 0)
            self.assertIn(review.fingerprint, output.getvalue())
            execute.assert_not_called()

    def test_tui_cancel_never_applies(self):
        review = dep.Plan('remove', snapshot(b'dulwich\n', True), b'')
        menu = MagicMock(t=Translator('pt'))
        menu._choose.side_effect = [1, None]
        menu._confirm_token.return_value = False
        with patch.object(ui.os, 'geteuid', return_value=0), patch.object(dep, 'inspect', return_value=review.snapshot), \
                patch.object(dep, 'plan', return_value=review), patch.object(dep, 'execute') as execute:
            ui.run_tui(menu, CFG)
        execute.assert_not_called()
        self.assertEqual(menu._confirm_token.call_args.args[2], 'REMOVE GIT')
