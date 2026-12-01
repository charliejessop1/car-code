# HTTP API

Every route lives under `/api`. All of them except `GET /api/health` need the header
`Authorization: Bearer <token>`. `car-code token` prints the token.

Interactive OpenAPI docs are served at `/api/docs`.

## Types

**Session:** `{id, title, project_dir|null, branch|null, worktree|null, claude_session_id|null, status, progress_interval_s, last_activity_at, unheard_count, latest_text|null, created_at, updated_at}`

- `status` is one of: `starting | working | needs_answer | done | ending | ended | error`.
- `unheard_count` counts the `to_driver` messages of kind `question` or `final` that haven't been heard.
- `latest_text` is the text of the newest `to_driver` message.

**Message:** `{id, session_id, direction, kind, text|null, audio_url|null, state, merge_authorised, heard_at|null, created_at}`

| direction | kinds | states |
|---|---|---|
| `to_agent` | `prompt`, `interrupt`, `end` | `transcribing`, `queued`, `done`, `failed` |
| `to_driver` | `progress`, `question`, `final`, `error` | `tts_pending`, `ready` (set even when TTS fails; `audio_url` is then null) |

- `audio_url` is `/api/messages/{id}/audio` whenever an audio file exists.
- Driver recordings keep their uploaded extension. Replies are MP3.
- Timestamps are naive UTC ISO strings, with no `Z`.

## Routes

| Method and path | What it does |
|---|---|
| `GET /api/health` | `{status: "ok"}`. No auth. |
| `GET /api/me` | `{status: "ok"}`. Use it to check that a token works. |
| `GET /api/status` | `{version, projects, speech, can_transcribe, can_speak, active_sessions}`. |
| `GET /api/sessions?include_ended=false` | `[Session]`, newest activity first. |
| `POST /api/sessions` | Multipart fields: `upload` (audio) or `text`, plus an optional `project_dir`. Returns `201` with a Session in status `starting`, and queues a `to_agent` prompt. |
| `GET /api/sessions/{id}` | The Session plus `messages` in chronological order. |
| `PATCH /api/sessions/{id}` | Body `{title?, progress_interval_s?}`. The interval is 0 (off) or 10–3600. |
| `POST /api/sessions/{id}/messages` | Multipart `upload` or `text`. The kind is `interrupt` while the session is `working`, otherwise `prompt`. Returns `409` once the session is `ending` or `ended`. |
| `POST /api/sessions/{id}/end` | Queues an `end` message and sets status `ending`. Does nothing if the session is already ending or ended. |
| `POST /api/messages/{id}/heard` | Sets `heard_at`. This also bumps the message's and the session's `updated_at`, so the change shows up in `/updates`. |
| `GET /api/messages/{id}/audio` | The audio file, served with the media type that matches its extension. |
| `GET /api/updates?after=<iso>&wait=25` | Long-poll. See below. |

### `/api/updates`

- Returns `{cursor, messages, sessions}`:
  - `messages` holds the `to_driver` messages in state `ready` whose `updated_at` is after `after`.
  - `sessions` holds the sessions whose `updated_at` is after `after`, including ones that just
    ended.
- The server re-checks once a second until something changes or `wait` runs out. `wait` is
  clamped to 0–30.
- `after` may be naive (read as UTC) or carry `Z` or an offset.
- `cursor` is the server time taken just before the query. Send it back as the next `after`.
- Without `after`, the call returns at once with the unheard question, final and error replies
  and all non-ended sessions. Use it for the first sync.
- Rows changed in the 3 seconds before `after` are returned again, so nothing committed during a
  poll is missed. A message is also returned again when it changes later, for example when it is
  marked heard. Clients should de-duplicate by `id` and check `heard_at`.

## Status lifecycle

- A new session starts as `starting`.
- When Claude starts a turn, the session becomes `working`.
- A question sets `needs_answer`. A final answer sets `done`. A failure sets `error`.
- `/end` sets `ending`. Once the agent has stopped, the session becomes `ended`.
- If the first recording of a new session can't be transcribed, the session goes to `error`.
- After a restart, a session that was `working` goes to `error` with a spoken explanation.

## Project routing

- A `project_dir` sent with the request always wins. It is matched to a folder name under
  `PROJECTS_ROOT`, ignoring case and spaces.
- Otherwise the chat model picks a name, and only a real folder name counts. Without a model, a
  fuzzy match of the first few words is used.
- If no project is recognised, the prompt is held and the driver is asked "Which project? I
  heard: …". The answer is merged with the held prompt.
