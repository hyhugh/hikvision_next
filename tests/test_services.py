"""Tests for actions."""

import asyncio
import pytest
import respx
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from unittest.mock import MagicMock, patch

from custom_components.hikvision_next.const import (
    ACTION_EXTRACT_NVR_CLIP,
    ACTION_REBOOT,
    ATTR_CONFIG_ENTRY_ID,
    DOMAIN,
)
from homeassistant.const import ATTR_ENTITY_ID

@respx.mock
@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_extract_nvr_clip_action(hass: HomeAssistant, init_integration: MockConfigEntry) -> None:
    """Test extract NVR clip action."""

    entity_id = "camera.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_101"
    filename = "/tmp/test.mp4"

    with patch("asyncio.create_subprocess_exec") as mock_exec, \
         patch("shutil.which", return_value="/usr/bin/ffmpeg"):
        
        mock_process = MagicMock()
        mock_process.communicate.return_value = asyncio.Future()
        mock_process.communicate.return_value.set_result((b"", b""))
        mock_process.returncode = 0
        mock_exec.return_value = mock_process

        await hass.services.async_call(
            DOMAIN,
            ACTION_EXTRACT_NVR_CLIP,
            {
                ATTR_ENTITY_ID: entity_id,
                "filename": filename,
                "duration": 30,
                "lookback": 10,
            },
            blocking=True,
        )

        assert mock_exec.called
        args = mock_exec.call_args[0]
        # Command should contain rtsp playback url
        assert any("rtsp://" in arg and "starttime=" in arg and "endtime=" in arg for arg in args)
        assert "-t" in args
        assert "30" in args
        assert f"{filename}.tmp" in args
from tests.conftest import TEST_HOST


@respx.mock
@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_reboot_action(hass: HomeAssistant, init_integration: MockConfigEntry) -> None:
    """Test sending reboot request on reboot action."""

    mock_config_entry = init_integration

    url = f"{TEST_HOST}/ISAPI/System/reboot"
    endpoint = respx.put(url).respond()

    await hass.services.async_call(
        DOMAIN,
        ACTION_REBOOT,
        {ATTR_CONFIG_ENTRY_ID: mock_config_entry.entry_id},
        blocking=True,
    )

    assert endpoint.called


def test_redact_sensitive_urls() -> None:
    """Test credential redaction helper across RTSP/HTTP(S) URLs."""
    from custom_components.hikvision_next.services import _redact_sensitive

    assert (
        _redact_sensitive("rtsp://admin:s3cr3t@10.0.0.10:554/Streaming/tracks/101")
        == "rtsp://[REDACTED]@10.0.0.10:554/Streaming/tracks/101"
    )
    assert (
        _redact_sensitive("rtsps://u1:p%40ss@cam.local/live and https://bob:pw@example.com/a")
        == "rtsps://[REDACTED]@cam.local/live and https://[REDACTED]@example.com/a"
    )
    assert (
        _redact_sensitive("http://user:p@ssword@192.168.1.5:80/ISAPI")
        == "http://[REDACTED]@192.168.1.5:80/ISAPI"
    )
    # URLs without userinfo remain untouched even with '@' in query string
    clean = "rtsp://10.0.0.10:554/Streaming/channels/101?email=a@b.com"
    assert _redact_sensitive(clean) == clean


@respx.mock
@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_extract_nvr_clip_redacts_credentials_in_logs(
    hass: HomeAssistant, init_integration: MockConfigEntry, tmp_path, caplog
) -> None:
    """Test extract_nvr_clip never leaks RTSP credentials in debug or error logs."""
    import logging

    entity_id = "camera.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_101"
    filename = str(tmp_path / "clip.mp4")

    caplog.set_level(logging.DEBUG)

    async def fake_communicate():
        return (
            b"",
            b"Error opening rtsp://u1:%2A%2A%2A@1.0.0.255:10554/Streaming/tracks/101: 400 Bad Request",
        )

    mock_process = MagicMock()
    mock_process.communicate = fake_communicate
    mock_process.returncode = 1

    with (
        patch("asyncio.create_subprocess_exec", return_value=mock_process),
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
        patch("asyncio.sleep", return_value=None),
    ):
        await hass.services.async_call(
            DOMAIN,
            ACTION_EXTRACT_NVR_CLIP,
            {
                ATTR_ENTITY_ID: entity_id,
                "filename": filename,
                "duration": 10,
                "lookback": 5,
            },
            blocking=True,
        )
        await hass.async_block_till_done()

    assert "u1:%2A%2A%2A@" not in caplog.text
    assert "rtsp://[REDACTED]@1.0.0.255:10554" in caplog.text


