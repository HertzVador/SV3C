#!/usr/bin/env python3
"""Control an ONVIF PTZ camera from the command line."""

import argparse
import base64
import json
import os
import sys
import time
import http.client
from urllib.parse import quote, urlparse


DEFAULT_DEVICE_ENDPOINTS = [
    ("http", 8080, "/onvif/device_service"),
    ("http", 80, "/onvif/device_service"),
    ("https", 443, "/onvif/device_service"),
]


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


def get_auth_header(config):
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
    if username and password:
        token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        return f"Basic {token}"
    return None


def send_http_request(host, scheme, port, method, path, headers, body, timeout=10, wait_for_response=True):
    connection_class = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    connection = connection_class(host, port=port, timeout=timeout)
    try:
        connection.request(method, path, body=body, headers=headers)
        if not wait_for_response:
            # PTZ ContinuousMove can hold the HTTP response until motion ends.
            # Closing after the request is written lets a Stop command land.
            return True, 200, "sent", ""
        response = connection.getresponse()
        data = response.read().decode("utf-8", errors="replace")
        return True, response.status, response.reason, data
    except Exception as exc:
        return False, None, str(exc), ""
    finally:
        connection.close()


NATIVE_PTZ_ACTIONS = {
    "up", "down", "left", "right", "zoomin", "zoomout", "stop"
}


def native_ptz_action(config, action, speed=12, timeout=3):
    if action not in NATIVE_PTZ_ACTIONS:
        raise ValueError(f"Unsupported native PTZ action: {action}")

    ip_address = config["IP Address"]
    speed = max(1, min(12, int(speed)))
    path = (
        "/cgi-bin/hi3510/ptzctrl.cgi?-step=0&-act="
        f"{quote(action, safe='')}&-speed={speed}"
    )
    headers = {}
    auth_header = get_auth_header(config)
    if auth_header:
        headers["Authorization"] = auth_header

    connection = http.client.HTTPConnection(ip_address, port=80, timeout=timeout)
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        response_body = response.read().decode("utf-8", errors="replace")
        if response.status >= 400:
            raise RuntimeError(
                f"Native PTZ action {action} failed: HTTP {response.status}"
            )
        return response.status, response_body
    except OSError as exc:
        raise RuntimeError(f"Native PTZ action {action} failed: {exc}") from exc
    finally:
        connection.close()


def build_soap_envelope(body):
    return (
        "<?xml version=\"1.0\" encoding=\"utf-8\"?>"
        "<s:Envelope xmlns:s=\"http://www.w3.org/2003/05/soap-envelope\">"
        "<s:Body>"
        f"{body}"
        "</s:Body>"
        "</s:Envelope>"
    )


def build_get_services_body():
    return build_soap_envelope(
        "<tds:GetServices xmlns:tds=\"http://www.onvif.org/ver10/device/wsdl\">"
        "<tds:IncludeCapability>false</tds:IncludeCapability>"
        "</tds:GetServices>"
    )


def build_get_profiles_body():
    return build_soap_envelope(
        "<trt:GetProfiles xmlns:trt=\"http://www.onvif.org/ver10/media/wsdl\"/>"
    )


def build_relative_move_body(profile_token, x=None, y=None, zoom=None):
    if x is None and y is None and zoom is None:
        raise ValueError("At least one of x, y, or zoom must be provided")

    translation_parts = []
    if x is not None or y is not None:
        x_str = "0" if x is None else str(x)
        y_str = "0" if y is None else str(y)
        translation_parts.append(
            f"<tt:PanTilt x=\"{x_str}\" y=\"{y_str}\"/>")

    if zoom is not None:
        translation_parts.append(
            f"<tt:Zoom x=\"{str(zoom)}\"/>")

    body = (
        "<trt:RelativeMove xmlns:trt=\"http://www.onvif.org/ver10/ptz/wsdl\" xmlns:tt=\"http://www.onvif.org/ver10/schema\">"
        f"<trt:ProfileToken>{profile_token}</trt:ProfileToken>"
        "<trt:Translation>"
        f"{''.join(translation_parts)}"
        "</trt:Translation>"
        "</trt:RelativeMove>"
    )
    return build_soap_envelope(body)


