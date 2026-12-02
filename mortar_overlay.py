#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Game-map range overlay companion app.

- Displays a user-supplied map image with 1 km / 100 m grid.
- Lets the user place a player point and a target point.
- Receives live player coordinates from the user's own game over localhost HTTP.
- Does not inject into, read memory from, or hook another process.
"""

from __future__ import annotations

import json
import math
import os
import queue
import re
import threading
import time
import tkinter as tk
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any

try:
    from screen_recognition import detect_markers, detect_markers_in_viewport, detect_map_viewport, image_from_video_frame, VideoFrameReader, MarkerCandidate
except ImportError:
    detect_markers = None
    detect_markers_in_viewport = None
    detect_map_viewport = None
    image_from_video_frame = None
    VideoFrameReader = None
    MarkerCandidate = Any

try:
    from PIL import Image, ImageTk, ImageGrab
except ImportError as exc:  # pragma: no cover - gives a clear setup error
    raise SystemExit("Не найдена Pillow. Установите её командой: py -m pip install pillow") from exc

APP_DIR = Path(__file__).resolve().parent
MAPS_DIR = APP_DIR / "maps"
API_HOST = "127.0.0.1"
API_PORT = 8765
CAPTURE_SETTINGS = APP_DIR / "settings.json"
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}


class StateReceiver:
    """Tiny localhost-only HTTP receiver. UI updates are marshalled via a queue."""

    def __init__(self, updates: queue.Queue[dict[str, Any]]):
        self.updates = updates
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, status: int, body: dict[str, Any]):
                payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
                self.end_headers()
                self.wfile.write(payload)

            def do_OPTIONS(self):
                self._send(200, {"ok": True})

            def do_GET(self):
                if self.path.rstrip("/") == "/health":
                    self._send(200, {"ok": True, "app": "mortar-overlay", "port": API_PORT})
                else:
                    self._send(404, {"ok": False, "error": "Use GET /health or POST /state"})

            def do_POST(self):
                if self.path.rstrip("/") not in ("/state", "/player"):
                    self._send(404, {"ok": False, "error": "Endpoint must be /state or /player"})
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if length <= 0 or length > 64_000:
                        raise ValueError("Invalid Content-Length")
                    raw = self.rfile.read(length)
                    data = json.loads(raw.decode("utf-8"))
                    if not isinstance(data, dict):
                        raise ValueError("JSON root must be an object")
                    normalized = receiver.validate_payload(data, self.path.rstrip("/"))
                    receiver.push_latest(normalized)
                    self._send(200, {"ok": True})
                except Exception as exc:
                    self._send(400, {"ok": False, "error": str(exc)})

            def log_message(self, fmt, *args):  # keep console quiet
                return

        self._handler = Handler

    @staticmethod
    def _point(value: Any, name: str) -> dict[str, float] | None:
        if value is None:
            return None
        if not isinstance(value, dict) or "x" not in value or "y" not in value:
            raise ValueError(f"{name} должен иметь формат {{\"x\": число, \"y\": число}}")
        x = float(value["x"])
        y = float(value["y"])
        if not math.isfinite(x) or not math.isfinite(y):
            raise ValueError(f"{name}: координаты должны быть конечными числами")
        return {"x": x, "y": y}

    @classmethod
    def validate_payload(cls, data: dict[str, Any], endpoint: str) -> dict[str, Any]:
        result: dict[str, Any] = {"received_at": time.time()}
        if endpoint == "/state":
            if "map_name" in data:
                result["map_name"] = str(data["map_name"])[:80]
            if "map_width_m" in data:
                result["map_width_m"] = float(data["map_width_m"])
            if "map_height_m" in data:
                result["map_height_m"] = float(data["map_height_m"])
            for dim in ("map_width_m", "map_height_m"):
                if dim in result and (not math.isfinite(result[dim]) or result[dim] <= 0 or result[dim] > 1_000_000):
                    raise ValueError(f"{dim} должен быть числом от 0 до 1 000 000")
        if "player" in data:
            result["player"] = cls._point(data["player"], "player")
        elif "x" in data and "y" in data:
            result["player"] = cls._point({"x": data["x"], "y": data["y"]}, "player")
        elif endpoint == "/player":
            raise ValueError("Для /player нужны координаты x и y либо объект player")
        if "target" in data:
            result["target"] = cls._point(data["target"], "target")
        if not any(k in result for k in ("player", "target", "map_name", "map_width_m", "map_height_m")):
            raise ValueError("В JSON нет обновляемых полей")
        return result

    def push_latest(self, data: dict[str, Any]) -> None:
        # Keep only the newest state if the game sends updates faster than the UI paints.
        try:
            self.updates.put_nowait(data)
        except queue.Full:
            try:
                self.updates.get_nowait()
            except queue.Empty:
                pass
            try:
                self.updates.put_nowait(data)
            except queue.Full:
                pass

    def start(self) -> None:
        self.server = ThreadingHTTPServer((API_HOST, API_PORT), self._handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


class ScreenshotAnalyzer:
    """Offline screenshot/video-frame marker review window."""

    def __init__(
        self,
        app: "MortarOverlayApp",
        image: Image.Image,
        source_path: Path | None = None,
        total_frames: int = 0,
        initial_roi: tuple[float, float, float, float] | None = None,
        initial_pick_role: str | None = None,
    ):
        self.app = app
        self.image = image.convert("RGB")
        self.source_path = source_path
        self.total_frames = max(0, int(total_frames))
        self.video_frame_index = 0
        self.video_reader = None
        self.video_fps = 30.0
        self.video_playing = False
        self.video_after_id = None
        self.video_frame_accumulator = 0.0
        self.fullscreen = False
        self.candidates: list[MarkerCandidate] = []
        self.filtered: list[MarkerCandidate] = []
        self.selected_index: int | None = None
        self.roi: tuple[float, float, float, float] | None = initial_roi
        self.pick_point_role: str | None = initial_pick_role if initial_pick_role in ("player", "target") else None
        self.manual_pick_marker: tuple[str, float, float] | None = None
        self.select_region_mode = False
        self.drag_start: tuple[float, float] | None = None
        self.scale = 1.0
        self.offset_x = 0.0
        self.offset_y = 0.0
        self.photo: ImageTk.PhotoImage | None = None

        self.win = tk.Toplevel(app.root)
        self.win.title("Распознавание маркеров — скриншот / запись")
        self.win.geometry("1420x920")
        self.win.minsize(1050, 700)
        self.win.configure(bg="#111827")
        self.win.transient(app.root)
        self.win.protocol("WM_DELETE_WINDOW", self.close)
        self.win.bind("<F11>", self._key_fullscreen)
        self.win.bind("<Escape>", self._key_escape)
        self.win.bind("<F8>", self._key_analyze)
        self.win.bind("<space>", self._key_play_pause)
        self.win.bind("<Left>", self._key_previous)
        self.win.bind("<Right>", self._key_next)

        if self.source_path and self.total_frames > 0 and VideoFrameReader is not None:
            try:
                self.video_reader = VideoFrameReader(str(self.source_path))
                self.video_fps = self.video_reader.fps
            except Exception as exc:
                messagebox.showwarning("Видео", f"Не удалось подготовить покадровое чтение: {exc}", parent=self.win)

        top = ttk.Frame(self.win)
        top.pack(fill="x", padx=12, pady=10)
        ttk.Label(top, text="Проверка распознавания", style="Header.TLabel").pack(side="left")
        ttk.Label(top, text="Локальные изображения и записи · F8 анализ · F11 полный экран", background="#111827", foreground="#9ca3af").pack(side="left", padx=14)
        ttk.Button(top, text="Полный экран (F11)", command=self.toggle_fullscreen).pack(side="right", padx=4)

        controls = ttk.Frame(self.win, style="Panel.TFrame")
        controls.pack(fill="x", padx=12, pady=(0, 8))
        ttk.Label(controls, text="Цвет маркера:").pack(side="left", padx=(10, 4), pady=8)
        self.color_var = tk.StringVar(value="Авто (4 цвета)")
        self.color_box = ttk.Combobox(controls, textvariable=self.color_var, state="readonly", width=22,
                                      values=("Авто (4 цвета)", "Жёлтый", "Зелёный", "Оранжевый", "Синий"))
        self.color_box.pack(side="left", padx=4)
        ttk.Label(controls, text="Мин. площадь:").pack(side="left", padx=(14, 4))
        self.min_area_var = tk.StringVar(value="18")
        ttk.Entry(controls, textvariable=self.min_area_var, width=5).pack(side="left", padx=4)
        ttk.Button(controls, text="Найти маркеры", command=self.detect).pack(side="left", padx=10, pady=5)
        self.region_button = ttk.Button(controls, text="Выделить область карты", command=self.toggle_region_mode)
        self.region_button.pack(side="left", padx=4, pady=5)
        ttk.Button(controls, text="Сбросить область", command=self.clear_region).pack(side="left", padx=4, pady=5)
        ttk.Button(controls, text="Автоподогнать область", command=self.autofit_region).pack(side="left", padx=4, pady=5)
        ttk.Button(controls, text="Найти границы карты", command=self.auto_detect_map_bounds).pack(side="left", padx=4, pady=5)

        content = ttk.Frame(self.win)
        content.pack(fill="both", expand=True, padx=12, pady=(0, 8))
        view_panel = ttk.Frame(content, style="Panel.TFrame")
        view_panel.pack(side="left", fill="both", expand=True, padx=(0, 8))
        self.canvas = tk.Canvas(view_panel, bg="#0b1220", highlightthickness=0, cursor="crosshair")
        self.canvas.pack(fill="both", expand=True, padx=6, pady=6)
        self.canvas.bind("<Configure>", lambda _e: self.render())
        self.canvas.bind("<ButtonPress-1>", self.canvas_press)
        self.canvas.bind("<B1-Motion>", self.canvas_drag)
        self.canvas.bind("<ButtonRelease-1>", self.canvas_release)

        side = ttk.Frame(content, style="Panel.TFrame", width=310)
        side.pack(side="right", fill="y")
        side.pack_propagate(False)
        ttk.Label(side, text="НАЙДЕННЫЕ КАНДИДАТЫ", style="Value.TLabel").pack(anchor="w", padx=10, pady=(10, 4))
        ttk.Label(side, text="Автоопределение может ошибиться. Надёжный запасной вариант — щёлкнуть по центру нужного значка на изображении.", style="Muted.TLabel", wraplength=285).pack(anchor="w", padx=10, pady=(0, 7))
        self.listbox = tk.Listbox(side, bg="#111827", fg="#e5e7eb", selectbackground="#2563eb", activestyle="dotbox",
                                  font=("Segoe UI", 9), height=18, exportselection=False)
        self.listbox.pack(fill="both", expand=True, padx=10, pady=4)
        self.listbox.bind("<<ListboxSelect>>", self.on_list_select)
        ttk.Button(side, text="Выбранный кандидат → игрок", command=lambda: self.apply_selected("player")).pack(fill="x", padx=10, pady=(8, 4))
        ttk.Button(side, text="Выбранный кандидат → цель", command=lambda: self.apply_selected("target")).pack(fill="x", padx=10, pady=4)
        ttk.Button(side, text="Авто: круг = игрок, булавка = цель", command=self.apply_auto).pack(fill="x", padx=10, pady=(4, 4))
        ttk.Separator(side).pack(fill="x", padx=10, pady=7)
        ttk.Label(side, text="РУЧНОЕ УКАЗАНИЕ ПО КЛИКУ", style="Value.TLabel").pack(anchor="w", padx=10, pady=(0, 4))
        ttk.Button(side, text="Указать МОЕГО игрока на скриншоте", command=lambda: self.enable_point_pick("player"), style="Accent.TButton").pack(fill="x", padx=10, pady=3)
        ttk.Button(side, text="Указать цель на скриншоте", command=lambda: self.enable_point_pick("target")).pack(fill="x", padx=10, pady=3)
        ttk.Button(side, text="Отменить выбор точки", command=self.cancel_point_pick).pack(fill="x", padx=10, pady=(2, 5))
        ttk.Button(side, text="Профиль PUBG Training — 2×2 км", command=self.apply_training_preset).pack(fill="x", padx=10, pady=(4, 4))
        ttk.Button(side, text="Использовать область как карту", command=self.use_region_as_map).pack(fill="x", padx=10, pady=(4, 10))

        footer = ttk.Frame(self.win, style="Panel.TFrame")
        footer.pack(fill="x", padx=12, pady=(0, 12))
        self.roi_label = ttk.Label(footer, text="Область карты определена автоматически" if self.roi else "Область карты не выделена", style="Muted.TLabel")
        self.roi_label.pack(side="left", padx=10, pady=8)
        self.result_label = ttk.Label(footer, text="Загрузите скриншот и нажмите «Найти маркеры».", style="Muted.TLabel")
        self.result_label.pack(side="right", padx=10, pady=8)

        if self.total_frames > 0:
            video_row = ttk.Frame(self.win, style="Panel.TFrame")
            video_row.pack(fill="x", padx=12, pady=(0, 8))
            ttk.Label(video_row, text=f"Запись: {self.total_frames} кадров · кадр:").pack(side="left", padx=10, pady=6)
            self.frame_var = tk.StringVar(value="0")
            ttk.Entry(video_row, textvariable=self.frame_var, width=8).pack(side="left", padx=4)
            ttk.Button(video_row, text="Загрузить", command=self.load_video_frame).pack(side="left", padx=3)
            ttk.Button(video_row, text="◀ Кадр", command=self.previous_frame).pack(side="left", padx=3)
            self.play_button = ttk.Button(video_row, text="▶ Воспроизвести", command=self.toggle_playback)
            self.play_button.pack(side="left", padx=3)
            ttk.Button(video_row, text="Кадр ▶", command=self.next_frame).pack(side="left", padx=3)
            ttk.Button(video_row, text="F8 · Анализ кадра", command=self.analyze_current_video_frame, style="Accent.TButton").pack(side="left", padx=8)
            self.frame_status = ttk.Label(video_row, text=f"0 / {max(0, self.total_frames - 1)}", style="Muted.TLabel")
            self.frame_status.pack(side="right", padx=10)

        self.detect()
        if self.roi is not None:
            l, t, r, b = self.roi
            self.roi_label.configure(text=f"Область карты: {r-l:.0f}×{b-t:.0f} px · автоопределение")
        if self.pick_point_role:
            role_label = "игрока" if self.pick_point_role == "player" else "цели"
            self.result_label.configure(text=f"Автоимпорт: кликни по центру значка {role_label} на изображении.")
            self.canvas.configure(cursor="crosshair")
        self.win.after(120, self.render)

    def _key_fullscreen(self, _event=None):
        self.toggle_fullscreen()
        return "break"

    def _key_escape(self, _event=None):
        if self.fullscreen:
            self.toggle_fullscreen(False)
        return "break"

    def _key_analyze(self, _event=None):
        if self.total_frames > 0:
            self.analyze_current_video_frame()
            return "break"
        return None

    def _key_play_pause(self, _event=None):
        if self.total_frames > 0:
            self.toggle_playback()
            return "break"
        return None

    def _key_previous(self, _event=None):
        if self.total_frames > 0 and not self.video_playing:
            self.previous_frame()
            return "break"
        return None

    def _key_next(self, _event=None):
        if self.total_frames > 0 and not self.video_playing:
            self.next_frame()
            return "break"
        return None

    def toggle_fullscreen(self, value=None):
        if value is None:
            self.fullscreen = not self.fullscreen
        else:
            self.fullscreen = bool(value)
        try:
            self.win.attributes("-fullscreen", self.fullscreen)
        except tk.TclError:
            self.fullscreen = False
        return "break"

    def toggle_playback(self):
        if self.video_reader is None:
            messagebox.showinfo("Видео", "Покадровое управление недоступно. Проверьте, что файл записи открывается через OpenCV.", parent=self.win)
            return
        self.video_playing = not self.video_playing
        self.video_frame_accumulator = 0.0
        self.play_button.configure(text="Ⅱ Пауза" if self.video_playing else "▶ Воспроизвести")
        if self.video_playing:
            self._schedule_video_tick()
        elif self.video_after_id:
            try:
                self.win.after_cancel(self.video_after_id)
            except tk.TclError:
                pass
            self.video_after_id = None

    def _schedule_video_tick(self):
        if not self.video_playing or not self.win.winfo_exists():
            return
        interval = max(20, int(1000 / min(max(self.video_fps, 1.0), 20.0)))
        self.video_after_id = self.win.after(interval, self._video_tick)

    def _video_tick(self, _unused_step: int = 1):
        self.video_after_id = None
        if not self.video_playing:
            return
        # Render at no more than 20 FPS while preserving the source recording speed.
        interval_ms = max(20, int(1000 / min(max(self.video_fps, 1.0), 20.0)))
        self.video_frame_accumulator += self.video_fps * interval_ms / 1000.0
        step = int(self.video_frame_accumulator)
        self.video_frame_accumulator -= step
        if step > 0:
            next_index = self.video_frame_index + step
            if next_index >= self.total_frames:
                self.video_playing = False
                self.play_button.configure(text="▶ Воспроизвести")
                return
            try:
                self._show_video_frame(next_index, run_detection=False)
            except Exception as exc:
                self.video_playing = False
                self.play_button.configure(text="▶ Воспроизвести")
                self.result_label.configure(text=f"Ошибка воспроизведения: {exc}")
                return
        self._schedule_video_tick()

    def previous_frame(self):
        self.pause_video()
        self._show_video_frame(max(0, self.video_frame_index - 1), run_detection=True)

    def next_frame(self):
        self.pause_video()
        self._show_video_frame(min(self.total_frames - 1, self.video_frame_index + 1), run_detection=True)

    def pause_video(self):
        if self.video_playing:
            self.video_playing = False
            self.play_button.configure(text="▶ Воспроизвести")
        if self.video_after_id:
            try:
                self.win.after_cancel(self.video_after_id)
            except tk.TclError:
                pass
            self.video_after_id = None

    def _show_video_frame(self, index: int, run_detection: bool = True):
        if self.video_reader is None:
            raise ValueError("Не удалось открыть видеозапись для покадрового чтения.")
        old_size = (self.image.width, self.image.height)
        new_image = self.video_reader.read(index).convert("RGB")
        self.image = new_image
        self.video_frame_index = int(index)
        self.frame_var.set(str(self.video_frame_index))
        if hasattr(self, "frame_status"):
            self.frame_status.configure(text=f"{self.video_frame_index} / {max(0, self.total_frames - 1)} · {self.video_frame_index / max(self.video_fps, 1):.1f} сек")
        if old_size != (self.image.width, self.image.height):
            self.roi = None
            self.roi_label.configure(text="Размер кадра изменился: область карты нужно определить повторно")
        if run_detection:
            self.detect()
        else:
            self.render()

    def analyze_current_video_frame(self):
        """Analyze a paused frame from a local recording, then show map coordinates."""
        if self.total_frames <= 0 or self.source_path is None:
            return
        self.pause_video()
        try:
            self.detect()
            if self.roi is None:
                self.result_label.configure(text="Калибровка нужна один раз: нажмите «Найти границы карты», проверьте зелёную рамку и повторите F8.")
                return
            left, top, right, bottom = self.roi
            map_w, map_h = self.app._parse_dimensions()
            ratio_error = abs(((right-left)/(bottom-top)) / (map_w/map_h) - 1.0)
            if ratio_error > 0.05:
                self.result_label.configure(text=f"Калибровка не подходит ({ratio_error:.1%}): проверьте зелёную рамку.")
                return
            players = [c for c in self.filtered if c.kind == "player"]
            targets = [c for c in self.filtered if c.kind == "target"]
            if not players or not targets:
                self.result_label.configure(text=f"Кадр {self.video_frame_index}: игрок или цель не найдены. Поставьте паузу на кадре с картой и маркерами.")
                return
            player = max(players, key=lambda c: (c.confidence, c.area))
            target = max(targets, key=lambda c: (c.confidence, c.area))

            def to_world(candidate):
                wx = (candidate.x - left) / (right-left) * map_w
                wy = (bottom - candidate.y) / (bottom-top) * map_h
                return {"x": float(wx), "y": float(wy)}

            self.app.player = to_world(player)
            self.app.target = to_world(target)
            self.app.player_live = False
            self.app._draw_map()
            self.app._set_status("Координаты рассчитаны по кадру локальной видеозаписи.")
            px, py = self.app.player["x"], self.app.player["y"]
            tx, ty = self.app.target["x"], self.app.target["y"]
            dx, dy = tx-px, ty-py
            distance = math.hypot(dx, dy)
            self.result_label.configure(
                text=(f"Игрок ({px:.0f}, {py:.0f}) · цель ({tx:.0f}, {ty:.0f}) · "
                      f"ΔX {dx:+.0f} · ΔY {dy:+.0f} · расстояние {distance:.0f} м")
            )
            self.render()
        except Exception as exc:
            self.result_label.configure(text=f"Не удалось рассчитать координаты: {exc}")

    def close(self):
        self.pause_video()
        if self.video_reader is not None:
            self.video_reader.release()
            self.video_reader = None
        try:
            self.win.destroy()
        except tk.TclError:
            pass

    def _visible_candidates(self) -> list[MarkerCandidate]:
        if self.roi is None:
            return self.candidates
        l, t, r, b = self.roi
        return [c for c in self.candidates if l <= c.x <= r and t <= c.y <= b]

    def detect(self):
        try:
            min_area = int(self.min_area_var.get())
            if min_area < 5 or min_area > 1000:
                raise ValueError
        except ValueError:
            messagebox.showerror("Порог распознавания", "Минимальная площадь должна быть числом от 5 до 1000 px.", parent=self.win)
            return
        try:
            self.candidates = detect_markers(self.image, self.color_var.get(), min_area=min_area)
        except Exception as exc:
            messagebox.showerror("Распознавание", str(exc), parent=self.win)
            return
        self._refresh_candidates()
        self.result_label.configure(text=f"Найдено кандидатов: {len(self.filtered)} · источник: {self.image.width}×{self.image.height}")
        self.render()

    def _refresh_candidates(self):
        self.filtered = self._visible_candidates()
        self.listbox.delete(0, tk.END)
        for i, candidate in enumerate(self.filtered, start=1):
            label = {"player": "круг/игрок", "target": "булавка/цель", "other": "неопределённая форма"}.get(candidate.kind, candidate.kind)
            self.listbox.insert(tk.END, f"#{i}  {label} · {candidate.color} · ({candidate.x:.0f}, {candidate.y:.0f}) · {candidate.confidence:.0%}")
        if self.filtered:
            best = next((i for i, c in enumerate(self.filtered) if c.kind in ("player", "target")), 0)
            self.selected_index = best
            self.listbox.selection_set(best)
        else:
            self.selected_index = None
        self.render()

    def on_list_select(self, _event=None):
        selection = self.listbox.curselection()
        self.selected_index = int(selection[0]) if selection else None
        self.render()

    def toggle_region_mode(self):
        self.select_region_mode = not self.select_region_mode
        self.region_button.configure(text="Перетащите рамку…" if self.select_region_mode else "Выделить область карты")
        self.canvas.configure(cursor="crosshair" if self.select_region_mode else "hand2")

    def clear_region(self):
        self.roi = None
        self.roi_label.configure(text="Область карты не выделена")
        self._refresh_candidates()

    def enable_point_pick(self, role: str):
        """Arm one-click placement of a world point from the screenshot preview."""
        if role not in ("player", "target"):
            return
        if self.roi is None:
            messagebox.showinfo(
                "Сначала нужна рамка карты",
                "Нажми «Найти границы карты» и проверь зелёную рамку. После этого можно будет щёлкнуть по значку игрока или цели.",
                parent=self.win,
            )
            return
        self.pick_point_role = role
        self.select_region_mode = False
        self.region_button.configure(text="Выделить область карты")
        self.canvas.configure(cursor="crosshair")
        role_label = "твоего персонажа" if role == "player" else "цели"
        self.result_label.configure(text=f"Режим выбора: щёлкни один раз точно по центру маркера {role_label} на изображении.")

    def cancel_point_pick(self):
        self.pick_point_role = None
        self.canvas.configure(cursor="hand2")
        self.result_label.configure(text="Ручной выбор отменён. Можно выбрать кандидата или включить выбор кликом.")

    def canvas_press(self, event):
        if self.select_region_mode:
            self.drag_start = (event.x, event.y)
            return
        if self.pick_point_role:
            image_x, image_y = self._canvas_to_image(event.x, event.y)
            if not (0 <= image_x < self.image.width and 0 <= image_y < self.image.height):
                self.result_label.configure(text="Кликни внутри изображения, по центру цветного маркера.")
                return
            if self.roi is None or not (self.roi[0] <= image_x <= self.roi[2] and self.roi[1] <= image_y <= self.roi[3]):
                self.result_label.configure(text="Эта точка вне зелёной рамки карты. Кликни по маркеру внутри рамки.")
                return
            role = self.pick_point_role
            try:
                self.app.apply_recognized_screen_point(role, image_x, image_y, self.roi)
                self.manual_pick_marker = (role, image_x, image_y)
                self.pick_point_role = None
                self.canvas.configure(cursor="hand2")
                label = "игрока" if role == "player" else "цели"
                suffix = ""
                if self.app.player and self.app.target:
                    dx = self.app.target["x"] - self.app.player["x"]
                    dy = self.app.target["y"] - self.app.player["y"]
                    suffix = f" · расстояние {math.hypot(dx, dy):.0f} м"
                world = self.app.player if role == "player" else self.app.target
                self.result_label.configure(text=f"Точка {label} задана вручную: ({world['x']:.0f}, {world['y']:.0f}){suffix}")
                self.render()
            except Exception as exc:
                self.result_label.configure(text=f"Не удалось установить точку: {exc}")
            return
        # Without manual-placement mode, a click selects the nearest detected candidate.
        if self.filtered:
            ix, iy = self._canvas_to_image(event.x, event.y)
            nearest_idx = min(range(len(self.filtered)), key=lambda i: (self.filtered[i].x - ix) ** 2 + (self.filtered[i].y - iy) ** 2)
            candidate = self.filtered[nearest_idx]
            if (candidate.x - ix) ** 2 + (candidate.y - iy) ** 2 <= (24 / max(self.scale, 0.05)) ** 2:
                self.selected_index = nearest_idx
                self.listbox.selection_clear(0, tk.END)
                self.listbox.selection_set(nearest_idx)
                self.render()

    def canvas_drag(self, event):
        if self.select_region_mode and self.drag_start:
            self.render(preview_rect=(self.drag_start[0], self.drag_start[1], event.x, event.y))

    def canvas_release(self, event):
        if not (self.select_region_mode and self.drag_start):
            return
        sx, sy = self.drag_start
        self.drag_start = None
        x1, y1 = self._canvas_to_image(sx, sy)
        x2, y2 = self._canvas_to_image(event.x, event.y)
        left, right = sorted((max(0.0, min(self.image.width, x1)), max(0.0, min(self.image.width, x2))))
        top, bottom = sorted((max(0.0, min(self.image.height, y1)), max(0.0, min(self.image.height, y2))))
        if right - left < 30 or bottom - top < 30:
            messagebox.showinfo("Область карты", "Выдели прямоугольник побольше, охватывающий игровую карту целиком.", parent=self.win)
            self.toggle_region_mode()
            return
        self.roi = (left, top, right, bottom)
        original_size = (right - left, bottom - top)
        fitted = self._fit_roi_to_map_aspect(max_deviation=0.25, silent=True)
        roi_w, roi_h = self.roi[2] - self.roi[0], self.roi[3] - self.roi[1]
        if fitted:
            self.roi_label.configure(
                text=(f"Автоподгонка: {original_size[0]:.0f}×{original_size[1]:.0f} → "
                      f"{roi_w:.0f}×{roi_h:.0f} px · проверь рамку")
            )
        else:
            try:
                map_w, map_h = self.app._parse_dimensions()
                ratio_error = abs((roi_w / roi_h) / (map_w / map_h) - 1.0)
            except Exception:
                ratio_error = 1.0
            suffix = " · нажми «Автоподогнать область»" if ratio_error > 0.05 else ""
            self.roi_label.configure(
                text=(f"Область: {roi_w:.0f}×{roi_h:.0f} px · "
                      f"масштаб: {self.app.map_width_var.get()}×{self.app.map_height_var.get()} м{suffix}")
            )
        self.toggle_region_mode()
        self._refresh_candidates()

    def _fit_roi_to_map_aspect(self, max_deviation: float = 0.35, silent: bool = False) -> bool:
        """Center-crop a rough ROI to the map's required aspect ratio.

        The user can draw an approximate rectangle; small aspect-ratio errors are
        corrected automatically instead of requiring pixel-perfect dragging.
        Coordinates are clamped to the screenshot boundaries.
        """
        if self.roi is None:
            if not silent:
                messagebox.showinfo("Автоподгонка", "Сначала примерно выдели игровую область карты.", parent=self.win)
            return False
        left, top, right, bottom = self.roi
        width, height = right - left, bottom - top
        if width < 30 or height < 30:
            if not silent:
                messagebox.showwarning("Автоподгонка", "Выделенная область слишком мала.", parent=self.win)
            return False
        try:
            map_w, map_h = self.app._parse_dimensions()
        except ValueError as exc:
            if not silent:
                messagebox.showerror("Размер карты", str(exc), parent=self.win)
            return False
        wanted = map_w / map_h
        current = width / height
        deviation = abs(current / wanted - 1.0)
        if deviation <= 0.05:
            if not silent:
                messagebox.showinfo("Автоподгонка", "Пропорции уже подходят — менять область не нужно.", parent=self.win)
            return False
        if deviation > max_deviation:
            if not silent:
                messagebox.showwarning(
                    "Слишком большая разница",
                    "Рамка слишком сильно отличается от пропорций карты. "
                    "Сначала примерно обведи саму игровую область, не включая боковые панели.",
                    parent=self.win,
                )
            return False

        # Keep the shorter dimension and trim the longer one symmetrically.
        # For a square map and a 980×1080 selection this becomes 980×980.
        if current > wanted:
            new_width = height * wanted
            cx = (left + right) / 2.0
            left, right = cx - new_width / 2.0, cx + new_width / 2.0
        else:
            new_height = width / wanted
            cy = (top + bottom) / 2.0
            top, bottom = cy - new_height / 2.0, cy + new_height / 2.0

        # Floating-point guard: do not let the adjusted rectangle escape the image.
        if left < 0:
            right -= left
            left = 0.0
        if top < 0:
            bottom -= top
            top = 0.0
        if right > self.image.width:
            shift = right - self.image.width
            left -= shift
            right = float(self.image.width)
        if bottom > self.image.height:
            shift = bottom - self.image.height
            top -= shift
            bottom = float(self.image.height)
        left, top = max(0.0, left), max(0.0, top)
        right, bottom = min(float(self.image.width), right), min(float(self.image.height), bottom)
        self.roi = (left, top, right, bottom)
        self._refresh_candidates()
        if not silent:
            self.roi_label.configure(text=f"Автоподгонка выполнена: {right-left:.0f}×{bottom-top:.0f} px · проверь зелёную рамку")
            messagebox.showinfo(
                "Автоподгонка выполнена",
                f"Рамка автоматически подогнана по центру: {right-left:.0f}×{bottom-top:.0f} px.\n\n"
                "Проверь, что зелёная рамка не срезала края игровой карты.",
                parent=self.win,
            )
        return True

    def auto_detect_map_bounds(self):
        """Find the in-game map viewport from strong rectangular image boundaries."""
        if detect_map_viewport is None:
            messagebox.showerror(
                "Распознавание границ",
                "Модуль распознавания не загружен. Проверь установку OpenCV и перезапусти приложение.",
                parent=self.win,
            )
            return
        try:
            map_w, map_h = self.app._parse_dimensions()
            detected = detect_map_viewport(self.image, expected_aspect=map_w / map_h)
        except Exception as exc:
            messagebox.showerror("Распознавание границ", str(exc), parent=self.win)
            return
        if detected is None:
            messagebox.showwarning(
                "Границы не найдены",
                "Не удалось уверенно определить четыре границы игрового поля на этом изображении.\n\n"
                "Попробуй скриншот, где видны края панели карты. Если рамки нет, выдели область приблизительно "
                "и используй «Автоподогнать область». Программа не будет угадывать границы при слабом сигнале.",
                parent=self.win,
            )
            return

        self.roi, confidence = detected
        left, top, right, bottom = self.roi
        roi_w, roi_h = right - left, bottom - top
        signal = "высокий" if confidence >= 0.80 else "средний"
        self._refresh_candidates()
        self.roi_label.configure(
            text=(f"Границы найдены: {roi_w:.0f}×{roi_h:.0f} px · "
                  f"сигнал {signal} · проверь зелёную рамку")
        )
        self.result_label.configure(
            text=f"Автопоиск границ завершён · найдено кандидатов внутри области: {len(self.filtered)}"
        )
        self.render()
        messagebox.showinfo(
            "Границы карты найдены",
            f"Автоматически найдена прямоугольная область: {roi_w:.0f}×{roi_h:.0f} px.\n"
            f"Сила сигнала обнаружения: {signal}.\n\n"
            "Проверь зелёную рамку: она должна совпадать с краями игровой карты, а не захватывать боковые панели. "
            "После проверки можешь назначить игрока и цель.",
            parent=self.win,
        )

    def autofit_region(self):
        """Button action: correct a rough selection without pixel-perfect dragging."""
        changed = self._fit_roi_to_map_aspect(max_deviation=0.35, silent=False)
        if changed:
            self.render()

    def _canvas_to_image(self, x: float, y: float) -> tuple[float, float]:
        return ((x - self.offset_x) / self.scale, (y - self.offset_y) / self.scale)

    def render(self, preview_rect=None):
        if not hasattr(self, "canvas") or not self.canvas.winfo_exists():
            return
        cw = max(1, self.canvas.winfo_width())
        ch = max(1, self.canvas.winfo_height())
        scale = min((cw - 20) / self.image.width, (ch - 20) / self.image.height)
        scale = max(0.05, min(1.0, scale))
        self.scale = scale
        w = max(1, int(self.image.width * scale))
        h = max(1, int(self.image.height * scale))
        self.offset_x = (cw - w) / 2
        self.offset_y = (ch - h) / 2
        resized = self.image.resize((w, h), Image.Resampling.LANCZOS)
        self.photo = ImageTk.PhotoImage(resized)
        self.canvas.delete("all")
        self.canvas.create_image(self.offset_x, self.offset_y, image=self.photo, anchor="nw")
        if self.roi:
            l, t, r, b = self.roi
            self.canvas.create_rectangle(self.offset_x + l * scale, self.offset_y + t * scale,
                                         self.offset_x + r * scale, self.offset_y + b * scale,
                                         outline="#22c55e", width=2, dash=(7, 3))
        for i, candidate in enumerate(self.filtered):
            x, y, bw, bh = candidate.box
            color = "#22c55e" if candidate.kind == "player" else "#f59e0b" if candidate.kind == "target" else "#38bdf8"
            self.canvas.create_rectangle(self.offset_x + x * scale, self.offset_y + y * scale,
                                         self.offset_x + (x + bw) * scale, self.offset_y + (y + bh) * scale,
                                         outline=color, width=2)
            cx = self.offset_x + candidate.x * scale
            cy = self.offset_y + candidate.y * scale
            radius = 8 if i != self.selected_index else 12
            self.canvas.create_oval(cx-radius, cy-radius, cx+radius, cy+radius, outline=color, width=3)
            self.canvas.create_text(cx + 10, cy - 10, text=str(i + 1), fill="#ffffff", anchor="sw",
                                    font=("Segoe UI", 10, "bold"))
        if self.manual_pick_marker:
            _role, mx, my = self.manual_pick_marker
            cx = self.offset_x + mx * scale
            cy = self.offset_y + my * scale
            self.canvas.create_line(cx - 13, cy, cx + 13, cy, fill="#ffffff", width=2)
            self.canvas.create_line(cx, cy - 13, cx, cy + 13, fill="#ffffff", width=2)
            self.canvas.create_oval(cx - 8, cy - 8, cx + 8, cy + 8, outline="#ffffff", width=2)
        if preview_rect:
            self.canvas.create_rectangle(*preview_rect, outline="#f8fafc", width=2, dash=(5, 3))

    def _validate_roi_calibration(self, action: str) -> bool:
        if self.roi is None:
            messagebox.showinfo("Нужна область карты", "Сначала нажмите «Выделить область карты» и обведите только игровое поле карты.", parent=self.win)
            return False
        left, top, right, bottom = self.roi
        roi_w, roi_h = right - left, bottom - top
        try:
            map_w, map_h = self.app._parse_dimensions()
        except ValueError as exc:
            messagebox.showerror("Размер карты", str(exc), parent=self.win)
            return False
        pixel_ratio = roi_w / roi_h
        world_ratio = map_w / map_h
        ratio_error = abs(pixel_ratio / world_ratio - 1.0)
        if ratio_error > 0.05:
            messagebox.showwarning(
                "Неверно выделена область карты",
                f"Выделение: {roi_w:.0f}×{roi_h:.0f} px (соотношение {pixel_ratio:.3f}).\n"
                f"Размер карты: {map_w:.0f}×{map_h:.0f} м (соотношение {world_ratio:.3f}).\n\n"
                "Эти пропорции отличаются более чем на 5%. Не нужно подгонять рамку вручную до пикселя: "
                "нажми «Автоподогнать область», затем проверь зелёную рамку. "
                "Если она срезает саму карту, выдели область чуть точнее и повтори.",
                parent=self.win,
            )
            return False
        return True

    def apply_training_preset(self):
        """Set the nominal PUBG Training map extent (2 × 2 km)."""
        self.app._apply_training_profile()
        self.roi_label.configure(text="Профиль Training: 2000×2000 м · выдели заново только квадратное поле карты")
        self.result_label.configure(text="Размер Training установлен: 2×2 км. Область выделения сброшена.")
        self.roi = None
        self._refresh_candidates()

    def _candidate_to_world_roi(self, candidate: MarkerCandidate):
        if self.roi is None:
            raise ValueError("Сначала нажмите «Выделить область карты» и обведите всю игровую карту.")
        return self.roi

    def apply_selected(self, role: str):
        if self.selected_index is None or self.selected_index >= len(self.filtered):
            messagebox.showinfo("Кандидат не выбран", "Выберите найденный маркер в списке или щёлкните по нему на изображении.", parent=self.win)
            return
        candidate = self.filtered[self.selected_index]
        if not self._validate_roi_calibration("apply"):
            return
        try:
            self.app.apply_recognized_screen_point(role, candidate.x, candidate.y, self._candidate_to_world_roi(candidate))
            self.result_label.configure(text=f"Точка {('игрока' if role == 'player' else 'цели')} передана в калькулятор.")
        except Exception as exc:
            messagebox.showerror("Не удалось перенести точку", str(exc), parent=self.win)

    def use_region_as_map(self):
        if not self._validate_roi_calibration("crop"):
            return
        left, top, right, bottom = self.roi
        crop = self.image.crop((int(left), int(top), int(right), int(bottom))).convert("RGB")
        if crop.width < 30 or crop.height < 30:
            messagebox.showerror("Область слишком мала", "Выдели всю игровую карту, а не маленький фрагмент.", parent=self.win)
            return
        self.app._set_map_image(crop, None)
        self.result_label.configure(text="Выделенная область установлена как карта в главном окне.")

    def apply_auto(self):
        if not self._validate_roi_calibration("auto"):
            return
        players = [c for c in self.filtered if c.kind == "player"]
        targets = [c for c in self.filtered if c.kind == "target"]
        if not players or not targets:
            messagebox.showinfo("Не найдены обе точки", "Алгоритм не смог уверенно найти и круглый маркер игрока, и булавку цели. Выбери кандидатов вручную или попробуй другой цвет.", parent=self.win)
            return
        player = max(players, key=lambda c: (c.confidence, c.area))
        target = max(targets, key=lambda c: (c.confidence, c.area))
        try:
            self.app.apply_recognized_screen_point("player", player.x, player.y, self.roi)
            self.app.apply_recognized_screen_point("target", target.x, target.y, self.roi)
            self.result_label.configure(text=f"Авто: игрок {player.color}, цель {target.color}. Проверь результат на карте.")
        except Exception as exc:
            messagebox.showerror("Не удалось применить распознавание", str(exc), parent=self.win)

    def load_video_frame(self):
        if not self.source_path or self.total_frames <= 0:
            return
        try:
            index = int(self.frame_var.get())
            if index < 0 or index >= self.total_frames:
                raise ValueError
            self.pause_video()
            self._show_video_frame(index, run_detection=True)
        except ValueError:
            messagebox.showerror("Номер кадра", f"Укажи номер от 0 до {self.total_frames - 1}.", parent=self.win)
        except Exception as exc:
            messagebox.showerror("Видео", str(exc), parent=self.win)


class MortarOverlayApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("Map Range Overlay 1.7.8 — улучшенное распознавание")
        self.root.geometry("1280x820")
        self.root.minsize(900, 620)
        self.root.configure(bg="#111827")

        self.map_image: Image.Image | None = None
        self.map_photo: ImageTk.PhotoImage | None = None
        self.map_path: Path | None = None
        self.map_name = "Без карты"
        self.map_width_var = tk.StringVar(value="8000")
        self.map_height_var = tk.StringVar(value="8000")
        self.mode_var = tk.StringVar(value="target")
        self.topmost_var = tk.BooleanVar(value=True)
        self.grid_var = tk.BooleanVar(value=True)
        self.minor_grid_var = tk.BooleanVar(value=True)
        self.player: dict[str, float] | None = None
        self.target: dict[str, float] | None = None
        self.player_live = False
        self.last_api_time: float | None = None
        self.api_queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        self.receiver = StateReceiver(self.api_queue)
        self.canvas_rect = (0.0, 0.0, 0.0, 0.0)
        self.view_zoom = 1.0
        self.view_pan_x = 0.0
        self.view_pan_y = 0.0
        self._pan_start: tuple[float, float, float, float] | None = None
        self._resize_job: str | None = None

        saved_capture_dir = self._read_capture_settings()
        self.capture_watch_dir: Path | None = saved_capture_dir
        self.capture_folder_var = tk.StringVar(
            value=str(saved_capture_dir) if saved_capture_dir else "Папка снимков NVIDIA не выбрана"
        )
        self.auto_import_var = tk.BooleanVar(value=False)
        self.capture_seen: dict[Path, tuple[int, int]] = {}
        self.capture_pending: dict[Path, tuple[tuple[int, int], int]] = {}
        self.capture_result_queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=2)
        self.capture_worker_busy = False
        self.last_capture_path: Path | None = None
        self.last_capture_roi: tuple[float, float, float, float] | None = None

        self._setup_style()
        self._build_ui()
        self.receiver.start()
        self._schedule_api_poll()
        self._schedule_capture_watch()
        self._set_status(f"API готов: http://{API_HOST}:{API_PORT}/state")
        self.root.attributes("-topmost", True)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<Configure>", self._on_resize)
        self.root.bind("<Control-r>", lambda _event: self._analyze_current_image())

    def _read_capture_settings(self) -> Path | None:
        try:
            if CAPTURE_SETTINGS.is_file():
                data = json.loads(CAPTURE_SETTINGS.read_text(encoding="utf-8"))
                raw = data.get("nvidia_capture_folder") if isinstance(data, dict) else None
                if raw:
                    folder = Path(raw).expanduser()
                    if folder.is_dir():
                        return folder
        except Exception:
            pass
        return None

    def _save_capture_settings(self) -> None:
        try:
            payload = {"nvidia_capture_folder": str(self.capture_watch_dir) if self.capture_watch_dir else ""}
            CAPTURE_SETTINGS.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            self._set_status(f"Не удалось сохранить папку NVIDIA: {exc}")

    def _capture_files(self) -> list[Path]:
        """Find NVIDIA images in the selected folder and its subfolders."""
        folder = self.capture_watch_dir
        if folder is None or not folder.is_dir():
            return []
        found: list[Path] = []
        try:
            # NVIDIA may create a title-specific subfolder (for example PUBG),
            # so search recursively rather than only in the selected directory.
            for path in folder.rglob("*"):
                try:
                    if path.is_file() and path.suffix.lower() in IMAGE_EXTENSIONS:
                        found.append(path)
                except OSError:
                    continue
        except OSError:
            return []
        return found

    @staticmethod
    def _capture_signature(path: Path) -> tuple[int, int] | None:
        try:
            stat = path.stat()
            return (int(stat.st_size), int(stat.st_mtime_ns))
        except OSError:
            return None

    def _choose_capture_folder(self):
        initial = str(self.capture_watch_dir) if self.capture_watch_dir and self.capture_watch_dir.is_dir() else str(Path.home())
        chosen = filedialog.askdirectory(
            parent=self.root,
            title="Выберите папку, в которую NVIDIA сохраняет скриншоты",
            initialdir=initial,
        )
        if not chosen:
            return
        self.capture_watch_dir = Path(chosen)
        self.capture_folder_var.set(str(self.capture_watch_dir))
        self.capture_pending.clear()
        self.capture_seen.clear()
        self._save_capture_settings()
        files = self._capture_files()
        if self.auto_import_var.get():
            self._prime_capture_watch()
        self._set_status(
            f"Папка выбрана: найдено изображений {len(files)} (включая подпапки). "
            "Нажми «Обработать последний снимок» для проверки или включи автоимпорт перед следующим снимком NVIDIA."
        )
        if self.auto_import_var.get() and files:
            self._import_latest_capture()

    def _prime_capture_watch(self) -> list[Path]:
        self.capture_seen.clear()
        self.capture_pending.clear()
        files = self._capture_files()
        for path in files:
            signature = self._capture_signature(path)
            if signature is not None:
                self.capture_seen[path] = signature
        return files

    def _start_capture_analysis(self, path: Path, signature: tuple[int, int] | None = None) -> bool:
        """Start image recognition for one already-saved NVIDIA screenshot."""
        if self.capture_worker_busy:
            self._set_status("Предыдущий снимок ещё анализируется. Подожди завершения или повтори попытку.")
            return False
        if not path.is_file() or path.suffix.lower() not in IMAGE_EXTENSIONS:
            self._set_status(f"Это не поддерживаемое изображение: {path}")
            return False
        try:
            map_w, map_h = self._parse_dimensions()
        except ValueError as exc:
            self._set_status(f"Проверь размер карты: {exc}")
            return False
        if abs(map_w - 2000.0) > 0.1 or abs(map_h - 2000.0) > 0.1:
            self._set_status("Перед обработкой скриншота PUBG Training нажми «PUBG Training · 2×2 км».")
            return False
        if signature is None:
            signature = self._capture_signature(path)
        if signature is not None:
            self.capture_seen[path] = signature
        self.capture_pending.pop(path, None)
        self.capture_worker_busy = True
        self.live_label.configure(text=f"Обрабатывается снимок: {path.name}")
        self._set_status(f"Загружаю последний снимок NVIDIA: {path}")
        threading.Thread(
            target=self._capture_analysis_worker,
            args=(path, map_w, map_h),
            daemon=True,
        ).start()
        return True

    def _import_latest_capture(self):
        """Manual fallback: process the newest existing image, even if it predates auto-import."""
        if self.capture_watch_dir is None or not self.capture_watch_dir.is_dir():
            messagebox.showinfo(
                "Папка снимков не выбрана",
                "Сначала нажми «Папка снимков NVIDIA…» и выбери папку Видео\\NVIDIA\\PUBG (или ту папку, которую показывает NVIDIA Gallery → Открыть расположение файла).",
                parent=self.root,
            )
            return
        files = self._capture_files()
        if not files:
            self.live_label.configure(text="В выбранной папке изображения не найдены.")
            self._set_status(
                f"В папке и её подпапках нет PNG/JPG/WEBP/BMP/TIF: {self.capture_watch_dir}. "
                "Проверь папку через NVIDIA Gallery → Открыть расположение файла."
            )
            return
        try:
            latest = max(files, key=lambda item: item.stat().st_mtime_ns)
        except (OSError, ValueError):
            self._set_status("Не удалось определить последний снимок. Проверь доступ к папке NVIDIA.")
            return
        signature = self._capture_signature(latest)
        if signature is None or signature[0] <= 1024:
            self._set_status(f"Файл снимка ещё не готов или слишком мал: {latest}")
            return
        self._start_capture_analysis(latest, signature)

    def _correct_last_player_from_capture(self):
        """Reopen the most recent NVIDIA screenshot and ask for one manual player click."""
        if not self.last_capture_path or not self.last_capture_path.is_file() or self.last_capture_roi is None:
            messagebox.showinfo(
                "Нет обработанного снимка",
                "Сначала обработай скриншот NVIDIA. После этого здесь можно будет исправить маркер игрока одним кликом.",
                parent=self.root,
            )
            return
        try:
            with Image.open(self.last_capture_path) as opened:
                image = opened.convert("RGB")
            ScreenshotAnalyzer(
                self,
                image,
                source_path=self.last_capture_path,
                initial_roi=self.last_capture_roi,
                initial_pick_role="player",
            )
        except Exception as exc:
            messagebox.showerror("Не удалось открыть снимок", str(exc), parent=self.root)

    def _toggle_capture_watch(self):
        if self.auto_import_var.get():
            if self.capture_watch_dir is None or not self.capture_watch_dir.is_dir():
                self.auto_import_var.set(False)
                messagebox.showinfo(
                    "Папка NVIDIA не выбрана",
                    "Сначала нажми «Папка снимков NVIDIA…» и выбери папку через NVIDIA Gallery → Открыть расположение файла.",
                    parent=self.root,
                )
                return
            try:
                map_w, map_h = self._parse_dimensions()
            except ValueError as exc:
                self.auto_import_var.set(False)
                messagebox.showerror("Размер карты", str(exc), parent=self.root)
                return
            if abs(map_w - 2000.0) > 0.1 or abs(map_h - 2000.0) > 0.1:
                self.auto_import_var.set(False)
                messagebox.showinfo(
                    "Сначала выбери профиль карты",
                    "Для автоматического импорта Training сначала нажми «PUBG Training · 2×2 км». Это не даст приложению пересчитать координаты по неверному масштабу.",
                    parent=self.root,
                )
                return
            files = self._prime_capture_watch()
            if files:
                # Immediately import the latest existing file once. This makes setup
                # work even when the screenshot was saved before enabling the watcher.
                self._set_status(
                    f"Автоимпорт включён. Найдено изображений: {len(files)}. Загружаю последний снимок."
                )
                self._import_latest_capture()
            else:
                self._set_status(
                    f"Автоимпорт включён для {self.capture_watch_dir}, но изображений пока нет. "
                    "Сделай снимок NVIDIA (Alt+F1); приложение проверяет папку и подпапки каждые 0,35 с."
                )
        else:
            self.capture_pending.clear()
            self._set_status("Автоимпорт скриншотов NVIDIA выключен.")

    def _schedule_capture_watch(self):
        self._poll_capture_results()
        if self.auto_import_var.get() and self.capture_watch_dir and self.capture_watch_dir.is_dir():
            self._poll_capture_folder()
        self.root.after(350, self._schedule_capture_watch)

    def _poll_capture_folder(self):
        if self.capture_worker_busy:
            return
        candidates: list[tuple[int, Path, tuple[int, int]]] = []
        for path in self._capture_files():
            signature = self._capture_signature(path)
            if signature is None or signature == self.capture_seen.get(path):
                self.capture_pending.pop(path, None)
                continue
            previous = self.capture_pending.get(path)
            stable_count = previous[1] + 1 if previous and previous[0] == signature else 0
            self.capture_pending[path] = (signature, stable_count)
            if stable_count >= 1 and signature[0] > 1_024:
                try:
                    modified = path.stat().st_mtime_ns
                except OSError:
                    modified = 0
                candidates.append((modified, path, signature))

        if not candidates:
            return
        # Process only the newest stable image. Older pending files are marked
        # seen as well, because only the most recent screenshot matters.
        candidates.sort(key=lambda item: item[0], reverse=True)
        _modified, path, signature = candidates[0]
        self.capture_seen[path] = signature
        self.capture_pending.pop(path, None)
        for _modified_old, old_path, old_signature in candidates[1:]:
            self.capture_seen[old_path] = old_signature
            self.capture_pending.pop(old_path, None)

        self._start_capture_analysis(path, signature)

    def _capture_analysis_worker(self, path: Path, map_w: float, map_h: float):
        result: dict[str, Any] = {"path": path}
        try:
            with Image.open(path) as opened:
                source = opened.convert("RGB")
            detected = detect_map_viewport(source, expected_aspect=map_w / map_h)
            if detected is None:
                raise ValueError(
                    "Не удалось надёжно найти прямоугольник игровой карты. Сделай снимок, когда карта PUBG полностью открыта и её границы видны."
                )
            roi, roi_confidence = detected
            left, top, right, bottom = roi
            roi_w, roi_h = right - left, bottom - top
            ratio_error = abs((roi_w / roi_h) / (map_w / map_h) - 1.0)
            if ratio_error > 0.08:
                raise ValueError(
                    f"Найденная область имеет неподходящие пропорции ({roi_w:.0f}×{roi_h:.0f} px, отклонение {ratio_error:.1%})."
                )

            # Detect inside the already found map viewport. The detector normalizes
            # screenshot scale and retries with tolerant HSV thresholds, which helps
            # on NVIDIA captures with different resolution, UI scale and compression.
            detector = detect_markers_in_viewport or detect_markers
            if detect_markers_in_viewport is not None:
                visible = detector(source, roi, color_mode="Авто (4 цвета)")
            else:
                detected_markers = detect_markers(source, color_mode="Авто (4 цвета)", min_area=8)
                visible = [c for c in detected_markers if left <= c.x <= right and top <= c.y <= bottom]
            players = [c for c in visible if c.kind == "player" and c.confidence >= 0.45]
            targets = [c for c in visible if c.kind == "target" and c.color in ("Оранжевый", "Жёлтый") and c.confidence >= 0.40]
            if not targets:
                details = ", ".join(
                    f"{c.color}:{c.kind} {c.confidence:.0%} ({c.x:.0f},{c.y:.0f})"
                    for c in sorted(visible, key=lambda item: item.confidence, reverse=True)[:8]
                ) or "цветные компоненты не найдены"
                raise ValueError(
                    f"Карта найдена ({roi_w:.0f}×{roi_h:.0f} px), но булавка цели не найдена. "
                    f"Кандидаты: кругов {len(players)}, булавок {len(targets)}. Диагностика: {details}."
                )

            target = max(targets, key=lambda c: (c.confidence, c.area))

            def to_world(candidate):
                return {
                    "x": (candidate.x - left) / roi_w * map_w,
                    "y": (bottom - candidate.y) / roi_h * map_h,
                }

            crop_box = (max(0, int(round(left))), max(0, int(round(top))),
                        min(source.width, int(round(right))), min(source.height, int(round(bottom))))
            crop = source.crop(crop_box)
            # Do not silently pick a weak player glyph. The player icon is a composite
            # green ring + yellow center on some UI scales, so the yellow component
            # alone can have a low shape score. In that case ask for one precise click.
            strong_players = [c for c in players if c.confidence >= 0.72]
            if strong_players:
                player = max(strong_players, key=lambda c: (c.confidence, c.area))
                player_world = to_world(player)
                target_world = to_world(target)
                result.update({
                    "image": crop,
                    "player": player_world,
                    "target": target_world,
                    "roi": roi,
                    "roi_confidence": roi_confidence,
                    "player_confidence": player.confidence,
                    "target_confidence": target.confidence,
                    "candidate_count": len(visible),
                    "distance": math.hypot(target_world["x"] - player_world["x"], target_world["y"] - player_world["y"]),
                })
            else:
                result.update({
                    "image": crop,
                    "source_image": source,
                    "target": to_world(target),
                    "roi": roi,
                    "roi_confidence": roi_confidence,
                    "target_confidence": target.confidence,
                    "candidate_count": len(visible),
                    "needs_player_click": True,
                    "player_candidates": [
                        {"color": c.color, "confidence": c.confidence, "x": c.x, "y": c.y}
                        for c in sorted(players, key=lambda item: item.confidence, reverse=True)[:5]
                    ],
                })
        except Exception as exc:
            result["error"] = str(exc)
        try:
            self.capture_result_queue.put_nowait(result)
        except queue.Full:
            try:
                self.capture_result_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self.capture_result_queue.put_nowait(result)
            except queue.Full:
                pass

    def _poll_capture_results(self):
        latest = None
        while True:
            try:
                latest = self.capture_result_queue.get_nowait()
            except queue.Empty:
                break
        if latest is None:
            return
        self.capture_worker_busy = False
        path = latest.get("path")
        if latest.get("needs_player_click"):
            self.last_capture_path = path
            self.last_capture_roi = tuple(latest["roi"])
            if hasattr(self, "correct_player_button"):
                self.correct_player_button.configure(state="normal")
            self._set_map_image(latest["image"], path)
            self.player = None
            self.target = latest["target"]
            self.player_live = False
            self._draw_map()
            self.live_label.configure(text=f"Снимок обработан · требуется один клик по маркеру игрока")
            candidates_text = ", ".join(
                f"{item['color']} {item['confidence']:.0%}"
                for item in latest.get("player_candidates", [])
            ) or "уверенный кандидат не найден"
            self._set_status(
                f"NVIDIA: {path.name if path else ''} · цель распознана ({self.target['x']:.0f}, {self.target['y']:.0f}). "
                f"Игрок не выбран автоматически ({candidates_text}). Открыл скриншот: щёлкни по центру значка СВОЕГО игрока."
            )
            try:
                ScreenshotAnalyzer(
                    self,
                    latest["source_image"],
                    source_path=path,
                    initial_roi=latest["roi"],
                    initial_pick_role="player",
                )
            except Exception as exc:
                self._set_status(f"Снимок загружен, цель найдена, но окно ручного выбора не открылось: {exc}")
            return
        if latest.get("error"):
            self.live_label.configure(text="Снимок NVIDIA получен, но распознавание не завершено.")
            self._set_status(f"NVIDIA {path.name if path else ''}: {latest['error']}")
            return

        self.last_capture_path = path
        self.last_capture_roi = tuple(latest["roi"])
        if hasattr(self, "correct_player_button"):
            self.correct_player_button.configure(state="normal")
        self._set_map_image(latest["image"], path)
        self.player = latest["player"]
        self.target = latest["target"]
        self.player_live = False
        self._draw_map()
        distance = latest["distance"]
        self.live_label.configure(text=f"Снимок NVIDIA обработан · {time.strftime('%H:%M:%S')}")
        self._set_status(
            f"NVIDIA: {path.name} · игрок ({self.player['x']:.0f}, {self.player['y']:.0f}) · "
            f"цель ({self.target['x']:.0f}, {self.target['y']:.0f}) · расстояние {distance:.0f} м · "
            f"сигнал рамки {latest['roi_confidence']:.0%}. Проверь результат на карте."
        )

    def _setup_style(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background="#111827")
        style.configure("Panel.TFrame", background="#1f2937")
        style.configure("TLabel", background="#1f2937", foreground="#e5e7eb", font=("Segoe UI", 10))
        style.configure("Header.TLabel", background="#111827", foreground="#f9fafb", font=("Segoe UI", 15, "bold"))
        style.configure("Muted.TLabel", background="#1f2937", foreground="#9ca3af", font=("Segoe UI", 9))
        style.configure("Value.TLabel", background="#1f2937", foreground="#f9fafb", font=("Segoe UI", 11, "bold"))
        style.configure("TButton", font=("Segoe UI", 9), padding=(9, 6))
        style.configure("Accent.TButton", background="#2563eb", foreground="white")
        style.map("Accent.TButton", background=[("active", "#1d4ed8")])
        style.configure("TRadiobutton", background="#1f2937", foreground="#e5e7eb", font=("Segoe UI", 9))
        style.configure("TCheckbutton", background="#1f2937", foreground="#e5e7eb", font=("Segoe UI", 9))
        style.configure("TEntry", fieldbackground="#374151", foreground="#f9fafb")

    def _build_ui(self):
        header = ttk.Frame(self.root)
        header.pack(fill="x", padx=14, pady=(12, 8))
        ttk.Label(header, text="MAP RANGE OVERLAY 1.7.9", style="Header.TLabel").pack(side="left")
        ttk.Label(header, text="Локальный companion-app для вашей игры", background="#111827", foreground="#9ca3af").pack(side="left", padx=(14, 0), pady=(4, 0))
        ttk.Button(
            header,
            text="PUBG Training · 2×2 км",
            command=self._apply_training_profile,
            style="Accent.TButton",
        ).pack(side="right", padx=(8, 10))
        ttk.Checkbutton(header, text="Поверх окон", variable=self.topmost_var, command=self._toggle_topmost).pack(side="right")

        capture_bar = ttk.Frame(self.root, style="Panel.TFrame")
        capture_bar.pack(fill="x", padx=14, pady=(0, 8))
        ttk.Button(capture_bar, text="Папка снимков NVIDIA…", command=self._choose_capture_folder).pack(side="left", padx=(8, 6), pady=5)
        ttk.Button(capture_bar, text="Обработать последний снимок", command=self._import_latest_capture).pack(side="left", padx=4, pady=5)
        self.correct_player_button = ttk.Button(
            capture_bar,
            text="Исправить игрока кликом",
            command=self._correct_last_player_from_capture,
            state="disabled",
        )
        self.correct_player_button.pack(side="left", padx=4, pady=5)
        ttk.Checkbutton(
            capture_bar,
            text="Автоимпорт новых скриншотов (Alt+F1)",
            variable=self.auto_import_var,
            command=self._toggle_capture_watch,
        ).pack(side="left", padx=6, pady=5)
        ttk.Label(
            capture_bar,
            textvariable=self.capture_folder_var,
            style="Muted.TLabel",
            width=58,
            anchor="w",
        ).pack(side="left", padx=(12, 6), pady=5, fill="x", expand=True)

        body = ttk.Frame(self.root)
        body.pack(fill="both", expand=True, padx=14, pady=(0, 12))

        side = ttk.Frame(body, style="Panel.TFrame", width=270)
        side.pack(side="left", fill="y", padx=(0, 10))
        side.pack_propagate(False)
        self._build_sidebar(side)

        map_panel = ttk.Frame(body, style="Panel.TFrame")
        map_panel.pack(side="left", fill="both", expand=True)
        map_top = ttk.Frame(map_panel, style="Panel.TFrame")
        map_top.pack(fill="x", padx=10, pady=8)
        self.map_title = ttk.Label(map_top, text="Карта: не загружена", style="Value.TLabel")
        self.map_title.pack(side="left")
        self.recognize_current_button = ttk.Button(
            map_top,
            text="Распознать текущую картинку",
            command=self._analyze_current_image,
            style="Accent.TButton",
            state="disabled",
        )
        self.recognize_current_button.pack(side="left", padx=(12, 4))
        ttk.Label(map_top, text="ЛКМ — точка · ПКМ/колесо — перемещение · колёсико — масштаб", style="Muted.TLabel").pack(side="right", padx=(8, 0))
        ttk.Button(map_top, text="−", width=3, command=lambda: self._zoom_at(1 / 1.25)).pack(side="right", padx=2)
        ttk.Button(map_top, text="+", width=3, command=lambda: self._zoom_at(1.25)).pack(side="right", padx=2)
        ttk.Button(map_top, text="По размеру", command=self._fit_map).pack(side="right", padx=2)

        self.canvas = tk.Canvas(map_panel, bg="#0b1220", highlightthickness=0, cursor="crosshair")
        self.canvas.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.canvas.bind("<Button-1>", self._on_canvas_click)
        self.canvas.bind("<MouseWheel>", self._on_mousewheel)
        self.canvas.bind("<Button-4>", lambda e: self._zoom_at(1.15, e.x, e.y))
        self.canvas.bind("<Button-5>", lambda e: self._zoom_at(1 / 1.15, e.x, e.y))
        for button in (2, 3):
            self.canvas.bind(f"<ButtonPress-{button}>", self._pan_start_event)
            self.canvas.bind(f"<B{button}-Motion>", self._pan_motion_event)
            self.canvas.bind(f"<ButtonRelease-{button}>", self._pan_end_event)
        self.canvas.bind("<Configure>", lambda _e: self._draw_map())

        footer = ttk.Frame(self.root)
        footer.pack(fill="x", padx=14, pady=(0, 8))
        self.status_label = tk.Label(footer, text="", bg="#111827", fg="#9ca3af", anchor="w", font=("Segoe UI", 9))
        self.status_label.pack(fill="x")

    def _build_sidebar(self, parent: ttk.Frame):
        pad = {"padx": 12, "pady": 5}
        ttk.Label(parent, text="КАРТА", background="#1f2937", foreground="#93c5fd", font=("Segoe UI", 9, "bold")).pack(anchor="w", **pad)
        ttk.Button(parent, text="Открыть изображение карты…", command=self._open_map).pack(fill="x", **pad)
        ttk.Button(parent, text="Вставить карту из буфера", command=self._paste_map).pack(fill="x", **pad)
        self.recognize_loaded_button = ttk.Button(
            parent,
            text="Распознать загруженную картинку",
            command=self._analyze_current_image,
            style="Accent.TButton",
            state="disabled",
        )
        self.recognize_loaded_button.pack(fill="x", **pad)
        ttk.Button(
            parent,
            text="Открыть отдельный файл / видео…",
            command=self._open_screenshot_analyzer,
        ).pack(fill="x", **pad)

        dims = ttk.Frame(parent, style="Panel.TFrame")
        dims.pack(fill="x", padx=12, pady=(8, 3))
        ttk.Label(dims, text="Размер карты, метры", style="Muted.TLabel").grid(row=0, column=0, columnspan=4, sticky="w")
        ttk.Label(dims, text="Ширина").grid(row=1, column=0, sticky="w", pady=(5, 0))
        ttk.Entry(dims, textvariable=self.map_width_var, width=7).grid(row=1, column=1, padx=(5, 10), pady=(5, 0))
        ttk.Label(dims, text="Высота").grid(row=1, column=2, sticky="w", pady=(5, 0))
        ttk.Entry(dims, textvariable=self.map_height_var, width=7).grid(row=1, column=3, padx=(5, 0), pady=(5, 0))
        ttk.Button(parent, text="Применить размер", command=self._apply_dimensions).pack(fill="x", **pad)
        ttk.Checkbutton(parent, text="Сетка 1 км", variable=self.grid_var, command=self._draw_map).pack(anchor="w", **pad)
        ttk.Checkbutton(parent, text="Подсетка 100 м", variable=self.minor_grid_var, command=self._draw_map).pack(anchor="w", **pad)

        ttk.Separator(parent).pack(fill="x", padx=12, pady=10)
        ttk.Label(parent, text="ТОЧКИ", background="#1f2937", foreground="#93c5fd", font=("Segoe UI", 9, "bold")).pack(anchor="w", **pad)
        ttk.Radiobutton(parent, text="Ставить мою позицию", variable=self.mode_var, value="player", command=self._update_mode_hint).pack(anchor="w", **pad)
        ttk.Radiobutton(parent, text="Ставить цель", variable=self.mode_var, value="target", command=self._update_mode_hint).pack(anchor="w", **pad)
        self.mode_hint = ttk.Label(parent, text="Сейчас выбрана: цель", style="Muted.TLabel", wraplength=235)
        self.mode_hint.pack(anchor="w", padx=12, pady=(0, 6))
        ttk.Button(parent, text="Очистить цель", command=self._clear_target).pack(fill="x", **pad)
        ttk.Button(parent, text="Очистить мою позицию", command=self._clear_player).pack(fill="x", **pad)

        ttk.Separator(parent).pack(fill="x", padx=12, pady=10)
        ttk.Label(parent, text="ДИСТАНЦИЯ", background="#1f2937", foreground="#93c5fd", font=("Segoe UI", 9, "bold")).pack(anchor="w", **pad)
        self.distance_label = ttk.Label(parent, text="—", style="Value.TLabel", font=("Segoe UI", 20, "bold"))
        self.distance_label.pack(anchor="w", padx=12, pady=(2, 0))
        self.delta_label = ttk.Label(parent, text="ΔX: —   ΔY: —", style="Muted.TLabel")
        self.delta_label.pack(anchor="w", padx=12, pady=(0, 5))
        self.bearing_label = ttk.Label(parent, text="Азимут: —", style="Muted.TLabel")
        self.bearing_label.pack(anchor="w", padx=12, pady=(0, 5))
        self.points_label = ttk.Label(parent, text="Игрок: —\nЦель: —", style="Muted.TLabel", wraplength=240)
        self.points_label.pack(anchor="w", padx=12, pady=(3, 8))

        ttk.Separator(parent).pack(fill="x", padx=12, pady=7)
        ttk.Label(parent, text="АВТОСВЯЗЬ С ИГРОЙ", background="#1f2937", foreground="#93c5fd", font=("Segoe UI", 9, "bold")).pack(anchor="w", **pad)
        self.api_label = ttk.Label(parent, text=f"POST http://{API_HOST}:{API_PORT}/state", style="Muted.TLabel", wraplength=240)
        self.api_label.pack(anchor="w", padx=12, pady=(0, 4))
        self.live_label = ttk.Label(parent, text="Ожидание координат игры…", style="Muted.TLabel", wraplength=240)
        self.live_label.pack(anchor="w", padx=12, pady=(0, 8))
        ttk.Button(parent, text="Открыть инструкцию API", command=self._open_readme).pack(fill="x", **pad)

    def _set_status(self, text: str):
        self.status_label.configure(text=text)

    def _toggle_topmost(self):
        self.root.attributes("-topmost", bool(self.topmost_var.get()))

    def _update_mode_hint(self):
        label = "мою позицию" if self.mode_var.get() == "player" else "цель"
        self.mode_hint.configure(text=f"Сейчас выбрано: {label}. Щёлкните по карте, чтобы поставить точку.")

    def _parse_dimensions(self) -> tuple[float, float]:
        try:
            w = float(self.map_width_var.get().replace(",", "."))
            h = float(self.map_height_var.get().replace(",", "."))
            if not math.isfinite(w) or not math.isfinite(h) or w <= 0 or h <= 0:
                raise ValueError
            return w, h
        except ValueError:
            raise ValueError("Размеры карты должны быть положительными числами в метрах.")

    def _apply_dimensions(self):
        try:
            self._parse_dimensions()
            self._draw_map()
            self._update_distance()
            self._set_status("Размер карты применён.")
        except ValueError as exc:
            messagebox.showerror("Неверный размер", str(exc), parent=self.root)

    def _apply_training_profile(self):
        """Apply the 2 × 2 km PUBG Training extent without reusing stale coordinates."""
        try:
            old_w, old_h = self._parse_dimensions()
            profile_already_active = abs(old_w - 2000.0) < 0.01 and abs(old_h - 2000.0) < 0.01
        except ValueError:
            profile_already_active = False

        # Coordinates created with another map extent may be based on the whole
        # screenshot (including HUD panels). Reusing/scaling them can produce a
        # plausible-looking but false distance. Clear them when changing scale;
        # ask the user to place or recognize both points again after calibration.
        cleared_points = not profile_already_active and (self.player is not None or self.target is not None)
        if not profile_already_active:
            self.player = None
            self.target = None
            self.player_live = False

        self.map_width_var.set("2000")
        self.map_height_var.set("2000")
        self._apply_dimensions()
        note = " Старые точки сброшены — установи обе заново после калибровки." if cleared_points else ""
        self._set_status(
            "Профиль PUBG Training применён: 2000×2000 м. "
            "В окне распознавания выдели всю квадратную игровую область без панелей интерфейса." + note
        )

    def _open_map(self):
        filename = filedialog.askopenfilename(
            title="Выберите изображение карты",
            filetypes=[("Изображения", "*.png *.jpg *.jpeg *.webp *.bmp"), ("Все файлы", "*.*")],
        )
        if filename:
            self._load_map(Path(filename))

    def _paste_map(self):
        try:
            grabbed = ImageGrab.grabclipboard()
            if isinstance(grabbed, Image.Image):
                self._set_map_image(grabbed.copy(), None)
                self._set_status("Скриншот уже находится в памяти приложения. Нажмите «Распознать загруженную картинку» слева или «Распознать текущую картинку» над картой — Проводник не откроется.")
                return
            if isinstance(grabbed, list) and grabbed:
                candidate = Path(grabbed[0])
                if candidate.is_file():
                    self._load_map(candidate)
                    return
            messagebox.showinfo("Буфер обмена", "В буфере нет изображения. Скопируйте скриншот карты и нажмите эту кнопку.", parent=self.root)
        except Exception as exc:
            messagebox.showerror("Буфер обмена", f"Не удалось получить изображение из буфера: {exc}", parent=self.root)

    def _load_map(self, path: Path):
        try:
            image = Image.open(path).convert("RGB")
            self._set_map_image(image, path)
        except Exception as exc:
            messagebox.showerror("Ошибка карты", f"Не удалось открыть изображение:\n{exc}", parent=self.root)

    def _set_map_image(self, image: Image.Image, path: Path | None):
        self.map_image = image
        self.map_path = path
        self.map_name = path.stem if path else "Из буфера обмена"
        self.map_title.configure(text=f"Карта: {self.map_name}  ·  {image.width}×{image.height}")
        if hasattr(self, "recognize_current_button"):
            self.recognize_current_button.configure(state="normal")
        if hasattr(self, "recognize_loaded_button"):
            self.recognize_loaded_button.configure(state="normal")
        self._draw_map()
        self._set_status("Картинка загружена. Нажмите «Распознать загруженную картинку» слева или «Распознать текущую картинку» над картой. Выбор файла не потребуется.")

    def _auto_load_map_by_name(self, name: str):
        safe = re.sub(r"[^A-Za-zА-Яа-я0-9_. -]", "_", name).strip(" .")
        if not safe:
            return
        for suffix in (".png", ".jpg", ".jpeg", ".webp", ".bmp"):
            candidate = MAPS_DIR / f"{safe}{suffix}"
            if candidate.is_file() and (self.map_path is None or candidate.resolve() != self.map_path.resolve()):
                self._load_map(candidate)
                break

    def _on_resize(self, _event=None):
        if self._resize_job:
            try:
                self.root.after_cancel(self._resize_job)
            except tk.TclError:
                pass
        self._resize_job = self.root.after(90, self._draw_map)

    def _get_map_rect(self) -> tuple[float, float, float, float]:
        cw = max(1, self.canvas.winfo_width())
        ch = max(1, self.canvas.winfo_height())
        margin = 16
        avail_w = max(1, cw - 2 * margin)
        avail_h = max(1, ch - 2 * margin)
        if self.map_image:
            ratio = min(avail_w / self.map_image.width, avail_h / self.map_image.height)
            w = self.map_image.width * ratio
            h = self.map_image.height * ratio
        else:
            try:
                map_w, map_h = self._parse_dimensions()
            except ValueError:
                map_w, map_h = 8000, 8000
            ratio = min(avail_w / map_w, avail_h / map_h)
            w = map_w * ratio
            h = map_h * ratio
        w *= self.view_zoom
        h *= self.view_zoom
        cx = cw / 2 + self.view_pan_x
        cy = ch / 2 + self.view_pan_y
        x0 = cx - w / 2
        y0 = cy - h / 2
        return x0, y0, x0 + w, y0 + h

    def _fit_map(self):
        self.view_zoom = 1.0
        self.view_pan_x = 0.0
        self.view_pan_y = 0.0
        self._draw_map()

    def _zoom_at(self, factor: float, x: float | None = None, y: float | None = None):
        if x is None:
            x = self.canvas.winfo_width() / 2
        if y is None:
            y = self.canvas.winfo_height() / 2
        old_zoom = self.view_zoom
        new_zoom = max(1.0, min(6.0, old_zoom * factor))
        if abs(new_zoom - old_zoom) < 1e-6:
            return
        cx = self.canvas.winfo_width() / 2
        cy = self.canvas.winfo_height() / 2
        self.view_pan_x = (x - cx) * (1 - new_zoom / old_zoom) + self.view_pan_x * (new_zoom / old_zoom)
        self.view_pan_y = (y - cy) * (1 - new_zoom / old_zoom) + self.view_pan_y * (new_zoom / old_zoom)
        self.view_zoom = new_zoom
        self._draw_map()

    def _on_mousewheel(self, event):
        self._zoom_at(1.15 if event.delta > 0 else 1 / 1.15, event.x, event.y)
        return "break"

    def _pan_start_event(self, event):
        self._pan_start = (event.x, event.y, self.view_pan_x, self.view_pan_y)
        self.canvas.configure(cursor="fleur")

    def _pan_motion_event(self, event):
        if self._pan_start is None:
            return
        sx, sy, px, py = self._pan_start
        self.view_pan_x = px + (event.x - sx)
        self.view_pan_y = py + (event.y - sy)
        self._draw_map()

    def _pan_end_event(self, _event):
        self._pan_start = None
        self.canvas.configure(cursor="crosshair")

    def _draw_map(self):
        if not hasattr(self, "canvas"):
            return
        self.canvas.delete("all")
        x0, y0, x1, y1 = self._get_map_rect()
        self.canvas_rect = (x0, y0, x1, y1)
        w_px = x1 - x0
        h_px = y1 - y0
        if self.map_image:
            resized = self.map_image.resize((max(1, int(w_px)), max(1, int(h_px))), Image.Resampling.LANCZOS)
            self.map_photo = ImageTk.PhotoImage(resized)
            self.canvas.create_image(x0, y0, image=self.map_photo, anchor="nw")
        else:
            self.canvas.create_rectangle(x0, y0, x1, y1, fill="#172033", outline="#64748b", width=1)
            self.canvas.create_text((x0 + x1) / 2, (y0 + y1) / 2, text="Загрузите карту или вставьте скриншот\n\nПо умолчанию сетка 8 × 8 км", fill="#94a3b8", font=("Segoe UI", 15), justify="center")

        try:
            map_w, map_h = self._parse_dimensions()
        except ValueError:
            map_w, map_h = 8000.0, 8000.0

        if self.grid_var.get():
            # Minor grid every 100 m, major grid every 1000 m.
            if self.minor_grid_var.get():
                self._draw_grid_lines(x0, y0, x1, y1, map_w, map_h, 100.0, minor=True)
            self._draw_grid_lines(x0, y0, x1, y1, map_w, map_h, 1000.0, minor=False)

        self._draw_marker(self.player, x0, y0, x1, y1, map_w, map_h, "#38bdf8", "ИГРОК")
        self._draw_marker(self.target, x0, y0, x1, y1, map_w, map_h, "#fb923c", "ЦЕЛЬ")
        if self.player and self.target:
            px, py = self._world_to_canvas(self.player, x0, y0, x1, y1, map_w, map_h)
            tx, ty = self._world_to_canvas(self.target, x0, y0, x1, y1, map_w, map_h)
            self.canvas.create_line(px, py, tx, ty, fill="#f8fafc", width=2, dash=(7, 4))
            midx, midy = (px + tx) / 2, (py + ty) / 2
            try:
                dist = self._distance_m()
                label = f"{dist:,.0f} м".replace(",", " ")
                self.canvas.create_rectangle(midx - 43, midy - 14, midx + 43, midy + 14, fill="#111827", outline="#e5e7eb")
                self.canvas.create_text(midx, midy, text=label, fill="#f9fafb", font=("Segoe UI", 10, "bold"))
            except Exception:
                pass

        # Subtle frame and scale reference.
        self.canvas.create_rectangle(x0, y0, x1, y1, outline="#cbd5e1", width=1)
        self._update_distance()

    def _draw_grid_lines(self, x0, y0, x1, y1, map_w, map_h, step_m, minor):
        width = x1 - x0
        height = y1 - y0
        color = "#94a3b8" if minor else "#f8fafc"
        stipple = "gray50" if minor else ""
        line_width = 1 if minor else 2
        # Use an adaptive interval to avoid making huge maps unusably dense.
        nx = int(map_w // step_m)
        ny = int(map_h // step_m)
        if nx > 250 or ny > 250:
            return
        for i in range(1, nx):
            x = x0 + width * (i * step_m / map_w)
            self.canvas.create_line(x, y0, x, y1, fill=color, width=line_width, dash=(1, 3) if minor else (4, 4))
            if not minor:
                self.canvas.create_text(x + 4, y0 + 10, text=f"{i} км", anchor="nw", fill="#f8fafc", font=("Segoe UI", 8), state="normal")
        for i in range(1, ny):
            y = y1 - height * (i * step_m / map_h)
            self.canvas.create_line(x0, y, x1, y, fill=color, width=line_width, dash=(1, 3) if minor else (4, 4))

    def _world_to_canvas(self, point, x0, y0, x1, y1, map_w, map_h):
        cx = x0 + (point["x"] / map_w) * (x1 - x0)
        cy = y1 - (point["y"] / map_h) * (y1 - y0)
        return cx, cy

    def _draw_marker(self, point, x0, y0, x1, y1, map_w, map_h, color, label):
        if point is None:
            return
        cx, cy = self._world_to_canvas(point, x0, y0, x1, y1, map_w, map_h)
        if not (x0 <= cx <= x1 and y0 <= cy <= y1):
            self.canvas.create_text(cx, cy, text=f"{label} вне карты", fill=color, font=("Segoe UI", 9, "bold"))
            return
        r = 9
        self.canvas.create_oval(cx - r - 2, cy - r - 2, cx + r + 2, cy + r + 2, fill="#0f172a", outline="#0f172a")
        self.canvas.create_oval(cx - r, cy - r, cx + r, cy + r, fill=color, outline="#ffffff", width=2)
        self.canvas.create_text(cx + 13, cy - 14, text=label, anchor="sw", fill="#ffffff", font=("Segoe UI", 9, "bold"))

    def _canvas_to_world(self, cx: float, cy: float) -> dict[str, float] | None:
        x0, y0, x1, y1 = self.canvas_rect
        if not (x0 <= cx <= x1 and y0 <= cy <= y1):
            return None
        map_w, map_h = self._parse_dimensions()
        x = (cx - x0) / (x1 - x0) * map_w
        y = (y1 - cy) / (y1 - y0) * map_h
        return {"x": x, "y": y}

    def _on_canvas_click(self, event):
        try:
            point = self._canvas_to_world(event.x, event.y)
            if point is None:
                return
            if self.mode_var.get() == "player":
                self.player = point
                self.player_live = False
            else:
                self.target = point
            self._draw_map()
            self._set_status("Точка установлена вручную.")
        except ValueError as exc:
            messagebox.showerror("Размер карты", str(exc), parent=self.root)

    def _distance_m(self) -> float:
        if not self.player or not self.target:
            raise ValueError("Нужны обе точки")
        dx = self.target["x"] - self.player["x"]
        dy = self.target["y"] - self.player["y"]
        return math.hypot(dx, dy)

    def _update_distance(self):
        def fmt(point):
            if point is None:
                return "—"
            return f"X {point['x']:.0f} м · Y {point['y']:.0f} м"

        self.points_label.configure(text=f"Игрок: {fmt(self.player)}\nЦель: {fmt(self.target)}")
        if self.player and self.target:
            dx = self.target["x"] - self.player["x"]
            dy = self.target["y"] - self.player["y"]
            distance = math.hypot(dx, dy)
            # Bearing is clockwise from map-up/north (Y+).
            bearing = (math.degrees(math.atan2(dx, dy)) + 360.0) % 360.0
            self.distance_label.configure(text=f"{distance:,.0f} м".replace(",", " "))
            self.delta_label.configure(text=f"ΔX: {dx:+.0f} м   ΔY: {dy:+.0f} м")
            self.bearing_label.configure(text=f"Азимут: {bearing:.1f}° от севера")
        else:
            self.distance_label.configure(text="—")
            self.delta_label.configure(text="ΔX: —   ΔY: —")
            self.bearing_label.configure(text="Азимут: —")

    def _clear_target(self):
        self.target = None
        self._draw_map()
        self._set_status("Метка цели очищена.")

    def _clear_player(self):
        self.player = None
        self.player_live = False
        self._draw_map()
        self._set_status("Метка игрока очищена.")

    def _schedule_api_poll(self):
        self._poll_api()
        self.root.after(50, self._schedule_api_poll)

    def _poll_api(self):
        latest = None
        while True:
            try:
                latest = self.api_queue.get_nowait()
            except queue.Empty:
                break
        if not latest:
            return
        old_map_name = self.map_name
        changed_size = False
        if "map_width_m" in latest:
            self.map_width_var.set(str(latest["map_width_m"]))
            changed_size = True
        if "map_height_m" in latest:
            self.map_height_var.set(str(latest["map_height_m"]))
            changed_size = True
        if "map_name" in latest and latest["map_name"]:
            self.map_name = latest["map_name"]
            self.map_title.configure(text=f"Карта: {self.map_name}" + (f"  ·  {self.map_image.width}×{self.map_image.height}" if self.map_image else ""))
            if self.map_name != old_map_name:
                self._auto_load_map_by_name(self.map_name)
        if "player" in latest:
            self.player = latest["player"]
            self.player_live = True
        if "target" in latest:
            self.target = latest["target"]
        self.last_api_time = latest.get("received_at", time.time())
        self.live_label.configure(text=f"Координаты получены · {time.strftime('%H:%M:%S')}")
        if changed_size or "player" in latest or "target" in latest:
            self._draw_map()

    def _check_recognition_dependencies(self) -> bool:
        if detect_markers is None:
            messagebox.showerror(
                "Не установлен OpenCV",
                "Для распознавания установите зависимости:\npy -m pip install -r requirements.txt",
                parent=self.root,
            )
            return False
        return True

    def _analyze_current_image(self):
        """Analyze the image already loaded in the main view; never open a file dialog here."""
        if not self._check_recognition_dependencies():
            return
        if self.map_image is None:
            messagebox.showinfo("Нет изображения", "Сначала откройте изображение или вставьте скриншот из буфера.", parent=self.root)
            return
        try:
            ScreenshotAnalyzer(self, self.map_image.copy(), source_path=self.map_path)
        except Exception as exc:
            messagebox.showerror("Распознавание", f"Не удалось открыть окно распознавания:\n{exc}", parent=self.root)

    def _open_screenshot_analyzer(self):
        if not self._check_recognition_dependencies():
            return
        filename = filedialog.askopenfilename(
            title="Выберите скриншот или запись PUBG",
            filetypes=[
                ("Изображения и видео", "*.png *.jpg *.jpeg *.webp *.bmp *.mp4 *.mkv *.avi *.mov"),
                ("Изображения", "*.png *.jpg *.jpeg *.webp *.bmp"),
                ("Видео", "*.mp4 *.mkv *.avi *.mov"),
                ("Все файлы", "*.*"),
            ],
        )
        if not filename:
            return
        path = Path(filename)
        try:
            if path.suffix.lower() in {".mp4", ".mkv", ".avi", ".mov"}:
                image, total = image_from_video_frame(str(path), 0)
                ScreenshotAnalyzer(self, image, source_path=path, total_frames=total)
            else:
                image = Image.open(path).convert("RGB")
                ScreenshotAnalyzer(self, image, source_path=path)
        except Exception as exc:
            messagebox.showerror("Не удалось открыть источник", str(exc), parent=self.root)

    def apply_recognized_screen_point(self, role: str, image_x: float, image_y: float, roi: tuple[float, float, float, float]):
        left, top, right, bottom = roi
        if right <= left or bottom <= top:
            raise ValueError("Неверная область карты на скриншоте.")
        map_w, map_h = self._parse_dimensions()
        if not (left <= image_x <= right and top <= image_y <= bottom):
            raise ValueError("Найденная точка находится за пределами выделенной области карты.")
        world_x = (image_x - left) / (right - left) * map_w
        world_y = (bottom - image_y) / (bottom - top) * map_h
        point = {"x": world_x, "y": world_y}
        if role == "player":
            self.player = point
            self.player_live = False
        else:
            self.target = point
        self._draw_map()
        self._set_status(f"Точка {('игрока' if role == 'player' else 'цели')} перенесена со скриншота. Проверьте калибровку размера карты.")

    def _open_readme(self):
        readme = APP_DIR / "README_RU.md"
        if readme.exists():
            try:
                os.startfile(str(readme))  # Windows
            except Exception:
                messagebox.showinfo("Инструкция", f"Откройте файл:\n{readme}", parent=self.root)
        else:
            messagebox.showinfo("API", f"POST http://{API_HOST}:{API_PORT}/state", parent=self.root)

    def _on_close(self):
        try:
            self.receiver.stop()
        finally:
            self.root.destroy()


def main():
    MAPS_DIR.mkdir(parents=True, exist_ok=True)
    root = tk.Tk()
    try:
        app = MortarOverlayApp(root)
    except OSError as exc:
        messagebox.showerror("Не удалось запустить API", f"Порт {API_PORT} занят или недоступен.\n{exc}")
        root.destroy()
        return
    root.mainloop()


if __name__ == "__main__":
    main()
