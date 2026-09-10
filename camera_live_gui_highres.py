#!/usr/bin/env python3
"""High-resolution live RTSP viewer with PTZ controls.

This file keeps the existing low-resolution viewer intact and adds a
streaming mode that requests the higher-resolution video stream from the
camera, typically the camera's HD profile rather than the SD profile.
"""

import argparse
import base64
import json
import os
import select
import queue
import shutil
import subprocess
import threading
import time
from urllib.parse import quote, quote_plus
import http.client

import numpy as np

import tkinter as tk
from tkinter import messagebox

try:
    import cv2
except ImportError as exc:
    raise ImportError(
        "OpenCV is required for the live viewer. Install it with: pip install opencv-python"
    ) from exc

try:
    from PIL import Image, ImageTk
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False

import camera_ptz_control as ptz_module


DEFAULT_RTSP_PATH = "11"
HIGH_RES_RTSP_PATH = "12"
PAN_TILT_STEP = 0.1
ZOOM_STEP = 0.05
PAN_TILT_DURATION_MS = 500
FRAME_WIDTH = 1280
FRAME_HEIGHT = 720
FRAME_READ_TIMEOUT_SECONDS = 10
BLANK_FRAME_MAX_MEAN = 20.0
BLANK_FRAME_MAX_STDDEV = 2.0
BLANK_FRAME_DARK_MEAN_LIMIT = 45.0
BLANK_FRAME_DARK_RATIO_LIMIT = 0.98


def load_camera_config(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            config = json.load(handle)
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            f"Missing camera config at '{path}'. Create a local camera.json file; "
            "camera.example.json is only a template and is not used at runtime."
        ) from exc
    if "IP Address" not in config:
        raise KeyError("camera.json must contain an 'IP Address' field")
    return config


def get_camera_credentials(config):
    username = (
        config.get("onvif_username")
        or config.get("username")
        or config.get("user")
        or config.get("login")
    )
    password = (
        config.get("onvif_password")
        or config.get("pwd")
        or config.get("password")
        or config.get("pass")
    )
    if password and not username:
        username = "admin"
    return username, password


def build_rtsp_uri(config, rtsp_path=None):
    ip = config["IP Address"]
    username, password = get_camera_credentials(config)
    rtsp_path = rtsp_path.lstrip("/") if rtsp_path else DEFAULT_RTSP_PATH

    if username and password:
        encoded_user = quote_plus(username)
        encoded_password = quote_plus(password)
        return f"rtsp://{encoded_user}:{encoded_password}@{ip}:554/{rtsp_path}"
    return f"rtsp://{ip}:554/{rtsp_path}"


class UnavailablePTZController:
    def __init__(self, error):
        self.error = str(error)
        self.ptz_xaddr = None
        self.profile_token = None
        self.auth_header = None

    def move(self, *args, **kwargs):
        raise RuntimeError(f"PTZ is not connected: {self.error}")

    def continuous_move(self, *args, **kwargs):
        raise RuntimeError(f"PTZ is not connected: {self.error}")


class NativePTZController:
    """Use the SV3C/Hipcam CGI PTZ endpoint used by its web portal."""

    is_native = True

    def __init__(self, config, speed=12):
        self.ip_address = config["IP Address"]
        self.auth_header = ptz_module.get_auth_header(config)
        self.speed = max(1, min(12, int(speed)))

    def send_action(self, action, speed=None):
        if action not in {
            "up", "down", "left", "right", "zoomin", "zoomout", "stop"
        }:
            raise ValueError(f"Unsupported native PTZ action: {action}")

        selected_speed = self.speed if speed is None else max(1, min(12, int(speed)))
        path = (
            "/cgi-bin/hi3510/ptzctrl.cgi?-step=0&-act="
            f"{quote(action, safe='')}&-speed={selected_speed}"
        )
        headers = {}
        if self.auth_header:
            headers["Authorization"] = self.auth_header

        connection = http.client.HTTPConnection(self.ip_address, port=80, timeout=3)
        try:
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            response.read()
            if response.status >= 400:
                raise RuntimeError(
                    f"Native PTZ action {action} failed: HTTP {response.status}"
                )
            return response.status
        except OSError as exc:
            raise RuntimeError(f"Native PTZ action {action} failed: {exc}") from exc
        finally:
            connection.close()


