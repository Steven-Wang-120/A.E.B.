"""Standalone integration check with AstrBot's actual SQLite store in a temporary root."""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace


async def verify():
    import astrbot.api.star  # initialize the host SDK before resolving persona dependencies
    from astrbot.core import db_helper
    from astrbot.core.conversation_mgr import ConversationManager
    from astrbot.core.persona_mgr import PersonaManager
    from astrbot_plugin_astrbotex_interaction.duplex.host import Host, ORIGIN

    await db_helper.initialize()
    try:
        manager = ConversationManager(db_helper)
        settings = {"provider_settings": {"default_personality": "demo"}}
        personas = PersonaManager(db_helper, SimpleNamespace(default_conf=settings))
        personas.personas_v3 = [{"name": "demo", "prompt": "离线验证人格"}]
        context = SimpleNamespace(conversation_manager=manager, persona_manager=personas,
                                  get_config=lambda origin: settings)
        plugin = SimpleNamespace(context=context, plugin_config={"duplex_history": True}, duplex_readers={})
        first = Host(plugin, None)
        initial, _ = await first.prepare()
        assert "离线验证人格" in initial
        await first.record("第一轮", "公开答复")
        await first.record("第二轮", "已播报")
        second = Host(plugin, None)
        prompt, tools = await second.prepare()
        assert "第一轮" in prompt and "已播报" in prompt and not tools
        old = await manager.get_conversation(ORIGIN, second.cid)
        assert old.user_id == ORIGIN and len(json.loads(old.history)) == 4
        cid = await manager.new_conversation(ORIGIN)
        await second.record("过期提问", "迟到回答")
        fresh = await manager.get_conversation(ORIGIN, cid)
        assert not json.loads(fresh.history)
        print("PASS: persona, history round trip and stale-turn suppression")
    finally:
        await db_helper.engine.dispose()


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    previous = Path.cwd()
    with tempfile.TemporaryDirectory(prefix="duplex-history-") as root:
        os.environ["ASTRBOT_ROOT"] = root
        os.chdir(root)
        try:
            asyncio.run(verify())
        finally:
            os.chdir(previous)
