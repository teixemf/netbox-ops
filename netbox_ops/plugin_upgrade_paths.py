"""Read-only documentary evidence for an exact configured plugin transition."""
from __future__ import annotations

import json
import re
from collections import OrderedDict
from concurrent.futures import CancelledError
from dataclasses import dataclass
from enum import StrEnum
from http.client import HTTPException
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from .plugin_compatibility import (
    PYPI_API, _NoReleaseRedirect, _PACKAGE, _github_source_repo, _release_key,
)
from .plugin_inventory import PluginInventory, normalize_name, resolve_plugin_package

_MAX_REQUESTS = 6
_MAX_RESPONSE = 96 * 1024
_MAX_BYTES = 384 * 1024
_TIMEOUT = 3
_WINDOW = 9
_RELEASE_PAGE = 8
_CACHE_SIZE = 24
_CACHE_SECONDS = 300
_SIGNAL = re.compile(
    r'\b(?:before upgrading|upgrade (?:to|first|before)|intermediate release|'
    r'breaking changes?|data migration|manual migration|migration (?:error|failed))\b', re.I,
)
_DNS_REPO = 'https://github.com/sys4/netbox-plugin-dns'
_IPFABRIC_REPO = 'https://gitlab.com/ip-fabric/integrations/ipfabric-netbox'
_REVIEWED = '2026-12-03'


class PathKind(StrEnum):
    DIRECT = 'direct'
    REQUIRED = 'required'
    RECOMMENDED = 'recommended'
    CONDITIONAL = 'conditional'
    KNOWN_RISK = 'known_risk'
    REVIEW = 'review'
    NO_SIGNAL = 'no_signal'
    UNKNOWN = 'unknown'


class Coverage(StrEnum):
    REVIEWED = 'reviewed'
    INSPECTED = 'inspected'
    PARTIAL = 'partial'
    UNKNOWN = 'unknown'
    CONFLICT = 'conflict'


@dataclass(frozen=True)
class Transition:
    package: str
    modules: tuple[str, ...]
    installed: str
    target: str
    current_core: str
    target_core: str
    current_python: str
    target_python: str


@dataclass(frozen=True)
class PathSource:
    url: str
    ref: str
    reviewed: str | None = None


@dataclass(frozen=True)
class VersionRange:
    minimum: str | None = None  # inclusive
    maximum: str | None = None  # exclusive
    exact: str | None = None

    def includes(self, value: str) -> bool:
        key = _release_key(value)
        if key is None:
            return False
        if self.exact is not None:
            return key == _release_key(self.exact)
        return ((self.minimum is None or key >= _release_key(self.minimum))
                and (self.maximum is None or key < _release_key(self.maximum)))

    def __str__(self):
        if self.exact is not None:
            return self.exact
        return ', '.join(part for part in (f'≥{self.minimum}' if self.minimum else '',
                                           f'<{self.maximum}' if self.maximum else '') if part)


@dataclass(frozen=True)
class VersionScope:
    installed: VersionRange | None = None
    target: VersionRange | None = None
    current_core: VersionRange | None = None
    target_core: VersionRange | None = None
    or_unchanged_plugin: bool = False

    def applies(self, transition: Transition) -> bool:
        return ((self.installed is None or self.installed.includes(transition.installed))
                and (self.target is None or self.target.includes(transition.target)
                     or (self.or_unchanged_plugin and transition.installed == transition.target))
                and (self.current_core is None or self.current_core.includes(transition.current_core))
                and (self.target_core is None or self.target_core.includes(transition.target_core)))


_IPFABRIC_SCOPE = VersionScope(
    installed=VersionRange(maximum='4.0.1'), target=VersionRange('4.0.0', '5.0.0'),
    current_core=VersionRange('4.2.5', '4.3.0'), target_core=VersionRange('4.3.0'),
    or_unchanged_plugin=True,
)
_DNS_COUPLING_SCOPE = VersionScope(installed=VersionRange('1.0', '1.1'), target=VersionRange('1.1'))
_ACL_CORE_SCOPE = VersionScope(
    installed=VersionRange(maximum='2.1.0'), target=VersionRange(exact='2.1.0'),
    current_core=VersionRange('4.5', '4.7'), target_core=VersionRange('4.7', '4.8'),
)


@dataclass(frozen=True)
class PathFinding:
    kind: PathKind
    reason: str  # Translation key for application-owned text.
    action: str
    sources: tuple[PathSource, ...] = ()
    condition: str | None = None
    scope: VersionScope | None = None


