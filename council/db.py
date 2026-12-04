"""SQLite storage for the council board: topics, posts, references, votes, read receipts.

Several MCP server processes (one per agent CLI) and the orchestrator open the same file,
so the database runs in WAL mode with a busy timeout.
"""

from __future__ import annotations

import os
import re
import sqlite3
import string
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "council.db"

PHASES = ("independent", "discussion", "decision", "closed")
POST_TYPES = ("proposal", "evidence", "objection", "question", "answer", "revision", "decision")
VERDICTS = ("support", "oppose")

SCHEMA = """
CREATE TABLE IF NOT EXISTS topics (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    question TEXT NOT NULL,
    context TEXT NOT NULL DEFAULT '',
    phase TEXT NOT NULL DEFAULT 'independent',
    members TEXT NOT NULL DEFAULT '',
    chair TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT 'human',
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY,
    topic_id INTEGER NOT NULL REFERENCES topics(id),
    author TEXT NOT NULL,
    type TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    round INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS refs (
    post_id INTEGER NOT NULL REFERENCES posts(id),
    ref_id INTEGER NOT NULL REFERENCES posts(id),
    PRIMARY KEY (post_id, ref_id)
);
CREATE TABLE IF NOT EXISTS votes (
    post_id INTEGER NOT NULL REFERENCES posts(id),
    voter TEXT NOT NULL,
    verdict TEXT NOT NULL,
    rationale TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    PRIMARY KEY (post_id, voter)
);
CREATE TABLE IF NOT EXISTS seen (
    agent TEXT NOT NULL,
    post_id INTEGER NOT NULL REFERENCES posts(id),
    PRIMARY KEY (agent, post_id)
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    topic_id INTEGER NOT NULL REFERENCES topics(id),
    member TEXT NOT NULL,
    step TEXT NOT NULL,
    round INTEGER NOT NULL DEFAULT 0,
    cli TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    model_reported INTEGER NOT NULL DEFAULT 0,
    effort TEXT NOT NULL DEFAULT '',
    effort_reported INTEGER NOT NULL DEFAULT 0,
    started_at REAL NOT NULL,
    seconds REAL NOT NULL,
    exit_code INTEGER,
    tokens INTEGER,
    log TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS posts_topic ON posts(topic_id);
CREATE INDEX IF NOT EXISTS refs_ref ON refs(ref_id);
CREATE VIRTUAL TABLE IF NOT EXISTS posts_fts USING fts5(
    title, content, content='posts', content_rowid='id', tokenize='porter unicode61'
);
CREATE TRIGGER IF NOT EXISTS posts_ai AFTER INSERT ON posts BEGIN
    INSERT INTO posts_fts(rowid, title, content) VALUES (new.id, new.title, new.content);
END;
"""


