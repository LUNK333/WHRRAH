"""
We Have RaceRender At Home
A DIY data overlay tool for AiM Solo 2 DL data logs.
Renders a green-screen overlay video to composite in DaVinci Resolve.
"""

import sys
import argparse
import bisect
import os
import csv
import ctypes
import functools
import json
import math
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import numpy as np
import cv2
import av
from av.codec.hwaccel import HWAccel
import telemetry_parser
from PIL import Image, ImageDraw, ImageFont

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QPushButton, QLabel, QLineEdit, QFileDialog, QListWidget, QListWidgetItem,
    QComboBox, QSlider, QSpinBox, QGroupBox, QSplitter, QScrollArea,
    QDoubleSpinBox, QCheckBox, QStatusBar, QToolBar, QFrame,
    QDialog, QDialogButtonBox, QFormLayout, QProgressDialog, QProgressBar,
    QMessageBox, QColorDialog, QTableWidget, QTableWidgetItem, QHeaderView,
    QAbstractItemView
)
from PyQt6.QtCore import Qt, QRect, QRectF, QPoint, QPointF, QSize, QTimer, QUrl, QSettings, pyqtSignal, QThread, QObject, pyqtSignal as Signal
from PyQt6.QtGui import (
    QPainter, QColor, QPen, QBrush, QFont, QFontMetrics, QFontMetricsF, QPixmap, QImage,
    QAction, QCursor, QDesktopServices, QPolygonF
)
from PyQt6.QtMultimedia import QMediaPlayer, QAudioOutput


# ---------------------------------------------------------------------------
# XRK reading (via AiM's official MatLabXRK DLL — the format is proprietary
# and undocumented, so this wraps AiM's own access library rather than
# parsing the binary directly. DLL + dependencies live in source/xrk_dll/.)
# ---------------------------------------------------------------------------

_XRK_DLL_DIR = str(Path(__file__).parent / "xrk_dll")
_XRK_DLL_NAME = "MatLabXRK-2022-64-ReleaseU.dll"

# AiM's CSV export and this DLL disagree on units for these — confirmed
# empirically (matching a CSV export's numbers at several timestamps) rather
# than documented anywhere. GPS Altitude is labeled "ft" in AiM's CSV export
# but is actually still meters; the rest are real metric->imperial
# conversions to match what that CSV export otherwise used.
_XRK_NO_CONVERT = {"GPS Altitude"}
_XRK_UNIT_CONVERSIONS = {
    "km/h": lambda v: v / 1.609344,
    "m/s": lambda v: v * 2.236936,
    "m": lambda v: v * 3.280840,
    "cm": lambda v: v * 0.0328084,
    "C": lambda v: v * 9.0 / 5.0 + 32.0,
}


def find_xrk_dll() -> str | None:
    path = os.path.join(_XRK_DLL_DIR, _XRK_DLL_NAME)
    return path if os.path.isfile(path) else None


class XrkReader:
    """Thin ctypes wrapper around the functions in MatLabXRK.h that we need."""

    def __init__(self, dll_path: str):
        os.add_dll_directory(os.path.dirname(dll_path))
        self.lib = ctypes.CDLL(dll_path)
        self._bind()

    def _bind(self):
        lib = self.lib
        c_int, c_char_p, c_double = ctypes.c_int, ctypes.c_char_p, ctypes.c_double
        dptr = ctypes.POINTER(c_double)

        lib.open_file.argtypes = [c_char_p]; lib.open_file.restype = c_int
        lib.get_last_open_error.restype = c_char_p
        lib.close_file_i.argtypes = [c_int]; lib.close_file_i.restype = c_int

        lib.get_vehicle_name.argtypes = [c_int]; lib.get_vehicle_name.restype = c_char_p
        lib.get_track_name.argtypes = [c_int]; lib.get_track_name.restype = c_char_p
        lib.get_racer_name.argtypes = [c_int]; lib.get_racer_name.restype = c_char_p

        lib.get_laps_count.argtypes = [c_int]; lib.get_laps_count.restype = c_int
        lib.get_lap_info.argtypes = [c_int, c_int, dptr, dptr]; lib.get_lap_info.restype = c_int
        lib.get_session_duration.argtypes = [c_int, dptr]; lib.get_session_duration.restype = c_int

        lib.get_channels_count.argtypes = [c_int]; lib.get_channels_count.restype = c_int
        lib.get_channel_name.argtypes = [c_int, c_int]; lib.get_channel_name.restype = c_char_p
        lib.get_channel_units.argtypes = [c_int, c_int]; lib.get_channel_units.restype = c_char_p
        lib.get_channel_samples_count.argtypes = [c_int, c_int]; lib.get_channel_samples_count.restype = c_int
        lib.get_channel_samples.argtypes = [c_int, c_int, dptr, dptr, c_int]
        lib.get_channel_samples.restype = c_int

        lib.get_GPS_channels_count.argtypes = [c_int]; lib.get_GPS_channels_count.restype = c_int
        lib.get_GPS_channel_name.argtypes = [c_int, c_int]; lib.get_GPS_channel_name.restype = c_char_p
        lib.get_GPS_channel_units.argtypes = [c_int, c_int]; lib.get_GPS_channel_units.restype = c_char_p
        lib.get_GPS_channel_samples_count.argtypes = [c_int, c_int]; lib.get_GPS_channel_samples_count.restype = c_int
        lib.get_GPS_channel_samples.argtypes = [c_int, c_int, dptr, dptr, c_int]
        lib.get_GPS_channel_samples.restype = c_int

    def open(self, path: str) -> int:
        idxf = self.lib.open_file(path.encode("mbcs"))
        if idxf <= 0:
            err = self.lib.get_last_open_error()
            raise IOError(f"Could not open {path}: {err.decode() if err else 'unknown error'}")
        return idxf

    def close(self, idxf: int):
        self.lib.close_file_i(idxf)

    def channel_list(self, idxf: int, gps: bool) -> list[str]:
        count_fn = self.lib.get_GPS_channels_count if gps else self.lib.get_channels_count
        name_fn = self.lib.get_GPS_channel_name if gps else self.lib.get_channel_name
        return [name_fn(idxf, i).decode() for i in range(count_fn(idxf))]

    def channel_units(self, idxf: int, idxc: int, gps: bool) -> str:
        fn = self.lib.get_GPS_channel_units if gps else self.lib.get_channel_units
        return fn(idxf, idxc).decode()

    def channel_samples(self, idxf: int, idxc: int, gps: bool) -> tuple[list[float], list[float]]:
        # Quirk: get_GPS_channel_samples returns times in milliseconds while
        # get_channel_samples (regular channels) returns seconds — confirmed
        # empirically against a known session length.
        count_fn = self.lib.get_GPS_channel_samples_count if gps else self.lib.get_channel_samples_count
        samples_fn = self.lib.get_GPS_channel_samples if gps else self.lib.get_channel_samples
        cnt = count_fn(idxf, idxc)
        if cnt <= 0:
            return [], []
        times = (ctypes.c_double * cnt)()
        values = (ctypes.c_double * cnt)()
        ret = samples_fn(idxf, idxc, times, values, cnt)
        if ret <= 0:
            return [], []
        out_times = [t / 1000.0 for t in times] if gps else list(times)
        return out_times, list(values)

    def laps(self, idxf: int) -> list[tuple[float, float]]:
        """[(start, duration), ...] for every lap, in order."""
        out = []
        for i in range(self.lib.get_laps_count(idxf)):
            start, dur = ctypes.c_double(), ctypes.c_double()
            self.lib.get_lap_info(idxf, i, ctypes.byref(start), ctypes.byref(dur))
            out.append((start.value, dur.value))
        return out


def _resample_to_grid(native_t: list[float], native_v: list[float], grid: list[float]) -> list[float]:
    """Linear-interpolates (native_t, native_v) onto `grid`, clamping at the
    ends — same semantics as DataLog.value_at, precomputed for the whole grid.
    Needed because, unlike the CSV (every channel sampled at one shared rate),
    XRK channels each have their own native sample rate."""
    n = len(native_t)
    if n == 1:
        return [native_v[0]] * len(grid)

    out = []
    lo = 0
    for t in grid:
        if t <= native_t[0]:
            out.append(native_v[0])
            continue
        if t >= native_t[-1]:
            out.append(native_v[-1])
            continue
        while lo + 1 < n - 1 and native_t[lo + 1] <= t:
            lo += 1
        hi = lo + 1
        span = native_t[hi] - native_t[lo]
        alpha = (t - native_t[lo]) / span if span > 0 else 0.0
        out.append(native_v[lo] + alpha * (native_v[hi] - native_v[lo]))
    return out


# ---------------------------------------------------------------------------
# Video/log matching (the "Data Wizard") — pairs up AiM .xrk sessions with
# video files by cross-correlating each video's embedded gyro orientation
# (via telemetry_parser — DJI, GoPro, Insta360, etc.) against the session's
# YawRate/RollRate/PitchRate.
# Confirmed empirically: a real match gives a sharp correlation peak
# (~0.9-0.98); EXIF creation_time is only used as a coarse pre-filter since
# camera clocks can be wrong by exactly an hour (DST misconfig) or more.
# ---------------------------------------------------------------------------

def video_duration_sec(path: str) -> float | None:
    cap = cv2.VideoCapture(path)
    try:
        if not cap.isOpened():
            return None
        fps = cap.get(cv2.CAP_PROP_FPS)
        frame_count = cap.get(cv2.CAP_PROP_FRAME_COUNT)
        return frame_count / fps if fps > 0 and frame_count > 0 else None
    finally:
        cap.release()


def read_mp4_creation_time(path: str) -> "datetime.datetime | None":
    """Reads the moov/mvhd box's creation_time directly (seconds since
    1904-01-01, per the MP4/QuickTime spec) — no ffmpeg dependency, and
    cheap even on huge files since we only read box headers and seek past
    everything else (moov is sometimes at the very end of camera-recorded
    files, but we never read the multi-GB mdat payload to get there)."""
    import datetime
    EPOCH_1904 = datetime.datetime(1904, 1, 1)
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            file_size = f.tell()
            f.seek(0)

            def find_box(start: int, end: int, box_type: bytes) -> tuple[int, int] | None:
                pos = start
                while pos < end - 8:
                    f.seek(pos)
                    header = f.read(8)
                    if len(header) < 8:
                        return None
                    size = int.from_bytes(header[0:4], "big")
                    btype = header[4:8]
                    box_start = pos
                    if size == 1:
                        size = int.from_bytes(f.read(8), "big")
                        header_len = 16
                    elif size == 0:
                        size = end - pos
                        header_len = 8
                    else:
                        header_len = 8
                    if btype == box_type:
                        return box_start + header_len, box_start + size
                    pos += size if size > 0 else 8
                return None

            moov = find_box(0, file_size, b"moov")
            if not moov:
                return None
            mvhd = find_box(moov[0], moov[1], b"mvhd")
            if not mvhd:
                return None
            f.seek(mvhd[0])
            version = f.read(1)[0]
            f.seek(mvhd[0] + 4)  # skip version(1)+flags(3)
            if version == 1:
                creation_time = int.from_bytes(f.read(8), "big")
            else:
                creation_time = int.from_bytes(f.read(4), "big")
            return EPOCH_1904 + datetime.timedelta(seconds=creation_time)
    except (OSError, IndexError):
        return None


def xrk_session_info(path: str) -> dict | None:
    """Lightweight session metadata (no channel data) — start time, duration,
    lap count — for use during matching, before committing to a full load."""
    dll_path = find_xrk_dll()
    if not dll_path:
        return None
    xrk = XrkReader(dll_path)
    try:
        idxf = xrk.open(path)
    except IOError:
        return None
    try:
        class _TM(ctypes.Structure):
            _fields_ = [(n, ctypes.c_int) for n in
                        ("tm_sec", "tm_min", "tm_hour", "tm_mday", "tm_mon", "tm_year",
                         "tm_wday", "tm_yday", "tm_isdst")]
        xrk.lib.get_date_and_time.argtypes = [ctypes.c_int]
        xrk.lib.get_date_and_time.restype = ctypes.POINTER(_TM)
        tm = xrk.lib.get_date_and_time(idxf)[0]
        import datetime
        start = datetime.datetime(tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday,
                                   tm.tm_hour, tm.tm_min, tm.tm_sec)
        laps = xrk.laps(idxf)
        duration = sum(d for _, d in laps) if laps else 0.0
        # Matches MainWindow.load_log_file's own convention exactly: that
        # uses lap_number_at(t_end), which counts the trailing beacon
        # marker too since it's built to equal t_end exactly — so the lap
        # total and best-lap search both include every lap the DLL reports,
        # not len(laps) - 1.
        best_lap_num, best_lap_time = None, None
        if laps:
            best_lap_num, best_lap_time = min(enumerate(d for _, d in laps), key=lambda x: x[1])
        return {
            "path": path, "start": start, "duration": duration, "laps": len(laps),
            "completed_laps": len(laps), "best_lap_num": best_lap_num, "best_lap_time": best_lap_time,
        }
    finally:
        xrk.close(idxf)


def xrk_rotation_signal(path: str, grid_rate: float = 20.0) -> tuple[list[float], list[float]] | None:
    """(timestamps, |angular velocity|) from YawRate/RollRate/PitchRate,
    resampled onto a shared grid — cheap, since it skips the other ~43
    channels a full DataLog.load_xrk() would resample."""
    dll_path = find_xrk_dll()
    if not dll_path:
        return None
    xrk = XrkReader(dll_path)
    try:
        idxf = xrk.open(path)
    except IOError:
        return None
    try:
        names = xrk.channel_list(idxf, gps=False)
        wanted = {"YawRate", "RollRate", "PitchRate"}
        if not wanted.issubset(set(names)):
            return None
        laps = xrk.laps(idxf)
        duration = sum(d for _, d in laps) if laps else 0.0
        if duration <= 0:
            return None
        n_samples = max(1, round(duration * grid_rate)) + 1
        grid = [i / grid_rate for i in range(n_samples)]

        channels = {}
        for name in wanted:
            idxc = names.index(name)
            native_t, native_v = xrk.channel_samples(idxf, idxc, gps=False)
            if not native_t:
                return None
            channels[name] = _resample_to_grid(native_t, native_v, grid)

        magnitude = [
            (channels["YawRate"][i] ** 2 + channels["RollRate"][i] ** 2 + channels["PitchRate"][i] ** 2) ** 0.5
            for i in range(len(grid))
        ]
        return grid, magnitude
    finally:
        xrk.close(idxf)


# Matches telemetry_parser's Rust Debug-format text for a TimeQuaternion
# entry, e.g. "TimeQuaternion { t: 1.23, v: Quaternion { w: ..., x: ...,
# y: ..., z: ... } }". This is an internal representation, not a stable
# public API — _quaternion_samples_from_blocks() falls back to the slower,
# structured dict parse below if this stops matching anything.
_QUATERNION_RE = re.compile(
    r"t: ([-\d.eE]+), v: Quaternion \{ w: ([-\d.eE]+), x: ([-\d.eE]+), y: ([-\d.eE]+), z: ([-\d.eE]+)"
)


def _quaternion_samples_from_blocks(blocks) -> list[tuple[float, float, float, float, float]]:
    """One (t, w, x, y, z) sample per block — each block corresponds almost
    exactly to one video frame, confirmed empirically (block count matches
    frame count), so the last sample in each block's burst gives the same
    per-frame resolution the old per-frame extractor used."""
    samples = []
    for block in blocks:
        quat = block.get("Quaternion")
        if not quat:
            continue
        data = quat["Data"]
        if isinstance(data, str):
            # human_readable=True text form — only search from the last
            # entry onward, since we just want one sample per block and a
            # full per-block regex scan over every sub-sample is the actual
            # bottleneck otherwise (confirmed empirically: ~4x slower).
            idx = data.rfind("TimeQuaternion")
            m = _QUATERNION_RE.search(data, idx if idx >= 0 else 0)
            if m:
                t, w, x, y, z = (float(g) for g in m.groups())
                samples.append((t / 1000.0, w, x, y, z))
        elif data:
            s = data[-1]
            v = s["v"]
            samples.append((s["t"] / 1000.0, v["w"], v["x"], v["y"], v["z"]))
    return samples


def video_gyro_signal(path: str) -> tuple[list[float], list[float]] | None:
    """(timestamps, |angular velocity|) derived from the video's embedded
    orientation quaternions, via telemetry_parser (supports DJI, GoPro,
    Insta360, and more). Returns None if the file has no parseable
    telemetry track."""
    try:
        parser = telemetry_parser.Parser(path)
        # human_readable=True skips telemetry_parser's expensive per-sample
        # Python object marshalling in favor of a single debug-format string
        # per block — confirmed empirically: ~5x faster to extract from.
        blocks = parser.telemetry(human_readable=True)
        samples = _quaternion_samples_from_blocks(blocks)
        if not samples:
            # Format mismatch (or this file's blocks don't carry Quaternion
            # data at all) — retry with the structured (slower) parse before
            # giving up.
            samples = _quaternion_samples_from_blocks(parser.telemetry())
    except Exception:
        return None
    if len(samples) < 2:
        return None

    timestamps = []
    ang_vel = []
    for k in range(1, len(samples)):
        t1, w1, x1, y1, z1 = samples[k - 1]
        t2, w2, x2, y2, z2 = samples[k]
        dt = t2 - t1
        if dt <= 0:
            continue
        rw = w2 * w1 - x2 * (-x1) - y2 * (-y1) - z2 * (-z1)
        rw = max(-1.0, min(1.0, rw))
        angle_deg = math.degrees(2 * math.acos(abs(rw)))
        timestamps.append(t2)
        ang_vel.append(angle_deg / dt)
    if len(timestamps) < 2:
        return None
    return timestamps, ang_vel


def correlate_signals(
    sig_a: tuple[list[float], list[float]], sig_b: tuple[list[float], list[float]],
    search_range: tuple[float, float], grid_rate: float = 20.0, step: float = 0.25,
) -> tuple[float, float]:
    """Brute-force normalized cross-correlation of two (t, value) signals.
    Returns (best_offset, best_correlation), where best_offset is how far
    sig_b's own timeline must be shifted forward to align with sig_a's.
    Works even when sig_b is longer than sig_a — correlation runs on the
    intersection window at each candidate offset."""
    a_t, a_v = np.array(sig_a[0]), np.array(sig_a[1])
    b_t, b_v = np.array(sig_b[0]), np.array(sig_b[1])
    if len(a_t) < 2 or len(b_t) < 2:
        return 0.0, 0.0

    margin = 2.0
    best_corr, best_offset = -1e9, 0.0
    found_any = False
    offset = search_range[0]
    while offset <= search_range[1]:
        # Intersection of both signals in session-time coordinates.
        # sig_b sample at video_time t corresponds to session_time t + offset.
        t_start = max(a_t[0] + margin, b_t[0] + offset + margin)
        t_end   = min(a_t[-1] - margin, b_t[-1] + offset - margin)
        if t_end - t_start < 1.0:  # need at least ~1s of overlap
            offset += step
            continue
        grid = np.arange(t_start, t_end, 1.0 / grid_rate)
        ag = np.interp(grid, a_t, a_v)
        bg = np.interp(grid - offset, b_t, b_v)
        ag = (ag - ag.mean()) / (ag.std() + 1e-9)
        bg = (bg - bg.mean()) / (bg.std() + 1e-9)
        c = float(np.dot(ag, bg) / len(bg))
        if c > best_corr:
            best_corr, best_offset = c, offset
            found_any = True
        offset += step
    return best_offset, max(best_corr, 0.0) if found_any else 0.0


def match_video_to_session(video_path: str, video_duration: float, session_info: dict,
                            session_rotation, video_gyro) -> tuple[float, float, str]:
    """Returns (video_start_offset_into_session, confidence_0_to_1, method).
    session_rotation/video_gyro are precomputed signals (or None), passed in
    so callers can compute each session's/video's signal once and reuse it
    across every pair, instead of recomputing it for every combination."""
    session_duration = session_info["duration"]
    # Only reject if the session is much longer than the video — that means
    # we'd be searching for a needle (video) in a haystack where it can't fit.
    # Video being longer than the session is fine: the camera may have been
    # rolling before the logger triggered (speed threshold, manual start, etc.).
    if session_duration > video_duration + 90.0:
        return 0.0, 0.0, "duration-mismatch"

    if session_rotation and video_gyro:
        overhang = max(0.0, video_duration - session_duration)
        max_offset = max(0.0, session_duration - video_duration)
        # 120s buffer on each side: handles camera pre-roll/post-roll AND
        # cases where the video spans a pit stop between two AIM sessions
        # (the second session's true offset can be well past the nominal
        # overhang if there was a long stationary gap in the middle).
        offset, corr = correlate_signals(session_rotation, video_gyro,
                                         (-(overhang + 120.0), max_offset + 120.0))
        return offset, corr, "gyro"

    # Fall back to EXIF creation_time, capped well below gyro-confirmed
    # confidence since camera clocks have been observed off by exactly an
    # hour (DST misconfig) — this is a coarse hint, not a real measurement.
    creation_time = read_mp4_creation_time(video_path)
    if creation_time is None:
        return 0.0, 0.10, "duration-only"
    video_start_naive = creation_time  # camera local time, tz-unaware
    offset = (video_start_naive - session_info["start"]).total_seconds()
    if -slack <= offset <= session_duration - video_duration + slack:
        return max(0.0, offset), 0.55, "exif"
    return 0.0, 0.15, "exif-no-overlap"


def find_video_log_matches(aim_folder: str, video_folder: str,
                            progress_cb=None) -> list[dict]:
    """Pairs every .xrk in aim_folder with its best-matching video in
    video_folder. Returns a list of dicts: {xrk_path, video_path or None,
    confidence (0-1), offset_sec, method}, one per .xrk found."""
    xrk_paths = sorted(Path(aim_folder).glob("*.xrk"))
    video_exts = (".mp4", ".mov", ".avi", ".mkv")
    video_paths = sorted(p for p in Path(video_folder).iterdir()
                          if p.suffix.lower() in video_exts)

    sessions = []
    for p in xrk_paths:
        info = xrk_session_info(str(p))
        if info:
            sessions.append(info)

    video_durations = {}
    for p in video_paths:
        d = video_duration_sec(str(p))
        if d:
            video_durations[str(p)] = d

    # Each session's rotation signal and each video's gyro signal is the
    # expensive part (parsing the whole djmd stream / resampling channels) —
    # compute each exactly once and reuse across every pair it's part of,
    # rather than once per (session, video) combination.
    rotation_cache = {s["path"]: xrk_rotation_signal(s["path"]) for s in sessions}
    gyro_cache = {v: video_gyro_signal(v) for v in video_durations}

    total_pairs = max(1, len(sessions) * len(video_durations))
    done = 0
    candidates = []  # (confidence, session_info, video_path, offset, method)
    for session in sessions:
        for video_path, video_dur in video_durations.items():
            offset, conf, method = match_video_to_session(
                video_path, video_dur, session,
                rotation_cache.get(session["path"]), gyro_cache.get(video_path)
            )
            candidates.append((conf, session, video_path, offset, method))
            done += 1
            if progress_cb:
                progress_cb(int(done / total_pairs * 100))

    # Greedy global assignment: strongest matches claimed first, each
    # session and each video used at most once.
    candidates.sort(key=lambda c: -c[0])
    used_sessions, used_videos = set(), set()
    assignment = {}
    for conf, session, video_path, offset, method in candidates:
        key = session["path"]
        if key in used_sessions or video_path in used_videos:
            continue
        if conf <= 0:
            continue
        used_sessions.add(key)
        used_videos.add(video_path)
        assignment[key] = {"xrk_path": key, "video_path": video_path,
                            "confidence": conf, "offset_sec": offset, "method": method}

    # Second pass: detect sessions whose video was claimed by another session
    # but which plausibly share it (one continuous recording spanning a pit
    # stop or black flag between two AIM sessions).  Criteria:
    #   1. Session is unmatched after greedy assignment.
    #   2. It correlates reasonably (conf > 0.4) with a video already assigned
    #      to a different session.
    #   3. Chronological consistency: the implied video-local gap between the
    #      two sessions (from their offsets + the primary session's duration)
    #      is positive and within 2 hours, AND matches the real wall-clock gap
    #      between their AIM start times within 5 minutes.
    session_by_path = {s["path"]: s for s in sessions}
    video_to_primary = {v["video_path"]: (k, v) for k, v in assignment.items() if v["video_path"]}

    for session in sessions:
        key = session["path"]
        if key in assignment:
            continue
        best_cont_conf, best_cont = 0.0, None
        for conf, s, video_path, offset, method in candidates:
            if s["path"] != key or conf <= 0.4:
                continue
            if video_path not in video_to_primary:
                continue
            primary_key, primary_result = video_to_primary[video_path]
            primary_session = session_by_path[primary_key]
            primary_offset = primary_result["offset_sec"]
            # In video-local time, each session's start = -offset (since
            # session_time = video_time + offset → video_time = -offset).
            # Determine which session is earlier in real time so we can
            # compute the gap between the earlier session's end and the
            # later session's start in video-local time.
            try:
                cand_is_earlier = session["start"] < primary_session["start"]
            except Exception:
                # No start timestamps — fall back to offset comparison.
                cand_is_earlier = (-offset) < (-primary_offset)
            if cand_is_earlier:
                earlier_offset, earlier_dur = offset, session["duration"]
                later_offset = primary_offset
            else:
                earlier_offset, earlier_dur = primary_offset, primary_session["duration"]
                later_offset = offset
            # Gap = start of later session in video − end of earlier session in video
            implied_gap = (-later_offset) - (-earlier_offset + earlier_dur)
            if not (0 < implied_gap < 7200):
                continue
            # Cross-check against wall-clock gap between the two AIM sessions.
            try:
                if cand_is_earlier:
                    wall_gap = (primary_session["start"] - session["start"]).total_seconds() \
                               - session["duration"]
                else:
                    wall_gap = (session["start"] - primary_session["start"]).total_seconds() \
                               - primary_session["duration"]
                if abs(implied_gap - wall_gap) > 300:  # 5-minute tolerance
                    continue
            except Exception:
                pass  # no start-time metadata — skip the wall-clock check
            if conf > best_cont_conf:
                best_cont_conf = conf
                best_cont = {"xrk_path": key, "video_path": video_path,
                             "confidence": conf, "offset_sec": offset,
                             "method": method, "is_continuation": True}
        if best_cont:
            assignment[key] = best_cont

    results = [
        assignment.get(s["path"], {"xrk_path": s["path"], "video_path": None,
                                    "confidence": 0.0, "offset_sec": 0.0, "method": "none"})
        for s in sessions
    ]
    for result, session in zip(results, sessions):
        result["completed_laps"] = session["completed_laps"]
        result["best_lap_num"] = session["best_lap_num"]
        result["best_lap_time"] = session["best_lap_time"]
        result.setdefault("is_continuation", False)
    return results


# ---------------------------------------------------------------------------
# Data layer
# ---------------------------------------------------------------------------

