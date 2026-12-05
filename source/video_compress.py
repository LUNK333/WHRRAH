"""
Batch-compresses action-cam footage (DJI, GoPro) to HEVC while keeping the
embedded gyro/IMU telemetry track, so compressed files still work with the
Data Wizard's gyro matching (and Gyroflow).

Run standalone:  py source/video_compress.py [folder]
or from WHRRAH:  Tools -> Compress Videos…
"""

import faulthandler
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import threading
import traceback
from pathlib import Path

import telemetry_parser
from PyQt6.QtCore import Qt, QThread, QObject, pyqtSignal, QSettings, QTimer
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QHBoxLayout, QFormLayout, QLabel, QLineEdit,
    QPushButton, QFileDialog, QTableWidget, QTableWidgetItem, QHeaderView,
    QAbstractItemView, QSpinBox, QComboBox, QCheckBox, QProgressBar, QMessageBox,
)

VIDEO_EXTS = (".mp4", ".mov")
# Telemetry tracks worth carrying over. tmcd/fdsc/dbgi etc. are dropped.
TELEMETRY_TAGS = {"djmd", "gpmd"}
GYRO_KEYS = ("Quaternion", "Gyroscope")
CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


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


def find_ffprobe(ffmpeg_path: str) -> str | None:
    sibling = Path(ffmpeg_path).with_name("ffprobe" + Path(ffmpeg_path).suffix)
    return str(sibling) if sibling.is_file() else shutil.which("ffprobe")


# ffmpeg 6.0 and older: hevc_nvenc multiplies the B-frame decode delay by the time base
# numerator, so 23.976/29.97 fps footage comes out with video minutes out of sync with audio.
# Confirmed fixed in 6.1.
MIN_FFMPEG_VERSION = (6, 1)


def ffmpeg_version(ffmpeg_path: str) -> tuple[int, int] | None:
    """(major, minor) of a release build; None for git/nightly builds or if it can't be read."""
    try:
        out = _run([ffmpeg_path, "-hide_banner", "-version"]).stdout
    except OSError:
        return None
    m = re.match(r"ffmpeg version n?(\d+)\.(\d+)", out)
    return (int(m.group(1)), int(m.group(2))) if m else None


def _run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, creationflags=CREATE_NO_WINDOW, **kw)


_encoder_cache: dict[str, str | None] = {}


def pick_hevc_encoder(ffmpeg_path: str) -> str | None:
    if ffmpeg_path in _encoder_cache:
        return _encoder_cache[ffmpeg_path]
    found = None
    for enc in ("hevc_nvenc", "hevc_amf", "hevc_qsv", "libx265"):
        # 256x144: nvenc rejects frames below its minimum encode size.
        r = _run([ffmpeg_path, "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=256x144:d=0.1",
                  "-c:v", enc, "-f", "null", "-"])
        if r.returncode == 0:
            found = enc
            break
    _encoder_cache[ffmpeg_path] = found
    return found


# Speed setting -> (nvenc preset, libx265 preset). On a 2.7K 10-bit DJI test
# clip, p4 matched p5's size and SSIM (0.9916 vs 0.9917) ~16% faster; p3 was
# ~45% faster but ~15% larger at the same quality setting.
SPEEDS = {"Quality": ("p5", "medium"), "Balanced": ("p4", "fast"), "Fast": ("p3", "veryfast")}


def quality_args(encoder: str, q: int, speed: str = "Balanced") -> list[str]:
    nv_preset, x265_preset = SPEEDS.get(speed, SPEEDS["Balanced"])
    if encoder == "hevc_nvenc":
        return ["-preset", nv_preset, "-rc", "vbr", "-cq", str(q), "-b:v", "0"]
    if encoder == "hevc_amf":
        return ["-quality", "quality", "-rc", "cqp", "-qp_i", str(q), "-qp_p", str(q)]
    if encoder == "hevc_qsv":
        return ["-global_quality", str(q)]
    return ["-crf", str(q), "-preset", x265_preset]


def probe(ffprobe_path: str, path: str) -> dict | None:
    r = _run([ffprobe_path, "-v", "error", "-show_entries",
              "stream=index,codec_type,codec_tag_string,height:stream_tags=handler_name:format=duration",
              "-of", "json", path])
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError:
        return None


def first_video_dts(ffprobe_path: str, path: str) -> float | None:
    """Decode timestamp of the first video packet. A healthy B-frame encode starts within a few
    frames of 0; ffmpeg 6.0's nvenc bug puts it minutes negative on fractional frame rates."""
    r = _run([ffprobe_path, "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=dts_time",
              "-read_intervals", "%+#1", "-of", "csv=p=0", path])
    try:
        return float(r.stdout.strip().splitlines()[0])
    except (ValueError, IndexError):
        return None