@respx.mock
@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_extract_nvr_clip_by_time_flush_wait_and_clamp(
    hass: HomeAssistant, init_integration: MockConfigEntry, tmp_path, caplog
) -> None:
    """Test extract_nvr_clip_by_time waits for flush margin, clamps future end_dt, and redacts logs."""
    import datetime
    import logging
    from homeassistant.util import dt as dt_util
    from custom_components.hikvision_next.const import ACTION_EXTRACT_NVR_CLIP_BY_TIME

    entity_id = "camera.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_101"
    fixed_now = datetime.datetime(2026, 11, 27, 12, 0, 0, tzinfo=datetime.timezone.utc)
    caplog.set_level(logging.DEBUG)

    # Case 1: end_dt is 10s in the future -> sleeps min(30, 45) = 30s, then clamps if now didn't advance
    sleep_calls = []

    async def fake_sleep(seconds):
        sleep_calls.append(seconds)

    mock_process = MagicMock()
    mock_process.returncode = 1

    async def fake_comm():
        return (
            b"",
            b"rtsp://u1:%2A%2A%2A@1.0.0.255:10554/Streaming/tracks/101 failed",
        )

    mock_process.communicate = fake_comm

    with (
        patch("custom_components.hikvision_next.services.dt_util.now", return_value=fixed_now),
        patch("asyncio.sleep", side_effect=fake_sleep),
        patch("asyncio.create_subprocess_exec", return_value=mock_process) as mock_exec,
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
    ):
        await hass.services.async_call(
            DOMAIN,
            ACTION_EXTRACT_NVR_CLIP_BY_TIME,
            {
                ATTR_ENTITY_ID: entity_id,
                "filename": str(tmp_path / "case1.mp4"),
                "start_time": (fixed_now - datetime.timedelta(seconds=20)).isoformat(),
                "end_time": (fixed_now + datetime.timedelta(seconds=5)).isoformat(),
                "pre_buffer": 10,
                "post_buffer": 5,  # end_dt = fixed_now + 10s -> wait_needed = 30s
            },
            blocking=True,
        )
        await hass.async_block_till_done()

    # First sleep is the 30s flush wait (followed by retry sleeps of 10s)
    assert sleep_calls[0] == pytest.approx(30.0)
    assert mock_exec.called
    args = mock_exec.call_args[0]
    # Clamped end_dt = fixed_now - 20s, start_dt = fixed_now - 30s -> duration = 10s
    assert "-t" in args
    assert args[args.index("-t") + 1] == "10"
    assert "u1:%2A%2A%2A@" not in caplog.text
    assert "rtsp://[REDACTED]@1.0.0.255:10554" in caplog.text

    # Case 2: end_dt far in future (+60s) and start_dt >= fixed_now -> caps sleep at 45s and aborts cleanly (duration <= 0)
    sleep_calls.clear()
    with (
        patch("custom_components.hikvision_next.services.dt_util.now", return_value=fixed_now),
        patch("asyncio.sleep", side_effect=fake_sleep),
        patch("asyncio.create_subprocess_exec", return_value=mock_process) as mock_exec,
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
    ):
        await hass.services.async_call(
            DOMAIN,
            ACTION_EXTRACT_NVR_CLIP_BY_TIME,
            {
                ATTR_ENTITY_ID: entity_id,
                "filename": str(tmp_path / "case2.mp4"),
                "start_time": (fixed_now + datetime.timedelta(seconds=5)).isoformat(),
                "end_time": (fixed_now + datetime.timedelta(seconds=40)).isoformat(),
                "pre_buffer": 0,
                "post_buffer": 20,  # end_dt = fixed_now + 60s -> wait_needed = 80s -> capped at 45s
            },
            blocking=True,
        )
        await hass.async_block_till_done()

    assert [s for s in sleep_calls if s > 0] == [45]
    assert not mock_exec.called

    # Case 3: end_dt safely in the past (20s ago) -> no flush wait, no clamping
    sleep_calls.clear()
    mock_ok_process = MagicMock()
    mock_ok_process.returncode = 0
    case3_file = tmp_path / "case3.mp4"

    async def fake_exec_ok(*args, **kwargs):
        with open(f"{case3_file}.tmp", "wb") as f:
            f.write(b"0" * 2048)
        return mock_ok_process

    async def fake_comm_ok():
        return (b"", b"")

    mock_ok_process.communicate = fake_comm_ok

    with (
        patch("custom_components.hikvision_next.services.dt_util.now", return_value=fixed_now),
        patch("asyncio.sleep", side_effect=fake_sleep),
        patch("asyncio.create_subprocess_exec", side_effect=fake_exec_ok) as mock_exec,
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
    ):
        await hass.services.async_call(
            DOMAIN,
            ACTION_EXTRACT_NVR_CLIP_BY_TIME,
            {
                ATTR_ENTITY_ID: entity_id,
                "filename": str(case3_file),
                "start_time": (fixed_now - datetime.timedelta(seconds=60)).isoformat(),
                "end_time": (fixed_now - datetime.timedelta(seconds=30)).isoformat(),
                "pre_buffer": 10,
                "post_buffer": 10,  # end_dt = fixed_now - 20s -> ready immediately, duration=50s
            },
            blocking=True,
        )
        await hass.async_block_till_done()

    assert [s for s in sleep_calls if s > 0] == []
    assert mock_exec.called
    args = mock_exec.call_args[0]
    assert args[args.index("-t") + 1] == "50"
    assert case3_file.exists()


