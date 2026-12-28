"""Execute one pinned NetBox stage inside the caller's maintenance window."""
from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Callable

from .migration_environment import ServiceCredentials
from .upgrade_checkout import checkout_pinned_stage
from .upgrade_discovery import GitNetBoxInstallation, inspect_git_installation
from .upgrade_execution import UpgradeExecutionError
from .upgrade_diagnostics import run_checked
from .upgrade_process import run_managed
from .upgrade_git import PinnedStage
from .upgrade_runtime import upgrade_environment
from .upgrade_services import require_quiesced_writers
from .services import SystemdServices


def resolve_base_python(
    installation: GitNetBoxInstallation, *, runner: Callable = subprocess.run,
    isolated: bool = False,
) -> Path:
    """Select the venv's matching base Python, which survives venv removal."""
    environment = {'env': upgrade_environment(installation.python)} if isolated else {}
    try:
        base = runner(
            [str(installation.python), '-I', '-S', '-c',
             'import sys; print(sys._base_executable)'],
            cwd=installation.root, capture_output=True, text=True, check=False,
            timeout=15, **environment,
        )
        if base.returncode:
            raise ValueError
        raw = base.stdout.strip()
        # The upstream shell script evaluates PYTHON as shell text.
        if not re.fullmatch(r'/[A-Za-z0-9_./+-]+', raw):
            raise ValueError
        selected = Path(raw).resolve(strict=True)
        if (selected.is_relative_to(installation.root / 'venv')
                or not re.fullmatch(r'/[A-Za-z0-9_./+-]+', str(selected))):
            raise ValueError
        info = selected.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError
        for parent in selected.parents:
            info = parent.stat()
            if info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError
        if not os.access(selected, os.X_OK):
            raise ValueError
        version = runner(
            [str(selected), '-I', '-S', '-c',
             'import sys; print(".".join(map(str, sys.version_info[:3])))'],
            cwd=installation.root, capture_output=True, text=True, check=False,
            timeout=15, **environment,
        )
        if version.returncode or version.stdout.strip() != installation.python_version:
            raise ValueError
    except (OSError, ValueError, subprocess.TimeoutExpired):
        raise UpgradeExecutionError('Cannot verify a matching base Python outside the NetBox venv') from None
    return selected


# Upstream invokes python3 netbox/manage.py in the activated venv. Read
# literal NUL-delimited entries once, close the input before sourcing the
# pinned script and export only in a manage.py subshell. Neither pip nor
# the documentation builder inherits credentials. Never eval the values.
_SERVICE_SCRIPT = """
mapfile -d '' -t nbo_credentials || exit 1
exec </dev/null
python3() (
    if [[ "$1" == netbox/manage.py ]]; then
        export -- "${nbo_credentials[@]}" || exit 1
    fi
    exec python3 "$@"
)
source "$0"
"""


def run_stage(
    installation: GitNetBoxInstallation, stage: PinnedStage, *,
    systemd: SystemdServices, runner: Callable = run_managed,
    services: ServiceCredentials | None = None,
    inspector: Callable = inspect_git_installation,
    checkout: Callable = checkout_pinned_stage,
    base_python: Callable = resolve_base_python,
    prepare_script: Callable[[GitNetBoxInstallation], dict[str, str]] | None = None,
) -> GitNetBoxInstallation:
    """Run a stage after verified backup and under the shared exclusive lock.

    Do not restart writers or roll back on failure. The caller must report
    the recovery point and retain maintenance state.
    """
    root = installation.root
    require_quiesced_writers(systemd)
    selected_python = base_python(installation, runner=runner)
    checkout(root, stage, expected_commit=installation.commit,
             runner=runner, inspector=inspector)
    live = inspector(root)
    if (live.root != root or live.commit != stage.commit
            or live.version != stage.version or live.python != installation.python
            or live.python_version != installation.python_version):
        raise UpgradeExecutionError('Stage checkout or selected Python changed')
    script = root / 'upgrade.sh'
    if script.resolve() != script or not script.is_file():
        raise UpgradeExecutionError('NetBox upgrade script is missing or unsafe')
    env = upgrade_environment(selected_python)
    if prepare_script is not None:
        require_quiesced_writers(systemd)
        env.update(prepare_script(live))
    commands = (
        ('upgrade script', ['/bin/bash', str(script)], 3600),
        ('Django system check', [str(live.python), str(root / 'netbox/manage.py'),
                                 'check'], 120),
        ('migration check', [str(live.python), str(root / 'netbox/manage.py'),
                             'migrate', '--check'], 120),
    )
    credentials = services.selected() if services is not None else {}
    for label, command, timeout in commands:
        require_quiesced_writers(systemd)
        options = dict(runner=runner, timeout=timeout, cwd=root,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if credentials and label == 'upgrade script':
            with os.fdopen(os.memfd_create('netbox-ops'), 'w+b') as stream:
                for key, value in credentials.items():
                    stream.write(f'{key}={value}\0'.encode('utf-8'))
                stream.seek(0)
                run_checked('netbox.' + label, ['/bin/bash', '-c', _SERVICE_SCRIPT, str(script)],
                            env=env, stdin=stream, **options)
        else:
            run_checked('netbox.' + label, command, env=env | credentials,
                        stdin=subprocess.DEVNULL, **options)
    require_quiesced_writers(systemd)
    final = inspector(root)
    if (final.root != root or final.commit != stage.commit
            or final.version != stage.version or final.python != installation.python
            or final.python_version != installation.python_version):
        raise UpgradeExecutionError('NetBox stage changed during upgrade')
    return final
