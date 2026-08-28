#!/usr/bin/env python3
"""Ping an ONVIF camera using the configuration in camera.json."""

import argparse
import json
import os
import platform
import socket
import subprocess
import sys
import http.client
from urllib.parse import urlparse
from urllib.parse import urlparse


def load_camera_config(config_path):
    try:
        with open(config_path, "r", encoding="utf-8") as file:
            config = json.load(file)
    except FileNotFoundError as exc:
        raise FileNotFoundError(
            f"Missing camera config at '{config_path}'. Create a local camera.json file; "
            "camera.example.json is only a template and is not used at runtime."
        ) from exc

    if "IP Address" not in config:
        raise KeyError("camera.json must contain an 'IP Address' field")

    return config


def tcp_connectivity_fallback(ip_address, ports=(80, 8080, 443, 554), timeout=3):
    messages = []
    for port in ports:
        try:
            with socket.create_connection((ip_address, port), timeout=timeout):
                return True, f"Ping not available, TCP connect succeeded to {ip_address}:{port}"
        except Exception as exc:
            messages.append(f"{port}:{exc}")
    return False, "Ping not available and TCP connectivity fallback failed: " + "; ".join(messages)


def ping_ip(ip_address, count=2, timeout=3):
    system_name = platform.system().lower()

    if system_name == "windows":
        command = ["ping", "-n", str(count), "-w", str(timeout * 1000), ip_address]
    else:
        command = ["ping", "-c", str(count), "-W", str(timeout), ip_address]

    try:
        output = subprocess.check_output(command, stderr=subprocess.STDOUT, text=True)
        return True, output
    except subprocess.CalledProcessError as exc:
        output = exc.output
        if "Operation not permitted" in output or "missing cap_net_raw" in output or "socktype: SOCK_RAW" in output:
            return tcp_connectivity_fallback(ip_address, timeout=timeout)
        return False, output
    except FileNotFoundError:
        return tcp_connectivity_fallback(ip_address, timeout=timeout)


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
        import base64

        token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        return f"Basic {token}"
    return None


def send_http_request(ip_address, scheme, port, method, path, headers, body, timeout=5):
    connection_class = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    connection = connection_class(ip_address, port=port, timeout=timeout)
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        data = response.read()
        return True, response.status, response.reason, data.decode("utf-8", errors="replace")
    except Exception as exc:
        return False, None, str(exc), ""
    finally:
        connection.close()


def build_onvif_post(config, action="GetServices"):
    if action == "GetCapabilities":
        body = (
            "<?xml version=\"1.0\" encoding=\"utf-8\"?>"
            "<s:Envelope xmlns:s=\"http://www.w3.org/2003/05/soap-envelope\" "
            "xmlns:tds=\"http://www.onvif.org/ver10/device/wsdl\">"
            "<s:Body>"
            "<tds:GetCapabilities>"
            "<tds:Category>All</tds:Category>"
            "</tds:GetCapabilities>"
            "</s:Body>"
            "</s:Envelope>"
        )
    else:
        body = (
            "<?xml version=\"1.0\" encoding=\"utf-8\"?>"
            "<s:Envelope xmlns:s=\"http://www.w3.org/2003/05/soap-envelope\" "
            "xmlns:tds=\"http://www.onvif.org/ver10/device/wsdl\">"
            "<s:Body>"
            "<tds:GetServices>"
            "<tds:IncludeCapability>false</tds:IncludeCapability>"
            "</tds:GetServices>"
            "</s:Body>"
            "</s:Envelope>"
        )
    headers = {
        "Content-Type": "application/soap+xml; charset=utf-8",
        "Content-Length": str(len(body)),
    }
    auth_header = get_auth_header(config)
    if auth_header:
        headers["Authorization"] = auth_header
    return body, headers


def looks_like_onvif_response(status, body):
    if status != 200:
        return False
    body_lower = body.lower()
    if "fault" in body_lower:
        return False
    return "getservicesresponse" in body_lower or "getcapabilitiesresponse" in body_lower


def extract_onvif_xaddrs(body):
    try:
        import xml.etree.ElementTree as ET

        root = ET.fromstring(body)
    except Exception:
        return []

    xaddrs = []
    for elem in root.iter():
        tag = elem.tag
        if isinstance(tag, str) and tag.lower().endswith("xaddr"):
            text = elem.text.strip() if elem.text else ""
            if text:
                xaddrs.append(text)
    return xaddrs


