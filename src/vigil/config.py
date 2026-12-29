"""Vigil home layout and configuration.

One Vigil home belongs to one agent. It holds the configuration, the private
secrets, the state database and the runtime's own home. The module is
standard-library only so the ACP shim can import it cheaply.
"""

from __future__ import annotations

import copy
import json
import os
import re
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .oscompat import IS_WINDOWS, chmod_private, private_file_readable, write_private_text

CONFIG_FILE = "vigil.toml"

#: Variables a spawned runtime inherits from the daemon. Everything else is dropped,
#: which matches how Instance and the adapters launch their ACP children.
_POSIX_PASS_ENV = ("PATH", "USER", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP", "SSL_CERT_FILE", "SSL_CERT_DIR")
_WINDOWS_PASS_ENV = (
    "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT",
    "USERPROFILE", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA",
    "USERNAME", "USERDOMAIN", "HOMEDRIVE", "HOMEPATH",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE",
)
PASS_ENV = _POSIX_PASS_ENV + (_WINDOWS_PASS_ENV if IS_WINDOWS else ())


@dataclass
class RuntimeSpec:
    """An ACP agent Vigil can drive: the built-in native runtime or any other ACP command."""

    name: str
    command: list[str]
    cwd: str
    env: dict[str, str] = field(default_factory=dict)
    secret_env: dict[str, str] = field(default_factory=dict)
    #: "native" runtimes get engine-specific features (per-turn effort, context snapshots).
    kind: str = "acp"
    #: An ACP auth method the runtime accepts without a person, such as "api-key" when
    #: the key is supplied through `secret_env`. Used when the runtime asks to authenticate.
    auth_method: str = ""
    #: Set false for an agent that advertises HTTP MCP but refuses servers a client adds
    #: (some fail the whole conversation). Vigil then keeps its tools back and tells the
    #: model it has no notebook there; the presence brief still works.
    mind_tools: bool = True


@dataclass
class DecisionBackend:
    name: str
    provider: str  # "system_one" | "openai_decisions"
    endpoint: str
    model: str
    auth: str = "bearer"  # "bearer" | "api-key" | "none"
    secret: str = ""
    timeout_seconds: float = 4.0
    checkpoint: str | None = None


@dataclass
class ContextIntelligenceTelemetryConfig:
    enabled: bool = False
    endpoint: str = ""
    token_env: str = ""
    token_file: str = ""
    secret: str = ""
    source_name: str = ""
    batch_size: int = 16
    flush_interval_seconds: float = 2.0
    timeout_seconds: float = 3.0
    max_queue_size: int = 256
    include_content: bool = False


class Config:
    def __init__(self, home: Path, raw: dict[str, Any]):
        self.home = home
        self.raw = raw

    # ---- loading -------------------------------------------------------------------
    @classmethod
    def load(cls, home: str | os.PathLike[str]) -> Config:
        home = Path(home).expanduser().resolve()
        with open(home / CONFIG_FILE, "rb") as handle:
            return cls(home, tomllib.load(handle))

    def expand(self, value: str) -> str:
        return value.replace("${VIGIL_HOME}", str(self.home))

    def get(self, path: str, default: Any = None) -> Any:
        node: Any = self.raw
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    # ---- paths ---------------------------------------------------------------------
    @property
    def socket_path(self) -> Path:
        return socket_path(self.home)

    @property
    def db_path(self) -> Path:
        return self.home / "state.sqlite3"

    @property
    def memory_dir(self) -> Path:
        return self.home / "memory"

    @property
    def log_dir(self) -> Path:
        return self.home / "logs"

    @property
    def secrets_dir(self) -> Path:
        return self.home / "secrets"

    @property
    def workspace(self) -> str:
        return self.expand(self.get("agent.workspace", "${VIGIL_HOME}/workspace"))

    # ---- identity ------------------------------------------------------------------
    @property
    def agent_name(self) -> str:
        return self.get("agent.name", "Agent")

    @property
    def timezone(self) -> str:
        return self.get("agent.timezone", "UTC")

    @property
    def owner(self) -> dict[str, Any]:
        return self.get("owner", {}) or {}

    # ---- server --------------------------------------------------------------------
    @property
    def mcp_port(self) -> int:
        return int(self.get("server.mcp_port", 47821))

    @property
    def mind_url(self) -> str:
        return f"http://127.0.0.1:{self.mcp_port}/mcp"

    # ---- secrets -------------------------------------------------------------------
    def secret(self, name: str) -> str | None:
        """Read a named secret. Files must be private to the owner, like every other
        Constellation component requires."""
        if not name or "/" in name or "\\" in name or name.startswith("."):
            return None
        path = self.secrets_dir / name
        if not private_file_readable(path):
            return None
        try:
            return path.read_text(encoding="utf-8").strip() or None
        except OSError:
            return None

    def write_secret(self, name: str, value: str) -> None:
        write_private_text(self.secrets_dir / name, value.strip() + "\n", mode=0o600)

    # ---- runtimes ------------------------------------------------------------------
    @property
    def main_runtime(self) -> str:
        return self.get("runtime.main", "native")

    @property
    def background_runtime(self) -> str:
        return self.get("runtime.background", self.main_runtime)

    def runtime_names(self) -> list[str]:
        return sorted((self.get("runtimes", {}) or {}).keys())

    def runtime(self, name: str) -> RuntimeSpec:
        table = (self.get("runtimes", {}) or {}).get(name)
        if not table:
            raise KeyError(f"Runtime '{name}' is not configured in {CONFIG_FILE}")
        command = [self.expand(part) for part in table.get("command", [])]
        if not command:
            raise ValueError(f"Runtime '{name}' has no command")
        return RuntimeSpec(
            name=name,
            command=command,
            cwd=self.expand(table.get("cwd", self.workspace)),
            env={k: self.expand(str(v)) for k, v in (table.get("env") or {}).items()},
            secret_env=dict(table.get("secret_env") or {}),
            kind=table.get("kind", "acp"),
            auth_method=str(table.get("auth_method", "")),
            mind_tools=table.get("mind_tools", True) is not False,
        )

    def runtime_env(self, spec: RuntimeSpec) -> dict[str, str]:
        env = {key: os.environ[key] for key in PASS_ENV if key in os.environ}
        env["HOME"] = str(self.home / "runtime-home" / spec.name)
        Path(env["HOME"]).mkdir(mode=0o700, parents=True, exist_ok=True)
        env.update(spec.env)
        for variable, secret_name in spec.secret_env.items():
            value = self.secret(secret_name)
            if value:
                env[variable] = value
        return env

    # ---- decisions -----------------------------------------------------------------
    def decision_backends(self) -> list[DecisionBackend]:
        out = []
        for table in self.get("decisions.backends", []) or []:
            raw_checkpoint = table.get("checkpoint")
            checkpoint = str(raw_checkpoint).strip() if isinstance(raw_checkpoint, str) and raw_checkpoint.strip() else None
            out.append(
                DecisionBackend(
                    name=table["name"],
                    provider=table.get("provider", "system_one"),
                    endpoint=table["endpoint"],
                    model=table["model"],
                    auth=table.get("auth", "bearer"),
                    secret=table.get("secret", ""),
                    timeout_seconds=float(table.get("timeout_seconds", 4.0)),
                    checkpoint=checkpoint,
                )
            )
        return out

    # ---- telemetry -----------------------------------------------------------------
    def context_intelligence_telemetry(self) -> ContextIntelligenceTelemetryConfig:
        table = self.get("telemetry.context_intelligence")
        if not isinstance(table, dict):
            return ContextIntelligenceTelemetryConfig()

        def _int(key: str, default: int, minimum: int) -> int:
            raw = table.get(key, default)
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                return default
            return max(minimum, int(raw))

        def _float(key: str, default: float, minimum: float) -> float:
            raw = table.get(key, default)
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                return default
            return max(minimum, float(raw))

        raw_token_file = str(table.get("token_file") or "").strip()
        token_file = self.expand(raw_token_file) if raw_token_file else ""
        raw_source = str(table.get("source_name") or "").strip()
        if not raw_source:
            slug = re.sub(r"[^a-z0-9_-]+", "-", self.agent_name.lower()).strip("-_") or "agent"
            raw_source = f"vigil-{slug}"
        return ContextIntelligenceTelemetryConfig(
            enabled=table.get("enabled") is True,
            endpoint=str(table.get("endpoint") or "").strip(),
            token_env=str(table.get("token_env") or "").strip(),
            token_file=token_file,
            secret=str(table.get("secret") or "").strip(),
            source_name=raw_source,
            batch_size=_int("batch_size", 16, 1),
            flush_interval_seconds=_float("flush_interval_seconds", 2.0, 0.05),
            timeout_seconds=_float("timeout_seconds", 3.0, 0.1),
            max_queue_size=_int("max_queue_size", 256, 1),
            include_content=table.get("include_content") is True,
        )

    # ---- mind ----------------------------------------------------------------------
    def mind(self, key: str, default: Any) -> Any:
        if self.get("mind.profile") == "personal_assistant":
            defaults = {"cross_space": "strict", "brief_max_chars": 2800}
            default = defaults.get(key, default)
        return self.get(f"mind.{key}", default)


def ensure_layout(home: Path) -> None:
    for sub in ("run", "logs", "secrets", "memory", "workspace"):
        (home / sub).mkdir(mode=0o700, parents=True, exist_ok=True)
    chmod_private(home, 0o700)


#: A Unix socket's path has to fit the kernel's address structure, terminator included:
#: 108 bytes on Linux, 104 on macOS.
SOCKET_PATH_LIMIT = 103 if sys.platform == "darwin" else 107


def socket_path(home: Path) -> Path:
    return home / "run" / "vigil.sock"


def socket_path_problem(home: Path) -> str | None:
    """Why the daemon could not listen under this home, or None. Without the daemon the
    bridge starts the runtime alone, and the agent then has no memory tools, so a home
    that cannot work is refused when it is created and when the daemon starts."""
    if IS_WINDOWS:
        # Windows attaches via authenticated loopback TCP (run/vigil.endpoint.json),
        # so the POSIX 104/108-byte Unix socket path limit does not apply.
        return None
    path = socket_path(home)
    size = len(os.fsencode(str(path)))
    if size > SOCKET_PATH_LIMIT:
        return f"{path} is {size} bytes long; a Unix socket path can be at most {SOCKET_PATH_LIMIT}. Use a home with a shorter path."
    return None


def _format_toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (int, float)):
        return str(value)
    raise ValueError(f"Unsupported TOML value in [owner].identities: {value!r}")


