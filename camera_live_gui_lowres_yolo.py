#!/usr/bin/env python3
"""Low-latency RTSP viewer with optional backend-neutral YOLOX detection."""

import argparse
import os
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass

import cv2
import numpy as np
import tkinter as tk
from tkinter import messagebox

import camera_live_gui_lowres as viewer


COCO_CLASSES = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train",
    "truck", "boat", "traffic light", "fire hydrant", "stop sign",
    "parking meter", "bench", "bird", "cat", "dog", "horse", "sheep",
    "cow", "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella",
    "handbag", "tie", "suitcase", "frisbee", "skis", "snowboard",
    "sports ball", "kite", "baseball bat", "baseball glove", "skateboard",
    "surfboard", "tennis racket", "bottle", "wine glass", "cup", "fork",
    "knife", "spoon", "bowl", "banana", "apple", "sandwich", "orange",
    "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair",
    "couch", "potted plant", "bed", "dining table", "toilet", "tv",
    "laptop", "mouse", "remote", "keyboard", "cell phone", "microwave",
    "oven", "toaster", "sink", "refrigerator", "book", "clock", "vase",
    "scissors", "teddy bear", "hair drier", "toothbrush",
)


@dataclass(frozen=True)
class Detection:
    x1: int
    y1: int
    x2: int
    y2: int
    class_id: int
    score: float


class DetectorBackend(ABC):
    """Hardware-independent detector contract for CPU, GPU, or NPU backends."""

    @property
    @abstractmethod
    def name(self):
        raise NotImplementedError

    @abstractmethod
    def infer(self, frame):
        raise NotImplementedError

    def close(self):
        pass


