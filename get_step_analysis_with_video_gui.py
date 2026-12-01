import sys

# Force MTA threading model on Windows COM to prevent Bleak callback issues with OpenCV/GUI threads
if sys.platform == 'win32':
    sys.coinit_flags = 0
    try:
        from bleak.backends.winrt.util import allow_sta
        allow_sta()
    except ImportError:
        pass

import asyncio
import csv
import os
import queue
import shutil
import subprocess
import threading
import time
from datetime import datetime
import tkinter as tk
from tkinter import filedialog, messagebox

import cv2
from PIL import Image, ImageTk
import pymongo
from bleak import BleakScanner

if sys.platform == 'win32':
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    if hasattr(sys.stderr, 'reconfigure'):
        sys.stderr.reconfigure(encoding='utf-8')
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from orphe_core import Orphe


# =============================================================================
# ค่าคงที่และโครงสร้างข้อมูล (เข้ากันได้กับ get_step_analysis_with_video.py)
# =============================================================================
DEVICE_ADDRESSES = [
    "F4:1B:9B:AF:20:5D",
    "D0:A3:43:7D:01:BD",
]

GAIT_HEADERS = [
    "Timestamp", "Step_Count", "Device_Side", "Device_Address",
    "Speed_m/s", "Step_Length_L_cm", "Step_Length_R_cm",
    "Stride_Length_cm", "Stride_Time_s",
    "Stance_Duration_s", "Swing_Duration_s",
    "Cadence_steps/s",
    "Strike_Angle_L_deg", "Strike_Angle_R_deg",
    "Landing_Impact_m/s²", "Pronation_deg",
    "Propulsion", "Absorption", "Consistency", "Symmetry",
    "Gait_Type", "Direction",
    "Quat_W", "Quat_X", "Quat_Y", "Quat_Z",
    "X_Distance", "Y_Distance", "Z_Distance",
    "Phase", "Period", "Event",
]

SENSOR_HEADERS = [
    "Timestamp", "Device_Side", "Device_Address",
    "Sensor_Timestamp_ms", "Serial_Number", "Packet_Number",
    "Sensor_Type",
    "W", "X", "Y", "Z",
]

PALETTE = {
    "window_bg": "#FFFFFF",
    "panel_bg": "#E5E7EB",
    "card_inner": "#F8FAFC",
    "border": "#CBD5E1",
    "text_primary": "#111827",
    "text_muted": "#4B5563",
    "btn_white_bg": "#FFFFFF",
    "btn_white_hover": "#F1F5F9",
    "btn_primary_bg": "#2563EB",
    "btn_primary_hover": "#1D4ED8",
    "btn_start_bg": "#16A34A",
    "btn_start_hover": "#15803D",
    "btn_stop_bg": "#DC2626",
    "btn_stop_hover": "#B91C1C",
    "btn_neutral_bg": "#D1D5DB",
    "btn_neutral_hover": "#9CA3AF",
    "btn_disabled_bg": "#E2E8F0",
    "btn_disabled_fg": "#94A3B8",
    "dot_disconnected": "#111827",
    "dot_searching": "#F59E0B",
    "dot_connected": "#22C55E",
    "dot_error": "#EF4444",
    "video_bg": "#D1D5DB",
}

STATUS_STYLES = {
    "idle": ("#F1F5F9", "#374151", "#CBD5E1"),
    "searching": ("#FEF3C7", "#92400E", "#F59E0B"),
    "connecting": ("#DBEAFE", "#1E40AF", "#3B82F6"),
    "success": ("#DCFCE7", "#166534", "#22C55E"),
    "partial": ("#FEF3C7", "#92400E", "#F59E0B"),
    "error": ("#FEE2E2", "#991B1B", "#EF4444"),
}


def ui_font(size, bold=False, mono=False):
    """Return a cross-platform font tuple with Thai script support."""
    if mono:
        if sys.platform == 'win32':
            family = "Consolas"
        elif sys.platform == 'darwin':
            family = "Menlo"
        else:
            family = "DejaVu Sans Mono"
    else:
        if sys.platform == 'win32':
            family = "Leelawadee UI"
        elif sys.platform == 'darwin':
            family = "Thonburi"
        else:
            family = "DejaVu Sans"
    return (family, size, "bold") if bold else (family, size)


def format_duration(seconds):
    """Format elapsed seconds as HH:MM:SS.d."""
    seconds = max(0.0, float(seconds))
    total_tenths = int(seconds * 10)
    tenths = total_tenths % 10
    total_secs = total_tenths // 10
    hrs = total_secs // 3600
    mins = (total_secs % 3600) // 60
    secs = total_secs % 60
    return f"{hrs:02d}:{mins:02d}:{secs:02d}.{tenths}"


def sanitize_base_name(raw_name):
    """Strip common extensions and invalid path characters from a base file name."""
    name = os.path.basename((raw_name or "").strip())
    for ext in (".mp4", ".csv", ".MP4", ".CSV"):
        if name.endswith(ext):
            name = name[:-len(ext)]
    for suffix in ("_gait", "_sensor"):
        if name.endswith(suffix) and len(name) > len(suffix):
            name = name[:-len(suffix)]
    invalid = '<>:"/\\|?*'
    cleaned = "".join("_" if ch in invalid else ch for ch in name).strip(" .")
    return cleaned or f"recording_{datetime.now().strftime('%Y%m%d_%H%M%S')}"


def derive_output_paths(directory, base_name):
    """Compute output file paths for gait CSV, sensor CSV, and MP4 video."""
    folder = directory if directory and os.path.isdir(directory) else os.getcwd()
    clean_base = sanitize_base_name(base_name)
    return {
        "base": clean_base,
        "dir": folder,
        "gait_csv": os.path.join(folder, f"{clean_base}_gait.csv"),
        "sensor_csv": os.path.join(folder, f"{clean_base}_sensor.csv"),
        "video_mp4": os.path.join(folder, f"{clean_base}.mp4"),
    }


def ensure_unique_paths(directory, base_name):
    """Ensure output file paths do not collide with existing recorded files."""
    paths = derive_output_paths(directory, base_name)
    keys = ("video_mp4", "gait_csv", "sensor_csv")
    if not any(os.path.exists(paths[k]) for k in keys):
        return paths

    clean_base = paths["base"]
    if clean_base.startswith("recording_"):
        fresh = f"recording_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        candidate = derive_output_paths(paths["dir"], fresh)
        if not any(os.path.exists(candidate[k]) for k in keys):
            return candidate

    counter = 2
    while True:
        candidate = derive_output_paths(paths["dir"], f"{clean_base}_{counter}")
        if not any(os.path.exists(candidate[k]) for k in keys):
            return candidate
        counter += 1


def open_folder_in_file_manager(folder_path):
    """Open the given folder in the OS native file explorer."""
    target = folder_path if folder_path and os.path.isdir(folder_path) else os.getcwd()
    if sys.platform == 'win32':
        os.startfile(target)
    elif sys.platform == 'darwin':
        subprocess.Popen(["open", target])
    else:
        subprocess.Popen(["xdg-open", target])


