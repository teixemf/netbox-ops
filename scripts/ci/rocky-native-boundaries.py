"""Disposable Rocky CI checks for actual native dependency execution."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import zipfile
from pathlib import Path
from unittest.mock import patch

PRODUCT = Path('/opt/netbox-ops')
ROOT = Path('/opt/netbox')
PYTHON = Path('/usr/bin/python3.12')
PIN = 'python-ldap==3.4.8'
PREFIX = 'nbo-ci-parent-'
HOSTILE_NAMES = (
    'NETBOX_DB_PASSWORD', 'NETBOX_SECRET_KEY', 'PIP_INDEX_URL',
    'PIP_EXTRA_INDEX_URL', 'PYTHONPATH', 'CC', 'CFLAGS', 'LDFLAGS', 'LD_PRELOAD',
)
UNIT = re.compile(r'netbox-ops-ldap-[0-9a-f]{16}\.service')
UNIT_PROPERTIES = {
    'DynamicUser': 'yes',
    'NoNewPrivileges': 'yes',
    'ProtectSystem': 'strict',
    'ProtectHome': 'yes',
    'PrivateTmp': 'yes',
    'PrivateDevices': 'yes',
    'ProtectProc': 'invisible',
    'RestrictSUIDSGID': 'yes',
    'KillMode': 'control-group',
    'LimitFSIZE': '16777216',
}
TOOL_ENV = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': '/root', 'LANG': 'C.UTF-8'}
PHASE = 'guard'

EXTENSION = r"""
#include <Python.h>
static PyObject *compiled(PyObject *self, PyObject *ignored) {
    return PyLong_FromLong(47);
}
static PyMethodDef methods[] = {
    {"compiled", compiled, METH_NOARGS, NULL}, {NULL, NULL, 0, NULL}
};
static struct PyModuleDef module = {
    PyModuleDef_HEAD_INIT, "_rocky_ci_probe", NULL, -1, methods
};
PyMODINIT_FUNC PyInit__rocky_ci_probe(void) {
    return PyModule_Create(&module);
}
"""

# This executable runs only for our fixed extension target. It observes the
# exact argv and inherited environment immediately before execv of real GCC.
COMPILER = r"""
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
extern char **environ;
static const char *names[] = { HOSTILE_NAMES, NULL };
int main(int argc, char **argv) {
    for (int i = 0; names[i]; ++i) {
        if (getenv(names[i])) return 61;
    }
    for (int i = 0; i < argc; ++i) {
        if (strstr(argv[i], "nbo-ci-parent-")) return 62;
    }
    for (char **item = environ; *item; ++item) {
        if (strstr(*item, "nbo-ci-parent-")) return 63;
    }
    argv[0] = "/usr/bin/gcc";
    puts("controlled compiler boundary passed");
    if (fflush(stdout) != 0) return 64;
    execv(argv[0], argv);
    return 65;
}
"""

# A dependency-free PEP 517 backend, confined to this tiny build. Only its
# fixed extension uses the compiler guard. The wheel is installed by pip.
BACKEND = r"""
import base64
import csv
import hashlib
import io
import os
import subprocess
import sys
import sysconfig
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOSTILE = HOSTILE_NAMES
PREFIX = "nbo-ci-parent-"
DIST = "rocky_ci_probe-1.0.dist-info"

