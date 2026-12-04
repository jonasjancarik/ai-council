"""Orchestrator: runs a topic through its phases by waking each member's CLI when there is
something for it to do. Members never talk to each other directly, only through the board."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path

from . import db
from . import efforts as levels

DEFAULT_CONFIG = Path(__file__).with_name("council.toml")


def config_path() -> Path:
    """Your own settings file; the built-in council.toml fills in whatever it leaves out."""
    if path := os.environ.get("COUNCIL_CONFIG"):
        return Path(path).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "ai-council" / "council.toml"


def server_command() -> str:
    """The board server from the same install as this process, so a council started through
    uvx, uv tool or the repo's .venv gives its members the matching server."""
    here = Path(sys.executable).parent / "council-mcp"
    return str(here) if here.exists() else (shutil.which("council-mcp") or str(here))

# Who writes the decision, in order of preference: the next one takes over when the one
# before is not on the topic or fails to record a decision.
DEFAULT_CHAIR_ORDER = ["agy", "claude", "codex"]

AGY_EFFORT_SUFFIX = re.compile(r"-(low|medium|high|xhigh|max)$")

READONLY_CLAUDE_TOOLS = ["mcp__council__*", "Read", "Grep", "Glob", "WebSearch", "WebFetch"]


@dataclass
class Member:
    name: str
    cli: str
    model: str = ""
    effort: str = ""


def load_config(path: Path | None = None) -> dict:
    cfg = tomllib.loads(DEFAULT_CONFIG.read_text()) if DEFAULT_CONFIG.exists() else {}
    path = config_path() if path is None else path
    if path.exists():
        cfg |= tomllib.loads(path.read_text())
    cfg.setdefault("rounds", 2)
    cfg.setdefault("chair", DEFAULT_CHAIR_ORDER)
    cfg.setdefault("blind", True)
    cfg.setdefault("timeout_minutes", 15)
    members = cfg.get("members") or {
        "claude": {"cli": "claude"},
        "codex": {"cli": "codex"},
        "agy": {"cli": "agy"},
    }
    cfg["members"] = {
        n: Member(n, m.get("cli", n), m.get("model", ""), m.get("effort", "")) for n, m in members.items()
    }
    return cfg


def split_choices(text: str | None, names: list[str], what: str) -> tuple[str | None, dict[str, str]]:
    """Read a per-question choice such as 'claude=sonnet,agy=gemini-4-neon-high' or 'medium'.
    Returns (a bare value meant for every member, or None; {member: value} named one by one)."""
    bare, named = None, {}
    for part in (p.strip() for p in (text or "").split(",")):
        if not part:
            continue
        name, sep, value = part.partition("=")
        if not sep:
            bare = part
            continue
        name, value = name.strip(), value.strip()
        if name not in names:
            raise SystemExit(f"--{what} names '{name}', who is not on this question "
                             f"(members: {', '.join(names)}).")
        named[name] = value
    return bare, named


def parse_choices(text: str | None, names: list[str], what: str) -> dict[str, str]:
    """A per-question choice as {member: value}, a bare value applying to every member."""
    bare, named = split_choices(text, names, what)
    return ({n: bare for n in names} if bare else {}) | named


