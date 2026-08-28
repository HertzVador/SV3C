#!/usr/bin/env python3
"""Native 2560x1440 RTSP viewer with YOLO26 detection or segmentation.

This is camera_live_gui_shd.py plus an async YOLO26 overlay. Inference defaults
to CPU; pass --device cuda later without changing the viewer.
"""

import argparse
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field

import cv2
import numpy as np
import tkinter as tk
from tkinter import messagebox, ttk

import camera_live_gui_highres as viewer


# Same native stream as camera_live_gui_shd.py
viewer.HIGH_RES_RTSP_PATH = "11"
viewer.FRAME_WIDTH = 2560
viewer.FRAME_HEIGHT = 1440

DETECTOR_MODELS = (
    ("Detect · nano", "yolo26n.pt"),
    ("Detect · small", "yolo26s.pt"),
    ("Detect · medium", "yolo26m.pt"),
    ("Detect · large", "yolo26l.pt"),
    ("Detect · xlarge", "yolo26x.pt"),
    ("Segment · nano", "yolo26n-seg.pt"),
    ("Segment · small", "yolo26s-seg.pt"),
    ("Segment · medium", "yolo26m-seg.pt"),
    ("Segment · large", "yolo26l-seg.pt"),
    ("Segment · xlarge", "yolo26x-seg.pt"),
    ("RT-DETR · large", "rtdetr-l.pt"),
    ("RT-DETR · xlarge", "rtdetr-x.pt"),
)
MODEL_BY_LABEL = {label: path for label, path in DETECTOR_MODELS}
LABEL_BY_MODEL = {path: label for label, path in DETECTOR_MODELS}

_MASK_PALETTE = (
    (0, 220, 0),
    (0, 180, 255),
    (255, 160, 0),
    (180, 80, 255),
    (50, 220, 220),
    (255, 80, 80),
    (220, 220, 50),
    (80, 120, 255),
)


def _color_for_class(class_id):
    return _MASK_PALETTE[int(class_id) % len(_MASK_PALETTE)]


@dataclass(frozen=True)
class Detection:
    x1: int
    y1: int
    x2: int
    y2: int
    class_id: int
    score: float
    label: str
    mask: tuple = field(default_factory=tuple)


class UltralyticsYolo26Backend:
    def __init__(self, model_path, device, imgsz, confidence):
        try:
            from ultralytics import RTDETR, YOLO
        except ImportError as exc:
            raise RuntimeError(
                "Ultralytics is required for YOLO26/RT-DETR. Install it with: "
                "pip install ultralytics"
            ) from exc

        self.model_path = model_path
        stem = os.path.basename(str(model_path)).lower()
        if stem.startswith("rtdetr"):
            self.model = RTDETR(model_path)
        else:
            self.model = YOLO(model_path)
        self.device = device
        self.imgsz = imgsz
        self.confidence = confidence
        self.class_names = self.model.names
        self.task = getattr(self.model, "task", "detect")

    @property
    def name(self):
        stem = os.path.basename(str(self.model_path)).lower()
        if stem.startswith("rtdetr"):
            family = "RT-DETR"
        elif stem.endswith("-seg.pt"):
            family = "YOLO26/seg"
        else:
            family = "YOLO26/det"
        return f"{family}/{self.device}"

    def infer(self, frame):
        results = self.model.predict(
            source=frame,
            device=self.device,
            imgsz=self.imgsz,
            conf=self.confidence,
            verbose=False,
        )
        if not results:
            return []

        result = results[0]
        if result.boxes is None or len(result.boxes) == 0:
            return []

        height, width = frame.shape[:2]
        detections = []
        xyxy = result.boxes.xyxy.cpu().numpy()
        classes = result.boxes.cls.cpu().numpy()
        scores = result.boxes.conf.cpu().numpy()
        names = result.names or self.class_names or {}
        masks_xy = result.masks.xy if result.masks is not None else None

        for index, (box, class_id, score) in enumerate(zip(xyxy, classes, scores)):
            class_id = int(class_id)
            mask = ()
            if masks_xy is not None and index < len(masks_xy) and masks_xy[index] is not None:
                polygon = np.asarray(masks_xy[index], dtype=np.float32)
                if polygon.size:
                    mask = tuple(
                        (int(np.clip(x, 0, width - 1)), int(np.clip(y, 0, height - 1)))
                        for x, y in polygon
                    )
            detections.append(
                Detection(
                    int(np.clip(box[0], 0, width - 1)),
                    int(np.clip(box[1], 0, height - 1)),
                    int(np.clip(box[2], 0, width - 1)),
                    int(np.clip(box[3], 0, height - 1)),
                    class_id,
                    float(score),
                    str(names.get(class_id, class_id)),
                    mask,
                )
            )
        return detections

    def close(self):
        self.model = None


