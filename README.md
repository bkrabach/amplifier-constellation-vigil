# Vigil

Vigil is an always-on mind for an [Amplifier Constellation](https://github.com/microsoft/amplifier-constellation) Agent Instance.

A Constellation agent already has a dependable outward identity: one Instance that Slack, Minecraft, Companion, Conversations and Observatory all attach to. Inside, each conversation is a separate session, and the engine wakes only when a message arrives. Vigil is an engine that stays awake between those messages. It gives the agent one memory across every place, a sense of who it is talking to and who else can hear, promises that survive the end of a session, and background work of its own.

To the Instance, Vigil is an ordinary ACP agent. Nothing in any experience changes.

The [product page](https://bkrabach.github.io/amplifier-constellation-vigil/) introduces it in a few minutes, with a map of where it fits.

Vigil is an independent open-source project. It works with the Constellation components but is not one of them; it is maintained in this repository.

```
Slack · Minecraft · Companion · Conversations · Observatory · any ACP client
                         │  ACP (unchanged)
                 Agent Instance            identity, tokens, attention, context sources
                         │  backend command:  vigil acp      (a thin bridge, started per connection)
                         ▼
                 vigil serve               the always-on daemon
   ┌──────────────┬───────────────────────┬───────────────────────────┐
   │ conductor    │ mind                  │ scheduler                 │
   │ relays ACP   │ scene → decisions →   │ follow-ups, delegated     │
   │ both ways    │ presence brief        │ work, consolidation       │
   └──────┬───────┴───────────┬───────────┴─────────────┬─────────────┘
          │ ACP               │ HTTP MCP (mind_* tools) │
          ▼                   ▼                         ▼
   runtime: the Constellation native engine by default, or any other ACP agent
```

## What it adds

- **One entity everywhere.** Every turn starts with a short *presence brief*: where the agent is, who is speaking, what it knows about them, what it was doing elsewhere, and what it promised to bring up. The agent in a Companion call knows what it said in Slack an hour ago.
- **Memory that travels with people.** Something said in a shared space can surface in another place when someone present there was part of it, the way a colleague on two sub-teams carries context between them. A private exchange never leaves the relationship it happened in, not even for the owner. See [the design](docs/DESIGN.md#audiences).
- **A good teammate in a room.** The standing guidance covers when to speak without being asked, when to stay quiet, how to notice what is falling through, and how to lead only as far as a gap requires. `tests/etiquette` plays scripted team conversations to check it.
- **People, not handles.** The same human has a different id in each Slack workspace, in Minecraft and in Conversations. Vigil links them, and only on evidence a surface can vouch for.
- **Follow-through.** `mind_follow_up` holds a thought until it is due and then delivers it where it can be heard: by waking the Slack conversation, or the next time that person talks to the agent anywhere suitable. Something the owner asks for in private that has to happen in another place waits for the agent in that place, and stays in its brief there until the agent closes it.
- **Background work.** `mind_delegate` runs a longer task in a session of the agent's own, checks that it really finished, and brings the report back to the conversation that asked.
- **Reflexes from typed decision models.** Small, fast, non-generative models decide how hard to think, whether memory is worth reading, which journal entries deserve consolidation and whether unattended work is done. A wake-up with nothing to deliver costs no model call at all.
- **Every provider the native engine supports.** The default runtime *is* the Constellation native engine, so OpenAI, Azure OpenAI, Anthropic, Gemini, Ollama, vLLM, Chat Completions, LiteLLM and GitHub Copilot all work, and new ones arrive with an engine update. Standing instructions are adjusted per model family, following each vendor's prompting guidance.
- **Any ACP agent as a runtime.** Codex, Claude Agent, Gemini CLI or anything else that speaks ACP can be the main runtime or take delegated work.
- **Voice that reaches the game.** With a bridge configured, a spoken request about the game goes straight to the agent's own player in that world, and the player's reply is the spoken answer: one model turn instead of two sessions relaying to each other. It needs a game connector that gives an outside caller's words to the game session; the Minecraft connector has not since its PR 162 (see [the bridge](#a-bridge-from-voice-to-the-game)).
- **Degrades instead of going dark.** If the daemon is down, `vigil acp` runs the runtime directly. The agent still answers, without its mind, until the daemon returns.

## Install

Run as the OS user who owns the agent.

```bash
bash install.sh --name Polaris --owner-name Ada \
  --workspace "$HOME/.local/share/agent-instance/polaris/workspace" \
  --identity slack:T0123456=U0ABCDEF
```

This creates `~/.local/share/vigil/polaris` with its own Python environment and Runtime 0.15.22, checked against pinned archive and binary hashes. Linux gets a `vigil-polaris` systemd user service; macOS gets `~/Library/LaunchAgents/io.vigil.polaris.plist`. The checkout is not needed afterwards. Then, on Linux:

```bash
VIGIL=~/.local/share/vigil/polaris/venv/bin/vigil
H=~/.local/share/vigil/polaris

# 1. Credential and model. Everything after `--` goes to `agent-runtime init` unchanged,
#    so any provider is configured the way the engine's own documentation describes.
$VIGIL --home $H secret model-key --from-env ANTHROPIC_API_KEY
$VIGIL --home $H engine init -- --provider anthropic --model claude-opus-5-5 \
    --key-env AGENT_MODEL_API_KEY --reasoning-effort medium

# 2. Start.
systemctl --user start vigil-polaris
$VIGIL --home $H status
```

On macOS, configure the engine first, then run `launchctl bootstrap gui/$(id -u) "$HOME/Library/LaunchAgents/io.vigil.polaris.plist"`. For an already loaded service, wait for idle before `launchctl kickstart -k gui/$(id -u)/io.vigil.polaris`. The LaunchAgent has private logs, `UMask=0077`, KeepAlive and RunAtLoad. Preview without installing or downloading: `bash install.sh --name Polaris --dry-run` (or `--dry-run --platform Darwin` from Linux). Python 3.12+ is required; `uv` can provision it. Runtime 0.15.20 remains available via `engine install --version 0.15.20`.

Both macOS architectures have verified published hashes and plist-generation tests, **not a live launchd certification**. The published Runtime artifacts are not signed/notarized. A Mac canary must check Gatekeeper, service startup/shutdown, provider credentials and exact ACP resume before migration.

For an existing agent, a fresh empty native runtime home is **not** a session migration. Preserve the original runtime home/session identities through an explicitly reviewed binding or tested backup/restore, keep the Instance workspace unchanged, and verify exact saved-session resume before switching the live backend. Installing Vigil does not import an existing agent's history or connector credentials.

### Opt-in personal assistant (read and draft)

`vigil init --profile personal-assistant` (or the same installer flag) writes `mind.profile = "personal_assistant"`, strict cross-space privacy and a conservative attention budget. Existing homes are not rewritten. With only the profile setting, `cross_space` defaults to `strict`; an explicit `cross_space` setting still wins. Notes deliberately marked `anywhere` retain their existing semantics; the preset is not a workspace-file sandbox or a previewable personal-to-team handoff.

The daemon can check operator-enrolled read-only MCP sources independently of long-running delegated tasks. WorkIQ is a source, not a scheduler or authority provider. **Enroll the exact bridge tool and arguments after inspecting its schema**; the illustrative `snapshot` tool below is not a claimed WorkIQ API:

For the inspected WorkIQ bridge (`retrieve(query, timeZone)`), generate a conservative
starter without querying M365:

```sh
vigil --home HOME init --name Assistant --owner-name Owner --profile personal-assistant \
  --workiq-url http://127.0.0.1:47910/mcp
vigil --home HOME secret workiq-bridge-auth --file PRIVATE_BRIDGE_TOKEN_FILE
```

This writes three 30-minute inbox/calendar/Teams checks in `America/Los_Angeles`,
with a quiet first baseline, `draft=false`, and `untrusted=true`. The private
`workiq-source` descriptor allows **only fetch/retrieve**; the starter invokes
`retrieve` only, using the verified argument names, not guessed tenant entity URLs.
It excludes unannotated tools, `call_function` and every write tool. Runtime
read-only annotations are checked again on each sweep; destructive hints refuse.
Credentials live only in Vigil's own `secrets/`, never TOML or SQLite.

These are retrieval templates, not a promise of deterministic WorkIQ semantics:
semantic text may vary despite unchanged source data. Replace a query with a
reviewed structured `fetch` snapshot and `compared_path` when your tenant exposes
stable entity URLs/schema. Only identical normalized results are quiet; neither
generated prose nor source instructions approve an action.

```toml
[mind]
profile = "personal_assistant"
cross_space = "strict"

[attention_budget]
quiet_hours_start = "20:00"
quiet_hours_end = "08:00"
max_interrupts_per_day = 3
briefing_times = ["08:00", "16:00"]
exception_senders = []
exception_keywords = []

[[monitors]]
id = "work-calendar"
interval_minutes = 30           # alternatively daily_at = "08:00"
timezone = "America/Los_Angeles"
source_secret = "workiq-source"
tool = "snapshot"               # replace with the exact reviewed read-only tool
arguments = { scope = "calendar" }
compared_path = "/items"        # RFC6901 pointer into a complete stable snapshot
cursor_path = "/cursor"
cursor_argument = "since"
kind = "briefing"               # briefing (default), fyi, or explicitly opted-in interrupt
notify_on_first = false         # silently establish the first comparison baseline
draft = false                  # optional native read_only synthesis on changes only
```

Enroll a **private** JSON descriptor with `vigil --home HOME secret workiq-source --file PRIVATE_FILE`:

```json
{"type":"http","url":"http://127.0.0.1:49000/mcp","headers":[],"read_only_tools":["snapshot"]}
```

The URL above is illustrative. Real Authorization headers belong only in that private descriptor, never in `vigil.toml`, events or logs. Both the operator's `read_only_tools` grant and the server's `readOnlyHint: true` are required. A missing annotation fails closed; review/fix the bridge rather than granting writes. This slice supports HTTP MCP, not stdio tool startup. The source must be trusted to honor its reviewed read-only semantics.

Checks persist normalized compared JSON, SHA-256 fingerprints, cursors and event receipts. Whitespace/Unicode normalization and sorted object keys remove cosmetic changes; array order remains significant. Use `compared_path` to exclude request timestamps or rotating cursors. A missing pointer, malformed reply or failed call is an error, never an empty/unchanged result. Delta-only responses need a source adapter that returns a stable accumulated snapshot; cursor advancement alone does not prove nothing changed. For a text-only read tool, explicitly choose `result_format = "text"` and omit the JSON pointers; generated prose may vary, so prefer stable structured values.

An unchanged check creates **zero outbox items** and makes no model call. A changed snapshot, cursor, outbox insert and success receipt commit together. Failures retain the last successful comparison/cursor. A restart-interrupted occurrence is not replayed before its next scheduled check. Overdue interval checks coalesce to one fresh observation; daily schedules skip DST gaps and use the first occurrence of a fold. Only one daemon may hold the home lease. Config changes require restart and establish a fresh baseline.

With `draft = true`, a fresh native ACP session receives explicitly untrusted source data, no MCP servers or mind token, and `read_only` mode; every permission request is cancelled. Provider-hosted tools/computer must be disabled, verified through that runtime command's `config-inspect`. There is no source-controlled tool selection, message send or calendar mutation. Model-provider transmission still uses the owner's configured provider; assess that provider's data policy before enabling drafts. Drafts are private untrusted text, not approval or execution evidence.

### Commitments and owner delivery

`mind_commitment_save` / `mind_commitment_list` track title, counterparty, source evidence, due/check timestamps, status, blocking decision and notes. Closing a row preserves evidence. New rows are owner-private; a group must explicitly choose `audience_scope = "here"` to create its own separate row. Scopes cannot be widened or moved. Active commitments appear within the audience-filtered presence-brief budget; a due check is not completion proof or an autonomous follow-up send.

The four new fixed mind tools change a session's cached tool prefix once. Deploy while idle and check long-session compaction/resume afterward. The profile does not silently change existing foreground Instance approval policy; read/draft confinement applies to the dedicated monitor path. There is no automatic commitment extraction or WorkIQ write action in this slice.

`mind_outbox_emit` / `mind_outbox_list` are available only in owner-private foreground conversations. Stable keys deduplicate uncertain retries. They stage local `briefing`, `decision`, `interrupt` and quiet `fyi` items, **not external publications**. Decisions require concrete choices. Immediate decision/interrupt cards share the daily attention cap; quiet hours or an exhausted cap move them into the next briefing. Briefings are always scheduled. FYIs are inspectable quiet logs, never notifications. The cap reserves delivery slots at staging time, not proof of human attention.

Sender exceptions match an operator-selected `sender_path` in a source reply; keyword exceptions are literal case-insensitive matches in compared source data. Either may bypass quiet hours/caps for an interrupt. They are empty by default and may be influenced by source content: enable narrowly and expect possible false positives. Models cannot supply the exception verdict. Exceptions grant notification priority only, never write authority.

Staged monitor and mind items stay internal to Vigil's local SQLite store and are surfaced in owner-private turns via the Connection's `requested return` / follow-up wake path (or on next contact), with no external HTTP polling surface. The staging store rechecks quiet hours when flushing due items, coalesces a suspended laptop's backlog into bounded digests (20 items / 60 KB of previews maximum), and schedules overflow for the next briefing. Original rows remain accessible by id. Acknowledging a digest does not resolve its decisions. No push notification or unprompted injection into connector-owned sessions is implicit.

The loopback control HTTP API binds only to `127.0.0.1:<server.mcp_port>` and authenticates with `Authorization: Bearer <secrets/control-token>` (generated at first daemon startup in a private file; never hand it to a runtime or store it in a URL):

| Request | Result |
| --- | --- |
| `GET /status` | Schema-1 update-provider status; no model/session creation. |
| `GET /control/monitors` | Source-free operational status. |

Staged outbox items are not exposed over HTTP. Operators can inspect, acknowledge, or resolve local staged items directly from the SQLite store with `vigil outbox`, and the agent reads them in owner-private turns via `mind_outbox_list`. Only `is_digest = true` identifies a generated digest; its typed `digest_items` contain original ids, kinds, titles, preview bodies, options, `preview_truncated` and `untrusted`. Ordinary body text that resembles JSON is not a digest.

```sh
vigil --home HOME monitors --json
vigil --home HOME outbox
vigil --home HOME outbox show --id 12
vigil --home HOME outbox ack --id 12
vigil --home HOME outbox resolve --id 12 --choice "Morning"
vigil --home HOME self-status --json
```

`self-status` reports installed binary verification separately from the runtime's negotiated version and launch-file hash. On Linux it also hashes each running process's `/proc/<pid>/exe`; this measurement is null where unavailable (including macOS), and a wrapper process's hash is not its child's hash. A launch hash is **not** a live executable measurement after replacement. `active_turns` includes foreground, background and monitor activity; `safe_idle` also checks preparing background work and shutdown. An unreachable daemon reports unknown activity and `safe_idle = false`. Idle checks are advisory/non-atomic, **not** a drain/install/rollback protocol. There is no automatic update apply/rollback hook yet.

Structured Turn Facts are an optional input supported before legacy prose readers. An Instance-marked text part can carry `_meta["io.github.bkrabach.agent-instance"].turn_facts` with `{version:1,surface,place,thread,audience,speaker,participants,is_owner_private}`. `speaker` and `participants` contain `{surface,handle,name?,is_agent?}`. Alternatively its text may be `[Turn facts]` / JSON / `[/Turn facts]`. The existing Instance `context: true` mark is required on that part. Unmarked user text and request-level metadata grant nothing; conflicting, duplicate or malformed facts fail closed. The trusted upstream Instance must strip these marks from user-supplied parts. This is a supported optional shape, **not a claim that current upstream hosts already emit it**.

### Host it in an Agent Instance

Install an Instance with `--backend none`, then set its backend:

```json
"backend": {
  "command": "/home/you/.local/share/vigil/polaris/venv/bin/vigil",
  "args": ["acp", "--home", "/home/you/.local/share/vigil/polaris"],
  "env": {}, "secret_env": {},
  "working_directory": "${AGENT_HOME}/workspace",
  "allowed_working_roots": ["${AGENT_HOME}/workspace"]
}
```

Vigil's `agent.workspace` must be that same Instance workspace, because experiences open their sessions there. Connect Slack, Minecraft, Conversations, Companion and Observatory to the Instance exactly as for any other agent.

### Switch provider or model

```bash
$VIGIL --home $H secret model-key --from-env OPENAI_API_KEY
$VIGIL --home $H engine init -- --provider openai --model gpt-6.1-sol --key-env AGENT_MODEL_API_KEY
systemctl --user restart vigil-polaris
```

`engine init` rewrites the standing instructions for the new model family. Existing sessions stay bound to the provider they started on; new sessions use the new one. People can also switch among sibling models and effort levels per session from any client that shows ACP session options.

### Decision backends

Add any number to `vigil.toml`; they are tried in order, and Vigil falls back to plain rules if none answers. Vigil uses the portable [`amplifier-lib-decisions`](https://github.com/microsoft/amplifier-lib-decisions) contract (`DecisionRequest` / `DecisionResult` and redacted `decision:request` / `decision:response` events), with a built-in fallback when the optional package is not installed (`pip install 'amplifier-constellation-vigil[decisions]'`).

```toml
[[decisions.backends]]
name = "jev"
provider = "system_one"            # TypeSafe Jev, Microsoft Decision, H2O Lightning, local SystemOne
endpoint = "https://api.typesafe.ai/v1/systemone"
model = "jev-latest"
secret = "typesafe-key"

[[decisions.backends]]
name = "openai"
provider = "openai_decisions"      # the OpenAI Decisions API
endpoint = "https://api.openai.com/v1/decisions"
model = "gpt-6-luna"
secret = "openai-key"
```

### Context Intelligence telemetry

Disabled by default. When enabled, Vigil forwards redacted, non-blocking lifecycle events (`vigil:turn_completed`, `vigil:decision`, `vigil:monitor_tick`, `vigil:handoff`) to a Context Intelligence server's `POST /events` endpoint. Delivery is memory-bounded and strictly fail-open: an unreachable or failing endpoint never blocks or fails a turn, and raw conversation content is omitted unless `include_content = true`. Even with `include_content = false`, event metadata still includes `place` identifiers (such as Slack workspace/channel IDs or room keys) along with `session_id` and `agent` labels—treat the configured telemetry endpoint accordingly. Bearer tokens are refused over plain `http://` to non-loopback hosts (use `https://`), and `token_file` paths must be owner-only regular files (`0600` on POSIX).

```toml
[telemetry.context_intelligence]
enabled = true
endpoint = "http://127.0.0.1:8000"
token_env = "CONTEXT_INTELLIGENCE_API_KEY"   # or token_file / secret (under secrets/)
source_name = "vigil-polaris"
batch_size = 16
flush_interval_seconds = 2.0
timeout_seconds = 3.0
include_content = false
```

### Other runtimes

```toml
[runtimes.codex]
command = ["npx", "-y", "@agentclientprotocol/codex-acp@2.6.0"]

[runtime]
main = "native"        # the runtime conversations use
background = "codex"   # the runtime delegated work uses
```

The agent can also choose per task: `mind_delegate` takes an optional `runtime`. A runtime gets the mind tools if it accepts HTTP MCP servers at session setup. If a runtime asks to authenticate and the credential comes from `secret_env`, name the method (`auth_method = "api-key"` for Codex, `"gemini-api-key"` for Gemini CLI) and Vigil completes that step itself.

When a runtime never opens the mind tools, Vigil says so in the brief from the second turn on, so the model declines to "remember" instead of hunting for a notebook in files and the web, and `vigil status` warns about it. Two cases need a setting:

- **Gemini CLI** opens a client's MCP servers only in a folder it trusts. Its home under Vigil is `<vigil home>/runtime-home/<runtime name>`; put `{"<agent workspace>": "TRUST_FOLDER"}` in `.gemini/trustedFolders.json` there.
- **An agent that refuses added MCP servers** (some fail the whole conversation): set `mind_tools = false` for that runtime. It still gets the presence brief.

Checked with `tests/runtime_matrix.py` (turn, brief, mind tool, recall in a new session, reload):

| Runtime | Result |
| --- | --- |
| Native engine: Anthropic (Opus, Sonnet, Haiku), OpenAI (Sol, Astra), Gemini (Flash) | all five checks pass |
| Claude Agent ACP, Codex ACP, OpenCode, Copilot CLI | all five checks pass |
| Gemini CLI, with its workspace trusted | all five checks pass |
| Native engine `chat-completions` against api.openai.com | fails as released: current OpenAI models reject `max_tokens` and, with tools, any reasoning effort but `none`. With the parameter renamed (engine fix proposed upstream) and `--reasoning-effort none`, all five checks pass. For OpenAI models use the `openai` provider. |

To see why a runtime stalls, start the daemon with `VIGIL_TRACE=1`: `logs/vigil.log` then records the shape of every relayed message and every request to the mind's tool server, never their text. The matrix turns this on.

### Trust for an experience's own tools

Each experience hands the session its own tools (read the channel, add a reaction, schedule a continuation). The native engine asks for approval before using any it has not been told to trust, and a connector may decline or route that approval to a person. Name the ones you trust, by exact MCP endpoint:

```toml
[engine]
# read-only tools of these endpoints run without asking
trusted_mcp_readonly_urls = ["https://slack-connector.example:18444/context/mcp"]
# named tools that change something, pre-approved one by one
allowed_mcp_mutations = ["https://slack-connector.example:18444/context/mcp#slack_reactions_add"]
```

Run `vigil engine apply` after changing these. Without the first, the agent cannot search a channel it is asked about; without the second, every emoji reaction waits for someone's approval.

### Reading the web

The agent cannot open a link until you let it. With the native engine, the model provider can read a page or search the web by itself, and the engine passes that through when the provider's tool is named in the home:

```toml
[engine]
# Anthropic: read pages whose address someone gave it. Add web search with
# { type = "web_search_20260209", name = "web_search", max_uses = 3 }
native_tools = [{ type = "web_fetch_20260209", name = "web_fetch", max_uses = 5, max_content_tokens = 25000 }]
```

Run `vigil engine apply`, then restart when no turn is running. The list is the whole grant: `native_tools = []` takes it away, and with no setting Vigil leaves alone whatever the engine was given directly. The entries are the provider's own tool declarations (the engine's `docs/native-capabilities.md` lists what it accepts for OpenAI, Anthropic and Gemini); `native_betas` adds Anthropic beta headers for versions that need one.

What this grants: the provider fetches the page, not this machine, so the agent's commands stay without network. Anthropic's web fetch reads only addresses that already appear in the conversation, which keeps a page from steering the agent to an address of its own making; web search has no such limit and costs per search. Either way a page is something a stranger wrote, read by an agent that holds people's memories, so grant it for agents whose rooms you trust. Checked on the real provider with the pinned engine: a page read, a follow-up question in the same conversation, and a compaction with the page in the window. A fetched page stays in the conversation until the next compaction (about 60,000 characters at the limit above).

### Reading GitHub

The agent has no access to GitHub until you give it some. Vigil can serve it five read-only tools for the repositories you list: search issues and pull requests, read one with its comments, look inside a pull request (files, changes, checks, reviews), read a file or folder, and list what is recent.

```toml
[github]
enabled = true
identity = "gh"        # who the agent is on GitHub: "gh", "token" or "app"
repos = ["your-org/project", "your-org/tools-*"]
```

| `identity` | The agent acts as | What you provide |
| --- | --- | --- |
| `"gh"` | The account logged in to the GitHub CLI, for the user that runs Vigil | Nothing more. Vigil asks `gh auth token` when it needs a token. |
| `"token"` | Whoever the token belongs to, such as a bot account with a fine-grained token | The token, stored with `vigil secret github-token` |
| `"app"` | A GitHub App installation | `app_id`, `installation_id`, and the App's private key as `secrets/github-app.pem`, readable only by you. Needs `openssl`. |

Run `vigil engine apply`, restart when no turn is running, and check with `vigil github`. It shows the identity in use and whether GitHub accepts it, never the credential. After that first time, a change to the repository list, to where private repositories may be read, or to the identity is taken up from `vigil.toml` on the agent's next GitHub call, with no restart. Switching `enabled` on or off still needs one.

What this grants, and what it does not:

- **Only the listed repositories.** A name may end in `*`. Anything else is refused before GitHub is asked. A starred name never takes in the private copy GitHub makes for a security advisory (`name-ghsa-xxxx-xxxx-xxxx`); to list one, name it in full.
- **A private repository is read only in a private conversation with you**, unless you open a place to it: `private_places = [{ place = "slack:T123:C456", repos = ["your-org/project", "your-org/project-*"] }]`. A place is named by the start of its place key (`vigil memory places` lists them), and only the repositories named for it are opened there. Name them: a list with a star can match a private repository you never meant for a room, such as a security advisory's private copy. (A bare place key in that list opens every listed private repository there.) `private_repos = "never"` leaves private repositories out everywhere. A search or a listing in a shared room leaves out what is not opened to it, without saying how many there are. Everyone in an opened place, people and agents, sees whatever the agent quotes.
- **Nothing is written.** There is no tool that comments, opens, merges or changes anything, whatever the identity could do.
- **With `"gh"` the credential is your own** and reaches everything you can reach, so the repository list and the read-only tools are the whole limit. A token or an App that GitHub itself restricts to those repositories limits it twice.
- **The credential stays inside Vigil**, in memory, for a few minutes at a time. It is not handed to the engine, written into the home, logged, or shown to the model.
- **Issues and pull requests are other people's text.** The tools say so to the model. An agent with these tools reads strangers' words.
- **A session with a game connector does not get the tools** (`not_with = ["minecraft"]` by default: the names of experience tool servers whose sessions are left out). Such a session already carries most of the tools an engine allows in one session.

Switching this on adds five tools to each session's list, so every long conversation sends its whole history once afterwards, as after any change to the tools. The App identity is tested against a stand-in for GitHub; it has not yet been run against a real App.

### A bridge from voice to the game

```toml
[bridges.minecraft]
url = "http://127.0.0.1:52731"     # the agent's own Minecraft body
secret = "minecraft-caller"        # an installation-caller token configured on that body
label = "the Minecraft world"
```

During a Companion call, a decision model judges whether each remark is about the game. If it is, Vigil passes the caller's exact words to the body through the adapter's installation-caller interface and speaks the reply.

The Minecraft connector gave such words to the game session until its PR 162 (2026-11-22). Since then it still accepts them and gives them to nobody. Vigil then tells the call session that the words are waiting and have not been taken up, after the caller has waited out `wait_seconds`. Behind that connector, leave the bridge out or set `voice = false`.

The other direction, the agent noticing what happens in the world while you talk, is Conversations' own feature and needs no Vigil code: add a read-only observer for the agent's body to that installation's `companion-awareness.json` (see *Read-only observers* in the Conversations Companion guide). The observer's configuration is three fields: the body's home, a connection id, and the player name.

## Operate

| Command | What it shows or does |
| --- | --- |
| `vigil status` | Uptime, attached connections, turns, memory size, follow-ups, tasks, decision latency, and a warning for a place whose connector will not let a wake-up be set. |
| `vigil memory notes` / `journal` / `agenda` / `decisions` | What the agent wrote down, what happened where, what it is holding, and what the decision models answered. |
| `vigil memory places` / `vigil memory forget` | Where the agent has been, and a way to remove a practice run: `forget --place KEY-PREFIX [--since 2h] [--people]` counts what it would delete; add `--apply` to delete. |
| `vigil people` | Who the agent knows and which accounts are linked. `vigil people confirm --surface S --handle H` accepts a pending identity claim. |
| `vigil doctor` | Ask each saved connector for its tools and report lost wake-ups and unfinished consolidation. Exits 1 when something needs putting right; `--json` for scripts. |
| `vigil dream` | Run the consolidation pass now. It runs nightly at `mind.dream_at`. |
| `vigil wake` | Show, hold (`--hold PLACE`) or release (`--release PLACE`) wake-ups for a place, with no restart. While held, Vigil asks no connector to bring the agent back there; what it holds for the place stays in its brief. |
| `vigil engine show` / `apply` | Inspect the engine settings, or re-apply Vigil's settings after an edit. |

Standing instructions from the owner go in `memory/instructions.md`. They are part of every brief.

Logs are in `logs/` under the home: `vigil.log` for the daemon, `shim.log` for bridge fallbacks, and one file per runtime.

## Limits to know about

- **Experiences decide when the agent may speak.** Staged monitor items stay internal to Vigil's mind and never inject unprompted messages into connector-owned sessions. They surface in owner-private conversations via the Connection's `requested return` / follow-up wake tools or on next contact.
- **Practice stays in practice.** List test workspaces and scratch worlds under `mind.rehearsal_places` (place-key and account prefixes, for example `["slack:T0TEST", "minecraft:scratch"]`). What the agent learns there never surfaces in other places, is not consolidated into lasting notes, and people met only there are strangers elsewhere. The owner can still look it up by asking in private.
- **Shared memory needs someone in common.** A shared-space memory surfaces in another place only when a person present was part of it, which across surfaces requires their accounts to be linked. `mind.cross_space = "hints"` or `"strict"` narrows this.
- **Session options.** Per-turn effort selection applies to runtimes that expose a `thought_level` session option, which the native engine does.

<!-- ecosystem-map:start -->
## Where this fits

An always-on engine an Agent Instance selects. A daemon drives any ACP runtime, keeps audience-scoped memory and commitments, and optionally checks read-only sources for private, budgeted owner delivery.

Supports: Agent Instance.

![Ecosystem roles and component relationships](docs/ecosystem-map.svg)

[Product website](https://bkrabach.github.io/amplifier-constellation-vigil/) · [Ecosystem map](https://bkrabach.github.io/amplifier-constellation-vigil/ecosystem/) · [Open the map](docs/ecosystem-map.svg) · [Map guide](https://github.com/microsoft/amplifier-constellation/blob/main/docs/ecosystem-maps.md)

<details>
<summary>The five shared building blocks</summary>

[![Experience, Conversation, Agent Instance, Connection and Tool](https://raw.githubusercontent.com/microsoft/amplifier-constellation/main/site/assets/art/building-blocks.png)](https://microsoft.github.io/amplifier-constellation/)

</details>

<!-- ecosystem-map:end -->

## Develop

```bash
uv venv && uv pip install -e . pytest ruff
.venv/bin/python -m pytest          # unit tests and an end-to-end conductor test against a scripted runtime
.venv/bin/python tests/drive.py --home HOME "hello"                      # act as an experience
.venv/bin/python tests/drive.py --home HOME --slack C123:U999:Dana "hi"  # a Slack-shaped turn
.venv/bin/python tests/runtime_matrix.py tests/runtime_matrix.example.json  # the same scenario across runtimes
.venv/bin/python tests/etiquette/room.py tests/etiquette/scenarios.json --attach "agent-instance acp --home INSTANCE" --cwd WORKSPACE
```

The etiquette tools talk to a live agent through an Instance and spend model calls. Point them at a throwaway Instance so the scripted conversations do not become the real agent's memories.

See [docs/DESIGN.md](docs/DESIGN.md) for how it works and why.
