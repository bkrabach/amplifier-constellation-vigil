"""Read a prompt into a Scene: where the agent is, who is there, who can hear.

Each experience phrases its prompts differently. Vigil needs a few facts from every
one of them so one mind can serve all of them: the place, the audience, the person
speaking and what they said. Readers here are tolerant. A prompt from an experience
Vigil has never seen still yields a usable Scene with the most restrictive audience,
so a new adapter works on day one and gets sharper when a reader is added.

The audience is the part that carries privacy. The strongest evidence is the binding
Instance verified with the source provider and placed in its conversation
orientation. Adapter text is the fallback.
"""

from __future__ import annotations

import datetime
import json
import re
from dataclasses import asdict, dataclass, field
from typing import Any

INSTANCE_META = "io.github.bkrabach.agent-instance"
CONVERSATIONS_META = "com.microsoft.amplifier.conversations"

_ORIENTATION = re.compile(r"\[Conversation orientation\]\n(.*?)\n\[/Conversation orientation\]", re.S)
_SLACK_MARK = "Latest conversation projection:\n"
#: A Slack update that arrives while a turn is running: guidance, this line, then one JSON
#: object with the original `trigger` and, for a peer's message, an `awareness_input`.
_SLACK_UPDATE = "Incremental conversation update:\n"
_SLACK_AWARENESS_PREFIX = "Peer awareness for the already authorized active work, in source arrival order."
_SLACK_DECIDING_PREFIX = "Decide quietly whether you should contribute"
_PROJECTION_META = "com.microsoft.amplifier.conversation-projection"
_SNAPSHOT_META = "com.microsoft.amplifier.context-snapshot"
#: A game update that arrives while a turn is running: guidance, then one JSON object
#: whose `messages` are the public chat lines said since the last one.
_GAME_UPDATE = "Public Minecraft conversation updates"
_ROOM = re.compile(r"Room participants: (\{.*?\})\. Human speaker: (.*?)\. Trigger message: ", re.S)

#: Vigil's own follow-up marker, placed in the goal of an adapter-scheduled continuation
#: so the daemon can recognise its own wake-ups without spending a model call.
KEEPALIVE = re.compile(r"\[vigil:wake:([0-9a-f]{6,32})\]")


@dataclass
class Who:
    """A participant as one surface names them. `surface` is the identity namespace:
    the same human has a different handle in each Slack workspace and in Minecraft."""

    surface: str
    handle: str
    name: str = ""
    is_agent: bool = False


@dataclass
class Scene:
    session: str
    surface: str = "direct"  # slack | conversations | companion | minecraft | direct
    place: str = ""
    place_label: str = ""
    thread: str = ""
    audience: str = "unknown"  # owner | dm | group | unknown
    mode: str = "direct"  # direct | ambient | continuation | voice
    actor: Who | None = None
    participants: list[Who] = field(default_factory=list)
    heard: str = ""
    binding: dict[str, Any] | None = None
    identity_name: str | None = None
    self_handle: str | None = None
    wake: str | None = None
    #: This turn was started by the connector's one reminder for the conversation
    #: coming due, whoever set it. Other continuation turns leave that reminder pending.
    reminder: bool = False
    #: Fallback quiet participation-decision turn ("Decide quietly...") from an adapter
    #: without host-owned attention. Relayed without brief/triage/journaling.
    deciding: bool = False
    #: The source's own id for the message that started this turn, when it has one.
    source_id: str | None = None
    #: The experience shows nobody the text that ends a turn: what the agent says
    #: reaches people only through the experience's speech tools.
    speech_by_tool: bool = False
    #: The experience starts a turn for every public line anyone else says in this
    #: place, so the agent is present for an answer without asking to be woken.
    every_line: bool = False
    #: Other messages the experience showed with this turn that the agent did not take
    #: part in: (source id, who, text, source time or 0). Memory keeps them, so a room's
    #: history is the same from every place the agent later looks from.
    overheard: list[tuple[str, Who, str, float]] = field(default_factory=list)
    #: How much of the recent conversation is the agent's own: (its messages, messages
    #: counted, messages since it last spoke or None).
    share: tuple[int, int, int | None] | None = None
    #: Filled in by the mind once identities are resolved to people.
    actor_person: str | None = None
    people: dict[str, str] = field(default_factory=dict)
    #: Structured Instance facts are final, including a restrictive audience.
    audience_attested: bool = False

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def reply_hidden(self) -> bool:
        """Whether the text that ends this turn is shown to nobody. The game connector
        showed it only for a person's own message before its PR 162, and never since."""
        return self.speech_by_tool or (self.surface == "minecraft" and self.mode in ("ambient", "continuation", "wake"))

    @property
    def private(self) -> bool:
        return self.audience in ("owner", "dm")