@respx.mock
@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_capture_ai_media_success_with_mp4_and_frames_only(
    hass: HomeAssistant, init_integration: MockConfigEntry, tmp_path, monkeypatch
) -> None:
    """Test capture_ai_media single-pass FFmpeg args and response for both MP4 and frames-only modes."""
    import re
    from custom_components.hikvision_next import services as services_mod
    from custom_components.hikvision_next.const import ACTION_CAPTURE_AI_MEDIA

    monkeypatch.setattr(services_mod, "CAPTURE_MEDIA_ALLOWED_ROOTS", (str(tmp_path),))

    entity_id = "camera.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_101"
    out_dir = tmp_path / "camera"
    captured_args: list[tuple[str, ...]] = []

    async def fake_exec(*args, **kwargs):
        captured_args.append(args)
        # Create fake JPEGs and optional MP4 matching the passed FFmpeg args
        frame_pattern = next(a for a in args if a.endswith("_%02d.jpg"))
        for idx in range(1, 6):
            p = frame_pattern.replace("%02d", f"{idx:02d}")
            with open(p, "wb") as f:
                f.write(b"\xff\xd8\xff\xd9" + b"0" * 100)
        mp4_args = [a for a in args if a.endswith(".mp4")]
        if mp4_args:
            with open(mp4_args[0], "wb") as f:
                f.write(b"\x00\x00\x00\x18ftypmp42" + b"0" * 200)

        proc = MagicMock()
        proc.returncode = 0

        async def comm():
            return (b"", b"")

        proc.communicate = comm
        return proc

    with (
        patch("asyncio.create_subprocess_exec", side_effect=fake_exec),
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
    ):
        # Mode 1: Default with 2fps MP4 + default auto prefix
        resp = await hass.services.async_call(
            DOMAIN,
            ACTION_CAPTURE_AI_MEDIA,
            {
                ATTR_ENTITY_ID: entity_id,
                "output_dir": str(out_dir),
            },
            blocking=True,
            return_response=True,
        )

    assert resp["ok"] is True
    assert resp["entity_id"] == entity_id
    assert re.fullmatch(r"alert_1_\d{14}_[0-9a-f]{6}", resp["prefix"])
    assert resp["video_path"] == str(out_dir / f"{resp['prefix']}_2fps.mp4")
    assert resp["frame_count"] == 5
    assert len(resp["frame_paths"]) == 5
    assert resp["frame_paths"] == [
        str(out_dir / f"{resp['prefix']}_{i:02d}.jpg") for i in range(1, 6)
    ]
    assert resp["frames"] == [
        {
            "media_content_id": f"media-source://media_source/local/camera/{resp['prefix']}_{i:02d}.jpg",
            "media_content_type": "image/jpeg",
        }
        for i in range(1, 6)
    ]
    assert resp["elapsed_seconds"] >= 0

    args = list(captured_args[0])
    assert "-an" in args
    assert args.count("-map") == 2
    assert args.count("0:v:0") == 2
    assert args.count("-sn") == 2
    assert args.count("-dn") == 2
    assert "+discardcorrupt" in args
    assert "-showall" in args
    assert "nobuffer" not in args
    assert "setpts=PTS-STARTPTS,fps=1.0:round=down,scale=-2:640" in args
    assert "setpts=PTS-STARTPTS,fps=2.0:round=down,scale=-2:720" in args
    assert "libx264" in args
    assert "+faststart" in args
    assert any(a.endswith("_2fps.mp4") for a in args)

    # Mode 2: Frames-only (video_fps=0) with explicit prefix
    captured_args.clear()
    with (
        patch("asyncio.create_subprocess_exec", side_effect=fake_exec),
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
    ):
        resp2 = await hass.services.async_call(
            DOMAIN,
            ACTION_CAPTURE_AI_MEDIA,
            {
                ATTR_ENTITY_ID: entity_id,
                "output_dir": str(out_dir),
                "prefix": "custom_test_1",
                "video_fps": 0,
            },
            blocking=True,
            return_response=True,
        )

    assert resp2["ok"] is True
    assert resp2["prefix"] == "custom_test_1"
    assert resp2["video_path"] is None
    assert resp2["frame_count"] == 5
    args2 = list(captured_args[0])
    assert "libx264" not in args2
    assert not any(a.endswith(".mp4") for a in args2)

    # Mode 3: fold_panoramic=True folds AI JPEGs into 2-row Left-over-Right while keeping MP4 widescreen
    captured_args.clear()
    with (
        patch("asyncio.create_subprocess_exec", side_effect=fake_exec),
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
    ):
        resp3 = await hass.services.async_call(
            DOMAIN,
            ACTION_CAPTURE_AI_MEDIA,
            {
                ATTR_ENTITY_ID: entity_id,
                "output_dir": str(out_dir),
                "prefix": "fold_test_1",
                "frame_fps": 2,
                "frame_height": 720,
                "fold_panoramic": True,
            },
            blocking=True,
            return_response=True,
        )

    assert resp3["ok"] is True
    args3 = list(captured_args[0])
    assert any("split[l][r]" in a and "vstack=inputs=2" in a for a in args3)
    assert "setpts=PTS-STARTPTS,fps=2.0:round=down,scale=-2:720" in args3


