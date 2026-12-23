"""Synthetic equivalents of NetBox contrib/nginx.conf and RHEL nginx -T."""

import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from netbox_ops import nginx_tls as tls
from netbox_ops.i18n import Translator
from netbox_ops.tls_inputs import TLSError
from netbox_ops.tui import CursesMenu
from tests.helpers.fake_screen import FakeScreen

HOST = 'netbox.example.test'
OTHER = 'inventory.example.test'
LISTEN = '[::]:443 ssl ipv6only=off'
CIPHERS = "ssl_ciphers 'ECDHE-RSA-AES128-GCM-SHA256:!aNULL:!MD5';"
BASE = """
server {
    listen 443 ssl;
    server_name netbox.example.test;
    ssl_certificate /etc/pki/tls/certs/example.crt;
    ssl_certificate_key /etc/pki/tls/private/example.key;
    location / { proxy_pass http://127.0.0.1:8001; }
}
"""
STOCK = """
server {
    listen [::]:443 ssl ipv6only=off;
    server_name netbox.example.test;
    ssl_certificate /etc/ssl/certs/netbox.crt;
    ssl_certificate_key /etc/ssl/private/netbox.key;
    client_max_body_size 25m;
    location /static/ { alias /opt/netbox/netbox/static/; }
    location / {
        proxy_pass http://127.0.0.1:8001;
        proxy_set_header X-Forwarded-Host $http_host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-Proto $scheme;
        # include uwsgi_params;
    }
}
server {
    listen [::]:80 ipv6only=off;
    server_name _;
    return 301 https://$host$request_uri;
}
"""
RHEL = """
# configuration file /etc/nginx/nginx.conf:
events { worker_connections 1024; }
http {
    log_format main '$remote_addr - "$request"';
    server_tokens off;
    include /etc/nginx/conf.d/*.conf;
    # server { listen 443 ssl; ssl_certificate /etc/pki/default.crt;
    # ssl_certificate_key /etc/pki/default.key; }
}
# configuration file /etc/nginx/conf.d/netbox.conf:
""" + STOCK.replace(HOST, 'netbox ' + HOST).replace(
    '/etc/ssl/certs/netbox.crt', '/etc/pki/tls/certs/example.crt'
).replace('/etc/ssl/private/netbox.key', '/etc/pki/tls/private/example.key').replace(
    'client_max_body_size 25m;', 'ssl_protocols TLSv1.2 TLSv1.3;\n    ' + CIPHERS
)
MULTI = RHEL.replace('netbox ' + HOST, HOST + ' ' + OTHER)


