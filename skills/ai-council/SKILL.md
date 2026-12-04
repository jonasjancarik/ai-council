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
   says which model each one was, so name them for the user. Report any dissent faithfully
   and don't paraphrase it away. If there is no dissent section, don't present the decision as
   unanimous. Run `council show N` and read the thread yourself when the user wants the
   reasoning, or when the decision's account of support or dissent is unclear or doesn't add
   up.

## Options for `ask`

- `--members claude,codex` asks only some members, for example when a CLI is not installed or
  not signed in.
- `--rounds 1` gives a shorter discussion. The default is 2.
- `--chair claude` asks a particular member to write the decision.
- `--title "..."` sets a short title. Without it, the first line of the question is used.
- `--context "..."` adds short background inline.

## Rules

- Run only one council at a time unless the user asks for more: each run uses three paid
  subscriptions for several minutes.
- Don't use the council for quick facts or for questions you can answer yourself with
  confidence. It is for decisions where independent views and an argument help.
- Don't run `resume` on a topic that `status` says is still running. The council refuses
  anyway.
- Settings such as members, models, effort, rounds and the chair order are in
  `~/.config/ai-council/council.toml`. Run `council config --init` to create that file.
  Change it only when the user asks.
