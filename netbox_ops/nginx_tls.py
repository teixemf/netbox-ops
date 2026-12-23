"""Conventional local RHEL 9 Nginx. Never rewrite a server block."""

import hashlib
import http.client
import json
import os
import re
import signal
import socket
import ssl
import stat
import subprocess
import tempfile
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from uuid import uuid4

from .config import DEFAULT_BACKUP_DIR, load_config
from .platform import detect_platform
from .services import ExclusiveLock, write_audit
from .tls_inputs import LIMIT, MAX_FILES, TLSError, check, openssl
from .upgrade_process import check_cancelled, upgrade_signals

INBOX = DEFAULT_BACKUP_DIR.parent / 'certificates'


def directory(path, private=False):
    for parent in (*reversed(path.parents), path):
        if private and parent == path:
            parent.mkdir(mode=0o700, exist_ok=True)
        info = parent.lstat()
        check(stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022)
    if private:
        check(stat.S_IMODE(info.st_mode) == 0o700)


@dataclass(frozen=True)
class Snapshot:
    data: bytes = field(repr=False)
    identity: tuple
    mode: int
    gid: int
    mtime: int
    attributes: dict = field(repr=False)


def snapshot(path, private=False):
    directory(path.parent)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        mode = stat.S_IMODE(info.st_mode)
        check(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == 0
            and info.st_nlink == 1
            and not mode & 0o7022
            and (not private or mode == 0o600)
        )
        data = stream.read(LIMIT + 1)
        check(
            len(data) <= LIMIT
            and info.st_ctime_ns == path.lstat().st_ctime_ns
            and os.path.samestat(info, path.lstat())
        )
        attrs = {k: os.getxattr(stream.fileno(), k) for k in os.listxattr(stream.fileno())}
        return Snapshot(
            data, (info.st_dev, info.st_ino, info.st_ctime_ns), mode, info.st_gid, info.st_mtime_ns, attrs
        )


def inbox():
    directory(INBOX, private=True)
    files = {}
    total = 0
    for path in INBOX.iterdir():
        check(len(files) < MAX_FILES and re.fullmatch(r'[\w.+-]+', path.name, re.ASCII))
        files[path] = snapshot(path, private=True)
        total += len(files[path].data)
        check(total <= LIMIT)
    check(files, 'tls_empty')
    return files


@dataclass(frozen=True)
class Target:
    host: str
    address: str
    port: int
    cert: Path
    key: Path


# Only tokenize the boundaries needed for literal NetBox server directives.
# Keep quoted arguments opaque. Never interpret escapes as block delimiters.
_TOKEN = re.compile(r"""[ \t\r\n]+|#[^\n]*|'[^'\\]*'|"[^"\\]*"|[{};]|[^ \t\r\n{};'"\\#]+""")
_DNS = re.compile(r'(?ai)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?')
_CREDENTIALS = ('ssl_certificate', 'ssl_certificate_key')


