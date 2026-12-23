"""Bounded in-memory import. Archive names never become filesystem paths."""

import gzip
import io
import re
import stat
import subprocess
import tarfile
import zipfile
import zlib
import ssl
import time
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

LIMIT = 4 * 1024 * 1024
MAX_FILES = 64
PEM = re.compile(
    rb'-----BEGIN (CERTIFICATE|(?:ENCRYPTED |EC |RSA )?PRIVATE KEY)-----.*?-----END \1-----', re.S
)


class TLSError(Exception):
    """Only catalogue keys may cross the UI/audit boundary."""


def check(condition, message='tls_unsafe'):
    if not condition:
        raise TLSError(message)


def members(data):
    zipped = data.startswith(b'PK')
    if data.startswith(b'\x1f\x8b'):
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
            data = stream.read(LIMIT + 1)
        check(len(data) <= LIMIT)
        if data[257:262] != b'ustar':
            return [data]
    elif not zipped:
        return [data]

    names = set()
    regular = set()
    parts = []
    remaining = LIMIT
    archive = (
        zipfile.ZipFile(io.BytesIO(data)) if zipped else tarfile.open(fileobj=io.BytesIO(data), mode='r:')
    )
    with archive:
        for item in archive.infolist() if zipped else archive:
            if zipped:
                check(not item.flag_bits & 1, 'tls_zip_password')
                name = item.orig_filename
                directory = item.is_dir()
                kind = stat.S_IFMT(item.external_attr >> 16)
                check(kind in (0, stat.S_IFDIR if directory else stat.S_IFREG))
                size = item.file_size
            else:
                name, directory, size = item.name, item.isdir(), item.size
                check(directory or (item.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and not item.sparse))
            name = name.removesuffix('/') if directory else name
            check(len(name) <= 1024 and name.count('/') <= 32)
            check(len(names) < MAX_FILES and name not in names and 0 <= size <= remaining)
            check(all(p not in ('', '.', '..') for p in name.split('/')))
            check(not any(c in name for c in '\\:\0'))
            check(not regular.intersection(str(p) for p in Path(name).parents))
            if not directory:
                check(not any(previous.startswith(name + '/') for previous in names))
                regular.add(name)
            names.add(name)
            if directory:
                check(size == 0)
                continue
            if zipped:
                check(item.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED))
            with archive.open(item) if zipped else archive.extractfile(item) as stream:
                part = stream.read(size + 1)
            check(len(part) == size and not part.startswith((b'PK\x03\x04', b'\x1f\x8b')))
            remaining -= size
            parts.append(part)
    return parts


def openssl(*args, data=b''):
    result = subprocess.run(['openssl', *args], input=data, capture_output=True, timeout=10)
    if result.returncode:
        error = result.stderr.lower()
        for pattern, reason in (
            (b'bad decrypt', 'tls_password_error'),
            (b'mac verify error', 'tls_password_error'),
            (b'digital envelope routines::unsupported', 'tls_crypto'),
            (b'unsupported algorithm', 'tls_crypto'),
            (b'too weak', 'tls_crypto'),
            (b'too small', 'tls_crypto'),
            (b'hostname mismatch', 'tls_hostname'),
            (b'has expired', 'tls_dates'),
            (b'not yet valid', 'tls_dates'),
            (b'self-signed', 'tls_trust'),
            (b'unable to get local issuer', 'tls_issuer'),
        ):
            if pattern in error:
                raise TLSError(reason)
        raise TLSError('tls_invalid')
    return result.stdout


def describe(cert):
    return (
        openssl(
            'x509',
            '-noout',
            '-subject',
            '-issuer',
            '-dates',
            '-ext',
            'subjectAltName',
            '-fingerprint',
            '-sha256',
            data=cert,
        )
        .decode(errors='replace')
        .strip()
    )


