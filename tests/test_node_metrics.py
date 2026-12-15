from unittest.mock import Mock

import pytest

from tudasudavpn.node_agent import configure_collector, cycle
from tudasudavpn.node_metrics import MetricsCollector, NodeMetrics


def write_proc(proc, cpu, rx, tx):
    (proc / "stat").write_text(f"cpu  {cpu} 0 0 0 0 0 0 0 0 0\n")
    (proc / "meminfo").write_text("MemTotal: 1024 kB\nMemAvailable: 256 kB\n")
    (proc / "net").mkdir(exist_ok=True)
    (proc / "net/dev").write_text(
        f"header\nheader\neth0: {rx} 0 0 0 0 0 0 0 {tx} 0 0 0 0 0 0 0\n"
        "other: 9999 0 0 0 0 0 0 0 8888 0 0 0 0 0 0 0\n"
    )


def test_sampler_deltas_resets_and_partial_data(tmp_path):
    write_proc(tmp_path, 100, 1000, 2000)
    # First CPU sample has user=100, idle=100.
    (tmp_path / "stat").write_text("cpu 100 0 0 100 0 0 0 0 0 0\n")
    collector = MetricsCollector(tmp_path, "eth0", proc=tmp_path)
    first = collector.sample(True, now=10)
    assert first.cpu_basis_points is None and first.rx_bytes_per_second is None
    assert first.ram_total == 1024 * 1024 and first.ram_available == 256 * 1024
    assert first.disk_total > 0 and first.rx_bytes == 1000 and first.tx_bytes == 2000
    write_proc(tmp_path, 150, 1400, 2200)
    # An additional 50 busy ticks and 50 idle ticks. Guest must not double-count.
    (tmp_path / "stat").write_text("cpu 150 0 0 150 0 0 0 0 30 0\n")
    second = collector.sample(False, now=12)
    assert second.sync_ok is False and second.cpu_basis_points == 5000
    assert second.rx_bytes_per_second == 200 and second.tx_bytes_per_second == 100
    write_proc(tmp_path, 1, 3, 4)
    reset = collector.sample(True, now=14)
    assert reset.cpu_basis_points is None and reset.rx_bytes_per_second is None
    (tmp_path / "meminfo").unlink()
    (tmp_path / "net/dev").unlink()
    partial = collector.sample(True, now=16)
    assert partial.ram_total is None and partial.rx_bytes is None and partial.disk_total > 0


def test_metrics_disabled_interface_and_validation(tmp_path):
    write_proc(tmp_path, 10, 100, 200)
    assert MetricsCollector(tmp_path, proc=tmp_path).sample(True).rx_bytes is None
    with pytest.raises(ValueError):
        MetricsCollector(tmp_path, "lo", proc=tmp_path)
    with pytest.raises(ValueError):
        NodeMetrics(sync_ok=True, rx_bytes=5)


def test_cycle_keeps_sync_and_telemetry_independent():
    control, state, backend, collector = Mock(), Mock(), Mock(), Mock()
    from tudasudavpn.node_agent import Desired

    control.fetch.return_value = Desired(revision=1, credentials=[])
    state.save.return_value = True
    state.apply.return_value = 1
    collector.sample.return_value = NodeMetrics(sync_ok=True)
    control.report.side_effect = RuntimeError
    cycle(control, state, backend, collector)
    control.ack.assert_called_once_with(1)
    collector.sample.assert_called_once_with(True)
    control.report.assert_called_once()
    state.apply.side_effect = RuntimeError
    collector.reset_mock()
    cycle(control, state, backend, collector)
    collector.sample.assert_called_once_with(False)
    assert control.ack.call_count == 1


def test_invalid_optional_interface_does_not_disable_agent(tmp_path):
    assert configure_collector(tmp_path, False, "invalid interface") is None
    collector = configure_collector(tmp_path, True, "invalid interface")
    assert collector is not None and collector.interface is None
    assert configure_collector(tmp_path, True, "eth0").interface == "eth0"
