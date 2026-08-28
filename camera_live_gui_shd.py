#!/usr/bin/env python3
"""Native 2560x1440 low-latency RTSP viewer with PTZ controls."""

import camera_live_gui_highres as viewer


# SV3C cameras commonly expose their native/main stream on RTSP path 11.
# The command-line --rtsp-path option can override this camera-specific default.
viewer.HIGH_RES_RTSP_PATH = "11"
viewer.FRAME_WIDTH = 2560
viewer.FRAME_HEIGHT = 1440


if __name__ == "__main__":
    viewer.main()
