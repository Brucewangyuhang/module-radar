#!/usr/bin/env python3
"""
Self-contained lightweight CLI client for the Module Radar skill.
Works standalone even when `skills/module-radar` is copied outside the main repo.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, Optional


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
    parser = argparse.ArgumentParser(description="Module Radar Universal Skill Client")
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
        res = request_radar(
            args.server,
            "POST",
            f"/api/{args.cmd}",
            {
                "agent": args.agent,
                "file": args.file,
                "lines": args.lines,
                "summary": args.summary,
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
        res = request_radar(
            args.server,
            "POST",
            "/api/clear",
            {"agent": args.agent, "file": args.file},
        )
        print(f"[Module Radar] Cleared {res.get('removed', 0)} record(s).")
        return 0

    snap = request_radar(args.server, "GET", "/api/state")
    c = snap.get("counts", {})
    print(
        f"[Module Radar] Project: {snap.get('project_name')} | "
        f"RED={c.get('red', 0)} BLUE={c.get('blue', 0)} GREEN={c.get('green', 0)}"
    )
    return 2 if c.get("red", 0) > 0 else 0


if __name__ == "__main__":
    sys.exit(main())
