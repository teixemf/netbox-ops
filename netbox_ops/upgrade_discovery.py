"""Read-only discovery and prerequisite checks for Git-based NetBox installs.

Requirement ranges are transcribed from the official NetBox upgrade guide:
https://netbox.readthedocs.io/en/stable/installation/upgrading/#version-history
Unknown future releases and unverified external services remain unknown, never OK.
"""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit

from .migration_environment import CREDENTIAL_NAMES, run_isolated_discovery
from .upgrade_messages import UpgradeMessage
from .netbox_version import read_netbox_version

DEFAULT_NETBOX_ROOT = Path('/opt/netbox')
REQUIREMENTS_SOURCE = 'https://netbox.readthedocs.io/en/stable/installation/upgrading/#version-history'
_RELEASE = re.compile(r'^v?([0-9]+)\.([0-9]+)\.([0-9]+)$')
_VERSION = re.compile(r'^(\d+)\.(\d+)(?:\.(\d+))?')
_SHA = re.compile(r'^[0-9a-f]{40}$')

# NetBox minor: minimum Python, maximum Python, minimum PostgreSQL, minimum Redis.
# Keep unknown releases out of this snapshot until official requirements are reviewed.
_OFFICIAL_REQUIREMENTS = {
    (4, 0): ((3, 10), (3, 12), (12, 0), (4, 0)),
    (4, 1): ((3, 10), (3, 12), (12, 0), (4, 0)),
    (4, 2): ((3, 10), (3, 12), (13, 0), (4, 0)),
    (4, 3): ((3, 10), (3, 12), (14, 0), (5, 0)),
    (4, 4): ((3, 10), (3, 12), (14, 0), (5, 0)),
    (4, 5): ((3, 12), (3, 14), (14, 0), (5, 0)),
    (4, 6): ((3, 12), (3, 14), (14, 0), (5, 0)),
    (4, 7): ((3, 12), (3, 14), (15, 0), (6, 0)),
}

# Do not traverse or display secret local config contents.
_LOCAL_FILES = ('local_requirements.txt', 'netbox/netbox/configuration.py',
                'netbox/netbox/ldap_config.py', 'gunicorn.py')
_LOCAL_DIRECTORIES = ('netbox/media', 'netbox/scripts', 'netbox/reports')


class UpgradeDiscoveryError(Exception):
    """An installation cannot be treated as a safe, supported Git checkout."""

    def __init__(self, message: str, *, reason: str = 'identity',
                 blockers: tuple[GitWorktreeBlocker, ...] = (), version: str | None = None):
        super().__init__(message)
        self.reason = reason
        self.blockers = blockers
        self.version = version


@dataclass(frozen=True)
class GitWorktreeBlocker:
    kind: str  # tracked | untracked
    count: int
    paths: tuple[str, ...]  # bounded, escaped display paths


@dataclass(frozen=True)
class GitInstallationInventory:
    installation: GitNetBoxInstallation
    blockers: tuple[GitWorktreeBlocker, ...]


@dataclass(frozen=True)
class GitNetBoxInstallation:
    root: Path
    version: str
    commit: str
    tag: str | None
    reference: str
    origin: str
    python: Path
    python_version: str
    local_paths: tuple[str, ...]
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class Prerequisite:
    name: str
    required: str
    installed: str | None
    status: str  # ok, blocked, unknown
    detail: str


