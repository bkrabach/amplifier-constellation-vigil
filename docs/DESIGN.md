# Design

This page explains how Vigil works and where each choice came from. It is for someone changing Vigil or deciding whether to trust it.

## The problem

A Constellation agent is one installed individual, but every experience reaches it through a short-lived process. Slack and Conversations start a new ACP process for every turn. Minecraft keeps one open. Companion opens a new private room for every call. Each conversation is a separate engine session, and nothing runs between messages. The agent therefore cannot remember across places, cannot come back to something on its own, and has no notion of who is listening beyond what one prompt says.

The ecosystem leaves this open on purpose. The Agent Instance contract promises a stable outward identity and says the inside is free. The native engine "does not synthesize a global memory". Instance background work "is not a recurring job planner" and delivers nothing to an experience. Vigil fills that inside space and keeps every outward promise as it found it.

## Shape

Vigil is two processes.

`vigil acp` is the command an Instance launches as its backend, once per client connection. It only joins its standard input and output to a socket. It starts in tens of milliseconds and holds no state, so it suits experiences that attach per turn.

`vigil serve` is the daemon. It owns all state and has three parts.

**The conductor** makes Vigil look like one ACP agent while a runtime does the reasoning. For each attached connection it starts a runtime process and relays raw JSON in both directions. Raw relay matters: experiences negotiate optional extensions with the engine (steering, source delivery, speech completion, context snapshots, session options), and all of them keep working because Vigil passes through what it does not understand. Framing, request ids, correlation and cancellation come from the official ACP SDK's `Connection`, as the family's engine-compatibility agreement asks. The conductor intercepts five things: `initialize` (to present its own identity), session setup (to add the mind's tools), `session/prompt` (the mind's turn), session updates (to observe what was said), and permission requests for its own tools.

**The mind** is what happens around a prompt. It is described below.

**The scheduler** polls for what is due: queued background tasks and the nightly consolidation. A separate bounded source-monitor loop checks operator-enrolled read-only tools, so a long delegated task does not delay a source check. Timers do not start work themselves; the loops turn due items into work and sleep again. Sleeping costs nothing.

This follows the five primitives in Anthropic's *Building always-on agents*: an event inbox (the `events` table: every prompt is recorded before it runs and marked interrupted, never replayed, if the daemon dies), timers (the `thoughts` table and the scheduler), memory, permissions, and an outbox (held thoughts with a delivery rule).

## A turn

1. **Read the scene.** `surfaces.py` turns the prompt into a `Scene`: surface, place, thread, audience, who is speaking, who is present, what was said. Instance-marked structured Turn Facts take precedence; an attested restrictive audience is not elevated by a configured owner identity. Legacy prose readers remain for hosts without structured facts. A prompt from an experience Vigil has never seen still produces a restrictive Scene.
2. **Settle people and audience.** Surface handles are resolved to people. A one-to-one conversation with a configured owner identity becomes owner-private.
3. **Short-circuit if nothing is owed.** If this turn is Vigil's own wake-up and nothing is due, Vigil re-arms the wake-up and returns without calling the runtime.
4. **Decide by reflex.** Rules first: a greeting needs low effort and no recall. Otherwise one request to a decision model asks two typed questions at once: how much reasoning the message needs, and whether answering depends on earlier context. The effort answer sets the runtime's `thought_level` session option for this turn. The recall answer decides whether to search memory. That search is matched on the message's subject words, not on words like "what" and "the", and returns at most four rows: this place's own first, a note and a past exchange in turn, with notes the agent chose to carry everywhere counted as at home in every place. A row from another place needs at least two subject words in common. The agent's own lookup with `mind_recall` is wider and is not ordered by place. Both obey the same audience rule.
5. **Write the presence brief** and append it as the last prompt block.
6. **Let the runtime work.** Updates stream back to the experience unchanged.
7. **Record.** The exchange goes into the journal, delivered thoughts are marked, and if something is still owed in this conversation and its connector can bring the agent back, the wake-up is armed. What the journal keeps as said is what reached people. In the game that is what the chat tools delivered. Since the game connector's PR 162 the text that ends a turn there is shown to nobody; before it, that text was posted only when a person spoke to the agent and it used no chat tool. A reply made only of characters that print as nothing is nothing said.

