"""`council` command: ask the council a question, follow it, and read past topics."""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import db

PHASE_TEXT = {
    "independent": "Collecting independent answers",
    "discussion": "Members are discussing",
    "decision": "Waiting for the chair's decision",
    "closed": "Decided",
}


def label_key(conn, tid: int) -> list[str]:
    """Who Member A, B and C were, so a decision that names them by label can be read."""
    models: dict[str, set] = {}
    for r in db.topic_runs(conn, tid):
        models.setdefault(r["member"], set()).add(db.describe_run(r))
    taking_part = db.participation(conn, tid)
    labels = sorted(db.labels(conn, tid).items(), key=lambda kv: kv[1])
    out = []
    for name, label in labels:
        line = f"- {label} = {name}" + (f" ({'; '.join(sorted(models[name]))})" if name in models else "")
        if name in taking_part and (note := db.participation_note(taking_part[name])):
            line += f" — **{note}**"
        out.append(line)
    return out


def decision_markdown(conn, tid: int) -> str:
    """The question and the decision, without the thread: what a caller usually needs."""
    topic = db.get_topic(conn, tid)
    posts = db.topic_posts(conn, tid)
    decision = next((p for p in posts if p["type"] == "decision"), None)
    out = [
        f"# #{tid} {topic['title']}",
        f"{PHASE_TEXT[topic['phase']]} · decision written by {topic['chair']}",
        "", "## Question", "", topic["question"],
        "", "## Decision", "", decision["content"] if decision else "(no decision yet)",
    ]
    absent = [n for n, i in db.participation(conn, tid).items() if not i["posts"]]
    if absent:
        out += ["", f"_Reached without {', '.join(absent)}, which took no part (see below)._"]
    if decision and "## Dissent" not in decision["content"]:
        out += ["", "_The chair recorded no separate dissent. That does not prove the members all agreed._"]
    out += ["", "## Who the members were", "", *label_key(conn, tid),
            "", f"{len(posts) - bool(decision)} posts in the discussion. Whole thread: council show {tid}"]
    return "\n".join(out)


