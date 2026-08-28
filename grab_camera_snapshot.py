#!/usr/bin/env python3
"""Capture one frame from an RTSP camera and save it as a PNG image."""

import argparse
import datetime
import json
import os
import sys
from urllib.parse import quote_plus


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

    if rtsp_path:
        rtsp_path = rtsp_path.lstrip("/")
    else:
        rtsp_path = "11"

    if username and password:
        encoded_user = quote_plus(username)
        encoded_password = quote_plus(password)
        return f"rtsp://{encoded_user}:{encoded_password}@{ip}:554/{rtsp_path}"
    return f"rtsp://{ip}:554/{rtsp_path}"


def parse_args():
    parser = argparse.ArgumentParser(description="Capture a single RTSP frame from a camera and save it as PNG.")
    parser.add_argument(
        "--config",
        default="camera.json",
        help="Path to camera JSON config file (default: camera.json)",
    )
    parser.add_argument(
        "--uri",
        help="RTSP URI to capture from. If provided, this overrides camera.json RTSP path construction.",
    )
    parser.add_argument(
        "--rtsp-path",
        default="11",
        help="RTSP path suffix to append to the constructed URI if --uri is not provided (default: 11).",
    )
    parser.add_argument(
        "--output",
        default="camera_snapshot.png",
        help="Output PNG filename (default: camera_snapshot.png)",
    )
    return parser.parse_args()


def require_opencv():
    try:
        import cv2
    except ImportError as exc:
        raise ImportError(
            "OpenCV is required. Install it with: pip install opencv-python"
        ) from exc
    return cv2


def main():
    args = parse_args()
    config = load_camera_config(args.config)
    uri = args.uri or build_rtsp_uri(config, args.rtsp_path)

    output_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cameraGrab")
    os.makedirs(output_dir, exist_ok=True)

    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    default_filename = f"camera_snapshot_{timestamp}.png"
    output_path = args.output if args.output else default_filename
    if not output_path.lower().endswith(".png"):
        output_path = output_path + ".png"
    output_path = os.path.join(output_dir, output_path)

    cv2 = require_opencv()
    print(f"Using RTSP URI: {uri}")
    cap = cv2.VideoCapture(uri)
    if not cap.isOpened():
        sys.exit(f"Unable to open RTSP stream: {uri}")

    try:
        success, frame = cap.read()
        if not success or frame is None:
            sys.exit("Failed to read a frame from the camera stream.")

        saved = cv2.imwrite(output_path, frame)
        if not saved:
            sys.exit(f"Failed to write PNG image to {output_path}")

        print(f"Snapshot saved to {output_path}")
    finally:
        cap.release()


if __name__ == "__main__":
    main()