def _run(args: list[str], *, cwd: Path, runner: Callable = subprocess.run) -> str:
    # Disable optional index writes and fsmonitor hooks. No shell or network.
    environment = {k: v for k, v in os.environ.items()
                   if not k.startswith('GIT_') and k not in CREDENTIAL_NAMES}
    environment.update(GIT_OPTIONAL_LOCKS='0', GIT_CONFIG_NOSYSTEM='1',
                       GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0', GIT_NO_REPLACE_OBJECTS='1')
    try:
        result = runner(args, cwd=cwd, capture_output=True, text=True, errors='surrogateescape',
                        check=False, timeout=8, env=environment)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise UpgradeDiscoveryError(f'Cannot inspect NetBox: {args[0]} unavailable or timed out') from exc
    if result.returncode:
        # Do not echo Git stderr; remotes and errors can contain secrets.
        raise UpgradeDiscoveryError(f'NetBox inspection failed: {args[0]} command returned {result.returncode}')
    return result.stdout.strip() if args[-1] != '-z' else result.stdout


def _git(root: Path, *arguments: str, runner: Callable) -> str:
    return _run(['git', '--no-optional-locks', '-c', 'core.fsmonitor=false',
                 '-c', 'core.untrackedCache=false', '-c', 'core.hooksPath=/dev/null',
                 '-C', str(root), *arguments],
                cwd=root, runner=runner)


def _trusted_origin(origin: str) -> bool:
    """Do not accept mirrors, GitHub lookalikes or credential-bearing URLs."""
    if origin.startswith('git@github.com:'):
        path = origin[len('git@github.com:'):]
    else:
        try:
            parsed = urlsplit(origin)
            port = parsed.port
        except ValueError:
            return False
        if parsed.scheme not in ('https', 'ssh', 'git') or parsed.hostname != 'github.com':
            return False
        if parsed.username not in (None, 'git') or parsed.password is not None or port is not None:
            return False
        if parsed.query or parsed.fragment:
            return False
        path = parsed.path.lstrip('/')
    return path.removesuffix('.git') == 'netbox-community/netbox'


def _check_root(root: Path) -> Path:
    root = Path(root)
    if not root.is_absolute() or '..' in root.parts or root == Path('/'):
        raise UpgradeDiscoveryError('NetBox path must be an absolute, non-traversing directory')
    if root.is_symlink() or not root.is_dir() or root.resolve() != root:
        raise UpgradeDiscoveryError('NetBox must be a real directory, not an archive symlink or alias')
    if (not (root / '.git').is_dir() or (root / '.git').is_symlink()
            or (root / '.git').resolve() != root / '.git'):
        raise UpgradeDiscoveryError('Only standard Git checkouts with a .git directory are supported')
    for folder in (root, root / '.git'):
        info = folder.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise UpgradeDiscoveryError('NetBox Git directories must be root-owned and not group/other writable')
    _check_metadata_file(root / '.git/config', reason='identity')
    return root


def _check_metadata_file(path: Path, *, reason: str, limit: int | None = None) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
            or limit is not None and info.st_size > limit):
        raise UpgradeDiscoveryError('Unsafe NetBox metadata or configuration file', reason=reason)


def _inspect_local_paths(root: Path) -> tuple[str, ...]:
    seen = []
    for relative in (*_LOCAL_FILES, *_LOCAL_DIRECTORIES):
        path = root
        for component in Path(relative).parts:
            path = path / component
            if path.is_symlink():
                raise UpgradeDiscoveryError(f'Unsafe local symlink: {relative}', reason='configuration')
        if not path.exists():
            continue
        info = path.lstat()
        if relative in _LOCAL_FILES and not stat.S_ISREG(info.st_mode):
            raise UpgradeDiscoveryError(f'Local configuration is not a regular file: {relative}', reason='configuration')
        if relative in _LOCAL_DIRECTORIES and not stat.S_ISDIR(info.st_mode):
            raise UpgradeDiscoveryError(f'Local directory has an unexpected type: {relative}', reason='configuration')
        if relative in _LOCAL_FILES:
            _check_metadata_file(path, reason='configuration')
        seen.append(relative)
    return tuple(seen)


def _inspect_python(root: Path, runner: Callable, *, isolated_inventory: bool) -> tuple[Path, str]:
    python = root / 'venv/bin/python'
    venv_config = root / 'venv/pyvenv.cfg'
    for directory in (root / 'venv', root / 'venv/bin'):
        if directory.is_symlink() or not directory.is_dir():
            raise UpgradeDiscoveryError('NetBox Python virtualenv directory is missing or unsafe')
        info = directory.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise UpgradeDiscoveryError('NetBox Python virtualenv directory is not root-controlled')
    if not venv_config.is_file() or venv_config.is_symlink():
        raise UpgradeDiscoveryError('NetBox Python virtual environment is missing or unsafe')
    if not python.exists() or not python.is_file():
        raise UpgradeDiscoveryError('NetBox virtualenv Python interpreter is missing')
    real_python = python.resolve()
    if isolated_inventory:
        if real_python.is_relative_to(root) or any(
                (info := folder.stat()).st_uid != 0 or info.st_mode & 0o022
                for folder in real_python.parents):
            raise UpgradeDiscoveryError('Cannot verify an isolated system Python interpreter with worktree changes')
    for candidate in (real_python, venv_config):
        info = candidate.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise UpgradeDiscoveryError('NetBox Python runtime is not root-controlled')
    version = _run([str(real_python if isolated_inventory else python), '-I', '-S', '-c',
                    'import sys; print("{}.{}.{}".format(*sys.version_info[:3]))'],
                   cwd=Path('/') if isolated_inventory else root, runner=runner)
    if not _VERSION.fullmatch(version):
        raise UpgradeDiscoveryError('Cannot verify NetBox virtualenv Python version')
    return python, version


