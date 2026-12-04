"""Read-only web view of the board for people. Shows real member names. Standard library only,
apart from Markdown rendering."""

from __future__ import annotations

import html
import json
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import markdown

from . import db, run

ASSETS = Path(__file__).with_name("static")

TYPE_TEXT = {
    "proposal": "Answer",
    "evidence": "Evidence",
    "objection": "Objection",
    "question": "Question",
    "answer": "Reply",
    "revision": "Changed position",
    "decision": "Decision",
}
STEP_DOING = {
    "proposal": "writing an answer",
    "discussion": "reading and responding",
    "decision": "writing the decision",
}
MEMBER_NAME = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}
LONG_POST = 1400  # characters; longer posts start folded


def esc(s) -> str:
    return html.escape(str(s), quote=True)


def md(text: str) -> str:
    m = markdown.Markdown(extensions=["fenced_code", "tables", "sane_lists"])
    # Members' posts are shown as text, never as live HTML.
    m.preprocessors.deregister("html_block")
    m.inlinePatterns.deregister("html")
    # Python-Markdown reads "#123 says…" at the start of a line as a heading; it is a post number.
    out = m.convert(re.sub(r"(?m)^(\s*)#(\d)", r"\1\\#\2", text))
    # Turn "#12345" into links to that post, with a preview on hover.
    return re.sub(r"(?<![\w&/])#(\d{2,})\b", r'<a class="ref" data-ref="\1" href="/post/\1">#\1</a>', out)


def plain(text: str, limit: int) -> str:
    """A short plain-text excerpt of Markdown, for lists."""
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"^#+\s*", "", text, flags=re.M)
    text = re.sub(r"[*_`>]|\[([^\]]*)\]\([^)]*\)", lambda m: m.group(1) or "", text)
    text = re.sub(r"^\s*answer:\s*", "", text.strip(), flags=re.I)
    text = " ".join(text.split())
    text = text[:1].upper() + text[1:]
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


def name_of(member: str) -> str:
    return MEMBER_NAME.get(member, member)


def chip(member: str, label: str = "") -> str:
    return (f'<span class="chip m-{esc(member)}"><span class="dot"></span>{esc(name_of(member))}'
            + (f'<span class="label">{esc(label)}</span>' if label else "") + "</span>")


def dots(members: list[str]) -> str:
    return '<span class="dots">' + "".join(
        f'<span class="dot m-{esc(m)}" title="{esc(name_of(m))}"></span>' for m in members) + "</span>"


def ago(ts: float) -> str:
    s = int(time.time() - ts)
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60} min ago"
    if s < 86400:
        return f"{s // 3600} h ago"
    if s < 7 * 86400:
        return f"{s // 86400} d ago"
    return time.strftime("%-d %b %Y", time.localtime(ts))


def when(ts: float) -> str:
    return f'<time datetime="{time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(ts))}" ' \
           f'title="{time.strftime("%-d %b %Y, %H:%M", time.localtime(ts))}">{ago(ts)}</time>'


def duration(secs: float) -> str:
    secs = int(secs)
    if secs < 60:
        return f"{secs} s"
    if secs < 3600:
        return f"{secs // 60} min" + (f" {secs % 60} s" if secs < 600 and secs % 60 else "")
    return f"{secs // 3600} h {secs % 3600 // 60} min"


def page(title: str, body: str, live_key: str | None = None, search: str = "") -> bytes:
    live = f"<script>window.LIVE_KEY={json.dumps(live_key)}</script>" if live_key else ""
    return (
        "<!doctype html><html lang=en><head><meta charset=utf-8>"
        "<meta name=viewport content='width=device-width,initial-scale=1'>"
        f"<title>{esc(title)}</title><style>{(ASSETS / 'style.css').read_text()}</style>{live}</head><body>"
        "<header class=top><div class=bar>"
        f"<a class=brand href='/'>{dots(['claude', 'codex', 'agy'])}AI council</a>"
        "<form class=search action='/search' role=search>"
        f"<input name=q value='{esc(search)}' placeholder='Search everything the council has written' "
        "aria-label='Search the council'></form></div></header>"
        f"<main>{body}</main><div id=preview hidden></div><script>{(ASSETS / 'app.js').read_text()}</script></body></html>"
    ).encode()


# ---------- shared pieces ----------

