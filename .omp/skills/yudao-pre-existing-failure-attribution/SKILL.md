---
name: yudao-pre-existing-failure-attribution
description: Prove a yudao test failure is pre-existing so a DELIVERY comment can report it honestly without fixing out-of-scope code
---

# Attributing a pre-existing test failure (yudao)

Use when a test fails while delivering a ticket, the failure looks unrelated to the change, and AGENTS.md forbids fixing out-of-scope code or masking the failure.

## Steps

1. Reproduce on the ticket branch, in isolation, foreground, single process:
   `cd C:/project/yudao-worktrees/issue-<n> && uv run python -m pytest harness/tests/<file>::<test>` (repeat 3 times; long pytest batches get auto-backgrounded by the shell tool — give `timeout` room, then `wait`).
2. Reproduce at the merge base, where the ticket's code cannot exist:
   - `git -C "C:/project/yudao" merge-base --short main HEAD`
   - `git -C "C:/project/yudao" worktree add C:/project/yudao-worktrees/tmp-<n>-base <merge-base>`
   - `uv sync --frozen` inside it, run the same test.
3. Reproduce in the main worktree (`C:/project/yudao`, on `main`).
4. Show the failing file is untouched: `git diff main...HEAD --name-only` must not contain it.
5. Capture the mechanism, not just the verdict: read the run's event log offline with `LoopSystem(data_dir, resume_on_startup=False)` and locate the last event written (e.g. `tool_started` with no completion). Keep probes and data in the git-ignored `.tmp/`.
6. Write the three evidence groups plus mechanism into the DELIVERY comment and the journal; do not change the code.

## Cleanup

`git -C "C:/project/yudao" worktree remove --force "C:/project/yudao-worktrees/tmp-<n>-base"` — `uv run` leaves an untracked `.venv`, so `--force` is required. Verify with `git -C "C:/project/yudao" worktree list`.

## Gotchas

- `git -C` paths need `C:/...`; msys-style `/c/...` failed against the main repo.
- `resume_on_startup=True` triggers ticket #16 auto-continue and re-runs live work.
- Events have no `seq`; use `event.position`.