def build_onvif_media_post(config, action, profile_token=None):
    if action == "GetProfiles":
        body = (
            "<?xml version=\"1.0\" encoding=\"utf-8\"?>"
            "<s:Envelope xmlns:s=\"http://www.w3.org/2003/05/soap-envelope\" "
            "xmlns:trt=\"http://www.onvif.org/ver10/media/wsdl\">"
            "<s:Body><trt:GetProfiles/></s:Body></s:Envelope>"
        )
    else:
        body = (
            "<?xml version=\"1.0\" encoding=\"utf-8\"?>"
            "<s:Envelope xmlns:s=\"http://www.w3.org/2003/05/soap-envelope\" "
            "xmlns:trt=\"http://www.onvif.org/ver10/media/wsdl\" "
            "xmlns:tt=\"http://www.onvif.org/ver10/schema\">"
            "<s:Body>"
            "<trt:GetStreamUri>"
            "<trt:StreamSetup>"
            "<tt:Stream>RTP-Unicast</tt:Stream>"
            "<trt:Transport>"
            "<tt:Protocol>RTSP</tt:Protocol>"
            "</trt:Transport>"
            "</trt:StreamSetup>"
            f"<trt:ProfileToken>{profile_token}</trt:ProfileToken>"
            "</trt:GetStreamUri>"
            "</s:Body>"
            "</s:Envelope>"
        )
    headers = {
        "Content-Type": "application/soap+xml; charset=utf-8",
        "Content-Length": str(len(body)),
    }
    auth_header = get_auth_header(config)
    if auth_header:
        headers["Authorization"] = auth_header
    return body, headers


def extract_onvif_profile_tokens(body):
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
        if local_name in ("profiles", "profile"):
            token = elem.attrib.get("token") or elem.attrib.get("Token")
            if token:
                tokens.append(token)
        elif local_name == "token":
            text = elem.text.strip() if elem.text else ""
            if text:
                tokens.append(text)
    return tokens


def extract_onvif_stream_uris(body):
    try:
        import xml.etree.ElementTree as ET

        root = ET.fromstring(body)
    except Exception:
        return []

    uris = []
    for elem in root.iter():
        tag = elem.tag
        if isinstance(tag, str) and tag.lower().endswith("uri"):
            text = elem.text.strip() if elem.text else ""
            if text:
                uris.append(text)
    return uris


def discover_media_streams(xaddrs, config, timeout=5):
    results = []
    for addr in xaddrs:
        if "/onvif/media" not in addr.lower():
            continue

        parsed = urlparse(addr)
        scheme = parsed.scheme or "http"
        host = parsed.hostname
        port = parsed.port or (443 if scheme == "https" else 80)
        path = parsed.path

        endpoint = {"address": addr, "profiles": [], "stream_uris": [], "error": None, "debug": []}

        post_body, post_headers = build_onvif_media_post(config, "GetProfiles")
        reachable, status, reason, body = send_http_request(host, scheme, port, "POST", path, post_headers, post_body, timeout=timeout)
        if not reachable or status != 200:
            endpoint["error"] = f"GetProfiles failed: {reason or status}"
            endpoint["debug"].append(body)
            results.append(endpoint)
            continue

        tokens = extract_onvif_profile_tokens(body)
        endpoint["profiles"] = tokens
        if not tokens:
            endpoint["debug"].append(f"GetProfiles returned no tokens. body={body[:1024]}")

        for token in tokens:
            post_body, post_headers = build_onvif_media_post(config, "GetStreamUri", profile_token=token)
            reachable, status, reason, body = send_http_request(host, scheme, port, "POST", path, post_headers, post_body, timeout=timeout)
            if reachable and status == 200:
                uris = extract_onvif_stream_uris(body)
                if not uris:
                    endpoint["debug"].append(f"GetStreamUri returned no URIs for token {token}. body={body[:1024]}")
                endpoint["stream_uris"].extend(uris)
            else:
                endpoint["debug"].append(f"GetStreamUri failed for token {token}: {reason or status}. body={body[:1024]}")

        results.append(endpoint)
    return results


