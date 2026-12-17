"""Unit tests for the pure logic in the calibration component.

Calibration turns measured wheel positions into a steering angle + speed and
persists calibration runs to disk. The geometry (`calculate_actual_steer_speed`)
and the measurement save/load/validate paths are pure and are tested here with
mocked queues/socketio. The scipy-backed spline fitting and the Nucleo I/O are
out of scope.

Requires scipy (declared in requirements.txt); skipped if it isn't installed.
"""

import json

import pytest

pytest.importorskip("scipy")  # calibration.py imports scipy at module load.

from unittest.mock import MagicMock  # noqa: E402

from src.dashboard.components.calibration import Calibration  # noqa: E402


@pytest.fixture
def calib():
    queues = {name: MagicMock() for name in ("Critical", "Warning", "General", "Config", "Log")}
    return Calibration(queues, MagicMock())


# --------------------------------------------------------------------------- #
# calculate_actual_steer_speed  (pure geometry)
# --------------------------------------------------------------------------- #
def test_straight_line_gives_zero_steer(calib):
    # Equal front/back x and a centred back-right -> the car went straight.
    steer, speed = calib.calculate_actual_steer_speed(100, 0, 0, 10)
    assert steer == 0
    # 100 mm over dt=10 deciseconds (=1 s) -> 100 mm/s.
    assert speed == pytest.approx(100.0)


def test_zero_dt_yields_zero_speed(calib):
    steer, speed = calib.calculate_actual_steer_speed(100, 0, 0, 0)
    assert steer == 0
    assert speed == 0


def test_turning_produces_positive_angle_and_finite_speed(calib):
    import math

    steer, speed = calib.calculate_actual_steer_speed(100, 20, 60, 10)
    assert steer > 0
    assert math.isfinite(speed)


def test_out_of_range_geometry_is_clamped_not_crashed(calib):
    # x_front_right far larger than the wheelbase would drive H_vec_x > 1 and
    # blow up sqrt(1 - x^2); the code clamps instead of raising.
    steer, speed = calib.calculate_actual_steer_speed(100, 0, 10000, 10)
    import math
    assert math.isfinite(steer)


# --------------------------------------------------------------------------- #
# _normalize_measurement_id
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("raw,expected", [
    ("  My Run!! ", "my_run"),
    ("left-right_1", "left-right_1"),
    ("***", "calibration"),
    ("", "calibration"),
])
def test_normalize_measurement_id(calib, raw, expected):
    assert calib._normalize_measurement_id(raw) == expected


# --------------------------------------------------------------------------- #
# collect_calibration_points
# --------------------------------------------------------------------------- #
def test_collect_points_empty_when_no_measurements(calib):
    # Fresh template has all actual* values as None -> nothing collected.
    assert calib.collect_calibration_points("Steer") == []
    assert calib.collect_calibration_points("Speed") == []


# --------------------------------------------------------------------------- #
# save / load / validate roundtrip
# --------------------------------------------------------------------------- #
@pytest.fixture
def calib_with_tmpdir(calib, tmp_path, monkeypatch):
    monkeypatch.setattr(calib, "_get_saved_measurements_dir", lambda: str(tmp_path))
    return calib, tmp_path


def test_save_requires_a_name(calib_with_tmpdir):
    calib, _ = calib_with_tmpdir
    with pytest.raises(ValueError):
        calib.save_measurements("   ")


def test_save_then_load_roundtrip(calib_with_tmpdir):
    calib, tmp_path = calib_with_tmpdir

    # Give the run some completion state so the roundtrip is observable.
    calib.left_completed = True
    calib.steering_offset = 1.5

    result = calib.save_measurements("My Calibration")
    saved_id = result["measurement"]["id"]
    assert (tmp_path / f"{saved_id}.json").exists()

    # Reset state, then load the file back and confirm it is restored.
    calib.left_completed = False
    calib.steering_offset = 0
    loaded = calib.load_measurements(saved_id)
    assert loaded["measurement"]["id"] == saved_id
    assert loaded["calibration"]["left"] is True
    assert calib.steering_offset == pytest.approx(1.5)