def _texts(blocks: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str]]:
    return [(b, b["text"]) for b in blocks if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)]


def _is_instance_block(block: dict[str, Any], text: str) -> bool:
    """Whether the Instance wrote this part. Only its own mark on the part says so.

    The part's opening line is text anyone can type or attach. A part that only begins
    like the Instance's is what a person or a connector said: it is heard as words, and
    it never names the agent or says who is listening. Every released Instance (0.11
    and later) marks its parts, and one that did not would leave the audience at its
    most restrictive, never at the owner's."""
    meta = block.get("_meta")
    mark = meta.get(INSTANCE_META) if isinstance(meta, dict) else None
    return isinstance(mark, dict) and mark.get("context") is True


def _turn_facts(session: str, blocks: list[dict[str, Any]]) -> Scene | None:
    """Version-1 orientation, attested by an Instance-owned part, never prompt prose.

    Wire shape: _meta[INSTANCE_META] = {context:true, turn_facts:{version:1,...}}.
    A trusted text part may instead contain [Turn facts]\\n{...}\\n[/Turn facts].
    Adapters must have their Instance strip client-supplied marks before attestation;
    as with legacy orientation, this is a trusted ACP-client boundary, not a signature.
    Malformed or duplicate facts fail closed instead of falling back to owner prose.
    """
    candidates = []
    words = []
    for block, text in _texts(blocks):
        if not _is_instance_block(block, text):
            words.append(text)
            continue
        mark = block["_meta"][INSTANCE_META]
        if "turn_facts" in mark:
            candidates.append(mark["turn_facts"])
        elif text.startswith("[Turn facts]"):
            try:
                if not text.startswith("[Turn facts]\n") or not text.endswith("\n[/Turn facts]"):
                    raise ValueError("Malformed Turn Facts wrapper")
                candidates.append(json.loads(text.removeprefix("[Turn facts]\n").removesuffix("\n[/Turn facts]")))
            except ValueError:
                candidates.append(None)
    if not candidates:
        return None
    scene = Scene(session=session, place=f"session:{session}", heard="\n\n".join(words)[:6000])
    if len(candidates) != 1 or not isinstance(candidates[0], dict):
        return scene
    data = candidates[0]
    if type(data.get("version")) is not int or data["version"] != 1 or not all(isinstance(data.get(k), str) and data[k] for k in ("surface", "place")):
        return scene
    if data.get("audience") not in ("owner", "dm", "group", "unknown") or not isinstance(data.get("is_owner_private"), bool):
        return scene
    # A conflicting declaration never widens the audience.
    owner = data["is_owner_private"] is True and data["audience"] == "owner"
    audience = "owner" if owner else ("group" if data["audience"] == "owner" else data["audience"])

    def who(value: Any) -> Who | None:
        if not isinstance(value, dict) or not isinstance(value.get("handle"), str) or not value["handle"]:
            return None
        return Who(str(value.get("surface") or data["surface"]), value["handle"],
                   str(value.get("name") or ""), value.get("is_agent") is True)

    scene.surface, scene.place = data["surface"], data["place"]
    scene.place_label, scene.thread = str(data.get("place_label") or scene.place), str(data.get("thread") or "")
    scene.audience, scene.actor = audience, who(data.get("speaker"))
    scene.audience_attested = True
    participants = data.get("participants")
    if isinstance(participants, list):
        scene.participants = [person for entry in participants[:128] if (person := who(entry))]
    # Binding supplies owner attribution when the structured facts omit a speaker.
    scene.binding = {"owner": owner, "conversation_id": scene.place, "provider_id": scene.surface}
    return scene


