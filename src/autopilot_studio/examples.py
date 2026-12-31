"""Runnable offline examples for the public automation API."""

from math import isqrt

from .api import Studio, parse_number
from .ipc import JsonObject


class Reading:
    def __init__(self, value: str) -> None:
        self.percent = parse_number(value, "ru-RU").value

    def summary(self) -> JsonObject:
        return {"percentage": str(self.percent * 100), "rounded": isqrt(50)}


def basics() -> JsonObject:
    return Reading("25%").summary()


def window(title: str, *, pid: int | None = None) -> JsonObject:
    with Studio() as studio:
        target = studio.select_window(title, pid=pid)
        frame = studio.capture(window=target, client_only=True)
        descriptor = studio.frames.describe(studio.owner, frame)
        return {"title": title, "width": descriptor.width, "height": descriptor.height}


if __name__ == "__main__":
    import sys

    from .cli import main

    raise SystemExit(main(["example", *sys.argv[1:]]))
