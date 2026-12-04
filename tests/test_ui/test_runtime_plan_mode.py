from __future__ import annotations

from pathlib import Path

import pytest

from openharness.api.client import ApiMessageCompleteEvent
from openharness.api.usage import UsageSnapshot
from openharness.engine.messages import ConversationMessage, TextBlock, ToolResultBlock, ToolUseBlock
from openharness.ui.app import run_print_mode
from openharness.ui.runtime import build_runtime, close_runtime, handle_line


class _StaticApiClient:
    async def stream_message(self, request):
        del request
        if False:
            yield None


class _ReplyingApiClient:
    async def stream_message(self, request):
        del request
        yield ApiMessageCompleteEvent(
            message=ConversationMessage(
                role="assistant",
                content=[TextBlock(text="continued")],
            ),
            usage=UsageSnapshot(input_tokens=1, output_tokens=1),
            stop_reason=None,
        )


class _WriteFileApiClient:
    """Asks for one write_file call, then keeps the tool results it gets back."""

    def __init__(self) -> None:
        self.tool_results: list[ToolResultBlock] = []

    async def stream_message(self, request):
        self.tool_results = [
            block
            for message in request.messages
            for block in message.content
            if isinstance(block, ToolResultBlock)
        ]
        if self.tool_results:
            content = [TextBlock(text="done")]
        else:
            content = [ToolUseBlock(name="write_file", input={"path": "PLAN.md", "content": "1. Read the failing test\n"})]
        yield ApiMessageCompleteEvent(
            message=ConversationMessage(role="assistant", content=content),
            usage=UsageSnapshot(input_tokens=1, output_tokens=1),
            stop_reason=None,
        )


@pytest.mark.asyncio
async def test_plan_command_refreshes_engine_system_prompt(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OPENHARNESS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("OPENHARNESS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OPENHARNESS_LOGS_DIR", str(tmp_path / "logs"))

    bundle = await build_runtime(cwd=str(tmp_path), api_client=_StaticApiClient())
    try:
        assert "Plan mode is enabled" not in bundle.engine.system_prompt

        async def print_system(text: str) -> None:
            del text

        async def render_event(event) -> None:
            del event

        async def clear_output() -> None:
            pass

        should_continue = await handle_line(
            bundle,
            "/plan on",
            print_system=print_system,
            render_event=render_event,
            clear_output=clear_output,
        )

        assert should_continue is True
        assert bundle.app_state.get().permission_mode == "plan"
        assert "Plan mode is enabled" in bundle.engine.system_prompt
        assert "Do not call mutating tools" in bundle.engine.system_prompt
    finally:
        await close_runtime(bundle)


@pytest.mark.asyncio
async def test_resume_preserves_session_id_for_next_snapshot(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OPENHARNESS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("OPENHARNESS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OPENHARNESS_LOGS_DIR", str(tmp_path / "logs"))

    bundle = await build_runtime(cwd=str(tmp_path), api_client=_ReplyingApiClient())
    original_session_id = bundle.session_id
    resumed_session_id = "resume-me"
    bundle.session_backend.save_snapshot(
        cwd=bundle.cwd,
        model=bundle.engine.model,
        system_prompt=bundle.engine.system_prompt,
        messages=[ConversationMessage(role="user", content=[TextBlock(text="before")])],
        usage=UsageSnapshot(),
        session_id=resumed_session_id,
        tool_metadata={},
    )

    async def print_system(text: str) -> None:
        del text

    async def render_event(event) -> None:
        del event

    async def clear_output() -> None:
        pass

    try:
        await handle_line(
            bundle,
            f"/resume {resumed_session_id}",
            print_system=print_system,
            render_event=render_event,
            clear_output=clear_output,
        )

        assert bundle.session_id == resumed_session_id
        assert bundle.engine.tool_metadata["session_id"] == resumed_session_id

        await handle_line(
            bundle,
            "continue this session",
            print_system=print_system,
            render_event=render_event,
            clear_output=clear_output,
        )

        resumed = bundle.session_backend.load_by_id(bundle.cwd, resumed_session_id)
        assert resumed is not None
        assert resumed["session_id"] == resumed_session_id
        message_texts = {
            (message["role"], block["text"])
            for message in resumed["messages"]
            for block in message["content"]
            if block.get("type") == "text"
        }
        assert ("user", "continue this session") in message_texts
        assert ("assistant", "continued") in message_texts
        assert bundle.session_backend.load_by_id(bundle.cwd, original_session_id) is None
    finally:
        await close_runtime(bundle)


@pytest.mark.asyncio
async def test_print_mode_permission_mode_plan_blocks_mutating_tools(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("OPENHARNESS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("OPENHARNESS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OPENHARNESS_LOGS_DIR", str(tmp_path / "logs"))
    client = _WriteFileApiClient()

    await run_print_mode(
        prompt="Write a plan to PLAN.md",
        output_format="json",
        cwd=str(tmp_path),
        api_client=client,
        permission_mode="plan",
    )

    assert not (tmp_path / "PLAN.md").exists()
    assert [result.is_error for result in client.tool_results] == [True]
    assert "Plan mode blocks mutating tools" in client.tool_results[0].content


@pytest.mark.asyncio
async def test_print_mode_permission_mode_overrides_settings_file(tmp_path: Path, monkeypatch):
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "settings.json").write_text('{"permission": {"mode": "plan"}}', encoding="utf-8")
    monkeypatch.setenv("OPENHARNESS_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("OPENHARNESS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OPENHARNESS_LOGS_DIR", str(tmp_path / "logs"))
    client = _WriteFileApiClient()

    # `--dangerously-skip-permissions` reaches print mode as permission_mode="full_auto".
    await run_print_mode(
        prompt="Write a plan to PLAN.md",
        output_format="json",
        cwd=str(tmp_path),
        api_client=client,
        permission_mode="full_auto",
    )

    assert (tmp_path / "PLAN.md").read_text(encoding="utf-8") == "1. Read the failing test\n"
    assert [result.is_error for result in client.tool_results] == [False]