def member_settings(models: dict[str, str], efforts: dict[str, str]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for key, chosen in (("model", models), ("effort", efforts)):
        for name, value in chosen.items():
            out.setdefault(name, {})[key] = value
    return out


def with_topic_settings(cfg: dict, topic) -> dict:
    """The configuration with the models, efforts and time limit chosen for this topic applied."""
    chosen = json.loads(topic["member_settings"] or "{}")
    members = dict(cfg["members"])
    for name, values in chosen.items():
        if name in members:
            members[name] = replace(members[name], **values)
    return cfg | {"members": members, "topic_timeout": topic["timeout_minutes"]}


def save_member_setting(tid: int, member: str, key: str, value: str):
    conn = db.connect()
    chosen = json.loads(db.get_topic(conn, tid)["member_settings"] or "{}")
    chosen.setdefault(member, {})[key] = value
    conn.execute("UPDATE topics SET member_settings=? WHERE id=?", (json.dumps(chosen), tid))


# Thinking harder takes longer: timeout_minutes is the limit at high effort or below.
EFFORT_TIME = {"xhigh": 2, "max": 3, "ultra": 4}


def step_limit(cfg: dict, member: Member) -> float:
    """Minutes one member may work on one step before it is stopped."""
    if cfg.get("topic_timeout"):
        return float(cfg["topic_timeout"])
    return float(cfg["timeout_minutes"]) * EFFORT_TIME.get(member.effort, 1)


def log(msg: str):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------- launching one member ----------

def server_args(member: Member, blind: bool) -> list[str]:
    args = ["--agent", member.name, "--db", str(db.db_path())]
    return args if blind else args + ["--no-blind"]


def ensure_agy_registered(member: Member, blind: bool):
    """agy only reads MCP servers from its own config, so register (or update) the board there."""
    cmd = ["agy", "mcp", "add", "council", server_command(), *server_args(member, blind)]
    subprocess.run(cmd, check=True, capture_output=True, text=True)


def build_command(member: Member, prompt: str, workdir: Path, blind: bool, agy_log: Path) -> list[str]:
    srv = [server_command(), *server_args(member, blind)]
    if member.cli == "claude":
        mcp = {"mcpServers": {"council": {"command": srv[0], "args": srv[1:]}}}
        cmd = [
            "claude", "-p", prompt,
            "--mcp-config", json.dumps(mcp), "--strict-mcp-config",
            "--allowedTools", *READONLY_CLAUDE_TOOLS,
            "--disallowedTools", "Bash", "Edit", "Write", "NotebookEdit",
            "--permission-prompts", "none",
            # stream-json reports the model actually used (and any fallback model).
            "--output-format", "stream-json", "--verbose",
        ]
        if member.model:
            cmd += ["--model", member.model]
        if member.effort:
            cmd += ["--effort", member.effort]
        return cmd
    if member.cli == "codex":
        cmd = [
            "codex", "exec", "--skip-git-repo-check", "--sandbox", "read-only", "-C", str(workdir),
            "-c", f"mcp_servers.council.command={json.dumps(srv[0])}",
            "-c", f"mcp_servers.council.args={json.dumps(srv[1:])}",
            "-c", 'mcp_servers.council.default_tools_approval_mode="approve"',
        ]
        if member.model:
            cmd += ["-m", member.model]
        if member.effort:
            cmd += ["-c", f"model_reasoning_effort={json.dumps(member.effort)}"]
        return cmd + [prompt]
    if member.cli == "agy":
        settings = {"permissions": {"allow": ["mcp(council/*)", "read_file(*)"]}}
        # The model label agy really used is only written to its log.
        cmd = ["agy", "-p", prompt, "--settings", json.dumps(settings), "--sandbox",
               "--log-file", str(agy_log)]
        if member.model:
            cmd += ["--model", member.model]
        # IDs from `agy models` such as gemini-4-neon-low already carry the effort, and agy
        # refuses a separate --effort with them; base names such as gemini-4-neon take one.
        if member.effort and not AGY_EFFORT_SUFFIX.search(member.model):
            cmd += ["--effort", member.effort]
        return cmd
    raise ValueError(f"Member '{member.name}' uses an unknown CLI '{member.cli}' (claude, codex or agy).")


def reported_model(member: Member, logfile: Path, agy_log: Path) -> tuple[str, str, int | None]:
    """What the CLI says it actually ran: (model, effort, tokens). Empty when it does not say."""
    text = logfile.read_text(errors="replace") if logfile.exists() else ""
    model = effort = ""
    tokens = None
    if member.cli == "claude":
        main, models = "", []
        for line in text.splitlines():
            if not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("type") == "system" and ev.get("subtype") == "init":
                main = main or ev.get("model", "")
            elif ev.get("type") == "result":
                usage = ev.get("modelUsage") or {}
                models += list(usage)
                tokens = sum(u.get("inputTokens", 0) + u.get("outputTokens", 0)
                             + u.get("cacheReadInputTokens", 0) + u.get("cacheCreationInputTokens", 0)
                             for u in usage.values()) or None
        # Claude Code also uses a small model for side jobs such as summarising fetched pages.
        helpers = [m for m in dict.fromkeys(models) if m and m != main]
        model = (main or (helpers.pop(0) if helpers else "")) + "".join(f" + {h} (helper)" for h in helpers)
    elif member.cli == "codex":
        if m := re.search(r"^model: (.+)$", text, re.M):
            model = m.group(1).strip()
        if m := re.search(r"^reasoning effort: (.+)$", text, re.M):
            effort = m.group(1).strip()
        if m := re.search(r"^tokens used\s*\n([\d,]+)", text, re.M):
            tokens = int(m.group(1).replace(",", ""))
    elif member.cli == "agy":
        log_text = agy_log.read_text(errors="replace") if agy_log.exists() else ""
        labels = re.findall(r'selected model override to backend: label="([^"]+)"', log_text)
        if labels:
            model = labels[-1]
            if m := re.search(r"\(([^)]+)\)\s*$", model):
                effort = m.group(1).lower()
    return model, effort, tokens


async def wake(member: Member, prompt: str, workdir: Path, logfile: Path, cfg: dict,
               tid: int, step: str, round_: int) -> bool:
    agy_log = logfile.with_suffix(".agy.log")
    cmd = build_command(member, prompt, workdir, cfg["blind"], agy_log)
    logfile.parent.mkdir(parents=True, exist_ok=True)
    started = time.time()
    exit_code = None
    set_working(tid, member.name, {"step": step, "round": round_, "since": started})
    with logfile.open("w") as out:
        out.write("$ " + " ".join(cmd[:3]) + " …\n\n" + prompt + "\n\n---\n")
        out.flush()
        proc = await asyncio.create_subprocess_exec(
            *cmd, cwd=workdir, stdout=out, stderr=asyncio.subprocess.STDOUT, stdin=asyncio.subprocess.DEVNULL
        )
        try:
            await asyncio.wait_for(proc.wait(), timeout=step_limit(cfg, member) * 60)
            exit_code = proc.returncode
        except TimeoutError:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=10)
            except TimeoutError:
                proc.kill()
    set_working(tid, member.name, None)
    if exit_code not in (0, None) and member.cli == "agy" and member.effort:
        # agy refuses at once when its model lacks the level; run again at the nearest one
        # it offers, and keep that level for the rest of the question.
        refusal = levels.agy_refusal(logfile.read_text(errors="replace"))
        if refusal and (lower := levels.nearest(member.effort, refusal[1])) != member.effort:
            log(f"  {member.name}: its model has no '{member.effort}' effort, so it runs at {lower}")
            save_member_setting(tid, member.name, "effort", lower)
            cfg["members"] = cfg["members"] | {member.name: replace(member, effort=lower)}
            return await wake(replace(member, effort=lower), prompt, workdir, logfile, cfg, tid, step, round_)
    secs = time.time() - started
    model, effort, tokens = reported_model(member, logfile, agy_log)
    db.record_run(
        db.connect(), tid, member.name, step, round_, member.cli,
        model or member.model, model != "",
        effort or member.effort, effort != "",
        started, secs, exit_code, tokens, str(logfile.relative_to(db.data_dir())),
    )
    what = f"{model or member.model or 'default model'}, {effort or member.effort or 'default'} effort"
    if exit_code is None:
        log(f"  {member.name} ({what}): stopped at the {step_limit(cfg, member):g}-minute limit")
        return False
    if exit_code != 0:
        log(f"  {member.name} ({what}): exited with code {exit_code} after {int(secs)}s (see {logfile})")
        return False
    log(f"  {member.name} ({what}): done in {int(secs)}s")
    return True


