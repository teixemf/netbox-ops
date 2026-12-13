#!/usr/bin/env python3
"""CI-only live acquisition and bounded replay for the exact cross-minor fixture.

Never installed in a release. The acquisition process alone may use the
runner's existing read token, only at the fixed public GitHub API endpoints.
The real product parsers, CLI, dependency resolver and executor run without it.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from email.message import Message
from functools import partial
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

PACKAGE = 'netbox-reorder-rack'
MODULE = 'netbox_reorder_rack'
VERSIONS = ('1.1.4', '1.1.5')
OWNERS = ('minitriga', 'netbox-community')
API = 'https://api.github.com/repos/'
RAW = 'https://raw.githubusercontent.com/'
PYPI = 'https://pypi.org/pypi/'
ROOT = Path(__file__).resolve().parents[2]
GUEST = Path('/run/netbox-ops-cross-minor-metadata.json')
MAX_RECORD = 3 * 1024 * 1024
MAX_SNAPSHOT = 24 * 1024 * 1024
MAX_AGE = 3600
DIGEST = re.compile(r'[0-9a-f]{64}')


class SnapshotViolation(AssertionError):
    """Must escape product's expected network/metadata error handlers."""


def require(condition, label):
    if not condition:
        raise SnapshotViolation(label)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def encode(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')


def fixed_urls():
    urls = {PYPI + PACKAGE + '/json'}
    urls.update(PYPI + PACKAGE + '/' + version + '/json' for version in VERSIONS)
    for owner in OWNERS:
        repo = owner + '/' + PACKAGE
        urls.add(API + repo)
        urls.add(API + repo + '/releases?per_page=8')
        for version in VERSIONS:
            for tag in (version, 'v' + version):
                urls.add(API + repo + '/releases/tags/' + tag)
                for name in ('COMPATIBILITY.md', 'README.md', MODULE + '/__init__.py'):
                    urls.add(RAW + repo + '/' + tag + '/' + name)
        urls.add(RAW + repo + '/HEAD/COMPATIBILITY.md')
    return urls


FIXED = frozenset(fixed_urls())


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def artifact_specs(records):
    """Accept only the exact, bounded public distributions listed by PyPI."""
    specs = {}
    for version in VERSIONS:
        endpoint = PYPI + PACKAGE + '/' + version + '/json'
        status, data = records[endpoint]
        require(status == 200, 'exact PyPI metadata missing')
        release = json.loads(data)
        info = release.get('info', {})
        require(info.get('name', '').lower().replace('_', '-') == PACKAGE
                and info.get('version') == version, 'PyPI identity mismatch')
        files = release.get('urls')
        require(isinstance(files, list) and 1 <= len(files) <= 8, 'unexpected PyPI files')
        seen = set()
        for item in files:
            if item.get('yanked'):
                continue
            kind = item.get('packagetype')
            require(kind in ('bdist_wheel', 'sdist') and kind not in seen,
                    'unexpected distribution kind')
            seen.add(kind)
            filename = MODULE + '-' + version + ('-py3-none-any.whl' if kind == 'bdist_wheel' else '.tar.gz')
            url = item.get('url')
            size = item.get('size')
            digest = item.get('digests', {}).get('sha256')
            require(item.get('filename') == filename and isinstance(url, str)
                    and re.fullmatch(r'https://files\.pythonhosted\.org/packages/[A-Za-z0-9]+(?:/[A-Za-z0-9]+)*/'
                                     + re.escape(filename), url)
                    and type(size) is int and 0 < size <= 2 * 1024 * 1024
                    and isinstance(digest, str) and DIGEST.fullmatch(digest),
                    'distribution identity or digest invalid')
            require(url not in specs, 'duplicate distribution URL')
            specs[url] = size, digest
        require('bdist_wheel' in seen, 'published wheel missing')
    return specs


def public_api_body(url, data):
    """Project only the actual public fields consumed by the product parsers."""
    repository = url in {API + owner + '/' + PACKAGE for owner in OWNERS}
    require(len(data) <= (128 if repository else 96) * 1024,
            'live API response exceeds product metadata bound')
    value = json.loads(data)
    if repository:
        def identity(record):
            require(isinstance(record, dict) and record.get('private') is False,
                    'public repository identity required')
            return {key: record[key] for key in ('id', 'html_url', 'full_name', 'private', 'fork')
                    if key in record}

        result = identity(value)
        for key in ('parent', 'source'):
            if key in value:
                result[key] = identity(value[key])
    else:
        def note(record):
            require(isinstance(record, dict), 'invalid release note record')
            return {key: record[key] for key in ('tag_name', 'draft', 'prerelease', 'body')
                    if key in record}

        result = [note(item) for item in value] if isinstance(value, list) else note(value)
    return encode(result)


def acquire(path):
    """Run on the host before VM transfer, without importing product code."""
    token = os.environ.pop('GH_TOKEN', '')
    require(token and not os.environ.get('GITHUB_TOKEN'), 'host read token unavailable or ambiguous')
    opener = build_opener(ProxyHandler({}), NoRedirect()).open
    deadline = time.monotonic() + 180
    records = {}
    manifest = {}
    allowed = set(FIXED)

    def fetch(url):
        require(url in allowed and url not in records, 'unapproved or duplicate acquisition URL')
        remaining = deadline - time.monotonic()
        require(remaining > 0, 'live metadata acquisition budget exhausted')
        headers = {'User-Agent': 'netbox-ops-cross-minor-ci', 'Accept-Encoding': 'identity'}
        if url.startswith(API):
            headers.update(Authorization='Bearer ' + token, Accept='application/vnd.github+json')
        elif url.startswith(PYPI):
            headers['Accept'] = 'application/json'
        try:
            with opener(Request(url, headers=headers), timeout=min(8, remaining)) as response:
                require(response.geturl() == url and response.status == 200,
                        'unexpected live metadata response')
                data = response.read(MAX_RECORD + 1)
                require(len(data) <= MAX_RECORD, 'live metadata response too large')
                status = 200
        except HTTPError as exc:
            with exc:
                status = exc.code
            require(status == 404, 'live metadata acquisition refused or unavailable: HTTP ' + str(status))
            data = b''
        except (URLError, OSError, TimeoutError):
            raise SnapshotViolation('live metadata acquisition unavailable') from None
        require(token.encode() not in data, 'credential in live metadata response')
        raw_digest = sha(data)
        if status == 200 and url.startswith(API):
            data = public_api_body(url, data)
        records[url] = (status, data)
        manifest[url] = {'status': status, 'source_sha256': raw_digest, 'sha256': sha(data),
                         'body': base64.b64encode(data).decode('ascii')}

    for url in sorted(FIXED):
        fetch(url)
    specs = artifact_specs(records)
    allowed.update(specs)
    for url, (size, digest) in sorted(specs.items()):
        fetch(url)
        status, data = records[url]
        require(status == 200 and len(data) == size and sha(data) == digest,
                'published artifact size or digest mismatch')
    blob = encode({'schema': 1, 'acquired': int(time.time()), 'records': manifest})
    require(len(blob) <= MAX_SNAPSHOT, 'metadata snapshot too large')
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'wb') as stream:
        stream.write(blob)
    print('PASS: live public metadata acquired on CI host; snapshot SHA256 ' + sha(blob))