def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    assert not set(HOSTILE).intersection(os.environ)
    assert not any(PREFIX in value for value in os.environ.values())
    assert not any(PREFIX in arg for arg in sys.argv)
    if (config_settings or {}).get("transient") == "yes":
        assert os.geteuid() != 0
        status = Path("/proc/self/status").read_text().splitlines()
        assert "NoNewPrivs:\t1" in status
        assert os.environ["PATH"] == "/usr/bin:/bin"
        for path in ("/opt/netbox/netbox", "/etc/netbox-ops", "/var/lib/netbox-ops"):
            assert not os.access(path, os.R_OK)
        print("controlled transient backend uid and restrictions passed", flush=True)
    tag = "cp312-cp312-linux_x86_64"
    filename = "rocky_ci_probe-1.0-" + tag + ".whl"
    extension = "_rocky_ci_probe" + sysconfig.get_config_var("EXT_SUFFIX")
    with tempfile.TemporaryDirectory() as temp:
        target = Path(temp, extension)
        subprocess.run(
            [str(HERE / "compiler"), "-shared", "-fPIC",
             "-I" + sysconfig.get_path("include"), str(HERE / "extension.c"),
             "-o", str(target)], check=True, timeout=30
        )
        files = {
            extension: target.read_bytes(),
            DIST + "/METADATA": b"Metadata-Version: 2.1\nName: rocky-ci-probe\nVersion: 1.0\n",
            DIST + "/WHEEL": (
                f"Wheel-Version: 1.0\nRoot-Is-Purelib: false\nTag: {tag}\n"
            ).encode(),
        }
        records = io.StringIO(newline="")
        writer = csv.writer(records)
        for name, body in files.items():
            digest = base64.urlsafe_b64encode(hashlib.sha256(body).digest()).rstrip(b"=").decode()
            writer.writerow((name, "sha256=" + digest, len(body)))
        writer.writerow((DIST + "/RECORD", "", ""))
        files[DIST + "/RECORD"] = records.getvalue().encode()
        with zipfile.ZipFile(Path(wheel_directory, filename), "x") as wheel:
            for name, body in files.items():
                wheel.writestr(name, body)
    print("controlled Python build backend passed", flush=True)
    return filename
"""

# The equivalent transient build writes the wheel into its private temporary
# directory and reports only a fixed response. No guest or host secrets leave it.
TRANSIENT_PROBE = r"""
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

source = Path(sys.argv[1])
assert os.geteuid() != 0
with tempfile.TemporaryDirectory() as temp:
    result = subprocess.run(
        [sys.executable, "-I", "-m", "pip", "--isolated", "wheel", "--no-index",
         "--no-deps", "--no-build-isolation", "--no-cache-dir", "-v",
         "--config-settings=transient=yes",
         "--wheel-dir", temp, str(source)],
        cwd=temp, capture_output=True, check=True, timeout=120
    )
    output = result.stdout + result.stderr
    for marker in (b"controlled transient backend uid and restrictions passed",
                   b"controlled Python build backend passed",
                   b"controlled compiler boundary passed"):
        assert marker in output
    assert b"nbo-ci-parent-" not in output
    wheel, = Path(temp).glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        binary, = (name for name in archive.namelist() if name.endswith(".so"))
        assert archive.read(binary).startswith(b"\x7fELF")
        assert all(b"nbo-ci-parent-" not in archive.read(name) for name in archive.namelist())
