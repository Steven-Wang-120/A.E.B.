"""Disabled by default. One active session per deployment."""
from . import doubao  # register the built-in adapter
from .host import Host
from .notifications import DeliveryWindow
from .monitor import Monitor
from .provider import create
from .session import Session
from .tasks import Tasks
from .transport import Listener


async def start(plugin):
    config = plugin.plugin_config
    notices = DeliveryWindow()
    management = getattr(plugin, "duplex_management", None)
    monitor = management.monitor if management else Monitor()

    def factory(send):
        if config.get("duplex_enabled", True) is not True or (management and management.testing):
            raise ConnectionError("listener unavailable")
        tasks = Tasks(plugin, send) if config.get("duplex_tasks") is True else None
        provider_config = dict(config)
        if management:
            provider_config["duplex_api_key"] = management.credential()
        monitor.begin(provider_config)
        provider = create(provider_config)
        if hasattr(provider, "on_usage"):
            provider.on_usage = monitor.usage
        session = Session(provider, Host(plugin, send, tasks), send,
                          notices=notices if tasks and config.get("duplex_task_notifications", True) else None,
                          pause=config.get("duplex_pause_ms", 520) / 1000,
                          wake_words=config.get("duplex_wake_words", ""))
        session.monitor = monitor
        return session

    listener = Listener(factory, monitor)
    host = config.get("duplex_bind_host", "127.0.0.1")
    port = int(config.get("duplex_port", 8775))
    await listener.start(f"tcp://{host}:{port}")
    return listener
