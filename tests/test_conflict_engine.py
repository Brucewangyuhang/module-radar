import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import radar
from hooks import radar_hook


class TestConflictEngineV2(unittest.TestCase):
    def test_parse_line_ranges(self) -> None:
        self.assertEqual(radar.parse_line_ranges("40-68"), [(40, 68)])
        self.assertEqual(radar.parse_line_ranges("10-20, 21-30, 50"), [(10, 30), (50, 50)])
        self.assertEqual(radar.parse_line_ranges("all"), [(1, radar.WHOLE_FILE_END)])

    def test_parse_unified_diff_ranges(self) -> None:
        diff = (
            "diff --git a/src/auth/jwt.ts b/src/auth/jwt.ts\n"
            "--- a/src/auth/jwt.ts\n"
            "+++ b/src/auth/jwt.ts\n"
            "@@ -40,5 +42,10 @@ export function verifyToken() {\n"
            "@@ -90,0 +98,4 @@\n"
        )
        parsed = radar.parse_unified_diff_ranges(diff)
        self.assertEqual(parsed["src/auth/jwt.ts"], [(42, 51), (98, 101)])

    def test_green_blue_red_classification(self) -> None:
        green = radar.classify_file_edits([{"agent": "claude", "ranges": [[10, 30]]}])
        self.assertEqual(green["state"], "green")

        blue = radar.classify_file_edits(
            [
                {"agent": "claude", "ranges": [[10, 30]]},
                {"agent": "cursor", "ranges": [[65, 95]]},
            ]
        )
        self.assertEqual(blue["state"], "blue")

        red = radar.classify_file_edits(
            [
                {"agent": "claude", "ranges": [[40, 68]]},
                {"agent": "cursor", "ranges": [[52, 80]]},
            ]
        )
        self.assertEqual(red["state"], "red")
        self.assertEqual(red["conflicts"][0]["overlap"], [52, 68])

    def test_large_repo_no_ascii_truncation_and_ignores(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "plan_control"
            root.mkdir()
            # Create >220 files in uppercase Test/ plus ignored Log/ & thirty_party/
            for folder in ("Test", "Log", "thirty_party", "LocalRefactorTests"):
                d = root / folder
                d.mkdir()
                for i in range(60):
                    (d / f"f_{i}.cpp").write_text("int x;\n", encoding="utf-8")

            # Lowercase core modules that used to be truncated past 180 files
            for mod in ("controller", "decision", "planner", "simulation", "web_sim"):
                d = root / mod / "sub"
                d.mkdir(parents=True)
                for i in range(45):
                    (d / f"node_{i}.cpp").write_text("void run() {}\n", encoding="utf-8")

            (root / ".radarignore").write_text("custom_gen\n", encoding="utf-8")
            (root / "custom_gen").mkdir()
            (root / "custom_gen" / "skip.cpp").write_text("int y;\n", encoding="utf-8")

            modules, files = radar.scan_project_modules(root)
            mod_ids = {m["id"] for m in modules}

            # Ignored directories must be excluded
            self.assertNotIn("Log", mod_ids)
            self.assertNotIn("thirty_party", mod_ids)
            self.assertNotIn("LocalRefactorTests", mod_ids)
            self.assertNotIn("custom_gen", mod_ids)

            # All core lowercase modules + Test must be indexed without truncation (60 + 5*45 = 285 files)
            for expected in ("Test", "controller", "decision", "planner", "simulation", "web_sim"):
                self.assertIn(expected, mod_ids)
            self.assertEqual(len(files), 285)

    def test_cross_machine_path_alignment_and_cpp_header_coupling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            linux_root = Path(tmp) / "plan_control"
            (linux_root / "planner" / "include").mkdir(parents=True)
            (linux_root / "planner" / "src").mkdir(parents=True)
            (linux_root / "planner" / "include" / "astar.hpp").write_text(
                "struct AStarConfig {};\n" * 20, encoding="utf-8"
            )
            (linux_root / "planner" / "src" / "astar.cpp").write_text(
                "void AStar::plan() {}\n" * 40, encoding="utf-8"
            )

            engine = radar.RadarEngine(linux_root)
            # Simulate Mac client sending a foreign absolute path to Linux server
            r1 = engine.record_edit(
                agent="mac:antigravity",
                file_path="/Users/bruce/Documents/plan_control/planner/include/astar.hpp",
                lines_spec="5-12",
                summary="Update AStarConfig struct",
                same_host=False,
            )
            self.assertEqual(r1["file"], "planner/include/astar.hpp")
            self.assertEqual(r1["file_state"], "green")

            # Simulate remote 122 agent editing the matching .cpp implementation concurrently
            r2 = engine.record_edit(
                agent="122:claude-code",
                file_path="/home/aiten/plan_control/planner/src/astar.cpp",
                lines_spec="15-30",
                summary="Optimize AStar::plan",
                same_host=True,
            )
            self.assertEqual(r2["file"], "planner/src/astar.cpp")

            snap = engine.get_state_snapshot()
            self.assertEqual(snap["counts"]["coupled"], 2)
            mod_map = {m["id"]: m for m in snap["modules"]}
            self.assertEqual(mod_map["planner"]["state"], "blue")
            self.assertTrue(mod_map["planner"]["interface_coupled"])

    def test_hook_pre_edit_exact_line_prediction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cpp = Path(tmp) / "controller.cpp"
            lines = [f"int func_{i}() {{ return {i}; }}" for i in range(1, 101)]
            cpp.write_text("\n".join(lines) + "\n", encoding="utf-8")

            # Agent 1 (Antigravity edit_file) targets func_12..func_14 -> lines 12-14
            r_agy = radar_hook.predict_pre_edit_ranges(
                cpp,
                "edit_file",
                {"Target": "\n".join(lines[11:14]), "Replacement": "// updated"},
            )
            self.assertEqual(r_agy, [[12, 14]])

            # Agent 2 (Cursor/Claude Edit) targets func_75..func_78 -> lines 75-78 (non-overlapping -> BLUE!)
            r_claude = radar_hook.predict_pre_edit_ranges(
                cpp,
                "Edit",
                {"old_string": "\n".join(lines[74:78]), "new_string": "// updated"},
            )
            self.assertEqual(r_claude, [[75, 78]])

            combined = radar.classify_file_edits(
                [
                    {"agent": "mac:agy", "ranges": r_agy},
                    {"agent": "122:claude", "ranges": r_claude},
                ]
            )
            self.assertEqual(combined["state"], "blue")

            # Agent 3 uses write_file modifying only line 50 -> SequenceMatcher isolates [[50, 50]]
            modified_lines = list(lines)
            modified_lines[49] = "int func_50() { return 9999; }"
            r_write = radar_hook.predict_pre_edit_ranges(
                cpp,
                "write_file",
                {"Content": "\n".join(modified_lines) + "\n"},
            )
            self.assertEqual(r_write, [[50, 50]])

    def test_ttl_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.py").write_text("x = 1\n", encoding="utf-8")
            engine = radar.RadarEngine(root, intent_ttl=10, edit_ttl=20)
            engine.record_edit("ag-1", "a.py", "1-1", mode="intent")
            # Simulate timestamp 15s in the past
            engine._agent_edits[("a.py", "ag-1")]["ts"] -= 15
            engine.refresh_git_state(notify=False)
            snap = engine.get_state_snapshot()
            self.assertEqual(snap["counts"]["green"], 0)


if __name__ == "__main__":
    unittest.main()