def _server(dump):
    check(len(dump) <= LIMIT and '\0' not in dump, 'tls_syntax')
    stack, words, sites = [], [], []
    site = None
    references, ports = [], []
    pos = 0
    for index, match in enumerate(_TOKEN.finditer(dump)):
        check(index < 100_000 and pos == match.start(), 'tls_syntax')
        pos = match.end()
        token = match[0]
        if token[0] in ' \t\r\n':
            continue
        if token.startswith('#'):
            check(not words or dump[match.start() - 1] in ' \t\r\n', 'tls_syntax')
            continue
        if token[0] in ('"', "'"):
            # Nginx recognizes quotes at the start of an argument only.
            check(not words or dump[match.start() - 1] in ' \t\r\n', 'tls_syntax')
            check('\n' not in token and pos < len(dump) and dump[pos] in ' \t\r\n;{', 'tls_syntax')
        if token == '}':
            check(stack and not words, 'tls_syntax')
            if stack.pop() == ['server']:
                if any(
                    name in _CREDENTIALS or (name == 'listen' and 'ssl' in args) or name == 'ssl'
                    for name, args, _ in site
                ):
                    sites.append(site)
                site = None
            continue
        if token not in (';', '{'):
            check(len(words) < 256 and len(token) <= 8192, 'tls_syntax')
            words.append(token)
            continue
        check(words and words[0][0] not in '"\'', 'tls_syntax')
        name, *args = words
        if name.endswith(_CREDENTIALS):
            check(name in _CREDENTIALS, 'tls_credentials')
        references.extend(a.strip('"\'') for a in args if '/etc/' in a)
        if token == '{':
            check(
                name not in (*_CREDENTIALS, 'listen', 'server_name', 'include', 'proxy_pass'), 'tls_syntax'
            )
            check(len(stack) < 16, 'tls_syntax')
            if name == 'server':
                check(words == ['server'] and stack in ([], [['http']]), 'tls_syntax')
                site = []
            stack.append(words)
        elif site is not None:
            if name == 'listen':
                check(args and all(a[0] not in ('"', "'") for a in args), 'tls_syntax')
                # TLS is a property of the socket, even for a sibling without the ssl flag.
                port = args[0].rsplit(':', 1)[-1]
                check(re.fullmatch(r'[0-9]{1,5}', port), 'tls_syntax')
                ports.append(int(port))
            site.append((name, args, stack[-1]))
        else:
            check(name not in _CREDENTIALS, 'tls_credentials')
        words = []
    check(pos == len(dump) and not stack and not words, 'tls_syntax')
    check(len(sites) <= 1, 'tls_multiple')
    check(sites, 'tls_missing')
    return sites[0], references, ports


def parse(dump, choose_host=None):
    site, references, ports = _server(dump)
    fields = {}
    for name, args, context in site:
        check(name != 'include', 'tls_syntax')
        if name.endswith('_pass'):
            check(name == 'proxy_pass', 'tls_backend')
            check(context == ['location', '/'] and name not in fields, 'tls_backend')
        elif name not in (*_CREDENTIALS, 'listen', 'server_name'):
            continue
        check(context == ['server'] or name == 'proxy_pass', 'tls_syntax')
        check(name not in fields, 'tls_credentials' if name in _CREDENTIALS else 'tls_syntax')
        fields[name] = ' '.join(args)

    backend = re.fullmatch(
        r'http://(?:127\.0\.0\.1|localhost|\[::1\]):([0-9]{1,5})/?', fields.get('proxy_pass', '')
    )
    check(backend and 0 < int(backend[1]) <= 65535, 'tls_backend')
    listener = re.fullmatch(
        r'(?:(127\.0\.0\.1|0\.0\.0\.0|\*|\[::1\]|\[::\]):)?'
        r'([0-9]{1,5}) ssl(?: http2)?( ipv6only=off)?',
        fields.get('listen', ''),
    )
    check(
        listener and (not listener[3] or listener[1] == '[::]') and 0 < int(listener[2]) <= 65535,
        'tls_syntax',
    )
    check(ports.count(int(listener[2])) == 1, 'tls_multiple')
    address = '::1' if (listener[1] or '').startswith('[') else '127.0.0.1'
    paths = [fields.get(name, '') for name in _CREDENTIALS]
    for path in paths:
        check(
            re.fullmatch(r'/etc/(?:nginx|pki|ssl)/[a-zA-Z0-9_./-]+', path)
            and '..' not in Path(path).parts
            and str(Path(path)) == path
            and references.count(path) == 1,
            'tls_credentials',
        )

    names = fields.get('server_name', '').split(' ')
    check(names and all(len(n) <= 253 and _DNS.fullmatch(n) for n in names), 'tls_syntax')
    names = tuple(dict.fromkeys(names))
    qualified = tuple(n for n in names if '.' in n)
    options = qualified if len(qualified) == 1 else names
    if len(options) == 1:
        host = options[0]
    else:
        check(choose_host is not None, 'tls_names')
        host = choose_host(options)
        check(host is not None, 'tls_cancel')
        check(host in options, 'tls_changed')
    return Target(host, address, int(listener[2]), Path(paths[0]), Path(paths[1]))


