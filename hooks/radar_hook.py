#!/usr/bin/env python3
"""
Universal PreToolUse / PostToolUse Hook Adapter for Module Radar.
Compatible with Antigravity, Claude Code, Cursor, and Gemini CLI hook stdin JSON payloads.

Behavior:
- Automatically lights up the target file on the local Module Radar Web Server.
- Fails open silently ({}) if the radar server is offline, so agent workflows never stall.
- Set MODULE_RADAR_GATE=ask in environment to automatically prompt user confirmation
  before an edit executes on a RED conflicting file.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from typing import Any, Dict, Optional

EDIT_TOOLS = {
    "edit_file",
    "write_file",
    "replace_file_content",
    "multi_replace_file_content",
    "edit",
    "write",
    "multiedit",
}


def extract_tool_info(payload: Dict[str, Any]) -> tuple[str, str, Optional[str]]:
    event = str(payload.get("hookEventName") or payload.get("hook_event_name") or "")

    # Antigravity camelCase vs Claude/Cursor snake_case
    tool_call = payload.get("toolCall") or {}
    tool_name = str(
        tool_call.get("name") or payload.get("tool_name") or ""
    ).strip()
    args = tool_call.get("args") or payload.get("tool_input") or {}

    file_path = (
        args.get("Path")
        or args.get("TargetFile")
        or args.get("file_path")
        or args.get("path")
    )
    return event, tool_name, str(file_path) if file_path else None


def resolve_agent_name(payload: Dict[str, Any]) -> str:
    explicit = os.environ.get("MODULE_RADAR_AGENT")
    if explicit:
        return explicit
    conv = str(
        payload.get("conversationId")
        or payload.get("session_id")
        or "hook-agent"
    )
    short = conv.split("-")[0][:8]
    return f"agent-{short}"


def post_to_radar(endpoint: str, body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    server = os.environ.get("MODULE_RADAR_URL", "http://127.0.0.1:7890").rstrip("/")
    req = urllib.request.Request(
        f"{server}{endpoint}",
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

    event, tool_name, file_path = extract_tool_info(payload)
    if tool_name.lower() not in EDIT_TOOLS or not file_path:
        print("{}")
        return 0

    agent = resolve_agent_name(payload)

    if event == "PreToolUse":
        res = post_to_radar(
            "/api/claim",
            {
                "agent": agent,
                "file": file_path,
                "lines": "auto",
                "summary": f"Hook PreToolUse ({tool_name})",
            },
        )
        gate_mode = os.environ.get("MODULE_RADAR_GATE", "allow").lower()
        if res and res.get("file_state") == "red" and gate_mode == "ask":
            print(
                json.dumps(
                    {
                        "decision": "ask",
                        "reason": f"Module Radar 检测到多 Agent 冲突风险: {res.get('file')}",
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        print("{}")
        return 0

    if event == "PostToolUse":
        post_to_radar(
            "/api/report",
            {
                "agent": agent,
                "file": file_path,
                "lines": "auto",
                "summary": f"Hook PostToolUse ({tool_name})",
            },
        )
        print("{}")
        return 0

    print("{}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