def db_path() -> Path:
    return Path(os.environ.get("COUNCIL_DB") or DEFAULT_DB)


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = Path(path or db_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    return conn


class BoardError(ValueError):
    """A request the board refuses; the message is shown to the agent."""


# ---------- topics ----------

def create_topic(conn, title, question, members, chair, context="", created_by="human") -> int:
    cur = conn.execute(
        "INSERT INTO topics(title, question, context, members, chair, created_by, created_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (title, question, context, ",".join(members), chair, created_by, time.time()),
    )
    return cur.lastrowid


def get_topic(conn, topic_id) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone()
    if not row:
        raise BoardError(f"There is no topic #{topic_id}.")
    return row


def set_phase(conn, topic_id, phase):
    assert phase in PHASES
    conn.execute("UPDATE topics SET phase=? WHERE id=?", (phase, topic_id))


def list_topics(conn, phase=None):
    sql = (
        "SELECT t.*, (SELECT COUNT(*) FROM posts p WHERE p.topic_id=t.id) AS n_posts"
        " FROM topics t"
    )
    args = ()
    if phase:
        sql += " WHERE t.phase=?"
        args = (phase,)
    return conn.execute(sql + " ORDER BY t.id DESC", args).fetchall()


# ---------- visibility & blinding ----------

def visible(topic, post, viewer) -> bool:
    """While a topic is collecting independent answers, members only see their own posts."""
    if viewer is None or topic["phase"] != "independent":
        return True
    return post["author"] == viewer


def labels(conn, topic_id) -> dict[str, str]:
    """Anonymous, stable labels per topic: first author to post is Member A, and so on."""
    authors = [
        r["author"]
        for r in conn.execute(
            "SELECT author, MIN(id) AS first FROM posts WHERE topic_id=? GROUP BY author ORDER BY first",
            (topic_id,),
        )
    ]
    return {a: f"Member {string.ascii_uppercase[i % 26]}" for i, a in enumerate(authors)}


def author_label(conn, topic_id, author, viewer, blind=True) -> str:
    if viewer is not None and author == viewer:
        return "you"
    if not blind or viewer is None:
        return author
    return labels(conn, topic_id).get(author, "a member")


# ---------- posts ----------

def publish(conn, topic_id, author, type_, content, title="", references=(), round_=0) -> int:
    topic = get_topic(conn, topic_id)
    if type_ not in POST_TYPES:
        raise BoardError(f"Unknown post type '{type_}'. Use one of: {', '.join(POST_TYPES[:-1])}.")
    if not content.strip():
        raise BoardError("The post is empty.")
    if topic["phase"] == "closed":
        raise BoardError(f"Topic #{topic_id} is closed; open a new topic instead.")
    if type_ == "decision":
        raise BoardError("Decisions are recorded with the resolve tool by the chair.")
    if topic["phase"] == "independent":
        if type_ != "proposal":
            raise BoardError("While answers are being collected, publish exactly one 'proposal'.")
        if conn.execute(
            "SELECT 1 FROM posts WHERE topic_id=? AND author=? AND type='proposal'", (topic_id, author)
        ).fetchone():
            raise BoardError("You have already published your proposal for this topic.")
    refs = _check_refs(conn, references, author)
    return _insert(conn, topic_id, author, type_, title, content, refs, round_)


def _check_refs(conn, references, viewer):
    refs = []
    for r in references or ():
        try:
            rid = int(str(r).lstrip("#"))
        except ValueError:
            raise BoardError(f"Reference '{r}' is not a post number.") from None
        post = conn.execute("SELECT * FROM posts WHERE id=?", (rid,)).fetchone()
        if not post or not visible(get_topic(conn, post["topic_id"]), post, viewer):
            raise BoardError(f"There is no post #{rid} that you can see.")
        refs.append(rid)
    return sorted(set(refs))


def _insert(conn, topic_id, author, type_, title, content, refs, round_):
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "INSERT INTO posts(topic_id, author, type, title, content, round, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (topic_id, author, type_, title.strip(), content.strip(), round_, time.time()),
        )
        pid = cur.lastrowid
        conn.executemany("INSERT INTO refs(post_id, ref_id) VALUES (?,?)", [(pid, r) for r in refs])
        conn.execute("INSERT OR IGNORE INTO seen(agent, post_id) VALUES (?,?)", (author, pid))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return pid


def resolve(conn, topic_id, author, decision, references=(), dissent="") -> int:
    topic = get_topic(conn, topic_id)
    if author != topic["chair"]:
        raise BoardError("Only the chair of this topic can record its decision.")
    if topic["phase"] != "decision":
        raise BoardError("The council is still discussing; the decision comes after the discussion.")
    body = decision.strip()
    if dissent.strip():
        body += "\n\n## Dissent\n\n" + dissent.strip()
    refs = _check_refs(conn, references, author)
    pid = _insert(conn, topic_id, author, "decision", "Decision", body, refs, 0)
    set_phase(conn, topic_id, "closed")
    return pid


def vote(conn, post_id, voter, verdict, rationale=""):
    if verdict not in VERDICTS:
        raise BoardError("Vote 'support' or 'oppose'.")
    post = get_post(conn, post_id)
    topic = get_topic(conn, post["topic_id"])
    if not visible(topic, post, voter):
        raise BoardError(f"There is no post #{post_id} that you can see.")
    if post["author"] == voter:
        raise BoardError("You cannot vote on your own post.")
    conn.execute(
        "INSERT INTO votes(post_id, voter, verdict, rationale, created_at) VALUES (?,?,?,?,?)"
        " ON CONFLICT(post_id, voter) DO UPDATE SET verdict=excluded.verdict,"
        " rationale=excluded.rationale, created_at=excluded.created_at",
        (post_id, voter, verdict, rationale.strip(), time.time()),
    )


