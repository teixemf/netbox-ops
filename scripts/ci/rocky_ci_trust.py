"""Acquire and verify the four fixed Rocky trust documents in ordinary CI."""

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
from html.parser import HTMLParser
from pathlib import Path

IMAGE = "Rocky-9-GenericCloud-Base-9.9-20261112.0.x86_64.qcow2"
PRIMARY = "21CB256AE16FC54C6E652949702D426D350D275D"
IMAGE_URL = f"https://download.rockylinux.org/pub/rocky/9/images/x86_64/{IMAGE}"
KEY_URL = "https://dl.rockylinux.org/pub/rocky/RPM-GPG-KEY-Rocky-9"
SOURCES = {
    "fingerprint.html": ("https://rockylinux.org/resources/gpg-key-info", 512 * 1024),
    "release-key.asc": (KEY_URL, 32 * 1024),
    "image.CHECKSUM": (f"{IMAGE_URL}.CHECKSUM", 16 * 1024),
    "image.CHECKSUM.asc": (f"{IMAGE_URL}.CHECKSUM.asc", 16 * 1024),
}
FETCH_TIMEOUT = 20
TOOL_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
FINGERPRINT = re.compile(r"(?<![A-Fa-f0-9])(?:[A-Fa-f0-9]{4}\s*){9}[A-Fa-f0-9]{4}(?![A-Fa-f0-9])")
REJECTED_SIGNATURE_STATUS = {
    "BADARMOR", "BADSIG", "ERRSIG", "ERROR", "EXPKEYSIG", "EXPSIG", "FAILURE",
    "KEYEXPIRED", "KEYREVOKED", "NODATA", "NO_PUBKEY", "REVKEYSIG", "SIGEXPIRED",
    "UNEXPECTED",
}


class TrustError(Exception):
    """A fixed diagnostic safe for the job log and summary."""


def fetch(name: str, directory: Path) -> bytes:
    url, limit = SOURCES[name]
    target = directory / name
    try:
        result = subprocess.run(
            [
                "/usr/bin/curl", "--disable", "--silent", "--show-error", "--fail",
                "--proto", "=https", "--max-redirs", "0", "--proxy", "", "--http1.1",
                "--request", "GET", "--connect-timeout", "6", "--max-time", str(FETCH_TIMEOUT),
                "--max-filesize", str(limit), "--output", str(target),
                "--write-out", "%{http_code}\n%{header_json}",
                "--url", url,
            ],
            env=TOOL_ENV, stdin=subprocess.DEVNULL, capture_output=True, check=True,
            timeout=FETCH_TIMEOUT + 2,
        )
        status, header_json = result.stdout.decode("utf-8").split("\n", 1)
        headers = json.loads(header_json)
        lengths = headers.get("content-length", [])
        transfer = headers.get("transfer-encoding", [])
        size = target.stat().st_size
        framed = (
            (not transfer and lengths == [str(size)])
            or (not lengths and [value.lower() for value in transfer] == ["chunked"])
        )
        if status != "200" or "content-range" in headers or not framed or not 0 < size <= limit:
            raise ValueError
        return target.read_bytes()
    except (OSError, ValueError, subprocess.SubprocessError):
        raise TrustError(f"{name} fetch failed: expected a complete bounded HTTPS 200") from None


class FingerprintPage(HTMLParser):
    """Read text and key links within each heading section."""

    def __init__(self) -> None:
        super().__init__()
        self.sections: list[tuple[list[str], list[str]]] = [([], [])]
        self.hidden = set()

    def handle_starttag(self, tag, attrs) -> None:
        if tag in {"script", "style", "template"}:
            self.hidden.add(tag)
        if self.hidden:
            return
        if re.fullmatch(r"h[1-6]", tag):
            self.sections.append(([], []))
        parts, links = self.sections[-1]
        if tag in {"p", "div", "br", "li", "tr", "td"}:
            parts.append(" ")
        if tag == "a":
            links.extend(value for key, value in attrs if key == "href")

    def handle_endtag(self, tag) -> None:
        self.hidden.discard(tag)
        if not self.hidden and tag in {"p", "div", "li", "tr", "td"}:
            self.sections[-1][0].append(" ")

    def handle_data(self, data) -> None:
        if not self.hidden:
            self.sections[-1][0].append(data)


def verify_publication(body: bytes, expected: str) -> None:
    page = FingerprintPage()
    try:
        page.feed(body.decode("utf-8"))
        page.close()
    except (ValueError, AssertionError):
        raise TrustError("independent fingerprint page is malformed") from None
    candidates = [
        "".join(match.split()).upper()
        for parts, links in page.sections if KEY_URL in links
        for match in FINGERPRINT.findall("".join(parts))
    ]
    if candidates != [expected]:
        raise TrustError("independent publication lacks one unambiguous linked release fingerprint")


def gpg(home: Path, phase: str, *args: str) -> str:
    try:
        result = subprocess.run(
            [
                "/usr/bin/gpg", "--no-options", "--homedir", str(home), "--batch", "--no-tty",
                "--no-autostart", "--disable-dirmngr", "--no-auto-key-locate", "--no-auto-key-retrieve",
                *args,
            ],
            env=TOOL_ENV, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=15,
        )
        return result.stdout.decode("utf-8")
    except (OSError, ValueError, subprocess.SubprocessError):
        raise TrustError(f"OpenPGP {phase} failed") from None


