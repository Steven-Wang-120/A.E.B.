import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from astrbot_plugin_astrbotex_interaction.tests.test_task_coordinator import CoordinatorFixture
from astrbot_plugin_astrbotex_interaction.tests.test_task_store import authority, steps

class AttemptTests(CoordinatorFixture):
    async def test_running_renewals_then_cross_session_after_missing_completion(self):
        now=0
        self.coordinator.clock=lambda: now
        turn=self.turn()
        self.store.save_plan(turn,steps(),0)
        await self.submit(turn)
        self.coordinator.finish(turn,"waiting_feedback")
        old=self.current()
        for now in range(5,60,5):
            await self.coordinator.heartbeat_once()
        self.assertTrue(self.current()["active"])
        llm=AsyncMock(return_value=SimpleNamespace(completion_text="Verify step 0 before replanning."))
        self.coordinator.host=SimpleNamespace(llm_generate=llm)
        now=60
        await self.coordinator.heartbeat_once()
        await asyncio.gather(*self.coordinator._reports)
        report=json.loads(llm.await_args.kwargs["prompt"])["last_failure"]
        self.assertEqual(report["step_id"],"step-0")
        self.assertEqual(report["goal_id"],old["current_goal"]["payload"]["goal_id"])
        self.assertFalse(report["stop_confirmed"])
        self.assertNotIn("tools",llm.await_args.kwargs)
        self.assertEqual((self.current()["status"], self.current()["active"]),("expired",False))
        import dataclasses
        other=dataclasses.replace(authority(), session_id="second-session",route_ref="other-route")
        new=self.store.create(other,"new intent","req-2")
        fact=self.ex.feedback(old,"succeeded")
        await self.coordinator.feedback("r1","route-s1",fact)
        self.assertEqual(self.store.get(new["task_id"])["active_step"],0)
        self.assertEqual(self.current()["status"],"expired")
        self.assertEqual(sum(x[2]=="decision.goal.submit" for x in self.ex.calls),1)

    async def test_after_lease_lost_and_stale_timer(self):
        now=0
        self.coordinator.clock=lambda:now
        turn=self.turn(); self.store.save_plan(turn,steps(),0)
        await self.submit(turn)
        now=11; await self.coordinator.heartbeat_once()
        self.assertEqual(self.current()["status"],"lease_lost")
        now=61; await self.coordinator.heartbeat_once()
        self.assertFalse(self.current()["active"])
        current=self.current()
        self.coordinator._expire_attempt(current["task_id"],current["reviewed_goal"]["payload"]["goal_id"])
        self.assertEqual(self.current(),current)