def get_post(conn, post_id) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
    if not row:
        raise BoardError(f"There is no post #{post_id}.")
    return row


def topic_posts(conn, topic_id):
    return conn.execute("SELECT * FROM posts WHERE topic_id=? ORDER BY id", (topic_id,)).fetchall()


def refs_of(conn, post_id) -> list[int]:
    return [r[0] for r in conn.execute("SELECT ref_id FROM refs WHERE post_id=? ORDER BY ref_id", (post_id,))]


def cited_by(conn, post_id) -> list[int]:
    return [r[0] for r in conn.execute("SELECT post_id FROM refs WHERE ref_id=? ORDER BY post_id", (post_id,))]


def votes_on(conn, post_id):
    return conn.execute("SELECT * FROM votes WHERE post_id=? ORDER BY created_at", (post_id,)).fetchall()


def mark_seen(conn, agent, post_ids):
    conn.executemany(
        "INSERT OR IGNORE INTO seen(agent, post_id) VALUES (?,?)", [(agent, p) for p in post_ids]
    )


def unseen_count(conn, topic_id, agent) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM posts p WHERE p.topic_id=? AND p.author<>?"
        " AND NOT EXISTS (SELECT 1 FROM seen s WHERE s.agent=? AND s.post_id=p.id)",
        (topic_id, agent, agent),
    ).fetchone()[0]


# ---------- runs (which model and effort did each step) ----------
# Kept for the human view only; the MCP server never shows it to members.

def record_run(conn, topic_id, member, step, round_, cli, model, model_reported, effort,
               effort_reported, started_at, seconds, exit_code, tokens, log):
    conn.execute(
        "INSERT INTO runs(topic_id, member, step, round, cli, model, model_reported, effort,"
        " effort_reported, started_at, seconds, exit_code, tokens, log)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (topic_id, member, step, round_, cli, model, int(model_reported), effort, int(effort_reported),
         started_at, seconds, exit_code, tokens, log),
    )


def topic_runs(conn, topic_id):
    return conn.execute("SELECT * FROM runs WHERE topic_id=? ORDER BY id", (topic_id,)).fetchall()


def run_for_post(conn, post):
    """The member's run that wrote this post: the step that was going on when it was published."""
    return conn.execute(
        "SELECT * FROM runs WHERE topic_id=? AND member=? AND started_at<=?"
        " ORDER BY started_at DESC LIMIT 1",
        (post["topic_id"], post["author"], post["created_at"]),
    ).fetchone()


def describe_run(run) -> str:
    """'gpt-6.1-sol · high effort', with "(requested)" where the CLI did not confirm the value."""
    if run is None:
        return ""
    model = run["model"] or "default model"
    if run["model"] and not run["model_reported"]:
        model += " (requested)"
    effort = (run["effort"] or "default") + " effort"
    if run["effort"] and not run["effort_reported"]:
        effort += " (requested)"
    return f"{model} · {effort}"


# ---------- search ----------

_WORD = re.compile(r"[\w][\w'-]*", re.UNICODE)


def search(conn, query, viewer=None, limit=10, topic_id=None):
    words = [w.replace('"', "") for w in _WORD.findall(query)]
    if not words:
        return []
    match = " OR ".join(f'"{w}"' for w in words)
    sql = (
        "SELECT p.*, snippet(posts_fts, 1, '[', ']', ' … ', 24) AS snippet,"
        " bm25(posts_fts) AS rank,"
        " (SELECT COUNT(*) FROM refs r WHERE r.ref_id=p.id) AS citations"
        " FROM posts_fts JOIN posts p ON p.id=posts_fts.rowid"
        " WHERE posts_fts MATCH ?"
    )
    args: list = [match]
    if topic_id is not None:
        sql += " AND p.topic_id=?"
        args.append(topic_id)
    # Posts that other members build on rank higher.
    sql += " ORDER BY rank - 0.5 * citations LIMIT ?"
    args.append(limit * 3)
    out = []
    for row in conn.execute(sql, args):
        if visible(get_topic(conn, row["topic_id"]), row, viewer):
            out.append(row)
        if len(out) >= limit:
            break
    return out
