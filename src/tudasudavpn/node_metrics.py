"""Bounded host telemetry, without credentials or per-user traffic."""

import re
import shutil
import time
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

Counter = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
BasisPoints = Annotated[int, Field(strict=True, ge=0, le=10000)]


class NodeMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    sync_ok: bool
    cpu_basis_points: BasisPoints | None = None
    ram_total: Counter | None = None
    ram_available: Counter | None = None
    disk_total: Counter | None = None
    disk_free: Counter | None = None
    rx_bytes: Counter | None = None
    tx_bytes: Counter | None = None
    rx_bytes_per_second: Counter | None = None
    tx_bytes_per_second: Counter | None = None

    @model_validator(mode="after")
    def consistent(self):
        for total, remaining in (
            (self.ram_total, self.ram_available), (self.disk_total, self.disk_free),
        ):
            if (total is None) != (remaining is None):
                raise ValueError("Incomplete resource measurement")
            if total is not None and (total <= 0 or remaining > total):
                raise ValueError("Invalid resource measurement")
        if (self.rx_bytes is None) != (self.tx_bytes is None):
            raise ValueError("Incomplete interface measurement")
        if (self.rx_bytes_per_second is None) != (self.tx_bytes_per_second is None):
            raise ValueError("Incomplete interface rate")
        if self.rx_bytes_per_second is not None and self.rx_bytes is None:
            raise ValueError("Rate without interface counters")
        return self


def read_cpu(proc: Path) -> tuple[int, ...]:
    line = (proc / "stat").read_text().splitlines()[0].split()
    if line[0] != "cpu" or len(line) < 9:
        raise ValueError("Invalid CPU counters")
    # user/nice already include guest/guest_nice: do not count them twice.
    values = tuple(int(value) for value in line[1:9])
    if any(value < 0 for value in values):
        raise ValueError("Invalid CPU counters")
    return values


def read_memory(proc: Path) -> tuple[int, int]:
    values = {}
    for line in (proc / "meminfo").read_text().splitlines():
        key, _, raw = line.partition(":")
        if key in {"MemTotal", "MemAvailable"}:
            amount, unit = raw.split()
            if unit != "kB":
                raise ValueError("Invalid memory unit")
            values[key] = int(amount) * 1024
    total, available = values["MemTotal"], values["MemAvailable"]
    if not 0 <= available <= total <= 2**63 - 1 or not total:
        raise ValueError("Invalid memory counters")
    return total, available


def read_network(proc: Path, interface: str) -> tuple[int, int]:
    for line in (proc / "net/dev").read_text().splitlines()[2:]:
        name, _, raw = line.partition(":")
        if name.strip() == interface:
            counters = raw.split()
            rx, tx = int(counters[0]), int(counters[8])
            if not all(0 <= value <= 2**63 - 1 for value in (rx, tx)):
                raise ValueError("Invalid network counters")
            return rx, tx
    raise ValueError("Configured network interface not found")


class MetricsCollector:
    def __init__(
        self, disk_path: Path, interface: str | None = None, *, proc: Path = Path("/proc"),
    ):
        if interface and not re.fullmatch(r"[A-Za-z0-9_.-]{1,15}", interface):
            raise ValueError("Invalid metrics interface")
        if interface == "lo":
            raise ValueError("Loopback is not a traffic interface")
        self.disk_path = disk_path
        self.interface = interface
        self.proc = proc
        self.previous_cpu: tuple[int, ...] | None = None
        self.previous_network: tuple[float, int, int] | None = None

    def sample(self, sync_ok: bool, *, now: float | None = None) -> NodeMetrics:
        now = time.monotonic() if now is None else now
        fields = {}
        try:
            current = read_cpu(self.proc)
            previous = self.previous_cpu
            self.previous_cpu = current
            if previous is not None:
                delta = tuple(a - b for a, b in zip(current, previous, strict=True))
                total = sum(delta)
                if total > 0 and min(delta) >= 0:
                    busy = total - delta[3] - delta[4]
                    fields["cpu_basis_points"] = busy * 10000 // total
        except (OSError, ValueError, IndexError):
            self.previous_cpu = None
        try:
            fields["ram_total"], fields["ram_available"] = read_memory(self.proc)
        except (OSError, ValueError, KeyError):
            pass
        try:
            usage = shutil.disk_usage(self.disk_path)
            if 0 <= usage.free <= usage.total <= 2**63 - 1 and usage.total > 0:
                fields["disk_total"], fields["disk_free"] = usage.total, usage.free
        except OSError:
            pass
        if self.interface:
            try:
                rx, tx = read_network(self.proc, self.interface)
                fields.update(rx_bytes=rx, tx_bytes=tx)
                previous = self.previous_network
                self.previous_network = (now, rx, tx)
                if previous is not None:
                    elapsed, drx, dtx = now - previous[0], rx - previous[1], tx - previous[2]
                    if elapsed >= 0.1 and min(drx, dtx) >= 0:
                        rx_rate, tx_rate = int(drx / elapsed), int(dtx / elapsed)
                        if max(rx_rate, tx_rate) <= 2**63 - 1:
                            fields.update(
                                rx_bytes_per_second=rx_rate, tx_bytes_per_second=tx_rate,
                            )
            except (OSError, ValueError, IndexError, OverflowError):
                self.previous_network = None
        return NodeMetrics(sync_ok=sync_ok, **fields)