def verify_primary(listing: str, expected: str) -> None:
    primaries = []
    pending = False
    for fields in (line.split(":") for line in listing.splitlines()):
        record = fields[0]
        if record in {"sec", "ssb"}:
            raise TrustError("OpenPGP release key material must be public")
        if pending:
            if record != "fpr" or len(fields) < 10:
                raise TrustError("OpenPGP primary fingerprint is missing")
            primaries.append(fields[9])
        pending = record == "pub"
        if pending and (len(fields) < 2 or fields[1] in {"r", "e", "d", "i"}):
            raise TrustError("OpenPGP primary key is unusable")
    if pending or primaries != [expected]:
        raise TrustError("OpenPGP key must contain only the expected primary fingerprint")


def verify_status(output: str, expected: str) -> str:
    prefix = "[GNUPG:] "
    if any(not line.startswith(prefix) for line in output.splitlines()):
        raise TrustError("malformed OpenPGP status")
    records = [line[len(prefix):].split() for line in output.splitlines()]
    tags = [record[0] for record in records if record]
    if REJECTED_SIGNATURE_STATUS.intersection(tags) or any(
        tags.count(tag) != 1 for tag in ("NEWSIG", "GOODSIG", "VALIDSIG")
    ):
        raise TrustError("expected exactly one acceptable detached signature")
    signature = next(record[1:] for record in records if record and record[0] == "VALIDSIG")
    if len(signature) not in {9, 10}:
        raise TrustError("malformed OpenPGP valid-signature status")
    signer = signature[0]
    primary = signature[-1] if len(signature) == 10 else signer
    if (not re.fullmatch(r"[0-9A-F]{40}", signer) or primary != expected
            or signature[7] not in {"8", "9", "10"} or signature[8] not in {"00", "01"}):
        raise TrustError("unapproved OpenPGP signer, primary, digest algorithm or signature class")
    return signer


def check_armor(path: Path, label: bytes) -> None:
    try:
        body = path.read_bytes()
    except OSError:
        raise TrustError("OpenPGP input is unavailable") from None
    if body and body[0] & 0x80:
        return  # Binary OpenPGP; GnuPG verifies all reported signature packets.
    lines = body.strip().splitlines()
    begin = b"-----BEGIN PGP " + label + b"-----"
    end = b"-----END PGP " + label + b"-----"
    markers = tuple(line for line in lines if line.startswith((b"-----BEGIN ", b"-----END ")))
    if not lines or markers != (begin, end) or lines[0] != begin or lines[-1] != end:
        raise TrustError("expected one complete OpenPGP armor block")


def verify_signature(directory: Path, expected: str) -> str:
    key = directory / "release-key.asc"
    signature = directory / "image.CHECKSUM.asc"
    check_armor(key, b"PUBLIC KEY BLOCK")
    check_armor(signature, b"SIGNATURE")
    with tempfile.TemporaryDirectory(prefix="rocky-gpg-") as temp:
        home = Path(temp)
        # Inspect the supplied material before import, then verify the isolated keyring.
        verify_primary(gpg(home, "key inspection", "--with-colons", "--import-options", "show-only",
                           "--dry-run", "--import", str(key)), expected)
        gpg(home, "key import", "--import", str(key))
        verify_primary(gpg(home, "key listing", "--with-colons", "--list-keys", "--fingerprint"), expected)
        return verify_status(gpg(
            home, "detached verification", "--status-fd", "1", "--verify",
            str(signature), str(directory / "image.CHECKSUM"),
        ), expected)


def image_digest(body: bytes) -> str:
    # Rocky's per-image file uses a BSD-style tag. Accept standard sha256sum
    # records too, but never accept paths, a second record, or other algorithms.
    if re.search(rb"[^\x20-\x7e\t\r\n]", body):
        raise TrustError("authenticated checksum is not plain ASCII")
    lines = [line for line in body.decode("ascii").split("\n") if line.strip() and not line.startswith("#")]
    name = re.escape(IMAGE)
    pattern = rf"(?:SHA256 \({name}\) = ([a-fA-F0-9]{{64}})|([a-fA-F0-9]{{64}}) [ *]{name})\r?"
    match = re.fullmatch(pattern, lines[0]) if len(lines) == 1 else None
    if match is None:
        raise TrustError("authenticated checksum lacks exactly one SHA-256 entry for the pinned image")
    return (match[1] or match[2]).lower()


def acquire(output: Path) -> int:
    print("- Rocky lifecycle: NOT RUN")
    print(f"- Image filename: {IMAGE}")
    try:
        with tempfile.TemporaryDirectory(prefix="rocky-trust-") as temp:
            directory = Path(temp)
            documents = {}
            for name, (url, _) in SOURCES.items():
                print(f"- Source {name}: {url}")
                body = fetch(name, directory)
                documents[name] = body
                print(f"- {name}: {len(body)} bytes, SHA-256 {hashlib.sha256(body).hexdigest()}")
            verify_publication(documents["fingerprint.html"], PRIMARY)
            signer = verify_signature(directory, PRIMARY)
            digest = image_digest(documents["image.CHECKSUM"])
            output.mkdir(mode=0o700)
            for name, body in documents.items():
                (output / name).write_bytes(body)
    except (TrustError, OSError) as exc:
        failure = str(exc) if isinstance(exc, TrustError) else "could not preserve the public trust documents"
        print(f"- Trust acquisition: FAIL ({failure})")
        return 1
    print(f"- Verified primary fingerprint: {PRIMARY}")
    print(f"- Verified signer fingerprint: {signer}")
    print(f"- Authenticated image SHA-256: {digest}")
    print("- Trust acquisition: PASS")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new directory for the four verified public documents")
    raise SystemExit(acquire(parser.parse_args().output))
