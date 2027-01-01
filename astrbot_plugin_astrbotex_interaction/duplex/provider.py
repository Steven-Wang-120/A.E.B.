"""Real-time providers exchange events, independent of the AstrBot chat provider."""
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Event:
    kind: str
    value: object = None
    response: str = ""


class DuplexProvider(Protocol):
    async def open(self, instructions: str, tools: list): ...
    async def audio(self, pcm: bytes): ...
    async def cancel(self): ...
    async def results(self, items: list): ...
    async def next(self) -> Event: ...
    async def close(self): ...


_factories = {}


def register(name, factory):
    if name in _factories or not callable(factory):
        raise ValueError("invalid or duplicate duplex provider")
    _factories[name] = factory


def providers():
    return sorted(_factories)


def create(config) -> DuplexProvider:
    name = config.get("duplex_provider", "doubao")
    if name not in _factories:
        raise ValueError("unknown duplex provider")
    return _factories[name](config)
