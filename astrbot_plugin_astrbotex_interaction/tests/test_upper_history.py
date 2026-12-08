import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from astrbot_plugin_astrbotex_interaction.upper_history import public_turn, recent_text


class SessionLocks:
    def __init__(self):
        self.locks = {}

    @asynccontextmanager
    async def acquire_lock(self, origin):
        async with self.locks.setdefault(origin, asyncio.Lock()):
            yield


class Conversations:
    def __init__(self):
        self.selected = {}
        self.records = {}

    async def get_curr_conversation_id(self, origin):
        return self.selected.get(origin)

    async def get_conversation(self, origin, cid):
        return self.records.get(cid)

    async def new_conversation(self, origin, content):
        cid = str(len(self.records) + 1)
        self.selected[origin] = cid
        self.records[cid] = SimpleNamespace(user_id=origin, history=json.dumps(content))
        return cid

    async def update_conversation(self, origin, cid, history):
        self.records[cid].history = json.dumps(history)


class PublicHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.manager = Conversations()
        self.context = SimpleNamespace(conversation_manager=self.manager, get_config=lambda origin: {})
        self.event = SimpleNamespace(unified_msg_origin='room:one')
        module = SimpleNamespace(session_lock_manager=SessionLocks())
        self.module_patch = patch.dict('sys.modules', {'astrbot.core.utils.session_lock': module})
        self.module_patch.start()
        self.addCleanup(self.module_patch.stop)

    async def test_initial_turn_and_progress_preserve_newer_user_turn(self):
        async with public_turn(self.context, self.event) as first:
            await first.append('第一项请求', ['开始第一项'])
        async with public_turn(self.context, self.event) as second:
            self.assertEqual(second.messages, (('user', '第一项请求'), ('assistant', '开始第一项')))
            await second.append('第二项请求', ['开始第二项'])
        await first.append_reply('第一项完成')
        rows = json.loads(self.manager.records[first.cid].history)
        self.assertEqual([r['content'] for r in rows],
                         ['第一项请求', '开始第一项', '第二项请求', '开始第二项', '第一项完成'])

    async def test_reset_drops_old_progress_reply(self):
        async with public_turn(self.context, self.event) as turn:
            await turn.append('任务', ['开始'])
        old = self.manager.records[turn.cid].history
        await self.manager.new_conversation(turn.origin, [{'role': 'user', 'content': '新会话'}])
        await turn.append_reply('旧任务完成')
        self.assertEqual(self.manager.records[turn.cid].history, old)
        current = self.manager.selected[turn.origin]
        self.assertEqual(json.loads(self.manager.records[current].history)[0]['content'], '新会话')

    async def test_initial_append_does_not_overwrite_external_update(self):
        cid = await self.manager.new_conversation('room:one', [{'role': 'user', 'content': '原消息'}])
        async with public_turn(self.context, self.event) as turn:
            external = [{'role': 'user', 'content': '并发消息'}]
            await self.manager.update_conversation(turn.origin, cid, external)
            await turn.append('任务', ['回复'])
        self.assertEqual(json.loads(self.manager.records[cid].history), external)

    async def test_same_named_ex_sessions_remain_isolated_by_peer(self):
        for peer, text in [(b'ex-a', 'A 的消息'), (b'ex-b', 'B 的消息')]:
            async with public_turn(self.context, self.event, peer) as turn:
                self.assertEqual(turn.messages, ())
                await turn.append(text, [])
        self.assertEqual(len(self.manager.records), 2)
        async with public_turn(self.context, self.event, b'ex-a') as turn:
            self.assertEqual(turn.messages, (('user', 'A 的消息'),))

    async def test_same_conversation_turns_are_serialized(self):
        entered = asyncio.Event()
        async def next_turn():
            async with public_turn(self.context, self.event) as turn:
                entered.set()
                self.assertEqual(turn.messages, (('user', '第一条'),))
        async with public_turn(self.context, self.event) as turn:
            task = asyncio.create_task(next_turn())
            await asyncio.sleep(0)
            self.assertFalse(entered.is_set())
            await turn.append('第一条', [])
        await asyncio.wait_for(task, 1)

    async def test_no_history_manager_is_supported(self):
        async with public_turn(SimpleNamespace(), self.event) as turn:
            self.assertEqual(turn.messages, ())
            await turn.append('消息', ['回复'])
            await turn.append_reply('完成')

    def test_only_bounded_public_text_crosses_into_model_context(self):
        rows = [
            {'role': 'system', 'content': 'private system'},
            {'role': 'assistant', 'content': 'private call', 'tool_calls': [{}]},
            {'role': 'tool', 'content': 'private tool'},
            {'role': 'user', 'content': '较早消息'},
            {'role': 'assistant', 'content': [{'type': 'image_url', 'image_url': {}},
                                               {'type': 'text', 'text': '公开回复'}]},
            {'role': 'user', 'content': '最新消息'},
        ]
        self.assertEqual(recent_text(rows, limit=2), (('assistant', '公开回复'), ('user', '最新消息')))
        self.assertEqual(recent_text(rows, budget=3), (('user', '最新消'),))


if __name__ == '__main__':
    unittest.main()
