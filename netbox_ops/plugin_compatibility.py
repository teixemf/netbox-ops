"""Read-only NetBox plugin compatibility evidence and optional pip preflight.

PyPI metadata is evidence, not a guarantee that a NetBox plugin loads. Unknown
or unparsed declarations never become proof of incompatibility. Catalog ranges
are advisory; a confirmed Python or package dependency conflict is blocking.
"""
from __future__ import annotations

import ast
import gzip
import hashlib
import io
import json
import os
import re
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
import zlib
from urllib.error import HTTPError, URLError
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Sequence
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, Request, build_opener, urlopen

from .migration_environment import (
    CREDENTIAL_NAMES, isolated_dependency_environment, trusted_discovery_executable,
)
from .upgrade_messages import UpgradeMessage
from .plugin_inventory import normalize_name
from .upgrade_discovery import reviewed_python_range
from .upgrade_process import ManagedOutputError, run_managed

PYPI_API = 'https://pypi.org/pypi'
PYPI_INDEX = 'https://pypi.org/simple'
_MAX_JSON_BYTES = 3 * 1024 * 1024
_PACKAGE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')
# Accept only unambiguous numeric stable releases; exotic versions need review.
_STABLE = re.compile(r'^(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){0,4}(?:\.post\d+)?$')
_TARGET = re.compile(r'^v?\d+\.\d+\.\d+$')
_SPEC = re.compile(r'\s*(<=|>=|==|!=|~=|<|>)\s*(\d+(?:\.\d+){0,4}(?:\.\*)?)\s*')
_DIST = re.compile(r'^\s*([A-Za-z0-9_.-]+)\s*(?:\(([^)]*)\)|([^;]*?))?\s*(?:;\s*(.*))?$')
_PIN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}(?:\[[A-Za-z0-9_.-]+(?:,[A-Za-z0-9_.-]+)*\])?==\d+[A-Za-z0-9.+_-]*$')


class CompatibilityError(Exception):
    """Invalid input, not a confirmed compatibility conflict."""


@dataclass(frozen=True)
class ReleaseChoice:
    version: str
    requires_python: str | None
    status: str  # ok, blocked, unknown


@dataclass(frozen=True)
class ReleaseCatalog:
    package: str
    stable: tuple[ReleaseChoice, ...]
    latest: str | None
    warnings: tuple[str, ...]
    coverage_complete: bool = True


@dataclass(frozen=True)
class CompatibilityDeclaration:
    """A curated claim from a plugin release's own documentation or a catalog.

    Documents must identify the *selected plugin release*. A default-branch
    compatibility matrix is usable only for an unambiguous exact release row.
    """
    source: str
    min_netbox: str | None = None
    max_netbox: str | None = None
    advisory: bool = False
    enforced: bool = False  # Only verified PluginConfig runtime gates.
    runtime_gate: CompatibilityDeclaration | None = None


@dataclass(frozen=True)
class PluginReview:
    package: str
    selected_version: str | None
    releases: ReleaseCatalog | None
    stages: tuple[PluginCompatibility, ...]
    warnings: tuple[str, ...]
    release_status: str = 'unknown'  # verified, unavailable, unknown


@dataclass(frozen=True)
class DependencyPreflight:
    status: str  # passed, blocked, unknown, not-run
    detail: str
    checked_core: bool = False
    packages: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class CompatibilityEvidence:
    source: str
    detail: str
    status: str  # supports, blocks, warns, unknown


@dataclass(frozen=True)
class PluginCompatibility:
    package: str
    version: str
    netbox_version: str
    python_version: str
    status: str  # compatible, uncertain, blocked
    evidence: tuple[CompatibilityEvidence, ...]
    alternatives: tuple[str, ...]
    # Preliminary evidence never authorizes execution; status still requires core-aware preflight.
    preliminary_status: str = 'unchecked'  # supported, warning, conflict, unchecked
    python_requirements: PythonRequirements | None = field(default=None, compare=False, repr=False)

    @property
    def requires_strong_confirmation(self) -> bool:
        return self.status == 'uncertain'

    @property
    def can_continue(self) -> bool:
        return self.status != 'blocked'


def _validate_package(value: str) -> str:
    if not isinstance(value, str) or not _PACKAGE.fullmatch(value):
        raise CompatibilityError('Invalid Python distribution name')
    return value


def _release_key(version: str) -> tuple[tuple[int, ...], int] | None:
    if not isinstance(version, str) or len(version) > 128 or not _STABLE.fullmatch(version):
        return None
    before, _, post = version.partition('.post')
    parts = [int(item) for item in before.split('.')]
    return tuple((parts + [0] * (5 - len(parts)))[:5]), int(post) if post else -1


def _number_version(version: str) -> tuple[int, ...] | None:
    if not isinstance(version, str) or len(version) > 128 or not re.fullmatch(r'\d+(?:\.\d+){0,4}', version):
        return None
    values = [int(p) for p in version.split('.')]
    return tuple((values + [0] * (5 - len(values)))[:5])


def _parse_specifiers(specifiers: str | None):
    if not isinstance(specifiers, str) or len(specifiers) > 1024 or not specifiers.strip():
        return None
    parsed = []
    for clause in specifiers.split(','):
        match = _SPEC.fullmatch(clause)
        if not match:
            return None
        op, bound = match.groups()
        if bound.endswith('.*'):
            if op not in ('==', '!='):
                return None
            prefix = tuple(int(x) for x in bound[:-2].split('.'))
            parsed.append((op, prefix, True, bound))
        else:
            parts = _number_version(bound)
            if parts is None:
                return None
            if op == '~=' and '.' not in bound:
                return None
            parsed.append((op, parts, False, bound))
    return tuple(parsed)


def _matches_specifiers(parsed, actual_parts) -> bool | None:
    if parsed is None or actual_parts is None:
        return None
    for op, bound, wildcard, raw_bound in parsed:
        if wildcard:
            matches = actual_parts[:len(bound)] == bound
            okay = matches if op == '==' else not matches
        elif op == '~=':
            lower = bound
            # ~=4.5 => >=4.5,<5 ; ~=4.5.2 => >=4.5.2,<4.6
            # The original segment count is needed to calculate the exclusive upper bound.
            segments = [int(x) for x in str(raw_bound).split('.')]
            upper = segments[:-1]
            upper[-1] += 1
            upper = tuple((upper + [0] * (5 - len(upper)))[:5])
            okay = actual_parts >= lower and actual_parts < upper
        else:
            okay = {
                '==': actual_parts == bound, '!=': actual_parts != bound,
                '<': actual_parts < bound, '>': actual_parts > bound,
                '<=': actual_parts <= bound, '>=': actual_parts >= bound,
            }[op]
        if not okay:
            return False
    return True


def _check_specifiers(specifiers: str | None, actual: str) -> bool | None:
    """Conservative subset of PEP 440; unsupported clauses return unknown."""
    return _matches_specifiers(_parse_specifiers(specifiers), _number_version(actual))