class DetectionTests(unittest.TestCase):
    def test_upstream(self):
        target = tls.parse(STOCK)
        self.assertEqual((target.host, target.address, target.port), (HOST, '::1', 443))
        self.assertEqual(target.cert, Path('/etc/ssl/certs/netbox.crt'))
        self.assertEqual(target.key, Path('/etc/ssl/private/netbox.key'))

    def test_listener_only(self):
        self.assertEqual(tls.parse(BASE.replace('443 ssl', LISTEN)).address, '::1')

    def test_alias_order(self):
        for names in ('netbox ' + HOST, HOST + ' netbox'):
            self.assertEqual(tls.parse(BASE.replace(HOST, names)).host, HOST)

    def test_quoted_ciphers(self):
        self.assertEqual(tls.parse(BASE.replace('location', CIPHERS + ' location')), tls.parse(BASE))

    def test_rhel_dump(self):
        target = tls.parse(RHEL)
        self.assertEqual((target.host, target.address, target.port), (HOST, '::1', 443))
        self.assertEqual(target.cert, Path('/etc/pki/tls/certs/example.crt'))
        self.assertEqual(target.key, Path('/etc/pki/tls/private/example.key'))

    def test_quoted_text_is_not_a_directive(self):
        text = "set $label 'x#; } server { ssl_certificate fake;';"
        self.assertEqual(tls.parse(BASE.replace('location', text + ' location')), tls.parse(BASE))
        with self.assertRaises(TLSError):
            tls.parse("log_format fake '" + BASE.strip() + "';")

    def test_only_configured_names(self):
        self.assertEqual(tls.parse(MULTI).names, (HOST, OTHER))

    def test_refuse_misleading_and_unsafe_layouts(self):
        for dump in (
            BASE + 'server { listen 444 "ssl"; }',
            BASE.replace(HOST, 'netbox\u00a0example.test'),
            BASE.replace('location', 'location /alt { uwsgi_pass remote; } location'),
            BASE.replace('location', "set $x a'; ssl_certificate /etc/other; set $z b'; location"),
            BASE + BASE,
            BASE.replace('8001', '99999'),
            BASE.replace('example.key', '../certs/example.crt'),
            BASE.replace('server_name', 'ssl_certificate /etc/pki/other.crt; server_name'),
            BASE + 'server { listen 80; root /etc/pki/tls/private/example.key; }',
            BASE + 'server { listen 444 ssl; }',
            BASE + 'server { listen 127.0.0.1:443; server_name another.test; }',
            BASE.replace(HOST, '$host'),
            BASE.replace(HOST, '*.example.test'),
            BASE.replace('example.key', '$name.key'),
            BASE.replace('example.key', '../bad.key'),
            BASE.replace('location', 'include /etc/nginx/extra.conf; location'),
            BASE.replace('127.0.0.1', '192.0.2.1'),
            BASE.replace('location', 'location /other { proxy_pass http://192.0.2.1; } location'),
            BASE.replace(
                'proxy_pass http://127.0.0.1:8001;',
                """return 200 'x; proxy_pass http://127.0.0.1:8001;';""",
            ),
            BASE.replace('ssl_certificate_key', 'set $x ssl_certificate_key'),
            BASE + """set $msg '#'; ssl_certificate /etc/pki/other.crt;""",
            BASE + r"""set $msg \#; ssl_certificate_key /etc/pki/other.key;""",
            BASE + """proxy_ssl_certificate "/etc/pki/tls/certs/example.crt";""",
            BASE.replace('location', """set $x 'bad; }'; ssl_certificate /etc/pki/a; location"""),
            BASE.replace('location', """set $x 'unterminated; location"""),
        ):
            with self.subTest(dump=dump), self.assertRaises(TLSError):
                tls.parse(dump)


