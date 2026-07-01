"""RTX GPU Monitor plugin for the pluggable monitor bar.

Drop-in monitor: expose ``class Monitor`` with ``tick(now: float) -> str | Text``.
Zero edits to core modules required — follows the Monitor contract exactly.
Modeled on ``monitors/proxmox_cluster.py`` (config loading, B1 background
polling, ``_polled_once`` throttle sentinel, degraded-tier rendering).

Config file: ``~/.claude-visualizer/rtx.yaml`` (path injectable for tests).
Install: ``install.sh``'s ``seed_monitors()`` copies this file automatically.

Data pull: the system ``ssh`` binary via ``subprocess`` (NO paramiko / no new
dependency). Runs ``nvidia-smi --query-gpu=... --format=csv,noheader,nounits``
on the remote host and parses the CSV into a :class:`GpuSnapshot`. Any
failure (non-zero exit / timeout / parse error) returns ``None`` — the stale
snapshot is retained, never fabricated.

Background polling (B1 fix — see proxmox_cluster.py docstring for the full
Python-3.11 ``ThreadPoolExecutor`` post-mortem): ``tick()`` is non-blocking —
it submits ``_fetch()`` via ``_submit_fetch()``, which starts a plain daemon
``threading.Thread`` that drives a standalone ``concurrent.futures.Future``.
No ``ThreadPoolExecutor`` is used.
"""

from __future__ import annotations

import concurrent.futures
import logging
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Tuple

import yaml
from rich.text import Text

_LOG = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Default config path — injectable for tests (no live file read in unit tests)
# ---------------------------------------------------------------------------

_DEFAULT_CONFIG_PATH = Path.home() / ".claude-visualizer" / "rtx.yaml"

# ---------------------------------------------------------------------------
# Named constants — no magic numbers (MESSI anti-magic)
# ---------------------------------------------------------------------------

_DEFAULT_SSH_USER = "root"
_DEFAULT_SSH_PORT = 22
_DEFAULT_CONNECT_TIMEOUT_SECONDS = 4.0
_DEFAULT_POLL_INTERVAL_SECONDS = 3.0
_MIN_POLL_INTERVAL_SECONDS = 0.5
_DEFAULT_LABEL = "GPU"
_DEFAULT_NVIDIA_SMI = "nvidia-smi"

# Extra headroom (seconds) added on top of connect_timeout for the hard
# subprocess timeout — covers the remote nvidia-smi call itself.
_SUBPROCESS_TIMEOUT_HEADROOM_SECONDS = 3.0

_NVIDIA_SMI_QUERY_FIELDS = (
    "index,name,utilization.gpu,memory.used,memory.total,"
    "temperature.gpu,power.draw,power.limit"
)

_MIB_PER_GIB = 1024.0

# Colour thresholds
_UTIL_YELLOW_THRESHOLD = 60.0
_UTIL_RED_THRESHOLD = 85.0
_VRAM_YELLOW_THRESHOLD = 75.0
_VRAM_RED_THRESHOLD = 90.0
_TEMP_YELLOW_THRESHOLD = 70.0
_TEMP_RED_THRESHOLD = 83.0

# Bar rendering (util AND VRAM segments) — mirrors zzz_machine_stats.py's
# _STATS_BAR_* constants and render_status_bar's _bar(pct) helper (fixed
# 12-char width, same glyphs).
_BAR_WIDTH = 12
_BAR_FILL = "█"
_BAR_EMPTY = "░"

_EXPECTED_CSV_FIELDS = 8

# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class RtxConfig:
    """Loaded from rtx.yaml."""

    ssh_host: str
    ssh_user: str
    ssh_key: Optional[str]
    ssh_port: int
    connect_timeout_seconds: float
    poll_interval_seconds: float
    label: str
    nvidia_smi: str


@dataclass
class GpuRecord:
    """One GPU's metrics, parsed from a single nvidia-smi CSV row."""

    index: int
    name: str
    util_pct: float
    mem_used_mib: float
    mem_total_mib: float
    temp_c: float
    power_draw_w: float
    power_limit_w: float


