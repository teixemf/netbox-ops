"""Offline tests for the CI-only Rocky trust acquisition contract."""

import hashlib
import io
import json
import re
import shutil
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

    def test_exact_downloaded_size_and_digest(self):
        body = b"bounded fixture image"
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "image"
            with patch.multiple(trust, IMAGE_SIZE=len(body), IMAGE_SHA256=hashlib.sha256(body).hexdigest()):
                path.write_bytes(body)
                trust.verify_image(path)
                path.write_bytes(b"x" * len(body))
                with self.assertRaisesRegex(trust.TrustError, "SHA-256"):
                    trust.verify_image(path)
                path.write_bytes(body + b"x")
                with self.assertRaisesRegex(trust.TrustError, "size"):
                    trust.verify_image(path)
                link = Path(temp) / "alias"
                link.symlink_to(path)
                with self.assertRaisesRegex(trust.TrustError, "size"):
                    trust.verify_image(link)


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

    def test_offline_end_to_end_acquires_only_an_authenticated_exact_image(self):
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

        body = b"fixture image"
        pins = {
            "PRIMARY": self.primary,
            "SIGNER": self.subkey,
            "IMAGE_SHA256": DIGEST,
            "IMAGE_SIZE": len(body),
            "SIGNED_DOCUMENTS": {name: hashlib.sha256(documents[name]).hexdigest()
                                 for name in ("image.CHECKSUM", "image.CHECKSUM.asc")},
        }

        def fake_image_fetch(url, limit, timeout, path):
            self.assertEqual((url, limit, timeout), (trust.IMAGE_URL, len(body), trust.IMAGE_TIMEOUT))
            self.assertEqual(path.name, trust.IMAGE + ".partial")
            path.write_bytes(body)
            return len(body)

        output = self.directory / "published"
        with (patch.object(trust, "fetch", side_effect=offline_fetch), patch.multiple(trust, **pins),
              patch.object(trust, "fetch_fixed", side_effect=fake_image_fetch) as acquire_image,
              patch.object(trust, "verify_image") as verify_image):
            with redirect_stdout(io.StringIO()) as log:
                self.assertEqual(trust.acquire(output), 0)
            self.assertIn(f"Authenticated image SHA-256: {DIGEST}", log.getvalue())
            self.assertIn(f"Verified signer fingerprint: {self.subkey}", log.getvalue())
            self.assertIn("Image trust: PASS", log.getvalue())
            self.assertEqual({path.name: path.read_bytes() for path in output.iterdir()},
                             {**documents, trust.IMAGE: body})
            verify_image.assert_called_once_with(output / (trust.IMAGE + ".partial"))
            verify_image.side_effect = trust.TrustError("downloaded image SHA-256 mismatch")
            mismatch = self.directory / "mismatch"
            with redirect_stdout(io.StringIO()) as log:
                self.assertEqual(trust.acquire(mismatch), 1)
            self.assertIn("Image trust: FAIL", log.getvalue())
            self.assertFalse((mismatch / trust.IMAGE).exists())
            self.assertFalse((mismatch / (trust.IMAGE + ".partial")).exists())
            self.assertEqual(acquire_image.call_count, 2)

            for name, value in (("SIGNER", self.primary), ("IMAGE_SHA256", "f" * 64)):
                with patch.object(trust, name, value), redirect_stdout(io.StringIO()) as log:
                    self.assertEqual(trust.acquire(self.directory / ("wrong-" + name)), 1)
                self.assertIn("differs from the approved pin", log.getvalue())
            documents["image.CHECKSUM.asc"] = b"corrupted"
            refused = self.directory / "refused"
            with redirect_stdout(io.StringIO()) as log:
                self.assertEqual(trust.acquire(refused), 1)
            self.assertIn("signed checksum material changed", log.getvalue())
            self.assertNotIn("Authenticated image SHA-256", log.getvalue())
            self.assertFalse(refused.exists())
            self.assertEqual(acquire_image.call_count, 2)


