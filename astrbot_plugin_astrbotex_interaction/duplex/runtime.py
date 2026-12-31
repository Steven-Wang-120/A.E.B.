"""Disabled by default. One active session per deployment."""
from . import doubao  # register the built-in adapter
from .host import Host
from .notifications import DeliveryWindow
from .provider import create
from .session import Session
from .tasks import Tasks
from .transport import Listener


async def start(plugin):
    config = plugin.plugin_config
    notices = DeliveryWindow() if config.get("duplex_task_notifications", True) is True else None

    def factory(send):
        tasks = Tasks(plugin, send) if config.get("duplex_tasks") is True else None
        return Session(create(config), Host(plugin, send, tasks), send,
                       notices=notices if tasks else None,
                       wake_words=config.get("duplex_wake_words", ""))

    listener = Listener(factory)
    host = config.get("duplex_bind_host", "127.0.0.1")
    port = int(config.get("duplex_port", 8775))
    await listener.start(f"tcp://{host}:{port}")
    return listener