An experience also shows the agent things other people said without starting a turn for them: a room's recent messages beside a prompt, or a line said while a turn was running. The journal keeps each of those once, under the person who said it, so what a person said in a room can be found later whether or not the agent was the one being spoken to.

## The presence brief

The brief is a few lines of text, composed fresh each turn from memory the current audience may know: the time, the place and audience, the speaker, notes about the people present, what the agent did recently elsewhere, thoughts that are due, and an index of the notebook.

Thoughts that are due are handed over, and a turn that ends well settles them. From 0.1.34 the brief also lists, up to three, the follow-ups already held for this place that are not due yet (`Memory.thoughts_ahead`), cut to 200 characters each. They are shown and never settled. Without them the agent could not see what it had already asked itself to come back to: a live agent held two follow-ups for one search in a game world, the older with a plan it had since replaced.

Three details matter.

It is appended *after* the person's content. The native engine derives a session's title from the first text it sees, and clients replay stored prompts when a session is loaded. Placing the brief last keeps titles and replays about what was said. Vigil also removes its brief from replayed history.

It carries a context-snapshot key (`com.microsoft.amplifier.context-snapshot`). A runtime that supports that profile can keep only the newest brief in the model's context, so a long conversation does not accumulate one brief per turn. How far a runtime goes is its own choice. From 0.15.12 the native engine keeps doing this after it has compacted a session through the provider; earlier versions kept each turn's blocks whole from the first compaction on.

It has a budget (`mind.brief_max_chars`, 2,800 characters by default). When a brief is over it, the lines least certain to matter go first: recalled notes, then news from other places, then notes about the people present, and last the list of what is held for later. Who is speaking, who is who, how a reply is delivered here, what is due and the owner's standing instructions are never cut.

It tells the model that it is the agent's own working memory, that nobody in the conversation wrote it, and that it is context, not a request. Prompting guidance for current models warns that text arriving next to a user's message can be read as injected instructions; saying plainly what the block is avoids that.

## Audiences

The agent remembers the way a colleague on several teams does. Identity is continuous; what may surface in a scene depends on where a memory came from and who is present now.

Evidence for the audience comes from two places. The strongest is the binding an Instance verifies with the source provider and places in its conversation orientation (`owner`, provider, conversation, actor). The fallback is what the experience's prompt says: a Slack channel id beginning with `D`, a Conversations room with one person, a Minecraft whisper.

Vigil reads an orientation only from a part of the prompt that the Instance marked as its own. The Instance's context opens with a fixed line, and anyone can type or attach text that opens the same way; such a part is heard as words, and it never names the agent or says who is listening. The mark is not a signature. Vigil believes whatever holds its client link, so keeping the mark off the parts a client supplies is the Instance's job, and what an experience's own prompt says about the speaker is that experience's.

| Where a memory came from | Where it may surface |
| --- | --- |
| A private exchange with one person (direct message, whisper, call) | Only with that person, in private. The owner does not see other people's private exchanges. |
| A shared space (a channel, a room, the game world) | That space; any owner-private scene; and any other scene where someone present was part of it. |
| A note the agent marked `anywhere` | Anywhere. |

The third column of the middle row is the important one. If Maya is in two channels, what was decided in the first can surface in the second even when someone else there asks, because Maya could have said it herself. With nobody in common, nothing crosses. Whether to *say* it is then the agent's judgment, and the standing guidance tells it to mention where something came from and to ask before repeating something from a small room in a much larger one. Tool results obey the same rule, so the model cannot retrieve what the brief would not have shown.

