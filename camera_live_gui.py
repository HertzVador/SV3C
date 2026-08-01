#!/usr/bin/env python3
"""Small GUI to display a live RTSP stream and send incremental PTZ commands."""

import argparse
import base64
import json
import threading
import time
from urllib.parse import quote_plus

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
PAN_TILT_STEP = 0.1
ZOOM_STEP = 0.05
PAN_TILT_DURATION_MS = 300


def load_camera_config(path):
    with open(path, "r", encoding="utf-8") as handle:
        config = json.load(handle)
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

    def move(self, x=None, y=None, zoom=None):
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
        )
        if not reachable:
            raise RuntimeError(f"Failed to send PTZ command: {reason}")
        if status != 200:
            raise RuntimeError(f"PTZ command failed: {status} {reason}")
        return response

    def continuous_move(self, x=None, y=None, zoom=None):
        if not self.ptz_xaddr or not self.profile_token:
            raise RuntimeError("PTZ controller is not initialized")

        move_body = ptz_module.build_continuous_move_body(self.profile_token, x=x, y=y, zoom=zoom)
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
        )
        if not reachable:
            raise RuntimeError(f"Failed to send continuous PTZ command: {reason}")
        if status != 200:
            raise RuntimeError(f"Continuous PTZ command failed: {status} {reason}")
        return response


class CameraLiveApp(tk.Tk):
    def __init__(self, rtsp_uri, ptz_controller, refresh_ms=40):
        super().__init__()
        self.title("Camera Live Stream + PTZ")
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.rtsp_uri = rtsp_uri
        self.ptz_controller = ptz_controller
        self.refresh_ms = refresh_ms
        self.video_capture = None
        self.running = False
        self.photo_image = None

        self._build_ui()
        self._start_video_thread()

    def _build_ui(self):
        self.status_label = tk.Label(self, text="Starting video stream...", anchor="w")
        self.status_label.pack(fill="x", padx=8, pady=4)

        self.video_label = tk.Label(self, bg="black")
        self.video_label.pack(fill="both", expand=True, padx=8, pady=4)

        controls = tk.Frame(self)
        controls.pack(fill="x", padx=8, pady=4)

        btn_up = tk.Button(controls, text="Up", command=lambda: self._send_pan_tilt(0, -PAN_TILT_STEP), width=10)
        btn_down = tk.Button(controls, text="Down", command=lambda: self._send_pan_tilt(0, PAN_TILT_STEP), width=10)
        btn_left = tk.Button(controls, text="Left", command=lambda: self._send_pan_tilt(-PAN_TILT_STEP, 0), width=10)
        btn_right = tk.Button(controls, text="Right", command=lambda: self._send_pan_tilt(PAN_TILT_STEP, 0), width=10)
        btn_zoom_in = tk.Button(controls, text="Zoom +", command=lambda: self._send_zoom(ZOOM_STEP), width=10)
        btn_zoom_out = tk.Button(controls, text="Zoom -", command=lambda: self._send_zoom(-ZOOM_STEP), width=10)

        btn_left.grid(row=0, column=0, padx=4, pady=2)
        btn_up.grid(row=0, column=1, padx=4, pady=2)
        btn_down.grid(row=0, column=2, padx=4, pady=2)
        btn_right.grid(row=0, column=3, padx=4, pady=2)
        btn_zoom_in.grid(row=0, column=4, padx=4, pady=2)
        btn_zoom_out.grid(row=0, column=5, padx=4, pady=2)

    def _start_video_thread(self):
        self.running = True
        self.video_capture = cv2.VideoCapture(self.rtsp_uri)
        if not self.video_capture.isOpened():
            messagebox.showerror("Stream Error", f"Unable to open RTSP stream: {self.rtsp_uri}")
            self.destroy()
            return

        thread = threading.Thread(target=self._video_loop, daemon=True)
        thread.start()

    def _video_loop(self):
        while self.running:
            success, frame = self.video_capture.read()
            if not success or frame is None:
                self.status_label.config(text="Unable to read stream frame; retrying...")
                time.sleep(0.5)
                continue

            frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            if PIL_AVAILABLE:
                image = Image.fromarray(frame)
                image = image.resize((640, 360), Image.LANCZOS)
                self.photo_image = ImageTk.PhotoImage(image)
            else:
                height, width = frame.shape[:2]
                resized = cv2.resize(frame, (640, int(640 * height / width)))
                ret, buf = cv2.imencode('.png', resized)
                if not ret:
                    self.status_label.config(text="Failed to encode video frame")
                    time.sleep(self.refresh_ms / 1000.0)
                    continue
                png_bytes = buf.tobytes()
                b64_data = base64.b64encode(png_bytes).decode('ascii')
                self.photo_image = tk.PhotoImage(data=b64_data)
            self.video_label.config(image=self.photo_image)
            self.status_label.config(text=f"Streaming from: {self.rtsp_uri}")
            time.sleep(self.refresh_ms / 1000.0)

    def _send_move(self, x, y, zoom):
        try:
            response = self.ptz_controller.move(x=x, y=y, zoom=zoom)
            self.status_label.config(text=f"PTZ sent: x={x} y={y} zoom={zoom}")
            return response
        except Exception as exc:
            messagebox.showerror("PTZ Error", str(exc))
            self.status_label.config(text=f"PTZ error: {exc}")

    def _send_pan_tilt(self, x, y):
        try:
            response = self.ptz_controller.continuous_move(x=x, y=y, zoom=None)
            self.status_label.config(text=f"Pan/Tilt command sent: x={x} y={y}")
            self.after(PAN_TILT_DURATION_MS, self._stop_pan_tilt)
            return response
        except Exception as exc:
            messagebox.showerror("PTZ Error", str(exc))
            self.status_label.config(text=f"PTZ error: {exc}")

    def _send_zoom(self, zoom):
        try:
            response = self.ptz_controller.continuous_move(x=None, y=None, zoom=zoom)
            self.status_label.config(text=f"Zoom command sent: {zoom}")
            self.after(500, self._stop_zoom)
            return response
        except Exception as exc:
            messagebox.showerror("PTZ Error", str(exc))
            self.status_label.config(text=f"PTZ error: {exc}")

    def _stop_pan_tilt(self):
        try:
            ptz_module.send_ptz_stop(self.ptz_controller.ptz_xaddr, self.ptz_controller.profile_token, auth_header=self.ptz_controller.auth_header, pan_tilt=True, zoom=False)
            self.status_label.config(text="Pan/Tilt stop sent")
        except Exception as exc:
            messagebox.showerror("PTZ Stop Error", str(exc))
            self.status_label.config(text=f"PTZ stop error: {exc}")

    def _stop_zoom(self):
        try:
            ptz_module.send_ptz_stop(self.ptz_controller.ptz_xaddr, self.ptz_controller.profile_token, auth_header=self.ptz_controller.auth_header, pan_tilt=False, zoom=True)
            self.status_label.config(text="Zoom stop sent")
        except Exception as exc:
            messagebox.showerror("PTZ Stop Error", str(exc))
            self.status_label.config(text=f"PTZ stop error: {exc}")

    def _on_close(self):
        self.running = False
        if self.video_capture:
            self.video_capture.release()
        self.destroy()


