import unittest
from unittest.mock import AsyncMock,Mock
from types import SimpleNamespace
from astrbot_plugin_astrbotex_interaction.upper_pipeline import UpperPipeline
from astrbot_plugin_astrbotex_interaction.control_channel import ControlChannel
class ConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def check(self,phase):
        store=Mock()
        store.get_plan.return_value={"batch":{"batch_id":"b"}}
        model=Mock(explain_failure=AsyncMock(return_value="inspect the unfinished step"))
        control=Mock(execution_snapshot=AsyncMock(return_value={"phase":phase,"reason":"lost",
           "steps":[{"segment_id":"two","goal_id":"g2","state":phase}]}))
        pipe=UpperPipeline(store=store,models=model,prompts=None,settings=None,catalog=None,
            control=control,router=None,robot_id="r",peer_id="p",route_ref="s")
        steps=[{"segment_id":"one"},{"segment_id":"two"}]
        await pipe._watch_plan({"plan_id":"plan","route":"action_only","segments":steps,"send_count":2},"origin","injected",None)
        report=store.save_execution_report.call_args.args[1]
        if phase=="published":
            self.assertEqual(report["reason"],"message_published")
            # The legacy transport proves publication, not physical completion.
            self.assertEqual(report["result_scope"], "publication")
            self.assertEqual(report["last_feedback"], "published")
            self.assertEqual(report["step_id"], "two")
            self.assertEqual(report["completed_steps"], ["one"])
            self.assertFalse(report["task_success_verified"])
            model.explain_failure.assert_not_awaited()
        else:
            model.explain_failure.assert_awaited_once()
            self.assertEqual(report["completed_steps"],["one"])
            self.assertEqual(report["step_id"],"two")
            self.assertEqual(report["goal_id"],"g2")
            self.assertFalse(report["stop_confirmed"])
            self.assertIn("recovery_draft",report)
        control.inject.assert_not_called()
    async def test_published_communication_completes_send(self):await self.check("published")
    async def test_failed_second_step_reaches_planner_without_duplicate_send(self):await self.check("failed")
    async def test_other_source_status_cannot_complete_batch(self):
        batch={"peer_hex":"70","plan_id":"p1","batch_id":"b1","ex_session":"ex"}
        channel=Mock()
        channel.channel.request=AsyncMock(return_value=SimpleNamespace(payload={"ex_session":"ex",
            "primitives":{"plan_id":"p2","batch_id":"b2","phase":"completed"}}))
        self.assertIsNone(await ControlChannel.execution_snapshot(channel,batch))