def _json_tail(text: str, start: int) -> Any:
    try:
        value, _ = json.JSONDecoder().raw_decode(text[start:])
        return value
    except (ValueError, IndexError):
        return None


def _caller_words(section: str) -> str:
    """What the caller said, from a Companion request's "Current human source".

    A current Companion gives that section as a JSON list of timed speech fragments
    from both sides of the call. The caller's words are the user fragments, in order;
    the rest is the voice's own speech and timing. An older Companion gives the words
    as plain text, which is returned unchanged."""
    data = _json_tail(section, 0) if section.startswith("[") else None
    if not isinstance(data, list):
        return section
    words = [str(part.get("text") or "").strip() for part in data if isinstance(part, dict) and part.get("role") == "user"]
    return " ".join(word for word in words if word)


def _instance(scene: Scene, text: str) -> None:
    for line in text.splitlines()[1:4]:
        if line.startswith("Name: "):
            scene.identity_name = line[6:].strip() or None
            break
    match = _ORIENTATION.search(text)
    if not match:
        return
    body = match.group(1)
    brace = body.find("{")
    data = _json_tail(body, brace) if brace >= 0 else None
    if not isinstance(data, dict):
        return
    current = data.get("current")
    if isinstance(current, dict) and current.get("conversation_id"):
        scene.binding = {
            "provider_id": str(current.get("provider_id") or ""),
            "conversation_id": str(current.get("conversation_id") or ""),
            "thread_id": str(current.get("thread_id") or ""),
            "owner": current.get("owner") is True,
            "actor_id": str(current.get("actor_id") or ""),
            "label": str(current.get("label") or ""),
            "surface": str(current.get("surface") or ""),
        }
    else:
        # Orientation without a conversation grant is only produced for an owner
        # credential (the dashboard, Observatory Talk, a local owner client).
        scene.binding = {"owner": True, "provider_id": "", "conversation_id": "", "thread_id": "", "actor_id": "", "label": "", "surface": ""}


def _is_attested_slack_deciding(
    scene: Scene,
    block: dict[str, Any] | None,
    meta: dict[str, Any] | None,
) -> bool:
    """Require connector/host metadata before bypassing brief/triage for a deciding turn.

    Matches the real Slack Connector & AgentInstance wire shapes:
    - AgentInstance binding (`surface == "slack"` or `provider_id` starting with `slack:`)
    - Slack Connector `com.microsoft.amplifier.conversation-projection` (`provider_id` starting with `slack:`)
    - Slack Connector `com.microsoft.amplifier.context-snapshot` (`key` starting with `slack:` and
      `retainedText` carrying phase `"participation decision"`)
    """
    binding = scene.binding or {}
    if str(binding.get("surface") or "").lower() == "slack" or str(binding.get("provider_id") or "").startswith("slack:"):
        return True
    proj = (meta or {}).get(_PROJECTION_META)
    if isinstance(proj, dict) and str(proj.get("provider_id") or "").startswith("slack:"):
        return True
    snap = ((block or {}).get("_meta") or {}).get(_SNAPSHOT_META)
    if isinstance(snap, dict) and str(snap.get("key") or "").startswith("slack:"):
        retained = snap.get("retainedText")
        if isinstance(retained, str):
            try:
                parsed = json.loads(retained)
                if isinstance(parsed, dict) and parsed.get("phase") == "participation decision":
                    return True
            except ValueError:
                pass
    return False