def fetch_pypi_json(package: str, version: str | None = None,
                    *, opener: Callable = urlopen) -> dict:
    """Fetch only bounded JSON from a fixed PyPI hostname; never fetch wheels."""
    package = _validate_package(package)
    if version is not None and not _STABLE.fullmatch(version):
        raise CompatibilityError('Invalid stable release identifier')
    endpoint = f'{PYPI_API}/{quote(package, safe="")}'
    if version is not None:
        endpoint += '/' + quote(version, safe='')
    request = Request(endpoint + '/json', headers={'Accept': 'application/json',
                                                      'User-Agent': 'netbox-ops-upgrade-check'})
    with opener(request, timeout=8) as response:
        raw = response.read(_MAX_JSON_BYTES + 1)
    if len(raw) > _MAX_JSON_BYTES:
        raise CompatibilityError('PyPI response exceeded size limit')
    try:
        result = json.loads(raw)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise CompatibilityError('Invalid PyPI JSON metadata') from exc
    if not isinstance(result, dict):
        raise CompatibilityError('Invalid PyPI JSON object')
    return result


def _published_files(files: object) -> list[dict]:
    if not isinstance(files, list):
        return []
    return [entry for entry in files if isinstance(entry, dict)
            and not entry.get('yanked') and entry.get('packagetype') in ('bdist_wheel', 'sdist')]


def discover_stable_releases(package: str, project: dict, python_version: str) -> ReleaseCatalog:
    """Use non-yanked published files; never treat a beta as the latest stable."""
    package = _validate_package(package)
    releases = project.get('releases')
    if not isinstance(releases, dict):
        raise CompatibilityError('PyPI release listing unavailable')
    output: list[ReleaseChoice] = []
    skipped = 0
    complete = True
    published_keys = set()
    for version, files in releases.items():
        if not isinstance(version, str):
            complete = False
            continue
        key = _release_key(version)
        if key is None:
            # Only clearly classified prereleases can be excluded from coverage.
            if not re.fullmatch(r'[0-9]+(?:\.[0-9]+)*(?:a|b|rc|\.dev)[0-9]+', version, re.IGNORECASE):
                complete = False
            if not any(marker in version.lower() for marker in ('a', 'b', 'rc', 'dev')):
                skipped += 1
            continue
        if not isinstance(files, list):
            skipped += 1
            continue
        if any(not isinstance(file, dict) or file.get('packagetype') not in ('bdist_wheel', 'sdist')
               or type(file.get('yanked', False)) is not bool for file in files):
            complete = False
        published = _published_files(files)
        if not published:
            continue
        if key in published_keys:
            complete = False
        published_keys.add(key)
        python_checks = [_check_specifiers(entry.get('requires_python'), python_version)
                         for entry in published]
        if True in python_checks:
            status = 'ok'
        elif python_checks and all(check is False for check in python_checks):
            status = 'blocked'
        else:
            status = 'unknown'
        output.append(ReleaseChoice(version, next((entry.get('requires_python')
                                                   for entry in published if entry.get('requires_python')), None), status))
    output.sort(key=lambda release: _release_key(release.version), reverse=True)
    warnings = []
    if skipped:
        warnings.append(UpgradeMessage(
            'Some release identifiers could not be classified; verify the latest stable release',
            'catalogue_identifiers'))
    if not output:
        warnings.append(UpgradeMessage('No published non-yanked stable PyPI release found', 'catalogue_no_stable'))
    return ReleaseCatalog(package, tuple(output), output[0].version if output else None,
                          tuple(warnings), complete and not warnings)


def _netbox_requirements(requires_dist: object, target: str) -> tuple[list[CompatibilityEvidence], bool]:
    evidence: list[CompatibilityEvidence] = []
    supported = False
    if requires_dist is None:
        return evidence, False
    if not isinstance(requires_dist, list):
        return [CompatibilityEvidence('PyPI Requires-Dist', UpgradeMessage('Malformed dependency metadata', 'dependency_malformed'), 'unknown')], False
    for requirement in requires_dist:
        if not isinstance(requirement, str):
            continue
        match = _DIST.fullmatch(requirement)
        if match is None or normalize_name(match.group(1)) != 'netbox':
            continue
        spec = (match.group(2) or match.group(3) or '').strip()
        if match.group(4):
            evidence.append(CompatibilityEvidence('PyPI Requires-Dist',
                             UpgradeMessage(
                                 'Conditional NetBox dependency requires marker evaluation',
                                 'dependency_conditional'), 'unknown'))
            continue
        check = _check_specifiers(spec, target)
        if check is True:
            supported = True
            evidence.append(CompatibilityEvidence('PyPI Requires-Dist',
                             UpgradeMessage(
                                 'NetBox {target} satisfies declared dependency {spec}',
                                 'dependency_satisfies', target=target, spec=spec), 'supports'))
        elif check is False:
            evidence.append(CompatibilityEvidence('PyPI Requires-Dist',
                             UpgradeMessage(
                                 'NetBox {target} violates declared dependency {spec}',
                                 'dependency_conflicts', target=target, spec=spec), 'blocks'))
        else:
            evidence.append(CompatibilityEvidence('PyPI Requires-Dist',
                             UpgradeMessage('NetBox dependency cannot be evaluated safely', 'dependency_unknown'), 'unknown'))
    return evidence, supported


def _range_contains(value: str | None, version: tuple[int, ...], *, upper: bool) -> bool | None:
    if not value:
        return None
    value = value.removeprefix('v')
    wildcard = re.fullmatch(r'(\d+)\.(\d+)\.[x*]', value)
    if wildcard:
        bound = int(wildcard.group(1)), int(wildcard.group(2))
        return version[:2] <= bound if upper else version[:2] >= bound
    bound = _number_version(value)
    if bound is None:
        raise ValueError('Unreviewed declared NetBox version range')
    return version <= bound if upper else version >= bound


@dataclass(frozen=True)
class PythonRequirements:
    """An exact release constraint AND one of its eligible distribution files.

    A file without its own declaration inherits the release constraint. When
    neither declares Python, the reviewed NetBox minimum is usable only with
    matching release identity and independently confirmed NetBox support.
    """
    release: str | None
    files: tuple[str | None, ...] | None
    fallback: bool
    identity_verified: bool
    files_verified: bool

    @property
    def specifiers(self) -> set[str]:
        return {value for value in (self.release, *(self.files or ())) if value is not None}

    def check(self, matches, *, preliminary=False) -> bool | None:
        release = matches(self.release)
        if release is False and (not preliminary or self.identity_verified):
            return False
        if preliminary and not (self.identity_verified and self.files_verified):
            return None
        if self.files is None:
            return release
        if not self.files:
            return None
        possible = [matches(value) if value is not None else release for value in self.files]
        if all(value is False for value in possible):
            return False
        if release is None and self.release is not None:
            return None
        return True if True in possible else None


@dataclass(frozen=True)
class PythonFeasibility:
    status: str  # installed, alternative, disjoint, unknown, limit, unreviewed
    witness: str | None = None


