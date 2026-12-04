"""SQLite storage for the council board: topics, posts, references, votes, read receipts.

Several MCP server processes (one per agent CLI) and the orchestrator open the same file,
so the database runs in WAL mode with a busy timeout.
"""

from __future__ import annotations

import hashlib
import os
import random
import re
import sqlite3
import string
import time
from pathlib import Path

def data_dir() -> Path:
    """Where the board and the run logs live: the same place whichever install or folder the
    council runs from, so every project shares one board."""
    if home := os.environ.get("COUNCIL_HOME"):
        return Path(home).expanduser()
    base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(base) / "ai-council"


def runs_dir() -> Path:
    return data_dir() / "runs"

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
    current_round INTEGER NOT NULL DEFAULT 0,
    label_order TEXT NOT NULL DEFAULT '',
    member_settings TEXT NOT NULL DEFAULT '',
    timeout_minutes REAL,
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
    return Path(os.environ.get("COUNCIL_DB") or data_dir() / "council.db")


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = Path(path or db_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn):
    """Add columns that boards created by earlier versions do not have yet."""
    have = {r["name"] for r in conn.execute("PRAGMA table_info(topics)")}
    for col, ddl in (
        ("current_round", "INTEGER NOT NULL DEFAULT 0"),
        ("label_order", "TEXT NOT NULL DEFAULT ''"),
        # Models and efforts chosen for this one question (JSON), over council.toml.
        ("member_settings", "TEXT NOT NULL DEFAULT ''"),
        # A time limit chosen for this one question, in minutes, for every step.
        ("timeout_minutes", "REAL"),
    ):
        if col not in have:
            try:
                conn.execute(f"ALTER TABLE topics ADD COLUMN {col} {ddl}")
            except sqlite3.OperationalError as e:  # another process added it first
                if "duplicate column" not in str(e):
                    raise


class BoardError(ValueError):
    """A request the board refuses; the message is shown to the agent."""


# ---------- topics ----------