def _slack(
    scene: Scene,
    text: str,
    block: dict[str, Any] | None = None,
    meta: dict[str, Any] | None = None,
) -> bool:
    at = text.find(_SLACK_MARK)
    is_deciding_prose = text.startswith(_SLACK_DECIDING_PREFIX)
    if not (text.startswith("Slack conversation delivery.") or is_deciding_prose) or at < 0:
        return False
    if is_deciding_prose and not _is_attested_slack_deciding(scene, block, meta):
        return False
    data = _json_tail(text, at + len(_SLACK_MARK))
    if not isinstance(data, dict):
        return False
    conv = data.get("conversation") or {}
    team, channel = str(conv.get("workspace") or ""), str(conv.get("channel") or "")
    namespace = f"slack:{team}"
    scene.surface = "slack"
    scene.place = f"{namespace}:{channel}"
    scene.thread = str(conv.get("thread") or "")
    scene.self_handle = data.get("your_slack_user_id")
    names: dict[str, str] = {}
    for member in data.get("participants_from_slack") or []:
        if not isinstance(member, dict) or not member.get("id"):
            continue
        handle = str(member["id"])
        names[handle] = str(member.get("name") or "")
        if handle != scene.self_handle:
            scene.participants.append(Who(namespace, handle, names[handle], bool(member.get("is_bot"))))
    trigger = data.get("trigger") or {}
    sender = str(trigger.get("sender") or "")
    if sender and sender != scene.self_handle:
        scene.actor = Who(namespace, sender, names.get(sender, ""), bool(trigger.get("bot")))
    scene.heard = str(trigger.get("text") or "")
    prefix = f"{namespace}:{channel}:"
    if trigger.get("ts"):
        scene.source_id = prefix + str(trigger["ts"])
    for message in (data.get("history") or [])[-60:]:
        if not isinstance(message, dict) or message.get("deleted") or not message.get("ts") or not str(message.get("text") or "").strip():
            continue
        who = str(message.get("sender") or "")
        if not who or who == scene.self_handle or prefix + str(message["ts"]) == scene.source_id:
            continue
        try:
            at = float(message["ts"])
        except (TypeError, ValueError):
            at = 0.0
        scene.overheard.append((prefix + str(message["ts"]), Who(namespace, who, names.get(who, ""), bool(message.get("bot"))), str(message["text"])[:4000], at))
    recent = [m for m in (data.get("history") or [])[-12:] if isinstance(m, dict) and not m.get("deleted")]
    if scene.self_handle and len(recent) >= 4:
        mine = [i for i, m in enumerate(recent) if m.get("sender") == scene.self_handle]
        scene.share = (len(mine), len(recent), (len(recent) - 1 - mine[-1]) if mine else None)
    kind = ((data.get("orientation") or {}).get("conversation_kind") or "").lower()
    if channel.startswith("D") or kind == "direct":
        scene.audience = "dm"
        scene.place_label = "a Slack direct message"
    else:
        scene.audience = "group"
        scene.place_label = "a Slack channel"
    wake_info = data.get("agent_wake")
    if isinstance(wake_info, dict) and wake_info.get("source") == "agent_wake":
        scene.mode, scene.reminder = "wake", True
        scene.wake = str(wake_info.get("id") or "") or None
    elif "accepted_work_continuation" in data:
        scene.mode, scene.reminder = "continuation", True
        note = json.dumps(data.get("accepted_work_continuation")) + str(data.get("continuation_note") or "")
        found = KEEPALIVE.search(note)
        scene.wake = found.group(1) if found else None
    elif is_deciding_prose:
        scene.mode = "ambient"
        scene.deciding = True
    elif "\nRead the room." in text[:400]:
        scene.mode = "ambient"
    return True


