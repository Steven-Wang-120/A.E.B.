import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from astrbot_plugin_astrbotex_interaction.tests.test_upper_models import FakeHost, response, snapshot
from astrbot_plugin_astrbotex_interaction.tests.test_upper_pipeline import (
    PipelineTests, FakeModels, SpyControl, SpyPublicSender, BOTH, ACTION, trusted)
from astrbot_plugin_astrbotex_interaction.upper_models import UpperModels


class ExecutionReplyModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_completion_reply_comes_from_brain_without_execution_tools(self):
        host=FakeHost([response(text='杯子已经放回桌面了。')]);models=UpperModels(host)
        reply=await models.for_turn(origin='original-room').execution_reply('把杯子放回去',
            {'phase':'completed','completed_steps':['step1']},['放回杯子'],snapshot())
        self.assertEqual(reply,'杯子已经放回桌面了。')
        call=host.calls[0]
        self.assertIsNone(call['tools'])
        self.assertFalse(call['stream'])
        self.assertEqual(host.current_calls,['original-room'])


    async def test_brain_can_choose_silence_for_normal_completion(self):
        for text in ('[[SILENT]]', '  [[SILENT]]\n', '', '   '):
            with self.subTest(text=text):
                host = FakeHost([response(text=text)])
                report = {'phase':'completed', 'initial_reply':'好的，我这就去哦。'}
                reply = await UpperModels(host).execution_reply('去倒杯水', report, [], snapshot())
                self.assertIsNone(reply)
                self.assertIn('通常安静结束', host.calls[0]['system_prompt'])
                self.assertIn('好的，我这就去哦。', repr(host.calls[0]['contexts']))
                self.assertIsNone(host.calls[0]['tools'])

    async def test_feedback_excludes_planning_contracts_and_private_recovery(self):
        host = FakeHost([response(text='第一步已完成，第二步被拒绝，回程尚未确认。')])
        report = {'phase':'rejected', 'reason':'partial_owner_rejection', 'completed_steps':['one'],
                  'recovery_draft':'PRIVATE-RECOVERY: 再下发动作', 'task_success_verified':False}
        await UpperModels(host).execution_reply('两步执行并告诉我结果', report, [],
            snapshot(planning='PRIVATE-PLANNING: 必须输出 <segments> 和 <send_count>'))
        call = host.calls[0]
        self.assertNotIn('PRIVATE-PLANNING', call['system_prompt'])
        self.assertNotIn('PRIVATE-RECOVERY', repr(call['contexts']))
        self.assertIn('不能下发', call['system_prompt'])
        self.assertIsNone(call['tools'])

    async def test_timeout_feedback_has_only_current_evidence_and_uncertainty_rules(self):
        host = FakeHost([response(text='尚未收到这两个步骤的完成回报，执行结果未确认。')])
        report = {'phase':'timed_out', 'completed_steps':[], 'last_feedback':None}
        await UpperModels(host).for_turn(history=(
            ('assistant', 'OLD-HISTORY: 两个步骤未执行，立即补发 <segments>'),
        )).execution_reply('读两次姿态', report, [{'segment_id':'one', 'text':'读姿态', 'status':'STALE-PENDING'}, '再读姿态'], snapshot())
        call = host.calls[0]
        self.assertEqual(len(call['contexts']), 1)
        self.assertNotIn('OLD-HISTORY', repr(call['contexts']))
        self.assertNotIn('STALE-PENDING', repr(call['contexts']))
        self.assertIn('读姿态', repr(call['contexts']))
        self.assertIn('completed_steps 为空不表示未执行', call['system_prompt'])
        self.assertIn('timed_out 只表示未收到完成回报', call['system_prompt'])

    async def test_feedback_rejects_planning_markup(self):
        from astrbot_plugin_astrbotex_interaction.upper_models import ModelError
        for text in ('我再下发。<segments><text>移动</text></segments><send_count>1</send_count>',
                     '<SEND_COUNT>1</SEND_COUNT>', 'emit_upper_result({})', '[[SILENT]]任务完成。'):
            with self.subTest(text=text):
                models = UpperModels(FakeHost([response(text=text)]))
                with self.assertRaises(ModelError):
                    await models.execution_reply('运动', {'phase':'rejected'}, [], snapshot())


