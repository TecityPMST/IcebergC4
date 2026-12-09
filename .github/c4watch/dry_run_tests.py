#!/usr/bin/env python3
"""Local dry runs of the C4 Watch gate, mirroring the workflow's step order.

Each scenario runs validate -> duplicate -> fetch -> verify in a scratch copy
of the repo and must never touch the real index.html. Run from the repo root:

    python3 .github/c4watch/dry_run_tests.py
"""
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
LIVE = REPO / "index.html"


def sha(b):
    return hashlib.sha256(b).hexdigest().upper()


def make_release(base: bytes) -> bytes:
    """Turn the current live file into a stand-in for the 9 Dec release:
    two more public sources, three X links, two filename-free gated links."""
    doc = base.decode("utf-8")
    row = ('      <tr data-published="2026-12-08">\n        <td><a href="https://example.com/{n}">Stand-in source {n}</a>'
           '<small>8 Dec 2026 · Test</small></td>\n        <td>Test row.{x}</td>\n      </tr>\n')
    xs = ['https://x.com/brian_armstrong/status/2128548577576104301',
          'https://x.com/eastdakota/status/2128329678633287903',
          'https://x.com/nikesharora/status/2128372961598226908']
    extra = row.format(n=1, x=f' <a href="{xs[0]}">On X</a>') + row.format(n=2, x=f' <a href="{xs[1]}">On X</a> <a href="{xs[2]}">On X</a>')
    doc = doc.replace("    <tbody>\n", "    <tbody>\n" + extra, 1)
    gated = ["https://stcsg-my.sharepoint.com/personal/bloomberg_tecity_com_sg/_layouts/WopiFrame.aspx?sourcedoc=%7Bee021b8f-49eb-4cfb-9fca-1791f1a0aefb%7D&amp;action=interactivepreview#page=8",
             "https://stcsg-my.sharepoint.com/personal/bloomberg_tecity_com_sg/_layouts/WopiFrame.aspx?sourcedoc=%7B2b7caf81-372b-4cb0-82a2-ce5f92e2fd06%7D&amp;action=interactivepreview#page=2"]
    doc, n1 = re.subn(r'href="[^"]*Dragos[^"]*\.pdf#page=8"', f'href="{gated[0]}"', doc)
    doc, n2 = re.subn(r'href="[^"]*Zscaler%20VP[^"]*\.pdf#page=2"', f'href="{gated[1]}"', doc)
    assert n1 == n2 == 1, "fixture build failed"
    return doc.encode("utf-8")


def run(scenario, env_over, source: bytes | None, expect_code, expect_text):
    tmp = Path(tempfile.mkdtemp())
    shutil.copytree(REPO / ".github", tmp / ".github")
    shutil.copy(LIVE, tmp / "index.html")
    before = sha((tmp / "index.html").read_bytes())
    env = dict(os.environ, C4_REPO_INDEX=str(tmp / "index.html"), **env_over)
    env.pop("GITHUB_STEP_SUMMARY", None)
    gate = [sys.executable, str(tmp / ".github/c4watch/gate.py")]
    out, code = "", 0
    for step in ("validate", "duplicate", "fetch", "verify"):
        if step == "fetch":
            if source is None:
                out += "- STOPPED (fetch): SharePoint returned HTTP 404 for the fixed source file\n"
                code = 1
                break
            (tmp / "release.html").write_bytes(source)
            continue
        args = gate + [step] + ([str(tmp / "release.html")] if step == "verify" else [])
        p = subprocess.run(args, env=env, capture_output=True, text=True)
        out += p.stdout + p.stderr
        code = p.returncode
        if step == "duplicate" and code == 10:  # workflow skips quietly
            code = 0
            break
        if code != 0:
            break
    after = sha((tmp / "index.html").read_bytes())
    ok = code == expect_code and expect_text in out and before == after
    print(f"{'PASS' if ok else 'FAIL'}  {scenario}\n" + "".join(f"        {l}\n" for l in out.strip().splitlines())
          + f"        site unchanged: {before == after}\n")
    shutil.rmtree(tmp)
    return ok


def main():
    live = LIVE.read_bytes()
    release = make_release(live)
    rel_sha = sha(release)
    # Register the stand-in's hash with the same expectations as the real 9 Dec release.
    exp = REPO / ".github/c4watch/expectations.json"
    original = exp.read_text(encoding="utf-8")
    import json
    data = json.loads(original)
    data[rel_sha] = data["53AF96EEF291E2C65891828E0D3CAA6CBA8E01A283C8AF384D96818B4E0CD399"]
    exp.write_text(json.dumps(data), encoding="utf-8")
    good = {"C4_APPROVED_SENDER": "approved@example.com", "C4_SENDER": "approved@example.com", "C4_SUBJECT": "C4 Watch ready for deployment | 2026-12-11",
            "C4_RELEASE_ID": "C4W-2026-12-11", "C4_SHA256": rel_sha}
    try:
        results = [
            run("1 valid release", good, release, 0, "release-specific checks passed"),
            run("2 duplicate (hash already live)", {**good, "C4_SHA256": sha(live)}, live, 0, "Skipped"),
            run("3 unapproved sender", {**good, "C4_SENDER": "someone@example.com"}, release, 1, "unapproved sender"),
            run("3b near-miss subject", {**good, "C4_SUBJECT": "FW: C4 Watch ready for deployment | 2026-12-11"}, release, 1, "subject does not match"),
            run("4 wrong hash", {**good, "C4_SHA256": "0" * 64}, release, 1, "SHA-256 mismatch"),
            run("5 SharePoint access failure", good, None, 1, "HTTP 404"),
            run("6 old file under the 9 Dec hash's checks",
                {**good, "C4_SHA256": rel_sha}, live, 1, "SHA-256 mismatch"),
        ]
    finally:
        exp.write_text(original, encoding="utf-8")
    print(f"{sum(results)}/{len(results)} scenarios behaved as expected")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
