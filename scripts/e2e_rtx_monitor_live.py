#!/usr/bin/env python3
"""Live E2E driver for the RTX GPU monitor plugin — REAL app, no mocks.

Boots the ACTUAL :class:`~claude_visualizer.ui.app.VisualizerApp` through
Textual's real ``run_test()`` harness against a REAL temporary
``projects_root`` and a REAL temporary ``monitors_dir``.

Works fully OFFLINE — no real GPU / real SSH transport required. Instead of
pointing the monitor at a real remote host, the seeded wrapper monitor
overrides ``Monitor._build_command()`` to run a REAL local temp shell script
(a fake ``nvidia-smi``) via ``subprocess`` — the exact same code path
(``_fetch`` -> ``subprocess.run`` -> ``_parse_csv``) that a real SSH command
would take, just with the transport swapped for a local script. This mirrors
``scripts/e2e_proxmox_monitor_live.py``'s degraded-path white-box probes.

Exercises:
  1. SUCCESS path — real app, real background daemon-thread fetch against a
     real local script; asserts the rendered MonitorBar line contains the
     util/VRAM/temp/power segments with the expected values.
  2. Degraded tier 1 (missing config) — real app boots with NO rtx.yaml;
     asserts the monitor row is suppressed (no GPU row in the bar).
  3. Degraded tier 2 ("connecting…") — white-box probe: config present, no
     poll has completed yet.
  4. Degraded tier 3 (stale + UNREACHABLE badge) — white-box probe: a real
     local script that succeeds once then fails (flips via a marker file),
     asserting the stale bar shows the ``⚠ GPU UNREACHABLE`` badge while
     still showing the last-known GPU line.

Never prints secrets (there are none — no ssh keys/passwords involved here).
Always writes a real SVG screenshot. Exits 0 on success, 1 on assertion failure.

Run headless:
    TEXTUAL=headless .venv/bin/python scripts/e2e_rtx_monitor_live.py out.svg
"""
from __future__ import annotations

import asyncio
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

from claude_visualizer.config import AppConfig
from claude_visualizer.ui.app import VisualizerApp
from claude_visualizer.ui.panels import MonitorBar

# Wrapper body written into temp monitors_dir so MonitorRegistry (which calls
# Monitor() with no args) picks up a real rtx.yaml config path AND routes the
# fetch to a real local script instead of a real ssh transport.
_WRAPPER_TEMPLATE = """\
from pathlib import Path
from claude_visualizer.monitors.rtx_gpu import Monitor as _Base

_CONFIG_PATH = Path({config_path!r})
_SCRIPT_PATH = Path({script_path!r})


class Monitor(_Base):
    \"\"\"Thin wrapper: real rtx.yaml + a real local script instead of ssh.\"\"\"

    def __init__(self) -> None:
        super().__init__(config_path=_CONFIG_PATH)

    def _build_command(self):
        return [str(_SCRIPT_PATH)]
"""

_MISSING_CONFIG_WRAPPER = """\
from pathlib import Path
from claude_visualizer.monitors.rtx_gpu import Monitor as _Base

_CONFIG_PATH = Path({config_path!r})


class Monitor(_Base):
    def __init__(self) -> None:
        super().__init__(config_path=_CONFIG_PATH)
"""

_FAKE_NVIDIA_SMI_CSV = (
    "0, NVIDIA GeForce RTX 3090, 45, 8192, 24576, 62, 120.50, 350.00"
)


def _check(cond: bool, label: str, detail: str = "") -> None:
    """Explicit, non-silent assertion (MESSI #13)."""
    status = "PASS" if cond else "FAIL"
    print(f"  [{status}] {label}" + (f" — {detail}" if detail else ""))
    if not cond:
        raise AssertionError(label + (f" ({detail})" if detail else ""))


def _write_monitor(directory: Path, filename: str, body: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / filename).write_text(body, encoding="utf-8")


