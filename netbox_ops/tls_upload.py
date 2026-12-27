"""Private upload inbox operations, executed as the invoking account."""
import base64
import json
import os
import re
import stat
import sys
from uuid import uuid4

LIMIT = 4 * 1024 * 1024
MAX_FILES = 64
FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def require(condition):
    if not condition:
        raise ValueError("Unsafe inbox")


def identity(info):
    return [info.st_dev, info.st_ino, info.st_ctime_ns]


def secure_entry(parent, name, uid, *, directory=False):
    # O_PATH pins even an unreadable upload without opening a device or FIFO.
    fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
    try:
        info = os.fstat(fd)
        require(info.st_uid == uid)
        if directory:
            require(stat.S_ISDIR(info.st_mode))
            mode = 0o700
        else:
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
            mode = 0o600
        if stat.S_IMODE(info.st_mode) != mode:
            # Linux O_PATH descriptors cannot be passed directly to fchmod.
            os.chmod(f'/proc/self/fd/{fd}', mode)
            require(stat.S_IMODE(os.fstat(fd).st_mode) == mode)
        require(os.path.samestat(info, os.stat(name, dir_fd=parent, follow_symlinks=False)))
    finally:
        os.close(fd)


def secure_files(fd, uid):
    entries = os.listdir(fd)
    require(len(entries) <= MAX_FILES)
    unsafe = False
    for entry in entries:
        try:
            secure_entry(fd, entry, uid)
        except ValueError:
            # Protect the other uploads even when a link blocks the import.
            unsafe = True
    require(not unsafe)
    return entries


def read_file(fd, name):
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                           dir_fd=fd), 'rb') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and info.st_nlink == 1 and stat.S_IMODE(info.st_mode) == 0o600)
        data = stream.read(LIMIT + 1)
        require(len(data) <= LIMIT and identity(info) == identity(os.stat(
            name, dir_fd=fd, follow_symlinks=False)))
        return dict(data=base64.b64encode(data).decode('ascii'), identity=identity(info),
                    mode=0o600, gid=info.st_gid, mtime=info.st_mtime_ns)


def run(home, action, request):
    home_fd = os.open('/', FLAGS)
    try:
        for part in home.split('/')[1:]:
            require(part not in ('', '.', '..'))
            child = os.open(part, FLAGS, dir_fd=home_fd)
            os.close(home_fd)
            home_fd = child
        require(os.fstat(home_fd).st_uid == os.getuid())
        name = 'netbox-ops-certificates'
        created = False
        if action == 'read':
            try:
                os.mkdir(name, 0o700, dir_fd=home_fd)
                created = True
            except FileExistsError:
                pass
            secure_entry(home_fd, name, os.getuid(), directory=True)
        fd = os.open(name, FLAGS, dir_fd=home_fd)
        try:
            info = os.fstat(fd)
            require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700)
            directory_id = identity(info)[:2]
            if action in ('read', 'verify'):
                files = {}
                total = 0
                entries = secure_files(fd, os.getuid()) if action == 'read' else os.listdir(fd)
                for entry in entries:
                    require(len(files) < MAX_FILES and re.fullmatch(r'[\w.+-]+', entry, re.ASCII))
                    files[entry] = read_file(fd, entry)
                    total += len(files[entry]['data'])
                    require(total <= 4 * ((LIMIT + 2) // 3) + 4 * MAX_FILES)
                return dict(files=files, created=directory_id if created else None)
            require(action == 'cleanup')
            for entry, original in request['files'].items():
                require(re.fullmatch(r'[\w.+-]+', entry, re.ASCII))
                require(read_file(fd, entry) == original)
                held = '.cleanup-' + uuid4().hex
                os.rename(entry, held, src_dir_fd=fd, dst_dir_fd=fd)
                try:
                    moved = read_file(fd, held)
                    require(moved['identity'][:2] == original['identity'][:2])
                    moved['identity'] = original['identity']
                    require(moved == original)
                    os.unlink(held, dir_fd=fd)
                except BaseException:
                    # Restore without overwriting a replacement.
                    try:
                        os.link(held, entry, src_dir_fd=fd, dst_dir_fd=fd,
                                follow_symlinks=False)
                        os.unlink(held, dir_fd=fd)
                    except OSError:
                        pass
                    raise
            if request['created'] == directory_id and not os.listdir(fd):
                require(identity(os.stat(name, dir_fd=home_fd, follow_symlinks=False))[:2]
                        == directory_id)
                os.rmdir(name, dir_fd=home_fd)
            return {}
        finally:
            os.close(fd)
    finally:
        os.close(home_fd)


if __name__ == '__main__':
    try:
        print(json.dumps(run(sys.argv[1], sys.argv[2], json.load(sys.stdin))))
    except PermissionError:
        sys.exit(3)
    except (OSError, ValueError, KeyError):
        sys.exit(1)