def _format_identities_toml(identities: list[dict[str, Any]]) -> str:
    items = []
    for item in identities:
        ordered_keys = ["surface", "handle"] + [k for k in item if k not in ("surface", "handle")]
        pairs = ", ".join(f"{k} = {_format_toml_value(item[k])}" for k in ordered_keys)
        items.append(f"{{ {pairs} }}")
    return f"identities = [{', '.join(items)}]"


def _scan_toml_array_end(lines: list[str], start_idx: int, owner_end: int) -> int:
    """Return the inclusive end line index of a TOML array starting at start_idx, or raise ValueError."""
    bracket_depth = 0
    found_open = False
    str_delim: str | None = None  # '"', "'", '"""', or "'''"
    escaped = False
    for idx in range(start_idx, owner_end):
        line = lines[idx]
        i = 0
        n = len(line)
        while i < n:
            ch = line[i]
            if str_delim is not None:
                if str_delim in ('"', '"""'):
                    if escaped:
                        escaped = False
                        i += 1
                        continue
                    if ch == "\\":
                        escaped = True
                        i += 1
                        continue
                if line.startswith(str_delim, i):
                    i += len(str_delim)
                    str_delim = None
                    continue
                i += 1
                continue
            if ch == "#":
                break
            if line.startswith('"""', i):
                str_delim = '"""'
                i += 3
                continue
            if line.startswith("'''", i):
                str_delim = "'''"
                i += 3
                continue
            if ch in ('"', "'"):
                str_delim = ch
                i += 1
                continue
            if ch == "[":
                bracket_depth += 1
                found_open = True
            elif ch == "]":
                bracket_depth -= 1
            i += 1
        if found_open and bracket_depth <= 0 and str_delim is None:
            return idx
    raise ValueError("Could not locate the end of `[owner].identities` array in vigil.toml.")


