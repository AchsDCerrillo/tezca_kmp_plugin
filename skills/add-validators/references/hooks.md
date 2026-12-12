# Hooks: local first, CI enforced

Hooks give an agent the CI verdict before it says "done". They are not a sandbox and can be skipped;
CI repeats every check, so nothing depends on them.

## Claude Code (`.claude/settings.json`)
| Event | Command | Effect |
|---|---|---|
| SessionStart (`startup\|resume\|clear\|compact`) | `"$CLAUDE_PROJECT_DIR"/quality hook session-start` | adds the rules and commands to the context, records the tree fingerprint |
| Stop | `... hook stop --agent claude` | when relevant files changed since the session start, runs `./quality check --fail-fast`; on failure returns `{"decision":"block","reason":...}` so Claude keeps working; after 2 rounds it lets Claude stop with a `systemMessage` that says the check still fails |
| PreToolUse (`Edit\|Write\|MultiEdit\|NotebookEdit`) | `... hook pre-tool` | denies edits to protected policy files |

## Codex (`.codex/hooks.json`)
SessionStart, Stop (`--agent codex`, same JSON decision) and PreToolUse (`apply_patch|Edit|Write`).
Codex asks every developer to review and trust the hook definitions once.

## Git
`pre-commit` runs `./quality quick --staged` (no autoformat), `pre-push` runs `./quality check` for
the pushed range. An existing hook is renamed to `<hook>.tezca-chained` and runs first. When
`core.hooksPath` is set (Husky and similar), nothing is changed: add the two commands to those hooks.

## Details that keep hooks cheap and honest
- Answering a question without touching files runs nothing: the Stop hook compares a fingerprint of
  HEAD plus relevant changed files with the one stored at session start.
- A tree that already passed isn't checked again (cache keyed by that fingerprint).
- One check at a time per worktree (lock in the worktree's git dir), so parallel agents in other
  worktrees don't share state.
- The budget is `hooks.stopTimeoutSeconds` (default 1500 s); exceeding it is reported, not hidden.
- Other agents get the same rules from the `AGENTS.md` block and the Git hooks, without parity guarantees.
