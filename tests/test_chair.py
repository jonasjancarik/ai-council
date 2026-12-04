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


class SilentMemberTest(unittest.TestCase):
    """A member that posted nothing (it kept timing out) doesn't get to write the decision first."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["COUNCIL_HOME"] = self.tmp.name
        os.environ["COUNCIL_DB"] = str(Path(self.tmp.name) / "board.db")
        self.conn = db.connect()
        self.tid = db.create_topic(self.conn, "T", "Q?", MEMBERS, "agy")
        for m in ["claude", "codex"]:  # agy timed out and never posted
            db.publish(self.conn, self.tid, m, "proposal", f"{m} answer")
        db.set_phase(self.conn, self.tid, "decision")
        self.woken = []
        self.saved = run.wake, run.check_clis, run.ensure_agy_registered

        async def fake_wake(member, prompt, workdir, logfile, cfg, tid, step, round_):
            self.woken.append(member.name)
            db.resolve(db.connect(), tid, member.name, "The answer.")
            return True

        run.wake = fake_wake
        run.check_clis = lambda members: None
        run.ensure_agy_registered = lambda member, blind: None

    def tearDown(self):
        run.wake, run.check_clis, run.ensure_agy_registered = self.saved
        self.conn.close()
        self.tmp.cleanup()

    def test_a_member_that_took_part_writes_the_decision(self):
        asyncio.run(run.run_topic(self.tid, config(), Path(self.tmp.name)))
        self.assertEqual(self.woken, ["claude"])

    def test_the_decision_says_who_took_no_part(self):
        db.record_run(self.conn, self.tid, "agy", "proposal", 0, "agy", "", False, "xhigh", False,
                      0, 900, None, None, "x")
        note = db.participation_note(db.participation(self.conn, self.tid)["agy"])
        self.assertEqual(note, "took no part: hit the time limit on its answer")


class AgyEffortRetryTest(unittest.TestCase):
    """agy refuses at once when its model lacks the level; the step runs again at one it has."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["COUNCIL_HOME"] = self.tmp.name
        os.environ["COUNCIL_DB"] = str(Path(self.tmp.name) / "board.db")
        self.tid = db.create_topic(db.connect(), "T", "Q?", MEMBERS, "agy")
        self.saved = run.build_command
        refusal = 'echo \'gemini-4-neon has no "max" effort (available: low, medium, high, xhigh)\'; exit 1'
        run.build_command = lambda member, *a: (["sh", "-c", refusal] if member.effort == "max" else ["true"])

    def tearDown(self):
        run.build_command = self.saved
        self.tmp.cleanup()

    def test_the_step_runs_again_at_the_nearest_level(self):
        cfg = config()
        agy = run.Member("agy", "agy", "", "max")
        ok = asyncio.run(run.wake(agy, "p", Path(self.tmp.name), Path(self.tmp.name) / "step.log",
                                  cfg, self.tid, "proposal", 0))
        self.assertTrue(ok)
        self.assertEqual(cfg["members"]["agy"].effort, "xhigh")
        topic = db.get_topic(db.connect(), self.tid)
        self.assertEqual(run.with_topic_settings(config(), topic)["members"]["agy"].effort, "xhigh")


class TimeLimitTest(unittest.TestCase):
    def test_harder_thinking_gets_more_time(self):
        cfg = config()
        limit = lambda effort: run.step_limit(cfg, run.Member("x", "codex", "", effort))
        self.assertEqual((limit("high"), limit("xhigh"), limit("max"), limit("")), (15, 30, 45, 15))

    def test_a_limit_chosen_for_the_question_wins(self):
        cfg = config() | {"topic_timeout": 50}
        self.assertEqual(run.step_limit(cfg, run.Member("x", "codex", "", "max")), 50)


if __name__ == "__main__":
    unittest.main()