def _display_git_path(path: str) -> str:
    if (not path or path.startswith('/') or '..' in path.split('/')
            or re.search(r'(?i)://|:/[^/]*@|(?:token|secret|password|api[_-]?key)[=:]', path)):
        return '[redacted]'
    quoted = json.dumps(path[:128], ensure_ascii=True)
    if len(quoted) > 160 or len(path) > 128:
        return quoted[:min(159, len(quoted) - 1)] + '…"'
    return quoted


def _worktree_blockers(status: str) -> tuple[tuple[GitWorktreeBlocker, ...], frozenset[str]]:
    if not status:
        return (), frozenset()
    if not status.endswith('\0'):
        raise UpgradeDiscoveryError('Invalid NetBox Git status')
    records = iter(status[:-1].split('\0'))
    samples: dict[str, list[str]] = {'tracked': [], 'untracked': []}
    counts = dict.fromkeys(samples, 0)
    changed = set()
    for record in records:
        if len(record) < 4 or record[2] != ' ':
            raise UpgradeDiscoveryError('Invalid NetBox Git status')
        code, path = record[:2], record[3:].rstrip('/')
        if code == '??':
            if any(path == candidate or candidate.startswith(path + '/') or path.startswith(candidate + '/')
                   for candidate in (*_LOCAL_FILES, *_LOCAL_DIRECTORIES)):
                continue
            kind = 'untracked'
            previous = None
        else:
            if code == '  ' or any(letter not in ' MADRCUT' for letter in code):
                raise UpgradeDiscoveryError('Invalid NetBox Git status')
            kind = 'tracked'
            previous = next(records, '') if 'R' in code or 'C' in code else None
            if previous == '':
                raise UpgradeDiscoveryError('Invalid NetBox Git rename/copy record')
            changed.update(candidate for candidate in (path, previous)
                           if candidate in ('netbox/release.yaml', 'netbox/netbox/settings.py'))
        counts[kind] += 1
        if len(samples[kind]) < 6:
            display = _display_git_path(path)
            if previous is not None:
                display = f'{_display_git_path(previous)} -> {display}'
            samples[kind].append(display)
    return (tuple(GitWorktreeBlocker(kind, counts[kind], tuple(paths))
                  for kind, paths in samples.items() if counts[kind]), frozenset(changed))


def require_clean_worktree(blockers: tuple[GitWorktreeBlocker, ...]) -> None:
    if blockers:
        message = ('Tracked NetBox Git changes must be resolved before upgrading' if blockers[0].kind == 'tracked'
                   else 'Unrecognized untracked NetBox files require manual review')
        raise UpgradeDiscoveryError(message, reason='worktree', blockers=blockers)


