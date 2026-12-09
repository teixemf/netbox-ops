from __future__ import annotations

import io
import json
import os
import ssl
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.request import HTTPSHandler, ProxyHandler, Request

from netbox_ops.plugin_compatibility import (
    CompatibilityDeclaration, CompatibilityError, DependencyPreflight,
    _check_specifiers, assess_compatibility, assess_python_feasibility, assess_upgrade_stages,
    _metadata_tls_context, _NoReleaseRedirect, discover_stable_releases, fetch_pypi_json,
    isolated_dependency_preflight, isolated_metadata_open,
)


META = {'info': {'name': 'netbox-plugin-demo', 'version': '2.0.0',
                 'requires_python': '>=3.12,<3.15',
                 'requires_dist': ['netbox (>=4.5,<4.7)', 'requests>=2']}}


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class CompatibilityTests(unittest.TestCase):
    def assess(self, **overrides):
        args = dict(package='netbox-plugin-demo', version='2.0.0', netbox_version='4.5.1',
                    python_version='3.12.2', metadata=META)
        args.update(overrides)
        return assess_compatibility(**args)

    def test_comparison_supports_ranges_and_wildcards(self):
        self.assertTrue(_check_specifiers('>=4.5,<4.7', '4.6.2'))
        self.assertFalse(_check_specifiers('>=4.5,<4.7', '4.7.0'))
        self.assertTrue(_check_specifiers('~=4.5', '4.6.0'))
        self.assertFalse(_check_specifiers('~=4.5', '5.0.0'))
        self.assertFalse(_check_specifiers('!=4.5.*', '4.5.2'))
        self.assertTrue(_check_specifiers('==4.5.*', '4.5.2'))
        self.assertIsNone(_check_specifiers('>=4.5; extra == "dev"', '4.6.0'))
        self.assertIsNone(_check_specifiers('===abc', '4.6.0'))

    def test_shared_python_checks_patch_intersections(self):
        def requirements(spec):
            metadata = {'info': {**META['info'], 'requires_python': spec}}
            return self.assess(metadata=metadata, published_files=[{}]).python_requirements

        for first, second, status, witness in (
            ('>=3.12,<3.13', '>=3.13,<3.14', 'disjoint', None),
            ('>=3.12.2,<3.13', '>=3.12.3,<3.12.4', 'installed', '3.12.3'),
            ('>=3.12.5,<3.12.9,!=3.12.7', '>=3.12.7,<3.12.9', 'alternative', '3.12.8'),
            ('>=3.12.5,<3.12.9,!=3.12.7', '>=3.12.7,<3.12.8', 'disjoint', None),
            ('~=3.12.50,!=3.12.50', '==3.12.51.*', 'alternative', '3.12.51'),
            ('~=3.12.50.0', '>3.12.50', 'disjoint', None),
        ):
            with self.subTest(first=first, second=second):
                result = assess_python_feasibility('4.7.3', '3.12.3', (requirements(first), requirements(second)))
                self.assertEqual((result.status, result.witness), (status, witness))

    def test_shared_python_checks_release_and_alternative_files(self):
        metadata = {'info': {**META['info'], 'requires_python': '>=3.12.5'}}
        files = [{'requires_python': '<3.12.5'}, {'requires_python': '==3.12.6'},
                 {'requires_python': '==3.12.3', 'yanked': True}]
        release = self.assess(metadata=metadata, published_files=files)
        other = self.assess(published_files=[{'requires_python': '<3.12.7'}])
        result = assess_python_feasibility('4.7.3', '3.12.3', (release.python_requirements, other.python_requirements))
        self.assertEqual((result.status, result.witness), ('alternative', '3.12.6'))
        self.assertEqual(release.status, 'blocked')

    def test_shared_python_keeps_unverified_metadata_explicit(self):
        unknowns = (
            {'metadata': None, 'published_files': [{'requires_python': '>=3.13'}]},
            {'metadata': {'info': {**META['info'], 'version': '2.0.1'}}, 'published_files': [{}]},
            {'metadata': {'info': {**META['info'], 'requires_python': '>=3.12rc1'}}, 'published_files': [{}]},
            {'metadata': {'info': {**META['info'], 'requires_python': None}}, 'published_files': None},
            {'published_files': [{'requires_python': '<3.12'}], 'files_complete': False},
            {'published_files': [{}, {'requires_python': {'invalid': True}}]},
        )
        for options in unknowns:
            with self.subTest(options=options):
                uncertain = self.assess(**options).python_requirements
                result = assess_python_feasibility('4.7.3', '3.12.3', (uncertain,))
                self.assertEqual(result.status, 'unknown')
                exact = {'info': {**META['info'], 'requires_python': '>=3.15'}}
                excluded = self.assess(metadata=exact, published_files=[]).python_requirements
                result = assess_python_feasibility('4.7.3', '3.12.3', (uncertain, excluded))
                self.assertEqual(result.status, 'disjoint')

    def test_shared_python_fallback_and_bounded_work(self):
        info = {**META['info'], 'requires_python': None}
        fallback = self.assess(metadata={'info': info}, published_files=[{}]).python_requirements
        self.assertTrue(fallback.fallback)
        self.assertEqual(assess_python_feasibility('4.5.1', '3.12.3', (fallback,)).status, 'installed')
        unconfirmed = self.assess(metadata={'info': {**info, 'requires_dist': []}},
                                  published_files=[{}]).python_requirements
        self.assertFalse(unconfirmed.fallback)
        self.assertEqual(assess_python_feasibility('4.5.1', '3.12.3', (unconfirmed,)).status, 'unknown')
        self.assertEqual(assess_python_feasibility('5.0.0', '3.12.3', (fallback,)).status, 'unreviewed')
        files = [{'requires_python': f'==3.13.{i}'} for i in range(65)]
        many_files = self.assess(published_files=files).python_requirements
        self.assertEqual(assess_python_feasibility('4.7.3', '3.12.3', (many_files,)).status, 'limit')
        requirement = '!=3.12.3,' + ','.join(f'!=3.13.{i * 3}' for i in range(55))
        many_clauses = self.assess(metadata={'info': {**info, 'requires_python': requirement}},
                                   published_files=[{}]).python_requirements
        self.assertEqual(assess_python_feasibility('4.7.3', '3.12.3', (many_clauses,)).status, 'limit')

    def test_pypi_latest_excludes_yanked_prereleases_and_empty(self):
        project = {'releases': {
            '2.0.0': [{'packagetype': 'bdist_wheel', 'requires_python': '>=3.12'}],
            '2.1.0rc1': [{'packagetype': 'bdist_wheel'}],
            '2.0.1': [{'packagetype': 'sdist', 'requires_python': '>=3.13'}],
            '3.0.0': [{'packagetype': 'sdist', 'yanked': True}],
            '9.0.0': [],
        }}
        versions = discover_stable_releases('netbox-plugin-demo', project, '3.12.3')
        self.assertEqual(versions.latest, '2.0.1')
        self.assertEqual([v.status for v in versions.stable], ['blocked', 'ok'])

    def test_pypi_url_fixed_and_bounded(self):
        called = []

        def opener(request, timeout):
            called.append((request.full_url, timeout))
            return FakeResponse(json.dumps(META).encode())

        self.assertEqual(fetch_pypi_json('netbox-plugin-demo', '2.0.0', opener=opener), META)
        self.assertEqual(called, [('https://pypi.org/pypi/netbox-plugin-demo/2.0.0/json', 8)])
        with self.assertRaises(CompatibilityError):
            fetch_pypi_json('https://evil.example/path', opener=opener)
        with self.assertRaises(CompatibilityError):
            fetch_pypi_json('plugin', '../2.0', opener=opener)
        with self.assertRaisesRegex(CompatibilityError, 'size limit'):
            fetch_pypi_json('plugin', opener=lambda *_args, **_kwargs: FakeResponse(b'x' * (3 * 1024 * 1024 + 1)))

    def test_metadata_direct_conflict_blocks(self):
        result = self.assess(netbox_version='4.7.0')
        self.assertEqual(result.status, 'blocked')
        self.assertFalse(result.can_continue)

    def test_requires_python_conflict_blocks(self):
        result = self.assess(python_version='3.15.0')
        self.assertEqual(result.status, 'blocked')

    def test_python_metadata_combines_optional_release_and_file_fields(self):
        for release, files, expected in (
            ('>=3.12', [{'requires_python': None}], 'supports'),
            (None, [{'requires_python': '>=3.12'}], 'supports'),
            (None, [{'requires_python': None}], 'supports'),
            ('>=3.13', [{'requires_python': '<3.13'}], 'blocks'),
            ('>=3.12', [{'requires_python': 'unparseable'}], 'unknown'),
            ({'unexpected': True}, [{'requires_python': '>=3.12'}], 'unknown'),
            (None, [{'requires_python': '>=3.13'}, {'requires_python': None}], 'unknown'),
        ):
            with self.subTest(release=release, files=files):
                metadata = {'info': {**META['info'], 'requires_python': release}}
                result = self.assess(metadata=metadata, published_files=files)
                evidence = [item for item in result.evidence if item.source == 'PyPI Requires-Python']
                self.assertEqual(len(evidence), 1)
                self.assertEqual(evidence[0].status, expected)
        rejected = self.assess(metadata={'info': {**META['info'], 'requires_python': '>=3.13'}},
                               published_files=[])
        self.assertEqual(rejected.status, 'blocked')
        missing = self.assess(metadata=None, published_files=[{'requires_python': None}])
        self.assertEqual(next(e.status for e in missing.evidence if e.source == 'PyPI Requires-Python'), 'unknown')
        unknown = self.assess(metadata={'info': {**META['info'], 'requires_python': None, 'requires_dist': None}})
        self.assertEqual(next(e.status for e in unknown.evidence if e.source == 'PyPI Requires-Python'), 'unknown')

    def test_python_potential_uses_reviewed_range_without_authorizing_actual_runtime(self):
        for installed, release, files, expected in (
            ('3.12.0', '>=3.13', [{'requires_python': '>=3.13'}], 'supported'),
            ('3.14.0', '<3.14', [{'requires_python': '<3.14'}], 'supported'),
            ('3.12.0', '>=3.15', [{'requires_python': '>=3.15'}], 'conflict'),
            ('3.12.0', '>=3.13', [{'requires_python': '<3.13'}], 'conflict'),
            ('3.12.0', '==3.13.99', [{'requires_python': '>=3.13.99'}], 'supported'),
            ('3.12.0', '>=3.13.99,<3.13.100,!=3.13.99', [{'requires_python': '>=3.13'}], 'conflict'),
            ('3.12.0', '>=3.12', [{'requires_python': 'invalid'}], 'warning'),
        ):
            with self.subTest(installed=installed, release=release):
                metadata = {'info': {**META['info'], 'requires_python': release}}
                result = self.assess(metadata=metadata, python_version=installed, published_files=files,
                                     potential_python=True)
                self.assertEqual(result.preliminary_status, expected)
                self.assertNotEqual(result.status, 'compatible')
                if expected == 'supported':
                    actual = self.assess(metadata=metadata, python_version=installed, published_files=files)
                    self.assertEqual(actual.status, 'blocked')

    def test_missing_metadata_is_uncertain(self):
        result = self.assess(metadata=None)
        self.assertEqual(result.status, 'uncertain')
        self.assertTrue(result.requires_strong_confirmation)
        self.assertTrue(result.can_continue)

    def test_missing_netbox_declaration_is_uncertain(self):
        metadata = {'info': {**META['info'], 'requires_dist': ['requests>=2']}}
        result = self.assess(metadata=metadata)
        self.assertEqual(result.status, 'uncertain')
        self.assertEqual([e.detail for e in result.evidence if e.status == 'unknown'],
                         ['No source establishes support for NetBox 4.5.1'])
        declaration = CompatibilityDeclaration('https://example.com/matrix', '4.5.0', '4.6.x')
        supported = self.assess(metadata=metadata, declaration=declaration)
        self.assertEqual(supported.preliminary_status, 'supported')
        self.assertFalse(any(e.status in ('warns', 'unknown') for e in supported.evidence))

    def test_catalog_mismatch_is_warning_not_block(self):
        catalog = CompatibilityDeclaration(source='https://netboxlabs.com/plugins/demo',
                                           min_netbox='4.1.0', max_netbox='4.4.99', advisory=True)
        result = self.assess(catalog=catalog)
        self.assertEqual(result.status, 'uncertain')
        self.assertTrue(any(record.status == 'warns' for record in result.evidence))

    def test_release_docs_mismatch_is_not_hard_block(self):
        docs = CompatibilityDeclaration(source='https://github.com/author/plugin/blob/v2.0.0/COMPATIBILITY.md',
                                        min_netbox='4.0.0', max_netbox='4.4.99')
        result = self.assess(declaration=docs)
        self.assertNotEqual(result.status, 'blocked')

    def test_verified_pluginconfig_runtime_gate_blocks(self):
        gate = CompatibilityDeclaration(source='https://github.com/author/plugin/blob/v2.0.0/config.py',
                                        max_netbox='4.4.99', enforced=True)
        self.assertEqual(self.assess(declaration=gate).status, 'blocked')

    def test_conditional_requirement_cannot_block(self):
        metadata = {'info': {**META['info'], 'requires_dist': ['netbox (<4.0); extra == "foo"']}}
        result = self.assess(metadata=metadata)
        self.assertEqual(result.status, 'uncertain')

    def test_verified_preflight_and_metadata_can_confirm(self):
        full = DependencyPreflight('passed', 'All core pins resolved', checked_core=True)
        result = self.assess(preflight=full, alternatives=('1.9.0', '2.0.0', '2.1.0rc1'))
        self.assertEqual(result.status, 'compatible')
        self.assertFalse(result.requires_strong_confirmation)
        self.assertEqual(result.alternatives, ('1.9.0',))

    def test_preflight_without_core_cannot_confirm(self):
        partial = DependencyPreflight('passed', 'Only plugin pins resolved', checked_core=False)
        self.assertEqual(self.assess(preflight=partial).status, 'uncertain')

    def test_resolver_conflict_blocks_when_verified(self):
        result = self.assess(preflight=DependencyPreflight('blocked', 'Dependency conflict', checked_core=True))
        self.assertEqual(result.status, 'blocked')

    def test_malformed_identity_never_blocks(self):
        metadata = {'info': {**META['info'], 'version': '2.0.1', 'requires_python': '<3.0'}}
        result = self.assess(metadata=metadata)
        self.assertEqual(result.status, 'uncertain')

    def test_all_intermediate_netbox_steps_rechecked(self):
        stages = assess_upgrade_stages('netbox-plugin-demo', '2.0.0', ['4.5.0', '4.6.0', '4.7.0'],
                                       ['3.12.1'] * 3, META)
        self.assertEqual([s.status for s in stages], ['uncertain', 'uncertain', 'blocked'])
        with self.assertRaises(CompatibilityError):
            assess_upgrade_stages('netbox-plugin-demo', '2.0.0', ['4.5.0'], [], META)

    def test_pip_isolation_no_install_and_no_builds(self):
        calls = []

        def run(command, **kwargs):
            calls.append((command, kwargs))
            report = Path(command[command.index('--report') + 1])
            report.write_text(json.dumps({'install': [{'metadata': {'name': name, 'version': version}}
                for name, version in [('netbox-plugin-demo', '2.0.0'), ('django', '5.2.1'), ('psycopg', '3.2.10')]]}))
            return subprocess.CompletedProcess(command, 0, '', '')

        with patch.dict(os.environ, {'NETBOX_DB_PASSWORD': 'synthetic-parent',
                                     'NETBOX_SECRET_KEY': 'synthetic-parent'}):
            result = isolated_dependency_preflight(['netbox-plugin-demo==2.0.0'],
                                                   ['django==5.2.1', 'psycopg[c,pool]==3.2.10'], '3.12.3', runner=run)
        self.assertEqual(result.status, 'passed')
        command, kwargs = calls[0]
        self.assertIn('psycopg[c,pool]==3.2.10', command)
        self.assertEqual(command[command.index('--python-version') + 1], '3.12.3')
        self.assertIn('--dry-run', command)
        self.assertIn('--ignore-installed', command)
        self.assertIn('--only-binary=:all:', command)
        self.assertIn('--isolated', command)
        self.assertEqual(kwargs['timeout'], 120)
        self.assertNotIn('PIP_INDEX_URL', kwargs['env'])
        self.assertNotIn('NETBOX_DB_PASSWORD', kwargs['env'])
        self.assertNotIn('NETBOX_SECRET_KEY', kwargs['env'])

    def test_opt_in_metadata_transport_uses_no_proxy_or_redirect(self):
        request = Request('https://pypi.org/pypi/example/json')
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        opener = Mock()
        with patch.dict(os.environ, {'HTTPS_PROXY': 'https://untrusted.invalid',
                                    'HTTP_PROXY': 'http://untrusted.invalid'}), patch(
                'netbox_ops.plugin_compatibility._metadata_tls_context', return_value=context), patch(
                'netbox_ops.plugin_compatibility.build_opener', return_value=opener) as factory:
            result = isolated_metadata_open(request, timeout=8)
        proxy, https, redirect = factory.call_args.args
        self.assertIsInstance(proxy, ProxyHandler)
        self.assertEqual(proxy.proxies, {})
        self.assertIsInstance(https, HTTPSHandler)
        self.assertIs(https._context, context)
        self.assertIsInstance(redirect, _NoReleaseRedirect)
        self.assertIsNone(redirect.redirect_request(request, None, 302, '', {}, 'https://pypi.org/other'))
        opener.open.assert_called_once_with(request, timeout=8)
        self.assertIs(result, opener.open.return_value)

    def test_opt_in_metadata_rejects_non_https_hosts_and_credentials(self):
        requests = [
            Request('http://pypi.org/pypi/demo/json'),
            Request('https://pypi.org.untrusted.invalid/'),
            Request('https://canary@pypi.org/'),
            Request('https://pypi.org:8443/'),
            Request('https://pypi.org/#fragment'),
            Request('https://pypi.org/', headers={'Authorization': 'canary'}),
            Request('https://pypi.org/', data=b'canary'),
        ]
        with patch('netbox_ops.plugin_compatibility.build_opener') as factory:
            for request in requests:
                with self.assertRaisesRegex(OSError, 'Unsupported isolated metadata request') as error:
                    isolated_metadata_open(request, timeout=8)
                self.assertNotIn('canary', str(error.exception))
            factory.assert_not_called()

    def test_opt_in_tls_uses_system_trust_without_caller_keylog_or_ca(self):
        with tempfile.TemporaryDirectory() as temp:
            keylog = Path(temp) / 'keys'
            with patch.dict(os.environ, {
                    'SSL_CERT_FILE': str(Path(temp) / 'missing-ca'),
                    'SSL_CERT_DIR': temp, 'SSLKEYLOGFILE': str(keylog)}):
                context = _metadata_tls_context()
            self.assertTrue(context.check_hostname)
            self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
            self.assertGreaterEqual(context.minimum_version, ssl.TLSVersion.TLSv1_2)
            self.assertIsNone(context.keylog_filename)
            self.assertTrue(context.get_ca_certs())
            self.assertFalse(keylog.exists())

    def test_opt_in_tls_fails_closed_without_system_trust(self):
        with patch('netbox_ops.plugin_compatibility._SYSTEM_CA_BUNDLES', (Path('/missing/ca-bundle'),)):
            with self.assertRaisesRegex(OSError, 'Cannot verify system metadata trust bundle'):
                _metadata_tls_context()

    @unittest.skipUnless(os.geteuid() == 0, 'disposable root fixture required')
    def test_opt_in_tls_refuses_untrusted_and_invalid_system_bundle(self):
        with tempfile.TemporaryDirectory(dir='/root', prefix='nbo-ca-') as temp:
            directory = Path(temp) / 'certs'
            directory.mkdir(mode=0o700)
            bundle = directory / 'ca.pem'
            bundle.write_text('synthetic-private-invalid-certificate')
            bundle.chmod(0o600)
            with patch('netbox_ops.plugin_compatibility._SYSTEM_CA_BUNDLES', (bundle,)):
                with self.assertRaises(OSError) as error:
                    _metadata_tls_context()
                self.assertEqual(str(error.exception), 'Cannot verify system metadata trust bundle')
                # A bundle under a writable ancestor cannot be trusted even
                # if its contents could otherwise be loaded.
                directory.chmod(0o770)
                with patch('netbox_ops.plugin_compatibility.ssl.SSLContext') as create:
                    with self.assertRaises(OSError) as error:
                        _metadata_tls_context()
                    self.assertEqual(str(error.exception), 'Cannot verify system metadata trust bundle')
                    create.assert_not_called()
                directory.chmod(0o700)
                bundle.unlink()
                bundle.mkdir(mode=0o700)
                with patch('netbox_ops.plugin_compatibility.ssl.SSLContext') as create:
                    with self.assertRaises(OSError):
                        _metadata_tls_context()
                    create.assert_not_called()

    def test_opt_in_resolver_uses_verified_interpreter_and_minimal_environment(self):
        interpreter = Path('/opt/netbox/venv/bin/python')
        calls = []

        def run(command, **kwargs):
            calls.append((command, kwargs))
            Path(command[command.index('--report') + 1]).write_text(json.dumps({'install': [
                {'metadata': {'name': 'Django', 'version': '5.2'}}]}))
            return subprocess.CompletedProcess(command, 0, '', '')

        with patch.dict(os.environ, {'PATH': '/untrusted', 'NETBOX_DB_PASSWORD': 'canary',
                                    'HTTPS_PROXY': 'https://untrusted.invalid',
                                    'LD_PRELOAD': '/untrusted.so', 'PIP_CONFIG_FILE': '/untrusted'}), patch(
                'netbox_ops.plugin_compatibility.trusted_discovery_executable',
                return_value=str(interpreter)) as trusted:
            result = isolated_dependency_preflight([], ['Django==5.2'], '3.12',
                                                  runner=run, interpreter=interpreter, isolated=True)
        self.assertEqual(result.status, 'passed')
        trusted.assert_called_once_with(str(interpreter))
        command, kwargs = calls[0]
        self.assertEqual(command[0], str(interpreter))
        self.assertEqual(set(kwargs['env']), {
            'PATH', 'HOME', 'LANG', 'PIP_CONFIG_FILE', 'PIP_NO_CACHE_DIR',
            'PIP_NO_INPUT', 'PYTHONNOUSERSITE',
        })
        self.assertEqual(kwargs['env']['PATH'], '/usr/sbin:/usr/bin:/sbin:/bin')
        self.assertEqual(kwargs['env']['PIP_CONFIG_FILE'], os.devnull)
        self.assertNotIn('canary', repr(calls))

    def test_opt_in_resolver_never_falls_back_to_unverified_python(self):
        def run(*args, **kwargs):
            self.fail('Unverified interpreter reached subprocess')

        for interpreter in (None, Path('relative/python'), Path('/missing/netbox/python')):
            with self.subTest(interpreter=interpreter):
                result = isolated_dependency_preflight([], ['Django==5.2'], '3.12',
                                                      runner=run, interpreter=interpreter, isolated=True)
                self.assertEqual(result.status, 'unknown')
                self.assertFalse(result.checked_core)

    def test_core_only_report_exposes_safe_versions(self):
        def run(command, **kwargs):
            Path(command[command.index('--report') + 1]).write_text(json.dumps({'install': [
                {'metadata': {'name': 'Django', 'version': '5.2'},
                 'download_info': {'url': 'https://user:secret@example.org/file'}},
                {'metadata': {'name': 'Asgiref', 'version': '3.9.1'}}]}))
            return subprocess.CompletedProcess(command, 0, '', '')
        result = isolated_dependency_preflight([], ['Django==5.2'], '3.12', runner=run)
        self.assertEqual(result.packages, (('asgiref', '3.9.1'), ('django', '5.2')))
        self.assertNotIn('secret', repr(result))

    def test_incomplete_report_never_claims_resolution(self):
        def run(command, **kwargs):
            Path(command[command.index('--report') + 1]).write_text('{"install": []}')
            return subprocess.CompletedProcess(command, 0, '', '')
        result = isolated_dependency_preflight([], ['Django==5.2'], '3.12', runner=run)
        self.assertEqual(result.status, 'unknown')

    def test_resolver_without_core_is_unknown(self):
        def run(command, **kwargs):
            Path(command[command.index('--report') + 1]).write_text(json.dumps({'install': [
                {'metadata': {'name': 'netbox-plugin-demo', 'version': '2.0.0'}}]}))
            return subprocess.CompletedProcess(command, 0, '', '')
        result = isolated_dependency_preflight(['netbox-plugin-demo==2.0.0'], [], '3.12', runner=run)
        self.assertEqual(result.status, 'unknown')

    def test_resolver_nonconflict_failure_is_unknown(self):
        def runner(command, **kwargs):
            return subprocess.CompletedProcess(command, 1, '', 'No matching distribution')
        result = isolated_dependency_preflight(['netbox-plugin-demo==2.0.0'], ['django==5.2'],
                                               '3.12', runner=runner)
        self.assertEqual(result.status, 'unknown')

    def test_resolver_proven_conflict_blocks(self):
        def runner(command, **kwargs):
            return subprocess.CompletedProcess(command, 1, '', 'ERROR: ResolutionImpossible')
        result = isolated_dependency_preflight(['netbox-plugin-demo==2.0.0'], ['django==5.2'],
                                               '3.12', runner=runner)
        self.assertEqual(result.status, 'blocked')

    def test_unsafe_package_arguments_rejected(self):
        with self.assertRaises(CompatibilityError):
            isolated_dependency_preflight(['--extra-index-url=https://evil.test'], ['django==5.2'], '3.12')
        with self.assertRaises(CompatibilityError):
            isolated_dependency_preflight(['demo==1.0\n--allow-external'], ['django==5.2'], '3.12')

    def test_bare_local_requirements_are_explicitly_opt_in_and_verified(self):
        def run(command, **kwargs):
            self.assertIn('django-auth-ldap[extra]', command)
            Path(command[command.index('--report') + 1]).write_text(json.dumps({'install': [
                {'metadata': {'name': 'Django', 'version': '5.2'}},
                {'metadata': {'name': 'django-auth-ldap', 'version': '5.0'}}]}))
            return subprocess.CompletedProcess(command, 0, '', '')
        with self.assertRaises(CompatibilityError):
            isolated_dependency_preflight(['django-auth-ldap[extra]'], ['django==5.2'], '3.12')
        result = isolated_dependency_preflight(['django-auth-ldap[extra]'], ['django==5.2'],
                                               '3.12', runner=run, allow_unpinned=True)
        self.assertEqual(result.status, 'passed')
        self.assertIn(('django-auth-ldap', '5.0'), result.packages)
        for unsafe in ('-r file', 'foo @ https://example.org/p.whl', 'foo>=1', 'foo;python_version<"3.12"'):
            with self.assertRaises(CompatibilityError):
                isolated_dependency_preflight([unsafe], ['django==5.2'], '3.12', allow_unpinned=True)
        with self.assertRaises(CompatibilityError):
            isolated_dependency_preflight(['django-auth-ldap'], ['Django'], '3.12', allow_unpinned=True)

    def test_preflight_timeout_is_unknown(self):
        def run(*args, **kwargs):
            raise subprocess.TimeoutExpired('pip', 120)
        result = isolated_dependency_preflight(['netbox-plugin-demo==2.0.0'], ['django==5.2'],
                                               '3.12', runner=run)
        self.assertEqual(result.status, 'unknown')


