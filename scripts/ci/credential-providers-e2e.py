"""Exercise credential providers with real NetBox and systemd in disposable CI VMs."""
from __future__ import annotations

import grp
import os
import secrets
import shutil
import stat
import subprocess
import sys
import traceback
from pathlib import Path

ROOT = Path('/opt/netbox')
CONFIG = ROOT / 'netbox/netbox/configuration.py'
MARKER = Path('/run/netbox-ops-ci-e2e')
STATE = Path('/etc/netbox-ops-ci-credential-providers')
UNITS = ('netbox.service', 'netbox-rq.service')
ENV = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'HOME': '/root', 'LANG': 'C.UTF-8'}
PROVIDER = 'setup'


def run(*command, check=True, input=None, timeout=300):
    return subprocess.run(command, env=ENV, check=check, input=input, capture_output=True, timeout=timeout)


def guard():
    info = MARKER.lstat()
    if (os.geteuid() != 0 or not stat.S_ISREG(info.st_mode) or info.st_uid != 0
            or info.st_mode & 0o022 or MARKER.read_text().strip() != 'netbox-ci-e2e'
            or run('systemd-detect-virt', '--vm').stdout.strip() not in (b'qemu', b'kvm')):
        raise RuntimeError('Disposability check failed')


def private_write(path, data, group=0, mode=0o600):
    with path.open('xb') as stream:
        os.fchown(stream.fileno(), 0, group)
        os.fchmod(stream.fileno(), mode)
        stream.write(data)


def set_units(directives, dropins):
    for dropin in dropins:
        dropin.unlink(missing_ok=True)
        if directives:
            dropin.parent.mkdir(exist_ok=True)
            private_write(dropin, ('[Service]\n' + '\n'.join(directives) + '\n').encode())
    run('systemctl', 'daemon-reload')


def combined_config(secret_expression):
    return (
        '\nfrom pathlib import Path as _CiPath\n'
        'import os as _ci_os\n'
        f'SECRET_KEY = {secret_expression}\n'
    ).encode()


