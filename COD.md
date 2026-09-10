# Code Overview Document (COD)

This document explains how the code in this workspace is organized and how each script works.

## `camera.json`

- Contains camera configuration.
- Required fields:
  - `IP Address`: camera IP
  - `pwd` or another password field
- Optional fields:
  - `username`, `onvif_username`, `user`, `login`
  - `onvif_password`, `password`, `pass`
- Behavior:
  - If only password is present, the scripts default to `admin` username.

## Detection models

The project currently uses three detection model families:

### YOLOX ONNX

Used by `camera_live_gui_lowres_yolo.py`.

- Default model: `models/yolox_s.onnx`
- Backend: ONNX Runtime
- Default backend selection: automatic, with CPU fallback
- Output: object-detection bounding boxes and confidence scores
- Runtime package: `onnxruntime` for CPU, or `onnxruntime-gpu` for CUDA
- Model file: stored in the repository under `models/`

### Ultralytics YOLO26 and RT-DETR

Used by `camera_yolo26.py`.

- Default model: `yolo26n.pt`
- Detect models: `yolo26n.pt`, `yolo26s.pt`, `yolo26m.pt`, `yolo26l.pt`, `yolo26x.pt`
- Segment models: `yolo26n-seg.pt`, `yolo26s-seg.pt`, `yolo26m-seg.pt`, `yolo26l-seg.pt`, `yolo26x-seg.pt`
- RT-DETR models: `rtdetr-l.pt`, `rtdetr-x.pt`
- Backend: Ultralytics with PyTorch
- Detect output: bounding boxes and confidence scores
- Segment output: bounding boxes, confidence scores, and masks
- RT-DETR output: bounding boxes only in this project
- Weights are downloaded by Ultralytics on first use and are git-ignored

### Roboflow RF-DETR

Used by `camera_rfdetr.py`.

- Default model: `RFDETRSegNano`
- Detect models: `RFDETRNano`, `RFDETRSmall`, `RFDETRMedium`, `RFDETRLarge`
- Segment models: `RFDETRSegNano`, `RFDETRSegSmall`, `RFDETRSegMedium`, `RFDETRSegLarge`, `RFDETRSegXLarge`, `RFDETRSeg2XLarge`
- Backend: Roboflow RF-DETR with PyTorch
- Detect output: bounding boxes and confidence scores
- Segment output: bounding boxes, confidence scores, and masks
- Default confidence threshold: `0.60`
- Weights are downloaded and cached by the `rfdetr` package on first use

Model selection is available through each viewer's GUI where supported, or through the corresponding `--model` argument. Detection confidence can be set with `--confidence`; the RF-DETR GUI also provides a live threshold slider.

## `ping_onvif_camera.py`

Purpose:
- Probe camera network reachability.
- Detect ONVIF service availability.
- Discover ONVIF service XAddrs and RTSP stream URIs.

Key steps:
1. Load camera config from `camera.json`.
2. Ping camera via system `ping`.
   - If ICMP is blocked, fall back to TCP connect on common ports.
3. Check ONVIF service endpoints:
   - `http://IP:80/onvif/device_service`
   - `http://IP:8080/onvif/device_service`
   - `https://IP:443/onvif/device_service`
4. For each endpoint:
   - Try `GET` first.
   - If the response is not valid ONVIF, send SOAP `POST` using `GetServices`.
5. Extract service XAddrs from the returned XML.
6. For valid media services, send `GetProfiles` and `GetStreamUri`.
7. Print discovered profile tokens and RTSP URLs.

Important functions:
- `ping_ip`: runs system `ping`, falls back to `tcp_connectivity_fallback`.
- `get_auth_header`: builds Basic auth from camera credentials.
- `send_http_request`: performs HTTP(S) request and reads full response.
- `build_onvif_post` / `build_onvif_media_post`: build SOAP bodies.
- XML helpers: `extract_onvif_xaddrs`, `extract_onvif_profile_tokens`, `extract_onvif_stream_uris`.

## `grab_camera_snapshot.py`

Purpose:
- Capture one image frame from the camera RTSP stream.
- Save PNG snapshots with timestamped filenames into `cameraGrab/`.

Key steps:
1. Load camera config.
2. Build RTSP URI from IP, credentials, and path.
   - Defaults to `rtsp://<user>:<pwd>@<IP>:554/11`.
3. Create `cameraGrab/` directory if needed.
4. Generate filename `camera_snapshot_YYYYMMDD_HHMMSS.png`.
5. Open the RTSP stream with OpenCV.
6. Read one frame and save it as PNG.

Notes:
- Requires `opencv-python`.
- The script can also accept `--uri` and `--output` for custom behavior.

## `camera_ptz_control.py`

Purpose:
- Send ONVIF PTZ commands to move camera on X/Y axes and zoom.

Key steps:
1. Load camera config and auth header.
2. Locate a working ONVIF device service endpoint by sending SOAP `GetServices` to common endpoints.
3. Extract service XAddrs from the `GetServices` response.
4. Find the PTZ service XAddr and the media service XAddr.
5. If no profile token is provided, request `GetProfiles` from media service and pick the first token.
6. Build a `RelativeMove` SOAP request with provided `x`, `y`, and/or `zoom` values.
7. Send the PTZ command to the PTZ service.

Usage:
- `--x`: relative pan movement
- `--y`: relative tilt movement
- `--zoom`: relative zoom
- `--profile-token`: optional media profile token

Notes:
- The camera must expose ONVIF PTZ service and media service.
- The script is mostly diagnostic and will print the raw SOAP response on success.

## `init.sh`

Purpose:
- Create and activate a Python virtual environment only when needed.
- Install `opencv-python` into the venv.

Behavior:
- Creates `venv/` if it does not exist.
- Upgrades `pip`, `wheel`, and `setuptools` in the venv.
- Installs `opencv-python` if it is missing.
- If sourced, activates the venv in the current shell.
- If executed directly, launches a new shell with the venv activated.

## General notes

- All scripts use `camera.json` as a single source of truth for camera IP and credentials.
- The code uses SOAP-over-HTTP POST for ONVIF service discovery and control.
- RTSP stream discovery is done through ONVIF media service calls.
- Error handling is basic and designed to fail fast with informative messages.
