"""Only public chat text crosses from an AstrBot conversation into an upper turn."""
import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass


def recent_text(history, limit=24, budget=8000):
    selected = []
    for item in reversed(history):
        if not isinstance(item, dict) or item.get("role") not in {"user", "assistant"}:
            continue
        if item.get("tool_calls") or item.get("tool_call_id"):
            continue
        body = item.get("content")
        if isinstance(body, list):
            body = "\n".join(p["text"] for p in body if isinstance(p, dict)
                             and p.get("type") == "text" and isinstance(p.get("text"), str))
        if not isinstance(body, str) or not body.strip():
            continue
        if len(selected) >= limit or budget <= 0:
            break
        text = body[:budget]
        selected.append((item["role"], text))
        budget -= len(text)
    return tuple(reversed(selected))


@dataclass
class PublicTurn:
    manager: object
    origin: str
    cid: str | None
    messages: tuple
    original: str | None = None

    async def append(self, user, sent):
        if self.manager is None:
            return
        mgr, origin, cid = self.manager, self.origin, self.cid
        if await mgr.get_curr_conversation_id(origin) != cid:
            return  # /new, /reset or a conversation switch while the model ran.
        entries = [{"role": "user", "content": user}]
        entries.extend({"role": "assistant", "content": body} for body in sent)
        if not cid:
            self.cid = await mgr.new_conversation(origin, content=entries)
            return
        conv = await mgr.get_conversation(origin, cid)
        if conv and conv.user_id == origin and conv.history == self.original:
            await mgr.update_conversation(origin, cid, history=json.loads(conv.history) + entries)


    async def append_reply(self, text):
        if self.manager is None:
            return
        from astrbot.core.utils.session_lock import session_lock_manager
        async with session_lock_manager.acquire_lock(self.origin):
            mgr, origin, cid = self.manager, self.origin, self.cid
            if not cid or await mgr.get_curr_conversation_id(origin) != cid:
                return
            conv = await mgr.get_conversation(origin, cid)
            if conv and conv.user_id == origin:
                await mgr.update_conversation(origin, cid,
                    history=json.loads(conv.history)+[{"role":"assistant","content":text}])


@asynccontextmanager
async def public_turn(context, event, peer=None):
    mgr = getattr(context, "conversation_manager", None)
    origin = str(event.unified_msg_origin)
    if peer is not None:
        # Two EX text clients may both call their session "astrbotex_default".
        origin += ":peer:" + hashlib.sha256(peer).hexdigest()[:24]
    if mgr is None:
        yield PublicTurn(None, origin, None, ())
        return
    from astrbot.core.utils.session_lock import session_lock_manager
    async with session_lock_manager.acquire_lock(origin):
        cid = await mgr.get_curr_conversation_id(origin)
        conv = await mgr.get_conversation(origin, cid) if cid else None
        if cid and (conv is None or conv.user_id != origin):
            raise ValueError("selected conversation is unavailable")
        config = context.get_config(event.unified_msg_origin)
        turns = config.get("provider_settings", {}).get("max_context_length", -1)
        limit = min(24, 2 * turns) if type(turns) is int and turns >= 0 else 24
        messages = recent_text(json.loads(conv.history), limit) if conv else ()
        yield PublicTurn(mgr, origin, cid, messages, conv.history if conv else None)
