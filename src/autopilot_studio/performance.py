"""Resource policies shared by the Windows dispatcher and its clients."""

from dataclasses import asdict, dataclass, fields, replace
from typing import Any, cast

from .ipc import JsonObject

MIB = 1024 * 1024
LIMITS = {
    "fps": (1, 120),
    "cache_mib": (16, 1024),
    "owner_mib": (4, 256),
    "runs": (1, 32),
    "workers": (1, 16),
    "monitor_ms": (500, 10000),
    "cpu_percent": (0, 100),
    "ram_mib": (0, 32768),
    "ocr_threads": (0, 16),
}


@dataclass(frozen=True, slots=True)
class ResourceLimits:
    fps: int = 30
    cache_mib: int = 256
    owner_mib: int = 64
    runs: int = 32
    workers: int = 8
    monitor_ms: int = 1000
    cpu_percent: int = 0
    ram_mib: int = 0
    ocr_threads: int = 0
    gpu: bool = True

    def __post_init__(self) -> None:
        for key, (minimum, maximum) in LIMITS.items():
            value = getattr(self, key)
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"Invalid resource limit: {key}")
        if type(self.gpu) is not bool or self.owner_mib > self.cache_mib:
            raise ValueError("Invalid GPU selection or frame cache limits")

    def wire(self) -> JsonObject:
        return asdict(self)


PROFILES = {
    "eco": ResourceLimits(
        fps=12,
        cache_mib=64,
        owner_mib=24,
        runs=3,
        workers=2,
        monitor_ms=2500,
        ocr_threads=1,
        gpu=False,
    ),
    "balanced": ResourceLimits(),
    "maximum": ResourceLimits(
        fps=60, cache_mib=512, owner_mib=128, workers=12, monitor_ms=750, ocr_threads=4
    ),
}


def adaptive_profile(cores: int | None, available: int | None, gpu: bool | None) -> ResourceLimits:
    base = (
        PROFILES["eco"]
        if (cores is None or cores <= 4 or available is None or available < 3 * 1024 * MIB)
        else PROFILES["balanced"]
    )
    return replace(base, gpu=gpu is True and base.gpu)


def resource_limits(base: ResourceLimits, overrides: JsonObject) -> ResourceLimits:
    if set(overrides).difference(field.name for field in fields(base)):
        raise ValueError("Unknown resource limit")
    return replace(base, **cast(Any, overrides))