def _conversations(scene: Scene, text: str, meta: dict[str, Any]) -> bool:
    info = meta.get(CONVERSATIONS_META)
    if not isinstance(info, dict) or not info.get("conversationId"):
        return False
    namespace = "conversations"
    author = str(info.get("author") or "")
    scene.surface = "conversations"
    scene.place = f"conversations:{info['conversationId']}"
    scene.place_label = "a Conversations room"
    scene.heard = text
    if author:
        scene.actor = Who(namespace, author, author)
    if text.startswith("The live voice conversation delegated help"):
        scene.surface = "companion"
        scene.mode = "voice"
        scene.audience = "dm"
        # Every call is a new private room. Key the place on the caller so the agent
        # experiences "my calls with this person", not unrelated rooms.
        scene.place = f"companion:{author}" if author else scene.place
        scene.place_label = "a live Companion call"
        mark = "Current human source"
        at = text.find(mark)
        end = text.find("\n\nRecent conversation", at)
        if at >= 0:
            scene.heard = _caller_words(text[text.find("\n", at) + 1 : end if end > at else at + 4000].strip())
        if author:
            scene.participants.append(Who(namespace, author, author))
        return True
    room = _ROOM.search(text) if text.startswith("You are participating as ") else None
    if room:
        try:
            members = json.loads(room.group(1))
        except ValueError:
            members = {}
        people = [str(p if isinstance(p, str) else (p.get("username") or p.get("id") or p.get("name") or "")) for p in members.get("people") or []]
        agents = members.get("agents") or []
        for person in people:
            if person:
                scene.participants.append(Who(namespace, person, person))
        for agent in agents:
            ident = str(agent if isinstance(agent, str) else (agent.get("id") or agent.get("agent_id") or ""))
            label = ident if isinstance(agent, str) else str(agent.get("label") or ident)
            if ident:
                scene.participants.append(Who("conversations-agent", ident, label, True))
        scene.audience = "group" if len(people) > 1 or len(agents) > 1 else "dm"
        if "This is a group conversation." in text[:400]:
            scene.mode = "ambient"
        tail = text.rfind('"text":"')
        scene.heard = text[tail + 8 : tail + 2008] if tail >= 0 else ""
    else:
        scene.audience = "dm"
        if author:
            scene.participants.append(Who(namespace, author, author))
    return True


def _game_line(message: Any, self_handle: str | None) -> tuple[str, Who, str, float] | None:
    """One public line of game chat from someone else, as an overheard entry.

    The connector writes a chat line two ways: `username` and `message` for the message
    that starts a turn and for the human words that authorise activity, `author` and
    `text` for the room's recent conversation and for updates during a turn. A line
    without an id cannot be kept once, so it is left out."""
    if not isinstance(message, dict) or not message.get("id") or message.get("whisper"):
        return None
    who = str(message.get("author") or message.get("username") or "")
    text = str(message.get("text") or message.get("message") or "")
    source = str(message.get("source") or "human")
    if not who or who == self_handle or not text.strip() or source not in ("human", "agent"):
        return None
    at = 0.0
    fact = message.get("source_fact")
    stamp = fact.get("occurredAt") if isinstance(fact, dict) else None
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool):
        at = stamp / 1000.0
    elif isinstance(message.get("time"), str):
        try:
            at = datetime.datetime.fromisoformat(message["time"].replace("Z", "+00:00")).timestamp()
        except ValueError:
            at = 0.0
    return (f"minecraft:{message['id']}", Who("minecraft", who, who, source == "agent"), text[:4000], at)


#: How the game connector opens a prompt: since its PR 162, and before it.
GAME_CHAT, GAME_PLANNED = "Current Minecraft tool permissions:", "Current adapter permission policy for this turn:"


#: How the game connector opens the turn its `wake` tool was asked for.
GAME_WAKE = "Agent-requested wake. Nobody spoke in the game."


def _minecraft_chat(scene: Scene, texts: list[str]) -> None:
    """One public chat line, as the game connector sends it since its PR 162
    (`adapter.py`, `deliver`): its tool permissions, then a line of guidance followed by
    the message as JSON. Every public line from anyone else starts a turn of its own, so
    nothing else comes with it: no players, no recent conversation, no whisper. The
    connector plans nothing and posts nothing: the agent speaks with chat or tell."""
    scene.speech_by_tool = scene.every_line = True
    body = texts[-1] if len(texts) > 1 else ""
    at = body.find("{")
    message = _json_tail(body, at) if at >= 0 else None
    if body.startswith(GAME_WAKE):
        # The turn the connector's `wake` tool was asked for: nobody spoke. The id is
        # the asker's; `Mind._wake_arrived` decides whether it was Vigil's own request.
        scene.mode, scene.reminder = "wake", True
        if isinstance(message, dict) and message.get("source") == "agent_wake" and isinstance(message.get("id"), str):
            scene.wake = message["id"] or None
        return
    if not isinstance(message, dict) or not isinstance(message.get("username"), str) or not isinstance(message.get("message"), str):
        scene.heard = body  # not the chat line this reader knows: keep the words, name nobody
        return
    who, source = message["username"], str(message.get("source") or "")
    if who and source in ("human", "agent"):
        scene.actor = Who("minecraft", who, who, source == "agent")
    scene.heard = message["message"]
    if message.get("id"):
        scene.source_id = f"minecraft:{message['id']}"


