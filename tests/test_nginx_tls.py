"""Disposable OpenSSL material and simulated service boundaries."""

from contextlib import contextmanager
from dataclasses import replace
import gzip
import io
import os
import stat
import tarfile
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

from netbox_ops import nginx_tls as tls, tls_inputs as inputs
from netbox_ops.tls_inputs import openssl, pairs, TLSError
from netbox_ops.services import ServiceError

HOST = 'netbox.example.test'
SERVER = """
http {
    server {
        listen 8443 ssl;
        server_name netbox.example.test;
        ssl_certificate /etc/pki/tls/certs/site.crt;
        ssl_certificate_key /etc/pki/tls/private/site.key;
        location / {
            proxy_pass http://127.0.0.1:8001;
        }
    }
}
"""


def archive(files, tar=False, kind=None):
    output = io.BytesIO()
    if tar:
        with tarfile.open(fileobj=output, mode='w:gz') as stream:
            for name, data in files:
                member = tarfile.TarInfo(name)
                member.type = kind or tarfile.REGTYPE
                member.size = len(data)
                stream.addfile(member, io.BytesIO(data))
    else:
        with zipfile.ZipFile(output, 'w') as stream:
            for name, data in files:
                member = zipfile.ZipInfo(name)
                member.external_attr = (kind or stat.S_IFREG) << 16
                stream.writestr(member, data)
    return output.getvalue()


class ImportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.root = Path(temp.name)
        cls.ca = cls.root / 'ca'
        cakey = cls.root / 'ca-key'
        openssl(
            'req',
            '-new',
            '-x509',
            '-nodes',
            '-newkey',
            'rsa:2048',
            '-subj',
            '/CN=Test CA',
            '-keyout',
            str(cakey),
            '-out',
            str(cls.ca),
            '-addext',
            'basicConstraints=critical,CA:TRUE',
            '-addext',
            'keyUsage=critical,keyCertSign,cRLSign',
        )
        cls.ext = cls.root / 'ext'
        cls.ext.write_text(
            'basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n'
        )
        cls.issuer = cls.root / 'issuer'
        cls.issuer_key = cls.root / 'issuer-key'
        csr = openssl(
            'req',
            '-new',
            '-nodes',
            '-newkey',
            'rsa:2048',
            '-subj',
            '/CN=Issuer',
            '-keyout',
            str(cls.issuer_key),
        )
        openssl(
            'x509',
            '-req',
            '-CA',
            str(cls.ca),
            '-CAkey',
            str(cakey),
            '-extfile',
            str(cls.ext),
            '-out',
            str(cls.issuer),
            data=csr,
        )
        cls.ext.write_text(
            f'basicConstraints=CA:FALSE\nsubjectAltName=DNS:{HOST}\nauthorityKeyIdentifier=keyid\n'
        )
        cls.cert, cls.key = cls.issue('ec')
        cls.rsa, cls.rsa_key = cls.issue('rsa')
        cls.bundle = cls.cert + cls.issuer.read_bytes()
        trust = patch.dict(os.environ, SSL_CERT_FILE=str(cls.ca))
        trust.start()
        cls.addClassCleanup(trust.stop)

    @classmethod
    def issue(cls, name, days=7):
        path = cls.root / name
        args = (
            ['-newkey', 'rsa:2048']
            if name == 'rsa'
            else ['-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256']
        )
        csr = openssl('req', '-new', '-nodes', *args, '-subj', '/CN=' + HOST, '-keyout', str(path))
        return openssl(
            'x509',
            '-req',
            '-CA',
            str(cls.issuer),
            '-CAkey',
            str(cls.issuer_key),
            '-extfile',
            str(cls.ext),
            '-days',
            str(days),
            data=csr,
        ), path.read_bytes()

    def test_formats_and_cleanup(self):
        der = openssl('x509', '-outform', 'DER', data=self.cert)
        key = openssl('pkey', '-outform', 'DER', data=self.key)
        files = [('a/key', key), ('cert', der), ('issuer', self.issuer.read_bytes())]
        for data in (
            archive(files),
            archive(files, True),
            gzip.compress(self.bundle + self.key),
            self.key + self.bundle,
        ):
            (pair,) = pairs({Path('x'): data, Path('notes'): b'notes'}, HOST, None)
            self.assertEqual(pair.consumed, (Path('x'),))
            self.assertEqual(b''.join(pair.chain), self.bundle)
        (mixed,) = pairs({Path('x'): archive(files + [('note', b'other')])}, HOST, None)
        self.assertFalse(mixed.consumed)

    def test_ambiguous_issuer(self):
        other = openssl('req', '-new', '-x509', '-key', str(self.issuer_key), '-subj', '/CN=Issuer')
        with self.assertRaisesRegex(TLSError, 'tls_chain'):
            pairs({Path('mixed'): self.bundle + self.key + other}, HOST, None)

    def test_passwords(self):
        secret = os.urandom(12).hex()
        encrypted = openssl(
            'pkey',
            '-in',
            str(self.root / 'ec'),
            '-aes256',
            '-passout',
            'stdin',
            data=secret.encode() + b'\n',
        )
        cert = self.root / 'cert'
        p12 = self.pfx(secret, full=True)
        for data in (self.bundle + encrypted, p12):
            prompt = Mock(return_value=secret)
            self.assertEqual(len(pairs({cert: data}, HOST, prompt)), 1)
            prompt.assert_called_once()
            prompt = Mock(side_effect=['wrong', 'wrong', secret])
            (pair,) = pairs({cert: data}, HOST, prompt)
            self.assertFalse(pair.consumed)
            self.assertEqual(pair.retained, (cert,))
            self.assertFalse(pair.ignored)
            self.assertEqual(prompt.call_count, 3)
            with self.assertRaisesRegex(TLSError, 'tls_cancel'):
                pairs({cert: data}, HOST, Mock(side_effect=['wrong', None]))

    def pfx(self, password, *, full=False):
        (self.root / 'leaf').write_bytes(self.bundle if full else self.cert)
        return openssl('pkcs12', '-export', '-inkey', str(self.root / 'ec'),
                       '-in', str(self.root / 'leaf'), '-passout', 'stdin',
                       data=password.encode() + b'\n')

    def test_whole_pfx_and_retention(self):
        source, issuer = Path('bundle.p12'), Path('issuer.crt')
        for password in ('', os.urandom(8).hex()):
            bundle = self.pfx(password)
            full, = pairs({source: self.pfx(password, full=True)}, HOST, Mock(return_value=password))
            self.assertIsNotNone(full.key)
            self.assertEqual(b''.join(full.chain), self.bundle)
            self.assertEqual(full.retained, (source,))
            for installed in (None, self.key):
                with self.subTest(protected=bool(password), installed=bool(installed)):
                    prompt = Mock(return_value=password)
                    pair, = pairs({source: bundle, issuer: self.issuer.read_bytes()},
                                  HOST, prompt, installed=installed)
                    self.assertIsNotNone(pair.key)
                    self.assertEqual(pair.consumed, (issuer,))
                    self.assertEqual(pair.ignored, ())
                    self.assertEqual(pair.retained, (source,))
                    self.assertEqual(prompt.call_count, int(bool(password)))

    def test_worker_staging_cleanup_preserves_outcome(self):
        from netbox_ops.tui import CursesMenu
        from netbox_ops.i18n import Translator
        from tests.helpers.fake_screen import FakeScreen

        class FailingStack(tls.ExitStack):
            def __exit__(self, *args):
                super().__exit__(*args)
                raise OSError('private staging detail')

        for expected, probes in (
            ('tls_done', [False]),
            ('tls_restored', [TLSError('tls_api'), False]),
            ('tls_failed', [TLSError('tls_api'), TLSError('tls_inactive')]),
            ('tls_before', []),
        ):
            with self.subTest(expected=expected), self.rotation_fixture() as case:
                self.prepare_rotation(case, self.pfx(''))
                case.probe.side_effect = probes
                if expected == 'tls_before':
                    case.enterContext(patch.object(tls, 'stage_file', side_effect=OSError))
                t = Translator('en')
                menu = CursesMenu(FakeScreen(), t)
                events, report = [], []

                def run(title, worker, **kwargs):
                    report.extend(worker(events.append))

                with (
                    patch.object(tls, 'ExitStack', FailingStack),
                    patch.object(tls, 'require_platform'),
                    patch.object(tls, 'backup_path', return_value=case.backup),
                    patch.object(menu, '_upgrade_input', return_value=''),
                    patch.object(menu, '_show_lines', side_effect=[True]),
                    patch.object(menu, '_confirm_token', return_value=True),
                    patch.object(menu, '_run_backup_job', side_effect=run),
                    patch('netbox_ops.services.write_audit', tls.write_audit),
                ):
                    menu._tls_update()
                lines = [text for text, _ in report]
                audit = ' '.join(call.args[0] for call in tls.write_audit.call_args_list)
                self.assertIn(t(expected), lines)
                self.assertIn(t('tls_staging'), lines)
                self.assertIn('tls_staging', audit)
                self.assertIn(str(case.backup), audit)
                self.assertNotIn('private staging detail', audit + str(lines))
                self.assertIn(('tls_staging', 'failed'), [(e.task.phase, e.state) for e in events])
                if expected != 'tls_before':
                    self.assertIn(t('tls_backup_path', path=case.backup), lines)
                    self.assertNotIn(t('tls_before'), lines)
                    self.assertNotIn('before activation', audit)
                    self.assertIn(expected, audit)
                if expected in ('tls_restored', 'tls_failed'):
                    self.assertIn(t('tls_api'), lines)
                    self.assertIn('tls_api', audit)
                    self.assertIn(t('tls_trusted' if expected == 'tls_restored' else 'tls_manual'), lines)
                if expected == 'tls_done':
                    self.assertIn(t('tls_active'), lines)
                self.assertEqual(case.cert.read_bytes(), self.bundle if expected == 'tls_done' else self.rsa)
                self.assertTrue(case.source.exists())
                self.assertEqual(case.issuer.exists(), expected != 'tls_done')

    @contextmanager
    def rotation_fixture(self):
        case = TransactionTests()
        case.setUp()
        try:
            yield case
        finally:
            case.doCleanups()

    def prepare_rotation(self, case, data):
        case.cert.write_bytes(self.rsa)
        case.key.write_bytes(self.rsa_key)
        case.reviewed[1].update({p: tls.snapshot(p) for p in (case.cert, case.key)})
        case.source.write_bytes(data)
        case.issuer = case.root / 'issuer.crt'
        case.issuer.write_bytes(self.issuer.read_bytes())
        case.issuer.chmod(0o600)
        case.inputs.update({p: tls.snapshot(p) for p in (case.source, case.issuer)})

    def test_protected_files_survive_cleanup(self):
        secret = os.urandom(8).hex()
        encrypted = openssl('pkey', '-in', str(self.root / 'ec'), '-aes256', '-passout', 'stdin',
                            data=secret.encode() + b'\n')
        for data in (self.pfx(''), self.pfx(secret), self.cert + encrypted):
            with self.rotation_fixture() as case:
                self.prepare_rotation(case, data)
                case.pair, = pairs({p: f.data for p, f in case.inputs.items()}, HOST, Mock(return_value=secret))
                self.assertEqual(case.update(), 'tls_done')
                self.assertTrue(case.source.read_bytes() == data)
                self.assertFalse(case.issuer.exists())

    def test_empty_inbox_guidance(self):
        from netbox_ops.tui import CursesMenu
        from netbox_ops.i18n import Translator
        from tests.helpers.fake_screen import FakeScreen

        for lang in ('en', 'pt'):
            menu = CursesMenu(FakeScreen(), Translator(lang))
            with (
                patch.object(tls, 'require_platform'),
                patch.object(tls, 'inbox', side_effect=TLSError('tls_empty')),
                patch.object(tls, 'inspect') as inspect,
                patch.object(menu, '_show_lines', return_value=False) as show,
            ):
                menu._tls_update()
            inspect.assert_not_called()
            rows = show.call_args.args[1]
            self.assertEqual(rows[0], (menu.t('tls_empty'), 'warning'))
            self.assertEqual(rows[3], (str(tls.inbox_path()) + '/', 'title_bold'))
            self.assertEqual(rows[5][0], menu.t('tls_formats'))
            self.assertEqual(rows[-1][0], menu.t('tls_ready_files'))
            self.assertTrue(show.call_args.kwargs['back_on_quit'])

    def test_alias_diagnostics(self):
        from netbox_ops.tui import CursesMenu
        from netbox_ops.i18n import Translator
        from tests.helpers.fake_screen import FakeScreen

        target = replace(tls.parse(SERVER), aliases=('netbox',))
        originals = {target.key: Mock(data=self.key)}
        for lang in ('en', 'pt'):
            for current, label in ((False, 'Proposed' if lang == 'en' else 'proposto'),
                                   (True, 'Current' if lang == 'en' else 'atual')):
                menu = CursesMenu(FakeScreen(), Translator(lang))
                with (
                    patch.object(tls, 'require_platform'),
                    patch.object(tls, 'inbox', return_value={Path('x'): Mock(data=self.bundle)}),
                    patch.object(tls, 'inspect', return_value=(target, originals, self.root)) as inspect,
                    patch.object(menu, '_show_lines', return_value=False) as report,
                ):
                    if current:
                        inspect.side_effect = TLSError('tls_hostname_current', host='netbox')
                    menu._tls_update()
                message = report.call_args.args[1][0][0]
                self.assertIn('netbox', message)
                self.assertIn('SAN', message)
                self.assertIn('server_name', message)
                self.assertIn(label, message)

    def test_invalid_and_multiple(self):
        for data, host in [
            (self.bundle + self.rsa_key, HOST),
            (self.bundle + self.key, 'other.test'),
            (self.cert + self.key, HOST),
        ]:
            with self.assertRaises(TLSError):
                pairs({Path('x'): data}, host, None)
        both = self.bundle + self.key + self.rsa + self.rsa_key
        self.assertEqual(len(pairs({Path('x'): both}, HOST, None)), 2)
        with (
            patch.dict(os.environ, SSL_CERT_FILE=str(self.root / 'missing')),
            self.assertRaises(TLSError),
        ):
            pairs({Path('x'): both + self.ca.read_bytes()}, HOST, None)

        def early(*args, data):
            if args[0] == 'verify':
                args = ('verify', '-attime', str(int(time.time()) + offset), *args[1:])
            return openssl(*args, data=data)

        for offset in (-3600, 8 * 86400):
            with patch.object(inputs, 'openssl', early), self.assertRaises(TLSError):
                pairs({Path('x'): both}, HOST, None)

    def test_every_alias_and_wildcard(self):
        old = self.ext.read_bytes()
        try:
            self.ext.write_bytes(old.replace(HOST.encode(), b'*.example.test'))
            cert, key = self.issue('wildcard')
        finally:
            self.ext.write_bytes(old)
        files = {Path('wildcard.pem'): cert + key + self.issuer.read_bytes()}
        pair, = pairs(files, HOST, None, aliases=('second.example.test',))
        self.assertEqual(pair.chain[0], cert)
        for alias in ('example.test', 'wrong.test', 'deep.alias.example.test'):
            with self.assertRaisesRegex(TLSError, 'tls_hostname'):
                pairs(files, HOST, None, aliases=(alias,))

    def test_key_fallback_and_chain_diagnostics(self):
        source = Path('renewal.crt')
        with self.assertRaisesRegex(TLSError, 'tls_need_key'):
            pairs({source: self.bundle}, HOST, None, installed=self.rsa_key)
        with self.assertRaisesRegex(TLSError, 'tls_issuer'):
            pairs({source: self.cert}, HOST, None, installed=self.key)
        pair, = pairs({source: self.bundle + self.ca.read_bytes(), Path('notes'): b'notes'},
                      HOST, None, installed=self.key)
        self.assertIsNone(pair.key)
        self.assertFalse(pair.consumed)
        self.assertEqual(pair.ignored, (Path('notes'),))
        self.assertEqual(b''.join(pair.chain), self.bundle)

    def test_corruption_does_not_prompt(self):
        prompt = Mock(side_effect=AssertionError)
        for raw in (b'PK\x03\x04broken', b'\x1f\x8b'):
            with self.assertRaisesRegex(TLSError, 'tls_archive'):
                pairs({Path('broken'): raw}, HOST, prompt)
        with self.assertRaisesRegex(TLSError, 'tls_invalid'):
            pairs({Path('broken'): b'-----BEGIN CERTIFICATE-----invalid-----END CERTIFICATE-----'}, HOST, prompt)
        protected = bytearray(archive([('bundle', self.bundle)]))
        protected[protected.index(b'PK\x01\x02') + 8] |= 1
        with self.assertRaisesRegex(TLSError, 'tls_zip_password'):
            pairs({Path('protected.zip'): bytes(protected)}, HOST, prompt)
        prompt.assert_not_called()

    def test_noop_does_not_offer_cleanup_or_activation(self):
        from netbox_ops.tui import CursesMenu
        from netbox_ops.i18n import Translator
        from tests.helpers.fake_screen import FakeScreen

        target = tls.parse(SERVER)
        originals = {target.cert: Mock(data=self.bundle), target.key: Mock(data=self.key)}
        menu = CursesMenu(FakeScreen(), Translator('en'))
        with (
            patch.object(tls, 'require_platform'),
            patch.object(tls, 'inbox', return_value={Path('x'): Mock(data=self.bundle)}),
            patch.object(tls, 'inspect', return_value=(target, originals, self.root)),
            patch.object(tls, 'command', return_value=self.bundle.decode()),
            patch('netbox_ops.services.write_audit'),
            patch.object(menu, '_show_lines', return_value=False) as report,
            patch.object(menu, '_upgrade_input') as cleanup,
            patch.object(tls, 'activate') as activate,
        ):
            menu._tls_update()
        self.assertIn('No changes required', report.call_args.args[1][0][0])
        cleanup.assert_not_called()
        activate.assert_not_called()

    def test_real_sni_and_https(self):
        import ssl
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        names, requests = [], []

        class Status(BaseHTTPRequestHandler):
            def handle(self):
                try:
                    super().handle()
                except ConnectionError:
                    pass  # client closes immediately on fingerprint mismatch

            def do_GET(self):
                requests.append((self.path, self.headers['Host']))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"netbox-version":"4.6.0"}')

            def log_message(self, *args):
                pass

        chain = self.root / 'chain'
        chain.write_bytes(self.bundle)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(chain, self.root / 'ec')
        context.sni_callback = lambda sock, name, ctx: names.append(name)
        with HTTPServer(('127.0.0.1', 0), Status) as server:
            server.socket = context.wrap_socket(server.socket, server_side=True)
            target = tls.parse(SERVER.replace('8443', str(server.server_port)))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                self.assertFalse(tls.probe(target, self.cert))
                with self.subTest(alias='netbox'):
                    with self.assertRaisesRegex(TLSError, 'tls_hostname_current') as caught:
                        tls.baseline_state(replace(target, aliases=('netbox',)), self.cert)
                    self.assertEqual(caught.exception.host, 'netbox')
                pair, = pairs({Path('x'): self.bundle}, HOST, None, installed=self.key)
                self.assertIsNone(pair.key)
                originals = {target.cert: Mock(data=self.bundle)}
                self.assertTrue(tls.unchanged(target, originals, pair))
                with patch.dict(os.environ, SSL_CERT_FILE=str(self.root / 'absent')), patch.object(tls.time, 'sleep'):
                    self.assertTrue(tls.probe(target, self.cert, baseline=True))
                    with self.assertRaisesRegex(TLSError, 'tls_trust'):
                        tls.probe(target, self.cert)
                    with self.assertRaisesRegex(TLSError, 'tls_fingerprint'):
                        tls.probe(target, self.rsa, baseline=True)
                with (
                    patch.object(tls.time, 'sleep'),
                    self.assertRaisesRegex(TLSError, 'tls_fingerprint'),
                ):
                    tls.probe(target, self.rsa)
                expired, _ = self.issue('expired', days=0)
                chain.write_bytes(expired + self.issuer.read_bytes())
                context.load_cert_chain(chain, self.root / 'expired')
                with patch.object(tls.time, 'sleep'):
                    self.assertTrue(tls.probe(target, expired, baseline=True))
                    with self.assertRaisesRegex(TLSError, 'tls_trust'):
                        tls.probe(target, expired)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(set(names), {HOST, 'netbox'})
        self.assertEqual(requests, [('/api/status/', f'{HOST}:{target.port}')] * 4)

    def test_ui_preview_and_opt_out(self):
        from netbox_ops.tui import CursesMenu
        from netbox_ops.i18n import Translator
        from tests.helpers.fake_screen import FakeScreen

        target = tls.parse(SERVER)
        source = tls.INBOX / 'renewal.pfx'
        for lang, answer in [('pt', 'KEEP'), ('en', '')]:
            menu = CursesMenu(FakeScreen(), Translator(lang))
            with (
                patch.object(tls, 'require_platform'),
                patch.object(
                    menu,
                    '_run_backup_job',
                    side_effect=lambda title, worker, **kw: worker(None),
                ),
                patch.object(
                    tls,
                    'inspect',
                    return_value=(
                        target,
                        {
                            target.cert: Mock(data=self.cert),
                            target.key: Mock(data=self.key),
                        },
                        self.root,
                    ),
                ),
                patch.object(
                    tls,
                    'inbox',
                    return_value={source: Mock(data=self.bundle + self.key)},
                ),
                patch.object(menu, '_upgrade_input', return_value=answer),
                patch.object(menu, '_show_lines', return_value=True) as show,
                patch.object(menu, '_confirm_token', return_value=True) as confirm,
                patch.object(tls, 'activate', return_value='tls_done') as activate,
            ):
                menu._tls_update()
                preview = '\n'.join(line for line, _ in show.call_args_list[0].args[1])
                self.assertIn('0600', preview)
                self.assertEqual(str(source) in preview, not answer)
                self.assertNotIn('PRIVATE KEY', preview)
                self.assertEqual(confirm.call_args.args[2], 'TLS')
                self.assertEqual(activate.call_args.args[-1], not answer)

    def test_archives(self):
        for data in [
            archive([('../key', b'x')]),
            archive([('/key', b'x')], True),
            archive([('x', b''), ('x', b'')], True),
            gzip.compress(b'x' * (inputs.LIMIT + 1)),
            archive([('key', b'')], kind=stat.S_IFLNK),
            *[
                archive([('key', b'')], True, kind)
                for kind in (tarfile.LNKTYPE, tarfile.SYMTYPE, tarfile.FIFOTYPE)
            ],
        ]:
            with self.assertRaises(TLSError):
                inputs.members(data)