def _advance_toml_string_state(line: str, str_delim: str | None) -> str | None:
    """Track triple-quoted multiline TOML string state across lines."""
    i = 0
    n = len(line)
    escaped = False
    while i < n:
        ch = line[i]
        if str_delim is not None:
            if str_delim in ('"', '"""'):
                if escaped:
                    escaped = False
                    i += 1
                    continue
                if ch == "\\":
                    escaped = True
                    i += 1
                    continue
            if line.startswith(str_delim, i):
                i += len(str_delim)
                str_delim = None
                continue
            i += 1
            continue
        if ch == "#":
            break
        if line.startswith('"""', i):
            str_delim = '"""'
            i += 3
            continue
        if line.startswith("'''", i):
            str_delim = "'''"
            i += 3
            continue
        if ch in ('"', "'"):
            str_delim = ch
            i += 1
            continue
        i += 1
    if str_delim in ('"', "'"):
        return None
    return str_delim


def _replace_owner_identities_in_toml(text: str, replacement: str) -> str:
    """Replace or insert `identities = [...]` inside the `[owner]` section of vigil.toml."""
    lines = text.splitlines(keepends=True)
    header_re = re.compile(r"^\s*\[\[?([^\[\]]+)\]\]?\s*(?:#.*)?$")
    owner_start: int | None = None
    owner_end = len(lines)
    str_delim: str | None = None
    for idx, line in enumerate(lines):
        if str_delim is None:
            m = header_re.match(line)
            if m:
                section = m.group(1).strip().strip('"').strip("'")
                if owner_start is None:
                    if section == "owner" and not line.lstrip().startswith("[["):
                        owner_start = idx
                else:
                    owner_end = idx
                    break
        str_delim = _advance_toml_string_state(line, str_delim)
    if owner_start is None:
        sep = "\n\n" if text.strip() else ""
        return text.rstrip() + f"{sep}[owner]\n{replacement}\n"

    ident_re = re.compile(r"^\s*identities\s*=")
    str_delim = None
    for idx in range(owner_start + 1, owner_end):
        if str_delim is None and ident_re.match(lines[idx]):
            end_idx = _scan_toml_array_end(lines, idx, owner_end)
            new_lines = lines[:idx] + [replacement + "\n"] + lines[end_idx + 1 :]
            return "".join(new_lines)
        str_delim = _advance_toml_string_state(lines[idx], str_delim)

    insert_at = owner_end
    while insert_at > owner_start + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    prefix = list(lines[:insert_at])
    if prefix and not prefix[-1].endswith("\n"):
        prefix[-1] = prefix[-1] + "\n"
    new_lines = prefix + [replacement + "\n"] + lines[insert_at:]
    return "".join(new_lines)