def exercise(mode):
    global PROVIDER
    sys.path.insert(0, '/opt/netbox-ops')
    from netbox_ops.backups import _sql
    from netbox_ops.config import load_config
    from netbox_ops.restore_environment import (
        DATABASE_IDENTITY_SQL, RuntimeErrorSafe, check_staged_migrations, netbox_runtime, run_application,
    )
    from dataclasses import replace

    cfg = load_config()
    source = CONFIG.read_bytes()
    dropins = tuple(Path('/etc/systemd/system') / f'{unit}.d/zz-nbo-provider-ci.conf' for unit in UNITS)
    assert not any(dropin.exists() for dropin in dropins)
    STATE.mkdir(mode=0o750)
    os.chown(STATE, 0, grp.getgrnam('netbox').gr_gid)
    secret = ('synthetic-netbox-ci-' + secrets.token_hex(40)).encode()
    optional = STATE / 'absent.env'
    plain = STATE / 'secret'
    encrypted = STATE / 'secret.cred'
    dotenv = STATE / 'application.env'
    envfile = STATE / 'systemd.env'
    late_envfile = STATE / 'late.env'
    private_write(plain, secret)
    private_write(dotenv, b'NETBOX_CI_VALUE=' + secret + b'\n', grp.getgrnam('netbox').gr_gid, 0o640)
    private_write(envfile, b'NETBOX_SECRET_KEY=earlier\nNETBOX_DB_PASSWORD=unused\n')
    private_write(late_envfile, b'NETBOX_SECRET_KEY=' + secret + b'\n')
    native_expression = '(_CiPath(_ci_os.environ["CREDENTIALS_DIRECTORY"]) / "nbo_ci").read_text()'
    cases = [
        ('direct', [], b'', ()),
        ('environment', [
            'Environment=NETBOX_SECRET_KEY=inline',
            f'EnvironmentFile={envfile}', f'EnvironmentFile=-{optional}', f'EnvironmentFile={late_envfile}',
            'UnsetEnvironment=NETBOX_DB_PASSWORD=unused',
        ], combined_config('_ci_os.environ["NETBOX_SECRET_KEY"]'), ('EnvironmentFile',)),
        ('native', [f'LoadCredential=nbo_ci:{plain}'], combined_config(native_expression), ('LoadCredential',)),
    ]
    systemd = int(run('systemctl', '--version').stdout.split()[1])
    if systemd >= 250 and shutil.which('systemd-creds', path=ENV['PATH']):
        run('systemd-creds', 'encrypt', '--with-key=host', '--name=nbo_ci', str(plain), str(encrypted))
        cases.append(('encrypted', [f'LoadCredentialEncrypted=nbo_ci:{encrypted}'],
                      combined_config(native_expression), ('LoadCredentialEncrypted',)))
        if run('systemd-creds', 'has-tpm2', check=False).returncode == 0:
            tpm = STATE / 'secret-tpm.cred'
            run('systemd-creds', 'encrypt', '--with-key=tpm2', '--name=nbo_ci', str(plain), str(tpm))
            cases.append(('encrypted-tpm2', [f'LoadCredentialEncrypted=nbo_ci:{tpm}'],
                          combined_config(native_expression), ('LoadCredentialEncrypted',)))
        else:
            print('SKIP TPM2-bound credential delivery: systemd reports no usable TPM2')
    else:
        print('SKIP encrypted credential delivery: systemd capability unavailable')

    original_requirements = ROOT / 'local_requirements.txt'
    if mode == 'retain-hybrid':
        runner = ROOT / 'venv/bin/python'
        run(str(runner), '-I', '-m', 'pip', '--isolated', 'install', '--only-binary=:all:', 'python-dotenv==1.1.1')
        loader = f'from dotenv import load_dotenv\nload_dotenv({str(dotenv)!r})\n'.encode()
        reader = f'from dotenv import dotenv_values\n_ci_values = dotenv_values({str(dotenv)!r})\n'.encode()
        cases.extend((
            ('load-dotenv', [], b'\n' + loader + combined_config('_ci_os.environ["NETBOX_CI_VALUE"]'), ()),
            ('dotenv-values', [], b'\n' + reader + combined_config('_ci_values["NETBOX_CI_VALUE"]'), ()),
            ('hybrid', [
                f'EnvironmentFile={envfile}', f'EnvironmentFile={late_envfile}',
                'UnsetEnvironment=NETBOX_DB_PASSWORD', f'LoadCredential=nbo_ci:{plain}',
            ], b'\n' + reader + combined_config('_ci_values["NETBOX_CI_VALUE"]') + (
                f'assert {native_expression} == SECRET_KEY\n'
                'assert _ci_os.environ["NETBOX_SECRET_KEY"] == SECRET_KEY\n'
            ).encode(), ('EnvironmentFile', 'LoadCredential')),
        ))

    staged = 'nbo_stage_' + secrets.token_hex(8)
    checking = False
    retained = False
    try:
        run('systemctl', 'stop', *UNITS)
        run('runuser', '-u', 'postgres', '--', 'createdb', '-T', cfg.database, '-O', cfg.database_owner, staged)
        checking = True
        expected = _sql(DATABASE_IDENTITY_SQL, database=staged, cfg=cfg, isolated=True)
        for label, directives, configuration, expected_providers in cases:
            PROVIDER = label
            print(f'Checking {label} credential delivery', flush=True)
            set_units(directives, dropins)
            CONFIG.write_bytes(source + configuration)
            run('systemctl', 'start', *UNITS)
            for unit in UNITS:
                found = netbox_runtime(replace(cfg, units={**cfg.units, 'netbox': unit}))
                assert set(expected_providers).issubset(found.providers)
                assert secret.decode() not in repr(found)
            check_staged_migrations(cfg, staged, expected_identity=expected)
            if label == 'native':
                plain.write_bytes(secret + b'rotated')
                try:
                    try:
                        netbox_runtime(cfg)
                    except RuntimeErrorSafe as exc:
                        assert 'source changed' in str(exc)
                    else:
                        raise AssertionError('rotated credential was accepted against a running unit')
                finally:
                    plain.write_bytes(secret)
            run('systemctl', 'stop', *UNITS)
            check_staged_migrations(cfg, staged, expected_identity=expected)
            if label == 'native':
                timed = run_application(netbox_runtime(cfg), ['-c', 'import time; time.sleep(20)'], timeout=1)
                assert timed.returncode != 0
                # Removing the source must fail before invoking Django.
                moved = plain.with_suffix('.hidden')
                plain.rename(moved)
                try:
                    try:
                        netbox_runtime(cfg)
                    except RuntimeErrorSafe as exc:
                        assert 'unavailable' in str(exc)
                    else:
                        raise AssertionError('missing credential was accepted')
                finally:
                    moved.rename(plain)
                set_units([], dropins[:1])
                try:
                    check_staged_migrations(cfg, staged, expected_identity=expected)
                except RuntimeErrorSafe:
                    pass
                else:
                    raise AssertionError('different web and RQ contexts were accepted')
            print(f'PASS: {label} delivery with running writers and stopped-service staged PostgreSQL validation')
        if mode == 'retain-hybrid':
            with original_requirements.open('ab') as stream:
                stream.write(b'\npython-dotenv==1.1.1\n')
            retained = True
    finally:
        if checking:
            run('runuser', '-u', 'postgres', '--', 'dropdb', '--if-exists', staged)
        if not retained:
            CONFIG.write_bytes(source)
            set_units([], dropins)
            shutil.rmtree(STATE)
        run('systemctl', 'start', *UNITS)
    journal = run('journalctl', '--no-pager', '-u', 'netbox-ops-credentials-*', '-u', UNITS[0], '-u', UNITS[1]).stdout
    assert secret not in journal
    units = run('systemctl', 'list-units', '--all', '--plain', 'netbox-ops-credentials-*').stdout
    assert b'netbox-ops-credentials-' not in units


