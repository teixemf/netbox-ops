"""Non-disclosing credential discovery and native systemd transport."""
import json
import pickle
import subprocess
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from netbox_ops.migration_environment import ServiceCredentials, parse_application_allowlist
from netbox_ops.restore_environment import (
    NativeCredential, NetBoxRuntime, RuntimeErrorSafe, _configured_context,
    _source, _systemd_environment_file, run_application,
)


class EnvironmentFileTests(unittest.TestCase):
    def test_literal_systemd_values_and_continuations(self):
        raw = (
            b'# continued comment \\\nNETBOX_DB_PASSWORD=ignored\n'
            b'NETBOX_DB_PASSWORD=hello\\ world  $NAME  \n'
            b'NETBOX_SECRET_KEY="one\\$two"\' three\n4\'\n'
            b'NETBOX_REDIS_PASSWORD=keep\\\nnext\n'
            b'PLUGIN_PASSWORD="literal\\q"\n'
        )
        self.assertEqual(_systemd_environment_file(raw, frozenset({
            'NETBOX_DB_PASSWORD', 'NETBOX_SECRET_KEY', 'NETBOX_REDIS_PASSWORD', 'PLUGIN_PASSWORD',
        })), {'NETBOX_DB_PASSWORD': 'hello world  $NAME', 'NETBOX_SECRET_KEY': 'one$two three\n4',
              'NETBOX_REDIS_PASSWORD': 'keepnext', 'PLUGIN_PASSWORD': 'literal\\q'})

    def test_malformed_input_never_appears_in_diagnostics(self):
        with self.assertRaises(RuntimeErrorSafe) as caught:
            _systemd_environment_file(b'NETBOX_SECRET_KEY="CANARY-PRIVATE', frozenset({'NETBOX_SECRET_KEY'}))
        self.assertNotIn('CANARY-PRIVATE', str(caught.exception))

    def test_allowlist_rejects_runtime_and_tool_controls(self):
        self.assertEqual(parse_application_allowlist(['NETBOX_PLUGIN_TOKEN', 'MY_PLUGIN_HOST']),
                         ('MY_PLUGIN_HOST', 'NETBOX_PLUGIN_TOKEN'))
        for name in ('PATH', 'BASH_ENV', 'NBO_STAGE_DATABASE', 'LD_PRELOAD', 'PYTHONPATH',
                     'NETBOX_CONFIGURATION', 'DJANGO_SETTINGS_MODULE', 'GIT_SSH_COMMAND', 'PIP_CONFIG_FILE'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                parse_application_allowlist([name])

    def test_unsafe_privileged_source_is_refused(self):
        with self.assertRaisesRegex(RuntimeErrorSafe, 'Unsafe'):
            _source(Path('/proc/self/status'), read=True)


class EffectiveUnitTests(unittest.TestCase):
    def test_typed_effective_properties_merge_environment_and_native_credentials(self):
        root = '/etc/netbox'
        supplied = {
            'Environment': ['NETBOX_DB_PASSWORD=earlier', 'NETBOX_REDIS_PASSWORD=old'],
            'EnvironmentFiles': [[root + '/one', False], [root + '/nope', True], [root + '/two', False]],
            'UnsetEnvironment': ['NETBOX_REDIS_PASSWORD=old'],
            'PassEnvironment': [],
            'ExecMainStartTimestamp': 10,
            'LoadCredential': [['db', root + '/plain']],
            'LoadCredentialEncrypted': [['key', root + '/encrypted']],
            'SetCredential': [], 'SetCredentialEncrypted': [], 'ImportCredential': [],
        }
        client = Mock(return_value=subprocess.CompletedProcess([], 0, 'systemd 255\n', ''))
        sources = {
            'one': ((1,), b'NETBOX_DB_PASSWORD=one\nPLUGIN_TOKEN=one\n'),
            'nope': ((), None),
            'two': ((2,), b'NETBOX_DB_PASSWORD=two\n'),
            'plain': ((3,), None), 'encrypted': ((4,), None),
        }

        def effective(_, unit, fields):
            self.assertEqual(unit, 'netbox.service')
            self.assertEqual(fields['EnvironmentFiles'], 'a(sb)')
            self.assertEqual(fields['LoadCredentialEncrypted'], 'a(ss)')
            return supplied

        with (patch('netbox_ops.restore_environment._bus_values', side_effect=effective),
              patch('netbox_ops.restore_environment._source', side_effect=lambda path, **_: sources[path.name])):
            environment, credentials, revisions, providers, _ = _configured_context(
                client, 'netbox.service', frozenset({'NETBOX_DB_PASSWORD', 'NETBOX_REDIS_PASSWORD', 'PLUGIN_TOKEN'}),
            )
        self.assertEqual(environment, {'NETBOX_DB_PASSWORD': 'two', 'PLUGIN_TOKEN': 'one'})
        self.assertEqual(tuple(entry.name for entry in credentials), ('db', 'key'))
        self.assertEqual(len(revisions), 3)
        self.assertEqual(set(providers), {'Environment', 'EnvironmentFile', 'LoadCredential', 'LoadCredentialEncrypted'})

    def test_old_version_rejects_ignored_credential_declaration(self):
        client = Mock(return_value=subprocess.CompletedProcess([], 0, 'systemd 249\n', ''))
        with (patch.object(Path, 'resolve', return_value=Path('/etc/systemd/system/netbox.service')),
              patch('netbox_ops.restore_environment._source',
                    return_value=((1,), b'[Service]\nLoadCredentialEncrypted=key:/etc/key.cred\n'))):
            with self.assertRaisesRegex(RuntimeErrorSafe, 'version'):
                _configured_context(client, 'netbox.service', frozenset(), ('/etc/systemd/system/netbox.service',))
        client.assert_called_once()


class ApplicationTransportTests(unittest.TestCase):
    def setUp(self):
        self.canary = 'synthetic secret $HOME'
        self.runtime = NetBoxRuntime('netbox', Path('/opt/netbox/venv/bin/python'), Path('/opt/netbox/netbox'),
                                     {'NETBOX_DB_PASSWORD': self.canary}, uid=123, gid=124, groups=(124, 125))

    def test_direct_runtime_is_unprivileged_and_does_not_inherit_the_caller(self):
        runner = Mock(return_value=subprocess.CompletedProcess([], 0))
        with patch.dict('os.environ', {'PYTHONPATH': '/unsafe', 'PIP_INDEX_URL': 'unsafe', 'PATH': '/unsafe'}):
            run_application(self.runtime, ['-c', 'pass'], runner=runner, capture=False)
        command, = runner.call_args.args
        self.assertNotIn(self.canary, repr(command))
        opts = runner.call_args.kwargs
        self.assertEqual((opts['user'], opts['group'], opts['extra_groups']), (123, 124, [124, 125]))
        self.assertEqual(opts['env']['NETBOX_DB_PASSWORD'], self.canary)
        self.assertNotIn('PYTHONPATH', opts['env'])
        self.assertNotIn('PIP_INDEX_URL', opts['env'])
        self.assertNotIn(self.canary, repr(self.runtime))
        with self.assertRaises(TypeError):
            pickle.dumps(self.runtime)

    def test_native_credential_arguments_and_cleanup_on_failure(self):
        credential = NativeCredential('LoadCredentialEncrypted', 'netbox-key', Path('/etc/key.cred'), (10,))
        runtime = replace(self.runtime, credentials=(credential,))
        native = Mock()

        def run(command, **kwargs):
            self.assertEqual(command[0], 'systemd-run')
            self.assertIn('--property=LoadCredentialEncrypted=netbox-key:/etc/key.cred', command)
            self.assertIn('--property=User=123', command)
            self.assertNotIn(self.canary, repr(command))
            self.assertTrue(kwargs['capture_pipes'])
            self.assertEqual(json.load(kwargs['stdin'])['environment']['NETBOX_DB_PASSWORD'], self.canary)
            raise subprocess.TimeoutExpired('private command', 1)

        native.side_effect = run
        with (patch('netbox_ops.restore_environment._source', return_value=((10,), None)),
              patch('netbox_ops.restore_environment.run_isolated_discovery', native),
              patch('netbox_ops.restore_environment._stop_credential_unit') as stop):
            with self.assertRaises(RuntimeErrorSafe) as caught:
                run_application(runtime, ['-c', 'pass'])
        self.assertNotIn('private command', str(caught.exception))
        stop.assert_called_once()
        self.assertIn('--unit=' + stop.call_args.args[0], native.call_args.args[0])

    def test_native_credential_setup_diagnostics_are_redacted(self):
        credential = NativeCredential('LoadCredential', 'db', Path('/etc/key'), (10,))
        runtime = replace(self.runtime, credentials=(credential,))
        for status, stderr, label in (
            (208, self.canary, 'standard input'),
            (226, self.canary, 'mount namespace'),
            (1, 'Failed to start transient service unit: ' + self.canary, 'transient unit support'),
        ):
            with (self.subTest(status=status),
                  patch('netbox_ops.restore_environment._source', return_value=((10,), None)),
                  patch('netbox_ops.restore_environment.run_isolated_discovery',
                        return_value=subprocess.CompletedProcess([], status, '', stderr)),
                  patch('netbox_ops.restore_environment._stop_credential_unit') as stop):
                with self.assertRaisesRegex(RuntimeErrorSafe, label) as error:
                    run_application(runtime, ['-c', 'pass'])
                self.assertNotIn(self.canary, str(error.exception))
                stop.assert_called_once()

    def test_web_rq_mismatch_and_plan_rotation_never_serialize_credential_values(self):
        services = ServiceCredentials()
        services.observe_runtime('netbox', self.runtime)
        other = replace(self.runtime, environment={'NETBOX_DB_PASSWORD': 'new-value'})
        with self.assertRaisesRegex(Exception, 'credentials differ'):
            services.observe_runtime('netbox-rq', other)
        second = ServiceCredentials()
        second.observe_runtime('netbox', other)
        first_binding = services.binding(bytes(32), 'db-identity', ())
        self.assertNotEqual(first_binding, second.binding(bytes(32), 'db-identity', ()))
        self.assertNotIn(self.canary, repr(first_binding))
