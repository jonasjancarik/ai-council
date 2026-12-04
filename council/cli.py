"""`council` command: ask the council a question, follow it, and read past topics."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import db

PHASE_TEXT = {
    "independent": "Collecting independent answers",
    "discussion": "Members are discussing",
    "decision": "Waiting for the chair's decision",
    "closed": "Decided",
}


def topic_markdown(conn, tid: int) -> str:
    topic = db.get_topic(conn, tid)
    posts = db.topic_posts(conn, tid)
    out = [
        f"# #{tid} {topic['title']}",
        f"{PHASE_TEXT[topic['phase']]} · members: {topic['members'].replace(',', ', ')} · chair: {topic['chair']}",
        "",
        "## Question",
        "",
        topic["question"],
    ]
    runs = db.topic_runs(conn, tid)
    if runs:
        out += ["", "## Models used"]
        seen = {}
        for r in runs:
            seen.setdefault(r["member"], set()).add(db.describe_run(r))
        out += [f"- {m}: {'; '.join(sorted(d))}" for m, d in seen.items()]
    decision = next((p for p in posts if p["type"] == "decision"), None)
    if decision:
        out += ["", "## Decision", "", decision["content"]]
    out += ["", "## Thread"]
    for p in posts:
        if p["type"] == "decision":
            continue
        head = f"### #{p['id']} {p['type']} · {p['author']}"
        if run := db.run_for_post(conn, p):
            head += f" ({db.describe_run(run)})"
        if p["round"]:
            head += f" · round {p['round']}"
        out += ["", head]
        refs = db.refs_of(conn, p["id"])
        if refs:
            out.append("Responds to " + ", ".join(f"#{r}" for r in refs))
        out += ["", p["content"]]
        for v in db.votes_on(conn, p["id"]):
            out.append(f"- {v['voter']} {v['verdict']}s" + (f": {v['rationale']}" if v["rationale"] else ""))
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="council", description="Ask your AI council and read its answers.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("ask", help="open a topic and run it to a decision")
    a.add_argument("question", help="the question; use - to read it from stdin")
    a.add_argument("--title", default="")
    a.add_argument("--context", default="", help="background the members should know")
    a.add_argument("--context-file", type=Path, help="read background from a file")
    a.add_argument("--cwd", type=Path, help="folder the members may read (default: current folder)")
    a.add_argument("--members", help="comma-separated subset of members, e.g. claude,codex")
    a.add_argument("--chair", help="member who should write the decision; the chair order in council.toml covers for it")
    a.add_argument("--rounds", type=int, help="discussion rounds (default from council.toml)")

    r = sub.add_parser("resume", help="continue a topic that stopped before its decision")
    r.add_argument("topic", type=int)
    r.add_argument("--cwd", type=Path)
    r.add_argument("--rounds", type=int)

    sub.add_parser("list", help="list topics")
    s = sub.add_parser("show", help="print a topic as Markdown")
    s.add_argument("topic", type=int)

    w = sub.add_parser("web", help="browse the board in a web page")
    w.add_argument("--port", type=int, default=8765)
    w.add_argument("--host", default="0.0.0.0")

    args = ap.parse_args(argv)
    if args.cmd == "ask":
        from . import run

        question = sys.stdin.read() if args.question == "-" else args.question
        context = args.context
        if args.context_file:
            context = (context + "\n\n" + args.context_file.read_text()).strip()
        members = [m.strip() for m in args.members.split(",")] if args.members else None
        tid = run.ask(question, args.title, context, args.cwd, members, args.chair, args.rounds)
        print()
        print(topic_markdown(db.connect(), tid))
    elif args.cmd == "resume":
        from . import run

        run.resume(args.topic, args.cwd, args.rounds)
        print(topic_markdown(db.connect(), args.topic))
    elif args.cmd == "list":
        rows = db.list_topics(db.connect())
        if not rows:
            print("No topics yet. Start one with: council ask \"your question\"")
        for t in rows:
            print(f"#{t['id']:<4} {PHASE_TEXT[t['phase']]:<34} {t['n_posts']:>3} posts  {t['title']}")
    elif args.cmd == "show":
        print(topic_markdown(db.connect(), args.topic))
    elif args.cmd == "web":
        from . import web

        web.serve(args.host, args.port)


if __name__ == "__main__":
    main()