def _minecraft(scene: Scene, texts: list[str]) -> bool:
    if not texts or not texts[0].startswith((GAME_CHAT, GAME_PLANNED)):
        return False
    scene.surface = "minecraft"
    scene.place = "minecraft:world"
    scene.place_label = "the Minecraft world"
    scene.audience = "group"
    if texts[0].startswith(GAME_CHAT):
        _minecraft_chat(scene, texts)
        return True
    namespace = "minecraft"
    body = texts[-1]
    at = body.rfind('{"messages": ')
    data = _json_tail(body, at) if at >= 0 else None
    if not isinstance(data, dict):
        return True
    world = data.get("world") or {}
    scene.self_handle = world.get("username")
    for player in world.get("players") or []:
        name = str(player if isinstance(player, str) else (player.get("username") or player.get("name") or ""))
        if name and name != scene.self_handle:
            scene.participants.append(Who(namespace, name, name))
    messages = [m for m in data.get("messages") or [] if isinstance(m, dict)]
    if messages:
        last = messages[-1]
        name = str(last.get("username") or "")
        source = str(last.get("source") or "human")
        if name and source in ("human", "agent"):
            scene.actor = Who(namespace, name, name, source == "agent")
        scene.heard = str(last.get("message") or "")
        if last.get("id"):
            scene.source_id = f"minecraft:{last['id']}"
        for message in messages[:-1][-40:]:
            who, text = str(message.get("username") or ""), str(message.get("message") or "")
            if not message.get("id") or not who or who == scene.self_handle or not text.strip() or message.get("whisper"):
                continue
            if str(message.get("source") or "human") not in ("human", "agent"):
                continue
            scene.overheard.append((f"minecraft:{message['id']}", Who(namespace, who, who, message.get("source") == "agent"), text[:4000], 0.0))
        if all(m.get("whisper") for m in messages):
            scene.audience = "dm"
        origin = last.get("installation_source")
        if isinstance(origin, dict):
            # Not game chat: another experience (a voice call, typically) passed a
            # person's words to this player privately, and the reply returns there.
            who = origin.get("actor") or {}
            scene.actor = Who("conversations", str(who.get("id") or "caller"), str(who.get("label") or ""))
            scene.participants = [scene.actor]
            scene.audience = "dm"
            if "voice" in str((origin.get("audience") or {}).get("experience") or ""):
                scene.mode = "voice"
        if source in ("activity", "continuation"):
            scene.mode = "ambient" if source == "activity" else "continuation"
        if source == "follow_up":
            # The agent's own reminder coming due, through the connector's `follow_up`
            # tool. Nobody spoke: the text is the private goal the reminder was set
            # with, and one that Vigil armed carries Vigil's marker.
            found = KEEPALIVE.search(scene.heard)
            scene.mode, scene.wake, scene.reminder = "continuation", found.group(1) if found else None, True
            scene.heard, scene.actor, scene.source_id = "", None, None
    if world.get("ambient_activity") or world.get("peer_proposal"):
        scene.mode = "ambient"
    if scene.audience == "group":
        # The connector starts a turn for some chat lines and holds the rest. Held lines
        # reach the agent only here: the room's recent conversation, and the human words
        # that authorise its activity. A person's question can arrive no other way.
        room = world.get("conversation") if isinstance(world.get("conversation"), dict) else {}
        grants = world.get("task_capabilities") if isinstance(world.get("task_capabilities"), dict) else {}
        seen = {entry[0] for entry in scene.overheard} | {scene.source_id}
        lines = []
        for message in [*(grants.get("delegation_sources") or []), *(room.get("messages") or [])]:
            entry = _game_line(message, scene.self_handle)
            if entry and entry[0] not in seen:
                seen.add(entry[0])
                lines.append(entry)
        scene.overheard.extend(sorted(lines, key=lambda entry: entry[3])[-40:])
    return True


