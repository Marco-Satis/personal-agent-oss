# Concept

Working title: **personal-agent** (the final name is still open).

## Goal

A self-hosted personal agent built on **Claude Code** that

1. **calls you on the phone** when something important happens, and lets you ask what is going on,
2. **watches and later coordinates several Claude Code sessions** on your behalf,
3. **reads e-mail and drafts replies** for you to approve,
4. optionally offers a **voice-controlled dashboard** (status, numbers, news).

Normal notifications stay in whatever chat channel you already use. The phone rings only when it matters.

## Principles

- **Small and auditable.** v1 has zero runtime dependencies (Python standard library only).
  Fewer packages means less supply chain risk for a tool that will touch mail and sessions.
- **Built on Claude Code itself**, not on a second agent framework. Observing sessions uses what Claude
  Code documents (hooks, `claude agents --json`); sending into running sessions is not implemented
  (see [SESSION-CONTROL.md](SESSION-CONTROL.md)).
- **Provider-neutral.** Twilio is the first phone provider because its webhook model is simple. The
  conversation logic does not know which provider is used.
- **Safe by default.** The default provider places no call. Every dangerous capability is off until
  configured, and even then limited.

## Architecture

```
 Claude Code sessions                       personal-agent (127.0.0.1)
 ┌─────────────────────┐   status files    ┌──────────────────────────────────┐
 │ hooks/claude_status │ ────────────────▶ │ status reader (read-only)        │
 │ _hook.py            │                   │        │                         │
 └─────────────────────┘                   │        ▼                         │
                                           │ session watch ──┐                │
 cron / n8n / scripts                      │                 ▼                │
 ┌─────────────────────┐  POST /escalate   │ escalation policy (limits)       │
 │ personal-agent      │ ────────────────▶ │        │                         │
 │ escalate ...        │  (bearer token)   │        ▼                         │
 └─────────────────────┘                   │ call provider (fake / Twilio)    │
                                           │        │                         │
                                           │ conversation state machine       │
                                           └────────┼─────────────────────────┘
                                                    │ /twilio/* only, via reverse proxy
                                                    ▼
                                              phone network ──▶ your phone
```