def create_topic(conn, title, question, members, chair, context="", created_by="human") -> int:
    # Labels come from a random order fixed per topic, so "Member A" says nothing about
    # which model it is or which one answered first.
    order = list(members)
    random.SystemRandom().shuffle(order)
    cur = conn.execute(
        "INSERT INTO topics(title, question, context, members, chair, label_order, created_by, created_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (title, question, context, ",".join(members), chair, ",".join(order), created_by, time.time()),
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


def set_round(conn, topic_id, round_):
    """Start a discussion round. Posts published from now on belong to this round."""
    conn.execute("UPDATE topics SET current_round=? WHERE id=?", (round_, topic_id))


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
    """What a member may see. Rounds are sealed: while answers are being collected a member sees
    only its own posts, and during discussion round r it sees its own posts plus other members'
    posts from earlier rounds. Everything is visible once the discussion is over."""
    if viewer is None or post["author"] == viewer:
        return True
    if topic["phase"] == "independent":
        return False
    if topic["phase"] == "discussion":
        return post["round"] < topic["current_round"]
    return True


def votes_visible(topic) -> bool:
    """Vote counts stay hidden until the discussion is over, so they cannot anchor anyone."""
    return topic["phase"] in ("decision", "closed")


def labels(conn, topic_id) -> dict[str, str]:
    """Anonymous labels for one topic, in the topic's random label order. Authors outside it
    (topics from older versions, or someone posting from an interactive session) follow."""
    topic = get_topic(conn, topic_id)
    order = [a for a in (topic["label_order"] or "").split(",") if a]
    for r in conn.execute(
        "SELECT author, MIN(created_at) AS first FROM posts WHERE topic_id=? GROUP BY author ORDER BY first",
        (topic_id,),
    ):
        if r["author"] not in order:
            order.append(r["author"])
    return {a: f"Member {string.ascii_uppercase[i % 26]}" for i, a in enumerate(order)}


def reading_order(posts, viewer, topic_id):
    """Posts by round; inside a round, an order shuffled per reader, so position in the list
    does not reveal who answered first."""
    def key(p):
        h = hashlib.sha256(f"{viewer}:{topic_id}:{p['id']}".encode()).hexdigest()
        return (p["type"] == "decision", p["round"], h)
    return sorted(posts, key=key)


def author_label(conn, topic_id, author, viewer, blind=True) -> str:
    if viewer is not None and author == viewer:
        return "you"
    if not blind or viewer is None:
        return author
    return labels(conn, topic_id).get(author, "a member")


# ---------- posts ----------

def publish(conn, topic_id, author, type_, content, title="", references=()) -> int:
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
    round_ = topic["current_round"] if topic["phase"] == "discussion" else 0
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


_rng = random.SystemRandom()


def _new_post_id(conn) -> int:
    """A random, unused post number. Sequential numbers would tell members who posted first,
    and let them probe the next number to see whether others have posted in a sealed round."""
    low, high = 10_000, 99_999
    for attempt in range(200):
        if attempt == 100:  # the five-digit range is getting crowded
            low, high = 100_000, 999_999
        pid = _rng.randint(low, high)
        if not conn.execute("SELECT 1 FROM posts WHERE id=?", (pid,)).fetchone():
            return pid
    raise BoardError("Could not find a free post number; try again.")


def _insert(conn, topic_id, author, type_, title, content, refs, round_):
    conn.execute("BEGIN IMMEDIATE")
    try:
        pid = _new_post_id(conn)
        conn.execute(
            "INSERT INTO posts(id, topic_id, author, type, title, content, round, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (pid, topic_id, author, type_, title.strip(), content.strip(), round_, time.time()),
        )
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
    post = get_visible_post(conn, post_id, voter)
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


def get_visible_post(conn, post_id, viewer) -> sqlite3.Row:
    """A post as a member may see it. A post that does not exist and one that is still hidden
    give the same answer, so members cannot learn that a hidden post exists."""
    row = conn.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
    if not row or not visible(get_topic(conn, row["topic_id"]), row, viewer):
        raise BoardError(f"There is no post #{post_id} that you can see.")
    return row


def topic_posts(conn, topic_id):
    # Post numbers are random, so order by time.
    return conn.execute(
        "SELECT * FROM posts WHERE topic_id=? ORDER BY created_at, id", (topic_id,)
    ).fetchall()


def visible_post_count(conn, topic, viewer) -> int:
    return sum(visible(topic, p, viewer) for p in topic_posts(conn, topic["id"]))


def visible_citations(conn, post_id, viewer) -> int:
    """How many posts this member can see cite the post."""
    n = 0
    for p in conn.execute(
        "SELECT p.* FROM refs r JOIN posts p ON p.id=r.post_id WHERE r.ref_id=?", (post_id,)
    ):
        n += visible(get_topic(conn, p["topic_id"]), p, viewer)
    return n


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
    """Posts by other members that this member can see now but has not read yet."""
    topic = get_topic(conn, topic_id)
    rows = conn.execute(
        "SELECT p.* FROM posts p WHERE p.topic_id=? AND p.author<>?"
        " AND NOT EXISTS (SELECT 1 FROM seen s WHERE s.agent=? AND s.post_id=p.id)",
        (topic_id, agent, agent),
    ).fetchall()
    return sum(visible(topic, p, agent) for p in rows)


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


def participation(conn, topic_id) -> dict[str, dict]:
    """For each member of a topic: how many posts it wrote and which steps it missed, so a
    decision reached without one of the members says so. {name: {"posts": n, "missed": [...]}}"""
    topic = get_topic(conn, topic_id)
    out = {m: {"posts": 0, "missed": []} for m in topic["members"].split(",") if m}
    for r in conn.execute("SELECT author, COUNT(*) FROM posts WHERE topic_id=? AND type!='decision'"
                          " GROUP BY author", (topic_id,)):
        out.setdefault(r[0], {"posts": 0, "missed": []})["posts"] = r[1]
    for r in topic_runs(conn, topic_id):
        if r["exit_code"] == 0:
            continue
        step = {"proposal": "on its answer", "discussion": f"in round {r['round']}",
                "decision": "while writing the decision"}.get(r["step"], r["step"])
        why = "hit the time limit" if r["exit_code"] is None else "failed"
        out.setdefault(r["member"], {"posts": 0, "missed": []})["missed"].append((step, why))
    return out


def participation_note(info: dict) -> str:
    """'took no part: hit the time limit on its answer and in round 1', or '' if nothing was missed."""
    if not info["missed"] and info["posts"]:
        return ""
    by_why: dict[str, list[str]] = {}
    for step, why in info["missed"]:
        by_why.setdefault(why, []).append(step)
    parts = [f"{why} {' and '.join(steps) if len(steps) < 3 else ', '.join(steps[:-1]) + ' and ' + steps[-1]}"
             for why, steps in by_why.items()]
    if not info["posts"]:
        return "took no part" + (": " + "; ".join(parts) if parts else "")
    return "missed steps: " + "; ".join(parts)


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
        " bm25(posts_fts) AS rank"
        " FROM posts_fts JOIN posts p ON p.id=posts_fts.rowid"
        " WHERE posts_fts MATCH ?"
    )
    args: list = [match]
    if topic_id is not None:
        sql += " AND p.topic_id=?"
        args.append(topic_id)
    sql += " ORDER BY rank LIMIT ?"
    args.append(max(limit * 5, 50))
    found = []
    for row in conn.execute(sql, args):
        if visible(get_topic(conn, row["topic_id"]), row, viewer):
            # Only citations the reader can see count, so hidden posts cannot be inferred.
            found.append(dict(row) | {"citations": visible_citations(conn, row["id"], viewer)})
    # Posts that other members build on rank higher (bm25: lower is better).
    found.sort(key=lambda r: r["rank"] - 0.5 * r["citations"])
    return found[:limit]
