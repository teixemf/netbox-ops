"""Disposable OpenSSL material and simulated service boundaries."""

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
        cert.write_bytes(self.bundle)
        p12 = openssl(
            'pkcs12',
            '-export',
            '-inkey',
            str(self.root / 'ec'),
            '-in',
            str(cert),
            '-passout',
            'stdin',
            data=secret.encode() + b'\n',
        )
        for data in (self.bundle + encrypted, p12):
            prompt = Mock(return_value=secret)
            self.assertEqual(len(pairs({cert: data}, HOST, prompt)), 1)
            prompt.assert_called_once()
            for answer in ('wrong', None):
                with self.assertRaises(TLSError):
                    pairs({cert: data}, HOST, lambda _: answer)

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
        with patch.dict(os.environ, SSL_CERT_FILE=str(self.root / 'missing')), self.assertRaises(TLSError):
            pairs({Path('x'): both + self.ca.read_bytes()}, HOST, None)

        def early(*args, data):
            if args[0] == 'verify':
                args = ('verify', '-attime', str(int(time.time()) + offset), *args[1:])
            return openssl(*args, data=data)

        for offset in (-3600, 8 * 86400):
            with patch.object(inputs, 'openssl', early), self.assertRaises(TLSError):
                pairs({Path('x'): both}, HOST, None)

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
            dump = SERVER.replace(HOST, 'other.example.test ' + HOST).replace('8443', str(server.server_port))
            target = tls.parse(dump, lambda names: names[1])
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                tls.probe(target, self.cert)
                with patch.object(tls.time, 'sleep'), self.assertRaisesRegex(TLSError, 'tls_probe'):
                    tls.probe(target, self.rsa)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual(names, [HOST] * 5)
        self.assertEqual(requests, [('/api/status/', f'{HOST}:{target.port}')])

    def test_ui_preview_and_opt_out(self):
        from netbox_ops.tui import CursesMenu
        from netbox_ops.i18n import Translator
        from tests.helpers.fake_screen import FakeScreen

        target = tls.parse(SERVER)
        source = tls.INBOX / 'renewal.pfx'
        for lang, answer in [('pt', 'KEEP'), ('en', '')]:
            menu = CursesMenu(FakeScreen(), Translator(lang))
            with (
                patch.object(
                    tls, 'inspect', return_value=(target, {target.cert: Mock(data=self.cert)}, self.root)
                ),
                patch.object(tls, 'inbox', return_value={source: Mock(data=self.bundle + self.key)}),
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
            SERVER.replace(HOST, 'a b'),
            SERVER.replace('/etc/', '/tmp/'),
            SERVER.replace('proxy_pass', 'return'),
            SERVER.replace('site.key', '$name'),
        ):
            with self.assertRaises(TLSError):
                tls.parse(bad)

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
        self.lock = self.enterContext(patch.object(tls, 'ExclusiveLock'))
        self.enterContext(patch.object(tls, 'write_audit'))
        self.command = self.enterContext(patch.object(tls, 'command'))
        self.probe = self.enterContext(patch.object(tls, 'probe'))
        target = tls.Target(HOST, '127.0.0.1', 443, self.cert, self.key)
        self.reviewed = target, {p: tls.snapshot(p) for p in (self.cert, self.key)}, self.root
        self.inspect = self.enterContext(patch.object(tls, 'inspect', return_value=self.reviewed))
        self.inputs = {self.source: tls.snapshot(self.source)}
        self.enterContext(patch.object(tls, 'inbox', return_value=self.inputs))
        self.pair = Mock(chain=(b'new',), key=b'new-key', consumed=(self.source,))
        self.backup = tls.backup_path(self.root)

    def update(self, cleanup=True):
        return tls.activate(None, self.reviewed, self.inputs, self.pair, self.backup, cleanup)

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
        with patch.object(tls, 'inbox', return_value={}), self.assertRaisesRegex(TLSError, 'tls_changed'):
            self.update()
        self.command.assert_not_called()
        self.assertFalse(self.backup.exists())

    def test_backup_failure(self):
        with patch.object(tls, 'save_backup', side_effect=OSError), self.assertRaises(OSError):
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

                def command(*args):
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
                self.probe.assert_called_with(self.reviewed[0], b'cert')
