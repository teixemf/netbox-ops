"""Offline tests for the CI-only Rocky trust acquisition contract."""

import io
import json
import re
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts.ci import rocky_ci_trust as trust
from scripts.ci import test_scope

DIGEST = "0123456789abcdef" * 4
CHECKSUM = f"SHA256 ({trust.IMAGE}) = {DIGEST}\n"
ROOT = Path(__file__).resolve().parents[1]


def publication(fingerprint=trust.PRIMARY, key_url=trust.KEY_URL):
    spaced = " ".join(fingerprint[index:index + 4] for index in range(0, len(fingerprint), 4))
    return (
        f'<h2>Rocky Linux 9</h2><p>Fingerprint: <code>{spaced}</code></p>'
        f'<p><a href="{key_url}">Release key</a></p>'
    ).encode()


class FetchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)

    def fetch_response(self, *, status="200", headers=None, body=b"123", error=None):
        headers = {"content-length": [str(len(body))]} if headers is None else headers

        def fake_curl(command, **kwargs):
            self.assertEqual(command[:2], ["/usr/bin/curl", "--disable"])
            self.assertNotIn("--location", command)
            self.assertNotIn("--insecure", command)
            self.assertNotIn("--retry", command)
            self.assertEqual(command[command.index("--proto") + 1], "=https")
            self.assertEqual(command[command.index("--request") + 1], "GET")
            self.assertEqual(command[command.index("--proxy") + 1], "")
            url, limit = trust.SOURCES["release-key.asc"]
            self.assertEqual(command[command.index("--url") + 1], url)
            self.assertEqual(command[command.index("--max-filesize") + 1], str(limit))
            self.assertEqual(command[command.index("--max-time") + 1], str(trust.FETCH_TIMEOUT))
            self.assertEqual(kwargs["timeout"], trust.FETCH_TIMEOUT + 2)
            self.assertEqual(kwargs["env"], {"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
            if error is not None:
                raise error
            Path(command[command.index("--output") + 1]).write_bytes(body)
            return subprocess.CompletedProcess(command, 0, f"{status}\n{json.dumps(headers)}".encode())

        with patch.object(trust.subprocess, "run", side_effect=fake_curl) as run:
            try:
                return trust.fetch("release-key.asc", self.directory)
            finally:
                run.assert_called_once()

    def test_only_fixed_documents_can_be_fetched(self):
        with patch.object(trust.subprocess, "run") as run:
            with self.assertRaises(KeyError):
                trust.fetch("another-file", self.directory)
            run.assert_not_called()
        self.assertEqual(self.fetch_response(), b"123")
        self.assertEqual(self.fetch_response(headers={"transfer-encoding": ["chunked"]}), b"123")

    def test_rejects_redirect_partial_unframed_empty_oversize_and_fetch_errors(self):
        for kwargs in (
            {"status": "302"},
            {"status": "206"},
            {"headers": {"content-length": ["3"], "content-range": ["bytes 0-2/9"]}},
            {"headers": {"content-length": ["9"]}},
            {"headers": {"content-length": ["3", "3"]}},
            {"headers": {"content-length": ["3"], "transfer-encoding": ["chunked"]}},
            {"headers": {}},
            {"body": b""},
            {"body": b"x" * (trust.SOURCES["release-key.asc"][1] + 1)},
            {"error": subprocess.TimeoutExpired("curl", 22)},
            {"error": subprocess.CalledProcessError(18, "curl")},
        ):
            with self.subTest(case=list(kwargs)), self.assertRaisesRegex(trust.TrustError, "fetch failed"):
                self.fetch_response(**kwargs)


class ParserTests(unittest.TestCase):
    def test_independent_publication_checks_linked_release_fingerprint(self):
        other_release = b"<h2>Rocky Linux 8</h2><p>Fingerprint: " + b"C" * 40 + b"</p>"
        trust.verify_publication(other_release + publication(), trust.PRIMARY)
        trust.verify_publication(publication().replace(b"21CB 256A", b"21CB\n256A"), trust.PRIMARY)
        for body in (
            b"",
            publication("B" * 40),
            publication(key_url="https://example.invalid/release-key"),
            publication() + publication(),
            publication() + b"<p>Another fingerprint: " + b"B" * 40 + b"</p>",
            b"<script>" + publication() + b"</script>",
            b"<!-- " + publication() + b" -->",
        ):
            with self.subTest(body=body), self.assertRaises(trust.TrustError):
                trust.verify_publication(body, trust.PRIMARY)

    def test_checksum_formats_are_pinned_to_one_exact_filename(self):
        self.assertEqual(trust.image_digest(f"# {trust.IMAGE}: 649199616 bytes\n{CHECKSUM}".encode()), DIGEST)
        self.assertEqual(trust.image_digest(f"{DIGEST.upper()} *{trust.IMAGE}\r\n".encode()), DIGEST)
        for body in (
            b"",
            f"# {CHECKSUM}".encode(),
            (CHECKSUM + CHECKSUM).encode(),
            (CHECKSUM + CHECKSUM.replace(DIGEST, "f" * 64)).encode(),
            CHECKSUM.replace(trust.IMAGE, f"../{trust.IMAGE}").encode(),
            CHECKSUM.replace(trust.IMAGE, "another.qcow2").encode(),
            CHECKSUM.replace("SHA256", "SHA512").encode(),
            CHECKSUM.replace(DIGEST, "z" * 64).encode(),
            CHECKSUM.encode() + b"\0",
        ):
            with self.subTest(body=body), self.assertRaises(trust.TrustError):
                trust.image_digest(body)

    def test_signature_status_fails_closed(self):
        signer = "A" * 40
        signature = f"[GNUPG:] VALIDSIG {signer} 2026-12-11 0 0 4 0 22 8 00"
        leading = "[GNUPG:] NEWSIG\n[GNUPG:] GOODSIG fixture\n"
        valid = f"{leading}{signature} {trust.PRIMARY}\n"
        self.assertEqual(trust.verify_status(valid, trust.PRIMARY), signer)
        for output in (
            "",
            leading + signature,
            valid + valid,
            valid.replace(" 22 8 00 ", " 22 2 00 "),
            valid.replace(" 22 8 00 ", " 22 8 10 "),
            *(valid + f"[GNUPG:] {status} fixture\n" for status in trust.REJECTED_SIGNATURE_STATUS),
        ):
            with self.subTest(output=output), self.assertRaises(trust.TrustError):
                trust.verify_status(output, trust.PRIMARY)


@unittest.skipUnless(Path("/usr/bin/gpg").is_file(), "OpenPGP fixture requires system GnuPG")
class SignedFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix="rocky-fixture-")
        cls.addClassCleanup(temp.cleanup)
        cls.home = Path(temp.name)
        cls.addClassCleanup(subprocess.run, [
            "/usr/bin/gpgconf", "--homedir", str(cls.home), "--kill", "gpg-agent",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        cls.fixture_gpg("--quick-generate-key", "Offline Rocky fixture", "ed25519", "sign,cert", "1d")
        listing = cls.fixture_gpg("--with-colons", "--list-keys", "--fingerprint")
        cls.primary = cls.listed_fingerprints(listing)[0]
        cls.fixture_gpg("--quick-add-key", cls.primary, "ed25519", "sign", "1d")
        listing = cls.fixture_gpg("--with-colons", "--list-keys", "--fingerprint", "--fingerprint")
        cls.subkey = cls.listed_fingerprints(listing)[1]
        cls.public_key = cls.fixture_gpg("--armor", "--export", cls.primary)
        cls.fixture_gpg("--quick-generate-key", "Unapproved offline fixture", "ed25519", "sign", "1d")
        listing = cls.fixture_gpg("--with-colons", "--list-keys", "Unapproved offline fixture")
        cls.other = cls.listed_fingerprints(listing)[0]

    @classmethod
    def fixture_gpg(cls, *args):
        return subprocess.check_output([
            "/usr/bin/gpg", "--no-options", "--homedir", str(cls.home), "--batch", "--no-tty",
            "--pinentry-mode", "loopback", "--passphrase", "", *args,
        ], env=trust.TOOL_ENV, stderr=subprocess.PIPE, timeout=15)

    @staticmethod
    def listed_fingerprints(listing):
        return [line.split(":")[9] for line in listing.decode().splitlines() if line.startswith("fpr:")]

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.checksum = self.directory / "image.CHECKSUM"
        self.signature = self.directory / "image.CHECKSUM.asc"
        self.key = self.directory / "release-key.asc"
        self.checksum.write_text(CHECKSUM)
        self.key.write_bytes(self.public_key)

    def sign(self, fingerprint, output=None, *, armor=False):
        self.fixture_gpg(*(["--armor"] if armor else []),
                         "--local-user", fingerprint + "!", "--output", str(output or self.signature),
                         "--detach-sign", str(self.checksum))

    def test_real_primary_and_signing_subkey_verify(self):
        for signer in (self.primary, self.subkey):
            with self.subTest(signer=signer):
                self.signature.unlink(missing_ok=True)
                self.sign(signer)
                self.assertEqual(trust.verify_signature(self.directory, self.primary), signer)

    def test_missing_bad_and_unapproved_signatures_fail(self):
        with self.assertRaises(trust.TrustError):
            trust.verify_signature(self.directory, self.primary)
        self.sign(self.other)
        with self.assertRaises(trust.TrustError):
            trust.verify_signature(self.directory, self.primary)
        self.signature.unlink()
        self.sign(self.subkey)
        self.checksum.write_text(CHECKSUM.replace(DIGEST, "f" * 64))
        with self.assertRaises(trust.TrustError):
            trust.verify_signature(self.directory, self.primary)

    def test_multiple_signatures_and_extra_primary_fail(self):
        self.sign(self.subkey)
        second = self.directory / "second.asc"
        self.sign(self.primary, second)
        first = self.signature.read_bytes()
        self.signature.write_bytes(first + second.read_bytes())
        with self.assertRaises(trust.TrustError):
            trust.verify_signature(self.directory, self.primary)
        self.signature.write_bytes(first)
        self.key.write_bytes(self.fixture_gpg("--armor", "--export", self.primary, self.other))
        with self.assertRaisesRegex(trust.TrustError, "only the expected primary"):
            trust.verify_signature(self.directory, self.primary)

    def test_multiple_armored_blocks_fail(self):
        self.sign(self.subkey, armor=True)
        self.assertEqual(trust.verify_signature(self.directory, self.primary), self.subkey)
        self.signature.write_bytes(self.signature.read_bytes() * 2)
        with self.assertRaisesRegex(trust.TrustError, "one complete OpenPGP armor block"):
            trust.verify_signature(self.directory, self.primary)

    def test_offline_end_to_end_preserves_only_verified_documents(self):
        self.sign(self.subkey)
        documents = {
            "fingerprint.html": publication(self.primary),
            "release-key.asc": self.key.read_bytes(),
            "image.CHECKSUM": self.checksum.read_bytes(),
            "image.CHECKSUM.asc": self.signature.read_bytes(),
        }

        def offline_fetch(name, directory):
            data = documents[name]
            (directory / name).write_bytes(data)
            return data

        output = self.directory / "published"
        with patch.object(trust, "fetch", side_effect=offline_fetch), patch.object(trust, "PRIMARY", self.primary):
            with redirect_stdout(io.StringIO()) as log:
                self.assertEqual(trust.acquire(output), 0)
            self.assertIn("Rocky lifecycle: NOT RUN", log.getvalue())
            self.assertIn(f"Authenticated image SHA-256: {DIGEST}", log.getvalue())
            self.assertIn(f"Verified signer fingerprint: {self.subkey}", log.getvalue())
            self.assertIn("Trust acquisition: PASS", log.getvalue())
            self.assertEqual({path.name: path.read_bytes() for path in output.iterdir()}, documents)
            documents["image.CHECKSUM.asc"] = b"corrupted"
            refused = self.directory / "refused"
            with redirect_stdout(io.StringIO()) as log:
                self.assertEqual(trust.acquire(refused), 1)
            self.assertIn("Rocky lifecycle: NOT RUN", log.getvalue())
            self.assertIn("Trust acquisition: FAIL", log.getvalue())
            self.assertNotIn("Authenticated image SHA-256", log.getvalue())
            self.assertFalse(refused.exists())


class RoutingTests(unittest.TestCase):
    def test_trust_job_uses_existing_fail_closed_routing(self):
        workflow = (ROOT / ".github/workflows/vm-netbox-upgrades.yml").read_text()
        jobs = workflow.split("\njobs:\n", 1)[1]
        self.assertEqual(re.findall(r"^  ([\w-]+):$", jobs, re.MULTILINE), ["scope", "verify", "rocky-trust"])
        ubuntu, rocky = jobs.split("\n  rocky-trust:", 1)
        condition = "${{ !cancelled() && (needs.scope.result != 'success' || needs.scope.outputs.netbox != 'false') }}"
        for job in (ubuntu, rocky):
            self.assertIn(f"needs: scope\n    if: {condition}", job)
        self.assertIn("name: Rocky trust acquisition only / lifecycle NOT RUN", rocky)
        self.assertIn("persist-credentials: false", rocky)
        self.assertIn("workflow_call:", workflow)
        self.assertIn("permissions:\n  contents: read", workflow)
        self.assertIn("uses: ./.github/workflows/vm-netbox-upgrades.yml",
                      (ROOT / ".github/workflows/full-regression.yml").read_text())
        for path in ("scripts/ci/rocky_ci_trust.py", "tests/test_rocky_ci_trust.py"):
            self.assertIn(f"      - '{path}'", workflow)
            self.assertIn("netbox", test_scope.file_scope(path))
        self.assertEqual(test_scope.file_scope("scripts/ci/unknown.py"), test_scope.ALL)