@dataclass(frozen=True)
class PathAdvisory:
    transition: Transition
    findings: tuple[PathFinding, ...]
    coverage: Coverage
    limitation: str
    inspected: tuple[PathSource, ...] = ()


def _reviewed_paths(transition):
    t = transition
    if not all(_release_key(v) is not None for v in (t.installed, t.target, t.current_core, t.target_core)):
        return ()
    findings = []
    if t.package == 'ipfabric-netbox' and 'ipfabric_netbox' in t.modules and _IPFABRIC_SCOPE.applies(t):
        path = 'docs/User_Guide/installation.md'
        guide_commit = 'a5d0b4a67a54503c2a7d462335f8a163b2e6bbcd'
        tag_commit = 'ab553e486c85cb7937d53b712a0d69edd0f2f122'
        findings.append(PathFinding(PathKind.RECOMMENDED, 'ipfabric', 'ipfabric',
                                    (PathSource(f'{_IPFABRIC_REPO}/-/blob/{guide_commit}/{path}',
                                                guide_commit, _REVIEWED),
                                     PathSource(f'{_IPFABRIC_REPO}/-/blob/{tag_commit}/{path}',
                                                'v4.0.1', _REVIEWED)), 'ipfabric', _IPFABRIC_SCOPE))
    if t.package == 'netbox-plugin-dns' and 'netbox_dns' in t.modules:
        fixed = {'1.5.12': '1.5.14', '1.6.0': '1.6.1', '1.7.0': '1.7.2'}
        if t.installed != t.target and (fix := fixed.get(t.target)):
            findings.append(PathFinding(PathKind.KNOWN_RISK, 'dns_ptr', 'dns_ptr',
                                        (PathSource(f'{_DNS_REPO}/releases/tag/{fix}', fix, _REVIEWED),),
                                        scope=VersionScope(target=VersionRange(exact=t.target))))
        if _DNS_COUPLING_SCOPE.applies(t):
            findings.append(PathFinding(PathKind.CONDITIONAL, 'dns_coupling', 'dns_coupling',
                                        (PathSource(f'{_DNS_REPO}/releases/tag/1.1.0', '1.1.0', _REVIEWED),
                                         PathSource(f'{_DNS_REPO}/blob/e1c0fc2062241d25fa0bbdc877a20eb109618aef/'
                                                    'docs/using_netbox_dns.md#migration-from-ipam-coupling',
                                                    '1.1.5', _REVIEWED)),
                                        'dns_coupling', _DNS_COUPLING_SCOPE))
    if t.package == 'netbox-acls' and 'netbox_acls' in t.modules and _ACL_CORE_SCOPE.applies(t):
        findings.append(PathFinding(PathKind.REQUIRED, 'acl_core', 'acl_core',
                                    (PathSource('https://github.com/netbox-community/netbox-acls/releases/tag/2.1.0',
                                                '2.1.0', _REVIEWED),), 'acl_core', _ACL_CORE_SCOPE))
    return tuple(findings)


class _CoverageLimit(Exception):
    pass


class _Reader:
    """One assessment budget shared by every affected component."""

    def __init__(self, opener, cancelled, clock):
        self.open = opener
        self.cancelled = cancelled
        self.clock = clock
        self.deadline = clock() + _WINDOW
        self.requests = _MAX_REQUESTS
        self.bytes = _MAX_BYTES

    def remaining_time(self):
        if self.cancelled is not None and self.cancelled():
            raise CancelledError
        return self.deadline - self.clock()

    def json(self, url, *, missing_ok=False):
        remaining = self.remaining_time()
        if self.requests <= 0 or self.bytes <= 0 or remaining <= 0:
            raise _CoverageLimit('budget')
        self.requests -= 1
        limit = min(_MAX_RESPONSE, self.bytes)
        data = bytearray()
        request = Request(url, headers={'Accept': 'application/json',
                                        'User-Agent': 'netbox-ops-upgrade-path'})
        try:
            with self.open(request, timeout=min(_TIMEOUT, remaining)) as response:
                if response.geturl() != url:
                    raise _CoverageLimit('identity')
                length = response.headers.get('Content-Length')
                expected = int(length) if length is not None else None
                if expected is not None and not 0 <= expected <= limit:
                    raise _CoverageLimit('size')
                while True:
                    if self.remaining_time() <= 0:
                        raise _CoverageLimit('budget')
                    chunk = response.read1(min(8192, limit + 1 - len(data)))
                    self.bytes -= len(chunk)
                    if not chunk:
                        break
                    data.extend(chunk)
                    if len(data) > limit:
                        raise _CoverageLimit('size')
                if expected is not None and len(data) != expected:
                    raise _CoverageLimit('incomplete')
            return json.loads(data.decode('utf-8'))
        except HTTPError as exc:
            exc.close()
            if missing_ok and exc.code == 404:
                return None
            raise _CoverageLimit('unavailable') from exc
        except (URLError, OSError, HTTPException) as exc:
            raise _CoverageLimit('unavailable') from exc
        except (ValueError, RecursionError) as exc:
            raise _CoverageLimit('malformed') from exc


