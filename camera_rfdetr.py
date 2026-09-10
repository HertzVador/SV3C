#!/usr/bin/env python3
"""Native 2560x1440 RTSP viewer with Roboflow RF-DETR detection/segmentation.

This is camera_live_gui_shd.py plus an async RF-DETR overlay. Segmentation
models (RFDETRSeg*) are the RT-DETR-with-masks family used by Roboflow.
Inference uses whatever device PyTorch has; this venv is CPU-only unless you
install a CUDA torch build.
"""

import argparse
import threading
import time
from collections import deque
from dataclasses import dataclass, field

import cv2
import numpy as np
import tkinter as tk
from tkinter import messagebox, ttk

import camera_live_gui_highres as viewer


viewer.HIGH_RES_RTSP_PATH = "11"
viewer.FRAME_WIDTH = 2560
viewer.FRAME_HEIGHT = 1440

DETECTOR_MODELS = (
    ("Detect · nano", "RFDETRNano"),
    ("Detect · small", "RFDETRSmall"),
    ("Detect · medium", "RFDETRMedium"),
    ("Detect · large", "RFDETRLarge"),
    ("Segment · nano", "RFDETRSegNano"),
    ("Segment · small", "RFDETRSegSmall"),
    ("Segment · medium", "RFDETRSegMedium"),
    ("Segment · large", "RFDETRSegLarge"),
    ("Segment · xlarge", "RFDETRSegXLarge"),
    ("Segment · 2xlarge", "RFDETRSeg2XLarge"),
)
MODEL_BY_LABEL = {label: name for label, name in DETECTOR_MODELS}
LABEL_BY_MODEL = {name: label for label, name in DETECTOR_MODELS}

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


def _coco_label(class_id, names):
    if class_id in names:
        return str(names[class_id])
    if class_id + 1 in names:
        return str(names[class_id + 1])
    return str(class_id)


