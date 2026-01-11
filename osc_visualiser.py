#!/usr/bin/env python3
"""
EmotiBit OSC Visualizer with Improved Signal Processing
========================================================

IMPROVEMENTS OVER ORIGINAL:
- Proper high-pass filter (0.05 Hz) instead of median removal for AC-coupling
- Dual display modes: RAW (like oscilloscope) vs NORMALIZED (for Max/MSP)
- Improved bandpass filter (4th order, truly optional)
- Flexible OSC output: can send raw or normalized values
- Signal statistics display (mean, RMS, range)
- Better matching to EmotiBit oscilloscope waveform appearance

OSC IN (defaults):  0.0.0.0:12345
  /EmotiBit/0/PPG:IR, /EmotiBit/0/HR, /EmotiBit/0/ACC:X, etc.

OSC OUT (defaults): 127.0.0.1:8000 to Max/MSP
  /ppg_ir, /hr, /beat, /acc, /gyro, /mag, /temp, etc.
"""

import sys, time, csv, threading, queue, argparse
from collections import deque
from datetime import datetime

import numpy as np
from scipy import signal as sp_signal
from pythonosc import dispatcher, osc_server, udp_client
from PyQt5 import QtWidgets, QtCore, QtGui
from PyQt5.QtCore import Qt, QPointF
from PyQt5.QtGui import QPainter, QColor, QPen, QBrush
from PyQt5.QtWidgets import QWidget
import pyqtgraph as pg

# ========== CONFIGURATION ==========
OSC_HOST = "0.0.0.0"
OSC_PORT = 12345
TX_HOST = "127.0.0.1"
TX_PORT = 8000

# OSC output addresses
ADDR_PPG = "/ppg_ir"
ADDR_HR = "/hr"
ADDR_BEAT = "/beat"
ADDR_ACC = "/acc"
ADDR_GYRO = "/gyro"
ADDR_MAG = "/mag"
ADDR_TEMP = "/temp"
ADDR_THERM = "/therm"
ADDR_HUM = "/humidity"
ADDR_EDA = "/eda"
ADDR_SCR_AMP = "/scr_amp"
ADDR_SCR_RIS = "/scr_ris"
ADDR_SCR_FREQ = "/scr_freq"

RELAY_HZ = 20

# Timing
LOG_DURATION_SEC = 60
DEFAULT_TIME_WINDOW = 5.0
MAX_BUFFER_SEC = 30.0
OSC_WINDOW_SEC = 10.0  # Fixed window for OSC processing (independent from plot)

# Beat detector defaults
REFRACTORY_SEC_DEFAULT = 0.30
THRESH_WIN_SEC_DEFAULT = 5.0
THRESH_SCALE_DEFAULT = 0.25
HYSTERESIS_RATIO_DEFAULT = 0.7
MIN_HR_BPM_DEFAULT = 35.0
MAX_HR_BPM_DEFAULT = 220.0
MIN_PROMINENCE_DEFAULT = 0.15

# Signal processing defaults
SAMPLING_RATE = 25.0  # Hz
HPF_CUTOFF = 0.05  # Hz - for AC coupling (removes very slow drift)
BPF_LOW = 0.5  # Hz - bandpass low cutoff
BPF_HIGH = 8.0  # Hz - bandpass high cutoff
BPF_ORDER = 4  # Higher order = sharper rolloff


# ========== CSV LOGGER ==========
class PPGLogger:
    """Rows keyed to IR timestamps: [iso_time, unix_time, ppg_ir, hr_bpm]."""

    def __init__(self, duration_sec=60):
        self.duration_sec = duration_sec
        self.start_time = None
        self.file = None
        self.writer = None
        self.rows_written = 0
        self.latest = {"IR": None, "HR": None}
        self.path = None

    def _open_file(self):
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        self.path = f"emotibit_ir_hr_{stamp}.csv"
        self.file = open(self.path, "w", newline="", encoding="utf-8")
        self.writer = csv.writer(self.file)
        self.writer.writerow(["iso_time", "unix_time", "ppg_ir", "hr_bpm"])
        self.file.flush()
        print(f"[CSV] Writing to {self.path}")

    def begin(self):
        self.start_time = time.time()
        self._open_file()

    def done(self):
        if self.file:
            try:
                self.file.flush()
                self.file.close()
            except Exception:
                pass
            finally:
                self.file = None
                self.writer = None
            print(f"[CSV] Completed: {self.rows_written} rows in ~{self.duration_sec}s")

    def should_stop(self) -> bool:
        return (
            self.start_time is not None
            and (time.time() - self.start_time) >= self.duration_sec
        )

    def update_latest(self, key, value):
        try:
            self.latest[key] = float(value)
        except Exception:
            self.latest[key] = None

    def write_row_on_ir(self, ir_value: float, t: float):
        if not self.writer or not self.file:
            return
        try:
            iso = datetime.fromtimestamp(t).isoformat()
            hr = self.latest.get("HR", None)
            self.writer.writerow(
                [
                    iso,
                    f"{t:.6f}",
                    float(ir_value) if ir_value is not None else "",
                    hr if hr is not None else "",
                ]
            )
            self.rows_written += 1
            if self.rows_written % 200 == 0:
                self.file.flush()
        except (ValueError, AttributeError):
            pass


class NullLogger:
    def __init__(self, *_, **__):
        self.duration_sec = None
        self.start_time = None
        self.file = None

    def begin(self):
        self.start_time = time.time()

    def done(self):
        pass

    def should_stop(self) -> bool:
        return False

    def update_latest(self, key, value):
        pass

    def write_row_on_ir(self, ir_value: float, t: float):
        pass


# ========== OSC RECEIVER ==========
class OSCReceiver:
    """Enqueues tuples: (channel, [floats], arrival_time)."""

    def __init__(self, host, port, out_queue: queue.Queue, debug_unknown=False):
        self.host = host
        self.port = port
        self.q = out_queue
        self.server = None
        self.thread = None
        self.debug_unknown = debug_unknown
        self.dispatcher = dispatcher.Dispatcher()

        # PPG + HR
        self.dispatcher.map(
            "/EmotiBit/0/PPG:IR", lambda addr, *a: self._handle_ch("IR", addr, *a)
        )
        self.dispatcher.map(
            "/EmotiBit/0/PPG:GRN", lambda addr, *a: self._handle_ch("GRN", addr, *a)
        )
        self.dispatcher.map(
            "/EmotiBit/0/PPG:RED", lambda addr, *a: self._handle_ch("RED", addr, *a)
        )
        self.dispatcher.map(
            "/EmotiBit/0/HR", lambda addr, *a: self._handle_ch("HR", addr, *a)
        )

        # Accelerometer / Gyro / Magnetometer
        self.dispatcher.map(
            "/EmotiBit/0/ACC:X", lambda addr, *a: self._handle_ch("ACCX", addr, *a)
        )
        self.dispatcher.map(
            "/EmotiBit/0/ACC:Y", lambda addr, *a: self._handle_ch("ACCY", addr, *a)
        )
        self.dispatcher.map(
            "/EmotiBit/0/ACC:Z", lambda addr, *a: self._handle_ch("ACCZ", addr, *a)
        )

        self.dispatcher.map(
            "/EmotiBit/0/GYRO:X", lambda addr, *a: self._handle_ch("GYRX", addr, *a)
        )
        self.dispatcher.map(
            "/EmotiBit/0/GYRO:Y", lambda addr, *a: self._handle_ch("GYRY", addr, *a)
        )
        self.dispatcher.map(
            "/EmotiBit/0/GYRO:Z", lambda addr, *a: self._handle_ch("GYRZ", addr, *a)
        )

        self.dispatcher.map(
            "/EmotiBit/0/MAG:X", lambda addr, *a: self._handle_ch("MAGX", addr, *a)
        )
        self.dispatcher.map(
            "/EmotiBit/0/MAG:Y", lambda addr, *a: self._handle_ch("MAGY", addr, *a)
        )
        self.dispatcher.map(
            "/EmotiBit/0/MAG:Z", lambda addr, *a: self._handle_ch("MAGZ", addr, *a)
        )

        # EDA / SCR
        self.dispatcher.map(
            "/EmotiBit/0/EDA", lambda addr, *a: self._handle_ch("EDA", addr, *a)
        )
        self.dispatcher.map(
            "/EmotiBit/0/SCR:AMP", lambda addr, *a: self._handle_ch("SCR_AMP", addr, *a)
        )
        self.dispatcher.map(
            "/EmotiBit/0/SCR:RIS", lambda addr, *a: self._handle_ch("SCR_RIS", addr, *a)
        )
        self.dispatcher.map(
            "/EmotiBit/0/SCR:FREQ",
            lambda addr, *a: self._handle_ch("SCR_FREQ", addr, *a),
        )

        # Environment
        self.dispatcher.map(
            "/EmotiBit/0/HUMIDITY", lambda addr, *a: self._handle_ch("HUM", addr, *a)
        )
        self.dispatcher.map(
            "/EmotiBit/0/THERM", lambda addr, *a: self._handle_ch("THERM", addr, *a)
        )
        self.dispatcher.map(
            "/EmotiBit/0/TEMP1", lambda addr, *a: self._handle_ch("TEMP", addr, *a)
        )

        self.dispatcher.set_default_handler(self._handle_unknown)

    def start(self):
        last_err = None
        requested = self.port
        for p in range(requested, requested + 10):
            try:
                self.server = osc_server.ThreadingOSCUDPServer(
                    (self.host, p), self.dispatcher
                )
                self.port = p
                self.thread = threading.Thread(
                    target=self.server.serve_forever, daemon=True
                )
                self.thread.start()
                print(f"[OSC] Listening on {self.host}:{self.port}")
                return
            except OSError as e:
                last_err = e
                continue
        raise OSError(
            f"Could not bind any port in {requested}-{requested+9}. Last error: {last_err}"
        )

    def shutdown(self):
        try:
            if self.server:
                self.server.shutdown()
                self.server.server_close()
        except Exception:
            pass

    @staticmethod
    def _flatten_to_floats(items):
        out = []

        def rec(x):
            if isinstance(x, (list, tuple)):
                for y in x:
                    rec(y)
            else:
                try:
                    out.append(float(x))
                except Exception:
                    pass

        rec(items)
        return out

    def _handle_ch(self, ch, addr, *args):
        values = self._flatten_to_floats(args)
        if not values:
            return
        self.q.put((ch, values, time.time()))

    def _handle_unknown(self, addr, *args):
        if self.debug_unknown:
            print("[OSC][unknown]", addr, args)


