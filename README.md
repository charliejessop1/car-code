# car-code

Drive [Claude Code](https://claude.com/claude-code) by voice from the car.

You speak a prompt into Android Auto. A headless Claude Code session on your computer at home
does the work in its own git worktree. Progress pings, questions and the final answer come back
as speech through the car's speakers. Answer a question by pressing **Talk** again.

```
 Car / phone                               Your computer
┌───────────────────┐   HTTPS (tunnel)   ┌─────────────────────────────────────────────┐
│ Car Code app      │ ─────────────────► │ car-code server  (one Python process)       │
│  Android Auto     │  record, upload    │  ├─ API + SQLite      sessions, messages    │
│  media app        │ ◄───────────────── │  ├─ speech            transcribe, TTS       │
│                   │  long-poll replies │  └─ session workers   one `claude -p` each  │
└───────────────────┘                    │       └─ git worktree  ~/Projects/.car-code │
                                         └─────────────────────────────────────────────┘
```

- **One session per task.** Each session gets its own branch (`car/<title>-<id>`) and worktree,
  created from `origin/<default branch>`. Your own checkout is never touched.
- **Hands-free routing.** Say the project's name ("in my notes app, add a dark mode toggle") and
  car-code picks the repo. If it can't tell, it asks.
- **Interrupts.** Talking while Claude is working interrupts the current turn.
- **Merging needs a spoken yes.** Claude must read back what it will merge and wait for a clear
  "yes". A hook blocks any push to `main` or `master` until then (see
  [Safety](#safety)).
- **Self-hosted, one user.** The server keeps no accounts: there is one bearer token, and the
  server listens on localhost behind a tunnel you choose.

> [!WARNING]
> **Use at your own risk.** car-code lets an AI agent run commands on your computer without
> asking first. It edits code, commits, and can push to your remotes. Its guard rails catch
> common mistakes but are not a sandbox, and an AI agent can misunderstand you or get things
> wrong. Read the full [disclaimer](#disclaimer) before you use it, and keep your eyes on the
> road: never handle your phone while driving.

## Requirements

- **A computer that stays on while you drive.** Linux is tested; macOS should work, but the
  bundled background service is Linux-only. It needs:
  - [uv](https://docs.astral.sh/uv/getting-started/installation/) (it fetches Python 3.12 if
    needed), or Python 3.12+ with pipx
  - git, with credentials that can push to your repos, because Claude pushes its branches
  - the [Claude Code CLI](https://docs.claude.com/en/docs/claude-code), installed and logged
    in: run `claude` once and follow the login, then check that `claude -p "say hi"` answers
  - your repos cloned under one folder (default `~/Projects`), each with an `origin` remote.
    car-code only lists folders directly inside it.
- **An Android phone** with Android 10 or later and Android Auto. The app is sideloaded; it
  isn't on the Play Store.
- **Docker**, to build the app. Any machine with Docker will do; it doesn't need an Android SDK.
- **A way for the phone to reach the computer**, such as [Tailscale](https://tailscale.com) (free
  for personal use) or a Cloudflare Tunnel. See [docs/exposing.md](docs/exposing.md).
- **Optional: an OpenAI API key**, for speech. Without one, spoken prompts can't be transcribed
  and replies arrive as text notifications. See [Speech](#speech).

**Running costs.** Claude usage is billed to whatever the Claude Code CLI is logged in with, for
example your Pro or Max plan's usage limits. Speech is billed by usage to your OpenAI account.

## Quick start

### 1. Run the server

```bash
git clone https://github.com/charliejessop1/car-code && cd car-code
uv tool install '.[openai]'        # or: pipx install '.[openai]'
cp .env.example .env                # then edit it: at least OPENAI_API_KEY, and
                                    # CAR_CODE_PROJECTS_ROOT if your repos aren't in ~/Projects
car-code doctor                     # checks claude, git, projects and speech
car-code serve                      # listens on http://127.0.0.1:8765
```

In a second terminal, in the same folder, run `car-code token` to print the access token for
the phone. `car-code` reads `.env` from the folder you run it in.

To keep it running in the background on Linux, use the systemd user unit in
[contrib/car-code.service](contrib/car-code.service); the comments at its top explain how to
install it. On macOS, run it in a terminal or write a launchd agent for it.

### 2. Make it reachable from the phone

The simplest way is Tailscale. Install it on the computer and the phone, then run:

```bash
tailscale serve --bg 8765           # https://<machine>.<tailnet>.ts.net
```

`tailscale serve` needs MagicDNS and HTTPS certificates turned on for your tailnet. Turn them on
in the DNS settings of the Tailscale admin console.

For other options, including Cloudflare Tunnel with Access, see
[docs/exposing.md](docs/exposing.md).

### 3. Build and install the app

```bash
cd android && ./build.sh            # builds in Docker -> android/dist/car-code.apk
adb install -r dist/car-code.apk    # needs USB debugging on the phone
```

There are two ways to get the APK onto the phone:
- **With adb:** turn on USB debugging in the phone's developer options, connect it, and run the
  command above.
- **Without adb:** copy `car-code.apk` to the phone and open it, then allow your file manager
  to install unknown apps when Android asks.

The first build takes a few minutes. It creates a signing key in `android/keystore/`: back that
folder up.

Open **Car Code** on the phone. Enter the server URL and the token, then tap **Save and test**.
Allow the microphone and notifications.

Then enable sideloaded apps in Android Auto:
1. Open Android Auto's settings and tap **Version** until developer mode turns on.
2. In the developer settings, turn on **Unknown sources**.

Car Code then shows up in the car's launcher. More detail, including testing with the Desktop
Head Unit, is in [docs/android.md](docs/android.md).

### 4. Drive

- Open the app on the phone once after each reboot. This "arms" it, because Android only lets a
  background service use the microphone if the app was visible when the service started.
- In the car, open **Car Code**, choose **Sessions → New session**, and speak your prompt
  (for example "In my notes app, add a dark mode toggle to settings"). Then press **Send**.
- Replies play as they arrive. **Talk** answers a question or adds to the current session, and
  **End session** ends it.

## Speech

car-code needs a speech provider for three things: speech-to-text for your recordings, a small
chat model that routes prompts and summarises progress, and text-to-speech for replies. Each
one is optional and falls back to a simpler behaviour:

| Step | With a provider | Without |
|---|---|---|
| Your recording | Transcribed | Rejected with "Transcription is unavailable" (typed prompts through the API still work) |
| Which project | Chat model, checked against your folder names | Fuzzy match of the first few words ("notes app" → `NotesApp`) |
| Merge authorisation | Model and rules must both agree | The deterministic rules alone |
| Progress pings | One spoken sentence ("I'm running the tests") | The last two activity lines |
| Replies | Spoken | A notification with the text |

**OpenAI** is built in: set `OPENAI_API_KEY`. The models and voice can be changed in `.env`, and
`CAR_CODE_OPENAI_BASE_URL` points it at any OpenAI-compatible server. To add another provider,
implement the small `SpeechProvider` protocol in
[src/car_code/speech/base.py](src/car_code/speech/base.py).

## Configuration

Everything is set through environment variables with the `CAR_CODE_` prefix. They can also go in
a `.env` file in the working directory, or in the file named by `CAR_CODE_ENV_FILE`.
[.env.example](.env.example) lists them all with their defaults.

## Safety

The agent runs with `--permission-mode bypassPermissions`, because nobody can approve tool calls
from the driver's seat. car-code puts guard rails around that, designed for a cooperative but
fallible agent. They are not a sandbox:

- **Worktrees only.** Each session works in its own worktree on its own branch. A `PreToolUse`
  hook refuses git writes (checkout, commit, reset, merge, stash and so on) against your own
  checkout under `PROJECTS_ROOT`.
- **Protected branches.** The hook denies any push that could update `main` or `master` (or
  `CAR_CODE_PROTECTED_BRANCHES`), including `gh pr merge` and the GitHub API merge calls. The
  exception is a turn that the driver explicitly authorised. Force pushes and deletions of
  protected branches are always denied. The hook understands chained commands, subshells,
  `bash -c`, `eval`, `xargs` and variables, and denies a push it can't parse.
- **Merge authorisation is deterministic.** A message authorises a merge only in two cases:
  - it is an explicit, unhedged request ("merge it", "merge to main"), or
  - it is a short "yes" right after Claude read back a merge.

  The chat model can veto a merge but can never grant one on its own. "Don't merge it yet",
  "merge it after lunch?" and "fix the merge conflict" never count.
- **Other blocks.** `git stash` is always denied, because the stash is shared with your
  checkout. So is `rm -r` outside the worktree.

See [docs/guard-hook.md](docs/guard-hook.md) for the full rules. Anyone with the token can make
Claude Code run commands on your computer, so treat the token like an SSH key and keep the
server behind a private tunnel.

**Billing.** By default car-code strips `ANTHROPIC_API_KEY` and the other `ANTHROPIC_*`
variables from Claude's environment, so usage goes to the CLI's own login (for example a Pro or
Max subscription). It never passes `--bare`. Set `CAR_CODE_ALLOW_API_KEY=true` to bill an API key
instead. On a headless machine, log in with `claude setup-token` and put the token in
`CLAUDE_CODE_OAUTH_TOKEN`.

## How a session runs

1. The phone uploads a recording. car-code transcribes it, works out the project and a title, and
   decides whether it authorises a merge.
2. The first message creates the worktree: `git fetch origin`, then
   `git worktree add --no-track -b car/<slug> <worktree root>/<repo>-<slug> origin/<default>`.
3. car-code starts `claude -p --input-format stream-json --output-format stream-json` in the
   worktree. The guard hook and a system prompt for voice replies are passed with it, and the
   prompt is sent on stdin.
4. Every 60 s while Claude works (configurable per session), recent tool activity becomes a
   spoken progress ping.
5. The turn's result is posted as a final answer. A reply ending in `[[needs-answer]]` is posted
   as a question instead.
6. A message sent while Claude is working interrupts the turn: a control-request interrupt first,
   then SIGINT. The new message is then sent. Messages sent while a turn is being set up are
   queued, and the queue survives restarts.
7. After 30 minutes idle the Claude process is stopped. The next message resumes it with
   `--resume`.
8. **End session** stops the process and leaves the worktree and branch on disk.

The HTTP API is documented in [docs/api.md](docs/api.md). Interactive docs are served at
`/api/docs`.

## Troubleshooting

- **Start with `car-code doctor`.** It checks the Claude CLI, git, the projects folder and
  speech. The server logs to the terminal; under systemd, use `journalctl --user -u car-code -f`.
- **The app shows "Set up", or "The server refused the token":** run `car-code token` and
  enter that value again. If you changed `CAR_CODE_TOKEN` or ran `car-code token --rotate`,
  restart the server.
- **"Couldn't reach the server":** open `<server URL>/api/health` in the phone's browser. It
  should show `{"status":"ok"}`. If it doesn't, the problem is the tunnel; see
  [docs/exposing.md](docs/exposing.md).
- **"Transcription is unavailable":** no speech provider is configured. Set `OPENAI_API_KEY`
  and restart.
- **"Which project?" every time:** the project must be a git repo with an `origin` remote,
  directly inside `CAR_CODE_PROJECTS_ROOT`. Check the list with `car-code doctor`. Saying the
  folder's name near the start of the prompt helps.
- **Claude Code errors in replies:** run `claude -p "say hi"` as the same user, in the same
  environment as the server. Under systemd the PATH is minimal, so set `CAR_CODE_CLAUDE_BIN` to
  an absolute path.
- **The car can't record, or asks you to open the app:** open Car Code on the phone once after
  each reboot (see [Drive](#4-drive)).

## Cleaning up

Sessions leave their worktree and branch behind on purpose, so no work is lost. To remove the
ones you're done with:

```bash
cd ~/Projects/<repo>
git worktree list                                   # session worktrees are under .car-code
git worktree remove ~/Projects/.car-code/<repo>-<slug>
git branch -D car/<slug>                            # and on the remote, if it was pushed:
git push origin --delete car/<slug>
```

Everything else car-code keeps (the database, audio and session state) is in
`~/.local/share/car-code`. To uninstall:
1. Run `uv tool uninstall car-code`.
2. Delete that folder.
3. Remove the app from the phone.

## Development

```bash
uv sync
uv run pytest
```

The tests cover:
- the stream-json parser, against recorded CLI output
- the guard hook's decisions
- worktree creation against throwaway repos
- the session worker, with a fake Claude process
- routing and merge rules
- the HTTP API on SQLite
- the full dispatcher path, against real git repos

## Disclaimer

car-code is a personal project, shared as is in the hope that it is useful. **You use it
entirely at your own risk.**

- **It runs an AI agent on your computer without asking first.** Claude Code runs with its
  permission prompts turned off, so it can read, change and delete files, run any command your
  user account can, and push to any remote your git credentials can reach. The guard hook
  catches common mistakes, such as pushing to `main` without a spoken yes or touching your own
  checkout. It is not a security boundary, and it won't stop everything. Use repos that are
  backed up, and branch protection on the remote for anything important.
- **AI makes mistakes.** Speech can be misheard, and a project or an instruction can be
  misunderstood. Code can be wrong, and a reply can say something worked when it didn't. Review
  what was done before you rely on it, and especially before you merge or deploy it.
- **Anyone with the token can control the agent.** Keep the token secret and the server behind
  a private tunnel.
- **It costs money.** You are responsible for what it uses of your Claude plan, your OpenAI
  account, and any other service it touches.
- **Drive safely.** car-code is meant to be used hands-free through your car's own controls. Do
  not look at or handle your phone while driving. Stop if anything needs your attention. Follow
  the laws where you drive, which may restrict using these features at all.
- **No support, no warranty.** The software is provided without warranty of any kind (see the
  [LICENSE](LICENSE)). The authors aren't liable for lost work, damage to your systems or data,
  costs you incur, or anything that happens while you drive.
- **Not affiliated.** car-code is not affiliated with, endorsed by, or sponsored by Anthropic,
  Google, OpenAI, Tailscale or Cloudflare. Claude, Claude Code, Android and Android Auto are
  trademarks of their owners.

## License

MIT. See [LICENSE](LICENSE).
