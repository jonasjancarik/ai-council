"""Thinking effort levels: which ones each member's model supports, and fitting a requested
level to them. The three CLIs use the same names, but not every model offers every level:
Antigravity's Gemini 4 Neon stops at xhigh, Gemini 4 Carbon at high, and Codex adds ultra."""

from __future__ import annotations

import functools
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

LEVELS = ["low", "medium", "high", "xhigh", "max", "ultra"]
CLAUDE_LEVELS = ["low", "medium", "high", "xhigh", "max"]
# Levels every model of every CLI accepts; only the others need checking.
SAFE = {"low", "medium", "high"}
AGY_SUFFIX = re.compile(r"-(low|medium|high|xhigh|max|ultra)$")
AGY_REFUSAL = re.compile(r'has no "([\w-]+)" effort \(available: ([^)]*)\)')


def _run(cmd: list[str]) -> str | None:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout if out.returncode == 0 else None


@functools.cache
def _codex_catalog() -> dict[str, list[str]]:
    text = _run(["codex", "debug", "models"])
    try:
        models = json.loads(text or "")["models"]
    except (ValueError, KeyError, TypeError):
        return {}
    return {m["slug"]: [lv["effort"] for lv in m.get("supported_reasoning_levels") or []] for m in models}


def _codex_default_model() -> str:
    path = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"
    try:
        return tomllib.loads(path.read_text()).get("model", "")
    except (OSError, ValueError):
        return ""


@functools.cache
def _agy_catalog() -> tuple[list[str], dict[str, list[str]]]:
    """(model families in the order agy lists them, {family: levels})."""
    families: dict[str, list[str]] = {}
    for line in (_run(["agy", "models"]) or "").splitlines():
        model_id = line.split("\t")[0].strip()
        if m := AGY_SUFFIX.search(model_id):
            families.setdefault(model_id[: m.start()], []).append(m.group(1))
    return list(families), families


def default_model(cli: str) -> str:
    """The model a CLI uses when none is named, where that can be found out."""
    if cli == "codex":
        return _codex_default_model()
    if cli == "agy":
        order, _ = _agy_catalog()
        return order[0] if order else ""
    return ""


def _in_order(levels: list[str]) -> list[str]:
    return sorted(levels, key=lambda lv: LEVELS.index(lv) if lv in LEVELS else len(LEVELS))


def supported(cli: str, model: str) -> list[str] | None:
    """The effort levels this CLI offers for this model (empty model: the CLI's default), or
    None when that can't be found out, in which case the level is passed on unchecked."""
    if cli == "claude":
        return CLAUDE_LEVELS
    if cli == "codex":
        levels = _codex_catalog().get(model or _codex_default_model())
        return _in_order(levels) if levels else None
    if cli == "agy":
        if AGY_SUFFIX.search(model):
            return None  # the model ID fixes the level, so --effort isn't passed at all
        # agy doesn't say which model is its default; it is the first family it lists.
        levels = _agy_catalog()[1].get(model or default_model("agy"))
        return _in_order(levels) if levels else None
    return None


def nearest(wanted: str, available: list[str]) -> str:
    """The highest available level that isn't above the one wanted, else the lowest available."""
    rank = {lv: i for i, lv in enumerate(LEVELS)}
    ranked = sorted((lv for lv in available if lv in rank), key=rank.get)
    if not ranked:
        return wanted
    below = [lv for lv in ranked if rank[lv] <= rank.get(wanted, len(LEVELS))]
    return below[-1] if below else ranked[0]


def fit(members: dict, efforts: dict[str, str], explicit: set[str]) -> tuple[dict[str, str], list[str]]:
    """Check the effort each member will run at against what its model offers.

    members: {name: Member} with the models for this question already applied.
    efforts: {name: level} chosen for this question; members not in it use their own setting.
    explicit: members whose level was named for them alone ("agy=max"); an unsupported level for
    one of those is refused. Any other unsupported level is lowered to the nearest one the
    model has. Returns the efforts to save for the question and notes on what was changed."""
    out = dict(efforts)
    notes = []
    for name, member in members.items():
        level = efforts.get(name) or member.effort
        if not level or level in SAFE:
            continue
        available = supported(member.cli, member.model)
        if available is None or level in available:
            continue
        model = member.model or default_model(member.cli) or f"{member.cli}'s default model"
        if name in explicit:
            raise SystemExit(f"{name} can't think at '{level}' effort with {model}. "
                             f"Levels it offers: {', '.join(available)}.")
        out[name] = nearest(level, available)
        notes.append(f"{name} runs at {out[name]} effort: {model} has no '{level}' "
                     f"(levels: {', '.join(available)})")
    return out, notes


def agy_refusal(log_text: str) -> tuple[str, list[str]] | None:
    """If agy refused to start because its model lacks the effort level, (level, available)."""
    m = AGY_REFUSAL.search(log_text)
    if not m:
        return None
    return m.group(1), [lv.strip() for lv in m.group(2).split(",") if lv.strip()]