def assess_python_feasibility(netbox_version: str, installed: str,
                              requirements: Sequence[PythonRequirements | None]) -> PythonFeasibility:
    """Test stable Python triplets at boundaries of the reviewed constraints.

    Between consecutive patch boundaries each numeric specifier has constant
    truth. Check the boundary and its neighbors to cover both open intervals
    and exact exclusions, regardless of how large a patch number is.
    """
    bounds = reviewed_python_range(netbox_version)
    if bounds is None or bounds[0][0] != bounds[1][0]:
        return PythonFeasibility('unreviewed')
    minimum, maximum = bounds
    if len(requirements) > 64:
        return PythonFeasibility('limit')
    specs = set()
    for requirement in requirements:
        if requirement is not None:
            specs.update(requirement.specifiers)
        if len(specs) > 64:
            return PythonFeasibility('limit')

    parsed = {spec: _parse_specifiers(spec) for spec in specs}
    complete = tuple(item is not None and all(parsed[spec] is not None for spec in item.specifiers)
                     for item in requirements)

    def check(actual):
        matches = {spec: _matches_specifiers(clauses, actual) for spec, clauses in parsed.items()}
        uncertain = False
        for requirement, valid in zip(requirements, complete):
            result = requirement.check(matches.get, preliminary=True) if requirement is not None else None
            if result is False:
                return False
            uncertain |= not valid or result is not True
        return None if uncertain else True

    actual = _number_version(installed)
    in_range = actual is not None and minimum <= actual[:2] <= maximum
    actual_outcome = check(actual) if in_range else False
    if actual_outcome is True:
        return PythonFeasibility('installed', installed)
    patches = {0, 1}
    for clauses in parsed.values():
        for _, _, _, raw_bound in clauses or ():
            parts = raw_bound.removesuffix('.*').split('.')
            if len(parts) >= 3:
                patch = int(parts[2])
                patches.update((max(0, patch - 1), patch, patch + 1))
            if len(patches) > 256:
                return PythonFeasibility('limit')
    work_per_candidate = (sum(len(clauses or ()) for clauses in parsed.values())
                          + sum(1 + len(item.files or ()) if item else 1 for item in requirements))
    if len(patches) * (maximum[1] - minimum[1] + 1) * work_per_candidate > 8192:
        return PythonFeasibility('limit')
    unknown = False
    for minor in range(minimum[1], maximum[1] + 1):
        for patch in sorted(patches):
            result = check((minimum[0], minor, patch, 0, 0))
            if result is True:
                if actual is None or actual_outcome is None:
                    return PythonFeasibility('unknown')
                return PythonFeasibility('alternative', f'{minimum[0]}.{minor}.{patch}')
            unknown |= result is None
    return PythonFeasibility('unknown' if unknown else 'disjoint')


def _python_requirements(requirement, files, netbox_version, *,
                         identity_matches, confirmed_netbox, files_complete):
    def normalized(value):
        if value is None or value == '':
            return None
        return value if isinstance(value, str) and len(value) <= 1024 else '?'

    release = normalized(requirement)
    file_specs = (tuple(dict.fromkeys(normalized(f.get('requires_python'))
                                     for f in files if isinstance(f, dict) and not f.get('yanked')))
                  if files is not None else None)
    bounds = reviewed_python_range(netbox_version)
    fallback = (release is None and not any(file_specs or ())
                and identity_matches and confirmed_netbox and bounds is not None)
    if fallback:
        release = '>=' + '.'.join(map(str, bounds[0]))
    return PythonRequirements(release, file_specs, fallback, identity_matches,
                              bool(file_specs) and files_complete and all(isinstance(item, dict) for item in files))


def _python_compatibility(requirements, netbox_version, python_version, *, potential):
    """Report one plugin's Python evidence, preserving exact interpreter checks."""
    source = 'PyPI Requires-Python'
    release = requirements.release
    # Retain exact interpreter rejection even without usable file metadata.
    if not potential and not requirements.fallback and _check_specifiers(release, python_version) is False:
        return CompatibilityEvidence(source, UpgradeMessage(
            'Python {python_version} violates release requirement {release}',
            'python_release_conflict', python_version=python_version, release=release), 'blocks')
    if requirements.files == ():
        return CompatibilityEvidence(source, UpgradeMessage('No eligible distribution files verified', 'python_files_unverified'), 'unknown')
    specs = requirements.specifiers
    if not specs:
        return CompatibilityEvidence(source, UpgradeMessage('Python requirement could not be established', 'python_requirement_unknown'), 'unknown')

    if not potential:
        matches = {value: _check_specifiers(value, python_version) for value in specs}
        actual = requirements.check(matches.get)
        if actual is False:
            return CompatibilityEvidence(source, UpgradeMessage(
                'Python {python_version} is rejected by all eligible distribution files',
                'python_files_conflict', python_version=python_version), 'blocks')
        if actual is True and all(value is not None for value in matches.values()):
            detail = (UpgradeMessage(
                'Python {python_version} meets the NetBox minimum (no plugin Python declaration)',
                'python_minimum', python_version=python_version)
                      if requirements.fallback else
                      UpgradeMessage(
                          'Python {python_version} satisfies the combined release/file requirements',
                          'python_combined', python_version=python_version))
            return CompatibilityEvidence(source, detail, 'supports')
        return CompatibilityEvidence(source, UpgradeMessage(
            'Python requirements are malformed or not fully verifiable',
            'python_malformed'), 'unknown')

    assessment = assess_python_feasibility(netbox_version, python_version, (requirements,))
    if assessment.status in ('installed', 'alternative'):
        detail = (UpgradeMessage(
            'Uses the reviewed NetBox Python minimum (no plugin Python declaration)',
            'python_reviewed_minimum') if requirements.fallback else
                  UpgradeMessage(
                      'Installed Python {python_version} satisfies the combined requirements',
                      'python_installed_satisfies', python_version=python_version) if assessment.status == 'installed' else
                  UpgradeMessage(
                      'A Python version in the reviewed NetBox range satisfies the release/file requirements',
                      'python_alternative'))
        return CompatibilityEvidence(source, detail, 'supports')
    if assessment.status == 'disjoint':
        return CompatibilityEvidence(source, UpgradeMessage(
            'No common Python version in the reviewed NetBox range satisfies the release/file requirements',
            'python_disjoint'), 'blocks')
    detail = {
        'unreviewed': UpgradeMessage('Target NetBox Python range is not reviewed', 'python_range_unreviewed'),
        'limit': UpgradeMessage('Python requirements exceed the evaluation limit', 'python_limit'),
        'unknown': UpgradeMessage(
            'Python requirements are not fully verifiable in the NetBox range',
            'python_range_unknown'),
    }[assessment.status]
    return CompatibilityEvidence(source, detail, 'unknown')


