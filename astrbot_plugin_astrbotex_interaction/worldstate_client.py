"""Read a selected perception view over the caller's existing trusted control route."""
import hashlib

METHOD = "upper.worldstate.read"


async def read(control, route, conversation, op, *, view_id=None, ref=None):
    peer = control.resolve_peer(control.peer)
    caps = await control.capabilities(peer)
    if METHOD not in caps.get("methods", ()):
        raise ValueError("worldstate_unsupported")
    identity = dict(robot_id=control.robot_id, ex_session=caps["ex_session"],
                    route_ref=route, conversation=conversation)
    body = dict(identity, op=op)
    if view_id is not None:
        body["view_id"] = view_id
    if op == "image":
        if not isinstance(ref, dict) or not isinstance(ref.get("sha256"), str):
            raise ValueError("invalid_image_ref")
        body["ref"] = ref
    elif op not in ("list", "read"):
        raise ValueError("invalid_read_operation")
    data = bytearray()
    size = None
    while True:
        if op == "image":
            body["offset"] = len(data)
        reply = await control.channel.request(METHOD, body, peer=control.resolve_peer(peer),
                                              timeout_sec=control.request_timeout_sec)
        if any(reply.payload.get(k) != v for k, v in identity.items()):
            raise ValueError("worldstate_route_changed")
        if not reply.payload.get("ok"):
            raise ValueError(str(reply.payload.get("error") or "read_failed")[:160])
        result = reply.payload["result"]
        if op != "image":
            if reply.binary is not None:
                raise ValueError("unexpected_image")
            return result, None
        total = result.get("size")
        if (result.get("ref") != ref or result.get("offset") != len(data)
                or type(total) is not int or not 0 < total <= 2 * 1024 * 1024
                or (size is not None and size != total) or not isinstance(reply.binary, bytes)
                or len(reply.binary) != min(128 * 1024, total - len(data))):
            raise ValueError("invalid_image_chunk")
        size = total
        data.extend(reply.binary)
        if len(data) == total:
            if hashlib.sha256(data).hexdigest() != ref["sha256"]:
                raise ValueError("image_hash_mismatch")
            return {"view_id": view_id, "ref": ref, "size": size}, bytes(data)
