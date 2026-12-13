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
