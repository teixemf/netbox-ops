"""Security primitives in disposable root-owned fixtures; no live services."""
from __future__ import annotations

import os
import pickle
import secrets
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from netbox_ops.migration_environment import (
    CREDENTIAL_NAMES, MAX_DECLARATIONS, MAX_SOURCE_BYTES, MAX_VALUE_BYTES,
    MigrationEnvironmentBinding, MigrationEnvironmentError, MigrationEnvironmentPolicy,
    MigrationEnvironmentReason, MigrationEnvironmentSnapshot, clean_upgrade_environment,
    initialize_binding_key, parse_policy, resolve_migration_environment, trusted_discovery_executable,
)


@unittest.skipUnless(os.geteuid() == 0, 'disposable root fixture required')
class MigrationEnvironmentTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir='/root', prefix='nbo-env-test-')
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.source = self.directory / 'credentials.env'
        self.key = self.directory / 'binding.key'
        self.config = self.directory / 'config.json'
        self.canary = 'synthetic-$LITERAL!-' + secrets.token_hex(8)
        self.policy = parse_policy(
            {'file': str(self.source), 'allow': ['NETBOX_DB_PASSWORD']}, self.config,
        )
        self.write(f"NETBOX_DB_PASSWORD='{self.canary}'\n"
                   'NETBOX_SECRET_KEY=synthetic-unselected\n'
                   'BASH_ENV=/untrusted\nPYTHONPATH=/untrusted\n')
        self.assertTrue(initialize_binding_key(self.key))

    def write(self, text):
        self.source.write_bytes(text.encode('utf-8') if isinstance(text, str) else text)
        self.source.chmod(0o600)

    def resolve(self, policy=None):
        return resolve_migration_environment(policy or self.policy, key_path=self.key)

    def assert_reason(self, reason, operation):
        with self.assertRaises(MigrationEnvironmentError) as caught:
            operation()
        self.assertIs(caught.exception.reason, reason)
        self.assertNotIn(self.canary, str(caught.exception))
        return caught.exception

    def test_policy_validation(self):
        for data in ({}, {'file': 'relative', 'allow': ['NETBOX_DB_PASSWORD']},
                     {'file': '/etc/../secret', 'allow': ['NETBOX_DB_PASSWORD']},
                     {'file': str(self.source), 'allow': []},
                     {'file': str(self.source), 'allow': ['NETBOX_DB_PASSWORD'] * 2},
                     {'file': str(self.source), 'allow': ['NETBOX_CONFIGURATION']},
                     {'file': str(self.source), 'allow': ['PATH']},
                     {'file': str(self.source), 'allow': [[]]},
                     {'file': str(self.source), 'allow': 'NETBOX_DB_PASSWORD'},
                     {'file': str(self.source), 'allow': ['NETBOX_DB_PASSWORD'], 'value': 'x'}):
            with self.subTest(case=type(data).__name__):
                self.assert_reason(MigrationEnvironmentReason.INVALID_POLICY,
                                   lambda: parse_policy(data, self.config))
        with self.assertRaises(MigrationEnvironmentError):
            MigrationEnvironmentPolicy(self.source, ('NETBOX_DB_PASSWORD',), Path('relative'))

    def test_legacy_does_not_read_or_provision_anything(self):
        with patch('netbox_ops.migration_environment._read_private', side_effect=AssertionError):
            self.assertIsNone(resolve_migration_environment(None, key_path=self.key))

    def test_literal_and_selection(self):
        snapshot = self.resolve()
        python = Path(sys.executable)
        base = clean_upgrade_environment(python)
        original = dict(os.environ)
        with patch.dict(os.environ, {'NETBOX_SECRET_KEY': 'synthetic-parent',
                                     'BASH_ENV': '/untrusted', 'PYTHONPATH': '/untrusted'}):
            inherited = dict(os.environ)
            app = snapshot.application_environment(python)
            self.assertEqual(dict(os.environ), inherited)
        self.assertEqual(dict(os.environ), original)
        self.assertEqual(set(app), set(base) | {'NETBOX_DB_PASSWORD'})
        self.assertEqual(app['NETBOX_DB_PASSWORD'], self.canary)
        self.assertFalse(CREDENTIAL_NAMES.intersection(base))
        self.assert_reason(MigrationEnvironmentReason.INVALID_SNAPSHOT,
                           lambda: snapshot.application_environment({'NETBOX_SECRET_KEY': 'x'}))
        for values, revision in (({'PATH': '/untrusted'}, bytes(32)),
                                 ({'NETBOX_DB_PASSWORD': ''}, bytes(32)),
                                 ({'NETBOX_DB_PASSWORD': self.canary}, b'short')):
            self.assert_reason(MigrationEnvironmentReason.INVALID_SNAPSHOT,
                               lambda: MigrationEnvironmentSnapshot(values, revision))

    def test_actual_child_internal_external_hybrid(self):
        python = Path(sys.executable)
        base = clean_upgrade_environment(python)
        app = self.resolve().application_environment(python)
        for script, env in (
            ("import os; assert 'NETBOX_DB_PASSWORD' not in os.environ; "
             "password='synthetic-internal'; assert password", base),
            ("import os; assert os.environ['NETBOX_DB_PASSWORD'].startswith('synthetic-$LITERAL!-')", app),
            ("import os; password=os.environ['NETBOX_DB_PASSWORD']; secret_key='synthetic-internal'; "
             "assert password and secret_key and 'NETBOX_SECRET_KEY' not in os.environ", app),
            ("import os; assert not {'NETBOX_DB_PASSWORD','NETBOX_SECRET_KEY','BASH_ENV',"
             "'PYTHONPATH'} & os.environ.keys()", base),
        ):
            child = subprocess.run([sys.executable, '-I', '-c', script], env=env,
                                   capture_output=True, timeout=5, check=False)
            self.assertEqual(child.returncode, 0)
            self.assertEqual(child.stdout + child.stderr, b'')

    def test_real_native_descendants_inherit_only_intended_environment(self):
        from netbox_ops.migration_environment import clean_tool_environment, isolated_dependency_environment
        from netbox_ops.upgrade_process import run_managed

        # No credential value in argv, and no environment dump in output.
        # The Python leader launches a real native shell descendant which
        # checks inherited names and the literal synthetic value's prefix.
        native = (
            'test "${NETBOX_SECRET_KEY+x}${NETBOX_REDIS_PASSWORD+x}${BASH_ENV+x}'
            '${PYTHONPATH+x}${PGHOST+x}${GIT_CONFIG_COUNT+x}${PIP_INDEX_URL+x}" = "" || exit 1; '
            'if test "$1" = application; then '
            r'case "${NETBOX_DB_PASSWORD-}" in synthetic-\$LITERAL!-[0-9a-f]*) exit 0;; *) exit 2;; esac; '
            'else test "${NETBOX_DB_PASSWORD+x}" = ""; fi'
        )
        leader = (
            'import subprocess,sys; '
            'raise SystemExit(subprocess.run(["/bin/sh","-c",sys.argv[1],"fixture",sys.argv[2]],'
            'check=False,timeout=5).returncode)'
        )
        hostile = dict.fromkeys(('NETBOX_DB_PASSWORD', 'NETBOX_SECRET_KEY', 'NETBOX_REDIS_PASSWORD',
                                'BASH_ENV', 'PYTHONPATH', 'PGHOST', 'GIT_CONFIG_COUNT', 'PIP_INDEX_URL'),
                               'synthetic-caller')
        with patch.dict(os.environ, hostile):
            original = dict(os.environ)
            python = Path(sys.executable)
            for mode, environment in (
                    ('administrative', clean_tool_environment()),
                    ('dependency', isolated_dependency_environment()),
                    ('internal', clean_upgrade_environment(python)),
                    ('application', self.resolve().application_environment(python))):
                with self.subTest(mode=mode):
                    command = [sys.executable, '-I', '-c', leader, native, mode]
                    result = run_managed(command, env=environment, timeout=10,
                                         capture_output=True, check=False)
                    self.assertEqual(result.returncode, 0)
                    self.assertEqual(result.stdout + result.stderr, b'')
                    self.assertNotIn(self.canary, repr(command))
                    self.assertEqual(dict(os.environ), original)

    def test_isolated_platform_runner_and_postgres_search_path(self):
        from netbox_ops.platform import isolated_platform_runner, pg_binary

        result = subprocess.CompletedProcess([], 0, 'loaded', '')
        with patch('netbox_ops.migration_environment.trusted_discovery_executable',
                   return_value='/usr/bin/systemctl'), patch(
                'netbox_ops.platform.subprocess.run', return_value=result) as runner, patch.dict(
                os.environ, {'NETBOX_DB_PASSWORD': 'synthetic-secret', 'DBUS_SYSTEM_BUS_ADDRESS': 'hostile'}):
            self.assertIs(isolated_platform_runner(['systemctl', 'show'], timeout=2), result)
            self.assertEqual(runner.call_args.args[0], ['/usr/bin/systemctl', 'show'])
            self.assertEqual(set(runner.call_args.kwargs['env']), {'PATH', 'HOME', 'LANG'})
            self.assertEqual(runner.call_args.kwargs['timeout'], 2)
            for failure in (OSError('synthetic-secret'), subprocess.TimeoutExpired('fixture', 2)):
                runner.side_effect = failure
                self.assertIsNone(isolated_platform_runner(['systemctl', 'show'], timeout=2))
        with patch('netbox_ops.platform.shutil.which', return_value='/usr/bin/psql') as which:
            self.assertEqual(pg_binary('psql'), '/usr/bin/psql')
            which.assert_called_once_with('psql')
            which.reset_mock()
            self.assertEqual(pg_binary('psql', search_path='/usr/bin:/bin'), '/usr/bin/psql')
            which.assert_called_once_with('psql', path='/usr/bin:/bin')

    def test_snapshot_redacted_and_not_serializable(self):
        snapshot = self.resolve()
        self.assertNotIn(self.canary, repr(snapshot))
        self.assertNotIn(snapshot.revision.hex(), repr(snapshot))
        with self.assertRaises(TypeError):
            pickle.dumps(snapshot)
        with self.assertRaises(AttributeError):
            snapshot._revision = b'changed'
        with self.assertRaises(AttributeError):
            del snapshot._values

    def test_binding_rejects_invalid_digest_identity_and_mutation(self):
        snapshot = self.resolve()
        python = Path(sys.executable)
        identity = 'a' * 64
        binding = snapshot.approval_binding(('fixture',), identity, python)
        self.assertEqual(binding, snapshot.approval_binding(('fixture',), identity, python))
        self.assertNotEqual(binding, snapshot.approval_binding(('fixture',), 'b' * 64, python))
        self.assertNotEqual(binding, snapshot.approval_binding(('other',), identity, python))
        self.assertNotEqual(binding, snapshot.approval_binding(('fixture',), identity, python.with_name(python.name + '-other')))
        self.assertEqual(repr(binding), '<MigrationEnvironmentBinding redacted>')
        self.assertNotIn(binding.fingerprint_input(), repr(binding))
        with self.assertRaises(TypeError):
            pickle.dumps(binding)
        with self.assertRaises(AttributeError):
            binding._digest = bytes(32)
        with self.assertRaises(AttributeError):
            del binding._digest
        for invalid in (b'short', bytearray(32), 'a' * 64):
            self.assert_reason(MigrationEnvironmentReason.INVALID_SNAPSHOT,
                               lambda: MigrationEnvironmentBinding(invalid))
        for database_identity, interpreter in (('synthetic-private-identity', python),
                                              (None, python), (identity, Path('relative'))):
            self.assert_reason(MigrationEnvironmentReason.INVALID_SNAPSHOT,
                               lambda: snapshot.approval_binding(('fixture',), database_identity, interpreter))

    def test_trusted_discovery_requires_regular_executable_and_safe_ancestors(self):
        directory = self.directory / 'bin'
        directory.mkdir(mode=0o700)
        binary = directory / 'python'
        binary.write_text('fixture only; never executed')
        binary.chmod(0o700)
        alias = self.directory / 'python'
        alias.symlink_to(binary)
        self.assertEqual(trusted_discovery_executable(str(alias)), str(alias))
        for path, mode in ((binary, 0o600), (binary, 0o722), (directory, 0o770)):
            original = path.stat().st_mode & 0o777
            try:
                path.chmod(mode)
                with self.assertRaises(OSError) as error:
                    trusted_discovery_executable(str(alias))
                self.assertEqual(str(error.exception), 'Cannot verify isolated discovery executable')
            finally:
                path.chmod(original)
        for path in (directory, 'synthetic-private-relative'):
            with self.assertRaises(OSError) as error:
                trusted_discovery_executable(str(path))
            self.assertEqual(str(error.exception), 'Cannot verify isolated discovery executable')

    def test_revision_stable_and_selected_value_rotation(self):
        before = self.resolve()
        self.assertTrue(before.matches_revision(self.resolve().revision))
        self.write(f"NETBOX_DB_PASSWORD='{self.canary}'\nNETBOX_SECRET_KEY=synthetic-new\n")
        self.assertTrue(before.matches_revision(self.resolve().revision))
        self.write('NETBOX_DB_PASSWORD=synthetic-rotated\n')
        self.assertFalse(before.matches_revision(self.resolve().revision))
        self.assertFalse(before.matches_revision(None))

    def test_revision_binds_origin_source_names_and_key(self):
        before = self.resolve()
        alternate = self.directory / 'other.env'
        alternate.write_bytes(self.source.read_bytes())
        alternate.chmod(0o600)
        for policy in (
            MigrationEnvironmentPolicy(alternate, self.policy.names, self.config),
            MigrationEnvironmentPolicy(self.source, self.policy.names, self.directory / 'alternate.json'),
            MigrationEnvironmentPolicy(self.source, ('NETBOX_SECRET_KEY', 'NETBOX_DB_PASSWORD'), self.config),
        ):
            self.assertFalse(before.matches_revision(self.resolve(policy).revision))
        self.key.write_bytes(secrets.token_bytes(32))
        self.assertFalse(before.matches_revision(self.resolve().revision))

    def test_missing_and_empty_required_name(self):
        for text in ('OTHER=synthetic\n', 'NETBOX_DB_PASSWORD=\n', "NETBOX_DB_PASSWORD=''\n"):
            self.write(text)
            error = self.assert_reason(MigrationEnvironmentReason.REQUIRED_VARIABLE, self.resolve)
            self.assertEqual(error.variable, 'NETBOX_DB_PASSWORD')

    def test_reject_unsupported_source_syntax(self):
        for text in (
            b'\xff', b'NETBOX_DB_PASSWORD=x\x00', 'NETBOX_DB_PASSWORD=x\r\n',
            'NETBOX_DB_PASSWORD=x y\n', 'NETBOX_DB_PASSWORD="unclosed\n',
            'NETBOX_DB_PASSWORD="x"trailing\n', 'NETBOX_DB_PASSWORD="x\\y"\n',
            'NETBOX_DB_PASSWORD=x\\\ny\n', ' NETBOX_DB_PASSWORD=x\n',
            'NETBOX_DB_PASSWORD=x\nNETBOX_DB_PASSWORD=y\n',
            'NETBOX_DB_PASSWORD=x\nOTHER=a\nOTHER=b\n',
            'NETBOX_DB_PASSWORD=' + 'x' * (MAX_VALUE_BYTES + 1),
            'NETBOX_DB_PASSWORD=x\n' + ''.join(f'OTHER_{i}=x\n' for i in range(MAX_DECLARATIONS)),
        ):
            self.write(text)
            self.assert_reason(MigrationEnvironmentReason.SOURCE_SYNTAX, self.resolve)

    def test_supported_literal_quotes_comments_and_empty_unlisted(self):
        self.write("# comment\n; comment\n\nNETBOX_DB_PASSWORD=\"literal space '$!\"\nOTHER=\n")
        self.assertEqual(self.resolve().application_environment(Path(sys.executable))['NETBOX_DB_PASSWORD'],
                         "literal space '$!")

    def test_reject_large_source(self):
        self.write(b'x' * (MAX_SOURCE_BYTES + 1))
        self.assert_reason(MigrationEnvironmentReason.SOURCE_UNSAFE, self.resolve)

    def test_source_missing_mode_owner_symlink_and_fifo(self):
        self.source.unlink()
        self.assert_reason(MigrationEnvironmentReason.SOURCE_MISSING, self.resolve)
        self.write('NETBOX_DB_PASSWORD=synthetic\n')
        self.source.chmod(0o644)
        self.assert_reason(MigrationEnvironmentReason.SOURCE_UNSAFE, self.resolve)
        self.source.chmod(0o600)
        os.chown(self.source, 65534, 65534)
        self.assert_reason(MigrationEnvironmentReason.SOURCE_UNSAFE, self.resolve)
        os.chown(self.source, 0, 0)
        link = self.directory / 'link.env'
        link.symlink_to(self.source)
        policy = MigrationEnvironmentPolicy(link, self.policy.names, self.config)
        self.assert_reason(MigrationEnvironmentReason.SOURCE_UNSAFE, lambda: self.resolve(policy))
        self.source.unlink()
        os.mkfifo(self.source, 0o600)
        self.assert_reason(MigrationEnvironmentReason.SOURCE_UNSAFE, self.resolve)

    def test_directory_symlink_and_writable_parent(self):
        nested = self.directory / 'nested'
        nested.mkdir(mode=0o700)
        source = nested / 'source'
        source.write_bytes(self.source.read_bytes())
        source.chmod(0o600)
        link = self.directory / 'alias'
        link.symlink_to(nested, target_is_directory=True)
        policy = MigrationEnvironmentPolicy(link / 'source', self.policy.names, self.config)
        self.assert_reason(MigrationEnvironmentReason.SOURCE_UNSAFE, lambda: self.resolve(policy))
        nested.chmod(0o770)
        policy = MigrationEnvironmentPolicy(source, self.policy.names, self.config)
        self.assert_reason(MigrationEnvironmentReason.SOURCE_UNSAFE, lambda: self.resolve(policy))

    def test_read_only_and_key_idempotence(self):
        before = [(path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_mode)
                  for path in (self.source, self.key)]
        self.resolve()
        self.assertFalse(initialize_binding_key(self.key))
        self.assertEqual(before, [(path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_mode)
                                  for path in (self.source, self.key)])
        self.assertEqual(self.key.stat().st_mode & 0o777, 0o600)
        self.assertEqual(len(self.key.read_bytes()), 32)
        self.assertFalse(list(self.directory.glob('.migration-environment-key-*')))

    def test_missing_or_invalid_key_never_replaced_by_resolution(self):
        self.key.unlink()
        self.assert_reason(MigrationEnvironmentReason.KEY_MISSING, self.resolve)
        self.assertFalse(self.key.exists())
        self.key.write_bytes(b'bad')
        self.key.chmod(0o600)
        self.assert_reason(MigrationEnvironmentReason.KEY_UNSAFE, self.resolve)
        self.assert_reason(MigrationEnvironmentReason.KEY_UNSAFE, lambda: initialize_binding_key(self.key))
        self.assertEqual(self.key.read_bytes(), b'bad')
        self.key.write_bytes(secrets.token_bytes(32))
        self.key.chmod(0o644)
        self.assert_reason(MigrationEnvironmentReason.KEY_UNSAFE, self.resolve)

    def test_replacement_between_stat_and_open_is_refused(self):
        real_open = os.open
        replacement = self.directory / 'replacement'
        replacement.write_text('NETBOX_DB_PASSWORD=synthetic-replacement\n')
        replacement.chmod(0o600)

        def replace_before_open(name, flags, *args, **kwargs):
            if name == self.source.name and replacement.exists():
                os.replace(replacement, self.source)
            return real_open(name, flags, *args, **kwargs)

        with patch('netbox_ops.migration_environment.os.open', side_effect=replace_before_open):
            self.assert_reason(MigrationEnvironmentReason.SOURCE_UNSAFE, self.resolve)

    def test_source_mutation_during_read_is_refused(self):
        real_read = os.read
        changed = False

        def mutate_after_read(fd, size):
            nonlocal changed
            data = real_read(fd, size)
            if data and not changed:
                changed = True
                self.write('NETBOX_DB_PASSWORD=synthetic-changed\n')
            return data

        with patch('netbox_ops.migration_environment.os.read', side_effect=mutate_after_read):
            self.assert_reason(MigrationEnvironmentReason.SOURCE_UNSAFE, self.resolve)

    def test_concurrent_key_winner_is_not_replaced(self):
        self.key.unlink()
        winner = secrets.token_bytes(32)

        def publish_other_key(*args, **kwargs):
            self.key.write_bytes(winner)
            self.key.chmod(0o600)
            raise FileExistsError

        with patch('netbox_ops.migration_environment.os.link', side_effect=publish_other_key):
            self.assertFalse(initialize_binding_key(self.key))
        self.assertEqual(self.key.read_bytes(), winner)
        self.assertFalse(list(self.directory.glob('.migration-environment-key-*')))

    def test_invalid_key_paths_are_refused(self):
        self.assert_reason(MigrationEnvironmentReason.KEY_UNSAFE,
                           lambda: initialize_binding_key(Path('relative')))
        self.assert_reason(MigrationEnvironmentReason.KEY_UNSAFE,
                           lambda: initialize_binding_key(self.directory / 'absent' / 'key'))

    def test_key_init_requires_root(self):
        with patch('netbox_ops.migration_environment.os.geteuid', return_value=1001):
            self.assert_reason(MigrationEnvironmentReason.KEY_ROOT_REQUIRED,
                               lambda: initialize_binding_key(self.key))


if __name__ == '__main__':
    unittest.main()
