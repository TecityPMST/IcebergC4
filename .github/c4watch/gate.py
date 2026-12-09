#!/usr/bin/env python3
"""C4 Watch release gate.

Every check that decides whether a release may go live lives here, so the
GitHub workflow and local dry runs exercise the same code.

Subcommands
  validate                 check sender, subject, Release-ID and SHA-256 (from env)
  duplicate                exit 10 if the SHA-256 is already deployed
  verify FILE              hash FILE against the release SHA-256 and run content checks
  verify-live URL          fetch the live page and run the same checks
  record                   append the release to the ledger
  last-verified            print the last verified release (rollback point)

Exit codes: 0 ok, 10 duplicate (skip), anything else = stop and report.
"""
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
LEDGER = HERE / "deployed.json"
EXPECTATIONS = HERE / "expectations.json"

SUBJECT_RE = re.compile(r"^C4 Watch ready for deployment \| (\d{4})-(\d{2})-(\d{2})$")
RELEASE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SHA_RE = re.compile(r"^[0-9A-Fa-f]{64}$")
MAX_BYTES = 5 * 1024 * 1024


class GateError(Exception):
    pass


def env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise GateError(f"missing {name}")
    return value


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest().upper()


def summary(line):
    print(line)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def load_ledger():
    if LEDGER.exists():
        return json.loads(LEDGER.read_text(encoding="utf-8"))
    return {"releases": []}


# ---------------------------------------------------------------- validate
def cmd_validate():
    approved = env("C4_APPROVED_SENDER").lower()
    sender = env("C4_SENDER").lower()
    subject = env("C4_SUBJECT")
    release_id = env("C4_RELEASE_ID")
    sha = env("C4_SHA256")
    if sender != approved:
        raise GateError(f"unapproved sender: {sender}")
    m = SUBJECT_RE.match(subject)
    if not m:
        raise GateError(f"subject does not match the release pattern: {subject!r}")
    try:
        datetime(int(m[1]), int(m[2]), int(m[3]))
    except ValueError:
        raise GateError(f"subject date is not a real date: {subject!r}")
    if not RELEASE_ID_RE.match(release_id):
        raise GateError(f"malformed Release-ID: {release_id!r}")
    if not SHA_RE.match(sha):
        raise GateError("malformed SHA-256 (expected 64 hex characters)")
    summary(f"- Request valid: release `{release_id}`, sender {sender}, subject date {m[1]}-{m[2]}-{m[3]}")


# --------------------------------------------------------------- duplicate
def cmd_duplicate():
    sha = env("C4_SHA256").upper()
    for rel in load_ledger()["releases"]:
        if rel["sha256"].upper() == sha:
            summary(f"- Skipped: SHA-256 already deployed as release `{rel['release_id']}` on {rel['deployed_at']}")
            return 10
    live = Path(os.environ.get("C4_REPO_INDEX", "index.html"))
    if live.exists() and sha256_bytes(live.read_bytes()) == sha:
        summary("- Skipped: SHA-256 matches the index.html already on main")
        return 10
    summary("- Not a duplicate")
    return 0


# ----------------------------------------------------------- content checks
def section(doc, sid):
    m = re.search(r'<section id="%s"[^>]*>(.*?)</section>' % re.escape(sid), doc, re.S)
    if not m:
        raise GateError(f"section #{sid} is missing")
    return m.group(1)