class Response(io.BytesIO):
    def __init__(self, url, data):
        super().__init__(data)
        self.url = url
        self.status = 200
        self.headers = Message()
        self.headers['Content-Length'] = str(len(data))

    def geturl(self):
        return self.url


class Replay:
    def __init__(self, path, digest):
        self.path = Path(path)
        require(isinstance(digest, str) and DIGEST.fullmatch(digest), 'invalid expected snapshot digest')
        self.digest = digest
        data = self.checked_bytes()
        manifest = json.loads(data)
        require(isinstance(manifest, dict) and manifest.get('schema') == 1
                and type(manifest.get('acquired')) is int
                and 0 <= time.time() - manifest['acquired'] <= MAX_AGE,
                'snapshot schema or freshness invalid')
        entries = manifest.get('records')
        require(isinstance(entries, dict) and FIXED <= entries.keys() and len(entries) <= 64,
                'snapshot records incomplete or excessive')
        records = {}
        for url, entry in entries.items():
            require(isinstance(entry, dict) and entry.get('status') in (200, 404)
                    and isinstance(entry.get('source_sha256'), str)
                    and DIGEST.fullmatch(entry['source_sha256']),
                    'snapshot record invalid')
            body = base64.b64decode(entry['body'], validate=True)
            require(len(body) <= MAX_RECORD and sha(body) == entry.get('sha256')
                    and (entry['status'] != 404 or not body), 'snapshot record integrity failed')
            if not url.startswith(API):
                require(entry['source_sha256'] == sha(body), 'live response digest mismatch')
            records[url] = entry['status'], body
        specs = artifact_specs(records)
        require(set(records) == FIXED | specs.keys(), 'unexpected snapshot URL')
        for url, (size, digest) in specs.items():
            status, body = records[url]
            require(status == 200 and len(body) == size and sha(body) == digest,
                    'snapshot artifact integrity failed')
        self.records = records

    def checked_bytes(self):
        try:
            with os.fdopen(os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as stream:
                info = os.fstat(stream.fileno())
                require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                        and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size <= MAX_SNAPSHOT,
                        'snapshot file ownership, mode or size invalid')
                data = stream.read(MAX_SNAPSHOT + 1)
        except OSError:
            raise SnapshotViolation('snapshot file unavailable') from None
        require(len(data) <= MAX_SNAPSHOT and sha(data) == self.digest, 'snapshot digest changed')
        return data

    def open(self, request, *, timeout):
        self.checked_bytes()
        url = request.full_url
        require(request.get_method() == 'GET' and url in self.records
                and all(name.lower() in ('accept', 'user-agent') for name, _ in request.header_items()),
                'unrecorded metadata request')
        status, body = self.records[url]
        if status == 404:
            raise HTTPError(url, 404, 'Recorded missing public source', Message(), io.BytesIO())
        return Response(url, body)