def assess_compatibility(package: str, version: str, netbox_version: str,
                         python_version: str, metadata: dict | None,
                         *, published_files: list[dict] | None = None,
                         declaration: CompatibilityDeclaration | None = None,
                         catalog: CompatibilityDeclaration | None = None,
                         preflight: DependencyPreflight | None = None,
                         alternatives: Sequence[str] = (),
                         potential_python: bool = False,
                         files_complete: bool = True) -> PluginCompatibility:
    """Block proven technical conflicts; require strong confirmation for unknowns."""
    _validate_package(package)
    if _release_key(version) is None or not _TARGET.fullmatch(netbox_version):
        raise CompatibilityError('Select an exact stable plugin and NetBox version')
    evidence: list[CompatibilityEvidence] = []
    confirmed_netbox = False
    identity_matches = False
    requirement = None
    netbox_evidence = False
    info = metadata.get('info') if isinstance(metadata, dict) else None
    if not isinstance(info, dict):
        evidence.append(CompatibilityEvidence('PyPI', UpgradeMessage('Release metadata unavailable', 'release_metadata_unavailable'), 'unknown'))
    else:
        actual_package = info.get('name', '')
        actual_version = info.get('version', '')
        if (not isinstance(actual_package, str) or not isinstance(actual_version, str)
                or normalize_name(actual_package) != normalize_name(package)
                or actual_version != version):
            evidence.append(CompatibilityEvidence('PyPI', UpgradeMessage('Metadata identity does not match selection', 'release_identity_mismatch'), 'unknown'))
        else:
            identity_matches = True
            requirement = info.get('requires_python')
            dependency_evidence, supported = _netbox_requirements(info.get('requires_dist'),
                                                                  netbox_version.removeprefix('v'))
            evidence.extend(dependency_evidence)
            confirmed_netbox = supported
            netbox_evidence = bool(dependency_evidence)
    unbounded = UpgradeMessage('unbounded', 'range_unbounded')
    catalogue_label = UpgradeMessage('NetBox Labs plugin catalog', 'plugin_catalogue_source')
    ambiguous = UpgradeMessage('Ambiguous compatibility range', 'range_ambiguous')
    declarations = (
        (UpgradeMessage('Plugin release documentation', 'plugin_docs_source'), declaration),
        (UpgradeMessage('PluginConfig runtime gate', 'plugin_runtime_source'),
         declaration.runtime_gate if declaration else None),
        (catalogue_label, catalog),
    )
    for label, item in declarations:
        if item is None:
            continue
        netbox_evidence = True
        if not item.source.startswith('https://'):
            evidence.append(CompatibilityEvidence(
                label, UpgradeMessage('Unverified source', 'source_unknown'), 'unknown'))
            continue
        actual = _number_version(netbox_version.removeprefix('v'))
        if not (item.min_netbox or item.max_netbox):
            evidence.append(CompatibilityEvidence(label, ambiguous, 'unknown'))
            continue
        try:
            lower_ok = _range_contains(item.min_netbox, actual, upper=False)
            upper_ok = _range_contains(item.max_netbox, actual, upper=True)
        except ValueError:
            evidence.append(CompatibilityEvidence(label, ambiguous, 'unknown'))
            continue
        minimum, maximum = item.min_netbox or unbounded, item.max_netbox or unbounded
        in_range = lower_ok is not False and upper_ok is not False
        authoritative = not item.advisory and label != catalogue_label
        if in_range:
            detail = UpgradeMessage(
                'NetBox {netbox_version} is within declared range {minimum} – {maximum}',
                'netbox_in_range', netbox_version=netbox_version, minimum=minimum, maximum=maximum)
            evidence.append(CompatibilityEvidence(item.source, detail, 'supports'))
            if authoritative:
                confirmed_netbox = True
        elif item.enforced and authoritative:
            detail = UpgradeMessage(
                'PluginConfig rejects NetBox {netbox_version}: minimum {minimum}, maximum {maximum}',
                'netbox_runtime_conflict', netbox_version=netbox_version, minimum=minimum, maximum=maximum)
            evidence.append(CompatibilityEvidence(item.source, detail, 'blocks'))
        else:
            detail = UpgradeMessage(
                'NetBox {netbox_version} outside declared range {minimum} – {maximum}; '
                'not proof of a technical conflict',
                'netbox_outside_range', netbox_version=netbox_version, minimum=minimum, maximum=maximum)
            evidence.append(CompatibilityEvidence(item.source, detail, 'warns'))
    # Record the same preliminary checks without changing the existing
    # full-compatibility contract. A missing resolver is never a pass.
    if not confirmed_netbox and not netbox_evidence:
        evidence.append(CompatibilityEvidence(UpgradeMessage('NetBox compatibility', 'netbox_compatibility_source'),
                                             UpgradeMessage(
                                                 'No source establishes support for NetBox {netbox_version}',
                                                 'netbox_support_unknown', netbox_version=netbox_version), 'unknown'))
    requirements = _python_requirements(requirement, published_files, netbox_version,
                                        identity_matches=identity_matches, confirmed_netbox=confirmed_netbox,
                                        files_complete=files_complete)
    python = _python_compatibility(requirements, netbox_version, python_version, potential=potential_python)
    evidence.append(python)
    confirmed_python = python.status == 'supports'
    material_warning = any(item.status in ('unknown', 'warns') for item in evidence)
    preliminary = ('conflict' if any(item.status == 'blocks' for item in evidence)
                   else 'supported' if confirmed_python and confirmed_netbox and not material_warning
                   else 'warning')
    if preflight:
        outcome = {'passed': 'supports', 'blocked': 'blocks', 'unknown': 'unknown'}.get(preflight.status, 'unknown')
        evidence.append(CompatibilityEvidence(UpgradeMessage('Isolated pip resolver', 'resolver_source'), preflight.detail, outcome))
    blocked = any(record.status == 'blocks' for record in evidence)
    preflight_passed = bool(not potential_python and preflight and preflight.status == 'passed' and preflight.checked_core)
    status = 'blocked' if blocked else ('compatible' if confirmed_python and confirmed_netbox
                                        and preflight_passed and not any(x.status == 'unknown' for x in evidence)
                                        else 'uncertain')
    candidates = tuple(x for x in dict.fromkeys(alternatives) if _release_key(x) is not None and x != version)
    return PluginCompatibility(package, version, netbox_version, python_version,
                               status, tuple(evidence), candidates, preliminary, requirements)


def assess_upgrade_stages(package: str, version: str, netbox_steps: Sequence[str],
                          python_versions: Sequence[str], metadata: dict | None,
                          *, published_files: list[dict] | None = None,
                          declaration: CompatibilityDeclaration | None = None,
                          catalog: CompatibilityDeclaration | None = None,
                          preflights: Sequence[DependencyPreflight | None] | None = None,
                          alternatives: Sequence[str] = (),
                          potential_python: bool = False,
                          files_complete: bool = True) -> tuple[PluginCompatibility, ...]:
    if not netbox_steps or len(netbox_steps) != len(python_versions):
        raise CompatibilityError('Specify Python runtime for every NetBox stage')
    if preflights is not None and len(preflights) != len(netbox_steps):
        raise CompatibilityError('Specify preflight for every NetBox stage')
    return tuple(assess_compatibility(package, version, target, python_version, metadata,
                                     declaration=declaration, catalog=catalog,
                                     published_files=published_files, preflight=preflights[i] if preflights is not None else None,
                                     alternatives=alternatives, potential_python=potential_python,
                                     files_complete=files_complete)
                 for i, (target, python_version) in enumerate(zip(netbox_steps, python_versions)))


