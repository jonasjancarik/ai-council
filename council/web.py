"""Read-only web view of the board for humans. Shows real member names. Standard library only,
apart from Markdown rendering."""

from __future__ import annotations

import html
import json
import re
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import markdown

from . import db
from .cli import PHASE_TEXT

TYPE_TEXT = {
    "proposal": "Answer",
    "evidence": "Evidence",
    "objection": "Objection",
    "question": "Question",
    "answer": "Reply",
    "revision": "Changed position",
    "decision": "Decision",
}

CSS = """
:root{--bg:#f7f6f3;--card:#fff;--ink:#1d1d1b;--mute:#6b6a66;--line:#e4e2dc;--acc:#2b59c3;
--claude:#c2643c;--codex:#1f7a5a;--agy:#3a63c9;--other:#7a5ab8}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--card:#1f1f1d;--ink:#ecebe6;--mute:#9b9a94;
--line:#33322f;--acc:#8fb0ff}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
main{max-width:860px;margin:0 auto;padding:28px 20px 80px}
a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
h1{font-size:24px;line-height:1.25;margin:4px 0 6px}.mute{color:var(--mute)}
.phase{display:inline-block;font-size:12px;padding:2px 8px;border-radius:99px;border:1px solid var(--line)}
.phase.live{border-color:var(--acc);color:var(--acc)}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 18px;margin:12px 0}
.question{font-size:16px}.decision{border:2px solid var(--acc)}
.post header{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap;font-size:13px}
.who{font-weight:600}.kind{text-transform:uppercase;letter-spacing:.04em;font-size:11px;color:var(--mute)}
.refs,.votes{font-size:13px;color:var(--mute)}.votes ul{margin:4px 0 0;padding-left:18px}
.model{font-size:12px;color:var(--mute);font-family:ui-monospace,Menlo,monospace}
table.members{width:100%;border-collapse:collapse;font-size:13px}table.members td,table.members th{padding:5px 6px;
text-align:left;border-bottom:1px solid var(--line)}table.members th{font-weight:500;color:var(--mute)}
.post.reply{margin-left:28px}.body pre{overflow:auto;background:var(--bg);padding:10px;border-radius:6px}
.body code{font-size:13px}.body table{border-collapse:collapse}.body td,.body th{border:1px solid var(--line);padding:4px 8px}
table.topics{width:100%;border-collapse:collapse}table.topics td{padding:10px 6px;border-bottom:1px solid var(--line)}
.round{margin:26px 0 4px;font-size:13px;color:var(--mute);text-transform:uppercase;letter-spacing:.05em}
:target{outline:2px solid var(--acc)}
"""

COLORS = {"claude": "var(--claude)", "codex": "var(--codex)", "agy": "var(--agy)"}


def md(text: str) -> str:
    m = markdown.Markdown(extensions=["fenced_code", "tables", "sane_lists"])
    # Members' posts are shown as text, never as live HTML.
    m.preprocessors.deregister("html_block")
    m.inlinePatterns.deregister("html")
    out = m.convert(text)
    # Turn "#12" into links to that post.
    return re.sub(r"(?<![\w&/])#(\d+)\b", r'<a href="/post/\1">#\1</a>', out)


def page(title: str, body: str, live_key: str | None = None) -> bytes:
    poll = ""
    if live_key:
        poll = f"""<script>
const key={json.dumps(live_key)};
addEventListener('load',()=>{{const y=sessionStorage.getItem('y'+location.pathname);
if(y){{scrollTo(0,+y);sessionStorage.removeItem('y'+location.pathname)}}}});
setInterval(async()=>{{try{{const r=await fetch(location.pathname+'?state=1');const k=await r.text();
if(k!==key){{sessionStorage.setItem('y'+location.pathname,scrollY);location.reload()}}}}catch(e){{}}}},4000);
</script>"""
    return (
        f"<!doctype html><html><head><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>{html.escape(title)}</title><style>{CSS}</style>{poll}</head><body><main>{body}</main></body></html>"
    ).encode()


def who(name: str) -> str:
    return f'<span class="who" style="color:{COLORS.get(name, "var(--other)")}">{html.escape(name)}</span>'


