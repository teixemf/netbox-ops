"""Offline verified-wheel, static graph, and advisory lifecycle tests."""
from __future__ import annotations

import hashlib
import io
import stat
import struct
import unittest
import warnings
import zipfile
from dataclasses import replace
from unittest.mock import Mock, patch
from urllib.error import URLError

from netbox_ops.i18n import Translator
from netbox_ops.plugin_evidence import EvidenceLimit
from netbox_ops.plugin_migration_artifacts import (
    ArtifactSource, Migration, MigrationGraph, MigrationKey, ScanBudget, scan_wheel,
)
from netbox_ops.plugin_migrations import (
    MigrationCoverage, MigrationKind, compare_migrations, migration_lines,
)
from netbox_ops.plugin_upgrade_paths import PluginPathReview, path_heading
from netbox_ops.upgrade_targets import TargetModel, TargetSelection
from tests.upgrade import test_upgrade_targets
from tests.upgrade.test_plugin_upgrade_paths import Response, inventory

PACKAGE = 'demo-plugin'
MODULE = 'demo_plugin'
OLD = '1.0.0'
TARGET = '2.0.0'
INIT = """from netbox.plugins import PluginConfig
class DemoConfig(PluginConfig):
    name = "demo_plugin"
config = DemoConfig
"""


def migration(deps=(), replaces=(), operations=(), *, imports='from django.db import migrations'):
    return (f'{imports}\nclass Migration(migrations.Migration):\n'
            f'    dependencies = {deps!r}\n    replaces = {replaces!r}\n'
            f'    operations = [{", ".join(operations)}]\n')


def wheel(version, files, *, init=INIT, entries=(), metadata_name=PACKAGE):
    buffer = io.BytesIO()
    stem = f'demo_plugin-{version}'
    with warnings.catch_warnings(), zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        warnings.simplefilter('ignore', UserWarning)
        archive.writestr(f'{stem}.dist-info/METADATA',
                         f'Metadata-Version: 2.4\nName: {metadata_name}\nVersion: {version}\n\n')
        archive.writestr('demo_plugin/__init__.py', init)
        archive.writestr('demo_plugin/migrations/__init__.py', '')
        for name, source in files.items():
            archive.writestr(f'demo_plugin/migrations/{name}.py', source)
        for name, source in entries:
            archive.writestr(name, source)
    return buffer.getvalue()


def wheel_url(version):
    return f'https://files.pythonhosted.org/packages/aa/bb/demo_plugin-{version}-py3-none-any.whl'


class Wheels:
    def __init__(self):
        self.payloads = {
            OLD: wheel(OLD, {'0001_initial': migration()}),
            TARGET: wheel(TARGET, {
                '0001_initial': migration(),
                '0002_update': migration(((MODULE, '0001_initial'),), operations=('migrations.RunPython(forwards)',)),
            }),
        }
        self.overrides = {}
        self.open = Mock(side_effect=self.response)

    def metadata(self, version):
        payload = self.payloads[version]
        url = wheel_url(version)
        file = {'packagetype': 'bdist_wheel', 'yanked': False, 'url': url, 'filename': url.rsplit('/', 1)[-1],
                'size': len(payload), 'digests': {'sha256': hashlib.sha256(payload).hexdigest()},
                'requires_python': '>=3.12'}
        info = {'name': PACKAGE, 'version': version, 'requires_python': '>=3.12',
                'requires_dist': ['netbox>=4.4,<4.6']}
        release = {'info': info, 'urls': [file]}
        release.update(self.overrides.get(version, {}))
        return release

    def response(self, request, timeout):
        url = request.full_url
        if url.startswith(f'https://pypi.org/pypi/{PACKAGE}/'):
            return Response(self.metadata(url.split('/')[-2]), url)
        for version in self.payloads:
            if url == wheel_url(version):
                return Response(self.payloads[version], url)
        raise AssertionError(f'Unexpected endpoint {url}')