def topic_state(conn, t) -> dict:
    """Where a topic stands, including whether a council run is working on it right now."""
    working = run.working(t["id"]) if t["phase"] != "closed" else {}
    running = t["phase"] != "closed" and run.running_pid(t["id"]) is not None
    return {"working": working, "running": running, "stalled": t["phase"] != "closed" and not running}


def status_pill(t, state) -> str:
    if t["phase"] == "closed":
        return '<span class="pill done">Decided</span>'
    if state["stalled"]:
        return '<span class="pill stalled">Stopped before a decision</span>'
    text = {"independent": "Answering", "discussion": f"Discussing, round {t['current_round'] or 1}",
            "decision": "Writing the decision"}[t["phase"]]
    return f'<span class="pill live"><span class=pulse></span>{text}</span>'


def stepper(t, runs, stalled: bool = False) -> str:
    rounds = sorted({r["round"] for r in runs if r["step"] == "discussion"})
    phase = t["phase"]
    order = ["independent", "discussion", "decision", "closed"]
    at = order.index(phase)
    steps = [
        ("Independent answers", "Each member answers without seeing the others", 0),
        ("Discussion", (f"{len(rounds)} round{'s' if len(rounds) != 1 else ''}" if rounds else
                        "Members respond to each other in sealed rounds"), 1),
        ("Decision", "One member writes it up, keeping any dissent", 2),
    ]
    out = []
    for title, sub, i in steps:
        cls = "done" if at > i else ("now" if at == i else "todo")
        if phase == "closed":
            cls = "done"
        out.append(f'<li class="{cls}"><span class=mark></span><b>{title}</b><small>{esc(sub)}</small></li>')
    return f'<ol class="stepper{" stalled" if stalled else ""}">' + "".join(out) + "</ol>"


def working_banner(t, state) -> str:
    if t["phase"] == "closed":
        return ""
    if state["stalled"]:
        return (
            '<div class="banner stalled"><b>This question stopped before a decision.</b> '
            "Nothing is working on it now, usually because a member failed or ran out of time. "
            f"To continue where it left off, run <code>council resume {t['id']} --background</code>.</div>"
        )
    if not state["working"]:
        return '<div class="banner live"><span class=pulse></span><b>The council is working.</b> ' \
               "This page updates by itself.</div>"
    items = []
    for member, w in sorted(state["working"].items()):
        items.append(f'<li>{chip(member)} is {STEP_DOING.get(w["step"], "working")} · '
                     f'<span class=elapsed data-since="{w["since"]}">{duration(time.time() - w["since"])}</span></li>')
    return ('<div class="banner live"><span class=pulse></span><div><b>Working now</b>'
            f'<ul class=working>{"".join(items)}</ul></div></div>')


# ---------- pages ----------

def index_page(conn) -> bytes:
    rows = db.list_topics(conn)
    decisions = {r["topic_id"]: r["content"] for r in conn.execute(
        "SELECT topic_id, content FROM posts WHERE type='decision'")}
    live, stalled, done = [], [], []
    for t in rows:
        state = topic_state(conn, t)
        members = [m for m in t["members"].split(",") if m]
        if t["phase"] == "closed":
            summary = plain(decisions.get(t["id"], "").split("\n## Dissent")[0], 260)
            dissent = "\n## Dissent" in decisions.get(t["id"], "")
        else:
            summary = plain(t["question"], 200)
            dissent = False
        card = (
            f"<a class='topic card' href='/topic/{t['id']}'>"
            f"<div class=row>{status_pill(t, state)}{dots(members)}<span class=mute>{when(t['created_at'])}</span></div>"
            f"<h2>{esc(t['title'])}</h2><p class=summary>{esc(summary)}</p>"
            f"<div class='row mute small'><span>{t['n_posts']} posts</span>"
            + ("<span class=flag>Recorded dissent</span>" if dissent else "")
            + f"<span>#{t['id']}</span></div></a>"
        )
        (done if t["phase"] == "closed" else stalled if state["stalled"] else live).append(card)

    body = ("<section class=intro><h1>Questions for the council</h1>"
            "<p class=lede>Claude, Codex and Antigravity answer each question on their own, argue it out "
            "on a shared board without knowing who wrote what, and one of them writes the decision.</p></section>")
    if not rows:
        body += ("<div class='card empty'><h2>No questions yet</h2><p>Ask your coding agent to consult "
                 "the council, or run this in a terminal:</p>"
                 "<pre><code>council ask \"Should we split the billing service?\" --background</code></pre></div>")
    if live:
        body += "<h3 class=section>In progress</h3><div class=list>" + "".join(live) + "</div>"
    if stalled:
        body += ("<h3 class=section>Stopped before a decision</h3><p class='small mute'>Continue one with "
                 "<code>council resume N --background</code>, or ask your agent to.</p><div class=list>"
                 + "".join(stalled) + "</div>")
    if done:
        body += f"<h3 class=section>Decided <span class=count>{len(done)}</span></h3><div class=list>" \
                + "".join(done) + "</div>"
    return page("AI council", body, index_key(conn))


