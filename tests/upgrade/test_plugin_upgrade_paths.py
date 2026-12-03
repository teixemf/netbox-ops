"""Offline advisory behavior with exact synthetic release metadata."""
from __future__ import annotations

import io
import json
import unittest
from concurrent.futures import CancelledError
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError

from netbox_ops.i18n import Translator
from netbox_ops.plugin_inventory import InstalledPackage, PluginInventory
from netbox_ops.plugin_upgrade_paths import (
    _CACHE_SECONDS, _MAX_REQUESTS, _MAX_RESPONSE, Coverage, PathKind, PluginPathReview, path_lines,
)
from netbox_ops.upgrade_targets import TargetModel, TargetSelection
from tests.upgrade import test_upgrade_targets


def inventory(*items):
    packages = tuple(InstalledPackage(name, version, (module,)) for name, module, version in items)
    return PluginInventory(Path('/opt/netbox'), None, (), packages,
                           tuple(item[1] for item in items), (), ())


def metadata(package, version, repo=None):
    return {'info': {'name': package, 'version': version,
                     'project_urls': {'Source': repo or f'https://github.com/publisher/{package}'}},
            'urls': [{'packagetype': 'bdist_wheel'}]}


class Response(io.BytesIO):
    def __init__(self, value, url=None, length=None):
        data = value if isinstance(value, bytes) else json.dumps(value).encode()
        super().__init__(data)
        self.url = url
        self.headers = {'Content-Length': str(length if length is not None else len(data))}

    def geturl(self):
        return self.url


