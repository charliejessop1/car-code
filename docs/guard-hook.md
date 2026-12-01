# The guard hook

`src/car_code/agent/hooks/guard_push.py` is a Claude Code `PreToolUse` hook on the `Bash` tool.
It uses only the standard library, so it runs under any Python 3.

## Rules

It is installed through `--settings <data dir>/sessions/<session>/claude-settings.json` as a PreToolUse
hook on `Bash`. It denies a call with exit code 2 and the reason on stderr. The threat
model is a cooperative but fallible agent: the guard catches realistic accidental routes
to production and to the user's own checkout, and is not a sandbox. It reads environment
variables set by `claude_proc.py`: `CAR_CODE_MERGE_FLAG`, `CAR_CODE_PROJECTS_ROOT`,
`CAR_CODE_WORKTREE_ROOT` and, if configured, `CAR_CODE_PROTECTED_BRANCHES`.

- **Pushes that update a protected branch** are denied unless the flag file exists. This
  covers an explicit ref (`origin main`), `HEAD:main`, `x:refs/heads/main`, `--all` and
  `--mirror`, and a bare `git push` or `git push origin` while main is checked out or
  `@{push}` points at main.
- **Pushes whose destination or refspec could be main** are treated the same way: any
  remote or refspec containing `$`, `${...}`, `$(...)` or a backtick (for example
  `HEAD:$B` or `"$(git branch --show-current)"`), and `xargs git push ...`, whose
  arguments come from stdin.
- **Pushes the parser can't verify** (unbalanced quotes, `$(` or backticks in a command
  that mentions git and push) are denied with "could not verify this push".
- **Force pushes and deletions of a protected branch** are always denied, even with the flag:
  `-f`, `--force`, `--force-with-lease`, `+refspec`, `:main`, `--delete`. A force push to a
  variable destination is also always denied.
- **GitHub CLI merges** need the flag too, because a logged-in `gh` can merge: `gh pr
  merge`, and `gh api` calls with method PUT, POST, PATCH or DELETE whose path contains
  `/merge` or `/git/refs`. `-f`, `-F` or `--input` without `-X` count as POST. A GraphQL
  call with a `mergePullRequest` or `updateRef` mutation also counts.
- **`git stash`** is always denied, except `git stash list` and `git stash show`. Worktrees
  share `refs/stash` with the user's own checkout.
- **Writes to the user's own checkout** are always denied: merge, checkout, switch, reset, pull,
  rebase, commit, cherry-pick, revert, stash, clean, restore, am, apply, `worktree
  add/remove/prune/move`, and `branch -d/-D/-f/-m/-M`. This applies when the target repo is under
  `CAR_CODE_PROJECTS_ROOT` but outside `CAR_CODE_WORKTREE_ROOT`. The target comes from the
  hook's `cwd`, plus any `cd` earlier in the command, `git -C <dir>`, or
  `--git-dir`/`--work-tree`. Simple `VAR=path` assignments are followed. Read-only
  commands against the user's own checkout (status, log, diff, fetch, branch listing) stay
  allowed.
- **`git worktree remove`** is always denied.
- **Recursive `rm`** (`-r`, `-rf`, `--recursive`) is denied when a target resolves outside
  the directory the call started in. That covers absolute paths, `~`, `$HOME`, `..`, the
  directory itself, and unknown `$VAR` paths.
- **Allowed:** `git push [-u] origin car/x`, `git push -u origin HEAD` on a car branch, and
  local `git merge` in the worktree.
- **Command parsing.** The parser follows:
  - `&&`, `||`, `;`, `|`, newlines, and backslash-newline continuations
  - the shell keywords `if then do else elif while until for in case esac fi done ! { } ( )`
  - `cd`, `git -C`, env-var prefixes, and sudo/env/nohup/time
  - `bash`/`sh`/`zsh`/`dash` with `-c` or combined flags such as `-lc`, `-ec` and `-xc`
  - `eval` and `xargs`
  - `$(...)` and backtick substitutions (each inner command is checked as well)
  - `#` comments

## Claude Code CLI behaviour this relies on (verified 2026-11-30, claude 2.1.332)

