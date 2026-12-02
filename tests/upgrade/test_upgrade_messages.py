"""Presentation keeps structured guidance separate from its stable English value."""
from copy import deepcopy
import json
from string import Formatter
import unittest

from netbox_ops.i18n import Translator
from netbox_ops.plugin_compatibility import assess_compatibility
from netbox_ops.upgrade_diagnostics import CommandFailure, execution_error_lines
from netbox_ops.upgrade_messages import UpgradeMessage, diagnostic_prefix, render_upgrade_message


class UpgradeMessageTests(unittest.TestCase):
    def test_catalogue_placeholders_match(self):
        en, pt = Translator('en'), Translator('pt')

        def fields(template):
            return {field for _, field, _, _ in Formatter().parse(template) if field is not None}

        for key in en.messages:
            if key.startswith(('upgrade_msg_', 'ut_key_')):
                with self.subTest(key=key):
                    self.assertIn(key, pt.messages)
                    self.assertEqual(fields(en.messages[key]), fields(pt.messages[key]))

    def test_compatibility_details_preserve_technical_values_and_legacy_serialization(self):
        en, pt = Translator('en'), Translator('pt')
        check = assess_compatibility(
            'example-plugin', '2.0.0', '4.4.2', '3.12.3',
            {'info': {'name': 'example-plugin', 'version': '2.0.0',
                      'requires_dist': ['netbox>=4.5,<5'], 'requires_python': '>=3.12'}},
            published_files=[{'packagetype': 'bdist_wheel'}],
        )
        self.assertEqual(check.status, 'blocked')
        finding = next(e for e in check.evidence if e.source == 'PyPI Requires-Dist')
        raw = 'NetBox 4.4.2 violates declared dependency >=4.5,<5'
        self.assertEqual(json.dumps(finding.detail), json.dumps(raw))
        self.assertEqual(render_upgrade_message(finding.detail, en), raw)
        evidence = diagnostic_prefix(finding.source, deepcopy(finding.detail))
        self.assertEqual(render_upgrade_message(evidence, pt),
                         'PyPI Requires-Dist: O NetBox 4.4.2 é incompatível com a dependência declarada >=4.5,<5')

        upstream = 'Unverified source {version}'
        self.assertEqual(render_upgrade_message(upstream, pt), upstream)
        item = UpgradeMessage('{prefix}: {message}', 'prefix', prefix='example-plugin', message=upstream)
        self.assertEqual(render_upgrade_message(item, pt), f'example-plugin: {upstream}')

    def test_command_localization_preserves_cli_and_sanitized_values(self):
        pt = Translator('pt')
        failure = CommandFailure('wheel.ldap', 'timeout', timeout=180)
        localized = execution_error_lines(failure, pt, localized=True)[0]
        self.assertIn('Compilação isolada da wheel python-ldap', localized)
        self.assertIn('180 s', localized)
        self.assertIn('timed out after 180s', execution_error_lines(failure, pt)[0])

        bad = CommandFailure('private-url\x1b[2J', 'private-token', code=2000)
        localized = execution_error_lines(bad, pt, localized=True)[0]
        self.assertIn('Comando de atualização', localized)
        self.assertNotIn('private-', localized)
        self.assertNotIn('\x1b', localized)
