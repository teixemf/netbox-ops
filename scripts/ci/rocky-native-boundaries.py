"""Disposable Rocky CI checks for actual native dependency execution."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import threading
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

PRODUCT = Path('/opt/netbox-ops')
ROOT = Path('/opt/netbox')
PYTHON = Path('/usr/bin/python3.12')
PIN = 'python-ldap==3.4.8'
PREFIX = 'nbo-ci-parent-'
PROTECTED_FILES = (
    ROOT / 'netbox/manage.py',
    Path('/etc/netbox-ops/.ci-native-probe'),
    Path('/var/lib/netbox-ops/.ci-native-probe'),
)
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
        for path in PROTECTED_FILES:
            assert not os.access(Path(path).parent, os.R_OK)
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

# Run inside the existing fresh venv. Snapshot around the native import alone
# so a library mapped at startup or by the Python wrapper cannot count.
LDAP_IMPORT_PROBE = r"""
def library_identity(abi):
    directory = Path('/usr/lib64')
    target = (directory / abi).resolve(strict=True)
    assert target.parent == directory
    info = target.stat()
    assert stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
    assert info.st_ino > 0
    return os.major(info.st_dev), os.minor(info.st_dev), info.st_ino

def mappings(expected):
    # Count any pre-existing segment, but require executable code after import.
    mapped = {}
    data = Path('/proc/self/maps').read_bytes()
    assert data.endswith(b'\n')
    for line in data.splitlines():
        match = re.fullmatch(
            rb'([0-9a-f]+)-([0-9a-f]+) ([r-][w-][x-][ps]) [0-9a-f]+ '
            rb'([0-9a-f]+):([0-9a-f]+) ([0-9]+)(?: +(.*))?', line)
        assert match is not None
        start, end, perms, major, minor, inode, path = match.groups()
        assert int(start, 16) < int(end, 16)
        identity = int(major, 16), int(minor, 16), int(inode)
        if identity in expected:
            assert path and path.startswith(b'/') and not path.endswith(b' (deleted)')
            mapped[identity] = mapped.get(identity, False) or perms[2:3] == b'x'
    return mapped

outcome = 'unexpected'
try:
    import os
    import re
    import stat
    import sys
    from pathlib import Path

    outcome = 'openldap-identity'
    openldap = library_identity('libldap.so.2')
    outcome = 'sasl-identity'
    sasl = library_identity('libsasl2.so.3')
    assert openldap != sasl
    expected = (openldap, sasl)
    outcome = 'maps-read'
    before = mappings(expected)
    outcome = 'openldap-preexisting'
    assert openldap not in before
    outcome = 'sasl-preexisting'
    assert sasl not in before
    outcome = 'native-import'
    import _ldap
    outcome = 'maps-read'
    loaded = mappings(expected)
    outcome = 'openldap-identity'
    assert library_identity('libldap.so.2') == openldap
    outcome = 'sasl-identity'
    assert library_identity('libsasl2.so.3') == sasl
    outcome = 'wrapper-import'
    import ldap

    outcome = 'version'
    assert ldap.__version__ == '3.4.8'
    outcome = 'origin'
    assert Path(_ldap.__file__).is_relative_to(Path(sys.prefix))
    outcome = 'sasl-capability'
    assert ldap.SASL_AVAIL
    outcome = 'openldap-mapping'
    assert loaded.get(openldap)
    outcome = 'sasl-mapping'
    assert loaded.get(sasl)
except Exception:
    print(outcome)
    raise SystemExit(1) from None