class BrowserJpegCapture:
    """Read the stable JPEG preview endpoint used by the camera web UI."""

    def __init__(self, config, timeout=5):
        self.ip_address = config["IP Address"]
        self.auth_header = ptz_module.get_auth_header(config)
        self.timeout = timeout

    def read(self):
        headers = {}
        if self.auth_header:
            headers["Authorization"] = self.auth_header
        path = f"/tmpfs/auto.jpg?timestamp={time.time_ns()}"
        connection = http.client.HTTPConnection(self.ip_address, port=80, timeout=self.timeout)
        try:
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            payload = response.read()
            if response.status != 200:
                return False, None
            frame = cv2.imdecode(np.frombuffer(payload, dtype=np.uint8), cv2.IMREAD_COLOR)
            return frame is not None, frame
        except (OSError, cv2.error):
            return False, None
        finally:
            connection.close()

    def release(self):
        pass


class PTZController:
    def __init__(self, config, device_service_url=None, device_service_scheme="http", device_service_port=8080, device_service_path="/onvif/device_service"):
        self.config = config
        self.ip_address = config["IP Address"]
        self.auth_header = ptz_module.get_auth_header(config)
        self.device_service_url = device_service_url
        self.device_service_scheme = device_service_scheme
        self.device_service_port = device_service_port
        self.device_service_path = device_service_path

        self.ptz_xaddr = None
        self.profile_token = None
        self._discover_services()

    def _discover_services(self):
        scheme, host, port, path, services_body = ptz_module.find_device_service_endpoint(
            self.ip_address,
            self.config,
            explicit_device_service_url=self.device_service_url,
            explicit_device_service_scheme=self.device_service_scheme,
            explicit_device_service_port=self.device_service_port,
            explicit_device_service_path=self.device_service_path,
        )

        services = ptz_module.extract_service_urls(services_body)
        ptz_xaddrs = ptz_module.find_service_xaddrs(services, "/ptz/wsdl")
        media_xaddrs = ptz_module.find_service_xaddrs(services, "/media/wsdl")

        if not ptz_xaddrs:
            raise RuntimeError("PTZ service XAddr not found in GetServices response")
        self.ptz_xaddr = ptz_xaddrs[0]

        if media_xaddrs:
            self._discover_profile_token(media_xaddrs)
        else:
            raise RuntimeError("Media service XAddr not found in GetServices response; profile token is required")

    def _discover_profile_token(self, media_xaddrs):
        profile_body = ptz_module.build_get_profiles_body()
        headers = {"Content-Type": "application/soap+xml; charset=utf-8"}
        if self.auth_header:
            headers["Authorization"] = self.auth_header
        headers["Content-Length"] = str(len(profile_body))

        for media_xaddr in media_xaddrs:
            media_scheme, media_host, media_port, media_path = ptz_module.parse_xaddr(media_xaddr)
            reachable, status, reason, response = ptz_module.send_http_request(
                media_host,
                media_scheme,
                media_port,
                "POST",
                media_path,
                headers,
                profile_body,
            )
            if reachable and status == 200:
                tokens = ptz_module.extract_profile_tokens(response)
                if tokens:
                    self.profile_token = tokens[0]
                    return

        raise RuntimeError("No media profile tokens found in GetProfiles response")

    def move(self, x=None, y=None, zoom=None, wait_for_response=True):
        if not self.ptz_xaddr or not self.profile_token:
            raise RuntimeError("PTZ controller is not initialized")

        move_body = ptz_module.build_relative_move_body(self.profile_token, x=x, y=y, zoom=zoom)
        ptz_scheme, ptz_host, ptz_port, ptz_path = ptz_module.parse_xaddr(self.ptz_xaddr)

        headers = {"Content-Type": "application/soap+xml; charset=utf-8"}
        if self.auth_header:
            headers["Authorization"] = self.auth_header
        headers["Content-Length"] = str(len(move_body))

        reachable, status, reason, response = ptz_module.send_http_request(
            ptz_host,
            ptz_scheme,
            ptz_port,
            "POST",
            ptz_path,
            headers,
            move_body,
            wait_for_response=wait_for_response,
        )
        if not reachable:
            raise RuntimeError(f"Failed to send PTZ command: {reason}")
        if status != 200:
            raise RuntimeError(f"PTZ command failed: {status} {reason}")
        return response

    def continuous_move(self, x=None, y=None, zoom=None, timeout_seconds=None, wait_for_response=True):
        if not self.ptz_xaddr or not self.profile_token:
            raise RuntimeError("PTZ controller is not initialized")

        move_body = ptz_module.build_continuous_move_body(
            self.profile_token, x=x, y=y, zoom=zoom, timeout_seconds=timeout_seconds
        )
        ptz_scheme, ptz_host, ptz_port, ptz_path = ptz_module.parse_xaddr(self.ptz_xaddr)

        headers = {"Content-Type": "application/soap+xml; charset=utf-8"}
        if self.auth_header:
            headers["Authorization"] = self.auth_header
        headers["Content-Length"] = str(len(move_body))

        reachable, status, reason, response = ptz_module.send_http_request(
            ptz_host,
            ptz_scheme,
            ptz_port,
            "POST",
            ptz_path,
            headers,
            move_body,
            wait_for_response=wait_for_response,
        )
        if not reachable:
            raise RuntimeError(f"Failed to send continuous PTZ command: {reason}")
        if status != 200:
            raise RuntimeError(f"Continuous PTZ command failed: {status} {reason}")
        return response


