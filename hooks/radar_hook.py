#!/usr/bin/env python3
"""
Universal PreToolUse / PostToolUse Hook Adapter for Module Radar v0.2.0.
Compatible with Antigravity, Claude Code, Cursor, Codex, and Gemini CLI hook stdin JSON.

Key v0.2.0 enhancements:
1. PreToolUse pinpoints exact target line intervals BEFORE writing to disk by locating
   `Target`/`Edits`/`old_string` snippets (or diffing `Content` against existing file),
   eliminating whole-file false RED locks when two agents edit different functions.
2. Normalizes paths relative to local Git root and computes `git diff -U0` locally on
   the client machine so cross-machine setups (e.g. Mac IDE -> 192.168.50.122 server)
   match the exact same radar sector even before `git push`.
3. Fails open silently ({}) if the radar server is offline.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

EDIT_TOOLS = {
    "edit_file",
    "write_file",
    "replace_file_content",
    "multi_replace_file_content",
    "edit",
    "write",
    "multiedit",
}

HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def _run_git_local(cwd: Path, args: List[str]) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def merge_intervals(ranges: List[Tuple[int, int]]) -> List[List[int]]:
    if not ranges:
        return []
    ordered = sorted((max(1, int(s)), max(1, int(e))) for s, e in ranges)
    merged = [[ordered[0][0], ordered[0][1]]]
    for s, e in ordered[1:]:
        if s <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return merged


def extract_tool_info(payload: Dict[str, Any]) -> Tuple[str, str, Dict[str, Any], Optional[str]]:
    event = str(payload.get("hookEventName") or payload.get("hook_event_name") or "")
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or payload.get("tool_name") or "").strip()
    args = tool_call.get("args") or payload.get("tool_input") or {}
    if not isinstance(args, dict):
        args = {}

    file_path = (
        args.get("Path")
        or args.get("TargetFile")
        or args.get("file_path")
        or args.get("path")
    )
    return event, tool_name, args, str(file_path) if file_path else None


def resolve_local_file_and_rel_path(
    raw_file_path: str, payload: Dict[str, Any]
) -> Tuple[Path, str, Optional[Path]]:
    """
    Resolve raw_file_path to:
      (local_abs_path, clean_repo_relative_path, git_repo_root_or_none)
    """
    cwd_str = payload.get("cwd")
    ws_paths = payload.get("workspacePaths") or []
    base_dir = Path(cwd_str) if cwd_str else (Path(ws_paths[0]) if ws_paths else Path.cwd())

    p = Path(raw_file_path)
    local_abs = (p if p.is_absolute() else (base_dir / p)).resolve()

    probe_dir = local_abs.parent if local_abs.parent.exists() else base_dir
    git_root: Optional[Path] = None
    if probe_dir.exists():
        top = _run_git_local(probe_dir, ["rev-parse", "--show-toplevel"])
        if top and top.strip():
            git_root = Path(top.strip()).resolve()

    if git_root is not None:
        try:
            rel = str(local_abs.relative_to(git_root)).replace("\\", "/")
            return local_abs, rel, git_root
        except ValueError:
            pass

    for ws in ws_paths:
        try:
            ws_root = Path(ws).resolve()
            rel = str(local_abs.relative_to(ws_root)).replace("\\", "/")
            return local_abs, rel, git_root
        except (ValueError, OSError):
            continue

    cleaned = raw_file_path.replace("\\", "/").lstrip("./")
    return local_abs, cleaned, git_root


def _locate_snippet_ranges(haystack: str, snippet: str) -> List[Tuple[int, int]]:
    if not snippet:
        return []
    found: List[Tuple[int, int]] = []
    start_pos = 0
    while True:
        idx = haystack.find(snippet, start_pos)
        if idx == -1:
            break
        s_line = haystack.count("\n", 0, idx) + 1
        e_line = s_line + snippet.count("\n")
        found.append((s_line, max(s_line, e_line)))
        start_pos = idx + max(1, len(snippet))

    if not found and "\r\n" in haystack:
        norm_hay = haystack.replace("\r\n", "\n")
        norm_snip = snippet.replace("\r\n", "\n")
        idx = norm_hay.find(norm_snip)
        if idx != -1:
            s_line = norm_hay.count("\n", 0, idx) + 1
            e_line = s_line + norm_snip.count("\n")
            found.append((s_line, max(s_line, e_line)))
    return found


def predict_pre_edit_ranges(
    local_file: Path, tool_name: str, args: Dict[str, Any]
) -> Any:
    """
    Pinpoint exact 1-based line intervals BEFORE an edit tool writes to disk.
    """
    intervals: List[Tuple[int, int]] = []

    # 1. Explicit line numbers (e.g. StartLine/EndLine or ReplacementChunks)
    if args.get("StartLine") is not None or args.get("start_line") is not None:
        s = int(args.get("StartLine") or args.get("start_line") or 1)
        e = int(args.get("EndLine") or args.get("end_line") or s)
        intervals.append((min(s, e), max(s, e)))

    chunks = args.get("ReplacementChunks")
    if isinstance(chunks, list):
        for ch in chunks:
            if isinstance(ch, dict) and ch.get("StartLine") is not None:
                s = int(ch["StartLine"])
                e = int(ch.get("EndLine", s))
                intervals.append((min(s, e), max(s, e)))

    if intervals:
        return merge_intervals(intervals)

    # 2. Snippet lookup in existing file on disk (Target / Edits / old_string / edits)
    snippets: List[str] = []
    for key in ("Target", "TargetContent", "old_string", "old_str"):
        val = args.get(key)
        if isinstance(val, str) and val:
            snippets.append(val)

    for list_key in ("Edits", "edits"):
        ed_list = args.get(list_key)
        if isinstance(ed_list, list):
            for item in ed_list:
                if isinstance(item, dict):
                    t = item.get("Target") or item.get("old_string") or item.get("old_str")
                    if isinstance(t, str) and t:
                        snippets.append(t)

    if local_file.is_file():
        try:
            existing_text = local_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            existing_text = ""

        if existing_text and snippets:
            for snip in snippets:
                intervals.extend(_locate_snippet_ranges(existing_text, snip))
            if intervals:
                return merge_intervals(intervals)

        # 3. Full write_file / Write on existing file: diff in memory to isolate modified lines!
        new_content = args.get("Content") if args.get("Content") is not None else args.get("content")
        if isinstance(new_content, str) and existing_text:
            if bool(args.get("Append")):
                old_cnt = max(1, existing_text.count("\n") + 1)
                add_cnt = max(1, new_content.count("\n") + 1)
                return [[old_cnt, old_cnt + add_cnt]]

            old_lines = existing_text.splitlines()
            new_lines = new_content.splitlines()
            matcher = difflib.SequenceMatcher(None, old_lines, new_lines)
            for tag, i1, i2, _j1, _j2 in matcher.get_opcodes():
                if tag != "equal":
                    s = max(1, i1 + 1)
                    e = max(s, i2)
                    intervals.append((s, e))
            if intervals:
                return merge_intervals(intervals)
            return [[1, max(1, len(old_lines))]]

    # 4. Brand-new file creation
    new_content = args.get("Content") if args.get("Content") is not None else args.get("content")
    if isinstance(new_content, str):
        return [[1, max(1, new_content.count("\n") + 1)]]

    return "all"


def detect_post_edit_ranges(
    local_file: Path, git_root: Optional[Path], rel_file: str
) -> Any:
    """
    Compute actual modified line ranges locally via `git diff -U0` so cross-machine
    reports to a remote radar server remain line-accurate before `git push`.
    """
    if git_root is not None:
        diff_out = _run_git_local(git_root, ["diff", "-U0", "HEAD", "--", rel_file])
        if diff_out is None:
            diff_out = _run_git_local(git_root, ["diff", "-U0", "--", rel_file]) or ""
        intervals: List[Tuple[int, int]] = []
        for line in diff_out.splitlines():
            if line.startswith("@@ "):
                m = HUNK_RE.match(line)
                if m:
                    s = max(1, int(m.group(1)))
                    cnt = int(m.group(2)) if m.group(2) is not None else 1
                    e = s if cnt <= 1 else (s + cnt - 1)
                    intervals.append((s, e))
        if intervals:
            return merge_intervals(intervals)

    if local_file.is_file():
        try:
            data = local_file.read_bytes()
            total = max(1, data.count(b"\n") + (0 if data.endswith(b"\n") else 1))
            return [[1, total]]
        except OSError:
            pass
    return "auto"


def resolve_agent_name(payload: Dict[str, Any]) -> str:
    explicit = os.environ.get("MODULE_RADAR_AGENT")
    if explicit:
        return explicit
    conv = str(payload.get("conversationId") or payload.get("session_id") or "hook")
    short = conv.split("-")[0][:8]
    if os.environ.get("MODULE_RADAR_NO_HOST") == "1":
        return f"agent-{short}"
    host = socket.gethostname().split(".")[0][:12] or "local"
    return f"{host}:agent-{short}"


def is_same_host(server_url: str) -> bool:
    host = (urlparse(server_url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def post_to_radar(server: str, endpoint: str, body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    req = urllib.request.Request(
        f"{server.rstrip('/')}{endpoint}",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=0.8) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def main() -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        print("{}")
        return 0
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        print("{}")
        return 0

    event, tool_name, args, raw_file_path = extract_tool_info(payload)
    if tool_name.lower() not in EDIT_TOOLS or not raw_file_path:
        print("{}")
        return 0

    server = os.environ.get("MODULE_RADAR_URL", "http://127.0.0.1:7890")
    agent = resolve_agent_name(payload)
    local_abs, rel_file, git_root = resolve_local_file_and_rel_path(raw_file_path, payload)
    same_host = is_same_host(server)

    if event == "PreToolUse":
        predicted_lines = predict_pre_edit_ranges(local_abs, tool_name, args)
        res = post_to_radar(
            server,
            "/api/claim",
            {
                "agent": agent,
                "file": rel_file,
                "lines": predicted_lines,
                "summary": f"PreToolUse ({tool_name})",
                "same_host": same_host,
            },
        )
        gate_mode = os.environ.get("MODULE_RADAR_GATE", "allow").lower()
        if res and res.get("file_state") == "red" and gate_mode in ("ask", "deny"):
            details = "; ".join(
                f"{c['agent_a']} vs {c['agent_b']} 重叠于 L{c['overlap'][0]}-L{c['overlap'][1]}"
                for c in res.get("conflicts", [])
            )
            print(
                json.dumps(
                    {
                        "decision": gate_mode,
                        "reason": f"Module Radar 冲突预警 ({res.get('file')}): {details}",
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        print("{}")
        return 0

    if event == "PostToolUse":
        actual_lines = detect_post_edit_ranges(local_abs, git_root, rel_file)
        post_to_radar(
            server,
            "/api/report",
            {
                "agent": agent,
                "file": rel_file,
                "lines": actual_lines,
                "summary": f"PostToolUse ({tool_name})",
                "same_host": same_host,
            },
        )
        print("{}")
        return 0

    print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
