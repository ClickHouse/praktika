import os

from praktika_controller.common import ReadinessBeacon


def test_start_creates_marker_immediately(tmp_path):
    # start() must stamp the marker synchronously (not a full interval later), so
    # the boot watchdog sees a fresh marker the moment the controller is serving.
    marker = tmp_path / "ready"
    beacon = ReadinessBeacon(path=str(marker), interval=3600)
    beacon.start()
    try:
        assert marker.exists()
    finally:
        beacon.stop()


def test_touch_refreshes_mtime(tmp_path):
    marker = tmp_path / "ready"
    beacon = ReadinessBeacon(path=str(marker), interval=3600)
    beacon._touch()
    os.utime(marker, (0, 0))  # backdate well past any freshness window
    beacon._touch()
    assert marker.stat().st_mtime > 0


def test_touch_is_best_effort(tmp_path):
    # A touch failure must never crash the controller: an unwritable path (missing
    # parent dir) is swallowed, leaving the marker absent so the box is reaped
    # rather than falsely kept alive.
    marker = tmp_path / "missing" / "ready"
    ReadinessBeacon(path=str(marker))._touch()  # must not raise
    assert not marker.exists()