class ExecutionDeliveryTests(PipelineTests):
    async def test_terminal_feedback_is_generated_once_and_reserved_before_send(self):
        models=FakeModels(probabilities=BOTH)
        models.execution_reply=AsyncMock(return_value='红杯子已经放到指定位置。')
        control=SpyControl()
        async def execution(batch):return {'phase':'completed','steps':[]}
        control.execution_snapshot=execution
        sender=SpyPublicSender()
        pipeline=self.pipeline(models,control=control)
        result=await pipeline.process(trusted(),public_sender=sender)
        await asyncio.gather(*tuple(pipeline._observers))
        self.assertEqual(sender.calls,['收到，我来处理。','红杯子已经放到指定位置。'])
        self.assertEqual(models.execution_reply.await_count,1)
        plan=self.upper.get_plan(result['plan_id'])
        await pipeline._watch_plan(plan,'group:1','injected',None,models=models,
            public_sender=sender,input_text='把红杯子拿过来',prompt_snapshot={})
        self.assertEqual(len(sender.calls),2)
        self.assertEqual(plan['execution_report']['phase'],'completed')

    async def test_action_only_never_gets_a_fixed_or_generated_notice(self):
        models=FakeModels(probabilities=ACTION,public_text=None)
        models.execution_reply=AsyncMock(return_value='不应发送')
        control=SpyControl()
        async def execution(batch):return {'phase':'completed','steps':[]}
        control.execution_snapshot=execution
        sender=SpyPublicSender();pipeline=self.pipeline(models,control=control)
        await pipeline.process(trusted(),public_sender=sender)
        await asyncio.gather(*tuple(pipeline._observers))
        self.assertEqual(sender.calls,[])
        models.execution_reply.assert_not_awaited()

    async def test_unknown_send_is_not_retried(self):
        models=FakeModels(probabilities=BOTH)
        models.execution_reply=AsyncMock(return_value='大脑回复')
        sender=SpyPublicSender(fail=True)
        pipeline=self.pipeline(models)
        result=await pipeline.process(trusted(),public_sender=sender)
        plan=self.upper.get_plan(result['plan_id'])
        for _ in range(2):
            await pipeline._speak_execution(plan,'terminal',{'phase':'unknown'},[],models,sender,'任务',{})
        self.assertEqual(models.execution_reply.await_count,1)
        row=self.store.db.execute('SELECT status FROM upper_execution_replies').fetchone()
        self.assertEqual(row[0],'delivery_unknown')


    async def test_steps_stay_quiet_and_terminal_report_precedes_optional_reply(self):
        models = FakeModels(probabilities=BOTH)
        speaking = asyncio.Event()
        release = asyncio.Event()
        reports = []
        async def reply(text, report, steps, snapshot):
            reports.append(report)
            speaking.set()
            await release.wait()
            return "好了。"
        models.execution_reply = reply
        control = SpyControl()
        calls = 0
        async def execution(batch):
            nonlocal calls
            calls += 1
            ids = [s["segment_id"] for s in batch["payload"]["segments"]]
            self.assertEqual(reports, [], "running steps must not call the reply model")
            self.assertEqual(sender.calls, ['收到，我来处理。'])
            if calls <= 2:
                return {"phase":"running", "steps":[{"segment_id":ids[0],
                    "action_index":calls-1,"action_count":2,"state":"succeeded","completed_ns":calls}]}
            return {"phase":"completed", "steps":[{"segment_id":ids[1],
                "action_index":0,"action_count":1,"state":"succeeded","completed_ns":3}]}
        control.execution_snapshot = execution
        sender = SpyPublicSender()
        pipeline = self.pipeline(models, control=control)
        result = await pipeline.process(trusted(), public_sender=sender)
        try:
            await asyncio.wait_for(speaking.wait(), 4)
            report = self.upper.get_plan(result['plan_id'])['execution_report']
            self.assertEqual(report['phase'], 'completed')
            self.assertEqual(len(report['completed_steps']), 2)
            self.assertEqual(sender.calls, ['收到，我来处理。'])
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(*tuple(pipeline._observers)), 4)
        self.assertEqual([r['phase'] for r in reports], ['completed'])
        self.assertEqual(reports[0]['initial_reply'], '收到，我来处理。')
        self.assertEqual(sender.calls, ['收到，我来处理。', '好了。'])

    async def test_silent_terminal_decision_is_remembered_without_sending_or_retrying(self):
        models = FakeModels(probabilities=BOTH)
        models.execution_reply = AsyncMock(return_value=None)
        control = SpyControl()
        async def execution(batch): return {'phase':'completed', 'steps':[]}
        control.execution_snapshot = execution
        sender = SpyPublicSender()
        pipeline = self.pipeline(models, control=control)
        result = await pipeline.process(trusted(), public_sender=sender)
        await asyncio.gather(*tuple(pipeline._observers))
        self.assertEqual(sender.calls, ['收到，我来处理。'])
        row = self.store.db.execute('SELECT event_key,status,text FROM upper_execution_replies').fetchone()
        self.assertEqual(tuple(row), ('terminal', 'silent', None))
        plan = self.upper.get_plan(result['plan_id'])
        await pipeline._watch_plan(plan, 'group:1', 'injected', None, models=models,
            public_sender=sender, input_text='把红杯子拿过来', prompt_snapshot={})
        self.assertEqual(models.execution_reply.await_count, 1)
        self.assertEqual(sender.calls, ['收到，我来处理。'])

    async def test_intermediate_reply_requests_cannot_speak_or_call_the_brain(self):
        models = FakeModels(probabilities=BOTH)
        models.execution_reply = AsyncMock(return_value='不该播报')
        sender = SpyPublicSender()
        pipeline = self.pipeline(models)
        result = await pipeline.process(trusted(), public_sender=sender)
        plan = self.upper.get_plan(result['plan_id'])
        pipeline._queue_execution_reply(plan, 'step:one', {'phase':'step_completed'}, [],
            models, sender, '任务', {})
        await pipeline._speak_execution(plan, 'step:one', {'phase':'step_completed'}, [],
            models, sender, '任务', {})
        models.execution_reply.assert_not_awaited()
        self.assertEqual(sender.calls, ['收到，我来处理。'])
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM upper_execution_replies').fetchone()[0], 0)

    async def test_close_cancels_blocked_brain_and_all_queued_replies(self):
        models = FakeModels(probabilities=BOTH)
        entered = asyncio.Event()
        canceled = asyncio.Event()
        async def reply(*args):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                canceled.set()
        models.execution_reply = reply
        sender = SpyPublicSender()
        pipeline = self.pipeline(models)
        result = await pipeline.process(trusted(), public_sender=sender)
        plan = self.upper.get_plan(result['plan_id'])
        pipeline._queue_execution_reply(plan, 'step:one', {'phase': 'step_completed'}, [],
                                        models, sender, '任务', {})
        pipeline._queue_execution_reply(plan, 'terminal', {'phase': 'completed'}, [],
                                        models, sender, '任务', {})
        jobs = tuple(pipeline._observers)
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(pipeline.close(), 1)
        self.assertTrue(canceled.is_set())
        self.assertTrue(all(job.done() for job in jobs))
        self.assertEqual(pipeline._reply_tails, {})
        self.assertEqual(sender.calls, ['收到，我来处理。'])

    async def test_reload_during_feedback_generation_does_not_send_old_reply(self):
        models = FakeModels(probabilities=BOTH)
        entered = asyncio.Event()
        release = asyncio.Event()
        async def reply(*args):
            entered.set()
            await release.wait()
            return '旧组件不应发送'
        models.execution_reply = reply
        alive = True
        sender = SpyPublicSender()
        pipeline = self.pipeline(models, alive=lambda: alive)
        result = await pipeline.process(trusted(), public_sender=sender)
        plan = self.upper.get_plan(result['plan_id'])
        job = asyncio.create_task(pipeline._speak_execution(plan, 'terminal',
            {'phase': 'completed'}, [], models, sender, '任务', {}))
        await asyncio.wait_for(entered.wait(), 1)
        alive = False
        release.set()
        await asyncio.wait_for(job, 1)
        self.assertEqual(sender.calls, ['收到，我来处理。'])
        row = self.store.db.execute('SELECT status FROM upper_execution_replies').fetchone()
        self.assertEqual(row[0], 'stale')


if __name__=='__main__':unittest.main()