def build_continuous_move_body(profile_token, x=None, y=None, zoom=None, timeout_seconds=None):
    if x is None and y is None and zoom is None:
        raise ValueError("At least one of x, y, or zoom must be provided")

    velocity_parts = []
    if x is not None or y is not None:
        x_str = "0" if x is None else str(x)
        y_str = "0" if y is None else str(y)
        velocity_parts.append(
            f"<tt:PanTilt x=\"{x_str}\" y=\"{y_str}\"/>"
        )
    if zoom is not None:
        velocity_parts.append(
            f"<tt:Zoom x=\"{str(zoom)}\"/>"
        )

    timeout_xml = ""
    if timeout_seconds is not None:
        timeout_xml = f"<trt:Timeout>PT{float(timeout_seconds):.3f}S</trt:Timeout>"

    body = (
        "<trt:ContinuousMove xmlns:trt=\"http://www.onvif.org/ver10/ptz/wsdl\">"
        f"<trt:ProfileToken>{profile_token}</trt:ProfileToken>"
        "<trt:Velocity xmlns:tt=\"http://www.onvif.org/ver10/schema\">"
        f"{''.join(velocity_parts)}"
        "</trt:Velocity>"
        f"{timeout_xml}"
        "</trt:ContinuousMove>"
    )
    return build_soap_envelope(body)


def build_stop_body(profile_token, pan_tilt=True, zoom=True):
    stop_parts = []
    if pan_tilt:
        stop_parts.append("<tptz:PanTilt>true</tptz:PanTilt>")
    if zoom:
        stop_parts.append("<tptz:Zoom>true</tptz:Zoom>")

    body = (
        "<tptz:Stop xmlns:tptz=\"http://www.onvif.org/ver20/ptz/wsdl\">"
        f"<tptz:ProfileToken>{profile_token}</tptz:ProfileToken>"
        f"{''.join(stop_parts)}"
        "</tptz:Stop>"
    )
    return build_soap_envelope(body)


def send_ptz_stop(ptz_xaddr, profile_token, auth_header=None, pan_tilt=True, zoom=True, wait_for_response=True, timeout=10):
    headers = {"Content-Type": "application/soap+xml; charset=utf-8"}
    if auth_header:
        headers["Authorization"] = auth_header
    stop_body = build_stop_body(profile_token, pan_tilt=pan_tilt, zoom=zoom)
    headers["Content-Length"] = str(len(stop_body))
    scheme, host, port, path = parse_xaddr(ptz_xaddr)
    return send_http_request(
        host,
        scheme,
        port,
        "POST",
        path,
        headers,
        stop_body,
        timeout=timeout,
        wait_for_response=wait_for_response,
    )


def extract_service_urls(body):
    try:
        import xml.etree.ElementTree as ET

        root = ET.fromstring(body)
    except Exception:
        return []

    services = []
    for service in root.findall('.//{http://www.onvif.org/ver10/device/wsdl}Service'):
        namespace_elem = service.find('.//{http://www.onvif.org/ver10/device/wsdl}Namespace')
        xaddr_elem = service.find('.//{http://www.onvif.org/ver10/device/wsdl}XAddr')
        if namespace_elem is not None and xaddr_elem is not None:
            namespace = (namespace_elem.text or "").strip()
            xaddr = (xaddr_elem.text or "").strip()
            if namespace and xaddr:
                services.append({"namespace": namespace, "xaddr": xaddr})

    # fallback for services that may use a different prefix or namespace definitions
    if not services:
        for service in root.findall('.//Service'):
            namespace_elem = service.find('.//Namespace')
            xaddr_elem = service.find('.//XAddr')
            if namespace_elem is not None and xaddr_elem is not None:
                namespace = (namespace_elem.text or "").strip()
                xaddr = (xaddr_elem.text or "").strip()
                if namespace and xaddr:
                    services.append({"namespace": namespace, "xaddr": xaddr})

    return services


def extract_profile_tokens(body):
    try:
        import xml.etree.ElementTree as ET

        root = ET.fromstring(body)
    except Exception:
        return []

    tokens = []
    for elem in root.iter():
        tag = elem.tag
        if not isinstance(tag, str):
            continue
        local_name = tag.split("}")[-1].lower()
        if local_name in ("profile", "profiles"):
            token = elem.attrib.get("token") or elem.attrib.get("Token")
            if token:
                tokens.append(token)
    return tokens


def find_service_xaddrs(services, namespace_substring):
    normalized = namespace_substring.lower()
    return [service["xaddr"] for service in services if normalized in service["namespace"].lower()]


def parse_xaddr(url):
    parsed = urlparse(url)
    scheme = parsed.scheme or "http"
    host = parsed.hostname
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    return scheme, host, port, path