@dataclass
class GpuSnapshot:
    """Immutable snapshot of all GPUs on the remote host."""

    gpus: Tuple[GpuRecord, ...]
    fetched_at: float


# ---------------------------------------------------------------------------
# Config loader
# ---------------------------------------------------------------------------


def _load_config(path: Path) -> RtxConfig:
    """Load RtxConfig from a YAML file.

    Raises FileNotFoundError (missing file), yaml.YAMLError (malformed YAML),
    or KeyError/ValueError/TypeError (missing/invalid required fields) — all
    caught by ``Monitor.__init__`` and treated as "no config" (never crash).
    """
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"rtx.yaml must contain a YAML mapping, got {type(raw)!r}")

    ssh_host = raw["ssh_host"]  # required — KeyError if absent
    if not ssh_host:
        raise ValueError("ssh_host must be a non-empty string")

    poll_interval = max(
        _MIN_POLL_INTERVAL_SECONDS,
        float(raw.get("poll_interval_seconds", _DEFAULT_POLL_INTERVAL_SECONDS)),
    )

    return RtxConfig(
        ssh_host=str(ssh_host),
        ssh_user=str(raw.get("ssh_user", _DEFAULT_SSH_USER)),
        ssh_key=raw.get("ssh_key"),
        ssh_port=int(raw.get("ssh_port", _DEFAULT_SSH_PORT)),
        connect_timeout_seconds=float(
            raw.get("connect_timeout_seconds", _DEFAULT_CONNECT_TIMEOUT_SECONDS)
        ),
        poll_interval_seconds=poll_interval,
        label=str(raw.get("label", _DEFAULT_LABEL)),
        nvidia_smi=str(raw.get("nvidia_smi", _DEFAULT_NVIDIA_SMI)),
    )


# ---------------------------------------------------------------------------
# SSH command builder (pure — unit-testable without a network call)
# ---------------------------------------------------------------------------


def _build_ssh_command(cfg: RtxConfig) -> List[str]:
    """Build the argv list for the system ``ssh`` binary.

    ``ssh -o BatchMode=yes -o ConnectTimeout=<t> -o StrictHostKeyChecking=accept-new
    [-i key] -p <port> user@host "<nvidia_smi> --query-gpu=... --format=csv,noheader,nounits"``
    """
    cmd: List[str] = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={int(cfg.connect_timeout_seconds)}",
        "-o",
        "StrictHostKeyChecking=accept-new",
    ]
    if cfg.ssh_key:
        cmd += ["-i", cfg.ssh_key]
    cmd += ["-p", str(cfg.ssh_port)]
    cmd.append(f"{cfg.ssh_user}@{cfg.ssh_host}")
    remote_query = (
        f"{cfg.nvidia_smi} --query-gpu={_NVIDIA_SMI_QUERY_FIELDS} "
        "--format=csv,noheader,nounits"
    )
    cmd.append(remote_query)
    return cmd


# ---------------------------------------------------------------------------
# CSV parser (pure)
# ---------------------------------------------------------------------------


def _parse_csv(text: str) -> Optional[GpuSnapshot]:
    """Parse nvidia-smi CSV (noheader,nounits) into a GpuSnapshot.

    Any malformed row (wrong field count, non-numeric value) invalidates the
    WHOLE result (return None) — a stale snapshot is preferable to a
    partially-fabricated one. Empty input -> None.
    """
    stripped = text.strip()
    if not stripped:
        return None

    records: List[GpuRecord] = []
    for line in stripped.splitlines():
        line = line.strip()
        if not line:
            continue
        fields = [f.strip() for f in line.split(",")]
        if len(fields) != _EXPECTED_CSV_FIELDS:
            return None
        try:
            records.append(
                GpuRecord(
                    index=int(fields[0]),
                    name=fields[1],
                    util_pct=float(fields[2]),
                    mem_used_mib=float(fields[3]),
                    mem_total_mib=float(fields[4]),
                    temp_c=float(fields[5]),
                    power_draw_w=float(fields[6]),
                    power_limit_w=float(fields[7]),
                )
            )
        except (ValueError, TypeError):
            return None

    if not records:
        return None
    return GpuSnapshot(gpus=tuple(records), fetched_at=time.monotonic())


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------