def _smooth(values: list[float], window: int = 5) -> list[float]:
    """Simple centered moving average, used to take GPS jitter out of the track outline."""
    n = len(values)
    if n < window:
        return list(values)
    arr = np.array(values)
    kernel = np.ones(window) / window
    smoothed = np.convolve(arr, kernel, mode="same")
    # convolve's edges are biased toward zero-padding — keep the raw values there
    half = window // 2
    smoothed[:half] = arr[:half]
    smoothed[-half:] = arr[-half:]
    return smoothed.tolist()


class DataLog:
    """Parses an AiM RS2-exported CSV and holds all channels."""

    def __init__(self):
        self.channels: dict[str, list[float]] = {}
        self.timestamps: list[float] = []
        self.sample_rate: float = 25.0  # Hz, detected from data
        self.duration: float = 0.0
        self.filepath: str = ""
        self.beacon_markers: list[float] = []  # absolute time_sec of each lap/split crossing
        self.track_lat: list[float] = []  # reference track outline, from lap 1
        self.track_lon: list[float] = []
        self.track_bounds: tuple[float, float, float, float] | None = None  # (lat_min, lat_max, lon_min, lon_max)
        self.track_downsampled: list[tuple[float, float]] = []  # [(lat, lon), ...], capped at ~200 points

    def load(self, filepath: str) -> list[str]:
        """Load CSV, return list of detected channel names."""
        self.filepath = filepath
        self.channels = {}
        self._np_cache = {}
        self.timestamps = []
        self.beacon_markers = []
        self.track_lat = []
        self.track_lon = []
        self.track_bounds = None
        self.track_downsampled = []

        with open(filepath, newline="", encoding="utf-8-sig") as f:
            # AiM RS2 CSVs have several metadata rows ("Format", "Session", ...)
            # before the real header row, then a units row, then a blank line.
            lines = f.readlines()

        # The metadata block also has a "Time" row (time-of-day, e.g. "11:21 AM"),
        # so the real header is the "Time" row immediately followed by a units
        # row starting with "s" (seconds).
        header_row = None
        for i, line in enumerate(lines):
            stripped = line.strip()
            if not stripped:
                continue
            fields = next(csv.reader([stripped]), [])
            if not fields or fields[0] != "Time":
                continue
            next_fields = next(csv.reader([lines[i + 1]]), []) if i + 1 < len(lines) else []
            if next_fields and next_fields[0] == "s":
                header_row = i
                break

        if header_row is None:
            raise ValueError("Could not find header row (no 'Time' column found).")

        # "Beacon Markers" is a metadata row giving the absolute time_sec of
        # each beacon crossing (start/finish + splits) — used to compute lap time.
        for line in lines[:header_row]:
            fields = next(csv.reader([line.strip()]), [])
            if fields and fields[0] == "Beacon Markers":
                for f in fields[1:]:
                    try:
                        self.beacon_markers.append(float(f))
                    except ValueError:
                        pass
                break

        fieldnames = next(csv.reader([lines[header_row]]))

        # Skip the units row (e.g. "s","mph",...) and any blank line after it
        data_start = header_row + 2
        while data_start < len(lines) and lines[data_start].strip() == "":
            data_start += 1

        reader = csv.DictReader(lines[data_start:], fieldnames=fieldnames)
        rows = list(reader)

        if not rows:
            raise ValueError("No data rows found in CSV.")

        # Try common timestamp column names
        time_keys = ["Time", "time", "Timestamp", "timestamp", "T"]
        time_key = next((k for k in time_keys if k in rows[0]), None)

        for row in rows:
            if time_key:
                try:
                    self.timestamps.append(float(row[time_key]))
                except (ValueError, KeyError):
                    pass

            for col, val in row.items():
                try:
                    self.channels.setdefault(col, []).append(float(val))
                except (ValueError, TypeError):
                    # Non-numeric channel — skip
                    pass

        if self.timestamps:
            self.duration = self.timestamps[-1] - self.timestamps[0]
            if len(self.timestamps) > 1:
                avg_dt = self.duration / (len(self.timestamps) - 1)
                self.sample_rate = 1.0 / avg_dt if avg_dt > 0 else 25.0

        self._build_track_reference()

        return list(self.channels.keys())

    def load_xrk(self, filepath: str, sample_rate_hz: float = 20.0) -> list[str]:
        """Load an AiM .xrk via the bundled MatLabXRK DLL, return list of
        detected channel names. Resamples every channel (each has its own
        native rate in the XRK) onto one shared `sample_rate_hz` grid, so
        the result has the exact same shape as load()'s CSV parse."""
        dll_path = find_xrk_dll()
        if not dll_path:
            raise FileNotFoundError(
                f"XRK support requires {_XRK_DLL_NAME} in {_XRK_DLL_DIR}, which wasn't found.")

        self.filepath = filepath
        self.channels = {}
        self._np_cache = {}
        self.timestamps = []
        self.beacon_markers = []
        self.track_lat = []
        self.track_lon = []
        self.track_bounds = None
        self.track_downsampled = []

        xrk = XrkReader(dll_path)
        idxf = xrk.open(filepath)
        try:
            laps = xrk.laps(idxf)
            if laps:
                last_start, last_dur = laps[-1]
                duration = last_start + last_dur
            else:
                dur_ptr = ctypes.c_double()
                xrk.lib.get_session_duration(idxf, ctypes.byref(dur_ptr))
                duration = dur_ptr.value

            n_samples = max(1, round(duration * sample_rate_hz)) + 1
            self.timestamps = [i / sample_rate_hz for i in range(n_samples)]
            self.duration = duration
            self.sample_rate = sample_rate_hz

            for gps in (False, True):
                for idxc, name in enumerate(xrk.channel_list(idxf, gps)):
                    native_t, native_v = xrk.channel_samples(idxf, idxc, gps)
                    if not native_t:
                        continue
                    if name not in _XRK_NO_CONVERT:
                        conv = _XRK_UNIT_CONVERSIONS.get(xrk.channel_units(idxf, idxc, gps))
                        if conv:
                            native_v = [conv(v) for v in native_v]
                    self.channels[name] = _resample_to_grid(native_t, native_v, self.timestamps)

            # Matches the CSV's "Beacon Markers" convention: start time of
            # every lap after the first, then the session end time.
            self.beacon_markers = [start for start, _dur in laps[1:]]
            if laps:
                self.beacon_markers.append(duration)
        finally:
            xrk.close(idxf)

        self._build_track_reference()
        return list(self.channels.keys())

    def _build_track_reference(self):
        """Extract the GPS path for lap 1 to use as the track map's reference line."""
        lats = self.channels.get("GPS Latitude", [])
        lons = self.channels.get("GPS Longitude", [])
        if not lats or not lons or not self.timestamps:
            return

        start, end = self._lap_bounds(1)
        lat_pts = [lat for t, lat in zip(self.timestamps, lats) if start <= t < end]
        lon_pts = [lon for t, lon in zip(self.timestamps, lons) if start <= t < end]

        if not lat_pts:
            # No clean lap 1 (e.g. log doesn't span a full lap) — fall back to all points
            lat_pts, lon_pts = lats, lons

        self.track_lat = _smooth(lat_pts)
        self.track_lon = _smooth(lon_pts)

        # Cached once here instead of being recomputed from scratch (array
        # conversion + min/max + downsampling) on every single Track Map
        # paint during playback — track_lat/track_lon never change after load.
        lat_arr = np.array(self.track_lat)
        lon_arr = np.array(self.track_lon)
        self.track_bounds = (lat_arr.min(), lat_arr.max(), lon_arr.min(), lon_arr.max())
        step = max(1, len(lat_arr) // 200)
        self.track_downsampled = list(zip(lat_arr[::step], lon_arr[::step]))

    def _lap_bounds(self, lap_number: int) -> tuple[float, float]:
        """Start/end time_sec for a given lap number, based on beacon crossings."""
        t0 = self.timestamps[0] if self.timestamps else 0.0
        t_end = self.timestamps[-1] if self.timestamps else 0.0
        start = self.beacon_markers[lap_number - 1] if 0 < lap_number <= len(self.beacon_markers) else t0
        end = self.beacon_markers[lap_number] if lap_number < len(self.beacon_markers) else t_end
        return start, end

    def value_at(self, channel: str, time_sec: float) -> float:
        """Interpolate channel value at a given timestamp."""
        if channel not in self.channels or not self.timestamps:
            return 0.0
        vals = self.channels[channel]
        t = self.timestamps

        # Clamp
        if time_sec <= t[0]:
            return vals[0]
        if time_sec >= t[-1]:
            return vals[-1]

        # Binary search
        lo, hi = 0, len(t) - 1
        while lo < hi - 1:
            mid = (lo + hi) // 2
            if t[mid] <= time_sec:
                lo = mid
            else:
                hi = mid

        alpha = (time_sec - t[lo]) / (t[hi] - t[lo]) if t[hi] != t[lo] else 0
        return vals[lo] + alpha * (vals[hi] - vals[lo])

    def lap_time_at(self, time_sec: float) -> float:
        """Seconds elapsed since the most recent beacon crossing at or before time_sec."""
        if not self.beacon_markers:
            return time_sec - (self.timestamps[0] if self.timestamps else 0.0)
        lap_start = self.timestamps[0] if self.timestamps else 0.0
        for marker in self.beacon_markers:
            if marker <= time_sec:
                lap_start = marker
            else:
                break
        return time_sec - lap_start

    def lap_number_at(self, time_sec: float) -> int:
        """Lap/segment number for time_sec, based on beacon crossings. Lap 0 is the outlap."""
        lap = 0
        for marker in self.beacon_markers:
            if marker <= time_sec:
                lap += 1
            else:
                break
        return lap

    def lap_duration(self, lap_number: int) -> float | None:
        """Duration of a completed lap, or None if it hasn't finished (or doesn't exist)."""
        if lap_number == 0:
            if not self.beacon_markers or not self.timestamps:
                return None
            return self.beacon_markers[0] - self.timestamps[0]
        if 0 < lap_number <= len(self.beacon_markers) - 1:
            return self.beacon_markers[lap_number] - self.beacon_markers[lap_number - 1]
        return None

    def last_lap_time_at(self, time_sec: float) -> float | None:
        """Duration of the most recently completed lap as of time_sec, or None if no lap has finished yet."""
        current_lap = self.lap_number_at(time_sec)
        if current_lap == 0:
            return None
        return self.lap_duration(current_lap - 1)

    def best_lap_time_at(self, time_sec: float) -> float | None:
        """Fastest completed lap so far as of time_sec, or None if no lap has finished yet."""
        current_lap = self.lap_number_at(time_sec)
        durations = [d for n in range(current_lap) if (d := self.lap_duration(n)) is not None]
        return min(durations) if durations else None

    def trace_values(self, channel: str, t_start: float, t_end: float, n: int):
        """(fractions, values) for n evenly spaced samples over
        [t_start, t_end]; fractions are 0..1 positions across that span.
        Samples outside the log are dropped rather than clamped, so the trace
        doesn't draw a fake flat line past either end. None if no data."""
        window = t_end - t_start
        if channel not in self.channels or len(self.timestamps) < 2 or window <= 0:
            return None
        cache = self.__dict__.setdefault("_np_cache", {})
        vals_list = self.channels[channel]
        ts, vs = cache.get("__t__"), cache.get(channel)
        if ts is None or len(ts) != len(self.timestamps):
            ts = cache["__t__"] = np.asarray(self.timestamps, dtype=np.float64)
        if vs is None or len(vs) != len(vals_list):
            vs = cache[channel] = np.asarray(vals_list, dtype=np.float64)
        lo, hi = max(t_start, ts[0]), min(t_end, ts[-1])
        if hi <= lo:
            return None
        times = np.linspace(lo, hi, n)
        return (times - t_start) / window, np.interp(times, ts, vs)

    def channel_range(self, channel: str) -> tuple[float, float]:
        if channel not in self.channels:
            return (0.0, 1.0)
        vals = self.channels[channel]
        return (min(vals), max(vals))


# ---------------------------------------------------------------------------
# Widget definitions
# ---------------------------------------------------------------------------

WIDGET_TYPES = ["Lap Timer", "Numeric Display", "Bar Graph", "Track Map", "Data Trace", "G Meter"]

# Preferred default channels for a new G Meter, first match wins. GPS-derived
# accel is preferred: IMU channels depend on how the logger is mounted (an
# on-its-side logger puts gravity into InlineAcc).
G_METER_LONG_CHANNELS = ["GPS LonAcc", "LonAcc", "Longitudinal Acc", "InlineAcc"]
G_METER_LAT_CHANNELS = ["GPS LatAcc", "LatAcc", "Lateral Acc", "LateralAcc"]

# Widgets whose width and height scale independently (corner drag / Scale X+Y).
FREE_ASPECT_TYPES = ("Bar Graph", "Data Trace")

# Unscaled (scale=1.0) size per widget type — actual w/h/font_size are this times .scale_x/.scale_y.
BASE_SIZES = {
    "Lap Timer": (220, 70),
    "Numeric Display": (200, 60),
    "Bar Graph": (200, 60),
    "Track Map": (220, 220),
    "Data Trace": (300, 100),
    "G Meter": (220, 220),
}
BASE_FONT_SIZE = 24

# Export text used to render with cv2's Hershey Simplex font, which looks
# noticeably different from (and ~2x wider than, at matching heights) the
# Qt "Monospace" font the live preview uses — Consolas is a close visual
# match for what Qt's generic Monospace family actually resolves to on
# Windows, and using the same font for both means the box-size math (which
# measures this font) actually matches what gets exported.
_MONOSPACE_FONT_CANDIDATES = {
    False: [r"C:\Windows\Fonts\consola.ttf", r"C:\Windows\Fonts\cour.ttf"],
    True: [r"C:\Windows\Fonts\consolab.ttf", r"C:\Windows\Fonts\courbd.ttf"],
}
_pil_font_cache: dict[tuple[int, bool], "ImageFont.FreeTypeFont"] = {}


def _get_pil_font(px_size: int, bold: bool = False):
    px_size = max(1, int(px_size))
    key = (px_size, bold)
    font = _pil_font_cache.get(key)
    if font is not None:
        return font
    for path in _MONOSPACE_FONT_CANDIDATES[bold]:
        if os.path.isfile(path):
            font = ImageFont.truetype(path, px_size)
            break
    if font is None:
        try:
            font = ImageFont.load_default(px_size)  # Pillow >= 10.1
        except TypeError:
            font = ImageFont.load_default()
    _pil_font_cache[key] = font
    return font


@functools.lru_cache(maxsize=2048)
def _pil_text_size(text: str, px_size: int, bold: bool = False) -> tuple[int, int]:
    """(width, height) text would occupy at this pixel size — used both to
    size widget boxes and (via the same font) to actually draw the export,
    so the two stay in agreement. Cached: most callers (box sizing, static
    labels, Lap Timer's clock format) repeat the exact same (text, px_size,
    bold) every single frame of an export, so re-running font.getbbox() for
    them every frame is pure waste."""
    font = _get_pil_font(px_size, bold)
    left, top, right, bottom = font.getbbox(text)
    return right - left, bottom - top


@functools.lru_cache(maxsize=512)
def _pil_font_line_height(px_size: int, bold: bool = False) -> int:
    """Full ascent+descent line height for this font/size — text-independent,
    and noticeably taller than _pil_text_size's tight glyph bbox (which
    excludes the font's built-in leading/descender headroom). Qt's
    QFontMetrics.height() — what the live preview fits text to — is this
    full line height, not a tight bbox, so fitting Bar Graph text to a tight
    bbox (as _pil_text_size would) leaves far less vertical padding than the
    preview and reads as oversized/cramped against the bar."""
    ascent, descent = _get_pil_font(px_size, bold).getmetrics()
    return ascent + descent


def _pil_draw_text(draw: "ImageDraw.ImageDraw", xy: tuple[int, int], text: str, font, fill):
    """draw.text(), but compensating for the font's own left/top bearing so
    the glyphs' visible top-left actually lands at `xy` — matching what
    _pil_text_size measured, instead of drifting by each font's bearing."""
    left, top, _, _ = font.getbbox(text)
    draw.text((xy[0] - left, xy[1] - top), text, font=font, fill=fill)


def _render_text_region(frame: np.ndarray, x: int, y: int, w: int, h: int, draw_fn):
    """Lets draw_fn (called with a PIL ImageDraw and the region's own (w, h))
    draw text into just this region of `frame` with Pillow, then blits the
    result back — far cheaper than converting the whole frame for every
    widget's text."""
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(frame.shape[1], x + w), min(frame.shape[0], y + h)
    if x1 <= x0 or y1 <= y0:
        return
    sub = frame[y0:y1, x0:x1]
    img = Image.fromarray(cv2.cvtColor(sub, cv2.COLOR_BGR2RGB))
    draw_fn(ImageDraw.Draw(img), x0 - x, y0 - y, x1 - x0, y1 - y0)
    frame[y0:y1, x0:x1] = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)


class OverlayWidget:
    """Represents a single draggable widget on the overlay canvas.

    Size is driven entirely by `scale` (same factor on x and y) so resizing
    grows the box and its text/graphics together, instead of just the border.
    """

    def __init__(self, widget_type: str, x=100, y=100, scale=1.0):
        self.widget_type = widget_type
        self.x = x
        self.y = y
        self.scale_x = scale
        self.scale_y = scale
        self.channel: str = ""
        self.label: str = widget_type
        self.min_val: float = 0.0
        self.max_val: float = 100.0
        self.color: tuple = (0, 255, 0)  # BGR for OpenCV
        self.show_value: bool = True  # Bar Graph: overlay the numeric value on the bar
        self.text_color: tuple = (255, 255, 255)  # BGR, Lap Timer text — default white
        self.show_time: bool = True  # Lap Timer: which lines to render
        self.show_last: bool = True
        self.show_best: bool = True
        self.show_lap: bool = True
        self.selected: bool = False
        # Per-widget data-time offset, to compensate channels (e.g. CAN bus
        # data) that lag behind GPS-derived ones without shifting the whole
        # timeline/video sync. Positive = sample further ahead in the log.
        self.time_offset: float = 0.0
        self.decimals: int = 2  # Numeric Display / Bar Graph value precision
        # Numeric Display: independent absolute font sizes for the value
        # ("XXX") and the label beneath it, rather than tying the label to
        # whatever the corner-drag scale computes for the value.
        self.label_font_size: int = 16
        self.int_digits: int = 3  # Numeric Display: integer digits the box is sized for
        self.label_gap: int = 0  # Numeric Display: px added to the default number→label spacing
        self.trace_window: float = 3.0  # Data Trace: seconds of history shown
        self.map_rotation: int = 0  # Track Map: clockwise degrees, multiple of 90
        # G Meter: one channel per axis, each with its own ±range and sign flip
        self.long_channel: str = ""
        self.lat_channel: str = ""
        self.g_range_long: float = 2.0
        self.g_range_lat: float = 2.0
        self.invert_long: bool = False
        self.invert_lat: bool = False
        self.marker_scale: float = 1.0
        if widget_type == "G Meter":
            self.decimals = 1
            self.color = (0, 200, 255)  # amber marker
        if widget_type == "Data Trace":
            self.color = (0, 200, 255)  # amber; green would vanish when chroma-keyed
        self._size_sig = None
        self._size_cached = (1, 1)

    @property
    def base_size(self) -> tuple[int, int]:
        return BASE_SIZES.get(self.widget_type, (200, 60))

    def lap_timer_lines(self) -> list[str]:
        """Which lines ("Time"/"Last"/"Best"/"Lap") this Lap Timer should show, in order."""
        lines = []
        if self.show_time:
            lines.append("Time")
        if self.show_last:
            lines.append("Last")
        if self.show_best:
            lines.append("Best")
        if self.show_lap:
            lines.append("Lap")
        return lines

    def _numeric_ref_text(self) -> str:
        # Fixed-width budget ("000.0" etc.) so the box doesn't resize as the
        # live value changes; integer digits come from the Digits setting.
        return "0" * max(1, self.int_digits or 3) + (f".{'0' * self.decimals}" if self.decimals > 0 else "")

    def _label_gap_px(self) -> int:
        # Default spacing plus the user's Label Gap adjustment; never let the
        # label rise above the top of the number.
        return max(-_pil_text_size(self._numeric_ref_text(), self.font_size, bold=True)[1],
                   _numeric_gap(self.label_font_size) + self.label_gap)

    def numeric_layout(self, value: float):
        """Numeric Display text placement in overlay px, relative to the box:
        [(text, top, px, bold)], each centred horizontally. Shared by the
        export and the live preview so both place text identically."""
        border = _numeric_border(self.font_size)
        _, value_h = _pil_text_size(self._numeric_ref_text(), self.font_size, bold=True)
        items = [(f"{value:.{self.decimals}f}", border, self.font_size, True)]
        if self.label:
            items.append((self.label, border + value_h + self._label_gap_px(),
                          self.label_font_size, False))
        return items

    def _compute_w(self) -> int:
        if self.widget_type == "Lap Timer":
            # Longest line actually shown determines the width — "Lap: 0" is much
            # narrower than the clock lines, so a Lap-only timer doesn't end up
            # arbitrarily wide.
            lines = self.lap_timer_lines()
            ref_text = "Time: 00:00:000" if any(l in ("Time", "Last", "Best") for l in lines) else "Lap: 0"
            text_w, _ = _pil_text_size(ref_text, _lap_timer_text_px_size(self.font_size), bold=True)
            padding = 16 + int(self.font_size * 0.3)
            return text_w + padding
        if self.widget_type == "Numeric Display":
            value_w, _ = _pil_text_size(self._numeric_ref_text(), self.font_size, bold=True)
            label_w = _pil_text_size(self.label, self.label_font_size)[0] if self.label else 0
            return max(value_w, label_w) + 2 * _numeric_border(self.font_size)
        return max(1, int(self.base_size[0] * self.scale_x))

    def _compute_h(self) -> int:
        if self.widget_type == "Lap Timer":
            # Box height tracks actual text height (which grows sub-linearly via
            # _lap_timer_line_gap), not the scale factor directly, so the box
            # doesn't end up with a lot of empty space below the lines — and it
            # scales with however many of Time/Last/Best/Lap are enabled.
            n_lines = max(1, len(self.lap_timer_lines()))
            padding = 8 + int(self.font_size * 0.35)
            return _lap_timer_line_gap(self.font_size) * n_lines + padding
        if self.widget_type == "Numeric Display":
            # Stacked layout: value on top, label below, each sized by its
            # own independent font setting.
            border = _numeric_border(self.font_size)
            _, value_h = _pil_text_size(self._numeric_ref_text(), self.font_size, bold=True)
            label_part = 0
            if self.label:
                label_part = self._label_gap_px() + _pil_text_size(self.label, self.label_font_size)[1]
            return border + value_h + label_part + border
        return max(1, int(self.base_size[1] * self.scale_y))

    def _refresh_size_cache(self):
        """w/h used to re-run several PIL text-measurement calls on every
        single property access — fine for the live preview (one access per
        paint), but render_to_frame hits w/h multiple times per widget per
        exported frame, so a multi-minute export was redoing this layout
        math hundreds of thousands of times for boxes that hadn't changed
        since the previous frame. Recompute only when something that
        actually affects sizing has changed."""
        sig = (self.widget_type, self.scale_x, self.scale_y, self.label, self.decimals,
               self.label_font_size, self.show_time, self.show_last, self.show_best, self.show_lap,
               self.int_digits, self.label_gap)
        if sig != self._size_sig:
            self._size_sig = sig
            self._size_cached = (self._compute_w(), self._compute_h())

    @property
    def w(self) -> int:
        self._refresh_size_cache()
        return self._size_cached[0]

    @property
    def h(self) -> int:
        self._refresh_size_cache()
        return self._size_cached[1]

    @property
    def font_size(self) -> int:
        return max(6, int(BASE_FONT_SIZE * self.scale_y))

    def rect(self) -> QRect:
        return QRect(self.x, self.y, self.w, self.h)

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if not k.startswith("_")}

    @classmethod
    def from_dict(cls, d: dict) -> "OverlayWidget":
        w = cls(d["widget_type"])
        w.__dict__.update(d)
        return w

    def render_to_frame(self, frame: np.ndarray, data_log: DataLog, time_sec: float):
        """Draw this widget onto a CV2 frame (BGR + alpha channel)."""
        time_sec = time_sec + self.time_offset
        x, y, w, h = self.x, self.y, self.w, self.h
        color_bgr = self.color  # already BGR

        val = data_log.value_at(self.channel, time_sec) if self.channel else 0.0

        if self.widget_type == "Numeric Display":
            _draw_numeric(frame, x, y, w, h, self, val)

        elif self.widget_type == "Bar Graph":
            lo, hi = self.min_val, self.max_val
            pct = np.clip((val - lo) / (hi - lo) if hi != lo else 0, 0, 1)
            _draw_bar(frame, x, y, w, h, self.label, val, pct, color_bgr, self.text_color, self.show_value,
                      self.decimals)

        elif self.widget_type == "Lap Timer":
            lines = []
            if self.show_time:
                lines.append(("Time: ", _format_lap_clock(data_log.lap_time_at(time_sec))))
            if self.show_last:
                last = data_log.last_lap_time_at(time_sec)
                lines.append(("Last: ", _format_lap_clock(last) if last is not None else "--:--:---"))
            if self.show_best:
                best = data_log.best_lap_time_at(time_sec)
                lines.append(("Best: ", _format_lap_clock(best) if best is not None else "--:--:---"))
            if self.show_lap:
                lines.append(("Lap: ", str(data_log.lap_number_at(time_sec))))
            _draw_lap_timer(frame, x, y, w, h, lines, self.font_size, self.text_color)

        elif self.widget_type == "Track Map":
            if "GPS Latitude" in data_log.channels and "GPS Longitude" in data_log.channels:
                _draw_track_map(frame, x, y, w, h, data_log, time_sec, self.label, self.font_size, self.text_color,
                                self.map_rotation)

        elif self.widget_type == "Data Trace":
            _draw_data_trace(frame, x, y, w, h, self, data_log, time_sec)

        elif self.widget_type == "G Meter":
            _draw_g_meter(frame, x, y, w, h, self, data_log, time_sec)


# ---------------------------------------------------------------------------
# OpenCV drawing helpers
# ---------------------------------------------------------------------------

def _numeric_border(font_size: int) -> int:
    """Padding around a Numeric Display's text — small, and growing slowly with size."""
    return max(4, int(font_size * 0.12))


def _numeric_gap(label_font_size: int) -> int:
    return max(2, int(label_font_size * 0.3))


