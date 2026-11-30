"""Deliver frozen search evidence to the submitting AstrBot conversation."""
import asyncio
import base64
from contextvars import ContextVar
from copy import copy
import hashlib
import json
import re

from .jetmax_client import JetMaxError, canonical, wire_id

# Host hooks set this in the current tool task. Concurrent chats have independent values.
tool_origin = ContextVar("jetmax_tool_origin", default=None)
active_tool_turn = ContextVar("jetmax_feedback_turn", default=None)
FINAL_STATES = {"succeeded", "completed", "failed", "cancelled", "canceled", "rejected", "blocked",
                "wait_observation", "need_intent", "unsupported", "assessed", "help_replied",
                "recovery_review", "cancel_requested", "waiting_assessment"}
MAX_VIEWS = 32
DEFAULT_ENCODED_BUDGET = 16 * 1024 * 1024


def original_runner(umo, context):
    # The AstrBot internal pipeline registers the runner before on_agent_begin.
    from astrbot.core.pipeline.process_stage.follow_up import _ACTIVE_AGENT_RUNNERS
    runner = _ACTIVE_AGENT_RUNNERS.get(umo)
    return runner if runner is not None and runner.run_context is context else None


def model_failure(detail):
    text = str(detail).lower()
    if any(term in text for term in ("not a vlm", "does not support image", "image input is not supported")):
        return "session_model_no_image"
    if any(term in text for term in ("context length", "too many image", "payload too large", "request entity too large")):
        return "search_images_over_budget"
    return "session_model_request_failed"


async def evidence_request(provider, expected_parts, *, model, contexts, func_tool=None, **options):
    """Send the complete original conversation once, retaining its tool protocol."""
    from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
    system_prompt = options.get("system_prompt")
    try:
        if isinstance(provider, ProviderOpenAIOfficial):
            adapter = copy(provider)
            adapter.client = provider.client.with_options(max_retries=0)
            body, _ = await adapter._prepare_chat_payload(None, contexts=contexts,
                system_prompt=system_prompt, extra_user_content_parts=options.get("extra_user_content_parts"), model=model)
            contents = [m.get("content") for m in body["messages"] if m["role"] == "user"]
            if body["model"] != model or any(parts not in contents for parts in expected_parts):
                raise JetMaxError("session_model_changed_image_content")
            if func_tool and not func_tool.empty():
                body["tool_choice"] = "auto"
            response = await adapter._query(body, func_tool, request_max_retries=1)
        else:
            messages = [m if isinstance(m, dict) else m.model_dump() for m in contexts]
            contents = [m.get("content") for m in messages if m.get("role") == "user"]
            if any(parts not in contents for parts in expected_parts):
                raise JetMaxError("session_model_changed_image_content")
            response = await provider.text_chat(contexts=contexts, model=model, func_tool=func_tool, **options)
    except JetMaxError:
        raise
    except Exception as exc:
        raise JetMaxError(model_failure(exc)) from exc
    if response is None:
        raise JetMaxError("empty_model_response")
    if response.role == "err":
        raise JetMaxError(model_failure(response.completion_text))
    return response


class EvidenceTurn:
    """Pin one tool-loop request to the original provider and observe its actual result."""
    def __init__(self, runner, feedback, model):
        self.runner, self.feedback, self.model = runner, feedback, model
        self.provider, self.fallbacks = runner.provider, runner.fallback_providers
        self.entries = []
        runner.provider, runner.fallback_providers = self, []

    def __getattr__(self, name):
        return getattr(self.provider, name)

    def attach(self, key, parts):
        from astrbot.core.agent.message import Message
        message = Message(role="user", content=parts)
        self.runner.run_context.messages.append(message)
        self.entries.append((key, parts, message))

    async def text_chat(self, **payload):
        from astrbot.core.provider.entities import LLMResponse
        reason = "delivery_interrupted"
        try:
            payload["model"] = self.model
            response = await evidence_request(self.provider, [p for _,p,_ in self.entries], **payload)
            reason = None
            return response
        except Exception as exc:
            reason = exc.code if isinstance(exc, JetMaxError) else "session_model_request_failed"
            return LLMResponse(role="err", completion_text=reason)
        finally:
            self.runner.provider, self.runner.fallback_providers = self.provider, self.fallbacks
            for key, parts, message in self.entries:
                self.feedback.finish_attached(key, reason)
                await self.feedback.acknowledge(key)
                # Later model turns and persisted chat history use the original summary and references.
                message.content = parts[0]["text"]

    async def text_chat_stream(self, **payload):
        yield await self.text_chat(**payload)


