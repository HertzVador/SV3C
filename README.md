# SV3C Camera Tools

This workspace contains small Python tools for probing an ONVIF camera and capturing RTSP snapshots.

## Files

- `camera.json`
  - Camera configuration used by the scripts.
  - Must include at least `IP Address` and a password field such as `pwd`.
  - This file is ignored by Git and should contain your local camera credentials.
  - Example fields:
    - `IP Address`
    - `pwd`
    - `username` / `onvif_username` (optional; defaults to `admin` if only `pwd` is present)

- `camera.example.json`
  - Example configuration file you can copy to `camera.json` and customize locally.

- `ping_onvif_camera.py`
  - Probes camera network reachability and ONVIF service endpoints.
  - Attempts HTTP/HTTPS on common ONVIF paths.
  - Uses SOAP `POST` to detect ONVIF and discover service XAddrs.
  - Queries media services for profile tokens and RTSP stream URIs.

- `grab_camera_snapshot.py`
  - Captures a single frame from the camera RTSP stream and saves it as PNG.
  - Uses the `camera.json` credentials to build the RTSP URI.
  - Saves snapshots into `cameraGrab/` with a timestamped filename.

- `init.sh`
  - Creates a Python virtual environment in `venv/` if needed.
  - Installs `opencv-python` only when required.
  - Activates the venv for the current shell or starts a shell with it activated.

## Setup

If you need OpenCV and a Python environment, use:

```bash
source init.sh
```

This will:
- create `venv/` if it does not exist
- install `opencv-python` into the venv
- activate the venv for the current shell

## Usage

### Probe the camera

```bash
python3 ping_onvif_camera.py
```

This will:
- ping the camera IP
- test ONVIF service endpoints
- list discovered XAddrs
- query media services for profiles and RTSP URLs

### Capture a snapshot

```bash
python3 grab_camera_snapshot.py
```

By default, snapshots are saved to:

```text
cameraGrab/camera_snapshot_YYYYMMDD_HHMMSS.png
```

Optional arguments:

- `--config CAMERA_JSON`
- `--uri RTSP_URI`
- `--rtsp-path PATH_SUFFIX`
- `--output FILENAME`

Example with custom output:

```bash
python3 grab_camera_snapshot.py --output my_snapshot.png
```

### Live GUI viewer with PTZ control

```bash
python3 camera_live_gui.py
```

This starts a Tkinter-based live RTSP viewer with buttons for:

- `Up`, `Down`, `Left`, `Right` for pan/tilt movement
- `Zoom +`, `Zoom -` for camera zoom control

Requirements:

- `camera.json` must include `IP Address` and camera authentication
- `opencv-python` installed in the active Python environment

Optional GUI arguments:

- `--config CAMERA_JSON`
- `--rtsp-path PATH_SUFFIX`
- `--device-service-url URL`
- `--device-service-scheme http|https`
- `--device-service-port PORT`
- `--device-service-path PATH`

Example:

```bash
python3 camera_live_gui.py --rtsp-path 11 --device-service-url http://192.168.0.122:8080/onvif/device_service
```

## Notes

- The project expects the camera to expose ONVIF over an HTTP service such as `http://<IP>:8080/onvif/device_service`.
- `grab_camera_snapshot.py` will use the `admin` username automatically if a password is present but no username is defined.
- The scripts are intentionally lightweight and focused on discovery and capture, not on full ONVIF control.