def _draw_numeric(frame, x, y, w, h, widget: "OverlayWidget", value: float):
    cv2.rectangle(frame, (x, y), (x + w, y + h), (20, 20, 20), -1)
    rgb = tuple(reversed(widget.text_color))
    items = widget.numeric_layout(value)

    def draw(d: ImageDraw.ImageDraw, rx, ry, rw, rh):
        for text, top, px, bold in items:
            tw = _pil_text_size(text, px, bold=bold)[0]
            _pil_draw_text(d, (rx + (w - tw) // 2, ry + top), text, _get_pil_font(px, bold=bold), rgb)

    _render_text_region(frame, x, y, w, h, draw)


def _draw_bar(frame, x, y, w, h, label, value, pct, color, text_color, show_value=True, decimals=1):
    cv2.rectangle(frame, (x, y), (x + w, y + h), (20, 20, 20), -1)
    cv2.rectangle(frame, (x, y), (x + w, y + h), color, 2)
    bar_w = int((w - 4) * pct)
    if bar_w > 0:
        cv2.rectangle(frame, (x + 2, y + 2), (x + 2 + bar_w, y + h - 2), color, -1)
    text = f"{label}: {value:.{decimals}f}" if show_value else label

    # Grow the text to fill the bar's height (clamped so it doesn't overflow
    # the width), instead of a fixed small font regardless of widget scale.
    pad_x, pad_y = 6, 6
    avail_w = max(1, w - pad_x * 2)
    avail_h = max(1, h - pad_y * 2)
    probe_size = 100
    probe_w, _ = _pil_text_size(text, probe_size, bold=False)
    probe_h = _pil_font_line_height(probe_size, bold=False)
    px_size = max(6, int(probe_size * min(avail_h / max(1, probe_h), avail_w / max(1, probe_w))))

    rgb = tuple(reversed(text_color))

    def draw(d: ImageDraw.ImageDraw, rx, ry, rw, rh):
        font = _get_pil_font(px_size, bold=False)
        # Sized against the font's full line height (above) so it matches
        # the preview's padding, but centered against the actual ink bbox —
        # centering against the (taller) line height here would shift the
        # visible glyphs toward the top instead of the middle.
        _, th = _pil_text_size(text, px_size, bold=False)
        ty = max(0, (rh - th) // 2)
        _pil_draw_text(d, (rx + pad_x, ry + ty), text, font, rgb)

    _render_text_region(frame, x, y, w, h, draw)


def _format_duration(seconds: float) -> str:
    """e.g. '1m 23.4s' — for reporting wall-clock render time, not lap times."""
    mins, secs = divmod(seconds, 60)
    return f"{int(mins)}m {secs:.1f}s" if mins else f"{secs:.1f}s"


def _format_lap_clock(seconds: float) -> str:
    """mm:ss:ms, per 'lap timer format.pdf' (Time: XX:XX:XX)."""
    total_ms = round(seconds * 1000)
    mins, rem_ms = divmod(total_ms, 60_000)
    secs, ms = divmod(rem_ms, 1000)
    return f"{mins:02d}:{secs:02d}:{ms:03d}"


@functools.lru_cache(maxsize=128)
def _lap_timer_line_gap(font_size: int) -> int:
    """Vertical distance between lines. Grows sub-linearly with font_size
    (sqrt) so the lines don't spread far apart at high widget scale."""
    base_gap = BASE_FONT_SIZE * 1.3
    return int(base_gap * (font_size / BASE_FONT_SIZE) ** 0.5)


@functools.lru_cache(maxsize=128)
def _lap_timer_text_px_size(font_size: int) -> int:
    """The actual pixel size to render Lap Timer text at — derived from
    line_gap's real estate (line_gap grows sub-linearly with font_size by
    design, but font_size itself grows linearly, so using font_size
    directly as the text's pixel size eventually overflows/clips the line).
    Picks the largest size whose real font metrics (ascent+descent) still
    fit within one line_gap."""
    line_h = _lap_timer_line_gap(font_size)
    probe = 100
    ascent, descent = _get_pil_font(probe, bold=True).getmetrics()
    return max(6, int(probe * line_h / max(1, ascent + descent)))


def _draw_lap_timer(frame, x, y, w, h, lines, font_size, text_color):
    """Renders whichever of Time/Last/Best/Lap lines are enabled, per
    'lap timer format v2.pdf'. lines is [(label, value_str), ...] top to bottom."""
    cv2.rectangle(frame, (x, y), (x + w, y + h), (20, 20, 20), -1)
    line_h = _lap_timer_line_gap(font_size)
    text_px = _lap_timer_text_px_size(font_size)
    rgb = tuple(reversed(text_color))
    label_font = _get_pil_font(text_px, bold=False)
    value_font = _get_pil_font(text_px, bold=True)

    def draw(d: ImageDraw.ImageDraw, rx, ry, rw, rh):
        for i, (label, value) in enumerate(lines):
            _, text_h = _pil_text_size(label, text_px)
            top = ry + line_h * i + max(0, (line_h - text_h) // 2)
            _pil_draw_text(d, (rx + 8, top), label, label_font, rgb)
            label_w, _ = _pil_text_size(label, text_px)
            _pil_draw_text(d, (rx + 8 + label_w, top), value, value_font, rgb)

    _render_text_region(frame, x, y, w, h, draw)


_track_map_px_cache: dict = {}  # (id(data_log), x, y, w, h, rotation) → np.ndarray of shape (N,1,2) int32


def _track_map_label_band(label: str, font_size: int) -> int:
    """Height (overlay px) reserved above the map for its label; 0 if none."""
    return 8 + _pil_font_line_height(font_size) if label else 0


def _track_map_uv(lat: float, lon: float, bounds, rotation: int) -> tuple[float, float]:
    """GPS point → (u, v) in 0..1 box coordinates (v pointing down, north
    up), then rotated clockwise by `rotation` degrees (a multiple of 90)."""
    lat_min, lat_max, lon_min, lon_max = bounds
    u = (lon - lon_min) / (lon_max - lon_min + 1e-9)
    v = 1 - (lat - lat_min) / (lat_max - lat_min + 1e-9)
    for _ in range((rotation // 90) % 4):
        u, v = 1 - v, u
    return u, v


def _draw_track_map(frame, x, y, w, h, data_log: DataLog, time_sec: float, label="", font_size=BASE_FONT_SIZE,
                    text_color=(255, 255, 255), rotation: int = 0):
    if not data_log.track_bounds or not data_log.track_downsampled:
        return

    pad = 10
    top = _track_map_label_band(label, font_size)  # keep the map clear of the label

    def to_px(lat, lon):
        u, v = _track_map_uv(lat, lon, data_log.track_bounds, rotation)
        return int(u * (w - pad * 2)) + x + pad, int(v * (h - top - pad * 2)) + y + top + pad

    # Project the downsampled outline to pixel coords once per widget rect;
    # reuse across frames since the track shape and widget bounds don't change.
    cache_key = (id(data_log), x, y, w, h, rotation, top)
    pts_array = _track_map_px_cache.get(cache_key)
    if pts_array is None:
        pts = [to_px(lat, lon) for lat, lon in data_log.track_downsampled]
        pts_array = np.array(pts, dtype=np.int32).reshape(-1, 1, 2)
        _track_map_px_cache[cache_key] = pts_array

    cv2.rectangle(frame, (x, y), (x + w, y + h), (20, 20, 20), -1)

    if label:
        rgb = tuple(reversed(text_color))

        def draw(d: ImageDraw.ImageDraw, rx, ry, rw, rh):
            _pil_draw_text(d, (rx + 8, ry + 8), label, _get_pil_font(font_size), rgb)

        _render_text_region(frame, x, y, w, h, draw)

    cv2.polylines(frame, [pts_array], isClosed=False, color=(150, 150, 150), thickness=2, lineType=cv2.LINE_AA)

    # Draw current position dot — held at the start/finish line during the
    # outlap (lap 0), since the car hasn't crossed the beacon yet. Red so it
    # survives chroma-keying against the green screen background.
    if data_log.lap_number_at(time_sec) == 0:
        cur_lat, cur_lon = data_log.track_lat[0], data_log.track_lon[0]
    else:
        cur_lat = data_log.value_at("GPS Latitude", time_sec)
        cur_lon = data_log.value_at("GPS Longitude", time_sec)
    dot = to_px(cur_lat, cur_lon)
    cv2.circle(frame, dot, 6, (0, 0, 255), -1, cv2.LINE_AA)


def _data_trace_geometry(data_log: "DataLog", widget: "OverlayWidget", time_sec: float,
                         x: float, y: float, w: float, h: float):
    """Shared by the export renderer and the live preview so both plot the
    same thing. The window is centred on the present, so half of it shows
    what's coming up. Returns (xs, ys, now_y, label_px, (px0, py0, px1, py1))
    — point coordinates in the caller's pixel space, the y of the present
    value (at the plot's horizontal centre), the label font size, and the
    plot area — or None when there's nothing to plot."""
    pad = max(3.0, min(w, h) * 0.06)
    label_px = max(8, int(h * 0.18)) if widget.label else 0
    px0, px1 = x + pad, x + w - pad
    py0, py1 = y + pad + label_px, y + h - pad
    if px1 - px0 < 2 or py1 - py0 < 2 or not widget.channel or data_log is None:
        return None
    n = int(max(20, min(300, (px1 - px0) // 2)))
    half = widget.trace_window / 2
    res = data_log.trace_values(widget.channel, time_sec - half, time_sec + half, n)
    if res is None:
        return None
    frac, vals = res
    lo, hi = widget.min_val, widget.max_val
    span = (hi - lo) or 1.0

    def to_y(v):
        return py1 - np.clip((v - lo) / span, 0.0, 1.0) * (py1 - py0)

    xs = px0 + frac * (px1 - px0)
    now_y = float(to_y(data_log.value_at(widget.channel, time_sec)))
    return xs, to_y(vals), now_y, label_px, (px0, py0, px1, py1)


def _draw_data_trace(frame, x, y, w, h, widget: "OverlayWidget", data_log: "DataLog", time_sec: float):
    cv2.rectangle(frame, (x, y), (x + w, y + h), (20, 20, 20), -1)
    geom = _data_trace_geometry(data_log, widget, time_sec, x, y, w, h)
    label_px = max(8, int(h * 0.18)) if widget.label else 0
    if widget.label:
        rgb = tuple(reversed(widget.text_color))

        def draw(d: ImageDraw.ImageDraw, rx, ry, rw, rh):
            _pil_draw_text(d, (rx + 6, ry + 4), widget.label, _get_pil_font(label_px), rgb)

        _render_text_region(frame, x, y, w, h, draw)
    if geom is None:
        return
    xs, ys, now_y, _, (px0, py0, px1, py1) = geom
    grid = (60, 60, 60)
    cv2.line(frame, (int(px0), int(py0)), (int(px1), int(py0)), grid, 1)
    cv2.line(frame, (int(px0), int(py1)), (int(px1), int(py1)), grid, 1)
    cx = (px0 + px1) / 2
    cv2.line(frame, (int(round(cx)), int(py0)), (int(round(cx)), int(py1)), (170, 170, 170), 1, cv2.LINE_AA)

    thickness = max(1, int(round(2 * widget.scale_y)))
    future_color = tuple(int(c * 0.45) for c in widget.color)
    split = int(np.searchsorted(xs, cx))
    for seg_x, seg_y, color in ((xs[:split + 1], ys[:split + 1], widget.color),
                                (xs[split:], ys[split:], future_color)):
        if len(seg_x) >= 2:
            pts = np.stack([seg_x, seg_y], axis=1).round().astype(np.int32).reshape(-1, 1, 2)
            cv2.polylines(frame, [pts], isClosed=False, color=color, thickness=thickness, lineType=cv2.LINE_AA)
    cv2.circle(frame, (int(round(cx)), int(round(now_y))), thickness + 2, widget.color, -1, cv2.LINE_AA)


def _g_meter_layout(data_log: "DataLog", widget: "OverlayWidget", time_sec: float,
                    x: float, y: float, w: float, h: float) -> dict:
    """Everything the G Meter draws, in the caller's pixel space — shared by
    the export and the live preview so the two can't drift apart.
      lines:  [((x0, y0), (x1, y1), is_axis)]  axes + tick marks
      icons:  [((x0, y0), (x1, y1))]  chevron symbols, drawn in the text color
      icon_width: stroke width for the icons
      highlights: [((x0, y0), (x1, y1))]  axis component bars, marker color
      highlight_width: stroke width for the highlights
      marker: (mx, my, size)
      texts:  [(text, ax, ay, align, px, bold)]  align "left"/"center"/"right";
              ay is the text's top, ax its left edge / centre / right edge"""
    long_g = data_log.value_at(widget.long_channel, time_sec) if (data_log and widget.long_channel) else 0.0
    lat_g = data_log.value_at(widget.lat_channel, time_sec) if (data_log and widget.lat_channel) else 0.0
    # Both axes are drawn sign-flipped by default (so braking moves the marker
    # up), matching AiM logs as tested; "Invert" restores the raw channel sign.
    if not widget.invert_long:
        long_g = -long_g
    if not widget.invert_lat:
        lat_g = -lat_g
    gsum = math.hypot(long_g, lat_g)

    pad = max(3.0, min(w, h) * 0.05)
    cx, cy = x + w / 2, y + h / 2
    rl, rt = max(0.1, widget.g_range_long), max(0.1, widget.g_range_lat)
    font_px = max(8, int(min(w, h) * 0.085))
    small_px = max(7, int(font_px * 0.6))

    # Axes stop short of the box edge to leave room for the end labels.
    v_top, v_bot = y + pad + small_px * 1.4, y + h - pad - small_px * 1.4
    h_left, h_right = x + pad + small_px * 1.2, x + w - pad - small_px * 1.2
    half_h, half_w = (v_bot - v_top) / 2, (h_right - h_left) / 2
    lines = [((cx, v_top), (cx, v_bot), True), ((h_left, cy), (h_right, cy), True)]
    tick = max(3.0, min(w, h) * 0.04)
    step = 0.5
    for axis_range, half, vertical in ((rl, half_h, True), (rt, half_w, False)):
        n = int(axis_range / step + 1e-6)
        for i in range(-n, n + 1):
            if i == 0:
                continue
            off = i * step / axis_range * half
            if vertical:
                lines.append(((cx - tick, cy - off), (cx + tick, cy - off), False))
            else:
                lines.append(((cx + off, cy - tick), (cx + off, cy + tick), False))

    mx = cx + max(-1.0, min(1.0, lat_g / rt)) * half_w
    my = cy - max(-1.0, min(1.0, long_g / rl)) * half_h
    marker = (mx, my, max(2.0, min(w, h) * 0.045 * widget.marker_scale))
    # Component bars along each axis, from the centre out to the marker's
    # projection — drawn in the marker colour.
    highlights = [((cx, cy), (cx, my)), ((cx, cy), (mx, cy))]
    highlight_width = max(2.0, min(w, h) * 0.022)

    # Chevron icons: a double "up" beside a double "down" for longitudinal,
    # « » for lateral. Drawn as line segments so preview and export match.
    s = font_px * 0.32

    def chevron(px, py, dx, dy):
        # tip at (px + dx*s, py + dy*s), pointing in direction (dx, dy)
        tip = (px + dx * s * 0.5, py + dy * s * 0.5)
        if dx == 0:
            return [((px - s * 0.7, tip[1] - dy * s), tip), ((px + s * 0.7, tip[1] - dy * s), tip)]
        return [((tip[0] - dx * s, py - s * 0.7), tip), ((tip[0] - dx * s, py + s * 0.7), tip)]

    def double(px, py, dx, dy):
        return chevron(px - dx * s * 0.6, py - dy * s * 0.6, dx, dy) + \
               chevron(px + dx * s * 0.6, py + dy * s * 0.6, dx, dy)

    line_h = font_px * 1.2
    icon_h = font_px
    d = widget.decimals
    right = x + w - pad
    icons = []
    # Longitudinal: top-right, icon above value
    ix, iy = right - s * 2.5, y + pad + icon_h / 2
    icons += double(ix - s * 1.3, iy, 0, -1) + double(ix + s * 1.3, iy, 0, 1)
    # Lateral: bottom-right, icon above value
    lx, ly = right - s * 3.0, y + h - pad - line_h - icon_h / 2
    icons += double(lx - s * 1.8, ly, -1, 0) + double(lx + s * 1.8, ly, 1, 0)

    texts = [
        ("Σ", x + pad, y + pad, "left", font_px, True),
        (f"{gsum:.{d}f}G", x + pad, y + pad + line_h, "left", font_px, True),
        (f"{abs(long_g):.{d}f}G", right, y + pad + icon_h + 2, "right", font_px, True),
        (f"{abs(lat_g):.{d}f}G", right, y + h - pad - line_h, "right", font_px, True),
        ("BRAKE", cx, y + pad, "center", small_px, False),
        ("ACCEL", cx, y + h - pad - small_px, "center", small_px, False),
        ("R", x + pad, cy - small_px / 2, "left", small_px, False),
        ("L", x + w - pad, cy - small_px / 2, "right", small_px, False),
    ]
    return {"lines": lines, "icons": icons, "icon_width": max(1.5, font_px * 0.09),
            "highlights": highlights, "highlight_width": highlight_width,
            "marker": marker, "texts": texts}


def _draw_g_meter(frame, x, y, w, h, widget: "OverlayWidget", data_log: "DataLog", time_sec: float):
    cv2.rectangle(frame, (x, y), (x + w, y + h), (20, 20, 20), -1)
    lay = _g_meter_layout(data_log, widget, time_sec, x, y, w, h)
    for (x0, y0), (x1, y1), is_axis in lay["lines"]:
        cv2.line(frame, (int(round(x0)), int(round(y0))), (int(round(x1)), int(round(y1))),
                 (150, 150, 150) if is_axis else (110, 110, 110), 1, cv2.LINE_AA)
    rgb = tuple(reversed(widget.text_color))

    def draw(d: ImageDraw.ImageDraw, rx, ry, rw, rh):
        for text, ax, ay, align, px, bold in lay["texts"]:
            tw = _pil_text_size(text, px, bold=bold)[0]
            tx = ax - x - (tw if align == "right" else tw / 2 if align == "center" else 0)
            _pil_draw_text(d, (rx + int(tx), ry + int(ay - y)), text, _get_pil_font(px, bold=bold), rgb)

    _render_text_region(frame, x, y, w, h, draw)
    icon_thick = max(1, int(round(lay["icon_width"])))
    for (x0, y0), (x1, y1) in lay["icons"]:
        cv2.line(frame, (int(round(x0)), int(round(y0))), (int(round(x1)), int(round(y1))),
                 widget.text_color, icon_thick, cv2.LINE_AA)
    hl_thick = max(1, int(round(lay["highlight_width"])))
    for (x0, y0), (x1, y1) in lay["highlights"]:
        cv2.line(frame, (int(round(x0)), int(round(y0))), (int(round(x1)), int(round(y1))),
                 widget.color, hl_thick, cv2.LINE_AA)
    mx, my, size = lay["marker"]
    half = size * 0.75
    cv2.rectangle(frame, (int(round(mx - half)), int(round(my - half))),
                  (int(round(mx + half)), int(round(my + half))), widget.color, -1)


def _track_map_layout(data_log: "DataLog", rect: QRect, time_sec: float, rotation: int = 0,
                      top_inset: float = 0.0):
    """Map the lap-1 reference GPS path + current position into QPoints within rect,
    for use by both the canvas live preview and (in principle) any other Qt-side view."""
    if not data_log.track_bounds:
        return None

    # Bounds and the downsampled outline are precomputed once at load time
    # (DataLog._build_track_reference) instead of being rebuilt from the full
    # array — track_lat/track_lon never change between paints, so redoing
    # this min/max + downsampling on every single live-preview frame was
    # pure waste.
    pad = 4
    x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()

    def to_pt(lat, lon):
        u, v = _track_map_uv(lat, lon, data_log.track_bounds, rotation)
        return QPoint(int(u * (w - pad * 2) + x + pad),
                      int(v * (h - top_inset - pad * 2) + y + top_inset + pad))

    pts = [to_pt(lat, lon) for lat, lon in data_log.track_downsampled]

    if data_log.lap_number_at(time_sec) == 0:
        cur_lat, cur_lon = data_log.track_lat[0], data_log.track_lon[0]
    else:
        cur_lat = data_log.value_at("GPS Latitude", time_sec)
        cur_lon = data_log.value_at("GPS Longitude", time_sec)
    dot = to_pt(cur_lat, cur_lon)

    return pts, dot


def _fit_pt_for_text(text: str, max_w: float, max_h: float, bold: bool = False,
                      family: str = "Monospace", min_pt: float = 6.0) -> float:
    """Largest QFont point size (float — avoids the int-truncation rounding
    that made small font-size adjustments invisible) at which `text` fits
    within max_w x max_h. cv2's Hershey Simplex (used for the actual export
    render) and Qt's Monospace are very different fonts — at the "same"
    pixel size Hershey renders roughly 2x wider for the same height — so
    deriving the preview's point size from font_size alone (matching
    height) left huge dead space, while fitting only to width (the older
    approach) let height drift out of proportion. Fitting both at once and
    taking whichever is the binding constraint avoids both failure modes."""
    probe_pt = 100.0
    font = QFont(family)
    font.setPointSizeF(probe_pt)
    font.setBold(bold)
    metrics = QFontMetrics(font)
    probe_w = max(1, metrics.horizontalAdvance(text))
    probe_h = max(1, metrics.height())
    pt = probe_pt * min(max_w / probe_w, max_h / probe_h)
    return max(min_pt, pt)


# ---------------------------------------------------------------------------
# Canvas widget (the drag/drop overlay editor)
# ---------------------------------------------------------------------------

_HWACCEL_DEVICES = ("cuda", "d3d11va", "dxva2")


def _open_av_video(path: str):
    """Opens `path` with GPU decoding if any backend works, else threaded CPU.
    On 2.7K HEVC DJI footage GPU decode makes an exact seek ~7x faster than
    cv2.VideoCapture (~110 ms vs ~800 ms)."""
    for dev in _HWACCEL_DEVICES:
        try:
            container = av.open(path, hwaccel=HWAccel(device_type=dev, allow_software_fallback=False))
            stream = container.streams.video[0]
            next(container.decode(stream))  # hwaccel failures only surface on first decode
            container.seek(0, stream=stream, backward=True)
            return container, stream
        except Exception:
            try:
                container.close()
            except Exception:
                pass
    container = av.open(path)
    stream = container.streams.video[0]
    stream.thread_type = "AUTO"
    return container, stream


class _VideoFrameWorker(QObject):
    """Owns a PyAV decoder and does all decode/seek work for the live preview
    on a background thread, so a slow seek never stalls painting or the
    playback timer on the GUI thread."""

    frameReady = pyqtSignal(QImage)

    _MAX_SEQUENTIAL_GAP = 2.0   # sec: decode forward instead of seeking
    _MAX_OVERSHOOT = 0.2        # sec: reuse current frame when slightly behind it
    _PREVIEW_MAX_W = 1920       # downscale for display; converting full 2.7K to RGB is wasted work

    def __init__(self):
        super().__init__()
        self._container = None
        self._stream = None
        self._frames = None      # live decode iterator, reset on every seek
        self._last_t = -1.0
        self._last_qimg: QImage | None = None
        self._out_size: tuple[int, int] | None = None
        self._half_frame = 0.02
        # Written by the GUI thread just before each request is emitted, so a
        # queued request can tell it's been superseded and skip its decode.
        self._latest_t: float = -1.0

    def open_video(self, path: str):
        self.close_video()
        if not path:
            return
        try:
            self._container, self._stream = _open_av_video(path)
        except Exception:
            self._container = self._stream = None
            return
        self._frames = self._container.decode(self._stream)
        w, h = self._stream.codec_context.width, self._stream.codec_context.height
        scale = min(1.0, self._PREVIEW_MAX_W / max(1, w))
        self._out_size = (int(w * scale) // 2 * 2, int(h * scale) // 2 * 2)
        rate = float(self._stream.average_rate or 30)
        self._half_frame = 0.5 / rate

    def close_video(self):
        if self._container is not None:
            self._container.close()
        self._container = self._stream = self._frames = None
        self._last_t = -1.0
        self._last_qimg = None

    def _next_frame(self):
        try:
            f = next(self._frames)
        except (StopIteration, av.error.EOFError):
            return None
        self._last_t = f.time if f.time is not None else self._last_t
        return f

    def _seek(self, t: float):
        self._container.seek(int(max(0.0, t) / self._stream.time_base), stream=self._stream, backward=True)
        self._frames = self._container.decode(self._stream)
        self._last_t = -1.0

    def _decode_until(self, t: float):
        """Decodes forward until reaching `t`; None if superseded or EOF."""
        f = None
        while True:
            if self._latest_t != t:
                return None
            nf = self._next_frame()
            if nf is None:
                return f
            f = nf
            if self._last_t >= t - self._half_frame:
                return f

    def _emit(self, f):
        if f is None:
            self.frameReady.emit(QImage())
            return
        w, h = self._out_size
        arr = f.to_ndarray(format="rgb24", width=w, height=h)
        qimg = QImage(arr.data, w, h, arr.strides[0], QImage.Format.Format_RGB888).copy()
        self._last_qimg = qimg
        self.frameReady.emit(qimg)

    def seek_request(self, t: float):
        """Playback path: decodes forward from the current position when the
        target is just ahead, only seeking for real jumps. Emits a null
        QImage for "no frame" (e.g. before the video's t=0)."""
        if self._container is None or t < 0:
            self.frameReady.emit(QImage())
            return
        if self._latest_t != t:
            return
        delta = t - self._last_t
        if -self._MAX_OVERSHOOT <= delta <= self._half_frame and self._last_qimg is not None:
            self.frameReady.emit(self._last_qimg)
            return
        if not (0 <= delta <= self._MAX_SEQUENTIAL_GAP):
            self._seek(t)
        f = self._decode_until(t)
        if self._latest_t == t:
            self._emit(f)

    def seek_exact(self, t: float):
        """Always lands on the exact frame at `t` (frame-step, scrub release)."""
        if self._container is None or t < 0:
            self.frameReady.emit(QImage())
            return
        if self._latest_t != t:
            return
        delta = t - self._last_t
        if abs(delta) <= self._half_frame and self._last_qimg is not None:
            self.frameReady.emit(self._last_qimg)
            return
        if not (0 <= delta <= self._MAX_SEQUENTIAL_GAP):
            self._seek(t)
        f = self._decode_until(t)
        if self._latest_t == t:
            self._emit(f)

    def seek_keyframe(self, t: float):
        """Fast, approximate: shows the keyframe at or before `t`. Used while
        dragging the scrubber, where an exact decode each move would lag."""
        if self._container is None or t < 0:
            self.frameReady.emit(QImage())
            return
        if self._latest_t != t:
            return
        self._seek(t)
        self._emit(self._next_frame())


class OverlayCanvas(QWidget):
    """Interactive canvas where users position overlay widgets."""

    selection_changed = pyqtSignal(object)  # emits selected OverlayWidget or None
    requestFrame = pyqtSignal(float)       # -> _VideoFrameWorker.seek_request
    requestFrameExact = pyqtSignal(float)  # -> _VideoFrameWorker.seek_exact (bypasses overshoot)
    requestFrameKeyframe = pyqtSignal(float)  # -> _VideoFrameWorker.seek_keyframe (fast drag preview)
    _openVideoRequested = pyqtSignal(str)  # -> _VideoFrameWorker.open_video
    _closeVideoRequested = pyqtSignal()    # -> _VideoFrameWorker.close_video

    # width:height ratios for each non-"Original" aspect ratio option.
    ASPECT_RATIOS = {
        "Original": None,
        "4:3": 4 / 3,
        "16:9": 16 / 9,
        "21:9": 21 / 9,
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self.overlay_width = 1920
        self.overlay_height = 1080
        self.aspect_ratio = "Original"
        # User-draggable offset from the crop box's default centered position
        # (clamped to stay on-overlay in crop_rect() below).
        self.crop_offset_x = 0
        self.crop_offset_y = 0
        self._dragging_crop = False
        self._crop_drag_last = QPoint()
        self.widgets: list[OverlayWidget] = []
        self.selected: OverlayWidget | None = None
        self._drag_offset = QPoint()
        self._dragging = False
        self._resize_handle = False
        self.setMinimumSize(640, 360)
        self.setMouseTracking(True)
        self._preview_time = 0.0
        self._preview_progress_sec = 0.0
        self._data_log: DataLog | None = None
        self._preview_pixmap: QPixmap | None = None
        self._video_cap: cv2.VideoCapture | None = None
        self._video_offset = 0.0
        self._exact_seek_pending = False
        self._keyframe_seek = False
        self._last_paint_time: float | None = None
        self.fps = 0.0
        self.frametime_ms = 0.0

        # Live-preview decode runs on its own thread (see _VideoFrameWorker)
        # so a slow seek/decode never blocks paintEvent or the playback timer.
        self._video_last_qimage: QImage | None = None
        self._video_thread = QThread(self)
        self._video_worker = _VideoFrameWorker()
        self._video_worker.moveToThread(self._video_thread)
        self.requestFrame.connect(self._video_worker.seek_request)
        self.requestFrameExact.connect(self._video_worker.seek_exact)
        self.requestFrameKeyframe.connect(self._video_worker.seek_keyframe)
        self._openVideoRequested.connect(self._video_worker.open_video)
        self._closeVideoRequested.connect(self._video_worker.close_video)
        self._video_worker.frameReady.connect(self._on_frame_ready)
        self._video_thread.start()

    def shutdown(self):
        """Stops the decode thread cleanly — call before app exit."""
        self._video_thread.quit()
        self._video_thread.wait()

    def _on_frame_ready(self, qimg: QImage):
        self._video_last_qimage = qimg if not qimg.isNull() else None
        self.update()

    def set_resolution(self, w: int, h: int):
        self.overlay_width = w
        self.overlay_height = h
        self.update()

    def set_aspect_ratio(self, ratio_name: str):
        self.aspect_ratio = ratio_name if ratio_name in self.ASPECT_RATIOS else "Original"
        self.update()

    def crop_rect(self) -> tuple[int, int, int, int]:
        """(x, y, w, h) in overlay pixels — the region widgets are confined to
        and, on export, the region the output video is cropped to. Prefers
        expanding to the full canvas width and cropping vertically; only
        crops horizontally instead if the ratio is too tall to fit that way.
        Centered by default, but draggable via crop_offset_x/y (clamped here
        so the box can't be dragged off the overlay).

        Note: this clamps and overwrites self.crop_offset_x/y as a side
        effect — not a pure getter. The crop-drag handler in
        mouseMoveEvent relies on that: it reads the rect before and after
        nudging the offset to get the *actual* (possibly clamped) delta to
        apply to widgets, so don't "simplify" this into a pure function
        without updating that call site too."""
        ratio = self.ASPECT_RATIOS.get(self.aspect_ratio)
        ow, oh = self.overlay_width, self.overlay_height
        if ratio is None:
            return 0, 0, ow, oh

        crop_w, crop_h = ow, round(ow / ratio)
        if crop_h > oh:
            crop_h = oh
            crop_w = round(crop_h * ratio)
        crop_w = max(1, min(ow, crop_w))
        crop_h = max(1, min(oh, crop_h))
        base_x = (ow - crop_w) // 2
        base_y = (oh - crop_h) // 2
        self.crop_offset_x = max(-base_x, min(base_x, self.crop_offset_x))
        self.crop_offset_y = max(-base_y, min(base_y, self.crop_offset_y))
        x = base_x + self.crop_offset_x
        y = base_y + self.crop_offset_y
        return x, y, crop_w, crop_h

    def set_data_log(self, dl: DataLog):
        self._data_log = dl

    def set_preview_time(self, t: float, progress_sec: float | None = None,
                         exact_seek: bool = False, keyframe_seek: bool = False):
        """t is the absolute data-log time, used to look up widget channel
        values. progress_sec is the zero-based time since the start of the
        selected lap range (or the whole log if no lap is selected) — that's
        the basis the video offset is measured against, so dialing in an
        offset means the same thing regardless of which lap you're viewing.
        exact_seek=True forces a full video seek (used by frame-step so
        backward steps always decode the correct frame). keyframe_seek=True
        shows the nearest keyframe instead, for fast scrubber dragging."""
        self._preview_time = t
        self._preview_progress_sec = progress_sec if progress_sec is not None else t
        self._exact_seek_pending = exact_seek
        self._keyframe_seek = keyframe_seek
        self.update()

    def set_video(self, path: str | None):
        """Loads a source video to preview behind the overlay, replacing the
        green-screen fill, so positioning/offset can be judged against the
        real footage instead of compositing in DaVinci first.

        Opens its own capture here too (kept on the GUI thread) purely for
        immediate metadata (isOpened()/fps) that callers check right after
        loading — actual per-frame decoding during playback happens on
        _video_worker's thread instead, via requestFrame/_openVideoRequested."""
        if self._video_cap is not None:
            self._video_cap.release()
            self._video_cap = None
        if path:
            cap = cv2.VideoCapture(path)
            if cap.isOpened():
                self._video_cap = cap
        self._video_last_qimage = None
        if path:
            self._openVideoRequested.emit(path)
        else:
            self._closeVideoRequested.emit()
        self.update()

    def set_video_offset(self, offset_sec: float):
        """offset_sec is the video's own t=0 expressed as an absolute
        session time: the video frame shown at absolute session time t is
        the one at video time (t - offset_sec). This stays constant
        regardless of which lap is currently selected — selecting a
        different lap doesn't change where the video actually starts."""
        self._video_offset = offset_sec
        self.update()

    def video_time_for(self, absolute_t: float) -> float:
        return absolute_t - self._video_offset

    def _scale(self) -> tuple[float, float, float, float]:
        """Returns (scale, offset_x, offset_y, scale) to map overlay coords to canvas."""
        cw, ch = self.width(), self.height()
        ow, oh = self.overlay_width, self.overlay_height
        scale = min(cw / ow, ch / oh)
        ox = (cw - ow * scale) / 2
        oy = (ch - oh * scale) / 2
        return scale, ox, oy

    def _to_canvas(self, x, y) -> QPoint:
        s, ox, oy = self._scale()
        return QPoint(int(x * s + ox), int(y * s + oy))

    def _to_overlay(self, cx, cy) -> tuple[int, int]:
        s, ox, oy = self._scale()
        return int((cx - ox) / s), int((cy - oy) / s)

    @staticmethod
    def _fit_rect(outer: QRect, content_w: int, content_h: int) -> QRect:
        """Largest rect with content's own aspect ratio, centered within
        `outer` — so a 4:3 source doesn't get stretched to fill a 16:9
        overlay canvas."""
        if content_w <= 0 or content_h <= 0:
            return outer
        scale = min(outer.width() / content_w, outer.height() / content_h)
        w, h = int(content_w * scale), int(content_h * scale)
        x = outer.x() + (outer.width() - w) // 2
        y = outer.y() + (outer.height() - h) // 2
        return QRect(x, y, w, h)

    def paintEvent(self, event):
        # Preview framerate/frametime — exponential moving average so it
        # doesn't jitter wildly between individual paints.
        now = time.perf_counter()
        if self._last_paint_time is not None:
            dt = now - self._last_paint_time
            if dt > 0:
                inst_fps = 1.0 / dt
                self.fps = inst_fps if self.fps == 0.0 else self.fps * 0.9 + inst_fps * 0.1
                self.frametime_ms = dt * 1000.0
        self._last_paint_time = now

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Background: checkerboard to represent green screen
        s, ox, oy = self._scale()
        ow = self.overlay_width * s
        oh = self.overlay_height * s
        painter.fillRect(0, 0, self.width(), self.height(), QColor(30, 30, 30))
        frame_rect = QRect(int(ox), int(oy), int(ow), int(oh))
        # Fire off the decode for this frame asynchronously (the worker
        # thread emits frameReady -> _on_frame_ready -> update() whenever it
        # lands) and paint whatever's already decoded right now, rather than
        # blocking this paint on a possibly-slow seek/decode.
        vt = self.video_time_for(self._preview_time)
        # Written from the GUI thread before emitting so the worker can drop
        # requests that a newer one has already superseded.
        self._video_worker._latest_t = vt
        if self._keyframe_seek:
            # Dragging the scrubber: show the nearest keyframe now; the next
            # repaint (triggered by that frame landing) refines to exact.
            self._keyframe_seek = False
            self._exact_seek_pending = False
            self.requestFrameKeyframe.emit(vt)
        elif self._exact_seek_pending:
            self._exact_seek_pending = False
            self.requestFrameExact.emit(vt)
        else:
            self.requestFrame.emit(vt)
        qimg = self._video_last_qimage
        if qimg is not None:
            painter.fillRect(frame_rect, QColor(0, 0, 0))
            painter.drawImage(self._fit_rect(frame_rect, qimg.width(), qimg.height()), qimg)
        else:
            painter.fillRect(frame_rect, QColor(0, 180, 0))

        # Dim the area outside the aspect-ratio crop box (editor guide only —
        # never rendered into the export).
        if self.aspect_ratio != "Original":
            cx, cy, cw, ch = self.crop_rect()
            crop_tl = self._to_canvas(cx, cy)
            crop_br = self._to_canvas(cx + cw, cy + ch)
            crop_screen_rect = QRect(crop_tl, crop_br)
            dim = QColor(0, 0, 0, 140)
            painter.fillRect(QRect(frame_rect.topLeft(), QPoint(frame_rect.right(), crop_screen_rect.top())), dim)
            painter.fillRect(QRect(QPoint(frame_rect.left(), crop_screen_rect.bottom()), frame_rect.bottomRight()), dim)
            painter.fillRect(QRect(frame_rect.topLeft(), QPoint(crop_screen_rect.left(), frame_rect.bottom())), dim)
            painter.fillRect(QRect(QPoint(crop_screen_rect.right(), frame_rect.top()), frame_rect.bottomRight()), dim)

        # Draw each widget as a placeholder rectangle
        for w in self.widgets:
            # Per-widget time offset compensates channels (e.g. CAN bus data)
            # that lag behind GPS-derived ones — shifting this widget's own
            # data lookup forward/back without touching the shared timeline.
            wt = self._preview_time + w.time_offset
            tl = self._to_canvas(w.x, w.y)
            br = self._to_canvas(w.x + w.w, w.y + w.h)
            rect = QRect(tl, br)

            bg = QColor(20, 20, 20, 200)
            painter.fillRect(rect, bg)

            # The widget's own color outline is only meaningful for Bar
            # Graph (it doubles as the fill color); for everything else it
            # was just decorative clutter. Selection still needs a visible
            # border regardless of type, so editing remains usable.
            if w.widget_type == "Bar Graph" or w.selected:
                pen = QPen(QColor(*reversed(w.color)) if len(w.color) == 3 else QColor(0, 255, 0))
                pen.setWidth(2 if not w.selected else 3)
                if w.selected:
                    pen.setStyle(Qt.PenStyle.DashLine)
                painter.setPen(pen)
                painter.drawRect(rect)

            if w.widget_type == "Track Map" and self._data_log:
                layout = _track_map_layout(self._data_log, rect, wt, w.map_rotation,
                                           _track_map_label_band(w.label, w.font_size) * s)
                if layout:
                    pts, dot = layout
                    track_pen = QPen(QColor(150, 150, 150))
                    track_pen.setWidth(2)
                    painter.setPen(track_pen)
                    for i in range(1, len(pts)):
                        painter.drawLine(pts[i - 1], pts[i])
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(255, 0, 0))
                    painter.drawEllipse(dot, 5, 5)
                    painter.setBrush(Qt.BrushStyle.NoBrush)

            elif w.widget_type == "Bar Graph":
                val = self._data_log.value_at(w.channel, wt) if (self._data_log and w.channel) else 0.0
                lo, hi = w.min_val, w.max_val
                pct = max(0.0, min(1.0, (val - lo) / (hi - lo))) if hi != lo else 0.0
                inner = rect.adjusted(3, 3, -3, -3)
                painter.fillRect(inner, QColor(15, 15, 15))
                bar_color = QColor(*reversed(w.color)) if len(w.color) == 3 else QColor(0, 255, 0)
                bar_w = int(inner.width() * pct)
                if bar_w > 0:
                    painter.fillRect(QRect(inner.x(), inner.y(), bar_w, inner.height()), bar_color)

            elif w.widget_type == "Data Trace":
                geom = _data_trace_geometry(self._data_log, w, wt, rect.x(), rect.y(),
                                            rect.width(), rect.height())
                label_px = max(8, int(rect.height() * 0.18)) if w.label else 0
                if w.label:
                    label_font = QFont("Monospace")
                    label_font.setPixelSize(label_px)
                    painter.setFont(label_font)
                    painter.setPen(QPen(QColor(*reversed(w.text_color))))
                    painter.drawText(rect.adjusted(6, 4, -4, -4),
                                     Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop, w.label)
                if geom is not None:
                    xs, ys, now_y, _, (px0, py0, px1, py1) = geom
                    painter.setPen(QPen(QColor(60, 60, 60), 1))
                    painter.drawLine(QPointF(px0, py0), QPointF(px1, py0))
                    painter.drawLine(QPointF(px0, py1), QPointF(px1, py1))
                    cx = (px0 + px1) / 2
                    painter.setPen(QPen(QColor(170, 170, 170), 1))
                    painter.drawLine(QPointF(cx, py0), QPointF(cx, py1))

                    trace_color = QColor(*reversed(w.color))
                    future_color = QColor(*(int(c * 0.45) for c in reversed(w.color)))
                    width = max(1.0, 2 * w.scale_y * s)
                    split = int(np.searchsorted(xs, cx))
                    for seg_x, seg_y, color in ((xs[:split + 1], ys[:split + 1], trace_color),
                                                (xs[split:], ys[split:], future_color)):
                        if len(seg_x) >= 2:
                            pen = QPen(color)
                            pen.setWidthF(width)
                            painter.setPen(pen)
                            painter.drawPolyline(QPolygonF([QPointF(px, py) for px, py in zip(seg_x, seg_y)]))
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(trace_color)
                    r = width + 2
                    painter.drawEllipse(QPointF(cx, now_y), r, r)
                    painter.setBrush(Qt.BrushStyle.NoBrush)

            elif w.widget_type == "G Meter":
                lay = _g_meter_layout(self._data_log, w, wt, rect.x(), rect.y(), rect.width(), rect.height())
                for (x0, y0), (x1, y1), is_axis in lay["lines"]:
                    painter.setPen(QPen(QColor(150, 150, 150) if is_axis else QColor(110, 110, 110), 1))
                    painter.drawLine(QPointF(x0, y0), QPointF(x1, y1))
                text_qcolor = QColor(*reversed(w.text_color))
                painter.setPen(QPen(text_qcolor))
                for text, ax, ay, align, px, bold in lay["texts"]:
                    g_font = QFont("Monospace")
                    g_font.setPixelSize(px)
                    g_font.setBold(bold)
                    painter.setFont(g_font)
                    fm = painter.fontMetrics()
                    tw = fm.horizontalAdvance(text)
                    tx = ax - (tw if align == "right" else tw / 2 if align == "center" else 0)
                    painter.drawText(QPointF(tx, ay + fm.ascent()), text)
                icon_pen = QPen(text_qcolor)
                icon_pen.setWidthF(lay["icon_width"])
                painter.setPen(icon_pen)
                for (x0, y0), (x1, y1) in lay["icons"]:
                    painter.drawLine(QPointF(x0, y0), QPointF(x1, y1))
                hl_pen = QPen(QColor(*reversed(w.color)))
                hl_pen.setWidthF(lay["highlight_width"])
                painter.setPen(hl_pen)
                for (x0, y0), (x1, y1) in lay["highlights"]:
                    painter.drawLine(QPointF(x0, y0), QPointF(x1, y1))
                mx, my, size = lay["marker"]
                half = size * 0.75
                painter.fillRect(QRectF(mx - half, my - half, half * 2, half * 2), QColor(*reversed(w.color)))

            # Label
            painter.setPen(QPen(QColor(220, 220, 220)))
            pt_size = max(6, int(w.font_size / BASE_FONT_SIZE * 10 * s))
            font = QFont("Monospace", pt_size)
            painter.setFont(font)
            if w.widget_type == "Track Map":
                # Same size/offset as the export so it fits the band reserved above the map.
                map_font = QFont("Monospace")
                map_font.setPixelSize(max(6, int(w.font_size * s)))
                painter.setFont(map_font)
                painter.setPen(QPen(QColor(*reversed(w.text_color))))
                off = int(8 * s)
                painter.drawText(rect.adjusted(off, off, -off, 0),
                                 Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop, w.label)
            elif w.widget_type == "Lap Timer":
                dl = self._data_log
                t = wt
                lap_lines = []
                if w.show_time:
                    lap_lines.append(("Time: ", _format_lap_clock(dl.lap_time_at(t)) if dl else "00:00:000"))
                if w.show_last:
                    last = dl.last_lap_time_at(t) if dl else None
                    lap_lines.append(("Last: ", _format_lap_clock(last) if last is not None else "--:--:---"))
                if w.show_best:
                    best = dl.best_lap_time_at(t) if dl else None
                    lap_lines.append(("Best: ", _format_lap_clock(best) if best is not None else "--:--:---"))
                if w.show_lap:
                    lap_lines.append(("Lap: ", str(dl.lap_number_at(t)) if dl else "0"))

                inner = rect.adjusted(8, 4, -4, -4)
                line_h = max(1, int(_lap_timer_line_gap(w.font_size) * s))
                text_color = QColor(*reversed(w.text_color)) if len(w.text_color) == 3 else QColor(255, 255, 255)

                # Fit to both the box's width (using the widest line that
                # could appear, so the font doesn't resize as lines change)
                # and line_h — taking whichever is the binding constraint.
                # Hershey Simplex (the export's font) and Qt's Monospace are
                # different enough that fitting only one dimension either
                # left dead space or let lines overlap/drift out of sync
                # with line_h at extreme widget scales.
                ref_text = "Time: 00:00:000" if any(l in ("Time: ", "Last: ", "Best: ") for l, _ in lap_lines) else "Lap: 0"
                fit_pt = _fit_pt_for_text(ref_text, inner.width(), line_h, bold=True)
                font = QFont("Monospace")
                font.setPointSizeF(fit_pt)
                bold_font = QFont(font)
                bold_font.setBold(True)

                def draw_line(top, label, value):
                    line_rect = QRect(inner.x(), top, inner.width(), line_h)
                    painter.setFont(font)
                    painter.setPen(QPen(text_color))
                    painter.drawText(line_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, label)
                    label_w = painter.fontMetrics().horizontalAdvance(label)
                    painter.setFont(bold_font)
                    value_rect = QRect(inner.x() + label_w, top, inner.width() - label_w, line_h)
                    painter.drawText(value_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, value)

                for i, (label, value) in enumerate(lap_lines):
                    draw_line(inner.y() + line_h * i, label, value)
            elif w.widget_type == "Bar Graph":
                val = self._data_log.value_at(w.channel, wt) if (self._data_log and w.channel) else 0.0
                text = f"{w.label}: {val:.{w.decimals}f}" if w.show_value else w.label
                inner = rect.adjusted(6, 6, -6, -6)

                # Grow the text to fill the bar's height (clamped to width),
                # same fit-to-box approach as the cv2 export.
                probe_pt = 20
                probe_metrics = QFontMetrics(QFont("Monospace", probe_pt))
                probe_w = probe_metrics.horizontalAdvance(text)
                probe_h = probe_metrics.height()
                fit_pt = max(6, int(min(probe_pt * inner.width() / max(1, probe_w),
                                         probe_pt * inner.height() / max(1, probe_h))))
                painter.setFont(QFont("Monospace", fit_pt))
                painter.setPen(QPen(QColor(*reversed(w.text_color)) if len(w.text_color) == 3 else QColor(255, 255, 255)))
                painter.drawText(inner, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)
            elif w.widget_type == "Numeric Display":
                # Same placement as the export (OverlayWidget.numeric_layout),
                # scaled to the canvas: each line's glyph top at `top`, centred.
                val = self._data_log.value_at(w.channel, wt) if (self._data_log and w.channel) else 0.0
                painter.setPen(QPen(QColor(*reversed(w.text_color))))
                for text, top, px, bold in w.numeric_layout(val):
                    num_font = QFont("Monospace")
                    num_font.setPixelSize(max(1, round(px * s)))
                    num_font.setBold(bold)
                    painter.setFont(num_font)
                    ink = QFontMetricsF(num_font).tightBoundingRect(text)
                    tx = rect.x() + (rect.width() - ink.width()) / 2 - ink.left()
                    ty = rect.y() + top * s - ink.top()
                    painter.drawText(QPointF(tx, ty), text)
            elif w.widget_type not in ("Data Trace", "G Meter"):  # these draw their own text above
                painter.drawText(rect.adjusted(4, 4, -4, -4), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                                 w.label)

            # Resize handle
            if w.selected:
                handle = QRect(br.x() - 8, br.y() - 8, 8, 8)
                painter.fillRect(handle, QColor(255, 255, 0))

        # Aspect-ratio crop box outline — editor guide only, drawn last so
        # it's visible over the widgets. Never rendered into the export.
        if self.aspect_ratio != "Original":
            cx, cy, cw, ch = self.crop_rect()
            crop_tl = self._to_canvas(cx, cy)
            crop_br = self._to_canvas(cx + cw, cy + ch)
            pen = QPen(QColor(255, 255, 0))
            pen.setWidth(2)
            pen.setStyle(Qt.PenStyle.DashLine)
            painter.setPen(pen)
            painter.drawRect(QRect(crop_tl, crop_br))

        painter.end()

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        ox, oy = self._to_overlay(event.position().x(), event.position().y())

        # Check resize handle first
        if self.selected:
            rx = self.selected.x + self.selected.w
            ry = self.selected.y + self.selected.h
            s, _, _ = self._scale()
            handle_px = 8 / s
            if abs(ox - rx) < handle_px and abs(oy - ry) < handle_px:
                self._resize_handle = True
                self._drag_offset = QPoint(ox, oy)
                return

        # Hit test widgets (reverse order = top-first)
        hit = None
        for w in reversed(self.widgets):
            if w.x <= ox <= w.x + w.w and w.y <= oy <= w.y + w.h:
                hit = w
                break

        for w in self.widgets:
            w.selected = (w is hit)
        self.selected = hit
        self._dragging = hit is not None
        self._resize_handle = False
        if hit:
            self._drag_offset = QPoint(ox - hit.x, oy - hit.y)
        elif self.aspect_ratio != "Original":
            # Nothing else hit — clicking inside the crop box drags it
            # (and everything currently placed within it) instead.
            cx, cy, cw, ch = self.crop_rect()
            if cx <= ox <= cx + cw and cy <= oy <= cy + ch:
                self._dragging_crop = True
                self._crop_drag_last = QPoint(ox, oy)
        self.selection_changed.emit(hit)
        self.update()

    def _overlaps_others(self, widget: "OverlayWidget", x: int, y: int, w: int, h: int) -> bool:
        for other in self.widgets:
            if other is widget:
                continue
            if x < other.x + other.w and x + w > other.x and y < other.y + other.h and y + h > other.y:
                return True
        return False

    def _find_free_spot(self, widget: "OverlayWidget") -> tuple[int, int]:
        """Find a position (within the aspect-ratio crop box) for a newly
        added widget that doesn't overlap existing ones."""
        cx, cy, cw, ch = self.crop_rect()
        step = 20
        x, y = cx + 50, cy + 50
        while self._overlaps_others(widget, x, y, widget.w, widget.h):
            y += step
            if y + widget.h > cy + ch:
                y = cy + 50
                x += step * 3
            if x + widget.w > cx + cw:
                break  # no free space left — place it anyway rather than loop forever
        return x, y

    def mouseMoveEvent(self, event):
        if self._dragging_crop:
            ox, oy = self._to_overlay(event.position().x(), event.position().y())
            old_cx, old_cy, _, _ = self.crop_rect()
            self.crop_offset_x += ox - self._crop_drag_last.x()
            self.crop_offset_y += oy - self._crop_drag_last.y()
            new_cx, new_cy, _, _ = self.crop_rect()
            # Apply however much the (possibly clamped) box actually moved to
            # every widget too, so they keep their position within the frame
            # instead of getting left behind as the crop box slides under them.
            dx, dy = new_cx - old_cx, new_cy - old_cy
            for w in self.widgets:
                w.x += dx
                w.y += dy
            self._crop_drag_last = QPoint(ox, oy)
            self.update()
            return
        if not (self._dragging or self._resize_handle):
            return
        ox, oy = self._to_overlay(event.position().x(), event.position().y())
        if self.selected:
            if self._resize_handle:
                base_w, base_h = self.selected.base_size
                new_w = max(20, ox - self.selected.x)
                new_h = max(10, oy - self.selected.y)
                prev_sx, prev_sy = self.selected.scale_x, self.selected.scale_y
                if self.selected.widget_type in FREE_ASPECT_TYPES:
                    # Independent x/y scaling via corner drag.
                    self.selected.scale_x = max(0.2, new_w / base_w)
                    self.selected.scale_y = max(0.2, new_h / base_h)
                else:
                    s = max(0.2, new_w / base_w)
                    self.selected.scale_x = s
                    self.selected.scale_y = s
                # Reject resizes that would make the widget overlap a neighbor
                # or grow past the aspect-ratio crop box.
                cx, cy, cw, ch = self.crop_rect()
                exceeds_crop = (self.selected.x + self.selected.w > cx + cw
                                or self.selected.y + self.selected.h > cy + ch)
                if exceeds_crop or self._overlaps_others(self.selected, self.selected.x, self.selected.y,
                                                           self.selected.w, self.selected.h):
                    self.selected.scale_x, self.selected.scale_y = prev_sx, prev_sy
            else:
                cx, cy, cw, ch = self.crop_rect()
                new_x = max(cx, min(cx + cw - self.selected.w, ox - self._drag_offset.x()))
                new_y = max(cy, min(cy + ch - self.selected.h, oy - self._drag_offset.y()))
                w_, h_ = self.selected.w, self.selected.h
                # Try the full move; if it would overlap, slide along whichever
                # single axis still works, so dragging diagonally past another
                # widget slides along its edge instead of just freezing.
                if not self._overlaps_others(self.selected, new_x, new_y, w_, h_):
                    self.selected.x, self.selected.y = new_x, new_y
                elif not self._overlaps_others(self.selected, new_x, self.selected.y, w_, h_):
                    self.selected.x = new_x
                elif not self._overlaps_others(self.selected, self.selected.x, new_y, w_, h_):
                    self.selected.y = new_y
            self.update()

    def mouseReleaseEvent(self, event):
        self._dragging = False
        self._resize_handle = False
        self._dragging_crop = False

    def add_widget(self, widget_type: str):
        w = OverlayWidget(widget_type)
        if widget_type == "G Meter" and self._data_log:
            chans = self._data_log.channels
            w.long_channel = next((c for c in G_METER_LONG_CHANNELS if c in chans), "")
            w.lat_channel = next((c for c in G_METER_LAT_CHANNELS if c in chans), "")
        w.x, w.y = self._find_free_spot(w)
        self.widgets.append(w)
        for ww in self.widgets:
            ww.selected = False
        w.selected = True
        self.selected = w
        self.selection_changed.emit(w)
        self.update()

    def delete_selected(self):
        if self.selected in self.widgets:
            self.widgets.remove(self.selected)
            self.selected = None
            self.selection_changed.emit(None)
            self.update()


# ---------------------------------------------------------------------------
# Widget property panel
# ---------------------------------------------------------------------------

class PropertiesPanel(QWidget):
    """Panel to configure the selected overlay widget."""

    changed = pyqtSignal()

    def __init__(self, channels: list[str], parent=None):
        super().__init__(parent)
        self._widget: OverlayWidget | None = None
        self._channels = channels
        self._data_log: DataLog | None = None
        self._build_ui()

    def set_data_log(self, dl: "DataLog"):
        self._data_log = dl

    def _build_ui(self):
        layout = QFormLayout(self)

        self.lbl_type = QLabel("—")
        layout.addRow("Type:", self.lbl_type)

        self.txt_label = QLineEdit()
        self.txt_label.textChanged.connect(self._on_label)
        layout.addRow("Label:", self.txt_label)

        self.btn_color = QPushButton("Color…")
        self.btn_color.clicked.connect(self._on_pick_color)
        layout.addRow("Color:", self.btn_color)

        self.chk_show_value = QCheckBox("Show numeric value")
        self.chk_show_value.toggled.connect(self._on_show_value)
        layout.addRow("", self.chk_show_value)

        self.btn_text_color = QPushButton("Text Color…")
        self.btn_text_color.clicked.connect(self._on_pick_text_color)
        layout.addRow("Text Color:", self.btn_text_color)

        self.chk_show_time = QCheckBox("Show Time")
        self.chk_show_time.toggled.connect(self._on_lap_lines)
        layout.addRow("", self.chk_show_time)

        self.chk_show_last = QCheckBox("Show Last")
        self.chk_show_last.toggled.connect(self._on_lap_lines)
        layout.addRow("", self.chk_show_last)

        self.chk_show_best = QCheckBox("Show Best")
        self.chk_show_best.toggled.connect(self._on_lap_lines)
        layout.addRow("", self.chk_show_best)

        self.chk_show_lap = QCheckBox("Show Lap")
        self.chk_show_lap.toggled.connect(self._on_lap_lines)
        layout.addRow("", self.chk_show_lap)

        self.cmb_channel = QComboBox()
        self.cmb_channel.addItem("(none)")
        self.cmb_channel.addItems(self._channels)
        self.cmb_channel.currentTextChanged.connect(self._on_channel)
        layout.addRow("Channel:", self.cmb_channel)

        self.spn_x = QSpinBox(); self.spn_x.setRange(0, 3840)
        self.spn_y = QSpinBox(); self.spn_y.setRange(0, 2160)
        for spn in (self.spn_x, self.spn_y):
            spn.valueChanged.connect(self._on_geom)
        layout.addRow("X:", self.spn_x)
        layout.addRow("Y:", self.spn_y)

        self.spn_scale = QDoubleSpinBox(); self.spn_scale.setRange(0.2, 10.0)
        self.spn_scale.setSingleStep(0.1)
        self.spn_scale.setValue(1.0)
        self.spn_scale.valueChanged.connect(self._on_scale)
        layout.addRow("Scale:", self.spn_scale)

        # Bar Graph gets independent x/y scaling instead of the single Scale field.
        self.spn_scale_x = QDoubleSpinBox(); self.spn_scale_x.setRange(0.2, 10.0)
        self.spn_scale_x.setSingleStep(0.1)
        self.spn_scale_x.setValue(1.0)
        self.spn_scale_x.valueChanged.connect(self._on_scale_xy)
        layout.addRow("Scale X:", self.spn_scale_x)

        self.spn_scale_y = QDoubleSpinBox(); self.spn_scale_y.setRange(0.2, 10.0)
        self.spn_scale_y.setSingleStep(0.1)
        self.spn_scale_y.setValue(1.0)
        self.spn_scale_y.valueChanged.connect(self._on_scale_xy)
        layout.addRow("Scale Y:", self.spn_scale_y)

        self.spn_min = QDoubleSpinBox(); self.spn_min.setRange(-99999, 99999)
        self.spn_max = QDoubleSpinBox(); self.spn_max.setRange(-99999, 99999); self.spn_max.setValue(100)
        self.spn_min.valueChanged.connect(self._on_range)
        self.spn_max.valueChanged.connect(self._on_range)
        layout.addRow("Min:", self.spn_min)
        layout.addRow("Max:", self.spn_max)

        # Numeric Display / Bar Graph: how many decimal places the value is shown with.
        self.spn_decimals = QSpinBox()
        self.spn_decimals.setRange(0, 4)
        self.spn_decimals.setValue(2)
        self.spn_decimals.valueChanged.connect(self._on_decimals)
        layout.addRow("Decimals:", self.spn_decimals)

        # Numeric Display: integer digits the box is sized for.
        self.spn_int_digits = QSpinBox()
        self.spn_int_digits.setRange(1, 7)
        self.spn_int_digits.valueChanged.connect(self._on_int_digits)
        layout.addRow("Digits:", self.spn_int_digits)

        # Numeric Display: the value ("XXX") uses Scale above; the label
        # beneath it gets its own independent absolute size here.
        self.spn_label_font_size = QSpinBox()
        self.spn_label_font_size.setRange(6, 96)
        self.spn_label_font_size.setValue(16)
        self.spn_label_font_size.valueChanged.connect(self._on_label_font_size)
        layout.addRow("Label Font Size:", self.spn_label_font_size)

        self.spn_label_gap = QSpinBox()
        self.spn_label_gap.setRange(-300, 300)
        self.spn_label_gap.setSuffix(" px")
        self.spn_label_gap.setToolTip("Space between the number and its label (0 = default; negative = closer)")
        self.spn_label_gap.valueChanged.connect(self._on_label_gap)
        layout.addRow("Label Gap:", self.spn_label_gap)

        self.spn_trace_window = QDoubleSpinBox()
        self.spn_trace_window.setRange(0.5, 60.0)
        self.spn_trace_window.setSingleStep(0.5)
        self.spn_trace_window.setDecimals(1)
        self.spn_trace_window.setSuffix(" s")
        self.spn_trace_window.setValue(3.0)
        self.spn_trace_window.valueChanged.connect(self._on_trace_window)
        layout.addRow("Time Window:", self.spn_trace_window)

        # G Meter: one channel + range + sign flip per axis
        self.g_rows = []
        for axis, title in (("long", "Long. Channel:"), ("lat", "Lat. Channel:")):
            cmb = QComboBox()
            cmb.addItem("(none)")
            cmb.addItems(self._channels)
            cmb.currentTextChanged.connect(lambda text, a=axis: self._on_g_channel(a, text))
            layout.addRow(title, cmb)
            spn = QDoubleSpinBox()
            spn.setRange(0.25, 6.0)
            spn.setSingleStep(0.25)
            spn.setDecimals(2)
            spn.setPrefix("± ")
            spn.setSuffix(" G")
            spn.valueChanged.connect(lambda v, a=axis: self._on_g_range(a, v))
            layout.addRow("Long. Range:" if axis == "long" else "Lat. Range:", spn)
            chk = QCheckBox("Invert")
            chk.toggled.connect(lambda checked, a=axis: self._on_g_invert(a, checked))
            layout.addRow("", chk)
            setattr(self, f"cmb_{axis}_channel", cmb)
            setattr(self, f"spn_g_range_{axis}", spn)
            setattr(self, f"chk_invert_{axis}", chk)
            self.g_rows += [cmb, spn, chk]

        self.spn_marker_scale = QDoubleSpinBox()
        self.spn_marker_scale.setRange(0.25, 4.0)
        self.spn_marker_scale.setSingleStep(0.25)
        self.spn_marker_scale.setDecimals(2)
        self.spn_marker_scale.setSuffix("×")
        self.spn_marker_scale.valueChanged.connect(self._on_marker_scale)
        layout.addRow("Marker Size:", self.spn_marker_scale)
        self.g_rows.append(self.spn_marker_scale)

        self.map_rotate_row = QWidget()
        rot_layout = QHBoxLayout(self.map_rotate_row)
        rot_layout.setContentsMargins(0, 0, 0, 0)
        btn_rot_ccw = QPushButton("⟲ 90°")
        btn_rot_ccw.setToolTip("Rotate the track map 90° counter-clockwise")
        btn_rot_ccw.clicked.connect(lambda: self._on_rotate_map(-90))
        btn_rot_cw = QPushButton("⟳ 90°")
        btn_rot_cw.setToolTip("Rotate the track map 90° clockwise")
        btn_rot_cw.clicked.connect(lambda: self._on_rotate_map(90))
        self.lbl_map_rotation = QLabel("0°")
        rot_layout.addWidget(btn_rot_ccw)
        rot_layout.addWidget(btn_rot_cw)
        rot_layout.addWidget(self.lbl_map_rotation)
        layout.addRow("Rotate:", self.map_rotate_row)

        # Shifts just this widget's data lookup — fixes channels (e.g. CAN
        # bus data) that lag behind GPS-derived ones, without touching the
        # shared scrubber timeline or video sync.
        self.spn_time_offset = QDoubleSpinBox()
        self.spn_time_offset.setRange(-10.0, 10.0)
        self.spn_time_offset.setSingleStep(0.05)
        self.spn_time_offset.setDecimals(2)
        self.spn_time_offset.setSuffix(" s")
        self.spn_time_offset.valueChanged.connect(self._on_time_offset)
        layout.addRow("Time Offset:", self.spn_time_offset)

        self.chk_show_value.setVisible(False)
        self._set_row_visible(self.btn_color, False)
        self._set_row_visible(self.btn_text_color, False)
        self._set_row_visible(self.chk_show_time, False)
        self._set_row_visible(self.chk_show_last, False)
        self._set_row_visible(self.chk_show_best, False)
        self._set_row_visible(self.chk_show_lap, False)
        self._set_row_visible(self.spn_scale_x, False)
        self._set_row_visible(self.spn_scale_y, False)
        self._set_row_visible(self.spn_decimals, False)
        self._set_row_visible(self.spn_label_font_size, False)
        self._set_row_visible(self.spn_int_digits, False)
        self._set_row_visible(self.spn_label_gap, False)
        self._set_row_visible(self.spn_trace_window, False)
        self._set_row_visible(self.map_rotate_row, False)
        for row in self.g_rows:
            self._set_row_visible(row, False)
        self.setEnabled(False)

    def set_channels(self, channels: list[str]):
        self._channels = channels
        for cmb in (self.cmb_channel, self.cmb_long_channel, self.cmb_lat_channel):
            cur = cmb.currentText()
            cmb.blockSignals(True)
            cmb.clear()
            cmb.addItem("(none)")
            cmb.addItems(channels)
            idx = cmb.findText(cur)
            cmb.setCurrentIndex(idx if idx >= 0 else 0)
            cmb.blockSignals(False)

    def load_widget(self, w: OverlayWidget | None):
        self._widget = w
        self.setEnabled(w is not None)
        if w is None:
            return
        self.lbl_type.setText(w.widget_type)
        self.txt_label.blockSignals(True); self.txt_label.setText(w.label); self.txt_label.blockSignals(False)
        self._update_color_swatch(w.color)
        is_bar = w.widget_type == "Bar Graph"
        is_trace = w.widget_type == "Data Trace"
        free_aspect = w.widget_type in FREE_ASPECT_TYPES
        is_lap_timer = w.widget_type == "Lap Timer"
        has_text_color = w.widget_type in ("Lap Timer", "Bar Graph", "Numeric Display", "Data Trace", "G Meter")
        no_channel = is_lap_timer or w.widget_type in ("Track Map", "G Meter")
        # Track Map doesn't render anything in widget.color — the generic
        # Color picker is otherwise the fill (Bar Graph) / border (Numeric
        # Display) color; Text Color is separate and used by all three
        # text-bearing widget types.
        self._set_row_visible(self.btn_color, w.widget_type in ("Bar Graph", "Numeric Display", "Data Trace", "G Meter"))
        self.chk_show_value.setVisible(is_bar)
        self.chk_show_value.blockSignals(True); self.chk_show_value.setChecked(w.show_value); self.chk_show_value.blockSignals(False)

        self._set_row_visible(self.btn_text_color, has_text_color)
        self._update_text_color_swatch(w.text_color)
        for chk_row, attr in [(self.chk_show_time, "show_time"), (self.chk_show_last, "show_last"),
                               (self.chk_show_best, "show_best"), (self.chk_show_lap, "show_lap")]:
            self._set_row_visible(chk_row, is_lap_timer)
            chk_row.blockSignals(True); chk_row.setChecked(getattr(w, attr)); chk_row.blockSignals(False)

        idx = self.cmb_channel.findText(w.channel)
        self.cmb_channel.setCurrentIndex(idx if idx >= 0 else 0)
        for spn, val in [(self.spn_x, w.x), (self.spn_y, w.y)]:
            spn.blockSignals(True); spn.setValue(val); spn.blockSignals(False)
        self.spn_scale.blockSignals(True); self.spn_scale.setValue(w.scale_x); self.spn_scale.blockSignals(False)
        self.spn_scale_x.blockSignals(True); self.spn_scale_x.setValue(w.scale_x); self.spn_scale_x.blockSignals(False)
        self.spn_scale_y.blockSignals(True); self.spn_scale_y.setValue(w.scale_y); self.spn_scale_y.blockSignals(False)
        self._set_row_visible(self.spn_scale, not free_aspect)
        self._set_row_visible(self.spn_scale_x, free_aspect)
        self._set_row_visible(self.spn_scale_y, free_aspect)
        self._set_row_visible(self.spn_trace_window, is_trace)
        self._set_row_visible(self.map_rotate_row, w.widget_type == "Track Map")
        is_g = w.widget_type == "G Meter"
        for row in self.g_rows:
            self._set_row_visible(row, is_g)
        for axis in ("long", "lat"):
            cmb = getattr(self, f"cmb_{axis}_channel")
            spn = getattr(self, f"spn_g_range_{axis}")
            chk = getattr(self, f"chk_invert_{axis}")
            for ctl in (cmb, spn, chk):
                ctl.blockSignals(True)
            idx = cmb.findText(getattr(w, f"{axis}_channel"))
            cmb.setCurrentIndex(idx if idx >= 0 else 0)
            spn.setValue(getattr(w, f"g_range_{axis}"))
            chk.setChecked(getattr(w, f"invert_{axis}"))
            for ctl in (cmb, spn, chk):
                ctl.blockSignals(False)
        self.spn_marker_scale.blockSignals(True)
        self.spn_marker_scale.setValue(w.marker_scale)
        self.spn_marker_scale.blockSignals(False)
        self.lbl_map_rotation.setText(f"{w.map_rotation}°")
        self.spn_trace_window.blockSignals(True)
        self.spn_trace_window.setValue(w.trace_window)
        self.spn_trace_window.blockSignals(False)
        self.spn_min.blockSignals(True); self.spn_min.setValue(w.min_val); self.spn_min.blockSignals(False)
        self.spn_max.blockSignals(True); self.spn_max.setValue(w.max_val); self.spn_max.blockSignals(False)
        self.spn_time_offset.blockSignals(True); self.spn_time_offset.setValue(w.time_offset); self.spn_time_offset.blockSignals(False)

        has_decimals = w.widget_type in ("Numeric Display", "Bar Graph", "G Meter")
        self._set_row_visible(self.spn_decimals, has_decimals)
        self.spn_decimals.blockSignals(True); self.spn_decimals.setValue(w.decimals); self.spn_decimals.blockSignals(False)

        is_numeric = w.widget_type == "Numeric Display"
        self._set_row_visible(self.spn_int_digits, is_numeric)
        self.spn_int_digits.blockSignals(True)
        self.spn_int_digits.setValue(w.int_digits)
        self.spn_int_digits.blockSignals(False)
        self._set_row_visible(self.spn_label_font_size, is_numeric)
        self._set_row_visible(self.spn_label_gap, is_numeric)
        self.spn_label_gap.blockSignals(True)
        self.spn_label_gap.setValue(w.label_gap)
        self.spn_label_gap.blockSignals(False)
        self.spn_label_font_size.blockSignals(True)
        self.spn_label_font_size.setValue(w.label_font_size)
        self.spn_label_font_size.blockSignals(False)

        self.cmb_channel.setEnabled(not no_channel)
        self.spn_min.setEnabled(not no_channel)
        self.spn_max.setEnabled(not no_channel)

    def _on_g_channel(self, axis: str, text: str):
        if self._widget:
            setattr(self._widget, f"{axis}_channel", text if text != "(none)" else "")
            self.changed.emit()

    def _on_g_range(self, axis: str, value: float):
        if self._widget:
            setattr(self._widget, f"g_range_{axis}", value)
            self.changed.emit()

    def _on_label_gap(self, value: int):
        if self._widget:
            self._widget.label_gap = value
            self.changed.emit()

    def _on_int_digits(self, value: int):
        if self._widget:
            self._widget.int_digits = value
            self.changed.emit()

    def _on_marker_scale(self, value: float):
        if self._widget:
            self._widget.marker_scale = value
            self.changed.emit()

    def _on_g_invert(self, axis: str, checked: bool):
        if self._widget:
            setattr(self._widget, f"invert_{axis}", checked)
            self.changed.emit()

    def _on_rotate_map(self, delta: int):
        if self._widget:
            self._widget.map_rotation = (self._widget.map_rotation + delta) % 360
            self.lbl_map_rotation.setText(f"{self._widget.map_rotation}°")
            self.changed.emit()

    def _on_trace_window(self, value):
        if self._widget:
            self._widget.trace_window = value
            self.changed.emit()

    def _on_show_value(self, checked):
        if self._widget:
            self._widget.show_value = checked
            self.changed.emit()

    def _on_label(self, text):
        if self._widget:
            self._widget.label = text
            self.changed.emit()

    def _update_color_swatch(self, color_bgr: tuple):
        r, g, b = reversed(color_bgr) if len(color_bgr) == 3 else (0, 255, 0)
        self.btn_color.setStyleSheet(f"background-color: rgb({r},{g},{b});")

    def _on_pick_color(self):
        if not self._widget:
            return
        r, g, b = reversed(self._widget.color) if len(self._widget.color) == 3 else (0, 255, 0)
        chosen = QColorDialog.getColor(QColor(r, g, b), self, "Pick Bar Color")
        if chosen.isValid():
            self._widget.color = (chosen.blue(), chosen.green(), chosen.red())  # BGR for OpenCV
            self._update_color_swatch(self._widget.color)
            self.changed.emit()

    def _update_text_color_swatch(self, color_bgr: tuple):
        r, g, b = reversed(color_bgr) if len(color_bgr) == 3 else (255, 255, 255)
        self.btn_text_color.setStyleSheet(f"background-color: rgb({r},{g},{b});")

    def _on_pick_text_color(self):
        if not self._widget:
            return
        r, g, b = reversed(self._widget.text_color) if len(self._widget.text_color) == 3 else (255, 255, 255)
        chosen = QColorDialog.getColor(QColor(r, g, b), self, "Pick Text Color")
        if chosen.isValid():
            self._widget.text_color = (chosen.blue(), chosen.green(), chosen.red())  # BGR for OpenCV
            self._update_text_color_swatch(self._widget.text_color)
            self.changed.emit()

    def _on_lap_lines(self):
        if self._widget:
            self._widget.show_time = self.chk_show_time.isChecked()
            self._widget.show_last = self.chk_show_last.isChecked()
            self._widget.show_best = self.chk_show_best.isChecked()
            self._widget.show_lap = self.chk_show_lap.isChecked()
            self.changed.emit()

    def _on_channel(self, text):
        if self._widget:
            self._widget.channel = text if text != "(none)" else ""
            # Scale the bar off the channel's actual range (e.g. PEDAL POSITION's
            # observed min/max) instead of leaving it at the 0–100 default.
            if self._widget.widget_type in FREE_ASPECT_TYPES and self._widget.channel and self._data_log:
                lo, hi = self._data_log.channel_range(self._widget.channel)
                self._widget.min_val = lo
                self._widget.max_val = hi
                self.spn_min.blockSignals(True); self.spn_min.setValue(lo); self.spn_min.blockSignals(False)
                self.spn_max.blockSignals(True); self.spn_max.setValue(hi); self.spn_max.blockSignals(False)
            self.changed.emit()

    def _on_geom(self):
        if self._widget:
            self._widget.x = self.spn_x.value()
            self._widget.y = self.spn_y.value()
            self.changed.emit()

    def _on_scale(self):
        if self._widget:
            self._widget.scale_x = self.spn_scale.value()
            self._widget.scale_y = self.spn_scale.value()
            self.changed.emit()

    def _on_scale_xy(self):
        if self._widget:
            self._widget.scale_x = self.spn_scale_x.value()
            self._widget.scale_y = self.spn_scale_y.value()
            self.changed.emit()

    def _set_row_visible(self, field_widget: QWidget, visible: bool):
        layout: QFormLayout = self.layout()
        label = layout.labelForField(field_widget)
        if label:
            label.setVisible(visible)
        field_widget.setVisible(visible)

    def _on_range(self):
        if self._widget:
            self._widget.min_val = self.spn_min.value()
            self._widget.max_val = self.spn_max.value()
            self.changed.emit()

    def _on_time_offset(self, value: float):
        if self._widget:
            self._widget.time_offset = value
            self.changed.emit()

    def _on_decimals(self, value: int):
        if self._widget:
            self._widget.decimals = value
            self.changed.emit()

    def _on_label_font_size(self, value: int):
        if self._widget:
            self._widget.label_font_size = value
            self.changed.emit()


# ---------------------------------------------------------------------------
# ffmpeg helpers
# ---------------------------------------------------------------------------

def find_ffmpeg() -> str | None:
    # C:\ffmpeg first: MOZA Pit House bundles ffmpeg 6.0, whose hevc_nvenc writes decode
    # timestamps ~1000x too early for 23.976/29.97 fps footage (B-frame delay multiplied by
    # the time base numerator), shifting video minutes against audio.
    candidates = [r"C:\ffmpeg\bin\ffmpeg.exe", shutil.which("ffmpeg"),
                  r"C:\Program Files (x86)\MOZA Pit House\bin\ffmpeg.exe"]
    return next((c for c in candidates if c and os.path.isfile(c)), None)


_video_encoder_cache: dict[str, str] = {}


def _pick_video_encoder(ffmpeg_path: str) -> str:
    """The bundled ffmpeg (MOZA Pit House) is built without libx264/libx265,
    so a fixed "-c:v libx264" fails outright ([Errno 22] from the broken pipe
    once ffmpeg exits immediately on "Unknown encoder"). Probe a short list
    of encoders this binary might actually have — GPU encoders first, since
    they're both faster and leave the CPU free for the per-frame compositing
    happening in this same process — and cache the first one that works."""
    cached = _video_encoder_cache.get(ffmpeg_path)
    if cached:
        return cached
    for encoder in ("h264_nvenc", "h264_amf", "h264_qsv", "libopenh264", "libx264", "mpeg4"):
        # 256x144, not something tinier: h264_nvenc rejects frames below its
        # own minimum encode size ("Frame Dimension less than the minimum
        # supported value") at 64x64, which silently failed this probe and
        # fell through to libopenh264 — a real quality regression, since
        # openh264 can't do the High profile nvenc supports just fine at
        # actual export resolutions.
        result = subprocess.run(
            [ffmpeg_path, "-y", "-f", "lavfi", "-i", "color=c=black:s=256x144:d=0.1",
             "-c:v", encoder, "-f", "null", "-"],
            capture_output=True
        )
        if result.returncode == 0:
            _video_encoder_cache[ffmpeg_path] = encoder
            return encoder
    _video_encoder_cache[ffmpeg_path] = "mpeg4"
    return "mpeg4"


def _encoder_quality_args(encoder: str, w: int, h: int, fps: float) -> list[str]:
    """Quality/rate-control flags for `encoder`. Left unset, every encoder
    here falls back to its own default rate control — for h264_nvenc in
    particular that's a low-bitrate VBR mode (~2 Mbps at 720p30 in testing),
    which visibly blocks up on a busy scene with text overlays. Target
    "visually near-lossless" instead: constant-quality where the encoder
    supports it, sized to resolution so it doesn't under-allocate at higher
    resolutions, plus a generous -maxrate/-bufsize cap as a safety net for
    encoders (nvenc, amf) whose CQ mode can otherwise spike on noisy footage."""
    bitrate = int(w * h * fps * 0.3)  # ~8.3 Mbps at 1280x720x30 — comfortably high
    maxrate, bufsize = bitrate * 2, bitrate * 2
    # "-profile:v high" matters as much as bitrate here: left unset, several
    # of these encoders were landing on Constrained Baseline (no CABAC, no
    # B-frames, coarser partitioning) even at a high bitrate — visibly banded
    # on flat saturated colors like a bar-graph fill, since baseline's
    # entropy coding is just worse at representing flat regions efficiently.
    if encoder == "h264_nvenc":
        return ["-preset", "p3", "-tune", "hq", "-profile:v", "high", "-rc", "vbr", "-cq", "19",
                "-b:v", str(bitrate), "-maxrate", str(maxrate), "-bufsize", str(bufsize)]
    if encoder == "h264_amf":
        return ["-quality", "quality", "-profile:v", "high", "-rc", "vbr_peak", "-qp_i", "18", "-qp_p", "20",
                "-b:v", str(bitrate), "-maxrate", str(maxrate)]
    if encoder == "h264_qsv":
        return ["-profile:v", "high", "-global_quality", "18", "-b:v", str(bitrate), "-maxrate", str(maxrate)]
    if encoder in ("libx264", "libx265"):
        return ["-profile:v", "high", "-crf", "18", "-preset", "fast"]
    if encoder == "libopenh264":
        # OpenH264 only supports baseline/main, not high.
        return ["-profile:v", "main", "-b:v", str(bitrate)]
    # mpeg4 and anything else: no H.264 profile concept, no usable CQ/CRF
    # mode either, so fall back to a flat high bitrate.
    return ["-b:v", str(bitrate)]


class _FfmpegPipeWriter:
    """Writes raw BGR frames to an ffmpeg subprocess pipe, using whichever
    H.264 encoder _pick_video_encoder found available.

    cv2.VideoWriter's mp4v encoder is single-threaded and noticeably slower,
    and the export already shells out to ffmpeg for audio muxing — so
    encoding through the same binary here avoids paying for a slow encode
    pass that just gets re-muxed afterward."""

    def __init__(self, ffmpeg_path: str, out_path: str, fps: float, size: tuple[int, int]):
        w, h = size
        encoder = _pick_video_encoder(ffmpeg_path)
        cmd = [
            ffmpeg_path, "-y", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{w}x{h}", "-r", str(fps),
            "-i", "-",
            "-an", "-c:v", encoder, *_encoder_quality_args(encoder, w, h, fps), "-pix_fmt", "yuv420p", out_path,
        ]
        # stderr goes to a real file rather than subprocess.PIPE: ffmpeg
        # writes progress continuously, and an unread PIPE fills its OS
        # buffer, which blocks ffmpeg's stderr write, which blocks it from
        # reading stdin, which deadlocks our frame writes below. "-loglevel
        # error" also means a file is unlikely to ever hold more than a
        # real failure's message.
        self._stderr_file = tempfile.TemporaryFile(mode="w+b")
        self.proc = subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self._stderr_file
        )

    def write(self, frame: np.ndarray):
        self.proc.stdin.write(np.ascontiguousarray(frame).tobytes())

    def release(self):
        if self.proc.stdin:
            self.proc.stdin.close()
        self.proc.wait()
        if self.proc.returncode != 0:
            self._stderr_file.seek(0)
            err = self._stderr_file.read().decode(errors="replace")
            self._stderr_file.close()
            raise RuntimeError(f"ffmpeg encode failed (exit {self.proc.returncode}): {err[-1000:]}")
        self._stderr_file.close()


# ---------------------------------------------------------------------------
# Export thread
# ---------------------------------------------------------------------------

class _DecodeThread(threading.Thread):
    """Decodes video frames ahead of the composite loop and puts them into
    a bounded queue so the GPU encoder is never starved waiting for a seek.
    Each item is (target_msec, frame_or_None).  A sentinel None target_msec
    signals end-of-stream."""

    _QUEUE_DEPTH = 8  # frames buffered ahead; one 1080p BGR24 frame ≈ 6 MB
    _MAX_SEQUENTIAL_GAP = 2.0  # sec: decode forward instead of seeking

    def __init__(self, container, stream, lap_windows, fps, video_offset, size, cancel_flag):
        super().__init__(daemon=True)
        self._container = container
        self._stream = stream
        self._lap_windows = lap_windows
        self._fps = fps
        self._video_offset = video_offset
        self._size = size
        self._cancel = cancel_flag
        self.queue: queue.Queue = queue.Queue(maxsize=self._QUEUE_DEPTH)
        self.error: Exception | None = None
        # Letterbox geometry: the decoder scales straight to the fitted size
        # (GPU decode + libswscale), so only the bar padding is done here.
        target_w, target_h = size
        src_w, src_h = stream.codec_context.width, stream.codec_context.height
        scale = min(target_w / src_w, target_h / src_h)
        self._fit_w, self._fit_h = max(2, int(src_w * scale)), max(2, int(src_h * scale))
        self._x_off, self._y_off = (target_w - self._fit_w) // 2, (target_h - self._fit_h) // 2
        self._half_frame = 0.5 / float(stream.average_rate or 30)

    def _letterbox(self, scaled: np.ndarray) -> np.ndarray:
        # Always a fresh array: the composite loop draws into it and fades it
        # in place, and a reused source frame can be queued more than once.
        target_w, target_h = self._size
        if (self._fit_w, self._fit_h) == (target_w, target_h):
            return scaled.copy()
        out = np.zeros((target_h, target_w, 3), dtype=np.uint8)
        out[self._y_off:self._y_off + self._fit_h, self._x_off:self._x_off + self._fit_w] = scaled
        return out

    def run(self):
        container, stream = self._container, self._stream
        frames = container.decode(stream)
        last_t = -1.0
        last_scaled = None
        try:
            for start, end, _ in self._lap_windows:
                n_frames = max(0, int((end - start) * self._fps))
                for fi in range(n_frames):
                    if self._cancel():
                        return
                    t = start + fi / self._fps
                    vt = t - self._video_offset
                    if vt < 0:
                        self.queue.put((t, None))  # None → use green screen
                        continue
                    if last_scaled is None or not (-self._half_frame <= vt - last_t <= self._MAX_SEQUENTIAL_GAP):
                        container.seek(int(vt / stream.time_base), stream=stream, backward=True)
                        frames = container.decode(stream)
                        last_t, last_scaled = -1.0, None
                    # Decode forward to the frame at vt. When the export fps is
                    # above the source fps, last_t is already at/after vt and the
                    # current frame is reused.
                    while last_t < vt - self._half_frame:
                        f = next(frames, None)
                        if f is None:
                            break
                        last_t = f.time if f.time is not None else last_t
                        last_scaled = f.to_ndarray(format="bgr24", width=self._fit_w, height=self._fit_h)
                    self.queue.put((t, self._letterbox(last_scaled) if last_scaled is not None else None))
        except Exception as e:
            self.error = e
        finally:
            self.queue.put((None, None))  # end-of-stream sentinel


class ExportThread(QThread):
    progress = Signal(int)
    frameProgress = Signal(int, int)  # (frames done, total frames)
    # Downscaled copy of a just-written frame, throttled — a live "viewer"
    # in the progress dialog, like Resolve shows while rendering.
    previewFrame = Signal(QImage)
    finished = Signal(str, str, str, float)  # (video_path, sync_file_path or "", audio_note or "", elapsed_sec)
    error = Signal(str)
    canceled = Signal()

    _PREVIEW_INTERVAL = 0.1  # sec between preview frames
    _PREVIEW_MAX_W = 640

    def __init__(self, widgets, data_log, fps, out_path,
                 lap_windows: list[tuple[float, float, list[tuple[int, float]]]] | None = None,
                 write_sync_file: bool = False,
                 video_path: str | None = None, video_offset: float = 0.0,
                 output_size: tuple[int, int] | None = None,
                 crop_rect: tuple[int, int, int, int] | None = None,
                 fade_duration: float = 0.0):
        super().__init__()
        self.widgets = widgets
        self.data_log = data_log
        self.fps = fps
        self.out_path = out_path
        # Fade-to-black in/out, applied to both the composited video frame
        # (before widgets are drawn, so overlay graphics stay fully legible
        # throughout) and the muxed audio. Clamped in run() once the total
        # render duration is known, so a fade longer than half the clip
        # can't make the whole thing fade in then immediately back out.
        self.fade_duration = fade_duration
        # Each window: (render_start, render_end, markers). render_start/end is
        # the (possibly padded) range to render — contiguous selected laps share
        # one window so padding only lands at the outer edges, not in between.
        # markers is [(lap_number, true_lap_start), ...] for the sync file.
        self.lap_windows = lap_windows or [
            (data_log.timestamps[0], data_log.timestamps[-1], [(0, data_log.timestamps[0])])
        ]
        self.write_sync_file = write_sync_file
        # video_path is composited in place of the green screen. video_offset
        # uses the same zero-based-at-selection-start convention as the live
        # preview, so whatever offset was dialed in there carries over exactly.
        self.video_path = video_path
        self.video_offset = video_offset
        self.output_size = output_size
        # (x, y, w, h) in overlay-canvas pixels — if set (a non-"Original"
        # aspect ratio was chosen), the full canvas is still composited so
        # widget coordinates stay meaningful, then each frame is cropped to
        # this region before writing. Never drawn into the frame itself.
        self.crop_rect = crop_rect
        self._cancel_requested = False
        # Reused across every call to _letterbox below instead of allocating
        # a fresh canvas + resize destination per frame — the source frame
        # size and target size are constant for the life of one export, so
        # only the very first call (or a size change) needs to actually
        # allocate.
        self._lb_params = None
        self._lb_canvas = None
        self._lb_resized = None
        self._lb_region = None

    def cancel(self):
        self._cancel_requested = True

    def _preview_image(self, frame: np.ndarray) -> QImage:
        h, w = frame.shape[:2]
        scale = min(1.0, self._PREVIEW_MAX_W / max(1, w))
        small = cv2.resize(frame, (max(1, int(w * scale)), max(1, int(h * scale))),
                           interpolation=cv2.INTER_AREA)
        rgb = cv2.cvtColor(small, cv2.COLOR_BGR2RGB)
        sh, sw = rgb.shape[:2]
        return QImage(rgb.data, sw, sh, rgb.strides[0], QImage.Format.Format_RGB888).copy()

    # Mirrors OverlayCanvas._video_frame_at's sequential-read optimization —
    # re-seeking every frame is what made the in-app preview laggy in the
    # first place, and it's just as costly here.
    _MAX_SEQUENTIAL_READS = 30
    _MAX_SEQUENTIAL_GAP_MS = 2000.0
    _MAX_OVERSHOOT_MS = 200.0

    def _video_frame_at(self, cap, last_msec: float, last_frame, target_msec: float, size: tuple[int, int]):
        delta = target_msec - last_msec
        frame = None
        if -self._MAX_OVERSHOOT_MS <= delta < 0:
            # Same overshoot case as OverlayCanvas._video_frame_at — the
            # frame we already have is still at or after the requested
            # time (export fps lower than source fps), so reuse it rather
            # than seeking backward for nothing. A large negative delta is
            # a real backward jump and must fall through to a real seek.
            frame = last_frame
        elif 0 <= delta <= self._MAX_SEQUENTIAL_GAP_MS:
            for _ in range(self._MAX_SEQUENTIAL_READS):
                ok, f = cap.read()
                if not ok:
                    break
                frame = f
                last_msec = cap.get(cv2.CAP_PROP_POS_MSEC)
                if last_msec >= target_msec:
                    break
        else:
            cap.set(cv2.CAP_PROP_POS_MSEC, target_msec)
            ok, frame = cap.read()
            if ok:
                last_msec = cap.get(cv2.CAP_PROP_POS_MSEC)
        if frame is None:
            return None, last_msec, last_frame
        return self._letterbox(frame, size), last_msec, frame

    def _letterbox(self, frame: np.ndarray, size: tuple[int, int]) -> np.ndarray:
        """Scales `frame` to fit within `size` preserving its own aspect
        ratio, centered on a black canvas of exactly `size` — so a 4:3
        source doesn't get stretched to fill a 16:9 export frame.

        Reuses self._lb_canvas/_lb_resized across calls instead of
        allocating both fresh every frame (this runs once per exported
        frame) — re-zeroing the reused canvas is still needed since a
        widget can be positioned over the letterbox bars themselves, but
        that's a cheap memset versus a malloc+zero+free every frame."""
        target_w, target_h = size
        fh, fw = frame.shape[:2]
        if fw <= 0 or fh <= 0:
            return np.zeros((target_h, target_w, 3), dtype=np.uint8)

        params = (fw, fh, target_w, target_h)
        if self._lb_params != params:
            scale = min(target_w / fw, target_h / fh)
            new_w, new_h = max(1, int(fw * scale)), max(1, int(fh * scale))
            x_off, y_off = (target_w - new_w) // 2, (target_h - new_h) // 2
            self._lb_params = params
            self._lb_canvas = np.zeros((target_h, target_w, 3), dtype=np.uint8)
            self._lb_resized = np.empty((new_h, new_w, 3), dtype=np.uint8)
            self._lb_region = (x_off, y_off, new_w, new_h)

        x_off, y_off, new_w, new_h = self._lb_region
        cv2.resize(frame, (new_w, new_h), dst=self._lb_resized)
        self._lb_canvas[:] = 0
        self._lb_canvas[y_off:y_off + new_h, x_off:x_off + new_w] = self._lb_resized
        return self._lb_canvas

    def _mux_audio(self, silent_video_path: str) -> str:
        """Pulls the matching audio out of the source video (trimmed/offset
        the same way the video frames were) and muxes it into the rendered
        file. cv2.VideoWriter can't write audio at all, so this is a
        separate ffmpeg pass after the frames are written. Returns a warning
        string if it couldn't be done (export still succeeds, just silent)."""
        ffmpeg_path = find_ffmpeg()
        if not ffmpeg_path:
            return "ffmpeg wasn't found, so the export has no audio. Install ffmpeg and put it on PATH to get audio."

        tmp_dir = tempfile.mkdtemp(prefix="whrrah_audio_")
        try:
            segment_paths = []
            for start, end, _markers in self.lap_windows:
                duration = end - start
                # video_offset is the video's t=0 expressed as an absolute
                # session time, so each window's own absolute start maps
                # directly onto a video position — no need to track a
                # separate render-relative running total.
                audio_start = max(0.0, start - self.video_offset)
                seg_path = os.path.join(tmp_dir, f"seg_{len(segment_paths)}.m4a")
                # Try stream-copy first (instant for AAC source like GoPro/DJI);
                # fall back to re-encoding if the container doesn't allow it.
                result = subprocess.run(
                    [ffmpeg_path, "-y", "-ss", f"{audio_start}", "-t", f"{duration}",
                     "-i", self.video_path, "-vn", "-c:a", "copy", seg_path],
                    capture_output=True, text=True
                )
                if result.returncode != 0:
                    result = subprocess.run(
                        [ffmpeg_path, "-y", "-ss", f"{audio_start}", "-t", f"{duration}",
                         "-i", self.video_path, "-vn", "-c:a", "aac", "-b:a", "192k", seg_path],
                        capture_output=True, text=True
                    )
                if result.returncode != 0:
                    return f"Couldn't extract audio for export: {result.stderr[-500:]}"
                segment_paths.append(seg_path)

            if len(segment_paths) == 1:
                audio_path = segment_paths[0]
            else:
                concat_list = os.path.join(tmp_dir, "concat.txt")
                with open(concat_list, "w") as f:
                    for p in segment_paths:
                        f.write(f"file '{p}'\n")
                audio_path = os.path.join(tmp_dir, "audio_concat.m4a")
                result = subprocess.run(
                    [ffmpeg_path, "-y", "-f", "concat", "-safe", "0", "-i", concat_list, "-c", "copy", audio_path],
                    capture_output=True, text=True
                )
                if result.returncode != 0:
                    return f"Couldn't join audio segments for export: {result.stderr[-500:]}"

            muxed_path = silent_video_path + ".muxed.mp4"
            mux_cmd = [ffmpeg_path, "-y", "-i", silent_video_path, "-i", audio_path,
                       "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac"]
            fade_sec = getattr(self, "_fade_sec", 0.0)
            if fade_sec > 0:
                fade_out_start = max(0.0, self._total_duration_sec - fade_sec)
                mux_cmd += ["-af", f"afade=t=in:st=0:d={fade_sec},afade=t=out:st={fade_out_start}:d={fade_sec}"]
            mux_cmd += ["-shortest", muxed_path]

            result = subprocess.run(mux_cmd, capture_output=True, text=True)
            if result.returncode != 0:
                return f"Couldn't mux audio into export: {result.stderr[-500:]}"

            # Replacing the output path can transiently fail on Windows if
            # something else (antivirus scan, Explorer thumbnail, a media
            # player, or our own app's preview) briefly has it open — retry
            # for up to ~15s before giving up, since a real-time AV scan of
            # a freshly-written video file can outlast a couple of seconds.
            last_error = None
            attempts = 20
            for attempt in range(attempts):
                try:
                    os.replace(muxed_path, silent_video_path)
                    return ""
                except OSError as e:
                    last_error = e
                    if attempt < attempts - 1:
                        time.sleep(0.75)
            # Don't throw away a perfectly good audio-muxed render just
            # because the final rename was blocked — leave it next to the
            # silent file under its own name so the user can grab it manually.
            return (f"Couldn't replace the output file with the audio-muxed version "
                    f"after retrying for 15s ({last_error}). "
                    f"The version with audio is saved separately at:\n{muxed_path}\n"
                    f"({self.out_path} is the silent version without audio.)")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def run(self):
        writer = None
        video_container = video_stream = None
        start_time = time.time()
        try:
            dl = self.data_log
            frames_per_window = [max(0, int((end - start) * self.fps)) for start, end, _ in self.lap_windows]
            total_frames = sum(frames_per_window)
            if total_frames == 0:
                self.error.emit("Selected laps have zero duration.")
                return

            if self.video_path:
                try:
                    video_container, video_stream = _open_av_video(self.video_path)
                except Exception as e:
                    self.error.emit(f"Could not open video for compositing:\n{self.video_path}\n{e}")
                    return
                w_max, h_max = self.output_size or (1920, 1080)
            elif self.crop_rect is not None:
                # A crop region is defined relative to the full overlay
                # canvas, so that canvas has to actually be composited at
                # full size before cropping — can't use the tight
                # widget-bounds sizing from the no-crop green-screen path.
                w_max, h_max = self.output_size or (1920, 1080)
            else:
                # No video loaded and no crop — fall back to the original
                # green-screen behavior, sized to the widget bounds for
                # chroma-keying.
                w_max = max((ww.x + ww.w for ww in self.widgets), default=1920)
                h_max = max((ww.y + ww.h for ww in self.widgets), default=1080)

            if self.crop_rect is not None:
                crop_x, crop_y, crop_w, crop_h = self.crop_rect
            else:
                crop_x, crop_y, crop_w, crop_h = 0, 0, w_max, h_max

            ffmpeg_path = find_ffmpeg()
            if ffmpeg_path:
                writer = _FfmpegPipeWriter(ffmpeg_path, self.out_path, self.fps, (crop_w, crop_h))
            else:
                fourcc = cv2.VideoWriter_fourcc(*"mp4v")
                writer = cv2.VideoWriter(self.out_path, fourcc, self.fps, (crop_w, crop_h))

            green = np.zeros((h_max, w_max, 3), dtype=np.uint8)
            green[:, :] = (0, 180, 0)  # pure BGR green screen

            total_duration_sec = total_frames / self.fps
            fade_sec = min(self.fade_duration, total_duration_sec / 2) if self.fade_duration > 0 else 0.0
            self._fade_sec = fade_sec
            self._total_duration_sec = total_duration_sec

            # Start decode thread so video I/O runs concurrently with
            # widget compositing and GPU encoding.
            decode_thread = None
            if video_container is not None:
                decode_thread = _DecodeThread(
                    video_container, video_stream, self.lap_windows, self.fps, self.video_offset,
                    (w_max, h_max), lambda: self._cancel_requested,
                )
                decode_thread.start()

            done = 0
            last_preview = 0.0
            sync_entries = []
            for (start, _end, markers), n_frames in zip(self.lap_windows, frames_per_window):
                for lap_number, marker_t in markers:
                    marker_frame_in_window = max(0, min(n_frames - 1, int(round((marker_t - start) * self.fps))))
                    sync_entries.append((lap_number, done + marker_frame_in_window,
                                          (done + marker_frame_in_window) / self.fps))

                for frame_idx in range(n_frames):
                    if self._cancel_requested:
                        writer.release()
                        writer = None
                        if os.path.exists(self.out_path):
                            os.remove(self.out_path)
                        self.canceled.emit()
                        return
                    t = start + frame_idx / self.fps

                    if decode_thread is not None:
                        _t, frame = decode_thread.queue.get()
                        if _t is None:  # sentinel: decode thread bailed early
                            if decode_thread.error is not None:
                                raise RuntimeError(f"Video decode failed: {decode_thread.error}")
                            frame = green.copy()
                        elif frame is None:
                            frame = green.copy()  # green screen for pre-roll frames
                    else:
                        frame = green.copy()

                    fade_factor = 1.0
                    if fade_sec > 0:
                        render_t = done / self.fps
                        if render_t < fade_sec:
                            fade_factor = render_t / fade_sec
                        elif render_t > total_duration_sec - fade_sec:
                            fade_factor = (total_duration_sec - render_t) / fade_sec

                    for ww in self.widgets:
                        ww.render_to_frame(frame, dl, t)

                    if fade_factor < 1.0:
                        cv2.convertScaleAbs(frame, dst=frame, alpha=max(0.0, fade_factor))
                    out_frame = frame[crop_y:crop_y + crop_h, crop_x:crop_x + crop_w] if self.crop_rect is not None else frame
                    writer.write(out_frame)
                    done += 1
                    self.progress.emit(int(done / total_frames * 100))
                    self.frameProgress.emit(done, total_frames)
                    now = time.monotonic()
                    if now - last_preview >= self._PREVIEW_INTERVAL or done == total_frames:
                        last_preview = now
                        self.previewFrame.emit(self._preview_image(out_frame))

            writer.release()
            writer = None
            if decode_thread is not None:
                decode_thread.join(timeout=10)
            if video_container is not None:
                video_container.close()
                video_container = None

            audio_note = ""
            if self.video_path:
                audio_note = self._mux_audio(self.out_path)

            sync_path = ""
            if self.write_sync_file:
                sync_path = os.path.splitext(self.out_path)[0] + "_sync.txt"
                with open(sync_path, "w") as f:
                    f.write("Lap sync points — frame numbers and timestamps in the exported video\n\n")
                    for lap_number, frame_idx, time_sec in sync_entries:
                        f.write(f"Lap {lap_number}: frame {frame_idx}, time {_format_lap_clock(time_sec)}\n")

            elapsed = time.time() - start_time
            report_path = Path(__file__).parent / f"{Path(self.out_path).stem}_export_report.txt"
            with open(report_path, "w") as f:
                f.write(f"Export report for {self.out_path}\n")
                f.write(f"Render time: {_format_duration(elapsed)}\n")
                f.write(f"Frames: {total_frames} @ {self.fps} fps\n")

            self.finished.emit(self.out_path, sync_path, audio_note, elapsed)
        except Exception as e:
            if writer is not None:
                writer.release()
            self.error.emit(str(e))


# ---------------------------------------------------------------------------
# Lap tick bar (clickable lap-start markers under the scrubber)
# ---------------------------------------------------------------------------

class _ScrubSlider(QSlider):
    """Jumps to the clicked position (instead of stepping by pageStep) and
    signals release so the owner can do one exact seek after a drag."""

    scrub_released = pyqtSignal()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.setSliderDown(True)
            self._jump_to(event.position().x())
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton:
            self._jump_to(event.position().x())
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.setSliderDown(False)
            self.scrub_released.emit()
        else:
            super().mouseReleaseEvent(event)

    def _jump_to(self, x: float):
        ratio = max(0.0, min(1.0, x / max(1, self.width())))
        self.setValue(int(self.minimum() + ratio * (self.maximum() - self.minimum())))


class LapTickBar(QWidget):
    """Thin strip under the scrubber with a clickable tick at the start of each lap."""

    lap_start_clicked = pyqtSignal(float)  # emits the time_sec to jump to

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(14)
        self.setMouseTracking(True)
        self._lap_starts: list[float] = []
        self._t0 = 0.0
        self._duration = 0.0
        self._hover_idx = -1

    def set_markers(self, lap_starts: list[float], t0: float, duration: float):
        self._lap_starts = lap_starts
        self._t0 = t0
        self._duration = duration
        self.update()

    def _tick_x(self, t: float) -> int:
        if self._duration <= 0:
            return 0
        frac = (t - self._t0) / self._duration
        return int(frac * self.width())

    def _nearest_tick(self, mouse_x: int) -> int:
        best_idx, best_dist = -1, 1e9
        for i, t in enumerate(self._lap_starts):
            dist = abs(self._tick_x(t) - mouse_x)
            if dist < best_dist:
                best_dist, best_idx = dist, i
        return best_idx if best_dist <= 6 else -1

    def mousePressEvent(self, event):
        idx = self._nearest_tick(int(event.position().x()))
        if idx >= 0:
            self.lap_start_clicked.emit(self._lap_starts[idx])

    def mouseMoveEvent(self, event):
        idx = self._nearest_tick(int(event.position().x()))
        if idx != self._hover_idx:
            self._hover_idx = idx
            self.setCursor(Qt.CursorShape.PointingHandCursor if idx >= 0 else Qt.CursorShape.ArrowCursor)
            self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        for i, t in enumerate(self._lap_starts):
            x = self._tick_x(t)
            hovered = (i == self._hover_idx)
            color = QColor(255, 220, 0) if hovered else QColor(150, 150, 150)
            pen = QPen(color)
            pen.setWidth(2 if hovered else 1)
            painter.setPen(pen)
            painter.drawLine(x, 0, x, self.height())
        painter.end()


# ---------------------------------------------------------------------------
# Lap selection dialog (for export)
# ---------------------------------------------------------------------------

class LapSelectDialog(QDialog):
    """Lets the user pick which laps to include in the exported video."""

    def __init__(self, lap_ranges: list[tuple[int, float, float]], parent=None,
                 preselected: set[int] | None = None):
        super().__init__(parent)
        self.setWindowTitle("Select Laps")
        self._checkboxes: list[QCheckBox] = []
        preselected = preselected or set()

        layout = QVBoxLayout(self)

        btn_row = QHBoxLayout()
        btn_all = QPushButton("Select All")
        btn_none = QPushButton("Select None")
        btn_all.clicked.connect(lambda: self._set_all(True))
        btn_none.clicked.connect(lambda: self._set_all(False))
        btn_row.addWidget(btn_all)
        btn_row.addWidget(btn_none)
        layout.addLayout(btn_row)

        list_widget = QListWidget()
        for lap_num, start, end in lap_ranges:
            item = QListWidgetItem(list_widget)
            chk = QCheckBox(f"Lap {lap_num}  ({_format_lap_clock(end - start)})")
            chk.setChecked(lap_num in preselected)
            self._checkboxes.append(chk)
            list_widget.setItemWidget(item, chk)
        layout.addWidget(list_widget)

        self.chk_sync_file = QCheckBox("Generate sync .txt file (frame/timestamp at each lap start)")
        layout.addWidget(self.chk_sync_file)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _set_all(self, checked: bool):
        for chk in self._checkboxes:
            chk.setChecked(checked)

    def sync_file_enabled(self) -> bool:
        return self.chk_sync_file.isChecked()

    def selected_indices(self) -> list[int]:
        return [i for i, chk in enumerate(self._checkboxes) if chk.isChecked()]


# ---------------------------------------------------------------------------
# Data Wizard — pairs AiM sessions with video files (see find_video_log_matches)
# ---------------------------------------------------------------------------

class MatchThread(QThread):
    progress = Signal(int)
    finished = Signal(list)
    error = Signal(str)

    def __init__(self, aim_folder: str, video_folder: str):
        super().__init__()
        self.aim_folder = aim_folder
        self.video_folder = video_folder

    def run(self):
        try:
            results = find_video_log_matches(
                self.aim_folder, self.video_folder, progress_cb=self.progress.emit)
            self.finished.emit(results)
        except Exception as e:
            self.error.emit(str(e))


class DataWizardDialog(QDialog):
    """Point this at where AiM data and video live, and it pairs each
    session with its best-matching video (see find_video_log_matches for the
    confidence methodology — gyro cross-correlation when possible, EXIF
    creation_time as a much weaker fallback)."""

    load_requested = pyqtSignal(str, str, float)  # (xrk_path, video_path, offset_sec)
    matches_cached = pyqtSignal(str, str, list)  # (aim_folder, video_folder, results)

    def __init__(self, parent=None, cache: dict | None = None):
        super().__init__(parent)
        self.setWindowTitle("Data Wizard")
        self.resize(820, 420)
        self.settings = QSettings("WHRRAH", "WHRRAH")
        self._results: list[dict] = []
        self._match_thread: MatchThread | None = None
        self._cache = cache
        self._build_ui()
        self._load_saved_paths()
        self._maybe_restore_cache()

    def _maybe_restore_cache(self):
        """Reuse the previous run's results if the folders haven't changed,
        so reopening the wizard doesn't mean re-parsing gyro telemetry for
        every session/video pair again."""
        if (self._cache
                and self._cache.get("aim_folder") == self.txt_aim_folder.text()
                and self._cache.get("video_folder") == self.txt_video_folder.text()):
            self._on_matches_found(self._cache.get("results", []), from_cache=True)

    def _build_ui(self):
        layout = QVBoxLayout(self)

        folder_form = QFormLayout()
        self.txt_aim_folder = QLineEdit()
        self.txt_aim_folder.setReadOnly(True)
        btn_aim = QPushButton("Browse…")
        btn_aim.clicked.connect(self._browse_aim_folder)
        aim_row = QHBoxLayout()
        aim_row.addWidget(self.txt_aim_folder, 1)
        aim_row.addWidget(btn_aim)
        folder_form.addRow("AiM Data Folder:", aim_row)

        self.txt_video_folder = QLineEdit()
        self.txt_video_folder.setReadOnly(True)
        btn_video = QPushButton("Browse…")
        btn_video.clicked.connect(self._browse_video_folder)
        video_row = QHBoxLayout()
        video_row.addWidget(self.txt_video_folder, 1)
        video_row.addWidget(btn_video)
        folder_form.addRow("Video Folder:", video_row)
        layout.addLayout(folder_form)

        btn_row = QHBoxLayout()
        self.btn_find_matches = QPushButton("Find Matches")
        self.btn_find_matches.clicked.connect(self._find_matches)
        btn_row.addWidget(self.btn_find_matches)
        btn_row.addStretch()
        layout.addLayout(btn_row)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["AiM Session", "Video", "Laps", "Best Lap", "Confidence", ""])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for col in (2, 3, 4, 5):
            self.table.horizontalHeader().setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.verticalHeader().setVisible(False)
        layout.addWidget(self.table, 1)

        self.lbl_status = QLabel("")
        layout.addWidget(self.lbl_status)

    def _load_saved_paths(self):
        aim_path = self.settings.value("data_wizard/aim_folder", "")
        video_path = self.settings.value("data_wizard/video_folder", "")
        if aim_path:
            self.txt_aim_folder.setText(aim_path)
        if video_path:
            self.txt_video_folder.setText(video_path)

    def _browse_aim_folder(self):
        path = QFileDialog.getExistingDirectory(self, "Select AiM Data Folder", self.txt_aim_folder.text())
        if path:
            self.txt_aim_folder.setText(path)
            self.settings.setValue("data_wizard/aim_folder", path)

    def _browse_video_folder(self):
        path = QFileDialog.getExistingDirectory(self, "Select Video Folder", self.txt_video_folder.text())
        if path:
            self.txt_video_folder.setText(path)
            self.settings.setValue("data_wizard/video_folder", path)

    def _find_matches(self):
        aim_folder = self.txt_aim_folder.text()
        video_folder = self.txt_video_folder.text()
        if not aim_folder or not video_folder:
            QMessageBox.warning(self, "Missing Folders", "Select both an AiM data folder and a video folder first.")
            return
        if not os.path.isdir(aim_folder) or not os.path.isdir(video_folder):
            QMessageBox.warning(self, "Folder Not Found", "One of the selected folders doesn't exist anymore.")
            return

        self.btn_find_matches.setEnabled(False)
        self.table.setRowCount(0)
        self.lbl_status.setText("Matching sessions to video… this can take a while (parsing gyro telemetry).")

        self._match_thread = MatchThread(aim_folder, video_folder)
        self._match_thread.progress.connect(lambda p: self.lbl_status.setText(f"Matching… {p}%"))
        self._match_thread.finished.connect(self._on_matches_found)
        self._match_thread.error.connect(self._on_match_error)
        self._match_thread.start()

    def _on_match_error(self, message: str):
        self.btn_find_matches.setEnabled(True)
        self.lbl_status.setText("")
        QMessageBox.critical(self, "Matching Failed", message)

    def _on_matches_found(self, results: list[dict], from_cache: bool = False):
        self.btn_find_matches.setEnabled(True)
        self._results = results
        self.table.setRowCount(len(results))
        cont_color = QColor(80, 60, 20)   # amber tint for continuation rows
        for row, r in enumerate(results):
            session_name = Path(r["xrk_path"]).stem
            is_cont = r.get("is_continuation", False)
            if r["video_path"]:
                video_name = Path(r["video_path"]).stem
                if is_cont:
                    video_name += " (cont.)"
            else:
                video_name = "(no match found)"
            confidence_pct = round(r["confidence"] * 100)
            laps_text = str(r.get("completed_laps", "")) if r.get("completed_laps") is not None else ""
            if r.get("best_lap_num") is not None:
                best_lap_text = f"Lap {r['best_lap_num']} ({_format_lap_clock(r['best_lap_time'])})"
            else:
                best_lap_text = "—"

            items = [
                QTableWidgetItem(session_name),
                QTableWidgetItem(video_name),
                QTableWidgetItem(laps_text),
                QTableWidgetItem(best_lap_text),
                QTableWidgetItem(f"{confidence_pct}%"),
            ]
            if is_cont:
                for item in items:
                    item.setBackground(cont_color)
            for col, item in enumerate(items):
                self.table.setItem(row, col, item)

            btn_load = QPushButton("Load")
            btn_load.setEnabled(r["video_path"] is not None)
            btn_load.clicked.connect(lambda checked, rr=r: self._on_load_clicked(rr))
            self.table.setCellWidget(row, 5, btn_load)

        n_cont = sum(1 for r in results if r.get("is_continuation"))
        suffix = " (cached)" if from_cache else ""
        cont_note = f", {n_cont} continuation(s)" if n_cont else ""
        self.lbl_status.setText(f"Found {len(results)} session(s){cont_note}.{suffix}")
        if not from_cache:
            self.matches_cached.emit(self.txt_aim_folder.text(), self.txt_video_folder.text(), results)

    def _on_load_clicked(self, result: dict):
        self.load_requested.emit(result["xrk_path"], result["video_path"], result["offset_sec"])
        self.accept()


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------

class ExportProgressDialog(QDialog):
    """Render progress with a live view of frames as they're written."""

    canceled = pyqtSignal()

    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self._start = time.monotonic()
        self._last_qimg: QImage | None = None

        layout = QVBoxLayout(self)
        self.lbl_preview = QLabel("Starting…")
        self.lbl_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_preview.setMinimumSize(480, 270)
        self.lbl_preview.setStyleSheet("background-color: black; color: #888;")
        layout.addWidget(self.lbl_preview, 1)

        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        layout.addWidget(self.bar)

        row = QHBoxLayout()
        self.lbl_status = QLabel("")
        row.addWidget(self.lbl_status, 1)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.clicked.connect(self.reject)
        row.addWidget(self.btn_cancel)
        layout.addLayout(row)
        self.resize(660, 460)

    def connect_thread(self, thread: "ExportThread"):
        thread.progress.connect(self.bar.setValue)
        thread.frameProgress.connect(self._on_frames)
        thread.previewFrame.connect(self._on_preview)
        self.canceled.connect(thread.cancel)

    def _on_frames(self, done: int, total: int):
        if done >= total:
            self.lbl_status.setText(f"{total} frames rendered — finishing up (audio)…")
            self.btn_cancel.setEnabled(False)
            return
        elapsed = time.monotonic() - self._start
        rate = done / elapsed if elapsed > 0 else 0.0
        eta = (total - done) / rate if rate > 0 else 0.0
        self.lbl_status.setText(f"Frame {done} / {total}  ·  {rate:.0f} fps  ·  ~{_format_duration(eta)} left")

    def _on_preview(self, qimg: QImage):
        self._last_qimg = qimg
        self._show_preview()

    def _show_preview(self):
        if self._last_qimg is not None:
            self.lbl_preview.setPixmap(QPixmap.fromImage(self._last_qimg).scaled(
                self.lbl_preview.size(), Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._show_preview()

    def reject(self):
        # Cancel button, Esc, and the window's X all land here.
        if self.btn_cancel.isEnabled():
            self.btn_cancel.setEnabled(False)
            self.lbl_status.setText("Canceling…")
            self.canceled.emit()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("We Have RaceRender At Home")
        self.resize(1400, 800)
        self.data_log = DataLog()
        self.lap_starts: list[float] = []
        self._lap_selection_indices: set[int] = set()
        self._lap_pad_start = 0.0
        self._lap_pad_end = 0.0
        self._write_sync_file = False
        self._lap_windows_for_export: list[tuple[float, float, list[tuple[int, float]]]] | None = None
        self._preview_windows: list[tuple[float, float]] = []  # restricted scrub/preview range; empty = full log
        self._preview_progress_sec = 0.0
        self._source_video_path: str | None = None
        self._has_real_data_log: bool = False
        self._manual_lap_marks: list[float] = []
        self._wizard_cache: dict | None = self._load_wizard_cache()  # {"aim_folder", "video_folder", "results"}
        self.media_player = QMediaPlayer(self)
        self.audio_output = QAudioOutput(self)
        self.audio_output.setVolume(0.7)
        self.media_player.setAudioOutput(self.audio_output)
        self._build_ui()
        self._build_menu()
        self.statusBar().showMessage("Load a data log to get started.")

        default_layout_path = Path(__file__).parent / "default_layout.json"
        if default_layout_path.exists():
            self.load_layout_file(str(default_layout_path))

    def closeEvent(self, event):
        self.canvas.shutdown()
        super().closeEvent(event)

    def _load_wizard_cache(self) -> dict | None:
        """Restores the last Data Wizard match results from disk, so testing
        across app relaunches doesn't mean re-parsing gyro telemetry for
        every session/video pair again every time."""
        raw = QSettings("WHRRAH", "WHRRAH").value("data_wizard/cache", "")
        if not raw:
            return None
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None

    def _save_wizard_cache(self, cache: dict):
        QSettings("WHRRAH", "WHRRAH").setValue("data_wizard/cache", json.dumps(cache))

    def keyPressEvent(self, event):
        focus = QApplication.focusWidget()
        typing = isinstance(focus, (QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox))
        if event.key() == Qt.Key.Key_Space:
            if not typing:
                self._on_play_clicked()
                event.accept()
                return
        elif event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            if not typing:
                self._step_frame(-1 if event.key() == Qt.Key.Key_Left else 1)
                event.accept()
                return
        super().keyPressEvent(event)

    def eventFilter(self, obj, event):
        # Intercept arrow keys on the scrubber so they step frames instead of
        # nudging the slider by 1/1000 of its range.
        if obj is self.scrubber and event.type() == event.Type.KeyPress:
            if event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right):
                self._step_frame(-1 if event.key() == Qt.Key.Key_Left else 1)
                return True
        return super().eventFilter(obj, event)

    def _build_menu(self):
        mb = self.menuBar()
        file_menu = mb.addMenu("File")

        act_open = QAction("Open Data Log (.csv/.xrk)…", self)
        act_open.setShortcut("Ctrl+O")
        act_open.triggered.connect(self.open_log)
        file_menu.addAction(act_open)

        act_save = QAction("Save Layout…", self)
        act_save.setShortcut("Ctrl+S")
        act_save.triggered.connect(self.save_layout)
        file_menu.addAction(act_save)

        act_load = QAction("Load Layout…", self)
        act_load.triggered.connect(self.load_layout)
        file_menu.addAction(act_load)

        file_menu.addSeparator()
        act_quit = QAction("Quit", self)
        act_quit.setShortcut("Ctrl+Q")
        act_quit.triggered.connect(self.close)
        file_menu.addAction(act_quit)

        export_menu = mb.addMenu("Export")
        act_export = QAction("Export Video…", self)
        act_export.setShortcut("Ctrl+E")
        act_export.triggered.connect(self.export_video)
        export_menu.addAction(act_export)

        act_sample = QAction("Render 5s Sample at Playhead", self)
        act_sample.triggered.connect(self.export_sample_clip)
        export_menu.addAction(act_sample)

        tools_menu = mb.addMenu("Tools")
        act_compress = QAction("Compress Videos (keep gyro)…", self)
        act_compress.triggered.connect(self.open_video_compressor)
        tools_menu.addAction(act_compress)

    def open_video_compressor(self):
        from video_compress import CompressorWindow
        if getattr(self, "_compressor", None) is None or not self._compressor.isVisible():
            self._compressor = CompressorWindow()
        self._compressor.show()
        self._compressor.raise_()
        self._compressor.activateWindow()

    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        root = QHBoxLayout(central)

        # --- Left sidebar ---
        left = QWidget(); left.setFixedWidth(200)
        left_layout = QVBoxLayout(left)

        self.btn_data_wizard = QPushButton("📋  Data Wizard…")
        self.btn_data_wizard.clicked.connect(self.open_data_wizard)
        left_layout.addWidget(self.btn_data_wizard)

        grp_log = QGroupBox("Data")
        ll = QVBoxLayout(grp_log)
        self.btn_open_log = QPushButton("Open CSV…")
        self.btn_open_log.clicked.connect(self.open_log)
        self.btn_open_xrk = QPushButton("Open XRK…")
        self.btn_open_xrk.clicked.connect(self.open_xrk)
        self.lbl_log = QLabel("No log loaded")
        self.lbl_log.setWordWrap(False)
        self.btn_select_laps = QPushButton("Select Laps…")
        self.btn_select_laps.clicked.connect(self.open_lap_select)
        self.lbl_lap_selection = QLabel("No laps selected")
        self.lbl_lap_selection.setWordWrap(True)
        pad_row = QFormLayout()
        self.spn_pad_start = QDoubleSpinBox()
        self.spn_pad_start.setRange(0.0, 120.0)
        self.spn_pad_start.setSingleStep(1.0)
        self.spn_pad_start.setSuffix(" s")
        self.spn_pad_start.valueChanged.connect(self._on_pad_changed)
        self.spn_pad_end = QDoubleSpinBox()
        self.spn_pad_end.setRange(0.0, 120.0)
        self.spn_pad_end.setSingleStep(1.0)
        self.spn_pad_end.setSuffix(" s")
        self.spn_pad_end.valueChanged.connect(self._on_pad_changed)
        pad_row.addRow("Pad Start:", self.spn_pad_start)
        pad_row.addRow("Pad End:", self.spn_pad_end)
        ll.addWidget(self.btn_open_log)
        ll.addWidget(self.btn_open_xrk)
        ll.addWidget(self.lbl_log)
        ll.addWidget(self.btn_select_laps)
        ll.addWidget(self.lbl_lap_selection)
        ll.addLayout(pad_row)

        grp_video = QGroupBox("Video")
        vl = QVBoxLayout(grp_video)
        self.btn_open_video = QPushButton("Open Video…")
        self.btn_open_video.clicked.connect(self.open_video)
        self.lbl_video = QLabel("No video loaded")
        self.lbl_video.setWordWrap(True)
        offset_row = QFormLayout()
        self.spn_video_offset = QDoubleSpinBox()
        self.spn_video_offset.setRange(-3600.0, 3600.0)
        self.spn_video_offset.setDecimals(2)
        self.spn_video_offset.setSingleStep(0.1)
        self.spn_video_offset.setSuffix(" s")
        self.spn_video_offset.valueChanged.connect(self._on_video_offset_changed)
        offset_row.addRow("Offset:", self.spn_video_offset)
        vl.addWidget(self.btn_open_video)
        vl.addWidget(self.lbl_video)
        vl.addLayout(offset_row)

        fade_row = QFormLayout()
        self.chk_fade = QCheckBox("Fade in/out")
        self.spn_fade_duration = QDoubleSpinBox()
        self.spn_fade_duration.setRange(0.1, 30.0)
        self.spn_fade_duration.setDecimals(1)
        self.spn_fade_duration.setSingleStep(0.5)
        self.spn_fade_duration.setValue(3.0)
        self.spn_fade_duration.setSuffix(" s")
        vl.addWidget(self.chk_fade)
        fade_row.addRow("Duration:", self.spn_fade_duration)
        vl.addLayout(fade_row)

        self.btn_export = QPushButton("🎬  Export Video…")
        self.btn_export.clicked.connect(self.export_video)
        vl.addWidget(self.btn_export)

        grp_layout = QGroupBox("Layout")
        lyl = QVBoxLayout(grp_layout)
        self.btn_save_layout = QPushButton("Save Layout…")
        self.btn_save_layout.clicked.connect(self.save_layout)
        self.btn_load_layout = QPushButton("Load Layout…")
        self.btn_load_layout.clicked.connect(self.load_layout)
        lyl.addWidget(self.btn_save_layout)
        lyl.addWidget(self.btn_load_layout)

        res_form = QFormLayout()
        self.spn_res_w = QSpinBox(); self.spn_res_w.setRange(640, 7680); self.spn_res_w.setValue(1920)
        self.spn_res_h = QSpinBox(); self.spn_res_h.setRange(360, 4320); self.spn_res_h.setValue(1080)
        self.spn_res_w.valueChanged.connect(self._on_res_change)
        self.spn_res_h.valueChanged.connect(self._on_res_change)
        res_form.addRow("W:", self.spn_res_w)
        res_form.addRow("H:", self.spn_res_h)

        self.cmb_aspect_ratio = QComboBox()
        self.cmb_aspect_ratio.addItems(list(OverlayCanvas.ASPECT_RATIOS.keys()))
        self.cmb_aspect_ratio.currentTextChanged.connect(self._on_aspect_ratio_change)
        res_form.addRow("Aspect Ratio:", self.cmb_aspect_ratio)
        lyl.addLayout(res_form)

        grp_widgets = QGroupBox("Add Widget")
        wl = QHBoxLayout(grp_widgets)
        self.cmb_add_widget = QComboBox()
        self.cmb_add_widget.addItems(WIDGET_TYPES)
        btn_add_widget = QPushButton("Add")
        btn_add_widget.clicked.connect(lambda: self.canvas.add_widget(self.cmb_add_widget.currentText()))
        wl.addWidget(self.cmb_add_widget, 1)
        wl.addWidget(btn_add_widget)

        self.btn_delete = QPushButton("Delete Selected")
        self.btn_delete.clicked.connect(self.canvas_delete)
        self.btn_delete.setEnabled(False)

        grp_fps = QGroupBox("Export FPS")
        fl = QFormLayout(grp_fps)
        self.spn_fps = QDoubleSpinBox()
        self.spn_fps.setRange(1.0, 120.0)
        self.spn_fps.setDecimals(2)
        self.spn_fps.setValue(30.0)
        fl.addRow("FPS:", self.spn_fps)

        grp_manual = QGroupBox("Manual Lap Timing")
        manl = QVBoxLayout(grp_manual)
        man_btn_row = QHBoxLayout()
        self.btn_mark_lap = QPushButton("Mark Lap")
        self.btn_mark_lap.setToolTip("Mark a lap boundary at the current playhead position")
        self.btn_mark_lap.clicked.connect(self._mark_lap)
        self.btn_clear_marks = QPushButton("Clear All")
        self.btn_clear_marks.setToolTip("Remove all manually placed lap markers")
        self.btn_clear_marks.clicked.connect(self._clear_manual_laps)
        man_btn_row.addWidget(self.btn_mark_lap)
        man_btn_row.addWidget(self.btn_clear_marks)
        self.lbl_manual_laps = QLabel("No laps marked")
        self.lbl_manual_laps.setWordWrap(True)
        manl.addLayout(man_btn_row)
        manl.addWidget(self.lbl_manual_laps)

        left_layout.addWidget(grp_log)
        left_layout.addWidget(grp_manual)
        left_layout.addWidget(grp_video)
        left_layout.addWidget(grp_layout)
        left_layout.addWidget(grp_widgets)
        left_layout.addWidget(self.btn_delete)
        left_layout.addWidget(grp_fps)
        left_layout.addStretch()

        # --- Canvas ---
        self.canvas = OverlayCanvas()
        self.canvas.selection_changed.connect(self._on_selection)

        # --- Right sidebar: properties ---
        self.props = PropertiesPanel([])
        self.props.setFixedWidth(220)
        self.props.changed.connect(self.canvas.update)

        # --- Preview scrubber ---
        canvas_col = QWidget()
        ccl = QVBoxLayout(canvas_col)
        ccl.addWidget(self.canvas, 1)
        scrub_row = QHBoxLayout()
        self.btn_play = QPushButton("▶")
        self.btn_play.setFixedWidth(36)
        self.btn_play.clicked.connect(self._on_play_clicked)
        self.cmb_speed = QComboBox()
        self.cmb_speed.addItems(["1x", "2x", "4x"])
        self.cmb_speed.currentTextChanged.connect(self._on_speed_changed)
        self.lbl_time = QLabel("0.00 s")
        self.scrubber = _ScrubSlider(Qt.Orientation.Horizontal)
        self.scrubber.setRange(0, 1000)
        self.scrubber.valueChanged.connect(self._on_scrub)
        self.scrubber.scrub_released.connect(self._on_scrub_settled)
        self.scrubber.installEventFilter(self)
        self.lap_ticks = LapTickBar()
        self.lap_ticks.lap_start_clicked.connect(self._on_lap_tick_clicked)
        scrub_col = QVBoxLayout()
        scrub_col.setSpacing(0)
        scrub_col.addWidget(self.scrubber)
        scrub_col.addWidget(self.lap_ticks)
        self.btn_frame_back = QPushButton("<")
        self.btn_frame_back.setFixedWidth(28)
        self.btn_frame_back.setToolTip("Step one frame back (← arrow key)")
        self.btn_frame_back.clicked.connect(lambda: self._step_frame(-1))
        self.btn_frame_fwd = QPushButton(">")
        self.btn_frame_fwd.setFixedWidth(28)
        self.btn_frame_fwd.setToolTip("Step one frame forward (→ arrow key)")
        self.btn_frame_fwd.clicked.connect(lambda: self._step_frame(1))
        scrub_row.addWidget(self.btn_play)
        scrub_row.addWidget(self.cmb_speed)
        scrub_row.addWidget(self.btn_frame_back)
        scrub_row.addWidget(self.btn_frame_fwd)
        scrub_row.addWidget(QLabel("Preview:"))
        scrub_row.addLayout(scrub_col, 1)
        scrub_row.addWidget(self.lbl_time)
        scrub_row.addWidget(QLabel("🔊"))
        self.sld_volume = QSlider(Qt.Orientation.Horizontal)
        self.sld_volume.setFixedWidth(80)
        self.sld_volume.setRange(0, 100)
        self.sld_volume.setValue(70)
        self.sld_volume.valueChanged.connect(self._on_volume_changed)
        scrub_row.addWidget(self.sld_volume)
        ccl.addLayout(scrub_row)

        self.lbl_fps = QLabel("FPS: -- | -- ms")
        self.lbl_fps.setStyleSheet("color: #888;")
        ccl.addWidget(self.lbl_fps)

        self.playback_speed = 1.0
        self._play_start_progress = 0.0
        self._play_start_wallclock = 0.0
        self._audio_resync_pending = False
        self._play_timer = QTimer(self)
        self._play_timer.setInterval(33)  # ~30 ticks/sec
        self._play_timer.timeout.connect(self._on_play_tick)

        self._fps_label_timer = QTimer(self)
        self._fps_label_timer.setInterval(250)
        self._fps_label_timer.timeout.connect(self._on_fps_label_tick)
        self._fps_label_timer.start()

        # The sidebar's natural height can exceed a small/scaled laptop screen —
        # scroll it instead of letting the layout squish everything below a
        # readable size when the window is maximized to fit the display.
        left_scroll = QScrollArea()
        left_scroll.setWidget(left)
        left_scroll.setWidgetResizable(True)
        left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        left_scroll.setFixedWidth(220)

        root.addWidget(left_scroll)
        root.addWidget(canvas_col, 1)
        root.addWidget(self.props)

    def _on_fps_label_tick(self):
        self.lbl_fps.setText(f"FPS: {self.canvas.fps:.0f} | {self.canvas.frametime_ms:.1f} ms")

    def _on_res_change(self):
        self.canvas.set_resolution(self.spn_res_w.value(), self.spn_res_h.value())

    def _on_aspect_ratio_change(self, ratio_name: str):
        self.canvas.set_aspect_ratio(ratio_name)

    def _on_selection(self, w):
        self.props.load_widget(w)
        self.btn_delete.setEnabled(w is not None)

    def _preview_windows_or_full(self) -> list[tuple[float, float]]:
        """The (start, end) ranges the scrubber/preview should move through —
        the lap-selected windows if any, otherwise the whole log."""
        if self._preview_windows:
            return self._preview_windows
        if self.data_log.timestamps:
            return [(self.data_log.timestamps[0], self.data_log.timestamps[-1])]
        return []

    def _preview_total_duration(self) -> float:
        return sum(e - s for s, e in self._preview_windows_or_full())

    def _progress_seconds_to_time(self, progress_sec: float) -> float:
        """Maps seconds-along-the-concatenated-preview-timeline to an absolute
        data-log time, skipping over any gaps between non-adjacent lap windows."""
        windows = self._preview_windows_or_full()
        if not windows:
            return self.data_log.timestamps[0] if self.data_log.timestamps else 0.0
        acc = 0.0
        for s, e in windows:
            seg = e - s
            if progress_sec <= acc + seg or seg <= 0:
                return s + (progress_sec - acc)
            acc += seg
        return windows[-1][1]

    def _time_to_progress_seconds(self, t: float) -> float:
        """Inverse of _progress_seconds_to_time, for placing lap ticks and
        for resuming playback from wherever the scrubber currently sits."""
        windows = self._preview_windows_or_full()
        if not windows:
            return 0.0
        acc = 0.0
        for s, e in windows:
            if s <= t <= e:
                return acc + (t - s)
            acc += e - s
        return 0.0 if t < windows[0][0] else acc

    def _refresh_lap_ticks(self):
        total = self._preview_total_duration()
        windows = self._preview_windows_or_full()
        ticks = [self._time_to_progress_seconds(s) for s in self.lap_starts
                 if any(ws <= s <= we for ws, we in windows)]
        self.lap_ticks.set_markers(ticks, 0.0, total)

    def _on_scrub(self, val):
        total = self._preview_total_duration()
        if total > 0:
            self._preview_progress_sec = val / 1000.0 * total
            t = self._progress_seconds_to_time(self._preview_progress_sec)
            dragging = self.scrubber.isSliderDown()
            # While dragging, the video shows nearest keyframes; the audio
            # position catches up on release along with an exact seek.
            self.canvas.set_preview_time(t, self._preview_progress_sec,
                                         exact_seek=not dragging, keyframe_seek=dragging)
            self.lbl_time.setText(f"{self._preview_progress_sec:.2f} s")
            if not dragging:
                self._sync_audio_position(t)

    def _on_scrub_settled(self):
        total = self._preview_total_duration()
        if total > 0:
            t = self._progress_seconds_to_time(self._preview_progress_sec)
            self.canvas.set_preview_time(t, self._preview_progress_sec, exact_seek=True)
            self._sync_audio_position(t)

    def _on_lap_tick_clicked(self, progress_sec: float):
        total = self._preview_total_duration()
        if total > 0:
            val = int(progress_sec / total * 1000)
            self.scrubber.setValue(max(0, min(1000, val)))

    def _on_speed_changed(self, text):
        self.playback_speed = float(text.rstrip("x"))
        if self._play_timer.isActive():
            self.media_player.setPlaybackRate(self.playback_speed)

    def _sync_audio_position(self, absolute_t: float):
        # Re-anchor the playback clock at every seek so a running playback
        # continues from here rather than snapping back.
        self._play_start_progress = self._preview_progress_sec
        self._play_start_wallclock = time.monotonic()
        if self.media_player.source().isEmpty():
            return
        self._audio_resync_pending = True
        self.media_player.setPosition(int(self.canvas.video_time_for(absolute_t) * 1000))

    def _on_play_clicked(self):
        if self._play_timer.isActive():
            self._play_timer.stop()
            self.btn_play.setText("▶")
            self.media_player.pause()
        else:
            total = self._preview_total_duration()
            if total <= 0:
                return
            # Seed the float progress tracker from wherever the slider currently
            # is, since the slider's integer resolution is too coarse to advance
            # by for long logs (a single unit can be many real-time seconds).
            self._preview_progress_sec = self.scrubber.value() / 1000.0 * total
            # Wall-clock fallback clock, used only while there's no audio track
            # to drive the timeline instead (see _on_play_tick).
            self._play_start_progress = self._preview_progress_sec
            self._play_start_wallclock = time.monotonic()
            self._play_timer.start()
            self.btn_play.setText("⏸")
            if not self.media_player.source().isEmpty():
                self.media_player.setPlaybackRate(self.playback_speed)
                self._sync_audio_position(self._progress_seconds_to_time(self._preview_progress_sec))
                self.media_player.play()

    def _on_play_tick(self):
        total = self._preview_total_duration()
        if total <= 0:
            self._play_timer.stop()
            self.btn_play.setText("▶")
            return

        # The media player's own clock (when there's an audio track) is the
        # real-time-accurate one — it advances by however much wall-clock
        # time actually passed, not by however many timer ticks fired. Using
        # a fixed per-tick step here instead made the whole preview run
        # behind real time whenever a tick's video-decode/overlay-render work
        # took longer than the timer's nominal interval, which it routinely
        # does — and then snapping audio back onto that slow clock is what
        # caused the audible stutter. Driving the timeline from the audio
        # clock means video frames are simply whatever the still-on-time
        # audio says they should be, and audio itself is never touched
        # during playback.
        if self.scrubber.isSliderDown():
            return  # user is dragging; don't fight them for the playhead
        elapsed = time.monotonic() - self._play_start_wallclock
        wall_progress = min(self._play_start_progress + elapsed * self.playback_speed, total)
        if not self.media_player.source().isEmpty():
            absolute_t = self.media_player.position() / 1000.0 + self.canvas._video_offset
            audio_progress = min(self._time_to_progress_seconds(absolute_t), total)
            # setPosition() lands asynchronously, so right after a seek the
            # audio clock still reports the old spot — follow the wall clock
            # until it catches up instead of snapping the playhead back.
            if self._audio_resync_pending and abs(audio_progress - wall_progress) > 0.25:
                self._preview_progress_sec = wall_progress
            else:
                self._audio_resync_pending = False
                self._preview_progress_sec = audio_progress
        else:
            self._preview_progress_sec = wall_progress

        t = self._progress_seconds_to_time(self._preview_progress_sec)

        val = int(self._preview_progress_sec / total * 1000)
        self.scrubber.blockSignals(True)
        self.scrubber.setValue(val)
        self.scrubber.blockSignals(False)
        self.canvas.set_preview_time(t, self._preview_progress_sec)
        self.lbl_time.setText(f"{self._preview_progress_sec:.2f} s")

        if self._preview_progress_sec >= total:
            self._play_timer.stop()
            self.btn_play.setText("▶")
            self.media_player.pause()

    def canvas_delete(self):
        self.canvas.delete_selected()

    def open_log(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Open Data Log", "", "AiM Data Logs (*.csv *.xrk);;CSV Files (*.csv);;XRK Files (*.xrk);;All Files (*)")
        if not path:
            return
        self.load_log_file(path)

    def open_data_wizard(self):
        dialog = DataWizardDialog(self, cache=self._wizard_cache)
        dialog.load_requested.connect(self._on_wizard_load_requested)
        dialog.matches_cached.connect(self._on_wizard_matches_cached)
        dialog.exec()

    def _on_wizard_matches_cached(self, aim_folder: str, video_folder: str, results: list[dict]):
        self._wizard_cache = {"aim_folder": aim_folder, "video_folder": video_folder, "results": results}
        self._save_wizard_cache(self._wizard_cache)

    def _on_wizard_load_requested(self, xrk_path: str, video_path: str, offset_sec: float):
        self.load_log_file(xrk_path)
        self._load_video(video_path)

        # offset_sec is the video's t=0 expressed as an absolute session
        # time — set it directly; it stays correct no matter which lap is
        # selected afterward (see set_video_offset's docstring).
        self.spn_video_offset.setValue(offset_sec)

        # The wizard matched a specific video to this session, but the video
        # is very likely shorter than the full log — clamp the preview/
        # scrubber to just the range the video actually covers, instead of
        # defaulting to the whole (mostly video-less) session.
        video_dur = video_duration_sec(video_path)
        if video_dur is not None and self.data_log.timestamps:
            t0, t_end = self.data_log.timestamps[0], self.data_log.timestamps[-1]
            full_window = [(t0, t_end, [(0, t0)])]
            clamp_offset = offset_sec - t0
            clamped, _trimmed = self._clamp_windows_to_video(full_window, clamp_offset, video_dur)
            if clamped:
                self._preview_windows = [(s, e) for s, e, _ in clamped]
                self._refresh_lap_ticks()
                self.scrubber.blockSignals(True)
                self.scrubber.setValue(0)
                self.scrubber.blockSignals(False)
                self._on_scrub(0)

        self.statusBar().showMessage(
            f"Loaded {Path(xrk_path).name} + {Path(video_path).name} (offset {offset_sec:.1f}s from Data Wizard)")

    def open_xrk(self):
        if not find_xrk_dll():
            QMessageBox.critical(
                self, "XRK Support Unavailable",
                f"{_XRK_DLL_NAME} wasn't found in {_XRK_DLL_DIR}.\n\n"
                "XRK reading needs AiM's MatLabXRK DLL bundled alongside the app."
            )
            return
        path, _ = QFileDialog.getOpenFileName(self, "Open AiM XRK", "", "XRK Files (*.xrk);;All Files (*)")
        if not path:
            return
        self.load_log_file(path)

    def load_log_file(self, path: str):
        try:
            is_xrk = Path(path).suffix.lower() == ".xrk"
            channels = self.data_log.load_xrk(path) if is_xrk else self.data_log.load(path)
            self.canvas.set_data_log(self.data_log)
            self.props.set_channels(channels)
            self.props.set_data_log(self.data_log)

            self._has_real_data_log = True
            self._manual_lap_marks.clear()
            self.lbl_manual_laps.setText("No laps marked")
            self._recompute_lap_starts()

            # Completed laps only — the segment still in progress at t_end (if
            # any) doesn't count toward the lap total or the best-lap search.
            t_end = self.data_log.timestamps[-1] if self.data_log.timestamps else 0.0
            total_laps = self.data_log.lap_number_at(t_end) if self.data_log.timestamps else 0
            lap_durations = [(n, d) for n in range(total_laps)
                              if (d := self.data_log.lap_duration(n)) is not None]
            if lap_durations:
                best_lap_num, best_time = min(lap_durations, key=lambda x: x[1])
                best_str = f"Best: Lap {best_lap_num} ({_format_lap_clock(best_time)})"
            else:
                best_str = "Best: —"

            elided_name = self.lbl_log.fontMetrics().elidedText(
                Path(path).name, Qt.TextElideMode.ElideRight, 170)
            self.lbl_log.setText(
                f"{elided_name}\n"
                f"{len(channels)} channels\n"
                f"Length: {_format_lap_clock(self.data_log.duration)}\n"
                f"Laps: {total_laps}\n"
                f"{best_str}"
            )

            # A new log invalidates any previous lap selection — default back
            # to no laps selected / full-range preview until the user picks again.
            self._lap_selection_indices = set()
            self._lap_windows_for_export = None
            self._preview_windows = []
            self.lbl_lap_selection.setText("No laps selected")
            self._refresh_lap_ticks()
            self.scrubber.blockSignals(True)
            self.scrubber.setValue(0)
            self.scrubber.blockSignals(False)
            self._on_scrub(0)

            self.statusBar().showMessage(f"Loaded {len(channels)} channels, {self.data_log.duration:.1f}s duration")
        except Exception as e:
            QMessageBox.critical(self, "Load Error", str(e))

    def _recompute_lap_starts(self):
        t0 = self.data_log.timestamps[0] if self.data_log.timestamps else 0.0
        t_end = self.data_log.timestamps[-1] if self.data_log.timestamps else 0.0
        self.lap_starts = [t0] + [m for m in self.data_log.beacon_markers if m < t_end]

    def _setup_video_timeline(self):
        """Synthetic DataLog for video-only mode — gives the scrubber and
        lap machinery a valid timeline when no AIM data has been loaded."""
        dur = video_duration_sec(self._source_video_path) or 0.0
        self.data_log.timestamps = [0.0, dur]
        self.data_log.duration = dur
        self.data_log.beacon_markers = sorted(self._manual_lap_marks)
        self.data_log.channels = {}
        self._recompute_lap_starts()
        # Wire the synthetic log into the canvas so Lap Timer reads from it.
        self.canvas.set_data_log(self.data_log)
        self.props.set_data_log(self.data_log)
        name = Path(self._source_video_path).name
        self.lbl_log.setText(f"{name}\n(video only)\nLength: {_format_lap_clock(dur)}")
        self._lap_selection_indices = set()
        self._lap_windows_for_export = None
        self._preview_windows = []
        self.lbl_lap_selection.setText("No laps selected")
        self._refresh_lap_ticks()
        self.scrubber.blockSignals(True)
        self.scrubber.setValue(0)
        self.scrubber.blockSignals(False)
        self._on_scrub(0)

    def _mark_lap(self):
        if not self._source_video_path and not self.data_log.timestamps:
            QMessageBox.information(self, "Nothing Loaded", "Load a video or data log first.")
            return
        if not self.data_log.timestamps and self._source_video_path:
            self._setup_video_timeline()
        t = self._progress_seconds_to_time(self._preview_progress_sec)
        t0 = self.data_log.timestamps[0]
        t_end = self.data_log.timestamps[-1]
        if not (t0 < t < t_end):
            self.statusBar().showMessage("Playhead is at the very start or end — move it first.")
            return
        bisect.insort(self.data_log.beacon_markers, t)
        bisect.insort(self._manual_lap_marks, t)
        self._recompute_lap_starts()
        self._refresh_lap_ticks()
        count = len(self._manual_lap_marks)
        self.lbl_manual_laps.setText(f"{count} lap{'s' if count != 1 else ''} marked")
        self.statusBar().showMessage(f"Lap marked at {t:.2f} s — {count} manual mark{'s' if count != 1 else ''} total")

    def _clear_manual_laps(self):
        if not self._manual_lap_marks:
            return
        for t in self._manual_lap_marks:
            try:
                self.data_log.beacon_markers.remove(t)
            except ValueError:
                pass
        self._manual_lap_marks.clear()
        self.lbl_manual_laps.setText("No laps marked")
        self._recompute_lap_starts()
        self._refresh_lap_ticks()

    def _step_frame(self, direction: int):
        total = self._preview_total_duration()
        if total <= 0:
            return
        fps = max(1.0, self.spn_fps.value())
        new_progress = max(0.0, min(total, self._preview_progress_sec + direction / fps))
        self._preview_progress_sec = new_progress
        val = int(new_progress / total * 1000)
        self.scrubber.blockSignals(True)
        self.scrubber.setValue(max(0, min(1000, val)))
        self.scrubber.blockSignals(False)
        t = self._progress_seconds_to_time(new_progress)
        self.canvas.set_preview_time(t, new_progress, exact_seek=True)
        self.lbl_time.setText(f"{new_progress:.2f} s")
        self._sync_audio_position(t)

    def _lap_ranges(self) -> list[tuple[int, float, float]]:
        t_end = self.data_log.timestamps[-1] if self.data_log.timestamps else 0.0
        return [
            (i, start, self.lap_starts[i + 1] if i + 1 < len(self.lap_starts) else t_end)
            for i, start in enumerate(self.lap_starts)
        ]

    def open_lap_select(self):
        if not self.lap_starts or self.data_log.duration <= 0:
            QMessageBox.information(self, "No Laps", "Load a data log with lap markers first.")
            return
        lap_ranges = self._lap_ranges()
        dialog = LapSelectDialog(lap_ranges, self, preselected=self._lap_selection_indices)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        selected = dialog.selected_indices()
        if not selected:
            QMessageBox.warning(self, "No Laps Selected",
                                 "Select at least one lap, or Cancel to leave the current selection unchanged.")
            return
        self._apply_lap_selection(lap_ranges, selected, self.spn_pad_start.value(), self.spn_pad_end.value(),
                                   dialog.sync_file_enabled())

    def _on_pad_changed(self):
        # Live-reapply if a selection is already active, the same way the
        # video offset re-renders the preview without reopening a dialog.
        if not self._lap_selection_indices:
            return
        self._apply_lap_selection(self._lap_ranges(), sorted(self._lap_selection_indices),
                                   self.spn_pad_start.value(), self.spn_pad_end.value(), self._write_sync_file)

    def _video_duration_sec(self) -> float | None:
        """Reads the loaded source video's duration."""
        if not self._source_video_path:
            return None
        return video_duration_sec(self._source_video_path)

    @staticmethod
    def _clamp_windows_to_video(lap_windows, video_offset: float, video_duration: float):
        """Trims (start, end, markers) windows so the video lookup they imply
        — video_time = progress - offset — never asks for footage outside
        [0, video_duration]. Without this, a lap selection padded past the
        end of the recording silently truncates the exported video to match
        whatever audio ffmpeg could find instead of erroring or warning."""
        progress_min = max(0.0, video_offset)
        progress_max = video_duration + video_offset

        clamped = []
        progress = 0.0
        trimmed = 0.0
        for start, end, markers in lap_windows:
            win_progress_start = progress
            win_progress_end = progress + (end - start)
            progress = win_progress_end

            clipped_start = max(win_progress_start, progress_min)
            clipped_end = min(win_progress_end, progress_max)
            if clipped_end <= clipped_start:
                trimmed += end - start
                continue
            new_start = start + (clipped_start - win_progress_start)
            new_end = start + (clipped_end - win_progress_start)
            trimmed += (end - start) - (new_end - new_start)
            kept_markers = [(n, t) for n, t in markers if new_start <= t <= new_end]
            clamped.append((new_start, new_end, kept_markers))
        return clamped, trimmed

    def _apply_lap_selection(self, lap_ranges, selected: list[int], pad_start: float, pad_end: float,
                              write_sync_file: bool):
        self._lap_selection_indices = set(selected)
        self._lap_pad_start = pad_start
        self._lap_pad_end = pad_end
        self._write_sync_file = write_sync_file

        t0 = self.data_log.timestamps[0]
        t_end = self.data_log.timestamps[-1]

        # Group contiguous selected laps (e.g. 2 and 3) into one window so
        # padding only lands before the first and after the last lap of a
        # run, not in the gap between adjacent laps.
        ordered = sorted(selected)
        groups = [[ordered[0]]]
        for idx in ordered[1:]:
            if idx == groups[-1][-1] + 1:
                groups[-1].append(idx)
            else:
                groups.append([idx])

        lap_windows = []
        for group in groups:
            start = max(t0, lap_ranges[group[0]][1] - pad_start)
            end = min(t_end, lap_ranges[group[-1]][2] + pad_end)
            lap_windows.append((start, end, [(lap_ranges[i][0], lap_ranges[i][1]) for i in group]))

        video_duration = self._video_duration_sec()
        if video_duration is not None:
            # video_offset is the video's t=0 expressed as an absolute
            # session time and stays constant regardless of selection;
            # _clamp_windows_to_video works in progress-space relative to
            # this window's own start, so convert just for that call.
            clamp_offset = self.spn_video_offset.value() - lap_windows[0][0]
            lap_windows, trimmed = self._clamp_windows_to_video(lap_windows, clamp_offset, video_duration)
            if trimmed > 0.05:
                QMessageBox.warning(
                    self, "Selection Extends Past Video",
                    f"The selected laps (with padding) cover {trimmed:.1f}s more than the loaded "
                    "video has footage for, given the current offset. That portion has been trimmed "
                    "from the selection rather than exported with no audio/video."
                )
            if not lap_windows:
                QMessageBox.warning(self, "No Footage In Range",
                                     "None of the selected laps overlap the loaded video at the current offset.")
                return

        self._preview_windows = [(s, e) for s, e, _ in lap_windows]
        self._lap_windows_for_export = lap_windows
        self._refresh_lap_ticks()

        lap_nums = ", ".join(str(lap_ranges[i][0]) for i in ordered)
        self.lbl_lap_selection.setText(f"Laps: {lap_nums}")

        self.scrubber.blockSignals(True)
        self.scrubber.setValue(0)
        self.scrubber.blockSignals(False)
        self._on_scrub(0)

    def open_video(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Open Video", "", "Video Files (*.mp4 *.mov *.avi *.mkv);;All Files (*)")
        if not path:
            return
        self._load_video(path)

    def _load_video(self, path: str):
        self.canvas.set_video(path)
        if self.canvas._video_cap is None:
            QMessageBox.critical(self, "Load Error", f"Could not open video:\n{path}")
            self.lbl_video.setText("No video loaded")
            return
        self._source_video_path = path
        video_fps = self.canvas._video_cap.get(cv2.CAP_PROP_FPS)
        if video_fps > 0:
            self.spn_fps.setValue(video_fps)
        self.lbl_video.setText(Path(path).name)
        self.canvas.set_video_offset(self.spn_video_offset.value())
        self.media_player.setSource(QUrl.fromLocalFile(path))
        # With no real AIM log, set up a synthetic timeline so the scrubber
        # and manual lap marking work without data.
        if not self._has_real_data_log:
            self._setup_video_timeline()

    def _on_video_offset_changed(self, value: float):
        self.canvas.set_video_offset(value)

    def _on_volume_changed(self, value: int):
        self.audio_output.setVolume(value / 100.0)

    def save_layout(self):
        path, _ = QFileDialog.getSaveFileName(self, "Save Layout", "", "JSON (*.json)")
        if not path:
            return
        self.save_layout_file(path)

    def save_layout_file(self, path: str):
        data = {
            "resolution": [self.canvas.overlay_width, self.canvas.overlay_height],
            "aspect_ratio": self.canvas.aspect_ratio,
            "crop_offset": [self.canvas.crop_offset_x, self.canvas.crop_offset_y],
            "widgets": [w.to_dict() for w in self.canvas.widgets],
        }
        with open(path, "w") as f:
            json.dump(data, f, indent=2)
        self.statusBar().showMessage(f"Layout saved to {path}")

    def load_layout(self):
        path, _ = QFileDialog.getOpenFileName(self, "Load Layout", "", "JSON (*.json)")
        if not path:
            return
        self.load_layout_file(path)

    def load_layout_file(self, path: str):
        try:
            with open(path) as f:
                data = json.load(f)
            # Older layout files are just a bare list of widgets with no
            # resolution recorded — fall back to whatever's currently set
            # rather than erroring on them.
            if isinstance(data, list):
                widget_dicts, resolution, aspect_ratio = data, None, None
            else:
                widget_dicts = data.get("widgets", [])
                resolution = data.get("resolution")
                aspect_ratio = data.get("aspect_ratio")
                crop_offset = data.get("crop_offset")

            self.canvas.widgets = [OverlayWidget.from_dict(d) for d in widget_dicts]
            self.canvas.selected = None
            if resolution:
                res_w, res_h = resolution
                self.spn_res_w.setValue(res_w)
                self.spn_res_h.setValue(res_h)
                self.canvas.set_resolution(res_w, res_h)
            idx = self.cmb_aspect_ratio.findText(aspect_ratio or "Original")
            self.cmb_aspect_ratio.setCurrentIndex(idx if idx >= 0 else 0)
            self.canvas.set_aspect_ratio(aspect_ratio or "Original")
            self.canvas.crop_offset_x, self.canvas.crop_offset_y = crop_offset if crop_offset else (0, 0)
            self.canvas.update()
            self.props.load_widget(None)
            self.btn_delete.setEnabled(False)
            self.statusBar().showMessage(f"Layout loaded from {path}")
        except Exception as e:
            QMessageBox.critical(self, "Load Error", str(e))

    def _show_export_done(self, title: str, message: str, video_path: str):
        """"Done" dialog with an Open Folder button, so you don't have to
        go dig the export out of the filesystem yourself."""
        box = QMessageBox(QMessageBox.Icon.Information, title, message, parent=self)
        box.addButton(QMessageBox.StandardButton.Ok)
        open_btn = box.addButton("Open Folder", QMessageBox.ButtonRole.ActionRole)
        box.exec()
        if box.clickedButton() is open_btn:
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(video_path)))

    def export_video(self):
        if not self.data_log.timestamps:
            QMessageBox.warning(self, "No Data", "Load a data log before exporting.")
            return
        if not self.canvas.widgets:
            QMessageBox.warning(self, "No Widgets", "Add at least one widget before exporting.")
            return

        if self.lap_starts and self._lap_windows_for_export is None:
            QMessageBox.warning(self, "No Laps Selected",
                                 "Use the \"Select Laps…\" button in the sidebar to choose which laps to export.")
            return

        default_path = str(Path(__file__).parent / "overlay.mp4")
        path, _ = QFileDialog.getSaveFileName(self, "Export Video", default_path, "MP4 Video (*.mp4)")
        if not path:
            return

        # The export reads frames from the compositing source while writing
        # the output — if they're the same file, the writer truncates it out
        # from under the reader mid-export, corrupting the result. Block
        # this rather than let it silently produce garbage.
        if self._source_video_path and os.path.abspath(path) == os.path.abspath(self._source_video_path):
            QMessageBox.warning(
                self, "Can't Overwrite Source Video",
                "The export destination is the same file as the currently loaded source video. "
                "Choose a different output filename."
            )
            return

        progress = ExportProgressDialog("Rendering overlay video", self)
        progress.show()

        crop_rect = self.canvas.crop_rect() if self.canvas.aspect_ratio != "Original" else None
        self._export_thread = ExportThread(
            self.canvas.widgets, self.data_log, self.spn_fps.value(), path,
            self._lap_windows_for_export, self._write_sync_file,
            video_path=self._source_video_path,
            video_offset=self.spn_video_offset.value(),
            output_size=(self.spn_res_w.value(), self.spn_res_h.value()),
            crop_rect=crop_rect,
            fade_duration=self.spn_fade_duration.value() if self.chk_fade.isChecked() else 0.0,
        )
        progress.connect_thread(self._export_thread)
        self._export_thread.finished.connect(lambda video_path, sync_path, audio_note, elapsed: (
            progress.accept(),
            self._show_export_done(
                "Done",
                f"Exported to:\n{video_path}"
                + f"\n\nRender time: {_format_duration(elapsed)}"
                + (f"\n\nSync file:\n{sync_path}" if sync_path else "")
                + (f"\n\nNote: {audio_note}" if audio_note else ""),
                video_path,
            )
        ))
        self._export_thread.error.connect(lambda e: (
            progress.accept(),
            QMessageBox.critical(self, "Export Error", e)
        ))
        self._export_thread.canceled.connect(lambda: (
            progress.accept(),
            self.statusBar().showMessage("Export canceled.")
        ))
        self._export_thread.start()

    def export_sample_clip(self):
        """Quick 5s test render starting at the current playhead — for
        checking how a widget/layout/font choice actually looks without
        waiting on a full export."""
        if not self.data_log.timestamps:
            QMessageBox.warning(self, "No Data", "Load a data log before exporting.")
            return
        if not self.canvas.widgets:
            QMessageBox.warning(self, "No Widgets", "Add at least one widget before exporting.")
            return

        t0 = self.data_log.timestamps[0]
        t_end = self.data_log.timestamps[-1]
        start_t = max(t0, min(self.canvas._preview_time, t_end))
        end_t = min(t_end, start_t + 5.0)
        if end_t - start_t < 0.1:
            start_t = max(t0, t_end - 5.0)
            end_t = t_end

        out_dir = str(Path(__file__).parent)
        i = 1
        while os.path.exists(os.path.join(out_dir, f"sample_clip_{i}.mp4")):
            i += 1
        path = os.path.join(out_dir, f"sample_clip_{i}.mp4")

        progress = ExportProgressDialog("Rendering 5s sample", self)
        progress.show()

        crop_rect = self.canvas.crop_rect() if self.canvas.aspect_ratio != "Original" else None
        self._sample_export_thread = ExportThread(
            self.canvas.widgets, self.data_log, self.spn_fps.value(), path,
            lap_windows=[(start_t, end_t, [])],
            video_path=self._source_video_path,
            video_offset=self.spn_video_offset.value(),
            output_size=(self.spn_res_w.value(), self.spn_res_h.value()),
            crop_rect=crop_rect,
        )
        progress.connect_thread(self._sample_export_thread)
        self._sample_export_thread.finished.connect(lambda video_path, sync_path, audio_note, elapsed: (
            progress.accept(),
            self._show_export_done(
                "Done",
                f"Sample clip exported to:\n{video_path}\n\nRender time: {_format_duration(elapsed)}",
                video_path,
            )
        ))
        self._sample_export_thread.error.connect(lambda e: (
            progress.accept(),
            QMessageBox.critical(self, "Export Error", e)
        ))
        self._sample_export_thread.canceled.connect(lambda: (
            progress.accept(),
            self.statusBar().showMessage("Sample export canceled.")
        ))
        self._sample_export_thread.start()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="We Have RaceRender At Home")
    parser.add_argument("csv", nargs="?", help="AiM RS2 CSV log to auto-load on launch")
    parser.add_argument("--layout", help="Overlay layout JSON file to auto-load on launch")
    args, qt_args = parser.parse_known_args(sys.argv[1:])

    # Laptops with small, fractionally-scaled displays (125%/150%/175%) make Qt6's
    # default DPI rounding produce mismatched/overlapping widget repaints. PassThrough
    # uses the exact scale factor instead of rounding it to the nearest integer.
    QApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)

    app = QApplication([sys.argv[0]] + qt_args)
    app.setStyle("Fusion")
    window = MainWindow()
    window.show()
    if args.csv:
        window.load_log_file(args.csv)
    if args.layout:
        window.load_layout_file(args.layout)
    sys.exit(app.exec())
