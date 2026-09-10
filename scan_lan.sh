#!/usr/bin/env bash
set -u

router_ip="${1:-192.168.0.7}"
subnet="${router_ip%.*}"

if ! command -v ping >/dev/null 2>&1; then
    echo "ping is required but not available on this system" >&2
    exit 1
fi

if ! command -v timeout >/dev/null 2>&1; then
    echo "timeout is required but not available on this system" >&2
    exit 1
fi

echo "Scanning LAN ${subnet}.0/24 using router ${router_ip}"
echo "Discovered hosts (ping reply) and common ONVIF/RTSP ports"

for i in $(seq 1 254); do
    ip="${subnet}.${i}"

    # Skip the router itself
    if [ "$ip" = "$router_ip" ]; then
        continue
    fi

    if ping -c 1 -W 1 "$ip" >/dev/null 2>&1; then
        echo "HOST ${ip} is reachable"

        # Common camera/service ports
        ports=(80 443 554 8080)
        for port in "${ports[@]}"; do
            if timeout 1 bash -c "cat < /dev/null > /dev/tcp/${ip}/${port}" >/dev/null 2>&1; then
                echo "  port ${port}/tcp open"
            fi
        done
    fi
done

echo "Scan complete"