def find_device_service_endpoint(
    ip_address,
    config,
    explicit_device_service_url=None,
    explicit_device_service_scheme=None,
    explicit_device_service_port=None,
    explicit_device_service_path=None,
    debug=False,
):
    auth_header = get_auth_header(config)
    headers = {"Content-Type": "application/soap+xml; charset=utf-8"}
    if auth_header:
        headers["Authorization"] = auth_header

    body = build_get_services_body()
    headers["Content-Length"] = str(len(body))

    def test_endpoint(scheme, host, port, path, attempts=3, timeout=3):
        last = (False, None, "", "")
        for attempt in range(attempts):
            reachable, status, reason, response_body = send_http_request(
                host, scheme, port, "POST", path, headers, body, timeout=timeout
            )
            if debug:
                print(f"TEST {scheme}://{host}:{port}{path} try={attempt + 1} -> {reachable} {status} {reason}")
            if reachable and status == 200 and "getservicesresponse" in response_body.lower():
                return reachable, status, reason, response_body
            last = (reachable, status, reason, response_body)
            time.sleep(0.2)
        return last

    if explicit_device_service_url:
        scheme, host, port, path = parse_xaddr(explicit_device_service_url)
        reachable, status, reason, response_body = test_endpoint(scheme, host, port, path)
        if reachable and status == 200 and "getservicesresponse" in response_body.lower():
            return scheme, host, port, path, response_body
        raise RuntimeError(f"Explicit device service URL failed: {scheme}://{host}:{port}{path} status={status} reason={reason}")

    candidates = []
    if explicit_device_service_scheme and explicit_device_service_path:
        scheme = explicit_device_service_scheme
        port = explicit_device_service_port or (443 if scheme == "https" else 80)
        path = explicit_device_service_path
        candidates.append((scheme, port, path))
    for item in DEFAULT_DEVICE_ENDPOINTS:
        if item not in candidates:
            candidates.append(item)

    last_error = None
    for scheme, port, path in candidates:
        reachable, status, reason, response_body = test_endpoint(scheme, ip_address, port, path)
        if reachable and status == 200 and "getservicesresponse" in response_body.lower():
            return scheme, ip_address, port, path, response_body
        last_error = (scheme, port, path, status, reason)

    if last_error:
        scheme, port, path, status, reason = last_error
        raise RuntimeError(f"Unable to locate a working ONVIF device service endpoint; last attempt {scheme}://{ip_address}:{port}{path} returned status={status} reason={reason}")
    raise RuntimeError("Unable to locate a working ONVIF device service endpoint")


