import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

from astrbot_plugin_astrbotex_interaction.duplex import host


def test_astrbot_4267_persona_signature():
    async def run():
        plugin = Mock(duplex_readers={}, plugin_config={})
        ctx = plugin.context
        ctx.get_config.return_value = {"provider_settings": {"default_personality": "fallback"}}
        ctx.conversation_manager.get_curr_conversation_id = AsyncMock(return_value="cid")
        ctx.conversation_manager.get_conversation = AsyncMock(
            return_value=Mock(user_id=host.ORIGIN, persona_id="chosen"))

        async def resolve(*, umo, conversation_persona_id, platform_name, provider_settings=None):
            assert umo == host.ORIGIN and platform_name == "astrbotex"
            assert conversation_persona_id == "chosen"
            assert provider_settings["default_personality"] == "fallback"
            return "chosen", {"prompt": "会话人格"}, None, False

        ctx.persona_manager.resolve_selected_persona = resolve
        instructions, tools = await host.Host(plugin, AsyncMock()).prepare()
        assert "会话人格" in instructions and not tools
    asyncio.run(run())


def test_context_and_plugins(monkeypatch):
    async def run():
        plugin = Mock(duplex_readers={}, plugin_config={"duplex_history": True, "duplex_expert": True})
        turn = Mock(cid="current", messages=[("user", "旧记录")], append=AsyncMock())

        @asynccontextmanager
        async def get_turn(*_):
            yield turn
        monkeypatch.setattr(host, "public_turn", get_turn)
        ctx = plugin.context
        async def resolve(*, umo, platform_name):
            assert umo == host.ORIGIN and platform_name == "astrbotex"
            return "id", {"prompt": "人格"}, False

        ctx.persona_manager.resolve_selected_persona = resolve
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