MAX_DTS_OFFSET_S = 1.0


def gyro_sample_count(path: str) -> int:
    """Number of telemetry blocks carrying gyro/orientation data (0 = none)."""
    try:
        blocks = telemetry_parser.Parser(path).telemetry(human_readable=True)
    # Only real parse failures mean "no gyro". A panic inside telemetry-parser (Rust) surfaces
    # as pyo3's PanicException, a BaseException; let it reach the caller to be reported per file.
    except Exception:
        return 0
    return sum(1 for b in blocks if any(b.get(k) for k in GYRO_KEYS))


# ---------------------------------------------------------------------------
# DJI track repair
# ---------------------------------------------------------------------------
# ffmpeg's MOV muxer writes unknown data tracks with an EMPTY stsd (entry
# count 1, no sample entry) and a QuickTime 'mhlr'/'url ' handler, which
# telemetry_parser's mp4parse step rejects. The sample data itself survives,
# so restoring the sample entry and an ISO 'meta' handler is enough.

_CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"dinf"}
_DJI_HANDLERS = {b"DJI meta": b"djmd", b"DJI dbgi": b"dbgi"}


def _parse_boxes(b: bytes) -> list:
    out, p = [], 0
    while p + 8 <= len(b):
        size, btype = struct.unpack(">I4s", b[p:p + 8])
        hdr = 8
        if size == 1:
            size = struct.unpack(">Q", b[p + 8:p + 16])[0]
            hdr = 16
        elif size == 0:
            size = len(b) - p
        body = b[p + hdr:p + size]
        out.append([btype, _parse_boxes(body) if btype in _CONTAINERS else body])
        p += size
    return out


def _serialize_boxes(boxes: list) -> bytes:
    parts = []
    for btype, v in boxes:
        body = _serialize_boxes(v) if isinstance(v, list) else v
        parts.append(struct.pack(">I4s", len(body) + 8, btype) + body)
    return b"".join(parts)


def _child(boxes: list, btype: bytes):
    return next((v for t, v in boxes if t == btype), None)


def _fix_dji_trak(trak: list) -> bool:
    mdia = _child(trak, b"mdia")
    if mdia is None:
        return False
    fourcc = None
    for i, (t, v) in enumerate(mdia):
        if t == b"hdlr":
            name = next((n for n in _DJI_HANDLERS if n in v), None)
            if name is None:
                return False
            fourcc = _DJI_HANDLERS[name]
            mdia[i][1] = b"\0" * 8 + b"meta" + b"\0" * 12 + name + b"\0"
    minf = _child(mdia, b"minf")
    stbl = _child(minf, b"stbl") if minf is not None else None
    if fourcc is None or stbl is None:
        return False
    for i, (t, v) in enumerate(stbl):
        if t == b"stsd":
            entry = struct.pack(">I4s", 20, fourcc) + b"\0" * 6 + b"\0\x01" + b"\0" * 4
            stbl[i][1] = b"\0\0\0\0" + struct.pack(">I", 1) + entry
    return True


def fix_dji_tracks(path: str) -> int:
    """Repairs DJI telemetry tracks in an ffmpeg-written MOV in place.
    Requires moov to be the last top-level box (i.e. no +faststart), so
    rewriting it leaves every chunk offset into mdat valid."""
    with open(path, "r+b") as f:
        end = f.seek(0, 2)
        pos = 0
        while pos < end:
            f.seek(pos)
            size, btype = struct.unpack(">I4s", f.read(8))
            if size == 1:
                size = struct.unpack(">Q", f.read(8))[0]
            elif size == 0:
                size = end - pos
            if btype == b"moov":
                break
            pos += size
        else:
            raise ValueError("no moov box")
        if pos + size != end:
            raise ValueError("moov is not the last box")
        f.seek(pos)
        moov = _parse_boxes(f.read(size))[0][1]
        fixed = sum(_fix_dji_trak(v) for t, v in moov if t == b"trak")
        if fixed:
            f.seek(pos)
            f.write(_serialize_boxes([[b"moov", moov]]))
            f.truncate()
        return fixed


# ---------------------------------------------------------------------------
# Workers
# ---------------------------------------------------------------------------

def _fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024


def _fmt_dur(s: float) -> str:
    m, s = divmod(int(s), 60)
    return f"{m}:{s:02d}"