class OnnxRuntimeYoloXBackend(DetectorBackend):
    def __init__(self, model_path, provider, input_size, confidence, nms):
        try:
            import onnxruntime as ort
        except ImportError as exc:
            raise RuntimeError(
                "ONNX Runtime is required for YOLO processing. Install "
                "onnxruntime for CPU or onnxruntime-gpu for CUDA."
            ) from exc

        if not os.path.isfile(model_path):
            raise RuntimeError(f"YOLOX ONNX model not found: {model_path}")

        available = ort.get_available_providers()
        if provider in ("rocm", "migraphx"):
            if "MIGraphXExecutionProvider" not in available:
                raise RuntimeError(
                    "MIGraphXExecutionProvider is not available. Install ROCm, "
                    "MIGraphX, and AMD's onnxruntime-migraphx wheel."
                )
            providers = ["MIGraphXExecutionProvider", "CPUExecutionProvider"]
        elif provider == "cuda":
            if "CUDAExecutionProvider" not in available:
                raise RuntimeError("CUDAExecutionProvider is not available")
            providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
        elif provider == "cpu":
            providers = ["CPUExecutionProvider"]
        else:
            if "MIGraphXExecutionProvider" in available:
                providers = ["MIGraphXExecutionProvider", "CPUExecutionProvider"]
            elif "CUDAExecutionProvider" in available:
                providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
            else:
                providers = ["CPUExecutionProvider"]

        self.session = ort.InferenceSession(model_path, providers=providers)
        self.input_name = self.session.get_inputs()[0].name
        self.input_size = (input_size, input_size)
        self.confidence = confidence
        self.nms_threshold = nms
        self.provider = self.session.get_providers()[0]

    @property
    def name(self):
        return f"ONNX Runtime/{self.provider}"

    def infer(self, frame):
        tensor, ratio = self._preprocess(frame)
        output = self.session.run(None, {self.input_name: tensor})[0]
        predictions = self._decode_yolox(output)
        return self._postprocess(predictions, ratio, frame.shape)

    def _preprocess(self, frame):
        input_height, input_width = self.input_size
        height, width = frame.shape[:2]
        ratio = min(input_height / height, input_width / width)
        resized = cv2.resize(
            frame,
            (int(width * ratio), int(height * ratio)),
            interpolation=cv2.INTER_LINEAR,
        )
        padded = np.full((input_height, input_width, 3), 114, dtype=np.uint8)
        padded[: resized.shape[0], : resized.shape[1]] = resized
        rgb = cv2.cvtColor(padded, cv2.COLOR_BGR2RGB)
        tensor = np.ascontiguousarray(rgb.transpose(2, 0, 1), dtype=np.float32)
        return tensor[np.newaxis, ...], ratio

    def _decode_yolox(self, output):
        predictions = output[0] if output.ndim == 3 else output
        grids = []
        expanded_strides = []
        for stride in (8, 16, 32):
            height = self.input_size[0] // stride
            width = self.input_size[1] // stride
            yv, xv = np.meshgrid(np.arange(height), np.arange(width), indexing="ij")
            grid = np.stack((xv, yv), axis=2).reshape(1, -1, 2)
            grids.append(grid)
            expanded_strides.append(
                np.full((*grid.shape[:2], 1), stride, dtype=np.float32)
            )
        grid = np.concatenate(grids, axis=1)[0]
        strides = np.concatenate(expanded_strides, axis=1)[0]
        predictions = predictions.copy()
        predictions[:, :2] = (predictions[:, :2] + grid) * strides
        predictions[:, 2:4] = np.exp(predictions[:, 2:4]) * strides
        return predictions

    def _postprocess(self, predictions, ratio, frame_shape):
        boxes = predictions[:, :4]
        objectness = predictions[:, 4]
        class_scores = predictions[:, 5:]
        class_ids = class_scores.argmax(axis=1)
        scores = objectness * class_scores[np.arange(len(class_ids)), class_ids]
        keep = scores >= self.confidence
        boxes, scores, class_ids = boxes[keep], scores[keep], class_ids[keep]
        if not len(boxes):
            return []

        boxes_xyxy = np.empty_like(boxes)
        boxes_xyxy[:, 0] = boxes[:, 0] - boxes[:, 2] / 2
        boxes_xyxy[:, 1] = boxes[:, 1] - boxes[:, 3] / 2
        boxes_xyxy[:, 2] = boxes[:, 0] + boxes[:, 2] / 2
        boxes_xyxy[:, 3] = boxes[:, 1] + boxes[:, 3] / 2
        boxes_xyxy /= ratio

        selected = []
        for class_id in np.unique(class_ids):
            indices = np.where(class_ids == class_id)[0]
            selected.extend(
                indices[self._nms(boxes_xyxy[indices], scores[indices])].tolist()
            )

        height, width = frame_shape[:2]
        detections = []
        for index in selected:
            x1, y1, x2, y2 = boxes_xyxy[index]
            detections.append(
                Detection(
                    int(np.clip(x1, 0, width - 1)),
                    int(np.clip(y1, 0, height - 1)),
                    int(np.clip(x2, 0, width - 1)),
                    int(np.clip(y2, 0, height - 1)),
                    int(class_ids[index]),
                    float(scores[index]),
                )
            )
        return detections

    def _nms(self, boxes, scores):
        order = scores.argsort()[::-1]
        keep = []
        while order.size:
            current = order[0]
            keep.append(current)
            if order.size == 1:
                break
            remaining = order[1:]
            xx1 = np.maximum(boxes[current, 0], boxes[remaining, 0])
            yy1 = np.maximum(boxes[current, 1], boxes[remaining, 1])
            xx2 = np.minimum(boxes[current, 2], boxes[remaining, 2])
            yy2 = np.minimum(boxes[current, 3], boxes[remaining, 3])
            intersection = np.maximum(0, xx2 - xx1) * np.maximum(0, yy2 - yy1)
            area_current = max(
                0, boxes[current, 2] - boxes[current, 0]
            ) * max(0, boxes[current, 3] - boxes[current, 1])
            area_remaining = np.maximum(
                0, boxes[remaining, 2] - boxes[remaining, 0]
            ) * np.maximum(0, boxes[remaining, 3] - boxes[remaining, 1])
            union = area_current + area_remaining - intersection
            iou = intersection / np.maximum(union, 1e-6)
            order = remaining[iou <= self.nms_threshold]
        return np.asarray(keep, dtype=np.int64)


def create_backend(args):
    """Backend factory; a DRP-AI implementation can be added without GUI changes."""
    return OnnxRuntimeYoloXBackend(
        args.model,
        args.backend,
        args.input_size,
        args.confidence,
        args.nms,
    )