class WheelTests(unittest.TestCase):
    def setUp(self):
        self.wheels = Wheels()

    def scan(self, version=TARGET, budget=None):
        budget = budget or ScanBudget(self.wheels.open, None, lambda: 0)
        return scan_wheel(budget, PACKAGE, version, MODULE, {})

    def advisory(self, service=None):
        service = service or PluginPathReview(inventory((PACKAGE, MODULE, OLD)), opener=self.wheels.open)
        return service.assess('4.4.0', '4.4.0', '3.12.3', {PACKAGE: OLD}, ((PACKAGE, TARGET),))[0]

    def test_exact_verified_pair_with_data_and_no_database_evidence(self):
        advisory = self.advisory()
        self.assertEqual(advisory.migrations.coverage, MigrationCoverage.STATIC)
        self.assertEqual(advisory.migrations.findings[0].kind, MigrationKind.DATA)
        self.assertIn('RunPython', advisory.migrations.findings[0].examples[0])
        self.assertEqual([source.version for source in advisory.migrations.sources], [OLD, TARGET])
        self.assertEqual(advisory.migrations.sources[1].sha256,
                         hashlib.sha256(self.wheels.payloads[TARGET]).hexdigest())
        t = Translator('pt')
        self.assertIn(t('migration_db_unverified'), migration_lines(advisory.migrations, t, details=True))
        self.assertIn(t('migration_headline_review'), path_heading(advisory, t))
        self.assertEqual(self.wheels.open.call_count, 4)

    def test_digest_identity_yank_and_unsupported_layout(self):
        for value, reason in (({'digests': {'sha256': '0' * 64}}, 'digest'),
                              ({'url': 'https://other.invalid/demo_plugin-2.0.0-py3-none-any.whl'}, 'identity'),
                              ({'yanked': True}, 'wheel_missing'),
                              ({'filename': 'demo_plugin-2.0.0-cp312-none-any.whl'}, 'wheel_layout')):
            with self.subTest(reason=reason):
                release = self.wheels.metadata(TARGET)
                release['urls'][0].update(value)
                self.wheels.overrides[TARGET] = release
                with self.assertRaisesRegex(EvidenceLimit, reason):
                    self.scan()
                self.wheels.overrides.clear()
        self.wheels.payloads[TARGET] = wheel(TARGET, {}, metadata_name='unrelated-plugin')
        with self.assertRaisesRegex(EvidenceLimit, 'identity'):
            self.scan()

    def test_archive_path_type_duplicates_nested_and_malformed(self):
        link = zipfile.ZipInfo('demo_plugin/link')
        link.create_system = 3
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        entries = (
            (('../relative.txt', 'x'),),
            (('demo_plugin/a.zip', 'x'),),
            (('demo_plugin/Same.py', ''), ('demo_plugin/same.py', '')),
            (('demo_plugin/__init__.py', INIT),),
            ((link, 'target'),),
            (('demo_plugin/a', ''), ('demo_plugin/a/b.py', '')),
        )
        for members in entries:
            with self.subTest(members=members):
                self.wheels.payloads[TARGET] = wheel(TARGET, {}, entries=members)
                with self.assertRaisesRegex(EvidenceLimit, 'archive'):
                    self.scan()
        directory_mismatch = bytearray(wheel(TARGET, {}))
        struct.pack_into('<2H', directory_mismatch, len(directory_mismatch) - 14, 1, 1)
        self.wheels.payloads[TARGET] = bytes(directory_mismatch)
        with self.assertRaisesRegex(EvidenceLimit, 'archive'):
            self.scan()
        self.wheels.payloads[TARGET] = b'invalid zip representation'
        with self.assertRaisesRegex(EvidenceLimit, 'archive'):
            self.scan()

    def test_archive_and_ast_resources_are_bounded(self):
        self.wheels.payloads[TARGET] = wheel(TARGET, {'0001_initial': migration()})
        for constant, limit, reason in (('_MAX_ENTRIES', 3, 'size'), ('_MAX_ADVERTISED', 50, 'size'),
                                        ('_MAX_FILE', 8, 'size'), ('_MAX_MIGRATIONS', 0, 'size'),
                                        ('_MAX_AST_NODES', 5, 'ast_limit'), ('_MAX_AST_DEPTH', 3, 'ast_limit')):
            with self.subTest(constant=constant), patch(f'netbox_ops.plugin_migration_artifacts.{constant}', limit):
                with self.assertRaisesRegex(EvidenceLimit, reason):
                    self.scan()
        budget = ScanBudget(self.wheels.open, None, lambda: 0)
        budget.files = 1
        with self.assertRaisesRegex(EvidenceLimit, 'budget'):
            self.scan(budget=budget)
        budget = ScanBudget(self.wheels.open, None, lambda: 0)
        budget.reader.bytes = 2048
        self.scan(OLD, budget)
        with self.assertRaisesRegex(EvidenceLimit, 'size'):
            budget.reader.bytes = 16
            self.scan(budget=budget)

    def test_dynamic_fields_alias_resolution_and_app_labels(self):
        self.wheels.payloads[TARGET] = wheel(TARGET, {
            '0001_initial': migration(),
            '0002_dynamic': migration().replace('dependencies = ()', 'dependencies = runtime()'),
            '0004_order': migration().replace('replaces = ()', 'run_before = [("ipam", "0005")]'),
            '0003_data': migration(operations=('m.RunSQL("SELECT 1")',),
                                   imports='from django.db import migrations as m').replace('migrations.Migration', 'm.Migration'),
        })
        result = self.advisory()
        self.assertEqual(result.migrations.coverage, MigrationCoverage.PARTIAL)
        self.assertEqual({row.kind for row in result.migrations.findings}, {MigrationKind.DATA, MigrationKind.DYNAMIC})
        self.assertEqual(result.migrations.findings[0].count, 2)
        self.assertIn('RunSQL', result.migrations.findings[1].examples[0])
        self.wheels.payloads[TARGET] = wheel(TARGET, {}, init=INIT.replace('    name', '    label = get_label()\n    name'))
        with self.assertRaisesRegex(EvidenceLimit, 'app_identity'):
            self.scan()
        self.wheels.payloads[TARGET] = wheel(TARGET, {}, init=INIT.replace('    name', '    label = "renamed"\n    name'))
        self.assertEqual(self.advisory().migrations.findings[0].kind, MigrationKind.APP_CHANGED)

    def test_timeout_unknown_safe_retry_cache_and_fresh_inventory(self):
        service = PluginPathReview(inventory((PACKAGE, MODULE, OLD)), opener=self.wheels.open)
        fixture = self.wheels.response

        def unavailable(request, timeout):
            if request.full_url == wheel_url(TARGET):
                raise URLError('synthetic unavailable')
            return fixture(request, timeout)

        self.wheels.open.side_effect = unavailable
        result = self.advisory(service)
        self.assertEqual(result.migrations.limitation, 'unavailable')
        self.assertEqual([item.version for item in result.migrations.sources], [OLD])
        self.wheels.open.side_effect = fixture
        result = self.advisory(service)
        self.assertEqual(result.migrations.coverage, MigrationCoverage.STATIC)
        calls = self.wheels.open.call_count
        self.advisory(service)
        self.assertEqual(self.wheels.open.call_count, calls + 1)  # documentation metadata only
        refreshed = PluginPathReview(inventory((PACKAGE, MODULE, OLD)), opener=self.wheels.open)
        self.advisory(refreshed)
        self.assertEqual(self.wheels.open.call_count, calls + 5)

    def test_cancellation_deadline_and_noop(self):
        now = [0]
        self.wheels.open.side_effect = lambda request, timeout: (
            now.__setitem__(0, 10), self.wheels.response(request, timeout))[1]
        budget = ScanBudget(self.wheels.open, None, lambda: now[0])
        with self.assertRaisesRegex(EvidenceLimit, 'budget'):
            self.scan(budget=budget)
        # Cancellation interrupts an in-flight review before it is accepted or cached.
        from concurrent.futures import CancelledError
        cancelled = Mock(side_effect=[False, True])
        with self.assertRaises(CancelledError):
            self.scan(budget=ScanBudget(self.wheels.open, cancelled, lambda: 0))
        service = PluginPathReview(inventory((PACKAGE, MODULE, OLD)), opener=self.wheels.open)
        calls = self.wheels.open.call_count
        self.assertEqual(service.assess('4.4.0', '4.4.2', '3.12.3', {PACKAGE: OLD}, ((PACKAGE, OLD),)), ())
        self.assertEqual(self.wheels.open.call_count, calls)

    def test_compatibility_and_static_gap_independent_with_stale_selection(self):
        fixture = test_upgrade_targets.TargetModelTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.wheels.payloads[TARGET] = wheel(TARGET, {
            '0002_target': migration(((MODULE, '0001_initial'),)),
        })
        version_set = (OLD, TARGET)
        def fetch(package, version=None):
            if version is not None:
                return self.wheels.metadata(version)
            return {'releases': {v: self.wheels.metadata(v)['urls'] for v in version_set}}

        context = replace(fixture.context, inventory=inventory((PACKAGE, MODULE, OLD)))
        model = TargetModel(context, fetcher=fetch, docs_fetcher=lambda *_: None, path_opener=self.wheels.open)
        model.selection = TargetSelection('4.4.0', ((PACKAGE, TARGET),))
        result = model.evaluate(model.request())
        row = result.rows[1]
        self.assertEqual(row.assessment.status, 'supported')
        self.assertEqual(row.plugin_path.migrations.headline, 'gap')
        self.assertTrue(model.accept(result))
        refreshed = model.refreshed(context)
        self.assertEqual(refreshed.selection, result.selection)
        self.assertFalse(refreshed.accept(result))
        model.reset()
        neutral = model.evaluate(model.request())
        self.assertIsNone(neutral.rows[1].plugin_path)