class ScanThread(QThread):
    """Probes each video: duration, telemetry streams, and gyro presence."""
    row_scanned = pyqtSignal(int, dict)
    done = pyqtSignal()

    def __init__(self, ffprobe_path: str, paths: list[str]):
        super().__init__()
        self.ffprobe_path = ffprobe_path
        self.paths = paths
        self._cancel = False

    def cancel(self):
        self._cancel = True

    def run(self):
        for i, p in enumerate(self.paths):
            if self._cancel:
                break
            try:
                info = self._scan_one(p)
            except BaseException as e:
                log_error(f"scan failed: {p}")
                info = {"duration": 0.0, "telemetry": [], "gyro": 0, "height": 0, "has_audio": False,
                        "ok": False, "error": str(e) or type(e).__name__}
            self.row_scanned.emit(i, info)
        self.done.emit()

    def _scan_one(self, p: str) -> dict:
        info = probe(self.ffprobe_path, p) or {}
        streams = info.get("streams", [])
        try:
            duration = float(info.get("format", {}).get("duration", 0) or 0)
        except ValueError:
            duration = 0.0
        telemetry = [s for s in streams
                     if s.get("codec_type") == "data" and s.get("codec_tag_string") in TELEMETRY_TAGS]
        video = next((s for s in streams if s.get("codec_type") == "video"), None)
        has_audio = any(s.get("codec_type") == "audio" for s in streams)
        gyro = gyro_sample_count(p) if telemetry else 0
        return {"duration": duration, "telemetry": telemetry, "gyro": gyro,
                "height": (video or {}).get("height", 0), "has_audio": has_audio,
                "ok": video is not None}


class CompressThread(QThread):
    row_progress = pyqtSignal(int, int)          # row, percent
    row_done = pyqtSignal(int, str, str, bool)   # row, status, output size, warning
    done = pyqtSignal()

    def __init__(self, ffmpeg_path: str, encoder: str, jobs: list[dict], quality: int, max_height: int,
                 speed: str = "Balanced"):
        super().__init__()
        self.ffmpeg_path = ffmpeg_path
        self.encoder = encoder
        self.jobs = jobs
        self.quality = quality
        self.max_height = max_height
        self.speed = speed
        # GPU decoding: CPU-decoding DJI's 10-bit HEVC was the bottleneck
        # (~1.7x realtime vs ~6x with NVDEC on a 2.7K clip). Disabled for the
        # rest of the batch if it ever fails, and the file is retried on CPU.
        self.gpu_decode = True
        self._cancel = False
        self._proc: subprocess.Popen | None = None

    def cancel(self):
        self._cancel = True
        if self._proc and self._proc.poll() is None:
            self._proc.kill()

    def run(self):
        for job in self.jobs:
            if self._cancel:
                break
            try:
                self._compress(job)
            except BaseException as e:
                log_error(f"compress failed: {job['src']}")
                self.row_done.emit(job["row"], f"Failed: {e or type(e).__name__}", "", True)
        self.done.emit()

    def _build_cmd(self, src: str, part: str, info: dict, gpu_decode: bool) -> list[str]:
        cmd = [self.ffmpeg_path, "-hide_banner", "-nostats", "-loglevel", "error", "-y"]
        # With nvenc, keep decoded frames on the GPU end to end (no copy
        # back to system memory). Other encoders still benefit from
        # hardware decode with frames copied back.
        cuda = gpu_decode and self.encoder == "hevc_nvenc"
        if cuda:
            cmd += ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
        elif gpu_decode:
            cmd += ["-hwaccel", "auto"]
        cmd += ["-i", src, "-map", "0:v:0"]
        if info["has_audio"]:
            cmd += ["-map", "0:a:0"]
        for s in info["telemetry"]:
            cmd += ["-map", f"0:{s['index']}"]
        cmd += ["-c:v", self.encoder, *quality_args(self.encoder, self.quality, self.speed), "-tag:v", "hvc1"]
        if self.max_height and info["height"] > self.max_height:
            scaler = "scale_cuda" if cuda else "scale"
            cmd += ["-vf", f"{scaler}=-2:{self.max_height}"]
        cmd += ["-c:a", "copy", "-c:d", "copy", "-map_metadata", "0"]
        # Keep each telemetry track's original handler name — the DJI repair
        # step identifies its tracks by it.
        for di, s in enumerate(info["telemetry"]):
            name = s.get("tags", {}).get("handler_name")
            if name:
                cmd += [f"-metadata:s:d:{di}", f"handler_name={name}"]
        # MOV, not MP4: ffmpeg's MP4 muxer refuses these data tracks. No
        # +faststart: the DJI repair relies on moov being the last box.
        cmd += ["-progress", "pipe:1", "-f", "mov", part]
        return cmd

    def _run_ffmpeg(self, row: int, cmd: list[str], info: dict) -> tuple[int, str]:
        duration = info["duration"] or 1.0
        self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                      text=True, creationflags=CREATE_NO_WINDOW)
        last_pct = -1
        for line in self._proc.stdout:
            if line.startswith("out_time_us=") or line.startswith("out_time_ms="):
                try:
                    us = int(line.split("=", 1)[1])
                except ValueError:
                    continue
                pct = max(0, min(99, int(us / 1e6 / duration * 100)))
                if pct != last_pct:
                    last_pct = pct
                    self.row_progress.emit(row, pct)
        err = self._proc.stderr.read()
        rc = self._proc.wait()
        self._proc = None
        return rc, err

    def _compress(self, job: dict):
        row, src, dst, info = job["row"], job["src"], job["dst"], job["info"]
        part = dst + ".part"
        os.makedirs(os.path.dirname(dst), exist_ok=True)

        rc, err = self._run_ffmpeg(row, self._build_cmd(src, part, info, self.gpu_decode), info)
        if rc != 0 and self.gpu_decode and not self._cancel:
            self.gpu_decode = False
            _remove(part)
            rc, err = self._run_ffmpeg(row, self._build_cmd(src, part, info, False), info)

        if self._cancel:
            _remove(part)
            self.row_done.emit(row, "Canceled", "", False)
            return
        if rc != 0:
            _remove(part)
            self.row_done.emit(row, f"ffmpeg failed: {err.strip()[-200:]}", "", True)
            return

        if any(s.get("codec_tag_string") == "djmd" for s in info["telemetry"]):
            fix_dji_tracks(part)
        os.replace(part, dst)
        shutil.copystat(src, dst)

        out_size = _fmt_size(os.path.getsize(dst))
        ffprobe = find_ffprobe(self.ffmpeg_path)
        dts = first_video_dts(ffprobe, dst) if ffprobe else None
        if dts is not None and dts < -MAX_DTS_OFFSET_S:
            self.row_done.emit(row, f"BAD timestamps (video starts {dts:.0f} s) — audio will be out of sync; "
                                    f"update ffmpeg", out_size, True)
            return
        if info["gyro"]:
            after = gyro_sample_count(dst)
            if after < info["gyro"] * 0.95:
                self.row_done.emit(row, f"Done — gyro LOST ({after}/{info['gyro']} samples)", out_size, True)
                return
            self.row_done.emit(row, "Done — gyro kept", out_size, False)
        else:
            self.row_done.emit(row, "Done — no gyro in source", out_size, True)


