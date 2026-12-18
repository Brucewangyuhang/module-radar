import tempfile
import unittest
from pathlib import Path

import radar


class TestConflictEngine(unittest.TestCase):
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

    def test_green_single_agent(self) -> None:
        res = radar.classify_file_edits(
            [{"agent": "claude-code", "ranges": [[10, 30]]}]
        )
        self.assertEqual(res["state"], "green")
        self.assertEqual(res["conflicts"], [])

    def test_blue_compatible_same_file(self) -> None:
        res = radar.classify_file_edits(
            [
                {"agent": "claude-code", "ranges": [[10, 30]]},
                {"agent": "cursor-agent", "ranges": [[65, 95]]},
            ]
        )
        self.assertEqual(res["state"], "blue")
        self.assertEqual(res["conflicts"], [])

    def test_red_overlapping_conflict(self) -> None:
        res = radar.classify_file_edits(
            [
                {"agent": "claude-code", "ranges": [[40, 68]]},
                {"agent": "cursor-agent", "ranges": [[52, 80]]},
            ]
        )
        self.assertEqual(res["state"], "red")
        self.assertEqual(len(res["conflicts"]), 1)
        self.assertEqual(res["conflicts"][0]["overlap"], [52, 68])

    def test_module_aggregation_and_engine(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "src" / "auth").mkdir(parents=True)
            (root / "src" / "api").mkdir(parents=True)
            (root / "src" / "auth" / "jwt.ts").write_text("line\n" * 100, encoding="utf-8")
            (root / "src" / "auth" / "guard.ts").write_text("line\n" * 60, encoding="utf-8")
            (root / "src" / "api" / "routes.ts").write_text("line\n" * 80, encoding="utf-8")

            engine = radar.RadarEngine(root)
            # Two different agents edit two sibling files in src/auth -> module becomes BLUE
            r1 = engine.record_edit("agent-a", "src/auth/jwt.ts", "10-20", "edit jwt")
            r2 = engine.record_edit("agent-b", "src/auth/guard.ts", "5-15", "edit guard")
            self.assertEqual(r1["file_state"], "green")
            self.assertEqual(r2["file_state"], "green")

            snap = engine.get_state_snapshot()
            mod_states = {m["id"]: m["state"] for m in snap["modules"]}
            self.assertEqual(mod_states["src/auth"], "blue")

            # Now agent-b also edits overlapping lines in src/auth/jwt.ts -> becomes RED
            r3 = engine.record_edit("agent-b", "src/auth/jwt.ts", "15-30", "collide jwt")
            self.assertEqual(r3["file_state"], "red")
            snap2 = engine.get_state_snapshot()
            mod_states2 = {m["id"]: m["state"] for m in snap2["modules"]}
            self.assertEqual(mod_states2["src/auth"], "red")


if __name__ == "__main__":
    unittest.main()