print("controlled transient native descendant passed")
"""


def checked(arguments, *, timeout=60, **kwargs):
    return subprocess.run(arguments, check=True, capture_output=True, env=TOOL_ENV,
                          stdin=subprocess.DEVNULL, timeout=timeout, **kwargs).stdout


def guard():
    marker = Path('/run/netbox-ops-ci-e2e')
    assert os.geteuid() == 0 and not marker.is_symlink()
    assert marker.stat().st_uid == 0 and stat.S_IMODE(marker.stat().st_mode) == 0o400
    assert marker.read_text().strip() == 'netbox-ci-e2e'
    assert checked(['/usr/bin/systemd-detect-virt', '--vm']).strip() in (b'kvm', b'qemu')
    assert checked(['/usr/sbin/getenforce']).strip() == b'Enforcing'
    assert Path('/etc/os-release').read_text().splitlines().count('ID="rocky"') == 1
    assert not any(name in os.environ for name in ('GH_TOKEN', 'GITHUB_TOKEN', 'SSH_AUTH_SOCK'))
    assert PRODUCT.stat().st_uid == 0 and not PRODUCT.stat().st_mode & 0o022


def no_canaries(data):
    assert PREFIX.encode() not in data


def report_failure(reason, status=None):
    detail = f' status={status}' if type(status) is int and -255 <= status <= 255 else ''
    print(f'FAIL: Rocky native boundary / {PHASE} reason={reason}{detail}', flush=True)


def prepare_source(source, run_managed, isolated):
    source.mkdir(mode=0o755)
    source.chmod(0o755)
    (source / 'extension.c').write_text(EXTENSION)
    names = ', '.join(f'"{name}"' for name in HOSTILE_NAMES)
    (source / 'compiler.c').write_text(COMPILER.replace('HOSTILE_NAMES', names))
    (source / 'backend.py').write_text(BACKEND.replace('HOSTILE_NAMES', repr(HOSTILE_NAMES)))
    (source / 'pyproject.toml').write_text(
        '[build-system]\nrequires = []\nbuild-backend = "backend"\nbackend-path = ["."]\n'
    )
    for path in source.iterdir():
        path.chmod(0o644)
    command = ['/usr/bin/gcc', '-O2', str(source / 'compiler.c'), '-o', str(source / 'compiler')]
    result = run_managed(command, env=isolated(), timeout=30, check=True, capture_output=True)
    no_canaries(result.stdout + result.stderr)
    (source / 'compiler').chmod(0o755)


def wheel_binary(wheel, module):
    with zipfile.ZipFile(wheel) as archive:
        members = archive.infolist()
        assert len(members) <= 256 and sum(member.file_size for member in members) <= 16 * 1024**2
        assert archive.testzip() is None
        binary, = (member for member in members
                   if re.fullmatch(rf'{module}\.[A-Za-z0-9_-]+\.so', member.filename))
        result = archive.read(binary)
        assert result.startswith(b'\x7fELF')
        for member in members:
            no_canaries(archive.read(member))
    return result


def compiler_boundary(work, source, live, run_managed, isolated):
    output = work / 'compiled'
    output.mkdir()
    command = [str(live.python), '-I', '-m', 'pip', '--isolated', 'wheel', '--no-index',
               '--no-deps', '--no-build-isolation', '--no-cache-dir', '-v',
               '--wheel-dir', str(output), str(source)]
    no_canaries(repr(command).encode())
    result = run_managed(command, env=isolated(), cwd=work, timeout=150,
                         check=True, stdin=subprocess.DEVNULL, capture_output=True)
    logs = result.stdout + result.stderr
    no_canaries(logs)
    assert all(marker in logs for marker in (
        b'controlled Python build backend passed', b'controlled compiler boundary passed'
    ))
    wheel, = output.glob('*.whl')
    wheel_binary(wheel, '_rocky_ci_probe')
    venv = work / 'compiler-venv'
    checked([str(PYTHON), '-I', '-m', 'venv', str(venv)])
    python = str(venv / 'bin/python')
    checked([python, '-I', '-m', 'pip', '--isolated', 'install', '--no-index', '--no-deps', str(wheel)])
    checked([python, '-I', '-c', 'import _rocky_ci_probe; assert _rocky_ci_probe.compiled() == 47'])
    print('PASS: real GCC extension built by pip and imported; controlled backend, compiler boundary and artifact clean',
          flush=True)


class LauncherObservation:
    def __init__(self, isolated):
        self.isolated = isolated
        self.launch = None
        self.started = threading.Event()
        self.done = threading.Event()
        self.verified = False

    def audit(self, event, arguments):
        if event != 'subprocess.Popen':
            return
        executable, command, _cwd, env = arguments
        if not isinstance(command, (list, tuple)):
            return
        no_canaries(repr((executable, command)).encode())
        no_canaries(repr(env if env is not None else os.environ).encode())
        if executable != '/usr/bin/systemd-run':
            return
        assert env == self.isolated() and self.launch is None
        unit = command[5].removeprefix('--unit=')
        assert UNIT.fullmatch(unit)
        ci_env = command.index('/usr/bin/env')
        assert command[ci_env:ci_env + 7] == [
            '/usr/bin/env', '-i', 'PATH=/usr/bin:/bin', 'HOME=/tmp',
            'LANG=C.UTF-8', 'PIP_CONFIG_FILE=/dev/null', 'PIP_NO_CACHE_DIR=1',
        ]
        for name, value in UNIT_PROPERTIES.items():
            assert f'--property={name}={value}' in command
        assert '--property=RuntimeMaxSec=300' in command
        assert '--property=TimeoutStopSec=10' in command
        assert command[-2:] == [PIN, 'https://pypi.org/simple']
        self.launch = (unit, tuple(command[:ci_env + 7]))
        self.started.set()

    def observe(self):
        if not self.started.wait(10):
            return
        unit, _ = self.launch
        fields = ['ActiveState', 'MainPID', *UNIT_PROPERTIES]
        request = ['/usr/bin/systemctl', 'show', '-p', ','.join(fields), unit]
        while not self.done.is_set():
            try:
                status = dict(line.split('=', 1) for line in checked(request, timeout=3).decode().splitlines())
                if (status['ActiveState'] in {'active', 'activating'}
                        and int(status['MainPID']) > 0
                        and all(status.get(key) == value for key, value in UNIT_PROPERTIES.items())):
                    self.verified = True
                    return
            except (OSError, KeyError, ValueError, subprocess.SubprocessError):
                pass
            self.done.wait(0.2)


def collected(unit):
    result = subprocess.run(
        ['/usr/bin/systemctl', 'show', '-p', 'LoadState', '-p', 'ActiveState', unit],
        capture_output=True, env=TOOL_ENV, stdin=subprocess.DEVNULL, timeout=5, check=False,
    )
    fields = result.stdout.splitlines()
    assert result.returncode in (0, 1)
    assert b'LoadState=not-found' in fields and b'ActiveState=inactive' in fields


def journal_lifecycle(unit):
    fields = ['MESSAGE_ID', 'UNIT', '_PID']
    log = checked(['/usr/bin/journalctl', '-q', '--no-pager', '-b', '-o', 'json',
                   '--output-fields=' + ','.join(fields), '_PID=1', f'UNIT={unit}'])
    no_canaries(log)
    records = [json.loads(line) for line in log.splitlines()]
    assert any(record.get('MESSAGE_ID') == '39f53479d3a045ac8e11786248231fbf'
               and record.get('UNIT') == unit and record.get('_PID') == '1' for record in records)


def launcher_error_category(stderr):
    detail = stderr[:4096].lower()
    _, manager_rejection, reply = detail.partition(b'failed to start transient service unit:')
    if manager_rejection:
        reply = reply.split(b'\n', 1)[0].strip()
        if any(text in reply for text in (b'selinux policy denies access', b'failed to open the selinux avc',
                                          b'failed to get current context')):
            return 'manager-selinux'
        if any(text in reply for text in (b'access denied', b'permission denied', b'authentication required',
                                          b'operation not permitted', b'accessdenied')):
            return 'manager-access'
        missing = re.fullmatch(rb'unit ([a-z0-9_.@-]+) (?:not found|not loaded|does not exist)\.?', reply)
        if missing:
            return {
                b'sysinit.target': 'manager-sysinit-missing',
                b'basic.target': 'manager-basic-missing',
                b'system.slice': 'manager-system-slice-missing',
                b'systemd-journald.socket': 'manager-journal-socket-missing',
            }.get(missing[1], 'manager-unit-missing')
        if b'unit is masked' in reply or re.fullmatch(rb'unit [a-z0-9_.@-]+ is masked\.?', reply):
            return 'manager-unit-masked'
        if any(text in reply for text in (b'transaction contains conflicting jobs',
                                          b'transaction order is cyclic', b'is destructive',
                                          b'already exists', b'only be requested by dependency')):
            return 'manager-unit-conflict'
        if any(text in reply for text in (b'bad unit file setting', b'unknown property', b'no such property',
                                          b'invalid argument', b'invalid setting', b'not loaded properly',
                                          b'operation not supported', b'cannot set property')):
            return 'manager-setting'
        if any(text in reply for text in (b'read-only file system', b'no space left on device',
                                          b'input/output error', b'cannot allocate memory')):
            return 'manager-resources'
        return 'manager-rejected'
    if b'failed to connect to bus' in detail:
        return 'manager-bus'
    if b'calledprocesserror' in detail and b'returned non-zero exit status' in detail:
        return 'child-subprocess-exit'
    if b'timeoutexpired' in detail:
        return 'child-timeout'
    if b'permission denied' in detail:
        return 'permission-denied'
    if b'no such file or directory' in detail:
        return 'file-missing'
    return 'unrecognized' if detail else 'empty'


def launcher_unit_result(unit):
    fields = ['MESSAGE_ID', 'UNIT', '_PID', 'EXIT_CODE', 'EXIT_STATUS', 'UNIT_RESULT']
    if not UNIT.fullmatch(unit):
        return 'invalid-unit', 'none'
    try:
        data = checked(['/usr/bin/journalctl', '-q', '--no-pager', '-b', '-n', '16', '-o', 'json',
                        '--output-fields=' + ','.join(fields), '_PID=1', f'UNIT={unit}'], timeout=5)
        if len(data) > 16384:
            return 'oversize', 'none'
        records = [json.loads(line) for line in data.splitlines()]
    except (OSError, ValueError, subprocess.SubprocessError):
        return 'unavailable', 'none'
    result = status = 'none'
    for record in records:
        if not isinstance(record, dict) or record.get('UNIT') != unit or record.get('_PID') != '1':
            continue
        message = record.get('MESSAGE_ID')
        outcome = record.get('UNIT_RESULT')
        if message == 'd9b373ed55a64feb8242e02dbe79a49c' and outcome in (
                'resources', 'protocol', 'timeout', 'exit-code', 'signal', 'core-dump', 'start-limit-hit'):
            result = outcome
        code = record.get('EXIT_STATUS')
        if (message == '98e322203f7a4ed290d09fe03c09fe15' and record.get('EXIT_CODE') == 'exited'
                and isinstance(code, str) and re.fullmatch(r'[0-9]{1,3}', code) and int(code) <= 255):
            status = str(int(code))
    return result, status


def ldap_boundary(work, source, live, run_managed, isolated, builder, stop):
    global PHASE
    PHASE = 'LDAP launcher and wheel build'
    observation = LauncherObservation(isolated)
    observer = threading.Thread(target=observation.observe, daemon=True)
    observer.start()

    def audit(event, arguments):
        if not observation.done.is_set():
            observation.audit(event, arguments)

    def observe_builder(command, **kwargs):
        result = run_managed(command, **kwargs)
        if result.returncode and observation.launch:
            unit_result, exit_status = launcher_unit_result(observation.launch[0])
            category = launcher_error_category(result.stderr)
            print(f'LDAP launcher evidence: category={category} unit-result={unit_result} unit-exit={exit_status}',
                  flush=True)
        return result

    sys.addaudithook(audit)
    try:
        try:
            wheel = builder(PIN, live, work, isolated=True, runner=observe_builder)
        finally:
            observation.done.set()
            observer.join(12)
        PHASE = 'LDAP live unit observation'
        assert observation.launch and observation.verified
        unit, launch = observation.launch
        PHASE = 'LDAP unit collection'
        collected(unit)
        PHASE = 'LDAP journal lifecycle'
        journal_lifecycle(unit)
        PHASE = 'LDAP wheel structure and link verification'
        binary = wheel_binary(wheel, '_ldap')
        elf = work / 'ldap-built.so'
        elf.write_bytes(binary)
        link = checked(['/usr/bin/readelf', '-d', str(elf)])
        assert re.search(rb'\[libldap[^]]*\.so[^]]*\]', link) and b'libsasl2.so' in link
        with wheel.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        print(f'PASS: actual isolated python-ldap 3.4.8 wheel SHA-256 {digest}', flush=True)
        PHASE = 'LDAP controlled transient compiler'
        probe = 'netbox-ops-ci-native-' + secrets.token_hex(8) + '.service'
        command = [f'--unit={probe}' if item == f'--unit={unit}' else item for item in launch]
        try:
            result = run_managed([*command, str(live.python), '-I', '-c', TRANSIENT_PROBE, str(source)],
                                 env=isolated(), timeout=165, check=True,
                                 stdin=subprocess.DEVNULL, capture_output=True)
            no_canaries(result.stdout + result.stderr)
            assert result.stdout == b'controlled transient native descendant passed\n'
            collected(probe)
        finally:
            stop(probe, isolated=True)
        print('PASS: real DynamicUser LDAP launcher, live properties and collection; controlled native descendant probe passed')
    finally:
        if observation.launch:
            stop(observation.launch[0], isolated=True)

    PHASE = 'LDAP independent wheel installation and import'
    venv = work / 'ldap-venv'
    checked([str(PYTHON), '-I', '-m', 'venv', str(venv)])
    python = str(venv / 'bin/python')
    pip = [python, '-I', '-m', 'pip', '--isolated']
    checked([*pip, 'install', '--no-input', '--no-cache-dir', '--retries', '0',
             '--index-url', 'https://pypi.org/simple', '--only-binary=:all:', '--no-deps',
             'pyasn1==0.6.1', 'pyasn1-modules==0.4.2'])
    checked([*pip, 'install', '--no-index', '--no-deps', str(wheel)])
    checked([*pip, 'check'])
    checked([python, '-I', '-c',
             'import _ldap, ldap, sys; from pathlib import Path; '
             'assert ldap.__version__ == "3.4.8"; '
             'assert Path(_ldap.__file__).is_relative_to(Path(sys.prefix))'])
    print('PASS: independently installed LDAP wheel imported from fresh disposable venv')


def main():
    global PHASE
    guard()
    sys.path.insert(0, str(PRODUCT))
    from netbox_ops.migration_environment import isolated_dependency_environment
    from netbox_ops.upgrade_combined import _build_ldap_wheel, _stop_ldap_builder
    from netbox_ops.upgrade_diagnostics import CommandFailure
    from netbox_ops.upgrade_discovery import inspect_git_installation
    from netbox_ops.upgrade_execution import UpgradeExecutionError
    from netbox_ops.upgrade_process import run_managed

    live = inspect_git_installation(ROOT, isolated=True)
    assert live is not None and live.python == ROOT / 'venv/bin/python'
    canaries = {name: PREFIX + secrets.token_hex(16) for name in HOSTILE_NAMES}
    with tempfile.TemporaryDirectory(prefix='rocky-native-', dir='/opt') as directory:
        parent = Path(directory)
        parent.chmod(0o755)
        source = parent / 'source'
        work = parent / 'private'
        work.mkdir(mode=0o700)
        with patch.dict(os.environ, canaries):
            PHASE = 'managed compiler'
            prepare_source(source, run_managed, isolated_dependency_environment)
            compiler_boundary(work, source, live, run_managed, isolated_dependency_environment)
            try:
                ldap_boundary(work, source, live, run_managed, isolated_dependency_environment,
                              _build_ldap_wheel, _stop_ldap_builder)
            except CommandFailure as error:
                report_failure(f'managed-{error.reason}', error.code)
                return 1
            except UpgradeExecutionError as error:
                reason = {
                    'Cannot verify isolated LDAP wheel executables': 'executable-trust',
                    'Cannot verify cleanup of temporary LDAP wheel builder': 'unit-cleanup',
                }.get(str(error), 'product-validation')
                report_failure(reason)
                return 1
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except AssertionError:
        report_failure('assertion')
        raise SystemExit(1) from None
    except subprocess.CalledProcessError as error:
        report_failure('command-exit', error.returncode)
        raise SystemExit(1) from None
    except subprocess.TimeoutExpired:
        report_failure('command-timeout')
        raise SystemExit(1) from None
    except OSError:
        report_failure('os-error')
        raise SystemExit(1) from None
    except Exception:
        report_failure('unexpected')
        raise SystemExit(1) from None
