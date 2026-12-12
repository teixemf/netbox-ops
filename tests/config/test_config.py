from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from netbox_ops.config import DEFAULT_UNITS, ConfigError, load_config, reload_migration_configuration
from netbox_ops.migration_environment import MigrationEnvironmentError, MigrationEnvironmentReason


GOOD_SYSTEMD_RESPONSE = '\n'.join([
    'LoadState=loaded', 'ActiveState=active', 'SubState=running',
    'UnitFileState=enabled']) + '\n'


class ConfigurationTests(unittest.TestCase):
    def test_default_mapping(self):
        with patch('netbox_ops.config.default_units', return_value=DEFAULT_UNITS.copy()), \
             tempfile.TemporaryDirectory(dir='/root') as temp:
            config = load_config(Path(temp) / 'missing.json')
        self.assertEqual(config.units['postgresql'], 'postgresql.service')

    def test_local_unit_overrides(self):
        with tempfile.TemporaryDirectory(dir='/root') as temp:
            path = Path(temp) / 'config.json'
            path.write_text(json.dumps({'services': {'postgresql': 'postgresql-16.service'}}))
            path.chmod(0o600)
            config = load_config(path)
        self.assertEqual(config.units['postgresql'], 'postgresql-16.service')

    def test_invalid_config_rejected(self):
        with tempfile.TemporaryDirectory(dir='/root') as temp:
            path = Path(temp) / 'config.json'
            path.write_text(json.dumps({'services': {'postgresql': '--dangerous'}}))
            path.chmod(0o600)
            with self.assertRaises(ConfigError):
                load_config(path)



class MigrationConfigurationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir='/root')
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'alternate.json'
        self.defaults = self.enterContext(patch('netbox_ops.config.default_units', return_value=DEFAULT_UNITS.copy()))
        self.enterContext(patch('netbox_ops.config.detect_platform'))
        self.policy = {'file': '/etc/netbox/credentials.env', 'allow': ['NETBOX_DB_PASSWORD']}

    def write(self, data):
        self.path.write_text(data if isinstance(data, str) else json.dumps(data))
        self.path.chmod(0o600)

    def test_opt_in_config_is_nonsecret_and_does_not_read_source(self):
        self.write({'upgrade': {'migration_environment': self.policy}})
        cfg = load_config(self.path)
        self.assertEqual(cfg.migration_environment.config_origin, self.path)
        self.assertEqual(cfg.migration_environment.names, ('NETBOX_DB_PASSWORD',))
        self.assertEqual(cfg.migration_environment.source, Path(self.policy['file']))
        self.assertEqual(reload_migration_configuration(cfg), cfg)
        self.write({})
        self.assertIsNone(load_config(self.path).migration_environment)

    def test_opt_in_selects_isolated_discovery_before_any_client(self):
        self.write({'upgrade': {'migration_environment': self.policy}})
        cfg = load_config(self.path)
        self.defaults.assert_called_once_with(isolated=True)
        self.defaults.reset_mock()
        self.write({})
        with self.assertRaises(MigrationEnvironmentError):
            reload_migration_configuration(cfg)
        self.defaults.assert_not_called()
        load_config(self.path)
        self.defaults.assert_called_once_with()

    def test_invalid_or_duplicate_policy_never_echoes_value(self):
        valid = json.dumps(self.policy)
        for data in (
            {'upgrade': None}, {'upgrade': {}},
            {'upgrade': {'migration_environment': {'file': self.policy['file'], 'allow': ['PATH']}}},
            {'upgrade': {'migration_environment': {**self.policy, 'value': 'synthetic-secret'}}},
            '{"upgrade":{"migration_environment":' + valid + ',"migration_environment":' + valid + '}}',
            '{"upgrade":{"migration_environment":{"file":"/etc/netbox/credentials.env",'
            '"allow":["NETBOX_DB_PASSWORD"],"allow":["NETBOX_DB_PASSWORD"]}}}',
            '{"upgrade":{"migration_environment":' + valid + '},"upgrade":{}}',
        ):
            self.write(data)
            with self.assertRaises(ConfigError) as error:
                load_config(self.path)
            self.assertNotIn('synthetic-secret', str(error.exception))

    def test_unrecognized_top_level_configuration_refused_before_discovery(self):
        for data in ([], {'unrecognized': 'synthetic-secret'}):
            with self.subTest(kind=type(data).__name__):
                self.defaults.reset_mock()
                self.write(data)
                with self.assertRaisesRegex(ConfigError, 'top-level keys') as error:
                    load_config(self.path)
                self.assertNotIn('synthetic-secret', str(error.exception))
                self.defaults.assert_not_called()

    def test_legacy_reload_does_not_read_configuration_or_discover_services(self):
        self.write({})
        cfg = load_config(self.path)
        self.path.unlink()
        self.defaults.reset_mock()
        with patch('netbox_ops.config.load_config', side_effect=AssertionError):
            self.assertIs(reload_migration_configuration(cfg), cfg)
        self.defaults.assert_not_called()

    def test_reload_refuses_removal_change_or_unsafe_origin(self):
        self.write({'upgrade': {'migration_environment': self.policy}})
        cfg = load_config(self.path)
        for data in ({}, {'upgrade': {'migration_environment': {**self.policy, 'file': '/other'}}},
                     {'upgrade': {'migration_environment': self.policy}, 'backup': {'database': 'other'}}):
            self.write(data)
            with self.assertRaises(MigrationEnvironmentError) as error:
                reload_migration_configuration(cfg)
            self.assertIs(error.exception.reason, MigrationEnvironmentReason.CONFIG_CHANGED)
        self.path.unlink()
        with self.assertRaises(MigrationEnvironmentError):
            reload_migration_configuration(cfg)