def index_key(conn) -> str:
    rows = db.list_topics(conn)
    return ",".join(f"{t['id']}:{t['phase']}:{t['n_posts']}:{run.running_pid(t['id']) or ''}" for t in rows)


def search_page(conn, q: str) -> bytes:
    rows = db.search(conn, q, None, 40) if q.strip() else []
    body = f"<p class=crumb><a href='/'>← All questions</a></p><h1>Search</h1>"
    if not q.strip():
        body += "<p class=mute>Type a few words to search every post and decision.</p>"
    elif not rows:
        body += f"<p class=mute>Nothing the council has written matches “{esc(q)}”.</p>"
    else:
        found = f"{len(rows)} post matches" if len(rows) == 1 else f"{len(rows)} posts match"
        body += f"<p class=mute>{found} “{esc(q)}”, best matches first.</p><div class='list single'>"
        titles = {t["id"]: t["title"] for t in db.list_topics(conn)}
        for r in rows:
            # Drop Markdown emphasis and heading marks, but keep "#123" post numbers.
            snippet = re.sub(r"[*`]+|(?<!\S)#+(?=\s)", "", r["snippet"])
            snippet = esc(snippet).replace("[", "<mark>").replace("]", "</mark>")
            body += (
                f"<a class='card result' href='/topic/{r['topic_id']}#p{r['id']}'>"
                f"<div class='row small'>{chip(r['author'])}<span class=type data-type='{esc(r['type'])}'>"
                f"{TYPE_TEXT.get(r['type'], r['type'])}</span>"
                f"<span class=mute>in {esc(titles.get(r['topic_id'], ''))}</span></div>"
                f"<p>{snippet}</p></a>"
            )
        body += "</div>"
    return page(f"Search: {q}" if q else "Search", body, search=q)


def post_html(conn, p, labels, by_id) -> str:
    refs = db.refs_of(conn, p["id"])
    cited = [c for c in db.cited_by(conn, p["id"]) if c in by_id]
    is_decision = p["type"] == "decision"
    content = p["content"]
    dissent = ""
    if is_decision and "\n## Dissent" in content:
        content, _, dissent = content.partition("\n## Dissent")
    long = len(content) > LONG_POST and not is_decision
    model = db.describe_run(r) if (r := db.run_for_post(conn, p)) else ""

    out = [f'<article class="post m-{esc(p["author"])} t-{esc(p["type"])}" id="p{p["id"]}">'
           f'<header>{chip(p["author"], labels.get(p["author"], ""))}'
           f'<span class=type data-type="{esc(p["type"])}">{TYPE_TEXT.get(p["type"], p["type"])}</span>'
           + f'<span class=spacer></span><span class=mute>{when(p["created_at"])}</span>'
           f'<a class="pid mute" href="#p{p["id"]}" title="Link to this post">#{p["id"]}</a></header>']
    if p["title"] and not is_decision:
        out.append(f'<h4 class=title>{esc(p["title"])}</h4>')
    if model:
        out.append(f'<div class=model>{esc(model)}</div>')
    if refs:
        out.append('<div class="links small">Responds to '
                   + " ".join(f'<a class=ref data-ref="{r}" href="/post/{r}">#{r}</a>' for r in refs) + "</div>")
    out.append(f'<div class="body{" folded" if long else ""}">{md(content)}</div>')
    if long:
        out.append('<button class=unfold type=button>Show the whole post</button>')
    if dissent:
        out.append(f'<section class=dissent><h4>Dissent</h4>{md(dissent)}</section>')
    votes = db.votes_on(conn, p["id"])
    foot = []
    if votes:
        pills = "".join(
            f'<li class="vote {v["verdict"]}"><span class=v>{"Supports" if v["verdict"] == "support" else "Opposes"}</span>'
            f'{chip(v["voter"])}' + (f'<span class=why>{esc(v["rationale"])}</span>' if v["rationale"] else "") + "</li>"
            for v in votes)
        foot.append(f'<ul class=votes>{pills}</ul>')
    if cited:
        foot.append('<div class="links small">Cited in '
                    + " ".join(f'<a class=ref data-ref="{c}" href="#p{c}">#{c}</a>' for c in cited) + "</div>")
    if foot:
        out.append("<footer>" + "".join(foot) + "</footer>")
    out.append("</article>")
    return "".join(out)


