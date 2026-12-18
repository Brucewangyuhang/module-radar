#!/usr/bin/env python3
"""
Module Radar (圆盘模块冲突雷达) v0.2.0
Zero-dependency local Web server, full-repo Git/Worktree scanner, conflict engine,
cross-machine path aligner, C++/interface coupling detector, and CLI.
"""

from __future__ import annotations

import argparse
import fnmatch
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
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

__version__ = "0.2.0"

# Case-insensitive directory names ignored by default (covers JS/Python/Rust/C++/ROS/colcon)
IGNORED_DIRS_LOWER = {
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
    "coverage",
    ".idea",
    ".vscode",
    ".agents",
    ".agent",
    ".claude",
    ".cursor",
    "log",
    "logs",
    "output",
    "outputs",
    "third_party",
    "thirty_party",
    "3rdparty",
    "external",
    "install",
    "devel",
    "cmake-build-debug",
    "cmake-build-release",
    "localrefactortests",
}

IGNORED_EXTENSIONS = {
    ".pyc",
    ".pyo",
    ".so",
    ".dylib",
    ".dll",
    ".exe",
    ".bin",
    ".o",
    ".a",
    ".obj",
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
    ".bz2",
    ".xz",
    ".7z",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".mp4",
    ".mp3",
    ".wav",
    ".bag",
    ".mcap",
    ".pcd",
    ".onnx",
    ".pt",
    ".pth",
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

# Header / IDL / schema extensions that define cross-file contracts
INTERFACE_EXTENSIONS = {
    ".h",
    ".hpp",
    ".hh",
    ".hxx",
    ".inl",
    ".proto",
    ".idl",
    ".msg",
    ".srv",
    ".action",
    ".graphql",
}

WRAPPER_DIRS = {"src", "lib", "app", "packages", "apps", "pkg", "internal"}
WHOLE_FILE_END = 999_999
MAX_LINE_COUNT_BYTES = 2_000_000


def is_interface_file(rel_path: str) -> bool:
    low = rel_path.lower()
    if low.endswith(".d.ts"):
        return True
    return Path(low).suffix in INTERFACE_EXTENSIONS


def interface_stem_key(rel_path: str) -> str:
    """
    Compute module + filename stem key so C++ pairs like
    `planner/include/astar.hpp` and `planner/src/astar.cpp` match on `(planner, astar)`.
    """
    parts = rel_path.split("/")
    mod = parts[0] if len(parts) > 1 else "root"
    name = parts[-1]
    if name.lower().endswith(".d.ts"):
        stem = name[:-5]
    else:
        stem = Path(name).stem
    return f"{mod}::{stem.lower()}"


def normalize_rel_path(
    path_str: str,
    project_root: Optional[Path] = None,
    known_paths: Optional[Set[str]] = None,
) -> str:
    """
    Normalize a file path to forward-slash path relative to project_root.
    Handles cross-machine absolute paths (e.g. Mac `/Users/me/work/repo/a/b.cpp`
    sent to a Linux server rooted at `/home/dev/repo`) via known-path suffix
    matching and project-folder-name anchoring.
    """
    cleaned = path_str.strip().replace("\\", "/")
    if project_root is not None:
        root_resolved = project_root.resolve()
        root_posix = str(root_resolved).replace("\\", "/").rstrip("/")
        if cleaned == root_posix:
            return ""
        if cleaned.startswith(root_posix + "/"):
            cleaned = cleaned[len(root_posix) + 1 :]
        else:
            try:
                p = Path(path_str.strip())
                if p.is_absolute():
                    cleaned = str(p.resolve().relative_to(root_resolved)).replace("\\", "/")
            except (ValueError, OSError):
                pass

    # Cross-machine absolute path alignment (e.g. /Users/.../plan_control/planner/a.cpp)
    is_still_abs = cleaned.startswith("/") or bool(re.match(r"^[A-Za-z]:/", cleaned))
    if is_still_abs:
        if known_paths:
            # Find longest exact path-boundary suffix match in known repository files
            best_match = ""
            for kp in known_paths:
                if cleaned.endswith("/" + kp) and len(kp) > len(best_match):
                    best_match = kp
            if best_match:
                return best_match

        if project_root is not None:
            anchor = f"/{project_root.resolve().name}/"
            idx = cleaned.rfind(anchor)
            if idx != -1:
                cleaned = cleaned[idx + len(anchor) :]

    cleaned = re.sub(r"^[A-Za-z]:/", "", cleaned)
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.strip("/")


def load_radarignore_patterns(project_root: Path, extra_excludes: Optional[List[str]] = None) -> List[str]:
    patterns: List[str] = []
    ignore_file = project_root / ".radarignore"
    if ignore_file.is_file():
        try:
            for raw in ignore_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw.strip()
                if line and not line.startswith("#"):
                    patterns.append(line.strip("/"))
        except OSError:
            pass
    if extra_excludes:
        for item in extra_excludes:
            for token in item.split(","):
                tok = token.strip().strip("/")
                if tok:
                    patterns.append(tok)
    return patterns


def should_ignore_rel_path(rel_path: str, custom_patterns: List[str]) -> bool:
    if not rel_path:
        return True
    parts = rel_path.split("/")
    fname = parts[-1]
    if fname in IGNORED_FILENAMES or fname.startswith("."):
        return True
    for dir_seg in parts[:-1]:
        if dir_seg.startswith(".") or dir_seg.lower() in IGNORED_DIRS_LOWER:
            return True
    ext = Path(fname).suffix.lower()
    if ext in IGNORED_EXTENSIONS:
        return True
    for pat in custom_patterns:
        pat_low = pat.lower()
        if any(seg.lower() == pat_low for seg in parts[:-1]):
            return True
        if fnmatch.fnmatch(rel_path.lower(), pat_low) or fnmatch.fnmatch(fname.lower(), pat_low):
            return True
    return False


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
        return {"state": "none", "agents": [], "interface_coupled": False}

    edited_interfaces = [
        fs["path"]
        for fs in file_statuses
        if fs.get("state") != "none" and fs.get("is_interface")
    ]
    interface_coupled = bool(edited_interfaces and len(all_agents) >= 2)

    if any(fs.get("state") == "red" for fs in file_statuses):
        return {
            "state": "red",
            "agents": all_agents,
            "interface_coupled": interface_coupled,
            "edited_interfaces": edited_interfaces,
        }
    if any(fs.get("state") == "blue" for fs in file_statuses) or len(all_agents) >= 2:
        return {
            "state": "blue",
            "agents": all_agents,
            "interface_coupled": interface_coupled,
            "edited_interfaces": edited_interfaces,
        }
    return {
        "state": "green",
        "agents": all_agents,
        "interface_coupled": False,
        "edited_interfaces": edited_interfaces,
    }


def _fast_count_lines(full_path: Path) -> int:
    try:
        st = full_path.stat()
        if st.st_size == 0:
            return 1
        if st.st_size > MAX_LINE_COUNT_BYTES:
            return max(1, st.st_size // 45)
        with full_path.open("rb") as fh:
            data = fh.read()
            return max(1, data.count(b"\n") + (0 if data.endswith(b"\n") else 1))
    except OSError:
        return 50


def _run_git(cwd: Path, args: List[str], timeout: float = 4.0) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def _list_repo_files_via_git(project_root: Path) -> Optional[List[str]]:
    """
    Use `git ls-files -z --cached --others --exclude-standard` when inside a Git worktree
    so `.gitignore` rules are honored natively at C speed without truncation.
    """
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=str(project_root),
            capture_output=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return None
        raw = proc.stdout.decode("utf-8", errors="ignore")
        return sorted(
            normalize_rel_path(entry)
            for entry in raw.split("\0")
            if entry.strip()
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def scan_project_modules(
    project_root: Path,
    max_files: int = 0,
    extra_excludes: Optional[List[str]] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Full-repository module scanner (no arbitrary 180-file truncation by default;
    pass max_files > 0 only if an explicit cap is desired).
    Honors `.gitignore` (via `git ls-files`), `.radarignore`, and `IGNORED_DIRS_LOWER`.
    """
    root = project_root.resolve()
    custom_patterns = load_radarignore_patterns(root, extra_excludes)
    collected: List[Tuple[str, int]] = []

    git_paths = _list_repo_files_via_git(root)
    if git_paths is not None:
        for rel_path in git_paths:
            if should_ignore_rel_path(rel_path, custom_patterns):
                continue
            full_path = root / rel_path
            if not full_path.is_file():
                continue
            collected.append((rel_path, _fast_count_lines(full_path)))
            if max_files > 0 and len(collected) >= max_files:
                break
    else:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(
                d
                for d in dirnames
                if not d.startswith(".") and d.lower() not in IGNORED_DIRS_LOWER
            )
            for fname in sorted(filenames):
                full_path = Path(dirpath) / fname
                rel_path = normalize_rel_path(str(full_path.relative_to(root)))
                if should_ignore_rel_path(rel_path, custom_patterns):
                    continue
                collected.append((rel_path, _fast_count_lines(full_path)))
                if max_files > 0 and len(collected) >= max_files:
                    break
            if max_files > 0 and len(collected) >= max_files:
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
        if dominant in WRAPPER_DIRS and count >= max(2, int(len(collected) * 0.65)):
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
        mod_prefix = "" if mod_id == "root" else (mod_id + "/")
        modules_out.append(
            {
                "id": mod_id,
                "label": label,
                "file_count": len(items),
            }
        )
        for rel_path, line_count in items:
            inner = rel_path[len(mod_prefix) :] if mod_prefix and rel_path.startswith(mod_prefix) else rel_path
            inner_parts = inner.split("/")
            sub_group = inner_parts[0] if len(inner_parts) > 1 else "(direct)"
            files_out.append(
                {
                    "id": rel_path,
                    "path": rel_path,
                    "label": Path(rel_path).name,
                    "module": mod_id,
                    "sub_group": sub_group,
                    "is_interface": is_interface_file(rel_path),
                    "total_lines": line_count,
                }
            )

    return modules_out, files_out


def scan_git_worktrees_changes(
    project_root: Path,
) -> Tuple[bool, List[Tuple[str, Path, Dict[str, List[Tuple[int, int]]]]]]:
    """
    Discover uncommitted file hunks in project_root AND all linked `git worktree`s.
    Returns (is_git_repo, [(worktree_label, worktree_path, {rel_file: [(start, end), ...]})]).
    """
    inside = _run_git(project_root, ["rev-parse", "--is-inside-work-tree"])
    if not inside or inside.strip() != "true":
        return False, []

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
    return True, results


class RadarEngine:
    """Thread-safe state container, TTL manager, and real-time conflict calculator."""

    def __init__(
        self,
        project_root: Path,
        buffer_lines: int = 0,
        extra_excludes: Optional[List[str]] = None,
        intent_ttl: int = 300,
        edit_ttl: int = 1800,
        auto_clear_clean: bool = True,
    ) -> None:
        self.project_root = project_root.resolve()
        self.buffer_lines = buffer_lines
        self.extra_excludes = extra_excludes or []
        self.intent_ttl = intent_ttl
        self.edit_ttl = edit_ttl
        self.auto_clear_clean = auto_clear_clean

        self._lock = threading.RLock()
        self._agent_edits: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._git_edits: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._demo_edits: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._demo_active = False
        self._timeline: List[Dict[str, Any]] = []
        self._modules: List[Dict[str, Any]] = []
        self._files: List[Dict[str, Any]] = []
        self._known_paths: Set[str] = set()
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
        del self._timeline[50:]

    def refresh_project_tree(self, notify: bool = True) -> None:
        modules, files = scan_project_modules(
            self.project_root,
            max_files=0,
            extra_excludes=self.extra_excludes,
        )
        with self._lock:
            if modules != self._modules or files != self._files:
                self._modules = modules
                self._files = files
                self._known_paths = {f["path"] for f in files}
                if notify:
                    self._broadcast()

    def _prune_stale_edits_locked(
        self, now: float, primary_dirty_files: Optional[Set[str]]
    ) -> bool:
        changed = False
        for key in list(self._agent_edits.keys()):
            rel_file, ag = key
            entry = self._agent_edits[key]
            age = now - float(entry.get("ts", now))
            mode = entry.get("mode", "intent")
            same_host = bool(entry.get("same_host", True))

            if mode == "intent" and self.intent_ttl > 0 and age > self.intent_ttl:
                del self._agent_edits[key]
                self._add_event(ag, "预申报超时释放", rel_file, f"超过 {self.intent_ttl}s 未落盘自动释放", "none")
                changed = True
                continue

            if mode == "applied" and self.edit_ttl > 0 and age > self.edit_ttl:
                del self._agent_edits[key]
                self._add_event(ag, "会话超时淡出", rel_file, f"超过 {self.edit_ttl}s 无新改动自动归零", "none")
                changed = True
                continue

            # Auto-clear same-host applied edits once committed or restored clean in Git
            if (
                self.auto_clear_clean
                and same_host
                and mode == "applied"
                and age > 15.0
                and primary_dirty_files is not None
                and rel_file not in primary_dirty_files
            ):
                del self._agent_edits[key]
                self._add_event(ag, "已提交/恢复干净", rel_file, "Git 工作树已干净，自动熄灯", "none")
                changed = True

        return changed

    def refresh_git_state(self, notify: bool = True) -> None:
        is_git, wt_changes = scan_git_worktrees_changes(self.project_root)
        new_git_edits: Dict[Tuple[str, str], Dict[str, Any]] = {}
        primary_dirty: Optional[Set[str]] = set() if is_git else None

        for label, wt_path, ranges_map in wt_changes:
            if wt_path.resolve() == self.project_root and primary_dirty is not None:
                primary_dirty.update(ranges_map.keys())

        now = time.time()
        with self._lock:
            pruned = self._prune_stale_edits_locked(now, primary_dirty)
            claimed_in_main = {f for (f, _ag) in self._agent_edits.keys()}

        for label, wt_path, ranges_map in wt_changes:
            is_primary = wt_path.resolve() == self.project_root
            for rel_file, rngs in ranges_map.items():
                if is_primary and rel_file in claimed_in_main:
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
            git_changed = new_git_edits != self._git_edits
            if git_changed:
                self._git_edits = new_git_edits
            if (pruned or git_changed) and notify:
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
            return [(1, _fast_count_lines(full))]
        return [(1, WHOLE_FILE_END)]

    def record_edit(
        self,
        agent: str,
        file_path: str,
        lines_spec: Any = "all",
        summary: str = "",
        mode: str = "intent",
        same_host: bool = True,
    ) -> Dict[str, Any]:
        with self._lock:
            rel_file = normalize_rel_path(file_path, self.project_root, self._known_paths)

        if str(lines_spec).strip().lower() == "auto":
            tuples = self.auto_detect_file_ranges(rel_file)
        else:
            tuples = parse_line_ranges(lines_spec)
        ranges = [[s, e] for s, e in tuples]

        with self._lock:
            if rel_file not in self._known_paths:
                self.refresh_project_tree(notify=False)
                if rel_file not in self._known_paths:
                    parts = rel_file.split("/")
                    mod_id = parts[0] if len(parts) > 1 else "root"
                    sub_group = parts[1] if len(parts) > 2 else "(direct)"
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
                            "sub_group": sub_group,
                            "is_interface": is_interface_file(rel_file),
                            "total_lines": max(
                                120,
                                ranges[-1][1] if ranges[-1][1] < WHOLE_FILE_END else 120,
                            ),
                        }
                    )
                    self._known_paths.add(rel_file)

            self._agent_edits[(rel_file, agent)] = {
                "agent": agent,
                "file": rel_file,
                "ranges": ranges,
                "summary": summary or ("预申报修改区间" if mode == "intent" else "已更新代码区间"),
                "mode": mode,
                "same_host": same_host,
                "ts": time.time(),
                "updated_at": time.strftime("%H:%M:%S"),
            }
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
        with self._lock:
            rel_file = (
                normalize_rel_path(file_path, self.project_root, self._known_paths)
                if file_path
                else None
            )
            removed = 0
            for f, ag in list(self._agent_edits.keys()):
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
                # Pick files across distinct modules if possible so the demo showcases full disc lighting
                by_mod: Dict[str, List[str]] = {}
                for f in self._files:
                    by_mod.setdefault(f["module"], []).append(f["path"])
                mod_keys = list(by_mod.keys())
                picks: List[str] = []
                for mk in mod_keys:
                    picks.append(by_mod[mk][0])
                for f in self._files:
                    if f["path"] not in picks:
                        picks.append(f["path"])
                    if len(picks) >= 4:
                        break

                f0 = picks[0] if len(picks) > 0 else "src/core.py"
                f1 = picks[1] if len(picks) > 1 else f0
                f2 = picks[2] if len(picks) > 2 else f0
                f3 = picks[3] if len(picks) > 3 else f1

                demo_items = [
                    ("mac:claude-code", f0, [[25, 48]], "重构核心接口签名与异常处理", "applied"),
                    ("122:cursor-agent", f0, [[36, 62]], "修改同一函数返回结构 (跨机重叠行冲突!)", "intent"),
                    ("122:cursor-agent", f1, [[10, 24]], "顶部新增配置项与常量声明", "applied"),
                    ("mac:antigravity", f1, [[72, 96]], "底部追加独立辅助函数 (同文件无冲突兼容)", "applied"),
                ]
                if f2 not in (f0, f1):
                    demo_items.append(
                        ("mac:antigravity", f2, [[12, 40]], "独立模块更新状态渲染逻辑", "applied")
                    )
                if f3 not in (f0, f1, f2):
                    demo_items.append(
                        ("mac:claude-code", f3, [[5, 28]], "补充边缘回归测试用例", "applied")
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
                    "已注入跨机器多 Agent 协同与重叠冲突模拟数据",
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
            stem_groups: Dict[str, List[Dict[str, Any]]] = {}

            for f in self._files:
                ev = self._evaluate_single_file_locked(f["path"])
                item = {
                    **f,
                    "state": ev["state"],
                    "agents": ev["agents"],
                    "edits": ev["edits"],
                    "conflicts": ev["conflicts"],
                    "coupling_warnings": [],
                }
                files_data.append(item)
                mod_children.setdefault(f["module"], []).append(item)
                if ev["state"] != "none":
                    stem_groups.setdefault(interface_stem_key(f["path"]), []).append(item)

                for ed in ev["edits"]:
                    ag = ed["agent"]
                    info = agents_summary.setdefault(
                        ag, {"id": ag, "files": 0, "conflicts": 0}
                    )
                    info["files"] += 1
                    if ev["state"] == "red":
                        info["conflicts"] += 1

            # Detect C++ / TS header-implementation stem coupling across distinct agents
            for _stem, group in stem_groups.items():
                if len(group) < 2:
                    continue
                has_iface = any(g.get("is_interface") for g in group)
                distinct_ags = sorted({ag for g in group for ag in g.get("agents", [])})
                if has_iface and len(distinct_ags) >= 2:
                    peers = ", ".join(Path(g["path"]).name for g in group)
                    msg = f"头文件/实现并行耦合 ({peers})，参与方: {', '.join(distinct_ags)}"
                    for g in group:
                        g["coupling_warnings"].append(msg)

            modules_data: List[Dict[str, Any]] = []
            for m in self._modules:
                children = mod_children.get(m["id"], [])
                mst = classify_module_status(children)
                warnings: List[str] = []
                if mst.get("interface_coupled"):
                    ifaces = ", ".join(Path(p).name for p in mst.get("edited_interfaces", [])[:3])
                    warnings.append(f"接口/契约文件变更 ({ifaces})，同模块多 Agent 并行请注意签名兼容")
                modules_data.append(
                    {
                        **m,
                        "state": mst["state"],
                        "agents": mst["agents"],
                        "interface_coupled": mst["interface_coupled"],
                        "coupling_warnings": warnings,
                    }
                )

            counts = {"green": 0, "blue": 0, "red": 0, "none": 0, "coupled": 0}
            for fd in files_data:
                counts[fd["state"]] = counts.get(fd["state"], 0) + 1
                if fd["coupling_warnings"]:
                    counts["coupled"] += 1

            return {
                "version": self._version,
                "radar_version": __version__,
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
                client_ip = self.client_address[0] if self.client_address else "127.0.0.1"
                same_host = bool(
                    payload.get(
                        "same_host",
                        client_ip in ("127.0.0.1", "::1", "localhost"),
                    )
                )
                result = engine.record_edit(
                    agent=agent,
                    file_path=file_p,
                    lines_spec=lines,
                    summary=summary,
                    mode=mode,
                    same_host=same_host,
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


def api_request(
    server_url: str, method: str, path: str, data: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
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
            f"[module-radar] 无法连接雷达服务 ({server_url}): {exc}\n"
            f"请先启动服务: python3 radar.py serve --project <项目路径>",
            file=sys.stderr,
        )
        sys.exit(1)


def resolve_local_client_file_and_lines(file_arg: str, lines_arg: str) -> Tuple[str, Any]:
    """
    On the CLI client machine, convert file_arg to a Git-repo-relative path and
    resolve `--lines auto` locally so remote radar servers (e.g. 192.168.50.122)
    receive accurate relative paths and line intervals even before `git push`.
    """
    p = Path(file_arg)
    search_dir = (p.parent if p.is_absolute() else Path.cwd() / p.parent).resolve()
    if not search_dir.exists():
        search_dir = Path.cwd().resolve()

    top = _run_git(search_dir, ["rev-parse", "--show-toplevel"])
    rel_file = normalize_rel_path(file_arg)
    repo_root: Optional[Path] = None
    if top and top.strip():
        repo_root = Path(top.strip()).resolve()
        abs_target = (p if p.is_absolute() else (Path.cwd() / p)).resolve()
        rel_file = normalize_rel_path(str(abs_target), repo_root)

    resolved_lines: Any = lines_arg
    if str(lines_arg).strip().lower() == "auto" and repo_root is not None:
        diff_out = _run_git(repo_root, ["diff", "-U0", "HEAD", "--", rel_file])
        if diff_out is None:
            diff_out = _run_git(repo_root, ["diff", "-U0", "--", rel_file]) or ""
        parsed = parse_unified_diff_ranges(diff_out)
        if rel_file in parsed:
            resolved_lines = [[s, e] for s, e in parsed[rel_file]]
        else:
            full = repo_root / rel_file
            if full.is_file():
                resolved_lines = [[1, _fast_count_lines(full)]]

    return rel_file, resolved_lines


def cmd_serve(args: argparse.Namespace) -> int:
    project_root = Path(args.project).resolve()
    if not project_root.is_dir():
        print(f"项目路径不存在: {project_root}", file=sys.stderr)
        return 1

    web_html = Path(__file__).resolve().parent / "web" / "index.html"
    excludes = [args.exclude] if args.exclude else []
    engine = RadarEngine(
        project_root=project_root,
        buffer_lines=args.buffer_lines,
        extra_excludes=excludes,
        intent_ttl=args.intent_ttl,
        edit_ttl=args.edit_ttl,
        auto_clear_clean=not args.no_auto_clear_clean,
    )
    if args.demo:
        engine.set_demo_mode(True)
    start_watcher_thread(engine, interval=2.0)

    snap = engine.get_state_snapshot()
    handler_cls = make_http_handler(engine, web_html)
    server = ThreadingHTTPServer((args.host, args.port), handler_cls)
    print("============================================================")
    print(f"  Module Radar v{__version__} (圆盘模块冲突雷达) 已启动")
    print(f"  监控项目 : {project_root}")
    print(f"  索引规模 : {len(snap['modules'])} 个模块 / {len(snap['files'])} 个文件")
    print(f"  监控面板 : http://{args.host}:{args.port}")
    print("============================================================")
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


def _is_local_server(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def cmd_claim(args: argparse.Namespace) -> int:
    rel_file, resolved_lines = resolve_local_client_file_and_lines(args.file, args.lines)
    res = api_request(
        args.server,
        "POST",
        "/api/claim",
        {
            "agent": args.agent,
            "file": rel_file,
            "lines": resolved_lines,
            "summary": args.summary,
            "same_host": _is_local_server(args.server),
        },
    )
    return _print_claim_or_report_result(res)


def cmd_report(args: argparse.Namespace) -> int:
    rel_file, resolved_lines = resolve_local_client_file_and_lines(args.file, args.lines)
    res = api_request(
        args.server,
        "POST",
        "/api/report",
        {
            "agent": args.agent,
            "file": rel_file,
            "lines": resolved_lines,
            "summary": args.summary,
            "same_host": _is_local_server(args.server),
        },
    )
    return _print_claim_or_report_result(res)


def cmd_clear(args: argparse.Namespace) -> int:
    rel_file = None
    if args.file:
        rel_file, _ = resolve_local_client_file_and_lines(args.file, "all")
    res = api_request(
        args.server,
        "POST",
        "/api/clear",
        {"agent": args.agent, "file": rel_file},
    )
    print(f"[Module Radar] 已清理 {res.get('removed', 0)} 条修改记录。")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    snap = api_request(args.server, "GET", "/api/state")
    counts = snap.get("counts", {})
    print(
        f"项目: {snap.get('project_name')} ({snap.get('project_root')}) | "
        f"共 {len(snap.get('modules', []))} 模块 / {len(snap.get('files', []))} 文件\n"
        f"总览: 🔴 冲突 {counts.get('red', 0)} | 🔵 兼容协同 {counts.get('blue', 0)} | "
        f"🟢 独占修改 {counts.get('green', 0)} | ⚠ 接口耦合 {counts.get('coupled', 0)}"
    )
    hot_files = [f for f in snap.get("files", []) if f.get("state") != "none"]
    for f in hot_files:
        icon = {"red": "🔴", "blue": "🔵", "green": "🟢"}.get(f["state"], "⚪")
        edits_desc = "; ".join(
            f"{e['agent']}[{format_ranges(e['ranges'])}]" for e in f.get("edits", [])
        )
        coup = " (⚠ 接口耦合)" if f.get("coupling_warnings") else ""
        print(f"  {icon} {f['path']}{coup} -> {edits_desc}")
    return 2 if counts.get("red", 0) > 0 else 0


def build_parser() -> argparse.ArgumentParser:
    default_server = os.environ.get("MODULE_RADAR_URL", "http://127.0.0.1:7890")
    parser = argparse.ArgumentParser(
        prog="radar.py",
        description=f"Module Radar v{__version__}: Multi-Agent Circular Module Conflict Radar",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="启动圆盘模块雷达 Web 服务")
    p_serve.add_argument("--project", default=".", help="要监控的目标项目根目录")
    p_serve.add_argument("--host", default="127.0.0.1", help="监听地址 (远程服务器建议 0.0.0.0)")
    p_serve.add_argument("--port", type=int, default=7890, help="监听端口 (默认 7890)")
    p_serve.add_argument("--exclude", default="", help="额外排除的目录或通配符，逗号分隔 (也可配置 .radarignore)")
    p_serve.add_argument("--buffer-lines", type=int, default=0, help="邻近行碰撞缓冲阈值")
    p_serve.add_argument("--intent-ttl", type=int, default=300, help="claim 预申报未落盘超时秒数 (默认 300s, 0=不超时)")
    p_serve.add_argument("--edit-ttl", type=int, default=1800, help="已修改记录静默淡出秒数 (默认 1800s, 0=不超时)")
    p_serve.add_argument("--no-auto-clear-clean", action="store_true", help="关闭 Git 提交/恢复干净后的自动熄灯")
    p_serve.add_argument("--demo", action="store_true", help="启动时默认开启多 Agent 模拟数据")
    p_serve.set_defaults(func=cmd_serve)

    p_claim = sub.add_parser("claim", help="修改前预申报目标文件与行区间并检测冲突")
    p_claim.add_argument("--agent", required=True, help="当前 Agent 标识 (如 mac:claude, 122:cursor)")
    p_claim.add_argument("--file", required=True, help="目标文件路径")
    p_claim.add_argument("--lines", default="all", help="预计修改行区间，如 40-68 或 10-20,50-60")
    p_claim.add_argument("--summary", default="", help="修改意图简述")
    p_claim.add_argument("--server", default=default_server, help="雷达服务地址")
    p_claim.set_defaults(func=cmd_claim)

    p_report = sub.add_parser("report", help="修改完成后同步实际改动行区间")
    p_report.add_argument("--agent", required=True, help="当前 Agent 标识")
    p_report.add_argument("--file", required=True, help="已修改的文件路径")
    p_report.add_argument("--lines", default="auto", help="修改行区间，默认 auto 在客户端本地从 git diff 提取")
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