Places the owner marks as rehearsal (`mind.rehearsal_places`) sit outside this table. Without that mark, a test workspace leaks into real work through the one person who is in both: the owner. With it, what was learned in a rehearsal place surfaces only in rehearsal places, a follow-up promised there is delivered there, nothing from it is consolidated, and only the owner, asking in private, can look it up.

`mind.cross_space` selects the policy: `overlap` (above, the default), `hints` (other shared spaces appear only as one-line reminders for the person speaking), or `strict` (nothing crosses between places).

In a scripted day across two channels, a thread, direct messages, a game world and a voice call (`tests/etiquette/journey.py`), the agent carried a decision to the sub-team that needed it, recognised a linked teammate in the game, turned away a stranger, and kept a confidence when its owner asked directly.

## Explicit personal/team handoffs

`handoffs.py` keeps selected snapshots outside memory and commitments. It does
not loosen `cross_space = "strict"` or search private context on a team's behalf.
The fixed mind tool list adds `handoff_prepare`, `handoff_list`, `handoff_read`
and `handoff_capture`; this changes long sessions' cached tool prefix once.
Their permission identities are checked like the existing `mind_*` tools.
The caller's token-bound `Scene`, never a tool argument, gates each call.

In an owner-private foreground conversation, `handoff_prepare` accepts an exact
team **place key** (not a fuzzy label), title, summary, and explicit lists of
`context_items`, `redactions_applied`, `artifact_urls` and `open_questions`.
These are text lists, not references that grant future lookups. The caller must
select and redact the content before preparation; the redactions list describes
what was removed, not the private originals. No automatic context collection,
link fetching, private artifact publication or redaction guarantee is implied.
Links are part of the reviewed snapshot; their access controls and mutable
remote contents remain their publisher's responsibility.

Preparation inserts a `personal_to_team` row with `state = pending_approval`
and `untrusted = 0`, and an owner Outbox decision in one non-awaiting SQLite
transaction. The card shows the complete JSON snapshot and its SHA-256, never a
truncated preview. Oversize previews are refused with both inserts rolled back.
The two exact choices are **Approve handoff** and **Cancel handoff**. This
specific workflow always sets `exception = true`, so its review is prompt even
during quiet hours or after the attention cap; arbitrary mind outbox calls still
cannot override notification policy.

Only a paired owner Outbox resolution or operator control can decide it; no mind
tool can approve. The choice, handoff state and `decided_at` commit atomically.
An ack alone unlocks nothing. Approval checks the card still matches its linked
snapshot. The hash is SHA-256 over UTF-8 JSON with sorted keys, compact separators,
no ASCII escaping and no nonfinite numbers, containing exactly `direction`,
`target_space`, `title`, `summary` and the four text lists. List order and text are
preserved. It detects changed stored fields, not an attacker able to rewrite both
SQLite and its hash. Existing snapshots have no update tool: a changed proposal
needs a new preview and decision. Resolutions are first-wins and retries cannot
resurrect a cancelled or consumed snapshot.

Only `personal_to_team`, `approved` rows with the current group's exact place key
are readable via `list_approved_for_space` / `read_approved`. Both verify integrity
before returning anything; malformed or changed snapshots fail closed. The team
receives only the reviewed fields and lifecycle receipts, not private source-place
identifiers or owner Outbox ids. `handoff_read` with `id = 0` lists that queue; a
positive id reads one, and `consume = true` explicitly changes it to `consumed`
with `consumed_at` in the same transaction. Consumed snapshots cannot be re-read
or reappear in the active queue. Consumption cannot erase copies already read,
and neither approval nor consumption grants execution/send authority or ongoing
private memory access.

