"""`vigil serve`: the always-on process.

It owns the state, listens on a private socket for ACP attachments, serves the mind
tools over loopback HTTP, and runs the scheduler. Experiences come and go; this
process is what stays awake.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import logging.handlers
import os
import signal
import time
import secrets
import platform
from pathlib import Path
from typing import Any

from aiohttp import web

from . import __version__, engine, schedule
from .brief import local_now
from .conductor import STREAM_LIMIT, FrontLink
from .config import Config, ensure_layout, socket_path_problem
from .decisions import Decider
from . import github
from .mcp import McpServer
from .memory import Memory, owner_work_seen
from .mind import MIND_INSTRUCTIONS, TOOLS, WAKE_GRACE, WAKE_REFUSED, Mind
from .monitors import Monitors
from .oscompat import IS_WINDOWS, FileLock, chmod_private, endpoint_path, write_endpoint
from .outbox import Outbox
from .store import Store, now
from .telemetry import ContextIntelligenceForwarder

log = logging.getLogger("vigil")


class Daemon:
    def __init__(self, config: Config):
        self.config = config
        ensure_layout(config.home)
        self.store = Store(config.db_path)
        self.memory = Memory(self.store, config)
        reread = self.memory.reread_game_rows()
        if reread:
            log.info("read again %d game turn(s) that an earlier reader had filed as direct sessions", reread)
        self.telemetry = ContextIntelligenceForwarder.from_config(config)
        self.decider = Decider(config, self.store, telemetry=self.telemetry)
        self.mind = Mind(self)
        Outbox(config, self.store)  # validate attention_budget at startup
        self.monitors = Monitors(self)
        self.links: dict[int, FrontLink] = {}
        self.started = time.time()
        self._wake = asyncio.Event()
        self._stop = asyncio.Event()
        self._model: str | None = None
        self._ipc_token: str | None = None

    @property
    def outbox(self) -> Outbox:
        return Outbox(self.config, self.store)

    def engine_model(self) -> str:
        if self._model is None:
            self._model = engine.model(self.config) or ""
        return self._model

    def kick(self) -> None:
        self._wake.set()

    # ---- ACP attachments -----------------------------------------------------------
    async def _attach(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), 5)
            hello = json.loads(line)
            if not isinstance(hello, dict) or hello.get("vigil") != "attach":
                raise ValueError("not an attach")
            if self._ipc_token is not None:
                supplied = str(hello.get("token") or "")
                if not secrets.compare_digest(supplied.encode(), self._ipc_token.encode()):
                    raise ValueError("unauthorized attach")
        except Exception:
            writer.close()
            return
        link = FrontLink(self, reader, writer, hello)
        self.links[link.id] = link
        try:
            await link.run()
        finally:
            self.links.pop(link.id, None)

    # ---- control API ---------------------------------------------------------------
    def _authorized(self, request: web.Request) -> bool:
        expected = self.config.secret("control-token")
        header = request.headers.get("Authorization", "")
        return bool(expected) and secrets.compare_digest(header.encode(), f"Bearer {expected}".encode())

    def self_status(self) -> dict[str, Any]:
        installed = engine.installation_status(self.config)
        procs = [link.runtime for link in self.links.values()] + list(self.mind.home.procs.values())
        if self.monitors.proc:
            procs.append(self.monitors.proc)
        def process_sha256(proc) -> str | None:
            if platform.system() == "Linux":
                try:
                    return engine._sha256(Path(f"/proc/{proc.proc.pid}/exe"))
                except OSError:
                    pass
            return None

        running = [{
            "pid": proc.proc.pid, "runtime": proc.spec.name,
            "version": ((proc.initialize_result or {}).get("agentInfo") or {}).get("version"),
            "launch_sha256": proc.launch_sha256,
            "process_executable_sha256": process_sha256(proc),
        } for proc in procs if proc.alive]
        turns = len(self.mind.turns) + len(self.mind.home.turns) + int(self.monitors.active)
        return {
            "schema": 1, "vigil_version": __version__, "python_version": platform.python_version(),
            "pinned_runtime": {"version": engine.DEFAULT_VERSION, **engine.RELEASES.get(engine.DEFAULT_VERSION, {}).get(engine.platform_key(), {})},
            "installed_runtime": installed, "running_runtimes": running,
            "daemon_pid": os.getpid(), "uptime_seconds": int(time.time() - self.started),
            "active_turns": turns, "safe_idle": turns == 0 and not self.mind.home.busy and not self.mind._task_lock.locked() and not self._stop.is_set(),
            "idle_check_atomic": False,
        }

    async def _public_status(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        return web.json_response(self.self_status())

    async def _monitors(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        # No last_compared_json/cursors in operational status: those can be mailbox data.
        return web.json_response({"monitors": [dict(r) for r in self.store.q(
            "SELECT id,state,next_run,last_checked,last_fingerprint,last_error FROM monitors ORDER BY id")]})

    def proactive_routes(self) -> list[web.RouteDef]:
        return [web.get("/status", self._public_status),
                web.get("/control/monitors", self._monitors)]

    async def _status(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        store = self.store
        day = now() - 86400
        decided = store.one("SELECT count(*) AS n, sum(ok) AS ok, avg(ms) AS ms FROM decisions WHERE ts>?", (day,))
        by_purpose = {r["purpose"]: r["n"] for r in store.q("SELECT purpose, count(*) AS n FROM decisions WHERE ts>? GROUP BY purpose", (day,))}
        places = [dict(r) for r in store.q("SELECT surface, place_label, audience, count(*) AS turns, max(ts) AS last FROM journal WHERE ts>? GROUP BY place ORDER BY last DESC LIMIT 12", (now() - 7 * 86400,))]
        return web.json_response({
            "version": __version__,
            "agent": self.config.agent_name,
            "uptime_seconds": int(time.time() - self.started),
            "runtime": {"main": self.config.main_runtime, "background": self.config.background_runtime, "configured": self.config.runtime_names(), "model": self.engine_model()},
            "running_turns": len(self.mind.turns),
            "self_status": self.self_status(),
            "attached": [{"link": link.id, "sessions": sorted(link.sessions), "seconds": int(time.time() - link.opened)} for link in self.links.values()],
            "turns_24h": store.one("SELECT count(*) AS n FROM events WHERE kind='prompt' AND ts>?", (day,))["n"],
            "sessions_without_tools_24h": store.one("SELECT count(*) AS n FROM sessions WHERE updated>? AND turns>=1 AND tools_seen IS NULL", (day,))["n"],
            "quiet_wakes_24h": store.one("SELECT count(*) AS n FROM events WHERE kind='prompt' AND ts>? AND result LIKE '%quiet%'", (day,))["n"],
            "places": places,
            "people": store.one("SELECT count(*) AS n FROM people")["n"],
            "notes": store.one("SELECT count(*) AS n FROM notes WHERE archived=0")["n"],
            "journal": store.one("SELECT count(*) AS n FROM journal")["n"],
            "pending_follow_ups": store.one("SELECT count(*) AS n FROM thoughts WHERE state='pending'")["n"],
            "tasks": {r["state"]: r["n"] for r in store.q("SELECT state, count(*) AS n FROM tasks GROUP BY state")},
            "decisions_24h": {"count": decided["n"], "ok": decided["ok"] or 0, "avg_ms": round(decided["ms"] or 0), "by_purpose": by_purpose,
                              "backends": [b.name for b in self.decider.backends]},
            "last_dream": store.meta_get("last_dream"),
            "last_dream_check": store.meta_get("last_dream_check"),
            "last_dream_error": store.meta_get("last_dream_error"),
            "wake_refusals": self._wake_refusals(),
            "wake_broken": self._wake_broken(),
            "overdue": self._overdue(),
            "telemetry": self.telemetry.snapshot(),
        })

    def _overdue(self) -> list[dict[str, Any]]:
        """What is held for a place and has been due for a while with no turn there to
        bring it up. A place whose connector has no wake tool starts a turn only when
        someone speaks, and nothing else shows that the agent's own work is waiting."""
        late: dict[str, dict[str, Any]] = {}
        for thought in self.memory.thoughts_pending():
            if thought["scope"] != "here" or owner_work_seen(thought) or thought["due"] > now() - WAKE_GRACE:
                continue
            entry = late.setdefault(thought["place"], {"place": thought["place_label"] or thought["place"], "count": 0, "since": thought["due"]})
            entry["count"], entry["since"] = entry["count"] + 1, min(entry["since"], thought["due"])
        return list(late.values())

    def _wake_refusals(self) -> list[dict[str, Any]]:
        """Places whose connector will not set a wake-up: what the agent holds for them
        waits until someone speaks there. A place can go quiet for a reason that is
        settled in front of Vigil, where no turn of its own ever fails."""
        refusals = []
        for row in self.store.q("SELECT key, value FROM meta WHERE key LIKE ?", (WAKE_REFUSED + "%",)):
            try:
                record = json.loads(row["value"])
            except ValueError:
                continue
            place = row["key"][len(WAKE_REFUSED):]
            label = self.store.one("SELECT place_label FROM journal WHERE place=? AND place_label!='' ORDER BY id DESC LIMIT 1", (place,))
            refusals.append({"place": label["place_label"] if label else place, "since": record.get("since"), "last": record.get("last"),
                             "count": record.get("count"), "reason": record.get("reason")})
        return refusals

    def _wake_broken(self) -> list[dict[str, Any]]:
        """Places that have lost their wake-ups until someone puts the connector right."""
        return [{"place": place, "since": record.get("since"), "reason": record.get("reason")}
                for place, record in schedule.broken_wakes(self.store)]

    async def _doctor(self, request: web.Request) -> web.Response:
        """Health checks, each "ok", "warn" or "fail". Saved connectors are asked now,
        with a read-only tool list, rather than trusted until something is owed."""
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        unreachable = await self.mind.check_wakes()
        checks: list[dict[str, str]] = []
        broken = self._wake_broken()
        for item in broken:
            checks.append({"level": "fail", "check": f"wake-up for {item['place']}: {item['reason']}",
                           "fix": f"send a message in {item['place']} so its connector hands over a current credential, then run `vigil doctor` again; "
                                  "if the place is retired, hold it with `vigil wake --hold`"})
        for item in unreachable:
            checks.append({"level": "warn", "check": f"wake-up for {item['place']}: {item['reason']}", "fix": "check that the connector is running"})
        for item in self._wake_refusals():
            if item["place"] not in {entry["place"] for entry in broken}:
                checks.append({"level": "warn", "check": f"wake-up for {item['place']}: {item['reason']}", "fix": "see logs/vigil.log; it is asked again on its own"})
        if not checks:
            checks.append({"level": "ok", "check": "wake-ups: no connector has turned one away", "fix": ""})
        error = self.store.meta_get("last_dream_error")
        if error:
            checks.append({"level": "fail", "check": f"consolidation did not finish ({error})",
                           "fix": "see logs/vigil.log, check the background runtime, then run `vigil dream`"})
        else:
            checks.append({"level": "ok", "check": f"consolidation: last done {self.store.meta_get('last_dream') or 'never'}", "fix": ""})
        return web.json_response({"healthy": not any(c["level"] == "fail" for c in checks), "checks": checks})

    async def _dream(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        return web.json_response(await self.mind.dream())

    # ---- scheduler -----------------------------------------------------------------
    async def _scheduler(self) -> None:
        """Timers do not start runs themselves. This loop polls for what is due, turns
        it into work, and goes back to sleep. Sleeping costs no tokens."""
        while not self._stop.is_set():
            try:
                await self.mind.run_queued_tasks()
                await self.mind.tend_wakes()
                await self._maybe_dream()
                if int(time.time()) % 3600 < 30:
                    self.store.prune()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("scheduler pass failed")
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), 20)
            except TimeoutError:
                pass

    async def _monitor_loop(self) -> None:
        """Source checks must not wait for a long-running delegated task to finish."""
        while not self._stop.is_set():
            try:
                await self.monitors.run_due()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.warning("monitor pass failed: %s", type(error).__name__)
            await asyncio.sleep(20)

    async def _maybe_dream(self) -> None:
        at = schedule.effective_dream_at(self.config, self.store)
        if at in ("", "off"):
            return
        local = local_now(self.config)
        try:
            hour, minute = (int(part) for part in at.split(":"))
        except ValueError:
            return
        today = datetime.date.today().isoformat()
        if self.store.meta_get("last_dream_check") == today or (local.hour, local.minute) < (hour, minute):
            return
        if self.links:  # wait for a quiet moment
            return
        result = await self.mind.dream()
        if result["entries"] or "reviewed" in result or "error" in result:
            log.info("consolidation: %s", result)

    # ---- lifecycle -----------------------------------------------------------------
    async def run(self) -> None:
        lock = FileLock(self.config.home / "run/daemon.lock")
        try:
            lock.__enter__()
        except BlockingIOError:
            raise RuntimeError("A Vigil daemon is already running for this home.") from None
        try:
            await self._run()
        finally:
            lock.__exit__(None, None, None)

    async def _start_attach_server(self) -> tuple[asyncio.AbstractServer, Path, str]:
        if IS_WINDOWS:
            self._ipc_token = secrets.token_urlsafe(32)
            server = await asyncio.start_server(self._attach, "127.0.0.1", 0, limit=STREAM_LIMIT)
            port = server.sockets[0].getsockname()[1]
            ep = write_endpoint(self.config.home, "127.0.0.1", port, self._ipc_token)
            return server, ep, f"tcp://127.0.0.1:{port} ({ep})"
        path = self.config.socket_path
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.exists():
            path.unlink()
        server = await asyncio.start_unix_server(self._attach, path=str(path), limit=STREAM_LIMIT)
        chmod_private(path, 0o600)
        return server, path, str(path)

    def _install_signal_handlers(self, loop: asyncio.AbstractEventLoop) -> None:
        if IS_WINDOWS:
            def _handle(_signum: int, _frame: Any) -> None:
                loop.call_soon_threadsafe(self._stop.set)
            for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
                sig = getattr(signal, name, None)
                if sig is not None:
                    try:
                        signal.signal(sig, _handle)
                    except (OSError, ValueError):
                        pass
            return
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self._stop.set)

    async def _run(self) -> None:
        self.monitors.sync()
        interrupted = self.store.recover_events()
        if interrupted:
            log.warning("%s turn(s) were in flight when the daemon last stopped; they are marked interrupted, not replayed", interrupted)
        self.store.run("UPDATE tasks SET state='queued' WHERE state='running'")
        if not self.config.secret("control-token"):
            import secrets as pysecrets
            self.config.write_secret("control-token", pysecrets.token_urlsafe(32))

        app = web.Application(client_max_size=4 * 1024 * 1024)
        mcp = McpServer(TOOLS, self.mind.valid_token, self.mind.call, MIND_INSTRUCTIONS)
        app.add_routes(mcp.routes())
        if self.mind.github is not None:
            for problem in github.problems(self.config):
                log.warning("%s", problem)
            # The session token says which conversation a call comes from. Using it here
            # is not evidence that the runtime opened the mind's own tools.
            app.add_routes(McpServer(github.TOOLS, lambda token: token in self.mind.tokens, self.mind.github_call, github.INSTRUCTIONS,
                                     path=github.PATH, name=github.SERVER, title="GitHub, read only").routes())
        app.add_routes([web.get("/control/status", self._status), web.post("/control/dream", self._dream),
                        web.get("/control/doctor", self._doctor)])
        app.add_routes(self.proactive_routes())
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", self.config.mcp_port).start()

        server, cleanup_path, listen_desc = await self._start_attach_server()

        loop = asyncio.get_running_loop()
        self._install_signal_handlers(loop)
        self.telemetry.start()
        scheduler = asyncio.create_task(self._scheduler())
        monitor_loop = asyncio.create_task(self._monitor_loop())
        log.info("vigil %s awake for %s: socket %s, mind %s, runtime %s (%s)", __version__, self.config.agent_name, listen_desc,
                 self.config.mind_url, self.config.main_runtime, self.engine_model() or "model unknown")
        try:
            await self._stop.wait()
        finally:
            scheduler.cancel()
            monitor_loop.cancel()
            await asyncio.gather(scheduler, monitor_loop, return_exceptions=True)
            server.close()  # no new connections; the bridge falls back to the runtime meanwhile
            # Let turns that are running finish. Cutting one off leaves its experience
            # unsure what happened (a game connector then holds further work for review).
            drain = float(self.config.get("server.drain_seconds", 45))
            waited = 0.0
            if self.mind.turns:
                log.info("stopping: waiting up to %.0fs for %d running turn(s)", drain, len(self.mind.turns))
            while self.mind.turns and waited < drain:
                await asyncio.sleep(0.25)
                waited += 0.25
            if self.mind.turns:
                log.warning("stopping with %d turn(s) still running after %.0fs; they are cut off", len(self.mind.turns), drain)
            else:
                log.info("stopping")
            for link in list(self.links.values()):
                await link.close()
            await self.mind.close()
            await self.decider.close()
            await self.telemetry.close()
            await runner.cleanup()
            for stale in (cleanup_path, endpoint_path(self.config.home)):
                try:
                    stale.unlink()
                except OSError:
                    pass
            self.store.close()


def serve(home: str) -> None:
    config = Config.load(home)
    if problem := socket_path_problem(config.home):
        raise SystemExit(problem)
    ensure_layout(config.home)
    handler = logging.handlers.RotatingFileHandler(config.log_dir / "vigil.log", maxBytes=8 * 1024 * 1024, backupCount=3)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        handlers=[handler, logging.StreamHandler()])
    asyncio.run(Daemon(config).run())
