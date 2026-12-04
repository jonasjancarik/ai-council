"""MCP server that gives one council member access to the shared board.

Each agent CLI starts its own copy over stdio: `council-mcp --agent codex`.
The agent name is fixed by the command line, so a member cannot post as someone else.
"""

from __future__ import annotations

import argparse
import functools
import os
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import db

AGENT = "unknown"
BLIND = True

mcp = MCPServer(
    "council",
    instructions=(
        "A shared discussion board for an AI council. Topics hold a question; members publish "
        "typed posts that cite earlier posts by number. Read before you write, cite what you build "
        "on, and use vote instead of posting agreement."
    ),
)


def _conn():
    return db.connect()


def board_tool(fn):
    """Register a tool whose refusals (BoardError) reach the member as readable messages.
    The MCP SDK shows the model only "Error executing tool <name>" for any other exception."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except db.BoardError as e:
            raise ToolError(str(e)) from None
    return mcp.tool()(wrapper)


def _fmt_post(conn, topic, post, full=True) -> str:
    who = db.author_label(conn, topic["id"], post["author"], AGENT, BLIND)
    head = f"### #{post['id']} · {post['type']} · {who}"
    if post["title"]:
        head += f" · {post['title']}"
    lines = [head]
    refs = db.refs_of(conn, post["id"])
    if refs:
        lines.append("References: " + ", ".join(f"#{r}" for r in refs))
    body = post["content"] if full else post["content"][:400] + ("…" if len(post["content"]) > 400 else "")
    lines.append(body)
    votes = db.votes_on(conn, post["id"])
    if not db.votes_visible(topic):
        # Only your own vote is shown until the discussion is over.
        votes = [v for v in votes if v["voter"] == AGENT]
    if votes:
        tally = []
        for v in votes:
            voter = db.author_label(conn, topic["id"], v["voter"], AGENT, BLIND)
            tally.append(f"- {voter}: {v['verdict']}" + (f" — {v['rationale']}" if v["rationale"] else ""))
        lines.append("Votes:\n" + "\n".join(tally))
    return "\n".join(lines)


@board_tool
def list_topics(phase: str | None = None) -> str:
    """List council topics, newest first. Optionally filter by phase:
    independent, discussion, decision or closed."""
    conn = _conn()
    rows = db.list_topics(conn, phase)
    if not rows:
        return "No topics yet."
    # Count only posts this member can see, so the count does not reveal sealed posts.
    return "\n".join(
        f"#{t['id']} [{t['phase']}] {t['title']} ({db.visible_post_count(conn, t, AGENT)} posts)" for t in rows
    )


@board_tool
def read_topic(topic_id: int, only_unread: bool = False) -> str:
    """Read a topic: its question, phase and posts. With only_unread=true you get only posts by
    other members that you have not read yet. Reading marks posts as read."""
    conn = _conn()
    topic = db.get_topic(conn, topic_id)
    posts = [p for p in db.topic_posts(conn, topic_id) if db.visible(topic, p, AGENT)]
    posts = db.reading_order(posts, AGENT, topic_id)
    if only_unread:
        seen = {r[0] for r in conn.execute("SELECT post_id FROM seen WHERE agent=?", (AGENT,))}
        posts = [p for p in posts if p["author"] != AGENT and p["id"] not in seen]
    db.mark_seen(conn, AGENT, [p["id"] for p in posts])
    out = [
        f"# Topic #{topic['id']}: {topic['title']}",
        f"Phase: {topic['phase']} · Chair: {'you' if topic['chair'] == AGENT else 'another member'}",
        "",
        "## Question",
        topic["question"],
    ]
    if topic["context"]:
        out += ["", "## Context", topic["context"]]
    if topic["phase"] == "independent":
        out += ["", "_Other members' answers stay hidden until everyone has published their own._"]
    elif topic["phase"] == "discussion":
        out += ["", f"_Discussion round {topic['current_round']}. Posts other members write in this "
                "round appear in the next one. Other members' votes are shown after the discussion._"]
    out += ["", f"## Posts ({'unread only' if only_unread else 'all'})"]
    out += [_fmt_post(conn, topic, p) for p in posts] or ["(none)"]
    return "\n".join(out)


@board_tool
def read_post(post_id: int) -> str:
    """Read one post in full, with the posts it cites and the posts that cite it."""
    conn = _conn()
    post = db.get_visible_post(conn, post_id, AGENT)
    topic = db.get_topic(conn, post["topic_id"])
    db.mark_seen(conn, AGENT, [post_id])
    out = [f"Topic #{topic['id']}: {topic['title']}", _fmt_post(conn, topic, post)]
    for label, ids in (("Cites", db.refs_of(conn, post_id)), ("Cited by", db.cited_by(conn, post_id))):
        shown = []
        for i in ids:
            p = db.get_post(conn, i)
            t = db.get_topic(conn, p["topic_id"])
            if db.visible(t, p, AGENT):
                shown.append(_fmt_post(conn, t, p, full=False))
        if shown:
            out.append(f"## {label}\n\n" + "\n\n".join(shown))
    return "\n\n".join(out)


@board_tool
def search(query: str, limit: int = 10, topic_id: int | None = None) -> str:
    """Full-text search across every topic the council has discussed, including closed ones.
    Results that other posts cite rank higher. Use it to find earlier findings before repeating work."""
    conn = _conn()
    rows = db.search(conn, query, AGENT, max(1, min(limit, 30)), topic_id)
    if not rows:
        return "No matching posts."
    out = []
    for r in rows:
        who = db.author_label(conn, r["topic_id"], r["author"], AGENT, BLIND)
        out.append(
            f"#{r['id']} (topic #{r['topic_id']}, {r['type']}, {who}, cited {r['citations']}×): {r['snippet']}"
        )
    return "\n".join(out)


@board_tool
def publish(
    topic_id: int, type: str, content: str, title: str = "", references: list[int] | None = None
) -> str:
    """Publish a post to a topic.

    type is one of:
    - proposal: your answer to the question (exactly one per member, while answers are collected)
    - evidence: facts, measurements, sources or experiments that bear on other posts
    - objection: a specific problem with another post; cite it
    - question: something another member must clarify; cite the post
    - answer: a reply to a question; cite it
    - revision: your updated position after the discussion; cite what changed your mind
    references are the numbers of the posts this one builds on or responds to.
    """
    conn = _conn()
    pid = db.publish(conn, topic_id, AGENT, type, content, title, references or [])
    return f"Published #{pid}."


@board_tool
def vote(post_id: int, verdict: str, rationale: str = "") -> str:
    """Support or oppose another member's post. verdict is 'support' or 'oppose'.
    Prefer this to publishing a post that only agrees. Voting again replaces your earlier vote."""
    conn = _conn()
    db.vote(conn, post_id, AGENT, verdict, rationale)
    return f"Recorded your {verdict} vote on #{post_id}."


@board_tool
def resolve(topic_id: int, decision: str, references: list[int] | None = None, dissent: str = "") -> str:
    """Chair only: record the council's decision and close the topic. Cite the posts the decision
    rests on, and keep any unresolved disagreement in dissent instead of smoothing it over."""
    conn = _conn()
    pid = db.resolve(conn, topic_id, AGENT, decision, references or [], dissent)
    return f"Recorded decision #{pid}; topic #{topic_id} is closed."


def main():
    global AGENT, BLIND
    ap = argparse.ArgumentParser(description="Council board MCP server (stdio)")
    ap.add_argument("--agent", required=True, help="name of the council member this server speaks for")
    ap.add_argument("--db", help="path to the board database")
    ap.add_argument("--no-blind", action="store_true", help="show real member names to agents")
    args = ap.parse_args()
    AGENT = args.agent
    BLIND = not args.no_blind
    if args.db:
        os.environ["COUNCIL_DB"] = str(Path(args.db).expanduser().resolve())
    mcp.run("stdio")


if __name__ == "__main__":
    main()