def status_text(conn, tid: int) -> str:
    from . import run

    topic = db.get_topic(conn, tid)
    line = f"#{tid} {topic['title']}\n{PHASE_TEXT[topic['phase']]}"
    if topic["phase"] == "discussion":
        line += f", round {topic['current_round']}"
    line += f" · {db.visible_post_count(conn, topic, None)} posts so far"
    if topic["timeout_minutes"]:
        line += f"\nTime limit for each step: {topic['timeout_minutes']:g} min"
    if topic["member_settings"]:
        chosen = json.loads(topic["member_settings"])
        line += "\nChosen for this question: " + "; ".join(
            f"{name} " + ", ".join(f"{k} {v}" for k, v in vals.items()) for name, vals in chosen.items())
    if topic["phase"] == "closed":
        return line + f"\nRead the decision with: council wait {tid}"
    if pid := run.running_pid(tid):
        return line + f"\nStill running (process {pid}). Progress log: {run.orchestrator_log(tid)}"
    return line + (f"\nNothing is working on it: the run stopped before a decision. "
                   f"Continue it with: council resume {tid} --background\n"
                   f"Log: {run.orchestrator_log(tid)}")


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
    out += ["", "## Who the members were", "", *label_key(conn, tid)]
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
    a.add_argument("--model", metavar="CHOICES",
                   help="models for this question only, e.g. claude=sonnet,agy=gemini-4-neon-high")
    a.add_argument("--effort", metavar="CHOICES",
                   help="thinking effort for this question only: one level for everyone (medium) "
                        "or per member (codex=xhigh,claude=low)")
    a.add_argument("--timeout", type=float, metavar="MINUTES",
                   help="how long each member may take on each step of this question (default: "
                        "timeout_minutes from council.toml, doubled at xhigh effort and tripled at max)")
    a.add_argument("--background", action="store_true",
                   help="start the run and return at once with the topic number; follow it with `wait`")

    r = sub.add_parser("resume", help="continue a topic that stopped before its decision")
    r.add_argument("topic", type=int)
    r.add_argument("--cwd", type=Path)
    r.add_argument("--rounds", type=int)
    r.add_argument("--timeout", type=float, metavar="MINUTES",
                   help="a new time limit for each step of this question")
    r.add_argument("--background", action="store_true", help="run it in a separate process")

    st = sub.add_parser("status", help="say how far a topic has got and whether it is still running")
    st.add_argument("topic", type=int)

    wt = sub.add_parser("wait", help="wait for a topic's decision and print it")
    wt.add_argument("topic", type=int)
    wt.add_argument("--timeout", type=float, metavar="MINUTES",
                    help="give up after this long (exit code 2) instead of waiting until the end")
    wt.add_argument("--full", action="store_true", help="print the whole thread, not only the decision")

    sub.add_parser("list", help="list topics")
    s = sub.add_parser("show", help="print a topic as Markdown")
    s.add_argument("topic", type=int)
    s.add_argument("--decision", action="store_true", help="only the question and the decision")

    se = sub.add_parser("search", help="search everything the council has written")
    se.add_argument("query")
    se.add_argument("--limit", type=int, default=10)

    c = sub.add_parser("config", help="show where settings and the board are kept")
    c.add_argument("--init", action="store_true", help="copy the built-in settings to your settings file")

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
        if args.background:
            tid, out = run.ask_in_background(question, args.title, context, args.cwd, members,
                                              args.chair, args.rounds, args.model, args.effort,
                                              args.timeout)
            print(f"Topic #{tid} is running in the background. It usually takes 5 to 20 minutes.\n"
                  f"Wait for the decision: council wait {tid}\n"
                  f"Check progress:        council status {tid}\n"
                  f"Progress log:          {out}")
            return
        tid = run.ask(question, args.title, context, args.cwd, members, args.chair, args.rounds,
                      args.model, args.effort, args.timeout)
        print()
        print(topic_markdown(db.connect(), tid))
    elif args.cmd == "resume":
        from . import run

        if pid := run.running_pid(args.topic):
            sys.exit(f"Topic #{args.topic} is already running (process {pid}). Follow it with: "
                     f"council wait {args.topic}")
        run.set_timeout(args.topic, args.timeout)
        if args.background:
            run.start_in_background(args.topic, (args.cwd or Path.cwd()).resolve(), args.rounds)
            print(f"Topic #{args.topic} continues in the background. Wait for it: council wait {args.topic}")
            return
        run.resume(args.topic, args.cwd, args.rounds)
        print(topic_markdown(db.connect(), args.topic))
    elif args.cmd == "status":
        print(status_text(db.connect(), args.topic))
    elif args.cmd == "wait":
        from . import run

        conn = db.connect()
        db.get_topic(conn, args.topic)  # fails early on an unknown topic
        deadline = time.time() + args.timeout * 60 if args.timeout else None
        while db.get_topic(conn, args.topic)["phase"] != "closed":
            if not run.running_pid(args.topic):
                # Look once more: the run may have finished between the two checks.
                if db.get_topic(conn, args.topic)["phase"] == "closed":
                    break
                print(status_text(conn, args.topic))
                sys.exit(1)
            if deadline and time.time() > deadline:
                print(status_text(conn, args.topic))
                print(f"\nNo decision yet. Run `council wait {args.topic}` again to keep waiting.")
                sys.exit(2)
            time.sleep(5)
        print(topic_markdown(conn, args.topic) if args.full else decision_markdown(conn, args.topic))
    elif args.cmd == "list":
        rows = db.list_topics(db.connect())
        if not rows:
            print("No topics yet. Start one with: council ask \"your question\"")
        for t in rows:
            print(f"#{t['id']:<4} {PHASE_TEXT[t['phase']]:<34} {t['n_posts']:>3} posts  {t['title']}")
    elif args.cmd == "show":
        conn = db.connect()
        print(decision_markdown(conn, args.topic) if args.decision else topic_markdown(conn, args.topic))
    elif args.cmd == "search":
        rows = db.search(db.connect(), args.query, None, args.limit)
        if not rows:
            print("Nothing the council has written matches that.")
        for r in rows:
            print(f"#{r['id']} in topic #{r['topic_id']} ({r['type']} by {r['author']}): {r['snippet']}")
    elif args.cmd == "config":
        import shutil

        from . import run

        mine = run.config_path()
        if args.init:
            if mine.exists():
                sys.exit(f"You already have a settings file: {mine}")
            mine.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(run.DEFAULT_CONFIG, mine)
            print(f"Copied the built-in settings to {mine}. Edit that file to change them.")
            return
        print(f"Your settings:     {mine}" + ("" if mine.exists() else " (not created; using the built-in settings)"))
        print(f"Built-in settings: {run.DEFAULT_CONFIG}")
        print(f"Board and logs:    {db.data_dir()}")
    elif args.cmd == "web":
        from . import web

        web.serve(args.host, args.port)


if __name__ == "__main__":
    main()
