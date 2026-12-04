"""The council must work from any folder and any install (repo .venv, uvx, uv tool): the board
and settings live in the user's home, and a topic can only be run by one process at a time."""

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from council import cli, db, efforts, run


class LocationsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"HOME": self.tmp.name})
        self.env.start()
        for var in ("COUNCIL_HOME", "COUNCIL_DB", "COUNCIL_CONFIG", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
            os.environ.pop(var, None)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_board_lives_in_the_home_folder_not_next_to_the_code(self):
        self.assertEqual(db.db_path(), Path(self.tmp.name) / ".local/share/ai-council/council.db")
        os.environ["COUNCIL_HOME"] = "/elsewhere"
        self.assertEqual(db.runs_dir(), Path("/elsewhere/runs"))

    def test_built_in_settings_apply_without_a_settings_file(self):
        cfg = run.load_config()
        self.assertEqual(cfg["chair"], ["agy", "claude", "codex"])
        self.assertEqual(cfg["members"]["codex"].effort, "high")

    def test_your_settings_replace_the_built_in_ones(self):
        mine = run.config_path()
        mine.parent.mkdir(parents=True)
        mine.write_text('rounds = 1\n[members.claude]\ncli = "claude"\neffort = "low"\n')
        cfg = run.load_config()
        self.assertEqual(cfg["rounds"], 1)
        self.assertEqual(list(cfg["members"]), ["claude"])
        self.assertEqual(cfg["timeout_minutes"], 15)  # still the built-in value

    def test_config_init_copies_the_built_in_settings(self):
        with contextlib.redirect_stdout(io.StringIO()):
            cli.main(["config", "--init"])
        self.assertEqual(run.config_path().read_text(), run.DEFAULT_CONFIG.read_text())

    def test_board_server_comes_from_the_running_install(self):
        self.assertEqual(Path(run.server_command()).parent, Path(sys.executable).parent)


class PerQuestionChoicesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"COUNCIL_HOME": self.tmp.name, "HOME": self.tmp.name})
        self.env.start()
        os.environ.pop("COUNCIL_DB", None)
        self.saved = run.check_clis, efforts.supported
        run.check_clis = lambda members: None
        efforts.supported = lambda cli, model: None  # don't ask the real CLIs

    def tearDown(self):
        run.check_clis, efforts.supported = self.saved
        self.env.stop()
        self.tmp.cleanup()

    def test_choices_apply_to_one_question_and_survive_a_resume(self):
        with contextlib.redirect_stdout(io.StringIO()):
            tid, cfg, _ = run.open_topic("Q?", models="claude=sonnet, agy=gemini-4-neon-low",
                                         efforts="medium,codex=xhigh")
        topic = db.get_topic(db.connect(), tid)
        applied = run.with_topic_settings(run.load_config(), topic)["members"]
        self.assertEqual((applied["claude"].model, applied["claude"].effort), ("sonnet", "medium"))
        self.assertEqual((applied["codex"].model, applied["codex"].effort), ("", "xhigh"))
        self.assertEqual(applied["agy"].model, "gemini-4-neon-low")
        self.assertIsNone(topic["timeout_minutes"])
        run.set_timeout(tid, 40)
        self.assertEqual(run.with_topic_settings(run.load_config(), db.get_topic(db.connect(), tid))
                         ["topic_timeout"], 40)
        # The settings file is untouched, so the next question uses the usual models.
        self.assertEqual(run.load_config()["members"]["claude"].model, "")

    def test_agy_model_ids_that_name_an_effort_get_no_separate_effort(self):
        def flags(model):
            cmd = run.build_command(run.Member("agy", "agy", model, "high"), "p", Path("."), True, Path("x"))
            return cmd[cmd.index("--model") + 1:] if "--model" in cmd else cmd[-2:]
        self.assertEqual(flags("gemini-4-neon-low"), ["gemini-4-neon-low"])
        self.assertEqual(flags("gemini-4-neon"), ["gemini-4-neon", "--effort", "high"])

    def test_a_choice_for_someone_not_on_the_question_is_refused(self):
        with self.assertRaises(SystemExit):
            run.parse_choices("gemini=x", ["claude", "codex"], "model")


class EffortLevelTest(unittest.TestCase):
    """The CLIs share level names, but not every model offers every level."""

    def setUp(self):
        self.saved = efforts.supported
        offers = {"claude": efforts.CLAUDE_LEVELS, "codex": efforts.LEVELS, "agy": ["low", "medium", "high", "xhigh"]}
        efforts.supported = lambda cli, model: offers[cli]
        self.members = {n: run.Member(n, n, "", "high") for n in ["claude", "codex", "agy"]}

    def tearDown(self):
        efforts.supported = self.saved

    def test_a_level_for_everyone_is_lowered_where_a_model_lacks_it(self):
        chosen, notes = efforts.fit(self.members, {n: "max" for n in self.members}, set())
        self.assertEqual(chosen, {"claude": "max", "codex": "max", "agy": "xhigh"})
        self.assertEqual(len(notes), 1)

    def test_a_level_named_for_one_member_that_it_lacks_is_refused(self):
        with self.assertRaises(SystemExit):
            efforts.fit(self.members, {"agy": "max"}, {"agy"})
        self.assertEqual(efforts.fit(self.members, {"codex": "ultra"}, {"codex"})[0], {"codex": "ultra"})

    def test_nearest_level(self):
        self.assertEqual(efforts.nearest("ultra", ["low", "medium", "high"]), "high")
        self.assertEqual(efforts.nearest("low", ["medium", "high"]), "medium")

    def test_agy_refusal_is_recognised(self):
        log = ('error: invalid model selection (--model "" --effort "max"): gemini-4-neon has no "max" '
               'effort (available: low, medium, high, xhigh)')
        self.assertEqual(efforts.agy_refusal(log), ("max", ["low", "medium", "high", "xhigh"]))
        self.assertIsNone(efforts.agy_refusal("all good"))

    def test_ultra_gets_four_times_the_time(self):
        cfg = run.load_config(Path("/nonexistent"))
        self.assertEqual(run.step_limit(cfg, run.Member("x", "codex", "", "ultra")), 60)


class RunLockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"COUNCIL_HOME": self.tmp.name})
        self.env.start()
        os.environ.pop("COUNCIL_DB", None)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_a_second_run_of_the_same_topic_is_refused(self):
        run.lock_file(7).parent.mkdir(parents=True)
        run.lock_file(7).write_text(str(os.getppid()))  # a live process that is not this one
        with self.assertRaises(SystemExit):
            run.claim(7)

    def test_a_lock_left_by_a_dead_process_is_ignored(self):
        run.lock_file(7).parent.mkdir(parents=True)
        run.lock_file(7).write_text("999999")
        self.assertIsNone(run.running_pid(7))
        run.claim(7)
        self.assertEqual(run.running_pid(7), os.getpid())
        run.release(7)
        self.assertFalse(run.lock_file(7).exists())


if __name__ == "__main__":
    unittest.main()