def summary(cert):
    lines = [line.partition('=')[2].strip() for line in describe(cert).splitlines()[:4]]
    expiry = ssl.cert_time_to_seconds(lines[3])
    key = openssl('x509', '-noout', '-text', data=cert)
    algorithm = re.search(rb'Public Key Algorithm: (\S+)', key)[1].decode()
    return lines, int((expiry - time.time()) // 86400), algorithm


@dataclass(frozen=True)
class Pair:
    chain: tuple[bytes, ...]
    key: bytes | None = field(repr=False)
    consumed: tuple[Path, ...]
    ignored: tuple[Path, ...] = ()
    archives: int = 0

    def validate(self, host, stage, installed=None):
        key = self.key if self.key is not None else installed
        check(
            key
            and openssl('pkey', '-passin', 'pass:', '-pubout', data=key)
            == openssl('x509', '-pubkey', '-noout', data=self.chain[0]),
            'tls_mismatch',
        )
        leaf, *issuers = self.chain
        args = [
            'verify',
            '-auth_level',
            '2',
            '-purpose',
            'sslserver',
            '-verify_hostname',
            host,
            '-show_chain',
        ]
        if issuers:
            bundle = stage / 'issuers'
            bundle.touch(mode=0o600)
            bundle.write_bytes(b''.join(issuers))
            args.extend(['-untrusted', str(bundle)])
        try:
            output = openssl(*args, data=leaf)
        except TLSError as exc:
            if str(exc) == 'tls_issuer' and issuers:
                raise TLSError('tls_trust') from None
            raise
        check(output.count(b'(untrusted)') == len(self.chain), 'tls_invalid')


def decode(raw, source, stage, prompt):
    # Feed only the password through stdin. OpenSSL never reads the terminal.
    path = stage / 'input'
    path.touch(mode=0o600)
    path.write_bytes(raw)
    if raw.startswith(b'-----BEGIN CERTIFICATE'):
        return [openssl('x509', data=raw)]
    if raw.startswith(b'0'):
        try:
            return [openssl('x509', '-inform', 'DER', data=raw)]
        except TLSError:
            pass
    # OpenSSL pkey can silently take just the key from a PFX.
    commands = [('pkcs12', '-nodes'), ('pkey',)] if raw.startswith(b'0') else [('pkey',)]
    password = ''
    while True:
        for cmd in commands:
            try:
                output = openssl(
                    *cmd,
                    '-passin',
                    'stdin',
                    '-in',
                    str(path),
                    data=password.encode() + b'\n',
                )
            except TLSError as exc:
                if str(exc) == 'tls_password_error':
                    break
                if cmd == commands[-1] or str(exc) == 'tls_crypto':
                    raise
                continue
            return [m[0] for m in PEM.finditer(output)]
        password = prompt(source.name)
        if password is None:
            raise TLSError('tls_cancel')


def pairs(inputs, host, prompt, *, installed=None, aliases=()):
    certs, keys, contents = {}, {}, {}
    archives = 0
    ignored = []
    with TemporaryDirectory() as directory:
        stage = Path(directory)
        count = total = objects = 0
        for source, data in inputs.items():
            items = contents[source] = set()

            def unlock(name):
                items.add(None)  # Always retain password-protected originals.
                return prompt(name)

            archive = data.startswith((b'PK', b'\x1f\x8b'))
            archives += archive
            try:
                parts = members(data)
            except (
                OSError,
                EOFError,
                ValueError,
                tarfile.TarError,
                zipfile.BadZipFile,
                zlib.error,
            ):
                raise TLSError('tls_archive') from None
            for part in parts:
                count += 1
                total += len(part)
                check(count <= MAX_FILES and total <= LIMIT)
                check(part.count(b'-----BEGIN ') <= MAX_FILES)
                blocks = [m[0] for m in PEM.finditer(part)]
                if (
                    not blocks
                    and part.startswith(b'0')
                    and len(part) > 2
                    and part[1] <= 131
                    and part[1] != 128
                ):
                    # Do not consume a DER prefix with unrelated trailing data.
                    header = 2 if part[1] < 128 else 2 + (part[1] & 127)
                    size = part[1] if header == 2 else int.from_bytes(part[2:header], 'big')
                    if header + size != len(part):
                        items.add(None)
                        continue
                    blocks = [part]
                elif not blocks or PEM.sub(b'', part).strip():
                    items.add(None)  # unrelated content: retain entire source
                for block in blocks:
                    values = decode(block, source, stage, unlock)
                    if not values:
                        items.add(None)
                    objects += max(len(values), 1)
                    check(objects <= MAX_FILES)
                    for value in values:
                        if value.startswith(b'-----BEGIN CERTIFICATE'):
                            cert = openssl('x509', data=value)
                            names = openssl(
                                'x509', '-noout', '-subject', '-issuer', '-nameopt', 'RFC2253', data=cert
                            ).splitlines()
                            if cert in certs:
                                items.add(None)
                                continue
                            certs[cert] = tuple(n.partition(b'=')[2] for n in names)
                            items.add(cert)
                        else:
                            openssl('pkey', '-check', '-noout', data=value)
                            pub = openssl('pkey', '-pubout', data=value)
                            if pub in keys:
                                items.add(None)
                                continue
                            keys[pub] = value
                            items.add(value)
            if (not archive and not items.difference({None})
                    and source.name.lower().endswith(('.zip', '.tgz', '.gz'))):
                raise TLSError('tls_archive')
            if not items or None in items:
                ignored.append(source)
        valid = []
        reason = 'tls_mismatch' if keys else 'tls_need_key'
        installed_pub = None
        for leaf in certs:
            pub = openssl('x509', '-pubkey', '-noout', data=leaf)
            key = keys.get(pub)
            if key is None and installed and installed_pub is None:
                installed_pub = openssl('pkey', '-passin', 'pass:', '-pubout', data=installed)
            if key is None and pub != installed_pub:
                continue
            chain = [leaf]
            while True:
                issuer = certs[chain[-1]][1]
                parents = [c for c, (subject, _) in certs.items() if subject == issuer]
                check(len(parents) <= 1, 'tls_chain')
                if not parents or certs[parents[0]][1] == issuer:
                    break
                check(parents[0] not in chain, 'tls_chain')
                chain.append(parents[0])
            used = set(chain)
            if key is not None:
                used.add(key)
            consumed = tuple(p for p, values in contents.items() if values and values <= used)
            pair = Pair(tuple(chain), key, consumed, tuple(ignored), archives)
            try:
                for name in (host, *aliases):
                    pair.validate(name, stage, installed)
            except TLSError as exc:
                reason = str(exc)
                continue
            valid.append(pair)
        check(certs, 'tls_no_leaf')
        check(valid, reason)
        return valid
