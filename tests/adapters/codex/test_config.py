"""Generated Codex config, command line and child environment."""

from __future__ import annotations

import stat
import tomllib

import pytest

from hollow.adapters.codex.config import (
    DISABLED_FEATURES,
    TOKEN_ENV,
    CodexSettings,
    app_server_argv,
    app_server_env,
    config_toml,
    write_config,
)


def test_native_skills_are_off_in_config_and_on_the_command_line(tmp_path):
    s = CodexSettings(tmp_path / "ch")
    cfg = tomllib.loads(config_toml(s, "http://gw", ["tickets", "skills"]))
    assert cfg["skills"]["bundled"]["enabled"] is False
    for f in ("plugins", "apps", "skill_search"):
        assert f in DISABLED_FEATURES and cfg["features"][f] is False
    argv = app_server_argv(s)
    assert "skills.bundled.enabled=false" in argv
    assert "features.skill_search=false" in argv and "features.plugins=false" in argv
    assert argv[1] == "app-server"


def test_policy_is_pinned(tmp_path):
    cfg = tomllib.loads(config_toml(CodexSettings(tmp_path), "http://gw", []))
    assert cfg["approval_policy"] == "on-request" and cfg["sandbox_mode"] == "read-only"
    assert cfg["web_search"] == "disabled"
    assert cfg["shell_environment_policy"]["inherit"] == "core"
    assert cfg["features"]["shell_tool"] is False and cfg["features"]["unified_exec"] is False
    assert "model" not in cfg  # Codex's own default unless configured


def test_shell_mode_keeps_the_shell_features_but_nothing_else_loosens(tmp_path):
    cfg = tomllib.loads(config_toml(CodexSettings(tmp_path, shell="read-only"), "http://gw", []))
    assert "shell_tool" not in cfg["features"]
    assert cfg["sandbox_mode"] == "read-only" and cfg["features"]["plugins"] is False
    with pytest.raises(ValueError, match="shell"):
        CodexSettings(tmp_path, shell="full")


def test_model_comes_from_settings_only_when_set(tmp_path):
    cfg = tomllib.loads(config_toml(CodexSettings(tmp_path, model="some-model"), "http://gw", []))
    assert cfg["model"] == "some-model"
    assert 'model="some-model"' in app_server_argv(CodexSettings(tmp_path, model="some-model"))


def test_mcp_servers_use_the_env_var_never_a_token(tmp_path):
    cfg = tomllib.loads(config_toml(CodexSettings(tmp_path), "http://gw/", ["tickets", "skills"]))
    assert set(cfg["mcp_servers"]) == {"tickets", "skills"}
    t = cfg["mcp_servers"]["tickets"]
    assert t["url"] == "http://gw/mcp/tickets" and t["bearer_token_env_var"] == TOKEN_ENV
    assert "token" not in " ".join(k for k in t if k != "bearer_token_env_var")


def test_write_config_is_private_atomic_and_idempotent(tmp_path):
    s = CodexSettings(tmp_path / "ch")
    p = write_config(s, "http://gw", ["skills"])
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "ch").stat().st_mode) == 0o700
    assert stat.S_IMODE(s.home_dir.stat().st_mode) == 0o700
    first = p.stat().st_mtime_ns
    write_config(s, "http://gw", ["skills"])
    assert p.stat().st_mtime_ns == first  # unchanged content: no rewrite
    write_config(s, "http://other", ["skills"])
    assert "http://other" in p.read_text()
    assert [f.name for f in (tmp_path / "ch").iterdir() if f.name.startswith(".config")] == []


def test_child_env_is_minimal(tmp_path):
    s = CodexSettings(tmp_path / "ch")
    base = {
        "PATH": "/bin", "OPENAI_API_KEY": "sk-leak", "HOLLOW_RUNTIME_SECRET": "s3",
        "CODEX_HOME": "/home/u/.codex", "HOME": "/home/u", "ANTHROPIC_API_KEY": "k",
    }  # fmt: skip
    env = app_server_env(s, "cap-token", base)
    assert env == {
        "PATH": "/bin",
        "CODEX_HOME": str(tmp_path / "ch"),
        "HOME": str(tmp_path / "ch" / "home"),
        TOKEN_ENV: "cap-token",
    }
    assert TOKEN_ENV not in app_server_env(s, None, base)