class SearchFeedback:
    def __init__(self, client, host, *, encoded_budget=DEFAULT_ENCODED_BUDGET):
        self.client = client
        self.host = host
        self.budget = encoded_budget
        self.db = client.journal.db
        self.binding = canonical([client.peer_id, client.robot_id, client.route_ref]).decode()
        self.watchers = {}
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS search_sessions(
                binding TEXT, execution TEXT, caller TEXT, origin TEXT NOT NULL, watching INTEGER NOT NULL,
                PRIMARY KEY(binding,execution,caller));
            CREATE TABLE IF NOT EXISTS search_deliveries(
                binding TEXT, execution TEXT, caller TEXT, step TEXT, receipt TEXT NOT NULL,
                PRIMARY KEY(binding,execution,caller,step));
        """)

    def start(self):
        # A process crash after crossing the provider boundary has an unknown outcome.
        with self.db:
            for rowid, receipt in self.db.execute(
                    "SELECT rowid,receipt FROM search_deliveries WHERE binding=?", (self.binding,)).fetchall():
                saved = json.loads(receipt)
                if saved["state"] in {"sending","attached"}:
                    saved.update(state="failed", reason="model_delivery_unknown")
                    self.db.execute("UPDATE search_deliveries SET receipt=? WHERE rowid=?", (json.dumps(saved),rowid))
        for execution, caller in self.db.execute(
                "SELECT execution,caller FROM search_sessions WHERE binding=? AND watching=1", (self.binding,)):
            self._watch(execution, caller)

    def remember_submission(self, result, caller, steps):
        """Write in the same journal transaction as the successful admission receipt."""
        origin = tool_origin.get()
        execution = result.get("execution_ref")
        if not origin or not wire_id(execution):
            return
        key = (self.binding, execution, caller)
        metadata = dict(origin, step_count=len(steps))
        self.db.execute("INSERT OR IGNORE INTO search_sessions VALUES(?,?,?,?,1)",
                        (*key, canonical(metadata).decode()))

    def follow_submission(self, execution, caller):
        if self._origin(execution, caller) is None:
            return
        turn = active_tool_turn.get()
        if turn is None:
            self._watch(execution, caller)
        else:
            turn["submitted"].append((execution, caller))

    async def after_tool(self, turn):
        for execution, caller in turn["submitted"]:
            try:
                result = await self.client.get(execution, caller_ref=caller)
                # A search already in progress owns this tool continuation until its configured deadline.
                limit = turn["context"].tool_call_timeout
                duration = (result.get("search_result") or {}).get("max_duration_ms")
                if type(duration) is int and duration > 0:
                    limit = min(limit, duration / 1000)
                loop = asyncio.get_running_loop()
                deadline = loop.time() + limit
                while not result.get("search_outcome") and result.get("state") not in FINAL_STATES:
                    action = (result.get("binding") or {}).get("action_id")
                    if action and action.split(".")[1:2] != ["search"]:
                        break
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(remaining, 0.25))
                    result = await self.client.get(execution, caller_ref=caller)
            except (JetMaxError, OSError):
                pass
            finally:
                self._watch(execution, caller)

    def agent_done(self, pending, response):
        for key in pending:
            receipt = self.receipt(key[1], key[2], key[3])
            if receipt is None or receipt["state"] != "attached":
                continue
            self.finish_attached(key, "session_ended_before_evidence_request")

    def finish_attached(self, key, reason=None):
        receipt = self.receipt(*key[1:])
        if receipt is not None and receipt["state"] == "attached":
            receipt.update(state="failed" if reason else "delivered", reason=reason,
                           history_state="host_conversation")
            with self.db:
                self.db.execute("UPDATE search_deliveries SET receipt=? WHERE binding=? AND execution=? AND caller=? AND step=?",
                                (canonical(receipt).decode(), *key))

    async def acknowledge(self, key):
        receipt = self.receipt(*key[1:])
        if not receipt or receipt["state"] not in {"delivered","failed","summary_received"} or receipt.get("images_released"):
            return
        try:
            result = await self.client.call("jetmax.execution.get",
                        dict(execution_ref=key[1],feedback_step_ref=key[3]), caller_ref=key[2])
        except (JetMaxError, OSError):
            return  # The next result query retries only the idempotent acknowledgement.
        if result.get("feedback_recorded"):
            receipt["images_released"] = True
            with self.db:
                self.db.execute("UPDATE search_deliveries SET receipt=? WHERE binding=? AND execution=? AND caller=? AND step=?",
                                (canonical(receipt).decode(), *key))

    def _watch(self, execution, caller):
        key = (execution, caller)
        if key not in self.watchers:
            task = asyncio.create_task(self._poll(execution, caller), name="jetmax-search-feedback")
            self.watchers[key] = task
            task.add_done_callback(lambda _: self.watchers.pop(key, None))

    async def close(self):
        tasks = list(self.watchers.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _poll(self, execution, caller):
        active_tool_turn.set(None)
        tool_origin.set(None)
        delay = 0.25
        while True:
            try:
                result = await self.client.get(execution, caller_ref=caller)
                saved = self._origin(execution, caller)
                if not saved:
                    return
                # Between polls an A-group execution can finish more than one search.
                for step in result.get("search_step_refs", []):
                    if step != (result.get("search_result") or {}).get("step_ref") and not self.receipt(execution,caller,step):
                        await self.client.call("jetmax.execution.get", dict(execution_ref=execution,search_step_ref=step),
                                               caller_ref=caller)
                if (result.get("state") in FINAL_STATES
                        or saved["step_count"] == 1 and result.get("search_outcome") is not None):
                    with self.db:
                        self.db.execute("UPDATE search_sessions SET watching=0 WHERE binding=? AND execution=? AND caller=?",
                                        (self.binding,execution,caller))
                    return
            except (JetMaxError, OSError):
                pass
            await asyncio.sleep(delay)
            delay = min(delay * 2, 5)

    def _origin(self, execution, caller):
        row = self.db.execute("SELECT origin FROM search_sessions WHERE binding=? AND execution=? AND caller=?",
                              (self.binding,execution,caller)).fetchone()
        return json.loads(row[0]) if row else None

    def receipt(self, execution, caller, step):
        row = self.db.execute("SELECT receipt FROM search_deliveries WHERE binding=? AND execution=? AND caller=? AND step=?",
                              (self.binding,execution,caller,step)).fetchone()
        return json.loads(row[0]) if row else None

    async def on_result(self, result, caller):
        item = result.get("search_result")
        if not isinstance(item, dict) or item.get("search_outcome") is None:
            return result
        execution, step = result.get("execution_ref"), item.get("step_ref")
        if not wire_id(step) or not wire_id(execution) or item.get("execution_ref") != execution:
            raise JetMaxError("search_identity_mismatch")
        if item["search_outcome"] in ("found", "ambiguous", "incomplete"):
            if self._origin(execution, caller):
                key = (self.binding, execution, caller, step)
                summary = dict(state="summary_received", result=item)
                with self.db:
                    self.db.execute("INSERT OR IGNORE INTO search_deliveries VALUES(?,?,?,?,?)",
                                    (*key,canonical(summary).decode()))
                await self.acknowledge(key)
            return result
        if item["search_outcome"] != "not_found":
            raise JetMaxError("invalid_search_outcome")
        origin = self._origin(execution, caller)
        if not origin:
            return dict(result, search_feedback={"state":"failed", "reason":"submitting_session_unavailable"})
        key = (self.binding,execution,caller,step)
        receipt = {"state":"sending", "reason":None, "asset_sha256":[]}
        with self.db:
            inserted = self.db.execute("INSERT OR IGNORE INTO search_deliveries VALUES(?,?,?,?,?)",
                                       (*key, json.dumps(receipt))).rowcount
        if not inserted:
            await self.acknowledge(key)
            return dict(result, search_feedback=self.receipt(execution,caller,step))
        try:
            parts = [{"type":"text", "text":canonical(item).decode()}]
            provider = self.host.get_provider_by_id(origin["provider_id"])
            if provider is None:
                raise JetMaxError("session_model_unavailable")
            modalities = provider.provider_config.get("modalities")
            if modalities and (not isinstance(modalities, list) or "image" not in modalities):
                raise JetMaxError("session_model_no_image")
            parts.extend(await self._images(item, caller))
            turn = active_tool_turn.get()
            current = tool_origin.get() or {}
            runner = original_runner(origin["umo"], turn["context"]) if turn else None
            if (runner is not None and runner.provider.provider_config.get("id") == origin["provider_id"]
                    and all(current.get(k) == origin[k] for k in ("umo", "cid", "provider_id", "model"))):
                guard = runner.provider if isinstance(runner.provider, EvidenceTurn) else EvidenceTurn(runner, self, origin["model"])
                guard.attach(key, parts)
                turn["pending"].append(key)
                receipt.update(state="attached", history_state="awaiting_host_response")
            else:
                reply, history_state = await self._send(origin, parts, provider)
                receipt.update(state="delivered", reply=reply, history_state=history_state)
            receipt["asset_sha256"] = [v["asset_sha256"] for v in item["views"]]
        except asyncio.CancelledError:
            receipt.update(state="failed", reason="delivery_interrupted")
            raise
        except JetMaxError as exc:
            receipt.update(state="failed", reason=exc.code)
        except Exception:
            receipt.update(state="failed", reason="session_model_request_failed")
        finally:
            with self.db:
                self.db.execute("UPDATE search_deliveries SET receipt=? WHERE binding=? AND execution=? AND caller=? AND step=?",
                                (canonical(receipt).decode(), *key))
        await self.acknowledge(key)
        return dict(result, search_feedback=self.receipt(execution,caller,step))

    async def _images(self, result, caller):
        views = result.get("views")
        if (not isinstance(views,list) or not 1 <= len(views) <= MAX_VIEWS or result.get("target_ref") is not None
                or not all(isinstance(v,dict) for v in views)):
            raise JetMaxError("invalid_search_summary")
        names = [v.get("viewpoint_id") for v in views]
        if (not all(wire_id(n) for n in names) or names[0] != "current" or len(set(names)) != len(names)
                or names != result.get("required_viewpoints") or names != result.get("completed_viewpoints")):
            raise JetMaxError("incomplete_search_views")
        total = len(canonical(result))
        labels = []
        for i, view in enumerate(views):
            size = view.get("size_bytes")
            if (type(size) is not int or size <= 0 or not wire_id(view.get("viewpoint_id"))
                    or view.get("mime_type") != "image/jpeg" or not isinstance(view.get("asset_sha256"),str)
                    or not re.fullmatch("[0-9a-f]{64}",view["asset_sha256"])):
                raise JetMaxError("invalid_search_asset")
            label = canonical(dict(scan_order=i+1, **view)).decode()
            labels.append(label)
            total += 4 * ((size + 2) // 3) + len(label.encode()) + len("data:image/jpeg;base64,")
        if total > self.budget:
            raise JetMaxError("search_images_over_budget")
        parts = []
        for view, label in zip(views,labels):
            url = await self.client.read_asset(result["execution_ref"], result["step_ref"], view["viewpoint_id"], view["asset_sha256"],
                                               caller_ref=caller, max_total=view["size_bytes"])
            header, _, encoded = url.partition(",")
            try:
                raw = base64.b64decode(encoded, validate=True)
            except ValueError as exc:
                raise JetMaxError("invalid_search_asset") from exc
            if (header != "data:image/jpeg;base64" or len(raw) != view["size_bytes"]
                    or not raw.startswith(b"\xff\xd8") or hashlib.sha256(raw).hexdigest() != view["asset_sha256"]):
                raise JetMaxError("search_asset_mismatch")
            parts.extend([{"type":"text","text":label},{"type":"image_url","image_url":{"url":url}}])
        return parts

    async def _send(self, origin, parts, provider):
        # Fetch the captured conversation by ID. Do not re-resolve a possibly switched chat/provider.
        conversation = await self.host.conversation_manager.get_conversation(
            origin["umo"], origin["cid"], create_if_not_exists=False)
        if conversation is None or conversation.cid != origin["cid"] or conversation.user_id != origin["umo"]:
            raise JetMaxError("submitting_session_unavailable")
        history = json.loads(conversation.history) if isinstance(conversation.history,str) else conversation.history
        contexts = list(history or [])
        # The initiating turn may still be active and absent from persisted history.
        prompt = {"role":"user","content":origin.get("prompt")}
        if origin.get("prompt") and prompt not in contexts[-2:]:
            contexts.append(prompt)
        contexts.append({"role":"user","content":parts})
        reply = await evidence_request(provider, [parts], model=origin["model"], contexts=contexts,
                                       session_id=origin["umo"], system_prompt=origin.get("system_prompt") or None)
        if not reply or not isinstance(reply.completion_text, str) or not reply.completion_text:
            raise JetMaxError("empty_model_response")
        answer = reply.completion_text
        # Keep the retrieval references and interpretation in this conversation. The pixels remain in EX.
        try:
            await self.host.conversation_manager.add_message_pair(origin["cid"],
                {"role":"user","content":parts[0]["text"]}, {"role":"assistant","content":answer})
        except Exception:
            return answer[:4096], "history_write_failed"
        return answer[:4096], "saved"