def _slack_update(text: str, names: dict[str, str]) -> list[str] | None:
    """The one new message in a Slack update, or None when the text is not one.

    The update repeats the turn's original trigger, which the prompt already gave, so
    only a peer's `awareness_input` is new. A recognised update never falls through to
    the plain-text reading, whatever it holds: its guidance is not something anyone said."""
    at = text.find(_SLACK_UPDATE)
    data = _json_tail(text, at + len(_SLACK_UPDATE)) if at >= 0 else None
    if not isinstance(data, dict) or not isinstance(data.get("trigger"), dict):
        return None
    said = data.get("awareness_input")
    if not isinstance(said, dict) or said.get("deleted") or not str(said.get("text") or "").strip():
        return []
    sender = str(said.get("sender") or "")
    if sender and sender == data.get("your_slack_user_id"):
        return []
    who = names.get(sender) or (f"<@{sender}>" if sender else "someone")
    return [f'{who}: {said["text"]}']


def steering_heard(blocks: list[Any], names: dict[str, str] | None = None) -> str:
    """What people said in input that arrives while a turn is running.

    Experiences wrap that input the way they wrap a prompt: an Instance reference
    block, a line of guidance, then the facts as JSON. Memory should keep the words,
    one line per speaker, and none of the wrapping. `names` maps a surface handle to a
    display name for input that carries only handles. Never raises."""
    lines: list[str] = []
    for block in blocks or []:
        try:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = str(block.get("text") or "")
            if not text.strip() or _is_instance_block(block, text) or text.startswith("[Original input reference]"):
                continue
            probe = Scene(session="")
            if _slack(probe, text) and probe.heard:
                lines.append(f"{probe.actor.name}: {probe.heard}" if probe.actor and probe.actor.name else probe.heard)
                continue
            update = _slack_update(text, names or {})
            if update is not None:
                lines.extend(update)
                continue
            at = text.find("\n{")
            data = _json_tail(text, at + 1) if at >= 0 else None
            messages = data.get("messages") if isinstance(data, dict) else None
            if isinstance(messages, list):
                game = text.startswith(_GAME_UPDATE)
                for message in messages:
                    if not isinstance(message, dict) or (game and _game_line(message, None)):
                        continue  # steering_overheard keeps a game line under its speaker
                    said = message.get("message") or message.get("text")
                    if said:
                        lines.append(f'{message.get("username") or message.get("author") or "someone"}: {said}')
                continue
            lines.append(text.strip()[:1500])
        except Exception:  # a reader must never break a turn
            continue
    return "\n".join(lines)


def _slack_steering_overheard(
    text: str,
    self_handle: str | None = None,
    names: dict[str, str] | None = None,
) -> tuple[str, Who, str, float] | None:
    """Extract a Slack peer awareness message from an incremental steering update.

    Requires the Slack Connector's peer-awareness envelope prefix so untrusted
    attachment text blocks cannot forge an attributed overheard record."""
    if not text.startswith(_SLACK_AWARENESS_PREFIX):
        return None
    at_idx = text.find(_SLACK_UPDATE)
    if at_idx < 0:
        return None
    data = _json_tail(text, at_idx + len(_SLACK_UPDATE))
    if not isinstance(data, dict):
        return None
    conv = data.get("conversation") or {}
    team = str(conv.get("workspace") or conv.get("team") or "")
    channel = str(conv.get("channel") or "")
    said = data.get("awareness_input")
    if not team or not channel or not isinstance(said, dict) or said.get("deleted"):
        return None
    body = str(said.get("text") or "")
    if not body.strip():
        return None
    ts_str = str(said.get("ts") or "")
    sender = str(said.get("sender") or "")
    own_handle = self_handle or str(data.get("your_slack_user_id") or "")
    if not ts_str or not sender or (own_handle and sender == own_handle):
        return None
    known_names: dict[str, str] = {}
    for member in data.get("participants_from_slack") or []:
        if isinstance(member, dict) and member.get("id") and member.get("name"):
            known_names[str(member["id"])] = str(member["name"])
    if names:
        known_names.update({k: v for k, v in names.items() if v})
    try:
        ts_val = float(ts_str)
    except (TypeError, ValueError):
        ts_val = 0.0
    namespace = f"slack:{team}"
    return (
        f"{namespace}:{channel}:{ts_str}",
        Who(namespace, sender, known_names.get(sender, ""), bool(said.get("bot"))),
        body[:4000],
        ts_val,
    )