In a shared foreground conversation, `handoff_capture` instead creates a
`team_to_personal` snapshot with `source_space` taken from that Scene,
`target_space = owner`, `state = captured` and **`untrusted = 1` always**.
Its linked owner briefing is also untrusted, explicitly labeled as team data
and scheduled through the normal attention budget. Summary, selected context,
artifact URLs and open questions can surface in Unified through the existing
paired Outbox intake; nothing sends to Slack or starts an owner turn. A capture
cannot change owner instructions or approve a later handoff. Unknown audiences,
other people's private DMs and unattended/background sessions cannot prepare,
inspect, read or capture through these tools.

`handoff_list` is owner-only, including pending, cancelled and captured snapshots;
teams cannot enumerate private proposals. Operator CLI commands use the daemon's
control-token-only `/control/handoffs` routes, not direct database writes:

```sh
vigil --home HOME handoffs list --json
vigil --home HOME handoffs show 12 --json
vigil --home HOME handoffs approve 12
vigil --home HOME handoffs cancel 13
```

`GET /control/handoffs` returns `{handoffs: [...]}` (newest 50);
`GET /control/handoffs/{id}` and
`POST /control/handoffs/{id}/{approve|cancel}` return `{handoff: ...}`.
The same previews are available without `--json`; `show` prints the full record.
The linked Outbox decision is resolved by direct approve/cancel helpers too.
After an uncertain preparation, inspect the owner list rather than silently
creating another effect. These mechanics are exercised with isolated stores,
real local HTTP/MCP boundaries and CLI processes, not a live fleet/model check.

## People

The same human has a different handle on every surface. A new handle becomes a new person; names alone never merge two people. A link takes effect only when something can vouch for it: the owner's configuration, an owner-private session, or the person asserting it from a surface with a stronger sign-in than the one being claimed (an OS login outranks a Slack account, which outranks an offline-mode Minecraft name). Any other claim is stored for the owner to confirm with `vigil people confirm` and unlocks nothing until then. An account the owner holds can be changed only by the owner, in the configuration or in private.

A link carries the history made under the linked account. Someone known only through that account becomes the same person, with what they said and what they were told. Someone who has other accounts keeps them and their history, so an earlier mistaken link cannot hand the new holder those accounts. In a shared place where a linked person goes by another name, a game name typically, the brief says who is who.

## Coming back

Vigil does not inject unprompted turns into connector-owned sessions. A separately paired owner outbox now provides private polling delivery, without assuming any experience has implemented intake. Held thoughts retain their existing sanctioned connector paths:

- **Wake chain.** A connector can offer a tool that schedules one later turn in a conversation, at most an hour ahead: `slack_follow_up` in Slack, and `follow_up` in the versions of the game connector that have it. When a turn ends with something still owed in that conversation, Vigil calls that tool itself with a marked goal. When the turn arrives and nothing is due yet, Vigil answers it without a model call and schedules the next hop. When the thought is due, the model gets the turn with it in the brief. If the model scheduled its own follow-up, Vigil leaves it alone until it has come due: the connector keeps one per conversation, and setting Vigil's would replace the agent's and lose its goal. The turn it starts ends like any other, and Vigil's is set then.
  - A wake-up turn is for what was due. If the agent ends it without trying to speak, it chose not to raise it, and the thought is settled; it sets a new follow-up if it should wait. Held open, the same thought would wake the conversation again within seconds, with a model call each time. If the turn tried to speak and could not, or was cut short, the thought stays owed and Vigil comes back no sooner than five minutes later, then ten, twenty and forty, up to an hour, until one is delivered.
  - A thought counts as delivered when it reached people: what the turn said where its closing text is shown, what the chat tools delivered where it is not. A closing note nobody sees, after a chat line the game refused, has delivered nothing.
  - A connector's refusal (the conversation is stopped, or has effects to settle) is not a wake-up, and Vigil does not record it as one.
  - Only the turn the reminder starts uses it up. The game also starts continuation turns for the agent's ongoing activity; those leave the pending reminder, and Vigil's note of it, as they are.
  - The game's tool exists only in some versions of its connector: it was added, and removed again in the connector's PR 162, which leaves reminders to the agent. So Vigil asks the connector for its tools before relying on it, and asks again every ten minutes while the answer is no. When a connector that had the tool answers without it, at a turn or after a failed call between turns, Vigil forgets the server it kept for that place and stops asking. What is held for the place then comes up on the next message there, and `vigil status` lists it as waiting once it is fifteen minutes overdue. Vigil has no way of its own to start a turn in a place. It returns to the public game conversation only, so a private game turn sets none. The turn it starts is conversation-only: the agent can look and talk, and the connector refuses world actions and new work in it.
