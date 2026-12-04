---
name: ai-council
description: Put a question to an AI council, where Claude Code, Codex and Antigravity (Gemini) each answer on their own, debate the answers on a shared board and agree on a decision with recorded dissent. Use when the user asks to consult the council, wants several models' opinions or a second opinion, or faces a contested design, architecture or strategy decision worth 5 to 20 minutes of deliberation. Also use to look up what the council decided before.
---

# AI council

The council is three agent CLIs: `claude`, `codex` and `agy`. Each one answers the question
on its own first, so they can't copy each other. They then argue in sealed rounds on a shared,
anonymous board, and one member writes the decision, keeping any disagreement as dissent. The
members can read the project folder and the web, but they can't change anything.

## How to run it

Use `council` if it is on the PATH. If it isn't, run it straight from GitHub with uv:

```bash
uvx --from git+https://github.com/jonasjancarik/ai-council council <command>
```

Every machine has one board, `~/.local/share/ai-council`, whichever folder you run from. The
members can search earlier topics, and so can you with `council search`.

The council runs the `claude`, `codex` and `agy` CLIs, which reach the network and write to the
home folder. If your shell runs in a sandbox, run the council commands outside it.

## Asking a question

1. **Check whether it has been answered already:** `council search "a few keywords"`.
   `council show N --decision` prints an earlier decision.
2. **Write the question so it stands on its own.** The members see the question, any context
   you give them and the files in the working folder. They see nothing of this conversation.
   Say what is being decided, the constraints, the options already considered and what a good
   answer looks like. Put longer background in a file and pass it with `--context-file`.
3. **Start it in the background:**
   ```bash
   council ask "QUESTION" --cwd /path/to/project --context-file /tmp/council-context.md --background
   ```
   This prints the topic number and returns at once. A run usually takes 5 to 20 minutes.
   Tell the user the topic number, and that they can watch it with `council web`
   (http://localhost:8765) if they want to.
4. **Wait for the decision:**
   ```bash
   council wait N --timeout 9
   ```
   This prints the question and the decision once it exists. If you can run commands in the
   background, run `wait` without `--timeout` that way. Otherwise repeat the command with
   `--timeout` while it exits with code 2, which means "not decided yet". Exit code 1 means the
   run stopped before a decision: `council status N` says why, and
   `council resume N --background` continues it.
5. **Report back.** Give the decision and how strongly the members supported it, as the chair
   describes it. The members appear as Member A, B and C; "Who the members were" at the end
   says which model each one was, so name them for the user. It also marks any member that
   took no part or missed steps, for example because it hit the time limit: tell the user the
   decision was reached without that member. Report any dissent faithfully
   and don't paraphrase it away. If there is no dissent section, don't present the decision as
   unanimous. Run `council show N` and read the thread yourself when the user wants the
   reasoning, or when the decision's account of support or dissent is unclear or doesn't add
   up.

## Options for `ask`

- `--members claude,codex` asks only some members, for example when a CLI is not installed or
  not signed in.
- `--rounds 1` gives a shorter discussion. The default is 2.
- `--chair claude` asks a particular member to write the decision.
- `--model` and `--effort` choose models and thinking effort for this question only (see below).
- `--timeout MINUTES` sets how long each member may take on each step of this question. By
  default a step may take 15 minutes at high effort, 30 at xhigh and 45 at max. Raise it for
  questions that need a lot of reading. `council resume N --timeout MINUTES` changes it for a
  question that stopped.
- `--title "..."` sets a short title. Without it, the first line of the question is used.
- `--context "..."` adds short background inline.

## Choosing models and effort

When the user asks for particular models or effort, pass them to `ask`. They apply to that
question only, including when it is resumed later:

```bash
council ask "..." --model claude=sonnet,codex=gpt-6-sol --effort medium --background
council ask "..." --effort codex=xhigh,claude=low --background
```

A bare value such as `--effort medium` applies to every member, and `member=value` sets one
member. Leave out what the user didn't ask for: by default each CLI uses its own default model at
`high` effort.

The CLIs use the same level names, but not every model offers every level:

| Member | Levels |
|---|---|
| claude | `low`, `medium`, `high`, `xhigh`, `max` |
| codex | `low` to `max`, plus `ultra` on most models (`codex debug models` lists each model's `supported_reasoning_levels`) |
| agy | Gemini 4 Neon (the default) and Hydrogen: `low` to `xhigh`. Gemini 4 Carbon and the Claude models: `low` to `high` |

A level meant for everyone, such as `--effort max`, is lowered for any member whose model lacks
it (Antigravity would run at `xhigh`), and the council says so when the question opens. A level
named for one member that its model lacks, such as `--effort agy=max`, is refused before the
question starts, with the levels that model offers. Higher levels get more time: a step may take
twice as long at `xhigh`, three times at `max` and four times at `ultra`.

Each CLI has its own model names, so look them up instead of guessing:

- **claude:** an alias such as `opus`, `sonnet` or `haiku` for the latest model of that kind,
  or a full ID such as `claude-opus-5-5`.
- **codex:** a model slug, as `codex debug models` lists them (`"slug":"gpt-6.1-sol"`);
  only those with `"visibility":"list"` are meant to be chosen.
- **agy:** an ID from the first column of `agy models`. It runs Gemini and also some Claude
  models. IDs such as `gemini-4-neon-high` already include the effort, so `--effort` doesn't
  apply to them; to choose the effort separately, drop the suffix (`gemini-4-neon`).

The models each member actually ran with are listed at the end of the decision, so check there
that the choice took effect.

Change `~/.config/ai-council/council.toml` instead only when the user wants a lasting change for
every future question. Run `council config --init` first if the file doesn't exist.

## Rules

- Run only one council at a time unless the user asks for more: each run uses three paid
  subscriptions for several minutes.
- Don't use the council for quick facts or for questions you can answer yourself with
  confidence. It is for decisions where independent views and an argument help.
- Don't run `resume` on a topic that `status` says is still running. The council refuses
  anyway.
- Lasting settings such as members, models, effort, rounds and the chair order are in
  `~/.config/ai-council/council.toml`. Change that file only when the user asks for a lasting
  change; for one question, use `--model` and `--effort`.