def product_import_path():
    require(not os.environ.get('GH_TOKEN') and not os.environ.get('GITHUB_TOKEN'),
            'GitHub token must not enter the product process')
    sys.path.insert(0, str(ROOT))


def verify_provenance(replay):
    from netbox_ops.plugin_compatibility import _legacy_github_repo, fetch_pypi_json, fetch_release_declaration

    project = fetch_pypi_json(PACKAGE, opener=replay.open)
    require(project.get('info', {}).get('name', '').lower().replace('_', '-') == PACKAGE,
            'PyPI project identity mismatch')
    old = fetch_pypi_json(PACKAGE, VERSIONS[0], opener=replay.open)
    new = fetch_pypi_json(PACKAGE, VERSIONS[1], opener=replay.open)
    require(_legacy_github_repo(old, replay.open) == ((OWNERS[0], PACKAGE), (OWNERS[1], PACKAGE)),
            'live old-homepage fork provenance mismatch')
    older = fetch_release_declaration(old, VERSIONS[0], preliminary=True, opener=replay.open)
    newer = fetch_release_declaration(new, VERSIONS[1], opener=replay.open)
    require(older is not None and older.source == RAW + OWNERS[1] + '/' + PACKAGE + '/HEAD/COMPATIBILITY.md'
            and (older.min_netbox, older.max_netbox) == ('4.3.0', '4.5.x'),
            'live exact old compatibility declaration missing')
    require(newer is not None and newer.source in {
        RAW + OWNERS[1] + '/' + PACKAGE + '/' + ref + '/COMPATIBILITY.md'
        for ref in ('v1.1.5', '1.1.5', 'HEAD')}
        and (newer.min_netbox, newer.max_netbox) == ('4.7.0', '4.7.x')
        and newer.runtime_gate is not None and newer.runtime_gate.min_netbox == '4.7.0',
        'live exact target declaration or runtime gate missing')
    print('PASS: mandatory live-acquired provenance and exact releases verified by real product parsers; '
          'snapshot SHA256 ' + replay.digest)