print('ok')
"""

LDAP_IMPORT_FAILURES = {
    f'{outcome}\n'.encode(): outcome for outcome in (
        'native-import', 'wrapper-import', 'maps-read', 'version', 'origin',
        'openldap-identity', 'sasl-identity', 'openldap-preexisting', 'sasl-preexisting',
        'sasl-capability', 'openldap-mapping', 'sasl-mapping', 'unexpected',
    )
}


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


def report_failure(status=None, *, outcome=None):
    detail = f' status={status}' if type(status) is int and -255 <= status <= 255 else ''
    if outcome is not None:
        detail += f' outcome={outcome}'
    print(f'FAIL: Rocky native boundary / {PHASE}{detail}', flush=True)


def verify_ldap_import(python):
    try:
        output = checked([python, '-I', '-c', LDAP_IMPORT_PROBE])
    except subprocess.CalledProcessError as error:
        outcome = 'invalid-outcome'
        output = error.stdout
        if error.returncode == 1 and isinstance(output, bytes) and len(output) <= 32:
            outcome = LDAP_IMPORT_FAILURES.get(output, outcome)
        report_failure(error.returncode, outcome=outcome)
        raise SystemExit(1) from None
    if output != b'ok\n':
        report_failure(outcome='invalid-outcome')
        raise SystemExit(1)


@contextmanager
def protected_path_probes():
    # These directories are installed only later. Use readable synthetic files
    # so the sandbox must deny a real access that succeeds outside the unit.
    directories = [path.parent for path in PROTECTED_FILES[1:]]
    with ExitStack() as cleanup:
        for path in PROTECTED_FILES[1:]:
            path.parent.mkdir(mode=0o700)
            cleanup.callback(path.parent.rmdir)
            with path.open('x') as probe:
                cleanup.callback(path.unlink)
                probe.write('Rocky CI protected path probe\n')
            path.chmod(0o644)
            path.parent.chmod(0o755)
        checked(['/usr/sbin/restorecon', '-RF', *map(str, directories)])
        checked(['/usr/sbin/runuser', '-u', 'netbox', '--', str(PYTHON), '-I', '-c',
                 'import os, sys; from pathlib import Path; '
                 'assert all(os.access(Path(p).parent, os.R_OK) and os.access(p, os.R_OK) '
                 'for p in sys.argv[1:])', *map(str, PROTECTED_FILES)])
        yield


def prepare_source(source, run_managed, isolated):
    source.mkdir(mode=0o755)
    source.chmod(0o755)
    (source / 'extension.c').write_text(EXTENSION)
    names = ', '.join(f'"{name}"' for name in HOSTILE_NAMES)
    (source / 'compiler.c').write_text(COMPILER.replace('HOSTILE_NAMES', names))
    backend = BACKEND.replace('HOSTILE_NAMES', repr(HOSTILE_NAMES))
    (source / 'backend.py').write_text(backend.replace('PROTECTED_FILES', repr(tuple(map(str, PROTECTED_FILES)))))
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
        assert command[1:5] == ['--quiet', '--wait', '--pipe', '--collect']
        unit = command[5].removeprefix('--unit=')
        assert UNIT.fullmatch(unit)
        ci_env = command.index('/usr/bin/env')
        assert command[ci_env:ci_env + 7] == [
            '/usr/bin/env', '-i', 'PATH=/usr/bin:/bin', 'HOME=/tmp',
            'LANG=C.UTF-8', 'PIP_CONFIG_FILE=/dev/null', 'PIP_NO_CACHE_DIR=1',
        ]
        for name, value in UNIT_PROPERTIES.items():
            assert f'--property={name}={value}' in command
        inaccessible, = (arg.split('=', 2)[2] for arg in command if arg.startswith('--property=InaccessiblePaths='))
        assert set(inaccessible.split()) == {'-' + str(path.parent) for path in PROTECTED_FILES}
        assert '--property=RuntimeMaxSec=300' in command
        assert '--property=TimeoutStopSec=10' in command
        assert command[-2:] == [PIN, 'https://pypi.org/simple']
        self.launch = (unit, tuple(command[:ci_env + 7]))
        self.started.set()

    def observe(self):
        if not self.started.wait(10):
            return
        unit, _ = self.launch
        fields = ['ActiveState', 'MainPID', 'InaccessiblePaths', *UNIT_PROPERTIES]
        request = ['/usr/bin/systemctl', 'show', '-p', ','.join(fields), unit]
        while not self.done.is_set():
            try:
                status = dict(line.split('=', 1) for line in checked(request, timeout=3).decode().splitlines())
                if (status['ActiveState'] in {'active', 'activating'}
                        and int(status['MainPID']) > 0
                        and {path.lstrip('-') for path in status['InaccessiblePaths'].split()}
                        == {str(path.parent) for path in PROTECTED_FILES}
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
    assert result.returncode in (0, 1)
    assert sorted(result.stdout.splitlines()) == [b'ActiveState=inactive', b'LoadState=not-found']


def verify_ldap_abi(link):
    needed = re.findall(rb'\(NEEDED\)[^\n\[]*\[([^\]\n]+)\]', link)
    ldap = [name for name in needed if name.rsplit(b'/', 1)[-1].startswith(b'libldap')]
    assert ldap == [b'libldap.so.2']


def ldap_boundary(work, source, live, run_managed, isolated, builder, stop):
    global PHASE
    PHASE = 'LDAP launcher and wheel build'
    observation = LauncherObservation(isolated)
    observer = threading.Thread(target=observation.observe, daemon=True)
    observer.start()

    def audit(event, arguments):
        if not observation.done.is_set():
            observation.audit(event, arguments)

    sys.addaudithook(audit)
    try:
        try:
            wheel = builder(PIN, live, work, isolated=True)
        finally:
            observation.done.set()
            observer.join(12)
        PHASE = 'LDAP live unit observation'
        assert observation.launch and observation.verified
        unit, launch = observation.launch
        PHASE = 'LDAP unit collection'
        collected(unit)
        # A successful waiting launcher returned a validated wheel, and this
        # exact unit was observed running with its restrictions and collected.
        print('PASS: actual LDAP launcher returned a validated wheel; live unit properties and collection verified',
              flush=True)
        PHASE = 'LDAP wheel structure, ELF and direct OpenLDAP linkage'
        binary = wheel_binary(wheel, '_ldap')
        elf = work / 'ldap-built.so'
        elf.write_bytes(binary)
        link = checked(['/usr/bin/readelf', '-d', str(elf)])
        verify_ldap_abi(link)
        with wheel.open('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        print(f'PASS: actual isolated python-ldap 3.4.8 wheel SHA-256 {digest}', flush=True)
        PHASE = 'LDAP controlled transient compiler'
        probe = 'netbox-ops-ci-native-' + secrets.token_hex(8) + '.service'
        command = [f'--unit={probe}' if item == f'--unit={unit}' else item for item in launch]
        try:
            result = run_managed([*command, str(live.python), '-I', '-c', TRANSIENT_PROBE, str(source)],
                                 env=isolated(), timeout=165, check=True,
                                 stdin=subprocess.DEVNULL, capture_output=True, capture_pipes=True)
            no_canaries(result.stdout + result.stderr)
            assert result.stdout == b'controlled transient native descendant passed\n'
            collected(probe)
        finally:
            stop(probe, isolated=True)
        print('PASS: real DynamicUser LDAP launcher, live properties and collection; controlled native descendant probe passed')
    finally:
        if observation.launch:
            stop(observation.launch[0], isolated=True)

    PHASE = 'LDAP independent wheel installation'
    venv = work / 'ldap-venv'
    checked([str(PYTHON), '-I', '-m', 'venv', str(venv)])
    python = str(venv / 'bin/python')
    pip = [python, '-I', '-m', 'pip', '--isolated']
    checked([*pip, 'install', '--no-input', '--no-cache-dir', '--retries', '0',
             '--index-url', 'https://pypi.org/simple', '--only-binary=:all:', '--no-deps',
             'pyasn1==0.6.1', 'pyasn1-modules==0.4.2'])
    checked([*pip, 'install', '--no-index', '--no-deps', str(wheel)])
    checked([*pip, 'check'])
    PHASE = 'LDAP fresh wheel import and runtime SASL capability and linkage'
    verify_ldap_import(python)
    print('PASS: fresh LDAP wheel import verified runtime SASL capability and native OpenLDAP/SASL linkage')


def main():
    global PHASE
    guard()
    sys.path.insert(0, str(PRODUCT))
    from netbox_ops.migration_environment import isolated_dependency_environment
    from netbox_ops.upgrade_combined import _build_ldap_wheel, _stop_ldap_builder
    from netbox_ops.upgrade_diagnostics import CommandFailure
    from netbox_ops.upgrade_discovery import inspect_git_installation
    from netbox_ops.upgrade_process import run_managed

    PHASE = 'strict NetBox discovery'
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
            PHASE = 'protected path controls'
            try:
                with protected_path_probes():
                    ldap_boundary(work, source, live, run_managed, isolated_dependency_environment,
                                  _build_ldap_wheel, _stop_ldap_builder)
                    PHASE = 'protected path cleanup'
                print('PASS: protected paths readable outside the unit and denied inside the controlled unit')
            except CommandFailure as error:
                report_failure(error.code)
                return 1
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError as error:
        report_failure(error.returncode)
        raise SystemExit(1) from None
    except Exception:
        report_failure()
        raise SystemExit(1) from None