@respx.mock
@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_capture_ai_media_path_and_prefix_validation(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """Test capture_ai_media rejects disallowed output_dir paths and unsafe prefixes."""
    from homeassistant.exceptions import HomeAssistantError
    from custom_components.hikvision_next.const import ACTION_CAPTURE_AI_MEDIA

    entity_id = "camera.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_101"

    for bad_dir in ("/etc", "/tmp/camera", "/media/../etc", "/media_evil/camera"):
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                DOMAIN,
                ACTION_CAPTURE_AI_MEDIA,
                {
                    ATTR_ENTITY_ID: entity_id,
                    "output_dir": bad_dir,
                },
                blocking=True,
                return_response=True,
            )

    for bad_prefix in ("../escape", "sub/dir", "bad prefix", ".hidden", "-leadingdash", "a" * 129):
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                DOMAIN,
                ACTION_CAPTURE_AI_MEDIA,
                {
                    ATTR_ENTITY_ID: entity_id,
                    "output_dir": "/media/camera",
                    "prefix": bad_prefix,
                },
                blocking=True,
                return_response=True,
            )

    # Multi-entity target must be rejected
    cam2 = "camera.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_201"
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            ACTION_CAPTURE_AI_MEDIA,
            {
                ATTR_ENTITY_ID: [entity_id, cam2],
                "output_dir": "/media/camera",
            },
            blocking=True,
            return_response=True,
        )


@respx.mock
@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_capture_ai_media_locking_same_vs_different_cameras(
    hass: HomeAssistant, init_integration: MockConfigEntry, tmp_path, monkeypatch
) -> None:
    """Test per-camera lock serializes same camera while running different cameras in parallel."""
    from custom_components.hikvision_next import services as services_mod
    from custom_components.hikvision_next.const import ACTION_CAPTURE_AI_MEDIA

    monkeypatch.setattr(services_mod, "CAPTURE_MEDIA_ALLOWED_ROOTS", (str(tmp_path),))

    cam1 = "camera.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_101"
    cam2 = "camera.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_201"
    out_dir = tmp_path / "camera"

    # 1. Same camera must serialize
    active_cam1 = 0
    max_concurrent_cam1 = 0

    async def fake_exec_same(*args, **kwargs):
        nonlocal active_cam1, max_concurrent_cam1
        active_cam1 += 1
        max_concurrent_cam1 = max(max_concurrent_cam1, active_cam1)
        await asyncio.sleep(0.05)
        frame_pattern = next(a for a in args if a.endswith("_%02d.jpg"))
        with open(frame_pattern.replace("%02d", "01"), "wb") as f:
            f.write(b"\xff\xd8\xff\xd9" + b"x" * 50)
        active_cam1 -= 1
        proc = MagicMock()
        proc.returncode = 0

        async def comm():
            return (b"", b"")

        proc.communicate = comm
        return proc

    with (
        patch("asyncio.create_subprocess_exec", side_effect=fake_exec_same),
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
    ):
        r1, r2 = await asyncio.gather(
            hass.services.async_call(
                DOMAIN,
                ACTION_CAPTURE_AI_MEDIA,
                {ATTR_ENTITY_ID: cam1, "output_dir": str(out_dir), "video_fps": 0},
                blocking=True,
                return_response=True,
            ),
            hass.services.async_call(
                DOMAIN,
                ACTION_CAPTURE_AI_MEDIA,
                {ATTR_ENTITY_ID: cam1, "output_dir": str(out_dir), "video_fps": 0},
                blocking=True,
                return_response=True,
            ),
        )

    assert r1["ok"] is True and r2["ok"] is True
    assert max_concurrent_cam1 == 1

    # 2. Different cameras run in parallel (verified via synchronization event)
    cam1_started = asyncio.Event()
    cam2_started = asyncio.Event()
    both_concurrent = False

    async def fake_exec_parallel(*args, **kwargs):
        nonlocal both_concurrent
        stream_arg = args[args.index("-i") + 1]
        if "/channels/101" in stream_arg:
            cam1_started.set()
            await asyncio.wait_for(cam2_started.wait(), timeout=2.0)
            both_concurrent = True
        else:
            cam2_started.set()
            await asyncio.wait_for(cam1_started.wait(), timeout=2.0)
        frame_pattern = next(a for a in args if a.endswith("_%02d.jpg"))
        with open(frame_pattern.replace("%02d", "01"), "wb") as f:
            f.write(b"\xff\xd8\xff\xd9" + b"x" * 50)
        proc = MagicMock()
        proc.returncode = 0

        async def comm():
            return (b"", b"")

        proc.communicate = comm
        return proc

    with (
        patch("asyncio.create_subprocess_exec", side_effect=fake_exec_parallel),
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
    ):
        r1, r2 = await asyncio.gather(
            hass.services.async_call(
                DOMAIN,
                ACTION_CAPTURE_AI_MEDIA,
                {ATTR_ENTITY_ID: cam1, "output_dir": str(out_dir), "video_fps": 0},
                blocking=True,
                return_response=True,
            ),
            hass.services.async_call(
                DOMAIN,
                ACTION_CAPTURE_AI_MEDIA,
                {ATTR_ENTITY_ID: cam2, "output_dir": str(out_dir), "video_fps": 0},
                blocking=True,
                return_response=True,
            ),
        )

    assert r1["ok"] is True and r2["ok"] is True
    assert both_concurrent is True


