"""
How a connection publishes: the room's settings from its grant, with the
options of one publish() call over them. The transport turns these plans into
its own publish options. A field left None isn't set, which is how servers
without media settings behave.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

from ._errors import DroidHubError

# Landscape size of each resolution; a portrait source swaps them.
RESOLUTION_SIZE = {
    "360p": (640, 360),
    "480p": (854, 480),
    "540p": (960, 540),
    "720p": (1280, 720),
    "1080p": (1920, 1080),
    "1440p": (2560, 1440),
    "2160p": (3840, 2160),
}

# Kbps at 30 fps for each resolution: the platform's "auto" bitrate.
VIDEO_KBPS_30 = {
    "360p": 450,
    "480p": 600,
    "540p": 800,
    "720p": 1_700,
    "1080p": 3_000,
    "1440p": 5_000,
    "2160p": 8_000,
}

AUDIO_QUALITY_KBPS = {
    "speech": 24,
    "music": 48,
    "music_stereo": 64,
    "studio": 128,
}

CODECS = ("auto", "h264", "vp8", "vp9", "av1")
PRIORITIES = ("balanced", "framerate", "resolution")

# What the platform uses when nothing says otherwise.
DEFAULT_RESOLUTION = "720p"
DEFAULT_FRAMERATE = 30


def _framerate_factor(fps: float) -> float:
    return 1.5 if fps >= 60 else 1.0 if fps >= 30 else 0.85 if fps >= 24 else 0.6


def _round(value: float) -> int:
    """Math.round: halves go up."""
    return int(math.floor(value + 0.5))


def _auto_kbps(resolution: str, framerate: float) -> Optional[int]:
    """The platform's "auto" bitrate, or None for a resolution this version doesn't know."""
    base = VIDEO_KBPS_30.get(resolution)
    return None if base is None else _round(base * _framerate_factor(framerate))


@dataclass
class VideoPlan:
    width: Optional[int] = None
    height: Optional[int] = None
    framerate: Optional[float] = None
    max_bitrate_kbps: Optional[float] = None
    codec: Optional[str] = None
    """None for "auto": the publisher's default codec."""
    simulcast: Optional[bool] = None
    priority: Optional[str] = None


@dataclass
class AudioPlan:
    max_bitrate_kbps: Optional[float] = None
    stereo: Optional[bool] = None
    """Ask for two channels."""
    dtx: Optional[bool] = None
    echo_cancellation: Optional[bool] = None
    noise_suppression: Optional[bool] = None
    auto_gain_control: Optional[bool] = None


def _invalid(message: str) -> DroidHubError:
    return DroidHubError("invalid_request", message)


def _positive(value: Any, field: str) -> None:
    if value is None:
        return
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0
    if not ok:
        raise _invalid(f"{field}: use a number above 0.")


def _one_of(value: Any, choices: Sequence[str], field: str) -> None:
    if value is not None and value not in choices:
        raise _invalid(f"{field}: use one of {', '.join(choices)}.")


def video_plan(
    grant: Optional[Mapping[str, Any]],
    *,
    resolution: Optional[str] = None,
    framerate: Optional[float] = None,
    max_bitrate_kbps: Optional[float] = None,
    codec: Optional[str] = None,
    simulcast: Optional[bool] = None,
    priority: Optional[str] = None,
) -> VideoPlan:
    """
    The video plan for one publish. Changing the resolution or framerate
    without ``max_bitrate_kbps`` scales the bitrate with it, so a room's own
    bitrate keeps its proportion and "auto" stays "auto".
    """
    _one_of(resolution, list(RESOLUTION_SIZE), "resolution")
    _one_of(codec, CODECS, "codec")
    _one_of(priority, PRIORITIES, "priority")
    _positive(framerate, "framerate")
    _positive(max_bitrate_kbps, "max_bitrate_kbps")

    chosen_resolution = resolution if resolution is not None else (grant or {}).get("resolution")
    if resolution is not None:
        size: Optional[tuple[int, int]] = RESOLUTION_SIZE[resolution]
    elif grant:
        size = (grant["width"], grant["height"])
    else:
        size = None
    chosen_framerate = framerate if framerate is not None else (grant or {}).get("framerate")

    bitrate = max_bitrate_kbps if max_bitrate_kbps is not None else (grant or {}).get("maxBitrateKbps")
    if max_bitrate_kbps is None and (resolution is not None or framerate is not None):
        target = _auto_kbps(chosen_resolution or DEFAULT_RESOLUTION, chosen_framerate or DEFAULT_FRAMERATE)
        before = _auto_kbps(grant["resolution"], grant["framerate"]) if grant else None
        if target is not None:
            bitrate = _round(grant["maxBitrateKbps"] * target / before) if grant and before else target

    chosen_codec = codec if codec is not None else (grant or {}).get("codec")
    return VideoPlan(
        width=size[0] if size else None,
        height=size[1] if size else None,
        framerate=chosen_framerate,
        max_bitrate_kbps=bitrate,
        codec=chosen_codec if chosen_codec and chosen_codec != "auto" else None,
        simulcast=simulcast if simulcast is not None else (grant or {}).get("simulcast"),
        priority=priority if priority is not None else (grant or {}).get("priority"),
    )


def audio_plan(
    grant: Optional[Mapping[str, Any]],
    *,
    quality: Optional[str] = None,
    dtx: Optional[bool] = None,
    echo_cancellation: Optional[bool] = None,
    noise_suppression: Optional[bool] = None,
    auto_gain_control: Optional[bool] = None,
) -> AudioPlan:
    """The audio plan for one publish."""
    _one_of(quality, list(AUDIO_QUALITY_KBPS), "quality")
    g = grant or {}
    chosen = quality if quality is not None else g.get("quality")
    return AudioPlan(
        max_bitrate_kbps=AUDIO_QUALITY_KBPS[quality] if quality else g.get("maxBitrateKbps"),
        stereo=None if chosen is None else chosen in ("music_stereo", "studio"),
        dtx=dtx if dtx is not None else g.get("dtx"),
        echo_cancellation=echo_cancellation if echo_cancellation is not None else g.get("echoCancellation"),
        noise_suppression=noise_suppression if noise_suppression is not None else g.get("noiseSuppression"),
        auto_gain_control=auto_gain_control if auto_gain_control is not None else g.get("autoGainControl"),
    )
