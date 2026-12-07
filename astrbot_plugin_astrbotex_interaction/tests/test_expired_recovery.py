import asyncio
from astrbot_plugin_astrbotex_interaction.tests.test_task_coordinator import CoordinatorFixture
from astrbot_plugin_astrbotex_interaction.tests.test_task_store import authority, steps


class ExpiredRecoveryTests(CoordinatorFixture):
    async def executing_second_step(self):
        turn = self.turn()
        self.store.save_plan(turn, steps(), 0)
        await self.submit(turn)
        self.coordinator.finish(turn, "waiting_feedback")
        await self.coordinator.feedback("r1", "route-s1", self.ex.feedback(self.current(), "succeeded"))
        turn = self.turn()
        await self.submit(turn, "step-1", "second-attempt")
        self.coordinator.finish(turn, "waiting_feedback")
        return self.current()

    def expire(self, previous):
        self.coordinator._expire_attempt(previous["task_id"], previous["current_goal"]["payload"]["goal_id"])

    async def settle(self):
        if self.coordinator._reports:
            await asyncio.gather(*list(self.coordinator._reports))

    async def test_verified_failure_replans_only_unfinished_suffix(self):
        previous = await self.executing_second_step()
        self.expire(previous)
        self.assertFalse(self.current()["active"])
        self.ex.feedback(previous, "failed")
        await self.settle()
        task = self.current()
        self.assertTrue(task["active"])
        self.assertTrue(task["needs_planning"])
        self.assertEqual(task["active_step"], 1)
        self.assertEqual(task["steps"][0]["status"], "completed")
        self.assertEqual(task["steps"][1]["status"], "failed")
        self.assertTrue(task["last_failure"]["stop_confirmed"])
        self.assertFalse(task["last_failure"]["completion_confirmed"])
        self.assertIsNone(task["current_goal"])
        self.assertEqual(len(self.ex.goals), 2)

    async def test_late_verified_success_is_reconciled_without_replay(self):
        previous = await self.executing_second_step()
        self.expire(previous)
        self.ex.feedback(previous, "succeeded")
        original_state = self.ex.state
        def stopped_state():
            state = original_state()
            state["execution"].update(gate_open=False, blocked=False, internal_phase="idle",
                unresolved=[], stop_proven=True)
            return state
        self.ex.state = stopped_state
        await self.settle()
        self.assertEqual(self.current()["active_step"], 2)
        self.assertTrue(self.current()["last_failure"]["completion_confirmed"])
        self.assertEqual(len(self.ex.goals), 2)

    async def test_newer_user_task_prevents_expired_task_reactivation(self):
        previous = await self.executing_second_step()
        self.expire(previous)
        newer = self.store.create(authority(), "new task", "new-intent")
        self.ex.feedback(previous, "failed")
        await self.settle()
        self.assertEqual(self.current()["status"], "expired")
        self.assertFalse(self.current()["active"])
        self.assertTrue(self.store.get(newer["task_id"])["active"])
        self.assertEqual(len(self.ex.goals), 2)

    async def test_restart_review_is_never_bypassed(self):
        previous = await self.executing_second_step()
        self.store.mutate(previous["task_id"], lambda t: t.update(restart_review_required=True))
        self.expire(previous)
        self.ex.feedback(previous, "failed")
        await self.settle()
        self.assertEqual(self.current()["status"], "expired")
        self.assertFalse(self.current()["active"])

    async def test_automatic_recovery_budget_is_finite(self):
        previous = await self.executing_second_step()
        self.store.mutate(previous["task_id"], lambda t: t.update(recovery_attempts=3))
        self.expire(previous)
        self.ex.feedback(previous, "failed")
        await self.settle()
        self.assertFalse(self.current()["active"])
        self.assertEqual(self.current()["status"], "expired")