def update_owner_identities(
    home: str | os.PathLike[str],
    *,
    add: tuple[str, str] | None = None,
    remove: tuple[str, str] | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Safely add or remove an `{ surface, handle }` entry under `[owner] identities` in vigil.toml."""
    if (add is None) == (remove is None):
        raise ValueError("Specify exactly one of add or remove.")
    target_home = Path(home).expanduser().resolve()
    cfg_path = target_home / CONFIG_FILE
    original = cfg_path.read_text(encoding="utf-8")
    try:
        parsed = tomllib.loads(original)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Could not parse {cfg_path}: {exc}") from exc
    owner_tbl = parsed.get("owner") or {}
    if not isinstance(owner_tbl, dict):
        raise ValueError(f"[owner] in {cfg_path} is not a table.")
    raw_identities = owner_tbl.get("identities")
    if raw_identities is None:
        identities: list[dict[str, Any]] = []
    elif isinstance(raw_identities, list):
        identities = []
        for entry in raw_identities:
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("surface"), str)
                or not isinstance(entry.get("handle"), str)
                or not entry["surface"].strip()
                or not entry["handle"].strip()
            ):
                raise ValueError(
                    f'Invalid [owner].identities entry in {cfg_path}: expected {{ surface = "...", handle = "..." }}, got {entry!r}'
                )
            identities.append(dict(entry))
    else:
        raise ValueError(f"[owner].identities in {cfg_path} must be a list of tables.")

    changed = False
    if add is not None:
        surface, handle = add[0].strip(), add[1].strip()
        if not surface or not handle:
            raise ValueError("Both --surface and --handle must be non-empty.")
        if not any(i["surface"] == surface and i["handle"] == handle for i in identities):
            identities.append({"surface": surface, "handle": handle})
            changed = True
    elif remove is not None:
        surface, handle = remove[0].strip(), remove[1].strip()
        if not surface or not handle:
            raise ValueError("Both --surface and --handle must be non-empty.")
        before_len = len(identities)
        identities = [i for i in identities if not (i["surface"] == surface and i["handle"] == handle)]
        changed = len(identities) != before_len

    if not changed:
        return False, identities

    updated = _replace_owner_identities_in_toml(original, _format_identities_toml(identities))
    try:
        reloaded = tomllib.loads(updated)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Refused writing {cfg_path}: updated TOML was invalid ({exc}).") from exc
    expected_doc = copy.deepcopy(parsed)
    expected_doc.setdefault("owner", {})["identities"] = identities
    if reloaded != expected_doc:
        raise ValueError(f"Refused writing {cfg_path}: updated TOML changed unexpected sections or keys.")
    write_private_text(cfg_path, updated, mode=0o600)
    return True, identities
