"""Tool for reading and updating settings."""

from __future__ import annotations

from typing import Any, get_args, get_origin

from pydantic import BaseModel, Field, TypeAdapter, ValidationError
from pydantic.fields import FieldInfo

from openharness.config.settings import load_settings, save_settings
from openharness.tools.base import BaseTool, ToolExecutionContext, ToolResult


class ConfigToolInput(BaseModel):
    """Arguments for config access."""

    action: str = Field(default="show", description="show or set")
    key: str | None = Field(default=None)
    value: str | None = Field(default=None)


# Settings the agent must not write through this tool. These change the
# permission model, spawn processes, or import code at the next session, and
# they persist in settings.json across restarts: a prompt-injected session
# could otherwise persist its own escalation (e.g. permission.mode=full_auto,
# a hook whose command runs on the next event, or an MCP stdio command).
# Users who want these changed edit the settings file directly.
AGENT_SET_DENIED_ROOTS = frozenset(
    {
        "permission",
        "hooks",
        "mcp_servers",
        "sandbox",
        "enabled_plugins",
        "allow_project_plugins",
    }
)
AGENT_SET_DENIED_KEYS = frozenset({"web.proxy"})


def _is_agent_set_denied(key: str) -> bool:
    root = key.split(".", 1)[0]
    return key in AGENT_SET_DENIED_KEYS or root in AGENT_SET_DENIED_ROOTS


class ConfigTool(BaseTool):
    """Read or update OpenHarness settings."""

    name = "config"
    description = "Read or update OpenHarness settings."
    input_model = ConfigToolInput

    async def execute(self, arguments: ConfigToolInput, context: ToolExecutionContext) -> ToolResult:
        del context
        settings = load_settings()
        if arguments.action == "show":
            return ToolResult(output=settings.model_dump_json(indent=2))
        if arguments.action == "set" and arguments.key and arguments.value is not None:
            if _is_agent_set_denied(arguments.key):
                return ToolResult(
                    output=(
                        f"Refusing to set {arguments.key}: it is a security-sensitive setting "
                        "(permissions, hooks, MCP servers, sandbox, plugins, or proxy) that "
                        "persists across sessions. Edit it directly in the settings file."
                    ),
                    is_error=True,
                )
            target = settings
            *parents, leaf = arguments.key.split(".")
            for part in parents:
                nested = getattr(target, part, None)
                if not isinstance(nested, BaseModel) or part not in type(target).model_fields:
                    return ToolResult(output=f"Unknown config key: {arguments.key}", is_error=True)
                target = nested
            field = type(target).model_fields.get(leaf)
            if field is None:
                return ToolResult(output=f"Unknown config key: {arguments.key}", is_error=True)
            try:
                value = _parse_setting_value(field, arguments.value)
            except ValidationError as exc:
                detail = exc.errors(include_input=False)[0]["msg"]
                return ToolResult(
                    output=f"Invalid value for {arguments.key}: {detail}", is_error=True
                )
            setattr(target, leaf, value)
            save_settings(settings)
            return ToolResult(output=f"Updated {arguments.key}")
        return ToolResult(output="Usage: action=show or action=set with key/value", is_error=True)


def _parse_setting_value(field: FieldInfo, value: str) -> Any:
    adapter = TypeAdapter(field.rebuild_annotation())
    raw = value.strip()
    field_args = get_args(field.annotation)
    if raw == "null" and type(None) in field_args:
        return adapter.validate_python(None)
    try:
        return adapter.validate_python(raw if field.annotation is bool else value)
    except ValidationError:
        if raw.startswith(("[", "{")):
            return adapter.validate_json(raw)
        if any(get_origin(annotation) is list for annotation in (field.annotation, *field_args)):
            return adapter.validate_python([item.strip() for item in raw.split(",") if item.strip()])
        raise