def isolated_dependency_preflight(plugin_pins: Sequence[str], core_pins: Sequence[str],
                                  python_version: str, *, runner: Callable = run_managed,
                                  interpreter: Path | None = None,
                                  wheelhouse: Path | None = None,
                                  allow_unpinned: bool = False,
                                  isolated: bool = False) -> DependencyPreflight:
    """Use pip's dry-run wheel-only resolver; no installation or builds.

    A caller must supply vetted target NetBox core pins and every plugin pin
    for a meaningful full conflict check; missing core pins never confirms it.
    Only the shared local-requirements planner may permit validated bare names
    and extras. Exact core pins remain mandatory for a full verification.
    """
    pins = tuple(plugin_pins) + tuple(core_pins)
    bare = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}(?:\[[A-Za-z0-9_.-]+(?:,[A-Za-z0-9_.-]+)*\])?')
    if (not pins or not all(isinstance(p, str) and _PIN.fullmatch(p) for p in core_pins)
            or not all(isinstance(p, str) and (_PIN.fullmatch(p) or (allow_unpinned and bare.fullmatch(p)))
                       for p in plugin_pins)):
        raise CompatibilityError('Resolver accepts only exact safe pins or explicitly permitted bare local requirements')
    match = re.fullmatch(r'(\d+)\.(\d+)(?:\.\d+)?', python_version)
    if match is None:
        raise CompatibilityError('Resolver requires a numeric target Python version')
    executable = str(interpreter or sys.executable)
    if isolated:
        try:
            if interpreter is None:
                raise OSError
            executable = trusted_discovery_executable(executable)
        except OSError:
            return DependencyPreflight('unknown', UpgradeMessage(
                'Isolated resolver unavailable or timed out', 'resolver_unavailable'))
        env = isolated_dependency_environment()
    else:
        env = {name: value for name, value in os.environ.items()
               if not name.startswith(('PIP_', 'PYTHON'))
               and name not in CREDENTIAL_NAMES and name != 'VIRTUAL_ENV'}
        env.update(PIP_CONFIG_FILE=os.devnull, PIP_NO_CACHE_DIR='1', PYTHONNOUSERSITE='1')
    with tempfile.TemporaryDirectory(prefix='netbox-ops-resolver-') as temp:
        report = Path(temp) / 'report.json'
        index = ['--no-index', '--find-links', str(wheelhouse)] if wheelhouse is not None else ['--index-url', PYPI_INDEX]
        command = [executable, '-I', '-m', 'pip', '--isolated', 'install', '--dry-run',
                   '--ignore-installed', '--only-binary=:all:', '--no-input',
                   '--no-cache-dir', '--disable-pip-version-check', '--quiet',
                   '--timeout', '8', '--retries', '0', *index,
                   '--python-version', python_version,
                   '--report', str(report), *pins]
        try:
            completed = runner(command, cwd=temp, env=env, text=True, capture_output=True,
                               timeout=120, check=False)
        except (ManagedOutputError, UnicodeError):
            return DependencyPreflight('unknown', UpgradeMessage('Isolated resolver output exceeds safety limit', 'resolver_output'))
        except (OSError, subprocess.TimeoutExpired):
            return DependencyPreflight('unknown', UpgradeMessage('Isolated resolver unavailable or timed out', 'resolver_unavailable'))
        if completed.returncode:
            error = (completed.stderr or '')[-65536:] + '\n' + (completed.stdout or '')[-65536:]
            if 'ResolutionImpossible' in error or 'conflicting dependencies' in error.lower():
                return DependencyPreflight('blocked', UpgradeMessage('pip confirmed conflicting Python dependencies', 'resolver_conflict'), bool(core_pins))
            return DependencyPreflight('unknown', UpgradeMessage('pip could not complete a wheel-only dependency check', 'resolver_incomplete'))
        try:
            with report.open('rb') as stream:
                raw = stream.read(_MAX_JSON_BYTES + 1)
            if len(raw) > _MAX_JSON_BYTES:
                raise ValueError
            parsed = json.loads(raw)
            if not isinstance(parsed, dict) or not isinstance(parsed.get('install'), list):
                raise ValueError
            packages = {}
            for entry in parsed['install']:
                metadata = entry['metadata']
                name, version = metadata['name'], metadata['version']
                if not isinstance(name, str) or not isinstance(version, str) or not _PIN.fullmatch(f'{name}=={version}'):
                    raise ValueError
                key = normalize_name(name)
                if key in packages:
                    raise ValueError
                packages[key] = version
            for pin in pins:
                name, separator, version = pin.partition('==')
                resolved = packages.get(normalize_name(name.split('[', 1)[0]))
                if resolved is None or (separator and resolved != version):
                    raise ValueError
        except (OSError, UnicodeError, ValueError, KeyError, TypeError):
            return DependencyPreflight('unknown', UpgradeMessage('No valid isolated resolver report', 'resolver_report'))
        if not core_pins:
            return DependencyPreflight('unknown', UpgradeMessage('Resolver ran without NetBox core dependency pins', 'resolver_no_core'))
        return DependencyPreflight('passed', UpgradeMessage('Wheel-only dependency resolution completed', 'resolver_complete'),
                                   checked_core=True, packages=tuple(sorted(packages.items())))


def parse_compatibility_document(markdown: str, plugin_version: str, source: str,
                                 *, advisory: bool = False) -> CompatibilityDeclaration | None:
    """Extract an exact-version range from a small, conventional COMPATIBILITY.md table.

    Ambiguous tables or prose are not treated as proven version constraints.
    """
    if not source.startswith('https://') or len(markdown) > 128 * 1024:
        return None
    if _release_key(plugin_version) is None:
        raise CompatibilityError('Invalid plugin version')
    lines = markdown.splitlines()
    header_indexes = None
    matches: list[tuple[str | None, str | None]] = []
    for line in lines:
        if '|' not in line:
            header_indexes = None
            continue
        columns = [item.strip() for item in line.strip().strip('|').split('|')]
        lowered = [re.sub(r'[^a-z0-9]+', ' ', item.lower()).strip() for item in columns]
        if any(x in lowered for x in ('plugin version', 'version', 'release')) and any('netbox' in x for x in lowered):
            def locate(terms: tuple[str, ...]) -> int | None:
                return next((i for i, text in enumerate(lowered) if text in terms), None)
            version_at = locate(('plugin version', 'version', 'release'))
            minimum_at = locate(('minimum netbox', 'min netbox', 'netbox minimum', 'min netbox version', 'minimum netbox version'))
            maximum_at = locate(('maximum netbox', 'max netbox', 'netbox maximum', 'max netbox version', 'maximum netbox version'))
            header_indexes = None
            if version_at is not None and (minimum_at is not None or maximum_at is not None):
                header_indexes = (version_at, minimum_at, maximum_at)
            continue
        if header_indexes is None:
            continue
        version_at, minimum_at, maximum_at = header_indexes
        if len(columns) <= version_at:
            continue
        release = columns[version_at]
        linked = re.fullmatch(r'\[([^\]]+)\]\([^()]+\)', release)
        if (linked.group(1) if linked else release).removeprefix('v') != plugin_version:
            continue
        if any(index is not None and index >= len(columns) for index in (minimum_at, maximum_at)):
            return None
        minimum = columns[minimum_at].removeprefix('v') if minimum_at is not None else ''
        maximum = columns[maximum_at].removeprefix('v') if maximum_at is not None else ''
        if (minimum and not (_TARGET.fullmatch(minimum) or re.fullmatch(r'\d+\.\d+\.[x*]', minimum)) or
                maximum and not (_TARGET.fullmatch(maximum) or re.fullmatch(r'\d+\.\d+\.[x*]', maximum))):
            return None
        if not minimum and not maximum:
            return None
        matches.append((minimum or None, maximum or None))
    if len(matches) != 1:
        return None
    return CompatibilityDeclaration(source, *matches[0], advisory=advisory)