class CameraLiveApp(tk.Tk):
    def __init__(self, rtsp_uri, ptz_controller, config=None, video_source="rtsp", refresh_ms=40):
        super().__init__()
        self.title(
            f"Camera Live Stream + PTZ ({FRAME_WIDTH}x{FRAME_HEIGHT})"
        )
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.rtsp_uri = rtsp_uri
        self.ptz_controller = ptz_controller
        self.camera_config = config
        self.video_source = video_source
        self.refresh_ms = refresh_ms
        self.video_capture = None
        self.capture_thread = None
        self.latest_capture_frame = None
        self.capture_lock = threading.Lock()
        self.capture_event = threading.Event()
        self.running = False
        self.photo_image = None
        self.ffmpeg_proc = None
        self.blank_frame_count = 0
        self.display_queue = queue.Queue(maxsize=1)
        self._display_size = (FRAME_WIDTH, FRAME_HEIGHT)
        self._fps_frame_count = 0
        self._fps_last_update = time.monotonic()

        self._build_ui()
        self.after(15, self._drain_display_queue)
        self._start_video_thread()

    def _build_ui(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        self.status_label = tk.Label(
            self,
            text=f"Starting {FRAME_WIDTH}x{FRAME_HEIGHT} video stream...",
            anchor="w",
        )
        self.status_label.grid(row=0, column=0, sticky="ew", padx=8, pady=4)

        self.video_label = tk.Label(self, bg="black")
        self.video_label.grid(row=1, column=0, sticky="nsew", padx=8, pady=4)
        self.video_label.bind("<Configure>", self._on_video_configure)

        controls = tk.Frame(self)
        controls.grid(row=2, column=0, sticky="ew", padx=8, pady=4)

        btn_up = self._make_ptz_button(controls, "Up", "up", (0, -PAN_TILT_STEP))
        btn_down = self._make_ptz_button(controls, "Down", "down", (0, PAN_TILT_STEP))
        btn_left = self._make_ptz_button(controls, "Left", "left", (-PAN_TILT_STEP, 0))
        btn_right = self._make_ptz_button(controls, "Right", "right", (PAN_TILT_STEP, 0))
        btn_zoom_in = self._make_ptz_button(controls, "Zoom +", "zoomin", ZOOM_STEP)
        btn_zoom_out = self._make_ptz_button(controls, "Zoom -", "zoomout", -ZOOM_STEP)

        btn_left.grid(row=0, column=0, padx=4, pady=2)
        btn_up.grid(row=0, column=1, padx=4, pady=2)
        btn_down.grid(row=0, column=2, padx=4, pady=2)
        btn_right.grid(row=0, column=3, padx=4, pady=2)
        btn_zoom_in.grid(row=0, column=4, padx=4, pady=2)
        btn_zoom_out.grid(row=0, column=5, padx=4, pady=2)

        self.fps_label = tk.Label(controls, text="-- FPS", width=10, anchor="e")
        self.fps_label.grid(row=0, column=6, padx=(16, 4), pady=2)

        # Native SHD is 2560x1440; a 1440p image plus chrome/status/buttons is
        # taller than a 1440p screen, which used to push the PTZ bar off-screen.
        self.update_idletasks()
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        chrome = 160
        win_w = min(FRAME_WIDTH + 24, screen_w)
        win_h = min(FRAME_HEIGHT + chrome, max(screen_h - 80, chrome + 200))
        self.geometry(f"{win_w}x{win_h}")
        self.minsize(640, 280)

    def _make_ptz_button(self, parent, label, native_action, onvif_value):
        if getattr(self.ptz_controller, "is_native", False):
            button = tk.Button(parent, text=label, width=10)
            button.bind(
                "<ButtonPress-1>",
                lambda _event, action=native_action: self._native_start(action),
            )
            button.bind(
                "<ButtonRelease-1>",
                lambda _event: self._native_stop(),
            )
            button.bind("<Leave>", lambda _event: self._native_stop())
            return button

        if isinstance(onvif_value, tuple):
            command = lambda: self._send_pan_tilt(*onvif_value)
        else:
            command = lambda: self._send_zoom(onvif_value)
        return tk.Button(parent, text=label, command=command, width=10)

    def _native_start(self, action):
        self._run_ptz_background(
            lambda: self.ptz_controller.send_action(action),
            "PTZ Error",
        )
        self.status_label.config(text=f"Native PTZ started: {action}")

    def _native_stop(self):
        self._run_ptz_background(
            lambda: self.ptz_controller.send_action("stop"),
            "PTZ Error",
        )

    def _on_video_configure(self, event):
        if event.width > 1 and event.height > 1:
            self._display_size = (event.width, event.height)

    def _fit_display_size(self, src_w, src_h):
        box_w, box_h = self._display_size
        if box_w < 2 or box_h < 2:
            return src_w, src_h
        scale = min(box_w / src_w, box_h / src_h)
        return max(1, int(src_w * scale)), max(1, int(src_h * scale))

    @staticmethod
    def _is_black_frame(frame):
        frame_mean = float(frame.mean())
        frame_stddev = float(frame.std())
        dark_ratio = float(
            np.mean(np.max(frame, axis=2) <= BLANK_FRAME_DARK_MEAN_LIMIT)
        )
        return (
            frame_mean <= BLANK_FRAME_MAX_MEAN
            and frame_stddev <= BLANK_FRAME_MAX_STDDEV
        ) or (
            frame_mean <= BLANK_FRAME_DARK_MEAN_LIMIT
            and dark_ratio >= BLANK_FRAME_DARK_RATIO_LIMIT
        )

    def _start_video_thread(self):
        self.running = True
        if self.video_source == "browser":
            if self.camera_config is None:
                self.camera_config = load_camera_config("camera.json")
            self.video_capture = BrowserJpegCapture(self.camera_config)
            thread = threading.Thread(target=self._video_loop, daemon=True)
            thread.start()
            return

        ffmpeg_bin = shutil.which("ffmpeg")
        if ffmpeg_bin:
            try:
                self.ffmpeg_proc = subprocess.Popen(
                    [
                        ffmpeg_bin,
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-fflags",
                        "nobuffer+discardcorrupt",
                        "-flags",
                        "low_delay",
                        "-probesize",
                        "32",
                        "-analyzeduration",
                        "0",
                        "-max_delay",
                        "0",
                        "-rtsp_transport",
                        "tcp",
                        "-i",
                        self.rtsp_uri,
                        "-an",
                        "-vf",
                        f"scale={FRAME_WIDTH}:{FRAME_HEIGHT}",
                        "-f",
                        "rawvideo",
                        "-pix_fmt",
                        "bgr24",
                        "-",
                    ],
                    stdout=subprocess.PIPE,
                    # An unread stderr pipe can fill up and stall FFmpeg.
                    stderr=subprocess.DEVNULL,
                    bufsize=0,
                )
                self.video_capture = None
            except Exception:
                self.ffmpeg_proc = None

        if self.ffmpeg_proc is None:
            self.video_capture = cv2.VideoCapture(self.rtsp_uri)
            if self.video_capture is not None:
                self.video_capture.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            if not self.video_capture.isOpened():
                messagebox.showerror("Stream Error", f"Unable to open RTSP stream: {self.rtsp_uri}")
                self.destroy()
                return
            self.capture_thread = threading.Thread(
                target=self._capture_latest_frame_loop,
                daemon=True,
            )
            self.capture_thread.start()

        thread = threading.Thread(target=self._video_loop, daemon=True)
        thread.start()

    def _capture_latest_frame_loop(self):
        while self.running and self.video_capture is not None:
            success, frame = self.video_capture.read()
            if not success or frame is None:
                time.sleep(0.05)
                continue
            with self.capture_lock:
                self.latest_capture_frame = frame
            self.capture_event.set()

    def _read_ffmpeg_frame(self, expected_bytes):
        """Read the newest complete frame, dropping any already-queued ones."""
        latest = self._read_ffmpeg_exact(expected_bytes)
        if latest is None:
            return None
        stdout_fd = self.ffmpeg_proc.stdout.fileno()
        while self.running:
            readable, _, _ = select.select([stdout_fd], [], [], 0)
            if not readable:
                break
            nxt = self._read_ffmpeg_exact(expected_bytes)
            if nxt is None:
                break
            latest = nxt
        return latest

    def _read_ffmpeg_exact(self, expected_bytes):
        """Read exactly one raw frame without discarding partial pipe reads."""
        if self.ffmpeg_proc is None or self.ffmpeg_proc.stdout is None:
            return None

        frame_data = bytearray()
        deadline = time.monotonic() + FRAME_READ_TIMEOUT_SECONDS
        stdout_fd = self.ffmpeg_proc.stdout.fileno()

        while self.running and len(frame_data) < expected_bytes:
            if self.ffmpeg_proc.poll() is not None:
                return None

            remaining_time = deadline - time.monotonic()
            if remaining_time <= 0:
                return None

            readable, _, _ = select.select([stdout_fd], [], [], remaining_time)
            if not readable:
                return None

            chunk = os.read(stdout_fd, expected_bytes - len(frame_data))
            if not chunk:
                return None
            frame_data.extend(chunk)

        return bytes(frame_data) if len(frame_data) == expected_bytes else None

    def _video_loop(self):
        expected = FRAME_WIDTH * FRAME_HEIGHT * 3

        while self.running:
            loop_started = time.monotonic()
            if self.video_source == "browser":
                success, frame = self.video_capture.read()
                if not success or frame is None:
                    time.sleep(0.1)
                    continue
            elif self.ffmpeg_proc is not None and self.ffmpeg_proc.stdout is not None:
                chunk = self._read_ffmpeg_frame(expected)
                if chunk is None:
                    break
                frame = np.frombuffer(chunk, dtype=np.uint8).reshape(
                    (FRAME_HEIGHT, FRAME_WIDTH, 3)
                )
            else:
                if not self.capture_event.wait(timeout=1.0):
                    continue
                with self.capture_lock:
                    frame = self.latest_capture_frame
                    self.latest_capture_frame = None
                self.capture_event.clear()
                if frame is None:
                    continue

            if self._is_black_frame(frame):
                # Match the browser viewer: failed/blank captures never
                # replace the last valid image on screen.
                self.blank_frame_count += 1
                continue
            self.blank_frame_count = 0

            frame = self._prepare_display_frame(frame)

            src_h, src_w = frame.shape[:2]
            disp_w, disp_h = self._fit_display_size(src_w, src_h)
            if (disp_w, disp_h) != (src_w, src_h):
                frame = cv2.resize(frame, (disp_w, disp_h), interpolation=cv2.INTER_LINEAR)

            try:
                self.display_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self.display_queue.put_nowait((frame, self.video_source))
            except queue.Full:
                pass
            remaining = self.refresh_ms / 1000.0 - (time.monotonic() - loop_started)
            if remaining > 0:
                time.sleep(remaining)

    def _drain_display_queue(self):
        if not self.running:
            return
        try:
            frame, source = self.display_queue.get_nowait()
        except queue.Empty:
            self.after(15, self._drain_display_queue)
            return

        if PIL_AVAILABLE:
            rgb_frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            self.photo_image = ImageTk.PhotoImage(Image.fromarray(rgb_frame))
        else:
            ret, buf = cv2.imencode('.png', frame)
            if ret:
                png_bytes = buf.tobytes()
                b64_data = base64.b64encode(png_bytes).decode('ascii')
                self.photo_image = tk.PhotoImage(data=b64_data)

        if self.photo_image is not None:
            self.video_label.config(image=self.photo_image)
            self.status_label.config(
                text=(
                    f"Streaming browser JPEG {frame.shape[1]}x{frame.shape[0]}"
                    if source == "browser"
                    else f"Streaming {FRAME_WIDTH}x{FRAME_HEIGHT} from: {self.rtsp_uri}"
                )
            )
            self._update_fps()
        self.after(15, self._drain_display_queue)

    def _prepare_display_frame(self, frame):
        """Extension point for optional frame processing such as detection."""
        return frame

    def _update_fps(self):
        self._fps_frame_count += 1
        now = time.monotonic()
        elapsed = now - self._fps_last_update
        if elapsed < 0.5:
            return
        fps = self._fps_frame_count / elapsed
        self.fps_label.config(text=f"{fps:.1f} FPS")
        self._fps_frame_count = 0
        self._fps_last_update = now

    def _run_ptz_background(self, fn, error_title):
        def worker():
            try:
                fn()
            except Exception as exc:
                self.after(0, lambda e=exc: self._report_ptz_error(error_title, e))

        threading.Thread(target=worker, daemon=True).start()

    def _report_ptz_error(self, title, exc):
        messagebox.showerror(title, str(exc))
        self.status_label.config(text=f"{title}: {exc}")

    def _send_pan_tilt(self, x, y):
        self._run_ptz_background(
            lambda: self._jog_relative(x=x, y=y, zoom=None, stop_after_ms=PAN_TILT_DURATION_MS),
            "PTZ Error",
        )
        self.status_label.config(text=f"Pan/Tilt command sent: x={x} y={y}")

    def _send_zoom(self, zoom):
        self._run_ptz_background(
            lambda: self._jog_relative(x=None, y=None, zoom=zoom, stop_after_ms=500),
            "PTZ Error",
        )
        self.status_label.config(text=f"Zoom command sent: {zoom}")

    def _jog_relative(self, x=None, y=None, zoom=None, stop_after_ms=500):
        # Keep the RelativeMove that actually drives this camera, and overlap
        # a Stop on a second HTTP connection so it can cut the motion short.
        def stop_later():
            time.sleep(stop_after_ms / 1000.0)
            if not self.ptz_controller.ptz_xaddr or not self.ptz_controller.profile_token:
                return
            ptz_module.send_ptz_stop(
                self.ptz_controller.ptz_xaddr,
                self.ptz_controller.profile_token,
                auth_header=self.ptz_controller.auth_header,
                pan_tilt=zoom is None,
                zoom=zoom is not None,
                wait_for_response=True,
            )

        threading.Thread(target=stop_later, daemon=True).start()
        self.ptz_controller.move(x=x, y=y, zoom=zoom, wait_for_response=True)

    def _on_close(self):
        self.running = False
        self.capture_event.set()
        if self.ffmpeg_proc is not None and self.ffmpeg_proc.poll() is None:
            self.ffmpeg_proc.terminate()
            try:
                self.ffmpeg_proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.ffmpeg_proc.kill()
        if self.video_capture:
            self.video_capture.release()
        self.destroy()


def parse_args():
    parser = argparse.ArgumentParser(
        description=(
            f"Run a {FRAME_WIDTH}x{FRAME_HEIGHT} low-latency RTSP viewer "
            "and PTZ control GUI."
        )
    )
    parser.add_argument("--config", default="camera.json", help="Path to camera JSON config file")
    parser.add_argument(
        "--rtsp-path",
        default=HIGH_RES_RTSP_PATH,
        help=f"RTSP path suffix to use (default: {HIGH_RES_RTSP_PATH})",
    )
    parser.add_argument("--device-service-url", help="Explicit ONVIF device service URL")
    parser.add_argument("--device-service-scheme", default="http", choices=["http", "https"], help="Device service scheme")
    parser.add_argument("--device-service-port", type=int, default=8080, help="Device service port")
    parser.add_argument("--device-service-path", default="/onvif/device_service", help="Device service path")
    parser.add_argument(
        "--video-source",
        choices=["browser", "rtsp"],
        default="rtsp",
        help="Video source: stable browser JPEG endpoint or RTSP/FFmpeg (default: rtsp)",
    )
    parser.add_argument(
        "--ptz-mode",
        choices=["auto", "native", "onvif"],
        default="native",
        help="PTZ protocol: native SV3C CGI, ONVIF, or auto (default: native)",
    )
    parser.add_argument(
        "--ptz-speed",
        type=int,
        choices=range(1, 13),
        metavar="1-12",
        default=12,
        help="Native SV3C PTZ speed (default: 12)",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    config = load_camera_config(args.config)
    rtsp_uri = build_rtsp_uri(config, args.rtsp_path)

    if args.ptz_mode in ("auto", "native"):
        ptz_controller = NativePTZController(config, speed=args.ptz_speed)
    else:
        try:
            ptz_controller = PTZController(
                config,
                device_service_url=args.device_service_url,
                device_service_scheme=args.device_service_scheme,
                device_service_port=args.device_service_port,
                device_service_path=args.device_service_path,
            )
        except Exception as exc:
            ptz_controller = UnavailablePTZController(exc)

    app = CameraLiveApp(rtsp_uri, ptz_controller, config, video_source=args.video_source)
    if isinstance(ptz_controller, UnavailablePTZController):
        app.status_label.config(text=f"PTZ unavailable: {ptz_controller.error}")
    app.mainloop()


if __name__ == "__main__":
    main()