# =============================================================================
# FlatButton — ปุ่มสีที่แสดงผลเหมือนกันทั้ง Windows และ macOS
# =============================================================================
class FlatButton(tk.Frame):
    """Cross-platform flat button built from Frame + Label so colors render on macOS Aqua."""

    def __init__(
        self,
        parent,
        text,
        command=None,
        bg="#FFFFFF",
        fg="#111827",
        hover_bg=None,
        border_color=None,
        font=None,
        pady=8,
        padx=10,
        state=tk.NORMAL,
    ):
        super().__init__(
            parent,
            bg=border_color or bg,
            highlightthickness=0,
            bd=0,
            cursor="hand2" if state == tk.NORMAL else "arrow",
        )
        self._command = command
        self._bg = bg
        self._fg = fg
        self._hover_bg = hover_bg or bg
        self._border_color = border_color
        self._state = state
        self._hovered = False

        inner_pad = 1 if border_color else 0
        self._label = tk.Label(
            self,
            text=text,
            bg=bg,
            fg=fg,
            font=font or ui_font(10, bold=True),
            padx=padx,
            pady=pady,
            anchor="center",
        )
        self._label.pack(fill=tk.BOTH, expand=True, padx=inner_pad, pady=inner_pad)

        for widget in (self, self._label):
            widget.bind("<Enter>", self._on_enter)
            widget.bind("<Leave>", self._on_leave)
            widget.bind("<ButtonRelease-1>", self._on_click)

        self._refresh_colors()

    def _on_enter(self, _event):
        if self._state == tk.NORMAL:
            self._hovered = True
            self._refresh_colors()

    def _on_leave(self, _event):
        self._hovered = False
        self._refresh_colors()

    def _on_click(self, event):
        if self._state != tk.NORMAL or not self._command:
            return
        w, h = self.winfo_width(), self.winfo_height()
        rx = event.x_root - self.winfo_rootx()
        ry = event.y_root - self.winfo_rooty()
        if 0 <= rx <= w and 0 <= ry <= h:
            self._command()

    def _refresh_colors(self):
        if self._state == tk.DISABLED:
            bg = PALETTE["btn_disabled_bg"]
            fg = PALETTE["btn_disabled_fg"]
            border = self._border_color or bg
            cursor = "arrow"
        else:
            bg = self._hover_bg if self._hovered else self._bg
            fg = self._fg
            border = self._border_color or bg
            cursor = "hand2"

        super().configure(bg=border, cursor=cursor)
        self._label.configure(bg=bg, fg=fg, cursor=cursor)

    def configure(self, **kwargs):
        if "text" in kwargs:
            self._label.configure(text=kwargs.pop("text"))
        if "command" in kwargs:
            self._command = kwargs.pop("command")
        if "bg" in kwargs:
            self._bg = kwargs.pop("bg")
        if "fg" in kwargs:
            self._fg = kwargs.pop("fg")
        if "hover_bg" in kwargs:
            self._hover_bg = kwargs.pop("hover_bg")
        if "border_color" in kwargs:
            self._border_color = kwargs.pop("border_color")
        if "font" in kwargs:
            self._label.configure(font=kwargs.pop("font"))
        if "state" in kwargs:
            self._state = kwargs.pop("state")
            if self._state == tk.DISABLED:
                self._hovered = False
        if kwargs:
            super().configure(**kwargs)
        self._refresh_colors()

    config = configure

    def cget(self, key):
        if key == "text":
            return self._label.cget("text")
        if key == "state":
            return self._state
        return super().cget(key)


# =============================================================================
# OrpheCore Wrapper (รูปแบบการคำนวณเดียวกับ get_step_analysis_with_video.py)
# =============================================================================
class OrpheCore:
    def __init__(self, address, side=None):
        self.address = address
        self.side = side
        self.orphe = Orphe()
        self.gait_callback = None
        self.sensor_callback = None
        self.steps = {}
        self.emitted_steps = set()

    async def connect(self):
        addr = None if not self.address else self.address
        success = await self.orphe.connect(addr)
        if success:
            await self.orphe.read_device_information()
        return success

    def set_on_disconnect(self, cb):
        self.orphe.set_on_disconnect_callback(cb)

    def register_gait_callback(self, cb):
        self.gait_callback = cb
        self.orphe.set_got_gait_callback(self._add_gait)
        self.orphe.set_got_stride_callback(self._add_stride)
        self.orphe.set_got_pronation_callback(self._add_pronation)
        self.orphe.set_got_quat_distance_callback(self._add_quat_distance)

    def register_sensor_callback(self, cb):
        self.sensor_callback = cb
        self.orphe.set_got_converted_gyro_callback(self._on_gyro)
        self.orphe.set_got_quat_callback(self._on_quat)
        self.orphe.set_got_converted_acc_callback(self._on_acc)

    def _add_gait(self, gait):
        sc = gait.step_count
        self.steps.setdefault(sc, {})['gait'] = gait
        self._check_complete(sc)

    def _add_stride(self, stride):
        sc = stride.step_count
        self.steps.setdefault(sc, {})['stride'] = stride
        self._check_complete(sc)

    def _add_pronation(self, pronation):
        sc = pronation.step_count
        self.steps.setdefault(sc, {})['pronation'] = pronation
        self._check_complete(sc)

    def _add_quat_distance(self, qd):
        sc = qd.step_count
        self.steps.setdefault(sc, {})['quat_distance'] = qd
        self._check_complete(sc)

    def _check_complete(self, sc):
        step = self.steps[sc]
        if sc not in self.emitted_steps and all(k in step for k in ('gait', 'stride', 'pronation')):
            data = self._assemble(step['gait'], step['stride'], step['pronation'], step.get('quat_distance'))
            if self.gait_callback:
                self.gait_callback(data)
            self.emitted_steps.add(sc)
            self.steps = {k: v for k, v in self.steps.items() if k > sc}
            self.emitted_steps = {k for k in self.emitted_steps if k >= sc - 50}

    def _assemble(self, gait, stride, pronation, qd=None):
        side_name = self.get_side()
        is_left = side_name.lower() == "left"

        stride_len = stride.y[0] * 100
        step_len = stride_len / 2
        strike_angle = stride.foot_angle[0]
        stance_dur = gait.standing_phase_duration[0]
        swing_dur = gait.swing_phase_duration[0]
        stride_time = stance_dur + swing_dur
        speed = (stride_len / 100) / stride_time if stride_time > 0 else 0
        impact = pronation.landing_impact[0] * 9.80665
        pronation_x = pronation.x[0]
        cadence = 1.0 / stride_time if stride_time > 0 else 0
        propulsion = max(20, min(100, round((speed * 30 + cadence * 20) / 20) * 20))
        absorption = max(20, min(100, round((120 - impact * 1.5) / 20) * 20))

        has_qd = qd is not None
        phase_names = ["None", "Stance", "Swing"]
        period_names = [
            "None", "LoadingResponse", "MidStance", "TerminalStance",
            "InitialSwing", "MidSwing", "TerminalSwing",
        ]
        event_names = [
            "None", "InitialContact", "FootFlat", "HeelRise",
            "ToeOff", "FeetAdjacent", "TibiaVertical",
        ]

        return {
            'step_count': gait.step_count,
            'side': side_name,
            'device_address': self.address or "Unknown",
            'speed': round(speed, 3),
            'step_length_l': round(step_len if is_left else 0, 1),
            'step_length_r': round(step_len if not is_left else 0, 1),
            'stride_length_cm': round(stride_len, 1),
            'stride_time_s': round(stride_time, 3),
            'stance_duration_s': round(stance_dur, 3),
            'swing_duration_s': round(swing_dur, 3),
            'cadence_steps_per_s': round(cadence, 2),
            'strike_angle_l': round(strike_angle if is_left else 0, 1),
            'strike_angle_r': round(strike_angle if not is_left else 0, 1),
            'landing_impact_ms2': round(impact, 2),
            'pronation_deg': round(pronation_x, 1),
            'propulsion': propulsion,
            'absorption': absorption,
            'consistency': 80,
            'symmetry': 100,
            'gait_type': gait.gait_type,
            'direction': gait.direction,
            'has_quat_distance': has_qd,
            'quat_w': round(qd.w[0], 4) if has_qd else None,
            'quat_x': round(qd.x[0], 4) if has_qd else None,
            'quat_y': round(qd.y[0], 4) if has_qd else None,
            'quat_z': round(qd.z[0], 4) if has_qd else None,
            'x_distance': round(qd.x_distance[0], 4) if has_qd else None,
            'y_distance': round(qd.y_distance[0], 4) if has_qd else None,
            'z_distance': round(qd.z_distance[0], 4) if has_qd else None,
            'phase': (phase_names[qd.phase] if qd.phase < len(phase_names) else str(qd.phase)) if has_qd else "",
            'period': (period_names[qd.period] if qd.period < len(period_names) else str(qd.period)) if has_qd else "",
            'event': (event_names[qd.event] if qd.event < len(event_names) else str(qd.event)) if has_qd else "",
        }

    def get_side(self):
        if self.orphe.device_information is not None:
            return "Left" if self.orphe.device_information.lr == 0 else "Right"
        return self.side or "Unknown"

    def get_battery_label(self):
        if self.orphe.device_information is None:
            return "-"
        return {0: "LOW", 1: "MID", 2: "HIGH"}.get(self.orphe.device_information.battery, "-")

    def _on_gyro(self, gyro):
        if self.sensor_callback:
            self.sensor_callback('gyro', {
                'device_side': self.get_side(),
                'device_address': self.address or "Unknown",
                'x': round(gyro.x, 4), 'y': round(gyro.y, 4), 'z': round(gyro.z, 4),
                'timestamp': gyro.timestamp,
                'serial_number': gyro.serial_number,
                'packet_number': gyro.packet_number,
            })

    def _on_quat(self, quat):
        if self.sensor_callback:
            self.sensor_callback('quat', {
                'device_side': self.get_side(),
                'device_address': self.address or "Unknown",
                'w': round(quat.w, 4), 'x': round(quat.x, 4),
                'y': round(quat.y, 4), 'z': round(quat.z, 4),
                'timestamp': quat.timestamp,
                'serial_number': quat.serial_number,
                'packet_number': quat.packet_number,
            })

    def _on_acc(self, acc):
        if self.sensor_callback:
            self.sensor_callback('acc', {
                'device_side': self.get_side(),
                'device_address': self.address or "Unknown",
                'x': round(acc.x, 4), 'y': round(acc.y, 4), 'z': round(acc.z, 4),
                'timestamp': acc.timestamp,
                'serial_number': acc.serial_number,
                'packet_number': acc.packet_number,
            })

    async def start_streaming(self):
        self.steps.clear()
        self.emitted_steps.clear()
        await self.orphe.start_step_analysis_notification()
        await self.orphe.start_sensor_values_notification()

    async def stop_streaming(self):
        for fn in (self.orphe.stop_step_analysis_notification,
                   self.orphe.stop_sensor_values_notification):
            try:
                await fn()
            except Exception:
                pass

    def is_connected(self):
        return self.orphe.is_connected()

    async def disconnect(self):
        await self.orphe.disconnect()


