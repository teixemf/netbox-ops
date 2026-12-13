"""CI-only cross-minor acquisition/replay contract; no real network in unit tests."""
from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import tempfile
import time
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request

PATH = Path(__file__).resolve().parents[2] / 'scripts/ci/cross_minor_metadata.py'
SPEC = importlib.util.spec_from_file_location('cross_minor_metadata', PATH)
metadata = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(metadata)


def record(status, body):
    digest = metadata.sha(body)
    return {'status': status, 'sha256': digest, 'source_sha256': digest,
            'body': base64.b64encode(body).decode('ascii')}


def synthetic_records():
    """Only transport/integrity fixtures; never claim live compatibility here."""
    records = {url: (404, b'') for url in metadata.FIXED}
    records[metadata.PYPI + metadata.PACKAGE + '/json'] = (
        200, metadata.encode({'info': {'name': metadata.PACKAGE}}))
    for version in metadata.VERSIONS:
        filename = metadata.MODULE + '-' + version + '-py3-none-any.whl'
        url = 'https://files.pythonhosted.org/packages/aa/bb/' + filename
        body = ('wheel fixture ' + version).encode()
        item = {'filename': filename, 'url': url, 'size': len(body), 'packagetype': 'bdist_wheel',
                'yanked': False, 'digests': {'sha256': metadata.sha(body)}}
        records[metadata.PYPI + metadata.PACKAGE + '/' + version + '/json'] = (
            200, metadata.encode({'info': {'name': metadata.PACKAGE, 'version': version}, 'urls': [item]}))
        records[url] = 200, body
    for owner in metadata.OWNERS:
        full_name = owner + '/' + metadata.PACKAGE
        records[metadata.API + full_name] = (200, metadata.encode({
            'id': 42, 'private': False, 'fork': False, 'full_name': full_name,
            'html_url': 'https://github.com/' + full_name,
        }))
    return records


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'snapshot.json'
        self.records = synthetic_records()

    def write(self, records=None, *, acquired=None):
        value = {'schema': 1, 'acquired': int(time.time()) if acquired is None else acquired,
                 'records': {url: record(status, body)
                             for url, (status, body) in (records or self.records).items()}}
        return self.write_value(value)

    def write_value(self, value):
        blob = metadata.encode(value)
        self.path.write_bytes(blob)
        self.path.chmod(0o600)
        return metadata.sha(blob)

    def test_exact_record_replay_and_unknown_url_rejection(self):
        replay = metadata.Replay(self.path, self.write())
        url = metadata.PYPI + metadata.PACKAGE + '/json'
        with replay.open(Request(url, headers={'Accept': 'application/json'}), timeout=1) as response:
            self.assertEqual(response.geturl(), url)
            self.assertEqual(response.read1(1024), self.records[url][1])
        for bad in ('https://example.invalid/', url + '?unexpected=1', url.replace('https:', 'http:'),
                    'https://user@pypi.org/pypi/netbox-reorder-rack/json'):
            with self.subTest(bad=bad), self.assertRaises(metadata.SnapshotViolation):
                replay.open(Request(bad), timeout=1)
        with self.assertRaises(metadata.SnapshotViolation):
            replay.open(Request(url, headers={'Authorization': 'fixture-not-a-secret'}), timeout=1)
        with self.assertRaises(metadata.SnapshotViolation):
            replay.open(Request(url, method='POST'), timeout=1)

    def test_recorded_404_is_not_network_fallback(self):
        replay = metadata.Replay(self.path, self.write())
        url = next(url for url, (status, _) in self.records.items() if status == 404)
        with self.assertRaises(HTTPError) as error:
            replay.open(Request(url), timeout=1)
        self.assertEqual(error.exception.code, 404)
        error.exception.close()

    def test_digest_change_and_file_removal_reject_before_replay(self):
        replay = metadata.Replay(self.path, self.write())
        self.path.write_bytes(self.path.read_bytes() + b' ')
        with self.assertRaises(metadata.SnapshotViolation):
            replay.open(Request(metadata.PYPI + metadata.PACKAGE + '/json'), timeout=1)
        self.path.unlink()
        with self.assertRaises(metadata.SnapshotViolation):
            replay.checked_bytes()

    def test_recomputed_outer_digest_does_not_hide_corrupt_record(self):
        self.write()
        value = json.loads(self.path.read_bytes())
        key = metadata.PYPI + metadata.PACKAGE + '/json'
        value['records'][key]['body'] = base64.b64encode(b'wrong').decode()
        with self.assertRaises(metadata.SnapshotViolation):
            metadata.Replay(self.path, self.write_value(value))

    def test_unexpected_record_and_stale_or_public_snapshot_rejected(self):
        bad = dict(self.records)
        bad['https://example.invalid/'] = 200, b'not authorized'
        with self.assertRaises(metadata.SnapshotViolation):
            metadata.Replay(self.path, self.write(bad))
        with self.assertRaises(metadata.SnapshotViolation):
            metadata.Replay(self.path, self.write(acquired=int(time.time()) - metadata.MAX_AGE - 1))
        digest = self.write()
        self.path.chmod(0o644)
        with self.assertRaises(metadata.SnapshotViolation):
            metadata.Replay(self.path, digest)

    def test_artifact_url_and_digest_are_bound_to_exact_pypi_record(self):
        url = next(url for url in self.records if url.startswith('https://files.pythonhosted.org/'))
        bad = dict(self.records)
        bad[url] = 200, b'corrupt artifact'
        with self.assertRaises(metadata.SnapshotViolation):
            metadata.Replay(self.path, self.write(bad))
        endpoint = metadata.PYPI + metadata.PACKAGE + '/1.1.4/json'
        release = json.loads(bad[endpoint][1])
        release['urls'][0]['url'] = 'https://files.pythonhosted.org.evil.invalid/' + release['urls'][0]['filename']
        bad[endpoint] = 200, metadata.encode(release)
        with self.assertRaises(metadata.SnapshotViolation):
            metadata.Replay(self.path, self.write(bad))

    def test_live_acquisition_token_only_at_exact_api_urls(self):
        seen = []

        def open_public(request, *, timeout):
            url = request.full_url
            seen.append((url, request.get_header('Authorization')))
            status, body = self.records[url]
            if status == 404:
                raise HTTPError(url, 404, 'fixture', Message(), io.BytesIO())
            return metadata.Response(url, body)

        token = 'host-only-fixture-token'
        with patch.dict(os.environ, {'GH_TOKEN': token, 'GITHUB_TOKEN': ''}), \
                patch.object(metadata, 'build_opener') as builder:
            builder.return_value.open = open_public
            metadata.acquire(self.path)
        self.assertEqual({url for url, _ in seen}, set(self.records))
        self.assertTrue(all(auth == ('Bearer ' + token if url.startswith(metadata.API) else None)
                            for url, auth in seen))
        self.assertNotIn(token.encode(), self.path.read_bytes())
        metadata.Replay(self.path, metadata.sha(self.path.read_bytes()))

    def test_public_api_projection_does_not_hide_oversize_or_private_repository(self):
        url = metadata.API + metadata.OWNERS[0] + '/' + metadata.PACKAGE
        with self.assertRaises(metadata.SnapshotViolation):
            metadata.public_api_body(url, b' ' * (128 * 1024 + 1))
        with self.assertRaises(metadata.SnapshotViolation):
            metadata.public_api_body(url, metadata.encode({'private': True}))

    def test_live_refusal_is_not_recorded_as_success(self):
        def denied(request, *, timeout):
            raise HTTPError(request.full_url, 403, 'fixture', Message(), io.BytesIO())

        with patch.dict(os.environ, {'GH_TOKEN': 'host-only-fixture-token', 'GITHUB_TOKEN': ''}), \
                patch.object(metadata, 'build_opener') as builder:
            builder.return_value.open = denied
            with self.assertRaisesRegex(metadata.SnapshotViolation, 'HTTP 403'):
                metadata.acquire(self.path)
        self.assertFalse(self.path.exists())


if __name__ == '__main__':
    unittest.main()
