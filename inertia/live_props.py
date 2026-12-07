import re
from dataclasses import dataclass
from typing import Literal, TypedDict


class ChannelMetadata(TypedDict):
    name: str
    type: Literal["public", "private"]


class ListenerMetadata(TypedDict):
    channel: ChannelMetadata
    events: list[str]


class _LivePropMetadata(TypedDict):
    listeners: list[ListenerMetadata]


class LivePropMetadata(_LivePropMetadata, total=False):
    throttle: int


@dataclass(frozen=True)
class LiveChannel:
    name: str
    type: Literal["public", "private"] = "private"

    def __post_init__(self) -> None:
        if self.type not in ("public", "private"):
            raise ValueError("Live channel type must be public or private")
        if not isinstance(self.name, str) or not re.fullmatch(
            r"[A-Za-z0-9_.-]{1,83}", self.name
        ):
            raise ValueError("Invalid live channel name")

    @property
    def group_name(self) -> str:
        return f"inertia.{self.type}.{self.name}"


@dataclass(frozen=True, init=False)
class LiveListener:
    channel: LiveChannel
    events: tuple[str, ...]

    def __init__(self, channel: LiveChannel, *events: str) -> None:
        if not events or any(
            not isinstance(event, str) or not event for event in events
        ):
            raise ValueError(
                "A live listener requires at least one non-empty event name"
            )
        object.__setattr__(self, "channel", channel)
        object.__setattr__(self, "events", events)


def live_metadata(
    listeners: tuple[LiveListener, ...],
    throttle: int | None,
    previous: LivePropMetadata | None,
) -> LivePropMetadata:
    if not listeners:
        raise ValueError("A live prop requires at least one listener")
    if throttle is not None and (type(throttle) is not int or throttle < 0):
        raise ValueError(
            "Live prop throttle must be a non-negative integer in milliseconds"
        )
    metadata: LivePropMetadata = {
        "listeners": previous["listeners"].copy() if previous else []
    }
    for listener in listeners:
        metadata["listeners"].append(
            {
                "channel": {
                    "name": listener.channel.name,
                    "type": listener.channel.type,
                },
                "events": list(listener.events),
            }
        )
    if throttle is None and previous:
        throttle = previous.get("throttle")
    if throttle is not None:
        metadata["throttle"] = throttle
    return metadata