# =============================================================================
# MongoWriter — บันทึก Time Series แบบ Queue แยก Thread
# =============================================================================
class MongoWriter:
    def __init__(self, uri="mongodb://localhost:27017/", db_name="orphe_gait_db",
                 gait_coll="gait_analysis", sensor_coll="sensor_raw"):
        self.uri = uri
        self.db_name = db_name
        self.gait_coll = gait_coll
        self.sensor_coll = sensor_coll
        self.queue = queue.Queue()
        self.running = False
        self.thread = None
        self.client = None
        self.db = None
        self.enabled = False

    def connect(self):
        try:
            self.client = pymongo.MongoClient(self.uri, serverSelectionTimeoutMS=1500)
            self.client.server_info()
            self.db = self.client[self.db_name]
            existing = self.db.list_collection_names()
            for coll in (self.gait_coll, self.sensor_coll):
                if coll not in existing:
                    self.db.create_collection(coll, timeseries={
                        "timeField": "timestamp",
                        "metaField": "metadata",
                        "granularity": "seconds",
                    })
            self.enabled = True
            return True, "พร้อมใช้งาน"
        except Exception:
            self.enabled = False
            return False, "ออฟไลน์"

    def start(self):
        if not self.enabled or self.running:
            return
        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        bg, bs, sz, last = [], [], 100, datetime.now()
        while self.running or not self.queue.empty():
            try:
                coll, doc = self.queue.get(timeout=0.1)
                (bg if coll == self.gait_coll else bs).append(doc)
                self.queue.task_done()
            except queue.Empty:
                pass

            elapsed = (datetime.now() - last).total_seconds()
            for batch, coll in ((bg, self.gait_coll), (bs, self.sensor_coll)):
                if batch and (len(batch) >= sz or elapsed >= 0.5):
                    try:
                        self.db[coll].insert_many(batch)
                    except Exception as e:
                        print(f"MongoDB write error ({coll}): {e}")
                    batch.clear()
            if elapsed >= 0.5:
                last = datetime.now()

        for batch, coll in ((bg, self.gait_coll), (bs, self.sensor_coll)):
            if batch:
                try:
                    self.db[coll].insert_many(batch)
                except Exception as e:
                    print(f"MongoDB final write error ({coll}): {e}")

    def write_gait(self, doc):
        if self.enabled and self.running:
            self.queue.put((self.gait_coll, doc))

    def write_sensor(self, doc):
        if self.enabled and self.running:
            self.queue.put((self.sensor_coll, doc))

    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join(timeout=3)
            self.thread = None
        if self.client:
            try:
                self.client.close()
            except Exception:
                pass
            self.client = None
        self.enabled = False


# =============================================================================
# DataSessionRecorder — จัดการไฟล์ CSV (เปิดค้างไว้ในเซสชัน) + MongoDB
# =============================================================================
class DataSessionRecorder:
    """Thread-safe buffered CSV + MongoDB session recorder."""

    def __init__(self, gait_csv_path, sensor_csv_path, mongo_writer=None):
        self.gait_csv_path = gait_csv_path
        self.sensor_csv_path = sensor_csv_path
        self.mongo_writer = mongo_writer
        self._lock = threading.Lock()
        self._active = False
        self._gait_file = None
        self._sensor_file = None
        self._gait_writer = None
        self._sensor_writer = None
        self._sensor_flush_counter = 0
        self.step_count = 0
        self.sensor_counts = {'gyro': 0, 'quat': 0, 'acc': 0}
        self._last_mongo_write_time = {}

    def start(self):
        with self._lock:
            self._gait_file = open(self.gait_csv_path, mode='w', newline='', encoding='utf-8')
            self._sensor_file = open(self.sensor_csv_path, mode='w', newline='', encoding='utf-8')
            self._gait_writer = csv.writer(self._gait_file)
            self._sensor_writer = csv.writer(self._sensor_file)
            self._gait_writer.writerow(GAIT_HEADERS)
            self._sensor_writer.writerow(SENSOR_HEADERS)
            self._gait_file.flush()
            self._sensor_file.flush()
            self._sensor_flush_counter = 0
            self.step_count = 0
            self.sensor_counts = {'gyro': 0, 'quat': 0, 'acc': 0}
            self._last_mongo_write_time.clear()
            self._active = True

    def handle_gait(self, data):
        now_dt = datetime.now()
        row = [
            now_dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            data['step_count'], data['side'], data['device_address'],
            data['speed'], data['step_length_l'], data['step_length_r'],
            data['stride_length_cm'], data['stride_time_s'],
            data['stance_duration_s'], data['swing_duration_s'],
            data['cadence_steps_per_s'],
            data['strike_angle_l'], data['strike_angle_r'],
            data['landing_impact_ms2'], data['pronation_deg'],
            data['propulsion'], data['absorption'], data['consistency'], data['symmetry'],
            data['gait_type'], data['direction'],
            data['quat_w'], data['quat_x'], data['quat_y'], data['quat_z'],
            data['x_distance'], data['y_distance'], data['z_distance'],
            data['phase'], data['period'], data['event'],
        ]
        with self._lock:
            if not self._active or self._gait_writer is None:
                return
            self._gait_writer.writerow(row)
            self._gait_file.flush()
            self.step_count += 1

        if self.mongo_writer and self.mongo_writer.enabled:
            self.mongo_writer.write_gait({
                "timestamp": now_dt,
                "metadata": {"device_address": data['device_address'], "side": data['side']},
                **{k: data[k] for k in (
                    'step_count', 'speed', 'step_length_l', 'step_length_r',
                    'stride_length_cm', 'stride_time_s', 'stance_duration_s', 'swing_duration_s',
                    'cadence_steps_per_s', 'strike_angle_l', 'strike_angle_r',
                    'landing_impact_ms2', 'pronation_deg', 'propulsion', 'absorption',
                    'consistency', 'symmetry', 'gait_type', 'direction', 'has_quat_distance',
                    'quat_w', 'quat_x', 'quat_y', 'quat_z',
                    'x_distance', 'y_distance', 'z_distance', 'phase', 'period', 'event',
                )},
            })

    def handle_sensor(self, sensor_type, data):
        now_dt = datetime.now()
        w_val = data.get('w', '')
        row = [
            now_dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
            data['device_side'], data['device_address'],
            data['timestamp'], data['serial_number'], data['packet_number'],
            sensor_type.upper(), w_val, data['x'], data['y'], data['z'],
        ]
        with self._lock:
            if not self._active or self._sensor_writer is None:
                return
            self._sensor_writer.writerow(row)
            self.sensor_counts[sensor_type] = self.sensor_counts.get(sensor_type, 0) + 1
            self._sensor_flush_counter += 1
            if self._sensor_flush_counter >= 50:
                self._sensor_file.flush()
                self._sensor_flush_counter = 0

        if self.mongo_writer and self.mongo_writer.enabled:
            key = (data['device_side'], sensor_type.upper())
            last_t = self._last_mongo_write_time.get(key)
            if last_t is None or (now_dt - last_t).total_seconds() >= 5.0:
                doc = {
                    "timestamp": now_dt,
                    "metadata": {
                        "device_address": data['device_address'],
                        "side": data['device_side'],
                        "sensor_type": sensor_type.upper(),
                    },
                    "sensor_timestamp_ms": data['timestamp'],
                    "serial_number": data['serial_number'],
                    "packet_number": data['packet_number'],
                    "x": data['x'], "y": data['y'], "z": data['z'],
                }
                if w_val != '':
                    doc['w'] = w_val
                self.mongo_writer.write_sensor(doc)
                self._last_mongo_write_time[key] = now_dt

    def get_counts(self):
        with self._lock:
            return self.step_count, sum(self.sensor_counts.values())

    def stop(self):
        with self._lock:
            self._active = False
            for f in (self._gait_file, self._sensor_file):
                if f is not None:
                    try:
                        f.flush()
                        f.close()
                    except Exception:
                        pass
            self._gait_file = None
            self._sensor_file = None
            self._gait_writer = None
            self._sensor_writer = None


