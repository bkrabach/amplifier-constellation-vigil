"""Tests for `vigil people owner-add` / `owner-remove` and safe TOML identity updates."""

from __future__ import annotations

import argparse
import tomllib
from pathlib import Path

import pytest

from vigil.cli import cmd_people
from vigil.config import Config, update_owner_identities
from vigil.memory import Memory, Who
from vigil.store import Store


def _seed_toml(home: Path, body: str) -> Path:
    path = home / "vigil.toml"
    path.write_text(body, encoding="utf-8")
    return path


def test_owner_add_and_remove_updates_toml_and_seeds_memory(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _seed_toml(
        tmp_path,
        'schema = 1\n\n[agent]\nname = "Nova"\n\n[owner]\nname = "Alex"\nos_user = "alex"\nidentities = []\n\n[server]\nmcp_port = 47821\n',
    )
    args = argparse.Namespace(home=str(tmp_path), action="owner-add", person=None, surface="slack:T0123", handle="U0456")
    cmd_people(args)
    out = capsys.readouterr().out
    assert "Added owner identity slack:T0123:U0456" in out

    parsed = tomllib.loads((tmp_path / "vigil.toml").read_text(encoding="utf-8"))
    assert parsed["owner"]["identities"] == [{"surface": "slack:T0123", "handle": "U0456"}]
    assert parsed["server"]["mcp_port"] == 47821

    # Memory immediately knows the owner's Slack identity
    cfg = Config.load(tmp_path)
    store = Store(cfg.db_path)
    mem = Memory(store, cfg)
    owner_row = store.one("SELECT id FROM people WHERE is_owner=1")
    assert owner_row is not None
    owner = mem.person(owner_row["id"])
    assert any(i["surface"] == "slack:T0123" and i["handle"] == "U0456" for i in owner["identities"])

    # Idempotent second add
    cmd_people(args)
    assert "already configured" in capsys.readouterr().out
    parsed2 = tomllib.loads((tmp_path / "vigil.toml").read_text(encoding="utf-8"))
    assert parsed2["owner"]["identities"] == [{"surface": "slack:T0123", "handle": "U0456"}]

    # Add a second identity, then remove the first -> revokes DB owner binding too
    cmd_people(argparse.Namespace(home=str(tmp_path), action="owner-add", person=None, surface="slack:T9999", handle="U8888"))
    capsys.readouterr()
    cmd_people(argparse.Namespace(home=str(tmp_path), action="owner-remove", person=None, surface="slack:T0123", handle="U0456"))
    assert "Removed owner identity slack:T0123:U0456" in capsys.readouterr().out
    parsed3 = tomllib.loads((tmp_path / "vigil.toml").read_text(encoding="utf-8"))
    assert parsed3["owner"]["identities"] == [{"surface": "slack:T9999", "handle": "U8888"}]

    # Fresh Memory instance after restart must NOT resolve removed identity as owner
    cfg3 = Config.load(tmp_path)
    store3 = Store(cfg3.db_path)
    mem3 = Memory(store3, cfg3)
    owner3 = mem3.person(store3.one("SELECT id FROM people WHERE is_owner=1")["id"])
    assert not any(i["surface"] == "slack:T0123" and i["handle"] == "U0456" for i in owner3["identities"])
    assert any(i["surface"] == "slack:T9999" and i["handle"] == "U8888" for i in owner3["identities"])


def test_update_owner_identities_preserves_single_quoted_strings_metadata_subtables_and_eof(tmp_path: Path) -> None:
    sub_a = tmp_path / "single_quote"
    sub_a.mkdir()
    _seed_toml(
        sub_a,
        "schema = 1\n\n[owner]\nidentities = [{ surface = 'discord', handle = 'alex#1234', name = 'Alex D' }]\nname = \"Alex\"\nos_user = \"alex\"\n\n[owner.extra]\nflag = true\n\n[server]\nmcp_port = 47821\n",
    )
    changed, ids = update_owner_identities(sub_a, add=("slack:T1", "U1"))
    assert changed is True
    parsed = tomllib.loads((sub_a / "vigil.toml").read_text(encoding="utf-8"))
    assert parsed["owner"]["identities"] == [
        {"surface": "discord", "handle": "alex#1234", "name": "Alex D"},
        {"surface": "slack:T1", "handle": "U1"},
    ]
    assert parsed["owner"]["name"] == "Alex"
    assert parsed["owner"]["os_user"] == "alex"
    assert parsed["owner"]["extra"] == {"flag": True}
    assert parsed["server"] == {"mcp_port": 47821}

    # Missing key at EOF without trailing newline
    sub_b = tmp_path / "eof_no_nl"
    sub_b.mkdir()
    _seed_toml(sub_b, 'schema = 1\n\n[owner]\nname = "Alex"')
    changed_b, _ = update_owner_identities(sub_b, add=("slack:T2", "U2"))
    assert changed_b is True
    assert tomllib.loads((sub_b / "vigil.toml").read_text(encoding="utf-8"))["owner"]["identities"] == [
        {"surface": "slack:T2", "handle": "U2"}
    ]

    # [owner] lacking identities followed directly by [[decisions.backends]]
    sub_c = tmp_path / "array_table_boundary"
    sub_c.mkdir()
    _seed_toml(
        sub_c,
        'schema = 1\n\n[owner]\nname = "Alex"\n\n[[decisions.backends]]\nname = "openai"\nendpoint = "https://example.com"\nmodel = "m"\n',
    )
    changed_c, _ = update_owner_identities(sub_c, add=("slack:T3", "U3"))
    assert changed_c is True
    parsed_c = tomllib.loads((sub_c / "vigil.toml").read_text(encoding="utf-8"))
    assert parsed_c["owner"]["identities"] == [{"surface": "slack:T3", "handle": "U3"}]
    assert len(parsed_c["decisions"]["backends"]) == 1


def test_owner_add_refuses_agent_flagged_identity(tmp_path: Path) -> None:
    _seed_toml(tmp_path, 'schema = 1\n[owner]\nname = "Alex"\nos_user = "alex"\nidentities = []\n')
    cfg = Config.load(tmp_path)
    store = Store(cfg.db_path)
    mem = Memory(store, cfg)
    mem.resolve(Who(surface="slack:T1", handle="UBOT", name="Bot", is_agent=True))
    with pytest.raises(SystemExit, match="flagged as an agent"):
        cmd_people(argparse.Namespace(home=str(tmp_path), action="owner-add", person=None, surface="slack:T1", handle="UBOT"))


def test_owner_remove_refuses_os_user_derived_identities(tmp_path: Path) -> None:
    _seed_toml(tmp_path, 'schema = 1\n[owner]\nname = "Alex"\nos_user = "alex"\nidentities = []\n')
    for surface in ("os", "conversations"):
        with pytest.raises(SystemExit, match="derived from \\[owner\\]\\.os_user"):
            cmd_people(argparse.Namespace(home=str(tmp_path), action="owner-remove", person=None, surface=surface, handle="alex"))


def test_update_owner_identities_ignores_section_like_lines_in_triple_quoted_strings(tmp_path: Path) -> None:
    _seed_toml(
        tmp_path,
        'schema = 1\n\n[owner]\nname = """Alex\n[fake_section]\nidentities = []\n"""\nidentities = []\n\n[server]\nmcp_port = 47821\n',
    )
    changed, ids = update_owner_identities(tmp_path, add=("slack:T1", "U1"))
    assert changed is True
    parsed = tomllib.loads((tmp_path / "vigil.toml").read_text(encoding="utf-8"))
    assert parsed["owner"]["identities"] == [{"surface": "slack:T1", "handle": "U1"}]
    assert "[fake_section]" in parsed["owner"]["name"]
    assert parsed["server"] == {"mcp_port": 47821}


def test_update_owner_identities_handles_multiline_array_and_missing_key(tmp_path: Path) -> None:
    sub_a = tmp_path / "multiline"
    sub_a.mkdir()
    _seed_toml(
        sub_a,
        'schema = 1\n\n[owner]\nname = "Alex"\nidentities = [\n  # comment with ] bracket\n  { surface = "slack:T1", handle = "U1" },\n]\n\n[mind]\nprofile = "personal_assistant"\n',
    )
    changed, ids = update_owner_identities(sub_a, add=("slack:T2", "U2"))
    assert changed is True
    assert ids == [{"surface": "slack:T1", "handle": "U1"}, {"surface": "slack:T2", "handle": "U2"}]
    parsed = tomllib.loads((sub_a / "vigil.toml").read_text(encoding="utf-8"))
    assert parsed["owner"]["identities"] == ids
    assert parsed["mind"]["profile"] == "personal_assistant"

    sub_b = tmp_path / "missing_key"
    sub_b.mkdir()
    _seed_toml(sub_b, 'schema = 1\n\n[owner]\nname = "Alex"\n\n[mind]\nprofile = "personal_assistant"\n')
    changed_b, ids_b = update_owner_identities(sub_b, add=("slack:T3", "U3"))
    assert changed_b is True
    assert tomllib.loads((sub_b / "vigil.toml").read_text(encoding="utf-8"))["owner"]["identities"] == ids_b


def test_update_owner_identities_rejects_malformed_existing_strings(tmp_path: Path) -> None:
    _seed_toml(tmp_path, 'schema = 1\n[owner]\nname = "Alex"\nidentities = ["slack:T1=U1"]\n')
    with pytest.raises(ValueError, match="expected"):
        update_owner_identities(tmp_path, add=("slack:T2", "U2"))


def test_owner_add_requires_surface_and_handle(tmp_path: Path) -> None:
    _seed_toml(tmp_path, 'schema = 1\n[owner]\nname = "Alex"\nidentities = []\n')
    with pytest.raises(SystemExit):
        cmd_people(argparse.Namespace(home=str(tmp_path), action="owner-add", person=None, surface="", handle="U1"))