def _release_repo(reader, package, version, metadata):
    key = (package, version)
    data = metadata[key] if key in metadata else reader.json(f'{PYPI_API}/{package}/{version}/json')
    info = data.get('info') if isinstance(data, dict) else None
    if (not isinstance(info, dict) or not isinstance(info.get('name'), str)
            or normalize_name(info['name']) != package or info.get('version') != version
            or not isinstance(data.get('urls'), list) or not data['urls']):
        raise _CoverageLimit('identity')
    repo = _github_source_repo(data)
    if repo is None:
        return None
    repo = tuple(part.lower() for part in repo)
    # The DNS project moved from its maintainer account to the sys4 organization.
    if package == 'netbox-plugin-dns' and repo == ('peteeckel', 'netbox-plugin-dns'):
        return 'sys4', 'netbox-plugin-dns'
    # Publisher-listed URLs to shared, differently named codebases need an
    # audited mapping before general release text can qualify as evidence.
    return repo if normalize_name(repo[1]) == package else None


def _exact_note(reader, repo, version):
    """Check both conventional exact release tags when the first page omits it."""
    matches = []
    for tag in (version, f'v{version}'):
        record = reader.json(f'https://api.github.com/repos/{repo}/releases/tags/{tag}', missing_ok=True)
        if record is None:
            continue
        if not isinstance(record, dict) or record.get('tag_name') != tag:
            raise _CoverageLimit('identity')
        if not (record.get('draft') or record.get('prerelease')):
            matches.append(record)
    if len(matches) > 1:
        raise _CoverageLimit('conflict')
    return matches[0] if matches else None


def _release_notes(reader, t, metadata):
    target = _release_repo(reader, t.package, t.target, metadata)
    if target is None:
        raise _CoverageLimit('identity')
    installed = _release_repo(reader, t.package, t.installed, metadata)
    if installed is None:
        raise _CoverageLimit('identity')
    if target != installed:
        raise _CoverageLimit('conflict')
    repo = '/'.join(target)
    data = reader.json(f'https://api.github.com/repos/{repo}/releases?per_page={_RELEASE_PAGE}')
    if not isinstance(data, list) or len(data) > _RELEASE_PAGE:
        raise _CoverageLimit('malformed')
    lower, upper = _release_key(t.installed), _release_key(t.target)
    if any(not isinstance(item, dict) or not isinstance(item.get('tag_name'), str) for item in data):
        raise _CoverageLimit('malformed')
    listed = any(_release_key(item['tag_name'].removeprefix('v')) == upper
                 and not (item.get('draft') or item.get('prerelease')) for item in data)
    omitted = not listed
    lookup_limit = None
    if omitted:
        try:
            if exact := _exact_note(reader, repo, t.target):
                data = [*data, exact]
        except _CoverageLimit as exc:
            if exc.args[0] in ('identity', 'conflict'):
                raise
            lookup_limit = exc.args[0]
    versions = set()
    inspected, signals = [], []
    missing_body = False
    for release in data:
        tag = release['tag_name']
        key = _release_key(tag.removeprefix('v'))
        if release.get('draft') or release.get('prerelease') or key is None or not lower < key <= upper:
            continue
        if key in versions:
            raise _CoverageLimit('conflict')
        versions.add(key)
        body = release.get('body')
        if not isinstance(body, str) or not body.strip():
            missing_body = True
            continue
        source = PathSource(f'https://github.com/{repo}/releases/tag/{tag}', tag)
        inspected.append(source)
        if _SIGNAL.search(body):
            signals.append(source)
    coverage, reason = Coverage.INSPECTED, 'inspected'
    if missing_body or upper not in versions or lookup_limit:
        coverage, reason = Coverage.PARTIAL if inspected else Coverage.UNKNOWN, lookup_limit or 'incomplete'
    elif omitted or len(data) == _RELEASE_PAGE:
        coverage, reason = Coverage.PARTIAL, 'page'
    findings = ()
    if signals:
        findings = (PathFinding(PathKind.REVIEW, 'review', 'review', tuple(signals)),)
    elif inspected:
        findings = (PathFinding(PathKind.NO_SIGNAL, 'no_signal', 'review'),)
    return findings, coverage, reason, tuple(inspected)


