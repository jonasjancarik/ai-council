"""The web view renders every kind of page, and members' text never becomes live HTML."""

import os
import tempfile
import unittest
from unittest import mock

from council import db, run, web


class WebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"COUNCIL_HOME": self.tmp.name})
        self.env.start()
        os.environ.pop("COUNCIL_DB", None)
        self.conn = db.connect()
        self.tid = db.create_topic(self.conn, "Cache or not?", "Should we cache?", ["claude", "codex"], "claude")
        self.a = db.publish(self.conn, self.tid, "claude", "proposal", "Yes. <script>alert(1)</script>", "Cache it")
        db.publish(self.conn, self.tid, "codex", "proposal", "No.")
        db.set_phase(self.conn, self.tid, "discussion")
        db.set_round(self.conn, self.tid, 1)
        db.publish(self.conn, self.tid, "codex", "objection", f"#{self.a} ignores invalidation.", references=[self.a])
        db.vote(self.conn, self.a, "codex", "oppose", "Stale reads")
        db.set_phase(self.conn, self.tid, "decision")
        db.resolve(self.conn, self.tid, "claude", "Cache with a short TTL.", [self.a], "Codex still worries.")

    def tearDown(self):
        self.conn.close()
        self.env.stop()
        self.tmp.cleanup()

    def test_pages_render(self):
        index = web.index_page(self.conn).decode()
        self.assertIn("Cache or not?", index)
        self.assertIn("Recorded dissent", index)
        topic = web.topic_page(self.conn, self.tid).decode()
        self.assertIn("Cache with a short TTL.", topic)
        self.assertIn("class=dissent", topic)
        self.assertIn("Stale reads", topic)
        found = web.search_page(self.conn, "invalidation").decode()
        self.assertIn(f"#{self.a} ignores <mark>invalidation</mark>", found)
        self.assertIn("1 post matches", found)

    def test_member_text_is_not_live_html(self):
        self.assertNotIn("<script>alert(1)</script>", web.topic_page(self.conn, self.tid).decode())

    def test_a_post_number_at_the_start_of_a_line_is_a_link_not_a_heading(self):
        out = web.md("#12345 is wrong.")
        self.assertNotIn("<h1>", out)
        self.assertIn('href="/post/12345"', out)

    def test_stopped_and_running_questions_are_told_apart(self):
        tid = db.create_topic(self.conn, "Open", "Q?", ["claude", "codex"], "claude")
        self.assertIn("stopped before a decision", web.topic_page(self.conn, tid).decode())
        run.lock_file(tid).parent.mkdir(parents=True)
        run.lock_file(tid).write_text(str(os.getpid()))
        run.set_working(tid, "codex", {"step": "proposal", "round": 0, "since": 0})
        page = web.topic_page(self.conn, tid).decode()
        self.assertIn("Working now", page)
        self.assertIn("writing an answer", page)


if __name__ == "__main__":
    unittest.main()