# ---------- prompts ----------

def preamble(member: Member, n: int) -> str:
    return (
        f"You are a member of an AI council with {n} members. The other members are different AI "
        "models working in separate sessions. You reach each other only through the council board, "
        "which you use with the council MCP tools (read_topic, read_post, search, publish, vote, "
        "resolve, list_topics). Posts are anonymous: members appear as 'Member A', 'Member B' and so on.\n"
        "Work read-only: you may read files in the working directory and look things up on the web, "
        "but do not change anything. Think for yourself and agree only when the evidence supports it. "
        "Your final reply in this session is not read by anyone; only what you put on the board counts.\n\n"
    )


def prompt_independent(member, n, tid):
    return preamble(member, n) + (
        f"Topic #{tid} is collecting independent answers.\n"
        f"1. Call read_topic({tid}) to read the question.\n"
        "2. Call search with a few keywords to find earlier council findings on related questions.\n"
        "3. Investigate as much as the question deserves.\n"
        f"4. Publish exactly one post of type 'proposal' to topic {tid}: your answer first, then your "
        "reasoning, the assumptions it rests on, what evidence would change your mind, and your "
        "confidence. If you build on earlier posts, list their numbers in references.\n"
        "Then stop."
    )


def prompt_discussion(member, n, tid, rnd, rounds):
    last = (
        " This is the last round: if your position has changed, publish a 'revision' that states "
        "your current answer and cites what changed your mind."
        if rnd == rounds
        else ""
    )
    return preamble(member, n) + (
        f"Topic #{tid} is in discussion, round {rnd} of {rounds}.{last}\n"
        f"1. Call read_topic({tid}, only_unread=true) to see what the other members posted in earlier "
        "rounds that you have not read yet. Read the whole topic or single posts if you need more "
        "context. Posts the others write during this round reach you in the next round, and their "
        "votes are shown only after the discussion.\n"
        "2. Respond only where you add something: an 'objection' to a specific claim, 'evidence', a "
        "'question', an 'answer' to a question about your posts, or a 'revision' of your position. "
        "Cite the posts you respond to in references. One point per post.\n"
        "3. Vote support or oppose, with a one-sentence rationale, on the other members' proposals "
        "and on any post you have checked.\n"
        "4. If you have nothing new to add, publish nothing. Do not post summaries or agreement.\n"
        "Then stop."
    )