def _github_repo_url(candidate: object) -> tuple[str, str] | None:
    if not isinstance(candidate, str):
        return None
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
    except ValueError:
        return None
    if (parsed.scheme != 'https' or parsed.hostname != 'github.com' or
            parsed.username or parsed.password or port or parsed.query or parsed.fragment):
        return None
    parts = parsed.path.strip('/').removesuffix('.git').split('/')
    if len(parts) == 2 and all(_PACKAGE.fullmatch(x) and x not in ('.', '..') for x in parts):
        return tuple(parts)
    return None


def _github_source_repo(metadata: dict) -> tuple[str, str] | None:
    info = metadata.get('info', {})
    if not isinstance(info, dict):
        return None
    links = info.get('project_urls')
    if not isinstance(links, dict):
        return None
    repos = set()
    for key, candidate in links.items():
        if not isinstance(key, str) or key.lower() not in (
                'source', 'repository', 'source code', 'code', 'homepage', 'home page'):
            continue
        repo = _github_repo_url(candidate)
        if repo is not None:
            repos.add(repo)
    return next(iter(repos)) if len(repos) == 1 else None


def _legacy_github_repo(metadata: dict, opener: Callable) -> tuple[tuple[str, str], tuple[str, str] | None] | None:
    """Resolve legacy homepages and a verified, same-name public fork source."""
    info = metadata.get('info', {})
    links = info.get('project_urls')
    # PyPI can duplicate the legacy home_page as a project_urls Homepage.
    # Accept matching duplicates, never override a conflicting explicit source.
    home = _github_repo_url(info.get('home_page'))
    explicit = _github_source_repo(metadata)
    homepage = _github_source_repo({'info': {'project_urls': {
        key: value for key, value in links.items()
        if isinstance(key, str) and key.lower() in ('homepage', 'home page')
    }}}) if isinstance(links, dict) else None
    repo = home or homepage
    if repo is None or normalize_name(repo[1]) != normalize_name(info['name']):
        return None
    if isinstance(links, dict) and any(
        isinstance(key, str) and key.lower() in ('source', 'repository', 'source code', 'code', 'homepage', 'home page')
        for key in links
    ) and explicit != repo:
        return None
    url = f'https://api.github.com/repos/{repo[0]}/{repo[1]}'
    expected_id = None
    for attempt in range(2):
        try:
            request = Request(url, headers={'User-Agent': 'netbox-ops-upgrade-check',
                                            'Accept': 'application/vnd.github+json'})
            with opener(request, timeout=8) as response:
                if hasattr(response, 'geturl') and response.geturl() != url:
                    return None
                data = response.read(128 * 1024 + 1)
            if len(data) > 128 * 1024:
                return None
            result = json.loads(data)
            if not isinstance(result, dict) or result.get('private') is not False:
                return None
            if expected_id is not None and result.get('id') != expected_id:
                return None
            canonical = _github_repo_url(result.get('html_url'))
            if (canonical is None or result.get('full_name') != '/'.join(canonical)
                    or normalize_name(canonical[1]) != normalize_name(repo[1])):
                return None
            upstream = None
            # Some old release metadata names a stale fork rather than a
            # transferred repository. Only use the API's own verified fork
            # relationship, never search for a similar repository name.
            if result.get('fork') is True:
                parent, source = result.get('parent'), result.get('source')
                if isinstance(parent, dict) and isinstance(source, dict):
                    candidate = _github_repo_url(source.get('html_url'))
                    if (candidate is not None and candidate != canonical
                            and normalize_name(candidate[1]) == normalize_name(repo[1])
                            and source.get('full_name') == '/'.join(candidate)
                            and parent.get('full_name') == source.get('full_name')
                            and _github_repo_url(parent.get('html_url')) == candidate
                            and source.get('private') is False and parent.get('private') is False
                            and source.get('fork') is False
                            and type(source.get('id')) is int and source['id'] > 0
                            and source['id'] == parent.get('id') != result.get('id')):
                        upstream = candidate
            return canonical, upstream
        except HTTPError as exc:
            location = exc.headers.get('Location', '') if exc.headers else ''
            match = re.fullmatch(r'https://api\.github\.com/repositories/([1-9][0-9]{0,19})', location)
            if attempt or exc.code not in (301, 302, 307, 308) or not match:
                return None
            url, expected_id = location, int(match[1])
        except (OSError, ValueError, RecursionError):
            return None
    return None


def parse_plugin_config(source_text: str, module: str, version: str,
                        source: str) -> CompatibilityDeclaration | None:
    """Recognize one literal, direct PluginConfig declaration without executing source."""
    if len(source_text) > 128 * 1024 or not source.startswith('https://'):
        return None
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', module) or _release_key(version) is None:
        return None
    try:
        tree = ast.parse(source_text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None
    if sum(1 for _ in ast.walk(tree)) > 10000:
        return None
    imports = [node for node in tree.body if isinstance(node, ast.ImportFrom)
               and node.module == 'netbox.plugins' and node.level == 0
               and any(alias.name == 'PluginConfig' and alias.asname is None for alias in node.names)]
    configs = [node for node in tree.body if isinstance(node, ast.ClassDef)
               and len(node.bases) == 1 and isinstance(node.bases[0], ast.Name)
               and node.bases[0].id == 'PluginConfig' and not node.decorator_list and not node.keywords]
    if len(imports) != 1 or len(configs) != 1:
        return None
    config = configs[0]
    fields = {}
    tracked = {'name', 'version', 'min_version', 'max_version'}
    for node in config.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if len(targets) != 1 or not isinstance(targets[0], ast.Name):
                return None
            # A call/comprehension can modify class state even in an unrelated field.
            try:
                ast.literal_eval(node.value)
            except (ValueError, TypeError, SyntaxError, RecursionError, MemoryError):
                return None
            names = [targets[0].id]
            for name in names:
                if name not in tracked:
                    continue
                if name in fields or len(targets) != 1:
                    return None
                fields[name] = node.value
        elif not (isinstance(node, ast.Pass) or
                  isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
                  and isinstance(node.value.value, str)):
            # Conditional/dynamic assignments, methods and other class behavior
            # are outside the conservative literal-declaration subset.
            return None
    def literal(name):
        node = fields.get(name)
        return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None

    if literal('name') != module or literal('version') != version:
        return None
    if any(key in fields and (literal(key) is None or not _TARGET.fullmatch(literal(key)))
           for key in ('min_version', 'max_version')):
        return None
    minimum, maximum = literal('min_version'), literal('max_version')
    if not minimum and not maximum:
        return None
    if minimum and maximum and _number_version(minimum) > _number_version(maximum):
        return None
    # Require the conventional exported config binding, not just an unused class.
    bindings = [node for node in tree.body if isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == 'config' for target in node.targets)]
    if (len(bindings) != 1 or not isinstance(bindings[0].value, ast.Name)
            or bindings[0].value.id != config.name):
        return None
    # Only the conventional declaration is evidence of a hard gate. Do not
    # attempt to reason about arbitrary module-level execution or rebinding.
    if not (tree.body.index(imports[0]) < tree.body.index(config) < tree.body.index(bindings[0])):
        return None
    if (len(imports[0].names) != 1 or len(bindings[0].targets) != 1):
        return None
    protected = {'PluginConfig', 'config', config.name}
    for node in tree.body:
        if node is config or node is bindings[0] or node in imports:
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id not in protected
                and isinstance(node.value, ast.Constant)):
            continue
        return None
    return CompatibilityDeclaration(source, minimum, maximum, enforced=True)


