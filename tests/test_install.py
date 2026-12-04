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

from council import cli, db, run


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
