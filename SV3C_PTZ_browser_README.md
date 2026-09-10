# SV3C Browser PTZ Notes

This document records how the SV3C camera web portal controls PTZ movement and why its controls feel faster than the repository's ONVIF controls.

## Browser portal

The camera web portal is served from the camera's HTTP interface. The main page is loaded through:

```text
/web/admin.html
```

The outer page loads `mainpage.html` in a frame. The portal uses HTTP Basic authentication.

Do not store camera passwords in this document or in source control.

## Native PTZ endpoint

The browser does not use ONVIF SOAP for its direction buttons. It calls the camera's vendor-specific CGI endpoint:

```text
/cgi-bin/hi3510/ptzctrl.cgi?-step=0&-act=left&-speed=12
```

The equivalent full URL is:

```text
http://CAMERA_IP/cgi-bin/hi3510/ptzctrl.cgi?-step=0&-act=left&-speed=12
```

The browser supplies the following action names:

```text
up
down
left
right
home
zoomin
zoomout
focusin
focusout
hscan
vscan
stop
```

The speed selector contains values from `1` through `12`:

```html
<select id="speedslct">
  <option value="1">1</option>
  ...
  <option value="12">12</option>
</select>
```

The browser constructs the command in JavaScript similar to:

```javascript
function ptzcmdSubmit(casename)
{
    var speed1 = document.getElementById('speedslct').value;
    parent.retframe.location.href =
        'cgi-bin/hi3510/ptzctrl.cgi?-step=0&-act=' +
        casename + '&-speed=' + speed1;
}
```

## Button behavior

Directional and zoom controls use press/release behavior:

- mouse-down sends the requested movement action
- the camera continues moving while the action is active
- mouse-up sends `stop`
- moving the pointer away also calls the stop behavior

Examples from the browser page:

```html
onMouseDown="ptzcmdSubmit('left')"
onMouseUp="ptzcmdSubmit('stop')"
```

This is the important difference from a short relative jog: the browser starts continuous native movement immediately and stops it when the user releases the control.

## Why the browser feels faster

The repository's current PTZ path in `camera_ptz_control.py` uses ONVIF SOAP:

1. discover the ONVIF device service
2. request service URLs
3. request media profiles
4. find the PTZ service URL and profile token
5. send a `RelativeMove` SOAP request
6. send a separate `Stop` request when needed

The GUI also starts this work in a background thread and may perform a fresh HTTP exchange before movement begins. This is portable across ONVIF cameras, but it adds latency.

The browser instead sends one short HTTP CGI request directly to the camera's native control endpoint. It also uses the camera's native speed scale up to `12`.

## Live image path

The browser page does not display the RTSP stream used by the Python viewers. It repeatedly refreshes a camera-generated JPEG:

```text
/tmpfs/auto.jpg?<timestamp>
```

The timestamp prevents browser caching. This difference may explain why the browser view does not show the same occasional black frames seen through the OpenCV/FFmpeg RTSP path.

## Repository implementation

The current Python implementation is centered around:

- `camera_ptz_control.py`
- `camera_live_gui_highres.py`
- `camera_live_gui_lowres.py`
- `camera_rfdetr.py`

The live viewers inherit the high-resolution or low-resolution PTZ controller and use ONVIF commands. The viewer's blank-frame guard protects the displayed image from short nearly-black RTSP decode glitches, but it cannot remove an artifact already produced by the RTSP/OpenCV/FFmpeg path.

## Possible native PTZ integration

A future native PTZ mode could keep ONVIF as the default fallback and add a camera-specific mode that:

1. sends `ptzctrl.cgi` on button press
2. sends `ptzctrl.cgi` with `-act=stop` on button release
3. maps GUI directions to the native action names
4. exposes a speed setting from `1` to `12`
5. uses HTTP Basic authentication without logging credentials

A native mode should be selected explicitly or through a camera configuration option because the CGI endpoint is specific to this SV3C/Hipcam firmware and is not part of the ONVIF standard.

## High-resolution viewer native mode

`camera_live_gui_highres.py` now supports the native browser-style PTZ path. In `auto` mode, which is the default, it uses the native SV3C CGI controller and speed `12`:

```sh
./venv/bin/python camera_live_gui_highres.py
```

The controls send a native movement action on mouse-down and `stop` on mouse-up or when the pointer leaves the button. This avoids the ONVIF discovery and relative-move round trip for each jog.

The native mode can be selected explicitly, with a lower speed if needed:

```sh
./venv/bin/python camera_live_gui_highres.py --ptz-mode native --ptz-speed 8
```

The original ONVIF behavior remains available for other cameras or for comparison:

```sh
./venv/bin/python camera_live_gui_highres.py --ptz-mode onvif
```

The native controller is implemented in `camera_live_gui_highres.py`. A harmless `stop` request can be used to verify the camera endpoint:

```sh
./venv/bin/python -c 'import camera_live_gui_highres as viewer; config = viewer.load_camera_config("camera.json"); controller = viewer.NativePTZController(config, speed=12); print(controller.send_action("stop"))'
```

The standalone command-line controller also uses native PTZ by default:

```sh
./venv/bin/python camera_ptz_control.py --action left --speed 12
./venv/bin/python camera_ptz_control.py --action stop
```

The existing numeric flags map to native directions in native mode:

```sh
./venv/bin/python camera_ptz_control.py --x 0.1
./venv/bin/python camera_ptz_control.py --y -0.1
./venv/bin/python camera_ptz_control.py --zoom 0.05
```

Use `--mode onvif` to select the original standards-based implementation:

```sh
./venv/bin/python camera_ptz_control.py --mode onvif --x 0.1
```

## Current camera network values

The camera used during testing is configured on the local LAN at:

```text
Camera IP: 192.168.0.122
ONVIF device service: http://192.168.0.122:8080/onvif/device_service
RTSP streams: rtsp://192.168.0.122:554/11 and rtsp://192.168.0.122:554/12
```

Keep credentials in the ignored local `camera.json` file only.
