"""Exercise the upload helper without elevated privileges."""
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from netbox_ops.tls_upload import run, secure_entry


class UploadInboxTests(unittest.TestCase):
    def test_default_permissions_and_retry_before_read(self):
        with tempfile.TemporaryDirectory() as home:
            folder = Path(home) / 'netbox-ops-certificates'
            folder.mkdir()
            source = folder / 'renewal.pfx'
            source.write_bytes(b'certificate')
            for mode in (0o644, 0o664, 0o777, 0):
                folder.chmod(0o755)
                source.chmod(mode)
                with patch('netbox_ops.tls_upload.read_file') as read:
                    read.return_value = {'data': ''}
                    run(home, 'read', {})
                    read.assert_called_once()
                self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o600)
                result = run(home, 'read', {})
                self.assertEqual(run(home, 'verify', {}), result)
                self.assertEqual(run(home, 'read', {}), result)
            source.chmod(0o644)
            for action in ('verify', 'cleanup'):
                with self.assertRaises(ValueError):
                    run(home, action, result)
                self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o644)

    def test_links_and_foreign_owners_are_never_chmodded(self):
        with tempfile.TemporaryDirectory() as home:
            folder = Path(home) / 'netbox-ops-certificates'
            run(home, 'read', {})
            target = Path(home) / 'outside'
            target.touch()
            target.chmod(0o644)
            source = folder / 'key.pem'
            valid = folder / 'other.pem'
            valid.touch()
            for link in (source.symlink_to, lambda path: os.link(path, source)):
                link(target)
                valid.chmod(0o644)
                with self.assertRaises(ValueError):
                    run(home, 'read', {})
                self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o644)
                self.assertEqual(stat.S_IMODE(valid.stat().st_mode), 0o600)
                source.unlink()
            target.rename(source)
            with self.assertRaises(ValueError):
                secure_entry(None, source, os.getuid() + 1)
            self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o644)

    def test_failed_permissions_stop_before_content(self):
        with tempfile.TemporaryDirectory() as home:
            run(home, 'read', {})
            source = Path(home) / 'netbox-ops-certificates' / 'key.pem'
            source.touch()
            source.chmod(0o644)
            with patch('os.chmod', side_effect=PermissionError), patch(
                'netbox_ops.tls_upload.read_file'
            ) as read:
                with self.assertRaises(PermissionError):
                    run(home, 'read', {})
                read.assert_not_called()

    def test_create_read_cleanup(self):
        with tempfile.TemporaryDirectory() as home:
            folder = Path(home) / 'netbox-ops-certificates'
            initial = run(home, 'read', {})
            self.assertTrue(initial['created'])
            source = folder / 'renewal.pem'
            source.write_bytes(b'certificate')
            source.chmod(0o600)
            result = run(home, 'read', {})
            self.assertIsNone(result['created'])
            run(home, 'cleanup', dict(files=result['files'], created=initial['created']))
            self.assertFalse(folder.exists())

    def test_preserve_existing_and_unrelated(self):
        with tempfile.TemporaryDirectory() as home:
            folder = Path(home) / 'netbox-ops-certificates'
            folder.mkdir(mode=0o700)
            for name in ('renewal.pem', 'other.pem'):
                source = folder / name
                source.write_bytes(name.encode())
                source.chmod(0o600)
            result = run(home, 'read', {})
            run(home, 'cleanup', dict(files={'renewal.pem': result['files']['renewal.pem']},
                                      created=result['created']))
            self.assertTrue((folder / 'other.pem').exists())
            self.assertFalse((folder / 'renewal.pem').exists())

    def test_reject_symlink_and_changed_file(self):
        with tempfile.TemporaryDirectory() as home:
            folder = Path(home) / 'netbox-ops-certificates'
            initial = run(home, 'read', {})
            source = folder / 'renewal.pem'
            source.symlink_to('/etc/passwd')
            with self.assertRaises(ValueError):
                run(home, 'read', {})
            source.unlink()
            source.write_bytes(b'old')
            source.chmod(0o600)
            result = run(home, 'read', {})
            source.write_bytes(b'new')
            with self.assertRaises(ValueError):
                run(home, 'cleanup', dict(files=result['files'], created=initial['created']))
            self.assertEqual(source.read_bytes(), b'new')