def test_load_missing_measurement_raises(calib_with_tmpdir):
    calib, _ = calib_with_tmpdir
    with pytest.raises(FileNotFoundError):
        calib.load_measurements("does-not-exist")


def test_validate_rejects_non_dict_payload(calib):
    with pytest.raises(ValueError):
        calib._validate_saved_measurement(["not", "a", "dict"])


def test_validate_rejects_wrong_calibration_mode(calib):
    with pytest.raises(ValueError):
        calib._validate_saved_measurement({"calibrationMode": "advanced"})


def test_validate_rejects_missing_commands(calib):
    with pytest.raises(ValueError):
        calib._validate_saved_measurement({"calibrationMode": "basic"})


def test_saved_file_is_valid_json(calib_with_tmpdir):
    calib, tmp_path = calib_with_tmpdir
    result = calib.save_measurements("roundtrip")
    saved_id = result["measurement"]["id"]
    with open(tmp_path / f"{saved_id}.json", encoding="utf-8") as f:
        payload = json.load(f)
    assert payload["name"] == "roundtrip"
    assert payload["calibrationMode"] == "basic"


# --------------------------------------------------------------------------- #
# calibration runs: board answers, refusals and timeouts
# --------------------------------------------------------------------------- #
@pytest.fixture
def calib_board(calib):
    """Calibration with the Nucleo-facing pipes replaced by mocks."""
    calib.calibPWMDataSubscriber = MagicMock()
    calib.calibRunDoneSubscriber = MagicMock()
    calib.controlCalibSender = MagicMock()
    return calib


def _emitted_actions(calib):
    return [c.args[1]["action"] for c in calib.socketio.emit.call_args_list]


def test_run_stores_pwm_and_advances_step(calib_board):
    calib_board.calibPWMDataSubscriber.receive_with_timeout.return_value = {"speedPWM": "1600", "steerPWM": "1700"}
    calib_board.calibRunDoneSubscriber.receive_with_timeout.return_value = True

    calib_board.run_procedure("left", "sid")

    command = calib_board.commands["left"][0]
    assert command["actualSpeedPWM"] == "1600"
    assert command["actualSteerPWM"] == "1700"
    assert calib_board.current_step == 1
    assert "calibration_run_done" in _emitted_actions(calib_board)
    # stale answers from an earlier run are dropped before sending
    calib_board.calibPWMDataSubscriber.empty.assert_called_once()
    calib_board.calibRunDoneSubscriber.empty.assert_called_once()


def test_run_refused_for_kl_reports_error_and_keeps_step(calib_board):
    calib_board.calibPWMDataSubscriber.receive_with_timeout.return_value = {"error": "kl 30 is required!!"}

    calib_board.run_procedure("left", "sid")

    assert calib_board.current_step == 0
    calib_board.calibRunDoneSubscriber.receive_with_timeout.assert_not_called()
    error_events = [c.args[1] for c in calib_board.socketio.emit.call_args_list
                    if c.args[1]["action"] == "calibration_run_error"]
    assert len(error_events) == 1
    assert "KL 30" in error_events[0]["message"]


@pytest.mark.parametrize("pwm_reply, run_done", [(None, None), ({"speedPWM": "1", "steerPWM": "2"}, None)])
def test_run_timeout_reports_error_and_keeps_step(calib_board, pwm_reply, run_done):
    calib_board.calibPWMDataSubscriber.receive_with_timeout.return_value = pwm_reply
    calib_board.calibRunDoneSubscriber.receive_with_timeout.return_value = run_done

    calib_board.run_procedure("right", "sid")

    assert calib_board.current_step == 0
    assert calib_board.commands["right"][0]["actualSteerPWM"] is None
    assert "calibration_run_error" in _emitted_actions(calib_board)
    assert "calibration_run_done" not in _emitted_actions(calib_board)