LOG_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "WHRRAH")
LOG_PATH = os.path.join(LOG_DIR, "error.log")


def log_error(context: str):
    """Appends the exception being handled (or the given context) to the error log."""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"--- {context}\n{traceback.format_exc()}\n")
    except OSError:
        pass


class _ErrorReporter(QObject):
    """Shows uncaught errors from any thread as a dialog on the GUI thread."""
    report = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.report.connect(self._show)

    def _show(self, text: str):
        QMessageBox.critical(None, "Unexpected Error",
                             f"Something went wrong:\n\n{text}\n\nDetails were saved to:\n{LOG_PATH}")


def install_error_handling() -> "_ErrorReporter":
    """Without a custom excepthook, PyQt6 aborts the whole process (silently under pythonw) on
    any exception escaping a slot or QThread.run; log it and show a dialog instead."""
    os.makedirs(LOG_DIR, exist_ok=True)
    faulthandler.enable(file=open(os.path.join(LOG_DIR, "crash.log"), "a", encoding="utf-8"))
    reporter = _ErrorReporter()

    def hook(exc_type, exc, tb):
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(f"--- uncaught ({threading.current_thread().name})\n{text}\n")
        except OSError:
            pass
        reporter.report.emit(f"{exc_type.__name__}: {exc}")

    sys.excepthook = hook
    threading.excepthook = lambda a: hook(a.exc_type, a.exc_value, a.exc_traceback)
    return reporter


def _remove(path: str):
    try:
        os.remove(path)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Window
# ---------------------------------------------------------------------------

COL_FILE, COL_SIZE, COL_DUR, COL_GYRO, COL_OUT, COL_STATUS = range(6)
WARN_BG = QColor(110, 80, 20)
BAD_BG = QColor(120, 35, 35)
OK_BG = QColor(30, 85, 40)