def _inspect_git(root: Path, runner: Callable, *, read_only: bool) -> GitInstallationInventory:
    root = _check_root(root)
    actual_root = _git(root, 'rev-parse', '--show-toplevel', runner=runner)
    if actual_root != str(root):
        raise UpgradeDiscoveryError('Git top-level directory differs from the NetBox root')
    origin = _git(root, 'remote', 'get-url', 'origin', runner=runner)
    if not _trusted_origin(origin):
        raise UpgradeDiscoveryError('Git origin is not the official netbox-community/netbox repository')
    commit = _git(root, 'rev-parse', '--verify', 'HEAD', runner=runner)
    if not _SHA.fullmatch(commit):
        raise UpgradeDiscoveryError('Invalid NetBox Git commit')
    # Git status can invoke an external clean filter on a modified tracked file.
    config = _git(root, 'config', '--null', '--name-only', '--list', runner=runner)
    if any(re.fullmatch(r'filter\..+\.(?:clean|process)', key) for key in config.split('\0')):
        raise UpgradeDiscoveryError('Cannot safely inspect a Git checkout with external clean filters',
                                    reason='git_filters')
    status = _git(root, 'status', '--porcelain=v1', '--untracked-files=all', '-z', runner=runner)
    blockers, changed = _worktree_blockers(status)
    if not read_only:
        require_clean_worktree(blockers)

    # Never follow an unsafe parent into release, configuration or plugin data.
    for directory in (root / 'netbox', root / 'netbox/netbox'):
        if directory.is_symlink() or (directory.exists() and (
                not directory.is_dir() or directory.stat().st_uid != 0 or directory.stat().st_mode & 0o022)):
            raise UpgradeDiscoveryError('Unsafe NetBox application directory', reason='configuration', blockers=blockers)
    release = root / 'netbox/release.yaml'
    version_source = release if release.is_symlink() or release.exists() else root / 'netbox/netbox/settings.py'
    try:
        _check_metadata_file(version_source, reason='release', limit=1024 * 1024)
        # A local edit or replacement can no longer identify the installed release.
        # A version source from an untracked/ignored file is not release evidence.
        relative = version_source.relative_to(root).as_posix()
        entry = _git(root, 'ls-tree', '--full-tree', commit, '--', relative, runner=runner)
        match = re.fullmatch(r'100(?:644|755) blob ([0-9a-f]{40})\t' + re.escape(relative), entry)
        if (relative in changed or match is None or not version_source.is_file() or
                _git(root, 'hash-object', '--no-filters', '--', relative, runner=runner) != match[1]):
            raise UpgradeDiscoveryError('Cannot verify installed NetBox release metadata', reason='release')
    except UpgradeDiscoveryError as exc:
        raise UpgradeDiscoveryError(str(exc), reason=exc.reason, blockers=blockers) from None
    version = read_netbox_version(release)
    if not _RELEASE.fullmatch(version):
        raise UpgradeDiscoveryError('Cannot identify NetBox release version', reason='release', blockers=blockers)
    if int(version.removeprefix('v').split('.')[0]) < 4:
        raise UpgradeDiscoveryError('NetBox 4.0 or newer is required', reason='release', blockers=blockers)
    tags = _git(root, 'tag', '--points-at', 'HEAD', '--list', 'v*', runner=runner).splitlines()
    matching_tags = [tag for tag in tags if _RELEASE.fullmatch(tag)]
    expected_tag = 'v' + version
    if matching_tags and expected_tag not in matching_tags:
        raise UpgradeDiscoveryError('Git release tag does not match release.yaml', reason='release', blockers=blockers)
    tag = expected_tag if expected_tag in matching_tags else None
    # rev-parse returns HEAD for a normal detached-tag checkout.
    reference = _git(root, 'rev-parse', '--abbrev-ref', 'HEAD', runner=runner)
    try:
        local_paths = _inspect_local_paths(root)
    except UpgradeDiscoveryError as exc:
        raise UpgradeDiscoveryError(str(exc), reason=exc.reason, blockers=blockers, version=version) from None
    try:
        python, python_version = _inspect_python(root, runner, isolated_inventory=bool(blockers))
    except (UpgradeDiscoveryError, OSError, RuntimeError) as exc:
        message = str(exc) if isinstance(exc, UpgradeDiscoveryError) else 'Cannot inspect NetBox Python runtime'
        raise UpgradeDiscoveryError(message, reason='python', blockers=blockers, version=version) from None
    warnings = () if tag else (UpgradeMessage(
        'HEAD is not tagged as the installed NetBox release; verify before upgrading',
        'inventory_untagged'),)
    installation = GitNetBoxInstallation(root, version, commit, tag, reference, origin,
                                         python, python_version, local_paths, warnings)
    return GitInstallationInventory(installation, blockers)


def inspect_git_installation(root: Path = DEFAULT_NETBOX_ROOT,
                             *, runner: Callable = subprocess.run,
                             isolated: bool = False) -> GitNetBoxInstallation:
    """Strict checkout inspection for plans and operations that can write."""
    client = partial(run_isolated_discovery, runner=runner) if isolated else runner
    return _inspect_git(root, client, read_only=False).installation


def inspect_git_inventory(root: Path = DEFAULT_NETBOX_ROOT,
                          *, runner: Callable = subprocess.run,
                          isolated: bool = False) -> GitInstallationInventory:
    """Observe installed metadata and isolated Python even if Git blocks upgrades."""
    client = partial(run_isolated_discovery, runner=runner) if isolated else runner
    return _inspect_git(root, client, read_only=True)


