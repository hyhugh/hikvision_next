"""Services for Hikvision Next integration."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import datetime
import inspect
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import time
import traceback
from typing import Any
from urllib.parse import quote, urlencode

from httpx import HTTPStatusError
import voluptuous as vol

from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, entity_registry as er, service
from homeassistant.util import dt as dt_util, slugify

from .const import (
    ACTION_CAPTURE_AI_MEDIA,
    ACTION_EXTRACT_NVR_CLIP,
    ACTION_EXTRACT_NVR_CLIP_BY_TIME,
    ACTION_ISAPI_REQUEST,
    ACTION_REBOOT,
    ATTR_CONFIG_ENTRY_ID,
    DOMAIN,
)
from .isapi import ISAPIForbiddenError, ISAPIUnauthorizedError

_LOGGER = logging.getLogger(__name__)

NVR_FLUSH_MARGIN_SECONDS = 20
NVR_MAX_FLUSH_WAIT_SECONDS = 45
MAX_STDERR_LOG_CHARS = 1500
CAPTURE_MEDIA_ALLOWED_ROOTS: tuple[str, ...] = ("/media",)

_SENSITIVE_URL_RE = re.compile(r"\b(rtsps?|https?)://[^/\s]+@", re.IGNORECASE)
_SAFE_PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

ACTION_ISAPI_REQUEST_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): str,
        vol.Required("method"): str,
        vol.Required("path"): str,
        vol.Optional("payload"): str,
    }
)

ACTION_EXTRACT_NVR_CLIP_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Required("filename"): cv.string,
        vol.Optional("duration", default=30): vol.Coerce(int),
        vol.Optional("lookback", default=10): vol.Coerce(int),
    }
)

ACTION_EXTRACT_NVR_CLIP_BY_TIME_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Required("filename"): cv.string,
        vol.Required("start_time"): cv.datetime,
        vol.Required("end_time"): cv.datetime,
        vol.Optional("pre_buffer", default=10): vol.Coerce(int),
        vol.Optional("post_buffer", default=20): vol.Coerce(int),
    }
)

ACTION_CAPTURE_AI_MEDIA_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Optional("output_dir", default="/media/camera"): cv.string,
        vol.Optional("prefix"): cv.string,
        vol.Optional("duration", default=5): vol.All(vol.Coerce(int), vol.Range(min=1, max=30)),
        vol.Optional("frame_fps", default=1.0): vol.All(vol.Coerce(float), vol.Range(min=0.2, max=4.0)),
        vol.Optional("frame_height", default=640): vol.All(vol.Coerce(int), vol.Range(min=240, max=1080)),
        vol.Optional("fold_panoramic", default=False): cv.boolean,
        vol.Optional("video_fps", default=2.0): vol.All(vol.Coerce(float), vol.Range(min=0.0, max=15.0)),
        vol.Optional("video_height", default=720): vol.All(vol.Coerce(int), vol.Range(min=240, max=1080)),
        vol.Optional("timeout"): vol.All(vol.Coerce(int), vol.Range(min=5, max=90)),
    }
)


def _redact_sensitive(text: str) -> str:
    """Strip userinfo credentials from RTSP/HTTP(S) URLs."""
    return _SENSITIVE_URL_RE.sub(r"\1://[REDACTED]@", text)


def _format_args_for_log(args: list[str]) -> list[str]:
    """Return a copy of command arguments with any embedded URL credentials redacted."""
    return [_redact_sensitive(str(arg)) for arg in args]


def _format_stderr(stderr: bytes | None, max_chars: int = MAX_STDERR_LOG_CHARS) -> str:
    """Decode, redact credentials, and cap FFmpeg stderr length."""
    if not stderr:
        return "No error message captured"
    text = _redact_sensitive(stderr.decode("utf-8", errors="replace").strip())
    if not text:
        return "No error message captured"
    if len(text) > max_chars:
        return f"...{text[-max_chars:]}"
    return text


async def _terminate_process(proc: Any) -> None:
    """Force-kill a subprocess and reap it cleanly."""
    with suppress(ProcessLookupError, OSError):
        proc.kill()
    with suppress(Exception):
        wait_res = proc.wait()
        if inspect.isawaitable(wait_res):
            await wait_res


async def _extract_entity_id(hass: HomeAssistant, call: ServiceCall, *, single_only: bool = False) -> str:
    """Extract the target entity_id from a service call across HA versions."""
    sig = inspect.signature(service.async_extract_entity_ids)
    if "service_call" in sig.parameters and "hass" not in sig.parameters:
        entity_ids = await service.async_extract_entity_ids(call)
    else:
        try:
            entity_ids = await service.async_extract_entity_ids(call)
        except TypeError:
            entity_ids = await service.async_extract_entity_ids(hass, call)

    if not entity_ids:
        raise HomeAssistantError("No entity_id provided in target.")
    if single_only and len(entity_ids) != 1:
        raise HomeAssistantError(
            f"Expected exactly one entity_id, got {len(entity_ids)}: {sorted(entity_ids)}"
        )
    return next(iter(entity_ids))


def _resolve_camera_stream(hass: HomeAssistant, entity_id: str):
    """Resolve (device, camera, stream_info) for a hikvision_next camera entity."""
    entity_registry = er.async_get(hass)
    entry = entity_registry.async_get(entity_id)
    if not entry:
        raise HomeAssistantError(f"Entity {entity_id} not found in registry")

    config_entry = hass.config_entries.async_get_entry(entry.config_entry_id)
    if not config_entry:
        raise HomeAssistantError(f"Config entry for {entity_id} not found")

    device = config_entry.runtime_data

    for camera in device.cameras:
        for stream in camera.streams:
            unique_id = slugify(f"{device.device_info.serial_no.lower()}_{stream.id}")
            if unique_id == entry.unique_id:
                return device, camera, stream

    raise HomeAssistantError(f"Could not find stream info for {entity_id}")


def _build_playback_url(device: Any, stream_info: Any, start_dt: datetime.datetime, end_dt: datetime.datetime) -> str:
    """Build Hikvision NVR RTSP playback URL for the given local datetime range."""
    start_time = start_dt.strftime("%Y%m%dT%H%M%SZ")
    end_time = end_dt.strftime("%Y%m%dT%H%M%SZ")

    u = quote(device.username, safe="")
    p = quote(device.password, safe="")
    query_string = urlencode({"starttime": start_time, "endtime": end_time})

    base_url = (
        f"rtsp://{u}:{p}@{device.device_info.ip_address}:{device.protocols.rtsp_port}"
        f"/Streaming/tracks/{stream_info.id}"
    )
    return f"{base_url}?{query_string}"


def _ensure_parent_dir(filename: str) -> None:
    """Create parent directory for filename if it does not exist (runs in executor)."""
    dirname = os.path.dirname(filename)
    if dirname:
        os.makedirs(dirname, exist_ok=True)


def _remove_file_if_exists(filepath: str) -> None:
    """Remove a file if it exists, suppressing OS errors (runs in executor)."""
    with suppress(OSError):
        if os.path.exists(filepath):
            os.remove(filepath)


def _finalize_nvr_clip(tmp_filename: str, filename: str, returncode: int | None) -> tuple[int, bool, str | None]:
    """Check extracted NVR clip size, atomically rename on success, or remove failed tmp (runs in executor)."""
    file_size = os.path.getsize(tmp_filename) if os.path.exists(tmp_filename) else 0
    if returncode == 0 and file_size > 1000:
        try:
            os.rename(tmp_filename, filename)
            return file_size, True, None
        except OSError as err:
            return file_size, False, _redact_sensitive(str(err))
    _remove_file_if_exists(tmp_filename)
    return file_size, False, None


def _frame_filename_regex(prefix: str) -> re.Pattern[str]:
    """Return a strict filename regex matching only frames produced for prefix."""
    return re.compile(rf"^{re.escape(prefix)}_\d+\.jpg$")


def _validate_output_dir(output_dir: str) -> tuple[Path, Path]:
    """Resolve and ensure output_dir stays within CAPTURE_MEDIA_ALLOWED_ROOTS (runs in executor)."""
    if not output_dir or not output_dir.strip():
        raise HomeAssistantError("output_dir must not be empty")
    resolved = Path(output_dir).resolve()
    for root in CAPTURE_MEDIA_ALLOWED_ROOTS:
        allowed_root = Path(root).resolve()
        try:
            resolved.relative_to(allowed_root)
            return resolved, allowed_root
        except ValueError:
            continue
    raise HomeAssistantError(
        f"output_dir '{output_dir}' must resolve within allowed media directories: {CAPTURE_MEDIA_ALLOWED_ROOTS}"
    )


def _validate_prefix(prefix: str) -> str:
    """Validate that prefix is a safe single filename component."""
    if not prefix or ".." in prefix or not _SAFE_PREFIX_RE.fullmatch(prefix):
        raise HomeAssistantError(
            f"Invalid prefix '{prefix}': must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,127}}$ without '..'"
        )
    return prefix


def _prepare_capture_dir(output_dir: Path, prefix: str, stale_video_path: Path) -> None:
    """Ensure capture output directory exists and clean any stale files for prefix (runs in executor)."""
    output_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_partial_files(output_dir, prefix, stale_video_path)


def _cleanup_partial_files(output_dir: Path, prefix: str, video_file_path: Path | None) -> None:
    """Remove any JPEG/MP4 files strictly matching prefix (runs in executor)."""
    frame_re = _frame_filename_regex(prefix)
    with suppress(OSError):
        if output_dir.is_dir():
            for entry in output_dir.iterdir():
                if frame_re.fullmatch(entry.name):
                    with suppress(OSError):
                        entry.unlink()
    if video_file_path is not None:
        with suppress(OSError):
            if video_file_path.exists() or video_file_path.is_symlink():
                video_file_path.unlink()


def _is_within_root(path: Path, allowed_root: Path) -> bool:
    """Return True if path resolves within allowed_root (runs in executor)."""
    try:
        path.resolve().relative_to(allowed_root)
        return True
    except (OSError, ValueError):
        return False


def _collect_capture_outputs(
    output_dir: Path,
    allowed_root: Path,
    prefix: str,
    video_file_path: Path | None,
) -> tuple[list[str], list[dict[str, str]], bool, bool]:
    """Collect sorted frames and validate optional MP4 strictly within allowed_root (runs in executor).

    Returns (frame_paths, frames, video_ok, unsafe_symlink_detected).
    """
    frame_re = _frame_filename_regex(prefix)
    matched: list[Path] = []
    if output_dir.is_dir():
        for entry in output_dir.iterdir():
            if not frame_re.fullmatch(entry.name):
                continue
            if not _is_within_root(entry, allowed_root):
                return [], [], False, True
            if entry.is_file() and entry.stat().st_size > 0:
                matched.append(entry)

    matched.sort(key=lambda p: p.name)
    frame_paths: list[str] = []
    frames: list[dict[str, str]] = []
    for frame_path in matched:
        resolved_frame = frame_path.resolve()
        rel = resolved_frame.relative_to(allowed_root)
        frame_paths.append(str(frame_path))
        frames.append(
            {
                "media_content_id": f"media-source://media_source/local/{rel.as_posix()}",
                "media_content_type": "image/jpeg",
            }
        )

    video_ok = True
    if video_file_path is not None:
        if video_file_path.exists() or video_file_path.is_symlink():
            if not _is_within_root(video_file_path, allowed_root):
                return [], [], False, True
            video_ok = video_file_path.is_file() and video_file_path.stat().st_size > 0
        else:
            video_ok = False

    return frame_paths, frames, video_ok, False


def setup_services(hass: HomeAssistant) -> None:
    """Set up the services for the Hikvision component."""
    _extract_lock = asyncio.Lock()
    _capture_locks: dict[str, asyncio.Lock] = {}

    async def handle_reboot(call: ServiceCall):
        """Handle the reboot action call."""
        entry_id = call.data.get(ATTR_CONFIG_ENTRY_ID)
        entry = hass.config_entries.async_get_entry(entry_id)
        device = entry.runtime_data
        try:
            await device.reboot()
        except (HTTPStatusError, ISAPIForbiddenError, ISAPIUnauthorizedError) as ex:
            raise HomeAssistantError(ex.response.content) from ex

    async def handle_isapi_request(call: ServiceCall) -> ServiceResponse:
        """Handle the custom ISAPI request action call."""
        entry_id = call.data.get(ATTR_CONFIG_ENTRY_ID)
        entry = hass.config_entries.async_get_entry(entry_id)
        device = entry.runtime_data
        method = call.data.get("method", "POST")
        path = call.data["path"].strip("/")
        payload = call.data.get("payload")
        try:
            response = await device.request(method, path, present="xml", data=payload)
        except (HTTPStatusError, ISAPIForbiddenError, ISAPIUnauthorizedError) as ex:
            if isinstance(ex.response.content, bytes):
                response = ex.response.content.decode("utf-8")
            else:
                response = ex.response.content
        return {"data": response.replace("\r", "")}

    async def _wait_for_nvr_process(proc: Any, entity_id: str, filename: str, tmp_filename: str, max_wait: int) -> bool:
        """Wait for an NVR clip FFmpeg subprocess, rename on success, and log redacted errors."""
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=max_wait)
        except asyncio.CancelledError:
            _LOGGER.warning("NVR clip extraction for %s cancelled. Force killing FFmpeg.", entity_id)
            await _terminate_process(proc)
            await hass.async_add_executor_job(_remove_file_if_exists, tmp_filename)
            raise
        except asyncio.TimeoutError:
            _LOGGER.error(
                "NVR clip extraction for %s timed out after %s seconds. Force killing FFmpeg.",
                entity_id,
                max_wait,
            )
            await _terminate_process(proc)
            await hass.async_add_executor_job(_remove_file_if_exists, tmp_filename)
            return False

        returncode = proc.returncode
        file_size, renamed_ok, rename_err = await hass.async_add_executor_job(
            _finalize_nvr_clip, tmp_filename, filename, returncode
        )

        if renamed_ok:
            _LOGGER.info(
                "Successfully finished NVR clip extraction for %s to %s (Size: %s bytes)",
                entity_id,
                filename,
                file_size,
            )
            return True

        if rename_err is not None:
            _LOGGER.error(
                "Failed to rename temporary clip file %s to %s: %s",
                tmp_filename,
                filename,
                rename_err,
            )
            return False

        error_msg = _format_stderr(stderr)
        status_msg = "failed" if returncode != 0 else "produced an empty file"
        _LOGGER.error(
            "NVR clip extraction %s for %s. Return code: %s, File size: %s bytes. Error: %s",
            status_msg,
            entity_id,
            returncode,
            file_size,
            error_msg,
        )
        return False

    async def handle_extract_nvr_clip(call: ServiceCall):
        """Handle the extract NVR clip action call."""
        try:
            entity_id = await _extract_entity_id(hass, call)
            filename = call.data["filename"]
            duration = call.data["duration"]
            lookback = call.data["lookback"]

            if duration > 600:
                _LOGGER.warning(
                    "Requested duration (%s) exceeds maximum limit of 600 seconds. Clipping to 600 seconds.",
                    duration,
                )
                duration = 600

            device, _, stream_info = _resolve_camera_stream(hass, entity_id)

            # Calculate local timestamps (Hikvision NVRs expect local time digits despite the Z suffix)
            trigger_time = dt_util.as_local(dt_util.now())
            start_dt = trigger_time - datetime.timedelta(seconds=lookback)
            end_dt = start_dt + datetime.timedelta(seconds=duration)
            playback_url = _build_playback_url(device, stream_info, start_dt, end_dt)

            await hass.async_add_executor_job(_ensure_parent_dir, filename)

            ffmpeg_bin = await hass.async_add_executor_job(shutil.which, "ffmpeg")
            if not ffmpeg_bin:
                raise HomeAssistantError("ffmpeg binary not found")

            tmp_filename = f"{filename}.tmp"
            args = [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-rtsp_transport",
                "tcp",
                "-rtsp_flags",
                "prefer_tcp",
                "-timeout",
                "10000000",
                "-i",
                playback_url,
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-t",
                str(duration),
                "-f",
                "mp4",
                tmp_filename,
            ]

            _LOGGER.debug("Starting NVR clip extraction with arguments: %s", _format_args_for_log(args))

            async def run_extraction_task():
                try:
                    async with _extract_lock:
                        max_retries = 3
                        for attempt in range(max_retries):
                            process = await asyncio.create_subprocess_exec(
                                *args,
                                stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.PIPE,
                            )
                            if attempt == 0:
                                _LOGGER.info("Started NVR clip extraction for %s to %s", entity_id, filename)
                            else:
                                _LOGGER.info(
                                    "Retrying NVR clip extraction (Attempt %s/%s) for %s",
                                    attempt + 1,
                                    max_retries,
                                    entity_id,
                                )

                            max_wait_time = (duration * 2) + 120
                            success = await _wait_for_nvr_process(
                                process, entity_id, filename, tmp_filename, max_wait_time
                            )
                            if success:
                                break
                            if attempt < max_retries - 1:
                                await asyncio.sleep(5)
                        else:
                            _LOGGER.error(
                                "NVR clip extraction ultimately failed for %s after %s attempts.",
                                entity_id,
                                max_retries,
                            )
                except asyncio.CancelledError:
                    raise
                except Exception as ex:  # pylint: disable=broad-except
                    _LOGGER.error(
                        "Unexpected error in extract_nvr_clip background task for %s: %s",
                        entity_id,
                        _redact_sensitive(str(ex)),
                    )

            hass.async_create_task(run_extraction_task())

        except HomeAssistantError:
            raise
        except Exception as ex:
            safe_ex = _redact_sensitive(str(ex))
            safe_tb = _redact_sensitive(traceback.format_exc())
            _LOGGER.error("Fatal error in extract_nvr_clip service: %s\n%s", safe_ex, safe_tb)
            raise HomeAssistantError(f"Failed to extract NVR clip: {safe_ex}") from ex

    async def handle_extract_nvr_clip_by_time(call: ServiceCall):
        """Handle the extract NVR clip by time action call."""
        try:
            entity_id = await _extract_entity_id(hass, call)
            filename = call.data["filename"]
            start_time_raw = call.data["start_time"]
            end_time_raw = call.data["end_time"]
            pre_buffer = call.data["pre_buffer"]
            post_buffer = call.data["post_buffer"]

            device, _, stream_info = _resolve_camera_stream(hass, entity_id)

            start_dt = dt_util.as_local(start_time_raw) - datetime.timedelta(seconds=pre_buffer)
            end_dt = dt_util.as_local(end_time_raw) + datetime.timedelta(seconds=post_buffer)
            duration = int((end_dt - start_dt).total_seconds())

            if duration <= 0:
                raise HomeAssistantError("Calculated duration is less than or equal to 0 seconds")
            if duration > 600:
                _LOGGER.warning(
                    "Calculated duration (%s) exceeds maximum limit of 600 seconds. Clipping to 600 seconds.",
                    duration,
                )
                duration = 600
                end_dt = start_dt + datetime.timedelta(seconds=duration)

            await hass.async_add_executor_job(_ensure_parent_dir, filename)

            ffmpeg_bin = await hass.async_add_executor_job(shutil.which, "ffmpeg")
            if not ffmpeg_bin:
                raise HomeAssistantError("ffmpeg binary not found")

            tmp_filename = f"{filename}.tmp"

            async def run_extraction_task():
                try:
                    now = dt_util.as_local(dt_util.now())
                    target_ready_time = end_dt + datetime.timedelta(seconds=NVR_FLUSH_MARGIN_SECONDS)
                    wait_needed = (target_ready_time - now).total_seconds()
                    if wait_needed > 0:
                        sleep_seconds = min(wait_needed, NVR_MAX_FLUSH_WAIT_SECONDS)
                        _LOGGER.debug(
                            "Waiting %.1fs before extracting NVR clip for %s so recording flushes (end_dt=%s)",
                            sleep_seconds,
                            entity_id,
                            end_dt.isoformat(),
                        )
                        await asyncio.sleep(sleep_seconds)

                    now = dt_util.as_local(dt_util.now())
                    latest_safe_end = now - datetime.timedelta(seconds=NVR_FLUSH_MARGIN_SECONDS)
                    effective_end_dt = end_dt
                    effective_duration = duration
                    if effective_end_dt > latest_safe_end:
                        _LOGGER.warning(
                            "Clamping NVR clip end_dt for %s from %s to %s to respect %ss flush margin",
                            entity_id,
                            effective_end_dt.isoformat(),
                            latest_safe_end.isoformat(),
                            NVR_FLUSH_MARGIN_SECONDS,
                        )
                        effective_end_dt = latest_safe_end
                        effective_duration = int((effective_end_dt - start_dt).total_seconds())
                        if effective_duration <= 0:
                            _LOGGER.warning(
                                "Aborting NVR clip extraction for %s: clamped duration is %ss (start_dt=%s, end_dt=%s)",
                                entity_id,
                                effective_duration,
                                start_dt.isoformat(),
                                effective_end_dt.isoformat(),
                            )
                            return

                    playback_url = _build_playback_url(device, stream_info, start_dt, effective_end_dt)
                    args = [
                        ffmpeg_bin,
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-y",
                        "-rtsp_transport",
                        "tcp",
                        "-rtsp_flags",
                        "prefer_tcp",
                        "-timeout",
                        "10000000",
                        "-i",
                        playback_url,
                        "-c:v",
                        "copy",
                        "-c:a",
                        "aac",
                        "-t",
                        str(effective_duration),
                        "-f",
                        "mp4",
                        tmp_filename,
                    ]
                    _LOGGER.debug(
                        "Starting NVR clip extraction by time with arguments: %s",
                        _format_args_for_log(args),
                    )

                    async with _extract_lock:
                        max_retries = 3
                        for attempt in range(max_retries):
                            process = await asyncio.create_subprocess_exec(
                                *args,
                                stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.PIPE,
                            )
                            if attempt == 0:
                                _LOGGER.info("Started NVR clip extraction for %s to %s", entity_id, filename)
                            else:
                                _LOGGER.info(
                                    "Retrying NVR clip extraction (Attempt %s/%s) for %s",
                                    attempt + 1,
                                    max_retries,
                                    entity_id,
                                )

                            max_wait_time = (effective_duration * 2) + 120
                            success = await _wait_for_nvr_process(
                                process, entity_id, filename, tmp_filename, max_wait_time
                            )
                            if success:
                                break
                            if attempt < max_retries - 1:
                                await asyncio.sleep(10)
                        else:
                            _LOGGER.error(
                                "NVR clip extraction ultimately failed for %s after %s attempts.",
                                entity_id,
                                max_retries,
                            )
                except asyncio.CancelledError:
                    raise
                except Exception as ex:  # pylint: disable=broad-except
                    _LOGGER.error(
                        "Unexpected error in extract_nvr_clip_by_time background task for %s: %s",
                        entity_id,
                        _redact_sensitive(str(ex)),
                    )

            hass.async_create_task(run_extraction_task())

        except HomeAssistantError:
            raise
        except Exception as ex:
            safe_ex = _redact_sensitive(str(ex))
            safe_tb = _redact_sensitive(traceback.format_exc())
            _LOGGER.error("Fatal error in extract_nvr_clip_by_time service: %s\n%s", safe_ex, safe_tb)
            raise HomeAssistantError(f"Failed to extract NVR clip: {safe_ex}") from ex

    async def handle_capture_ai_media(call: ServiceCall) -> ServiceResponse:
        """Capture JPEG frames and optional low-FPS MP4 in a single FFmpeg pass."""
        started = time.monotonic()

        entity_id = await _extract_entity_id(hass, call, single_only=True)
        device, camera, stream_info = _resolve_camera_stream(hass, entity_id)

        resolved_output_dir, allowed_root = await hass.async_add_executor_job(
            _validate_output_dir, call.data["output_dir"]
        )
        raw_prefix = call.data.get("prefix")
        if raw_prefix is not None:
            prefix = _validate_prefix(raw_prefix)
        else:
            timestamp = dt_util.as_local(dt_util.now()).strftime("%Y%m%d%H%M%S")
            prefix = f"alert_{camera.id}_{timestamp}_{secrets.token_hex(3)}"

        duration: int = call.data["duration"]
        frame_fps: float = call.data["frame_fps"]
        frame_height: int = call.data["frame_height"]
        fold_panoramic: bool = call.data["fold_panoramic"]
        video_fps: float = call.data["video_fps"]
        video_height: int = call.data["video_height"]
        timeout: int = call.data.get("timeout") or min(90, max(5, duration + 20))

        ffmpeg_bin = await hass.async_add_executor_job(shutil.which, "ffmpeg")
        if not ffmpeg_bin:
            raise HomeAssistantError("ffmpeg binary not found")

        stream_url = device.get_stream_source(stream_info)
        frame_pattern = str(resolved_output_dir / f"{prefix}_%02d.jpg")
        default_video_path = resolved_output_dir / f"{prefix}_2fps.mp4"
        video_file_path: Path | None = default_video_path if video_fps > 0 else None

        frame_vf = f"setpts=PTS-STARTPTS,fps={frame_fps}:round=down,scale=-2:{frame_height}"
        if fold_panoramic:
            frame_vf = (
                f"{frame_vf},split[l][r];"
                "[l]crop=floor(iw*0.55/2)*2:ih:0:0[lt];"
                "[r]crop=floor(iw*0.55/2)*2:ih:iw-floor(iw*0.55/2)*2:0[rb];"
                "[lt][rb]vstack=inputs=2"
            )

        args = [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-fflags",
            "nobuffer",
            "-probesize",
            "500000",
            "-analyzeduration",
            "500000",
            "-rtsp_transport",
            "tcp",
            "-rtsp_flags",
            "prefer_tcp",
            "-timeout",
            "10000000",
            "-i",
            stream_url,
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-t",
            str(duration),
            "-vf",
            frame_vf,
            "-q:v",
            "3",
            frame_pattern,
        ]
        if video_file_path is not None:
            args.extend(
                [
                    "-map",
                    "0:v:0",
                    "-an",
                    "-sn",
                    "-dn",
                    "-t",
                    str(duration),
                    "-vf",
                    f"setpts=PTS-STARTPTS,fps={video_fps}:round=down,scale=-2:{video_height}",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "ultrafast",
                    "-tune",
                    "zerolatency",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    str(video_file_path),
                ]
            )

        def _error_response(error_msg: str) -> ServiceResponse:
            return {
                "ok": False,
                "entity_id": entity_id,
                "prefix": prefix,
                "video_path": None,
                "frames": [],
                "frame_paths": [],
                "frame_count": 0,
                "elapsed_seconds": round(time.monotonic() - started, 2),
                "error": error_msg,
            }

        camera_lock = _capture_locks.setdefault(entity_id, asyncio.Lock())
        async with camera_lock:
            await hass.async_add_executor_job(
                _prepare_capture_dir, resolved_output_dir, prefix, default_video_path
            )
            _LOGGER.debug(
                "Starting capture_ai_media for %s with arguments: %s",
                entity_id,
                _format_args_for_log(args),
            )
            try:
                process = await asyncio.create_subprocess_exec(
                    *args,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
            except OSError as ex:
                safe_err = _redact_sensitive(str(ex))
                _LOGGER.error("Failed to launch FFmpeg for capture_ai_media on %s: %s", entity_id, safe_err)
                await hass.async_add_executor_job(_cleanup_partial_files, resolved_output_dir, prefix, video_file_path)
                return _error_response(f"Failed to start FFmpeg: {safe_err}")

            try:
                _, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
            except asyncio.CancelledError:
                _LOGGER.warning("capture_ai_media for %s cancelled. Force killing FFmpeg.", entity_id)
                await _terminate_process(process)
                await hass.async_add_executor_job(_cleanup_partial_files, resolved_output_dir, prefix, video_file_path)
                raise
            except asyncio.TimeoutError:
                _LOGGER.error(
                    "capture_ai_media for %s timed out after %ss. Force killing FFmpeg.",
                    entity_id,
                    timeout,
                )
                await _terminate_process(process)
                await hass.async_add_executor_job(_cleanup_partial_files, resolved_output_dir, prefix, video_file_path)
                return _error_response(f"FFmpeg timed out after {timeout}s")

            if process.returncode != 0:
                stderr_text = _format_stderr(stderr)
                _LOGGER.error(
                    "capture_ai_media failed for %s (rc=%s): %s",
                    entity_id,
                    process.returncode,
                    stderr_text,
                )
                await hass.async_add_executor_job(_cleanup_partial_files, resolved_output_dir, prefix, video_file_path)
                return _error_response(f"FFmpeg exited with code {process.returncode}: {stderr_text}")

            frame_paths, frames, video_ok, unsafe_symlink = await hass.async_add_executor_job(
                _collect_capture_outputs, resolved_output_dir, allowed_root, prefix, video_file_path
            )
            if unsafe_symlink:
                _LOGGER.error(
                    "capture_ai_media rejected unsafe symlink outside allowed media root for %s",
                    entity_id,
                )
                await hass.async_add_executor_job(_cleanup_partial_files, resolved_output_dir, prefix, video_file_path)
                raise HomeAssistantError("Unsafe symlink detected in capture output directory")

            if not frame_paths:
                stderr_text = _format_stderr(stderr)
                _LOGGER.error(
                    "capture_ai_media produced 0 frames for %s. Stderr: %s",
                    entity_id,
                    stderr_text,
                )
                await hass.async_add_executor_job(_cleanup_partial_files, resolved_output_dir, prefix, video_file_path)
                return _error_response("FFmpeg produced 0 frames")

            if not video_ok:
                stderr_text = _format_stderr(stderr)
                _LOGGER.error(
                    "capture_ai_media did not produce expected MP4 for %s. Stderr: %s",
                    entity_id,
                    stderr_text,
                )
                await hass.async_add_executor_job(_cleanup_partial_files, resolved_output_dir, prefix, video_file_path)
                return _error_response("FFmpeg did not produce expected MP4 output")

            elapsed = round(time.monotonic() - started, 2)
            _LOGGER.info(
                "capture_ai_media succeeded for %s: %s frames, video=%s in %.2fs",
                entity_id,
                len(frame_paths),
                str(video_file_path) if video_file_path else None,
                elapsed,
            )
            return {
                "ok": True,
                "entity_id": entity_id,
                "prefix": prefix,
                "video_path": str(video_file_path) if video_file_path is not None else None,
                "frames": frames,
                "frame_paths": frame_paths,
                "frame_count": len(frame_paths),
                "elapsed_seconds": elapsed,
            }

    hass.services.async_register(
        DOMAIN,
        ACTION_REBOOT,
        handle_reboot,
    )
    hass.services.async_register(
        DOMAIN,
        ACTION_ISAPI_REQUEST,
        handle_isapi_request,
        schema=ACTION_ISAPI_REQUEST_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        ACTION_EXTRACT_NVR_CLIP,
        handle_extract_nvr_clip,
        schema=ACTION_EXTRACT_NVR_CLIP_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        ACTION_EXTRACT_NVR_CLIP_BY_TIME,
        handle_extract_nvr_clip_by_time,
        schema=ACTION_EXTRACT_NVR_CLIP_BY_TIME_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        ACTION_CAPTURE_AI_MEDIA,
        handle_capture_ai_media,
        schema=ACTION_CAPTURE_AI_MEDIA_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