def prompt_decision(member, n, tid):
    return preamble(member, n) + (
        f"You chair topic #{tid}, and the discussion is over.\n"
        f"1. Call read_topic({tid}) to read the whole thread, including votes.\n"
        f"2. Call resolve({tid}, decision, references, dissent).\n"
        "Write the decision for the person who asked: lead with the answer, then the reasoning, "
        "where the members agreed, and how strong the support was. Cite the posts it rests on in "
        "references. Put disagreement that was not settled in dissent, naming members by their "
        "labels; do not invent consensus. Do not favour your own proposal over better-supported ones.\n"
        "Then stop."
    )


# ---------- phases ----------

def chair_order(cfg, names: list[str], tid: int, first: str | None = None) -> list[str]:
    """The topic's members in the order they should try to write the decision."""
    pref = cfg["chair"]
    if pref == "rotate":
        k = (tid - 1) % len(names)
        order = names[k:] + names[:k]
    else:
        pref = [pref] if isinstance(pref, str) else list(pref)
        unknown = [p for p in pref if p not in cfg["members"]]
        if unknown:
            raise SystemExit(f"The chair setting names unknown member(s): {', '.join(unknown)}.")
        # Members the setting leaves out come last, in the order they sit on the council.
        order = [p for p in pref if p in names] + [n for n in names if n not in pref]
    if first in names:
        order = [first] + [n for n in order if n != first]
    return order


def check_clis(members: list[Member]):
    missing = [m.cli for m in members if not shutil.which(m.cli)]
    if missing:
        raise SystemExit(f"These CLIs are not installed: {', '.join(missing)}")
    if not Path(server_command()).exists():
        raise SystemExit("The board server (council-mcp) is missing from this install. Reinstall ai-council.")


async def run_topic(tid: int, cfg: dict, workdir: Path, rounds: int | None = None):
    claim(tid)
    try:
        await _run_topic(tid, cfg, workdir, rounds)
    finally:
        release(tid)