def test_run_done_timeout_covers_run_duration(calib_board):
    calib_board.calibPWMDataSubscriber.receive_with_timeout.return_value = {"speedPWM": "1", "steerPWM": "2"}
    calib_board.calibRunDoneSubscriber.receive_with_timeout.return_value = True

    calib_board.run_procedure("left", "sid")

    run_time_s = calib_board.commands["left"][0]["time"] / 10.0
    (timeout,), _ = calib_board.calibRunDoneSubscriber.receive_with_timeout.call_args
    assert timeout > run_time_s


# --------------------------------------------------------------------------- #
# Save & Download: generated firmware files
# --------------------------------------------------------------------------- #
import base64  # noqa: E402
import io  # noqa: E402
import os  # noqa: E402
import zipfile  # noqa: E402

BRAIN_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
SAMPLE_MEASUREMENTS = os.path.join(BRAIN_DIR, "runtime", "calibration", "measurements", "test.json")


@pytest.fixture
def calib_output(calib, tmp_path):
    """Calibration writing generated sources into a temporary folder."""
    calib.SOURCE_DIR = str(tmp_path / "source")
    calib.DRIVERS_OUTPUT_DIR = str(tmp_path / "source" / "drivers")
    return calib


def _saved_event(calib):
    events = [c.args[1] for c in calib.socketio.emit.call_args_list
              if c.args[1]["action"] == "calibration_saved"]
    assert len(events) == 1
    return events[0]


def test_save_calibration_zips_both_generated_drivers(calib_output):
    with open(SAMPLE_MEASUREMENTS, encoding="utf-8") as f:
        calib_output._apply_loaded_measurements(json.load(f))

    calib_output.save_calibration("sid")

    event = _saved_event(calib_output)
    assert event["success"] is True
    archive = zipfile.ZipFile(io.BytesIO(base64.b64decode(event["zipData"])))
    assert sorted(archive.namelist()) == ["source/drivers/speedingmotor.cpp", "source/drivers/steeringmotor.cpp"]

    for name in archive.namelist():
        code = archive.read(name).decode()
        assert "#define calibrated 1" in code
        # must match the current firmware headers
        assert "m_serial" not in code
        assert "get_upper_limit" in code and "get_lower_limit" in code
        assert "m_pwm_pin.write(" not in code


def test_save_calibration_without_measurements_reports_failure(calib_output):
    calib_output.save_calibration("sid")

    event = _saved_event(calib_output)
    assert event["success"] is False
    assert "zipData" not in event
    assert event["message"]


def test_save_calibration_removes_files_from_earlier_saves(calib_output):
    stale = os.path.join(calib_output.SOURCE_DIR, "stale.cpp")
    os.makedirs(calib_output.SOURCE_DIR)
    open(stale, "w").close()

    calib_output.save_calibration("sid")

    assert not os.path.exists(stale)


def test_create_source_zip_returns_none_when_folder_empty(calib_output):
    assert calib_output.create_source_zip() is None


@pytest.mark.parametrize("driver", ["steeringmotor.cpp", "speedingmotor.cpp"])
def test_templates_match_firmware_drivers(driver):
    """Templates must track Embedded_Platform's drivers, except for the default steering limits."""
    firmware = os.path.join(BRAIN_DIR, "..", "Embedded_Platform", "source", "drivers", driver)
    if not os.path.isfile(firmware):
        pytest.skip("Embedded_Platform is not checked out next to Brain")

    def normalized(path):
        with open(path, encoding="utf-8") as f:
            return [line for line in f.read().splitlines() if not line.startswith("#define calib_")]

    template = os.path.join(BRAIN_DIR, "runtime", "calibration", "templates", driver)
    assert normalized(template) == normalized(firmware)
