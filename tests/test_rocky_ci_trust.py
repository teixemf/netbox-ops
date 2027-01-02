"""Offline tests for the CI-only Rocky trust acquisition contract."""

import builtins
import hashlib
import io
import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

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


class RoutingTests(unittest.TestCase):
    def test_native_lifecycle_requires_live_properties_and_exact_collection(self):
        native = runpy.run_path(str(ROOT / "scripts/ci/rocky-native-boundaries.py"))
        unit = "netbox-ops-ldap-0011223344556677.service"
        observation = native["LauncherObservation"](dict)
        observation.launch = (unit, ())
        observation.started.set()
        fields = {
            "ActiveState": "active",
            "MainPID": "123",
            "InaccessiblePaths": " ".join("-" + str(path.parent) for path in native["PROTECTED_FILES"]),
            **native["UNIT_PROPERTIES"],
        }
        for overrides, valid in (({}, True), ({"MainPID": "0"}, False), ({"MainPID": "invalid"}, False),
                                 ({"ActiveState": "inactive"}, False), ({"InaccessiblePaths": ""}, False),
                                 ({"DynamicUser": "no"}, False), ({"PrivateTmp": None}, False)):
            observation.verified = False
            observation.done.clear()
            status = dict(fields, **overrides)

            def show(*args, **kwargs):
                observation.done.set()
                return "\n".join(f"{key}={value}" for key, value in status.items() if value is not None).encode()

            with self.subTest(overrides=overrides), patch.dict(observation.observe.__func__.__globals__, checked=show):
                observation.observe()
                self.assertEqual(observation.verified, valid)

        collected = native["collected"]
        valid = b"LoadState=not-found\nActiveState=inactive\n"
        with patch.object(subprocess, "run") as call:
            call.return_value = subprocess.CompletedProcess([], 1, stdout=valid)
            collected(unit)
            self.assertEqual(call.call_args.args[0][-1], unit)
            for code, output in ((2, valid), (1, b""), (0, b"ActiveState=inactive\n"),
                                 (0, valid + b"ActiveState=active\n")):
                call.return_value = subprocess.CompletedProcess([], code, stdout=output)
                with self.subTest(code=code, output=output), self.assertRaises(AssertionError):
                    collected(unit)

    def test_ldap_direct_dependency_requires_the_exact_rocky_abi(self):
        verify = runpy.run_path(str(ROOT / "scripts/ci/rocky-native-boundaries.py"))["verify_ldap_abi"]
        needed = b" 0x0000000000000001 (NEEDED)  Shared library: [libldap.so.2]\n"
        verify(needed + needed.replace(b"libldap", b"liblber"))
        wrong = needed.replace(b".so.2", b".so.20")
        for link in (b"", wrong, needed + wrong, needed.replace(b"NEEDED", b"SONAME"),
                     needed.replace(b"libldap", b"libldap_r"), needed.replace(b"libldap", b"/tmp/libldap")):
            with self.subTest(link=link), self.assertRaises(AssertionError):
                verify(link)

    _initial = b"0100-0200 rw-p 00000000 00:00 0 [heap]\n"
    _openldap = b"1000-2000 r-xp 00000000 08:0a 11 /usr/lib64/libldap.so.2.0.200\n"
    _sasl = b"3000-4000 r-xp 00000000 08:0a 12 /usr/lib64/libsasl2.so.3.0.0\n"

    @staticmethod
    def _library(inode, *, device=os.makedev(8, 10), mode=0o100755, uid=0, directory="/usr/lib64"):
        info = SimpleNamespace(st_dev=device, st_ino=inode, st_mode=mode, st_uid=uid)
        return SimpleNamespace(parent=Path(directory), stat=lambda: info)

    def _check_ldap_probe(self, outcome, *, before=_initial, after=_openldap + _sasl, targets=None,
                          capability=1, version="3.4.8", origin=None, fail_import=None):
        probe = runpy.run_path(str(ROOT / "scripts/ci/rocky-native-boundaries.py"))["LDAP_IMPORT_PROBE"]
        extension = SimpleNamespace(__file__=origin or str(Path(sys.prefix) / "lib/_ldap.so"))
        ldap = SimpleNamespace(__version__=version, SASL_AVAIL=capability)
        real_import = builtins.__import__
        if targets is None:
            targets = [self._library(11), self._library(12)] * 2

        def observe_import(name, *args, **kwargs):
            if name == fail_import:
                raise ImportError("private import error")
            if name in ("_ldap", "ldap"):
                self.assertEqual(maps.call_count, 1 if name == "_ldap" else 2)
            return real_import(name, *args, **kwargs)

        with (patch.dict(sys.modules, _ldap=extension, ldap=ldap), redirect_stdout(io.StringIO()) as log,
              patch.object(Path, "resolve", autospec=True, side_effect=targets) as resolve,
              patch.object(Path, "read_bytes", side_effect=[before, after]) as maps,
              patch.object(builtins, "__import__", observe_import)):
            if outcome == "ok":
                exec(probe, {})
                self.assertEqual(maps.call_count, 2)
                self.assertEqual([call.args[0] for call in resolve.call_args_list],
                                 [Path("/usr/lib64/libldap.so.2"), Path("/usr/lib64/libsasl2.so.3")] * 2)
                self.assertTrue(all(call.kwargs == {"strict": True} for call in resolve.call_args_list))
            else:
                with self.assertRaises(SystemExit) as failure:
                    exec(probe, {})
                self.assertEqual(failure.exception.code, 1)
            self.assertEqual(log.getvalue(), outcome + "\n")

    def test_native_ldap_import_requires_new_executable_libraries_and_sasl_capability(self):
        ldap, sasl = self._openldap, self._sasl
        self._check_ldap_probe("ok")
        self._check_ldap_probe("ok", after=ldap.replace(b"libldap.", b"libldap_r.") + sasl)
        self._check_ldap_probe("sasl-capability", capability=0)
        self._check_ldap_probe("openldap-preexisting", before=ldap)
        self._check_ldap_probe("sasl-preexisting", before=sasl.replace(b"r-xp", b"r--p"))
        self._check_ldap_probe("sasl-mapping", after=ldap)
        self._check_ldap_probe("openldap-mapping", after=sasl)
        for old, new in ((b"08:0a", b"09:0a"), (b"08:0a", b"08:0b"), (b" 12 ", b" 13 "),
                         (b" 12 ", b" 0 "), (b"r-xp", b"r--p")):
            with self.subTest(replacement=new):
                self._check_ldap_probe("sasl-mapping", after=ldap + sasl.replace(old, new))
        for bad in (sasl.rstrip() + b" (deleted)\n", sasl.split(b" /")[0] + b"\n",
                    sasl.replace(b"08:0a", b"08:zz"), sasl.replace(b"r-xp", b"xxxp"),
                    sasl.replace(b"3000-4000", b"4000-3000"), sasl.rstrip()):
            with self.subTest(mapping=bad):
                self._check_ldap_probe("maps-read", after=ldap + sasl + bad)

    def test_native_ldap_same_file_hardlink_and_symlink(self):
        with tempfile.TemporaryDirectory() as work:
            target = Path(work, "libldap.so.2.0.200")
            target.touch()
            alias = Path(work, "libldap_r.so.2.0.200")
            alias.hardlink_to(target)
            abi = Path(work, "libldap.so.2")
            abi.symlink_to(target)
            info = abi.resolve(strict=True).stat()
            # Simulate Rocky ownership/location but take both identities from the filesystem.
            targets = [self._library(info.st_ino, device=info.st_dev), self._library(12)] * 2
            mapped = alias.stat()
            device = f"{os.major(mapped.st_dev):02x}:{os.minor(mapped.st_dev):02x}"
            row = f"1000-2000 r-xp 00000000 {device} {mapped.st_ino} {alias}\n".encode()
            self._check_ldap_probe("ok", after=row + self._sasl, targets=targets)

    def test_native_ldap_requires_stable_trusted_system_files(self):
        ldap, sasl = self._library(11), self._library(12)
        for bad in (FileNotFoundError("private"), self._library(0), self._library(11, uid=1),
                    self._library(11, mode=0o040755), self._library(11, mode=0o100775),
                    self._library(11, mode=0o100757), self._library(11, directory="/tmp")):
            with self.subTest(target=bad):
                self._check_ldap_probe("openldap-identity", targets=[bad])
        self._check_ldap_probe("sasl-identity", targets=[ldap, ldap])
        self._check_ldap_probe("openldap-identity", targets=[ldap, sasl, self._library(13)])
        self._check_ldap_probe("sasl-identity", targets=[ldap, sasl, ldap, self._library(12, device=1)])

    def test_native_ldap_child_classifies_import_origin_version_and_map_exceptions(self):
        for module, outcome in (("_ldap", "native-import"), ("ldap", "wrapper-import"), ("re", "unexpected")):
            with self.subTest(outcome=outcome):
                self._check_ldap_probe(outcome, fail_import=module)
        self._check_ldap_probe("maps-read", before=OSError("private map error"))
        self._check_ldap_probe("maps-read", after=OSError("private map error"))
        self._check_ldap_probe("maps-read", before=b"")
        self._check_ldap_probe("version", version="private version")
        self._check_ldap_probe("origin", origin="/outside-venv/private.so")

    def test_native_ldap_parent_requires_exact_success_or_a_fixed_failure_outcome(self):
        native = runpy.run_path(str(ROOT / "scripts/ci/rocky-native-boundaries.py"))
        verify = native["verify_ldap_import"]
        checked = Mock(return_value=b"ok\n")
        with patch.dict(verify.__globals__, checked=checked):
            verify("python")
        checked.assert_called_once_with(["python", "-I", "-c", native["LDAP_IMPORT_PROBE"]])

        cases = (
            (0, b"", "invalid-outcome"), (0, b"ok\nprivate", "invalid-outcome"),
            (0, b"origin\n", "invalid-outcome"), (1, b"", "invalid-outcome"),
            (1, b"private\n", "invalid-outcome"), (1, b"native-import\nprivate\n", "invalid-outcome"),
            (1, b" " * 100, "invalid-outcome"), (1, b"ok\n", "invalid-outcome"),
            (2, b"native-import\n", "invalid-outcome"),
            *((1, output, outcome) for output, outcome in native["LDAP_IMPORT_FAILURES"].items()),
        )
        for returncode, output, outcome in cases:
            checked = Mock(return_value=output)
            if returncode:
                checked.side_effect = subprocess.CalledProcessError(returncode, "private command", output=output,
                                                                    stderr=b"private error")
            with (self.subTest(returncode=returncode, output=output), patch.dict(verify.__globals__, checked=checked),
                  redirect_stdout(io.StringIO()) as log, self.assertRaises(SystemExit) as failure):
                verify("python")
            self.assertEqual(failure.exception.code, 1)
            status = f" status={returncode}" if returncode else ""
            self.assertEqual(log.getvalue(), f"FAIL: Rocky native boundary / guard{status} outcome={outcome}\n")

    def test_pre47_setup_reports_only_fixed_outcomes(self):
        path = ROOT / "scripts/ci/migration-environment-e2e.py"
        outcome = runpy.run_path(str(path))["pre47_setup_outcome"]
        self.assertEqual(outcome(subprocess.CalledProcessError(-15, "private", output="private")), " status=-15")
        self.assertEqual(outcome(subprocess.TimeoutExpired("private", 60, output="private")), " outcome=timeout")
        self.assertEqual(outcome(subprocess.CalledProcessError(999, "private")), "")
        self.assertEqual(outcome(ValueError("private")), "")
        fixture = path.read_text().split("def exercise_pre47_admin():", 1)[1]
        stages = re.findall(r"^    PHASE = 'pre-4\.7 fixture (.+)'$", fixture, re.MULTILINE)
        self.assertEqual(stages, ["configuration", "health", "timestamps", "service runtime", "sentinels"])

    def test_pre47_systemctl_classification_preserves_configuration_commands_and_timeout(self):
        from netbox_ops import config, migration_environment

        fixture = runpy.run_path(str(ROOT / "scripts/ci/migration-environment-e2e.py"))
        configure = fixture["configure"]
        phase = "pre-4.7 fixture configuration"
        units = fixture["UNITS"]
        commands = (("/usr/bin/systemctl", "stop", *reversed(units)),
                    ("/usr/bin/systemctl", "daemon-reload"), ("/usr/bin/systemctl", "start", *units))
        env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root", "LANG": "C.UTF-8"}
        source = (f"DATABASES = {{'default': {{'PASSWORD': {'a' * 48!r}}}}}\n"
                  f"SECRET_KEY = {'b' * 48!r}\nAPI_TOKEN_PEPPERS = {{1: {'c' * 48!r}}}\n")
        cases = ((True, None), (True, "stop"), (True, "daemon-reload"), (True, "start"), (False, "start"))
        for pre47, failing in cases:
            with self.subTest(pre47=pre47, failing=failing), tempfile.TemporaryDirectory() as work:
                root = Path(work)
                configuration = root / "configuration.py"
                configuration.write_text(source)
                policy = root / "policy.json"
                settings = dict(CONFIG=configuration, CI_ROOT=root / "private", POLICY=policy,
                                SERVICE_SOURCE=root / "service", MIGRATION_SOURCE=root / "migration",
                                CANARIES=set(), EXTERNAL_CANARIES=set(), PHASE=phase,
                                Path=Mock(return_value=root), private_write=Mock())
                seen = []

                def run(command, **kwargs):
                    action = command[1]
                    seen.append(configure.__globals__["PHASE"])
                    timeout = 120 if action == "stop" else 60
                    self.assertEqual(kwargs, dict(check=True, capture_output=True, timeout=timeout, env=env))
                    if action == failing:
                        raise subprocess.TimeoutExpired(command, timeout, output=b"private")
                    return subprocess.CompletedProcess(command, 0, stdout=b"")

                with (patch.dict(configure.__globals__, settings), patch.object(config, "CONFIG_PATH", policy),
                      patch.object(config, "load_config", return_value="configuration") as load,
                      patch.object(migration_environment, "initialize_binding_key", return_value=True),
                      patch.object(subprocess, "run", side_effect=run) as call):
                    if failing is None:
                        self.assertEqual(configure("hybrid", pre47=pre47)[0], "configuration")
                        load.assert_called_once_with(policy)
                    else:
                        with self.assertRaises(subprocess.TimeoutExpired) as failure:
                            configure("hybrid", pre47=pre47)
                        self.assertEqual(fixture["pre47_setup_outcome"](failure.exception), " outcome=timeout")
                        load.assert_not_called()
                    final_phase = f"{phase} systemctl {failing}" if failing and pre47 else phase
                    self.assertEqual(configure.__globals__["PHASE"], final_phase)
                actions = [command[1] for command in commands]
                expected = commands if failing is None else commands[:actions.index(failing) + 1]
                self.assertEqual([item.args[0] for item in call.call_args_list], list(expected))
                self.assertEqual(seen, [f"{phase} systemctl {c[1]}" if pre47 else phase for c in expected])

    def test_qemu_boot_error_emits_only_a_bounded_host_category(self):
        host = (ROOT / "scripts/ci/rocky-vm-host.sh").read_text()
        classify = host[host.index("qemu_boot_error()"):host.index("\nrequire_boot_process()")]
        prefix = "qemu-system-x86_64: "
        for error, category in (
            (prefix + "Could not set up host forwarding rule 'private'", "host-forward"),
            (prefix + "Failed to get shared write lock on '/private/data'", "disk-lock"),
            (prefix + "Could not open '/private/data': Permission denied", "disk-permission"),
            (prefix + "Could not open backing file '/private/data'", "disk-open"),
            (prefix + "Could not access KVM kernel module: No such file or directory",
             "kvm-setup operation=open-device reason=device-missing"),
            (prefix + "Could not access KVM kernel module: Permission denied",
             "kvm-setup operation=open-device reason=permission-denied"),
            (prefix + "ioctl(KVM_CREATE_VM) failed: Device or resource busy",
             "kvm-setup operation=create-vm reason=resource-busy"),
            (prefix + "failed to initialize kvm: Operation not permitted",
             "kvm-setup operation=initialize reason=operation-not-permitted"),
            (prefix + "failed to initialize kvm: private-specific error",
             "kvm-setup operation=initialize reason=unrecognized"),
            (prefix + "write failed: No space left on device", "storage-full"),
            ("KVM internal error. Suberror: 1", "kvm-runtime"),
            ("guest console: " + prefix + "Could not open '/private/data'", "unrecognized"),
            ("x" * 8192 + "\n" + prefix + "Could not open '/private/data'", "unrecognized"),
            ("", "no-output"),
        ):
            with self.subTest(category=category), tempfile.TemporaryDirectory() as work:
                log = Path(work) / "qemu.log"
                log.write_text(error)
                result = subprocess.run(
                    ["bash", "-o", "pipefail", "-c", classify + '\nqemu_boot_error "$1"', "qemu-test", log],
                    capture_output=True, text=True, timeout=5, check=True,
                )
                self.assertEqual(result.stdout, category + "\n")
                self.assertEqual(result.stderr, "")

    def test_rocky_boot_fails_on_any_qemu_exit_and_keeps_bounded_readiness(self):
        host = (ROOT / "scripts/ci/rocky-vm-host.sh").read_text()
        self.assertNotIn("-no-reboot", host)
        self.assertIn("StrictHostKeyChecking=yes", host)
        readiness = host[host.index("qemu_boot_error()"):host.index("\nboot()")]
        fixture = r"""
set -Eeuo pipefail
vm_pid=42
boot_dir=/nonexistent-rocky-test-directory
ssh_command=(ssh)
checks=0
kill() {
  checks=$((checks + 1))
  [[ "$1:$2" == '-0:42' ]]
  case "$scenario" in
    exit-zero|exit-nonzero) return 1 ;;
    exit-after-ssh) [[ "$checks" == 1 ]]; return ;;
  esac
}
wait() {
  [[ "$1" == 42 ]] || return 99
  echo reaped
  if [[ "$scenario" == exit-nonzero ]]; then return 7; fi
}
timeout() {
  [[ "$*" == "8 ssh true" ]] || return 99
  echo probe
  [[ "$scenario" != timeout ]]
}
guest() { [[ "$1" == "sudo cloud-init status --wait" && "$scenario" != cloud-init-failure ]]; }
sleep() { [[ "$1" == 3 ]]; }
fail() { exit 1; }
scenario=$1
"""
        for scenario, probes, exit_status in (
            ("ready", 1, None),
            ("timeout", 60, None),
            ("cloud-init-failure", 1, None),
            ("exit-zero", 0, 0),
            ("exit-nonzero", 0, 7),
            ("exit-after-ssh", 1, 0),
        ):
            with self.subTest(scenario=scenario):
                result = subprocess.run(
                    ["bash", "-c", fixture + readiness + "\nwait_for_boot", "rocky-boot", scenario],
                    capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(result.returncode == 0, scenario == "ready", result.stderr)
                self.assertEqual(result.stdout.splitlines().count("probe"), probes)
                if exit_status is None:
                    self.assertNotIn("reaped", result.stdout)
                else:
                    self.assertEqual(result.stdout.splitlines().count("reaped"), 1)
                    self.assertIn(f"FAIL: QEMU exited during boot readiness (status={exit_status})", result.stderr)
                    self.assertIn("QEMU host error category: unavailable", result.stderr)

    def test_rocky_boot_restores_only_runner_acl_and_requires_effective_access(self):
        host = (ROOT / "scripts/ci/rocky-vm-host.sh").read_text()
        access = host[host.index("require_kvm_access()"):host.index("\nboot()")]
        self.assertIn("  require_kvm_access\n  env -i PATH=/usr/bin:/bin LC_ALL=C qemu-system-x86_64", host)
        fixture = r"""
set -Eeuo pipefail
scenario=$1
readable=yes writable=yes
test() {
  [[ $# == 2 && "$2" == /dev/kvm ]] || return 99
  case "$1" in
    -c) [[ "$scenario" != missing ]] ;;
    -r) [[ "$readable" == yes ]] ;;
    -w) [[ "$writable" == yes ]] ;;
    *) return 99 ;;
  esac
}
id() { [[ "$*" == -un ]] && echo runner; }
sudo() {
  [[ "$*" == "-n setfacl -m u:runner:rw /dev/kvm" ]] || return 99
  echo acl
  [[ "$scenario" != denied ]] || return 1
  if [[ "$scenario" != ineffective ]]; then readable=yes writable=yes; fi
}
fail() { exit 1; }
"""
        launches = """
require_kvm_access
echo launch
if [[ "$scenario" != retained ]]; then
  writable=no
  if [[ "$scenario" != read_only ]]; then readable=no; fi
fi
require_kvm_access
echo launch
"""
        for scenario, acl_writes, allowed_launches in (
            ("retained", 0, 2),
            ("restored", 1, 2),
            ("read_only", 1, 2),
            ("denied", 1, 1),
            ("ineffective", 1, 1),
            ("missing", 0, 0),
        ):
            with self.subTest(scenario=scenario):
                result = subprocess.run(
                    ["bash", "-c", fixture + access + launches, "rocky-kvm", scenario],
                    capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(result.returncode == 0, allowed_launches == 2, result.stderr)
                self.assertEqual(result.stdout.splitlines().count("acl"), acl_writes)
                self.assertEqual(result.stdout.splitlines().count("launch"), allowed_launches)

    def test_prepared_image_requires_sanitation_shutdown_request_and_clean_exit(self):
        host = (ROOT / "scripts/ci/rocky-vm-host.sh").read_text()
        wait = host[host.index("wait_vm_exit()"):host.index("stop_vm()")]
        prepare = host[host.index("# Sanitation removes"):host.index("qemu-img check -q -f qcow2 prepared.qcow2")]
        fixture = r"""
set -Eeuo pipefail
key_hash=fixture vm_pid=42 boot_dir=fixture
fail() { exit 1; }
sudo() {
  case "$1" in
    /usr/bin/bash) echo sanitation; [[ "$1:$2:$3:$4" == /usr/bin/bash:/home/rocky/rocky-vm-guest.sh:prepare:fixture && "$case" != sanitation ]] ;;
    systemd-run)
      echo schedule
      [[ "$*" == "systemd-run --quiet --on-active=2s --timer-property=AccuracySec=100ms /usr/bin/systemctl poweroff --no-block" && "$case" != schedule ]]
      ;;
    *) return 1 ;;
  esac
}
guest() { echo ssh; bash -c "$1" && [[ "$case" != disconnect ]]; }
kill() { [[ "$case" == timeout ]]; }
sleep() { :; }
wait() { echo wait; [[ "$case" != abnormal-exit ]]; }
rm() { :; }
qemu-img() { echo convert; }
export -f sudo
case=$1
export case
"""
        for case, expected in {
            "success": ["ssh", "sanitation", "schedule", "wait", "convert"],
            "sanitation": ["ssh", "sanitation"],
            "schedule": ["ssh", "sanitation", "schedule"],
            "disconnect": ["ssh", "sanitation", "schedule"],
            "timeout": ["ssh", "sanitation", "schedule"],
            "abnormal-exit": ["ssh", "sanitation", "schedule", "wait"],
        }.items():
            with self.subTest(case=case):
                result = subprocess.run(
                    ["bash", "-c", fixture + wait + prepare, "rocky-preparation", case],
                    capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(result.returncode == 0, case == "success", result.stderr)
                self.assertEqual(
                    [line for line in result.stdout.splitlines() if not line.startswith("PASS:")], expected
                )

    def test_guest_requires_signed_native_dnf_before_identity_checks(self):
        guest = (ROOT / "scripts/ci/rocky-vm-guest.sh").read_text()
        self.assertIn("for repo in BaseOS AppStream CRB", guest)
        self.assertIn("gpgcheck=1\nrepo_gpgcheck=1\n", guest)
        self.assertIn("sslverify=1\nskip_if_unavailable=0", guest)
        self.assertIn('gpgkey=file://$work/rocky-release-key.asc', guest)
        self.assertIn("base.repos.iter_enabled()", guest)
        self.assertIn("repo.gpgcheck and repo.repo_gpgcheck and repo.sslverify", guest)
        self.assertIn('dnf_ci=(dnf -c "$work/dnf.conf" -y)', guest)
        self.assertNotRegex(guest, r"--nogpgcheck|rpmkeys|--dbpath")
        install = guest.index('install "${package_names[@]}" >')
        self.assertLess(guest.index("native_keys before"), install)
        self.assertLess(install, guest.index("native_keys after"))
        self.assertLess(guest.index("native_keys after"), guest.index("stage=installed-rpm-identities"))
        self.assertIn('else\n    rc=$?\n    printf \'FAIL: native DNF install exit=', guest)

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

    def test_native_check_runs_once_on_the_verified_external_overlay(self):
        guest = (ROOT / "scripts/ci/rocky-vm-guest.sh").read_text()
        command = '/opt/netbox-ops/scripts/ci/rocky-native-boundaries.py'
        self.assertEqual(guest.count(command), 1)
        early = guest.index('if [[ "$mode" == external ]]; then\n  stage=native-boundaries')
        self.assertLess(guest.index("PASS: clean independent overlay"), early)
        self.assertLess(early, guest.index(command))
        self.assertLess(guest.index(command), guest.index("stage=postgresql-socket-and-label"))
        self.assertLess(guest.index("stage=product-install"), guest.index("stage=real-migration-lifecycle"))

    def test_native_path_probes_create_readable_files_and_leave_no_fixture_state(self):
        script = ROOT / "scripts/ci/rocky-native-boundaries.py"
        probes = runpy.run_path(str(script))["protected_path_probes"]
        namespace = probes.__wrapped__.__globals__
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "manage.py"
            source.write_text("source fixture")
            paths = (source, root / "state/probe", root / "config/probe")

            def check_access(command):
                if command[0] == "/usr/sbin/restorecon":
                    self.assertEqual(command[1:], ["-RF", str(paths[1].parent), str(paths[2].parent)])
                    return
                self.assertEqual(command[:4], ["/usr/sbin/runuser", "-u", "netbox", "--"])
                self.assertEqual(command[-3:], list(map(str, paths)))
                for path in paths[1:]:
                    self.assertEqual(path.parent.stat().st_mode & 0o777, 0o755)
                    self.assertEqual(path.stat().st_mode & 0o777, 0o644)
                    self.assertTrue(path.read_text())

            with patch.dict(namespace, PROTECTED_FILES=paths, checked=check_access):
                with probes():
                    self.assertTrue(all(path.is_file() for path in paths))
                self.assertFalse(any(path.parent.exists() for path in paths[1:]))
                with self.assertRaisesRegex(RuntimeError, "failed native check"):
                    with probes():
                        raise RuntimeError("failed native check")
                self.assertFalse(any(path.parent.exists() for path in paths[1:]))
                paths[2].parent.mkdir()
                paths[2].write_text("existing state")
                with self.assertRaises(FileExistsError):
                    with probes():
                        self.fail("Existing paths must prevent the native check")
                self.assertFalse(paths[1].parent.exists())
                self.assertEqual(paths[2].read_text(), "existing state")
                self.assertEqual(source.read_text(), "source fixture")