def parse_args():
    parser = argparse.ArgumentParser(description="Run a small live RTSP viewer and PTZ control GUI.")
    parser.add_argument("--config", default="camera.json", help="Path to camera JSON config file")
    parser.add_argument("--rtsp-path", default=DEFAULT_RTSP_PATH, help="RTSP path suffix to use for the stream")
    parser.add_argument("--device-service-url", help="Explicit ONVIF device service URL")
    parser.add_argument("--device-service-scheme", default="http", choices=["http", "https"], help="Device service scheme")
    parser.add_argument("--device-service-port", type=int, default=8080, help="Device service port")
    parser.add_argument("--device-service-path", default="/onvif/device_service", help="Device service path")
    return parser.parse_args()


def main():
    args = parse_args()
    config = load_camera_config(args.config)
    rtsp_uri = build_rtsp_uri(config, args.rtsp_path)

    try:
        ptz_controller = PTZController(
            config,
            device_service_url=args.device_service_url,
            device_service_scheme=args.device_service_scheme,
            device_service_port=args.device_service_port,
            device_service_path=args.device_service_path,
        )
    except Exception as exc:
        messagebox.showerror("PTZ Initialization Failed", str(exc))
        raise

    app = CameraLiveApp(rtsp_uri, ptz_controller)
    app.mainloop()


if __name__ == "__main__":
    main()