class PluginPathTests(unittest.TestCase):
    def setUp(self):
        self.items = inventory(('demo-plugin', 'demo_plugin', '1.0'))
        self.notes = [{'tag_name': 'v2.0', 'body': 'Ordinary bug fixes.'}]
        self.exact = {}
        self.tags = {}
        self.open = Mock(side_effect=self.open_fixture)
        self.now = 0

    def open_fixture(self, request, timeout):
        self.assertGreater(timeout, 0)
        self.assertLessEqual(timeout, 3)
        url = request.full_url
        if url.startswith('https://pypi.org/pypi/'):
            package, version, _ = url.removeprefix('https://pypi.org/pypi/').split('/')
            value = self.exact.get((package, version), metadata(package, version))
        elif '/releases/tags/' in url:
            tag = url.rsplit('/', maxsplit=1)[-1]
            if tag not in self.tags:
                raise HTTPError(url, 404, 'not found', {}, None)
            value = self.tags[tag]
        else:
            self.assertRegex(url, r'^https://api\.github\.com/repos/publisher/[^/]+/releases\?per_page=8$')
            value = self.notes
        if isinstance(value, Exception):
            raise value
        if isinstance(value, Response):
            return value
        return Response(value, url)

    def evaluate(self, service=None, **kwargs):
        service = service or PluginPathReview(self.items, opener=self.open)
        return service.assess('4.4.0', '4.4.2', '3.12.3', {'demo-plugin': '1.0'},
                              (('demo-plugin', '2.0'),), include_migrations=False, **kwargs)[0]

    def test_exact_intervening_notes_are_signals_only(self):
        self.notes += [{'tag_name': '1.5', 'body': 'You must upgrade to 1.5.\x1b[2J'},
                       {'tag_name': '1.0', 'body': 'Breaking change in the installed release'},
                       {'tag_name': '3.0', 'body': 'Breaking change in an unselected release'}]
        result = self.evaluate()
        self.assertEqual(result.coverage, Coverage.INSPECTED)
        self.assertEqual(result.findings[0].kind, PathKind.REVIEW)
        self.assertEqual([source.ref for source in result.inspected], ['v2.0', '1.5'])
        lines = '\n'.join(path_lines(result, Translator('en')))
        self.assertIn('releases/tag/1.5', lines)
        self.assertNotIn('must upgrade', lines)
        self.assertNotIn('\x1b', lines)

    def test_missing_and_truncated_release_coverage(self):
        with self.subTest('no signal'):
            result = self.evaluate()
            self.assertEqual(result.findings[0].kind, PathKind.NO_SIGNAL)
        with self.subTest('selected notes missing'):
            self.notes = [{'tag_name': '2.0', 'body': None}, {'tag_name': '1.5', 'body': 'Bug fixes.'}]
            self.assertEqual(self.evaluate().coverage, Coverage.PARTIAL)
        with self.subTest('bounded page'):
            self.notes = [{'tag_name': '2.0', 'body': 'Bug fixes.'}] + [
                {'tag_name': f'3.{number}', 'body': 'Later release.'} for number in range(7)
            ]
            self.assertEqual(self.evaluate().limitation, 'page')
        with self.subTest('truncated transfer'):
            self.notes = Response([], 'https://api.github.com/repos/publisher/demo-plugin/releases?per_page=8',
                                  length=20)
            self.assertEqual(self.evaluate().limitation, 'incomplete')

    def test_exact_published_target_outside_recent_page(self):
        self.notes = [{'tag_name': '3.0', 'body': 'Later release.'}]
        self.tags['v2.0'] = {'tag_name': 'v2.0', 'body': 'Data migration information.'}
        result = self.evaluate()
        self.assertEqual(result.coverage, Coverage.PARTIAL)
        self.assertEqual(result.findings[0].kind, PathKind.REVIEW)
        self.assertEqual([source.ref for source in result.inspected], ['v2.0'])
        self.tags['2.0'] = {'tag_name': '2.0', 'body': 'Different notes.'}
        self.assertEqual(self.evaluate().coverage, Coverage.CONFLICT)

    def test_identity_conflict_and_unavailable_sources(self):
        url = 'https://api.github.com/repos/publisher/demo-plugin/releases?per_page=8'
        fixtures = (
            ([{'tag_name': '2.0', 'body': 'a'}, {'tag_name': 'v2.0', 'body': 'b'}], 'conflict'),
            (URLError('private transport detail'), 'unavailable'),
            (Response(b'{bad', url), 'malformed'),
            (Response(b'a' * (_MAX_RESPONSE + 1), url), 'size'),
            (Response([], 'https://example.com/redirected'), 'identity'),
        )
        for payload, reason in fixtures:
            with self.subTest(reason=reason):
                self.notes = payload
                result = self.evaluate()
                self.assertEqual(result.limitation, reason)
                self.assertEqual(result.findings[0].kind, PathKind.UNKNOWN)
        self.exact['demo-plugin', '1.0'] = metadata('demo-plugin', '1.0', 'https://github.com/fork/demo-plugin')
        self.assertEqual(self.evaluate().coverage, Coverage.CONFLICT)
        self.exact['demo-plugin', '2.0'] = metadata('different', '2.0')
        self.assertEqual(self.evaluate().limitation, 'identity')

    def test_aggregate_request_budget_noop_and_ambiguous_modules(self):
        items = inventory(*((f'plugin-{i}', f'plugin_{i}', '1.0') for i in range(4)))
        review = PluginPathReview(items, opener=self.open)
        current = {item.name: '1.0' for item in items.packages}
        self.assertFalse(review.assess('4.4.0', '4.4.0', '3.12', current, current.items()))
        self.open.assert_not_called()
        result = review.assess('4.4.0', '4.4.2', '3.12', current,
                               tuple((name, '2.0') for name in current), include_migrations=False)
        self.assertEqual(self.open.call_count, _MAX_REQUESTS)
        self.assertEqual([item.limitation for item in result], ['inspected', 'inspected', 'budget', 'budget'])
        ambiguous = replace(items, packages=(*items.packages, InstalledPackage('other', '1.0', ('plugin_0',))))
        ambiguous_review = PluginPathReview(ambiguous, opener=self.open)
        self.assertEqual(ambiguous_review.assess('4.4.0', '4.4.0', '3.12', current, (('plugin-0', '2.0'),)), ())

    def test_aggregate_bytes_and_cache_eviction(self):
        items = inventory(('demo-plugin', 'demo_plugin', '1.0'))
        url = 'https://api.github.com/repos/publisher/demo-plugin/releases?per_page=8'
        # Both release metadata objects fit individually. Their combined usage
        # can leave the final release page over the remaining byte allowance.
        with patch('netbox_ops.plugin_upgrade_paths._MAX_BYTES', 395):
            self.notes = Response([{'tag_name': '2.0', 'body': 'Notes' * 40}], url)
            self.assertEqual(self.evaluate().limitation, 'size')

        self.notes = [{'tag_name': '2.0', 'body': 'Fixes'}]
        review = PluginPathReview(items, opener=self.open)
        with patch('netbox_ops.plugin_upgrade_paths._CACHE_SIZE', 1):
            self.evaluate(review)
            review.assess('4.4.0', '4.4.3', '3.12.3', {'demo-plugin': '1.0'}, (('demo-plugin', '2.0'),), include_migrations=False)
            calls = self.open.call_count
            self.evaluate(review)
            self.assertEqual(self.open.call_count, calls + 3)

    def test_cancel_deadline_and_retry_cache(self):
        service = PluginPathReview(self.items, opener=self.open, clock=lambda: self.now)
        with self.assertRaises(CancelledError):
            self.evaluate(service, cancelled=lambda: True)
        self.open.assert_not_called()
        self.notes = URLError('temporary')
        self.assertEqual(self.evaluate(service).limitation, 'unavailable')
        self.notes = [{'tag_name': '2.0', 'body': 'Fixes'}]
        self.assertEqual(self.evaluate(service).coverage, Coverage.INSPECTED)
        calls = self.open.call_count
        self.evaluate(service)
        self.assertEqual(self.open.call_count, calls)
        self.now += _CACHE_SECONDS
        self.evaluate(service)
        self.assertEqual(self.open.call_count, calls + 3)

        def slow(request, timeout):
            self.now += 10
            return Response({}, request.full_url)

        self.assertEqual(self.evaluate(PluginPathReview(self.items, opener=slow, clock=lambda: self.now))
                         .limitation, 'budget')

    def test_reviewed_conditions_and_core_only_applicability(self):
        items = inventory(('ipfabric-netbox', 'ipfabric_netbox', '3.8.0'),
                          ('netbox-plugin-dns', 'netbox_dns', '1.0.7'),
                          ('netbox-acls', 'netbox_acls', '2.0.0'))
        blocked = Mock(side_effect=URLError('disabled'))
        review = PluginPathReview(items, opener=blocked)
        pins = {item.name: item.version for item in items.packages}
        result, = review.assess('4.2.6', '4.3.0', '3.12.3', pins, pins.items())
        self.assertEqual(result.findings[0].kind, PathKind.RECOMMENDED)
        self.assertEqual(result.coverage, Coverage.REVIEWED)
        self.assertEqual(len(result.findings[0].sources), 2)
        self.assertIn('plugin <4.0.1 → unchanged', '\n'.join(path_lines(result, Translator('en'))))
        self.assertEqual(result.findings[0].candidate.exact, '4.0.1')
        blocked.assert_not_called()
        self.assertFalse(review.assess('4.2.4', '4.3.0', '3.12', pins, pins.items()))
        dns, acl = review.assess('4.6.1', '4.7.0', '3.12', pins,
                                 (('netbox-plugin-dns', '1.1.0'), ('netbox-acls', '2.1.0')))
        self.assertEqual(dns.findings[0].kind, PathKind.CONDITIONAL)
        self.assertEqual(dns.findings[0].condition, 'dns_coupling')
        self.assertEqual(acl.findings[0].kind, PathKind.REQUIRED)
        self.assertEqual(acl.coverage, Coverage.UNKNOWN)
        self.assertIn('obrigatória', '\n'.join(path_lines(acl, Translator('pt'))))
        risk, = review.assess('4.4.0', '4.4.0', '3.12', pins, (('netbox-plugin-dns', '1.5.12'),))
        self.assertEqual(risk.findings[0].kind, PathKind.KNOWN_RISK)
        later, = review.assess('4.1.0', '4.1.0', '3.12', {'netbox-plugin-dns': '1.1.0'},
                               (('netbox-plugin-dns', '1.2.0'),))
        self.assertEqual(later.findings[0].kind, PathKind.UNKNOWN)

    def test_target_snapshot_has_independent_path_and_rejects_stale_refresh(self):
        fixture = test_upgrade_targets.TargetModelTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)

        def fetch(name, version=None):
            data = fixture.fetch(name, version)
            if version is not None:
                data['info']['project_urls'] = {'Source': 'https://github.com/publisher/demo-plugin'}
            return data

        self.notes = [{'tag_name': '3.0.0', 'body': 'Review the breaking changes.'}]
        model = TargetModel(fixture.context, fetcher=fetch, docs_fetcher=fixture.docs, path_opener=self.open)
        model.selection = TargetSelection('4.4.0', (('demo-plugin', '3.0.0'),))
        old_request = model.request()
        result = model.evaluate(old_request)
        self.assertEqual(result.rows[1].assessment.status, 'supported')
        self.assertEqual(result.rows[1].plugin_path.findings[0].kind, PathKind.REVIEW)
        model.reset()
        self.assertFalse(model.accept(result))
        neutral = model.evaluate(model.request())
        self.assertIsNone(neutral.rows[1].plugin_path)
        self.assertTrue(model.accept(neutral))
        refreshed = model.refreshed(fixture.context)
        self.assertFalse(refreshed.accept(result))
        self.assertEqual(refreshed.selection, model.installed)