class PluginPathReview:
    """Bounded, per-inventory cache used only by read-only review entry points."""

    def __init__(self, inventory: PluginInventory | None, *, opener=None, clock=monotonic):
        self._modules = {}
        if inventory is not None:
            for module in inventory.enabled or ():
                package = resolve_plugin_package(inventory.packages, module)
                if package is not None:
                    self._modules.setdefault(normalize_name(package.name), []).append(module)
        self._open = opener or build_opener(_NoReleaseRedirect()).open
        self._clock = clock
        self._cache = OrderedDict()

    def assess(self, current_core, target_core, python, current, selected, *, target_python=None, cancelled=None, metadata=None):
        metadata = {} if metadata is None else metadata
        reader = _Reader(self._open, cancelled, self._clock)
        result = []
        for name, target in selected:
            reader.remaining_time()
            installed = current.get(name)
            modules = self._modules.get(name)
            if not modules or not isinstance(installed, str) or not isinstance(target, str):
                continue
            transition = Transition(name, tuple(sorted(set(modules))), installed, target,
                                    current_core, target_core, python, target_python or python)
            reviewed = _reviewed_paths(transition)
            if installed == target and not reviewed:
                continue
            if installed == target:
                result.append(PathAdvisory(transition, reviewed, Coverage.REVIEWED, 'core_only'))
                continue
            cached = self._cache.get(transition)
            if cached is not None and self._clock() - cached[0] < _CACHE_SECONDS:
                self._cache.move_to_end(transition)
                result.append(cached[1])
                continue
            try:
                if (_PACKAGE.fullmatch(name) is None or _release_key(installed) is None
                        or _release_key(target) is None or _release_key(installed) >= _release_key(target)):
                    raise _CoverageLimit('identity')
                findings, coverage, limitation, inspected = _release_notes(reader, transition, metadata)
            except _CoverageLimit as exc:
                limitation = exc.args[0]
                coverage = Coverage.CONFLICT if limitation == 'conflict' else Coverage.UNKNOWN
                findings, inspected = (), ()
            reader.remaining_time()
            if reviewed:
                findings = tuple(finding for finding in findings if finding.kind != PathKind.NO_SIGNAL)
            all_findings = (*reviewed, *findings) or (PathFinding(PathKind.UNKNOWN, 'unknown', 'review'),)
            advisory = PathAdvisory(transition, all_findings, coverage, limitation, inspected)
            if coverage in (Coverage.INSPECTED, Coverage.PARTIAL):
                self._cache[transition] = self._clock(), advisory
                self._cache.move_to_end(transition)
                if len(self._cache) > _CACHE_SIZE:
                    self._cache.popitem(last=False)
            result.append(advisory)
        return tuple(result)


def path_heading(advisory, t):
    return t('plugin_path_heading', status=t('plugin_path_kind_' + advisory.findings[0].kind))


def path_lines(advisory, t, *, details=True):
    context = advisory.transition
    result = [t('plugin_path_summary', name=context.package, installed=context.installed,
                target=context.target, heading=path_heading(advisory, t)),
              t('plugin_path_coverage', coverage=t('plugin_path_coverage_' + advisory.coverage),
                reason=t('plugin_path_limit_' + advisory.limitation))]
    if details:
        result.append(t('plugin_path_context', modules=', '.join(context.modules), current=context.current_core,
                        target=context.target_core, current_python=context.current_python,
                        target_python=context.target_python))
    for finding in advisory.findings:
        result.append(t('plugin_path_finding', kind=t('plugin_path_kind_' + finding.kind),
                        reason=t('plugin_path_reason_' + finding.reason)))
        if finding.condition:
            result.append(t('plugin_path_condition', condition=t('plugin_path_when_' + finding.condition)))
        if details and (scope := finding.scope):
            target = scope.target or '–'
            if scope.or_unchanged_plugin and context.installed == context.target:
                target = t('upgrade_unchanged')
            result.append(t('plugin_path_ranges', installed=scope.installed or '–', target=target,
                            current_core=scope.current_core or '–', target_core=scope.target_core or '–'))
        result.append(t('plugin_path_next', action=t('plugin_path_action_' + finding.action)))
        for source in finding.sources:
            result.append(t('plugin_path_source', url=source.url, ref=source.ref,
                            strength=t('plugin_path_source_reviewed', date=source.reviewed)
                            if source.reviewed else t('plugin_path_source_signal')))
    if details and advisory.inspected:
        result.append(t('plugin_path_inspected'))
        result.extend(source.url for source in advisory.inspected)
    return result