@unittest.skipUnless(shutil.which("bash"), "Rocky RPM diagnostics exercise the guest Bash fixture")
class RpmDiagnosticTests(unittest.TestCase):
    FIXTURE = r"""
set -Eeuo pipefail
source "$1"
work=$2
scenario=$3
package_names=(postgresql openssl)
fixture_cached='postgresql-0:16.12-2.el9.x86_64'
fixture_preinstalled='openssl-1:3.5.0-1.el9.x86_64'
fixture_signature='RSA/SHA256, fixed date, Key ID 702d426d350d275d'
exec 3>&1
exec >"$work/detail" 2>&1
trap 'printf "FAIL stage=%s\n" "$stage" >&3; exit 1' ERR
stage=fixture

rpmkeys() {
  [[ "$1" == --dbpath && "$2" == "$work/rpmdb" ]] || return 90
  if [[ "$3" == --import && "$scenario" == key-import ]]; then
    printf 'raw diagnostic should never be published\n' >&2
    return 42
  fi
  [[ "$3" == --checksig && "$4" == --verbose ]] || return 91
  case "$scenario" in
    wrong-key) echo '    Header V4 RSA/SHA256 Signature, key ID 12345678: OK' ;;
    bad-digest) echo '    Payload SHA256 digest: BAD' >&2; return 3 ;;
    bad-signature) echo '    Header V4 RSA/SHA256 Signature, key ID 350d275d: BAD'; return 4 ;;
    unavailable-key) echo '    Header V4 RSA/SHA256 Signature, key ID 350d275d: NOKEY'; return 5 ;;
    long-key-format) echo '    Header V4 RSA/SHA256 Signature, key ID 702d426d350d275d: OK' ;;
    stderr-only) echo '    Header V4 RSA/SHA256 Signature, key ID 350d275d: OK' >&2 ;;
    verify-exit) echo '    Header V4 RSA/SHA256 Signature, key ID 350d275d: OK'; return 6 ;;
    *)
      printf '    Header V4 RSA/SHA256 Signature, key ID 350d275d: OK\n'
      printf '    Payload SHA256 digest: OK\n'
      ;;
  esac
}

rpm() {
  if [[ "$1" == --dbpath ]]; then
    [[ "$2" == "$work/rpmdb" && "$3" == -qp && "$4" == --qf && "$5" == "$RPM_NEVRA" ]] || return 92
    if [[ "$scenario" == cache-identity ]]; then printf '%s\n' 'invalid path /not/published'; return; fi
    printf '%s' "$fixture_cached"
    return
  fi
  [[ "$1" == -q && "$2" == --qf && "$3" == "$RPM_RECEIPT" ]] || return 93
  local name=$4 nevra=$fixture_cached signature=$fixture_signature
  if [[ "$name" == openssl ]]; then nevra=$fixture_preinstalled; fi
  case "$scenario" in
    installed-query) echo 'raw query error'; return 7 ;;
    installed-mismatch) name=unexpected ;;
    installed-malformed) nevra='/malformed/not-published' ;;
    installed-missing-signature) signature='(none)' ;;
    installed-unapproved) signature='RSA/SHA256, fixed date, Key ID fedcba9876543210' ;;
    installed-unaccounted) nevra='postgresql-0:16.13-1.el9.x86_64' ;;
  esac
  printf '%s|%s|%s\n' "$name" "$nevra" "$signature"
  if [[ "$scenario" == installed-ambiguous ]]; then
    printf '%s|%s|%s\n' "$name" "$nevra" "$signature"
  fi
}

if [[ "$scenario" == key-import ]]; then
  stage=independent-rpm-key-import
  rpm_check key-import rpmkeys --dbpath "$work/rpmdb" --import "$work/rocky-release-key.asc"
fi
if [[ "$scenario" != missing-cache ]]; then
  mkdir "$work/cache"
  if [[ "$scenario" != empty-cache ]]; then
    touch "$work/cache/postgresql-16.12-2.el9.x86_64.rpm"
  fi
fi
printf 'openssl|%s|%s\n' "$fixture_preinstalled" "$fixture_signature" > "$work/image-rpm-receipts"
rpm_cache_receipts
rpm_receipt
"""

    def run_fixture(self, scenario):
        guest = ROOT / "scripts/ci/rocky-vm-guest.sh"
        with tempfile.TemporaryDirectory() as work:
            result = subprocess.run(
                ["bash", "-c", self.FIXTURE, "rpm-diagnostic-test", str(guest), work, scenario],
                capture_output=True, text=True, timeout=5,
                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            )
        self.assertEqual(result.stderr, "")
        self.assertNotIn(work, result.stdout)
        self.assertNotIn("raw ", result.stdout)
        return result

    def assert_refused(self, scenario, diagnostic, stage):
        result = self.run_fixture(scenario)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(diagnostic, result.stdout)
        self.assertIn(f"FAIL stage=independent-rpm-{stage}", result.stdout)
        self.assertNotIn("installed-coverage result=verified", result.stdout)

    def test_expected_signature_and_required_installed_coverage(self):
        result = self.run_fixture("valid")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("verify-cache result=verified count=1", result.stdout)
        self.assertIn("nevra=postgresql-0:16.12-2.el9.x86_64", result.stdout)
        self.assertIn("evidence=verified-cache", result.stdout)
        self.assertIn("nevra=openssl-1:3.5.0-1.el9.x86_64", result.stdout)
        self.assertIn("evidence=verified-image", result.stdout)
        self.assertIn("installed-coverage result=verified cached=1 from-image=1", result.stdout)

    def test_key_import_reports_only_fixed_exit_status(self):
        self.assert_refused("key-import", "check=key-import rc=42", "key-import")

    def test_cache_and_cached_identity_refusals(self):
        for scenario, diagnostic, stage in (
            ("missing-cache", "result=missing-directory", "cache-directory"),
            ("empty-cache", "result=count-out-of-range count=0", "cache-count"),
            ("cache-identity", "check=cache-identity result=unverified rc=0", "cache-identity"),
        ):
            with self.subTest(scenario=scenario):
                self.assert_refused(scenario, diagnostic, stage)

    def test_signature_and_digest_refusals(self):
        for scenario, diagnostic in (
            ("wrong-key", "result=unapproved-key-id rc=0"),
            ("bad-digest", "result=digest-failure rc=3"),
            ("bad-signature", "result=signature-failure rc=4"),
            ("unavailable-key", "result=key-unavailable-or-untrusted rc=5"),
            ("long-key-format", "result=approved-key-output-format rc=0"),
            ("stderr-only", "result=signature-on-stderr rc=0"),
            ("verify-exit", "result=verifier-exit-failure rc=6"),
        ):
            with self.subTest(scenario=scenario):
                self.assert_refused(scenario, diagnostic, "file-verification")

    def test_installed_query_identity_signature_and_coverage_refusals(self):
        for scenario, diagnostic, stage in (
            ("installed-query", "result=failed rc=7 package=postgresql", "installed-query"),
            ("installed-mismatch", "result=malformed-or-ambiguous package=postgresql", "installed-identity"),
            ("installed-malformed", "result=malformed-or-ambiguous package=postgresql", "installed-identity"),
            ("installed-ambiguous", "result=malformed-or-ambiguous package=postgresql", "installed-identity"),
            ("installed-missing-signature", "result=signature-field-missing nevra=postgresql", "installed-signature"),
            ("installed-unapproved", "result=unapproved-key-id nevra=postgresql", "installed-signature"),
            ("installed-unaccounted", "result=unaccounted nevra=postgresql", "installed-coverage"),
        ):
            with self.subTest(scenario=scenario):
                self.assert_refused(scenario, diagnostic, stage)


