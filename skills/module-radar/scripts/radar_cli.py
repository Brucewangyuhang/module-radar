#!/usr/bin/env python3
"""
Self-contained lightweight CLI client for the Module Radar skill (v0.2.0).
Resolves repository-relative paths and `--lines auto` git diffs locally on the client
machine so remote radar servers (e.g. http://192.168.50.122:7890) work seamlessly.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def _run_git(cwd: Path, args: List[str]) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def resolve_local_file_and_lines(file_arg: str, lines_arg: str) -> Tuple[str, Any]:
    p = Path(file_arg)
    probe_dir = (p.parent if p.is_absolute() else (Path.cwd() / p.parent)).resolve()
    if not probe_dir.exists():
        probe_dir = Path.cwd().resolve()

    top = _run_git(probe_dir, ["rev-parse", "--show-toplevel"])
    rel_file = file_arg.replace("\\", "/").lstrip("./")
    repo_root: Optional[Path] = None
    if top and top.strip():
        repo_root = Path(top.strip()).resolve()
        abs_target = (p if p.is_absolute() else (Path.cwd() / p)).resolve()
        try:
            rel_file = str(abs_target.relative_to(repo_root)).replace("\\", "/")
        except ValueError:
            pass

    if str(lines_arg).strip().lower() == "auto" and repo_root is not None:
        diff_out = _run_git(repo_root, ["diff", "-U0", "HEAD", "--", rel_file])
        if diff_out is None:
            diff_out = _run_git(repo_root, ["diff", "-U0", "--", rel_file]) or ""
        ranges: List[List[int]] = []
        for line in diff_out.splitlines():
            if line.startswith("@@ "):
                m = HUNK_RE.match(line)
                if m:
                    s = max(1, int(m.group(1)))
                    cnt = int(m.group(2)) if m.group(2) is not None else 1
                    e = s if cnt <= 1 else (s + cnt - 1)
                    if ranges and s <= ranges[-1][1] + 1:
                        ranges[-1][1] = max(ranges[-1][1], e)
                    else:
                        ranges.append([s, e])
        if ranges:
            return rel_file, ranges

    return rel_file, lines_arg


def request_radar(
    server: str, method: str, path: str, payload: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    url = server.rstrip("/") + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=4) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        print(
            f"[module-radar] Radar server unreachable at {server} ({exc}).\n"
            f"Start it with: python3 radar.py serve --project <workspace_path>",
            file=sys.stderr,
        )
        sys.exit(1)


def main() -> int:
    default_url = os.environ.get("MODULE_RADAR_URL", "http://127.0.0.1:7890")
    parser = argparse.ArgumentParser(description="Module Radar Universal Skill Client v0.2.0")
    sub = parser.add_subparsers(dest="cmd", required=True)

    for name in ("claim", "report"):
        p = sub.add_parser(name)
        p.add_argument("--agent", required=True)
        p.add_argument("--file", required=True)
        p.add_argument("--lines", default="all" if name == "claim" else "auto")
        p.add_argument("--summary", default="")
        p.add_argument("--server", default=default_url)

    p_clear = sub.add_parser("clear")
    p_clear.add_argument("--agent", default=None)
    p_clear.add_argument("--file", default=None)
    p_clear.add_argument("--server", default=default_url)

    p_status = sub.add_parser("status")
    p_status.add_argument("--server", default=default_url)

    args = parser.parse_args()

    if args.cmd in ("claim", "report"):
        rel_file, resolved_lines = resolve_local_file_and_lines(args.file, args.lines)
        host = (urlparse(args.server).hostname or "").lower()
        same_host = host in ("127.0.0.1", "localhost", "::1")
        res = request_radar(
            args.server,
            "POST",
            f"/api/{args.cmd}",
            {
                "agent": args.agent,
                "file": rel_file,
                "lines": resolved_lines,
                "summary": args.summary,
                "same_host": same_host,
            },
        )
        state = res.get("file_state", "none")
        print(f"[Module Radar] {res.get('file')} -> {state.upper()}")
        if state == "red":
            for c in res.get("conflicts", []):
                ov = c["overlap"]
                print(
                    f"  CONFLICT: {c['agent_a']} vs {c['agent_b']} overlapping at L{ov[0]}-L{ov[1]}"
                )
            return 2
        return 0

    if args.cmd == "clear":
        rel_file = None
        if args.file:
            rel_file, _ = resolve_local_file_and_lines(args.file, "all")
        res = request_radar(
            args.server,
            "POST",
            "/api/clear",
            {"agent": args.agent, "file": rel_file},
        )
        print(f"[Module Radar] Cleared {res.get('removed', 0)} record(s).")
        return 0

    snap = request_radar(args.server, "GET", "/api/state")
    c = snap.get("counts", {})
    print(
        f"[Module Radar] Project: {snap.get('project_name')} "
        f"({len(snap.get('modules', []))} modules / {len(snap.get('files', []))} files) | "
        f"RED={c.get('red', 0)} BLUE={c.get('blue', 0)} GREEN={c.get('green', 0)} COUPLED={c.get('coupled', 0)}"
    )
    return 2 if c.get("red", 0) > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