def _parse_version(value: str | None) -> tuple[int, ...] | None:
    if value is None:
        return None
    match = _VERSION.match(value)
    return tuple(int(i) for i in match.groups() if i is not None) if match else None


def reviewed_python_range(netbox_version: str) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """Reuse the reviewed NetBox runtime table; unknown releases have no range."""
    match = _RELEASE.fullmatch(netbox_version)
    if match is None:
        return None
    requirements = _OFFICIAL_REQUIREMENTS.get((int(match[1]), int(match[2])))
    return requirements[:2] if requirements is not None else None


def redis_binary_match(target: str, version: str | None) -> str:
    """Compare local digits for display only. This is never a server prerequisite."""
    release = _RELEASE.fullmatch(target)
    observed = _parse_version(version)
    if release and observed:
        requirements = _OFFICIAL_REQUIREMENTS.get((int(release[1]), int(release[2])))
        if requirements:
            return 'ok' if (observed + (0,))[:2] >= requirements[3] else 'blocked'
    return 'unknown'


POSTGRES_PREREQUISITE = UpgradeMessage('PostgreSQL server', 'prerequisite_postgres')
LTREE_PREREQUISITE = UpgradeMessage('PostgreSQL ltree/CREATE privilege', 'prerequisite_ltree')


def check_prerequisites(target_version: str, python_version: str | None,
                        *, postgres_version: str | None = None,
                        redis_version: str | None = None) -> tuple[Prerequisite, ...]:
    """Compare verified server versions supplied by the caller, never binary/client versions."""
    match = _RELEASE.fullmatch(target_version)
    if match is None:
        raise ValueError('Target must be a specific stable NetBox release (X.Y.Z)')
    key = (int(match.group(1)), int(match.group(2)))
    if key[0] < 4:
        return (Prerequisite(UpgradeMessage('NetBox release', 'prerequisite_release'), '>= 4.0', target_version,
                             'blocked', UpgradeMessage('NetBox versions before 4.0 are unsupported', 'prerequisite_unsupported')),)
    requirements = _OFFICIAL_REQUIREMENTS.get(key)
    if requirements is None:
        return (Prerequisite(UpgradeMessage('NetBox release', 'prerequisite_release'), UpgradeMessage('Official requirements review', 'prerequisite_review'), target_version,
                             'unknown', UpgradeMessage(
                                 'No reviewed requirements for {target_version}: {source}',
                                 'prerequisite_unreviewed', target_version=target_version, source=REQUIREMENTS_SOURCE)),)
    py_min, py_max, pg_min, redis_min = requirements

    def fmt(v: tuple[int, int]) -> str:
        return '.'.join(map(str, v))

    results = []
    for name, observed, minimum, maximum in (
        (UpgradeMessage('Python (NetBox venv)', 'prerequisite_python'), python_version, py_min, py_max),
        (POSTGRES_PREREQUISITE, postgres_version, pg_min, None),
        (UpgradeMessage('Redis server', 'prerequisite_redis'), redis_version, redis_min, None),
    ):
        required = f'{fmt(minimum)}–{fmt(maximum)}' if maximum is not None else f'>= {fmt(minimum)}'
        parsed = _parse_version(observed)
        if parsed is None:
            results.append(Prerequisite(name, required, observed, 'unknown',
                                        UpgradeMessage(
                                            'Version not verified against the service used by NetBox',
                                            'prerequisite_version_unknown')))
            continue
        minor = (parsed[0], parsed[1] if len(parsed) > 1 else 0)
        okay = minor >= minimum and (maximum is None or minor <= maximum)
        results.append(Prerequisite(name, required, observed, 'ok' if okay else 'blocked',
                                    UpgradeMessage('Meets official version range', 'prerequisite_version_ok') if okay else UpgradeMessage('Incompatible version', 'prerequisite_version_blocked')))
    if key >= (4, 7):
        results.append(Prerequisite(LTREE_PREREQUISITE, UpgradeMessage('ltree available and CREATE privilege', 'prerequisite_ltree_required'),
                                    None, 'unknown', UpgradeMessage(
                                        'Check extension and database permissions before upgrade',
                                        'prerequisite_ltree_check')))
    return tuple(results)