def _mask_to_polygon(mask):
    if mask is None:
        return ()
    binary = np.asarray(mask)
    if binary.ndim == 3:
        binary = np.squeeze(binary)
    binary = (binary > 0.5).astype(np.uint8)
    if binary.ndim != 2 or not binary.any():
        return ()
    contours, _ = cv2.findContours(binary, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return ()
    contour = max(contours, key=cv2.contourArea).reshape(-1, 2)
    if len(contour) < 3:
        return ()
    return tuple((int(x), int(y)) for x, y in contour)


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


class RoboflowRfDetrBackend:
    def __init__(self, model_name, confidence):
        try:
            import rfdetr
            from rfdetr.assets.coco_classes import COCO_CLASSES
        except ImportError as exc:
            raise RuntimeError(
                "rfdetr is required. Install it with: pip install rfdetr"
            ) from exc

        model_cls = getattr(rfdetr, model_name, None)
        if model_cls is None:
            raise RuntimeError(f"Unknown RF-DETR model class: {model_name}")

        self.model_name = model_name
        self.model = model_cls()
        self.confidence = confidence
        self.class_names = COCO_CLASSES
        self.is_seg = "Seg" in model_name

    @property
    def name(self):
        kind = "seg" if self.is_seg else "det"
        return f"RF-DETR/{kind}/{self.model_name}"

    def infer(self, frame_bgr):
        rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
        height, width = frame_bgr.shape[:2]
        result = self.model.predict(rgb, threshold=self.confidence)
        if result is None or getattr(result, "xyxy", None) is None or len(result.xyxy) == 0:
            return []

        xyxy = np.asarray(result.xyxy)
        class_ids = np.asarray(result.class_id)
        scores = np.asarray(result.confidence)
        masks = getattr(result, "mask", None)

        detections = []
        for index, (box, class_id, score) in enumerate(zip(xyxy, class_ids, scores)):
            class_id = int(class_id)
            mask = ()
            if masks is not None and index < len(masks):
                mask = _mask_to_polygon(masks[index])
            detections.append(
                Detection(
                    int(np.clip(box[0], 0, width - 1)),
                    int(np.clip(box[1], 0, height - 1)),
                    int(np.clip(box[2], 0, width - 1)),
                    int(np.clip(box[3], 0, height - 1)),
                    class_id,
                    float(score),
                    _coco_label(class_id, self.class_names),
                    mask,
                )
            )
        return detections

    def close(self):
        self.model = None


class RfDetrCameraLiveApp(viewer.CameraLiveApp):
    def __init__(self, rtsp_uri, ptz_controller, detector_args, config=None, video_source="rtsp"):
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
        super().__init__(
            rtsp_uri,
            ptz_controller,
            config=config,
            video_source=video_source,
        )
        self.title(
            f"Camera Live Stream + PTZ + RF-DETR "
            f"({viewer.FRAME_WIDTH}x{viewer.FRAME_HEIGHT})"
        )
        self.after(200, self._start_detector)

    def _build_ui(self):
        super()._build_ui()
        controls = tk.Frame(self)
        controls.grid(row=3, column=0, sticky="ew", padx=8, pady=4)
        self.detector_button = tk.Button(
            controls, text="Start RF-DETR", command=self._toggle_detector, width=16
        )
        self.detector_button.pack(side="left")

        tk.Label(controls, text="Model").pack(side="left", padx=(12, 4))
        initial = LABEL_BY_MODEL.get(self.detector_args.model, DETECTOR_MODELS[4][0])
        if self.detector_args.model not in LABEL_BY_MODEL:
            self.detector_args.model = MODEL_BY_LABEL[initial]
        self.model_var = tk.StringVar(value=initial)
        self.model_selector = ttk.Combobox(
            controls,
            textvariable=self.model_var,
            values=[label for label, _ in DETECTOR_MODELS],
            state="readonly",
            width=20,
        )
        self.model_selector.pack(side="left")
        self.model_selector.bind("<<ComboboxSelected>>", self._on_model_selected)

        tk.Label(controls, text="Threshold").pack(side="left", padx=(12, 4))
        self.confidence_var = tk.DoubleVar(value=self.detector_args.confidence)
        self.confidence_value = tk.Label(
            controls,
            text=f"{self.detector_args.confidence:.2f}",
            width=4,
        )
        self.confidence_value.pack(side="right", padx=(4, 0))
        self.confidence_scale = tk.Scale(
            controls,
            from_=0.05,
            to=0.95,
            resolution=0.05,
            orient="horizontal",
            variable=self.confidence_var,
            showvalue=False,
            length=110,
            command=self._on_confidence_changed,
        )
        self.confidence_scale.pack(side="right")

        self.detector_status = tk.Label(
            controls, text="RF-DETR starting...", anchor="w"
        )
        self.detector_status.pack(side="left", fill="x", expand=True, padx=8)

    def _on_confidence_changed(self, value):
        confidence = round(float(value), 2)
        self.detector_args.confidence = confidence
        self.confidence_value.config(text=f"{confidence:.2f}")
        if self.detector is not None:
            self.detector.confidence = confidence

    def _start_detector(self):
        if not self.detection_enabled:
            self._toggle_detector()

    def _selected_model_name(self):
        return MODEL_BY_LABEL.get(self.model_var.get(), self.detector_args.model)

    def _on_model_selected(self, _event=None):
        name = self._selected_model_name()
        if self.detector is not None and self.detector.model_name == name:
            return
        was_running = self.detection_enabled
        if was_running:
            self._stop_detector()
        if self.detector is not None:
            self.detector.close()
        self.detector = None
        self.detector_args.model = name
        if was_running:
            self._toggle_detector()

    def _stop_detector(self):
        self.detection_enabled = False
        self.detector_button.config(text="Start RF-DETR")
        self.detector_status.config(text="RF-DETR disabled")
        with self.detection_lock:
            self.pending_frame = None
            self.latest_detections = []

    def _toggle_detector(self):
        if self.detection_enabled:
            self._stop_detector()
            return

        self.detector_args.model = self._selected_model_name()
        try:
            if self.detector is None or self.detector.model_name != self.detector_args.model:
                self.detector_status.config(text=f"Loading {self.detector_args.model}...")
                self.update_idletasks()
                if self.detector is not None:
                    self.detector.close()
                self.detector = RoboflowRfDetrBackend(
                    self.detector_args.model,
                    self.detector_args.confidence,
                )
        except Exception as exc:
            self.detector = None
            self.detector_status.config(text="RF-DETR failed to load")
            messagebox.showerror("RF-DETR initialization failed", str(exc))
            return

        self.detection_enabled = True
        self.detector_button.config(text="Stop RF-DETR")
        self.detector_status.config(
            text=f"RF-DETR enabled: {self.detector.name} conf={self.detector_args.confidence:.2f}"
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
            f"RF-DETR | Det {inference_fps:.1f} FPS | "
            f"{inference_ms:.0f} ms | {len(detections)} objects"
        )
        if not detections:
            self.detector_status.config(text=status)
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
        self.detector_status.config(text=status)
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
        self.detector_button.config(text="Start RF-DETR")
        self.detector_status.config(text="RF-DETR stopped after an inference error")
        messagebox.showerror("RF-DETR inference failed", error)

    def _on_close(self):
        self.detection_enabled = False
        self.detection_event.set()
        if self.detector is not None:
            self.detector.close()
        super()._on_close()


def parse_args():
    parser = argparse.ArgumentParser(
        description="Run the native 2560x1440 RTSP viewer with Roboflow RF-DETR."
    )
    parser.add_argument("--config", default="camera.json")
    parser.add_argument("--rtsp-path", default="11")
    parser.add_argument("--device-service-url")
    parser.add_argument("--device-service-scheme", default="http", choices=["http", "https"])
    parser.add_argument("--device-service-port", type=int, default=8080)
    parser.add_argument("--device-service-path", default="/onvif/device_service")
    parser.add_argument(
        "--video-source",
        choices=["rtsp", "browser"],
        default="rtsp",
        help="Video source: RTSP/FFmpeg or browser JPEG (default: rtsp)",
    )
    parser.add_argument(
        "--ptz-mode",
        choices=["native", "onvif"],
        default="native",
        help="PTZ protocol: native SV3C CGI or ONVIF (default: native)",
    )
    parser.add_argument(
        "--ptz-speed",
        type=int,
        choices=range(1, 13),
        metavar="1-12",
        default=12,
        help="Native SV3C PTZ speed (default: 12)",
    )
    parser.add_argument(
        "--model",
        default="RFDETRSegNano",
        help="rfdetr class name (default: RFDETRSegNano)",
    )
    parser.add_argument("--imgsz", type=int, default=640, help="Downscale size before RF-DETR")
    parser.add_argument(
        "--confidence",
        type=float,
        default=0.60,
        help="Initial detection threshold (default: 0.60)",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    config = viewer.load_camera_config(args.config)
    rtsp_uri = viewer.build_rtsp_uri(config, args.rtsp_path)
    if args.ptz_mode == "native":
        ptz_controller = viewer.NativePTZController(config, speed=args.ptz_speed)
    else:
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

    app = RfDetrCameraLiveApp(
        rtsp_uri,
        ptz_controller,
        args,
        config=config,
        video_source=args.video_source,
    )
    if isinstance(ptz_controller, viewer.UnavailablePTZController):
        app.status_label.config(text=f"PTZ unavailable: {ptz_controller.error}")
    app.mainloop()


if __name__ == "__main__":
    main()