@unittest.skipUnless(shutil.which("bash"), "Rocky RPM initialization diagnostics use Bash")
class RpmInitializationTests(unittest.TestCase):
    FIXTURE = r"""
set -Eeuo pipefail
source "$1"
work=$NBO_RPM_FIXTURE
mkdir -m 0700 "$work/rpmdb"
if [[ "$NBO_RPM_SCENARIO" == stderr-unavailable ]]; then mkdir "$work/rpm-init.stderr"; fi
exec 3>&1
exec >"$work/detail" 2>&1
stage=independent-rpm-db-init
trap 'rc=$?; printf "FAIL stage=%s rc=%s\n" "$stage" "$rc" >&3; exit "$rc"' ERR
stat() {
  case "$1:$2" in
    '-Lc:%u:%g:%a') echo '0:0:700' ;;
    '-Lc:%C')
      if [[ "$NBO_RPM_SCENARIO" == invalid-context ]]; then echo "raw-context-$work"; return; fi
      echo 'system_u:object_r:var_run_t:s0'
      ;;
    '-f:-c') echo tmpfs ;;
    *) command stat "$@" ;;
  esac
}
id() { echo 'system_u:system_r:unconfined_service_t:s0'; }
getenforce() { echo Enforcing; }
rpm_init_database
printf 'continued-to-key-import\n' >&3
"""

    COMMAND = r"""#!/usr/bin/env bash
set -eu
case "${0##*/}" in
  rpm)
    [[ "$1" == --dbpath && "$2" == "$NBO_RPM_FIXTURE/rpmdb" ]]
    if [[ "$3" == --eval && "$4" == '%{_db_backend}' ]]; then
      case "$NBO_RPM_SCENARIO" in
        unavailable) exit 2 ;;
        invalid-context) echo "raw-backend-$NBO_RPM_FIXTURE" ;;
        *) echo sqlite ;;
      esac
      exit
    fi
    [[ "$#" == 3 && "$3" == --initdb ]]
    echo called >> "$NBO_RPM_FIXTURE/init-calls"
    case "$NBO_RPM_SCENARIO" in
      success|unavailable|invalid-context) exit 0 ;;
      empty) exit 255 ;;
      oversize) printf '%8193s\n' extra >&2 ;;
      unknown) echo "raw-message-$NBO_RPM_FIXTURE" >&2 ;;
      database-open) echo "error: unable to open database file $NBO_RPM_FIXTURE/rpmdb" >&2 ;;
      *) echo "error: can't create transaction lock on $NBO_RPM_FIXTURE/rpmdb/.rpm.lock (Permission denied)" >&2 ;;
    esac
    exit 255
    ;;
  ausearch|journalctl)
    read -r pid < "$NBO_RPM_FIXTURE/rpm-init.pid"
    if [[ "${0##*/}" == ausearch ]]; then
      [[ "$1" == --input-logs && "$4" == -p && "$5" == "$pid" ]]
    else
      [[ "$*" == *"pid=$pid"* ]]
    fi
    case "$NBO_RPM_SCENARIO" in
      denial) [[ "${0##*/}" == ausearch ]] || exit 1 ;;
      journal-denial) [[ "${0##*/}" == journalctl ]] || exit 1 ;;
      unrelated) pid=$((pid + 1)) ;;
      permissive) permissive=1 ;;
      audit-oversize) printf '%9000s' extra; exit ;;
      no-match) exit 0 ;;
      *) exit 2 ;;
    esac
    printf 'type=AVC msg=audit(1:2): avc: denied { create } for pid=%s comm="rpm" name=".rpm.lock" path="%s/rpmdb/.rpm.lock" scontext=system_u:system_r:rpm_t:s0 tcontext=system_u:object_r:var_run_t:s0 tclass=file permissive=%s\n' \
      "$pid" "$NBO_RPM_FIXTURE" "${permissive:-0}"
    ;;
esac
"""

    def run_init(self, scenario):
        guest = ROOT / "scripts/ci/rocky-vm-guest.sh"
        with tempfile.TemporaryDirectory() as work:
            path = Path(work)
            for name in ("rpm", "ausearch", "journalctl"):
                executable = path / name
                executable.write_text(self.COMMAND)
                executable.chmod(0o700)
            result = subprocess.run(
                ["bash", "-c", self.FIXTURE, "rpm-init-test", str(guest)],
                capture_output=True, text=True, timeout=10,
                env={"PATH": f"{work}:/usr/bin:/bin", "LC_ALL": "C",
                     "NBO_RPM_FIXTURE": work, "NBO_RPM_SCENARIO": scenario},
            )
            self.assertEqual((path / "init-calls").read_text(), "called\n")
        self.assertEqual(result.stderr, "")
        self.assertNotIn(work, result.stdout)
        self.assertNotIn("raw-", result.stdout)
        self.assertNotIn("type=AVC", result.stdout)
        return result

    def test_success_and_unavailable_observations_preserve_continuation(self):
        for scenario, backend in (("success", "sqlite"), ("unavailable", "unavailable"),
                                  ("invalid-context", "unrecognized")):
            with self.subTest(scenario=scenario):
                result = self.run_init(scenario)
                self.assertEqual(result.returncode, 0)
                self.assertIn(f"RPM init-context backend={backend} mode=Enforcing", result.stdout)
                label = "unrecognized" if scenario == "invalid-context" else "var_run_t"
                self.assertIn(f"target=isolated-db uid-gid-mode=0:0:700 fs=tmpfs selinux-type={label}", result.stdout)
                self.assertIn("continued-to-key-import", result.stdout)
                self.assertNotIn("RPM init-audit", result.stdout)

    def test_failure_retains_exact_exit_and_reports_only_classified_evidence(self):
        for scenario, category, audit in (
            ("denial", "lock-permission-denied", "enforcing-denial source=audit target=transaction-lock"),
            ("journal-denial", "lock-permission-denied", "enforcing-denial source=kernel-journal"),
            ("unrelated", "lock-permission-denied", "no-matching-record"),
            ("permissive", "lock-permission-denied", "no-matching-record"),
            ("audit-oversize", "lock-permission-denied", "oversize source=audit"),
            ("no-match", "lock-permission-denied", "no-matching-record"),
            ("empty", "empty", "unavailable"),
            ("unknown", "unrecognized", "unavailable"),
            ("database-open", "database-open", "unavailable"),
            ("oversize", "oversize", "unavailable"),
            ("stderr-unavailable", "unavailable", "unavailable"),
        ):
            with self.subTest(scenario=scenario):
                result = self.run_init(scenario)
                self.assertEqual(result.returncode, 255)
                self.assertIn("RPM check=db-init rc=255", result.stdout)
                self.assertIn(f"RPM init-stderr category={category}", result.stdout)
                self.assertIn(f"RPM init-audit status={audit}", result.stdout)
                self.assertNotIn("continued-to-key-import", result.stdout)