# ========== XY SENSITIVITY PAD WIDGET ==========
class XYSensitivityPad(QWidget):
    """
    Interactive XY pad for controlling beat detection sensitivity.

    X-Axis (horizontal): Detection Sensitivity
      - Left (0): Very Sensitive (low threshold, low prominence)
      - Right (1): Very Insensitive (high threshold, high prominence)

    Y-Axis (vertical): Noise Rejection
      - Top (0): Low Rejection (short refractory, no bandpass)
      - Bottom (1): High Rejection (long refractory, enable bandpass)
    """

    valueChanged = QtCore.pyqtSignal(float, float)  # (x, y) signal

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(200, 200)
        self.setMaximumSize(300, 300)

        # Position (0-1 range)
        self.x_pos = 0.5  # Middle = Normal sensitivity
        self.y_pos = 0.5  # Middle = Balanced noise rejection

        # Visual zones
        self.zones = [
            {
                "rect": (0.0, 0.0, 0.5, 0.5),
                "label": "Sensitive\n& Clean",
                "color": QColor(100, 200, 100, 40),
            },
            {
                "rect": (0.5, 0.0, 0.5, 0.5),
                "label": "Robust\n& Clean",
                "color": QColor(100, 150, 200, 40),
            },
            {
                "rect": (0.0, 0.5, 0.5, 0.5),
                "label": "Sensitive\n& Noisy",
                "color": QColor(200, 200, 100, 40),
            },
            {
                "rect": (0.5, 0.5, 0.5, 0.5),
                "label": "Robust\n& Noisy",
                "color": QColor(200, 150, 100, 40),
            },
        ]

        # Presets (x, y, name)
        self.presets = [
            (0.3, 0.3, "Resting"),
            (0.5, 0.5, "Normal"),
            (0.7, 0.7, "Active"),
            (0.4, 0.8, "Noisy"),
        ]

        self.dragging = False

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        width = self.width()
        height = self.height()

        # Background
        painter.fillRect(0, 0, width, height, QColor(40, 40, 40))

        # Draw zones
        for zone in self.zones:
            x, y, w, h = zone["rect"]
            rect_x = int(x * width)
            rect_y = int(y * height)
            rect_w = int(w * width)
            rect_h = int(h * height)

            painter.fillRect(rect_x, rect_y, rect_w, rect_h, zone["color"])

            # Draw zone label
            painter.setPen(QColor(200, 200, 200, 100))
            painter.drawText(
                rect_x, rect_y, rect_w, rect_h, Qt.AlignCenter, zone["label"]
            )

        # Draw grid
        painter.setPen(QPen(QColor(100, 100, 100), 1))
        painter.drawLine(width // 2, 0, width // 2, height)  # Vertical center
        painter.drawLine(0, height // 2, width, height // 2)  # Horizontal center

        # Draw border
        painter.setPen(QPen(QColor(150, 150, 150), 2))
        painter.drawRect(1, 1, width - 2, height - 2)

        # Draw axis labels
        painter.setPen(QColor(220, 220, 220))
        font = painter.font()
        font.setPointSize(8)
        painter.setFont(font)

        # X-axis label
        painter.drawText(5, height - 5, "Sensitive")
        painter.drawText(width - 70, height - 5, "Insensitive")

        # Y-axis label (rotated text simulation with positioned text)
        painter.drawText(5, 15, "Clean Signal")
        painter.drawText(5, height - 25, "Noisy Signal")

        # Draw preset markers
        for px, py, name in self.presets:
            marker_x = int(px * width)
            marker_y = int(py * height)

            painter.setPen(QPen(QColor(150, 150, 150, 100), 1))
            painter.setBrush(QBrush(QColor(100, 100, 100, 50)))
            painter.drawEllipse(marker_x - 4, marker_y - 4, 8, 8)

            # Draw preset name
            painter.setPen(QColor(180, 180, 180, 80))
            font_small = painter.font()
            font_small.setPointSize(7)
            painter.setFont(font_small)
            painter.drawText(marker_x + 8, marker_y + 4, name)
            painter.setFont(font)

        # Draw current position
        pos_x = int(self.x_pos * width)
        pos_y = int(self.y_pos * height)

        # Outer glow
        painter.setPen(QPen(QColor(255, 100, 100, 100), 3))
        painter.setBrush(Qt.NoBrush)
        painter.drawEllipse(pos_x - 12, pos_y - 12, 24, 24)

        # Inner circle
        painter.setPen(QPen(QColor(255, 255, 255), 2))
        painter.setBrush(QBrush(QColor(255, 100, 100)))
        painter.drawEllipse(pos_x - 8, pos_y - 8, 16, 16)

        # Crosshair
        painter.setPen(QPen(QColor(255, 255, 255, 150), 1))
        painter.drawLine(pos_x - 15, pos_y, pos_x - 10, pos_y)
        painter.drawLine(pos_x + 10, pos_y, pos_x + 15, pos_y)
        painter.drawLine(pos_x, pos_y - 15, pos_x, pos_y - 10)
        painter.drawLine(pos_x, pos_y + 10, pos_x, pos_y + 15)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.dragging = True
            self._updatePosition(event.pos())

    def mouseMoveEvent(self, event):
        if self.dragging:
            self._updatePosition(event.pos())

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.dragging = False

    def _updatePosition(self, pos):
        # Clamp to widget bounds
        x = max(0, min(pos.x(), self.width()))
        y = max(0, min(pos.y(), self.height()))

        # Normalize to 0-1
        self.x_pos = x / self.width()
        self.y_pos = y / self.height()

        self.update()  # Trigger repaint
        self.valueChanged.emit(self.x_pos, self.y_pos)

    def setPosition(self, x, y):
        """Set position programmatically (0-1 range)"""
        self.x_pos = max(0.0, min(1.0, x))
        self.y_pos = max(0.0, min(1.0, y))
        self.update()

    def getPosition(self):
        """Get current position (0-1 range)"""
        return self.x_pos, self.y_pos

    def setPreset(self, preset_name):
        """Jump to a preset position"""
        for px, py, name in self.presets:
            if name == preset_name:
                self.setPosition(px, py)
                self.valueChanged.emit(px, py)
                return True
        return False


# ========== IMPROVED SIGNAL PROCESSOR ==========
class SignalProcessor:
    """
    Improved signal processing that matches oscilloscope behavior better.

    Key improvements:
    - Proper high-pass filter (0.05 Hz) instead of median removal
    - Optional RMS normalization (for Max/MSP control)
    - 4th order bandpass filter (sharper rolloff)
    - Can output raw or processed values
    """

    def __init__(self, fs=SAMPLING_RATE):
        self.fs = fs

        # High-pass filter for AC coupling (0.05 Hz)
        self.hpf_sos = sp_signal.butter(
            2, HPF_CUTOFF, "highpass", fs=self.fs, output="sos"
        )
        self.hpf_zi = sp_signal.sosfilt_zi(self.hpf_sos)

        # Bandpass filter for beat detection (0.5-8 Hz, 4th order)
        self.bpf_sos = sp_signal.butter(
            BPF_ORDER, [BPF_LOW, BPF_HIGH], "bandpass", fs=self.fs, output="sos"
        )
        self.bpf_zi = sp_signal.sosfilt_zi(self.bpf_sos)

    def reset_filters(self):
        """Reset filter states"""
        self.hpf_zi = sp_signal.sosfilt_zi(self.hpf_sos)
        self.bpf_zi = sp_signal.sosfilt_zi(self.bpf_sos)

    def apply_highpass(self, signal_data):
        """
        Apply high-pass filter for AC coupling.
        Better than median removal - preserves waveform shape.
        """
        if not signal_data or len(signal_data) < 10:
            return signal_data

        arr = np.array(signal_data, dtype=float)
        filtered, self.hpf_zi = sp_signal.sosfilt(self.hpf_sos, arr, zi=self.hpf_zi)
        return filtered.tolist()

    def apply_bandpass(self, signal_data):
        """
        Apply bandpass filter (0.5-8 Hz) for beat detection.
        4th order for better frequency selectivity.
        """
        if not signal_data or len(signal_data) < 10:
            return signal_data

        arr = np.array(signal_data, dtype=float)
        filtered, self.bpf_zi = sp_signal.sosfilt(self.bpf_sos, arr, zi=self.bpf_zi)
        return filtered.tolist()

    @staticmethod
    def apply_rms_normalization(signal_data, scale_factor=3.0):
        """
        RMS normalization for consistent amplitude.
        Useful for Max/MSP parameter control.
        """
        if not signal_data:
            return []

        arr = np.array(signal_data, dtype=float)
        rms = np.sqrt(np.mean(np.square(arr))) if len(arr) else 1.0

        if not np.isfinite(rms) or rms == 0:
            rms = 1.0

        return (arr / (rms * scale_factor)).tolist()

    def highpass_block(self, arr):
        """
        Streaming/block highpass: processes a block once and advances filter state.
        """
        arr = np.asarray(arr, dtype=float)
        if arr.size == 0:
            return []
        y, self.hpf_zi = sp_signal.sosfilt(self.hpf_sos, arr, zi=self.hpf_zi)
        return y.tolist()

    def bandpass_block(self, arr):
        """
        Streaming/block bandpass: processes a block once and advances filter state.
        """
        arr = np.asarray(arr, dtype=float)
        if arr.size == 0:
            return []
        y, self.bpf_zi = sp_signal.sosfilt(self.bpf_sos, arr, zi=self.bpf_zi)
        return y.tolist()

    @staticmethod
    def calculate_statistics(signal_data):
        """Calculate signal statistics for display"""
        if not signal_data:
            return {"mean": 0, "rms": 0, "min": 0, "max": 0, "range": 0}

        arr = np.array(signal_data, dtype=float)
        return {
            "mean": float(np.mean(arr)),
            "rms": float(np.sqrt(np.mean(np.square(arr)))),
            "min": float(np.min(arr)),
            "max": float(np.max(arr)),
            "range": float(np.max(arr) - np.min(arr)),
        }


# ========== ENHANCED BEAT DETECTOR ==========
class EnhancedIRBeatDetector:
    """
    Stable beat detector for streaming PPG:
    - Keeps a rolling window of filtered samples on a uniform timebase
    - Uses MAD-based adaptive threshold + prominence
    - Uses scipy.signal.find_peaks with distance constraint (refractory)
    - Emits only NEW peaks after last emitted index
    """

    def __init__(
        self,
        thresh_win_sec=THRESH_WIN_SEC_DEFAULT,
        k=THRESH_SCALE_DEFAULT,
        refractory=REFRACTORY_SEC_DEFAULT,
        min_hr_bpm=MIN_HR_BPM_DEFAULT,
        max_hr_bpm=MAX_HR_BPM_DEFAULT,
        min_prominence=MIN_PROMINENCE_DEFAULT,
        hysteresis_ratio=HYSTERESIS_RATIO_DEFAULT,  # kept for UI compat
        fs=SAMPLING_RATE,
    ):
        self.fs = float(fs)

        self.win_sec = float(thresh_win_sec)
        self.k = float(k)
        self.refractory = float(refractory)
        self.min_hr_bpm = float(min_hr_bpm)
        self.max_hr_bpm = float(max_hr_bpm)
        self.min_prominence = float(min_prominence)
        self.hysteresis_ratio = float(hysteresis_ratio)

        self.maxlen = int(max(1, round(self.win_sec * self.fs)))
        self.samples = deque(maxlen=self.maxlen)   # filtered samples
        self.times = deque(maxlen=self.maxlen)     # synthetic times (seconds)

        self.sample_index = 0
        self.last_peak_index_global = None
        self.last_beat_t = None

        self.beat_times = deque(maxlen=300)
        self.beat_qualities = deque(maxlen=300)

        self.sqi_history = deque(maxlen=100)

        self._min_samples_between = max(1, int(self.refractory * self.fs))

    # ----- parameter setters (used by your UI) -----
    def set_window(self, seconds: float):
        self.win_sec = max(0.5, float(seconds))
        self.maxlen = int(max(1, round(self.win_sec * self.fs)))
        self.samples = deque(self.samples, maxlen=self.maxlen)
        self.times = deque(self.times, maxlen=self.maxlen)

    def set_k(self, k: float):
        self.k = max(0.01, float(k))

    def set_refractory(self, seconds: float):
        self.refractory = max(0.05, float(seconds))
        self._min_samples_between = max(1, int(self.refractory * self.fs))

    def set_hr_bounds(self, min_bpm, max_bpm):
        min_bpm = float(min_bpm)
        max_bpm = float(max_bpm)
        min_bpm = max(10.0, min_bpm)
        max_bpm = min(300.0, max_bpm)
        if max_bpm <= min_bpm:
            max_bpm = min_bpm + 1.0
        self.min_hr_bpm, self.max_hr_bpm = min_bpm, max_bpm

    def set_min_prominence(self, prom: float):
        self.min_prominence = max(0.01, float(prom))

    def set_hysteresis_ratio(self, ratio: float):
        self.hysteresis_ratio = max(0.1, min(0.95, float(ratio)))

    # ----- helpers -----
    @staticmethod
    def _median_mad(arr):
        arr = np.asarray(arr, dtype=float)
        med = np.median(arr)
        mad = np.median(np.abs(arr - med))
        if not np.isfinite(mad) or mad <= 0:
            mad = 1e-6
        return float(med), float(mad)

    def _calculate_sqi(self):
        """
        Simple SQI: compares short smoothing vs residual noise.
        Used as a gating heuristic to skip beat detection in garbage signal.
        """
        if len(self.samples) < int(2.0 * self.fs):
            return 0.0
        vals = np.asarray(self.samples, dtype=float)
        sm = np.convolve(vals, np.ones(5) / 5.0, mode="same")
        noise = vals - sm
        signal_power = np.var(sm)
        noise_power = np.var(noise)
        if noise_power < 1e-9:
            return 1.0
        snr = signal_power / noise_power
        return float(np.clip(snr / (snr + 1.0), 0.0, 1.0))

    def _estimate_quality(self, peak_idx_local, peak_idx_in_peaks, prominences):
        prom = float(prominences[peak_idx_in_peaks]) if prominences is not None else 0.0
        prom_score = min(prom / (self.min_prominence * 5.0), 1.0)

        if self.last_beat_t is None:
            ref_score = 1.0
        else:
            t = self.times[peak_idx_local]
            dt = t - self.last_beat_t
            ref_score = float(np.clip(dt / max(self.refractory, 1e-3), 0.0, 1.0))

        return float(np.clip(0.7 * prom_score + 0.3 * ref_score, 0.0, 1.0))

    # ----- main API -----
    def process_sample(self, y_filtered):
        """
        Feed ONE filtered sample. Timebase is synthetic uniform.
        Returns: (detected: bool, quality: float, sqi: float)
        """
        t = self.sample_index / self.fs
        self.sample_index += 1

        self.samples.append(float(y_filtered))
        self.times.append(float(t))

        if self.sample_index % max(1, int(self.fs / 2.5)) == 0:
            sqi = self._calculate_sqi()
            self.sqi_history.append(sqi)
        else:
            sqi = self.sqi_history[-1] if self.sqi_history else 0.0

        if sqi < 0.30:
            return False, 0.0, sqi

        if len(self.samples) < max(10, int(1.5 * self.fs)):
            return False, 0.0, sqi

        vals = np.asarray(self.samples, dtype=float)

        med, mad = self._median_mad(vals)
        thr = med + self.k * mad

        # distance constraint:
        min_dist_hr = int((60.0 / self.max_hr_bpm) * self.fs * 0.8)
        distance = max(1, self._min_samples_between, min_dist_hr)

        prom = max(1e-6, self.min_prominence * mad)

        peaks, props = sp_signal.find_peaks(
            vals, height=thr, prominence=prom, distance=distance
        )

        if peaks.size == 0:
            return False, 0.0, sqi

        base_global = self.sample_index - len(vals)
        peak_globals = base_global + peaks

        if self.last_peak_index_global is None:
            cand = int(peak_globals[-1])
            cand_local = int(peaks[-1])
            cand_peak_idx = len(peaks) - 1
        else:
            newer = peak_globals[peak_globals > self.last_peak_index_global]
            if newer.size == 0:
                return False, 0.0, sqi
            cand = int(newer[-1])
            cand_peak_idx = int(np.where(peak_globals == cand)[0][-1])
            cand_local = int(peaks[cand_peak_idx])

        peak_t = float(self.times[cand_local])

        # physiologic RR gating
        if self.last_beat_t is not None:
            rr = peak_t - self.last_beat_t
            rr_min = 60.0 / self.max_hr_bpm
            rr_max = 60.0 / self.min_hr_bpm
            if not (rr_min <= rr <= rr_max):
                return False, 0.0, sqi

        prominences = props.get("prominences", None)
        quality = self._estimate_quality(cand_local, cand_peak_idx, prominences)

        if quality < 0.30:
            return False, quality, sqi

        self.last_peak_index_global = cand
        self.last_beat_t = peak_t
        self.beat_times.append(peak_t)
        self.beat_qualities.append(quality)

        return True, quality, sqi

    def local_hr_bpm(self):
        if len(self.beat_times) < 2:
            return None
        rr = np.diff(np.asarray(self.beat_times, dtype=float))
        rr_min = 60.0 / self.max_hr_bpm
        rr_max = 60.0 / self.min_hr_bpm
        rr = rr[(rr >= rr_min) & (rr <= rr_max)]
        if rr.size == 0:
            return None
        return float(60.0 / np.median(rr))

    def rmssd(self):
        if len(self.beat_times) < 4:
            return None
        rr = np.diff(np.asarray(self.beat_times, dtype=float))
        rr_min = 60.0 / self.max_hr_bpm
        rr_max = 60.0 / self.min_hr_bpm
        rr = rr[(rr >= rr_min) & (rr <= rr_max)]
        if rr.size < 3:
            return None
        diff = np.diff(rr)
        return float(np.sqrt(np.mean(diff * diff)) * 1000.0)

    def get_sqi(self):
        return self.sqi_history[-1] if self.sqi_history else 0.0

    def get_avg_beat_quality(self):
        return float(np.mean(self.beat_qualities)) if self.beat_qualities else 0.0


# ========== VISUALIZER GUI ==========
class Visualiser(QtWidgets.QWidget):
    def __init__(
        self,
        data_queue: queue.Queue,
        logger,
        tx_client,
        tx_addrs,
        tx_verbose=False,
        relay_addrs=None,
        relay_hz=RELAY_HZ,
    ):
        super().__init__()
        self.q = data_queue
        self.logger = logger
        self.tx = tx_client
        self.tx_addrs = tx_addrs
        self.tx_verbose = tx_verbose
        self.relay_addrs = relay_addrs or {}
        self.relay_period_ms = int(1000 / max(1, relay_hz))

        self.time_window = float(DEFAULT_TIME_WINDOW)
        self.max_buffer = float(MAX_BUFFER_SEC)

        self.t_ir, self.ir = deque(maxlen=120000), deque(maxlen=120000)
        self.t_hr, self.hr = deque(maxlen=6000), deque(maxlen=6000)

        # Streaming filtered PPG (aligned with t_ir)
        self.ir_hp = deque(maxlen=120000)  # high-pass (AC coupled)
        self.ir_bp = deque(maxlen=120000)  # band-pass (beat detection)

        self.src_label = "IR"
        self.last_t = {"IR": None, "GRN": None, "RED": None, "HR": None}
        self.est_dt = {"IR": 0.01, "GRN": 0.01, "RED": 0.01, "HR": 0.5}

        # Sensor data relay storage
        self.vec_latest = {
            "ACC": [0.0, 0.0, 0.0],
            "GYRO": [0.0, 0.0, 0.0],
            "MAG": [0.0, 0.0, 0.0],
        }
        self.scalar_latest = {
            "TEMP": 0.0,
            "THERM": 0.0,
            "HUM": 0.0,
            "EDA": 0.0,
            "SCR_AMP": 0.0,
            "SCR_RIS": 0.0,
            "SCR_FREQ": 0.0,
        }

        # Signal processor and beat detector
        self.signal_processor = SignalProcessor(fs=SAMPLING_RATE)
        self.beat = EnhancedIRBeatDetector(fs=SAMPLING_RATE)

        self.beat_times_for_plot = deque(maxlen=2000)
        self.beat_qualities_for_plot = deque(maxlen=2000)
        self.show_markers = True

        self.auto_rearm_minutes = 5
        self.auto_rearm_enabled = True

        self.last_ppg_value = 0.0
        self.last_ppg_raw = 0.0  # NEW: store raw value separately
        self.device_hr_latest = (None, 0.0)
        self.local_hr_latest = (None, 0.0)
        self.last_beat_wallclock = None  # time.time() of last detected beat (for watchdog)

        self._build_ui()

        # Timers
        self.pull_timer = QtCore.QTimer()
        self.pull_timer.timeout.connect(self._drain_queue)
        self.pull_timer.start(5)

        self.plot_timer = QtCore.QTimer()
        self.plot_timer.timeout.connect(self._update_plots)
        self.plot_timer.start(33)

        self.tx_ppg_timer = QtCore.QTimer()
        self.tx_ppg_timer.timeout.connect(self._tx_ppg_ir_steady)
        self.tx_ppg_timer.start(10)

        self.tx_hr_timer = QtCore.QTimer()
        self.tx_hr_timer.timeout.connect(self._tx_hr_keepalive)
        self.tx_hr_timer.start(1000)

        self.tx_relay_timer = QtCore.QTimer()
        self.tx_relay_timer.timeout.connect(self._tx_relays)
        self.tx_relay_timer.start(self.relay_period_ms)

        self.watchdog_timer = QtCore.QTimer()
        self.watchdog_timer.timeout.connect(self._watchdog_check)
        self.watchdog_timer.start(10000)

        self.logger.begin()
        self.no_csv = isinstance(self.logger, NullLogger)
        self.stop_timer = QtCore.QTimer()
        self.stop_timer.timeout.connect(self._check_stop_logging)
        self.stop_timer.start(250)

    def _build_ui(self):
        self.setWindowTitle("EmotiBit OSC Visualizer - Improved Signal Processing")
        self.resize(1400, 1050)
        layout = QtWidgets.QVBoxLayout(self)

        # ===== TOP BAR: HR DISPLAY =====
        top_bar = QtWidgets.QHBoxLayout()
        self.hr_label = QtWidgets.QLabel("EmotiBit HR: --.- bpm")
        self.local_hr_label = QtWidgets.QLabel(
            f"Local HR ({self.src_label}): --.- bpm   RMSSD: -- ms"
        )
        for lab in (self.hr_label, self.local_hr_label):
            f = lab.font()
            f.setPointSize(14)
            f.setBold(True)
            lab.setFont(f)
        top_bar.addWidget(self.hr_label)
        top_bar.addSpacing(20)
        top_bar.addWidget(self.local_hr_label)
        top_bar.addStretch(1)

        # SQI display
        sqi_box = QtWidgets.QVBoxLayout()
        sqi_label = QtWidgets.QLabel("SQI")
        sqi_label.setAlignment(QtCore.Qt.AlignCenter)
        self.sqi_value = QtWidgets.QLabel("0.00")
        self.sqi_value.setAlignment(QtCore.Qt.AlignCenter)
        f = self.sqi_value.font()
        f.setPointSize(12)
        f.setBold(True)
        self.sqi_value.setFont(f)
        sqi_box.addWidget(sqi_label)
        sqi_box.addWidget(self.sqi_value)
        top_bar.addLayout(sqi_box)
        top_bar.addSpacing(10)

        # Beat Quality display
        qual_box = QtWidgets.QVBoxLayout()
        qual_label = QtWidgets.QLabel("Beat Q")
        qual_label.setAlignment(QtCore.Qt.AlignCenter)
        self.qual_value = QtWidgets.QLabel("0.00")
        self.qual_value.setAlignment(QtCore.Qt.AlignCenter)
        f = self.qual_value.font()
        f.setPointSize(12)
        f.setBold(True)
        self.qual_value.setFont(f)
        qual_box.addWidget(qual_label)
        qual_box.addWidget(self.qual_value)
        top_bar.addLayout(qual_box)
        layout.addLayout(top_bar)

        # ===== PLOTS =====
        self.plot_hr = pg.PlotWidget(title="Heart Rate (BPM)")
        self.plot_hr.setLabel("bottom", "Time (s, recent)")
        self.plot_hr.setLabel("left", "BPM")
        self.curve_hr = self.plot_hr.plot([], [], pen=pg.mkPen(width=2))
        layout.addWidget(self.plot_hr)

        self.plot_ir = pg.PlotWidget(title=f"PPG: {self.src_label} (beats marked)")
        self.plot_ir.setLabel("bottom", "Time (s, recent)")
        self.plot_ir.setLabel("left", "Amplitude")
        self.curve_ir = self.plot_ir.plot([], [], pen=pg.mkPen(width=2, color="g"))
        self.beat_vlines = []
        layout.addWidget(self.plot_ir)

        # ===== SIGNAL STATISTICS DISPLAY =====
        stats_box = QtWidgets.QHBoxLayout()
        stats_box.addWidget(QtWidgets.QLabel("Signal Stats:"))
        self.stats_label = QtWidgets.QLabel("Mean: --, RMS: --, Range: --")
        f = self.stats_label.font()
        f.setPointSize(10)
        self.stats_label.setFont(f)
        stats_box.addWidget(self.stats_label)
        stats_box.addStretch(1)
        layout.addLayout(stats_box)

        # ===== CONTROLS =====
        controls = QtWidgets.QHBoxLayout()

        # Time window
        controls.addWidget(QtWidgets.QLabel("Time window:"))
        for seconds in (1, 5, 20):
            b = QtWidgets.QPushButton(f"{seconds}s")
            b.clicked.connect(lambda _=False, s=seconds: self._set_window(s))
            controls.addWidget(b)
        controls.addSpacing(16)

        # NEW: Display mode selector
        controls.addWidget(QtWidgets.QLabel("Display Mode:"))
        self.display_mode_combo = QtWidgets.QComboBox()
        self.display_mode_combo.addItems(
            ["RAW (Oscilloscope-like)", "NORMALIZED (Max/MSP)"]
        )
        self.display_mode_combo.setCurrentIndex(0)  # Default: RAW
        self.display_mode_combo.currentIndexChanged.connect(
            self._on_display_mode_change
        )
        controls.addWidget(self.display_mode_combo)
        controls.addSpacing(16)

        # AC-couple checkbox (now uses proper HPF)
        self.ac_check = QtWidgets.QCheckBox("AC-couple (HPF 0.05Hz)")
        self.ac_check.setChecked(True)
        controls.addWidget(self.ac_check)

        # Bandpass filter checkbox
        self.bp_check = QtWidgets.QCheckBox("Bandpass (0.5-8 Hz, 4th order)")
        self.bp_check.setChecked(False)  # Default OFF
        controls.addWidget(self.bp_check)
        controls.addSpacing(16)

        # Beat markers
        self.markers_check = QtWidgets.QCheckBox("Show beat markers")
        self.markers_check.setChecked(True)
        self.markers_check.stateChanged.connect(lambda _: self._toggle_markers())
        controls.addWidget(self.markers_check)
        controls.addSpacing(16)

        # PPG Source selector
        controls.addWidget(QtWidgets.QLabel("PPG Source:"))
        self.src_combo = QtWidgets.QComboBox()
        self.src_combo.addItems(["IR", "GRN", "RED"])
        self.src_combo.setCurrentText(self.src_label)
        self.src_combo.currentTextChanged.connect(self._on_src_change)
        controls.addWidget(self.src_combo)
        controls.addSpacing(20)

        # Reset button
        self.reset_btn = QtWidgets.QPushButton("Reset detector")
        self.reset_btn.clicked.connect(self._reset_detector_full)
        controls.addWidget(self.reset_btn)
        controls.addSpacing(12)

        # Auto re-arm
        self.auto_rearm_check = QtWidgets.QCheckBox("Auto re-arm if no beats")
        self.auto_rearm_check.setChecked(True)
        self.auto_rearm_check.stateChanged.connect(lambda _: self._toggle_auto_rearm())
        controls.addWidget(self.auto_rearm_check)
        self.rearm_minutes_spin = QtWidgets.QSpinBox()
        self.rearm_minutes_spin.setRange(1, 60)
        self.rearm_minutes_spin.setValue(self.auto_rearm_minutes)
        self.rearm_minutes_spin.valueChanged.connect(
            lambda v: setattr(self, "auto_rearm_minutes", int(v))
        )
        controls.addWidget(QtWidgets.QLabel("mins"))
        controls.addWidget(self.rearm_minutes_spin)
        controls.addStretch(1)

        # Status
        self.status = QtWidgets.QLabel("Live (no CSV)")
        controls.addWidget(self.status)
        layout.addLayout(controls)

        # ===== OSC OUTPUT CONTROLS =====
        osc_output_box = QtWidgets.QGroupBox("OSC Output Settings")
        osc_layout = QtWidgets.QHBoxLayout(osc_output_box)
        osc_layout.addWidget(QtWidgets.QLabel("Send to Max/MSP:"))
        self.osc_output_mode = QtWidgets.QComboBox()
        self.osc_output_mode.addItems(["NORMALIZED (±0.3)", "RAW (ADC counts)"])
        self.osc_output_mode.setCurrentIndex(0)  # Default: NORMALIZED for Max/MSP
        osc_layout.addWidget(self.osc_output_mode)

        # Bandpass filter option for OSC output
        self.osc_bandpass_check = QtWidgets.QCheckBox("Apply Bandpass (0.5-8Hz) to OSC")
        self.osc_bandpass_check.setChecked(False)  # Default: OFF (only AC-coupling)
        self.osc_bandpass_check.setToolTip(
            "Apply bandpass filter to OSC output for cleaner signal in Max/MSP"
        )
        osc_layout.addWidget(self.osc_bandpass_check)

        osc_layout.addStretch(1)
        layout.addWidget(osc_output_box)

        # ===== BEAT DETECTION PARAMETERS =====
        det = QtWidgets.QGroupBox("Beat Detection (Enhanced)")
        det_layout = QtWidgets.QGridLayout(det)

        # XY Sensitivity Pad
        xy_container = QtWidgets.QVBoxLayout()
        xy_label = QtWidgets.QLabel("XY Sensitivity Control")
        xy_label.setAlignment(QtCore.Qt.AlignCenter)
        f = xy_label.font()
        f.setBold(True)
        xy_label.setFont(f)
        xy_container.addWidget(xy_label)

        self.xy_pad = XYSensitivityPad()
        self.xy_pad.valueChanged.connect(self._on_xy_pad_change)
        xy_container.addWidget(self.xy_pad)

        # Preset buttons
        preset_layout = QtWidgets.QHBoxLayout()
        for preset_name in ["Resting", "Normal", "Active", "Noisy"]:
            btn = QtWidgets.QPushButton(preset_name)
            btn.clicked.connect(
                lambda checked, name=preset_name: self._apply_preset(name)
            )
            preset_layout.addWidget(btn)
        xy_container.addLayout(preset_layout)

        # Add XY pad to first column (spans multiple rows)
        xy_widget = QtWidgets.QWidget()
        xy_widget.setLayout(xy_container)
        det_layout.addWidget(xy_widget, 0, 0, 8, 2)  # Span 8 rows, 2 columns

        # Spacer
        det_layout.addWidget(QtWidgets.QLabel(""), 0, 2)

        # Parameters on the right side (columns 3-6)
        det_layout.addWidget(QtWidgets.QLabel("Threshold k"), 0, 3)
        self.k_spin = QtWidgets.QDoubleSpinBox()
        self.k_spin.setRange(0.05, 1.00)
        self.k_spin.setSingleStep(0.05)
        self.k_spin.setDecimals(2)
        self.k_spin.setValue(THRESH_SCALE_DEFAULT)
        det_layout.addWidget(self.k_spin, 0, 4)

        det_layout.addWidget(QtWidgets.QLabel("Window (s)"), 1, 3)
        self.win_spin = QtWidgets.QDoubleSpinBox()
        self.win_spin.setRange(1.0, 15.0)
        self.win_spin.setSingleStep(0.5)
        self.win_spin.setDecimals(1)
        self.win_spin.setValue(THRESH_WIN_SEC_DEFAULT)
        det_layout.addWidget(self.win_spin, 1, 4)

        det_layout.addWidget(QtWidgets.QLabel("Refractory (s)"), 2, 3)
        self.ref_spin = QtWidgets.QDoubleSpinBox()
        self.ref_spin.setRange(0.10, 1.00)
        self.ref_spin.setSingleStep(0.05)
        self.ref_spin.setDecimals(2)
        self.ref_spin.setValue(REFRACTORY_SEC_DEFAULT)
        det_layout.addWidget(self.ref_spin, 2, 4)

        det_layout.addWidget(QtWidgets.QLabel("Min prominence"), 3, 3)
        self.prom_spin = QtWidgets.QDoubleSpinBox()
        self.prom_spin.setRange(0.05, 1.00)
        self.prom_spin.setSingleStep(0.05)
        self.prom_spin.setDecimals(2)
        self.prom_spin.setValue(MIN_PROMINENCE_DEFAULT)
        det_layout.addWidget(self.prom_spin, 3, 4)

        det_layout.addWidget(QtWidgets.QLabel("Hysteresis ratio"), 4, 3)
        self.hyst_spin = QtWidgets.QDoubleSpinBox()
        self.hyst_spin.setRange(0.50, 0.95)
        self.hyst_spin.setSingleStep(0.05)
        self.hyst_spin.setDecimals(2)
        self.hyst_spin.setValue(HYSTERESIS_RATIO_DEFAULT)
        det_layout.addWidget(self.hyst_spin, 4, 4)

        det_layout.addWidget(QtWidgets.QLabel("Min HR (bpm)"), 5, 3)
        self.minhr_spin = QtWidgets.QSpinBox()
        self.minhr_spin.setRange(10, 200)
        self.minhr_spin.setValue(int(MIN_HR_BPM_DEFAULT))
        det_layout.addWidget(self.minhr_spin, 5, 4)

        det_layout.addWidget(QtWidgets.QLabel("Max HR (bpm)"), 6, 3)
        self.maxhr_spin = QtWidgets.QSpinBox()
        self.maxhr_spin.setRange(60, 300)
        self.maxhr_spin.setValue(int(MAX_HR_BPM_DEFAULT))
        det_layout.addWidget(self.maxhr_spin, 6, 4)

        self.apply_btn = QtWidgets.QPushButton("Apply All")
        det_layout.addWidget(self.apply_btn, 7, 3, 1, 2)
        layout.addWidget(det)

        # Connect parameter changes
        self.k_spin.valueChanged.connect(lambda v: self.beat.set_k(v))
        self.win_spin.valueChanged.connect(lambda v: self.beat.set_window(v))
        self.ref_spin.valueChanged.connect(lambda v: self.beat.set_refractory(v))
        self.prom_spin.valueChanged.connect(lambda v: self.beat.set_min_prominence(v))
        self.hyst_spin.valueChanged.connect(lambda v: self.beat.set_hysteresis_ratio(v))
        self.minhr_spin.valueChanged.connect(self._apply_hr_bounds)
        self.maxhr_spin.valueChanged.connect(self._apply_hr_bounds)
        self.apply_btn.clicked.connect(self._apply_all_det_params)

    def _on_display_mode_change(self, index):
        """Handle display mode change"""
        mode = self.display_mode_combo.currentText()
        if "RAW" in mode:
            self.plot_ir.setTitle(f"PPG: {self.src_label} - RAW (like oscilloscope)")
        else:
            self.plot_ir.setTitle(f"PPG: {self.src_label} - NORMALIZED (for Max/MSP)")

    def _on_xy_pad_change(self, x, y):
        """
        Handle XY pad position change and map to beat detection parameters.

        X-axis (0-1): Detection Sensitivity
          0 = Very Sensitive (low threshold, low prominence)
          1 = Very Insensitive (high threshold, high prominence)

        Y-axis (0-1): Noise Rejection
          0 = Low Rejection (short refractory, no bandpass)
          1 = High Rejection (long refractory, enable bandpass)
        """
        # Map X (sensitivity) to threshold k and min prominence
        # X=0 (sensitive): k=0.15, prominence=0.10
        # X=1 (insensitive): k=0.40, prominence=0.30
        k_value = 0.15 + (x * 0.25)  # Range: 0.15 to 0.40
        prom_value = 0.10 + (x * 0.20)  # Range: 0.10 to 0.30

        # Map Y (noise rejection) to refractory period
        # Y=0 (low rejection): refractory=0.25s
        # Y=1 (high rejection): refractory=0.60s
        ref_value = 0.25 + (y * 0.35)  # Range: 0.25 to 0.60

        # Map Y to bandpass filter enable/disable
        # Y < 0.5: bandpass OFF
        # Y >= 0.5: bandpass ON
        bandpass_enable = y >= 0.5

        # Update GUI controls (this will trigger the value changed signals)
        self.k_spin.blockSignals(True)
        self.prom_spin.blockSignals(True)
        self.ref_spin.blockSignals(True)
        self.bp_check.blockSignals(True)

        self.k_spin.setValue(k_value)
        self.prom_spin.setValue(prom_value)
        self.ref_spin.setValue(ref_value)
        self.bp_check.setChecked(bandpass_enable)

        self.k_spin.blockSignals(False)
        self.prom_spin.blockSignals(False)
        self.ref_spin.blockSignals(False)
        self.bp_check.blockSignals(False)

        # Apply to beat detector
        self.beat.set_k(k_value)
        self.beat.set_min_prominence(prom_value)
        self.beat.set_refractory(ref_value)

        # Log the change
        print(
            f"[XY PAD] Position: ({x:.2f}, {y:.2f}) -> k={k_value:.2f}, prom={prom_value:.2f}, ref={ref_value:.2f}s, BP={bandpass_enable}"
        )

    def _apply_preset(self, preset_name):
        """Apply a detection preset via XY pad"""
        self.xy_pad.setPreset(preset_name)
        print(f"[PRESET] Applied: {preset_name}")

    def _toggle_auto_rearm(self):
        self.auto_rearm_enabled = self.auto_rearm_check.isChecked()

    def _apply_hr_bounds(self, *_):
        self.beat.set_hr_bounds(self.minhr_spin.value(), self.maxhr_spin.value())

    def _apply_all_det_params(self):
        self.beat.set_k(self.k_spin.value())
        self.beat.set_window(self.win_spin.value())
        self.beat.set_refractory(self.ref_spin.value())
        self.beat.set_min_prominence(self.prom_spin.value())
        self.beat.set_hysteresis_ratio(self.hyst_spin.value())
        self._apply_hr_bounds()

    def _toggle_markers(self):
        self.show_markers = self.markers_check.isChecked()

    def _set_window(self, seconds: int):
        self.time_window = float(seconds)

    def _reset_detector_full(self):
        """Reset beat detector and signal processor"""
        self.beat = EnhancedIRBeatDetector(
            thresh_win_sec=self.win_spin.value(),
            k=self.k_spin.value(),
            refractory=self.ref_spin.value(),
            min_hr_bpm=float(self.minhr_spin.value()),
            max_hr_bpm=float(self.maxhr_spin.value()),
            min_prominence=self.prom_spin.value(),
            hysteresis_ratio=self.hyst_spin.value(),
            fs=SAMPLING_RATE,
        )
        self.signal_processor.reset_filters()
        self._clear_beat_markers_only()
        self.last_beat_wallclock = None
        print("[Reset] Beat detector and signal processor reset.")
        print(
            f"[CONFIG] Threshold k={self.k_spin.value():.2f}, Window={self.win_spin.value():.1f}s, Refractory={self.ref_spin.value():.2f}s"
        )
        print(
            f"[CONFIG] Min prominence={self.prom_spin.value():.2f}, Hysteresis={self.hyst_spin.value():.2f}"
        )
        print(
            f"[CONFIG] HR range: {self.minhr_spin.value()}-{self.maxhr_spin.value()} BPM"
        )
        print(
            f"[CONFIG] AC-couple: {self.ac_check.isChecked()}, Bandpass: {self.bp_check.isChecked()}"
        )

    def _clear_beat_markers_only(self):
        for line in self.beat_vlines:
            try:
                self.plot_ir.removeItem(line)
            except Exception:
                pass
        self.beat_vlines.clear()
        self.beat_times_for_plot.clear()
        self.beat_qualities_for_plot.clear()

    def _on_src_change(self, new_label: str):
        self.src_label = new_label
        self._on_display_mode_change(0)  # Update title
        self.last_ppg_value = 0.0
        self.last_ppg_raw = 0.0
        self.last_beat_wallclock = None

    def _expand_times(self, ch: str, n: int, arrival_t: float):
        """Expand arrival time to individual sample timestamps"""
        if ch not in self.est_dt:
            self.est_dt[ch] = 0.01
            self.last_t[ch] = None

        dt = self.est_dt[ch]
        last = self.last_t[ch]

        if last is not None:
            observed = max(arrival_t - last, 0.0)
            if n > 0 and observed > 0:
                dt_obs = observed / n
                self.est_dt[ch] = dt = 0.9 * dt + 0.1 * dt_obs

        base = (arrival_t - (n - 1) * dt) if last is None else (last + dt)
        times = [base + i * dt for i in range(n)]
        self.last_t[ch] = times[-1]
        return times

    @staticmethod
    def _slice_by_time(t_list, v_list, t_min):
        """Slice data by time window"""
        if not t_list:
            return [], []
        i = 0
        n = len(t_list)
        while i < n and t_list[i] < t_min:
            i += 1
        return list(t_list)[i:], list(v_list)[i:]

    def _make_vline(self, x):
        """Create vertical line for beat marker"""
        try:
            return pg.InfiniteLine(
                pos=x, angle=90, movable=False, pen=pg.mkPen("r", width=1)
            )
        except TypeError:
            line = pg.InfiniteLine(x, 90)
            try:
                line.setMovable(False)
            except Exception:
                pass
            return line

    def _tx_print(self, addr, *vals):
        if self.tx_verbose:
            ts = time.time()

            def fmt(v):
                try:
                    if isinstance(v, (int, float)):
                        return f"{v:.3f}"
                    if isinstance(v, (list, tuple)):
                        return " ".join(fmt(u) for u in v)
                except Exception:
                    pass
                return str(v)

            print(f"[TX {ts:.3f}] {addr} {fmt(vals if len(vals)!=1 else vals[0])}")

    def _tx_send(self, addr, payload):
        if self.tx is None:
            return
        try:
            self.tx.send_message(addr, payload)
            self._tx_print(addr, payload)
        except Exception as e:
            if self.tx_verbose:
                print(f"[TX] error to {addr}: {e}")

    def _tx_ppg_ir_steady(self):
        """Transmit PPG value - either raw or normalized based on OSC output setting"""
        if self.tx is None:
            return
        try:
            # last_ppg_value is already set based on OSC output mode
            self.tx.send_message(self.tx_addrs["ppg"], float(self.last_ppg_value))
            self._tx_print(self.tx_addrs["ppg"], float(self.last_ppg_value))
        except Exception as e:
            if self.tx_verbose:
                print(f"[TX][ppg_ir] error: {e}")

    def _tx_hr(self, bpm):
        if bpm is None:
            return
        try:
            self.tx.send_message(self.tx_addrs["hr"], float(bpm))
            self._tx_print(self.tx_addrs["hr"], float(bpm))
        except Exception as e:
            if self.tx_verbose:
                print(f"[TX][hr] error: {e}")

    def _tx_hr_keepalive(self):
        now = time.time()
        dev_hr, t_dev = self.device_hr_latest
        loc_hr, t_loc = self.local_hr_latest
        bpm = (
            dev_hr
            if (dev_hr is not None and (now - t_dev) < 2.0)
            else (loc_hr if (loc_hr is not None and (now - t_loc) < 5.0) else None)
        )
        self._tx_hr(bpm if bpm is not None else 0.0)

    def _tx_beat(self):
        """Send a short beat pulse: 1 then 0."""
        if self.tx is None:
            return
        try:
            # Send the beat "on" (1)
            self.tx.send_message(self.tx_addrs["beat"], 1)
            self._tx_print(self.tx_addrs["beat"], 1)

            # Schedule a "beat off" (0) after 50 ms
            QtCore.QTimer.singleShot(50, self._tx_beat_zero)
        except Exception as e:
            if self.tx_verbose:
                print(f"[TX][beat] error: {e}")

    def _tx_beat_zero(self):
        """End of beat pulse (send 0)."""
        if self.tx is None:
            return
        try:
            self.tx.send_message(self.tx_addrs["beat"], 0)
            self._tx_print(self.tx_addrs["beat"], 0)
        except Exception as e:
            if self.tx_verbose:
                print(f"[TX][beat_zero] error: {e}")

    def _tx_relays(self):
        """Relay other sensor data to Max/MSP"""
        if not self.tx:
            return
        if "acc" in self.relay_addrs:
            self._tx_send(self.relay_addrs["acc"], self.vec_latest["ACC"])
        if "gyro" in self.relay_addrs:
            self._tx_send(self.relay_addrs["gyro"], self.vec_latest["GYRO"])
        if "mag" in self.relay_addrs:
            self._tx_send(self.relay_addrs["mag"], self.vec_latest["MAG"])
        for key, addr_key in (
            ("TEMP", "temp"),
            ("THERM", "therm"),
            ("HUM", "humidity"),
            ("EDA", "eda"),
            ("SCR_AMP", "scr_amp"),
            ("SCR_RIS", "scr_ris"),
            ("SCR_FREQ", "scr_freq"),
        ):
            if addr_key in self.relay_addrs:
                self._tx_send(
                    self.relay_addrs[addr_key], float(self.scalar_latest[key])
                )

    def _watchdog_check(self):
        """Watchdog to auto-reset if no data or no beats for extended period"""
        if not self.auto_rearm_enabled:
            return

        if self.t_ir:
            last_sample_age = time.time() - self.t_ir[-1]
            if last_sample_age > 120:
                self._reset_detector_full()
                print(f"[Watchdog] IR idle {int(last_sample_age)}s -> reset.")

        # Use wallclock time for watchdog (beat.last_beat_t is synthetic seconds)
        if self.last_beat_wallclock is not None:
            no_beat_for = time.time() - self.last_beat_wallclock
            if no_beat_for > self.auto_rearm_minutes * 60:
                if self.beat.get_sqi() >= 0.4 and self.t_ir:
                    self._reset_detector_full()
                    print(
                        f"[Watchdog] No beat for >={self.auto_rearm_minutes} min with SQI ok -> reset."
                    )

    def _drain_queue(self):
        """Drain OSC data queue and store in buffers"""
        drained = 0
        cutoff = time.time() - self.max_buffer

        while True:
            try:
                ch, values, arrival_t = self.q.get_nowait()
            except queue.Empty:
                break

            drained += 1
            ts = self._expand_times(ch, len(values), arrival_t)

            if ch == self.src_label:
                # --- append RAW samples and timestamps ---
                raw_block = [float(v) for v in values]

                for v, t in zip(raw_block, ts):
                    self.t_ir.append(t)
                    self.ir.append(v)
                    self.logger.update_latest("IR", v)
                    self.logger.write_row_on_ir(v, t)

                # --- streaming HPF (AC coupling) ---
                if self.ac_check.isChecked():
                    hp_block = self.signal_processor.highpass_block(raw_block)
                else:
                    hp_block = raw_block

                # --- streaming BPF (always compute so it is available; detection selects) ---
                bp_block = self.signal_processor.bandpass_block(hp_block)

                for hp, bp in zip(hp_block, bp_block):
                    self.ir_hp.append(hp)
                    self.ir_bp.append(bp)

                # --- trim buffers by time cutoff ---
                while self.t_ir and self.t_ir[0] < cutoff:
                    self.t_ir.popleft()
                    self.ir.popleft()
                    if self.ir_hp:
                        self.ir_hp.popleft()
                    if self.ir_bp:
                        self.ir_bp.popleft()

                # --- Beat Detection on NEW filtered samples only ---
                # Choose detection stream based on BP checkbox:
                use_bp = self.bp_check.isChecked()
                det_stream = self.ir_bp if use_bp else self.ir_hp

                # These last N samples correspond to the batch we just appended
                n_new = len(raw_block)
                start_idx = len(det_stream) - n_new

                for i in range(start_idx, len(det_stream)):
                    y_det = det_stream[i]
                    detected, quality, sqi = self.beat.process_sample(y_det)

                    if detected:
                        # align marker to real arrival time
                        bt = ts[i - start_idx]
                        self.beat_times_for_plot.append(bt)
                        self.beat_qualities_for_plot.append(quality)

                        self.last_beat_wallclock = time.time()  # IMPORTANT: watchdog uses wallclock

                        # Console output for monitoring
                        local_hr = self.beat.local_hr_bpm()
                        hr_str = f"{local_hr:.1f} bpm" if local_hr is not None else "-- bpm"
                        print(f"[BEAT] t={bt:.2f}s | Q={quality:.2f} | SQI={sqi:.2f} | HR={hr_str}", flush=True)

                        # fire OSC beat pulse immediately
                        self._tx_beat()

            elif ch == "HR":
                for v, t in zip(values, ts):
                    self.t_hr.append(t)
                    self.hr.append(v)
                    self.logger.update_latest("HR", v)
                    self.device_hr_latest = (float(v), t)
                    self._tx_hr(float(v))

                while self.t_hr and self.t_hr[0] < cutoff:
                    self.t_hr.popleft()
                    self.hr.popleft()

            elif ch in (
                "ACCX",
                "ACCY",
                "ACCZ",
                "GYRX",
                "GYRY",
                "GYRZ",
                "MAGX",
                "MAGY",
                "MAGZ",
            ):
                group = ch[:3]
                axis = ch[-1]
                idx = {"X": 0, "Y": 1, "Z": 2}[axis]
                if group == "GYR":
                    group = "GYRO"
                self.vec_latest[group][idx] = float(values[-1])

            elif ch in (
                "TEMP",
                "THERM",
                "HUM",
                "EDA",
                "SCR_AMP",
                "SCR_RIS",
                "SCR_FREQ",
            ):
                self.scalar_latest[ch] = float(values[-1])

        if drained:
            self.hr_label.setText(
                f"EmotiBit HR: {self.hr[-1]:.1f} bpm"
                if self.hr
                else "EmotiBit HR: --.- bpm"
            )

            if isinstance(self.logger, NullLogger):
                self.status.setText("Live (no CSV)")
            else:
                if not self.logger.should_stop():
                    left = max(
                        0,
                        int(
                            self.logger.duration_sec
                            - (time.time() - self.logger.start_time)
                        ),
                    )
                    self.status.setText(f"Logging… {left}s left")
                else:
                    self.status.setText("Logging finished (CSV saved)")

    def _update_plots(self):
        """Update plots with processed signal - uses streaming filtered signals"""
        if not self.ir:
            return

        t_now = self.t_ir[-1] if self.t_ir else time.time()

        # Latest streaming samples
        self.last_ppg_raw = float(self.ir[-1])
        last_hp = float(self.ir_hp[-1]) if self.ir_hp else self.last_ppg_raw
        last_bp = float(self.ir_bp[-1]) if self.ir_bp else last_hp

        # ===== OSC Output (uses streaming values) =====
        osc_mode = self.osc_output_mode.currentText()
        if "RAW" in osc_mode:
            self.last_ppg_value = self.last_ppg_raw
        else:
            # normalized: choose HP or BP depending on osc_bandpass_check
            val = last_bp if self.osc_bandpass_check.isChecked() else last_hp

            # normalize using a short recent window from HP/BP stream (not refiltering)
            norm_window_sec = 5.0
            n = int(norm_window_sec * SAMPLING_RATE)
            stream = self.ir_bp if self.osc_bandpass_check.isChecked() else self.ir_hp
            if len(stream) >= 10:
                recent = list(stream)[-n:]
                normed = self.signal_processor.apply_rms_normalization(recent)
                self.last_ppg_value = float(normed[-1])
            else:
                self.last_ppg_value = float(val)

        # ===== STEP 1: Create plot slice =====
        t_min_plot = t_now - self.time_window
        x_ir_plot, y_ir_plot_raw = self._slice_by_time(self.t_ir, self.ir, t_min_plot)
        x_hr, y_hr = self._slice_by_time(self.t_hr, self.hr, t_min_plot)

        # ===== STEP 2: Update SQI and Quality displays =====
        sqi = self.beat.get_sqi()
        avg_qual = self.beat.get_avg_beat_quality()
        self.sqi_value.setText(f"{sqi:.2f}")
        self.qual_value.setText(f"{avg_qual:.2f}")

        self.sqi_value.setStyleSheet(
            "color: green;"
            if sqi > 0.7
            else ("color: orange;" if sqi > 0.5 else "color: red;")
        )
        self.qual_value.setStyleSheet(
            "color: green;"
            if avg_qual > 0.7
            else ("color: orange;" if avg_qual > 0.5 else "color: red;")
        )

        # Update HR display
        local_bpm = self.beat.local_hr_bpm()
        rmssd = self.beat.rmssd()
        txt = (
            f"Local HR ({self.src_label}): {local_bpm:.1f} bpm"
            if local_bpm is not None
            else f"Local HR ({self.src_label}): --.- bpm"
        )
        txt += f"   RMSSD: {rmssd:.0f} ms" if rmssd is not None else "   RMSSD: -- ms"
        self.local_hr_label.setText(txt)

        if local_bpm is not None:
            self.local_hr_latest = (float(local_bpm), time.time())

        # ===== STEP 3: PLOTTING (uses PLOT slice only) =====
        # Process plot slice separately for display
        if not y_ir_plot_raw:
            return  # Nothing to plot

        # Apply display filters to plot slice
        if self.ac_check.isChecked():
            y_plot_processed = self.signal_processor.apply_highpass(y_ir_plot_raw.copy())
        else:
            y_plot_processed = y_ir_plot_raw.copy()

        # Apply bandpass to plot if enabled
        if self.bp_check.isChecked():
            y_plot_processed = self.signal_processor.apply_bandpass(y_plot_processed.copy())

        # Choose display mode (RAW or NORMALIZED)
        display_mode = self.display_mode_combo.currentText()
        if "RAW" in display_mode:
            y_ir_plot = y_plot_processed  # RAW mode
        else:
            y_ir_plot = self.signal_processor.apply_rms_normalization(y_plot_processed.copy())

        # Calculate and display statistics (based on what's shown)
        stats = self.signal_processor.calculate_statistics(y_ir_plot)
        self.stats_label.setText(
            f"Mean: {stats['mean']:.1f}, RMS: {stats['rms']:.1f}, "
            f"Range: {stats['range']:.1f} ({stats['min']:.1f} to {stats['max']:.1f})"
        )

        # Relative time for plotting
        rel = lambda xs: [x - t_min_plot for x in xs]

        # HR plot
        self.curve_hr.setData(rel(x_hr), y_hr)
        self.plot_hr.setXRange(0, self.time_window, padding=0.0)
        if y_hr:
            ymin = max(30, min(y_hr) - 5)
            ymax = min(220, max(y_hr) + 5)
            if ymin < ymax:
                self.plot_hr.setYRange(ymin, ymax, padding=0.0)

        # PPG plot
        self.curve_ir.setData(rel(x_ir_plot), y_ir_plot)
        self.plot_ir.setXRange(0, self.time_window, padding=0.0)

        # Auto-scale Y axis based on data
        if y_ir_plot:
            y_min, y_max = min(y_ir_plot), max(y_ir_plot)
            y_range = y_max - y_min
            if y_range > 0:
                self.plot_ir.setYRange(
                    y_min - 0.1 * y_range, y_max + 0.1 * y_range, padding=0.0
                )

        # Beat markers (use plot time reference)
        for line in self.beat_vlines:
            try:
                self.plot_ir.removeItem(line)
            except Exception:
                pass
        self.beat_vlines.clear()

        if self.show_markers:
            for bt in list(self.beat_times_for_plot):
                x = bt - t_min_plot
                if 0 <= x <= self.time_window:
                    line = self._make_vline(x)
                    self.plot_ir.addItem(line)
                    self.beat_vlines.append(line)

    def _check_stop_logging(self):
        if not isinstance(self.logger, NullLogger) and self.logger.should_stop():
            self.logger.done()
            self.stop_timer.stop()


# ========== MAIN ==========
def main():
    parser = argparse.ArgumentParser(
        description="EmotiBit OSC Visualizer with Improved Signal Processing"
    )
    parser.add_argument("--host", default=OSC_HOST)
    parser.add_argument("--port", type=int, default=OSC_PORT)
    parser.add_argument("--duration", type=int, default=LOG_DURATION_SEC)
    parser.add_argument("--no-csv", action="store_true")
    parser.add_argument("--debug-unknown", action="store_true")
    parser.add_argument("--tx-host", default=TX_HOST)
    parser.add_argument("--tx-port", type=int, default=TX_PORT)
    parser.add_argument("--addr-ppg", default=ADDR_PPG)
    parser.add_argument("--addr-hr", default=ADDR_HR)
    parser.add_argument("--addr-beat", default=ADDR_BEAT)

    # Relay address flags
    parser.add_argument("--addr-acc", default=ADDR_ACC)
    parser.add_argument("--addr-gyro", default=ADDR_GYRO)
    parser.add_argument("--addr-mag", default=ADDR_MAG)
    parser.add_argument("--addr-temp", default=ADDR_TEMP)
    parser.add_argument("--addr-therm", default=ADDR_THERM)
    parser.add_argument("--addr-humidity", default=ADDR_HUM)
    parser.add_argument("--addr-eda", default=ADDR_EDA)
    parser.add_argument("--addr-scr-amp", default=ADDR_SCR_AMP)
    parser.add_argument("--addr-scr-ris", default=ADDR_SCR_RIS)
    parser.add_argument("--addr-scr-freq", default=ADDR_SCR_FREQ)
    parser.add_argument("--relay-hz", type=int, default=RELAY_HZ)

    parser.add_argument("--ppg-source", choices=["IR", "GRN", "RED"], default="IR")
    parser.add_argument("--tx-verbose", action="store_true")
    args = parser.parse_args()

    data_q = queue.Queue()
    osc_rx = OSCReceiver(args.host, args.port, data_q, debug_unknown=args.debug_unknown)

    try:
        osc_rx.start()
    except OSError as e:
        print("\n[ERROR] Could not open a listening port near your request.")
        print("Close other apps using OSC, or run with --port 12346 (etc).")
        print(e)
        return

    if osc_rx.port != args.port:
        print(f"[INFO] Port {args.port} was busy; using {osc_rx.port}.")
        print("=> Point EmotiBit/Bridge to this port.")

    app = QtWidgets.QApplication(sys.argv)
    logger = NullLogger() if args.no_csv else PPGLogger(duration_sec=args.duration)

    try:
        tx_client = udp_client.SimpleUDPClient(args.tx_host, args.tx_port)
        tx_addrs = {"ppg": args.addr_ppg, "hr": args.addr_hr, "beat": args.addr_beat}
        relay_addrs = {
            "acc": args.addr_acc,
            "gyro": args.addr_gyro,
            "mag": args.addr_mag,
            "temp": args.addr_temp,
            "therm": args.addr_therm,
            "humidity": args.addr_humidity,
            "eda": args.addr_eda,
            "scr_amp": args.addr_scr_amp,
            "scr_ris": args.addr_scr_ris,
            "scr_freq": args.addr_scr_freq,
        }
        print(
            f"[TX] Target {args.tx_host}:{args.tx_port} | {tx_addrs} + relays {relay_addrs}"
        )
    except Exception as e:
        print(f"[TX] Failed to init OSC client: {e}")
        tx_client = None
        tx_addrs = {"ppg": ADDR_PPG, "hr": ADDR_HR, "beat": ADDR_BEAT}
        relay_addrs = {}

    win = Visualiser(
        data_q,
        logger,
        tx_client,
        tx_addrs,
        tx_verbose=args.tx_verbose,
        relay_addrs=relay_addrs,
        relay_hz=args.relay_hz,
    )
    win.src_label = args.ppg_source
    win._on_display_mode_change(0)  # Set initial title

    win.setWindowTitle(
        win.windowTitle()
        + f"  |  OSC IN {args.host}:{osc_rx.port}  ->  OUT {args.tx_host}:{args.tx_port}"
    )
    win.show()

    timer = QtCore.QTimer()
    timer.start(200)
    timer.timeout.connect(lambda: None)

    try:
        sys.exit(app.exec_())
    finally:
        osc_rx.shutdown()
        if not args.no_csv and getattr(logger, "file", None):
            logger.done()


if __name__ == "__main__":
    main()
