"""Run upgrade management commands and publish unprivileged static output."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path

from .migration_environment import run_isolated_discovery
from .restore_environment import RuntimeErrorSafe, run_application
from .upgrade_diagnostics import CommandFailure
from .upgrade_execution import UpgradeExecutionError
from .upgrade_process import ManagedOutputError, ManagedProcessError, UpgradeInterrupted, run_managed

_STATIC_PROBE = """
import os
os.environ['DJANGO_SETTINGS_MODULE'] = 'netbox.settings'
from django.conf import settings
if settings.STORAGES['staticfiles']['BACKEND'] != 'django.contrib.staticfiles.storage.StaticFilesStorage':
    raise SystemExit(1)
print(os.path.abspath(settings.STATIC_ROOT))
"""

_COLLECT_STATIC = """
import os
import sys
os.environ['DJANGO_SETTINGS_MODULE'] = 'netbox.settings'
from django.conf import settings
if settings.STORAGES['staticfiles']['BACKEND'] != 'django.contrib.staticfiles.storage.StaticFilesStorage':
    raise SystemExit(1)
if os.path.abspath(settings.STATIC_ROOT) != sys.argv[1]:
    raise SystemExit(1)
settings.STATIC_ROOT = sys.argv[2]
import django
django.setup()
from django.core.management import call_command
call_command('collectstatic', interactive=False, verbosity=0)
"""


def _run(runtime, arguments, environment, operation, label, runner, timeout, capture=False, mounts=()):
    command_id = operation + '.' + label
    try:
        result = run_application(runtime, arguments, environment=environment,
                                 runner=runner, timeout=timeout, capture=capture, mounts=mounts)
    except UpgradeInterrupted:
        raise CommandFailure(command_id, 'interrupted') from None
    except subprocess.TimeoutExpired:
        raise CommandFailure(command_id, 'timeout', timeout=timeout) from None
    except ManagedProcessError:
        raise CommandFailure(command_id, 'descendants') from None
    except (ManagedOutputError, UnicodeError):
        raise CommandFailure(command_id, 'output') from None
    except (OSError, RuntimeErrorSafe):
        raise CommandFailure(command_id, 'unavailable') from None
    if result.returncode:
        raise CommandFailure(command_id, 'exit', code=result.returncode)
    return result.stdout if capture else None


def static_destination(runtime, root: Path, environment, *, runner=run_managed, mounts=()) -> Path:
    output = _run(runtime, ['-c', _STATIC_PROBE], environment, 'plugin', 'static collection',
                  runner, 60, capture=True, mounts=mounts)
    target = Path(output.strip())
    if target not in (root / 'static', root / 'netbox/static'):
        raise UpgradeExecutionError('Cannot verify the NetBox static files destination')
    try:
        for directory in (target.parent, *target.parent.parents):
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                raise ValueError
        if target.is_symlink() or (target.exists() and not target.is_dir()):
            raise ValueError
    except (OSError, ValueError):
        raise UpgradeExecutionError('Cannot verify the NetBox static files destination') from None
    return target


def _copy_static(source_fd: int, destination: Path, uid: int) -> None:
    for name in os.listdir(source_fd):
        original = os.stat(name, dir_fd=source_fd, follow_symlinks=False)
        if original.st_uid != uid or original.st_mode & 0o7000:
            raise ValueError
        mode = original.st_mode
        flags = os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY
        if stat.S_ISDIR(mode):
            flags |= os.O_DIRECTORY
        elif not stat.S_ISREG(mode) or original.st_nlink != 1:
            raise ValueError
        fd = os.open(name, flags, dir_fd=source_fd)
        target = destination / name
        try:
            if os.fstat(fd) != original:
                raise ValueError
            if stat.S_ISDIR(mode):
                target.mkdir(mode=0o755)
                _copy_static(fd, target, uid)
            else:
                with os.fdopen(os.dup(fd), 'rb') as src, target.open('xb') as dst:
                    shutil.copyfileobj(src, dst)
                target.chmod(0o644)
                after = os.fstat(fd)
                if (after.st_mtime_ns, after.st_ctime_ns, after.st_size) != (
                        original.st_mtime_ns, original.st_ctime_ns, original.st_size):
                    raise ValueError
        finally:
            os.close(fd)


def _publish_static(target: Path, previous: Path, replacement: Path) -> None:
    had_previous = target.exists()
    if had_previous:
        target.rename(previous)
    published = False
    try:
        replacement.rename(target)
        published = True
        if Path('/sys/fs/selinux/enforce').exists():
            run_isolated_discovery(
                ['/usr/sbin/restorecon', '-R', str(target)],
                runner=subprocess.run, check=True, timeout=120,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
    except BaseException:
        if published:
            target.rename(replacement)
        if had_previous:
            previous.rename(target)
        raise


def _collect_static(runtime, root, environment, operation, runner):
    destination = static_destination(runtime, root, environment, runner=runner)
    try:
        with tempfile.TemporaryDirectory(prefix='.nbo-static-', dir=destination.parent) as temp:
            scratch = Path(temp)
            scratch.chmod(0o711)
            output, replacement = scratch / 'output', scratch / 'replacement'
            output.mkdir(mode=0o700)
            os.chown(output, runtime.uid, runtime.gid)
            replacement.mkdir(mode=0o755)
            _run(runtime, ['-c', _COLLECT_STATIC, str(destination), str(output)], environment,
                 operation, 'static collection', runner, 1800)
            fd = os.open(output, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                _copy_static(fd, replacement, runtime.uid)
            finally:
                os.close(fd)
            if not any(replacement.iterdir()):
                raise ValueError
            _publish_static(destination, scratch / 'previous', replacement)
    except (OSError, ValueError, subprocess.SubprocessError, RecursionError):
        raise UpgradeExecutionError('Cannot safely publish NetBox static files') from None


def management_command(runtime, root, args, environment, *, operation, label, runner=run_managed, timeout=1800):
    if args[0] == 'collectstatic':
        return _collect_static(runtime, root, environment, operation, runner)
    return _run(runtime, [str(runtime.working_directory / 'manage.py'), *args],
                environment, operation, label, runner, timeout)


def application_probe(runtime, program, environment, *, label, runner=run_managed):
    return _run(runtime, ['-c', program], environment, 'plugin', label, runner, 120, capture=True)