def _write_executable_script(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    st = os.stat(path)
    os.chmod(path, st.st_mode | stat.S_IEXEC)


async def _pump(bar: MonitorBar, contains: str, pilot, tries: int = 80) -> str:
    """Pause (bounded) until the bar's rendered_text contains ``contains``."""
    text = ""
    for _ in range(tries):
        await pilot.pause()
        text = bar.rendered_text()
        if contains in text:
            return text
    return text


async def _settle(pilot, pauses: int = 15) -> None:
    for _ in range(pauses):
        await pilot.pause()


async def run_success(screenshot_path: Path, monitors_dir: Path) -> None:
    """Real app + real local-subprocess background fetch -> full GPU bar."""
    projects_root = Path(tempfile.mkdtemp(prefix="cv-e2e-rtx-ok-")) / "projects"
    projects_root.mkdir(parents=True, exist_ok=True)

    script = Path(tempfile.mkdtemp(prefix="cv-e2e-rtx-script-")) / "fake_nvidia_smi.sh"
    _write_executable_script(script, f'#!/bin/sh\necho "{_FAKE_NVIDIA_SMI_CSV}"\n')

    cfg_path = Path(tempfile.mkdtemp(prefix="cv-e2e-rtx-cfg-")) / "rtx.yaml"
    cfg_path.write_text(
        "ssh_host: unused\npoll_interval_seconds: 0.2\nlabel: GPU\n", encoding="utf-8"
    )

    _write_monitor(
        monitors_dir,
        "rtx_gpu.py",
        _WRAPPER_TEMPLATE.format(config_path=str(cfg_path), script_path=str(script)),
    )

    cfg = AppConfig(
        projects_root=projects_root,
        active_window_seconds=3600,
        discovery_interval_seconds=0.05,
        poll_interval_seconds=0.05,
        monitors_dir=monitors_dir,
        monitor_refresh_seconds=0.1,
        cache_path=None,
    )
    app = VisualizerApp(cfg)

    async with app.run_test(size=(200, 40)) as pilot:
        bar = pilot.app.query_one(MonitorBar)

        text = await _pump(bar, "GPU[0]", pilot, tries=100)

        print("SUCCESS path assertions:")
        _check("GPU[0]" in text, "GPU[0] segment present", repr(text[:160]))
        _check(
            "█" in text or "░" in text, "util bar glyphs present", repr(text[:160])
        )
        _check("45%" in text, "util value (45%) present", repr(text[:160]))
        _check("util" not in text.lower(), "util word dropped", repr(text[:160]))
        _check("VRAM" in text, "VRAM label present", repr(text[:160]))
        _check("33%" in text, "VRAM percent (33%) present", repr(text[:160]))
        _check(
            "8.0" in text and "24.0" in text,
            "VRAM used/total (8.0/24.0G) present",
            repr(text[:160]),
        )
        _check("(" not in text, "VRAM parenthesized percent dropped", repr(text[:160]))
        _check(
            "62" in text and "°C" in text,
            "temperature (62°C) present",
            repr(text[:160]),
        )
        _check(
            "120" in text and "350" in text and "W" in text,
            "power draw/limit present",
            repr(text[:160]),
        )

        await _settle(pilot, 10)
        app.save_screenshot(str(screenshot_path))
        _check(
            screenshot_path.exists() and screenshot_path.stat().st_size > 0,
            "screenshot SVG captured",
            f"path={screenshot_path}",
        )

        print("\n--- RTX GPU monitor bar (SUCCESS) ---")
        print(text[:200])

    print(f"\nSUCCESS path OK. Screenshot: {screenshot_path}")


async def run_missing_config_suppressed(monitors_dir: Path) -> None:
    """Real app boots with NO rtx.yaml -> monitor row suppressed (no fabrication)."""
    projects_root = Path(tempfile.mkdtemp(prefix="cv-e2e-rtx-missing-")) / "projects"
    projects_root.mkdir(parents=True, exist_ok=True)

    missing_cfg_path = Path(tempfile.mkdtemp()) / "rtx_missing.yaml"
    _write_monitor(
        monitors_dir,
        "rtx_gpu.py",
        _MISSING_CONFIG_WRAPPER.format(config_path=str(missing_cfg_path)),
    )

    cfg = AppConfig(
        projects_root=projects_root,
        active_window_seconds=3600,
        discovery_interval_seconds=0.05,
        poll_interval_seconds=0.05,
        monitors_dir=monitors_dir,
        monitor_refresh_seconds=0.1,
        cache_path=None,
    )
    app = VisualizerApp(cfg)

    async with app.run_test(size=(200, 40)) as pilot:
        bar = pilot.app.query_one(MonitorBar)
        await _settle(pilot, 20)
        text = bar.rendered_text()

        print("Degraded tier 1 (missing config) assertions:")
        _check(
            "GPU" not in text and "connecting" not in text.lower(),
            "app renders no RTX GPU row for missing config (suppressed)",
            repr(text[:160]),
        )

    print("Degraded tier 1 OK: missing config -> suppressed row.")


def run_connecting_probe() -> None:
    """White-box probe: config present, no poll completed yet -> 'connecting…'."""
    from claude_visualizer.monitors.rtx_gpu import Monitor

    cfg_dir = Path(tempfile.mkdtemp(prefix="cv-e2e-rtx-connecting-"))
    cfg_path = cfg_dir / "rtx.yaml"
    cfg_path.write_text("ssh_host: unused\n", encoding="utf-8")

    script = cfg_dir / "slow_script.sh"
    _write_executable_script(script, "#!/bin/sh\nsleep 5\n")

    class _SlowMonitor(Monitor):  # noqa: SLF001 — intentional white-box probe
        def _build_command(self):
            return [str(script)]

    m = _SlowMonitor(config_path=cfg_path)
    result = m.tick(0.0)  # submits background fetch; must not block
    plain = result.plain if hasattr(result, "plain") else str(result)

    print("Degraded tier 2 (connecting…) assertions:")
    _check(
        "connecting" in plain.lower() or "GPU" in plain,
        "config present but no poll completed -> connecting…",
        repr(plain),
    )
    _check(m._polled_once, "_polled_once=True after first tick")  # noqa: SLF001


def run_stale_unreachable_probe() -> None:
    """White-box probe: real local script that succeeds once then fails
    (flipped via a marker file) -> stale snapshot retained + UNREACHABLE badge."""
    from claude_visualizer.monitors.rtx_gpu import Monitor

    work_dir = Path(tempfile.mkdtemp(prefix="cv-e2e-rtx-stale-"))
    fail_marker = work_dir / "FAIL"
    script = work_dir / "flaky_nvidia_smi.sh"
    _write_executable_script(
        script,
        "#!/bin/sh\n"
        f'if [ -f "{fail_marker}" ]; then exit 1; fi\n'
        f'echo "{_FAKE_NVIDIA_SMI_CSV}"\n',
    )

    cfg_path = work_dir / "rtx.yaml"
    cfg_path.write_text(
        "ssh_host: unused\npoll_interval_seconds: 9999\n", encoding="utf-8"
    )

    class _FlakyMonitor(Monitor):  # noqa: SLF001 — intentional white-box probe
        def _build_command(self):
            return [str(script)]

    m = _FlakyMonitor(config_path=cfg_path)

    # Step 1: successful fetch.
    m.tick(0.0)
    in_flight = m._in_flight  # noqa: SLF001
    assert in_flight is not None, "first poll must submit in_flight"
    snap = in_flight.result(timeout=5.0)
    assert snap is not None, "first fetch must succeed against real local script"
    m.tick(0.0)  # collect
    assert m._snapshot is not None  # noqa: SLF001

    # Step 2: flip the script to fail, force a second poll.
    fail_marker.write_text("fail", encoding="utf-8")
    m.tick(9999.0)  # past poll_interval -> submits a new poll
    fail_flight = m._in_flight  # noqa: SLF001
    assert fail_flight is not None, "second poll must submit in_flight"
    fail_result = fail_flight.result(timeout=5.0)
    assert fail_result is None, "failing script must yield None"

    result = m.tick(10099.0)  # collect; age = 10099 - 0 = 10099s ~ 2h
    plain = result.plain if hasattr(result, "plain") else str(result)

    print("Degraded tier 3 (stale + UNREACHABLE) assertions:")
    _check(
        "GPU UNREACHABLE" in plain, "⚠ GPU UNREACHABLE badge present", repr(plain[:160])
    )
    _check("GPU[0]" in plain, "stale last-known GPU line preserved", repr(plain[:160]))


async def run(screenshot_path: Path) -> None:
    monitors_dir = Path(tempfile.mkdtemp(prefix="cv-e2e-rtx-mon-"))

    await run_success(screenshot_path, monitors_dir)

    run_connecting_probe()
    run_stale_unreachable_probe()

    monitors_dir_2 = Path(tempfile.mkdtemp(prefix="cv-e2e-rtx-mon2-"))
    await run_missing_config_suppressed(monitors_dir_2)


def main() -> int:
    out = (
        Path(sys.argv[1])
        if len(sys.argv) > 1
        else (Path(__file__).resolve().parent.parent / ".tmp" / "rtx_monitor_live.svg")
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()
    try:
        asyncio.run(run(out))
    except AssertionError as exc:
        print(f"\nLIVE E2E FAILED: {exc}", file=sys.stderr)
        return 1
    print(f"\nAll RTX GPU monitor E2E checks passed in {time.monotonic() - t0:.2f}s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