def _util_colour(pct: float) -> str:
    if pct >= _UTIL_RED_THRESHOLD:
        return "red"
    if pct >= _UTIL_YELLOW_THRESHOLD:
        return "yellow"
    return "green"


def _vram_colour(pct: float) -> str:
    if pct >= _VRAM_RED_THRESHOLD:
        return "red"
    if pct >= _VRAM_YELLOW_THRESHOLD:
        return "yellow"
    return "green"


def _temp_colour(temp_c: float) -> str:
    if temp_c >= _TEMP_RED_THRESHOLD:
        return "red"
    if temp_c >= _TEMP_YELLOW_THRESHOLD:
        return "yellow"
    return "green"


def _humanize_age(seconds: float) -> str:
    """Convert an age in seconds to a human-readable string: Ns, Nm, or Nh."""
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h"


def render_rtx_bar(
    snapshot: GpuSnapshot, *, stale: bool = False, label: str = _DEFAULT_LABEL
) -> Text:
    """Render the one-line RTX GPU status bar as a Rich ``Text``.

    Fixed-width numeric fields (anti-jitter, matching ``render_status_bar``):
        <label>[i] <12-char bar> NNN% │ VRAM <12-char bar> NNN%  NN.N/ NN.NG │ NNN°C │ NNN/NNNW

    Both the util AND VRAM segments mirror ``zzz_machine_stats.py``'s
    ``render_status_bar`` / ``_bar(pct)`` helper: a fixed ``_BAR_WIDTH``-char
    ``█``/``░`` bar styled by a colour-threshold helper, followed by a
    right-aligned ``:>3`` percentage (unstyled, matching the machine-stats
    bar's plain percent text). Util reuses ``_util_colour(pct)``; VRAM reuses
    ``_vram_colour(pct)`` — each keeps its own existing threshold values.

    Multiple GPUs are joined with ' │ '. ``stale=True`` dims the whole line.
    """
    out = Text(no_wrap=True, overflow="ellipsis")
    out.append(" ")

    def _gen_bar(pct: float, colour: str) -> None:
        filled = min(_BAR_WIDTH, round(_BAR_WIDTH * pct / 100))
        out.append(
            _BAR_FILL * filled + _BAR_EMPTY * (_BAR_WIDTH - filled),
            style=colour,
        )

    for i, gpu in enumerate(snapshot.gpus):
        if i > 0:
            out.append(" │ ", style="dim")

        out.append(f"{label}[{gpu.index}] ")
        _gen_bar(gpu.util_pct, _util_colour(gpu.util_pct))
        out.append(f" {int(gpu.util_pct):>3}%")
        out.append(" │ ", style="dim")

        used_gib = gpu.mem_used_mib / _MIB_PER_GIB
        total_gib = gpu.mem_total_mib / _MIB_PER_GIB
        mem_pct = (
            (gpu.mem_used_mib / gpu.mem_total_mib * 100.0)
            if gpu.mem_total_mib > 0
            else 0.0
        )
        out.append("VRAM ")
        _gen_bar(mem_pct, _vram_colour(mem_pct))
        out.append(f" {int(mem_pct):>3}%")
        out.append(f"  {used_gib:>5.1f}/{total_gib:>5.1f}G")
        out.append(" │ ", style="dim")

        out.append(f"{gpu.temp_c:>3.0f}°C", style=_temp_colour(gpu.temp_c))
        out.append(" │ ", style="dim")

        out.append(f"{gpu.power_draw_w:>3.0f}/{gpu.power_limit_w:>3.0f}W", style="dim")

    if stale:
        out.stylize("dim")

    return out


# ---------------------------------------------------------------------------
# Monitor class — entry point for MonitorRegistry
# ---------------------------------------------------------------------------