class TargetTests(unittest.TestCase):
    def test_discovery(self):
        target = tls.parse(SERVER)
        self.assertEqual((target.host, target.address, target.port), (HOST, '127.0.0.1', 8443))
        for bad in (
            SERVER * 2,
            SERVER.replace(HOST, '*.test'),
            SERVER.replace('/etc/', '/tmp/'),
            SERVER.replace('proxy_pass', 'return'),
            SERVER.replace('site.key', '$name'),
        ):
            with self.assertRaises(TLSError):
                tls.parse(bad)

    def test_missing_inbox_created_privately(self):
        with tempfile.TemporaryDirectory() as root:
            inbox = Path(root) / 'certificates'
            real = Path.lstat

            def owned(path):
                return Mock(st_mode=real(path).st_mode & ~0o022, st_uid=0)

            real_fstat = os.fstat

            def root_owned(fd):
                info = real_fstat(fd)
                return os.stat_result((*info[:4], 0, *info[5:]))

            with (
                patch.object(tls, 'INBOX', inbox),
                patch.object(tls, 'upload_account', return_value=None),
                patch.object(Path, 'lstat', owned),
                patch.object(os, 'fstat', root_owned),
            ):
                with self.assertRaisesRegex(TLSError, 'tls_empty'):
                    tls.inbox()
                self.assertEqual(stat.S_IMODE(inbox.stat().st_mode), 0o700)
                inbox.chmod(0o755)
                source = inbox / 'test.pem'
                source.write_bytes(b'certificate')
                source.chmod(0o644)
                with patch.object(tls, 'snapshot', return_value=Mock(data=b'certificate')):
                    self.assertIn(source, tls.inbox())
                self.assertEqual(stat.S_IMODE(inbox.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o600)

    def test_platform(self):
        with patch.object(tls, 'detect_platform', return_value=Mock(distro='rocky', version='9')):
            with self.assertRaisesRegex(TLSError, 'tls_platform'):
                tls.inspect(None)


class TransactionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.cert, self.key, self.source = (self.root / n for n in ('cert', 'key', 'input'))
        for p in (self.cert, self.key, self.source):
            p.write_bytes(p.name.encode())
            p.chmod(0o600)
        # Only emulate ownership and ancestry on the unprivileged test host.
        self.enterContext(patch.object(tls, 'directory'))
        if os.getuid():
            fstat = os.fstat

            def owned(fd):
                info = fstat(fd)
                return Mock(
                    st_uid=0,
                    st_gid=0,
                    wraps=info,
                    **{
                        k: getattr(info, k)
                        for k in ('st_mode', 'st_dev', 'st_ino', 'st_nlink', 'st_ctime_ns', 'st_mtime_ns')
                    },
                )

            self.enterContext(patch.object(tls.os, 'fstat', side_effect=owned))
            self.enterContext(patch.object(tls.os, 'fchown'))
        self.enterContext(patch.object(tls, 'fingerprint', return_value='digest'))
        self.enterContext(patch.object(tls, 'served_chain_matches', return_value=True))
        self.lock = self.enterContext(patch.object(tls, 'ExclusiveLock'))
        self.enterContext(patch.object(tls, 'write_audit'))
        self.command = self.enterContext(patch.object(tls, 'command'))
        self.probe = self.enterContext(patch.object(tls, 'probe', return_value=False))
        target = tls.Target(HOST, '127.0.0.1', 443, self.cert, self.key)
        self.reviewed = (
            target,
            {p: tls.snapshot(p) for p in (self.cert, self.key)},
            self.root,
        )
        self.inspect = self.enterContext(patch.object(tls, 'inspect', return_value=self.reviewed))
        self.inputs = {self.source: tls.snapshot(self.source)}
        self.enterContext(patch.object(tls, 'inbox', return_value=self.inputs))
        self.pair = Mock(chain=(b'new',), key=b'new-key', consumed=(self.source,))
        self.backup = tls.backup_path(self.root)

    def update(self, cleanup=True):
        return tls.activate(None, self.reviewed, self.inputs, self.pair, self.backup, cleanup)

    def test_reuse_keeps_inode_and_reports_real_tasks(self):
        self.pair.key = None
        before = tls.snapshot(self.key)
        events = []
        target, originals, root = self.reviewed
        reviewed = replace(target, aliases=('second.example.test',)), originals, root
        self.inspect.return_value = reviewed
        result = tls.activate(None, reviewed, self.inputs, self.pair, self.backup, False, events=events.append)
        self.assertEqual(result, 'tls_done')
        self.assertEqual(before, tls.snapshot(self.key))
        self.assertEqual([call.args[0].host for call in self.probe.call_args_list], list(reviewed[0].names))
        self.assertEqual([e.task.phase for e in events if e.state == 'done'],
                         ['tls_plan', 'tls_backup', 'tls_reuse', 'tls_permissions',
                          'tls_test', 'tls_reload', 'tls_verify'])
        self.assertEqual((events[-1].done, events[-1].total), (7, 7))

    def test_recovery_requires_same_pinned_baseline(self):
        target, originals, root = self.reviewed
        reviewed = replace(target, pinned=(HOST,)), originals, root
        self.inspect.return_value = reviewed
        self.probe.side_effect = [TLSError('tls_api'), True]
        events = []
        with self.assertRaisesRegex(TLSError, 'tls_restored') as caught:
            tls.activate(None, reviewed, self.inputs, self.pair, self.backup, True, events=events.append)
        self.assertEqual(caught.exception.reason, 'tls_api')
        self.assertIn(('tls_restore', 'done'), [(e.task.phase, e.state) for e in events])
        self.assertIn(('tls_cleanup', 'not_run'), [(e.task.phase, e.state) for e in events])
        self.assertEqual(self.cert.read_bytes(), b'cert')
        self.assertTrue(self.source.exists())

    def test_success(self):
        self.assertEqual(self.update(), 'tls_done')
        self.assertFalse(self.source.exists())
        self.assertEqual(self.cert.read_bytes(), b'new')
        self.assertEqual(self.key.read_bytes(), b'new-key')
        self.assertEqual(stat.S_IMODE(self.key.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.cert.stat().st_mode), 0o644)
        self.assertEqual((self.backup / '1').read_bytes(), b'key')
        self.assertEqual(stat.S_IMODE(self.backup.stat().st_mode), 0o700)
        self.assertTrue(all(stat.S_IMODE(p.stat().st_mode) == 0o600 for p in self.backup.iterdir()))
        self.assertFalse(list(self.root.glob('.netbox*')))

    def test_input_revalidation(self):
        with (
            patch.object(tls, 'inbox', return_value={}),
            self.assertRaisesRegex(TLSError, 'tls_changed'),
        ):
            self.update()
        self.command.assert_not_called()
        self.assertFalse(self.backup.exists())

    def test_backup_failure(self):
        with (
            patch.object(tls, 'save_backup', side_effect=OSError),
            self.assertRaisesRegex(TLSError, 'tls_backup'),
        ):
            self.update()
        self.command.assert_not_called()
        self.assertEqual(self.cert.read_bytes(), b'cert')

    def test_keep(self):
        self.assertEqual(self.update(False), 'tls_done')
        self.assertTrue(self.source.exists())

    def test_changed_cleanup(self):
        self.probe.side_effect = lambda *_: self.source.write_bytes(b'changed')
        self.assertEqual(self.update(), 'tls_cleanup_error')
        self.assertEqual(self.source.read_bytes(), b'changed')
        self.assertEqual(self.cert.read_bytes(), b'new')

    def test_lock_and_target(self):
        self.lock.side_effect = ServiceError('busy')
        with self.assertRaises(ServiceError):
            self.update()
        self.inspect.assert_not_called()
        self.lock.side_effect = None
        self.inspect.return_value = None
        with self.assertRaisesRegex(TLSError, 'tls_changed'):
            self.update()
        self.assertFalse(self.backup.exists())

    def test_permissions_links(self):
        self.source.chmod(0o644)
        with self.assertRaises(TLSError):
            tls.snapshot(self.source, private=True)
        alias = self.root / 'link'
        alias.symlink_to(self.source)
        with self.assertRaises(OSError):
            tls.snapshot(alias)
        os.link(self.source, self.root / 'hard')
        with self.assertRaises(TLSError):
            tls.snapshot(self.source)

    def test_rollback(self):
        for failure in ('-t', 'reload', 'is-active', 'TLS', 'interrupt', 'both'):
            with self.subTest(failure):
                self.backup = tls.backup_path(self.root)
                self.reviewed[1].update({p: tls.snapshot(p) for p in (self.cert, self.key)})

                def command(*args, **kwargs):
                    if failure in args:
                        self.command.side_effect = None
                        raise OSError

                self.command.side_effect = command
                self.probe.side_effect = {
                    'TLS': [OSError, None],
                    'interrupt': [KeyboardInterrupt, None],
                    'both': [OSError, OSError],
                }.get(failure)
                with self.assertRaisesRegex(
                    TLSError, 'tls_failed' if failure == 'both' else 'tls_restored'
                ):
                    self.update()
                self.assertEqual(self.cert.read_bytes(), b'cert')
                self.assertEqual(self.key.read_bytes(), b'key')
                self.assertEqual(self.source.read_bytes(), b'input')
                self.assertFalse(list(self.root.glob('.netbox*')))
                self.inspect.assert_called_with(None, expected=self.reviewed[0])
                self.assertEqual(self.pair.validate.call_args.args[0], self.reviewed[0].host)
                self.probe.assert_called_with(self.reviewed[0], b'cert', baseline=True)
