"""Execute one pinned NetBox stage inside the caller's maintenance window."""
from __future__ import annotations

import contextvars
import hashlib
import json
import os
import re
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from .migration_environment import ServiceCredentials, trusted_discovery_executable
from .upgrade_application import management_command
from .upgrade_checkout import checkout_pinned_stage
from .upgrade_discovery import GitNetBoxInstallation, inspect_git_installation
from .upgrade_execution import UpgradeExecutionError
from .upgrade_messages import UpgradeMessage
from .upgrade_diagnostics import run_checked
from .upgrade_process import run_managed, upgrade_signals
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


_REVIEWED_SCRIPTS = frozenset({
    '0b2cd383b40920355ab277c7ce783d29803edbae',  # NetBox 4.0
    'a4db8774755bfdb1fbfbde340fe784fd5532c619',  # NetBox 4.1 and 4.2
    '75a3ffc7f71cf031b68b55abad38e90aba515f75',  # NetBox 4.2.8 through 4.4
    'ac4788defc380ce21aa5ab7ac00eb8ed27da83cc',  # NetBox 4.5
    'f6dbd23a6e235ae115b85c644650a52fb05e3576',  # NetBox 4.6
    'fccc9e803e53ffd4e174b407ce57c76adb955466',  # NetBox 4.7
})
_MANAGEMENT = (
    ('migrate',), ('trace_paths', '--no-input'), ('collectstatic', '--no-input'),
    ('remove_stale_contenttypes', '--no-input'), ('reindex', '--lazy'), ('clearsessions',),
)


def reviewed_upgrade_commands(blob: str) -> tuple[tuple[str, ...], ...]:
    if blob not in _REVIEWED_SCRIPTS:
        raise UpgradeExecutionError(UpgradeMessage(
            'Target upgrade script has an unverified Django command boundary', 'credential_script_unverified'))
    if blob == 'fccc9e803e53ffd4e174b407ce57c76adb955466':
        return (*_MANAGEMENT[:2], ('rebuild_config_context_cache',), *_MANAGEMENT[2:])
    return _MANAGEMENT


_SCRIPT_CLIENT = """
import json
import socket
import sys
with socket.socket(socket.AF_UNIX) as client:
    client.connect(sys.argv[1])
    client.sendall(json.dumps(sys.argv[2:]).encode())
    client.shutdown(socket.SHUT_WR)
    if client.recv(1) != b'0':
        sys.exit(1)
"""
_DISPATCH_SCRIPT = """
nbo_python=$1
nbo_client=$2
nbo_socket=$3
nbo_source=$4
shift 4
python3() (
    if [[ "$1" == netbox/manage.py ]]; then
        shift
        exec "$nbo_python" -I -S -c "$nbo_client" "$nbo_socket" "$@"
    fi
    exec python3 "$@"
)
source "$nbo_source"
"""


@contextmanager
def _management_socket(allowed, dispatch):
    """Keep the upstream script and its tools outside the credential context."""
    completed = []
    errors = []
    stopping = threading.Event()
    busy = threading.Event()
    with (tempfile.TemporaryDirectory(prefix='nbo-stage-') as scratch,
          socket.socket(socket.AF_UNIX) as server, upgrade_signals() as cancel):
        path = str(Path(scratch) / 'manage')
        server.bind(path)
        server.listen(1)
        server.settimeout(0.1)

        def serve():
            while not stopping.is_set():
                try:
                    client, _ = server.accept()
                except TimeoutError:
                    continue
                busy.set()
                try:
                    with client:
                        client.settimeout(2)
                        _, uid, _ = struct.unpack('3i', client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                        with client.makefile('rb') as stream:
                            request = stream.read(4097)
                        if uid != 0 or len(request) > 4096 or len(completed) >= len(allowed):
                            raise ValueError
                        args = allowed[len(completed)]
                        if json.loads(request) != list(args):
                            raise ValueError
                        dispatch(list(args))
                        completed.append(args)
                        client.sendall(b'0')
                except (OSError, ValueError, RecursionError):
                    errors.append(UpgradeExecutionError('Upstream NetBox management command dispatch failed'))
                    return
                except BaseException as exc:
                    errors.append(exc)
                    return
                finally:
                    busy.clear()

        worker = threading.Thread(target=contextvars.copy_context().run, args=(serve,))
        worker.start()
        try:
            yield path
        finally:
            stopping.set()
            if busy.is_set() and len(completed) != len(allowed):
                cancel.requested = True
            worker.join()
            if errors:
                raise errors[0]
        if tuple(completed) != allowed:
            raise UpgradeExecutionError('Upstream NetBox management commands did not complete')


def _verified_script_bytes(script: Path) -> bytes:
    with os.fdopen(os.open(script, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or info.st_mode & 0o022 or not 0 < info.st_size <= 65536):
            raise UpgradeExecutionError('NetBox upgrade script is missing or unsafe')
        raw = stream.read(65537)
        if len(raw) != info.st_size:
            raise UpgradeExecutionError('NetBox upgrade script changed after credential preflight')
    return raw


def run_stage(
    installation: GitNetBoxInstallation, stage: PinnedStage, *,
    systemd: SystemdServices, runner: Callable = run_managed,
    services: ServiceCredentials | None = None,
    inspector: Callable = inspect_git_installation,
    checkout: Callable = checkout_pinned_stage,
    base_python: Callable = resolve_base_python,
    prepare_script: Callable[[GitNetBoxInstallation], dict[str, str]] | None = None,
    script_blob: str | None = None,
    revalidate: Callable | None = None,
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
    runtime = services.runtime() if services is not None else None
    if runtime is None:
        raise UpgradeExecutionError('Cannot run the upgrade script without a verified NetBox service account')
    raw = _verified_script_bytes(script)
    actual = hashlib.sha1(f'blob {len(raw)}\0'.encode() + raw, usedforsecurity=False).hexdigest()
    if actual != script_blob:
        raise UpgradeExecutionError('Target upgrade script changed after credential preflight')
    allowed = reviewed_upgrade_commands(actual)
    launcher = trusted_discovery_executable(sys.executable)

    def manage(args, label='management command'):
        require_quiesced_writers(systemd)
        if revalidate is not None:
            revalidate(live)
        management_command(runtime, root, args, services.selected(), operation='netbox',
                           label=label, runner=runner, timeout=3600 if label == 'management command' else 120)

    with (tempfile.TemporaryDirectory(prefix='nbo-script-') as scratch,
          _management_socket(allowed, manage) as endpoint):
        reviewed = Path(scratch) / 'upgrade.sh'
        reviewed.write_bytes(raw)
        run_checked('netbox.upgrade script',
                    ['/bin/bash', '-c', _DISPATCH_SCRIPT, str(script), launcher, _SCRIPT_CLIENT, endpoint,
                     str(reviewed)],
                    runner=runner, timeout=3600, cwd=root, env=env, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    manage(['check'], 'Django system check')
    manage(['migrate', '--check'], 'migration check')
    require_quiesced_writers(systemd)
    final = inspector(root)
    if (final.root != root or final.commit != stage.commit
            or final.version != stage.version or final.python != installation.python
            or final.python_version != installation.python_version):
        raise UpgradeExecutionError('NetBox stage changed during upgrade')
    return final
