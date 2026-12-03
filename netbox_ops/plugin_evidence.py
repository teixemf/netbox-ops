"""Shared bounded HTTPS transport for advisory reads from fixed origins."""
from __future__ import annotations

import json
from concurrent.futures import CancelledError
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request

from .plugin_compatibility import PYPI_API, _PACKAGE, _release_key
from .plugin_inventory import normalize_name


class EvidenceLimit(Exception):
    """A fixed, safe reason for incomplete or unsupported evidence."""


class BoundedReader:
    def __init__(self, opener, cancelled, clock, *, requests, byte_limit, response_limit, window, timeout):
        self.open = opener
        self.cancelled = cancelled
        self.clock = clock
        self.deadline = clock() + window
        self.requests = requests
        self.bytes = byte_limit
        self.response_limit = response_limit
        self.timeout = timeout

    def remaining_time(self):
        if self.cancelled is not None and self.cancelled():
            raise CancelledError
        return self.deadline - self.clock()

    def checkpoint(self):
        if self.remaining_time() <= 0:
            raise EvidenceLimit('budget')

    def read(self, url, *, limit=None, size=None, missing_ok=False, accept='application/octet-stream'):
        remaining = self.remaining_time()
        if self.requests <= 0 or self.bytes <= 0 or remaining <= 0:
            raise EvidenceLimit('budget')
        limit = min(self.response_limit if limit is None else limit, self.response_limit, self.bytes)
        if size is not None and size > limit:
            raise EvidenceLimit('size')
        self.requests -= 1
        data = bytearray()
        request = Request(url, headers={'Accept': accept, 'User-Agent': 'netbox-ops-upgrade-path'})
        try:
            with self.open(request, timeout=min(self.timeout, remaining)) as response:
                if response.geturl() != url:
                    raise EvidenceLimit('identity')
                length = response.headers.get('Content-Length')
                expected = int(length) if length is not None else size
                if expected is not None and not 0 <= expected <= limit:
                    raise EvidenceLimit('size')
                if size is not None and expected != size:
                    raise EvidenceLimit('incomplete')
                while True:
                    self.checkpoint()
                    chunk = response.read1(min(8192, limit + 1 - len(data)))
                    self.bytes -= len(chunk)
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > limit:
                        raise EvidenceLimit('size')
                if expected is not None and len(data) != expected:
                    raise EvidenceLimit('incomplete')
            self.checkpoint()
            return data
        except HTTPError as exc:
            exc.close()
            if missing_ok and exc.code == 404:
                return None
            raise EvidenceLimit('unavailable') from exc
        except (URLError, OSError, HTTPException) as exc:
            raise EvidenceLimit('unavailable') from exc
        except (ValueError, RecursionError) as exc:
            raise EvidenceLimit('malformed') from exc

    def json(self, url, *, limit=None, missing_ok=False):
        data = self.read(url, limit=limit, missing_ok=missing_ok, accept='application/json')
        if data is None:
            return None
        try:
            return json.loads(data.decode('utf-8'))
        except (ValueError, RecursionError) as exc:
            raise EvidenceLimit('malformed') from exc


def exact_release(reader, package, version, metadata, *, limit=96 * 1024):
    if _PACKAGE.fullmatch(package) is None or _release_key(version) is None:
        raise EvidenceLimit('identity')
    key = package, version
    data = metadata.get(key)
    if data is None:
        data = reader.json(f'{PYPI_API}/{package}/{version}/json', limit=limit)
    info = data.get('info') if isinstance(data, dict) else None
    if (not isinstance(info, dict) or not isinstance(info.get('name'), str)
            or normalize_name(info['name']) != package or info.get('version') != version
            or not isinstance(data.get('urls'), list) or not data['urls']):
        raise EvidenceLimit('identity')
    metadata[key] = data
    return data