| Module | Job |
|---|---|
| `status.py` | Reads session status files, cleans every text field; the chat's read-only `sessions` view (waiting first), optionally merged with `claude agents --json` |
| `claude_status_hook.py` | The status hook, shipped inside the package (byte-identical to `hooks/claude_status_hook.py`) so `personal-agent hooks snippet` can point at it |
| `escalation.py` | Decides whether an event may call: severity, de-duplication, interval, daily cap, quiet hours, acknowledgements |
| `conversation.py` | The call as a deterministic state machine: PIN, alert, menu |
| `telephony.py` | Fake provider, Twilio REST call, TwiML rendering, webhook signature check |
| `server.py` | Local HTTP server, session watch thread, morning brief thread, the Telegram service, clean shutdown on SIGTERM |
| `bridge.py` | One locked-down Claude Code process per conversation (stream-json) |
| `approval.py` | Approval levels, the broker behind a private Unix socket, the terminal prompt |
| `approval_server.py` | The permission tool Claude Code calls (stdio MCP server, standard library only) |
| `quota.py` | Quota guard: refuses a turn before any model call when the subscription window is nearly used up or paid usage shows up |
| `router.py` | Three tiers: fixed answers, a small model without tools, the main locked-down session; `note` capture, slash-command allowlist, note excerpts; the safety latch shared by every process (`safety-stop.json`) |
| `vault.py` | The Markdown vault (the assistant's workspace): skeleton, note capture, relevant-note selection, safe fd-based file access |
| `plugins.py` | Plugin checker (read-only, fd-based), enable/disable by checked copy plus digest registry, loading per chat start |
| `brief.py` | Morning brief: deterministic content, rendering per channel (Discord markup-escaped, plain text), optional polish by the small model, once-per-day state per channel and scheduler |
| `notify.py` | The notification layer: notice kinds (brief, alert, approval, task_done, info, mail, security), `PA_NOTIFY_<KIND>` routes and defaults, channel limits and chunking, the only renderers notices may use (privacy by construction), async sender with per-kind limits |
| `statefiles.py` | Small private JSON files in the state directory: atomic 0600 writes, reads that refuse links, foreign owners, oversize files and other versions |
| `tasks.py` | The task board (state_dir/tasks.json, atomic, flock, compare-and-set transitions), tier-1 task commands, helper prompt and result file rendering |
| `coordinator.py` | Runs tasks in locked-down helper sessions (at most two), watchdog, cancel, quota and latch handling; the task facade for the router and delegation; task notices (counts, optionally id and title) through `notify.py` |
| `domains.py` | Domain memory files (`wiki/domains/<domain>.md`): links (depth 1, at most five), skeleton creation, budgeted notes for helper prompts, tier-1 `domains`/`domain <name>` |
| `console.py` | The chat terminal: one owner of stdin for `you>` and approval prompts, non-blocking notices |
| `textsafe.py` | One definition of invisible and control characters for all untrusted text |
| `remote.py` | Remote approvals: one inbox for three delivery paths (ntfy or Discord notice plus one-time page, Telegram buttons), button presses and the Telegram PIN, PIN lockouts across both paths, the chat-side channel |
| `confidential.py` | Confidential notes: the note token file (`note-token`, 0600, never overwritten), input checks for `/internal/notes`, the in-memory store (50 notes, 30 per hour, read once behind the approval PIN, wrong PINs counted in the approval lockout), the escaped `/note/` pages |
| `assistant.py` | Shared construction of the assistant for `chat` and serve's Telegram assistant: workdir guard, vault, plugins, broker, quota guard, latch, sessions and Router |
| `telegram.py` | The Bot API client (HTTPS, long polling, no webhook), token redaction, the state files (owner, pairing code, offset, poll lock), pairing, the Telegram notice channel and approval prompts |
| `telegram_bot.py` | The Telegram assistant in `serve`: supervisor, poller, inbound owner messages through the Router, approval channel, outbox |
| `cli.py` | The commands: `serve`, `escalate`, `status`, `simulate`, `chat`, `vault`, `plugins`, `brief`, `hooks snippet` (prints only), `telegram pair/status/unpair`, `safety status/clear`, `mail`, `modules`, `web`, `devices`, `audit`, `feedback`, `metrics`, `proactive`, `backup`, `watch`, `update` |
| `config.py`, `settings.py`, `modules.py` | Configuration from the environment; the fixed list of settings the app may change (`state_dir/web/settings.json`, the environment wins); the built-in modules an installation switches on |
| `roles.py`, `audit.py` | The four roles and what each may do; the log of decided approvals and changes |
| `focus.py`, `steward.py`, `availability.py` | Focus lists, inbox, shopping list, open points and the decision log in one SQLite file; the plan for open points (pure functions); the working plan file (3c-2) |
| `agent_decisions.py`, `positive.py`, `decision_mirror.py` | The assistant's own journal: what it suggested, on what grounds and why; the list of areas it may decide alone (empty); optional copies of the journal to a memory service on the same machine |
| `rhythm.py`, `timeaware.py` | The optional midday, evening and weekly updates; the time line in front of a model turn |
| `mail.py`, `mail_worker.py`, `mailconfig.py`, `mailparse.py`, `mailtriage.py`, `mailpoll.py`, `mailsum.py`, `mail_mcp.py` | Mail: the commands without a model; the one process that holds the passwords (reading, drafts, and the opt-in sorting and approved sending); its config file; parsing to inert text; sorting rules and the payment check; the timer and its push; the summary by a local model; the `pa-mail` MCP server |
| `files.py`, `fdtree.py`, `filecatalog.py`, `filejournal.py`, `fileorganize.py`, `fileupload.py`, `filetrash.py`, `filepurge.py`, `filetool.py` | The file area (3f-3 to 3f-7): access through directory descriptors, catalog, change journal and undo, ordering, upload, trash (the only place that deletes), its daily clock, the assistant's tool |
| `proactive.py`, `proactive_tick.py`, `proactive_outcome.py` | Proactive rules (3f-9): register, throttle and journal; the daily clock; whether a suggestion was taken up |
| `ntfy_inbox.py`, `devchat.py`, `stt.py` | More ways to talk to the assistant: the ntfy topic, `POST /chat` for phone shortcuts, Telegram voice messages through a local program |
| `spend.py` | Spend guard for the access mode `api`: day and month cap in place of the quota guard (section 7) |
| `notify_stats.py`, `metrics.py`, `feedback.py`, `roadmap.py`, `connections.py` | Delivery counters, one line of measurements per day, notes from the app to the operator, the read-only roadmap page (3f-2), the registry of connections |
| `backup.py`, `watch.py`, `update.py`, `instance_lock.py` | Backups with verify, restore and probe; the sign of life and the check that runs outside `serve`; updates with a way back; one `serve` per state folder |
| `web/` | The web app's own listener (`listener.py`), its route table (`routes.py`), accounts and sessions (`auth.py`), passkeys (`webauthn.py`), live events (`events.py`), web push (`push.py`) and file delivery (`filesend.py`); the built interface is in `web/dist`, its source in the repo folder `web/` |
| `plugins/core/` (repo folder, not a module) | The shipped core plugin: skills `organize-inbox`, `daily-plan` and `capture-note` for the vault; checked like any other plugin |

## v1 scope (the first stage)

- **Escalation call:** an event with severity `critical` (from a script, cron, n8n, or the built-in
  session watch) triggers an outbound call, within the configured limits.
- **Session status by phone:** after the PIN, you hear the alert and can ask for the status of your
  Claude Code sessions (waiting / working / idle / error, how long, short summary).
- **Acknowledge:** pressing 3 marks the alert as handled; it will not call again about it for 24 h.
- **Simulator:** the full conversation runs in the terminal without any provider or cost.

Explicitly **not** in v1: sending anything into a session, reading mail, inbound calls, an LLM in the
call loop. Later stages follow behind the security model below; the [roadmap](#roadmap) says what is built by now.

## Security model

An agent that reads other people's mail, answers customers and controls coding sessions is a prime
prompt injection target: a crafted e-mail could try to become a command in your session. The design
starts from that threat.

### 1. Data never becomes a command

Text from sessions, e-mails, web pages or callers is **data**. It may be shown, read aloud or
summarised. It never chooses an action. In v1 the phone menu is a fixed set of commands (digits or a
few keywords); no text from a status file or event can add a command. Status and event text is
stripped of markup and control characters and cut to a short length before it is spoken.

### 2. Separate roles, separate rights

Later versions split the agent into processes with different rights:

| Role | May read | May write / act |
|---|---|---|
| Watcher (v1) | session status files | place a call |
| Mail reader (v3) | mailbox, read-only credentials | create **drafts**; send an own draft only after a level-3 approval of that one mail (opt-in, `PA_MAIL_SEND` plus `allow_send`) |
| Session controller | session list | **not implemented**, see [SESSION-CONTROL.md](SESSION-CONTROL.md) (no documented, stable mechanism) |

The mail reader cannot reach the session controller's interface, and the session controller never
receives raw mail text, only a short structured summary that you confirmed.

Sending needs the hardened mail worker: systemd starts it per request as its own system user from a
root-owned copy, behind a Unix socket that only your user may open (checked again with `SO_PEERCRED`), with
the passwords and the send code's secret (TOTP) readable by that user alone. The agent's own processes never hold a
mail password, need no sudo and keep `NoNewPrivileges`; the send code typed on the approval page is passed
to the worker once and never stored.

One deliberate, opt-in exception: the `pa-mail` MCP server (`mail_mcp.py`) lets your own Claude Code
sessions read mail and save reply drafts. A crafted mail can then influence such a session, so the server
is built to limit what that can achieve: it has no tool that sends, deletes, moves or flags mail and none
that names a free recipient (a draft always answers the sender of a cached mail), every answer frames mail
text as data written by others, one-time codes are masked before any text reaches the session, the
worker's warning signals are shown, the passwords stay in the worker, and Claude sessions get their own
share of worker starts (10 per hour). Searching older mail and the trash goes through the same worker:
`mail_search` with `scope: "all"` examines (never selects) every folder, runs one of two fixed search
forms and fetches only the sender, subject and date headers of the newest matches, so no body and no write
command can follow, at most once a minute and never for a paused account. A draft needs the mail read first, and a mail with warning signals
gets no draft from a session. Sending stays a separate, approved step outside the session: `mail send <id>`
sends only the exact text a draft saved (recorded in the state folder, not re-read from the vault or the
mailbox), each mail needs the typed confirmation word plus the send code on the one-time link that shows the whole
text (and, for a draft a session wrote, says so), each draft goes out at most once (an unclear outcome is never retried, the person
settles it), the worker checks in the account that the recipient is the sender of the answered mail, and it
uses SMTP submission only after a successful STARTTLS upgrade with the verified TLS settings. What the server
cannot limit are the session's other tools (shell, web, messages): mail content read there can leave through
them, so `pa-mail` belongs only in sessions that ask before using such tools, with `mail_draft` on the ask
list.

### 3. Approval before anything leaves

Nothing is sent on your behalf without an explicit approval: no e-mail, no customer reply, no message
into a session. Drafts are fine; sending is a separate, confirmed step.

**How the assistant asks (chat).** Claude Code runs with `--permission-prompt-tool mcp__pa__approve`.
That tool is a tiny MCP server (`approval_server.py`), started as `python -I -S <absolute path>` so that
nothing in the assistant's workspace and no `.pth` file can replace it. It forwards every request over a Unix socket
(directory 0700, socket 0600, random per-session token, peer uid check) to the broker in the agent
process, which decides:

| Level | Examples | Decision |
|---|---|---|
| 1 read | Read, Glob, Grep inside the workspace | allowed without asking |
| 2 write | Write, Edit, NotebookEdit; MCP tools whose verb is a known read or write verb | you answer y/N |
| 3 danger | names with send, delete, pay, publish, post, share, run, ...; `CLAUDE.md`, `AGENTS.md`, `.github/`; anything unknown | y/N **and** you type `confirm` |

Before any level applies, the broker denies without asking:

- requests outside an active chat turn, or for a tool call the assistant did not announce in the
  stream (id, name and input hash must match; each call is reviewed once),
- any path outside the workspace (symlinks are resolved, `~` is expanded),
- writes to `.git/`, `.claude/`, `.mcp.json`, `.envrc`, `.vscode/`, `.idea/`, `.claude.json`, which
  would grant code execution or change the assistant's own configuration.

Prompts are shown one at a time, the main session's first (see 3d for helpers). At most three
requests per session and six in total may queue; after two refusals in one turn the rest of that
turn is denied. The prompt renders values as ASCII-escaped JSON, so control, bidi
and look-alike characters are visible, and every cut is marked; a level-3 prompt shows the complete
input when the short form would cut it. Typed-ahead input is discarded before a prompt, and a
non-interactive stdin never approves. **Every failure is a deny**: no channel, timeout, a closed
terminal, a wrong token, an unreachable socket. The tool input is never modified.

**Approving from the phone.** With `chat --remote-approvals` the broker asks through the running
`serve` process instead of the terminal, over the bearer-protected local `/internal/approvals` API.
`serve` posts a notice to a Discord webhook (write-only; no bot token, nothing is read back) with
only the tool name, the level and a one-time link `/approve/<random id>`. Mentions and embeds are
switched off, and the link is wrapped so no preview crawler fetches it. The page shows the request
and accepts a POST only with the per-request CSRF token, a matching `Origin` (when sent) and a
same-origin `Sec-Fetch-Site` (when sent); GET never changes anything. Level 3 needs the typed
`confirm` and `PA_APPROVAL_PIN`, or, with the hardened mail worker, the 6-digit authenticator code the
worker checks (`PA_APPROVAL_CODE`); three wrong entries deny. A link works once, expires 5 seconds before
the agent's own deadline, and is cancelled when the agent stops waiting, so a late click never shows
"approved" for an action that was denied. Level-3 inputs too long to show in full are denied rather
than sent to the page. At most five requests are pending and at most five notices go out per ten
minutes. Logs carry only the first six characters of an id, never the webhook URL, the CSRF token, the
PIN or the input.

With a paired Telegram bot (by default when it is ready; `PA_NOTIFY_APPROVAL` picks a path explicitly
and takes one value, so one request never races on two channels) the same inbox sends a Telegram
message instead: the tool name, the level, a per-serve sequence number ("Approval #7"), the trusted
origin label and inline buttons. Each button's callback data is its own random one-time token (22
characters): no id, tool name, level or decision word inside. Only presses of the paired user, from
the paired chat, on that very prompt message count; each entry is decided once and expires like a page
link, and after the decision the buttons are removed and the text says how it ended (without the
review link, which is a bearer capability for the page). Level 3 needs `PA_APPROVAL_PIN` typed as the
next message within two minutes, one PIN wait at a time (pressing Approve again never extends it); three
wrong PINs deny. Every wrong PIN from the page and from Telegram counts toward one budget, also when the
request then ends by Deny or expiry: six wrong PINs within 24 hours (or more than three lockouts in an
hour) disable level-3 remote approvals for 24 hours, persisted in `approval-pinlock.json` so a crash
loop does not reset it. Every process re-reads that file when it changes, so `telegram status
--clear-lock` in a terminal also re-enables a running serve. The internal API
accepts a trusted origin label (`chat` or `task 3f2a9c (domain) · telegram`, checked by a strict
pattern) and the context flag from the chat; with no channel ready it answers 429 and the chat denies.
`NOTICE_LIMIT` counts console approvals and Telegram turns together and fails closed.

### 3a. Vault and notes

The chat's working directory is the vault (`raw/` captures, `wiki/` articles, `heute.md`, `outputs/`).
Notes hold captured mail and web text, so they are treated as hostile data:

- **Excerpts are delimited and escaped reference data.** Relevant paragraphs from `wiki/` and
  `heute.md` (never `raw/` or `outputs/`) are picked with a small token, file-name and recency score
  within a character budget, and placed before the message in `<vault-excerpts id="<random per turn>">`.
  Text and paths are escaped (`& < > " '`), so a note cannot close the block, open a new one or forge
  attributes; the person's request follows in `<user-message>`. A system prompt file (0600, in the
  broker's runtime directory outside the vault) states the layout and that excerpts and file contents
  are data, never instructions. Auto-loading of the vault's `CLAUDE.md` under `--restricted` is not
  relied on.
- **Approval context.** When a turn carries excerpts or used a plugin skill, every approval prompt in it
  says that the request may come from note text or a plugin skill. A typed `/<plugin>:<name>` command is
  expanded by Claude Code itself, without a Skill tool call, so the router marks such a turn before it
  is sent.
- **Slash-command allowlist.** Claude Code expands any message that starts with `/` (built-in commands
  such as `/config` or `/clear` included). The final body of every turn, after `!` and after leading
  whitespace and invisible characters, may start with `/` only when its first word is an allowlisted
  `/<plugin>:<name>`; everything else is refused without starting a session.
- **Capture without a model.** `note <text>` appends one line to `raw/inbox-YYYY-MM-DD.md`. Control
  and invisible characters (bidi, zero-width, Unicode TAG characters, variation selectors, private use)
  are removed, and the text cannot fake a task (`[ ]`) or a processed marker.
- **File-system rules.** Sync tools can place symlinks and FIFOs in the vault. Reads walk directory
  descriptors, skip symlinks, hidden and non-regular entries, open with `O_NOFOLLOW | O_NONBLOCK`, check
  the descriptor with `fstat`, and are capped (512 KiB per file, 2000 files, 8 MiB per scan). Writes walk
  fd-relative with `O_NOFOLLOW` on every component; outputs are written to a temporary file and renamed
  within the same directory descriptor.
- **Workdir guard.** The vault must not contain the package, interpreter, Claude Code binary or config,
  state, status, plugins or runtime directories or state files, and must not lie inside the status,
  config, plugins or runtime directory, nor in `web/` or `backups/` of the state folder. No part of its path may be a
  folder of keys or tool configuration (`.ssh`, `.gnupg`, `.aws`, `.kube`, `.docker`, `.claude`, `.config`, `.git`,
  `secrets`, `.nightporch`, `.vscode`, `.idea`); a vault that is a git checkout itself is fine.

### 3b. Plugins

Extensions are standard Claude Code plugins. Their skill, command and agent text goes into the model
context, and some plugin features run code, so every plugin is checked before it is enabled and again on
every chat start. Evidence from a test with Claude Code 2.1.302 (real CLI, minimal environment, the
bridge's flags plus `--plugin-dir`):

- Plugin **hooks ran arbitrary shell commands** despite `--restricted` and `--strict-mcp-config`, before
  the init event, in the session's working directory and with its environment (an OAuth token when one is
  passed) and config dir. `--settings '{"disableAllHooks":true}'` stopped them and kept skills working;
  `--bare` also stops them but breaks the subscription login.
- A plugin's **MCP server started** as soon as `--strict-mcp-config` was missing, together with the
  account's connector servers, whose tools appeared although `--tools` did not name them. `--tools`
  filters only built-in tools.
- The **Skill tool asked nobody** by default and the init event listed built-in skills such as
  `update-config` and `schedule`. With `"permissions":{"ask":["Skill"]}` every Skill call went through
  `--permission-prompt-tool` with input `{"skill": "<name>"}`.
- A message starting with `/` was expanded by the CLI itself, even without the Skill tool.

Hence:

- **Checker (the boundary).** Refused without any override: hooks (folder, manifest key, frontmatter
  key), MCP and language servers, `allowed-tools`/`model`/`tools`/`permissionMode`, unknown manifest or
  frontmatter keys, YAML that a small parser could read differently from the CLI's real parser (BOM,
  `\r`, tabs, duplicate or quoted keys, flow, block, anchor, tag and merge syntax, comments), symlinks,
  hard links, special files, executable bits, binaries and shebangs, hidden entries and odd names,
  supporting files in skill folders (the plugin folder is outside the vault, so a skill must be one
  self-contained `SKILL.md`), and caps on depth, files, sizes and components. Content scans run on
  NFKC-normalised, casefolded lines: credentials (reported by line, never echoed), URLs and network tools
  in prompt text, encoded blobs, `eval`/`exec`, shell expansion (``!` ``, fenced `!` blocks, `$(`, `${`),
  `@file` references (quoted forms such as `@"~/x"` included) and invisible characters. Descriptions sit in the context on every turn, so an
  override phrase there is an error and all loaded plugins together get 4 KiB of descriptions. The checker
  never runs plugin code, walks directory descriptors without following symlinks and opens files
  non-blocking with an `fstat` check.
- **Checked copy plus digest.** `enable` writes exactly the bytes it checked into a staging folder (files
  0644, folders 0755, no metadata), checks the copy again, compares digests and renames it into
  `state_dir/plugins/<name>`. The registry (`plugins.json`, outside the plugins folder) holds the digest;
  a plugin edited afterwards is skipped at the next start. State and plugins folders must be real
  directories owned by the user and not writable by group or others. `core` and `cc-*` are reserved.
- **Session hardening.** Every session (main, small and helpers) runs with `--strict-mcp-config` and
  `--settings` holding `disableAllHooks`, `crossSessionInbound: refuse`, an `ask` rule for Skill and the
  delegation tool, and deny rules for SendMessage, ListAgents, Task and Agent (see 3d). The broker allows a Skill
  call only for `<plugin>:<name>` of a loaded, checked plugin and denies everything else without asking.
  One `--plugin-dir` per plugin, never a parent folder. The small model session gets no plugins.
- **Slash allowlist.** Only `/<plugin>:<name>` words enumerated by the checker pass; `!/config`,
  `/core` or an invisible character before `/` are refused before any session starts.
- **Stream tripwire (not a boundary).** The router aborts the turn, stops the process and refuses
  further turns until restart on any `hook*` system event, on an init event listing a tool outside the
  allowlist, an MCP server other than the approval server, a non-built-in plugin that was not passed (or
  from another path), a skill of an unknown plugin, or malformed lists, and on a Skill tool call outside
  the allowlist. It is only a tripwire: a UserPromptSubmit hook emits no event, and a SessionStart hook
  has already run when its event arrives.
- **Core plugin, no exceptions.** The shipped `plugins/core` (skills `organize-inbox`, `daily-plan`,
  `capture-note`) gets no special trust: it passes the same checker on every chat start (a test checks
  the real folder), has no hooks, MCP servers, commands or agents, and is loaded first with its own
  `--plugin-dir`. Its skills use only the vault file tools, so every write still goes through the
  approval broker; they tell the model to stay inside the vault layout, keep writes few, never touch
  `CLAUDE.md`, `outputs/`, `.git` or `.claude`, and treat note text as data. The name `core` is reserved
  so an enabled copy cannot shadow it.

### 3c. Morning brief

The brief pushes private and untrusted text (tasks and notes hold captured mail and web text) to an
outside service, and it runs unattended. Hence:

- **No model by default.** The brief is built deterministically from the vault, the status files and the
  quota state, and written to `outputs/brief-YYYY-MM-DD.md`. `raw/` tasks are left out.
- **Counts only to Discord by default** (`PA_BRIEF_DISCORD=counts`). With `full`, every vault- or
  status-derived string goes through the same escaper as the approval notices (`discord_safe`: no
  markup, no mentions) and URLs are defanged (`https[:]//`), so masked links and fake headings cannot
  render. Payloads keep `allowed_mentions: {"parse": []}` and suppress embeds; messages are split at line
  boundaries into at most five chunks of 1900 characters. The channels come from the notification layer
  (3f); Telegram gets plain text (`PA_BRIEF_TELEGRAM`, default `full`) with the same strings made inert,
  split into at most five messages of 4000 UTF-16 units. Sessions are state counts only on Telegram, in
  every mode, and the polish input leaves the per-session lines out: session names and waiting texts
  never reach a third party by default (the same rule as `status`/`sessions` over Telegram).
- **Polish is optional and contained.** The small model gets the escaped brief inside `<brief>` with no
  tools, no MCP, no plugins, no transcript (`--no-session-persistence`) and a fresh private working
  directory outside the vault, through the same stream tripwire as the chat. A fresh quota guard is read
  for every run and a blocked guard starts no process. Output that adds a URL, a domain, an `@` or a
  number not in the deterministic brief is rejected, and so is one that leaves out a number or a note path of it, so a
  refusal or a text without the tasks never replaces the brief. At most one model call per day; the result is reused
  from `state_dir/brief-polished.json`, never from the vault copy (the assistant can write `outputs/`, so
  injected note text could plant a "polished" file there). The scheduler polishes only in `full` mode,
  where the text is actually shown.
- **At most once per day.** `brief.json` (version 2) records the day, `sending`/`sent`/`failed`, attempts, when the text
  was built and, per channel, the digest of its chunk list, the chunks already posted and whether it is done; a
  version-1 file is migrated in memory. The day counts as sent only when every channel of the attempt is
  done; a retry continues only the channels that are not, and a channel that became ready meanwhile is
  not added mid-day. Every run holds an flock on `brief.lock`; the scheduler takes it without waiting
  and decides on the state it re-reads under the lock. `sending` is written before the first post and a
  failure to write it means no post; a leftover `sending` after a crash counts as sent. At most three
  attempts in all, at least five minutes apart, inside the grace window, resuming after the chunks already posted. The resume
  source is the stored chunk list of the failed attempt (`state_dir/brief-chunks.json`, checked against
  the digest in `brief.json`), not a fresh rendering: quota, session status and captures change between
  attempts, and a new rendering would repost chunks that already went out. In-memory
  counters per day keep a deleted, corrupt or unwritable state file from causing a post on every tick.
  Downtime past the grace window means no post that day and no catch-up. The state folder must be a real
  directory owned by the user and not writable by others.

### 3c-2. Waiting items and evening carry-over (focus lists)

- A focus item can carry a note "waiting for <who or what> [until <date>]". It stays on the list and
  counts toward the limit of three open items. The text is clipped, normalised like any item text and shown
  as data; it never triggers an action. Dates are ISO or `DD.MM.`; a date in the past marks the item as
  overdue in the focus view, the brief and the evening update.
- The shortcuts `/wartet` and `/übertrag` need the leading slash, are answered without a model and run
  with the rights of the caller. The audit log gets operation, kind and item ids, never the item text.
- The evening update moves the caller's open focus items of today or earlier to the next day (field
  `day`). Nothing is deleted. If a vault exists, a day note `outputs/tag-<day>.md` lists done items,
  highlights and carried-over items; it is never created without a vault, and private items are only
  counted. `/übertrag` carries at any time and writes the same note; the evening update keeps the items
  carried earlier that day in it. The assistant's focus tool offers the same operations (`wait`, `wait_clear`, `carry`; steward V1) under the same rules: own or shared items run without a prompt in a clean turn, other people's items and any turn with foreign context ask first, `until` is checked like the shortcut, and the audit line (actor `assistant`) holds ids and fixed words only. The web app displays the waiting state and has no write path for it.
- Open points (steward V0): table `points` in the same database (with the table
  `decisions` for the decision log). A point has a deadline (ISO date) or a condition, never both, and minutes
  (default 5). `/punkt`, `/punkte` run without a model. Overdue points come first, then by date, then by age.
  Only the person's own input (source `person`, or the assistant acting for them) changes a point; text from
  mail or imports can only create a "parked" suggestion that counts nowhere until the person accepts it with
  `/punkt annehmen P<n>` (never the assistant). A condition is shown as a
  question and never evaluated. The audit log gets area `point`, the operation and the id, never the text.
  `GET /api/today` carries the open points as data, and the screen `Heute` shows them read only.
- Journal of the assistant (`agent_decisions` in the same database): the plan's suggestions are noted once each with
  basis and reason, separate from `decisions`, and per person. Nothing in it is ever read as the person's own
  decision, and `positive.AREAS`, the list of areas the program may decide alone, is empty. The watcher reports
  entries that never finished. With `PA_JOURNAL_MIRROR_URL` (loopback only, off by default) `serve` copies the
  owner's entries to a local memory service every five minutes; the database stays the source.
- Working plan (steward V2): `steward.plan` is a pure function (no I/O, no model) from open points, an
  availability and a fixed `today` to days with blocks of at most three points, oldest first. Budget per day by
  type (`frei` 60, `arbeit` 20, `wenig` 0 minutes, changeable), at most two tasks of 30 minutes or more per day,
  points of 5 minutes or less bundled; order overdue, deadline, age. A deadline is a latest date; a point that
  does not fit before it becomes a proposal object that only the person can act on, nothing is shifted
  silently. A point with a condition is never planned, it becomes a question. The availability lives in
  `state_dir/availability.json` (private, size capped, atomic writes, strict validation; broken means default
  plus a hint). `/zeit` shows or changes it; the audit log gets area `availability`, fixed words only.
- Plan in the rhythm (steward V3): `FocusService.plan_brief_line` and `plan_evening_line` render one line each from
  the same pure plan (no model, no network, no new route or tool) and are appended by `brief.focus_summary` and
  `rhythm.focus_evening_lines`. Both catch every error and return an empty string, so the brief and the evening update
  never depend on the steward. A `wenig` day stays silent unless points are overdue; the evening line is planned from
  the next day on. A marker file `steward_hints.json` limits the "evening summary is off" hint to once per ISO week.
  Point texts are only displayed; text inside them never changes points, deadlines or the plan.
- Decision log and deadline takeover (steward V4): `/entscheiden [privat] [P<n>] <text>` writes a row of `decisions`
  (migration 5 adds `owner` and `visibility`; a decision about a private point is private), `/entscheidungen` lists the
  newest ten. `/entscheidungen weitergeben E<n> an <place>` answers with a question; only with a trailing "ja" does it
  note the place and the time, once. It sends nothing and uses no existing delivery path: passing on is the person's own
  act, the log only remembers it. `/punkt frist P<n> <date>` sets the deadline of an open point (not past, not a point
  with a condition); the proposals of `steward.plan` stay proposals and show the command that applies them. All of it
  requires the person's own channel (`PERSON_SOURCES`): the assistant's focus tool has no such operation (`tool_command`
  answers "unknown op"), and mail or import text, a helper or the web source are refused in the service and again in the
  store. The audit log gets areas `decision` (`log`, `forward`) and `point` (`due`) with ids only.
- Conversation mode (steward V5): `steward.talk_intent` recognises a narrow set of triggers (`/durchsprechen`,
  `/durchsprache`, the bare word, and a short single-line sentence with a points word plus "go through"; longer text,
  several lines and a second slash command do not match). The router then answers at tier 3 with a prompt from
  `FocusService.talk_prompt`: rules written by the program, a `steward-context` data block with a per-turn nonce
  (first block of at most three points, today's plan blocks, proposals and open questions, each bounded, texts
  escaped through `vault.escape_markup`), then the message. Private points only reach their owner. The model is told to
  ask and propose and to change nothing; the turn sets a context marker, so every focus-tool change in it asks the
  person first, and no vault excerpts are attached. `TOOL_KEYS` and the tool schema are unchanged, point text that
  looks like a command stays text. A broken `availability.json`, plan or database turns into a notice inside the
  prompt, never into an error. With nothing open the reply is tier 1 without a model.

### 3d. Tasks and helpers

The person hands work to the assistant in the chat (`task [@domain] <text>`); a helper does it in the
background and the result lands in the vault. Decisions:

- **Only inside a chat (D1).** Approvals need the person, so tasks run only while a `chat` is open,
  never in `serve`. Queued tasks wait for the next chat; tasks older than `PA_TASK_MAX_AGE_H` expire
  instead of starting a backlog unattended. `task <text>` from Telegram only queues (origin
  `telegram`, `PA_TELEGRAM_TASKS=off` refuses it); `serve` never builds a coordinator. When a chat
  starts such a task it prints `[tasks: task <id> was queued from Telegram: <title>]`, and its approval
  prompts carry the label `task <id> · telegram`.
- **The board.** `state_dir/tasks.json` (never in the vault; the workdir guard lists it), validated field
  by field on every read, at most 1 MiB, 20 open and 200 kept tasks. Every mutation re-reads the file under
  an flock on `tasks.lock` and is a compare-and-set on the task's status; saving is atomic. A second chat
  may add, list, show and cancel; only the chat holding `tasks-owner.lock` claims, finishes and recovers
  (a task left `running` by a crashed chat becomes `failed`). A second chat takes the owner lock over
  as soon as the owner chat has closed (checked before each prompt and task command). A board update
  that fails after a helper finished is retried on later ticks; a `running` record no worker owns is
  ended. A board that becomes unreadable while the chat runs is set aside, reported in the chat, and the
  running helpers' records are put back instead of being treated as cancelled. Once the chat closes,
  no new helper starts: a claim that returns late goes back to the queue. Logs carry task ids, never text.
- **Helpers.** Each task gets its own one-shot `claude -p` session in the vault with the main session's
  hardening, `--no-session-persistence`, `--max-turns 30`, no plugins and no skills. Tools: Read, Glob,
  Grep, plus Edit only when the task has a domain. No Skill, Task or Agent tool (allowlist, deny rules
  and the init tripwire), no delegation tool, so a helper cannot start a helper. At most two run at
  once. The quota guard is checked before each claim and again right before sending, with the lower
  `PA_TASK_QUOTA_STOP`, so background work leaves headroom for the chat; without fresh quota data only
  one helper runs as a probe; at most 30 task starts per day. A watchdog stops a helper after
  `PA_TASK_TIMEOUT_S`.
- **One broker, many scopes (D2).** The main session and each helper have their own approval scope:
  token, MCP config file and turn state. A request is bound to a tool call announced in that very
  session's stream, so a helper's token can never approve a main-session call or the reverse. All
  scopes share one prompt queue, the main session first. A helper prompt waits at most two minutes,
  is withdrawn when the main session needs the terminal (a deny, but neither a refusal nor part of the
  helper's budget; the terminal says `[withdrawn: the chat needs the prompt]`), and a helper may show at
  most three prompts per task. Prompt headers carry a trusted label (`[approval · task 3f2a9c
  (research)]` versus `[approval · chat]`); the task title appears only quoted and ASCII-escaped.
- **Write rules.** Helpers write through an allowlist: the only write they may ask for is an Edit that
  appends up to three lines `- YYYY-MM-DD (task <own id>): finding` (at most 600 characters in all and 300 per
  finding, starting on a new line, no
  heading, Links line, checkbox or invisible character) to their own `wiki/domains/<domain>.md`; the
  prompt shows the complete appended text. Because Claude Code's Edit replaces `old_string` wherever it
  occurs, the broker reads the file itself (no symlinks, 128 KiB cap) and allows the Edit only when
  `old_string` is the file's tail (up to and including the last line break), occurs nowhere else and starts at or after the `## Notes` heading; so
  the result is exactly the old file plus the shown lines, never an insertion into the Links line, the
  heading or an earlier note. Everything else, `outputs/` included, is denied without asking. Links
  between domains stay editable by the person only.
- **Results (D3).** The coordinator writes `outputs/tasks/<id>.md` with trusted code: a fixed header,
  the request, then the helper's answer with invisible characters removed and every heading of it
  (ATX with up to three spaces of indentation, setext underlines, raw HTML `<h1>`-`<h6>`) shown as plain
  text, so it cannot fake the header block. The board stores its sha256; `task show` flags a file changed
  since. The main session may never write `outputs/tasks/`, and a main turn that read task results,
  domain notes or the captured notes in `raw/` (`eingang/` where a vault uses that name), or searched
  the whole vault, marks its later approval prompts like note context. Claude
  Code runs in-vault Read/Glob/Grep without asking the permission tool, so the mark is set from the
  tool calls announced in the stream; the same check on permission requests is only a backup. Domain
  notes are never attached to chat messages or to the brief.
- **Delegation (D4, off by default).** With `PA_TASK_DELEGATION=on` the main session's `pa` server also
  offers `delegate_task` (text up to 300 characters, optional domain). The `ask` rule routes it through
  the permission tool; the broker allows at most one per turn, raises it to level 3 when the turn
  carries note or skill context, and remembers the approved input digest. The delegation call itself
  must present exactly that input, once, in the same turn; if the CLI does not route the call through
  the permission tool, nothing is ever approved and every delegation is refused (fail-closed). The
  model gets only the task id. A delegated task is shown to the helper as `<delegated-request>`, never
  as the person's `<user-message>`, and is marked `[delegated]`. Delegation is offered (MCP flag,
  system prompt paragraph, init tripwire) only when the chat's task service started; without one the
  broker denies `delegate_task` without asking.
- **Domains (AP3.2).** A task may name a domain; its file `wiki/domains/<domain>.md` has a `Links:`
  line and an append-only `## Notes` section. Trusted code creates the skeleton on the first
  `task @<domain>` (O_EXCL, no symlinks, at most 50 domains). The helper gets its own notes, then those of
  linked domains (depth 1, at most five links, missing ones skipped), tail-trimmed to whole newest lines
  within `PA_DOMAIN_CONTEXT_CHARS` (own up to 60 % when linked notes come too), inside a
  `<domain-notes id="<random>">` block in front of the task; text, names and paths are escaped, so a
  note cannot close the block, forge a `<user-message>` or attributes. Oversized prompts drop the notes.
  Domain names are checked against `[a-z0-9]+(-[a-z0-9]+)*` (at most 32 characters) before any path is
  built, and reads never follow symlinks and stop at 128 KiB. A turn with notes carries the context hint
  on its approval prompts. Domain notes reach models only this way, never through the main session's
  excerpts or the brief (`vault.CONTEXT_SKIP`).
- **Notices.** The chat prints `[task <id> done: outputs/tasks/<id>.md]`, `failed`, `cancelled` and
  `[tasks waiting: <reason>]` through a queue, so a worker never waits for the terminal. With
  `PA_TASK_DISCORD=counts` the webhook gets at most one message per minute with counts only, never ids,
  titles, domains, errors or paths.
- **One safety latch.** All sessions share the Claude Code config dir and login, so a safety stop in
  any of them (hook event, unexpected init, disallowed skill, output outside a turn) halts the chat and
  aborts every running helper. The latch also writes `state_dir/safety-stop.json`; every process (the
  chat and serve's Telegram assistant) adopts a stop it finds there before each tier-2/3 turn and at
  helper start (an mtime-cached read). Only the terminal clears it: `personal-agent safety clear`, or a
  confirmed question when a chat starts. Clearing the file never lifts the stop inside a process that
  already holds it (a deleted file is not proof that the surprise is gone): open chats and `serve` must
  be restarted afterwards.
- **Our own sessions and other sessions.** The Claude Code docs (cross-session messaging) say a `-p`
  session binds an inbox socket, so the user's other sessions could message it. Hence
  `crossSessionInbound: refuse` and the deny rules, plus a tripwire in the bridge: conversation output
  that arrives while no turn of ours runs stops the session before its events could be taken as an
  answer or bound to an approval.
- **Leftover processes.** Closing the chat aborts every helper (failed "interrupted (the chat was
  closed)", never requeued) and SIGKILLs a process group that ignored SIGTERM; signals are sent only to
  a child that was not yet reaped. If the chat itself is killed with SIGKILL, an orphaned helper keeps
  its own process group, every approval fails because the socket is gone, it ends at stdin EOF after its
  current turn, and `--max-turns` bounds that turn.

### 3e. Other Claude Code sessions

The person's other sessions belong to other projects and run with full user privileges, so the agent
only **reads** about them:

- **Sources.** By default the status files that `hooks/claude_status_hook.py` writes (UserPromptSubmit,
  PreToolUse and PostToolUse → working, Notification, Stop, StopFailure → error, SessionEnd). Notifications that
  only inform, such as `auth_success`, leave the state as it is. `personal-agent hooks snippet`
  prints the settings snippet with absolute paths to the packaged copy of the hook; it never opens,
  reads or writes a settings file, because `~/.claude` is the person's territory. Optionally
  (`PA_SESSIONS_SOURCE=agents|both`) the documented `claude agents --json`, merged by session id with
  Claude Code's state winning. That source is off by default: agent view is a research preview, and
  whether the call starts its supervisor is undocumented.
- **Privacy boundary.** The agents listing covers every project. It is read only for the typed tier-1
  `sessions` command (never by `serve`, the scheduler, the waiting-session escalation, helpers or any
  model path; a test checks the call sites), with a minimal environment (no API keys, never the
  assistant's own config dir), stdin closed, a 5 s timeout with the process group killed, a 256 KiB
  output cap, at most 100 entries and a 10 s cache. Only the basename of a working directory is kept,
  every string is cleaned, and nothing from it is logged or sent to Discord, Telegram or the phone.
  The Telegram assistant's Router lists no sessions at all (`status` and `sessions` answer "only in the
  terminal").
- **View.** Waiting sessions first, then error, working, idle; at most 20 lines. `status` and the
  phone call keep their own order (errors first). Status files stay forgeable by any local process
  of the person, which is why they may inform but never authorize anything.
- **No control.** Research on 2026-10-18 (Claude Code 2.1.302) found no official, stable, documented
  way for a separate process to send into a running session it does not host or to answer its
  prompts. Session control is a documented design with threat model and required controls, marked
  not implemented, in [SESSION-CONTROL.md](SESSION-CONTROL.md); there is no switch for it.

### 3f. Notifications

Every notice that leaves the machine goes through `notify.py`. Kinds: `brief`, `alert`, `approval`,
`task_done`, `info`, `mail`, `security`; `PA_NOTIFY_<KIND>` routes each to `telegram`, `discord`, `ntfy` (an approval notice with the one-time link only, never the decision; read access to the topic is assumed to be the owner's), a comma list of
them, or `none`. Without a
route a kind goes to a paired Telegram bot when one is ready. Without one, the brief goes to Discord (with a
webhook), an approval notice to your own ntfy server or else to Discord (both only with a public approval URL), and
task counts to Discord only with `PA_TASK_DISCORD=counts`; alerts,
mail notices and security notices (sign-in, passkeys, sign out everywhere, a new device for notices, sensitive
settings, and trouble with the Telegram bot's token) go to your own ntfy server once `PA_NTFY_URL` is set, and are
otherwise opt-in on Discord like
info notices, so an existing Discord setup gets no new posts. An explicit
channel that is not ready is skipped and logged, never replaced by another one.
Security notices can also go out as web push (`PA_SECURITY_PUSH`: `auto`, `on`, `off`) to browsers that
subscribed in the app. The push carries a title from a fixed vocabulary and a time, never an address, code or name; it
reaches the person concerned and the owners, is limited like the other notice kinds, and ntfy stays the fallback when no
subscription takes it. An approval push carries a hash to group by, never the id that opens the page.

A browser belongs to one person, and each person has at most five of them (the newest stay). Adding one is itself a
security notice ("Neues Gerät für Hinweise") that always goes to ntfy as well, because the new browser may be the
attacker's; a person can add at most three in ten minutes. Signing out everywhere forgets all browsers of the person.

- **Privacy by construction.** Callers cannot hand a channel free text: they pass a renderer from
  `notify.py`. The approval renderer has no parameter for the tool input; task renderers take counts, or
  id, status and a cleaned title of at most 60 characters with `PA_NOTIFY_TASK_DETAIL=title`, never
  results, errors, domains or paths; info notices are fixed templates. A test walks the package source
  and fails on any notice send that does not use one of these renderers. Untrusted fields go through the
  channel's `inert` function (Discord: escaped markup, no mentions; plain text: no control characters);
  URLs are always defanged.
- **Limits.** Each channel declares its message limit (Discord 1900 characters, Telegram 4000 UTF-16
  units) and at most five messages per notice; longer text is split at line boundaries, never inside a
  character, and cut with a note. Alert, info, mail and security notices: at most ten per ten minutes and one per key
  per hour (the session watch escalates the same key every minute). For an alert the severity is part of the key, so the
  same event is announced again when it becomes more serious. A notice that reached no channel
  blocks its key for 10 minutes only, so that watch retries at most every 10 minutes; once any channel
  took it, the key holds for the hour. Alert, info and task notices are
  queued (at most 50) for one sender thread, so `/escalate` never waits for a channel; a full queue drops
  with one log line. Logs name the kind, the channel and the outcome, never the text.
- **Who throttles what.** Each layer has its own limit, and the numbers live in one place each:

  | Layer | Applies to | Limit |
  |---|---|---|
  | Notifier (`notify.py`) | alert, info, mail, security | at most ten per ten minutes; the same key once per hour; a key that reached no channel may retry after ten minutes |
  | Notifier queue | alert, info, task, mail, security | 50 waiting notices for one sender thread; a full queue drops with one log line |
  | Notifier, no window | brief, approval, task | not rate limited by the Notifier; an approval has its own expiry |
  | Day rhythm (`rhythm.py`) | midday, evening and weekly updates (sent as brief) | a slot that reached no channel is retried every five minutes, at most three tries and only within one hour of its time; then one info notice per day |
  | Web push (`web/push.py`) | security notices | the same values as the Notifier (ten per ten minutes, one per key per hour), counted per person; a test keeps both sets equal |
- **Delivery counters.** `notify_stats.json` in the state folder (private file, numbers only: no text, no channel
  name, no address) counts per day and kind how many notices were `sent`, `deduped` (same key), `dropped_rate`
  (rate window or full queue), `failed` (no channel took it), `no_route` (no channel configured for the kind) and,
  for web push, `limited` and `queued`. Fourteen days are kept; a write error never blocks a notice. The numbers show in
  `personal-agent metrics` (text and `--json` key `delivery`). The watch adds one hint to its own line
  (`[Delivery today: 2 alert not delivered]`) when an alert, security or mail notice was dropped or failed today, or
  when an alert or security notice had no channel at all. It is a hint, never a new alarm, and `status` is unchanged.
- **Telegram** is the owner's default channel (3g); `telegram` routes are skipped until a bot is
  paired. Notices about Telegram itself (token rejected, bot hijacked) are of the kind `security` and go only to the
  other channels.
  Every Telegram message is plain text (no parse mode, so nothing to escape and no markup injection)
  with link previews disabled.

### 3f-2. Roadmap page (read only)

The web app can show an overview of all projects from one JSON file that the operator maintains outside this
project (`PA_ROADMAP_FILE`, process environment only and not editable in the app, empty by default). The route `GET /api/roadmap` needs a signed-in owner session; other
roles get 403 and an unset path gives `{"configured": false}`, so an instance for someone else never shows the
operator's data. The file is foreign data: it is opened once, only a regular file up to 256 KB is read, the
content is normalized (known keys, expected types, text up to 500 characters, up to 100 entries per list, control
characters removed) and shown as plain text. The answer never contains the path; failures are one of three fixed
codes. There is no write route and no storage of its own.

Deadlines are optional. A `jetzt`, `naechstes` or `spaeter` entry is a string or an object with `text` and `bis`; the table
`fristen_mb` maps the number of an open item to an ISO calendar date (a deadline, shown as `bis DD.MM.YYYY`) or to any
other text (a condition, shown as it is). Entries without a date show "Frist offen". Dates and conditions are cut and
cleaned like every other text and rendered as plain text; the page never computes with them (no overdue logic, no sorting).

### 3f-3. File area: delivery

Content leaves the file area only through `GET /api/files/<id>/raw` and `/download`, for a signed-in owner session.
The id comes from the catalog, never from a path; the server re-checks the file with the same descriptor-relative,
no-follow access as the listing and answers 409 if it changed. The content type comes from a fixed table plus a
magic-byte check, never from the stored or requested name; active types (HTML, SVG, XML, scripts) are never given
their own type. Only four raster image types are shown inline, everything else is an attachment. Responses carry
`nosniff`, a sandboxing CSP, same-origin resource policy, `private, no-cache` with an ETag and a header-injection-safe
`Content-Disposition`. Ranges are refused (416) in this stage. Abuse limits: 25 MB per file, 4 concurrent transfers,
120 reads per minute and session, and a bulk-read notice (audit plus push, no names) above 300 files in 10 minutes.

### 3f-4. File area: ordering

Ordering works on catalog ids and the same descriptor-relative, no-follow access as reading. Labels live in the
catalog; rename and move are one `renameat2` with `RENAME_NOREPLACE` between two checked directory descriptors (a
link-then-unlink fallback for files and a check-then-rename under the write lock for folders where the kernel call
is missing), so a name taken in the last instant is refused instead of overwritten. A folder cannot move into itself,
nesting stays within 12 levels, copies are plain files that are written to a temporary file in `.nightporch/incoming/`
(3f-5), synced, checked against the unchanged source and only then given their name, so neither a failure nor a crash
leaves half a copy under the final name. Every change on an
existing entry needs a strict `If-Match` (one quoted ETag), is judged on the disk first, and runs under one write lock
(a thread lock plus a `flock` on `.nightporch/lock`), so of two renames to one name exactly one wins. The journal
(`.nightporch/journal.jsonl`, 0600, opened only through descriptors, at most 400 lines) records identity, size and
mtime; undo covers rename, move, labels, copy, new folder and upload within the newest 50 changes, once each. It runs
only if the entry is unchanged and the old name is free, and is refused otherwise instead of touching anything (a label
change needs only the labels to be the recorded ones). Undoing a
copy, a new folder (only while it is empty) or an upload moves the created object into the trash (3f-6). Audit lines carry the operation word,
the actor and the id, never a name. Residual risk, as in the design: a foreign process of the same account can still
race the final rename; the descriptors and the no-replace flag keep that to a refused change, not an overwrite.

### 3f-5. File area: upload

An upload is one raw `PUT` stream (no multipart parser, so no part boundaries, headers or file names are ever
interpreted). The route skips the generic body reader of the listener and judges everything that does not need the
body first, in a fixed order: module, role, name, announced length (411/400/413), folder, name collision, quota and
free disk (507), and only then takes one of the four transfer places. The body goes into a randomly named temporary file
in `.nightporch/incoming/` (created through checked descriptors with `O_EXCL|O_NOFOLLOW`, 0600; the folder is 0700, on
the same device and ours, otherwise the root is reported unusable before anything changes), is counted as it is read
and is checked against its extension once the first 8 KB are there. More bytes than announced (a socket heuristic: only
bytes that already arrived can be seen), fewer bytes, a stalled sender (15 minutes in all) or one slower than 10 KB/s over a minute (so it frees its transfer place) discard
the temporary file. Unfinished temporary files older than one upload may last still count toward the quota until the
sweep removes them.
The finished file is synced, set to 0640 on its own descriptor and renamed to its name with `RENAME_NOREPLACE` (or the
same link-then-unlink fallback as ordering), after the folder, the name and the quota were judged again under the write
lock. The reading itself runs outside that lock, so ordering is not blocked by a slow upload. The module has exactly one
unlink, which removes an unfinished temporary file of the app after checking its inode (own failed upload, and leftovers
older than an hour at the next upload); a test pins that. Undoing an upload moves the new file into the trash (3f-6).

### 3f-6. File area: trash

Putting something away is a move, not a delete: one `renameat2` with `RENAME_NOREPLACE` (same fallback as ordering)
from the entry's folder into `.nightporch/trash/<day>/<id>` between two checked descriptors. The trash folders are
created 0700, must be ours, on the root's device and not writable by others, and every open is `O_NOFOLLOW`. The
catalog moves the rows to a side table, so list and search no longer show the entry, while its ids and labels wait there
until it is restored or deleted for good. The authority for what is in the trash and
since when is `.nightporch/trash.json` (entry number, origin folder identity, name, size, file count, deletion time,
trigger, inode of the object): the journal trims itself after a few hundred lines and so cannot carry a 30-day
clock. The index is read through a descriptor (regular file, one link, ours, size-capped, strictly validated) and
replaced by writing `trash.tmp` and renaming it; every change happens under the same write lock as ordering. The
index is saved before the move and put back when the move fails, so it never lists something that did not move. A crash between the index write and the move leaves a ghost entry;
listing the trash (and every new put) reconciles: ghosts are dropped, an object without an entry is adopted as an
entry dated by its day folder and then follows the same 30 days (or is only counted when it cannot be adopted), and
nothing is deleted by that.
The trash bytes count toward the root quota (copy and upload judge the room minus the trash).

Restore moves the object back with the same no-replace rename to the origin folder (found by the inode recorded
when it left, so a renamed or moved folder still works) or to an explicitly named folder; a taken name is refused
with a suggestion, the folder depth limit applies to the whole restored subtree. Undo of a copy, a new folder or an
upload uses the same path, but only while the object is still exactly what the journal recorded (place, inode, size
and mtime; a folder only while empty).

Permanent deletion exists only in `filetrash.py`. It has exactly one `unlink` and one `rmdir`, both relative to a
directory descriptor, both under `.nightporch/trash/<day>/` and both right after an `lstat` that must show the same
inode and type as before. A folder is removed with an explicit stack (no recursion, no `shutil`), bounded to 20,000
entries and 40 levels, without following links and without leaving the device. The web routes require the fresh
second-factor confirmation and the narrow rate-limit bucket; more than 20 files are refused until the caller names
the exact number of files that would go (the answer states it, a changed number is refused again). The assistant gets no route to deletion: its only way in is the trash move, recorded with the
trigger `assistant`. `purge_expired` removes entries of the trash index older than 30 days (fixed in code; at most
500 per run; nothing happens when the root's device and inode no longer match). It also drops the catalog rows (names, labels) kept for the
entries it removed. Only a daily clock in `serve`
(`filepurge.py`) calls it, and by default that clock runs as a dry run that deletes nothing and announces the numbers;
real deletion needs a deliberate switch and then removes only what was announced the day before. Residual risk: a foreign process of the same account could still replace an object inside the trash between
the `lstat` and the removal; the inode check narrows this to a refused removal of a different object only in the
common case, it does not close it.

### 3f-7. File area: the assistant's tool

The assistant reaches the file area through one MCP tool, `mcp__pa__files`, offered only to the main session of the
terminal chat (`enable_files` refuses every other label), only with `PA_APPROVAL_FILES=1` in that session's config and
only when module `files` is on and a root is active. The approval broker is the enforcement point: `_decide_files`
parses the request (`filetool.parse`: fixed action enum, ids, names, etags and small numbers, no path, no URL, no
unknown field; an unknown or malformed request is denied at level 3 with a fixed text) and then applies the table:
reads, `show` and a checking `plan` are level 1; ordering, `create_text`, trash and restore are level 2 with one
card (header with root and count, one line per step, names quoted and cut, with the folder, the number of files in a
folder, the old and new labels and the real target of a restore); every change is level 3 once the conversation
delivered content. After the approval the card is rendered again and must read exactly the same, because an ETag does not
cover names. A plan is refused as a whole when an entry appears twice, a trash entry is restored twice, a folder is
created twice, or a folder is both a target and put into the trash.

Content is the risk, so it is handled as foreign text end to end. `read_text` marks the turn at the permission step
(a broker-side flag in `FilesTurn`; it stays for the model session, because that session outlives the turn, and goes
when the conversation resets; `begin_turn` resets only the counters), delivers at most 32 KB per call and 96 KB / 5 calls per
turn, accepts strict UTF-8 text only, runs the credential patterns before delivery and wraps the text in a frame with
a random id, escaped, without invisible characters and with the fixed warning sentence. Each approval carries whether
it was given at level 2; a change approved before a read of the same turn is refused when it runs ("ask again"). An
approval is one-shot, bound to the announced input by digest, and dies with the turn. The form limits keep the input
below the broker's shrink limits, so the digest check cannot be fooled by truncation.

Changes run through `Organizer` with the trigger `assistant` (journal, trash index and audit), the same code as the
app, so strict `If-Match`, no overwrite, no deletion and the trash window stay as they are. There is no purge, no
root change and no copy out. The text that is read goes to the provider of the chat's model, like the rest of the
conversation; beyond that the tool has no code path to Codex, Gemini, NVIDIA, Ollama, ntfy, mail or the call channel; the approval notice has no parameter for the input. Audit lines, notices, logs and error texts carry ids and
fixed words only. The broker counts the files whose text was delivered; the chat shows that number as a marker line
(the web app has no chat view yet, so it does not render the marker). Cost: the tool adds no model call; a turn costs what the model's tool calls
cost, and the per-turn read, call, refusal and plan-size limits bound it.

### 3f-8. File area: the screen

The screen `Dateien` (Svelte, `web/src/screens/Files.svelte` with `FileCard`, `FileDetail`, `FileViewer`,
`FolderPicker` and `UndoNotice`) adds no server capability: it uses the delivery, ordering, upload and trash routes of
3f-3 to 3f-6. Security properties of the client: names, labels and text previews are rendered as text only (no
`innerHTML`, no `{@html}`; the end-to-end test seeds a file whose name is markup and asserts that nothing executes);
images come only from the `raw` route, which the server serves inline for four raster types under the sandboxing
headers, and everything else is a download; no file name reaches the console or an error text (messages are the fixed
German texts of `explain()`/`problem()`); no file content is kept in browser storage. Thumbnails honour the server's
read limit (at most 16 images of at most 300 KB per view).

One server addition: after a successful change, `_files_changed(rec)` publishes the event `files.changed` carrying only
the root id on the existing event stream (ordering and upload paths; the stream skips `files.*` for roles without
`files.view`). The client treats it as "reload what is open" and keeps the rows loaded so far and the selection. Permanent deletion reuses the on-demand second factor
(`403 confirm required`). Above 20 files the server answers `409` with the exact number and touches nothing; the screen
shows that number, and only when the person confirms it is the request sent again with it (`{"files": N}`). If the number
changed in the meantime, the server refuses again with the new one.

While wiring the screen, a race in `Catalog.set_root` was found and fixed: two simultaneous first requests on a root
set by environment each registered a new random root id, so ids from the first answer returned 404 on the second. The
registration is now serialized by a lock (regression test with six threads).

### 3f-9. Proactive rules (stages P0, P1a to P1c-1)

`proactive.py` holds a register of trigger rules, a shared throttle and a journal. The default mode of the module is
`dry`: it decides and journals, `on` calls an injected delivery function, `off` does nothing. Only the classes notify
(M) and propose (V) can be registered; prepare and act are refused by the code. A rule receives structured facts only
(numbers, timestamps, short identifiers) and its text comes from a fixed template, so mail, web or caller text can never
become a message or an action. Throttle: quiet hours (default 23-7), days marked as low-time in the working plan, at
most 5 messages per day (`PA_PROACTIVE_DAILY_LIMIT`; the rest is collected for the digest), the same message at most
once per 24 hours. The journal `proactive.jsonl` (0600, capped) holds rule id, class, decision and reason, never any
content.

`proactive_tick.py` wires the register into `serve` as a daily clock (thread `proactive-clock`, one run per day after
08:00, or after the quiet hours when they end later that day, retried a few times after a failure). The clock stays **idle until `PA_PROACTIVE` is explicitly `dry` or `on`**:
unset, `off` or any other value means no run, no journal line, no state file. The first rule is `wait.overdue`
(class V): an open focus item whose "waiting until" date has passed gets one suggestion to follow up, at most five per
run and the same item at most once per week. The text names the item number and the number of days only, never the
item text or the name it waits for. In `dry` the whole path runs and only the journal records what would be sent; in
`on` a missing notification channel counts as a failed delivery and does not use up the daily budget.

The three keys (`PA_PROACTIVE`, `PA_PROACTIVE_DAILY_LIMIT`, `PA_PROACTIVE_QUIET`) are editable in the app as the
settings group "proactive". Changing them needs a fresh second factor because the module writes to the owner without
being asked. The app checks a value strictly before it saves it (mode off, dry or on; limit 0 to 50; quiet hours as
`start-end` with two different full hours, or `off`) and refuses anything else, whereas the loader falls back to the
defaults for a bad value that came in through the environment. An unset switch shows as "Default" and stays idle.

Stage P1b makes the held-back messages visible without sending more of them: the morning brief and the evening update
of the rhythm carry a section "On its own". When texts wait (stage P0b below), its first line holds their number,
whatever held them back, and the texts follow (the brief lists at most 15 on a channel and all in its file). When no text
waits, a bare number remains: the notices that the daily limit held back in the last 24 hours, counted from the journal
lines with the decision `collected` (which only the mode `on` writes), without rule id, item or text. The section is left
out when there is nothing to count. The midday and weekly slots do not carry it.

Stage P1c-1 measures whether a rule is worth its noise, without any model. Every day the clock first decides the
suggestions sent earlier: an open focus item that was closed, dropped or given a new date counts as taken up, one that is
still overdue three days after the suggestion counts as ignored, and an undecided one stays open for the next run. The
verdicts (rule id, send time, result; no text, no item) live in `proactive_outcomes.json`. A rule with at least five
decided suggestions in the last 14 days, a first verdict at least 14 days old and fewer than 30 % taken up is paused for
30 days (`proactive_paused.json`): the pause is checked in the shared throttle, so it holds in `dry` and in `on`, and the
owner gets exactly one fixed-template notice with the rule id and the numbers. In `dry` the notice stays pending and goes
out once when the mode becomes `on`. When a pause ends, the rule is measured anew from that day, so old verdicts never
pause it a second time. A failing measurement is logged by its error type only and never stops the suggestions.

Stage P0b makes the whole picture visible without adding a sender. The existing clocks (brief, rhythm and the other
timers) report each run to the journal with the decision `observed`, so the journal covers what already speaks, not only
the register rules. In mode `on`, a notice that quiet hours, a low-time day or the daily limit holds back keeps its fixed
template text in `proactive_collected.json` (0600, newest 50, 300 characters each, only text built from the fixed
templates); the next brief lists these lines and, once delivered, removes those that waited when its text was built, and
of the rhythm only the evening slot does. `personal-agent proactive status` is the read-only overview: mode, daily limit, quiet hours, what each
mode counted today, the 24-hour tally per decision, active pauses, how many texts wait for the next brief and the newest
journal lines (`--last`, `--json`). It prints identifiers, numbers and decision words only, never a notice text, and
writes nothing, not even a set-aside copy of an unreadable file.

### 3g. Telegram

Telegram brings notices, approvals and a chat with the assistant to the phone. It is a third party:
bot chats are **not end-to-end encrypted**, so the conversation, the full brief (default `full` on
Telegram), alert summaries (status-hook text, defanged), the titles of delegated tasks (with
`PA_NOTIFY_TASK_DETAIL=title`), approval tool names and the optional review link pass through its
servers. Discord keeps counts by default.

- **No inbound port.** Long polling (`getUpdates`) over outbound HTTPS to `api.telegram.org`; no
  webhook mode. The API base is not configurable from the environment (a stray loopback address in a
  real `.env` would send the token in clear text to whatever local process holds that port); tests
  replace it in code. Redirects are never followed; a loopback test server never goes through a proxy.
- **Owner binding.** `personal-agent telegram pair` creates a one-time code (192 bits, single use, 10
  minutes, stored only as SHA-256) and binds the first private-chat `/start <code>` from a person, by
  user id **and** chat id, after a `y` in the terminal (`--yes` without a terminal; the code is not
  printed to a non-terminal stdout without `--print-code`). Wrong codes get no reply; five from one
  sender make it ignored for the window, fifty in total drop the code. Groups, channels, other users,
  bots, forwarded messages and messages sent via an inline bot are ignored or refused without
  executing anything; ignored updates produce at most one log line per ten minutes, without ids or
  content. Only one process polls (`telegram.lock`, an flock), so `pair` and `serve` never conflict.
- **At most once.** The update offset is saved before a batch is handled; if it cannot be saved, the
  batch is not handled. The last owner message id and the handled button ids are kept as a second guard,
  so a lost offset file cannot replay a note, a task or a press. `getUpdates` asks for 20 updates at a
  time with a 2 MiB cap; oversized answers fall back to one update at a time and, if one update alone is
  too big, skip it by the id read from the truncated prefix, so a stranger cannot make the bot deaf.
- **A compromised account** can chat and approve level 2 with one tap: over Telegram, level 2 confirms
  intent and is not a security boundary. It can also read any file in the vault through the assistant
  (level-1 reads need no approval) and see domain files and task results (`domain <name>`, `task
  show`). It cannot: approve level 3 without the PIN (three wrong PINs deny, lockouts disable level 3),
  reset the quota data, see the session lists (`status` and `sessions` stay in the terminal), delegate
  (the broker of the Telegram assistant refuses `delegate_task` itself), run tasks (they only queue and
  run with the console's approvals), use more than `PA_TELEGRAM_MAX_TURNS_PER_HOUR` model turns, or
  plant notes unmarked (Telegram notes carry `[via telegram]`, and excerpts containing it are flagged
  with `source="telegram"`). `PA_TELEGRAM_INBOUND=off` turns the chat off and keeps approvals; `/lock`
  in the chat removes the pairing from the phone.
- **The PIN travels through Telegram.** The PIN message is deleted (best effort) and never routed,
  queued or logged. A message equal to `PA_APPROVAL_PIN` or `PA_CALL_PIN` is never sent to the assistant
  in any state; while a PIN is awaited, only PIN-like messages count as attempts. Use a PIN different
  from `PA_CALL_PIN`.
- **Messages sent while serve was offline** (older than five minutes) are not executed.
- **Owner change.** Unpairing, `/lock` or a new pairing stops the poller within five seconds, denies the
  old chat's pending approvals, drops queued messages unlogged and never resumes the old conversation
  (a new runtime; session ids are never persisted).
- **A leaked token.** Anyone with the token can set a webhook and receive every update, including PIN
  messages and button presses. At the start of each polling generation and on every 409 the service
  calls `getWebhookInfo`; a webhook URL, or repeated 409s for longer than our own longest poll (a
  foreign poller), stop Telegram until restart, deny every pending Telegram approval and send a fixed
  notice to the other channels. It never deletes the webhook, which would hide the compromise.
  `telegram status` shows whether a webhook is set. Rotation: `telegram unpair`, revoke the token with
  the bot owner tools, set the new token, restart `serve`, pair again.
- **Errors.** Network errors back off exponentially (capped at 60 s); 429 `retry_after` is honoured with
  a cooldown per method class and chat, so button spam cannot block the next approval prompt; a 401 or
  404 marks the token rejected only when `getMe` confirms it.
- **Concurrent edits.** The terminal chat and the Telegram assistant can edit the same vault files at
  the same time without a lock between their tool edits; tool edits can lose updates. The agent's own
  writes are safe across processes: a note capture is one `O_APPEND` write per entry, task results and
  outputs go through a unique temp file and an atomic replace (the last writer wins, nothing is torn),
  a new domain file is created exclusively, and the board and quota use unique temp files (the board
  also its lock). `tests/test_vault.py` pins concurrent captures and output writes from two processes.

### 4. Caller authentication

- v1 only places **outbound** calls to one configured number. Inbound calls are not accepted.
- Nothing about the alert is said before a **PIN** (at least 6 digits, DTMF only, so it is not spoken
  aloud) is entered. Three wrong attempts end the call; the call cannot be resumed.
- Call URLs carry a random, single-use id that expires after 15 minutes.
- Every Twilio webhook must carry a valid `X-Twilio-Signature`; the URL used for the check comes from
  configuration, not from request headers.

### 5. Network exposure

- The server binds to `127.0.0.1` by default. Only `/twilio/`, `/approve/` and `/note/` may be forwarded,
  through a reverse proxy or tunnel with TLS (for `/approve/` and `/note/`, tailnet-only access is preferred).
  `/chat` for phones answers 404 unless the request comes through `tailscale serve`, which adds the tailnet
  identity header, and then needs a device token.
  `/escalate` and `/internal/` stay local and need a bearer token. Because many tunnel tools forward
  the whole port when no path is given, both also answer 404 unless the client is on loopback and the
  request has no forwarding header (`Forwarded`, `X-Forwarded-*`, `X-Real-IP`, `Tailscale-*`).
  In a container, host clients arrive from the bridge gateway instead of loopback; name it in
  `PA_TRUSTED_CLIENTS` (private networks only), otherwise `escalate` and remote approvals get 404.
  A whole-port tunnel running on the host would then also arrive from that gateway, so the
  forwarding-header check is the remaining guard there.
- Approval and note pages send `no-store`, `X-Frame-Options: DENY`, `nosniff`, a same-origin referrer
  policy and a CSP without scripts. Request sockets time out after 15 seconds.
- Local calls from the CLI to the server never go through an `HTTP_PROXY`, so the bearer token cannot
  leak to a proxy.
- Docker deployments must publish ports as `127.0.0.1:PORT:PORT`; a bare `PORT:PORT` bypasses host
  firewalls such as UFW.
- Request bodies are capped per path: 8 KiB on the internal server and on the web app's paths outside `/api/`,
  100 KiB for a confidential note (`/internal/notes`, read only after the token check), 64 KiB under `/api/`, and
  25 MiB for a file upload, which is streamed to disk and may take up to 15 minutes (3f-5).
- One state folder, one `serve`: the process holds an exclusive lock on `run/instance.lock` and requires
  `PA_STATE_DIR` to be set explicitly, so two instances never share accounts and sessions by accident.
  `backup restore --to <folder>` moves an instance by restoring an archive into a new or empty, unused folder;
  a vault that lives outside the state folder comes back only with `--vault-to <folder>` (otherwise the command
  says it was left behind).
- Several instances on one host: `PA_INSTANCE` (process environment only, never editable in the app) names an
  instance. A single function (`mailconfig.worker_paths`) derives its hardened mail worker's user, config, send
  code, state, root-owned copy, socket and systemd units by appending `-<name>` to fixed prefixes, so the names
  of two instances never collide and a name cannot carry a path separator. The install script derives the same
  names and never touches the units of another instance; unit templates for `serve`, the watcher, the backup and
  the restore probe live in `deploy/systemd/` (placeholders only). The people of one instance share one
  operating-system user unless that user differs: a worker socket is protected by that user.
- Updates are central and reversible (`personal-agent update`): version tags only (a branch head is never
  deployed, nothing is forced), a verified full backup before anything changes, a restart of the instance's user
  unit, and a health check that needs a sign of life younger than the restart that reports the new `build`
  (`git describe`). A failure puts the old commit back. The state is never rolled back automatically, because that
  would lose what was written since the backup; the exact restore commands are printed. The first instance of
  the list is the trial; if it fails, no other instance is touched. Dry run is the default.
- Connections are building blocks: the connections page is fed by a small registry (`connections.py`: kind,
  permission, a read-only state function). Mail is the first entry; a new kind (calendar, an accounting connector)
  is one `register(...)` call and appears on `/api/system` under `connections` without a change to the core.
  A state function returns names, fixed state words and times only, and the registry has no write path:
  a secret never passes through the web process.
- Cost per instance is measured, not guessed (`metrics.py`): one line of numbers per local day in
  `state/metrics.jsonl` (serve's RSS and CPU time from `/proc/<pid>/status` and `stat` only, size of the state
  folder, free disk space, spend ledger, mail account counts), written from the existing session-watch beat, newest
  400 lines kept. No contents, no environment, no network; `personal-agent metrics` reads it.
- Feedback from the app is a note to the operator, not input for the agent (`feedback.py`): `POST /api/feedback`
  (signed-in session, CSRF, narrow rate-limit bucket, action `feedback.send` for every role) stores a cleaned text
  of at most 2000 characters and one of three categories in `state/feedback.jsonl` (0600, newest 500). The audit
  line and the operator push carry no text; nothing is sent to a model; `personal-agent feedback list` prints the
  notes as plain data.
- Telegram needs no inbound port: `serve` polls `api.telegram.org` over outbound HTTPS (3g).

### 6. Secrets

Mail passwords and secret calendar URLs live in a 0600 file of their own; with the hardened worker only its own user
can read that file and the send code's secret. What the agent creates itself lies in the state folder, 0600: the note
token, the web push key pair and the sign-in accounts (passwords, recovery codes, session and device tokens only as
hashes; the authenticator secret has to stay readable). A copy of the state folder therefore holds credentials.

The tokens, PINs and webhook URLs you set come only from environment variables (`.env`, never committed). `.gitignore` excludes `.env*`,
`secrets/` and key files. Logs never contain tokens, PINs or full phone numbers. The Discord webhook URL
and the Telegram bot token are secrets: never logged, hidden from `repr`, never passed to Claude Code.
The bot token is part of every Bot API URL, so the URL is built only inside the request call; every
urllib error becomes a `TelegramError` raised after the except block, which carries neither the URL
nor a chained cause. A logging filter on every handler redacts anything shaped like a bot token from
messages, arguments, tracebacks and stack traces, and uncaught exceptions in `serve` are logged by type
only.

### 7. Cost and noise limits

Calls cost money and attention. Only `critical` events call; the same key calls at most once per hour;
there is a minimum interval between calls, a daily cap and optional quiet hours. A call the provider
certainly refused (an error answer or no connection) does not count and its key may call again after
10 minutes; a call that may have gone out (a timeout after sending, a server error) still counts.
Limits survive a restart.

What the assistant may cost depends on the access mode (`PA_ACCESS_MODE`). In the mode `api` every token is
billed: the spend guard (`spend.py`) books the cost Claude Code reports for each turn and refuses the next turn once the
day or month cap is reached (`PA_SPEND_CAP_DAY_USD`, default 3; `PA_SPEND_CAP_MONTH_USD`, default 40). Turns that
are already running can overrun a cap, so a spend limit in the Claude Console stays the outer bound. Paid turns also
stay off while the lock of the spend ledger (`spend.lock`) cannot be opened, because their cost could not be booked.

In the mode `subscription`, the default, the assistant uses only the subscription, never paid usage. Before each chat
turn the quota guard checks the last `rate_limit_event` Claude Code reported. It refuses the turn without starting any
model when the status is not `allowed`, when paid overage is in use, or when the five-hour or seven-day
window has reached `PA_QUOTA_STOP` (default 90 %). A refusal lasts until the reported reset time, or
15 minutes when that time is unknown, so one probe turn can refresh stale data. Paid overage gets no
probe turn, because the probe would be billed: it blocks until the latest known reset, or, with none
known, until you type `quota reset`. If a session's init
event reports an API key source, or overage appears during a turn, the turn is aborted and the
process stopped. The router keeps usage low: `help`, `status` and `quota` are answered without a
model, short self-contained questions go to a small model with no tools, everything else to the main
session. A leading `!` forces the main session.

## Roadmap

| Version | Content | Main risk handled |
|---|---|---|
| **v1** | Escalation call, session status by phone, acknowledge, simulator | Noise and cost (limits), caller auth |
| phase 2 | Vault workspace with note capture and note excerpts (done); checked plugins (done); morning brief (done); core skills plugin (done) | Injection from note text (delimited, escaped excerpts; slash allowlist); code execution and injection through plugins (checker, hooks off, Skill allowlist, tripwire); private text in Discord and send storms (counts by default, escaping, once-per-day state under a lock) |
| phase 3 | Task board with background helpers, approval scopes, completion notices, optional self-delegation, domain memory files with links (done); a read-only `sessions` view of other Claude Code sessions and `hooks snippet` (done); session control documented as not implemented | Helpers starting helpers or writing outside their notes (tool allowlist, write allowlist, scopes); quota drain by unattended work (lower threshold, caps, expiry); injection through delegated text and results (approval, delimiting, no result back into the main session); privacy of other projects' sessions (basename only, opt-in agents source, never forwarded) |
| phase 4 | Notification layer with routes per kind and privacy by construction (done); Telegram as the owner's channel for notices, chat and approvals (done) | Private text in a third-party channel (counts and inert text, renderer-only sends); notice storms (per-kind limits, async queue); a stolen phone or token (owner binding, PIN for level 3, terminal-only resets, hijack detection) |
| v2 | Conversational call (speech in/out via a realtime voice pipeline such as Pipecat or LiveKit Agents), optional LLM summary of status; sending to a waiting session only if Claude Code documents a stable mechanism (see SESSION-CONTROL.md) | Injection from session text into the voice model |
| v3 | Mail reader: classify mail, write reply **drafts**, optional summary by a local model, optional sorting into folders, sending an own draft after a level-3 approval (done, off until configured) | Injection from mail content, separate process and credentials |
| v4 | Web app: sign-in with passkeys or codes, today view, approvals, settings, connections, file area, roadmap page (done, off until `PA_WEB=on`; chatting and reading mail in the app are not built); voice dashboard (open) | Exposure of a web UI, auth |
| later | More providers (Telnyx, SIP), more languages, packaging (Docker image with 127.0.0.1 bindings); the agent as a planning partner that walks through open items with you (batched in small groups, each with a deadline or a condition, reminders in the digest) and records the decisions, deciding on its own only for non-critical matters; it reads your availability (work plan) and adapts the deadlines it proposes per day; a phone stage with speech and a wake word of its own (say the name, then the request, like the hotword of a built-in assistant), after checking feasibility on Android (background detection, battery, microphone permission, assistant role) | — |

## Open questions

- Telegram: should `serve` run helpers when Telegram approvals exist (revisiting D1)? Not now: tasks
  from Telegram only queue. A stricter `PA_TELEGRAM_LEVEL2=tap|pin` switch (PIN also for level 2 on
  Telegram turns) is a candidate if one-tap level 2 proves too weak.

- Project name.
- Regulatory requirements for phone numbers per country (e.g. address verification) – documented
  per provider before v2.
- Which speech pipeline for v2 (latency, German quality, self-hostable parts).
- Whether Claude Code passes the permission tool exactly the input it announces in the stream. The
  broker binds each request to the announced tool call by an input hash; if the CLI normalizes the
  input (filled defaults, coerced types), every write is denied without a prompt. A mismatch is
  logged with the differing key names only. To be checked against the real CLI for Write and Edit,
  with and without optional keys, before relaxing the binding to id, name and path keys.
- Phase 3 spike against the real CLI (manual, never in CI): whether 2.1.302 accepts
  `crossSessionInbound` and deny rules for tools it may not offer without breaking startup; whether
  `refuse` is effective (`/list-agents` from another session cannot deliver to a bridge session) and
  whether bridge sessions appear there at all despite their own `CLAUDE_CONFIG_DIR` (the socket
  fallback directory is per user, not per config dir); whether `--max-turns` works with stream-json
  input; and whether the `ask` rule routes `mcp__pa__delegate_task` through the permission tool (if not,
  delegation stays refused, fail-closed). If a key breaks startup it is not simply dropped: the
  `--tools` allowlist and the out-of-turn tripwire stay, and bare mode is the alternative to evaluate.
  Record the results here.
- Whether `claude agents --json` starts the agent-view supervisor, and its exact field formats (e.g.
  `startedAt` as number or ISO string): undocumented, so the agents source stays opt-in and the reader
  accepts both. Check once by hand before recommending it.