def check_onvif_service(ip_address, config, timeout=5):
    endpoints = [
        ("http", 80, "/onvif/device_service"),
        ("http", 8080, "/onvif/device_service"),
        ("https", 443, "/onvif/device_service"),
    ]

    results = []
    for scheme, port, path in endpoints:
        endpoint = {
            "scheme": scheme,
            "port": port,
            "path": path,
            "attempts": [],
            "onvif": False,
            "xaddrs": [],
        }

        get_headers = {"Accept": "application/xml"}
        auth_header = get_auth_header(config)
        if auth_header:
            get_headers["Authorization"] = auth_header

        reachable, status, reason, body = send_http_request(
            ip_address, scheme, port, "GET", path, get_headers, None, timeout=timeout
        )
        endpoint["attempts"].append(
            {
                "method": "GET",
                "reachable": reachable,
                "status": status,
                "reason": reason,
                "body": body,
            }
        )

        if not looks_like_onvif_response(status, body):
            post_body, post_headers = build_onvif_post(config)
            reachable, status, reason, body = send_http_request(
                ip_address, scheme, port, "POST", path, post_headers, post_body, timeout=timeout
            )
            endpoint["attempts"].append(
                {
                    "method": "POST",
                    "reachable": reachable,
                    "status": status,
                    "reason": reason,
                    "body": body,
                }
            )
            endpoint["onvif"] = looks_like_onvif_response(status, body)
            endpoint["xaddrs"] = extract_onvif_xaddrs(body)
        else:
            endpoint["onvif"] = True
            endpoint["xaddrs"] = extract_onvif_xaddrs(body)

        results.append(endpoint)

    return results


def main():
    parser = argparse.ArgumentParser(description="Ping an ONVIF camera using camera.json config.")
    parser.add_argument("config", nargs="?", default="camera.json", help="Path to camera.json config file")
    parser.add_argument("--no-onvif", action="store_true", help="Skip ONVIF service check")
    args = parser.parse_args()

    config_path = os.path.abspath(args.config)
    if not os.path.exists(config_path):
        print(f"Config file not found: {config_path}")
        sys.exit(1)

    try:
        config = load_camera_config(config_path)
    except Exception as exc:
        print(f"Failed to load camera config: {exc}")
        sys.exit(1)

    ip_address = config["IP Address"]
    print(f"Camera IP: {ip_address}")

    print("\n1) Ping network reachability")
    reachable, output = ping_ip(ip_address)
    if reachable:
        print("Ping succeeded")
    else:
        print("Ping failed")
    print(output)

    if not args.no_onvif:
        print("\n2) ONVIF service reachability")
        results = check_onvif_service(ip_address, config)
        found_onvif = False
        for result in results:
            scheme = result["scheme"]
            port = result["port"]
            path = result["path"]
            for attempt in result["attempts"]:
                method = attempt["method"]
                if attempt["reachable"]:
                    print(
                        f"{method} {scheme.upper()} {ip_address}:{port}{path} -> {attempt['status']} {attempt['reason']}"
                    )
                    preview = attempt["body"].strip()
                    if preview:
                        print(preview[:512])
                else:
                    print(
                        f"{method} {scheme.upper()} {ip_address}:{port}{path} -> failed: {attempt['reason']}"
                    )
            if result["onvif"]:
                found_onvif = True
                print(f"ONVIF detected at {scheme}://{ip_address}:{port}{path}")
                if result.get("xaddrs"):
                    print("Discovered service URLs:")
                    for xaddr in result["xaddrs"]:
                        print(f"  {xaddr}")

                    media_results = discover_media_streams(result["xaddrs"], config)
                    for media in media_results:
                        print(f"Media service: {media['address']}")
                        if media["error"]:
                            print(f"  Error: {media['error']}")
                            continue
                        if media["profiles"]:
                            print("  Profiles:")
                            for token in media["profiles"]:
                                print(f"    {token}")
                        if media["stream_uris"]:
                            print("  Stream URIs:")
                            for uri in media["stream_uris"]:
                                print(f"    {uri}")
                        else:
                            print("  No stream URIs detected.")
                        if media.get("debug"):
                            print("  Debug info:")
                            for debug_line in media["debug"]:
                                print(f"    {debug_line}")

if __name__ == "__main__":
    main()