@respx.mock
@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_capture_ai_media_failure_timeout_and_zero_frames_cleanup(
    hass: HomeAssistant, init_integration: MockConfigEntry, tmp_path, monkeypatch, caplog
) -> None:
    """Test capture_ai_media cleans up partial files, redacts credentials, and returns ok=False."""
    import logging
    from custom_components.hikvision_next import services as services_mod
    from custom_components.hikvision_next.const import ACTION_CAPTURE_AI_MEDIA

    monkeypatch.setattr(services_mod, "CAPTURE_MEDIA_ALLOWED_ROOTS", (str(tmp_path),))
    caplog.set_level(logging.DEBUG)

    entity_id = "camera.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_101"
    out_dir = tmp_path / "camera"

    # 1. FFmpeg error with partial files and credentials in stderr
    async def fake_exec_fail(*args, **kwargs):
        frame_pattern = next(a for a in args if a.endswith("_%02d.jpg"))
        mp4_path = next(a for a in args if a.endswith(".mp4"))
        with open(frame_pattern.replace("%02d", "01"), "wb") as f:
            f.write(b"partial")
        with open(mp4_path, "wb") as f:
            f.write(b"partial")
        proc = MagicMock()
        proc.returncode = 1

        async def comm():
            return (
                b"",
                b"rtsp://u1:%2A%2A%2A@1.0.0.255:10554/Streaming/channels/101: Connection refused",
            )

        proc.communicate = comm
        return proc

    with (
        patch("asyncio.create_subprocess_exec", side_effect=fake_exec_fail),
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
    ):
        resp_fail = await hass.services.async_call(
            DOMAIN,
            ACTION_CAPTURE_AI_MEDIA,
            {ATTR_ENTITY_ID: entity_id, "output_dir": str(out_dir), "prefix": "fail_case"},
            blocking=True,
            return_response=True,
        )

    assert resp_fail["ok"] is False
    assert resp_fail["frame_count"] == 0
    assert resp_fail["frames"] == []
    assert resp_fail["frame_paths"] == []
    assert resp_fail["video_path"] is None
    assert "u1:%2A%2A%2A@" not in resp_fail["error"]
    assert "u1:%2A%2A%2A@" not in caplog.text
    assert "rtsp://[REDACTED]@1.0.0.255:10554" in caplog.text
    assert list(out_dir.glob("fail_case*")) == []

    # 2. FFmpeg timeout kills process and cleans up partials
    killed = False

    async def fake_exec_timeout(*args, **kwargs):
        frame_pattern = next(a for a in args if a.endswith("_%02d.jpg"))
        with open(frame_pattern.replace("%02d", "01"), "wb") as f:
            f.write(b"partial")
        proc = MagicMock()
        proc.returncode = None

        def kill():
            nonlocal killed
            killed = True

        async def wait():
            return -9

        async def comm():
            raise asyncio.TimeoutError

        proc.kill = kill
        proc.wait = wait
        proc.communicate = comm
        return proc

    with (
        patch("asyncio.create_subprocess_exec", side_effect=fake_exec_timeout),
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
    ):
        resp_timeout = await hass.services.async_call(
            DOMAIN,
            ACTION_CAPTURE_AI_MEDIA,
            {ATTR_ENTITY_ID: entity_id, "output_dir": str(out_dir), "prefix": "timeout_case", "timeout": 5},
            blocking=True,
            return_response=True,
        )

    assert killed is True
    assert resp_timeout["ok"] is False
    assert "timed out" in resp_timeout["error"]
    assert list(out_dir.glob("timeout_case*")) == []

    # 3. FFmpeg exits 0 but produces 0 frames
    async def fake_exec_zero(*args, **kwargs):
        mp4_path = next(a for a in args if a.endswith(".mp4"))
        with open(mp4_path, "wb") as f:
            f.write(b"orphan mp4")
        proc = MagicMock()
        proc.returncode = 0

        async def comm():
            return (b"", b"")

        proc.communicate = comm
        return proc

    with (
        patch("asyncio.create_subprocess_exec", side_effect=fake_exec_zero),
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
    ):
        resp_zero = await hass.services.async_call(
            DOMAIN,
            ACTION_CAPTURE_AI_MEDIA,
            {ATTR_ENTITY_ID: entity_id, "output_dir": str(out_dir), "prefix": "zero_case"},
            blocking=True,
            return_response=True,
        )

    assert resp_zero["ok"] is False
    assert "0 frames" in resp_zero["error"]
    assert list(out_dir.glob("zero_case*")) == []


