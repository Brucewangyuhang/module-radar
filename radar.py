#!/usr/bin/env python3
"""
Module Radar (圆盘模块冲突雷达)
Zero-dependency local Web server, Git/Worktree scanner, conflict engine, and CLI
for visualizing and preventing multi-agent code modification conflicts.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

IGNORED_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    "env",
    "dist",
    "build",
    "out",
    ".next",
    ".nuxt",
    "target",
    "vendor",
    ".idea",
    ".vscode",
    ".agents",
    ".agent",
    ".claude",
    ".cursor",
    "coverage",
}

IGNORED_EXTENSIONS = {
    ".pyc",
    ".pyo",
    ".so",
    ".dylib",
    ".dll",
    ".exe",
    ".bin",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".pdf",
    ".zip",
    ".tar",
    ".gz",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".mp4",
    ".mp3",
    ".db",
    ".sqlite",
    ".sqlite3",
}

IGNORED_FILENAMES = {
    ".DS_Store",
    "Thumbs.db",
    ".radar_state.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "Cargo.lock",
    "poetry.lock",
}

WRAPPER_DIRS = {"src", "lib", "app", "packages", "apps", "pkg", "internal"}
WHOLE_FILE_END = 999_999


def normalize_rel_path(path_str: str, project_root: Optional[Path] = None) -> str:
    """Normalize a file path to forward-slash path relative to project_root."""
    cleaned = path_str.strip()
    if project_root is not None:
        try:
            p = Path(cleaned)
            if p.is_absolute():
                cleaned = str(p.resolve().relative_to(project_root.resolve()))
        except ValueError:
            pass
    cleaned = cleaned.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/")


def parse_line_ranges(spec: Any) -> List[Tuple[int, int]]:
    """
    Parse line range specifications such as:
      "40-68" -> [(40, 68)]
      "10-20, 45-60" -> [(10, 20), (45, 60)]
      "42" -> [(42, 42)]
      "all" or "" or None -> [(1, WHOLE_FILE_END)]
      [[10, 20], [30, 40]] -> [(10, 20), (30, 40)]
    """
    if spec is None:
        return [(1, WHOLE_FILE_END)]
    if isinstance(spec, list):
        ranges: List[Tuple[int, int]] = []
        for item in spec:
            if isinstance(item, (list, tuple)) and len(item) == 2:
                s, e = int(item[0]), int(item[1])
                ranges.append((min(s, e), max(s, e)))
        return merge_ranges(ranges) if ranges else [(1, WHOLE_FILE_END)]

    text = str(spec).strip().lower()
    if not text or text in ("all", "*", "full"):
        return [(1, WHOLE_FILE_END)]

    parsed: List[Tuple[int, int]] = []
    for part in text.split(","):
        token = part.strip().lstrip("l")
        if not token:
            continue
        if "-" in token:
             pieces = token.split("-", 1)
             s = max(1, int(pieces[0].strip().lstrip("l")))
             e = max(1, int(pieces[1].strip().lstrip("l")))
             parsed.append((min(s, e), max(s, e)))
        else:
            line = max(1, int(token))
            parsed.append((line, line))
    return merge_ranges(parsed) if parsed else [(1, WHOLE_FILE_END)]


def merge_ranges(ranges: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """Sort and coalesce overlapping or directly adjacent intervals within one edit."""
    if not ranges:
        return []
    sorted_r = sorted((max(1, int(s)), max(1, int(e))) for s, e in ranges)
    merged = [sorted_r[0]]
    for s, e in sorted_r[1:]:
        prev_s, prev_e = merged[-1]
        if s <= prev_e + 1:
            merged[-1] = (prev_s, max(prev_e, e))
        else:
            merged.append((s, e))
    return merged


def format_ranges(ranges: List[List[int]] | List[Tuple[int, int]]) -> str:
    """Format intervals into compact human-readable string like 'L40-68, L90-105'."""
    parts = []
    for s, e in ranges:
        if e >= WHOLE_FILE_END:
            parts.append("全文")
        elif s == e:
            parts.append(f"L{s}")
        else:
            parts.append(f"L{s}-{e}")
    return ", ".join(parts) if parts else "全文"


def parse_unified_diff_ranges(diff_text: str) -> Dict[str, List[Tuple[int, int]]]:
    """Extract modified new-file line ranges per relative file from `git diff -U0`."""
    file_ranges: Dict[str, List[Tuple[int, int]]] = {}
    current_file: Optional[str] = None
    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("+++ "):
            target = raw_line[4:].strip()
            if target == "/dev/null":
                current_file = None
            else:
                if target.startswith("b/"):
                    target = target[2:]
                current_file = normalize_rel_path(target)
                file_ranges.setdefault(current_file, [])
        elif raw_line.startswith("@@ ") and current_file:
            m = hunk_re.match(raw_line)
            if m:
                start = max(1, int(m.group(1)))
                count = int(m.group(2)) if m.group(2) is not None else 1
                end = start if count <= 1 else (start + count - 1)
                file_ranges[current_file].append((start, end))

    return {
        f: (merge_ranges(rngs) if rngs else [(1, 1)])
        for f, rngs in file_ranges.items()
    }


def classify_file_edits(
    edits: List[Dict[str, Any]], buffer_lines: int = 0
) -> Dict[str, Any]:
    """
    Classify a single file's concurrent edits into:
      - 'none'  : No active edits
      - 'green' : Single agent exclusive modification (no conflict)
      - 'blue'  : Multiple agents modifying non-overlapping line ranges (compatible)
      - 'red'   : Multiple agents modifying overlapping line ranges (conflict!)
    """
    if not edits:
        return {"state": "none", "agents": [], "conflicts": []}

    agents = sorted({str(e["agent"]) for e in edits})
    if len(agents) == 1:
        return {"state": "green", "agents": agents, "conflicts": []}

    conflicts: List[Dict[str, Any]] = []
    for i in range(len(edits)):
        for j in range(i + 1, len(edits)):
            e1, e2 = edits[i], edits[j]
            if e1["agent"] == e2["agent"]:
                continue
            for r1 in e1.get("ranges", [[1, WHOLE_FILE_END]]):
                for r2 in e2.get("ranges", [[1, WHOLE_FILE_END]]):
                    s1, t1 = int(r1[0]), int(r1[1])
                    s2, t2 = int(r2[0]), int(r2[1])
                    if max(s1, s2) <= min(t1, t2) + buffer_lines:
                        ov_start = max(s1, s2)
                        ov_end = max(ov_start, min(t1, t2))
                        conflicts.append(
                            {
                                "agent_a": e1["agent"],
                                "agent_b": e2["agent"],
                                "range_a": [s1, t1],
                                "range_b": [s2, t2],
                                "overlap": [ov_start, ov_end],
                            }
                        )

    state = "red" if conflicts else "blue"
    return {"state": state, "agents": agents, "conflicts": conflicts}


def classify_module_status(file_statuses: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Aggregate child file statuses up to a parent module sector:
      - Any child 'red' -> 'red'
      - Any child 'blue' OR >=2 distinct agents working across files in module -> 'blue'
      - 1 distinct agent working in module -> 'green'
      - No agents -> 'none'
    """
    all_agents = sorted(
        {ag for fs in file_statuses for ag in fs.get("agents", [])}
    )
    if not all_agents:
        return {"state": "none", "agents": []}
    if any(fs.get("state") == "red" for fs in file_statuses):
        return {"state": "red", "agents": all_agents}
    if any(fs.get("state") == "blue" for fs in file_statuses) or len(all_agents) >= 2:
        return {"state": "blue", "agents": all_agents}
    return {"state": "green", "agents": all_agents}