class CompressorWindow(QWidget):
    def __init__(self, folder: str | None = None, parent=None):
        super().__init__(parent, Qt.WindowType.Window)
        self.setWindowTitle("Compress Videos (keep gyro)")
        self.resize(980, 560)
        self.settings = QSettings("WHRRAH", "VideoCompress")
        self.ffmpeg_path = find_ffmpeg()
        self.ffprobe_path = find_ffprobe(self.ffmpeg_path) if self.ffmpeg_path else None
        self.paths: list[str] = []
        self.infos: dict[int, dict] = {}
        self._scan: ScanThread | None = None
        self._job: CompressThread | None = None
        self._job_count = 0
        self._jobs_done = 0

        layout = QVBoxLayout(self)
        self.lbl_ffmpeg_warn = QLabel()
        self.lbl_ffmpeg_warn.setWordWrap(True)
        self.lbl_ffmpeg_warn.setVisible(False)
        layout.addWidget(self.lbl_ffmpeg_warn)
        self._warn_flash_on = False
        self._warn_flash = QTimer(self)
        self._warn_flash.setInterval(600)
        self._warn_flash.timeout.connect(self._flash_ffmpeg_warning)
        self.ffmpeg_too_old = False
        form = QFormLayout()
        self.txt_src = QLineEdit(folder or self.settings.value("src", ""))
        btn_src = QPushButton("Browse…")
        btn_src.clicked.connect(self._browse_src)
        row = QHBoxLayout()
        row.addWidget(self.txt_src, 1)
        row.addWidget(btn_src)
        form.addRow("Video folder:", row)

        self.txt_out = QLineEdit(self.settings.value("out", ""))
        self.txt_out.setPlaceholderText("Default: a 'compressed' folder inside the video folder")
        btn_out = QPushButton("Browse…")
        btn_out.clicked.connect(self._browse_out)
        row = QHBoxLayout()
        row.addWidget(self.txt_out, 1)
        row.addWidget(btn_out)
        form.addRow("Output folder:", row)

        opts = QHBoxLayout()
        self.chk_sub = QCheckBox("Include subfolders")
        self.chk_sub.setChecked(self.settings.value("sub", False, type=bool))
        opts.addWidget(self.chk_sub)
        self.chk_mp4 = QCheckBox("Only .mp4")
        self.chk_mp4.setToolTip("Skip .mov files (e.g. edited exports or earlier compressed outputs)")
        self.chk_mp4.setChecked(self.settings.value("mp4_only", False, type=bool))
        opts.addWidget(self.chk_mp4)
        opts.addSpacing(20)
        opts.addWidget(QLabel("Quality (lower = better/larger):"))
        self.spn_q = QSpinBox()
        self.spn_q.setRange(18, 40)
        self.spn_q.setValue(self.settings.value("q", 30, type=int))
        opts.addWidget(self.spn_q)
        opts.addSpacing(20)
        opts.addWidget(QLabel("Max resolution:"))
        self.cmb_res = QComboBox()
        self.cmb_res.addItems(["Original", "1440p", "1080p", "720p"])
        self.cmb_res.setCurrentText(self.settings.value("res", "Original"))
        opts.addWidget(self.cmb_res)
        opts.addSpacing(20)
        opts.addWidget(QLabel("Speed:"))
        self.cmb_speed = QComboBox()
        self.cmb_speed.addItems(list(SPEEDS))
        self.cmb_speed.setCurrentText(self.settings.value("speed", "Balanced"))
        self.cmb_speed.setToolTip("Quality: smallest files, slowest.\n"
                                  "Balanced: about the same size and quality, ~15% faster.\n"
                                  "Fast: ~45% faster, files ~15% larger.")
        opts.addWidget(self.cmb_speed)
        opts.addStretch()
        form.addRow(opts)
        layout.addLayout(form)

        btns = QHBoxLayout()
        self.btn_scan = QPushButton("Scan Folder")
        self.btn_scan.clicked.connect(self._start_scan)
        self.btn_start = QPushButton("Compress")
        self.btn_start.setEnabled(False)
        self.btn_start.clicked.connect(self._start_compress)
        self.btn_cancel = QPushButton("Cancel")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self._cancel)
        btns.addWidget(self.btn_scan)
        btns.addWidget(self.btn_start)
        btns.addWidget(self.btn_cancel)
        btns.addStretch()
        layout.addLayout(btns)

        self.chk_all = QCheckBox("Select all")
        self.chk_all.setTristate(True)
        self.chk_all.setCheckState(Qt.CheckState.Checked)
        self.chk_all.clicked.connect(self._on_select_all_clicked)
        layout.addWidget(self.chk_all)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["File", "Size", "Length", "Gyro", "Output", "Status"])
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(COL_FILE, QHeaderView.ResizeMode.Stretch)
        hh.setSectionResizeMode(COL_STATUS, QHeaderView.ResizeMode.Stretch)
        for c in (COL_SIZE, COL_DUR, COL_GYRO, COL_OUT):
            hh.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.verticalHeader().setVisible(False)
        self.table.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self.table, 1)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        layout.addWidget(self.progress)
        self.lbl_status = QLabel("")
        layout.addWidget(self.lbl_status)

        if self.ffmpeg_path:
            ver = ffmpeg_version(self.ffmpeg_path)
            if ver is not None and ver < MIN_FFMPEG_VERSION:
                self.ffmpeg_too_old = True
                self.lbl_ffmpeg_warn.setText(
                    f"⚠ ffmpeg {ver[0]}.{ver[1]} is too old ({self.ffmpeg_path}). Versions before "
                    f"{MIN_FFMPEG_VERSION[0]}.{MIN_FFMPEG_VERSION[1]} put 23.976/29.97 fps videos out of sync "
                    "with their audio when compressing. Install a newer ffmpeg to C:\\ffmpeg.")
                self.lbl_ffmpeg_warn.setVisible(True)
                self._flash_ffmpeg_warning()
                self._warn_flash.start()
        if not self.ffmpeg_path or not self.ffprobe_path:
            self.lbl_status.setText("ffmpeg/ffprobe not found — install ffmpeg and put it on PATH.")
            self.btn_scan.setEnabled(False)
        elif folder:
            self._start_scan()

    # --- folder selection ---

    def _browse_src(self):
        p = QFileDialog.getExistingDirectory(self, "Select Video Folder", self.txt_src.text())
        if p:
            self.txt_src.setText(p)
            self._start_scan()

    def _browse_out(self):
        p = QFileDialog.getExistingDirectory(self, "Select Output Folder", self.txt_out.text() or self.txt_src.text())
        if p:
            self.txt_out.setText(p)

    def _out_dir(self) -> str:
        return self.txt_out.text().strip() or os.path.join(self.txt_src.text().strip(), "compressed")

    def _dst_for(self, src: str) -> str:
        rel = Path(src).relative_to(self.txt_src.text().strip())
        return str(Path(self._out_dir()) / rel.with_suffix(".mov"))

    # --- scan ---

    def _start_scan(self):
        if self._scan is not None:
            # e.g. a new folder picked mid-scan: stop the old scan before replacing it.
            old, self._scan = self._scan, None
            old.row_scanned.disconnect()
            old.done.disconnect()
            old.cancel()
            old.wait()
        src = self.txt_src.text().strip()
        if not os.path.isdir(src):
            QMessageBox.warning(self, "Folder Not Found", "Pick a folder of videos first.")
            return
        self._save_settings()
        out_dir = os.path.abspath(self._out_dir())
        pattern = "**/*" if self.chk_sub.isChecked() else "*"
        exts = (".mp4",) if self.chk_mp4.isChecked() else VIDEO_EXTS
        self.paths = sorted(
            str(p) for p in Path(src).glob(pattern)
            if p.is_file() and p.suffix.lower() in exts
            and not os.path.abspath(str(p)).startswith(out_dir + os.sep)
            # Earlier runs' output folders, which a subfolder scan would otherwise recompress.
            and "compressed" not in (part.lower() for part in p.relative_to(src).parts[:-1])
        )
        self.infos.clear()
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.paths))
        for i, p in enumerate(self.paths):
            self._set(i, COL_FILE, os.path.relpath(p, src))
            item = self.table.item(i, COL_FILE)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            self._set(i, COL_SIZE, _fmt_size(os.path.getsize(p)))
            for c in (COL_DUR, COL_GYRO, COL_OUT):
                self._set(i, c, "")
            dst = self._dst_for(p)
            if os.path.exists(dst):
                self._set(i, COL_OUT, _fmt_size(os.path.getsize(dst)))
                self._set(i, COL_STATUS, "Already compressed")
            else:
                self._set(i, COL_STATUS, "Scanning…")
        self.table.blockSignals(False)
        self._sync_selection_ui()
        if not self.paths:
            self.lbl_status.setText(f"No {'/'.join(exts)} files found.")
            return
        self.btn_scan.setEnabled(False)
        self.btn_start.setEnabled(False)
        self.btn_cancel.setEnabled(True)
        self.progress.setValue(0)
        self.lbl_status.setText("Checking each video for gyro data…")
        self._scan = ScanThread(self.ffprobe_path, self.paths)
        self._scan.row_scanned.connect(self._on_scanned)
        self._scan.done.connect(self._on_scan_done)
        self._scan.start()

    def _on_scanned(self, i: int, info: dict):
        self.infos[i] = info
        self._set(i, COL_DUR, _fmt_dur(info["duration"]))
        if info.get("error"):
            self._set(i, COL_GYRO, "—")
            self._set(i, COL_STATUS, f"Scan failed: {info['error']}", BAD_BG)
        elif not info["ok"]:
            self._set(i, COL_GYRO, "—")
            self._set(i, COL_STATUS, "Not a readable video", BAD_BG)
        elif info["gyro"]:
            self._set(i, COL_GYRO, "Yes", OK_BG)
        else:
            self._set(i, COL_GYRO, "NONE", WARN_BG,
                      tip="No gyro/orientation data — the Data Wizard can't auto-sync this video.")
        if self.table.item(i, COL_STATUS).text() == "Scanning…":
            self._set(i, COL_STATUS, "Ready")
        self.progress.setValue(int((i + 1) / len(self.paths) * 100))

    def _on_scan_done(self):
        # done is the thread's last signal but arrives before run() has returned; dropping the
        # last reference to a still-running QThread makes Qt abort the whole process
        # (0xc0000409 in Qt6Core), so wait for it to actually finish first.
        t, self._scan = self._scan, None
        if t is not None:
            t.wait()
        self.btn_scan.setEnabled(True)
        self.btn_cancel.setEnabled(False)
        no_gyro = [i for i, inf in self.infos.items() if inf["ok"] and not inf["gyro"]]
        msg = f"{len(self.paths)} video(s)."
        if no_gyro:
            msg += f"  ⚠ {len(no_gyro)} without gyro data (highlighted)."
        self.lbl_status.setText(msg)
        self.btn_start.setEnabled(bool(self._pending_rows()))

    def _pending_rows(self) -> list[int]:
        retry = ("Ready", "Queued", "Canceled", "Skipped (no gyro)")
        rows = []
        for i, inf in sorted(self.infos.items()):
            status = self.table.item(i, COL_STATUS).text()
            if not self._is_checked(i):
                continue
            if inf["ok"] and (status in retry or status.startswith(("Failed", "ffmpeg failed"))):
                rows.append(i)
        return rows

    def _is_checked(self, row: int) -> bool:
        item = self.table.item(row, COL_FILE)
        return item is not None and item.checkState() == Qt.CheckState.Checked

    def _on_select_all_clicked(self):
        # Clicking a partially-checked box selects everything rather than
        # cycling through Qt's tristate order.
        state = Qt.CheckState.Unchecked if self.chk_all.checkState() == Qt.CheckState.Unchecked             else Qt.CheckState.Checked
        self.table.blockSignals(True)
        for i in range(self.table.rowCount()):
            self.table.item(i, COL_FILE).setCheckState(state)
        self.table.blockSignals(False)
        self._sync_selection_ui()

    def _on_item_changed(self, item: QTableWidgetItem):
        if item.column() == COL_FILE:
            self._sync_selection_ui()

    def _sync_selection_ui(self):
        n = self.table.rowCount()
        checked = sum(self._is_checked(i) for i in range(n))
        self.chk_all.blockSignals(True)
        if n and checked == n:
            self.chk_all.setCheckState(Qt.CheckState.Checked)
        elif checked == 0:
            self.chk_all.setCheckState(Qt.CheckState.Unchecked)
        else:
            self.chk_all.setCheckState(Qt.CheckState.PartiallyChecked)
        self.chk_all.blockSignals(False)
        self.chk_all.setText(f"Select all ({checked}/{n} selected)" if n else "Select all")
        if self._scan is None and self._job is None:
            self.btn_start.setEnabled(bool(self._pending_rows()))

    # --- compress ---

    def _flash_ffmpeg_warning(self):
        self._warn_flash_on = not self._warn_flash_on
        bg = "#c0392b" if self._warn_flash_on else "#7b241c"
        self.lbl_ffmpeg_warn.setStyleSheet(
            f"background: {bg}; color: white; font-weight: bold; padding: 8px; border-radius: 4px;")

    def _start_compress(self):
        rows = self._pending_rows()
        if not rows:
            return
        if self.ffmpeg_too_old and QMessageBox.warning(
                self, "ffmpeg Too Old", self.lbl_ffmpeg_warn.text() + "\n\nCompress anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        no_gyro = [i for i in rows if not self.infos[i]["gyro"]]
        if no_gyro:
            names = "\n".join(self.table.item(i, COL_FILE).text() for i in no_gyro[:15])
            more = f"\n…and {len(no_gyro) - 15} more" if len(no_gyro) > 15 else ""
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Warning)
            box.setWindowTitle("Videos Without Gyro Data")
            box.setText(f"{len(no_gyro)} video(s) have no gyro data, so the Data Wizard "
                        f"won't be able to auto-sync them:\n\n{names}{more}")
            btn_all = box.addButton("Compress All", QMessageBox.ButtonRole.AcceptRole)
            btn_skip = box.addButton("Skip Those", QMessageBox.ButtonRole.AcceptRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.exec()
            if box.clickedButton() == btn_skip:
                rows = [i for i in rows if self.infos[i]["gyro"]]
                for i in no_gyro:
                    self._set(i, COL_STATUS, "Skipped (no gyro)")
            elif box.clickedButton() != btn_all:
                return
        if not rows:
            return

        encoder = pick_hevc_encoder(self.ffmpeg_path)
        if not encoder:
            QMessageBox.critical(self, "No HEVC Encoder", "This ffmpeg build has no usable HEVC encoder.")
            return
        self._save_settings()
        max_h = {"1440p": 1440, "1080p": 1080, "720p": 720}.get(self.cmb_res.currentText(), 0)
        jobs = [{"row": i, "src": self.paths[i], "dst": self._dst_for(self.paths[i]), "info": self.infos[i]}
                for i in rows]
        for i in rows:
            self._set(i, COL_STATUS, "Queued")
        self._job_count, self._jobs_done = len(jobs), 0
        self._job = CompressThread(self.ffmpeg_path, encoder, jobs, self.spn_q.value(), max_h,
                                   self.cmb_speed.currentText())
        self._job.row_progress.connect(self._on_row_progress)
        self._job.row_done.connect(self._on_row_done)
        self._job.done.connect(self._on_compress_done)
        self.btn_scan.setEnabled(False)
        self.btn_start.setEnabled(False)
        self.btn_cancel.setEnabled(True)
        self.progress.setValue(0)
        self.lbl_status.setText(f"Compressing {len(jobs)} video(s) with {encoder}…")
        self._job.start()

    def _on_row_progress(self, i: int, pct: int):
        self._set(i, COL_STATUS, f"Encoding… {pct}%")
        self.progress.setValue(int((self._jobs_done + pct / 100) / self._job_count * 100))

    def _on_row_done(self, i: int, status: str, out_size: str, warn: bool):
        self._jobs_done += 1
        bg = None
        if status.startswith("Done"):
            bg = WARN_BG if warn else OK_BG
        elif warn:
            bg = BAD_BG
        self._set(i, COL_STATUS, status, bg)
        if out_size:
            self._set(i, COL_OUT, out_size)
        self.progress.setValue(int(self._jobs_done / max(1, self._job_count) * 100))

    def _on_compress_done(self):
        t, self._job = self._job, None
        if t is not None:
            t.wait()
        for i in range(self.table.rowCount()):
            if self.table.item(i, COL_STATUS).text() == "Queued":
                self._set(i, COL_STATUS, "Ready")
        self.btn_scan.setEnabled(True)
        self.btn_cancel.setEnabled(False)
        self.btn_start.setEnabled(bool(self._pending_rows()))
        self.lbl_status.setText(f"Finished. Output: {self._out_dir()}")

    def _cancel(self):
        if self._scan:
            self._scan.cancel()
        if self._job:
            self._job.cancel()

    # --- misc ---

    def _set(self, row: int, col: int, text: str, bg: QColor | None = None, tip: str = ""):
        item = self.table.item(row, col)
        if item is None:
            item = QTableWidgetItem()
            self.table.setItem(row, col, item)
        item.setText(text)
        if bg is not None:
            item.setBackground(bg)
            item.setForeground(QColor(255, 255, 255))
        else:
            item.setData(Qt.ItemDataRole.BackgroundRole, None)
            item.setData(Qt.ItemDataRole.ForegroundRole, None)
        item.setToolTip(tip or text)

    def _save_settings(self):
        self.settings.setValue("src", self.txt_src.text())
        self.settings.setValue("out", self.txt_out.text())
        self.settings.setValue("sub", self.chk_sub.isChecked())
        self.settings.setValue("mp4_only", self.chk_mp4.isChecked())
        self.settings.setValue("q", self.spn_q.value())
        self.settings.setValue("res", self.cmb_res.currentText())
        self.settings.setValue("speed", self.cmb_speed.currentText())

    def closeEvent(self, event):
        if self._job or self._scan:
            if QMessageBox.question(self, "Stop?", "Compression is still running. Stop and close?") \
                    != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self._cancel()
            for t in (self._job, self._scan):
                if t:
                    t.wait(5000)
        self._save_settings()
        super().closeEvent(event)


def main():
    app = QApplication(sys.argv[:1])
    app.setStyle("Fusion")
    reporter = install_error_handling()  # noqa: F841 — keep alive for the app's lifetime
    w = CompressorWindow(sys.argv[1] if len(sys.argv) > 1 else None)
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
