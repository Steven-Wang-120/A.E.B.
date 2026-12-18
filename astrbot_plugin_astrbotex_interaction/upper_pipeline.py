"""One upper-control turn: trusted input -> classify -> generate -> two exits.

The pipeline is the only place that joins the pieces.  It owns no transport and
no SQL: it calls B03 for decisions, B04 for durable state and B06 for the
control send, and it never lets execution text touch a public channel.

Hard invariants, in the order they are enforced:

1. Identity comes from the real event, never from the model or a Page POST.  A
   :class:`TrustedUpperInput` without a real ``sender`` is refused before any
   model call or database write.
2. The input is claimed *first*, so a duplicated Host hook re-reads existing
   state instead of generating and sending twice.
3. The route is computed here by argmax over the three probabilities.  A route
   volunteered by the model is ignored.
4. The complete result is persisted before any external IO.  There is no path
   that sends control first and stores the plan afterwards.
5. The control payload is built from stored segments only.  ``public_text``
   never enters it, and the public sender only ever receives a bare string.
6. The two exits are independent network operations with independent records.
   Neither is retried on the other's failure.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Callable

from .output_router import UPPER_PUBLIC, UpperOutputRouter
from .task_models import TaskError
from .upper_store import ROUTE_TIE_ORDER, UpperStore, normalize_probabilities

SPEECH_ONLY = "speech_only"
ACTION_ONLY = "action_only"
SPEECH_AND_ACTION = "speech_and_action"

MAX_INPUT_CHARS = 8192

# B00's published table.  Anything outside it is a pipeline-local diagnostic;
# format violations are folded back into the table so B07/B11 never have to
# switch on an unknown format code.
CONTRACT_CODES = frozenset({
    "invalid_probabilities", "invalid_result", "invalid_batch", "payload_too_large",
    "route_mismatch", "session_mismatch", "id_conflict", "input_busy",
    "backend_unsupported", "delivery_unknown",
})


def contract_code(code: str) -> str:
    """Fold store-level ``invalid_<field>`` codes into ``invalid_result``."""
    if code in CONTRACT_CODES:
        return code
    if code.startswith("invalid_"):
        return "invalid_result"
    return code


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def argmax_route(probabilities: dict[str, float]) -> str:
    """Framework-side route decision with the C01 tie order.

    ``speech_only`` wins a three-way tie, then ``speech_and_action``.  The model
    never decides the route itself, so a model that also emits a ``route`` field
    cannot override this.
    """
    best = ROUTE_TIE_ORDER[0]
    best_value = probabilities[best]
    for name in ROUTE_TIE_ORDER[1:]:
        if probabilities[name] > best_value:
            best, best_value = name, probabilities[name]
    return best


def default_result(**values: Any) -> dict[str, Any]:
    """Placeholder result object until B00's ``UpperProcessResult`` lands.

    B10 should inject ``upper_contracts.UpperProcessResult`` through
    ``result_factory``; this mapping carries exactly the four contracted keys
    plus diagnostics so nothing downstream depends on the placeholder type.
    """
    return values


class UpperPipeline:
    """Stateless-per-turn coordinator over injected collaborators."""

    def __init__(
        self,
        *,
        store: UpperStore,
        models: Any,
        prompts: Any,
        settings: Any,
        catalog: Any,
        control: Any,
        router: UpperOutputRouter,
        robot_id: str,
        peer_id: str,
        route_ref: str = "upper-control",
        active_control: Callable[[], bool] | None = None,
        alive: Callable[[], bool] | None = None,
        result_factory: Callable[..., Any] | None = None,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.models = models
        self.prompts = prompts
        self.settings = settings
        self.catalog = catalog
        self.control = control
        self.router = router
        self.robot_id = robot_id
        self.peer_id = peer_id
        self.peer = peer_id.encode("utf-8")
        self.route_ref = route_ref
        self._active_control = active_control
        self._alive = alive
        self._result = result_factory or default_result
        self._on_event = on_event
        self._clock = clock
        self._observers = set()
        self._reply_tails = {}

    # ------------------------------------------------------------------
    def _emit(self, event: str, **detail: Any) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event({"component": "upper_pipeline", "event": event, **detail})
        except Exception:  # noqa: BLE001 - telemetry must never break a turn
            pass

    def _is_alive(self) -> bool:
        if self._alive is None:
            return True
        try:
            return bool(self._alive())
        except Exception:  # noqa: BLE001
            return False

    def _control_occupied(self) -> bool:
        if self._active_control is None:
            return False
        try:
            return bool(self._active_control())
        except Exception:  # noqa: BLE001 - an unknown occupier is treated as busy
            return True

    def _finish(self, *, handled: bool, suppress_default: bool,
                error_code: str | None = None, **extra: Any) -> Any:
        return self._result(handled=handled, suppress_default=suppress_default,
                            error_code=error_code, **extra)

    # ------------------------------------------------------------------
    def _validate(self, trusted: Any) -> dict[str, Any]:
        """Refuse anything that did not come from a real platform event.

        Two accepted shapes:

        * B00's ``TrustedUpperInput`` -- carries a framework-issued ``input_key``
          and the private ``_marker`` that makes a hand-built instance fail.
        * The pre-B00 mapping used by the unit tests: ``trusted is True`` plus a
          real ``sender``/``event`` object.

        Both are checked for a live sender and for a robot id that matches this
        deployment.  A model result or a Page POST body can satisfy neither.
        """
        marker = _field(trusted, "_marker", None)
        issued = marker is not None and isinstance(_field(trusted, "input_key", None), str)
        if not issued:
            if _field(trusted, "trusted", False) is not True:
                raise TaskError("invalid_result")
            sender = _field(trusted, "sender", None)
            if sender is None:
                sender = _field(trusted, "event", None)
            if sender is None:
                raise TaskError("invalid_result")
        else:
            sender = marker

        values: dict[str, Any] = {}
        for name in ("robot_id", "user_id", "session_id"):
            value = _field(trusted, name, None)
            if not isinstance(value, str) or not value.strip():
                raise TaskError("invalid_result")
            values[name] = value
        if values["robot_id"] != self.robot_id:
            raise TaskError("invalid_result")

        values["input_key"] = _field(trusted, "input_key", None) if issued else None
        values["platform"] = _field(trusted, "platform", "") or ""
        values["origin"] = _field(trusted, "origin", "") or ""
        values["source_message_id"] = _field(trusted, "source_message_id", "") or ""
        if not issued and not (values["platform"] and values["source_message_id"]):
            raise TaskError("invalid_result")

        text = _field(trusted, "input_text", None)
        if not isinstance(text, str) or not text.strip():
            raise TaskError("invalid_result")
        if len(text) > MAX_INPUT_CHARS:
            raise TaskError("invalid_result")
        values["input_text"] = text
        values["route_ref"] = _field(trusted, "route_ref", None) or self.route_ref
        # B00 puts the session on the trusted input; prefer it over a live
        # capabilities read so the batch is bound to the session that admitted
        # the message rather than whatever the peer advertises later.
        values["ex_session"] = _field(trusted, "ex_session", None) or None
        values["sender"] = sender
        return values

    # ------------------------------------------------------------------
    async def process(self, trusted: Any, *, public_sender: Callable[[str], Any] | None = None,
                      peer: bytes | None = None, history: tuple = ()) -> Any:
        """Run one complete upper-control turn.

        ``public_sender`` is bound by B10 to the original event's normal reply
        ability.  Exactly one public destination is used per turn.
        """
        try:
            values = self._validate(trusted)
        except TaskError as exc:
            self._emit("rejected", error_code=exc.code)
            return self._finish(handled=False, suppress_default=False, error_code=exc.code)

        if not self._is_alive():
            return self._finish(handled=False, suppress_default=False,
                                error_code="generation_stale")

        # Claim before any model work: a repeated Host hook must not generate.
        try:
            record, claimed = self.store.claim_input(
                input_key=values["input_key"], platform=values["platform"],
                origin=values["origin"],
                source_message_id=values["source_message_id"],
                robot_id=values["robot_id"], user_id=values["user_id"],
                session_id=values["session_id"])
        except TaskError as exc:
            code = contract_code(exc.code)
            self._emit("rejected", error_code=code)
            return self._finish(handled=False, suppress_default=False, error_code=code)

        if not claimed:
            # Already owned by an earlier or concurrent handler.  Read, do not act.
            self._emit("duplicate_input", input_key=record["input_key"],
                       plan_id=record["plan_id"])
            return self._finish(handled=True, suppress_default=True, error_code=None,
                                plan_id=record["plan_id"], duplicate=True, route=None,
                                control_status=None, public_sent=False)

        generation = record["generation"]

        # Freeze configuration before generation so the stored plan names the
        # exact prompt/catalog it was produced under.
        try:
            settings_snapshot = self.settings.load()
            catalog_snapshot = self.catalog.snapshot()
            prompt_snapshot = self.prompts.build(settings_snapshot, catalog_snapshot)
            values_snapshot = _field(settings_snapshot, "settings", settings_snapshot)
            models = self.models
            bind_turn = getattr(models, "for_turn", None)
            if callable(bind_turn):
                freeze_routing = getattr(self.settings, "freeze_routing", None)
                routing = {"routing_config": freeze_routing(settings_snapshot)} if callable(freeze_routing) else {}
                models = bind_turn(timeout_s=_field(values_snapshot, "model_timeout_s", None),
                                   origin=values["origin"], **({"history": history} if history else {}), **routing)
        except Exception as exc:  # noqa: BLE001
            self._reject(record["input_key"], generation, "config_invalid")
            self._emit("config_invalid", error=str(exc))
            return self._finish(handled=False, suppress_default=False,
                                error_code="config_invalid")

        # Decide, then generate.  Both are private: no streaming, no side effects.
        try:
            probabilities = await models.classify(
                values["input_text"], prompt_snapshot)
        except Exception as exc:  # noqa: BLE001
            code = "generation_stale" if getattr(exc, "code", None) == "generation_stale" else "decision_error"
            self._reject(record["input_key"], generation, code)
            self._emit(code, error=getattr(exc, "code", type(exc).__name__))
            return self._finish(handled=False, suppress_default=False, error_code=code)

        try:
            probabilities = self._normalized_probabilities(probabilities)
            route = argmax_route(probabilities)
        except TaskError as exc:
            code = contract_code(exc.code)
            self._reject(record["input_key"], generation, code)
            return self._finish(handled=False, suppress_default=False, error_code=code)

        if not self._is_alive():
            self._reject(record["input_key"], generation, "generation_stale")
            return self._finish(handled=False, suppress_default=False,
                                error_code="generation_stale")

        try:
            # Classification used the general prompt. Show the generator the
            # exact route the framework selected, using the same frozen inputs.
            prompt_snapshot = self.prompts.build(settings_snapshot, catalog_snapshot, route=route)
            generated = await models.generate(
                values["input_text"], route, prompt_snapshot)
        except Exception as exc:  # noqa: BLE001
            code = "generation_stale" if getattr(exc, "code", None) == "generation_stale" else "generation_error"
            self._reject(record["input_key"], generation, code)
            # Log only controlled labels. Provider text, prompts and payloads are private.
            detail = getattr(exc, "detail", None)
            field = detail.get("path") if isinstance(detail, dict) else None
            self._emit(code, route=route,
                       error=getattr(exc, "code", type(exc).__name__),
                       field=field if field in {"$", "$.public_text", "$.segments", "$.send_count"} else None,
                       cause=type(exc.__context__).__name__ if exc.__context__ else None)
            return self._finish(handled=False, suppress_default=False, error_code=code)

        # B03 returns GenerationResult(result=UpperResult, evidence=...).
        # Keep evidence private and read only the validated content object.
        generated = _field(generated, "result", generated)
        # The framework owns the route, never the model.
        composed = {
            "route": route,
            "probabilities": probabilities,
            "public_text": _field(generated, "public_text", None),
            "segments": _field(generated, "segments", None),
            "send_count": _field(generated, "send_count", None),
        }
        try:
            plan = self.store.save_result(
                record["input_key"], composed, generation=generation,
                settings_snapshot=settings_snapshot, catalog_snapshot=catalog_snapshot,
                prompt_snapshot=prompt_snapshot,
                settings_hash=_field(prompt_snapshot, "settings_version", "") or "",
                catalog_hash=_field(prompt_snapshot, "catalog_version", "") or "",
                prompt_hash=_field(prompt_snapshot, "content_hash", "") or "")
        except TaskError as exc:
            code = contract_code(exc.code)
            self._reject(record["input_key"], generation, code)
            self._emit("result_rejected", error_code=code)
            return self._finish(handled=False, suppress_default=False, error_code=code)

        plan_id = plan["plan_id"]
        self._emit("planned", plan_id=plan_id, route=route,
                   segments=plan["segment_count"], send_count=plan["send_count"])

        # A late result after a config reload or plugin close must send nothing.
        if not self._is_alive():
            self._emit("stale_after_generation", plan_id=plan_id)
            return self._finish(handled=True, suppress_default=True,
                                error_code="generation_stale", plan_id=plan_id,
                                route=route, control_status=None, public_sent=False)

        control_status, control_error = await self._dispatch_control(
            plan, peer=peer, route_ref=values["route_ref"],
            ex_session=values["ex_session"])

        public_sent = False
        public_error = None
        if plan["public_text"]:
            if public_sender is None:
                public_error = "public_sender_missing"
            else:
                try:
                    emitted = await self.router.emit_public(plan_id, public_sender)
                except TaskError as exc:
                    emitted, public_error = None, exc.code
                if emitted is not None:
                    public_sent = bool(emitted["sent"])
                    if not public_sent:
                        public_error = emitted.get("reason")

        if plan["send_count"] and callable(getattr(self.control, "execution_snapshot", None)):
            job = asyncio.create_task(self._watch_plan(plan, values["origin"], control_status, control_error,
                models=models, public_sender=public_sender, input_text=values["input_text"], prompt_snapshot=prompt_snapshot))
            self._observers.add(job)
            job.add_done_callback(self._observer_done)
        error_code = control_error or public_error
        self._emit("dispatched", plan_id=plan_id, route=route,
                   control_status=control_status, public_sent=public_sent,
                   error_code=error_code)
        return self._finish(handled=True, suppress_default=True, error_code=error_code,
                            plan_id=plan_id, route=route, control_status=control_status,
                            control_error=control_error, public_sent=public_sent,
                            public_error=public_error, duplicate=False)

    # ------------------------------------------------------------------
    async def _dispatch_control(self, plan: dict, *, peer: bytes | None,
                                route_ref: str,
                                ex_session: str | None = None) -> tuple[str | None, str | None]:
        """Reserve and inject.  Returns ``(status, error_code)``.

        Never raises: a control failure is a recorded outcome, and the already
        generated public text stays sendable.
        """
        if plan["send_count"] <= 0:
            return None, None
        if self._control_occupied():
            # Busy old task: refuse the new action, never cancel the old goal.
            self._emit("control_busy", plan_id=plan["plan_id"])
            return None, "input_busy"

        target = peer if peer is not None else self.peer
        if ex_session is None:
            # No session on the trusted input: ask the peer, then freeze the
            # answer into the batch so a later session change is a refusal.
            try:
                summary = await self.control.capabilities(target, refresh=True)
            except Exception as exc:  # noqa: BLE001
                code = getattr(exc, "code", "backend_unsupported")
                self._emit("control_unavailable", plan_id=plan["plan_id"], error_code=code)
                return None, code
            ex_session = summary["ex_session"]

        try:
            batch = self.store.reserve_batch(
                plan["plan_id"], peer=target, ex_session=ex_session,
                robot_id=self.robot_id, route_ref=route_ref)
        except TaskError as exc:
            self._emit("reserve_failed", plan_id=plan["plan_id"], error_code=exc.code)
            return None, exc.code

        try:
            outcome = await self.control.inject(target, batch)
        except Exception as exc:  # noqa: BLE001 - unknown, never silently dropped
            self._emit("control_error", plan_id=plan["plan_id"], error=str(exc))
            self._record_delivery(batch["batch_id"], "delivery_unknown",
                                  error_code="delivery_unknown")
            return "delivery_unknown", "delivery_unknown"

        status = _field(outcome, "status", "delivery_unknown")
        error_code = _field(outcome, "error_code", None)
        self._record_delivery(batch["batch_id"], status, error_code=error_code)
        return status, (None if status in {"received", "injected"} else
                        error_code or "delivery_unknown")

    def _observer_done(self, job):
        self._observers.discard(job)
        if not job.cancelled() and job.exception():
            self._emit("execution_report_error", error=type(job.exception()).__name__)

    async def close(self):
        jobs = tuple(self._observers)
        for job in jobs:
            job.cancel()
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
        self._reply_tails.clear()

    async def _watch_plan(self, plan, origin, admission, error, **kwargs):
        try:
            await self._observe_plan(plan, origin, admission, error, **kwargs)
        finally:
            # Speech is ordered independently of execution polling. Slow language
            # generation cannot hide fresh robot feedback or trigger a false timeout.
            tail = self._reply_tails.get(plan["plan_id"])
            if tail is not None:
                try:
                    await tail
                finally:
                    self._reply_tails.pop(plan["plan_id"], None)

    async def _observe_plan(self, plan, origin, admission, error, *, models=None, public_sender=None,
                            input_text="", prompt_snapshot=None):
        pid = plan["plan_id"]
        batch = self.store.get_plan(pid)["batch"]
        steps = plan["segments"][:plan["send_count"]]
        report = {"plan_id":pid, "admission":admission, "phase":"unknown", "reason":error or "missing_execution_report",
                  "step_id":None, "goal_id":None, "stop_confirmed":False, "completed_steps":[]}
        if batch:
            report["batch_id"] = batch["batch_id"]
        if batch and admission in {"received","injected","delivery_unknown"}:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 60
            watermark = (-1,-1)
            while self._is_alive() and loop.time() < deadline:
                try:
                    record = await asyncio.wait_for(self.control.execution_snapshot(batch),
                        max(0.001, min(2.0, deadline-loop.time())))
                except Exception:
                    record = None
                if record:
                    ids = [s["segment_id"] for s in steps]
                    rows = [r for r in record.get("steps",[]) if isinstance(r,dict) and r.get("segment_id") in ids]
                    if rows:
                        last = rows[-1]
                        idx = ids.index(last["segment_id"])
                        action = last.get("action_index",0)
                        token = (idx, action if type(action) is int else 0)
                        if token > watermark:
                            if watermark != (-1,-1):
                                deadline = loop.time()+60
                            watermark = token
                        report.update(step_id=last["segment_id"], goal_id=last.get("goal_id"),
                                      action_index=token[1], last_feedback=last.get("state"))
                        # Earlier segments advanced through the pipeline's completion hook.
                        completed = ids[:idx]
                        for step in rows:
                            # A segment can contain several primitive actions. Only the
                            # final action's evidence proves that the segment finished.
                            count = step.get("action_count", 1)
                            index = step.get("action_index", 0)
                            if (step.get("state") == "succeeded" and "completed_ns" in step
                                    and type(count) is int and count > 0 and type(index) is int
                                    and index == count-1 and step["segment_id"] not in completed):
                                completed.append(step["segment_id"])
                        report["completed_steps"] = completed
                        report["task_success_verified"] = record.get("task_success_verified") is True
                    phase = record.get("phase")
                    if phase in {"completed","published"}:
                        report.update(phase=phase, reason="message_published" if phase=="published" else "actions_completed",
                            task_success_verified=record.get("task_success_verified") is True,
                            result_scope="publication" if phase=="published" else "action",
                            completed_steps=report["completed_steps"] if phase=="published" else ids)
                        self.store.save_execution_report(pid,report)
                        self._queue_execution_reply(plan, "terminal", report, steps,
                            models, public_sender, input_text, prompt_snapshot)
                        return
                    if phase in {"failed","rejected","unknown","timed_out","canceled","needs_input","bound"}:
                        report.update(phase=phase, reason=record.get("reason") or phase)
                        break
                await asyncio.sleep(min(0.5,max(0,deadline-loop.time())))
            else:
                report.update(phase="timed_out",reason="execution_confirmation_timeout")
        self.store.save_execution_report(pid,report)
        if self._is_alive():
            try:
                report["recovery_draft"] = await asyncio.wait_for(
                    self.models.explain_failure(origin,report,steps),30)
            except Exception as exc:
                report["report_error"] = type(exc).__name__
            self.store.save_execution_report(pid,report)
            self._queue_execution_reply(plan, "terminal", report, steps,
                models, public_sender, input_text, prompt_snapshot)

    def _queue_execution_reply(self, plan, event_key, report, steps, models, sender, input_text, snapshot):
        if event_key != "terminal":
            return  # Intermediate execution evidence never becomes public speech.
        import copy
        previous = self._reply_tails.get(plan["plan_id"])
        frozen_report = copy.deepcopy(report)
        frozen_report["initial_reply"] = plan.get("public_text")
        async def deliver():
            if previous is not None:
                await previous
            await self._speak_execution(plan, event_key, frozen_report, steps, models, sender, input_text, snapshot)
        job = asyncio.create_task(deliver())
        self._reply_tails[plan["plan_id"]] = job
        self._observers.add(job)
        job.add_done_callback(self._observer_done)

    async def _speak_execution(self, plan, event_key, report, steps, models, sender, input_text, snapshot):
        if (event_key != "terminal" or plan["route"] != "speech_and_action" or sender is None or models is None
                or not self._is_alive() or not callable(getattr(models, "execution_reply", None))):
            return
        if not self.store.claim_execution_reply(plan["plan_id"], event_key):
            return
        try:
            text = await models.execution_reply(input_text, report, steps, snapshot)
            if not self._is_alive():
                self.store.record_execution_reply(plan["plan_id"], event_key, "stale")
                return
            if text is None or (isinstance(text, str) and not text.strip()):
                self.store.record_execution_reply(plan["plan_id"], event_key, "silent")
                return
            result = await sender(text)
            self.store.record_execution_reply(plan["plan_id"], event_key,
                "sent" if result is not False else "delivery_unknown", text)
        except Exception as exc:
            self.store.record_execution_reply(plan["plan_id"], event_key, "delivery_unknown")
            self._emit("execution_reply_failed", error=type(exc).__name__)

    def _record_delivery(self, batch_id: str, status: str,
                         *, error_code: str | None = None) -> None:
        try:
            self.store.record_delivery(batch_id, status, error_code=error_code)
        except TaskError as exc:
            # A terminal batch answered differently: keep the stored truth.
            self._emit("delivery_not_recorded", batch_id=batch_id,
                       attempted=status, error_code=exc.code)

    def _reject(self, input_key: str, generation: int, error_code: str) -> None:
        try:
            self.store.reject_input(input_key, generation=generation,
                                    error_code=error_code)
        except TaskError:
            pass

    @staticmethod
    def _normalized_probabilities(raw: Any) -> dict[str, float]:
        # Production B03 returns ClassificationResult with RouteProbabilities;
        # substitute adapters may return the bare mapping. Validate both through
        # the same strict finite-number/schema checks before framework argmax.
        probabilities = _field(raw, "probabilities", raw)
        to_dict = getattr(probabilities, "to_dict", None)
        if callable(to_dict):
            probabilities = to_dict()
        return normalize_probabilities({"probabilities": probabilities})