@respx.mock
@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_capture_ai_media_missing_mp4_cancelled_symlink_and_prefix_isolation(
    hass: HomeAssistant, init_integration: MockConfigEntry, tmp_path, monkeypatch
) -> None:
    """Test missing/empty MP4 cleanup, CancelledError kill, symlink rejection, and strict prefix isolation."""
    from homeassistant.exceptions import HomeAssistantError
    from custom_components.hikvision_next import services as services_mod
    from custom_components.hikvision_next.const import ACTION_CAPTURE_AI_MEDIA

    allowed_root = tmp_path / "media"
    allowed_root.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    monkeypatch.setattr(services_mod, "CAPTURE_MEDIA_ALLOWED_ROOTS", (str(allowed_root),))

    entity_id = "camera.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_101"
    out_dir = allowed_root / "camera"
    out_dir.mkdir()

    # 1. Missing/empty MP4 when video_fps > 0 triggers cleanup and ok=False
    async def fake_exec_empty_mp4(*args, **kwargs):
        frame_pattern = next(a for a in args if a.endswith("_%02d.jpg"))
        mp4_path = next(a for a in args if a.endswith(".mp4"))
        with open(frame_pattern.replace("%02d", "01"), "wb") as f:
            f.write(b"\xff\xd8\xff\xd9" + b"x" * 50)
        # Empty 0-byte MP4
        with open(mp4_path, "wb"):
            pass
        proc = MagicMock()
        proc.returncode = 0

        async def comm():
            return (b"", b"")

        proc.communicate = comm
        return proc

    with (
        patch("asyncio.create_subprocess_exec", side_effect=fake_exec_empty_mp4),
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
    ):
        resp_empty_mp4 = await hass.services.async_call(
            DOMAIN,
            ACTION_CAPTURE_AI_MEDIA,
            {ATTR_ENTITY_ID: entity_id, "output_dir": str(out_dir), "prefix": "empty_mp4"},
            blocking=True,
            return_response=True,
        )

    assert resp_empty_mp4["ok"] is False
    assert "MP4" in resp_empty_mp4["error"]
    assert list(out_dir.glob("empty_mp4*")) == []

    # 2. CancelledError kills FFmpeg process and removes partial files
    cancelled_killed = False
    started_evt = asyncio.Event()

    async def fake_exec_cancel(*args, **kwargs):
        frame_pattern = next(a for a in args if a.endswith("_%02d.jpg"))
        with open(frame_pattern.replace("%02d", "01"), "wb") as f:
            f.write(b"partial")
        proc = MagicMock()
        proc.returncode = None

        def kill():
            nonlocal cancelled_killed
            cancelled_killed = True

        async def wait():
            return -9

        async def comm():
            started_evt.set()
            await asyncio.sleep(60)
            return (b"", b"")

        proc.kill = kill
        proc.wait = wait
        proc.communicate = comm
        return proc

    with (
        patch("asyncio.create_subprocess_exec", side_effect=fake_exec_cancel),
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
    ):
        task = asyncio.create_task(
            hass.services.async_call(
                DOMAIN,
                ACTION_CAPTURE_AI_MEDIA,
                {ATTR_ENTITY_ID: entity_id, "output_dir": str(out_dir), "prefix": "cancel_case"},
                blocking=True,
                return_response=True,
            )
        )
        await asyncio.wait_for(started_evt.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert cancelled_killed is True
    assert list(out_dir.glob("cancel_case*")) == []

    # 3. Symlinked output_dir pointing outside allowed_root is rejected
    symlink_dir = allowed_root / "escape_link"
    symlink_dir.symlink_to(outside_dir)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            DOMAIN,
            ACTION_CAPTURE_AI_MEDIA,
            {ATTR_ENTITY_ID: entity_id, "output_dir": str(symlink_dir), "prefix": "sym_dir"},
            blocking=True,
            return_response=True,
        )

    # 4. Symlinked frame inside output_dir pointing outside allowed_root is rejected
    outside_secret = outside_dir / "secret.jpg"
    outside_secret.write_bytes(b"\xff\xd8\xff\xd9secret")

    async def fake_exec_symlink_file(*args, **kwargs):
        frame_pattern = next(a for a in args if a.endswith("_%02d.jpg"))
        target = frame_pattern.replace("%02d", "01")
        import os
        os.symlink(outside_secret, target)
        proc = MagicMock()
        proc.returncode = 0

        async def comm():
            return (b"", b"")

        proc.communicate = comm
        return proc

    with (
        patch("asyncio.create_subprocess_exec", side_effect=fake_exec_symlink_file),
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
    ):
        with pytest.raises(HomeAssistantError, match="Unsafe symlink"):
            await hass.services.async_call(
                DOMAIN,
                ACTION_CAPTURE_AI_MEDIA,
                {ATTR_ENTITY_ID: entity_id, "output_dir": str(out_dir), "prefix": "sym_file", "video_fps": 0},
                blocking=True,
                return_response=True,
            )
    assert outside_secret.exists()  # outside target itself was not deleted

    # 5. Strict prefix isolation: sibling 'alert_1_extra_01.jpg' untouched, stale 'alert_1_99.jpg' cleaned before run
    sibling = out_dir / "alert_1_extra_01.jpg"
    sibling.write_bytes(b"\xff\xd8\xff\xd9sibling")
    stale = out_dir / "alert_1_99.jpg"
    stale.write_bytes(b"\xff\xd8\xff\xd9stale")

    async def fake_exec_strict(*args, **kwargs):
        frame_pattern = next(a for a in args if a.endswith("_%02d.jpg"))
        with open(frame_pattern.replace("%02d", "01"), "wb") as f:
            f.write(b"\xff\xd8\xff\xd9fresh")
        proc = MagicMock()
        proc.returncode = 0

        async def comm():
            return (b"", b"")

        proc.communicate = comm
        return proc

    with (
        patch("asyncio.create_subprocess_exec", side_effect=fake_exec_strict),
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
    ):
        resp_strict = await hass.services.async_call(
            DOMAIN,
            ACTION_CAPTURE_AI_MEDIA,
            {ATTR_ENTITY_ID: entity_id, "output_dir": str(out_dir), "prefix": "alert_1", "video_fps": 0},
            blocking=True,
            return_response=True,
        )

    assert resp_strict["ok"] is True
    assert resp_strict["frame_count"] == 1
    assert resp_strict["frame_paths"] == [str(out_dir / "alert_1_01.jpg")]
    assert sibling.exists()
    assert not stale.exists()


