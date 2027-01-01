"""AstrBot plugin-page management. No device access and no EX task authority."""
import asyncio
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import tempfile
from time import monotonic

from ..upper_api import UpperApiError
from . import doubao  # register built-in provider even when listening is disabled
from .monitor import Monitor
from .provider import create, providers
from .turns import TurnPolicy

_SCHEMA = json.loads((Path(__file__).parents[1] / "_conf_schema.json").read_text(encoding="utf8"))
DEFAULTS = {k: v["default"] for k, v in _SCHEMA.items() if k.startswith("duplex_")}
KEY = "duplex_api_key"
DEFAULTS[KEY] = ""
LISTENER = ("duplex_enabled", "duplex_bind_host", "duplex_port")


def invalid(message):
    raise UpperApiError("invalid_request", message)


def validate(config):
    for name, default in DEFAULTS.items():
        value = config[name]
        if type(default) is float:
            if (type(value) not in (float, int) or not (value == -1 or 0 <= value <= 1e6)
                    or not math.isfinite(value)):
                invalid("单价应留空或为 0 到 1000000 之间的数值")
        elif type(value) is not type(default):
            invalid("双工设置类型有误")
        if isinstance(value, str) and (len(value) > (2048 if name == KEY else 256)
                                       or not value.isprintable()):
            invalid("设置过长或包含控制字符")
    if config[KEY] and (not config[KEY].isascii() or any(c.isspace() for c in config[KEY])):
        invalid("请检查 API Key 格式")
    if config["duplex_provider"] not in providers():
        invalid("该双工提供商尚未注册")
    if not all(config[k].strip() for k in ("duplex_voice", "duplex_model")):
        invalid("请填写模型和音色")
    if (not re.fullmatch(r"[a-zA-Z0-9_-]+(?:[.][a-zA-Z0-9_-]+)*", config["duplex_bind_host"])
            or not 1 <= config["duplex_port"] <= 65535):
        invalid("请检查监听地址及端口")
    if not 0 <= config["duplex_pause_ms"] <= 1600 or not 500 <= config["duplex_notice_quiet_ms"] <= 10000:
        invalid("请检查插话和通知的等待时间")
    if config["duplex_billing_unit"] not in ("minute", "million"):
        invalid("估算单位无效")
    disabled = config["duplex_disabled_readers"]
    if len(disabled) > 256 or any(not isinstance(k, str) or not re.fullmatch("read_[a-z0-9_]{1,40}", k)
                                  for k in disabled):
        invalid("只读工具列表无效")
    try:
        TurnPolicy(config["duplex_wake_words"])
    except ValueError:
        invalid("称呼不能为空分隔符")


class Management:
    def __init__(self, plugin):
        self.plugin = plugin
        self.monitor = Monitor()
        self.secret = os.urandom(32)
        self.testing = False
        self.next_test = 0
        self.initial = {k: (plugin.plugin_config or {}).get(k, DEFAULTS[k]) for k in LISTENER}

    @property
    def _key_file(self):
        return self.plugin.upper_data_root() / ".duplex-credential"

    def credential(self):
        try:
            return self._key_file.read_text(encoding="utf8").strip()
        except FileNotFoundError:
            return ""

    def _write_key(self, value):
        path = self._key_file
        if not value:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf8") as fp:
                fp.write(value)
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)

    def _config(self):
        config = self.plugin.plugin_config or {}
        return {k: self.credential() if k == KEY else config.get(k, v) for k, v in DEFAULTS.items()}

    def _revision(self, config):
        body = json.dumps(config, sort_keys=True).encode()
        return hmac.new(self.secret, body, hashlib.sha256).hexdigest()

    def _personas(self):
        manager = getattr(self.plugin.context, "persona_manager", None)
        entries = getattr(manager, "personas_v3", None) or []
        return sorted({p["name"] for p in entries if isinstance(p, dict) and p.get("name")})

    def read(self):
        config = self._config()
        listener = self.plugin.duplex
        running = bool(listener and listener.reader and not listener.reader.done())
        state = "listening" if running else "failed" if self.initial["duplex_enabled"] else "disabled"
        credential = "config" if config[KEY] else "env" if os.getenv("DOUBAO_DUPLEX_API_KEY") else "missing"
        return dict(settings={k: v for k, v in config.items() if k != KEY},
                    revision=self._revision(config), credential=credential,
                    providers=providers(), personas=self._personas(), readers=sorted(self.plugin.duplex_readers),
                    reload_required=any(config[k] != self.initial[k] for k in LISTENER),
                    runtime=dict(**self.monitor.status(), listener=state,
                                 endpoint=listener.endpoint if running else "",
                                 server_key=bool(os.getenv("AEB_DUPLEX_SECRET")),
                                 peer_key=bool(os.getenv("ASTREX_DUPLEX_PUBLIC"))))

    def draft(self, payload):
        current = self._config()
        if payload.get("revision") != self._revision(current):
            raise UpperApiError("revision_conflict", "双工设置已更新，请刷新后重试")
        patch = payload.get("settings")
        if (not isinstance(patch, dict) or set(patch) - set(DEFAULTS)
                or set(payload) - {"settings", "revision"}):
            invalid("双工设置包含未知字段")
        config = {**current, **patch}
        validate(config)
        persona = config["duplex_persona"]
        if persona and persona != current["duplex_persona"] and persona not in self._personas():
            invalid("所选人格已不可用，请刷新")
        return config

    def save(self, payload):
        config = self.draft(payload)
        if self.monitor.phase in ("connecting", "connected") or self.testing:
            invalid("请先停止 EX 对话或等待测试结束")
        store = self.plugin.plugin_config
        current = self._config()
        patch = {k: v for k, v in config.items() if current[k] != v}
        key_changed = KEY in patch
        patch.pop(KEY, None)
        if patch or key_changed:
            before = dict(store)
            key_written = False
            try:
                if key_changed:
                    self._write_key(config[KEY])
                    key_written = True
                if patch:
                    store.update(patch)
                    store.save_config()
            except Exception:
                for k in patch:
                    if k in before:
                        store[k] = before[k]
                    else:
                        store.pop(k, None)
                if key_written:
                    self._write_key(current[KEY])
                raise UpperApiError("internal_error", "保存失败，原配置已保留") from None
            if key_changed or current["duplex_debug_text"] and not config["duplex_debug_text"]:
                self.monitor.events.clear()
        return self.read()

    async def probe(self, config=None):
        # Only an explicit AstrBot page action may open this empty cloud session.
        if self.testing or self.monitor.phase in ("connecting", "connected"):
            return {"result": "busy"}
        if monotonic() < self.next_test:
            return {"result": "cooldown"}
        config = self._config() if config is None else config
        if config["duplex_provider"] == "doubao" and not (config[KEY] or os.getenv("DOUBAO_DUPLEX_API_KEY")):
            return {"result": "missing_key"}
        self.testing = True
        self.next_test = monotonic() + 5
        provider = None
        start = monotonic()
        try:
            provider = create(config)
            await asyncio.wait_for(provider.open("连接测试，请保持静默。", []), 8)
            return {"result": "ok", "latency_ms": round((monotonic() - start) * 1000)}
        except (asyncio.TimeoutError, TimeoutError):
            return {"result": "timeout"}
        except Exception as exc:
            code = getattr(getattr(exc, "response", None), "status_code", None)
            return {"result": "auth" if code in (401, 403) else "rejected"}
        finally:
            try:
                if provider is not None:
                    await asyncio.wait_for(provider.close(), 2)
            except Exception:
                pass
            finally:
                self.testing = False