def guest_replay(digest):
    require(ROOT == Path('/opt/netbox-ops') and os.geteuid() == 0
            and Path('/run/netbox-ops-ci-e2e').read_text().strip() == 'netbox-ci-e2e'
            and subprocess.check_output(['/usr/bin/systemd-detect-virt', '--vm'], text=True).strip() in ('qemu', 'kvm'),
            'replay restricted to disposable CI guest')
    product_import_path()
    return Replay(GUEST, digest)


def target_model(context, replay):
    from netbox_ops.plugin_compatibility import fetch_pypi_json, fetch_release_declaration
    from netbox_ops.upgrade_targets import TargetModel

    return TargetModel(context, fetcher=partial(fetch_pypi_json, opener=replay.open),
                       docs_fetcher=partial(fetch_release_declaration, preliminary=True, opener=replay.open),
                       path_opener=replay.open)


@contextmanager
def plan_inputs(replay, *, opener=None):
    """Bind only the existing planner/advisory injection parameters in this CI process.

    Do not patch urllib, product files, fingerprint, dependency checks, or executor.
    The controller and locked rebuild both call the same real planner.
    """
    from unittest.mock import patch
    from netbox_ops import upgrade_orchestration, upgrade_ui
    from netbox_ops.plugin_compatibility import fetch_pypi_json, fetch_release_declaration, review_plugin_upgrade
    from netbox_ops.upgrade_combined import recheck_combined_stage
    from netbox_ops.plugin_upgrade_paths import PluginPathReview
    from netbox_ops.upgrade_plan import build_upgrade_plan

    source = replay.open if opener is None else opener
    reviewer = partial(review_plugin_upgrade, fetcher=partial(fetch_pypi_json, opener=source),
                       docs_fetcher=partial(fetch_release_declaration, opener=source))
    replay.checked_bytes()
    with patch.object(upgrade_ui, 'build_upgrade_plan', partial(build_upgrade_plan, reviewer=reviewer)), \
            patch.object(upgrade_ui, 'PluginPathReview', partial(PluginPathReview, opener=source)), \
            patch.object(upgrade_orchestration, 'recheck_combined_stage',
                         partial(recheck_combined_stage, reviewer=reviewer)):
        yield
    replay.checked_bytes()


def changed_matrix_opener(replay):
    """Negative test only: simulate loss of documentary evidence, never approve it."""
    def open_changed(request, *, timeout):
        response = replay.open(request, timeout=timeout)
        url = request.full_url
        if url.startswith(RAW) and url.endswith(('/COMPATIBILITY.md', '/README.md')):
            response.close()
            raise HTTPError(url, 404, 'Simulated changed evidence', Message(), io.BytesIO())
        return response

    return open_changed


def main():
    args = sys.argv[1:]
    require(bool(args), 'missing CI metadata command')
    if args[0] == 'acquire' and len(args) == 2:
        acquire(Path(args[1]))
    elif args[0] == 'verify' and len(args) == 3:
        product_import_path()
        verify_provenance(Replay(Path(args[1]), args[2]))
    elif args[0] == 'cli' and len(args) >= 3:
        replay = guest_replay(args[1])
        from netbox_ops.cli import main as cli_main
        from netbox_ops.config import load_config
        suffix = args[10:]
        if suffix and suffix[0] == '--details':
            suffix = suffix[1:]
        valid_execution = (len(suffix) == 6 and suffix[:2] == ['--execute', '--approve-plan']
                           and DIGEST.fullmatch(suffix[2])
                           and suffix[3:] == ['--accept-unknowns', '--health-url', 'http://127.0.0.1/api/status/'])
        require(args[2:10] == ['--lang', 'en', 'upgrade', 'stack', '--netbox-version', '4.7.3',
                               '--plugin', PACKAGE + '==1.1.5']
                and (not suffix or valid_execution) and load_config().migration_environment is None,
                'replay restricted to the legacy cross-minor CLI fixture')
        print('CI: controlled replay of live-acquired public metadata; SHA256 ' + replay.digest, flush=True)
        with plan_inputs(replay):
            return cli_main(args[2:])
    else:
        raise SnapshotViolation('invalid CI metadata command')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