@respx.mock
@pytest.mark.parametrize("init_integration", ["DS-7608NXI-I2"], indirect=True)
async def test_extract_nvr_clip_by_time_timezones_and_bg_exception_redaction(
    hass: HomeAssistant, init_integration: MockConfigEntry, tmp_path, caplog
) -> None:
    """Test naive local, UTC, and offset-aware ISO timestamps plus background task exception redaction."""
    import datetime
    import logging
    from zoneinfo import ZoneInfo
    from homeassistant.util import dt as dt_util
    from custom_components.hikvision_next.const import ACTION_EXTRACT_NVR_CLIP_BY_TIME

    entity_id = "camera.ds_7608nxi_i0_0p_s0000000000ccrrj00000000wcvu_101"
    sydney_tz = ZoneInfo("Australia/Sydney")
    orig_tz = dt_util.DEFAULT_TIME_ZONE
    dt_util.set_default_time_zone(sydney_tz)
    caplog.set_level(logging.DEBUG)

    try:
        fixed_now = datetime.datetime(2026, 11, 27, 15, 0, 0, tzinfo=sydney_tz)
        seen_urls: list[str] = []

        async def fake_exec_ok(*args, **kwargs):
            seen_urls.append(args[args.index("-i") + 1])
            tmp_out = args[-1]
            with open(tmp_out, "wb") as f:
                f.write(b"0" * 2048)
            proc = MagicMock()
            proc.returncode = 0

            async def comm():
                return (b"", b"")

            proc.communicate = comm
            return proc

        cases = [
            # Naive local (Sydney 12:00:00 -> 12:00:30)
            ("2026-11-27T12:00:00", "2026-11-27T12:00:30", "20261127T120000Z", "20261127T120030Z"),
            # UTC Z (01:00:00Z -> Sydney 12:00:00)
            ("2026-11-27T01:00:00Z", "2026-11-27T01:00:30Z", "20261127T120000Z", "20261127T120030Z"),
            # Offset-aware (+02:00 -> 03:00+02:00 == 01:00Z == Sydney 12:00:00)
            ("2026-11-27T03:00:00+02:00", "2026-11-27T03:00:30+02:00", "20261127T120000Z", "20261127T120030Z"),
        ]

        with (
            patch("custom_components.hikvision_next.services.dt_util.now", return_value=fixed_now),
            patch("asyncio.create_subprocess_exec", side_effect=fake_exec_ok),
            patch("shutil.which", return_value="/usr/bin/ffmpeg"),
        ):
            for idx, (s_iso, e_iso, exp_s, exp_e) in enumerate(cases):
                seen_urls.clear()
                await hass.services.async_call(
                    DOMAIN,
                    ACTION_EXTRACT_NVR_CLIP_BY_TIME,
                    {
                        ATTR_ENTITY_ID: entity_id,
                        "filename": str(tmp_path / f"tz_{idx}.mp4"),
                        "start_time": s_iso,
                        "end_time": e_iso,
                        "pre_buffer": 0,
                        "post_buffer": 0,
                    },
                    blocking=True,
                )
                await hass.async_block_till_done()
                assert len(seen_urls) == 1
                assert f"starttime={exp_s}" in seen_urls[0]
                assert f"endtime={exp_e}" in seen_urls[0]

        # Background task unexpected exception is caught and redacted (no plaintext password leak)
        caplog.clear()

        async def fake_exec_boom(*args, **kwargs):
            raise RuntimeError(f"spawn failed for {args[args.index('-i') + 1]}")

        with (
            patch("custom_components.hikvision_next.services.dt_util.now", return_value=fixed_now),
            patch("asyncio.create_subprocess_exec", side_effect=fake_exec_boom),
            patch("shutil.which", return_value="/usr/bin/ffmpeg"),
        ):
            await hass.services.async_call(
                DOMAIN,
                ACTION_EXTRACT_NVR_CLIP_BY_TIME,
                {
                    ATTR_ENTITY_ID: entity_id,
                    "filename": str(tmp_path / "boom.mp4"),
                    "start_time": "2026-11-27T12:00:00",
                    "end_time": "2026-11-27T12:00:30",
                    "pre_buffer": 0,
                    "post_buffer": 0,
                },
                blocking=True,
            )
            await hass.async_block_till_done()

        assert "u1:%2A%2A%2A@" not in caplog.text
        assert "rtsp://[REDACTED]@1.0.0.255:10554" in caplog.text

        # CancelledError during NVR extraction kills FFmpeg and removes .tmp file
        nvr_killed = False
        nvr_started = asyncio.Event()
        cancel_file = tmp_path / "nvr_cancel.mp4"
        cancel_tmp = tmp_path / "nvr_cancel.mp4.tmp"

        async def fake_exec_nvr_cancel(*args, **kwargs):
            cancel_tmp.write_bytes(b"partial")
            proc = MagicMock()
            proc.returncode = None

            def kill():
                nonlocal nvr_killed
                nvr_killed = True

            async def wait():
                return -9

            async def comm():
                nvr_started.set()
                await asyncio.sleep(60)
                return (b"", b"")

            proc.kill = kill
            proc.wait = wait
            proc.communicate = comm
            return proc

        created_tasks: list[asyncio.Task] = []
        orig_create_task = hass.async_create_task

        def capture_task(coro, *args, **kwargs):
            t = orig_create_task(coro, *args, **kwargs)
            created_tasks.append(t)
            return t

        with (
            patch.object(hass, "async_create_task", side_effect=capture_task),
            patch("custom_components.hikvision_next.services.dt_util.now", return_value=fixed_now),
            patch("asyncio.create_subprocess_exec", side_effect=fake_exec_nvr_cancel),
            patch("shutil.which", return_value="/usr/bin/ffmpeg"),
        ):
            await hass.services.async_call(
                DOMAIN,
                ACTION_EXTRACT_NVR_CLIP_BY_TIME,
                {
                    ATTR_ENTITY_ID: entity_id,
                    "filename": str(cancel_file),
                    "start_time": "2026-11-27T12:00:00",
                    "end_time": "2026-11-27T12:00:30",
                    "pre_buffer": 0,
                    "post_buffer": 0,
                },
                blocking=True,
            )
            await asyncio.wait_for(nvr_started.wait(), timeout=2.0)
            assert created_tasks
            created_tasks[-1].cancel()
            with pytest.raises(asyncio.CancelledError):
                await created_tasks[-1]

        assert nvr_killed is True
        assert not cancel_tmp.exists()
    finally:
        dt_util.set_default_time_zone(orig_tz)