class YoloCameraLiveApp(viewer.CameraLiveApp):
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
        self.stream_timestamps = deque()
        self.inference_timestamps = deque()
        self.stream_fps = 0.0
        self.inference_fps = 0.0
        super().__init__(rtsp_uri, ptz_controller)
        self.title("Camera Live Stream + PTZ + YOLOX")

    def _build_ui(self):
        super()._build_ui()
        yolo_controls = tk.Frame(self)
        yolo_controls.pack(fill="x", padx=8, pady=4)
        self.yolo_button = tk.Button(
            yolo_controls, text="Start YOLO", command=self._toggle_yolo, width=14
        )
        self.yolo_button.pack(side="left")
        self.yolo_status = tk.Label(yolo_controls, text="YOLO disabled", anchor="w")
        self.yolo_status.pack(side="left", fill="x", expand=True, padx=8)

    def _toggle_yolo(self):
        if self.detection_enabled:
            self.detection_enabled = False
            self.yolo_button.config(text="Start YOLO")
            self.yolo_status.config(text="YOLO disabled")
            with self.detection_lock:
                self.pending_frame = None
                self.latest_detections = []
            return

        try:
            if self.detector is None:
                self.detector = create_backend(self.detector_args)
        except Exception as exc:
            messagebox.showerror("YOLO initialization failed", str(exc))
            return

        self.detection_enabled = True
        self.yolo_button.config(text="Stop YOLO")
        self.yolo_status.config(text=f"YOLO enabled: {self.detector.name}")
        if self.detection_thread is None or not self.detection_thread.is_alive():
            self.detection_thread = threading.Thread(
                target=self._detection_loop, daemon=True
            )
            self.detection_thread.start()

    def _prepare_display_frame(self, frame):
        now = time.monotonic()
        self.stream_timestamps.append(now)
        self._trim_timestamps(self.stream_timestamps, now)
        self.stream_fps = self._calculate_fps(self.stream_timestamps)

        if not self.detection_enabled:
            return frame

        with self.detection_lock:
            # This is a one-frame slot: newer frames replace older pending work.
            self.pending_frame = frame.copy()
            detections = tuple(self.latest_detections)
            inference_ms = self.latest_inference_ms
            inference_fps = self.inference_fps
        self.detection_event.set()

        annotated = frame.copy()
        for detection in detections:
            color = (0, 220, 0)
            cv2.rectangle(
                annotated,
                (detection.x1, detection.y1),
                (detection.x2, detection.y2),
                color,
                2,
            )
            class_name = (
                COCO_CLASSES[detection.class_id]
                if detection.class_id < len(COCO_CLASSES)
                else str(detection.class_id)
            )
            label = f"{class_name} {detection.score:.2f}"
            cv2.putText(
                annotated,
                label,
                (detection.x1, max(15, detection.y1 - 5)),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.5,
                color,
                1,
                cv2.LINE_AA,
            )
        self.yolo_status.config(
            text=(
                f"Stream: {self.stream_fps:.1f} FPS | "
                f"YOLO: {inference_fps:.1f} FPS | "
                f"Inference: {inference_ms:.1f} ms | "
                f"Detections: {len(detections)}"
            )
        )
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
                frame = self.pending_frame
                self.pending_frame = None
            if frame is None:
                continue

            started = time.perf_counter()
            try:
                detections = self.detector.infer(frame)
            except Exception as exc:
                self.detection_enabled = False
                self.after(0, self._report_detection_error, str(exc))
                continue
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
        self.yolo_button.config(text="Start YOLO")
        self.yolo_status.config(text="YOLO stopped after an inference error")
        messagebox.showerror("YOLO inference failed", error)

    def _on_close(self):
        self.detection_enabled = False
        self.detection_event.set()
        if self.detector is not None:
            self.detector.close()
        super()._on_close()


def parse_args():
    parser = argparse.ArgumentParser(
        description="Run the low-latency RTSP viewer with optional YOLOX detection."
    )
    parser.add_argument("--config", default="camera.json")
    parser.add_argument("--rtsp-path", default=viewer.DEFAULT_RTSP_PATH)
    parser.add_argument("--device-service-url")
    parser.add_argument("--device-service-scheme", default="http", choices=["http", "https"])
    parser.add_argument("--device-service-port", type=int, default=8080)
    parser.add_argument("--device-service-path", default="/onvif/device_service")
    parser.add_argument("--model", default="models/yolox_s.onnx")
    parser.add_argument(
        "--backend",
        choices=["auto", "cpu", "cuda", "rocm", "migraphx"],
        default="auto",
        help="Inference backend; rocm uses ONNX Runtime's MIGraphX provider",
    )
    parser.add_argument("--input-size", type=int, default=640)
    parser.add_argument("--confidence", type=float, default=0.35)
    parser.add_argument("--nms", type=float, default=0.45)
    return parser.parse_args()


def main():
    args = parse_args()
    config = viewer.load_camera_config(args.config)
    rtsp_uri = viewer.build_rtsp_uri(config, args.rtsp_path)
    ptz_controller = viewer.PTZController(
        config,
        device_service_url=args.device_service_url,
        device_service_scheme=args.device_service_scheme,
        device_service_port=args.device_service_port,
        device_service_path=args.device_service_path,
    )
    app = YoloCameraLiveApp(rtsp_uri, ptz_controller, args)
    app.mainloop()


if __name__ == "__main__":
    main()
