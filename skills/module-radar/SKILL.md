---
name: module-radar
description: >-
  Coordinate multi-agent code edits and visualize project modules on a real-time
  circular conflict radar (Green = exclusive/safe, Blue = compatible concurrent
  edits, Red = overlapping conflict). Use this skill whenever working alongside
  other agents or tools, when asked to launch or inspect the module conflict
  radar, or before modifying shared files in a multi-agent session.
---

# Module Radar (圆盘模块冲突雷达)

Module Radar aggregates edits across all AI coding tools (Antigravity, Claude Code, Cursor, Codex, Gemini CLI, and Git worktrees) onto a single local circular module dashboard (`http://127.0.0.1:7890`).

## Color Semantics

- **🟢 GREEN (`green`)**: Exclusive edit — only one agent is touching the file/module. Safe to proceed.
- **🔵 BLUE (`blue`)**: Compatible concurrent edit — multiple agents are modifying different files in the same module, or non-overlapping line ranges in the same file. Safe to proceed with care around shared exports.
- **🔴 RED (`red`)**: Overlapping line conflict — another active agent is already modifying overlapping lines in the same file. **Stop and coordinate, pick a non-overlapping block, or ask the user before overwriting.**

---

## Workflow for AI Agents

Use the bundled zero-dependency helper [radar_cli.py](./scripts/radar_cli.py) (or `curl` against `http://127.0.0.1:7890`). Choose a descriptive `--agent` identifier (e.g., `agy-auth`, `claude-api`, `cursor-ui`).

### 1. Ensure the Radar Web Server is Running (When Requested)

Check whether the local radar server is reachable:

```bash
python3 skills/module-radar/scripts/radar_cli.py status
```

If the user asked to open/draw the module radar and the server is not running yet, start `radar.py` from the Module Radar installation directory in the background:

```bash
python3 /path/to/module-radar/radar.py serve --project "$(pwd)" --port 7890
```

Then share `http://127.0.0.1:7890` with the user.

### 2. Pre-Edit Conflict Check (`claim`) — Run Before Modifying Shared Files

Before editing a file, declare your target file and approximate line range:

```bash
python3 skills/module-radar/scripts/radar_cli.py claim \
  --agent "<your-agent-id>" \
  --file "src/path/to/file.ts" \
  --lines "40-75" \
  --summary "Brief reason for edit"
```

- **Exit code `0` (`GREEN` or `BLUE`)**: Proceed with your edit.
- **Exit code `2` (`RED`)**: Overlapping edit detected! Read the printed conflict range, avoid touching those lines until the other agent finishes, or ask the user how to sequence the changes.

### 3. Post-Edit Sync (`report`) — Run After Saving Changes

Update the radar with the exact modified lines (`--lines auto` extracts changed hunks from `git diff` automatically):

```bash
python3 skills/module-radar/scripts/radar_cli.py report \
  --agent "<your-agent-id>" \
  --file "src/path/to/file.ts" \
  --lines auto \
  --summary "Completed changes"
```

### 4. Release Claim When Done (`clear`)

Once changes are committed or reverted and your task is complete:

```bash
python3 skills/module-radar/scripts/radar_cli.py clear --agent "<your-agent-id>"
```