def members_panel(conn, t, runs, posts, labels) -> str:
    members = [m for m in t["members"].split(",") if m]
    taking_part = db.participation(conn, t["id"])
    out = ['<section class="card side"><h3>Members</h3><ul class=members>']
    for m in members:
        mine = [r for r in runs if r["member"] == m]
        model = db.describe_run(mine[-1]) if mine else "No steps run yet"
        n_posts = sum(p["author"] == m for p in posts if p["type"] != "decision")
        n_votes = conn.execute(
            "SELECT COUNT(*) FROM votes v JOIN posts p ON p.id=v.post_id WHERE p.topic_id=? AND v.voter=?",
            (t["id"], m)).fetchone()[0]
        secs = sum(r["seconds"] or 0 for r in mine)
        note = db.participation_note(taking_part[m]) if m in taking_part else ""
        out.append(
            f"<li>{chip(m, labels.get(m, ''))}" + (" <span class=chair>writes the decision</span>" if m == t["chair"] else "")
            + f"<div class=model>{esc(model)}</div>"
            f"<div class='small mute'>{n_posts} posts · {n_votes} votes"
            + (f" · {duration(secs)} working" if secs else "")
            + "</div>"
            + (f"<div class='small bad'>{esc(note[:1].upper() + note[1:])}</div>" if note else "")
            + "</li>")
    out.append("</ul>")
    if runs:
        start = min(r["started_at"] for r in runs)
        end = max(r["started_at"] + (r["seconds"] or 0) for r in runs)
        out.append(f"<p class='small mute'>From first answer to last step: {duration(end - start)}. "
                   "Members appear to each other as Member A, B and C.</p>")
    out.append("</section>")
    return "".join(out)


def steps_panel(runs) -> str:
    if not runs:
        return ""
    rows = []
    for r in runs:
        step = {"proposal": "Answer", "discussion": f"Round {r['round']}", "decision": "Decision"}.get(r["step"], r["step"])
        if r["exit_code"] is None:
            status = "<span class=bad>stopped: took too long</span>"
        elif r["exit_code"] != 0:
            status = f"<span class=bad>failed (exit {r['exit_code']})</span>"
        else:
            status = duration(r["seconds"]) + (f" · {r['tokens']:,} tokens" if r["tokens"] else "")
        rows.append(f"<tr><td>{chip(r['member'])}</td><td>{step}</td><td>{status}</td></tr>"
                    f"<tr class=sub><td colspan=3 class=model>{esc(db.describe_run(r))}</td></tr>")
    return ("<details class='card side'><summary><h3>Every step</h3></summary><table class=steps>"
            + "".join(rows) + "</table><p class='small mute'>“Requested” means the CLI doesn't report this "
            "value, so it shows what the settings asked for. Token counts include cached input.</p></details>")


def outline_panel(posts, labels) -> str:
    groups: dict[int, list] = {}
    for p in posts:
        if p["type"] != "decision":
            groups.setdefault(p["round"], []).append(p)
    if not groups:
        return ""
    out = ['<nav class="card side outline"><h3>In this thread</h3>']
    for rnd, ps in sorted(groups.items()):
        out.append(f"<h5>{'Independent answers' if rnd == 0 else f'Round {rnd}'}</h5><ul>")
        for p in ps:
            label = p["title"] or TYPE_TEXT.get(p["type"], p["type"])
            out.append(f'<li><a href="#p{p["id"]}"><span class="dot m-{esc(p["author"])}"></span>'
                       f'<span class=type data-type="{esc(p["type"])}">{TYPE_TEXT.get(p["type"], p["type"])}</span>'
                       f'<span class=t>{esc(label if p["title"] else name_of(p["author"]))}</span></a></li>')
        out.append("</ul>")
    out.append("</nav>")
    return "".join(out)