def command(*args, error='tls_service'):
    try:
        result = subprocess.run(args, input=b'', capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        raise TLSError(error) from None
    check(result.returncode == 0, error)
    return result.stdout.decode()


def probe(target, cert):
    expected = hashlib.sha256(openssl('x509', '-outform', 'DER', data=cert)).digest()
    context = ssl.create_default_context()
    for attempt in range(4):
        try:
            with socket.create_connection((target.address, target.port), timeout=3) as sock:
                with context.wrap_socket(sock, server_hostname=target.host) as tls:
                    if hashlib.sha256(tls.getpeercert(binary_form=True)).digest() != expected:
                        raise ValueError
                    host = f'{target.host}:{target.port}'
                    tls.sendall(
                        f'GET /api/status/ HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n'.encode()
                    )
                    with http.client.HTTPResponse(tls) as response:
                        response.begin()
                        data = response.read(1024 * 1024 + 1)
                        if len(data) > 1024 * 1024:
                            raise ValueError
                        payload = json.loads(data)
                        if (
                            response.status == 200
                            and isinstance(payload, dict)
                            and isinstance(payload.get('netbox-version'), str)
                            and payload['netbox-version']
                        ):
                            return
        except (OSError, ValueError, http.client.HTTPException):
            pass
        if attempt < 3:
            time.sleep(1)
    raise TLSError('tls_probe')


def inspect(config_path, choose_host=None, *, expected=None):
    platform = detect_platform()
    check(
        os.geteuid() == 0 and platform.distro == 'rhel' and platform.version.split('.')[0] == '9',
        'tls_platform',
    )
    cfg = load_config(config_path)
    check(cfg.units['nginx'] == 'nginx.service', 'tls_master')
    pid = int(command('systemctl', 'show', '-p', 'MainPID', '--value', 'nginx.service'))
    check(pid > 1, 'tls_inactive')
    command('systemctl', 'is-active', '--quiet', 'nginx.service', error='tls_inactive')
    master = Path('/proc') / str(pid)
    check(
        master.stat().st_uid == 0
        and (master / 'exe').resolve() == Path('/usr/sbin/nginx')
        and not re.search(rb' -[cp]', (master / 'cmdline').read_bytes()),
        'tls_master',
    )
    dump = command('/usr/sbin/nginx', '-T', error='tls_config_test')
    configs = [Path(p) for p in re.findall(r'^# configuration file (/.+):$', dump, re.M)]
    check(configs and configs[0] == Path('/etc/nginx/nginx.conf'), 'tls_master')
    target = parse(dump, choose_host if expected is None else lambda _: expected.host)
    check(expected is None or target == expected, 'tls_changed')
    originals = {p: snapshot(p) for p in configs}
    check(target.key not in originals and target.cert not in originals, 'tls_credentials')
    try:
        originals[target.cert] = snapshot(target.cert)
        originals[target.key] = snapshot(target.key, private=True)
    except (OSError, TLSError):
        raise TLSError('tls_credentials') from None
    probe(target, originals[target.cert].data)
    root = cfg.backup_directory
    check(root != INBOX and INBOX not in root.parents and root / 'certificates' != INBOX)
    directory(root, private=True)
    directory(root / 'certificates', private=True)
    return target, originals, root / 'certificates'


def save_backup(backup, files):
    backup.mkdir(mode=0o700)
    metadata = {}
    entries = {}
    for i, (path, old) in enumerate(files.items()):
        entries[str(i)] = old.data
        metadata[str(i)] = dict(
            path=str(path),
            mode=oct(old.mode),
            gid=old.gid,
            uid=0,
            mtime_ns=old.mtime,
            sha256=hashlib.sha256(old.data).hexdigest(),
            xattrs={k: v.hex() for k, v in old.attributes.items()},
        )
    entries['manifest.json'] = json.dumps(metadata, indent=2).encode()
    for name, data in entries.items():
        path = backup / name
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        check(snapshot(path, private=True).data == data, 'tls_backup')


def remove_consumed(path, original):
    # Move first, then verify the actual directory entry before unlinking it.
    check(snapshot(path, private=True) == original, 'tls_changed')
    held = path.with_name('.cleanup-' + uuid4().hex)
    path.rename(held)
    try:
        moved = snapshot(held, private=True)
        check(
            moved.identity[:2] == original.identity[:2]
            and replace(moved, identity=original.identity) == original,
            'tls_changed',
        )
        held.unlink()
    except BaseException:
        # Never overwrite a replacement. Preserve both on a name conflict.
        if not os.path.lexists(path):
            held.rename(path)
        raise


def stage_file(stack, path, data, mode):
    folder = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=path.parent, prefix='.netbox-tls-')))
    new = folder / 'new'
    with os.fdopen(os.open(new, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'wb') as stream:
        stream.write(data)
        stream.flush()
        os.fchown(stream.fileno(), 0, 0)
        os.fchmod(stream.fileno(), mode)
        os.fsync(stream.fileno())
    return new


def reload_and_verify(target, cert):
    command('/usr/sbin/nginx', '-t')
    command('systemctl', 'reload', 'nginx.service')
    command('systemctl', 'is-active', '--quiet', 'nginx.service')
    probe(target, cert)


@contextmanager
def defer_disconnect():
    # A dropped SSH session must not terminate the process between renames.
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGHUP})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def activate(config_path, reviewed, inputs, pair, backup, cleanup):
    target, originals, root = reviewed
    with defer_disconnect(), ExclusiveLock(), upgrade_signals():
        check(
            inspect(config_path, expected=target) == reviewed
            and inbox() == inputs
            and backup.parent == root,
            'tls_changed',
        )
        with tempfile.TemporaryDirectory() as stage:
            pair.validate(target.host, Path(stage))
        write_audit('TLS update requested')
        save_backup(backup, originals)
        check_cancelled()
        chain = b''.join(pair.chain)
        updates = {target.cert: (chain, 0o644), target.key: (pair.key, 0o600)}
        with ExitStack() as stack:
            staged = {p: stage_file(stack, p, *values) for p, values in updates.items()}
            check(all(snapshot(p) == f for p, f in originals.items()), 'tls_changed')
            previous_files = {}
            try:
                for path, new in staged.items():
                    # Keep the original inode and SELinux label for rollback,
                    # including when there is no space to write another copy.
                    previous = new.with_name('previous')
                    check(snapshot(path) == originals[path], 'tls_changed')
                    os.link(path, previous, follow_symlinks=False)
                    info = previous.lstat()
                    check((info.st_dev, info.st_ino) == originals[path].identity[:2], 'tls_changed')
                    os.replace(new, path)
                    previous_files[path] = previous
                    command('restorecon', str(path))
                    current = snapshot(path)
                    check((current.data, current.mode) == updates[path] and current.gid == 0)
                    check_cancelled()
                reload_and_verify(target, chain)
                check_cancelled()
            except BaseException:
                outcome = 'tls_restored'
                for path, previous in previous_files.items():
                    try:
                        os.replace(previous, path)
                        old = originals[path]
                        current = snapshot(path)
                        check(
                            current.identity[:2] == old.identity[:2]
                            and replace(current, identity=old.identity) == old
                        )
                    except BaseException:
                        outcome = 'tls_failed'
                try:
                    reload_and_verify(target, originals[target.cert].data)
                except BaseException:
                    outcome = 'tls_failed'
                try:
                    write_audit(outcome)
                finally:
                    raise TLSError(outcome) from None
        try:
            write_audit('TLS activation verified')
            if cleanup:
                for path in pair.consumed:
                    check_cancelled()
                    remove_consumed(path, inputs[path])
        except Exception:
            return 'tls_cleanup_error'
        return 'tls_done'


def backup_path(root):
    return root / uuid4().hex
