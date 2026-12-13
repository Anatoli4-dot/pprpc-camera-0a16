# PPRPC Camera 0A16

A local Home Assistant integration for the XC Things / Linklemo 0A16. It reassembles JPEG frames sent across multiple PPRPC packets.

Verified on a 0A16 with hardware INNO-IPC-48N-V2.2 and Linklemo firmware 3.00.21. The patched client recovered six consecutive JPEG frames from the physical camera and FFmpeg decoded them at 640 × 480.

<!-- ha-marketplace:exclude-start -->
[![Open this repository in Home Assistant](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=Anatoli4-dot&repository=pprpc-camera-0a16&category=integration)

## Install

1. Open the link above in Home Assistant. Add this repository as an integration if prompted, then install **PPRPC Camera 0A16**.
2. Restart Home Assistant.
<!-- ha-marketplace:exclude-end -->

## Set up the camera

1. In **Settings → Devices & services**, disable the original **PPRPC Camera** entry for this camera and close live view in Linklemo. The camera may accept only one video client at a time.
2. Add **PPRPC Camera 0A16** under **Settings → Devices & services**. Enter the camera's local IP address when prompted.

This fork uses the separate Home Assistant domain `pprpc_camera_0a16`. It creates a new integration entry and new entities.

Based on [DevLn/PPRPC Camera](https://github.com/DevLn/pprpc_camera) and [DevLn/aiopprpc](https://github.com/DevLn/aiopprpc), both under the Apache License 2.0. The bundled client carries the fragmented MJPEG fix.

## Live view and timestamps

Snapshots, live MJPEG, manual `camera.turn_on` and the optional RTSP publisher
share one PPRPC video session. Each releases its own reference. The last viewer
stops video. In a Picture Entity card, set `camera_view: live` for continuous video.

**Show date and time** defaults to on. It stamps the local Home Assistant time
when the frame is processed, independently of the camera clock. Turn it off in
the integration options to pass the original JPEG through without re-encoding.

## Frigate and RTSP

1. Merge [the example](examples/frigate.yaml) into the existing Frigate
   configuration. Restart Frigate. The empty go2rtc stream accepts an incoming
   RTSP publisher. Make TCP port 8554 reachable from Home Assistant on your LAN.
2. In Home Assistant, go to **Settings → Devices & services → PPRPC Camera 0A16
   → Configure**. Set **RTSP destination** to
   `rtsp://FRIGATE_HOST:8554/pprpc_0a16`, replacing FRIGATE_HOST with the
   receiver's LAN address. Use a distinct stream name for each camera. Save.
3. Open the same URL in VLC or check Frigate live view. Frigate itself reads
   from `127.0.0.1` inside its container. Recording is disabled in the example.
   Set `record.enabled` to `true` if needed.

Home Assistant runs FFmpeg with libx264 continuously while the destination is
set. This costs CPU and keeps the camera active even with no dashboard open.
Clear the URL and save to stop publishing. The stream is video only. No ONVIF
service is added. If the receiver restarts, the publisher retries automatically.

Keep RTSP on a trusted network. For [authenticated go2rtc](https://docs.frigate.video/configuration/restream/#securing-restream-with-authentication),
use `rtsp://user:password@FRIGATE_HOST:8554/pprpc_0a16` with URL-encoded
credentials. The URL is stored in HA options and passed to the FFmpeg process.
Do not share it in logs or screenshots.