class Yolo26CameraLiveApp(viewer.CameraLiveApp):
    def __init__(self, rtsp_uri, ptz_controller, detector_args):
        self.detector_args = detector_args
        self.detector = None
        self.detection_enabled = False
        self.detection_thread = None
        self.detection_event = threading.Event()
        self.detection_lock = threading.Lock()
        self.pending_frame = None
        self.latest_detections = []
        self.latest_inference_ms = 0.0
        self.inference_timestamps = deque()
        self.inference_fps = 0.0
        super().__init__(rtsp_uri, ptz_controller)
        self.title(
            f"Camera Live Stream + PTZ + YOLO26 "
            f"({viewer.FRAME_WIDTH}x{viewer.FRAME_HEIGHT})"
        )
        self.after(200, self._start_yolo)

    def _build_ui(self):
        super()._build_ui()
        yolo_controls = tk.Frame(self)
        yolo_controls.grid(row=3, column=0, sticky="ew", padx=8, pady=4)
        self.yolo_button = tk.Button(
            yolo_controls, text="Start YOLO26", command=self._toggle_yolo, width=16
        )
        self.yolo_button.pack(side="left")

        tk.Label(yolo_controls, text="Model").pack(side="left", padx=(12, 4))
        initial = LABEL_BY_MODEL.get(self.detector_args.model, DETECTOR_MODELS[0][0])
        if self.detector_args.model not in LABEL_BY_MODEL:
            self.detector_args.model = MODEL_BY_LABEL[initial]
        self.model_var = tk.StringVar(value=initial)
        self.model_selector = ttk.Combobox(
            yolo_controls,
            textvariable=self.model_var,
            values=[label for label, _ in DETECTOR_MODELS],
            state="readonly",
            width=18,
        )
        self.model_selector.pack(side="left")
        self.model_selector.bind("<<ComboboxSelected>>", self._on_model_selected)

        self.yolo_status = tk.Label(
            yolo_controls, text="YOLO26 starting...", anchor="w"
        )
        self.yolo_status.pack(side="left", fill="x", expand=True, padx=8)

    def _start_yolo(self):
        if not self.detection_enabled:
            self._toggle_yolo()

    def _selected_model_path(self):
        return MODEL_BY_LABEL.get(self.model_var.get(), self.detector_args.model)

    def _on_model_selected(self, _event=None):
        path = self._selected_model_path()
        if self.detector is not None and self.detector.model_path == path:
            return
        was_running = self.detection_enabled
        if was_running:
            self._stop_yolo()
        if self.detector is not None:
            self.detector.close()
        self.detector = None
        self.detector_args.model = path
        if was_running:
            self._toggle_yolo()

    def _stop_yolo(self):
        self.detection_enabled = False
        self.yolo_button.config(text="Start YOLO26")
        self.yolo_status.config(text="YOLO26 disabled")
        with self.detection_lock:
            self.pending_frame = None
            self.latest_detections = []

    def _toggle_yolo(self):
        if self.detection_enabled:
            self._stop_yolo()
            return

        self.detector_args.model = self._selected_model_path()
        try:
            if self.detector is None or self.detector.model_path != self.detector_args.model:
                self.yolo_status.config(text=f"Loading {self.detector_args.model}...")
                self.update_idletasks()
                if self.detector is not None:
                    self.detector.close()
                self.detector = UltralyticsYolo26Backend(
                    self.detector_args.model,
                    self.detector_args.device,
                    self.detector_args.imgsz,
                    self.detector_args.confidence,
                )
        except Exception as exc:
            self.detector = None
            self.yolo_status.config(text="YOLO26 failed to load")
            messagebox.showerror("YOLO26 initialization failed", str(exc))
            return

        self.detection_enabled = True
        self.yolo_button.config(text="Stop YOLO26")
        self.yolo_status.config(
            text=f"YOLO26 enabled: {self.detector.name} conf={self.detector_args.confidence:.2f}"
        )
        if self.detection_thread is None or not self.detection_thread.is_alive():
            self.detection_thread = threading.Thread(
                target=self._detection_loop, daemon=True
            )
            self.detection_thread.start()

    def _prepare_display_frame(self, frame):
        if not self.detection_enabled:
            return frame

        height, width = frame.shape[:2]
        imgsz = max(32, int(self.detector_args.imgsz))
        scale = imgsz / max(height, width)
        small_w = max(1, int(round(width * scale)))
        small_h = max(1, int(round(height * scale)))
        small = cv2.resize(frame, (small_w, small_h), interpolation=cv2.INTER_LINEAR)

        with self.detection_lock:
            self.pending_frame = (small, width / small_w, height / small_h)
            detections = tuple(self.latest_detections)
            inference_ms = self.latest_inference_ms
            inference_fps = self.inference_fps
        self.detection_event.set()

        status = (
            f"YOLO26 {self.detector_args.device} | "
            f"Det {inference_fps:.1f} FPS | "
            f"{inference_ms:.0f} ms | "
            f"{len(detections)} objects"
        )
        if not detections:
            self.yolo_status.config(text=status)
            return frame

        annotated = np.array(frame, copy=True)
        has_masks = any(det.mask for det in detections)
        if has_masks:
            overlay = annotated.copy()
            for detection in detections:
                if len(detection.mask) < 3:
                    continue
                pts = np.asarray(detection.mask, dtype=np.int32).reshape((-1, 1, 2))
                cv2.fillPoly(overlay, [pts], _color_for_class(detection.class_id))
            cv2.addWeighted(overlay, 0.4, annotated, 0.6, 0, annotated)

        box_scale = max(width / 1280.0, 1.0)
        thickness = max(2, int(round(2 * box_scale)))
        font_scale = 0.6 * box_scale
        for detection in detections:
            color = _color_for_class(detection.class_id)
            cv2.rectangle(
                annotated,
                (detection.x1, detection.y1),
                (detection.x2, detection.y2),
                color,
                thickness,
            )
            if len(detection.mask) >= 3:
                pts = np.asarray(detection.mask, dtype=np.int32).reshape((-1, 1, 2))
                cv2.polylines(annotated, [pts], True, color, max(1, thickness - 1))
            label = f"{detection.label} {detection.score:.2f}"
            cv2.putText(
                annotated,
                label,
                (detection.x1, max(24, detection.y1 - 8)),
                cv2.FONT_HERSHEY_SIMPLEX,
                font_scale,
                color,
                max(1, thickness - 1),
                cv2.LINE_AA,
            )
        self.yolo_status.config(text=status)
        return annotated

    @staticmethod
    def _trim_timestamps(timestamps, now):
        while timestamps and now - timestamps[0] > 1.0:
            timestamps.popleft()

    @staticmethod
    def _calculate_fps(timestamps):
        if len(timestamps) < 2:
            return 0.0
        duration = timestamps[-1] - timestamps[0]
        return (len(timestamps) - 1) / duration if duration > 0 else 0.0

    def _detection_loop(self):
        while self.running:
            self.detection_event.wait(timeout=0.5)
            if not self.running:
                break
            if not self.detection_enabled:
                self.detection_event.clear()
                continue

            self.detection_event.clear()
            with self.detection_lock:
                pending = self.pending_frame
                self.pending_frame = None
            if pending is None:
                continue
            frame, scale_x, scale_y = pending

            started = time.perf_counter()
            try:
                detections = self.detector.infer(frame)
            except Exception as exc:
                self.detection_enabled = False
                self.after(0, self._report_detection_error, str(exc))
                continue
            if scale_x != 1.0 or scale_y != 1.0:
                detections = [
                    Detection(
                        int(det.x1 * scale_x),
                        int(det.y1 * scale_y),
                        int(det.x2 * scale_x),
                        int(det.y2 * scale_y),
                        det.class_id,
                        det.score,
                        det.label,
                        tuple((int(x * scale_x), int(y * scale_y)) for x, y in det.mask),
                    )
                    for det in detections
                ]
            elapsed_ms = (time.perf_counter() - started) * 1000
            completed_at = time.monotonic()
            self.inference_timestamps.append(completed_at)
            self._trim_timestamps(self.inference_timestamps, completed_at)
            inference_fps = self._calculate_fps(self.inference_timestamps)
            with self.detection_lock:
                self.latest_detections = detections
                self.latest_inference_ms = elapsed_ms
                self.inference_fps = inference_fps

    def _report_detection_error(self, error):
        self.yolo_button.config(text="Start YOLO26")
        self.yolo_status.config(text="YOLO26 stopped after an inference error")
        messagebox.showerror("YOLO26 inference failed", error)

    def _on_close(self):
        self.detection_enabled = False
        self.detection_event.set()
        if self.detector is not None:
            self.detector.close()
        super()._on_close()


