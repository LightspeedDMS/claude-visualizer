"""Tests for claude_visualizer/monitors/rtx_gpu.py — bundled RTX GPU monitor plugin.

Anti-mock (MESSI #1): NO unittest.mock / MagicMock / monkeypatch of subprocess.
- Config: write real temp YAML (tmp_path); missing/malformed path -> _config=None.
- Background fetch: drive a REAL subprocess against a REAL local temp shell
  script that echoes fixed nvidia-smi-shaped CSV (mirrors
  TestRealHttpServerFetch in test_proxmox_monitor.py, but for a local command
  instead of a real HTTP server / real ssh transport).
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
from rich.console import Console
from rich.text import Text

# ---------------------------------------------------------------------------
# YAML fixtures
# ---------------------------------------------------------------------------

_YAML_VALID = textwrap.dedent("""\
    ssh_host: 192.168.68.10
    ssh_user: root
    ssh_key: /home/user/.ssh/id_ed25519
    ssh_port: 2222
    connect_timeout_seconds: 6
    poll_interval_seconds: 5
    label: BEAST
    nvidia_smi: /usr/bin/nvidia-smi
    """)

_YAML_MINIMAL = textwrap.dedent("""\
    ssh_host: 192.168.68.10
    """)

_YAML_LOW_POLL_INTERVAL = textwrap.dedent("""\
    ssh_host: 192.168.68.10
    poll_interval_seconds: 0.05
    """)

_YAML_MALFORMED = textwrap.dedent("""\
    ssh_host: [this is not closed
    """)

_YAML_MISSING_REQUIRED = textwrap.dedent("""\
    ssh_user: root
    """)


def _write_yaml(tmp_path: Path, content: str, filename: str = "rtx.yaml") -> Path:
    p = tmp_path / filename
    p.write_text(content, encoding="utf-8")
    return p


# ---------------------------------------------------------------------------
# Config load
# ---------------------------------------------------------------------------


class TestConfigLoad:
    """Structured YAML -> RtxConfig; missing/malformed -> _config=None, no crash."""

    def test_valid_yaml_builds_config(self, tmp_path: Path) -> None:
        from claude_visualizer.monitors.rtx_gpu import Monitor, RtxConfig

        m = Monitor(config_path=_write_yaml(tmp_path, _YAML_VALID))
        assert m._config is not None
        assert isinstance(m._config, RtxConfig)
        assert m._config.ssh_host == "192.168.68.10"
        assert m._config.ssh_user == "root"
        assert m._config.ssh_key == "/home/user/.ssh/id_ed25519"
        assert m._config.ssh_port == 2222
        assert m._config.connect_timeout_seconds == 6
        assert m._config.poll_interval_seconds == 5
        assert m._config.label == "BEAST"
        assert m._config.nvidia_smi == "/usr/bin/nvidia-smi"

    def test_minimal_yaml_applies_defaults(self, tmp_path: Path) -> None:
        from claude_visualizer.monitors.rtx_gpu import Monitor

        m = Monitor(config_path=_write_yaml(tmp_path, _YAML_MINIMAL))
        assert m._config is not None
        assert m._config.ssh_user == "root"
        assert m._config.ssh_key is None
        assert m._config.ssh_port == 22
        assert m._config.connect_timeout_seconds == 4
        assert m._config.poll_interval_seconds == 3.0
        assert m._config.label == "GPU"
        assert m._config.nvidia_smi == "nvidia-smi"

    def test_poll_interval_floored_at_half_second(self, tmp_path: Path) -> None:
        from claude_visualizer.monitors.rtx_gpu import Monitor

        m = Monitor(config_path=_write_yaml(tmp_path, _YAML_LOW_POLL_INTERVAL))
        assert m._config is not None
        assert m._config.poll_interval_seconds == 0.5

    def test_missing_yaml_sets_config_none(self, tmp_path: Path) -> None:
        from claude_visualizer.monitors.rtx_gpu import Monitor

        m = Monitor(config_path=tmp_path / "nonexistent.yaml")
        assert m._config is None

    def test_malformed_yaml_sets_config_none(self, tmp_path: Path) -> None:
        from claude_visualizer.monitors.rtx_gpu import Monitor

        m = Monitor(config_path=_write_yaml(tmp_path, _YAML_MALFORMED))
        assert m._config is None

    def test_missing_required_field_sets_config_none(self, tmp_path: Path) -> None:
        from claude_visualizer.monitors.rtx_gpu import Monitor

        m = Monitor(config_path=_write_yaml(tmp_path, _YAML_MISSING_REQUIRED))
        assert m._config is None

    def test_non_dict_yaml_sets_config_none(self, tmp_path: Path) -> None:
        """Top-level YAML list (not a mapping) -> _config=None, no crash."""
        from claude_visualizer.monitors.rtx_gpu import Monitor

        m = Monitor(config_path=_write_yaml(tmp_path, "- a\n- b\n"))
        assert m._config is None

    def test_empty_ssh_host_sets_config_none(self, tmp_path: Path) -> None:
        from claude_visualizer.monitors.rtx_gpu import Monitor

        m = Monitor(config_path=_write_yaml(tmp_path, 'ssh_host: ""\n'))
        assert m._config is None

    def test_missing_yaml_tick_returns_empty_string(self, tmp_path: Path) -> None:
        from claude_visualizer.monitors.rtx_gpu import Monitor

        m = Monitor(config_path=tmp_path / "nonexistent.yaml")
        result = m.tick(1.0)
        assert result == "", f"Expected empty string, got {result!r}"

    def test_malformed_yaml_tick_does_not_raise(self, tmp_path: Path) -> None:
        from claude_visualizer.monitors.rtx_gpu import Monitor

        m = Monitor(config_path=_write_yaml(tmp_path, _YAML_MALFORMED))
        result = m.tick(0.0)  # must not raise
        assert result == ""


# ---------------------------------------------------------------------------
# SSH command builder (pure)
# ---------------------------------------------------------------------------


class TestBuildSshCommand:
    """Pure argv construction — no network call."""

    def test_includes_batchmode_and_host(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import RtxConfig, _build_ssh_command

        cfg = RtxConfig(
            ssh_host="192.168.68.45",
            ssh_user="root",
            ssh_key=None,
            ssh_port=22,
            connect_timeout_seconds=4.0,
            poll_interval_seconds=3.0,
            label="GPU",
            nvidia_smi="nvidia-smi",
        )
        argv = _build_ssh_command(cfg)
        assert argv[0] == "ssh"
        assert "BatchMode=yes" in argv
        assert "root@192.168.68.45" in argv

    def test_omits_identity_flag_when_no_key(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import RtxConfig, _build_ssh_command

        cfg = RtxConfig(
            ssh_host="host",
            ssh_user="root",
            ssh_key=None,
            ssh_port=22,
            connect_timeout_seconds=4.0,
            poll_interval_seconds=3.0,
            label="GPU",
            nvidia_smi="nvidia-smi",
        )
        argv = _build_ssh_command(cfg)
        assert "-i" not in argv

    def test_includes_identity_flag_when_key_set(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import RtxConfig, _build_ssh_command

        cfg = RtxConfig(
            ssh_host="host",
            ssh_user="root",
            ssh_key="/home/user/.ssh/id_ed25519",
            ssh_port=22,
            connect_timeout_seconds=4.0,
            poll_interval_seconds=3.0,
            label="GPU",
            nvidia_smi="nvidia-smi",
        )
        argv = _build_ssh_command(cfg)
        i_idx = argv.index("-i")
        assert argv[i_idx + 1] == "/home/user/.ssh/id_ed25519"

    def test_includes_port_flag(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import RtxConfig, _build_ssh_command

        cfg = RtxConfig(
            ssh_host="host",
            ssh_user="root",
            ssh_key=None,
            ssh_port=2222,
            connect_timeout_seconds=4.0,
            poll_interval_seconds=3.0,
            label="GPU",
            nvidia_smi="nvidia-smi",
        )
        argv = _build_ssh_command(cfg)
        p_idx = argv.index("-p")
        assert argv[p_idx + 1] == "2222"

    def test_remote_command_uses_configured_nvidia_smi_path(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import RtxConfig, _build_ssh_command

        cfg = RtxConfig(
            ssh_host="host",
            ssh_user="root",
            ssh_key=None,
            ssh_port=22,
            connect_timeout_seconds=4.0,
            poll_interval_seconds=3.0,
            label="GPU",
            nvidia_smi="/usr/bin/nvidia-smi",
        )
        argv = _build_ssh_command(cfg)
        remote_cmd = argv[-1]
        assert remote_cmd.startswith("/usr/bin/nvidia-smi --query-gpu=")
        assert "--format=csv,noheader,nounits" in remote_cmd
        assert "index,name,utilization.gpu,memory.used,memory.total" in remote_cmd


# ---------------------------------------------------------------------------
# CSV parser (pure)
# ---------------------------------------------------------------------------


class TestParseCsv:
    def test_single_gpu_row(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import _parse_csv

        csv_text = "0, NVIDIA GeForce RTX 3090, 45, 8192, 24576, 62, 120.50, 350.00\n"
        snap = _parse_csv(csv_text)
        assert snap is not None
        assert len(snap.gpus) == 1
        gpu = snap.gpus[0]
        assert gpu.index == 0
        assert gpu.name == "NVIDIA GeForce RTX 3090"
        assert gpu.util_pct == 45.0
        assert gpu.mem_used_mib == 8192.0
        assert gpu.mem_total_mib == 24576.0
        assert gpu.temp_c == 62.0
        assert gpu.power_draw_w == 120.50
        assert gpu.power_limit_w == 350.00

    def test_multi_gpu_rows(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import _parse_csv

        csv_text = (
            "0, RTX 3090, 45, 8192, 24576, 62, 120.5, 350.0\n"
            "1, RTX 3090, 10, 1024, 24576, 40, 30.0, 350.0\n"
        )
        snap = _parse_csv(csv_text)
        assert snap is not None
        assert len(snap.gpus) == 2
        assert [g.index for g in snap.gpus] == [0, 1]

    def test_empty_text_returns_none(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import _parse_csv

        assert _parse_csv("") is None
        assert _parse_csv("   \n  \n") is None

    def test_wrong_field_count_returns_none(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import _parse_csv

        assert _parse_csv("0, RTX 3090, 45, 8192, 24576\n") is None

    def test_non_numeric_field_returns_none(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import _parse_csv

        assert (
            _parse_csv("0, RTX 3090, NOT_A_NUMBER, 8192, 24576, 62, 120.5, 350.0\n")
            is None
        )

    def test_blank_line_between_rows_is_skipped(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import _parse_csv

        csv_text = (
            "0, RTX 3090, 45, 8192, 24576, 62, 120.5, 350.0\n"
            "\n"
            "1, RTX 3090, 10, 1024, 24576, 40, 30.0, 350.0\n"
        )
        snap = _parse_csv(csv_text)
        assert snap is not None
        assert len(snap.gpus) == 2


# ---------------------------------------------------------------------------
# Renderer thresholds / fixed-width / multi-GPU / stale
# ---------------------------------------------------------------------------


def _make_gpu(**overrides):
    from claude_visualizer.monitors.rtx_gpu import GpuRecord

    defaults = dict(
        index=0,
        name="RTX 3090",
        util_pct=10.0,
        mem_used_mib=1024.0,
        mem_total_mib=24576.0,
        temp_c=40.0,
        power_draw_w=50.0,
        power_limit_w=350.0,
    )
    defaults.update(overrides)
    return GpuRecord(**defaults)


def _make_snapshot(*gpus):
    from claude_visualizer.monitors.rtx_gpu import GpuSnapshot

    return GpuSnapshot(gpus=tuple(gpus), fetched_at=0.0)


class TestRenderBar:
    def test_single_gpu_clean_layout(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu())
        result = render_rtx_bar(snap)
        assert result.plain.startswith(" GPU[0] ")
        assert "util" not in result.plain.lower()
        assert result.plain.count("█") + result.plain.count("░") >= 2 * 12
        assert "VRAM" in result.plain
        assert "(" not in result.plain
        assert ")" not in result.plain
        assert "°C" in result.plain
        assert "W" in result.plain

    def test_util_bar_is_12_chars_of_block_glyphs(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(util_pct=45.0))
        plain = render_rtx_bar(snap).plain
        bar_start = plain.index("GPU[0] ") + len("GPU[0] ")
        bar = plain[bar_start : bar_start + 12]
        assert len(bar) == 12
        assert set(bar) <= {"█", "░"}

    def test_util_bar_fixed_12_chars_across_values(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        for pct in (0.0, 5.0, 50.0, 92.0, 100.0):
            snap = _make_snapshot(_make_gpu(util_pct=pct))
            plain = render_rtx_bar(snap).plain
            bar_start = plain.index("GPU[0] ") + len("GPU[0] ")
            bar = plain[bar_start : bar_start + 12]
            assert len(bar) == 12, f"bar width changed at pct={pct}"

    def test_util_percent_right_aligned_three_chars(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(util_pct=5.0))
        plain = render_rtx_bar(snap).plain
        bar_start = plain.index("GPU[0] ") + len("GPU[0] ")
        after_bar = plain[bar_start + 12 :]
        assert after_bar.startswith("   5%")

    def test_util_green_below_60(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(util_pct=10.0))
        result = render_rtx_bar(snap)
        bar_start = result.plain.index("GPU[0] ") + len("GPU[0] ")
        style = str(result.get_style_at_offset(Console(), bar_start)).lower()
        assert "green" in style

    def test_util_yellow_between_60_and_85(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(util_pct=70.0))
        result = render_rtx_bar(snap)
        bar_start = result.plain.index("GPU[0] ") + len("GPU[0] ")
        style = str(result.get_style_at_offset(Console(), bar_start)).lower()
        assert "yellow" in style

    def test_util_yellow_at_60_boundary(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(util_pct=60.0))
        result = render_rtx_bar(snap)
        bar_start = result.plain.index("GPU[0] ") + len("GPU[0] ")
        style = str(result.get_style_at_offset(Console(), bar_start)).lower()
        assert "yellow" in style

    def test_util_red_at_or_above_85(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(util_pct=90.0))
        result = render_rtx_bar(snap)
        bar_start = result.plain.index("GPU[0] ") + len("GPU[0] ")
        style = str(result.get_style_at_offset(Console(), bar_start)).lower()
        assert "red" in style

    def test_util_red_at_85_boundary(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(util_pct=85.0))
        result = render_rtx_bar(snap)
        bar_start = result.plain.index("GPU[0] ") + len("GPU[0] ")
        style = str(result.get_style_at_offset(Console(), bar_start)).lower()
        assert "red" in style

    def test_vram_bar_is_12_chars_of_block_glyphs(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(mem_used_mib=8192.0, mem_total_mib=24576.0))
        plain = render_rtx_bar(snap).plain
        bar_start = plain.index("VRAM ") + len("VRAM ")
        bar = plain[bar_start : bar_start + 12]
        assert len(bar) == 12
        assert set(bar) <= {"█", "░"}

    def test_vram_bar_fixed_12_chars_across_values(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        for used in (0.0, 1024.0, 12288.0, 23000.0, 24576.0):
            snap = _make_snapshot(_make_gpu(mem_used_mib=used, mem_total_mib=24576.0))
            plain = render_rtx_bar(snap).plain
            bar_start = plain.index("VRAM ") + len("VRAM ")
            bar = plain[bar_start : bar_start + 12]
            assert len(bar) == 12, f"VRAM bar width changed at used={used}"

    def test_vram_percent_right_aligned_three_chars(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(mem_used_mib=1024.0, mem_total_mib=24576.0))
        plain = render_rtx_bar(snap).plain
        bar_start = plain.index("VRAM ") + len("VRAM ")
        after_bar = plain[bar_start + 12 :]
        assert after_bar.startswith("   4%")  # 1024/24576 ~= 4.17% -> int() = 4

    def test_vram_used_total_still_present_after_bar(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(mem_used_mib=8192.0, mem_total_mib=24576.0))
        plain = render_rtx_bar(snap).plain
        assert "8.0" in plain
        assert "24.0" in plain
        assert "/" in plain

    def test_vram_green_below_75(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(
            _make_gpu(mem_used_mib=1024.0, mem_total_mib=24576.0)
        )  # ~4%
        result = render_rtx_bar(snap)
        bar_start = result.plain.index("VRAM ") + len("VRAM ")
        style = str(result.get_style_at_offset(Console(), bar_start)).lower()
        assert "green" in style

    def test_vram_yellow_between_75_and_90(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(mem_used_mib=20000.0, mem_total_mib=24576.0))
        result = render_rtx_bar(snap)
        bar_start = result.plain.index("VRAM ") + len("VRAM ")
        style = str(result.get_style_at_offset(Console(), bar_start)).lower()
        assert "yellow" in style

    def test_vram_yellow_at_75_boundary(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(mem_used_mib=18432.0, mem_total_mib=24576.0))
        result = render_rtx_bar(snap)  # exactly 75%
        bar_start = result.plain.index("VRAM ") + len("VRAM ")
        style = str(result.get_style_at_offset(Console(), bar_start)).lower()
        assert "yellow" in style

    def test_vram_red_at_or_above_90(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(mem_used_mib=23000.0, mem_total_mib=24576.0))
        result = render_rtx_bar(snap)
        bar_start = result.plain.index("VRAM ") + len("VRAM ")
        style = str(result.get_style_at_offset(Console(), bar_start)).lower()
        assert "red" in style

    def test_vram_red_at_90_boundary(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(mem_used_mib=22118.4, mem_total_mib=24576.0))
        result = render_rtx_bar(snap)  # exactly 90%
        bar_start = result.plain.index("VRAM ") + len("VRAM ")
        style = str(result.get_style_at_offset(Console(), bar_start)).lower()
        assert "red" in style

    def test_temp_green_below_70(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(temp_c=50.0))
        result = render_rtx_bar(snap)
        idx = result.plain.find("50°C")
        style = str(result.get_style_at_offset(Console(), idx)).lower()
        assert "green" in style

    def test_temp_yellow_between_70_and_83(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(temp_c=75.0))
        result = render_rtx_bar(snap)
        idx = result.plain.find("75°C")
        style = str(result.get_style_at_offset(Console(), idx)).lower()
        assert "yellow" in style

    def test_temp_red_at_or_above_83(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(temp_c=90.0))
        result = render_rtx_bar(snap)
        idx = result.plain.find("90°C")
        style = str(result.get_style_at_offset(Console(), idx)).lower()
        assert "red" in style

    def test_power_is_dim(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(power_draw_w=120.0, power_limit_w=350.0))
        result = render_rtx_bar(snap)
        idx = result.plain.find("120/350W")
        assert idx >= 0
        style = str(result.get_style_at_offset(Console(), idx)).lower()
        assert "dim" in style

    def test_fixed_width_util_field_stable_across_digit_counts(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        low = render_rtx_bar(_make_snapshot(_make_gpu(util_pct=5.0))).plain
        high = render_rtx_bar(_make_snapshot(_make_gpu(util_pct=100.0))).plain
        # Position of "│" after "util NNN%" must be identical regardless of
        # digit count (anti-jitter fixed-width field).
        assert low.index("│") == high.index("│")

    def test_multi_gpu_separator_present(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu(index=0), _make_gpu(index=1))
        result = render_rtx_bar(snap)
        assert "GPU[0]" in result.plain
        assert "GPU[1]" in result.plain
        # Two GPU segments joined by " │ " -> more than the 3 internal
        # separators of a single GPU segment.
        assert result.plain.count("│") > 3

    def test_stale_dims_whole_line(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu())
        result = render_rtx_bar(snap, stale=True)
        style = str(result.get_style_at_offset(Console(), 1)).lower()
        assert "dim" in style

    def test_custom_label_used(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import render_rtx_bar

        snap = _make_snapshot(_make_gpu())
        result = render_rtx_bar(snap, label="BEAST")
        assert "BEAST[0]" in result.plain


# ---------------------------------------------------------------------------
# Degraded tiers
# ---------------------------------------------------------------------------


class TestDegradedTiers:
    def test_no_config_returns_empty(self, tmp_path: Path) -> None:
        from claude_visualizer.monitors.rtx_gpu import Monitor

        m = Monitor(config_path=tmp_path / "nope.yaml")
        assert m.tick(0.0) == ""

    def test_never_connected_shows_connecting(self, tmp_path: Path) -> None:
        from claude_visualizer.monitors.rtx_gpu import Monitor

        # Unreachable host so the real background fetch fails quickly-ish;
        # we only inspect the *immediate* return (non-blocking).
        yaml_content = "ssh_host: 127.0.0.1\nssh_port: 1\nconnect_timeout_seconds: 1\n"
        cfg_path = tmp_path / "rtx.yaml"
        cfg_path.write_text(yaml_content, encoding="utf-8")
        m = Monitor(config_path=cfg_path)
        result = m.tick(0.0)
        plain = result.plain if isinstance(result, Text) else result
        assert "connecting" in plain.lower() or "GPU" in plain
        assert "UNREACHABLE" not in plain

    def test_stale_after_success_shows_unreachable_badge(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import (
            GpuRecord,
            GpuSnapshot,
            Monitor,
            RtxConfig,
        )

        m = Monitor.__new__(Monitor)
        m._config = RtxConfig(
            ssh_host="host",
            ssh_user="root",
            ssh_key=None,
            ssh_port=22,
            connect_timeout_seconds=4.0,
            poll_interval_seconds=9999.0,
            label="GPU",
            nvidia_smi="nvidia-smi",
        )
        m._snapshot = GpuSnapshot(
            gpus=(
                GpuRecord(
                    index=0,
                    name="RTX 3090",
                    util_pct=10.0,
                    mem_used_mib=1024.0,
                    mem_total_mib=24576.0,
                    temp_c=40.0,
                    power_draw_w=50.0,
                    power_limit_w=350.0,
                ),
            ),
            fetched_at=0.0,
        )
        m._last_poll = 0.0
        m._polled_once = True
        m._fetch_failed = True
        m._last_success_at = 0.0
        m._in_flight = None

        result = m.tick(0.0)
        plain = result.plain if isinstance(result, Text) else result
        assert "UNREACHABLE" in plain
        assert "GPU[0]" in plain  # last-known line still shown

    def test_stale_badge_humanizes_minutes_and_hours(self) -> None:
        from claude_visualizer.monitors.rtx_gpu import _humanize_age

        assert _humanize_age(45) == "45s"
        assert _humanize_age(125) == "2m"
        assert _humanize_age(7300) == "2h"


# ---------------------------------------------------------------------------
# Poll throttle (_polled_once sentinel)
# ---------------------------------------------------------------------------


class TestPollThrottle:
    def test_fresh_monitor_polls_on_first_tick(self, tmp_path: Path) -> None:
        from claude_visualizer.monitors.rtx_gpu import Monitor

        cfg_path = tmp_path / "rtx.yaml"
        cfg_path.write_text(
            "ssh_host: 127.0.0.1\nssh_port: 1\npoll_interval_seconds: 30\n",
            encoding="utf-8",
        )
        m = Monitor(config_path=cfg_path)
        assert m._polled_once is False
        m.tick(5.0)
        assert m._polled_once is True
        assert m._last_poll == 5.0

    def test_no_poll_before_interval_elapsed(self, tmp_path: Path) -> None:
        from claude_visualizer.monitors.rtx_gpu import Monitor

        cfg_path = tmp_path / "rtx.yaml"
        cfg_path.write_text(
            "ssh_host: 127.0.0.1\nssh_port: 1\npoll_interval_seconds: 30\n",
            encoding="utf-8",
        )
        m = Monitor(config_path=cfg_path)
        m.tick(0.0)
        last = m._last_poll
        m.tick(5.0)  # 5 < 30, and fetch is likely still in-flight -> no repoll
        assert m._last_poll == last


# ---------------------------------------------------------------------------
# Monitor internals — direct calls with no config / no-data collect path
# ---------------------------------------------------------------------------


class TestMonitorInternals:
    def test_fetch_returns_none_with_no_config(self, tmp_path: Path) -> None:
        from claude_visualizer.monitors.rtx_gpu import Monitor

        m = Monitor(config_path=tmp_path / "nonexistent.yaml")
        assert m._config is None
        assert m._fetch() is None

    def test_tick_collect_path_handles_successful_none_result(
        self, tmp_path: Path
    ) -> None:
        """A completed in-flight Future resolving to None (fetch ran fine but
        produced no data, e.g. empty nvidia-smi output) must set
        _fetch_failed=True without raising — no exception path involved."""
        import concurrent.futures

        from claude_visualizer.monitors.rtx_gpu import Monitor

        cfg_path = tmp_path / "rtx.yaml"
        cfg_path.write_text("ssh_host: unused\n", encoding="utf-8")
        m = Monitor(config_path=cfg_path)
        assert m._config is not None

        fut: "concurrent.futures.Future" = concurrent.futures.Future()
        fut.set_result(None)
        m._in_flight = fut
        m._polled_once = True
        m._last_poll = 0.0

        result = m.tick(0.0)
        assert result == "GPU: connecting…"
        assert m._fetch_failed is True
        assert m._in_flight is None

    def test_unexpected_fetch_exception_sets_fetch_failed(self, tmp_path: Path) -> None:
        """An unexpected exception raised inside _build_command (i.e. NOT one of
        the narrow (TimeoutExpired, OSError, ValueError) types _fetch itself
        catches) propagates through the daemon thread's Future. tick()'s
        collect-except branch must catch it and set _fetch_failed=True instead
        of crashing (belt-and-suspenders — real background thread, no mocks)."""
        from claude_visualizer.monitors.rtx_gpu import Monitor

        class _RaisingMonitor(Monitor):
            def _build_command(self):  # type: ignore[override]
                raise RuntimeError("unexpected boom")

        cfg_path = tmp_path / "rtx.yaml"
        cfg_path.write_text("ssh_host: unused\n", encoding="utf-8")
        m = _RaisingMonitor(config_path=cfg_path)
        assert m._config is not None

        m.tick(0.0)
        in_flight = m._in_flight
        assert in_flight is not None
        with pytest.raises(RuntimeError):
            in_flight.result(timeout=5.0)

        result = m.tick(0.0)  # collect — must not raise
        assert result == "GPU: connecting…"
        assert m._fetch_failed is True
        assert m._in_flight is None


# ---------------------------------------------------------------------------
# Real subprocess background fetch (anti-mock regression, mirrors
# TestRealHttpServerFetch in test_proxmox_monitor.py)
# ---------------------------------------------------------------------------


class TestRealSubprocessFetch:
    """Prove the daemon thread ACTUALLY EXECUTES ``_fetch()`` end-to-end
    against a REAL local subprocess (a temp shell script), and populates
    ``_snapshot`` — without mocking ``subprocess`` and without requiring a
    real SSH transport. Uses the ``Monitor._build_command`` seam to point at
    the real local script instead of building an ssh argv.
    """

    def test_background_fetch_populates_snapshot_via_real_subprocess(
        self, tmp_path: Path
    ) -> None:
        import os
        import stat

        from claude_visualizer.monitors.rtx_gpu import Monitor

        script = tmp_path / "fake_nvidia_smi.sh"
        script.write_text(
            "#!/bin/sh\n"
            'echo "0, NVIDIA GeForce RTX 3090, 45, 8192, 24576, 62, 120.50, 350.00"\n',
            encoding="utf-8",
        )
        st = os.stat(script)
        os.chmod(script, st.st_mode | stat.S_IEXEC)

        class _LocalCommandMonitor(Monitor):
            def _build_command(self):  # type: ignore[override]
                return [str(script)]

        cfg_path = tmp_path / "rtx.yaml"
        cfg_path.write_text("ssh_host: unused\n", encoding="utf-8")
        m = _LocalCommandMonitor(config_path=cfg_path)
        assert m._config is not None

        m.tick(0.0)
        in_flight = m._in_flight
        assert in_flight is not None, "tick must submit _in_flight"

        result = in_flight.result(timeout=5.0)
        assert result is not None, "_fetch must succeed against a real local script"

        m.tick(0.0)  # collect
        assert m._snapshot is not None
        gpu = m._snapshot.gpus[0]
        assert gpu.name == "NVIDIA GeForce RTX 3090"
        assert gpu.util_pct == 45.0
        assert gpu.temp_c == 62.0

    def test_nonzero_exit_returns_none(self, tmp_path: Path) -> None:
        import os
        import stat

        from claude_visualizer.monitors.rtx_gpu import Monitor

        script = tmp_path / "failing_script.sh"
        script.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        st = os.stat(script)
        os.chmod(script, st.st_mode | stat.S_IEXEC)

        class _LocalCommandMonitor(Monitor):
            def _build_command(self):  # type: ignore[override]
                return [str(script)]

        cfg_path = tmp_path / "rtx.yaml"
        cfg_path.write_text("ssh_host: unused\n", encoding="utf-8")
        m = _LocalCommandMonitor(config_path=cfg_path)

        result = m._fetch()
        assert result is None

    def test_timeout_returns_none(self, tmp_path: Path) -> None:
        import os
        import stat

        from claude_visualizer.monitors.rtx_gpu import Monitor

        script = tmp_path / "slow_script.sh"
        script.write_text("#!/bin/sh\nsleep 30\n", encoding="utf-8")
        st = os.stat(script)
        os.chmod(script, st.st_mode | stat.S_IEXEC)

        class _LocalCommandMonitor(Monitor):
            def _build_command(self):  # type: ignore[override]
                return [str(script)]

        cfg_path = tmp_path / "rtx.yaml"
        cfg_path.write_text(
            "ssh_host: unused\nconnect_timeout_seconds: 0.2\n", encoding="utf-8"
        )
        m = _LocalCommandMonitor(config_path=cfg_path)

        result = m._fetch()
        assert result is None