class DetectionMenuTests(unittest.TestCase):
    def setUp(self):
        def mock(obj, name, **kwargs):
            return self.enterContext(patch.object(obj, name, **kwargs))

        mock(tls, 'detect_platform', return_value=Mock(distro='rhel', version='9.5'))
        mock(tls.os, 'geteuid', return_value=0)
        mock(
            tls,
            'load_config',
            return_value=Mock(units={'nginx': 'nginx.service'}, backup_directory=tls.DEFAULT_BACKUP_DIR),
        )
        mock(Path, 'stat', return_value=Mock(st_uid=0))
        mock(Path, 'resolve', return_value=Path('/usr/sbin/nginx'))
        mock(Path, 'read_bytes', return_value=b'nginx: master process /usr/sbin/nginx')
        self.run_cmd = mock(tls.subprocess, 'run', side_effect=self.command)
        self.directory = mock(tls, 'directory')
        self.probe = mock(tls, 'probe')
        self.snapshot = mock(tls, 'snapshot')
        self.inbox = mock(tls, 'inbox', side_effect=TLSError('tls_empty'))
        self.activate = mock(tls, 'activate')
        self.pid = b'23'
        self.dump = RHEL
        self.failed = False

    def command(self, args, **kwargs):
        if args[1] == 'is-active':
            return Mock(returncode=0, stdout=b'')
        if args[1] == 'show':
            return Mock(returncode=0, stdout=self.pid)
        if args[1] == '-T':
            return Mock(returncode=int(self.failed), stdout=self.dump.encode(), stderr=b'private detail')
        raise AssertionError(args)

    def menu(self, lang, selection=None):
        menu = CursesMenu(FakeScreen(), Translator(lang))
        with (
            patch.object(menu, '_choose', return_value=selection) as choose,
            patch.object(menu, '_show_lines', return_value=False) as show,
        ):
            menu._tls_update()
        self.activate.assert_not_called()
        self.assertFalse(any('reload' in c.args[0] for c in self.run_cmd.call_args_list))
        return choose, '\n'.join(line for line, _ in show.call_args.args[1])

    def test_empty_inbox_before_service_access(self):
        for lang in ('en', 'pt'):
            choose, report = self.menu(lang)
            choose.assert_not_called()
            self.assertIn(str(tls.INBOX), report)
            self.assertIn('PFX', report)
        for method in (self.snapshot, self.directory, self.probe, self.run_cmd):
            method.assert_not_called()

    def test_zip_guidance_requires_decoder(self):
        for lang in ('en', 'pt'):
            self.assertIn('ZIP', self.menu(lang)[1])
            with patch('netbox_ops.tls_inputs.ZipFile', None):
                self.assertNotIn('ZIP', self.menu(lang)[1])

    def test_unusable_inbox_precedes_unavailable_service(self):
        self.pid = b'0'
        self.inbox.side_effect = None
        for data, key in ((b'notes', 'tls_no_leaf'), (b'PK\x03\x04broken', 'tls_archive')):
            self.inbox.return_value = {Path('source'): Mock(data=data)}
            for lang in ('en', 'pt'):
                with self.subTest(key=key, lang=lang):
                    _, report = self.menu(lang)
                    self.assertIn(Translator(lang)(key), report)
                    self.run_cmd.assert_not_called()

    @patch('netbox_ops.tls_inputs.discover', Mock())
    def test_every_identity_for_import_and_recheck(self):
        self.dump = MULTI
        self.inbox.side_effect = None
        self.inbox.return_value = {}
        self.probe.return_value = False
        with patch('netbox_ops.tls_inputs.pairs', side_effect=TLSError('tls_invalid')) as pairs:
            self.menu('en')
        self.assertEqual(pairs.call_args.args[1], HOST)
        self.assertEqual(pairs.call_args.kwargs['aliases'], (OTHER,))
        self.assertEqual([c.args[0].host for c in self.probe.call_args_list], [HOST, OTHER])
        target = self.probe.call_args_list[0].args[0]
        self.assertEqual(tls.inspect(None, expected=target)[0], target)
        for self.dump in (MULTI.replace(OTHER, 'different.example.test'), RHEL):
            with self.assertRaisesRegex(TLSError, 'tls_changed'):
                tls.inspect(None, expected=target)
        self.assertEqual(self.probe.call_count, 4)

    @patch('netbox_ops.tls_inputs.discover', Mock())
    def test_unsafe_key_stops_before_probe(self):
        self.inbox.side_effect = None
        self.snapshot.side_effect = [Mock(), Mock(), Mock(), OSError('private detail')]
        _, report = self.menu('en')
        self.assertEqual(report, Translator('en')('tls_credentials'))
        self.directory.assert_not_called()
        self.probe.assert_not_called()

    @patch('netbox_ops.tls_inputs.discover', Mock())
    def test_specific_refusals(self):
        self.inbox.side_effect = None
        for lang in ('en', 'pt'):
            for self.pid, self.failed, self.dump, key in (
                (b'0', False, RHEL, 'tls_inactive'),
                (b'23', True, RHEL, 'tls_config_test'),
                (b'23', False, RHEL + STOCK, 'tls_multiple'),
                (b'23', False, RHEL.replace(HOST, '$host'), 'tls_syntax'),
            ):
                with self.subTest(lang=lang, key=key):
                    choose, report = self.menu(lang)
                    choose.assert_not_called()
                    expected = Translator(lang)(key)
                    self.assertNotIn('<', expected)
                    self.assertEqual(report, expected)
                    self.assertNotIn('private detail', report)
        self.directory.assert_not_called()
        self.assertEqual(self.inbox.call_count, 8)
