# SV3C Camera Tools

Python tools for an SV3C ONVIF/RTSP camera: probe the device, grab snapshots, drive PTZ, and run live viewers (including YOLO26 and Roboflow RF-DETR overlays).

## Files

- `camera.json`
  - Local camera config used at runtime. Git-ignored.
  - Must include `IP Address` and a password field such as `pwd`.
  - Optional username fields: `username`, `onvif_username`, `user`, `login`.
  - If only a password is set, the scripts default to username `admin`.
- `camera.example.json`
  - Template. Copy it to `camera.json` and fill in the real IP and password.
- `ping_onvif_camera.py`
  - Pings the camera and probes common ONVIF endpoints for services, profiles, and RTSP URIs.
- `grab_camera_snapshot.py`
  - Captures one RTSP frame to `cameraGrab/` as PNG.
- `camera_ptz_control.py`
  - Sends an ONVIF relative pan/tilt/zoom command. Requires `--x`, `--y`, and/or `--zoom`.
- `camera_live_gui_lowres.py`
  - Tk live viewer at 640×360 with PTZ buttons and an on-screen FPS readout.
- `camera_live_gui_highres.py`
  - Same GUI at 1280×720 (default RTSP path `12`).
- `camera_live_gui_shd.py`
  - Native 2560×1440 stream (RTSP path `11`) using the high-res viewer.
- `camera_live_gui_lowres_yolo.py`
  - Low-res viewer plus optional YOLOX ONNX detection (`models/yolox_s.onnx`).
- `camera_yolo26.py`
  - SHD viewer with Ultralytics YOLO26 detect/segment and Ultralytics RT-DETR (boxes only). Model dropdown in the GUI.
- `camera_rfdetr.py`
  - SHD viewer with Roboflow RF-DETR detect and segment (masks). Default model is `RFDETRSegNano`.
- `init.sh`
  - Creates `venv/` if needed, installs `opencv-python`, and activates the venv.

## Setup

```bash
cp camera.example.json camera.json   # then edit IP and pwd
sudo apt install python3-venv python3-tk
source init.sh
```

`init.sh` only guarantees OpenCV. Extra packages:

```bash
# Live GUIs (image display)
pip install pillow

# camera_yolo26.py (CPU torch)
pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu
pip install ultralytics

# camera_rfdetr.py
pip install rfdetr
```

Downloaded `.pt` weights are git-ignored and fetched on first use.

## Usage

Use the project venv (`source init.sh` or `./venv/bin/python`).

### Probe the camera

```bash
python3 ping_onvif_camera.py
```

### Capture a snapshot

```bash
python3 grab_camera_snapshot.py
```

Files go to `cameraGrab/`. Optional: `--config`, `--uri`, `--rtsp-path`, `--output`.

### PTZ from the command line

```bash
python3 camera_ptz_control.py --x 0.1
python3 camera_ptz_control.py --y -0.1
python3 camera_ptz_control.py --zoom 0.05
```

Values are relative (`-1.0` … `1.0`).

### Live viewers

```bash
python3 camera_live_gui_lowres.py
python3 camera_live_gui_highres.py
python3 camera_live_gui_shd.py
python3 camera_yolo26.py
python3 camera_rfdetr.py
```

All of these show Up / Down / Left / Right / Zoom + / Zoom −. Shared optional arguments:

- `--config CAMERA_JSON`
- `--rtsp-path PATH_SUFFIX` (default `11` except high-res, which defaults to `12`)
- `--device-service-url URL`
- `--device-service-scheme http|https`
- `--device-service-port PORT`
- `--device-service-path PATH`

If ONVIF discovery times out, the live view still starts and the status line reports that PTZ is unavailable.

YOLO26 / RF-DETR extras:

- `--model` to pick weights or an RF-DETR class name
- `--confidence` (default `0.15`)
- `--imgsz` (default `640`)
- `camera_yolo26.py --device cpu` (or `cuda` if you have a CUDA PyTorch build)

The GUI model menus:

- YOLO26: Detect nano–xlarge, Segment nano–xlarge, Ultralytics RT-DETR large/xlarge (boxes only)
- RF-DETR: Detect nano–large, Segment nano–2xlarge (boxes + masks)

```bash
python3 camera_yolo26.py --model yolo26n-seg.pt
python3 camera_rfdetr.py --model RFDETRSegNano
```

## Notes

- ONVIF is usually at `http://<IP>:8080/onvif/device_service`. Discovery retries that path, then port 80 and HTTPS 443.
- GUI PTZ uses a short relative jog and a Stop so the camera does not spin through its full pan range.
- Native SHD is 2560×1440; the window is fitted to the screen so the PTZ bar stays visible.
- This camera’s ONVIF HTTP service is single-client in practice: close other viewers if PTZ stops responding.
- Username defaults to `admin` when only `pwd` is present.
