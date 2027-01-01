"""Operator API and telemetry with a local cloud stub only."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from websockets.asyncio.server import serve

from astrbot_plugin_astrbotex_interaction.duplex import doubao
from astrbot_plugin_astrbotex_interaction.duplex.management import Management
from astrbot_plugin_astrbotex_interaction.duplex.host import Host
from astrbot_plugin_astrbotex_interaction.duplex.monitor import Monitor
from astrbot_plugin_astrbotex_interaction.upper_api import UpperApi, UpperApiDependencies, UpperApiError


@pytest.fixture
def admin(tmp_path, monkeypatch):
    monkeypatch.delenv("DOUBAO_DUPLEX_API_KEY", raising=False)

    class Config(dict):
        save_config = Mock()

    ctx = SimpleNamespace(persona_manager=SimpleNamespace(personas_v3=[{"name": "demo"}]))
    plugin = SimpleNamespace(plugin_config=Config(), context=ctx, duplex=None,
                             upper_data_root=lambda: tmp_path, duplex_readers={})
    return Management(plugin)


def save(admin, **patch):
    return admin.save({"revision": admin.read()["revision"], "settings": patch})


def test_private_key_revision_rollback_and_clear(admin, monkeypatch):
    monkeypatch.setenv("DOUBAO_DUPLEX_API_KEY", "environment-test")
    first = admin.read()
    assert first["credential"] == "env"
    after = save(admin, duplex_api_key="private-test", duplex_port=8910)
    assert after["credential"] == "config" and after["reload_required"]
    assert "private-test" not in json.dumps(after) and "duplex_api_key" not in admin.plugin.plugin_config
    assert Management(admin.plugin).credential() == "private-test"
    with pytest.raises(UpperApiError, match="已更新"):
        admin.save({"revision": first["revision"], "settings": {}})
    admin.plugin.plugin_config.save_config.side_effect = OSError()
    with pytest.raises(UpperApiError):
        save(admin, duplex_port=1234, duplex_api_key="not-written")
    assert admin.read() == after and admin.credential() == "private-test"
    assert save(admin, duplex_api_key="")["credential"] == "env"
    assert not admin._key_file.exists()


@pytest.mark.parametrize("patch", [{"duplex_port": True}, {"duplex_port": 0}, {"duplex_model": ""},
    {"duplex_bind_host": "tcp://invalid"}, {"duplex_notice_quiet_ms": 20}, {"duplex_pause_ms": 5000},
    {"duplex_output_rate": float("nan")}, {"duplex_input_rate": -2}, {"duplex_provider": "missing"},
    {"duplex_api_key": "bad\\n key"}, {"duplex_persona": "other"}, {"duplex_disabled_readers": ["task"]},
    {"control_port": 8888}, {"duplex_wake_words": ",,"}])
def test_invalid_settings_never_written(admin, patch):
    with pytest.raises(UpperApiError):
        save(admin, **patch)
    admin.plugin.plugin_config.save_config.assert_not_called()


def test_model_probe_explicit_no_audio_history_tools_or_save(admin, monkeypatch):
    received = []

    async def cloud(ws):
        assert ws.request.headers["X-Api-Key"] == "draft-key"
        first = json.loads(await ws.recv())
        assert first["session"]["tools"] == []
        received.append(first["type"])
        await ws.send('{"type":"session.created"}')
        received.append(json.loads(await ws.recv())["type"])

    async def run():
        responder = SimpleNamespace(ok=lambda payload, **kwargs: payload)
        request = SimpleNamespace(json=AsyncMock(return_value={"revision": admin.read()["revision"],
                                              "settings": {"duplex_api_key": "draft-key"}}))
        api = UpperApi(UpperApiDependencies(duplex=admin), responder=responder, request_proxy=request)
        async with serve(cloud, "127.0.0.1", 0) as server:
            monkeypatch.setattr(doubao, "URL", f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}")
            for _ in range(8):
                assert (await api.get_duplex())["credential"] == "missing"
            assert not received
            assert (await api.test_duplex())["result"] == "ok"
            assert (await api.test_duplex())["result"] == "cooldown"
            assert not admin.credential()
            admin.monitor.begin({})
            assert (await api.test_duplex())["result"] == "busy"
            with pytest.raises(UpperApiError):
                save(admin, duplex_tasks=True)
            admin.monitor.end("done")
            result = await api.save_duplex()
            assert "draft-key" not in json.dumps(result) and result["credential"] == "config"
    asyncio.run(run())
    assert received == ["session.create", "session.close"]


@pytest.mark.parametrize("timeout", [asyncio.TimeoutError, TimeoutError])
def test_probe_timeout_releases_session(admin, monkeypatch, timeout):
    monkeypatch.setenv("DOUBAO_DUPLEX_API_KEY", "offline-test")
    provider = AsyncMock()
    provider.open.side_effect = timeout()
    monkeypatch.setattr("astrbot_plugin_astrbotex_interaction.duplex.management.create",
                        Mock(return_value=provider))
    assert asyncio.run(admin.probe()) == {"result": "timeout"}
    provider.close.assert_awaited_once()
    assert not admin.testing
    assert asyncio.run(admin.probe()) == {"result": "cooldown"}
    provider.open.assert_awaited_once()


def test_persona_and_tool_policy(admin):
    plugin = admin.plugin
    plugin.duplex_readers = {"read_block": ("demo", AsyncMock()), "read_ok": ("ok", AsyncMock())}
    manager = plugin.context.persona_manager
    manager.get_persona_v3_by_id = lambda key: {"name": key, "prompt": "selected"}
    save(admin, duplex_persona="demo", duplex_disabled_readers=["read_block"])
    host = Host(plugin, AsyncMock())
    instructions, tools = asyncio.run(host.prepare())
    assert "selected" in instructions and [t["name"] for t in tools] == ["read_ok"]
    async def resolve(*, umo, platform_name):
        assert platform_name == "astrbotex"
        return "rule", {"prompt": "forced"}, "rule", False

    manager.resolve_selected_persona = resolve
    assert "forced" in asyncio.run(host.prepare())[0]


def test_expired_proposal_and_disconnect_are_visible_without_payload():
    from astrbot_plugin_astrbotex_interaction.duplex.transport import Listener

    async def run():
        monitor = Monitor()
        monitor.begin({})
        monitor.tool("robot_task", {"status": "confirmation_expired", "text": "private"})
        assert "确认已超时，未提交操作" in monitor.events[0]["detail"]
        session = SimpleNamespace(start=AsyncMock(side_effect=asyncio.TimeoutError("private")),
                                  close=AsyncMock())
        listener = Listener(lambda send: session, monitor)
        listener._send = AsyncMock(side_effect=asyncio.TimeoutError())
        await listener._serve(b"peer", asyncio.Queue())
        assert monitor.phase == "closed" and listener.model == "unknown"
        assert monitor.events[0]["detail"] == "模型会话建立超时"
        assert "private" not in str(monitor.events)
        session.close.assert_awaited_once()

    asyncio.run(run())


def test_usage_snapshots_cost_redaction_and_lifetime():
    m = Monitor()
    m.begin({"duplex_input_rate": 1, "duplex_output_rate": 2, "duplex_api_key": "private"})
    m.input_ms = 60000
    m.sent("transcript", (), {"role": "user", "text": "not recorded"})
    m.sent("output", (bytes(48000),), {})
    m.sent("proposal", (), {"token": "never", "operation": "create"})
    assert m.metrics()["cost_cny"] == 1.033333 and m.first_ms is not None
    assert "not recorded" not in str(m.status()) and "never" not in str(m.status())
    m.begin({"duplex_billing_unit": "million", "duplex_input_rate": 10, "duplex_output_rate": 20,
             "duplex_debug_text": True, "duplex_api_key": "private"})
    assert m.metrics()["cost_cny"] is None
    m.usage({"input_tokens": 200}, "one")
    for _ in range(2):
        m.usage({"input_tokens": 100, "output_tokens": 300}, "one")
    m.usage({"input_tokens": 100, "output_tokens": 100}, "two")
    assert m.metrics()["cost_cny"] == .01
    for _ in range(70):
        m.sent("transcript", (), {"role": "assistant", "text": "private hello"})
    assert "private" not in str(m.status()) and "hello" in str(m.status()) and len(m.events) == 64
    m.end("done")
    assert m.phase == "closed"