async def _run_topic(tid: int, cfg: dict, workdir: Path, rounds: int | None = None):
    conn = db.connect()
    topic = db.get_topic(conn, tid)
    cfg = with_topic_settings(cfg, topic)
    members = [cfg["members"][n] for n in topic["members"].split(",") if n]
    check_clis(members)
    for m in members:
        if m.cli == "agy":
            ensure_agy_registered(m, cfg["blind"])
    rounds = cfg["rounds"] if rounds is None else rounds
    n = len(members)
    runs = db.runs_dir() / f"topic-{tid}"

    if topic["phase"] == "independent":
        todo = [
            m for m in members
            if not conn.execute(
                "SELECT 1 FROM posts WHERE topic_id=? AND author=? AND type='proposal'", (tid, m.name)
            ).fetchone()
        ]
        log(f"Topic #{tid}: collecting independent answers from {', '.join(m.name for m in todo)}")
        await asyncio.gather(*(
            wake(m, prompt_independent(m, n, tid), workdir, runs / f"0-proposal-{m.name}.log", cfg,
                 tid, "proposal", 0)
            for m in todo
        ))
        authors = {r[0] for r in conn.execute(
            "SELECT author FROM posts WHERE topic_id=? AND type='proposal'", (tid,))}
        absent = [m.name for m in members if m.name not in authors]
        if absent:
            log(f"  no proposal from: {', '.join(absent)}")
        if len(authors) < 2:
            raise SystemExit(f"Topic #{tid}: fewer than two members answered; stopping. Logs: {runs}")
        db.set_phase(conn, tid, "discussion")

    topic = db.get_topic(conn, tid)
    if topic["phase"] == "discussion":
        # A resumed topic restarts the round it stopped in; members who finished that round
        # have nothing unread and are not woken again.
        for rnd in range(max(1, topic["current_round"]), rounds + 1):
            # The round starts on the board before anyone is woken, so every post written
            # during it is stamped with it and stays hidden from the others until the next round.
            db.set_round(conn, tid, rnd)
            active = [m for m in members if db.unseen_count(conn, tid, m.name) > 0]
            if not active:
                log(f"Round {rnd}: nothing new for anyone to read; ending the discussion")
                break
            log(f"Round {rnd}/{rounds}: waking {', '.join(m.name for m in active)}")
            await asyncio.gather(*(
                wake(m, prompt_discussion(m, n, tid, rnd, rounds), workdir,
                     runs / f"{rnd}-discussion-{m.name}.log", cfg, tid, "discussion", rnd)
                for m in active
            ))
            new = conn.execute(
                "SELECT COUNT(*) FROM posts WHERE topic_id=? AND round=?", (tid, rnd)
            ).fetchone()[0]
            log(f"  {new} new post(s)")
            if new == 0:
                break
        db.set_phase(conn, tid, "decision")

    topic = db.get_topic(conn, tid)
    if topic["phase"] == "decision":
        order = chair_order(cfg, [m.name for m in members], tid, first=topic["chair"])
        # A member that posted nothing has probably been timing out or failing all along;
        # let one that took part write the decision, and keep the silent one as a last resort.
        posted = {r[0] for r in conn.execute(
            "SELECT DISTINCT author FROM posts WHERE topic_id=? AND type!='decision'", (tid,))}
        silent = [n for n in order if n not in posted]
        if silent and len(silent) < len(order):
            order = [n for n in order if n in posted] + silent
            log(f"  {', '.join(silent)} posted nothing, so {order[0]} writes the decision")
        for attempt, name in enumerate(order, 1):
            chair = cfg["members"][name]
            if name != db.get_topic(conn, tid)["chair"]:
                log(f"  {name} takes over as chair")
                conn.execute("UPDATE topics SET chair=? WHERE id=?", (name, tid))
            log(f"Decision: {name} is writing it")
            await wake(chair, prompt_decision(chair, n, tid), workdir,
                       runs / f"decision-{attempt}-{name}.log", cfg, tid, "decision", 0)
            if db.get_topic(conn, tid)["phase"] == "closed":
                break
            log(f"  {name} did not record a decision")
        else:
            raise SystemExit(f"Topic #{tid}: no member recorded a decision. Logs: {runs}")
    log(f"Topic #{tid} is decided.")


def open_topic(question: str, title: str = "", context: str = "", workdir: Path | None = None,
               members: list[str] | None = None, chair: str | None = None,
               models: str | None = None, efforts: str | None = None,
               timeout: float | None = None) -> tuple[int, dict, Path]:
    cfg = load_config()
    if chair:
        # The named chair goes first; the configured order still covers for it.
        rest = cfg["chair"] if isinstance(cfg["chair"], list) else []
        cfg["chair"] = [chair] + [c for c in rest if c != chair]
    names = members or list(cfg["members"])
    unknown = [m for m in names if m not in cfg["members"]]
    if unknown:
        raise SystemExit(f"Unknown member(s): {', '.join(unknown)}. Members are set in council.toml "
                         f"(yours: {config_path()}).")
    check_clis([cfg["members"][n] for n in names])
    models = parse_choices(models, names, "model")
    bare, named = split_choices(efforts, names, "effort")
    chosen_efforts = ({n: bare for n in names} if bare else {}) | named
    # Not every model offers every level: refuse a level named for one member that its model
    # lacks, and lower a level meant for everyone to the nearest one each model has.
    with_models = {n: replace(cfg["members"][n], model=models.get(n, cfg["members"][n].model)) for n in names}
    chosen_efforts, notes = levels.fit(with_models, chosen_efforts, set(named))
    for note in notes:
        log(note)
    chosen = member_settings(models, chosen_efforts)
    workdir = (workdir or Path.cwd()).resolve()
    context = f"Working directory: {workdir}" + (f"\n\n{context.strip()}" if context.strip() else "")
    conn = db.connect()
    title = title or (question.strip().splitlines()[0][:90])
    tid = db.create_topic(conn, title, question.strip(), names, "", context)
    conn.execute("UPDATE topics SET chair=?, member_settings=?, timeout_minutes=? WHERE id=?",
                 (chair_order(cfg, names, tid)[0], json.dumps(chosen) if chosen else "", timeout, tid))
    log(f"Opened topic #{tid}: {title}")
    return tid, cfg, workdir


