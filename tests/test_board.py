"""Regression tests for the protocol problems the council found in its first topic:
rounds leaking mid-round, labels revealing who answered first, visible vote counts, and
members being skipped after reading in the middle of a round."""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from council import db, server

MEMBERS = ["claude", "codex", "agy"]


class BoardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["COUNCIL_DB"] = str(Path(self.tmp.name) / "board.db")
        self.conn = db.connect()
        self.tid = db.create_topic(self.conn, "T", "Question?", MEMBERS, "claude")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def as_member(self, name):
        server.AGENT = name
        server.BLIND = True

    def start_discussion(self):
        for m in MEMBERS:
            db.publish(self.conn, self.tid, m, "proposal", f"{m} answer")
        db.set_phase(self.conn, self.tid, "discussion")
        db.set_round(self.conn, self.tid, 1)

    def topic(self):
        return db.get_topic(self.conn, self.tid)

    def test_answers_hidden_until_discussion(self):
        db.publish(self.conn, self.tid, "codex", "proposal", "codex answer")
        self.as_member("claude")
        self.assertNotIn("codex answer", server.read_topic(self.tid))

    def test_posts_written_in_a_round_stay_hidden_until_the_next_round(self):
        self.start_discussion()
        pid = db.publish(self.conn, self.tid, "codex", "objection", "codex objects in round 1")
        self.assertEqual(db.get_post(self.conn, pid)["round"], 1)

        self.as_member("claude")
        text = server.read_topic(self.tid)
        self.assertIn("codex answer", text)
        self.assertNotIn("codex objects in round 1", text)
        self.assertNotIn("round 1", server.search("objects"))
        with self.assertRaises(db.BoardError):
            db.publish(self.conn, self.tid, "claude", "objection", "x", references=[pid])

        db.set_round(self.conn, self.tid, 2)
        self.assertIn("codex objects in round 1", server.read_topic(self.tid))

    def test_reading_mid_round_does_not_skip_a_member_next_round(self):
        self.start_discussion()
        self.as_member("claude")
        server.read_topic(self.tid, only_unread=True)  # claude reads the proposals
        db.publish(self.conn, self.tid, "codex", "objection", "late round-1 post")
        server.read_topic(self.tid, only_unread=True)  # claude reads again, still in round 1
        self.assertEqual(db.unseen_count(self.conn, self.tid, "claude"), 0)

        db.set_round(self.conn, self.tid, 2)
        self.assertEqual(db.unseen_count(self.conn, self.tid, "claude"), 1)

    def test_labels_follow_the_topic_order_not_who_posted_first(self):
        self.conn.execute("UPDATE topics SET label_order='agy,claude,codex' WHERE id=?", (self.tid,))
        db.publish(self.conn, self.tid, "claude", "proposal", "first to answer")
        labels = db.labels(self.conn, self.tid)
        self.assertEqual(labels, {"agy": "Member A", "claude": "Member B", "codex": "Member C"})

    def test_label_order_is_a_shuffle_of_the_members(self):
        orders = set()
        for _ in range(40):
            tid = db.create_topic(self.conn, "T", "Q", MEMBERS, "claude")
            order = db.get_topic(self.conn, tid)["label_order"].split(",")
            self.assertCountEqual(order, MEMBERS)
            orders.add(tuple(order))
        self.assertGreater(len(orders), 1)

    def test_post_order_does_not_follow_posting_order_for_every_reader(self):
        self.start_discussion()
        orders = set()
        for reader in ["r1", "r2", "r3", "r4", "r5", "r6"]:
            posts = db.reading_order(db.topic_posts(self.conn, self.tid), reader, self.tid)
            orders.add(tuple(p["author"] for p in posts))
        self.assertGreater(len(orders), 1)

    def test_votes_hidden_until_the_discussion_is_over(self):
        self.start_discussion()
        codex_answer = self.conn.execute(
            "SELECT id FROM posts WHERE author='codex' AND type='proposal'").fetchone()[0]
        db.vote(self.conn, codex_answer, "agy", "support", "agy likes it")
        db.vote(self.conn, codex_answer, "claude", "oppose", "my own vote")

        self.as_member("claude")
        text = server.read_topic(self.tid)
        self.assertNotIn("agy likes it", text)
        self.assertIn("my own vote", text)

        db.set_phase(self.conn, self.tid, "decision")
        self.assertIn("agy likes it", server.read_topic(self.tid))

    def test_post_numbers_are_random_not_sequential(self):
        ids = [db.publish(self.conn, db.create_topic(self.conn, "T", "Q", MEMBERS, "claude"),
                          "claude", "proposal", "x") for _ in range(20)]
        self.assertTrue(all(i >= 10_000 for i in ids))
        self.assertNotEqual(ids, sorted(ids))
        self.assertEqual(len(set(ids)), len(ids))

    def test_hidden_and_missing_posts_give_the_same_error(self):
        self.start_discussion()
        hidden = db.publish(self.conn, self.tid, "codex", "objection", "sealed")
        missing = 1  # never used: post numbers start at 10000
        self.as_member("claude")
        errors = []
        for pid in (hidden, missing):
            msgs = []
            for call in (lambda: server.read_post(pid), lambda: server.vote(pid, "support")):
                with self.assertRaises(db.BoardError) as cm:
                    call()
                msgs.append(str(cm.exception).replace(f"#{pid}", "#N"))
            errors.append(msgs)
        self.assertEqual(errors[0], errors[1])

    def test_topic_counts_leave_out_sealed_posts(self):
        self.start_discussion()
        self.as_member("claude")
        before = server.list_topics()
        db.publish(self.conn, self.tid, "codex", "objection", "sealed")
        self.assertEqual(server.list_topics(), before)
        db.set_round(self.conn, self.tid, 2)
        self.assertNotEqual(server.list_topics(), before)

    def test_search_citations_leave_out_sealed_posts(self):
        self.start_discussion()
        claude_answer = self.conn.execute(
            "SELECT id FROM posts WHERE author='claude' AND type='proposal'").fetchone()[0]
        db.publish(self.conn, self.tid, "codex", "objection", "disagree", references=[claude_answer])
        self.as_member("agy")
        self.assertIn("cited 0×", server.search("claude answer"))
        db.set_round(self.conn, self.tid, 2)
        self.assertIn("cited 1×", server.search("claude answer"))

    def test_refusals_reach_the_member_as_readable_messages(self):
        # Without converting BoardError, the MCP SDK shows only "Error executing tool read_post".
        import asyncio

        from mcp.server.mcpserver.exceptions import ToolError

        self.as_member("claude")
        with self.assertRaises(ToolError) as cm:
            asyncio.run(server.mcp.call_tool("read_post", {"post_id": 1}))
        self.assertIn("There is no post #1 that you can see", str(cm.exception))

    def test_old_boards_get_the_new_columns(self):
        path = Path(self.tmp.name) / "old.db"
        old = sqlite3.connect(path)
        old.execute(
            "CREATE TABLE topics (id INTEGER PRIMARY KEY, title TEXT NOT NULL, question TEXT NOT NULL,"
            " context TEXT NOT NULL DEFAULT '', phase TEXT NOT NULL DEFAULT 'independent',"
            " members TEXT NOT NULL DEFAULT '', chair TEXT NOT NULL DEFAULT '',"
            " created_by TEXT NOT NULL DEFAULT 'human', created_at REAL NOT NULL)"
        )
        old.commit()
        old.close()
        conn = db.connect(path)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(topics)")}
        self.assertTrue({"current_round", "label_order"} <= cols)
        conn.close()


if __name__ == "__main__":
    unittest.main()