def scan_project_modules(
    project_root: Path, max_files: int = 180
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Scan project_root into a clean 2-ring hierarchy (Modules -> Files).
    Automatically unwraps common single-root wrapper folders like `src/` so inner
    ring sectors reflect real domain modules (`src/auth`, `src/api`, etc.).
    """
    collected: List[Tuple[str, int]] = []
    root = project_root.resolve()

    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames if d not in IGNORED_DIRS and not d.startswith(".")
        )
        for fname in sorted(filenames):
            if fname in IGNORED_FILENAMES or fname.startswith("."):
                continue
            ext = Path(fname).suffix.lower()
            if ext in IGNORED_EXTENSIONS:
                continue
            full_path = Path(dirpath) / fname
            rel_path = normalize_rel_path(str(full_path.relative_to(root)))
            try:
                with full_path.open("rb") as fh:
                    line_count = max(1, sum(1 for _ in fh))
            except OSError:
                line_count = 50
            collected.append((rel_path, line_count))
            if len(collected) >= max_files:
                break
        if len(collected) >= max_files:
            break

    if not collected:
        collected = [("README.md", 50)]

    # Check if majority of multi-segment files sit inside a single wrapper dir like `src/`
    first_parts = [p.split("/")[0] for p, _ in collected if "/" in p]
    unwrap_prefix: Optional[str] = None
    if first_parts:
        top_counts: Dict[str, int] = {}
        for fp in first_parts:
            top_counts[fp] = top_counts.get(fp, 0) + 1
        dominant, count = max(top_counts.items(), key=lambda kv: kv[1])
        if dominant in WRAPPER_DIRS and count >= max(2, int(len(collected) * 0.6)):
            unwrap_prefix = dominant

    modules_map: Dict[str, List[Tuple[str, int]]] = {}
    for rel_path, lines in collected:
        parts = rel_path.split("/")
        if len(parts) == 1:
            mod_id = "root"
        elif unwrap_prefix and parts[0] == unwrap_prefix and len(parts) >= 3:
            mod_id = f"{parts[0]}/{parts[1]}"
        else:
            mod_id = parts[0]
        modules_map.setdefault(mod_id, []).append((rel_path, lines))

    modules_out: List[Dict[str, Any]] = []
    files_out: List[Dict[str, Any]] = []

    sorted_mod_ids = sorted(
        modules_map.keys(), key=lambda m: (m == "root", m.lower())
    )
    for mod_id in sorted_mod_ids:
        items = modules_map[mod_id]
        label = mod_id.split("/")[-1] if mod_id != "root" else "(root)"
        modules_out.append(
            {
                "id": mod_id,
                "label": label,
                "file_count": len(items),
            }
        )
        for rel_path, line_count in items:
            files_out.append(
                {
                    "id": rel_path,
                    "path": rel_path,
                    "label": Path(rel_path).name,
                    "module": mod_id,
                    "total_lines": line_count,
                }
            )

    return modules_out, files_out


def _run_git(cwd: Path, args: List[str]) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def scan_git_worktrees_changes(
    project_root: Path,
) -> List[Tuple[str, Path, Dict[str, List[Tuple[int, int]]]]]:
    """
    Discover uncommitted file hunks in project_root AND all linked `git worktree`s.
    Returns list of (worktree_label, worktree_path, {rel_file: [(start, end), ...]}).
    """
    inside = _run_git(project_root, ["rev-parse", "--is-inside-work-tree"])
    if not inside or inside.strip() != "true":
        return []

    worktrees: List[Tuple[str, Path]] = []
    wt_raw = _run_git(project_root, ["worktree", "list", "--porcelain"])
    if wt_raw:
        cur_path: Optional[Path] = None
        cur_branch: Optional[str] = None
        for line in wt_raw.splitlines() + [""]:
            if line.startswith("worktree "):
                cur_path = Path(line[len("worktree ") :].strip()).resolve()
            elif line.startswith("branch "):
                ref = line[len("branch ") :].strip()
                cur_branch = ref.split("/")[-1]
            elif not line.strip() and cur_path is not None:
                label = cur_branch or cur_path.name
                worktrees.append((label, cur_path))
                cur_path = None
                cur_branch = None

    if not worktrees:
        worktrees.append(("main", project_root.resolve()))

    results: List[Tuple[str, Path, Dict[str, List[Tuple[int, int]]]]] = []
    for label, wt_path in worktrees:
        if not wt_path.exists():
            continue
        diff_out = _run_git(wt_path, ["diff", "-U0", "HEAD"])
        if diff_out is None:
            diff_out = _run_git(wt_path, ["diff", "-U0"]) or ""
        ranges_map = parse_unified_diff_ranges(diff_out)
        results.append((label, wt_path, ranges_map))
    return results


class RadarEngine:
    """Thread-safe state container & real-time conflict calculator."""

    def __init__(self, project_root: Path, buffer_lines: int = 0) -> None:
        self.project_root = project_root.resolve()
        self.buffer_lines = buffer_lines
        self._lock = threading.RLock()
        # Manual/Agent reported edits keyed by (file_path, agent_name)
        self._agent_edits: Dict[Tuple[str, str], Dict[str, Any]] = {}
        # Auto-detected git/worktree edits keyed by (file_path, agent_name)
        self._git_edits: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._demo_edits: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._demo_active = False
        self._timeline: List[Dict[str, Any]] = []
        self._modules: List[Dict[str, Any]] = []
        self._files: List[Dict[str, Any]] = []
        self._subscribers: List[queue.Queue[str]] = []
        self._version = 0
        self.refresh_project_tree(notify=False)
        self.refresh_git_state(notify=False)

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=32)
        with self._lock:
            self._subscribers.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            if q in self._subscribers:
                self._subscribers.remove(q)

    def _broadcast(self) -> None:
        with self._lock:
            self._version += 1
            payload = json.dumps(self.get_state_snapshot(), ensure_ascii=False)
            dead: List[queue.Queue[str]] = []
            for q in self._subscribers:
                try:
                    if q.full():
                        try:
                            q.get_nowait()
                        except queue.Empty:
                            pass
                    q.put_nowait(payload)
                except Exception:
                    dead.append(q)
            for q in dead:
                self._subscribers.remove(q)

    def _add_event(self, agent: str, action: str, file_path: str, detail: str, level: str) -> None:
        entry = {
            "time": time.strftime("%H:%M:%S"),
            "agent": agent,
            "action": action,
            "file": file_path,
            "detail": detail,
            "level": level,
        }
        self._timeline.insert(0, entry)
        del self._timeline[40:]

    def refresh_project_tree(self, notify: bool = True) -> None:
        modules, files = scan_project_modules(self.project_root)
        with self._lock:
            if modules != self._modules or files != self._files:
                self._modules = modules
                self._files = files
                if notify:
                    self._broadcast()

    def refresh_git_state(self, notify: bool = True) -> None:
        wt_changes = scan_git_worktrees_changes(self.project_root)
        new_git_edits: Dict[Tuple[str, str], Dict[str, Any]] = {}

        with self._lock:
            claimed_in_main = {f for (f, _ag) in self._agent_edits.keys()}

        for label, wt_path, ranges_map in wt_changes:
            is_primary = wt_path.resolve() == self.project_root
            for rel_file, rngs in ranges_map.items():
                if is_primary and rel_file in claimed_in_main:
                    # Already explicitly attributed to a named Agent in main workspace
                    continue
                agent_id = "local-git" if is_primary else f"worktree:{label}"
                summary = (
                    "本地未提交 Git 修改 (自动检测)"
                    if is_primary
                    else f"Git Worktree [{label}] 分支未提交改动"
                )
                new_git_edits[(rel_file, agent_id)] = {
                    "agent": agent_id,
                    "file": rel_file,
                    "ranges": [[s, e] for s, e in rngs],
                    "summary": summary,
                    "mode": "git",
                    "updated_at": time.strftime("%H:%M:%S"),
                }

        with self._lock:
            if new_git_edits != self._git_edits:
                self._git_edits = new_git_edits
                if notify:
                    self._broadcast()

    def auto_detect_file_ranges(self, rel_file: str) -> List[Tuple[int, int]]:
        diff_out = _run_git(self.project_root, ["diff", "-U0", "HEAD", "--", rel_file])
        if diff_out is None:
            diff_out = _run_git(self.project_root, ["diff", "-U0", "--", rel_file]) or ""
        parsed = parse_unified_diff_ranges(diff_out)
        if rel_file in parsed:
            return parsed[rel_file]
        full = self.project_root / rel_file
        if full.is_file():
            try:
                with full.open("rb") as fh:
                    total = max(1, sum(1 for _ in fh))
                return [(1, total)]
            except OSError:
                pass
        return [(1, WHOLE_FILE_END)]

    def record_edit(
        self,
        agent: str,
        file_path: str,
        lines_spec: Any = "all",
        summary: str = "",
        mode: str = "intent",
    ) -> Dict[str, Any]:
        rel_file = normalize_rel_path(file_path, self.project_root)
        if str(lines_spec).strip().lower() == "auto":
            tuples = self.auto_detect_file_ranges(rel_file)
        else:
            tuples = parse_line_ranges(lines_spec)
        ranges = [[s, e] for s, e in tuples]

        with self._lock:
            # Ensure target file appears on the disc even if newly created
            known_paths = {f["path"] for f in self._files}
            if rel_file not in known_paths:
                self.refresh_project_tree(notify=False)
                known_paths = {f["path"] for f in self._files}
                if rel_file not in known_paths:
                    parts = rel_file.split("/")
                    mod_id = parts[0] if len(parts) > 1 else "root"
                    if not any(m["id"] == mod_id for m in self._modules):
                        self._modules.append(
                            {
                                "id": mod_id,
                                "label": mod_id if mod_id != "root" else "(root)",
                                "file_count": 1,
                            }
                        )
                    self._files.append(
                        {
                            "id": rel_file,
                            "path": rel_file,
                            "label": Path(rel_file).name,
                            "module": mod_id,
                            "total_lines": max(120, ranges[-1][1] if ranges[-1][1] < WHOLE_FILE_END else 120),
                        }
                    )

            self._agent_edits[(rel_file, agent)] = {
                "agent": agent,
                "file": rel_file,
                "ranges": ranges,
                "summary": summary or ("预申报修改区间" if mode == "intent" else "已更新代码区间"),
                "mode": mode,
                "updated_at": time.strftime("%H:%M:%S"),
            }
            # Remove fallback unclaimed local-git entry for this file if present
            self._git_edits.pop((rel_file, "local-git"), None)

            file_eval = self._evaluate_single_file_locked(rel_file)
            action_label = "预检申报 (claim)" if mode == "intent" else "完成修改 (report)"
            detail = f"{format_ranges(ranges)} · {summary}".strip(" ·")
            self._add_event(agent, action_label, rel_file, detail, file_eval["state"])
            self._broadcast()

            return {
                "ok": True,
                "file": rel_file,
                "agent": agent,
                "ranges": ranges,
                "file_state": file_eval["state"],
                "conflicts": file_eval["conflicts"],
            }

    def clear_edits(
        self, agent: Optional[str] = None, file_path: Optional[str] = None
    ) -> int:
        rel_file = normalize_rel_path(file_path, self.project_root) if file_path else None
        removed = 0
        with self._lock:
            keys = list(self._agent_edits.keys())
            for f, ag in keys:
                if (agent is None or ag == agent) and (rel_file is None or f == rel_file):
                    del self._agent_edits[(f, ag)]
                    removed += 1
            if removed:
                self._add_event(
                    agent or "system",
                    "清理状态 (clear)",
                    rel_file or "*",
                    f"已移除 {removed} 条记录",
                    "none",
                )
                self._broadcast()
        return removed

    def reset_all(self) -> None:
        with self._lock:
            self._agent_edits.clear()
            self._demo_edits.clear()
            self._demo_active = False
            self._timeline.clear()
            self._add_event("system", "重置雷达", "*", "已清空所有会话上报与演示数据", "none")
            self._broadcast()

    def set_demo_mode(self, enabled: bool) -> Dict[str, Any]:
        with self._lock:
            self._demo_active = enabled
            self._demo_edits.clear()
            if enabled:
                files = [f["path"] for f in self._files]
                f0 = files[0] if len(files) > 0 else "src/core.py"
                f1 = files[1] if len(files) > 1 else f0
                f2 = files[2] if len(files) > 2 else f0
                f3 = files[3] if len(files) > 3 else f1

                demo_items = [
                    # RED conflict on f0 (overlapping lines 25..48 vs 36..62)
                    ("claude-code", f0, [[25, 48]], "重构核心鉴权签名与异常处理", "applied"),
                    ("cursor-agent", f0, [[36, 62]], "修改同一函数返回值结构 (重叠行冲突!)", "intent"),
                    # BLUE compatible edit on f1 (isolated line blocks 10..24 vs 72..96)
                    ("cursor-agent", f1, [[10, 24]], "顶部新增路由/配置项声明", "applied"),
                    ("antigravity", f1, [[72, 96]], "底部追加独立辅助工具函数 (无冲突兼容)", "applied"),
                ]
                if f2 != f0 and f2 != f1:
                    demo_items.append(
                        ("antigravity", f2, [[12, 40]], "独立模块新增视图渲染逻辑", "applied")
                    )
                if f3 not in (f0, f1, f2):
                    demo_items.append(
                        ("claude-code", f3, [[5, 28]], "补充边缘单元测试用例", "applied")
                    )

                for ag, fp, rngs, summ, mode in demo_items:
                    self._demo_edits[(fp, ag)] = {
                        "agent": ag,
                        "file": fp,
                        "ranges": rngs,
                        "summary": summ,
                        "mode": mode,
                        "updated_at": time.strftime("%H:%M:%S"),
                    }
                self._add_event(
                    "demo",
                    "开启多 Agent 演示",
                    f0,
                    "已注入 Claude Code / Cursor / Antigravity 协同与冲突模拟数据",
                    "red",
                )
            else:
                self._add_event("demo", "关闭演示", "*", "恢复真实项目监控状态", "none")
            self._broadcast()
            return {"ok": True, "demo_active": self._demo_active}

    def _combined_edits_for_file_locked(self, rel_file: str) -> List[Dict[str, Any]]:
        merged: Dict[str, Dict[str, Any]] = {}
        for source_map in (self._git_edits, self._demo_edits, self._agent_edits):
            for (fp, ag), entry in source_map.items():
                if fp == rel_file:
                    merged[ag] = entry
        return list(merged.values())

    def _evaluate_single_file_locked(self, rel_file: str) -> Dict[str, Any]:
        edits = self._combined_edits_for_file_locked(rel_file)
        res = classify_file_edits(edits, buffer_lines=self.buffer_lines)
        res["edits"] = edits
        return res

    def get_state_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            files_data: List[Dict[str, Any]] = []
            mod_children: Dict[str, List[Dict[str, Any]]] = {}
            agents_summary: Dict[str, Dict[str, Any]] = {}

            for f in self._files:
                ev = self._evaluate_single_file_locked(f["path"])
                item = {
                    **f,
                    "state": ev["state"],
                    "agents": ev["agents"],
                    "edits": ev["edits"],
                    "conflicts": ev["conflicts"],
                }
                files_data.append(item)
                mod_children.setdefault(f["module"], []).append(item)

                for ed in ev["edits"]:
                    ag = ed["agent"]
                    info = agents_summary.setdefault(
                        ag, {"id": ag, "files": 0, "conflicts": 0}
                    )
                    info["files"] += 1
                    if ev["state"] == "red":
                        info["conflicts"] += 1

            modules_data: List[Dict[str, Any]] = []
            for m in self._modules:
                children = mod_children.get(m["id"], [])
                mst = classify_module_status(children)
                modules_data.append(
                    {
                        **m,
                        "state": mst["state"],
                        "agents": mst["agents"],
                    }
                )

            counts = {"green": 0, "blue": 0, "red": 0, "none": 0}
            for fd in files_data:
                counts[fd["state"]] = counts.get(fd["state"], 0) + 1

            return {
                "version": self._version,
                "project_name": self.project_root.name,
                "project_root": str(self.project_root),
                "demo_active": self._demo_active,
                "counts": counts,
                "agents": list(agents_summary.values()),
                "modules": modules_data,
                "files": files_data,
                "timeline": list(self._timeline),
            }


def make_http_handler(engine: RadarEngine, web_html_path: Path):
    class RadarRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            # Keep server stdout concise
            return

        def _send_json(self, data: Any, status: int = 200) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)

        def do_OPTIONS(self) -> None:
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.end_headers()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                try:
                    content = web_html_path.read_bytes()
                except OSError:
                    content = b"<h1>web/index.html not found</h1>"
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

            if parsed.path == "/api/state":
                self._send_json(engine.get_state_snapshot())
                return

            if parsed.path == "/api/events":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()

                sub_q = engine.subscribe()
                try:
                    initial = json.dumps(engine.get_state_snapshot(), ensure_ascii=False)
                    self.wfile.write(f"data: {initial}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    while True:
                        try:
                            msg = sub_q.get(timeout=15)
                            self.wfile.write(f"data: {msg}\n\n".encode("utf-8"))
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    engine.unsubscribe(sub_q)
                return

            self._send_json({"error": "Not found"}, status=404)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                self._send_json({"ok": False, "error": "Invalid JSON"}, status=400)
                return

            if parsed.path in ("/api/claim", "/api/report"):
                agent = str(payload.get("agent") or "unknown-agent").strip()
                file_p = str(payload.get("file") or "").strip()
                if not file_p:
                    self._send_json({"ok": False, "error": "'file' is required"}, status=400)
                    return
                lines = payload.get("lines", "all")
                summary = str(payload.get("summary") or "").strip()
                mode = "intent" if parsed.path == "/api/claim" else "applied"
                result = engine.record_edit(
                    agent=agent,
                    file_path=file_p,
                    lines_spec=lines,
                    summary=summary,
                    mode=mode,
                )
                self._send_json(result)
                return

            if parsed.path == "/api/clear":
                removed = engine.clear_edits(
                    agent=payload.get("agent"),
                    file_path=payload.get("file"),
                )
                self._send_json({"ok": True, "removed": removed})
                return

            if parsed.path == "/api/reset":
                engine.reset_all()
                self._send_json({"ok": True})
                return

            if parsed.path == "/api/demo":
                enabled = bool(payload.get("enabled", True))
                self._send_json(engine.set_demo_mode(enabled))
                return

            self._send_json({"error": "Not found"}, status=404)

    return RadarRequestHandler


def start_watcher_thread(engine: RadarEngine, interval: float = 2.0) -> threading.Thread:
    def _loop() -> None:
        ticks = 0
        while True:
            time.sleep(interval)
            ticks += 1
            try:
                engine.refresh_git_state(notify=True)
                if ticks % 5 == 0:
                    engine.refresh_project_tree(notify=True)
            except Exception:
                pass

    t = threading.Thread(target=_loop, name="radar-git-watcher", daemon=True)
    t.start()
    return t


def api_request(server_url: str, method: str, path: str, data: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    url = server_url.rstrip("/") + path
    body = json.dumps(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(
        url,
        data=body,
        method=method,
        headers={"Content-Type": "application/json"} if body is not None else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        print(
            f"[module-radar] 无法连接本地雷达服务 ({server_url}): {exc}\n"
            f"请先启动服务: python3 radar.py serve --project <项目路径>",
            file=sys.stderr,
        )
        sys.exit(1)


def cmd_serve(args: argparse.Namespace) -> int:
    project_root = Path(args.project).resolve()
    if not project_root.is_dir():
        print(f"项目路径不存在: {project_root}", file=sys.stderr)
        return 1

    web_html = Path(__file__).resolve().parent / "web" / "index.html"
    engine = RadarEngine(project_root=project_root, buffer_lines=args.buffer_lines)
    if args.demo:
        engine.set_demo_mode(True)
    start_watcher_thread(engine, interval=2.0)

    handler_cls = make_http_handler(engine, web_html)
    server = ThreadingHTTPServer((args.host, args.port), handler_cls)
    print(f"============================================================")
    print(f"  Module Radar (圆盘模块冲突雷达) 已启动")
    print(f"  监控项目 : {project_root}")
    print(f"  监控面板 : http://{args.host}:{args.port}")
    print(f"============================================================")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n正在关闭 Module Radar 服务...")
    finally:
        server.server_close()
    return 0


def _print_claim_or_report_result(res: Dict[str, Any]) -> int:
    state = res.get("file_state", "none")
    badge = {
        "green": "🟢 GREEN (安全独占，无冲突)",
        "blue": "🔵 BLUE (多 Agent 兼容修改，行区间隔离)",
        "red": "🔴 RED (冲突告警：检测到行区间重叠碰撞!)",
    }.get(state, state)

    print(f"[Module Radar] {res.get('file')} -> {badge}")
    if state == "red":
        for c in res.get("conflicts", []):
            ov = c["overlap"]
            print(
                f"  ⚠ 碰撞详情: {c['agent_a']} ({format_ranges([c['range_a']])}) "
                f"vs {c['agent_b']} ({format_ranges([c['range_b']])}) "
                f"-> 重叠区间 L{ov[0]}-L{ov[1]}"
            )
        return 2
    return 0


def cmd_claim(args: argparse.Namespace) -> int:
    res = api_request(
        args.server,
        "POST",
        "/api/claim",
        {
            "agent": args.agent,
            "file": args.file,
            "lines": args.lines,
            "summary": args.summary,
        },
    )
    return _print_claim_or_report_result(res)


def cmd_report(args: argparse.Namespace) -> int:
    res = api_request(
        args.server,
        "POST",
        "/api/report",
        {
            "agent": args.agent,
            "file": args.file,
            "lines": args.lines,
            "summary": args.summary,
        },
    )
    return _print_claim_or_report_result(res)


def cmd_clear(args: argparse.Namespace) -> int:
    res = api_request(
        args.server,
        "POST",
        "/api/clear",
        {"agent": args.agent, "file": args.file},
    )
    print(f"[Module Radar] 已清理 {res.get('removed', 0)} 条修改记录。")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    snap = api_request(args.server, "GET", "/api/state")
    counts = snap.get("counts", {})
    print(
        f"项目: {snap.get('project_name')} ({snap.get('project_root')})\n"
        f"总览: 🔴 冲突 {counts.get('red', 0)} | 🔵 兼容协同 {counts.get('blue', 0)} | "
        f"🟢 独占修改 {counts.get('green', 0)} | ⚪ 未修改 {counts.get('none', 0)}"
    )
    hot_files = [f for f in snap.get("files", []) if f.get("state") != "none"]
    for f in hot_files:
        icon = {"red": "🔴", "blue": "🔵", "green": "🟢"}.get(f["state"], "⚪")
        edits_desc = "; ".join(
            f"{e['agent']}[{format_ranges(e['ranges'])}]" for e in f.get("edits", [])
        )
        print(f"  {icon} {f['path']} -> {edits_desc}")
    return 2 if counts.get("red", 0) > 0 else 0


def build_parser() -> argparse.ArgumentParser:
    default_server = os.environ.get("MODULE_RADAR_URL", "http://127.0.0.1:7890")
    parser = argparse.ArgumentParser(
        prog="radar.py",
        description="Module Radar: Multi-Agent Circular Module Conflict Radar",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="启动本地圆盘模块雷达 Web 服务")
    p_serve.add_argument("--project", default=".", help="要监控的目标项目根目录")
    p_serve.add_argument("--host", default="127.0.0.1", help="监听地址 (默认 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=7890, help="监听端口 (默认 7890)")
    p_serve.add_argument("--buffer-lines", type=int, default=0, help="邻近行碰撞缓冲阈值")
    p_serve.add_argument("--demo", action="store_true", help="启动时默认开启多 Agent 模拟数据")
    p_serve.set_defaults(func=cmd_serve)

    p_claim = sub.add_parser("claim", help="修改前预申报目标文件与行区间并检测冲突")
    p_claim.add_argument("--agent", required=True, help="当前 Agent 标识 (如 claude-code, cursor, agy)")
    p_claim.add_argument("--file", required=True, help="目标文件相对路径")
    p_claim.add_argument("--lines", default="all", help="预计修改行区间，如 40-68 或 10-20,50-60")
    p_claim.add_argument("--summary", default="", help="修改意图简述")
    p_claim.add_argument("--server", default=default_server, help="雷达服务地址")
    p_claim.set_defaults(func=cmd_claim)

    p_report = sub.add_parser("report", help="修改完成后同步实际改动行区间")
    p_report.add_argument("--agent", required=True, help="当前 Agent 标识")
    p_report.add_argument("--file", required=True, help="已修改的文件路径")
    p_report.add_argument("--lines", default="auto", help="修改行区间，默认 auto 自动从 git diff 提取")
    p_report.add_argument("--summary", default="", help="修改内容简述")
    p_report.add_argument("--server", default=default_server, help="雷达服务地址")
    p_report.set_defaults(func=cmd_report)

    p_clear = sub.add_parser("clear", help="释放或清理指定 Agent / 文件的活跃状态")
    p_clear.add_argument("--agent", default=None, help="要清理的 Agent 名称")
    p_clear.add_argument("--file", default=None, help="要清理的文件路径")
    p_clear.add_argument("--server", default=default_server, help="雷达服务地址")
    p_clear.set_defaults(func=cmd_clear)

    p_status = sub.add_parser("status", help="在终端查看当前所有模块冲突汇总")
    p_status.add_argument("--server", default=default_server, help="雷达服务地址")
    p_status.set_defaults(func=cmd_status)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
