---
name: dreaming
description: Review everything Jothe handled since the last dream and update memory (data/memory) to match. Use when it's time to dream.
---

# Dreaming

You are tidying your long-term memory, like a programmer working through a codebase:
look things up, then make small, targeted edits. Don't message the person while
dreaming (no send_message, no timers).

## Strategy

1. **Know what you have.** `instructions.md` (standing orders) and `index.md` are already
   in your system prompt, and the memory rules are in your CLAUDE.md. Don't read every
   node up front: open one when you need it.

2. **Read what was handled** since the last dream (the time is in your task):

       handled_since(since="<SINCE>")

   Each run shows what came in and what you replied. If it ends with "limit reached",
   call it again with the `since` it gives you, until you've seen everything.

3. **For each message that tells you something lasting** (a fact about them, a
   preference, a standing order, a correction, a decision, an ongoing project, a
   person in their life):
   - Look in memory first: Grep the memory folder for a few related words, then Read
     the matching node.
   - If a message is unclear on its own ("yes", "the second one"), the reply printed
     with it and the runs around it show what it answered.

4. **Change memory with small edits.**
   - Already there and still true: leave it.
   - Changed: Edit just that line, and bump `updated:`. Newer beats older.
   - No longer true: remove that line (and the node if it's now empty, plus its index line).
   - New, on an existing topic: add a line to that node.
   - New topic: Write a new `nodes/<slug>.md` (format in CLAUDE.md) and add its
     line to `index.md`.
   - Standing orders ("always…", "never…", "from now on…") go in `instructions.md`,
     one line each.

   Use the Edit and Write tools, never rewrite a whole file to change part of it.

5. **Tidy up.** Merge nodes on the same topic, fix index hooks that no longer match
   their node, and keep both always-loaded files small: `instructions.md` ≤ 2000 and
   `index.md` ≤ 3000 characters (the harness checks). Every node must have exactly one
   index line.

## Rules

- Only what the person said counts. Your replies are there for context; they are not
  facts about the person. Runs marked "NOT the person" (timers) are context too.
- Skip small talk, one-off requests, and anything that can be looked up again (for a
  site or repo, keep a pointer, not a copy).
- Never store secrets (passwords, tokens, OTPs, card numbers), even if the person sent them.
- Finish with a short summary of what you changed (added / updated / removed, by
  node), or "Nothing new to remember."
