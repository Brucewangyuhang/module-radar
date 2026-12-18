# Module Radar (圆盘模块冲突雷达)

[中文文档](./README.zh-CN.md) | [Architecture Design](./docs/ARCHITECTURE.md) | [Universal Agent Skill](./skills/module-radar/SKILL.md)

**Module Radar** is a lightweight, zero-dependency **local Web dashboard + universal AI Agent Skill** that visualizes your codebase as an interactive **concentric circular disc (Sunburst Radar)** and lights up sectors in real time as multiple AI coding agents (Antigravity, Claude Code, Cursor, Codex, Gemini CLI, or manual edits) modify files concurrently.

Instead of discovering messy merge conflicts *after* three agents finish editing the same module, Module Radar acts as a live **Air Traffic Control tower** for multi-agent coding:

- 🟢 **Green — Exclusive / Conflict-Free**: Only a single agent is modifying the file or module.
- 🔵 **Blue — Compatible Concurrent Edit**: Multiple agents are working in the **same module across different files**, or modifying **non-overlapping line ranges** in the same file (auto-mergeable).
- 🔴 **Red — Conflict Alert**: Multiple agents are claiming or modifying **overlapping line ranges** in the same file (or colliding across worktrees), triggering an immediate visual pulse and pre-edit CLI warning.

---

## Why a Standalone Local Web Service + Universal Skill?

Developers frequently run multiple tools side by side—for example, **Claude Code** in a terminal, **Cursor** on frontend files, **Antigravity** orchestrating subagents, and manual tweaks in an editor. A plugin locked inside one IDE is blind to external agents.

By pairing a **zero-dependency Python 3 local server** (`http://localhost:7890`) with a **standard `SKILL.md`** and **Git/Worktree scanner**, Module Radar aggregates **every** change across **every** tool onto one live circular map:

```mermaid
flowchart TD
    A1["Antigravity Agents"] -->|Universal SKILL.md / Hooks| API["Local Module Radar Server (localhost:7890)"]
    A2["Claude Code / Codex"] -->|Universal SKILL.md / Hooks| API
    A3["Cursor / Windsurf"] -->|Universal SKILL.md / Hooks| API
    A4["Manual Editor & Git Worktrees"] -->|Zero-Config Git Diff & Worktree Scanner| API
    API -->|Live SSE Stream| UI["Interactive Circular Module Radar (Browser / Side Pane)"]
```

---

## Features

- **Concentric Circular Module Map (Sunburst Disc)**: Automatically scans any loaded project into concentric rings—Project Core (center) → Top-Level Modules (inner ring) → Source Files (outer ring). Click any module sector to filter or inspect details.
- **Three-Tier Change Collection**:
  1. **Universal `SKILL.md` (`claim` & `report`)**: Works across Antigravity, Claude Code, Cursor, Codex, and Gemini CLI. Agents run a pre-edit `claim` check to avoid 🔴 Red zones *before* writing code.
  2. **Zero-Config Git & Worktree Watcher**: Automatically detects uncommitted `git diff` hunks and linked `git worktree` branches—even manual edits in Vim/VS Code light up automatically.
  3. **Optional Lifecycle Hook Bridge (`hooks/radar_hook.py`)**: Plug-and-play `PreToolUse` / `PostToolUse` hook script for automatic lighting and pre-write conflict warnings.
- **Zero External Dependencies**: Runs out of the box with standard Python 3.8+ (`http.server`, `subprocess`, `difflib`) and a self-contained SVG/HTML5 web frontend.
- **Built-in Multi-Agent Simulation Mode**: Test and preview 🟢 Green, 🔵 Blue, and 🔴 Red dynamics on any project with one click in the Web UI.

---

## Quick Start

### 1. Start the Radar Web Server

Point `radar.py` at any project directory you are working on:

```bash
python3 radar.py serve --project /path/to/your/project --port 7890
```

Open **http://localhost:7890** in your browser (or inside your IDE's side-pane browser).

### 2. Report / Pre-Check Edits from Any Agent (or Terminal)

Before an agent edits a shared file, it claims its target line range to check for collisions:

```bash
# Agent 1 claims lines 40-68 in src/auth/jwt.ts -> Returns GREEN (Safe)
python3 radar.py claim --agent "claude-auth" --file "src/auth/jwt.ts" --lines 40-68 --summary "Refactor verifyToken()"

# Agent 2 tries to claim lines 52-80 in src/auth/jwt.ts -> Returns RED CONFLICT (Exit code 2!)
python3 radar.py claim --agent "cursor-api" --file "src/auth/jwt.ts" --lines 52-80 --summary "Change token payload"

# Agent 3 claims lines 95-120 in src/auth/jwt.ts -> Returns BLUE COMPATIBLE (Non-overlapping lines)
python3 radar.py claim --agent "agy-ui" --file "src/auth/jwt.ts" --lines 95-120 --summary "Add helper export"
```

After editing a file, auto-detect modified line ranges directly from `git diff`:

```bash
python3 radar.py report --agent "claude-auth" --file "src/auth/jwt.ts" --lines auto --summary "Completed verifyToken refactor"
```

### 3. Install as a Universal AI Agent Skill

Copy or symlink `skills/module-radar` into your global or workspace skills folder:

```bash
# Antigravity / Gemini global skill
ln -s "$(pwd)/skills/module-radar" ~/.gemini/config/skills/module-radar

# Project-level universal skill (.agents/skills/ or .claude/skills/)
mkdir -p /path/to/your/project/.agents/skills
ln -s "$(pwd)/skills/module-radar" /path/to/your/project/.agents/skills/module-radar
```

---

## Repository Structure

```text
module-radar/
├── radar.py                        # Zero-dependency Web Server (HTTP + SSE), Git/Worktree Scanner & CLI
├── web/
│   └── index.html                  # Interactive Sunburst Circular Module Radar Web UI
├── skills/
│   └── module-radar/
│       └── SKILL.md                # Universal Agent Skill specification
├── hooks/
│   ├── radar_hook.py               # Universal PreToolUse / PostToolUse hook adapter
│   └── hooks.example.json          # Example hook configuration
├── docs/
│   └── ARCHITECTURE.md             # Detailed architecture & conflict classification spec
└── tests/
    └── test_conflict_engine.py     # Unit & API test suite
```

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

Released under the [MIT License](./LICENSE).
