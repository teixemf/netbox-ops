"""Resolve approved release tags against the official NetBox remote.

Read-only preflight: pin every stage to a commit before stopping services.
A local tag alone is not evidence of an official release.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Callable

from .upgrade_messages import UpgradeMessage
from .migration_environment import CREDENTIAL_NAMES
from .upgrade_execution import UpgradeExecutionError
from .upgrade_diagnostics import run_checked
from .upgrade_process import run_managed
from .upgrade_plan import UpgradePlan

OFFICIAL_REMOTE = 'https://github.com/netbox-community/netbox.git'
_RELEASE = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+')
_SHA = re.compile(r'[0-9a-f]{40}')


@dataclass(frozen=True)
class PinnedStage:
    version: str
    commit: str


def pin_release_stages(plan: UpgradePlan, *,
                       runner: Callable = run_managed) -> tuple[PinnedStage, ...]:
    """Resolve exact remote tags, peeling annotated tags to their commits."""
    versions = tuple(stage.netbox_version for stage in plan.stages)
    if (not plan.can_execute or not versions or len(set(versions)) != len(versions)
            or any(stage.kind != 'netbox' for stage in plan.stages)
            or any(not _RELEASE.fullmatch(version) for version in versions)):
        raise UpgradeExecutionError(UpgradeMessage('Invalid NetBox release stages', 'git_release_stages'))
    refs = [f'refs/tags/v{version}' for version in versions]
    wanted = set(refs) | {ref + '^{}' for ref in refs}
    env = {key: value for key, value in os.environ.items()
           if not key.startswith('GIT_') and key not in CREDENTIAL_NAMES}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT='0')
    result = run_checked(
        'git.release_lookup',
        ['git', '-C', '/', 'ls-remote', '--exit-code', '--', OFFICIAL_REMOTE, *sorted(wanted)],
        runner=runner, timeout=60, cwd='/', env=env, capture_output=True, text=True,
    )
    found = {}
    for line in result.stdout.splitlines():
        fields = line.split('\t')
        if (len(fields) != 2 or not _SHA.fullmatch(fields[0])
                or fields[1] not in wanted or fields[1] in found):
            raise UpgradeExecutionError(UpgradeMessage('Invalid official release reference response', 'git_reference_response'))
        found[fields[1]] = fields[0]
    if any(ref not in found for ref in refs):
        raise UpgradeExecutionError(UpgradeMessage(
            'An approved release is missing from the official remote',
            'git_approved_missing'))
    return tuple(PinnedStage(version, found.get(ref + '^{}', found[ref]))
                 for version, ref in zip(versions, refs))