class Monitor:
    """RTX GPU monitor plugin.

    ``tick(now)`` returns a Rich ``Text`` bar line, a connecting/unreachable
    string, or ``""`` when unconfigured — NEVER blocks on network I/O (B1).
    Requires ``~/.claude-visualizer/rtx.yaml`` (path injectable for tests).
    """

    def __init__(self, config_path: Optional[Path] = None) -> None:
        _path = config_path if config_path is not None else _DEFAULT_CONFIG_PATH
        try:
            self._config: Optional[RtxConfig] = _load_config(_path)
        except (FileNotFoundError, ValueError, KeyError, TypeError, yaml.YAMLError):
            self._config = None

        self._snapshot: Optional[GpuSnapshot] = None
        self._last_poll: float = 0.0
        self._polled_once: bool = False
        self._fetch_failed: bool = False
        self._last_success_at: float = 0.0
        self._in_flight: Optional[concurrent.futures.Future[Optional[GpuSnapshot]]] = (
            None
        )

    def _submit_fetch(self) -> "concurrent.futures.Future[Optional[GpuSnapshot]]":
        """Submit ``_fetch()`` to a new daemon thread; return its Future (B1)."""
        fut: concurrent.futures.Future[  # type: ignore[type-arg]
            Optional[GpuSnapshot]
        ] = concurrent.futures.Future()

        def _run() -> None:
            try:
                fut.set_result(self._fetch())
            except Exception as exc:
                fut.set_exception(exc)

        threading.Thread(target=_run, name="rtx-poll", daemon=True).start()
        return fut

    def tick(self, now: float) -> "str | Text":
        """Return the rendered bar line — NEVER blocks on network I/O (B1)."""
        if self._config is None:
            return ""  # no rtx.yaml -> suppress the monitor entirely (no row)

        cfg = self._config

        # --- Collect completed in-flight result (non-blocking) ---------------
        if self._in_flight is not None and self._in_flight.done():
            try:
                fresh = self._in_flight.result()
                if fresh is not None:
                    self._snapshot = fresh
                    self._last_success_at = now
                    self._fetch_failed = False
                else:
                    self._fetch_failed = True
            except Exception:
                self._fetch_failed = True
            self._in_flight = None

        # --- Submit a new fetch if due and none in-flight --------------------
        should_poll = not self._polled_once or (
            now - self._last_poll >= cfg.poll_interval_seconds
        )
        if should_poll and self._in_flight is None:
            self._in_flight = self._submit_fetch()
            self._last_poll = now
            self._polled_once = True

        # --- Render current state --------------------------------------------
        if self._snapshot is None:
            return f"{cfg.label}: connecting…"

        if self._fetch_failed:
            out = Text(no_wrap=True, overflow="ellipsis")
            age = _humanize_age(now - self._last_success_at)
            out.append(f"⚠ {cfg.label} UNREACHABLE {age}", style="bold red")
            out.append(" │", style="dim")
            out.append_text(render_rtx_bar(self._snapshot, stale=True, label=cfg.label))
            return out

        return render_rtx_bar(self._snapshot, label=cfg.label)

    def _build_command(self) -> List[str]:
        """Build the argv to run via subprocess. Overridable seam for tests
        that want a REAL local subprocess without a REAL ssh transport."""
        assert self._config is not None
        return _build_ssh_command(self._config)

    def _fetch(self) -> Optional[GpuSnapshot]:
        """Run the remote nvidia-smi query and parse the result.

        Runs in a background daemon thread (B1). Directly callable for unit
        tests that want synchronous behaviour. Any failure -> None (stale
        snapshot retention; never fabricate).
        """
        if self._config is None:
            return None

        cfg = self._config
        try:
            argv = self._build_command()
            proc = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=cfg.connect_timeout_seconds
                + _SUBPROCESS_TIMEOUT_HEADROOM_SECONDS,
            )
            if proc.returncode != 0:
                _LOG.debug(
                    "rtx fetch: non-zero exit %s: %s", proc.returncode, proc.stderr
                )
                return None
            return _parse_csv(proc.stdout)
        except (subprocess.TimeoutExpired, OSError, ValueError) as exc:
            _LOG.debug("rtx fetch failed: %s", exc)
            return None
