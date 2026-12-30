import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

from astrbot_plugin_astrbotex_interaction.duplex import host


def test_context_and_plugins(monkeypatch):
    async def run():
        plugin = Mock(duplex_readers={}, plugin_config={"duplex_history": True, "duplex_expert": True})
        turn = Mock(cid="current", messages=[("user", "旧记录")], append=AsyncMock())

        @asynccontextmanager
        async def get_turn(*_):
            yield turn
        monkeypatch.setattr(host, "public_turn", get_turn)
        ctx = plugin.context
        ctx.persona_manager.resolve_selected_persona = AsyncMock(return_value=("id", {"prompt": "人格"}, False))
        ctx.get_current_chat_provider_id = AsyncMock(return_value="provider")
        ctx.llm_generate = AsyncMock(return_value=Mock(completion_text="答案"))
        reader = AsyncMock(return_value="记忆")
        remove = host.add_reader(plugin.duplex_readers, "read_memory", "查记忆", reader)
        h = host.Host(plugin, AsyncMock())
        prompt, tools = await h.prepare()
        assert "人格" in prompt and "旧记录" in prompt
        assert len(tools) == 2
        query = {"name": "read_memory", "arguments": '{"query":"问题"}'}
        assert await h.invoke(query) == {"text": "记忆"}
        remove()
        assert "error" in await h.invoke(query)
        query["name"] = "ask_expert"
        assert await h.invoke(query) == {"text": "答案"}
        assert "error" in await h.invoke({"name": "robot_task"})
        await h.record("a", "b")
        turn.cid = "new"
        await h.record("stale", "reply")
        turn.append.assert_awaited_once_with("a", ["b"])
    asyncio.run(run())