class _NoReleaseRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_METADATA_HOSTS = frozenset({
    'pypi.org', 'files.pythonhosted.org', 'api.github.com', 'raw.githubusercontent.com',
})
_SYSTEM_CA_BUNDLES = (
    Path('/etc/ssl/certs/ca-certificates.crt'),
    Path('/etc/pki/tls/certs/ca-bundle.crt'),
)


def _metadata_tls_context() -> ssl.SSLContext:
    """Load only the system trust bundle, not caller CA or key-log variables."""
    try:
        for path in _SYSTEM_CA_BUNDLES:
            if not path.exists():
                continue
            resolved = path.resolve(strict=True)
            for candidate in (path, *path.parents, resolved, *resolved.parents):
                info = candidate.stat()
                if info.st_uid != 0 or info.st_mode & 0o022:
                    raise ValueError
            if not stat.S_ISREG(resolved.stat().st_mode):
                raise ValueError
            # create_default_context also consults SSLKEYLOGFILE; construct
            # the verified client context explicitly and use a fixed CA file.
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_verify_locations(cafile=str(resolved))
            return context
    except (OSError, RuntimeError, ValueError):
        pass
    raise OSError('Cannot verify system metadata trust bundle') from None


def isolated_metadata_open(request: Request, *, timeout: float):
    """Bounded callers keep their size/identity checks; deny proxy and redirects."""
    try:
        url = urlsplit(request.full_url)
        if (url.scheme != 'https' or url.hostname not in _METADATA_HOSTS
                or url.username is not None or url.password is not None
                or url.port not in (None, 443) or url.fragment
                or request.get_method() != 'GET' or request.data is not None
                or any(name.lower() in ('authorization', 'proxy-authorization', 'cookie')
                       for name, _ in request.header_items())):
            raise ValueError
    except (ValueError, AttributeError):
        raise OSError('Unsupported isolated metadata request') from None
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=_metadata_tls_context()),
                          _NoReleaseRedirect())
    return opener.open(request, timeout=timeout)


def _distribution_gate(metadata: dict, version: str, opener: Callable) -> CompatibilityDeclaration | None:
    """Bounded static fallback for a small universal wheel and matching sdist.

    Require agreement across every published non-yanked distribution. Never
    install, import, extract to disk, execute build hooks or follow redirects.
    Missing, ambiguous or oversized artifacts remain unknown.
    """
    info = metadata.get('info', {})
    package = info.get('name')
    if not isinstance(package, str) or not _PACKAGE.fullmatch(package):
        return None
    module = normalize_name(package).replace('-', '_')
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', module):
        return None
    files = _published_files(metadata.get('urls'))
    if len(files) != 2 or {f['packagetype'] for f in files} != {'bdist_wheel', 'sdist'}:
        return None
    prefix = f'{module}-{version}'
    limit = 2 * 1024 * 1024
    source_limit = 128 * 1024
    gates = []
    for entry in files:
        wheel = entry['packagetype'] == 'bdist_wheel'
        filename = prefix + ('-py3-none-any.whl' if wheel else '.tar.gz')
        url = entry.get('url')
        size = entry.get('size')
        digests = entry.get('digests')
        digest = digests.get('sha256') if isinstance(digests, dict) else None
        if (entry.get('filename') != filename or not isinstance(url, str)
                or type(size) is not int or not 0 < size <= limit
                or not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest)):
            return None
        # Fixed PyPI file host, exact filename, no URL parameters or credentials.
        if not re.fullmatch(r'https://files\.pythonhosted\.org/packages/[a-zA-Z0-9/]+/'
                            + re.escape(filename), url):
            return None
        try:
            request = Request(url, headers={'User-Agent': 'netbox-ops-upgrade-check'})
            with opener(request, timeout=8) as response:
                if hasattr(response, 'geturl') and response.geturl() != url:
                    return None
                data = response.read(limit + 1)
            if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
                return None
            if wheel:
                with zipfile.ZipFile(io.BytesIO(data)) as archive:
                    matches = [item for item in archive.infolist()
                               if item.filename == module + '/__init__.py']
                    if len(matches) != 1 or not 0 < matches[0].file_size <= source_limit:
                        return None
                    with archive.open(matches[0]) as stream:
                        source = stream.read(source_limit + 1)
            else:
                with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
                    unpacked = stream.read(8 * 1024 * 1024 + 1)
                if len(unpacked) > 8 * 1024 * 1024:
                    return None
                with tarfile.open(fileobj=io.BytesIO(unpacked), mode='r:') as archive:
                    matches = [item for item in archive
                               if item.name == prefix + '/' + module + '/__init__.py']
                    if (len(matches) != 1 or not matches[0].isfile()
                            or not 0 < matches[0].size <= source_limit):
                        return None
                    stream = archive.extractfile(matches[0])
                    if stream is None:
                        return None
                    with stream:
                        source = stream.read(source_limit + 1)
            if len(source) > source_limit:
                return None
            gate = parse_plugin_config(source.decode('utf-8'), module, version, url)
            if gate is None:
                return None
            gates.append(gate)
        except (OSError, ValueError, EOFError, RuntimeError, zipfile.BadZipFile,
                tarfile.TarError, zlib.error, URLError, TimeoutError, UnicodeError):
            return None
    first, second = gates
    if (first.min_netbox, first.max_netbox) != (second.min_netbox, second.max_netbox):
        return None
    return first