if __name__ == '__main__':
    unittest.main()


class OrchestrationTests(unittest.TestCase):
    @staticmethod
    def metadata():
        return {'info': {'name': 'netbox-plugin-demo', 'version': '2.0.0',
                         'requires_python': '>=3.12,<3.15',
                         'requires_dist': ['netbox (>=4.5,<4.7)'],
                         'project_urls': {'Source': 'https://github.com/example/netbox-plugin-demo'}}}

    def test_parse_release_document_with_wildcard(self):
        from netbox_ops.plugin_compatibility import parse_compatibility_document
        markdown = '''| Plugin version | Minimum NetBox | Maximum NetBox |
| --- | --- | --- |
| 1.9.0 | 4.3.0 | 4.4.x |
| 2.0.0 | 4.5.0 | 4.6.x |
'''
        declaration = parse_compatibility_document(markdown, '2.0.0', 'https://github.com/example/repo')
        self.assertEqual(declaration.min_netbox, '4.5.0')
        self.assertEqual(declaration.max_netbox, '4.6.x')
        assessment = assess_compatibility('netbox-plugin-demo', '2.0.0', '4.7.0', '3.12',
                                           self.metadata(), declaration=declaration)
        self.assertEqual(assessment.status, 'blocked')  # PyPI NetBox constraint
        self.assertTrue(any(e.status == 'warns' for e in assessment.evidence))

    def test_rejects_ambiguous_document_rows(self):
        from netbox_ops.plugin_compatibility import parse_compatibility_document
        doc = '| Plugin version | Min NetBox | Max NetBox |\n|2.0.0|4.5.0|4.6.0|\n|2.0.0|4.5.0|4.6.0|'
        self.assertIsNone(parse_compatibility_document(doc, '2.0.0', 'https://example.com'))

    def test_release_docs_pinned_to_exact_git_tag(self):
        from netbox_ops.plugin_compatibility import fetch_release_declaration
        requested = []

        def opener(request, timeout):
            requested.append(request.full_url)
            if request.full_url.endswith('/COMPATIBILITY.md'):
                return FakeResponse(b'| Plugin version | Min NetBox | Max NetBox |\n|2.0.0|4.5.0|4.6.x|')
            return FakeResponse(b'')

        declaration = fetch_release_declaration(self.metadata(), '2.0.0', opener=opener)
        self.assertEqual(declaration.max_netbox, '4.6.x')
        self.assertEqual(requested, [
            'https://raw.githubusercontent.com/example/netbox-plugin-demo/v2.0.0/COMPATIBILITY.md',
            'https://raw.githubusercontent.com/example/netbox-plugin-demo/v2.0.0/netbox_plugin_demo/__init__.py',
            'https://raw.githubusercontent.com/example/netbox-plugin-demo/2.0.0/netbox_plugin_demo/__init__.py',
        ])

    def test_reorder_rack_release_matrix_and_runtime_gate(self):
        from netbox_ops.plugin_compatibility import fetch_release_declaration

        # Minimal fixtures checked against the publisher's exact release tags.
        # v1.1.4 has no recognized exact-release matrix row or runtime limits.
        # v1.1.5 declares only a runtime minimum; its tested maximum is advisory.
        for version in ('1.1.4', '1.1.5'):
            with self.subTest(version=version):
                metadata = {'info': {'name': 'netbox-reorder-rack', 'version': version,
                                     'requires_python': '>=3.12', 'requires_dist': None,
                                     'project_urls': {'Homepage':
                                                      'https://github.com/netbox-community/netbox-reorder-rack'}}}
                matrix = ('| Release | Minimum NetBox Version | Maximum NetBox Version |\n'
                          '| 1.1.5 | 4.7.0 | 4.7.x |\n'
                          '| 1.1.4 | 4.3.0 | 4.5.x |') if version == '1.1.5' else ''
                source = ('from netbox.plugins import PluginConfig\n'
                          'class RackConfig(PluginConfig):\n'
                          '    name = "netbox_reorder_rack"\n'
                          f'    version = "{version}"\n'
                          + ('    min_version = "4.7.0"\n' if version == '1.1.5' else '')
                          + 'config = RackConfig\n')

                def opener(request, timeout):
                    return FakeResponse((matrix if request.full_url.endswith('.md') else source).encode())

                declaration = fetch_release_declaration(metadata, version, opener=opener)
                result = assess_compatibility('netbox-reorder-rack', version, '4.4.9', '3.12.3',
                                              metadata, declaration=declaration)
                if version == '1.1.4':
                    self.assertIsNone(declaration)
                    self.assertEqual(result.preliminary_status, 'warning')
                else:
                    self.assertEqual(declaration.min_netbox, '4.7.0')
                    self.assertEqual(declaration.max_netbox, '4.7.x')
                    self.assertTrue(declaration.runtime_gate.enforced)
                    self.assertIsNone(declaration.runtime_gate.max_netbox)
                    self.assertEqual(result.preliminary_status, 'conflict')
                    self.assertTrue(any(e.status == 'blocks' and '4.7.0' in e.detail for e in result.evidence))
                    result = assess_compatibility('netbox-reorder-rack', version, '4.7.1', '3.12.3',
                                                  metadata, declaration=declaration)
                    self.assertEqual(result.preliminary_status, 'supported')
                    self.assertEqual(result.status, 'uncertain')  # still needs core resolver
                    newer = assess_compatibility('netbox-reorder-rack', version, '4.8.0', '3.12.3',
                                                 metadata, declaration=declaration)
                    self.assertEqual(newer.preliminary_status, 'warning')
                    self.assertFalse(any(e.status == 'blocks' for e in newer.evidence))

    def test_published_artifact_fallback_requires_matching_verified_gates(self):
        import hashlib
        import tarfile
        import zipfile
        from netbox_ops.plugin_compatibility import fetch_release_declaration

        module, version = 'netbox_reorder_rack', '1.1.5'
        prefix = f'{module}-{version}'
        source = ('from netbox.plugins import PluginConfig\n'
                  'class RackConfig(PluginConfig):\n'
                  f'    name = "{module}"\n'
                  f'    version = "{version}"\n'
                  '    min_version = "4.7.0"\n'
                  'config = RackConfig\n').encode()
        wheel = io.BytesIO()
        with zipfile.ZipFile(wheel, 'w') as archive:
            archive.writestr(module + '/__init__.py', source)
        def sdist(content):
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode='w:gz') as archive:
                item = tarfile.TarInfo(prefix + '/' + module + '/__init__.py')
                item.size = len(content)
                archive.addfile(item, io.BytesIO(content))
            return data.getvalue()

        for case in ('matching', 'different', 'bad-digest', 'untrusted-url', 'malformed', 'oversized'):
            with self.subTest(case=case):
                files = []
                payloads = {}
                for name, kind, data in (
                    (prefix + '-py3-none-any.whl', 'bdist_wheel', wheel.getvalue()),
                    (prefix + '.tar.gz', 'sdist',
                     sdist(source.replace(b'4.7.0', b'4.6.0') if case == 'different' else source)),
                ):
                    url = 'https://files.pythonhosted.org/packages/ab/cd/123/' + name
                    if case == 'untrusted-url':
                        url = url.replace('files.pythonhosted.org', 'example.org')
                    if case == 'malformed':
                        data = b'not an archive'
                    if case == 'oversized':
                        data = b'x' * (2 * 1024 * 1024 + 1)
                    payloads[url] = data
                    files.append(dict(filename=name, packagetype=kind, url=url, size=len(data),
                                      digests={'sha256': '0' * 64 if case == 'bad-digest'
                                               else hashlib.sha256(data).hexdigest()}))
                metadata = {'info': {'name': module, 'version': version,
                                     'home_page': 'https://example.invalid/netbox-reorder-rack/',
                                     'project_urls': {'Bug Tracker':
                                                      'https://github.com/minitriga/netbox-reorder-rack/issues'}},
                            'urls': files}
                calls = []
                def opener(request, timeout):
                    calls.append(request.full_url)
                    return FakeResponse(payloads[request.full_url])
                gate = fetch_release_declaration(metadata, version, opener=opener)
                if case == 'matching':
                    self.assertTrue(gate.enforced)
                    self.assertEqual(gate.min_netbox, '4.7.0')
                    self.assertEqual(len(calls), 2)
                    result = assess_compatibility(module, version, '4.4.10', '3.12.3',
                                                  metadata, declaration=gate)
                    self.assertEqual(result.status, 'blocked')
                else:
                    self.assertIsNone(gate)
                    if case in ('untrusted-url', 'oversized'):
                        self.assertEqual(calls, [])

    def test_dynamic_or_mismapped_plugin_config_is_not_enforced(self):
        from netbox_ops.plugin_compatibility import parse_plugin_config

        source = ('from netbox.plugins import PluginConfig\n'
                  'class Config(PluginConfig):\n'
                  '    name = "demo"\n'
                  '    version = "2.0.0"\n'
                  '    min_version = "4.7.0"\n'
                  'config = Config\n')
        for text in (source.replace('"4.7.0"', 'get_version()'),
                     source.replace('"demo"', '"other"'),
                     source.replace('"2.0.0"', '"1.0.0"'),
                     source + 'Config.min_version = "4.0.0"\n',
                     source + 'setattr(Config, "min_version", "4.0.0")\n',
                     source.replace('config = Config', 'config = Other'),
                     source + 'from other import Replacement as config\n',
                     source + 'class Config: pass\n',
                     source + 'globals().update(config=Other)\n',
                     source.replace('config = Config', 'config = alias = Config'),
                     source.replace('config = Config', 'config = Config\nmutate(Config)'),
                     source.replace('    name = "demo"', '    name = "demo"\n    other = mutate()')):
            self.assertIsNone(parse_plugin_config(text, 'demo', '2.0.0', 'https://example.com/tag'))
        self.assertIsNotNone(parse_plugin_config(source, 'demo', '2.0.0', 'https://example.com/tag'))

    def test_readme_fallback_and_ambiguous_repository(self):
        from netbox_ops.plugin_compatibility import fetch_release_declaration

        metadata = self.metadata()
        calls = []
        def opener(request, timeout):
            calls.append(request.full_url)
            if request.full_url.endswith('/README.md'):
                return FakeResponse(b'|Release|Minimum NetBox Version|Maximum NetBox Version|\n|2.0.0|4.5.0|4.6.x|')
            return FakeResponse(b'')
        declaration = fetch_release_declaration(metadata, '2.0.0', opener=opener)
        self.assertTrue(declaration.source.endswith('/v2.0.0/README.md'))
        self.assertTrue(calls[-1].endswith('/v2.0.0/README.md'))
        self.assertTrue(any('/HEAD/COMPATIBILITY.md' in url for url in calls))
        self.assertFalse(any('/HEAD/README.md' in url for url in calls))
        calls.clear()
        metadata['info']['project_urls']['Homepage'] = 'https://github.com/other/other'
        self.assertIsNone(fetch_release_declaration(metadata, '2.0.0', opener=opener))
        self.assertEqual(calls, [])

    def test_default_branch_exact_matrix_and_runtime_gate_priority(self):
        from netbox_ops.plugin_compatibility import fetch_release_declaration

        metadata = self.metadata()
        metadata['info']['requires_dist'] = None
        matrix = b'|Release|Minimum NetBox Version|Maximum NetBox Version|\n|2.0.0|4.5.0|4.6.x|'
        source = ('from netbox.plugins import PluginConfig\n'
                  'class Config(PluginConfig):\n'
                  '    name = "netbox_plugin_demo"\n'
                  '    version = "2.0.0"\n'
                  '    min_version = "4.6.0"\n'
                  'config = Config\n').encode()
        calls = []
        def opener(request, timeout):
            url = request.full_url
            calls.append(url)
            if url.endswith('/HEAD/COMPATIBILITY.md'):
                return FakeResponse(matrix)
            if url.endswith('/v2.0.0/netbox_plugin_demo/__init__.py'):
                return FakeResponse(source)
            return FakeResponse(b'')
        declaration = fetch_release_declaration(metadata, '2.0.0', opener=opener, preliminary=True)
        self.assertTrue(declaration.source.endswith('/HEAD/COMPATIBILITY.md'))
        self.assertTrue(declaration.runtime_gate.enforced)
        self.assertEqual([url.split('/netbox-plugin-demo/')[1] for url in calls], [
            'v2.0.0/COMPATIBILITY.md', '2.0.0/COMPATIBILITY.md', 'HEAD/COMPATIBILITY.md',
            'v2.0.0/netbox_plugin_demo/__init__.py',
        ])
        result = assess_compatibility('netbox-plugin-demo', '2.0.0', '4.5.1', '3.12.3',
                                      metadata, declaration=declaration)
        self.assertEqual(result.preliminary_status, 'conflict')

    def test_preliminary_skips_artifact_only_when_evidence_is_sufficient(self):
        from unittest.mock import patch
        from netbox_ops.plugin_compatibility import fetch_release_declaration

        metadata = self.metadata()
        with patch('netbox_ops.plugin_compatibility._distribution_gate') as artifact:
            artifact.return_value = None
            fetch_release_declaration(metadata, '2.0.0', opener=lambda *_a, **_kw: FakeResponse(b''),
                                      preliminary=True)
            artifact.assert_not_called()
            fetch_release_declaration(metadata, '2.0.0', opener=lambda *_a, **_kw: FakeResponse(b''))
            artifact.assert_called_once()
            artifact.reset_mock()
            metadata['info']['requires_dist'] = None
            fetch_release_declaration(metadata, '2.0.0', opener=lambda *_a, **_kw: FakeResponse(b''),
                                      preliminary=True)
            artifact.assert_called_once()

    def test_legacy_homepage_resolves_only_verified_github_transfer(self):
        from urllib.error import HTTPError
        from netbox_ops.plugin_compatibility import fetch_release_declaration

        metadata = {'info': {'name': 'netbox-reorder-rack', 'version': '1.1.4',
                             'home_page': 'https://github.com/minitriga/netbox-reorder-rack/',
                             'project_urls': {'Bug Tracker': 'https://github.com/minitriga/netbox-reorder-rack/issues'}}}
        original = 'https://api.github.com/repos/minitriga/netbox-reorder-rack'
        transferred = 'https://api.github.com/repositories/123'
        canonical = 'https://github.com/netbox-community/netbox-reorder-rack'
        matrix = b'|Release|Minimum NetBox Version|Maximum NetBox Version|\n|1.1.4|4.3.0|4.5.x|'
        for destination, identity in ((transferred, 123), (transferred, 456),
                                      ('https://example.invalid/repositories/123', 123)):
            calls = []
            def opener(request, timeout):
                url = request.full_url
                calls.append(url)
                if url == original:
                    raise HTTPError(url, 301, 'moved', {'Location': destination}, None)
                if url == transferred:
                    return FakeResponse(json.dumps({'id': identity, 'private': False, 'html_url': canonical,
                                                    'full_name': 'netbox-community/netbox-reorder-rack'}).encode())
                if url.endswith('/HEAD/COMPATIBILITY.md'):
                    return FakeResponse(matrix)
                return FakeResponse(b'')
            result = fetch_release_declaration(metadata, '1.1.4', opener=opener, preliminary=True)
            if destination == transferred and identity == 123:
                self.assertEqual(result.min_netbox, '4.3.0')
                self.assertEqual(result.max_netbox, '4.5.x')
                self.assertIn('/netbox-community/netbox-reorder-rack/HEAD/', result.source)
                # The PyPI API may also publish the same homepage in project_urls.
                duplicated = {'info': {**metadata['info'], 'project_urls': {
                    **metadata['info']['project_urls'], 'Homepage': metadata['info']['home_page']}}}
                calls.clear()
                self.assertEqual(fetch_release_declaration(duplicated, '1.1.4', opener=opener,
                                                           preliminary=True), result)
                self.assertEqual(calls[:2], [original, transferred])
            else:
                self.assertIsNone(result)
                self.assertEqual(calls, [original, transferred] if destination == transferred else [original])

    def test_stale_legacy_fork_uses_only_api_verified_upstream(self):
        from netbox_ops.plugin_compatibility import fetch_release_declaration

        metadata = {'info': {'name': 'netbox-reorder-rack', 'version': '1.1.4',
                             'home_page': 'https://github.com/minitriga/netbox-reorder-rack/',
                             'project_urls': {'Homepage': 'https://github.com/minitriga/netbox-reorder-rack/'}}}
        fork = {'id': 11, 'private': False, 'fork': True,
                'html_url': 'https://github.com/minitriga/netbox-reorder-rack',
                'full_name': 'minitriga/netbox-reorder-rack'}
        source = {'id': 22, 'private': False, 'fork': False,
                  'html_url': 'https://github.com/netbox-community/netbox-reorder-rack',
                  'full_name': 'netbox-community/netbox-reorder-rack'}
        matrix = b'|Release|Minimum NetBox Version|Maximum NetBox Version|\n|1.1.4|4.3.0|4.5.x|'
        for case in ('verified', 'fork-has-evidence', 'different-parent', 'private-source'):
            with self.subTest(case=case):
                result = {**fork, 'parent': dict(source), 'source': dict(source)}
                if case == 'different-parent':
                    result['parent']['id'] = 33
                if case == 'private-source':
                    result['source']['private'] = True
                calls = []
                def opener(request, timeout):
                    url = request.full_url
                    calls.append(url)
                    if url.startswith('https://api.github.com/'):
                        return FakeResponse(json.dumps(result).encode())
                    if ('/netbox-community/' in url and url.endswith('/HEAD/COMPATIBILITY.md')
                            or case == 'fork-has-evidence' and '/minitriga/' in url
                            and url.endswith('/v1.1.4/COMPATIBILITY.md')):
                        return FakeResponse(matrix)
                    return FakeResponse(b'')
                declaration = fetch_release_declaration(metadata, '1.1.4', opener=opener, preliminary=True)
                if case == 'verified':
                    self.assertIn('/netbox-community/', declaration.source)
                elif case == 'fork-has-evidence':
                    self.assertIn('/minitriga/', declaration.source)
                    self.assertFalse(any('/netbox-community/' in url for url in calls))
                else:
                    self.assertIsNone(declaration)
                    self.assertFalse(any('/netbox-community/' in url for url in calls))

    def test_default_branch_matrix_rejects_ambiguous_or_other_release(self):
        from netbox_ops.plugin_compatibility import fetch_release_declaration

        metadata = self.metadata()
        metadata['info']['requires_dist'] = None
        for matrix in (
            b'|Release|Minimum NetBox Version|Maximum NetBox Version|\n|2.1.0|4.5.0|4.6.x|',
            b'|Release|Minimum NetBox Version|Maximum NetBox Version|\n|2.0.0|4.5.0|',
            b'|Release|Minimum NetBox Version|Maximum NetBox Version|\n|2.0.0|4.5.0|4.6.x|\n|2.0.0|4.6.0|4.7.x|',
        ):
            def opener(request, timeout):
                return FakeResponse(matrix if request.full_url.endswith('/HEAD/COMPATIBILITY.md') else b'')
            self.assertIsNone(fetch_release_declaration(metadata, '2.0.0', opener=opener, preliminary=True))

    def test_release_response_redirect_and_oversize_rejected(self):
        from netbox_ops.plugin_compatibility import fetch_release_declaration

        class Redirected(FakeResponse):
            def geturl(self):
                return 'https://raw.githubusercontent.com/example/netbox-plugin-demo/main/README.md'

        for opener in (lambda *a, **kw: Redirected(b'|Release|Minimum NetBox Version|\n|2.0.0|4.5.0|'),
                       lambda *a, **kw: FakeResponse(b'x' * (128 * 1024 + 1))):
            self.assertIsNone(fetch_release_declaration(self.metadata(), '2.0.0', opener=opener))

    def test_no_untrusted_project_url_fetch(self):
        from netbox_ops.plugin_compatibility import fetch_release_declaration
        metadata = self.metadata()
        metadata['info']['project_urls']['Source'] = 'https://github.com.attacker.example/example/repo'
        fetches = []
        def opener(*args, **kwargs):
            fetches.append(args)
            return FakeResponse(b'')
        self.assertIsNone(fetch_release_declaration(metadata, '2.0.0', opener=opener))
        self.assertEqual(fetches, [])

    def test_review_latest_and_every_stage(self):
        from netbox_ops.plugin_compatibility import review_plugin_upgrade
        calls = []
        project = {'releases': {
            '2.0.0': [{'packagetype': 'bdist_wheel', 'requires_python': '>=3.12'}],
            '1.9.0': [{'packagetype': 'bdist_wheel', 'requires_python': '>=3.10'}],
            '2.1.0rc1': [{'packagetype': 'bdist_wheel'}],
        }}
        def fetcher(*args):
            calls.append(args)
            return project if len(args) == 1 else self.metadata()
        review = review_plugin_upgrade('netbox-plugin-demo', ['4.5.0', '4.7.0'],
                                       ['3.12', '3.12'], fetcher=fetcher,
                                       docs_fetcher=lambda *_: None)
        self.assertEqual(review.selected_version, '2.0.0')
        self.assertEqual(review.release_status, 'verified')
        self.assertEqual([s.status for s in review.stages], ['uncertain', 'blocked'])
        self.assertEqual(review.stages[0].alternatives, ('1.9.0',))
        self.assertEqual(calls, [('netbox-plugin-demo',), ('netbox-plugin-demo', '2.0.0')])

    def test_pypi_error_never_proves_incompatibility(self):
        from urllib.error import URLError
        from netbox_ops.plugin_compatibility import review_plugin_upgrade
        def fetcher(*_):
            raise URLError('Connection refused')
        review = review_plugin_upgrade('netbox-plugin-demo', ['4.5.0'], ['3.12.1'],
                                       version='2.0.0', fetcher=fetcher)
        self.assertEqual(review.stages[0].status, 'uncertain')
        self.assertEqual(review.release_status, 'unknown')
        self.assertTrue(review.warnings)

    def test_missing_release_is_unavailable_not_a_compatibility_conflict(self):
        from netbox_ops.plugin_compatibility import review_plugin_upgrade

        def fetcher(*args):
            if len(args) == 1:
                return {'releases': {'1.0.0': [{'packagetype': 'bdist_wheel'}]}}
            raise OSError('Offline')

        review = review_plugin_upgrade('netbox-plugin-demo', ['4.5.0'], ['3.12'],
                                       version='2.0.0', fetcher=fetcher)
        self.assertEqual(review.selected_version, '2.0.0')
        self.assertEqual(review.release_status, 'unavailable')
        self.assertEqual(review.stages[0].status, 'uncertain')

    def test_exact_release_response_can_resolve_stale_listing(self):
        from netbox_ops.plugin_compatibility import review_plugin_upgrade

        def fetcher(*args):
            if len(args) == 1:
                return {'releases': {}}
            return {**self.metadata(), 'urls': [{'packagetype': 'bdist_wheel'}]}

        review = review_plugin_upgrade('netbox-plugin-demo', ['4.5.0'], ['3.12'],
                                       version='2.0.0', fetcher=fetcher,
                                       docs_fetcher=lambda *_: None)
        self.assertEqual(review.release_status, 'verified')

    def test_yanked_release_is_not_available(self):
        from netbox_ops.plugin_compatibility import review_plugin_upgrade

        files = [{'packagetype': 'bdist_wheel', 'yanked': True}]

        def fetcher(*args):
            if len(args) == 1:
                return {'releases': {'2.0.0': files}}
            return {**self.metadata(), 'urls': files}

        review = review_plugin_upgrade('netbox-plugin-demo', ['4.5.0'], ['3.12'],
                                       version='2.0.0', fetcher=fetcher,
                                       docs_fetcher=lambda *_: None)
        self.assertEqual(review.release_status, 'unavailable')

    def test_malformed_listing_does_not_crash_exact_version_review(self):
        from netbox_ops.plugin_compatibility import review_plugin_upgrade

        def fetcher(*args):
            if len(args) == 1:
                return {'releases': None}
            raise OSError('Offline')

        review = review_plugin_upgrade('netbox-plugin-demo', ['4.5.0'], ['3.12'],
                                       version='2.0.0', fetcher=fetcher)
        self.assertEqual(review.release_status, 'unknown')

    def test_malformed_release_entry_stays_unknown(self):
        from netbox_ops.plugin_compatibility import review_plugin_upgrade

        def fetcher(*args):
            if len(args) == 1:
                return {'releases': {'2.0.0': 42}}
            raise OSError('Offline')

        review = review_plugin_upgrade('netbox-plugin-demo', ['4.5.0'], ['3.12'],
                                       version='2.0.0', fetcher=fetcher)
        self.assertEqual(review.release_status, 'unknown')

    def test_file_level_python_conflict_proven(self):
        result = assess_compatibility('netbox-plugin-demo', '2.0.0', '4.5.0', '3.12.0',
                                      self.metadata(), published_files=[{'requires_python': '>=3.13'}])
        self.assertEqual(result.status, 'blocked')