def steering_overheard(
    blocks: list[Any],
    self_handle: str | None = None,
    names: dict[str, str] | None = None,
    surface: str | None = None,
) -> list[tuple[str, Who, str, float]]:
    """Chat lines that arrive while a turn is running (Minecraft or Slack), as overheard entries.

    Each line carries its own speaker and source id so memory keeps it once under the
    person or peer agent who said it, deduplicated against later history snapshots.
    Slack awareness is read only from the first non-Instance text block (never
    attachment blocks). Never raises."""
    found: list[tuple[str, Who, str, float]] = []
    saw_content_block = False
    for block in blocks or []:
        try:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = str(block.get("text") or "")
            if not text.strip() or _is_instance_block(block, text) or text.startswith("[Original input reference]"):
                continue
            is_first_content = not saw_content_block
            saw_content_block = True
            if surface in (None, "minecraft") and text.startswith(_GAME_UPDATE):
                at = text.find("\n{")
                data = _json_tail(text, at + 1) if at >= 0 else None
                for message in (data.get("messages") or []) if isinstance(data, dict) else []:
                    entry = _game_line(message, self_handle)
                    if entry:
                        found.append(entry)
                continue
            if surface in (None, "slack") and is_first_content:
                slack_entry = _slack_steering_overheard(text, self_handle, names)
                if slack_entry is not None:
                    found.append(slack_entry)
        except Exception:  # a reader must never break a turn
            continue
    return found


def with_updates(heard: str, added: str, limit: int = 4000) -> str:
    """What a turn heard, with later input appended, within `limit` characters.

    When a long turn collects more than fits, the middle goes. The start stays because
    it is what began the turn and what the reply answers; the end stays because it is
    the newest."""
    joined = f"{heard}\n{added}" if heard else added
    if len(joined) <= limit:
        return joined
    head = joined[: limit // 2]
    return f"{head}\n…\n{joined[-(limit - len(head) - 3):]}"


def read(session: str, blocks: list[dict[str, Any]], meta: dict[str, Any] | None = None) -> Scene:
    """Build the Scene for one prompt. Never raises on unfamiliar input."""
    scene = Scene(session=session)
    meta = meta or {}
    user_texts: list[str] = []
    try:
        structured = _turn_facts(session, blocks or [])
        if structured is not None:
            return structured
        user_blocks: list[dict[str, Any]] = []
        for block, text in _texts(blocks or []):
            if _is_instance_block(block, text):
                _instance(scene, text)
            else:
                user_blocks.append(block)
                user_texts.append(text)
        first = user_texts[0] if user_texts else ""
        first_block = user_blocks[0] if user_blocks else None
        if not (_slack(scene, first, first_block, meta) or _conversations(scene, first, meta) or _minecraft(scene, user_texts)):
            scene.heard = "\n\n".join(user_texts)
            scene.place = "direct"
            scene.place_label = "a direct session"
            if scene.heard.lstrip().startswith("[Requested return "):
                found = KEEPALIVE.search(scene.heard)
                scene.mode, scene.wake, scene.reminder = "continuation", (found.group(1) if found else None), True
    except Exception:  # a reader must never break a turn
        scene.heard = scene.heard or "\n\n".join(user_texts)

    binding = scene.binding
    if binding:
        if binding.get("conversation_id"):
            # Instance verified this with the provider; prefer its place key so every
            # thread of one conversation, and every reconnect, lands in the same place.
            scene.place = f"{binding['provider_id']}|{binding['conversation_id']}"
            scene.thread = scene.thread or binding.get("thread_id") or ""
            if binding.get("label"):
                scene.place_label = binding["label"]
        if binding.get("owner"):
            scene.audience = "owner"
        elif scene.audience == "unknown":
            scene.audience = "group"
    if not scene.place:
        scene.place = f"session:{session}"
    scene.heard = scene.heard[:6000]
    return scene