def topic_page(conn, tid: int) -> bytes:
    t = db.get_topic(conn, tid)
    posts = db.topic_posts(conn, tid)
    runs = db.topic_runs(conn, tid)
    labels = db.labels(conn, tid)
    state = topic_state(conn, t)
    by_id = {p["id"]: p for p in posts}
    members = [m for m in t["members"].split(",") if m]

    head = (
        f"<p class=crumb><a href='/'>← All questions</a></p>"
        f"<div class=row>{status_pill(t, state)}<span class=mute>Asked {when(t['created_at'])} · #{t['id']}</span></div>"
        f"<h1>{esc(t['title'])}</h1>"
        f"<div class='row members-line'>{''.join(chip(m) for m in members)}</div>"
        + stepper(t, runs, state["stalled"]) + working_banner(t, state)
    )
    question = f"<section class='card question'><h3>Question</h3>{md(t['question'])}"
    if t["context"]:
        question += f"<details class=context><summary>Background the members were given</summary>{md(t['context'])}</details>"
    question += "</section>"

    main = [question]
    decision = next((p for p in posts if p["type"] == "decision"), None)
    if decision:
        main.append(f"<h3 class=section>Decision <span class=mute>written by {esc(name_of(decision['author']))}</span></h3>"
                    + post_html(conn, decision, labels, by_id))
    thread = [p for p in posts if p["type"] != "decision"]
    if thread:
        main.append("<h3 class=section>How the council got there</h3>")
        last = None
        for p in thread:
            if p["round"] != last:
                if last is not None:
                    main.append("</div>")
                title = ("Independent answers", "Written before anyone could see the others.") if p["round"] == 0 else (
                    f"Discussion, round {p['round']}", "Each member saw only what was posted before this round.")
                main.append(f"<div class=round><div class=round-head><h4>{title[0]}</h4>"
                            f"<span class='small mute'>{title[1]}</span></div>")
                last = p["round"]
            main.append(post_html(conn, p, labels, by_id))
        main.append("</div>")
    elif t["phase"] != "closed":
        main.append("<p class='mute center'>Answers appear here once every member has written one.</p>")

    aside = members_panel(conn, t, runs, posts, labels) + outline_panel(posts, labels) + steps_panel(runs)
    body = (f"<div class=head>{head}</div><div class=layout><div class=main>{''.join(main)}</div>"
            f"<aside>{aside}</aside></div>")
    live = state_key(conn, t) if t["phase"] != "closed" else None
    return page(t["title"], body, live)


def state_key(conn, t) -> str:
    tid = t["id"]
    n = conn.execute("SELECT COUNT(*), COALESCE(MAX(created_at),0) FROM posts WHERE topic_id=?", (tid,)).fetchone()
    v = conn.execute(
        "SELECT COUNT(*), COALESCE(MAX(v.created_at),0) FROM votes v JOIN posts p ON p.id=v.post_id WHERE p.topic_id=?",
        (tid,),
    ).fetchone()
    working = ",".join(sorted(run.working(tid)))
    return f"{t['phase']}:{t['current_round']}:{n[0]}:{n[1]}:{v[0]}:{v[1]}:{working}:{bool(run.running_pid(tid))}"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        conn = db.connect()
        path, _, query = self.path.partition("?")
        params = parse_qs(query)
        try:
            if path == "/":
                if "state" in params:
                    return self.send(index_key(conn).encode(), "text/plain")
                return self.send(index_page(conn))
            if path == "/search":
                return self.send(search_page(conn, params.get("q", [""])[0]))
            if m := re.fullmatch(r"/topic/(\d+)", path):
                t = db.get_topic(conn, int(m.group(1)))
                if "state" in params:
                    return self.send(state_key(conn, t).encode(), "text/plain")
                return self.send(topic_page(conn, t["id"]))
            if m := re.fullmatch(r"/post/(\d+)", path):
                p = db.get_post(conn, int(m.group(1)))
                self.send_response(302)
                self.send_header("Location", f"/topic/{p['topic_id']}#p{p['id']}")
                self.end_headers()
                return
            self.send(page("Not found", "<p class=crumb><a href='/'>← All questions</a></p>"
                                        "<h1>There's no page here</h1>"), code=404)
        except db.BoardError as e:
            self.send(page("Not found", f"<p class=crumb><a href='/'>← All questions</a></p>"
                                        f"<h1>{esc(e)}</h1>"), code=404)
        finally:
            conn.close()

    def send(self, data: bytes, ctype="text/html; charset=utf-8", code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def serve(host: str, port: int):
    print(f"Council board on http://localhost:{port} (listening on {host})", flush=True)
    ThreadingHTTPServer((host, port), Handler).serve_forever()
