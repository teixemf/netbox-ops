"""Exercise the upload helper without elevated privileges."""
import tempfile
import unittest
from pathlib import Path

from netbox_ops.tls_upload import run


class UploadInboxTests(unittest.TestCase):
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
            with self.assertRaises(OSError):
                run(home, 'read', {})
            source.unlink()
            source.write_bytes(b'old')
            source.chmod(0o600)
            result = run(home, 'read', {})
            source.write_bytes(b'new')
            with self.assertRaises(ValueError):
                run(home, 'cleanup', dict(files=result['files'], created=initial['created']))
            self.assertEqual(source.read_bytes(), b'new')