def fetch_release_declaration(metadata: dict, version: str, *,
                              opener: Callable | None = None,
                              preliminary: bool = False) -> CompatibilityDeclaration | None:
    """Prefer exact matrices and gates; keep full validation's artifact fallback."""
    if _release_key(version) is None:
        raise CompatibilityError('Invalid plugin version')
    repo = _github_source_repo(metadata)
    info = metadata.get('info', {})
    if not isinstance(info, dict) or info.get('version') != version:
        return None
    package = info.get('name')
    if not isinstance(package, str) or not _PACKAGE.fullmatch(package):
        return None
    opener = opener or build_opener(_NoReleaseRedirect()).open
    # A valid unconditional explicit range supplies preliminary NetBox evidence.
    # Evaluate its actual target later; never skip an accessible exact runtime gate.
    declared, _ = _netbox_requirements(info.get('requires_dist'), '4.0.0')
    explicit_range = bool(declared) and all(item.status in ('supports', 'blocks') for item in declared)
    # Resolve legacy Home-page metadata even when PyPI duplicated it in
    # project_urls; the normal explicit source path remains the fallback.
    legacy = _legacy_github_repo(metadata, opener)
    upstream = None
    if legacy is not None:
        repo, upstream = legacy
    if repo is None:
        return None if preliminary and explicit_range else _distribution_gate(metadata, version, opener)
    module = normalize_name(package).replace('-', '_')

    def read(url):
        request = Request(url, headers={'User-Agent': 'netbox-ops-upgrade-check'})
        try:
            with opener(request, timeout=8) as response:
                if hasattr(response, 'geturl') and response.geturl() != url:
                    return None
                data = response.read(128 * 1024 + 1)
            return data.decode('utf-8') if len(data) <= 128 * 1024 else None
        except (HTTPError, URLError, OSError, TimeoutError, UnicodeDecodeError):
            return None

    def document(base, filename):
        url = base + filename
        text = read(url)
        return parse_compatibility_document(text, version, url) if text is not None else None

    def exact_sources(repository):
        owner, name = repository
        root = f'https://raw.githubusercontent.com/{owner}/{name}/'
        bases = [root + tag + '/' for tag in ('v' + version, version)]
        declaration = None
        preferred = bases
        for index, base in enumerate(bases):
            declaration = document(base, 'COMPATIBILITY.md')
            if declaration is not None:
                preferred = [base, *bases[:index], *bases[index + 1:]]
                break
        if declaration is None:
            # Only an exact release row, never mutable README/config.
            declaration = document(root + 'HEAD/', 'COMPATIBILITY.md')
        gate = None
        if normalize_name(name) == normalize_name(package) and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', module):
            for base in preferred:
                url = base + module + '/__init__.py'
                source_text = read(url)
                if source_text is not None:
                    gate = parse_plugin_config(source_text, module, version, url)
                    if gate is not None:
                        break
        return declaration, gate, preferred

    declaration, gate, preferred = exact_sources(repo)
    # The named fork's own exact evidence takes precedence. A stale fork
    # without such evidence may use its API-verified upstream release matrix.
    upstream_used = upstream is not None and declaration is None and gate is None
    if upstream_used:
        upstream_declaration, upstream_gate, upstream_bases = exact_sources(upstream)
        declaration, gate = upstream_declaration, upstream_gate
        preferred = [*preferred, *upstream_bases]
    if declaration is None and (not preliminary or (gate is None and not explicit_range)):
        for base in preferred:
            declaration = document(base, 'README.md')
            if declaration is not None:
                break
    # Full planning still checks the verified artifact fallback whenever the
    # exact runtime gate is absent. Preliminary browsing avoids downloading
    # distributions just to repeat an already sufficient matrix/range.
    if (not preliminary and upstream_used) or (gate is None and (not preliminary or (declaration is None and not explicit_range))):
        # A matching published artifact is stronger evidence than a related
        # repository's source. Keep the full validation fallback independent.
        artifact_gate = _distribution_gate(metadata, version, opener)
        if artifact_gate is not None:
            gate = artifact_gate
    if declaration is not None:
        return replace(declaration, runtime_gate=gate)
    return gate

def review_plugin_upgrade(package: str, netbox_steps: Sequence[str],
                          python_versions: Sequence[str], *, version: str | None = None,
                          catalog: CompatibilityDeclaration | None = None,
                          preflights: Sequence[DependencyPreflight | None] | None = None,
                          fetcher: Callable = fetch_pypi_json,
                          docs_fetcher: Callable = fetch_release_declaration,
                          potential_python: bool = False) -> PluginReview:
    """Read-only orchestration for the shared upgrade planner (#82)."""
    _validate_package(package)
    if not netbox_steps or len(netbox_steps) != len(python_versions):
        raise CompatibilityError('Specify Python runtime for each NetBox stage')
    warnings: list[str] = []
    project = None
    listing = None
    try:
        project = fetcher(package)
        listing = discover_stable_releases(package, project, python_versions[-1])
        warnings.extend(listing.warnings)
    except (CompatibilityError, OSError, URLError, TimeoutError, ValueError):
        warnings.append(UpgradeMessage(
            'Cannot retrieve the PyPI release listing; check it manually',
            'listing_retrieval'))
    selected = version or (listing.latest if listing else None)
    if selected is None:
        return PluginReview(package, None, listing, (), tuple(warnings))
    if _release_key(selected) is None:
        raise CompatibilityError('Select a stable, numeric release version')
    release_status = 'unknown'
    release_files = None
    file_entries = None
    if listing is not None:
        entries = project['releases']
        entry = entries.get(selected)
        if isinstance(entry, list):
            file_entries = entry
            release_files = _published_files(entry)
            if release_files:
                release_status = 'verified'
            elif all(isinstance(item, dict) for item in entry):
                release_status = 'unavailable'
        elif selected not in entries:
            release_status = 'unavailable'
    metadata = None
    try:
        metadata = fetcher(package, selected)
    except HTTPError as exc:
        if exc.code == 404:
            release_status = 'unavailable' if release_status != 'verified' else 'unknown'
        warnings.append(UpgradeMessage(
            'Cannot retrieve selected plugin metadata; compatibility remains uncertain',
            'metadata_retrieval'))
    except (CompatibilityError, OSError, URLError, TimeoutError, ValueError):
        warnings.append(UpgradeMessage(
            'Cannot retrieve selected plugin metadata; compatibility remains uncertain',
            'metadata_retrieval'))
    info = metadata.get('info') if isinstance(metadata, dict) else None
    identity_matches = (isinstance(info, dict) and isinstance(info.get('name'), str)
                        and normalize_name(info['name']) == normalize_name(package)
                        and info.get('version') == selected)
    if identity_matches and isinstance(metadata.get('urls'), list):
        # An exact release response can resolve a stale project listing.
        file_entries = metadata['urls']
        release_files = _published_files(file_entries)
        if release_files:
            release_status = 'verified'
        elif all(isinstance(item, dict) for item in metadata['urls']):
            release_status = 'unavailable'
        else:
            release_status = 'unknown'
    if release_status == 'unavailable':
        warnings.append(UpgradeMessage(
            'Selected version was not found among published non-yanked releases',
            'release_missing'))
    elif release_status == 'unknown':
        warnings.append(UpgradeMessage('Selected release availability could not be verified', 'release_unverified'))
    declaration = None
    if identity_matches:
        try:
            declaration = docs_fetcher(metadata, selected)
        except (CompatibilityError, OSError, URLError, TimeoutError, ValueError):
            warnings.append(UpgradeMessage('Cannot verify plugin release documentation', 'docs_retrieval'))
    alternatives = [item.version for item in listing.stable if item.version != selected] if listing else []
    files_complete = file_entries is not None and all(
        isinstance(item, dict) and isinstance(item.get('packagetype'), str)
        and isinstance(item.get('yanked', False), bool) for item in file_entries)
    stages = assess_upgrade_stages(package, selected, netbox_steps, python_versions, metadata,
                                   published_files=release_files, declaration=declaration, catalog=catalog, preflights=preflights,
                                   alternatives=alternatives, potential_python=potential_python,
                                   files_complete=files_complete)
    return PluginReview(package, selected, listing, stages, tuple(warnings), release_status)