- **A wake tool that keeps no time.** A connector that plans nothing can still be asked for a turn. The shape agreed with the game connector's owner is `wake({id, note})`: asked, the connector sends the conversation one ordinary prompt of its own, at once or as soon as no prompt is in flight, and answers `{queued, id}`. Vigil uses it wherever a connector's tool server lists it (`WAKE_NOW` in `mind.py`), and then keeps the time itself: nothing is asked at the end of a turn, and the scheduler asks once what is held for the place is due. The rules above still hold: a wake-up turn that delivers nothing is followed no sooner than five minutes later, a refusal is recorded and asked about less often, and an operator's hold stops every request.
  - The prompt is the connector's, so approvals in that turn are decided where they always are. Vigil does not start a turn in a connector's session itself: the Instance (from 0.22.9) answers an approval request with a cancellation unless a prompt from the connector is pending for that session, so every tool of the place would be refused in such a turn. That guard is right, and nothing here goes around it.
  - Each request carries an id of Vigil's own, random and used once. The connector sends at most one prompt per id and promises no time for it, and it answers an id it has seen as it did the first time. So an id whose prompt has not been seen is never replaced for the same work: not after a lost answer, not after an error that does not say what happened, and not after any wait. Vigil asks about it again under the same id, fifteen minutes after it was accepted and then every half hour. A new id is made only when the connector said the request was not and will not be sent (`queued: false`), after an id's prompt has come, or once everything the last one was asked for has been settled another way. A failure to reach the tool with an id asked before (a rotated credential, say) says nothing about the earlier request, which stands. If the connector loses an accepted request, that work waits for the next message in the place; a second request could become a second turn for the same work.
  - The prompt the connector sends carries the id. It is Vigil's wake-up only if Vigil asked with that id and has not yet seen it come back, which includes an earlier id whose work was settled before its prompt came. With nothing left to deliver, such a turn is answered without the model. Any other such prompt is a turn the agent asked for itself, or text made to look like one: it is an ordinary turn, and staying quiet in it settles nothing.
  - Vigil learns of the tool from the connector's tool server, which comes with the session. It asks at a turn, and also between turns for a session that was loaded and has not been spoken in, so a restart does not leave a quiet place waiting for someone to speak.
  - The game connector adds this tool in its PR 163. The answers and the prompt Vigil reads were checked against that source (`fa6a31be`); the path itself has run against a stand-in only.
