"""Provision and configure the default runtime: the Constellation native engine.

Vigil does not re-implement a model loop. Its default runtime is the same
`agent-runtime` binary an Instance installs, so every provider and model that engine
supports works here unchanged, and new ones arrive with an engine update. This module
downloads a pinned release, verifies it, and writes the engine settings Vigil cares
about (standing instructions for the bound model, limits, and trust in the mind's
own tools).
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from . import github, prompts
from .config import Config
from .oscompat import chmod_private, runtime_binary_name

REPOSITORY = "microsoft/amplifier-constellation-runtime"

#: Pinned releases. Hashes are the ones each release publishes in its `SHA256SUMS` and
#: per-package manifest. From 0.15.8 the engine states each tool's identity itself and
#: checks a built-in tool's arguments against its schema before asking permission.
#: From 0.15.9 a request for a tool name the session does not list gets an error for
#: that call, and the model can ask again, instead of the whole turn failing.
#: From 0.15.11 a session can compact after a reply with reasoning and no text; before
#: that, such a turn failed and the input waiting behind it was lost. 0.15.10 added an
#: approval-policy profile that applies only when the client negotiates it.
#: From 0.15.12 a long session keeps only the newest presence brief after a native
#: checkpoint too, and an Anthropic request leaves out reasoning whose instructions,
#: tools or earlier messages have since changed, which newer accounts refuse.
#: 0.15.13 added an owner command that reconciles a saved session with a changed list
#: of provider tools. From 0.15.14 the engine offers `workspace_attach_file`, which
#: sends a saved Markdown, text, CSV or JSON document (up to 200,000 bytes) to the
#: conversation as an embedded resource. It is one more built-in tool, so installing
#: it changes every session's tool list once.
#: Up to 0.15.15 one HTTP MCP tool call whose reply was lost shut that server's tools
#: out of the session until it was loaded again: on a live agent a failed Slack huddle
#: call left a conversation without any Slack tool, so it could not post what it had
#: been asked for. From 0.15.16 the outcome is recorded as unknown, and for the rest
#: of that turn only a different call to a tool the server marks read-only is sent;
#: the next turn is unaffected. 0.15.15 changed only the ChatGPT model catalog.
#: Neither changes a tool definition.
#: From 0.15.22 a remembered `Always allow` rule for an MCP tool (approval-policy
#: profile, client-negotiated) matches any call to that tool, not only one with
#: identical arguments. It still binds the connection, tool name, input schema,
#: read-only flag and workspace policy; built-in workspace and computer tools
#: stay exact. No tool definition changes.
RELEASES: dict[str, dict[str, dict[str, str]]] = {
    # Verified against SHA256SUMS, per-package manifests, and unpacked binaries.
    "0.15.22": {
        "linux-aarch64": {
            "asset_sha256": "8d559140cd64929cb17e3e043ce41369bb2df76104730d938b0a4e78f7a640d5",
            "binary_sha256": "f7e0e7aaffd19b8e9d9be96ecc5ab966bd2e2dd40f364c8b1ff53db5711803be",
        },
        "linux-x86_64": {
            "asset_sha256": "fa9aa5f15e17d77602f9a91c19d0172d49814684c43b4f20ad75ad442403bde7",
            "binary_sha256": "3e4a5c9b3da7a33fcb974a33efd5e61c500cd6e05efba488aeba307c9b112d42",
        },
        "macos-aarch64": {
            "asset_sha256": "08ec70dc0d833fefc8d2e40ed8793fae1629379de216111dee040cf67737266f",
            "binary_sha256": "947cf1fb76d911161f71b8f2cc00165bacd7f01c57cb4eb734f12cefccad1608",
        },
        "macos-x86_64": {
            "asset_sha256": "77cce6e3ba98bd44f7cfe70cc2f19112d0910ed4a92375f344e928d1bc4b7ef4",
            "binary_sha256": "23ecc00acfb94306988eda81875032c8f449f65b8dd69c6772e5ee5aa2936065",
        },
        "windows-x86_64": {
            "asset_sha256": "5bda25de5766ae136478d165168e10ada2747663eb30224ba920f90ec77dbb05",
            "binary_sha256": "f9e9e1bf6f67489fbb382c86b2104fe0f1168dbe08de83a9720413ab52380283",
        },
        "windows-aarch64": {
            "asset_sha256": "eb00f4d59a9487bf4329420a349e81f2437abc7948fec383309791eb36976cac",
            "binary_sha256": "18a53153976da8462ec20fa6a66af72868d0f42543ded8e80dd0b1ef900b2693",
        },
    },
    "0.15.21": {
        "linux-aarch64": {
            "asset_sha256": "10b5dc36be8d4206ae7ae0d4f0b6f7faa9d2e084b3bc3a4028d6a2b228b844ed",
            "binary_sha256": "e9e0b1c38fd3082ab5f98f184021887c382ef1b748cb3c67d175feb475ea1643",
        },
        "linux-x86_64": {
            "asset_sha256": "68a68ade95a9f0fa63786f4d8332826ab5c151615acf0aa09730da0aae24f220",
            "binary_sha256": "bbabc84653f3e975d427d1f9eff5a344048b2973d62d7d15e96a084b23135df8",
        },
        "macos-aarch64": {
            "asset_sha256": "406f81618c8e0a177e2c004962b4b8b5529dab8c0ec9f22f6f8ecfa5e1a7903c",
            "binary_sha256": "88626b3f18d09d45d8947050cb712c97bb91fedad3e00c763e2693cc535db157",
        },
        "macos-x86_64": {
            "asset_sha256": "8d0665fa9c32c9682a69b460f11a2e9db1d7de3435ad3ae4f951e869a0df86c7",
            "binary_sha256": "6a49d9791e741532a65c541fb07960d6c300efe37d3099820462f652c1e1b885",
        },
        "windows-x86_64": {
            "asset_sha256": "6754e7dd9ba2e0c23a0dbe5de800f2b7d27132a09d7ec21048c0e7782862a944",
            "binary_sha256": "d519da05382c9c66635c14e4a002a90fa19c1ac1583d7df4c97fc1173a3196f0",
        },
        "windows-aarch64": {
            "asset_sha256": "65ea8506b1178e924955081ae54342286bc424bb0464ba1659edd35c061188bd",
            "binary_sha256": "4d6d2726b68e387d5880715d5a7ea442e82aad9fad2dd248ba6a36cd19be0363",
        },
    },
    "0.15.20": {
        "linux-aarch64": {
            "asset_sha256": "e7ff63521ae08eeb1a4b6704639b300b6d18fb38d7ad78bbe877ec42bbb9f828",
            "binary_sha256": "72791d11194ff34e9d484c000686d4290f9bfe7aeaae7eb3dc16351fac792515",
        },
        "linux-x86_64": {
            "asset_sha256": "a60a0f4f1d71795b3dd754832384f1467487db30ec94e14acea7cb346b0ab5e1",
            "binary_sha256": "5bb97cef5d4d65db680853ea5eafabf4615b6009ee06f6ce73751aa51c40c83a",
        },
        "macos-aarch64": {
            "asset_sha256": "f97855a0dddfeb943b4dfdebd497f3d39771680f40e71338ecc12e8dfdf312ac",
            "binary_sha256": "2829e84ccf1b04daae14e0ca345118c9441ff20a00a36dba0d960cd8ca366168",
        },
        "macos-x86_64": {
            "asset_sha256": "3f85b056dc55c21acbeb4831d67fb1746d215cac0f3a40cbbfd07a0cecdecc36",
            "binary_sha256": "6ccbb009274786e52726c8e9e311bfd264c400a0b117bd333295856c546b9eba",
        },
    },
    "0.15.16": {
        "linux-aarch64": {
            "asset_sha256": "78a36160466ee46eb7b82ff327f6b4eed9ce7e8460963546d59cec74fec2da9c",
            "binary_sha256": "b009e0ef16993cd1c1e1248977a1086307f12886b689fcc0d22e97f28967407c",
        },
        "linux-x86_64": {
            "asset_sha256": "1aac11ab5c30e0285e03f16913c57210b4d2cd90504a1388f84a9feca9d582bd",
            "binary_sha256": "e3e5140a75276c8d9a523fa3c648e775d2a1ffd64d0941763194eada840f23f2",
        },
    },
    "0.15.14": {
        "linux-aarch64": {
            "asset_sha256": "08f84d1528de2472fafbd95f7bfd335847f958b9a134472ad2afa900a904c1bf",
            "binary_sha256": "15c4a02c5c646d8c61e6cc50869cf265993ca0843867baab0bd843cee82b4caf",
        },
        "linux-x86_64": {
            "asset_sha256": "9651a931ea6189a09b5f645c0bd19304a6bd4c75e01f390990f0db6c355afda9",
            "binary_sha256": "8934d7c678a2078dd327f9b49dd5a7051843403869d04c9a4c0808eacc97372e",
        },
    },
    "0.15.12": {
        "linux-aarch64": {
            "asset_sha256": "b479ccb72d7fc26a7514999649b98681edcfdc23a2ca3b999a3e1d02ea41ed40",
            "binary_sha256": "b3a2259cc2e2bd8dfff7b96a7b09497f37af8cee02cc3fbae95cd19dc33ca310",
        },
        "linux-x86_64": {
            "asset_sha256": "9af6ab516fb40372e703f5d27c2ef9280517f058090d0497daa4a11c948cdf91",
            "binary_sha256": "52fe191a21a4ef80d61f073ba83fd636c6af86e1698e5f2fd0ca749445af270b",
        },
    },
    "0.15.11": {
        "linux-aarch64": {
            "asset_sha256": "b0ad6b987ce3a75e75b2c5aadad49c9f295daf86c769f047e4aa4f4e8776275a",
            "binary_sha256": "31c1e4c98e3c4483a09d9be089424bd724e268206c29f08c686dc4c99ba611a7",
        },
        "linux-x86_64": {
            "asset_sha256": "aa3cc6f8ff5007369930ccc550bd63e77215b36ffbfdc6df02e816fdec3acb44",
            "binary_sha256": "a923d03d44662d150cababe9ebdec60c37e1d99de8d1316193640416039b221b",
        },
    },
    "0.15.9": {
        "linux-aarch64": {
            "asset_sha256": "ff7c2f4920d44a63bc0bb2a73fff10042a5183bc3631a79575f709c549c7c3bc",
            "binary_sha256": "b71033c94664515a6df1003f3dde4d3fb4b5135c43ee58b525d26edd41be4313",
        },
        "linux-x86_64": {
            "asset_sha256": "e255de44ab02ecb2877704294b63f10cda99bd05bc4b5fb5cd1a492f01685fd5",
            "binary_sha256": "a03edd7de9f841acff9ee274e998059ef1ef1c51b57d16afadaa7decdb1d6845",
        },
    },
    "0.15.8": {
        "linux-aarch64": {
            "asset_sha256": "da83f8d2a13d55da29a080edec746f19f7a9e5cafecfd37f9a63ee915857770e",
            "binary_sha256": "595983551adf056317f5a77cf7f2f9b2624c68dcfd3f5f75c8db951cebabfe5a",
        },
        "linux-x86_64": {
            "asset_sha256": "d224218238d727551691ae5c53f13d070b60a9ca5bd26d7df0b870c1f213b9e1",
            "binary_sha256": "00969373a7058cb3f20ae43bf7f8d32c00acefd3be60d1a984706d3b4a6f7c76",
        },
    },
    "0.15.7": {
        "linux-aarch64": {
            "asset_sha256": "2939784cbe34da57183d965cf16115ef244c51c763c54682b0469170b3c550b0",
            "binary_sha256": "b9fd71aaa1b5c88f624a9cc89bf3028a84cdf532a7586b93c76542421ddb28fb",
        },
        "linux-x86_64": {
            "asset_sha256": "814c0bd3009ca19958190ad55d9d7bea93300130226282fb47180c14b99ba8d4",
            "binary_sha256": "e20849084f3c161c51a73100128b10992356e9fb4be9d764709ece1e9c2d2eba",
        },
    },
}
DEFAULT_VERSION = "0.15.22"

#: Mind tools that change Vigil's own memory. The engine is told it may call them
#: without asking, since nothing outside Vigil is affected.
MUTATING_TOOLS = ("mind_note", "mind_forget", "mind_link_identity", "mind_follow_up", "mind_cancel", "mind_delegate",
                  "mind_commitment_save", "mind_outbox_emit", "mind_schedule_update")

#: Sibling models offered for per-session switching, by provider kind.
SIBLINGS = {
    "anthropic": ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-1"],
    "openai": ["gpt-6.1-sol", "gpt-6-astra", "gpt-6.1-terra", "gpt-6-luna"],
    "gemini": ["gemini-4-argon", "gemini-3.8-flash", "gemini-3.5-flash-lite"],
}


def platform_key() -> str:
    machine = platform.machine().lower()
    arch = {"arm64": "aarch64", "amd64": "x86_64"}.get(machine, machine)
    system = platform.system().lower()
    return f"{'macos' if system == 'darwin' else system}-{arch}"


def binary_path(config: Config) -> Path:
    return config.home / "engine" / "bin" / runtime_binary_name()


def _extract_runtime_binary(archive: Path, key: str) -> bytes:
    """Extract the `agent-runtime` (or `.exe`) binary from a release archive."""
    if key.startswith("windows-"):
        with zipfile.ZipFile(archive) as zf:
            names = [n for n in zf.namelist() if Path(n).name == "agent-runtime.exe"]
            if not names:
                raise RuntimeError("Runtime zip archive does not contain agent-runtime.exe.")
            return zf.read(names[0])
    with tarfile.open(archive) as tar:
        member = tar.getmember("agent-runtime")
        if not member.isfile():
            raise RuntimeError("Runtime archive does not contain a regular binary.")
        extracted = tar.extractfile(member)
        assert extracted is not None
        return extracted.read()


def engine_home(config: Config) -> Path:
    return config.home / "engine" / "home"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def installation_status(config: Config) -> dict[str, Any] | None:
    try:
        record = json.loads((config.home / "engine/installation.json").read_text())
        if not isinstance(record, dict):
            return None
        actual = _sha256(binary_path(config))
        pin = RELEASES.get(record.get("version"), {}).get(record.get("platform"), {})
        return {**record, "actual_binary_sha256": actual, "record_matches_binary": actual == record.get("binary_sha256"),
                "matches_published_pin": actual == pin.get("binary_sha256")}
    except (OSError, ValueError, TypeError):
        return None


def install(config: Config, version: str = DEFAULT_VERSION, source: str | None = None, allow_unpinned: bool = False) -> Path:
    """Install the runtime binary. `source` may be a local binary to copy instead of
    downloading: a copy of the pinned release for hosts without access to GitHub, or,
    with `allow_unpinned`, a build of your own. What was installed is recorded in
    `engine/installation.json`."""
    target = binary_path(config)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    pins = RELEASES.get(version, {}).get(platform_key())
    origin = "pinned release"
    if source:
        data = Path(source).read_bytes()
        if not pins or hashlib.sha256(data).hexdigest() != pins["binary_sha256"]:
            if not allow_unpinned:
                raise RuntimeError("The supplied binary is not the pinned release. Pass --allow-unpinned to install a build of your own.")
            origin = f"unpinned local build from {Path(source).resolve()}"
    else:
        key = platform_key()
        if not pins:
            raise RuntimeError(f"No pinned runtime {version} for {key}. Pass --source with a local agent-runtime binary.")
        ext = "zip" if key.startswith("windows-") else "tar.gz"
        asset = f"agent-runtime-{version}-{key}.{ext}"
        url = f"https://github.com/{REPOSITORY}/releases/download/v{version}/{asset}"
        with tempfile.TemporaryDirectory() as scratch:
            archive = Path(scratch) / asset
            with urllib.request.urlopen(url, timeout=120) as response, open(archive, "wb") as out:
                while chunk := response.read(1 << 20):
                    out.write(chunk)
            if _sha256(archive) != pins["asset_sha256"]:
                raise RuntimeError("Downloaded runtime archive failed its checksum.")
            data = _extract_runtime_binary(archive, key)
            if hashlib.sha256(data).hexdigest() != pins["binary_sha256"]:
                raise RuntimeError("Runtime binary failed its checksum.")
    staged = target.with_name(target.name + ".new")
    staged.write_bytes(data)
    chmod_private(staged, 0o755)
    os.replace(staged, target)
    record = {"version": version, "origin": origin, "binary_sha256": hashlib.sha256(data).hexdigest(), "platform": platform_key()}
    (target.parent.parent / "installation.json").write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return target


def _run(config: Config, *args: str, stdin: str | None = None) -> str:
    result = subprocess.run([str(binary_path(config)), "--home", str(engine_home(config)), *args],
                            input=stdin, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout).strip()[-600:])
    return result.stdout


def init(config: Config, provider_args: list[str]) -> None:
    """Create the engine home. `provider_args` are passed to `agent-runtime init`
    verbatim (--provider, --model, --endpoint, --auth, ...), so every provider the
    engine knows can be selected exactly as its own documentation describes."""
    home = engine_home(config)
    home.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    Path(config.workspace).mkdir(mode=0o700, parents=True, exist_ok=True)
    if (home / "runtime.json").exists():
        _run(config, "configure-provider", *provider_args)
    else:
        _run(config, "init", "--workspace", config.workspace, "--name", config.agent_name, *provider_args)


def inspect(config: Config) -> dict[str, Any]:
    return json.loads(_run(config, "config-inspect"))


def model(config: Config) -> str:
    try:
        return json.loads((engine_home(config) / "runtime.json").read_text())["provider"]["model"]
    except (OSError, KeyError, ValueError):
        return ""


def apply_settings(config: Config) -> dict[str, Any]:
    """Write Vigil's engine settings: standing instructions for the bound model,
    working limits, and the mind's tools as trusted. Idempotent."""
    document = inspect(config)
    settings = document["config"]
    provider = settings["provider"]
    bound = provider["model"]
    settings["name"] = config.agent_name
    settings["instructions"] = prompts.instructions(bound)
    overrides = config.get("engine", {}) or {}
    limits = settings["limits"]
    limits["max_model_calls"] = int(overrides.get("max_model_calls", 40))
    limits["max_tool_calls"] = int(overrides.get("max_tool_calls", 120))
    limits["max_output_tokens"] = int(overrides.get("max_output_tokens", 32000))
    for key in ("mode", "command_network", "command_boundary"):
        if key in overrides:
            settings[key] = overrides[key]
    url = config.mind_url
    kept = [entry for entry in settings.get("allowed_mcp_mutations", []) if not entry.startswith(url + "#")]
    # An owner can pre-approve named tools of an experience (an emoji reaction, say), as
    # "<exact MCP endpoint>#<tool>", so the agent is not stopped for approval each time.
    for extra in overrides.get("allowed_mcp_mutations", []) or []:
        if isinstance(extra, str) and "#" in extra and not extra.startswith(url + "#") and extra not in kept:
            kept.append(extra)
    settings["allowed_mcp_mutations"] = kept + [f"{url}#{tool}" for tool in MUTATING_TOOLS]
    trusted = [entry for entry in settings.get("trusted_mcp_readonly_urls", []) if entry != url]
    for extra in overrides.get("trusted_mcp_readonly_urls", []) or []:
        if extra not in trusted:
            trusted.append(extra)
    # The GitHub tools are read-only and say so; trusting that endpoint lets the agent
    # read without an approval each time. Switched off, the entry goes away again.
    trusted = [entry for entry in trusted if entry != github.url(config)] + ([github.url(config)] if github.enabled(config) else [])
    settings["trusted_mcp_readonly_urls"] = trusted + [url]
    # Let people show the agent things: photos on a call, images and PDFs in a channel.
    native = dict(provider.get("native") or {})
    if provider["kind"] != "mock":
        native.setdefault("image_input", True)
    if provider["kind"] in ("openai", "azure-openai", "anthropic", "gemini"):
        native.setdefault("pdf_input", True)
    # Tools the model provider runs itself (reading a web page, searching the web) are
    # a grant the owner makes by name. The list in vigil.toml is the whole grant: an
    # empty list takes it away. With no setting, whatever the engine holds is left alone.
    if "native_tools" in overrides:
        tools = overrides["native_tools"] or []
        if not isinstance(tools, list) or not all(isinstance(tool, dict) for tool in tools):
            raise RuntimeError("[engine] native_tools must be a list of tables, one per provider tool.")
        native["tools"] = [dict(tool) for tool in tools]
    if "native_betas" in overrides:
        native["anthropic_betas"] = [str(beta) for beta in overrides["native_betas"] or []]
    if native:
        provider["native"] = native
    efforts = ["low", "medium", "high"]
    if provider.get("reasoning_effort") in efforts:
        names = [bound] + [m for m in SIBLINGS.get(provider["kind"], []) if m != bound]
        settings["model_options"] = [
            {"model": name, "name": name, "reasoning_effort": provider["reasoning_effort"], "reasoning_efforts": efforts} for name in names
        ]
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
        json.dump(settings, handle)
        path = handle.name
    try:
        _run(config, "config-validate", path)
        _run(config, "configure", "--expected-revision", document["revision"], path)
    finally:
        os.unlink(path)
    return settings
