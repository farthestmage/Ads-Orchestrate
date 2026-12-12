"""Bounded reads from the shipped creative media directory."""

from __future__ import annotations

import base64
import io
import re
import shutil
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

LONGEST_SIDE = 768
FRAMES_PER_WINDOW = 4
VIDEO_SUFFIXES = {".mp4", ".mov", ".webm", ".m4v"}
IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}


class MediaError(ValueError):
    pass


@dataclass(frozen=True)
class Window:
    delivery_id: str
    start_ms: int
    end_ms: int
    source_ids: tuple[str, ...]


def played_windows(deliveries: list[dict], segments_by_delivery: dict[str, list[dict]]) -> list[Window]:
    windows = []
    for delivery in deliveries:
        did = delivery["delivery_id"]
        segments = sorted(segments_by_delivery.get(did, []), key=lambda s: s["segment_start_ms"])
        for segment in segments:
            start, end = segment["segment_start_ms"], segment["segment_end_ms"]
            if not 0 <= start < end:
                continue
            source = segment["segment_report_id"]
            if windows and windows[-1].delivery_id == did and start <= windows[-1].end_ms:
                prev = windows.pop()
                windows.append(Window(did, prev.start_ms, max(prev.end_ms, end), (*prev.source_ids, source)))
            else:
                windows.append(Window(did, start, end, (source,)))
    return windows


def asset_paths(dataset: Path, media_path: str) -> list[Path]:
    root = (dataset / "media").resolve()
    paths = []
    for raw_path in media_path.splitlines():
        if not raw_path.strip():
            continue
        path = (dataset / raw_path.strip()).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise MediaError("Creative asset is missing or outside the dataset media directory")
        if path.suffix.lower() not in IMAGE_SUFFIXES | VIDEO_SUFFIXES:
            raise MediaError("Unsupported creative asset type")
        paths.append(path)
    return paths


def image_part(raw: bytes, *, crop_pct: int | None = None) -> dict:
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with Image.open(io.BytesIO(raw)) as source:
            out = ImageOps.exif_transpose(source).convert("RGB")
            if crop_pct is not None:
                out = out.crop((0, 0, out.width, max(1, out.height * crop_pct // 100)))
            out.thumbnail((LONGEST_SIDE, LONGEST_SIDE), Image.Resampling.LANCZOS)
            buffer = io.BytesIO()
            out.save(buffer, format="JPEG", quality=80, optimize=True)
    except (OSError, UnidentifiedImageError) as exc:
        raise MediaError("Creative image could not be decoded") from exc
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + encoded}}


def _ffmpeg() -> str:
    binary = shutil.which("ffmpeg")
    if binary is None:
        raise MediaError("Install ffmpeg and make it available on PATH for video inspection")
    return binary


@lru_cache(maxsize=96)
def duration_ms(path: Path) -> int:
    probe = shutil.which("ffprobe")
    try:
        if probe:
            result = subprocess.run(
                [probe, "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
                capture_output=True, text=True, check=True, timeout=15,
            )
            return round(float(result.stdout.strip()) * 1000)
        result = subprocess.run([_ffmpeg(), "-hide_banner", "-i", str(path)],
                                capture_output=True, text=True, timeout=15)
        match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", result.stderr)
        if match:
            h, m, s = map(float, match.groups())
            return round((3600 * h + 60 * m + s) * 1000)
    except MediaError:
        raise
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise MediaError("Video duration could not be read") from exc
    raise MediaError("Video duration could not be read")


@lru_cache(maxsize=240)
def video_frame(path: Path, at_ms: int) -> dict:
    try:
        result = subprocess.run(
            [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-ss", f"{at_ms / 1000:.3f}",
             "-i", str(path), "-map", "0:v:0", "-frames:v", "1", "-an",
             "-c:v", "mjpeg", "-f", "image2pipe", "pipe:1"],
            capture_output=True, check=True, timeout=15,
        )
    except MediaError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        raise MediaError("Video frame could not be extracted") from exc
    if not result.stdout:
        raise MediaError("Video window did not contain a decodable frame")
    return image_part(result.stdout)


def text_part(text: str) -> dict:
    return {"type": "text", "text": text}


def describe_window(window: Window) -> str:
    return f"{window.delivery_id} {window.start_ms / 1000:.3f}–{window.end_ms / 1000:.3f}s"


def creative_media(
    paths: list[Path], windows: list[Window], *,
    crop_pct: int | None = None, at_ms: int | None = None, one_per_window: bool = False,
) -> list[dict]:
    """Encode all stills in carousel order and sample each visible playback window."""
    parts: list[dict] = []
    for index, path in enumerate(paths, 1):
        if path.suffix.lower() in IMAGE_SUFFIXES:
            raw = path.read_bytes()
            parts.extend((text_part(f"Image {index}, full artwork"), image_part(raw)))
            if crop_pct is not None:
                parts.extend((text_part(f"Image {index}, approved top {crop_pct}% preview"), image_part(raw, crop_pct=crop_pct)))
            continue
        duration = duration_ms(path)
        for window in windows or [Window("full asset preview", 0, duration, ())]:
            end = min(window.end_ms, duration)
            start = window.start_ms
            if start >= end or window.end_ms > duration + 250:
                raise MediaError("Recorded playback window cannot be inspected in the supplied video")
            parts.append(text_part(
                f"Video {index}, total length {duration / 1000:.3f}s. "
                f"Window {describe_window(window)}. Sources: {', '.join(window.source_ids)}."
            ))
            if at_ms is not None:
                if not start <= at_ms < end:
                    continue
                stamps = [at_ms]
            else:
                count = 1 if one_per_window else FRAMES_PER_WINDOW
                stamps = [start + (end - start) * (2 * i + 1) // (2 * count) for i in range(count)]
            for stamp in dict.fromkeys(stamps):
                parts.extend((text_part(f"Video {index}, frame at {stamp / 1000:.3f}s"), video_frame(path, stamp)))
    return parts