- **Next contact.** Elsewhere, the thought appears in the brief the next time it can be heard: in the same place, or, for a thought that follows a person, the next time the agent talks with them alone. It does not follow them into another room: that room has other listeners, and what was held is often something only the first room's tools can do. A follow-up set in a private place that cannot wake the agent follows the person by default.
- **Another place.** When the owner asks in private for something to be done somewhere else, the agent sets the follow-up for that place by name (`where`). It waits there as the agent's own note and appears in the brief the next time the agent is active in that place. Only an owner-private conversation can set one: the owner may send the agent across places, and nothing said in one room travels to another this way. The agent writes the note for the audience it will be read in. A one-time request of this kind is work, not a reminder: it stays in that place's brief, under its own heading, until the agent closes it with `mind_cancel`, because one line of chat does not finish "get the door working". Once the agent has seen it, it no longer counts as a reason to wake the place. Where the place's tool can be called from outside a turn there (the game's can, Slack's cannot), Vigil asks for a turn as soon as the work is set, and the tool's answer says whether it could; this needs the place's tool server, which a session there brings; Vigil keeps it (below) so that one turn there is enough, ever.
- **Never before a wider audience.** A game world is one place for its public chat and its whispers, so a thought held "here" also remembers the audience it was held before, and is not raised, or woken for, before a wider one: what came from a whisper stays out of public chat.
- **Between turns.** The end of a turn cannot cover everything: a restart, a reminder the connector dropped (a Stop cancels it), work that finished in the background. For places whose tool can be called from outside a turn, the scheduler looks every twenty seconds for a wake-up that is owed and not set, and asks for it. It leaves a reminder alone for fifteen minutes past its time, because the connector admits it when its own pacing allows and asking again would replace it and push it back. After a refusal or an unreachable connector it looks again in five minutes.
- **An operator's hold.** `vigil wake --hold PLACE` stops Vigil asking any connector to bring the agent back to a place, by every path above: the end of a turn, the look between turns, work the owner sends there. PLACE is a surface name (`minecraft`) or the start of a place key. The list is in the state database and is read on every decision, so holding and releasing take effect on a running daemon with no restart. What the agent holds for the place stays held and stays in its brief, and the agent is told the place cannot wake it for now. The connector's tool server is still remembered during a hold, so a release needs no further turn there. A hold covers what Vigil does. It cannot stop the model itself calling a connector's own reminder tool when the connector offers one: only the connector can withhold that.
- **The connector's credential.** A session hands Vigil the connector's tool server as a descriptor that carries the connector's own credential. For places that can be woken from outside a turn Vigil keeps that descriptor in `secrets/wake-servers.json`: in the home's secrets folder, readable by the owner only, never in the state database, a log or a backup of either. A file others can read is ignored. If the connector stops accepting it (HTTP 401 or 403), Vigil forgets it, and the next turn there brings the current one. It is limited to 900 characters and a longer one is refused when it is set, where the agent can rewrite it: the brief shows it whole on every turn, and a cut-off task loses its last lines, which on a live agent were what to report back. One that repeats is a reminder and is shown each time it is due. Without this, a request made on a voice call about the game waited for the owner's next private conversation, and the agent in the game knew nothing of it.
- **Reports from background work** are held thoughts too, so they use the same paths.

## Decisions

The personal-assistant slice adds three small stores, not a second source conversation database. `monitors` keeps comparison/cursor state and schedules under a single-daemon home lease; the source retains its own canonical data. Checks call only an exact operator-granted tool that also advertises `readOnlyHint`. The first snapshot is normally quiet, unchanged normalized compared values stay quiet, and failure is distinct from an empty result. Successful snapshot/cursor changes, event completion and optional outbox insertion are one SQLite transaction. Interrupted work waits for its next recurrence, never an immediate replay. Optional drafting has no connector MCP, no mind token, native read-only mode and no approved permission requests; configured provider-hosted tools/computer make it fail closed.

`commitments` is an audience-filtered responsibility ledger. Owner-private is the default; explicitly place-scoped rows are separate and cannot be moved or widened. It is read by tools and the budgeted presence brief, not treated as evidence of completed work. `outbox` is an owner-only display queue with stable ids, explicit decision choices, quiet hours and a daily interruption budget. Briefing digests contain bounded previews and reference original rows. Ack, resolution, runtime completion, external publication and human reading remain different facts. An outbox resolution records judgment but executes no send/calendar change. Exceptions are an explicit operator source-notification policy, not model-supplied authority.