class RoutingTests(unittest.TestCase):
    def test_one_full_rocky_job_uses_existing_fail_closed_routing(self):
        workflow = (ROOT / ".github/workflows/vm-netbox-upgrades.yml").read_text()
        jobs = workflow.split("\njobs:\n", 1)[1]
        self.assertEqual(re.findall(r"^  ([\w-]+):$", jobs, re.MULTILINE), ["scope", "verify", "rocky"])
        ubuntu, rocky = jobs.split("\n  rocky:", 1)
        condition = "${{ !cancelled() && (needs.scope.result != 'success' || needs.scope.outputs.netbox != 'false') }}"
        for job in (ubuntu, rocky):
            self.assertIn(f"needs: scope\n    if: {condition}", job)
        self.assertIn("name: Rocky Linux 9 / migration environment and native builds", rocky)
        self.assertIn("timeout-minutes: 90", rocky)
        self.assertIn("persist-credentials: false", rocky)
        self.assertNotIn("upload-artifact", rocky)
        self.assertIn("run: bash scripts/ci/rocky-vm-host.sh", rocky)
        self.assertIn("workflow_call:", workflow)
        self.assertIn("permissions:\n  contents: read", workflow)
        self.assertIn("uses: ./.github/workflows/vm-netbox-upgrades.yml",
                      (ROOT / ".github/workflows/full-regression.yml").read_text())
        for path in (
            "scripts/ci/rocky_ci_trust.py", "scripts/ci/rocky-vm-host.sh",
            "scripts/ci/rocky-vm-guest.sh", "scripts/ci/rocky-native-boundaries.py",
            "scripts/ci/migration-environment-e2e.py", "tests/test_rocky_ci_trust.py",
        ):
            self.assertIn(f"      - '{path}'", workflow)
            self.assertIn("netbox", test_scope.file_scope(path))
        self.assertEqual(test_scope.file_scope("scripts/ci/unknown.py"), test_scope.ALL)