# =============================================================================
# CameraManager — เปิดกล้องข้ามแพลตฟอร์ม (Windows/macOS) + Live Preview + Record
# =============================================================================
class CameraManager:
    def __init__(self, camera_index=0, fps=30.0, resolution=(1280, 720)):
        self.camera_index = camera_index
        self.fps = fps
        self.resolution = resolution
        self._lock = threading.Lock()
        self._rec_lock = threading.Lock()
        self._cap = None
        self._writer = None
        self._writer_size = None
        self._recording = False
        self._running = False
        self._thread = None
        self._latest_frame = None
        self._camera_ready = False
        self._status_message = "กำลังเปิดกล้อง..."
        self._recording_path = None

    def _open_capture(self, index):
        if sys.platform == 'win32':
            cap = cv2.VideoCapture(index, cv2.CAP_DSHOW)
            if cap.isOpened():
                return cap
            cap.release()
            return cv2.VideoCapture(index)
        if sys.platform == 'darwin':
            cap = cv2.VideoCapture(index, cv2.CAP_AVFOUNDATION)
            if cap.isOpened():
                return cap
            cap.release()
            return cv2.VideoCapture(index)
        return cv2.VideoCapture(index)

    def start(self, camera_index=None):
        if camera_index is not None:
            self.camera_index = camera_index
        self.stop_capture()

        cap = self._open_capture(self.camera_index)
        if not cap or not cap.isOpened():
            if cap:
                cap.release()
            with self._lock:
                self._cap = None
                self._latest_frame = None
                self._camera_ready = False
                self._status_message = (
                    f"ไม่พบกล้อง (index={self.camera_index})\n"
                    "กรุณาตรวจสอบการเชื่อมต่อหรือสิทธิ์การเข้าถึงกล้อง"
                )
            return False

        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.resolution[0])
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.resolution[1])
        cap.set(cv2.CAP_PROP_FPS, self.fps)

        with self._lock:
            self._cap = cap
            self._latest_frame = None
            self._camera_ready = True
            self._status_message = ""
            self._running = True

        self._thread = threading.Thread(target=self._capture_loop, daemon=True)
        self._thread.start()
        return True

    def _capture_loop(self):
        failed_reads = 0
        while True:
            with self._lock:
                if not self._running or self._cap is None:
                    break
                cap = self._cap

            ret, frame = cap.read()
            if not ret or frame is None:
                failed_reads += 1
                if failed_reads > 30:
                    with self._lock:
                        self._camera_ready = False
                        self._status_message = (
                            f"ขาดสัญญาณภาพจากกล้อง (index={self.camera_index})\n"
                            "ลองกดรีเฟรชหรือสลับหมายเลขกล้อง"
                        )
                    break
                time.sleep(0.03)
                continue

            failed_reads = 0
            with self._lock:
                self._latest_frame = frame
                self._camera_ready = True

            with self._rec_lock:
                if self._recording and self._writer is not None:
                    rec_frame = frame.copy()
                    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
                    cv2.putText(
                        rec_frame, ts, (12, 34),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.85, (0, 255, 0), 2, cv2.LINE_AA,
                    )
                    if self._writer_size is not None:
                        tw, th = self._writer_size
                        fh, fw = rec_frame.shape[:2]
                        if (fw, fh) != (tw, th):
                            rec_frame = cv2.resize(rec_frame, (tw, th))
                    self._writer.write(rec_frame)

            time.sleep(0.005)

    def get_latest_frame(self):
        with self._lock:
            frame = None if self._latest_frame is None else self._latest_frame.copy()
            return self._camera_ready, frame, self._status_message

    def _create_writer(self, filepath, width, height):
        codecs = ('avc1', 'mp4v') if sys.platform == 'darwin' else ('mp4v',)
        for codec in codecs:
            fourcc = cv2.VideoWriter_fourcc(*codec)
            writer = cv2.VideoWriter(filepath, fourcc, self.fps, (width, height))
            if writer.isOpened():
                return writer
            writer.release()
        return None

    def start_recording(self, filepath):
        with self._lock:
            if not self._camera_ready or self._cap is None:
                return False, "กล้องไม่พร้อมใช้งาน"
            if self._latest_frame is not None:
                h, w = self._latest_frame.shape[:2]
            else:
                w = int(self._cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or self.resolution[0]
                h = int(self._cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or self.resolution[1]

        writer = self._create_writer(filepath, w, h)
        if writer is None:
            return False, f"ไม่สามารถสร้างไฟล์วิดีโอ {filepath}"

        with self._rec_lock:
            self._writer = writer
            self._writer_size = (w, h)
            self._recording = True
            self._recording_path = filepath
        return True, filepath

    def stop_recording(self):
        with self._rec_lock:
            self._recording = False
            writer = self._writer
            self._writer = None
            self._writer_size = None
            path = self._recording_path
            self._recording_path = None
        if writer is not None:
            writer.release()
        return path

    def switch_camera(self, index):
        return self.start(camera_index=index)

    def stop_capture(self):
        self.stop_recording()
        with self._lock:
            self._running = False
            cap = self._cap
            self._cap = None
            thread = self._thread
            self._thread = None
        if thread and thread.is_alive():
            thread.join(timeout=2.0)
        if cap is not None:
            cap.release()

    def release(self):
        self.stop_capture()


# =============================================================================
# BleManager — จัดการ BLE 2 ช่องทางบน asyncio thread แยก
# =============================================================================
class BleManager:
    def __init__(self, preferred_addresses=None):
        self.preferred_addresses = preferred_addresses or list(DEVICE_ADDRESSES)
        self.slots = [None, None]
        self._busy_slots = {0: False, 1: False}
        self._manual_disconnecting = {0: False, 1: False}
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def is_slot_connected(self, slot_idx):
        dev = self.slots[slot_idx]
        return dev is not None and dev.is_connected()

    def connected_count(self):
        return sum(1 for i in (0, 1) if self.is_slot_connected(i))

    def _other_connected_address(self, slot_idx):
        other = 1 - slot_idx
        if self.is_slot_connected(other):
            return self.slots[other].address
        return None

    async def scan_orphe_devices(self, timeout=4.0, exclude_addresses=None):
        excluded = {a.lower() for a in (exclude_addresses or []) if a}
        devices = await BleakScanner.discover(timeout=timeout)
        found = []
        seen = set()
        preferred_lower = {a.lower() for a in self.preferred_addresses if a}
        for dev in devices:
            addr = dev.address
            if not addr:
                continue
            addr_l = addr.lower()
            if addr_l in excluded or addr_l in seen:
                continue
            name = dev.name or ""
            if "CR-" in name or addr_l in preferred_lower:
                seen.add(addr_l)
                found.append((addr, name or "ORPHE CORE"))
        return found

    def _pick_device_for_slot(self, slot_idx, candidates):
        if not candidates:
            return None
        preferred = self.preferred_addresses[slot_idx] if slot_idx < len(self.preferred_addresses) else None
        if preferred:
            for addr, name in candidates:
                if addr.lower() == preferred.lower():
                    return addr, name
        return candidates[0]

    async def _connect_with_address(self, slot_idx, address, on_unexpected_disconnect):
        side_default = "Left" if slot_idx == 0 else "Right"
        core = OrpheCore(address, side=side_default)
        success = await core.connect()
        if not success:
            return None

        def _handle_drop():
            if self._manual_disconnecting.get(slot_idx):
                return
            self.slots[slot_idx] = None
            if on_unexpected_disconnect:
                on_unexpected_disconnect(slot_idx)

        core.set_on_disconnect(_handle_drop)
        self.slots[slot_idx] = core
        return core

    async def connect_slot(self, slot_idx, status_cb, slot_cb, on_unexpected_disconnect):
        num = slot_idx + 1
        if self._busy_slots[slot_idx]:
            return False
        if self.is_slot_connected(slot_idx):
            return True

        self._busy_slots[slot_idx] = True
        try:
            slot_cb(slot_idx, "searching", f"กำลังค้นหา...", None)
            status_cb("searching", f"ค้นหา: กำลังสแกนหาตัว sensor {num}...")

            excluded = [self._other_connected_address(slot_idx)]
            candidates = await self.scan_orphe_devices(timeout=4.0, exclude_addresses=excluded)
            chosen = self._pick_device_for_slot(slot_idx, candidates)

            if not chosen:
                slot_cb(slot_idx, "error", "ไม่พบอุปกรณ์", None)
                status_cb("error", f"ไม่สำเร็จ: ไม่พบอุปกรณ์สำหรับตัว sensor {num}")
                return False

            addr, dev_name = chosen
            slot_cb(slot_idx, "connecting", f"กำลังเชื่อม {addr}", None)
            status_cb("connecting", f"กำลังเชื่อม: ตัว sensor {num} ({dev_name})...")

            core = await self._connect_with_address(slot_idx, addr, on_unexpected_disconnect)
            if core is None:
                slot_cb(slot_idx, "error", "เชื่อมต่อไม่สำเร็จ", None)
                status_cb("error", f"ไม่สำเร็จ: เชื่อมต่อตัว sensor {num} ล้มเหลว")
                return False

            info = {
                "address": core.address,
                "side": core.get_side(),
                "battery": core.get_battery_label(),
            }
            slot_cb(slot_idx, "connected", f"{info['side']} | แบต: {info['battery']}", info)
            status_cb("success", f"เชื่อมสำเร็จ: ตัว sensor {num} ({info['side']})")
            return True
        except Exception as e:
            slot_cb(slot_idx, "error", f"ผิดพลาด: {e}", None)
            status_cb("error", f"ไม่สำเร็จ: ตัว sensor {num} ({e})")
            return False
        finally:
            self._busy_slots[slot_idx] = False

    async def disconnect_slot(self, slot_idx, status_cb, slot_cb):
        num = slot_idx + 1
        core = self.slots[slot_idx]
        if core is None:
            slot_cb(slot_idx, "disconnected", "ยังไม่เชื่อมต่อ", None)
            return

        self._manual_disconnecting[slot_idx] = True
        try:
            if core.is_connected():
                await core.stop_streaming()
                await core.disconnect()
        except Exception:
            pass
        finally:
            self.slots[slot_idx] = None
            self._manual_disconnecting[slot_idx] = False
            slot_cb(slot_idx, "disconnected", "ยังไม่เชื่อมต่อ", None)
            status_cb("idle", f"ยกเลิกการเชื่อมต่อตัว sensor {num} แล้ว")

    async def auto_connect_all(self, status_cb, slot_cb, on_unexpected_disconnect):
        if any(self._busy_slots.values()):
            return
        for idx in (0, 1):
            self._busy_slots[idx] = True
        try:
            pending = [i for i in (0, 1) if not self.is_slot_connected(i)]
            if not pending:
                status_cb("success", "เชื่อมสำเร็จ: ตัว sensor ทั้ง 2 ตัวเชื่อมต่ออยู่แล้ว")
                return

            for idx in pending:
                slot_cb(idx, "searching", "กำลังค้นหา...", None)
            status_cb("searching", "ค้นหา: กำลังสแกนหา ORPHE CORE ทั้ง 2 ตัว...")

            excluded = [self.slots[i].address for i in (0, 1) if self.is_slot_connected(i)]
            candidates = await self.scan_orphe_devices(timeout=4.5, exclude_addresses=excluded)

            if not candidates:
                for idx in pending:
                    slot_cb(idx, "error", "ไม่พบอุปกรณ์", None)
                status_cb("error", "ไม่สำเร็จ: ไม่พบอุปกรณ์ ORPHE CORE")
                return

            remaining = list(candidates)
            for idx in pending:
                num = idx + 1
                chosen = self._pick_device_for_slot(idx, remaining)
                if not chosen:
                    slot_cb(idx, "error", "ไม่พบตัวที่ว่าง", None)
                    continue
                remaining = [c for c in remaining if c[0].lower() != chosen[0].lower()]
                addr, dev_name = chosen

                slot_cb(idx, "connecting", f"กำลังเชื่อม {addr}", None)
                status_cb("connecting", f"กำลังเชื่อม: ตัว sensor {num} ({dev_name})...")
                try:
                    core = await self._connect_with_address(idx, addr, on_unexpected_disconnect)
                    if core is None:
                        slot_cb(idx, "error", "เชื่อมต่อไม่สำเร็จ", None)
                    else:
                        info = {
                            "address": core.address,
                            "side": core.get_side(),
                            "battery": core.get_battery_label(),
                        }
                        slot_cb(idx, "connected", f"{info['side']} | แบต: {info['battery']}", info)
                except Exception as e:
                    slot_cb(idx, "error", f"ผิดพลาด: {e}", None)

            count = self.connected_count()
            if count == 2:
                status_cb("success", "เชื่อมสำเร็จ (2/2): พร้อมบันทึกข้อมูล")
            elif count == 1:
                status_cb("partial", "เชื่อมสำเร็จบางส่วน (1/2): พบและเชื่อมต่อได้ 1 ตัว")
            else:
                status_cb("error", "ไม่สำเร็จ: ไม่สามารถเชื่อมต่ออุปกรณ์ได้")
        finally:
            for idx in (0, 1):
                self._busy_slots[idx] = False

    async def start_all_streaming(self, gait_cb, sensor_cb):
        started = []
        for idx in (0, 1):
            core = self.slots[idx]
            if core is not None and core.is_connected():
                core.register_gait_callback(gait_cb)
                core.register_sensor_callback(sensor_cb)
                await core.start_streaming()
                started.append(idx)
        return started

    async def stop_all_streaming(self):
        for idx in (0, 1):
            core = self.slots[idx]
            if core is not None and core.is_connected():
                await core.stop_streaming()

    async def shutdown_async(self):
        for idx in (0, 1):
            self._manual_disconnecting[idx] = True
            core = self.slots[idx]
            if core is not None and core.is_connected():
                try:
                    await core.stop_streaming()
                    await core.disconnect()
                except Exception:
                    pass
            self.slots[idx] = None

    def shutdown(self):
        try:
            fut = self.submit(self.shutdown_async())
            fut.result(timeout=4.0)
        except Exception:
            pass
        try:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self._thread.join(timeout=2.0)
        except Exception:
            pass


# =============================================================================
# GaitRecorderApp — หน้าต่าง UI หลักตามต้นแบบ
# =============================================================================
class GaitRecorderApp:
    def __init__(self, root):
        self.root = root
        self.root.title("ORPHE CORE — Dual Sensor & Video Recorder")
        self.root.configure(bg=PALETTE["window_bg"])
        self.root.minsize(1040, 680)
        self._center_window(1180, 740)

        self.save_dir = os.getcwd()
        self.filename_var = tk.StringVar(value=f"recording_{datetime.now().strftime('%Y%m%d_%H%M%S')}")
        self.camera_index_var = tk.StringVar(value="0")
        self.use_mongo_var = tk.BooleanVar(value=True)

        self.is_recording = False
        self.record_start_time = None
        self._closing = False
        self._photo_image = None
        self._auto_connecting = False
        self._current_session_paths = None
        self.last_recorded_paths = None

        self.ble = BleManager(DEVICE_ADDRESSES)
        self.camera = CameraManager(camera_index=0, fps=30.0, resolution=(1280, 720))
        self.mongo = MongoWriter()
        self.session_recorder = None

        self._sensor_widgets = []
        self._build_ui()

        self.filename_var.trace_add("write", lambda *_: self._update_file_preview())
        self._update_file_preview()

        self.camera.start(camera_index=0)
        self._check_mongo_async()
        self._schedule_ui_ticks()

        self.root.protocol("WM_DELETE_WINDOW", self.on_closing)

    def _center_window(self, width, height):
        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        x = max(0, int((sw - width) / 2))
        y = max(0, int((sh - height) / 2))
        self.root.geometry(f"{width}x{height}+{x}+{y}")

    def _build_ui(self):
        self.root.grid_columnconfigure(0, weight=0, minsize=330)
        self.root.grid_columnconfigure(1, weight=1)
        self.root.grid_rowconfigure(0, weight=1)

        # คอลัมน์ซ้าย: ควบคุมเซนเซอร์, เชื่อมต่ออัตโนมัติ/สถานะ, ชื่อไฟล์, เริ่ม/หยุดบันทึก
        sidebar = tk.Frame(self.root, bg=PALETTE["window_bg"], width=330)
        sidebar.grid(row=0, column=0, sticky="nsew", padx=(18, 10), pady=18)
        sidebar.grid_propagate(False)
        sidebar.grid_columnconfigure(0, weight=1)

        self._build_sensor_panel(sidebar, row=0)
        self._build_auto_connect_panel(sidebar, row=1)
        self._build_file_panel(sidebar, row=2)
        self._build_record_button(sidebar, row=3)

        # คอลัมน์ขวา: ตัวบอกเวลาที่บันทึก + ตัวแสดง vdo ที่กำลังถ่าย
        right_area = tk.Frame(self.root, bg=PALETTE["window_bg"])
        right_area.grid(row=0, column=1, sticky="nsew", padx=(8, 18), pady=18)
        right_area.grid_columnconfigure(0, weight=1)
        right_area.grid_rowconfigure(1, weight=1)

        self._build_timer_header(right_area)
        self._build_video_viewport(right_area)

    def _build_sensor_panel(self, parent, row):
        card = tk.Frame(parent, bg=PALETTE["panel_bg"], padx=14, pady=12)
        card.grid(row=row, column=0, sticky="ew", pady=(0, 10))
        card.grid_columnconfigure(0, weight=1)

        for idx in (0, 1):
            block = tk.Frame(card, bg=PALETTE["panel_bg"])
            block.grid(row=idx * 2, column=0, sticky="ew")
            block.grid_columnconfigure(0, weight=1)

            top_row = tk.Frame(block, bg=PALETTE["panel_bg"])
            top_row.grid(row=0, column=0, sticky="ew")
            top_row.grid_columnconfigure(0, weight=1)

            title = tk.Label(
                top_row,
                text=f"ตัว sensor {idx + 1}",
                bg=PALETTE["panel_bg"],
                fg=PALETTE["text_primary"],
                font=ui_font(13, bold=True),
                anchor="w",
            )
            title.grid(row=0, column=0, sticky="w")

            dot_canvas = tk.Canvas(
                top_row, width=22, height=22,
                bg=PALETTE["panel_bg"], highlightthickness=0, bd=0,
            )
            dot_canvas.grid(row=0, column=1, sticky="e")
            dot_id = dot_canvas.create_oval(2, 2, 20, 20, fill=PALETTE["dot_disconnected"], outline="")

            sub_label = tk.Label(
                block,
                text="ยังไม่เชื่อมต่อ",
                bg=PALETTE["panel_bg"],
                fg=PALETTE["text_muted"],
                font=ui_font(9),
                anchor="w",
            )
            sub_label.grid(row=1, column=0, sticky="ew", pady=(2, 6))

            btn = FlatButton(
                block,
                text="เชื่อมต่อ",
                command=lambda i=idx: self._on_toggle_sensor(i),
                bg=PALETTE["btn_white_bg"],
                fg=PALETTE["text_primary"],
                hover_bg=PALETTE["btn_white_hover"],
                border_color=PALETTE["border"],
                font=ui_font(10, bold=True),
                pady=6,
            )
            btn.grid(row=2, column=0, sticky="ew")

            self._sensor_widgets.append({
                "dot_canvas": dot_canvas,
                "dot_id": dot_id,
                "sub_label": sub_label,
                "button": btn,
            })

            if idx == 0:
                sep = tk.Frame(card, bg="#CBD5E1", height=1)
                sep.grid(row=1, column=0, sticky="ew", pady=10)

    def _build_auto_connect_panel(self, parent, row):
        box = tk.Frame(parent, bg=PALETTE["panel_bg"], padx=12, pady=10)
        box.grid(row=row, column=0, sticky="ew", pady=(0, 10))
        box.grid_columnconfigure(0, weight=1)

        self.auto_connect_btn = FlatButton(
            box,
            text="เชื่อมต่ออัตโนมัติ",
            command=self._on_auto_connect,
            bg=PALETTE["btn_white_bg"],
            fg=PALETTE["text_primary"],
            hover_bg=PALETTE["btn_white_hover"],
            border_color=PALETTE["border"],
            font=ui_font(12, bold=True),
            pady=8,
        )
        self.auto_connect_btn.grid(row=0, column=0, sticky="ew")

        self.status_frame = tk.Frame(
            box,
            bg=STATUS_STYLES["idle"][0],
            highlightthickness=1,
            highlightbackground=STATUS_STYLES["idle"][2],
            padx=8,
            pady=6,
        )
        self.status_frame.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        self.status_frame.grid_columnconfigure(0, weight=1)

        self.status_label = tk.Label(
            self.status_frame,
            text="สถานะ: พร้อมเชื่อมต่อ",
            bg=STATUS_STYLES["idle"][0],
            fg=STATUS_STYLES["idle"][1],
            font=ui_font(9, bold=True),
            anchor="w",
            justify="left",
            wraplength=270,
        )
        self.status_label.grid(row=0, column=0, sticky="ew")

    def _build_file_panel(self, parent, row):
        card = tk.Frame(parent, bg=PALETTE["panel_bg"], padx=14, pady=12)
        card.grid(row=row, column=0, sticky="nsew", pady=(0, 10))
        parent.grid_rowconfigure(row, weight=1)
        card.grid_columnconfigure(0, weight=1)

        tk.Label(
            card,
            text="ชื่อไฟล์ และ ปุ่มบันทึกเป็น",
            bg=PALETTE["panel_bg"],
            fg=PALETTE["text_primary"],
            font=ui_font(11, bold=True),
            anchor="w",
        ).grid(row=0, column=0, sticky="w", pady=(0, 6))

        self.filename_entry = tk.Entry(
            card,
            textvariable=self.filename_var,
            font=ui_font(10),
            bg="#FFFFFF",
            fg=PALETTE["text_primary"],
            relief="solid",
            bd=1,
        )
        self.filename_entry.grid(row=1, column=0, sticky="ew", ipady=4)

        btn_row = tk.Frame(card, bg=PALETTE["panel_bg"])
        btn_row.grid(row=2, column=0, sticky="ew", pady=(6, 6))
        btn_row.grid_columnconfigure(0, weight=2)
        btn_row.grid_columnconfigure(1, weight=1)

        self.save_as_btn = FlatButton(
            btn_row,
            text="บันทึกเป็น...",
            command=self._on_save_as,
            bg=PALETTE["btn_white_bg"],
            fg=PALETTE["text_primary"],
            hover_bg=PALETTE["btn_white_hover"],
            border_color=PALETTE["border"],
            font=ui_font(10, bold=True),
            pady=5,
        )
        self.save_as_btn.grid(row=0, column=0, sticky="ew", padx=(0, 6))

        self.open_folder_btn = FlatButton(
            btn_row,
            text="เปิดโฟลเดอร์",
            command=self._on_open_folder,
            bg=PALETTE["btn_white_bg"],
            fg=PALETTE["text_primary"],
            hover_bg=PALETTE["btn_white_hover"],
            border_color=PALETTE["border"],
            font=ui_font(10, bold=True),
            pady=5,
            padx=6,
        )
        self.open_folder_btn.grid(row=0, column=1, sticky="ew")

        self.folder_preview_label = tk.Label(
            card,
            text="",
            bg=PALETTE["panel_bg"],
            fg=PALETTE["text_muted"],
            font=ui_font(8),
            anchor="w",
            justify="left",
            wraplength=280,
        )
        self.folder_preview_label.grid(row=3, column=0, sticky="ew")

        # ส่วนตั้งค่ากล้องและ MongoDB แบบกะทัดรัด
        cam_row = tk.Frame(card, bg=PALETTE["panel_bg"])
        cam_row.grid(row=4, column=0, sticky="ew", pady=(8, 2))
        cam_row.grid_columnconfigure(1, weight=1)

        tk.Label(
            cam_row,
            text="กล้อง:",
            bg=PALETTE["panel_bg"],
            fg=PALETTE["text_primary"],
            font=ui_font(9, bold=True),
        ).grid(row=0, column=0, sticky="w", padx=(0, 6))

        self.cam_spin = tk.Spinbox(
            cam_row,
            from_=0,
            to=5,
            width=4,
            textvariable=self.camera_index_var,
            font=ui_font(9),
            justify="center",
        )
        self.cam_spin.grid(row=0, column=1, sticky="w")

        self.cam_refresh_btn = FlatButton(
            cam_row,
            text="เปิด/รีเฟรชกล้อง",
            command=self._on_refresh_camera,
            bg=PALETTE["btn_white_bg"],
            fg=PALETTE["text_primary"],
            hover_bg=PALETTE["btn_white_hover"],
            border_color=PALETTE["border"],
            font=ui_font(8, bold=True),
            pady=3,
            padx=8,
        )
        self.cam_refresh_btn.grid(row=0, column=2, sticky="e")

        mongo_row = tk.Frame(card, bg=PALETTE["panel_bg"])
        mongo_row.grid(row=5, column=0, sticky="ew", pady=(4, 0))
        mongo_row.grid_columnconfigure(1, weight=1)

        self.mongo_check = tk.Checkbutton(
            mongo_row,
            text="MongoDB",
            variable=self.use_mongo_var,
            bg=PALETTE["panel_bg"],
            activebackground=PALETTE["panel_bg"],
            fg=PALETTE["text_primary"],
            font=ui_font(9, bold=True),
            selectcolor="#FFFFFF",
        )
        self.mongo_check.grid(row=0, column=0, sticky="w")

        self.mongo_status_label = tk.Label(
            mongo_row,
            text="กำลังตรวจสอบ...",
            bg=PALETTE["panel_bg"],
            fg=PALETTE["text_muted"],
            font=ui_font(8),
            anchor="e",
        )
        self.mongo_status_label.grid(row=0, column=1, sticky="e")

    def _build_record_button(self, parent, row):
        self.record_btn = FlatButton(
            parent,
            text="เริ่มบันทึก",
            command=self._on_toggle_recording,
            bg=PALETTE["btn_start_bg"],
            fg="#FFFFFF",
            hover_bg=PALETTE["btn_start_hover"],
            font=ui_font(13, bold=True),
            pady=12,
        )
        self.record_btn.grid(row=row, column=0, sticky="ew")

    def _build_timer_header(self, parent):
        header = tk.Frame(parent, bg=PALETTE["window_bg"])
        header.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        header.grid_columnconfigure(0, weight=1)

        self.telemetry_label = tk.Label(
            header,
            text="ก้าวเดิน: 0 | เซนเซอร์: 0 แพ็กเก็ต",
            bg=PALETTE["window_bg"],
            fg=PALETTE["text_muted"],
            font=ui_font(10),
            anchor="w",
        )
        self.telemetry_label.grid(row=0, column=0, sticky="w")

        timer_box = tk.Frame(header, bg=PALETTE["window_bg"])
        timer_box.grid(row=0, column=1, sticky="e")

        self.rec_dot_canvas = tk.Canvas(
            timer_box, width=16, height=16,
            bg=PALETTE["window_bg"], highlightthickness=0, bd=0,
        )
        self.rec_dot_canvas.pack(side=tk.LEFT, padx=(0, 6))
        self.rec_dot_id = self.rec_dot_canvas.create_oval(2, 2, 14, 14, fill="#9CA3AF", outline="")

        tk.Label(
            timer_box,
            text="เวลาที่บันทึก:",
            bg=PALETTE["window_bg"],
            fg=PALETTE["text_primary"],
            font=ui_font(12, bold=True),
        ).pack(side=tk.LEFT, padx=(0, 8))

        self.timer_label = tk.Label(
            timer_box,
            text="00:00:00.0",
            bg=PALETTE["window_bg"],
            fg=PALETTE["text_primary"],
            font=ui_font(16, bold=True, mono=True),
        )
        self.timer_label.pack(side=tk.LEFT)

    def _build_video_viewport(self, parent):
        self.video_container = tk.Frame(parent, bg=PALETTE["video_bg"], highlightthickness=0)
        self.video_container.grid(row=1, column=0, sticky="nsew")
        self.video_container.grid_propagate(False)
        self.video_container.grid_rowconfigure(0, weight=1)
        self.video_container.grid_columnconfigure(0, weight=1)

        self.video_label = tk.Label(
            self.video_container,
            text="กำลังเปิดกล้อง...",
            bg=PALETTE["video_bg"],
            fg=PALETTE["text_primary"],
            font=ui_font(14, bold=True),
            justify="center",
        )
        self.video_label.grid(row=0, column=0, sticky="nsew")

    # =========================================================================
    # สถานะ UI และ Thread-Safe Helpers
    # =========================================================================
    def set_status(self, level, message):
        """Update the live connection status box below the auto-connect button."""
        bg, fg, border = STATUS_STYLES.get(level, STATUS_STYLES["idle"])
        self.status_frame.configure(bg=bg, highlightbackground=border)
        self.status_label.configure(text=message, bg=bg, fg=fg)

    def _set_status_threadsafe(self, level, message):
        if not self._closing:
            self.root.after(0, lambda: self.set_status(level, message))

    def _update_slot_ui(self, slot_idx, state, sub_text, _info=None):
        w = self._sensor_widgets[slot_idx]
        color_map = {
            "disconnected": PALETTE["dot_disconnected"],
            "searching": PALETTE["dot_searching"],
            "connecting": PALETTE["dot_searching"],
            "connected": PALETTE["dot_connected"],
            "error": PALETTE["dot_error"],
        }
        w["dot_canvas"].itemconfig(w["dot_id"], fill=color_map.get(state, PALETTE["dot_disconnected"]))
        w["sub_label"].configure(text=sub_text)

        if self.is_recording:
            w["button"].configure(state=tk.DISABLED)
            return

        if state == "connected":
            w["button"].configure(text="ยกเลิกเชื่อมต่อ", state=tk.NORMAL)
        elif state in ("searching", "connecting"):
            w["button"].configure(text="กำลังดำเนินการ...", state=tk.DISABLED)
        else:
            w["button"].configure(text="เชื่อมต่อ", state=tk.NORMAL)

    def _update_slot_ui_threadsafe(self, slot_idx, state, sub_text, info=None):
        if not self._closing:
            self.root.after(0, lambda: self._update_slot_ui(slot_idx, state, sub_text, info))

    def _on_unexpected_disconnect(self, slot_idx):
        def _apply():
            self._update_slot_ui(slot_idx, "error", "หลุดการเชื่อมต่อ", None)
            self.set_status("error", f"ตัว sensor {slot_idx + 1} หลุดการเชื่อมต่อ")
        if not self._closing:
            self.root.after(0, _apply)

    def _update_file_preview(self):
        paths = derive_output_paths(self.save_dir, self.filename_var.get())
        short_dir = paths["dir"]
        if len(short_dir) > 38:
            short_dir = "..." + short_dir[-35:]
        preview = (
            f"โฟลเดอร์: {short_dir}\n"
            f"• {paths['base']}.mp4\n"
            f"• {paths['base']}_gait.csv | {paths['base']}_sensor.csv"
        )
        self.folder_preview_label.configure(text=preview)

    def _check_mongo_async(self):
        def _worker():
            ok, msg = self.mongo.connect()
            if self._closing:
                return
            self.root.after(0, lambda: self._apply_mongo_status(ok, msg))

        threading.Thread(target=_worker, daemon=True).start()

    def _apply_mongo_status(self, ok, msg):
        color = "#15803D" if ok else PALETTE["text_muted"]
        self.mongo_status_label.configure(text=msg, fg=color)
        if not ok:
            self.use_mongo_var.set(False)

    # =========================================================================
    # Event Handlers
    # =========================================================================
    def _on_toggle_sensor(self, slot_idx):
        if self.is_recording:
            return
        if self.ble.is_slot_connected(slot_idx):
            self._update_slot_ui(slot_idx, "connecting", "กำลังตัดการเชื่อมต่อ...", None)
            self.ble.submit(
                self.ble.disconnect_slot(
                    slot_idx,
                    self._set_status_threadsafe,
                    self._update_slot_ui_threadsafe,
                )
            )
        else:
            self.ble.submit(
                self.ble.connect_slot(
                    slot_idx,
                    self._set_status_threadsafe,
                    self._update_slot_ui_threadsafe,
                    self._on_unexpected_disconnect,
                )
            )

    def _on_auto_connect(self):
        if self.is_recording or self._auto_connecting:
            return
        self._auto_connecting = True
        self.auto_connect_btn.configure(state=tk.DISABLED)

        async def _task():
            try:
                await self.ble.auto_connect_all(
                    self._set_status_threadsafe,
                    self._update_slot_ui_threadsafe,
                    self._on_unexpected_disconnect,
                )
            finally:
                if not self._closing:
                    self.root.after(0, self._finish_auto_connect)

        self.ble.submit(_task())

    def _finish_auto_connect(self):
        self._auto_connecting = False
        if not self.is_recording:
            self.auto_connect_btn.configure(state=tk.NORMAL)

    def _save_as_to_path(self, chosen_path):
        target = derive_output_paths(os.path.dirname(chosen_path) or self.save_dir, chosen_path)
        self.save_dir = target["dir"]
        self.filename_var.set(target["base"])
        self._update_file_preview()

        copied_files = []
        if self.last_recorded_paths:
            for key in ("video_mp4", "gait_csv", "sensor_csv"):
                src = self.last_recorded_paths.get(key)
                dst = target.get(key)
                if src and os.path.exists(src):
                    if os.path.abspath(src) != os.path.abspath(dst):
                        shutil.copy2(src, dst)
                    copied_files.append(os.path.basename(dst))

        if copied_files:
            self.last_recorded_paths = dict(target)
            self.set_status(
                "success",
                f"บันทึกเป็นสำเร็จ ({len(copied_files)} ไฟล์)\nที่: {target['dir']}",
            )
            return True, target, copied_files

        self.set_status(
            "idle",
            f"ตั้งค่าตำแหน่งบันทึกแล้ว → {target['dir']}\nกด 'เริ่มบันทึก' เพื่อเริ่มอัด",
        )
        return False, target, []

    def _on_save_as(self):
        if self.is_recording:
            return
        initial = sanitize_base_name(self.filename_var.get())
        chosen = filedialog.asksaveasfilename(
            parent=self.root,
            title="บันทึกเป็น",
            initialdir=self.save_dir,
            initialfile=f"{initial}.mp4",
            defaultextension=".mp4",
            filetypes=[("MP4 & CSV Data", "*.mp4"), ("All Files", "*.*")],
        )
        if not chosen:
            return
        try:
            saved, target, copied = self._save_as_to_path(chosen)
            if saved and copied:
                files_text = "\n".join(f"• {name}" for name in copied)
                messagebox.showinfo(
                    "บันทึกไฟล์สำเร็จ",
                    f"บันทึกไฟล์ไปที่:\n{target['dir']}\n\n{files_text}",
                    parent=self.root,
                )
        except Exception as e:
            messagebox.showerror("บันทึกไฟล์ไม่สำเร็จ", f"ไม่สามารถคัดลอกไฟล์ได้:\n{e}", parent=self.root)

    def _on_open_folder(self):
        folder = self.save_dir
        if self.last_recorded_paths and self.last_recorded_paths.get("dir"):
            if os.path.isdir(self.last_recorded_paths["dir"]):
                folder = self.last_recorded_paths["dir"]
        try:
            open_folder_in_file_manager(folder)
        except Exception as e:
            messagebox.showerror("เปิดโฟลเดอร์ไม่ได้", f"ไม่สามารถเปิดโฟลเดอร์ได้:\n{e}", parent=self.root)

    def _on_refresh_camera(self):
        if self.is_recording:
            return
        try:
            idx = int(self.camera_index_var.get())
        except ValueError:
            idx = 0
            self.camera_index_var.set("0")
        self.video_label.configure(image="", text=f"กำลังเปิดกล้อง (index={idx})...")
        self.camera.switch_camera(idx)

    def _on_toggle_recording(self):
        if self.is_recording:
            self._stop_recording()
        else:
            self._start_recording()

    def _set_controls_locked(self, locked):
        state = tk.DISABLED if locked else tk.NORMAL
        self.filename_entry.configure(state=state)
        self.save_as_btn.configure(state=state)
        self.auto_connect_btn.configure(state=state)
        self.cam_spin.configure(state=state)
        self.cam_refresh_btn.configure(state=state)
        self.mongo_check.configure(state=state)
        for idx, w in enumerate(self._sensor_widgets):
            if locked:
                w["button"].configure(state=tk.DISABLED)
            else:
                text = "ยกเลิกเชื่อมต่อ" if self.ble.is_slot_connected(idx) else "เชื่อมต่อ"
                w["button"].configure(text=text, state=tk.NORMAL)

    def _start_recording(self):
        connected = self.ble.connected_count()
        if connected == 0:
            proceed = messagebox.askyesno(
                "ยังไม่ได้เชื่อมต่อเซนเซอร์",
                "ยังไม่ได้เชื่อมต่อตัว sensor เลย\nต้องการบันทึกเฉพาะวิดีโอ (และไฟล์ CSV เปล่า) หรือไม่?",
                parent=self.root,
            )
            if not proceed:
                return

        paths = ensure_unique_paths(self.save_dir, self.filename_var.get())
        self.filename_var.set(paths["base"])
        self._update_file_preview()
        self._current_session_paths = dict(paths)
        self.last_recorded_paths = None

        if self.use_mongo_var.get():
            if not self.mongo.enabled:
                ok, msg = self.mongo.connect()
                self._apply_mongo_status(ok, msg)
            if self.mongo.enabled:
                self.mongo.start()

        self.session_recorder = DataSessionRecorder(
            paths["gait_csv"],
            paths["sensor_csv"],
            mongo_writer=self.mongo if self.use_mongo_var.get() and self.mongo.enabled else None,
        )
        try:
            self.session_recorder.start()
        except Exception as e:
            messagebox.showerror("สร้างไฟล์ไม่สำเร็จ", f"ไม่สามารถสร้างไฟล์ CSV ได้:\n{e}", parent=self.root)
            self.session_recorder = None
            self._current_session_paths = None
            return

        cam_ok, cam_msg = self.camera.start_recording(paths["video_mp4"])
        if not cam_ok:
            self._current_session_paths["video_mp4"] = None
            messagebox.showwarning(
                "แจ้งเตือนกล้อง",
                f"{cam_msg}\nจะดำเนินการบันทึกข้อมูลเซนเซอร์โดยไม่มีวิดีโอ",
                parent=self.root,
            )

        if connected > 0:
            fut = self.ble.submit(
                self.ble.start_all_streaming(
                    self.session_recorder.handle_gait,
                    self.session_recorder.handle_sensor,
                )
            )
            try:
                fut.result(timeout=5.0)
            except Exception as e:
                self.set_status("error", f"เริ่มสตรีมเซนเซอร์ไม่สมบูรณ์: {e}")

        self.is_recording = True
        self.record_start_time = time.monotonic()
        self._set_controls_locked(True)
        self.record_btn.configure(
            text="หยุดบันทึก",
            bg=PALETTE["btn_stop_bg"],
            hover_bg=PALETTE["btn_stop_hover"],
        )
        self.rec_dot_canvas.itemconfig(self.rec_dot_id, fill=PALETTE["btn_stop_bg"])
        self.set_status("success", f"กำลังบันทึกข้อมูล → {paths['base']}")

    def _stop_recording(self):
        if not self.is_recording:
            return
        self.is_recording = False

        try:
            fut = self.ble.submit(self.ble.stop_all_streaming())
            fut.result(timeout=3.0)
        except Exception:
            pass

        video_path = self.camera.stop_recording()
        steps, packets = (0, 0)
        if self.session_recorder is not None:
            steps, packets = self.session_recorder.get_counts()
            self.session_recorder.stop()
            self.session_recorder = None

        if self._current_session_paths:
            recorded = {"dir": self._current_session_paths["dir"], "base": self._current_session_paths["base"]}
            for key in ("video_mp4", "gait_csv", "sensor_csv"):
                p = self._current_session_paths.get(key)
                recorded[key] = p if (p and os.path.exists(p)) else None
            self.last_recorded_paths = recorded
        self._current_session_paths = None

        self.mongo.stop()
        self._set_controls_locked(False)
        self.record_btn.configure(
            text="เริ่มบันทึก",
            bg=PALETTE["btn_start_bg"],
            hover_bg=PALETTE["btn_start_hover"],
        )
        self.rec_dot_canvas.itemconfig(self.rec_dot_id, fill="#9CA3AF")

        saved_dir = (self.last_recorded_paths or {}).get("dir", self.save_dir)
        summary = f"บันทึกเสร็จสิ้น (ก้าว: {steps}, แพ็กเก็ต: {packets})"
        if video_path:
            summary += f" | {os.path.basename(video_path)}"
        summary += f"\nที่: {saved_dir}"
        self.set_status("success", summary)

    # =========================================================================
    # UI Refresh Loops (Video Preview + Timer)
    # =========================================================================
    def _schedule_ui_ticks(self):
        if self._closing:
            return
        self._refresh_video_preview()
        self._refresh_timer_and_counts()
        self.root.after(33, self._schedule_ui_ticks)

    def _refresh_video_preview(self):
        ready, frame, msg = self.camera.get_latest_frame()
        if not ready or frame is None:
            self._photo_image = None
            self.video_label.configure(
                image="",
                text=msg or "ตัวแสดง vdo ที่กำลังถ่าย\n(รอสัญญาณจากกล้อง...)",
            )
            return

        cw = max(160, self.video_container.winfo_width())
        ch = max(120, self.video_container.winfo_height())

        fh, fw = frame.shape[:2]
        scale = min(cw / fw, ch / fh)
        nw = max(1, int(fw * scale))
        nh = max(1, int(fh * scale))

        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        if (nw, nh) != (fw, fh):
            rgb = cv2.resize(rgb, (nw, nh), interpolation=cv2.INTER_AREA)

        if self.is_recording:
            cv2.circle(rgb, (24, 26), 8, (220, 38, 38), -1)
            cv2.putText(
                rgb, "REC", (40, 33),
                cv2.FONT_HERSHEY_SIMPLEX, 0.7, (220, 38, 38), 2, cv2.LINE_AA,
            )

        pil_img = Image.fromarray(rgb)
        self._photo_image = ImageTk.PhotoImage(image=pil_img)
        self.video_label.configure(image=self._photo_image, text="")

    def _refresh_timer_and_counts(self):
        if self.is_recording and self.record_start_time is not None:
            elapsed = time.monotonic() - self.record_start_time
            self.timer_label.configure(text=format_duration(elapsed))
            if self.session_recorder is not None:
                steps, packets = self.session_recorder.get_counts()
                self.telemetry_label.configure(text=f"ก้าวเดิน: {steps} | เซนเซอร์: {packets} แพ็กเก็ต")

    def on_closing(self):
        if self._closing:
            return
        self._closing = True
        try:
            if self.is_recording:
                self._stop_recording()
        except Exception:
            pass
        self.camera.release()
        self.mongo.stop()
        self.ble.shutdown()
        self.root.destroy()


def main():
    root = tk.Tk()
    GaitRecorderApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