def content_checks(data, sha):
    if len(data) > MAX_BYTES:
        raise GateError(f"file is {len(data)} bytes, over the {MAX_BYTES}-byte limit")
    try:
        doc = data.decode("utf-8")
    except UnicodeDecodeError:
        raise GateError("file is not valid UTF-8")
    if doc.lstrip("﻿").startswith("---"):
        raise GateError("file starts with front matter; GitHub Pages would rewrite it")
    if "<title>C4 Watch" not in doc:
        raise GateError("title is not C4 Watch; wrong file?")

    ids = set(re.findall(r'\bid="([^"]+)"', doc))
    for anchor in ("assessments", "watch", "sources"):
        if f'href="#{anchor}"' not in doc or anchor not in ids:
            raise GateError(f"navigation target #{anchor} does not open")

    hrefs = [html.unescape(h) for h in re.findall(r'<a\s[^>]*href="([^"]+)"', doc)]
    counts = {
        "public_sources": section(doc, "online").count("<tr data-published"),
        "alphasense": section(doc, "alpha").count("<li>"),
        "saved_reports": section(doc, "local").count("<li>"),
        "x_links": len({h for h in hrefs if re.match(r"https://(www\.)?(x|twitter)\.com/", h)}),
        "gated_links": len([h for h in hrefs if "WopiFrame.aspx" in h and "sourcedoc=" in h]),
    }
    for h in hrefs:
        if "WopiFrame.aspx" in h and re.search(r"\.(pdf|xlsx|docx|pptx)\b", h, re.I):
            raise GateError(f"permission-gated link exposes a filename: {h[:120]}")
    if counts["public_sources"] == 0 or counts["saved_reports"] == 0:
        raise GateError("source tables are empty")

    expected = {}
    if EXPECTATIONS.exists():
        expected = json.loads(EXPECTATIONS.read_text(encoding="utf-8")).get(sha.upper(), {})
    for key, want in expected.get("counts", {}).items():
        if counts.get(key) != want:
            raise GateError(f"{key}: expected {want}, found {counts.get(key)}")
    for url in expected.get("required_links", []):
        if url not in hrefs:
            raise GateError(f"required link missing: {url}")

    label = "release-specific checks passed" if expected else "no release-specific expectations; structural checks only"
    summary(
        "- Content: {public_sources} public sources, {alphasense} AlphaSense, {saved_reports} saved reports, "
        "{x_links} X links, {gated_links} permission-gated links; Assessments, Watch questions and Sources open ({label})".format(
            label=label, **counts
        )
    )
    return counts


def cmd_verify(path):
    sha = env("C4_SHA256").upper()
    data = Path(path).read_bytes()
    got = sha256_bytes(data)
    if got != sha:
        raise GateError(f"SHA-256 mismatch: release email {sha}, SharePoint file {got}")
    summary(f"- SharePoint file SHA-256 matches the release email ({len(data)} bytes)")
    content_checks(data, sha)


def cmd_verify_live(url):
    sha = env("C4_SHA256").upper()
    attempts = int(os.environ.get("C4_LIVE_ATTEMPTS", "40"))
    delay = int(os.environ.get("C4_LIVE_DELAY", "15"))
    got = None
    for i in range(attempts):
        req = urllib.request.Request(
            f"{url}?v={int(time.time())}", headers={"Cache-Control": "no-cache", "User-Agent": "c4-watch-deploy"}
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
            got = sha256_bytes(data)
            if got == sha:
                summary(f"- Live file SHA-256 matches the approved hash after {i + 1} check(s): {url}")
                content_checks(data, sha)
                return
        except Exception as exc:  # network blips while Pages rebuilds
            got = f"error: {exc}"
        time.sleep(delay)
    raise GateError(f"live file never matched the approved hash (last seen {got})")


# ------------------------------------------------------------------ ledger
def cmd_record():
    ledger = load_ledger()
    ledger["releases"].append(
        {
            "release_id": env("C4_RELEASE_ID"),
            "sha256": env("C4_SHA256").upper(),
            "commit": os.environ.get("C4_COMMIT", ""),
            "run_url": os.environ.get("C4_RUN_URL", ""),
            "deployed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    )
    LEDGER.write_text(json.dumps(ledger, indent=2) + "\n", encoding="utf-8")


def cmd_last_verified():
    rels = load_ledger()["releases"]
    if not rels:
        print("none recorded")
        return
    r = rels[-1]
    print(f"release {r['release_id']} · SHA-256 {r['sha256']} · commit {r.get('commit') or 'n/a'}")


def main(argv):
    if not argv:
        print(__doc__)
        return 2
    cmd, args = argv[0], argv[1:]
    try:
        if cmd == "validate":
            cmd_validate()
        elif cmd == "duplicate":
            return cmd_duplicate()
        elif cmd == "verify":
            cmd_verify(args[0])
        elif cmd == "verify-live":
            cmd_verify_live(args[0])
        elif cmd == "record":
            cmd_record()
        elif cmd == "last-verified":
            cmd_last_verified()
        else:
            raise GateError(f"unknown command {cmd}")
    except GateError as exc:
        summary(f"- STOPPED ({cmd}): {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