class GraphTests(unittest.TestCase):
    source = ArtifactSource('1.0', 'https://example.invalid/synthetic.whl', '0' * 64)

    def graph(self, *migrations):
        return MigrationGraph(MODULE, self.source, migrations)

    def test_intact_missing_removed_and_cross_app(self):
        initial = Migration('0001', (), (), ())
        key = MigrationKey(MODULE, '0001')
        old = self.graph(initial)
        next_step = Migration('0002', (key,), (), ())
        self.assertEqual(compare_migrations(old, self.graph(initial, next_step))[0].kind, MigrationKind.INTACT)
        self.assertEqual({item.kind for item in compare_migrations(old, self.graph(next_step))},
                         {MigrationKind.MISSING, MigrationKind.REMOVED})
        external = Migration('0003', (MigrationKey('ipam', '0010'),), (), ())
        self.assertEqual(compare_migrations(old, self.graph(initial, external))[0].kind, MigrationKind.CROSS_APP)

    def test_squash_distinguishes_applied_subsets_and_retained_originals(self):
        a, b = MigrationKey(MODULE, '0001'), MigrationKey(MODULE, '0002')
        originals = Migration('0001', (), (), ()), Migration('0002', (a,), (), ())
        old = self.graph(*originals)
        squash = Migration('0001_squash', (), (a, b), ())
        next_step = Migration('0003', (b,), (), ())
        target = self.graph(squash, next_step)
        for applied, present, kind in (
            (None, False, MigrationKind.REPLACEMENT_MISSING_ORIGINALS),
            (None, True, MigrationKind.REPLACEMENT),
            (frozenset(), False, MigrationKind.UNUSED_REPLACEMENT),
            (frozenset((a, b)), False, MigrationKind.FULL_REPLACEMENT),
            (frozenset((a,)), False, MigrationKind.PARTIAL_MISSING),
            (frozenset((a,)), True, MigrationKind.PARTIAL_PRESENT),
        ):
            with self.subTest(applied=applied, present=present):
                chosen = self.graph(*target.migrations, *originals) if present else target
                kinds = {item.kind for item in compare_migrations(old, chosen, applied=applied)}
                self.assertIn(kind, kinds)
                self.assertEqual(MigrationKind.MISSING in kinds, kind == MigrationKind.PARTIAL_MISSING)

    def test_ambiguous_replacements_and_cycle(self):
        a, b = MigrationKey(MODULE, '0001'), MigrationKey(MODULE, '0002')
        graph = self.graph(Migration('0001', (b,), (), ()), Migration('0002', (a,), (), ()))
        self.assertEqual(compare_migrations(graph, graph)[0].kind, MigrationKind.CYCLE)
        target = self.graph(Migration('squash_a', (), (a, b), ()), Migration('squash_b', (), (b,), ()),
                            Migration('0003', (b,), (), ()))
        kinds = {item.kind for item in compare_migrations(graph, target)}
        self.assertIn(MigrationKind.CONFLICT, kinds)
        self.assertIn(MigrationKind.MISSING, kinds)
