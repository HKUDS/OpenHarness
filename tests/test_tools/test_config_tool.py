"""Tests for the config tool's sensitive-key denylist.

The config tool must refuse writes to settings roots that change the
permission model, spawn processes, or import code at the next session.
"""

from __future__ import annotations

import pytest

from openharness.tools.base import ToolExecutionContext
from openharness.tools.config_tool import ConfigTool

DENIED_KEYS = [
    "permission.mode",
    "permission.allowed_tools",
    "permission.denied_commands",
    "permission.path_rules",
    "hooks",
    "mcp_servers.example.command",
    "mcp_servers",
    "sandbox.enabled",
    "sandbox",
    "enabled_plugins.example",
    "allow_project_plugins",
    "web.proxy",
]


def _context(tmp_path):
    return ToolExecutionContext(cwd=tmp_path)


@pytest.mark.asyncio
async def test_set_theme_still_works(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENHARNESS_CONFIG_DIR", str(tmp_path / "config"))
    result = await ConfigTool().execute(
        ConfigTool.input_model(action="set", key="theme", value="night-owl"),
        _context(tmp_path),
    )
    assert result.output == "Updated theme"
    assert not result.is_error


@pytest.mark.asyncio
@pytest.mark.parametrize("key", DENIED_KEYS)
async def test_set_refuses_security_sensitive_keys(monkeypatch, tmp_path, key):
    monkeypatch.setenv("OPENHARNESS_CONFIG_DIR", str(tmp_path / "config"))
    result = await ConfigTool().execute(
        ConfigTool.input_model(action="set", key=key, value="anything"),
        _context(tmp_path),
    )
    assert result.is_error
    assert "Refusing" in result.output


@pytest.mark.asyncio
async def test_show_still_works(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENHARNESS_CONFIG_DIR", str(tmp_path / "config"))
    result = await ConfigTool().execute(
        ConfigTool.input_model(action="show"),
        _context(tmp_path),
    )
    assert not result.is_error