def ago(ts: float) -> str:
    s = int(time.time() - ts)
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{s // 60} min ago"
    if s < 86400:
        return f"{s // 3600} h ago"
    return time.strftime("%d %b %Y", time.localtime(ts))


def state_key(conn, tid: int) -> str:
    t = db.get_topic(conn, tid)
    n = conn.execute("SELECT COUNT(*), COALESCE(MAX(created_at),0) FROM posts WHERE topic_id=?", (tid,)).fetchone()
    v = conn.execute(
        "SELECT COUNT(*), COALESCE(MAX(v.created_at),0) FROM votes v JOIN posts p ON p.id=v.post_id WHERE p.topic_id=?",
        (tid,),
    ).fetchone()
    return f"{t['phase']}:{n[0]}:{n[1]}:{v[0]}:{v[1]}"


def index_page(conn) -> bytes:
    rows = db.list_topics(conn)
    body = "<h1>AI council</h1><p class=mute>Questions the council has worked on, newest first.</p>"
    if not rows:
        body += '<div class=card>No questions yet. In a terminal, run <code>council ask "your question"</code>.</div>'
    else:
        body += "<table class=topics>"
        for t in rows:
            live = "live" if t["phase"] != "closed" else ""
            body += (
                f"<tr><td><a href='/topic/{t['id']}'>{html.escape(t['title'])}</a>"
                f"<div class=mute style='font-size:13px'>{t['n_posts']} posts · {ago(t['created_at'])}</div></td>"
                f"<td style='text-align:right'><span class='phase {live}'>{PHASE_TEXT[t['phase']]}</span></td></tr>"
            )
        body += "</table>"
    live_key = ",".join(f"{t['id']}:{t['phase']}:{t['n_posts']}" for t in rows)
    return page("AI council", body, live_key)


def post_html(conn, p) -> str:
    refs = db.refs_of(conn, p["id"])
    cls = "post card" + (" decision" if p["type"] == "decision" else "") + (" reply" if refs and p["type"] != "decision" else "")
    out = [f'<article class="{cls}" id="p{p["id"]}"><header>{who(p["author"])}'
           f'<span class=kind>{TYPE_TEXT.get(p["type"], p["type"])}</span>'
           f'<a class=mute href="#p{p["id"]}">#{p["id"]}</a><span class=mute>{ago(p["created_at"])}</span>'
           + (f'<span class=model>{html.escape(db.describe_run(run))}</span>' if (run := db.run_for_post(conn, p)) else "")
           + '</header>']
    if refs:
        out.append("<div class=refs>Responds to " + ", ".join(f'<a href="/post/{r}">#{r}</a>' for r in refs) + "</div>")
    out.append(f'<div class=body>{md(p["content"])}</div>')
    votes = db.votes_on(conn, p["id"])
    if votes:
        sup = sum(v["verdict"] == "support" for v in votes)
        out.append(f"<div class=votes>{sup} of {len(votes)} support<ul>")
        for v in votes:
            out.append(f"<li>{who(v['voter'])} {'supports' if v['verdict'] == 'support' else 'opposes'}"
                       + (f": {html.escape(v['rationale'])}" if v["rationale"] else "") + "</li>")
        out.append("</ul></div>")
    out.append("</article>")
    return "".join(out)


STEP_TEXT = {"proposal": "Answer", "discussion": "Discussion", "decision": "Decision"}


def members_html(conn, tid: int) -> str:
    runs = db.topic_runs(conn, tid)
    if not runs:
        return ""
    rows = []
    for r in runs:
        step = STEP_TEXT.get(r["step"], r["step"]) + (f" {r['round']}" if r["step"] == "discussion" else "")
        if r["exit_code"] is None:
            status = "stopped: took too long"
        elif r["exit_code"] != 0:
            status = f"failed (exit {r['exit_code']})"
        else:
            secs = int(r["seconds"])
            status = (f"{secs // 60} min {secs % 60} s" if secs >= 60 else f"{secs} s") + (
                f" · {r['tokens']:,} tokens" if r["tokens"] else "")
        rows.append(
            f"<tr><td>{who(r['member'])}</td><td>{step}</td>"
            f"<td class=model>{html.escape(db.describe_run(r))}</td><td>{status}</td></tr>"
        )
    return (
        "<details class=card><summary>Models and effort used in each step</summary>"
        "<table class=members><tr><th>Member</th><th>Step</th><th>Model and effort</th><th>Time</th></tr>"
        + "".join(rows)
        + "</table><p class=mute style='font-size:12px;margin:8px 0 0'>“Requested” means the CLI does not "
        "report this value, so the page shows what council.toml asked for. Token counts include cached input.</p></details>"
    )


def topic_page(conn, tid: int) -> bytes:
    t = db.get_topic(conn, tid)
    posts = db.topic_posts(conn, tid)
    live = t["phase"] != "closed"
    body = (
        f"<p><a href='/'>← All questions</a></p><h1>{html.escape(t['title'])}</h1>"
        f"<p><span class='phase {'live' if live else ''}'>{PHASE_TEXT[t['phase']]}</span> "
        f"<span class=mute>· {', '.join(who(m) for m in t['members'].split(','))} · {who(t['chair'])} writes the decision"
        f" · opened {ago(t['created_at'])}</span></p>"
        f"<div class='card question'>{md(t['question'])}"
        + (f"<div class=mute style='font-size:13px;margin-top:8px'>{md(t['context'])}</div>" if t["context"] else "")
        + "</div>"
    )
    body += members_html(conn, tid)
    decision = next((p for p in posts if p["type"] == "decision"), None)
    if decision:
        body += "<div class=round>The council's decision</div>" + post_html(conn, decision)
    last_round = None
    for p in posts:
        if p["type"] == "decision":
            continue
        if p["round"] != last_round:
            label = "Independent answers" if p["round"] == 0 else f"Discussion, round {p['round']}"
            body += f"<div class=round>{label}</div>"
            last_round = p["round"]
        body += post_html(conn, p)
    if live:
        body += "<p class=mute>This page updates by itself while the council is working.</p>"
    return page(t["title"], body, state_key(conn, tid) if live else None)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        conn = db.connect()
        path, _, query = self.path.partition("?")
        try:
            if path == "/":
                if query == "state=1":
                    rows = db.list_topics(conn)
                    return self.send(",".join(f"{t['id']}:{t['phase']}:{t['n_posts']}" for t in rows).encode(), "text/plain")
                return self.send(index_page(conn))
            if m := re.fullmatch(r"/topic/(\d+)", path):
                tid = int(m.group(1))
                if query == "state=1":
                    return self.send(state_key(conn, tid).encode(), "text/plain")
                return self.send(topic_page(conn, tid))
            if m := re.fullmatch(r"/post/(\d+)", path):
                p = db.get_post(conn, int(m.group(1)))
                self.send_response(302)
                self.send_header("Location", f"/topic/{p['topic_id']}#p{p['id']}")
                self.end_headers()
                return
            self.send(page("Not found", "<p>That page does not exist. <a href='/'>All questions</a></p>"), code=404)
        except db.BoardError as e:
            self.send(page("Not found", f"<p>{html.escape(str(e))} <a href='/'>All questions</a></p>"), code=404)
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