Checked with tiny prompts (haiku) in a throwaway repo. The recorded stdout lines are in
[`tests/fixtures/*.jsonl`](../tests/fixtures).

1. **Stdin format.** `--input-format stream-json` accepts one JSON line per message:
   `{"type":"user","message":{"role":"user","content":"..."}}`. A second line written
   after the first `result` starts a second turn, and the process stays alive between
   turns. Closing stdin makes it exit with code 0.
2. **Stdout events** (`--output-format stream-json --verbose`):
   - A `{"type":"system","subtype":"init","session_id":...,"apiKeySource":"none",...}`
     event is emitted at the start of **every turn**, not only once. The session id is
     stable across turns and across `--resume`. `apiKeySource: "none"` means
     subscription OAuth.
   - `{"type":"assistant","message":{"content":[...]}}` events carry
     `{"type":"text","text":...}`, `{"type":"thinking",...}` and
     `{"type":"tool_use","name":"Bash","input":{"command":...}}` blocks.
   - Tool results come back as `{"type":"user","message":{"content":[{"type":"tool_result",...}]}}`.
   - Each turn ends with one `{"type":"result","subtype":"success","is_error":false,"result":"<text>","session_id":...,"num_turns":N,...}`.
   - Also seen and ignored: `rate_limit_event`, `system/thinking_tokens` and `system/commands_changed`.
3. **Interrupt:**
   - **SIGINT mid-turn.** The CLI emits a user message `[Request interrupted by user for tool use]`,
     then a `result` with `is_error:true`, `subtype:"error_during_execution"` and
     `terminal_reason:"aborted_tools"` (or `aborted_streaming`). It then **exits** (code 0)
     within about a second, so it does not wait for another message.
   - **`--resume <session_id>`** with a new message continues the conversation: the
     model remembered the interrupted command.
   - **Control-request interrupt.** Writing
     `{"type":"control_request","request_id":"r1","request":{"subtype":"interrupt"}}`
     to stdin gets a `control_response` (`subtype:"success"`). The turn ends with the same
     `is_error` result, and the **process stays alive**: the next user line ran normally.
   - **car-code's approach.** It sends the control request first. If no result arrives
     within 4 s it sends SIGINT. If the process exits it respawns with `--resume`, and if
     nothing has ended by 10 s it stops the process. The interrupted turn's `is_error`
     result is not reported to the driver.
   - **`--resume <unknown id>`** prints "No conversation found with session ID" on stderr,
     emits a `result` with `is_error:true` and `num_turns:0` and no init, then exits with
     code 1. car-code then starts a fresh conversation and resends the message.
4. **Hooks:**
   - **Loading.** `--settings <file or inline JSON>` accepts
     `{"hooks":{"PreToolUse":[{"matcher":"Bash","hooks":[{"type":"command","command":"..."}]}]}}`.
   - **It fires under `--permission-mode bypassPermissions`.** The hook gets JSON on stdin
     with `tool_name`, `tool_input.command`, `cwd`, `permission_mode` and
     `hook_event_name`. It inherits the CLI's environment, so `CAR_CODE_MERGE_FLAG`
     arrives.
   - **Both deny protocols work.** Exit code 2 with a stderr reason gives the model the
     tool_result `PreToolUse:Bash hook error: [<cmd>]: <reason>`. JSON on stdout
     `{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":...}}`
     also works. Either way the denied call is listed in the result's `permission_denials`.
     The guard uses exit code 2.
   - **The user's own `~/.claude/settings.json` hooks still apply** on top.
5. **Flags.** `--append-system-prompt-file <path>` works, although `--help` doesn't list it
   (it's only mentioned under `--bare`). `--disallowedTools` and `--settings` match
   `--help`. `AskUserQuestion` isn't in the `-p` tool list anyway, and
   `--disallowedTools AskUserQuestion` is passed as a belt-and-braces measure. `--session-id <uuid>`
   exists but isn't needed, since the id is taken from init.
6. **Live smoke test** (the real worker, CLI and hook): the hook denied
   `git push origin main` with no flag present, and the model replied with a read-back
   ending in `[[needs-answer]]`. A control interrupt during a 40 s command kept the same
   process, and the next answer arrived as `final`.