The [README](../README.md#opt-in-personal-assistant-read-and-draft) specifies enrollment, schedule/missed-run semantics, trust marks, API shapes, privacy limits and remaining Mac/WorkIQ qualification. This is deliberately not a general automation engine, a cross-device notification broker or a replacement for Instance policy.

A typed decision model takes some state and a set of closed questions and returns a probability for each option in one pass. It generates no text, so its answer can steer control flow without ever becoming an instruction. Browser Use's Jev-based agent showed the patterns worth copying: ask several typed questions in one request, never let a model's output become an action directly, verify "done" independently, and replay a known path with no model at all. Vigil's uses:

| Question | When | Effect |
| --- | --- | --- |
| How much reasoning does this message need? | Each turn | Sets the effort for the turn. |
| Does answering depend on earlier context? | Each turn, same request | Decides whether to search memory. |
| Is this journal entry worth remembering for weeks? | Nightly, up to 24 entries per request | Only the entries that pass reach the main model for consolidation. |
| Is the goal met, is work left, or is it blocked? | After an unattended run ends a turn | Continues the run, at most twice. |

Every decision is logged with its probabilities and latency (`vigil memory decisions`), which is the raw material for tuning thresholds. Each caller has a rule-based default, and a backend that fails is skipped for a minute, so an outage costs one timeout rather than one per turn. Group-chat admission ("should I speak?") is not here: an Instance already owns that with its attention profile, and running a second social gate would break the family's agreement.

## Voice and the game

A person on a Companion call who is also in the game with the agent wants it to react, not to relay. By default a spoken request would be reasoned about in the call session, handed to the game session through tools, reasoned about again there, and reported back. With a bridge configured, the mind asks a decision model one question about each spoken remark: is this about the game? If so, the caller's exact words go to the agent's own player through the adapter's interface for outside callers, attributed to the caller, and the player's reply is returned as the spoken answer. The call session's model does not run. The game session sees that the request came from a voice call and keeps its reply short. Measured on a live world: about 3 to 8 seconds from words to answer, with the routing decision taking under 100 ms.

When no reply comes in time, the call session answers, and its brief says what the connector reported of the words: taken up by a turn, still waiting, ended without a reply, or nothing known. Only the first may be called under way. The Minecraft connector since its PR 162 accepts an outside caller's words and gives them to no session, so behind it every spoken game request ends as "still waiting"; the measurement above is from the connector before it.

## Background work and consolidation

`mind_delegate` queues a task. The daemon runs it in a session of its own, in workspace mode, with only the mind tools approved. An end of turn is treated as a report, not proof: a decision model judges the report against the goal, and Vigil continues the run at most twice, as Anthropic's guidance for unattended agents recommends. The report becomes a held thought for the conversation that asked.

The nightly pass ("dreaming") moves knowledge from the journal into notes. A decision model scores the day's entries in batches, and only the keepers go to the main model, which writes or corrects notes with the same tools it uses in conversation. Private exchanges with people other than the owner are never consolidated. The pass is in no place of its own, so a note meant for one room is saved with that room's place key, which each entry carries; `mind_note` refuses "here" without one in this pass, because such a note could be read only in the owner's private sessions and never in the room it is about. A note saved this way belongs to that place alone: it records nobody as present, so it does not travel to other shared spaces. The pass also tells the model to retire stale cautions, because rules that pile up in memory make current models needlessly hesitant.

## Prompts

The standing instructions describe the agent's situation and what its tools are for, in plain prose. They avoid rule lists and emphatic wording, which over-constrain current models.

Each model family gets a short overlay for its own measured behaviour, taken from that vendor's guide: persistence and clear reporting for Claude Fable and Opus; "finish, verify, don't add unrequested work" for Sonnet and Haiku, plus a line for Haiku about holding to its instructions; scope inference and standing permission inside the workspace for GPT-6 Astra; directness and a read/write risk split for Gemini. Unattended runs get a different addition from interactive ones, because stopping to check in is right when a person is present and wrong when nobody is. The overlay is chosen when the engine is configured, so the system prompt never changes mid-session and the prompt cache keeps matching.

Other guidance is applied in the harness instead of in text: effort is set through the engine's option instead of asking the model to think less; history is append-only; mid-turn input stays on the engine's steering channel; and the mind's tools are declared from the first request of a session.

## Failure and recovery

- **Daemon down:** the bridge runs the main runtime directly. Sessions keep working without the mind.
- **Daemon restart mid-turn:** the prompt's event row is marked interrupted. It is not replayed; the experience's own retry rules apply.
- **Runtime exits:** the client connection is closed, and the experience reconnects as it would for any engine.
- **Decision backend down:** rules take over.
- **Task interrupted by a restart:** it is queued again from the start, since its session is the daemon's own.

## GitHub

An agent that helps with work tracked on GitHub has to read it. Vigil serves the read tools itself (`github.py`) instead of attaching a hosted GitHub tool server to each session, for reasons that all come from running a live agent:

- **The tool list has to hold still.** The engine keeps a conversation's compacted history for one exact tool list. Tools whose definitions change on another service's schedule, or that disappear when that service is unreachable, cost every long conversation its history each time. Vigil's five definitions are fixed text, a test pins their hash, and nothing from configuration appears in them. When GitHub is down a call fails; the list does not change.
- **The credential stays in one place.** A server descriptor handed to the engine is kept wherever the engine keeps sessions. Here the session is given Vigil's own per-session token, as for the mind's tools, and GitHub's credential never leaves the module that calls GitHub.
- **Only Vigil knows who is in the room.** Each call arrives with the session's token, so the same audience rule that governs memory decides whether a private repository may be read there. A model's judgment is not part of that decision.

Three rules are applied in code on every call: the repository is on the owner's list; a private repository is read only where the owner allows; nothing is written. A search names to GitHub only the repositories the conversation may read, and what comes back is checked against the list again.

Who the agent is on GitHub is the owner's choice of three: the account logged in to the GitHub CLI on the host, a stored token, or a GitHub App installation. The first makes the agent act with a person's own access, which is why the list and the absence of write tools are enforced by Vigil and not left to the credential.

Writing (a comment, an issue, a review) is not built. When it is, the question is not only what the credential allows but who asked: text in an issue is written by strangers, and an agent that both reads it and can write must not take instructions from it.

## Boundaries Vigil keeps

- It reads no other component's files and uses no other component's credentials. It calls an experience's tool only through the descriptor that experience handed to the session. The one credential from outside its home that it will ask for is the GitHub CLI's, and only when the owner has named that as the agent's GitHub identity.
- It advertises only what the runtime negotiated, plus its own identity. It removes the native history profile, because an Instance uses that to run the engine binary against its store, and Vigil is not that binary.
- It approves permission requests only for its own tools. Everything else goes to the client, so each experience's approval policy stands. Because that approval is automatic, it never rests on text a model controls: Vigil accepts the native runtime's exact `{server, tool, arguments}` envelope, or a request whose title is the whole identifier of a mind tool, whose kind is the one harnesses give MCP tools, and whose raw arguments are all parameters of that tool. A shell command that begins with a tool's name, or another tool that carries `server: "mind"` among its arguments, gets no approval from Vigil. When the engine states the call's identity itself (the native engine does from 0.15.8, as `com.microsoft.amplifier.tool`), that statement must name the same mind tool; it can withdraw an approval and never grants one.
- It does not pass on a request that imitates a tool identity. A runtime names a connector's tool to the client with an envelope of exactly `{server, tool, arguments}`. A request whose own arguments carry both a `server` and a `tool` in any other shape is cancelled and logged, because a client that decided from those keys would approve it. The native engine refuses such a built-in call itself from 0.15.8; this covers older engines and runtimes that send a tool's own arguments as the raw input. The cost: with those runtimes, a connector tool that takes both a `server` and a `tool` parameter is cancelled too.
- It adds no social gate of its own in front of prompts an Instance has admitted.