def main():
    parser = argparse.ArgumentParser(description="Move an SV3C or ONVIF PTZ camera.")
    parser.add_argument("--config", default="camera.json", help="Path to camera JSON config file")
    parser.add_argument(
        "--mode",
        choices=["native", "onvif"],
        default="native",
        help="PTZ protocol: native SV3C CGI or ONVIF (default: native)",
    )
    parser.add_argument(
        "--action",
        choices=sorted(NATIVE_PTZ_ACTIONS),
        help="Native browser-style action; use with --mode native",
    )
    parser.add_argument(
        "--speed",
        type=int,
        choices=range(1, 13),
        metavar="1-12",
        default=12,
        help="Native SV3C speed (default: 12)",
    )
    parser.add_argument("--device-service-url", help="Explicit ONVIF device service URL, e.g. http://IP:8080/onvif/device_service")
    parser.add_argument("--device-service-scheme", choices=["http", "https"], default="http", help="ONVIF device service scheme when using camera.json IP")
    parser.add_argument("--device-service-port", type=int, default=8080, help="ONVIF device service port when using camera.json IP")
    parser.add_argument("--device-service-path", default="/onvif/device_service", help="ONVIF device service path when using camera.json IP")
    parser.add_argument("--x", type=float, default=None, help="Relative pan movement (-1.0..1.0)")
    parser.add_argument("--y", type=float, default=None, help="Relative tilt movement (-1.0..1.0)")
    parser.add_argument("--zoom", type=float, default=None, help="Relative zoom (-1.0..1.0)")
    parser.add_argument("--profile-token", help="Media profile token to use for PTZ control")
    args = parser.parse_args()

    if args.action and args.mode != "native":
        parser.error("--action can only be used with --mode native")
    if args.action is None and args.x is None and args.y is None and args.zoom is None:
        parser.error("One of --x, --y, --zoom, or --action is required")

    config = load_camera_config(args.config)
    ip_address = config["IP Address"]
    auth_header = get_auth_header(config)

    print("PTZ command started", flush=True)
    if args.mode == "native":
        if args.action:
            action = args.action
        elif args.zoom is not None:
            action = "zoomin" if args.zoom > 0 else "zoomout"
        elif args.x is not None:
            action = "right" if args.x > 0 else "left"
        else:
            action = "down" if args.y > 0 else "up"

        status, response_body = native_ptz_action(config, action, speed=args.speed)
        print(f"Native PTZ action sent: {action} at speed {args.speed}", flush=True)
        print(f"HTTP status: {status}", flush=True)
        if response_body:
            print(response_body, flush=True)
        return

    if args.device_service_url:
        print(f"Using explicit ONVIF device service URL: {args.device_service_url}", flush=True)
    else:
        print(f"Using camera.json IP {ip_address} and device service path {args.device_service_path}")
    scheme, host, port, path, services_body = find_device_service_endpoint(
        ip_address,
        config,
        explicit_device_service_url=args.device_service_url,
        explicit_device_service_scheme=args.device_service_scheme,
        explicit_device_service_port=args.device_service_port,
        explicit_device_service_path=args.device_service_path,
    )

    services = extract_service_urls(services_body)
    ptz_xaddrs = find_service_xaddrs(services, "/ptz/wsdl")
    media_xaddrs = find_service_xaddrs(services, "/media/wsdl")

    if not ptz_xaddrs:
        raise RuntimeError("PTZ service XAddr not found in GetServices response")
    ptz_xaddr = ptz_xaddrs[0]
    if len(ptz_xaddrs) > 1:
        print(f"Warning: multiple PTZ XAddrs found, using first: {ptz_xaddr}")
    if not media_xaddrs and not args.profile_token:
        raise RuntimeError("Media service XAddr not found in GetServices response; profile token is required")

    profile_token = args.profile_token
    if not profile_token:
        profile_body = build_get_profiles_body()
        headers = {"Content-Type": "application/soap+xml; charset=utf-8"}
        if auth_header:
            headers["Authorization"] = auth_header
        headers["Content-Length"] = str(len(profile_body))

        for media_xaddr in media_xaddrs:
            print(f"Locating media profile token via {media_xaddr}...")
            media_scheme, media_host, media_port, media_path = parse_xaddr(media_xaddr)
            reachable, status, reason, profile_response = send_http_request(
                media_host,
                media_scheme,
                media_port,
                "POST",
                media_path,
                headers,
                profile_body,
            )
            if not reachable or status != 200:
                print(f"  GetProfiles failed for {media_xaddr}: {reason or status}")
                continue

            profile_tokens = extract_profile_tokens(profile_response)
            if profile_tokens:
                profile_token = profile_tokens[0]
                print(f"  Using profile token: {profile_token}")
                break

            print(f"  No profile tokens found in response from {media_xaddr}")
            print(profile_response[:1000])

        if not profile_token:
            raise RuntimeError("No media profile tokens found in GetProfiles response")

    ptz_scheme, ptz_host, ptz_port, ptz_path = parse_xaddr(ptz_xaddr)
    move_body = build_relative_move_body(args.profile_token or profile_token, args.x, args.y, args.zoom)

    headers = {"Content-Type": "application/soap+xml; charset=utf-8"}
    if auth_header:
        headers["Authorization"] = auth_header
    headers["Content-Length"] = str(len(move_body))

    print(f"Sending PTZ move to {ptz_xaddr}...")
    reachable, status, reason, move_response = send_http_request(
        ptz_host,
        ptz_scheme,
        ptz_port,
        "POST",
        ptz_path,
        headers,
        move_body,
    )

    if not reachable:
        raise RuntimeError(f"Failed to send PTZ move: {reason}")
    if status != 200:
        raise RuntimeError(f"PTZ move failed with status {status}: {reason}\n{move_response}")

    if "fault" in move_response.lower():
        ack = "ACK failed: SOAP fault returned"
    elif "relativemoveresponse" in move_response.lower() or status == 200:
        ack = f"ACK received (HTTP {status})"
    else:
        ack = f"ACK received with unexpected response (HTTP {status})"

    print("PTZ move command sent successfully.", flush=True)
    print(f"ACK: {ack}", flush=True)
    print("PTZ response:", flush=True)
    print(move_response, flush=True)


if __name__ == "__main__":
    main()