def parse_args():
    parser = argparse.ArgumentParser(
        description=(
            "Run the native 2560x1440 RTSP viewer with YOLO26 object detection."
        )
    )
    parser.add_argument("--config", default="camera.json")
    parser.add_argument("--rtsp-path", default="11")
    parser.add_argument("--device-service-url")
    parser.add_argument("--device-service-scheme", default="http", choices=["http", "https"])
    parser.add_argument("--device-service-port", type=int, default=8080)
    parser.add_argument("--device-service-path", default="/onvif/device_service")
    parser.add_argument(
        "--model",
        default="yolo26n.pt",
        help="Weights to load (default: yolo26n.pt). Also yolo26n-seg.pt, rtdetr-l.pt, ...",
    )
    parser.add_argument(
        "--device",
        default="cpu",
        help="Ultralytics device string (default: cpu)",
    )
    parser.add_argument("--imgsz", type=int, default=640, help="YOLO inference size")
    parser.add_argument("--confidence", type=float, default=0.15)
    return parser.parse_args()


def main():
    args = parse_args()
    config = viewer.load_camera_config(args.config)
    rtsp_uri = viewer.build_rtsp_uri(config, args.rtsp_path)
    try:
        ptz_controller = viewer.PTZController(
            config,
            device_service_url=args.device_service_url,
            device_service_scheme=args.device_service_scheme,
            device_service_port=args.device_service_port,
            device_service_path=args.device_service_path,
        )
    except Exception as exc:
        ptz_controller = viewer.UnavailablePTZController(exc)

    app = Yolo26CameraLiveApp(rtsp_uri, ptz_controller, args)
    if isinstance(ptz_controller, viewer.UnavailablePTZController):
        app.status_label.config(text=f"PTZ unavailable: {ptz_controller.error}")
    app.mainloop()


if __name__ == "__main__":
    main()
