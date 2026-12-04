"""The decision goes to the first available member in the chair order, and falls back to the
next one when a chair does not record a decision."""

import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from council import db, run

MEMBERS = ["claude", "codex", "agy"]


def config(chair=None):
    cfg = run.load_config(Path("/nonexistent"))  # built-in defaults
    if chair is not None:
        cfg["chair"] = chair
    return cfg


class ChairOrderTest(unittest.TestCase):
    def test_default_prefers_gemini_then_claude_then_codex(self):
        self.assertEqual(run.chair_order(config(), MEMBERS, 1), ["agy", "claude", "codex"])

    def test_missing_preferred_member_is_skipped(self):
        self.assertEqual(run.chair_order(config(), ["claude", "codex"], 1), ["claude", "codex"])

    def test_rotate_still_works(self):
        self.assertEqual(run.chair_order(config("rotate"), MEMBERS, 2)[0], "codex")


class ChairFallbackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["COUNCIL_HOME"] = self.tmp.name  # run logs and locks stay out of your real board
        os.environ["COUNCIL_DB"] = str(Path(self.tmp.name) / "board.db")
        self.conn = db.connect()
        self.tid = db.create_topic(self.conn, "T", "Q?", MEMBERS, "agy")
        for m in MEMBERS:
            db.publish(self.conn, self.tid, m, "proposal", f"{m} answer")
        db.set_phase(self.conn, self.tid, "decision")
        self.woken = []
        self.saved = run.wake, run.check_clis, run.ensure_agy_registered

        async def fake_wake(member, prompt, workdir, logfile, cfg, tid, step, round_):
            self.woken.append(member.name)
            if member.name == "claude":  # agy fails; claude records the decision
                db.resolve(db.connect(), tid, "claude", "The answer.")
            return True

        run.wake = fake_wake
        run.check_clis = lambda members: None
        run.ensure_agy_registered = lambda member, blind: None

    def tearDown(self):
        run.wake, run.check_clis, run.ensure_agy_registered = self.saved
        self.conn.close()
        self.tmp.cleanup()

    def test_next_chair_takes_over_when_the_first_fails(self):
        asyncio.run(run.run_topic(self.tid, config(), Path(self.tmp.name)))
        self.assertEqual(self.woken, ["agy", "claude"])
        topic = db.get_topic(self.conn, self.tid)
        self.assertEqual((topic["phase"], topic["chair"]), ("closed", "claude"))


if __name__ == "__main__":
    unittest.main()