def ask(question: str, title: str = "", context: str = "", workdir: Path | None = None,
        members: list[str] | None = None, chair: str | None = None, rounds: int | None = None,
        models: str | None = None, efforts: str | None = None, timeout: float | None = None) -> int:
    tid, cfg, workdir = open_topic(question, title, context, workdir, members, chair, models, efforts, timeout)
    asyncio.run(run_topic(tid, cfg, workdir, rounds))
    return tid


def ask_in_background(question: str, title: str = "", context: str = "", workdir: Path | None = None,
                      members: list[str] | None = None, chair: str | None = None,
                      rounds: int | None = None, models: str | None = None,
                      efforts: str | None = None, timeout: float | None = None) -> tuple[int, Path]:
    tid, _, workdir = open_topic(question, title, context, workdir, members, chair, models, efforts, timeout)
    return tid, start_in_background(tid, workdir, rounds)


def start_in_background(tid: int, workdir: Path, rounds: int | None = None) -> Path:
    """Run the topic in a separate process that keeps going after this command returns.
    Follow it with `council status N` or `council wait N`. Returns the progress log."""
    if pid := running_pid(tid):
        raise SystemExit(f"Topic #{tid} is already running (process {pid}). Follow it with: council wait {tid}")
    out = orchestrator_log(tid)
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-m", "council.cli", "resume", str(tid), "--cwd", str(workdir)]
    if rounds is not None:
        cmd += ["--rounds", str(rounds)]
    with out.open("a") as f:
        proc = subprocess.Popen(cmd, cwd=workdir, stdin=subprocess.DEVNULL, stdout=f,
                                stderr=subprocess.STDOUT, start_new_session=True)
    # Claim the topic now, so `status` and `wait` see it running before the child starts.
    lock_file(tid).write_text(str(proc.pid))
    return out


def set_timeout(tid: int, timeout: float | None):
    """Change the time limit of a question that is not running, before resuming it."""
    if timeout is not None:
        conn = db.connect()
        db.get_topic(conn, tid)
        conn.execute("UPDATE topics SET timeout_minutes=? WHERE id=?", (timeout, tid))


def resume(tid: int, workdir: Path | None = None, rounds: int | None = None):
    cfg = load_config()
    asyncio.run(run_topic(tid, cfg, (workdir or Path.cwd()).resolve(), rounds))


# ---------- is a topic still being worked on? ----------

def working_file(tid: int) -> Path:
    return db.runs_dir() / f"topic-{tid}" / "working.json"


def set_working(tid: int, member: str, what: dict | None):
    """Record which members are working on the topic right now, for the web view."""
    path = working_file(tid)
    try:
        now = json.loads(path.read_text())
    except (OSError, ValueError):
        now = {}
    if what is None:
        now.pop(member, None)
    else:
        now[member] = what
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(now))
    tmp.replace(path)


def working(tid: int) -> dict:
    """Members working on the topic now: {name: {step, round, since}}. Empty when no run is going."""
    if not running_pid(tid):
        return {}
    try:
        return json.loads(working_file(tid).read_text())
    except (OSError, ValueError):
        return {}


def lock_file(tid: int) -> Path:
    return db.runs_dir() / f"topic-{tid}" / "running.pid"


def orchestrator_log(tid: int) -> Path:
    return db.runs_dir() / f"topic-{tid}" / "council.log"


def running_pid(tid: int) -> int | None:
    """The process working on the topic, or None if nothing is."""
    try:
        pid = int(lock_file(tid).read_text().strip())
        os.kill(pid, 0)
    except (OSError, ValueError):
        return None
    return pid


def claim(tid: int):
    pid = running_pid(tid)
    if pid and pid != os.getpid():
        raise SystemExit(f"Topic #{tid} is already being run (process {pid}). "
                         f"Follow it with: council wait {tid}")
    lock_file(tid).parent.mkdir(parents=True, exist_ok=True)
    lock_file(tid).write_text(str(os.getpid()))


def release(tid: int):
    if running_pid(tid) in (None, os.getpid()):
        lock_file(tid).unlink(missing_ok=True)
        working_file(tid).unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit("Use the `council` command.")