def verify_retained():
    from tarfile import open as open_tar
    secret = (STATE / 'secret').read_bytes()
    for path in Path('/var/lib/netbox-ops').rglob('*'):
        if not path.is_file() or path.suffix not in {'.json', '.log', '.gz', '.py'}:
            continue
        if path.name.endswith('.tar.gz'):
            with open_tar(path, 'r:gz') as archive:
                assert all(STATE.name not in member.name for member in archive)
        else:
            assert secret not in path.read_bytes()
    journal = run('journalctl', '--no-pager', '-u', 'netbox-ops-credentials-*', '-u', UNITS[0], '-u', UNITS[1]).stdout
    assert secret not in journal
    print('PASS: hybrid canary excluded from recovery metadata, configuration copies and the journal')


if __name__ == '__main__':
    phase = 'guard'
    try:
        guard()
        if len(sys.argv) != 2 or sys.argv[1] not in ('native-only', 'retain-hybrid', 'verify-retained'):
            raise ValueError
        phase = sys.argv[1]
        if phase == 'verify-retained':
            verify_retained()
        else:
            exercise(phase)
    except Exception as error:
        frames = traceback.extract_tb(error.__traceback__)
        location = ' > '.join(f'{Path(frame.filename).name}:{frame.lineno}' for frame in frames)
        detail = ''
        if type(error).__module__ == 'netbox_ops.restore_environment' and type(error).__name__ == 'RuntimeErrorSafe':
            detail = f' {error}'
        print(f'::error::Credential-provider VM fixture failed ({phase}, {PROVIDER}, '
              f'{type(error).__name__}, {location}).{detail}')
        sys.exit(1)
