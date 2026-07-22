#!/usr/bin/env python3
"""
Photoframe Remote Transcode Service

Runs on a separate, more powerful machine (e.g. a Proxmox LXC CT) instead of
on the Raspberry Pi Zero 2 W itself. Exists because the Pi's own H.264
hardware ENCODER (bcm2835-codec / h264_v4l2m2m) was confirmed, through
extensive on-device testing, to produce corrupted (green-banded) output
across every combination tried - synthetic and real content, multiple
resolutions, both ffmpeg and GStreamer's independent V4L2 M2M
implementations, with ample free CMA memory and fully current
kernel/firmware. The Pi's hardware DECODER is fine (confirmed separately);
only its encoder is broken. Rather than software-encode on the Pi's own
weak CPU (slow, real OOM risk on large sources - see sync.py's own
comments), this offloads BOTH photo downscaling and video transcoding to
whatever hardware is hosting this service instead, over the LAN.

The Pi's sync.py decides *whether* a given file needs resizing/transcoding
at all (cheap, local, no network round-trip needed just to make that
decision) and only calls this service for files that actually need work.
This service does the one thing it's asked: shrink an image, or transcode
a video to the given caps - it doesn't know anything about Nextcloud,
Immich, or the sync process itself.

Endpoints:
  POST /image  - multipart form: file=<image bytes>, max_dimension=<int>
                 -> resized image bytes (same format as input where
                    supported, else JPEG)
  POST /video  - multipart form: file=<video bytes>, short_side=<int>,
                 bitrate_kbps=<int>, preset=<str, optional>
                 -> transcoded MP4 bytes (H.264 Main profile, no B-frames,
                    AAC audio - same encode profile constraints as
                    sync.py's own software path, since those constraints
                    exist for the Pi's DECODER, which is unaffected by
                    where the encode happened)
  GET  /health - liveness check, no auth required

Auth: every /image and /video request must include a header
  X-API-Key: <key>
matching the SERVICE_API_KEY environment variable this process was
started with. This is a small home-LAN convenience service, not a
hardened public API - the API key exists so an arbitrary device on the
same network can't casually burn this machine's CPU, not to defend
against a determined attacker.
"""

import os
import subprocess
import tempfile
import threading
import logging
from pathlib import Path

from flask import Flask, request, send_file, jsonify, abort
from PIL import Image, ImageOps

logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s [remote-transcode] %(levelname)s: %(message)s')
log = logging.getLogger(__name__)

app = Flask(__name__)

# serve.py runs waitress with threads=2, so two requests could otherwise
# be processed at once (e.g. if a second Pi ever points at this same
# service, or a stray overlapping request slips through). This service
# only ever expects to be doing one CPU/ffmpeg-heavy job at a time -
# a single global lock around the actual processing work below
# serializes /image and /video requests into a strict queue instead of
# letting them compete for the same CPU. A second request just blocks
# until the first finishes rather than erroring - the Pi's own HTTP
# timeout (1800s, see sync.py's _remote_post_file) comfortably covers
# waiting behind another job first.
_processing_lock = threading.Lock()

API_KEY = os.environ.get('SERVICE_API_KEY', '')
if not API_KEY:
    log.warning('SERVICE_API_KEY is not set - every request will be rejected. '
                'Set it in the systemd unit (see install.sh) before starting this for real.')

# Same rationale as sync.py's own SW_PROFILE_ARGS: the Pi's hardware
# DECODER is what actually plays these files back, and it's known-good up
# to High@L4.1 as long as there are no B-frames (see this project's own
# ZeroPlay debugging history) - Main profile is simply the safe, proven
# choice, not a limitation of THIS machine's encoder. -bf 0 disables
# B-frames. Unlike the Pi, this machine isn't memory/CPU constrained, so a
# slower-than-ultrafast preset is fine and buys noticeably better
# compression for the same bitrate - configurable via env var in case the
# host turns out to be weaker than expected.
X264_PRESET = os.environ.get('X264_PRESET', 'faster')


def _check_api_key():
    if not API_KEY or request.headers.get('X-API-Key') != API_KEY:
        abort(401, description='Missing or incorrect X-API-Key header')


@app.route('/health', methods=['GET'])
def health():
    return jsonify(status='ok')


@app.route('/image', methods=['POST'])
def process_image():
    _check_api_key()

    if 'file' not in request.files:
        abort(400, description='Missing "file" in multipart form data')
    max_dimension = int(request.form.get('max_dimension', 3840))

    upload = request.files['file']
    with tempfile.TemporaryDirectory() as tmpdir:
        in_path = Path(tmpdir) / 'in'
        upload.save(in_path)

        # Only the actual processing is serialized (see _processing_lock's
        # module-level comment) - not the upload itself, so a second
        # request can finish receiving its file over the network while
        # the first is still busy, rather than being blocked on network
        # I/O it doesn't need to wait for.
        try:
            return _process_image(in_path, tmpdir, max_dimension)
        except Exception as e:
            log.error(f'Image processing failed: {e}')
            abort(500, description=f'Image processing failed: {e}')


def _process_image(in_path: Path, tmpdir: str, max_dimension: int):
    with _processing_lock, Image.open(in_path) as img:
        fmt = img.format
        w, h = img.size
        multi_frame = getattr(img, 'n_frames', 1) > 1

        # Mirrors sync.py's _downscale_if_needed() exactly - same
        # bake-in-EXIF-rotation, same LANCZOS resample, same JPEG
        # quality - so a file processed here is indistinguishable
        # from one processed locally, other than which CPU did it.
        img = ImageOps.exif_transpose(img)
        if img.mode == 'P':
            img = img.convert('RGBA')

        if max(w, h) > max_dimension and not multi_frame:
            scale = max_dimension / max(img.size)
            new_size = (max(1, round(img.width * scale)),
                       max(1, round(img.height * scale)))
            img = img.resize(new_size, Image.LANCZOS)
        img.info.pop('exif', None)

        out_path = Path(tmpdir) / 'out'
        out_fmt = fmt if fmt in ('JPEG', 'PNG', 'WEBP', 'BMP') else 'JPEG'
        if out_fmt == 'JPEG':
            img.convert('RGB').save(out_path, format='JPEG', quality=90, optimize=True)
        else:
            img.save(out_path, format=out_fmt)

        log.info(f'Image: {w}x{h} -> {img.width}x{img.height} ({out_fmt})')
        return send_file(out_path, mimetype=f'image/{out_fmt.lower()}',
                         download_name=f'out.{out_fmt.lower()}')


@app.route('/video', methods=['POST'])
def process_video():
    _check_api_key()

    if 'file' not in request.files:
        abort(400, description='Missing "file" in multipart form data')
    short_side   = int(request.form.get('short_side', 720))
    bitrate_kbps = int(request.form.get('bitrate_kbps', 4500))
    max_fps      = int(request.form.get('max_fps', 30))
    preset       = request.form.get('preset', X264_PRESET)

    upload = request.files['file']
    with tempfile.TemporaryDirectory() as tmpdir:
        in_path  = Path(tmpdir) / 'in.mp4'
        out_path = Path(tmpdir) / 'out.mp4'
        upload.save(in_path)

        # Only the actual processing (probe + encode) is serialized (see
        # _processing_lock's module-level comment) - not the upload
        # itself, so a second request can finish receiving its file over
        # the network while the first is still busy encoding.
        with _processing_lock:
            _transcode_video(in_path, out_path, short_side, bitrate_kbps, max_fps, preset)
        return send_file(out_path, mimetype='video/mp4', download_name='out.mp4')


def _transcode_video(in_path: Path, out_path: Path, short_side: int,
                      bitrate_kbps: int, max_fps: int, preset: str):
    # Probe input dimensions so we scale the short side down to a target
    # that's still a multiple of 32 - the exact same fix sync.py's own
    # local encode needed, confirmed on-device to be required for this
    # SoC family's h264_v4l2m2m hardware encoder. This machine's encoder
    # might not be Pi silicon at all (likely plain libx264 on a Proxmox
    # host), so the 32-alignment requirement may not strictly apply here -
    # but there's no downside to keeping it: it costs at most a few
    # pixels of crop and guarantees byte-identical dimension behavior
    # against whatever the Pi would have produced locally.
    try:
        probe = subprocess.run(
            ['ffprobe', '-v', 'error', '-select_streams', 'v:0',
             '-show_entries', 'stream=width,height', '-of',
             'csv=p=0:s=x', str(in_path)],
            capture_output=True, text=True, timeout=30, check=True).stdout.strip()
        w, h = (int(x) for x in probe.split('x'))
    except Exception as e:
        log.error(f'ffprobe failed: {e}')
        abort(500, description=f'Could not probe uploaded video: {e}')

    align = 32
    target = max(align, (min(min(w, h), short_side) // align) * align)
    vf = f'scale=-{align}:{target},format=nv12' if w >= h \
         else f'scale={target}:-{align},format=nv12'

    cmd = ['ffmpeg', '-y', '-i', str(in_path), '-vf', vf, '-r', str(max_fps),
           '-c:v', 'libx264', '-preset', preset, '-crf', '23',
           '-maxrate', f'{bitrate_kbps}k', '-bufsize', f'{bitrate_kbps * 2}k',
           '-profile:v', 'main', '-bf', '0', '-x264-params', 'cabac=1',
           '-c:a', 'aac', '-b:a', '128k',
           '-f', 'mp4', '-movflags', '+faststart', str(out_path)]
    try:
        subprocess.run(cmd, capture_output=True, timeout=1800, check=True)
    except subprocess.CalledProcessError as e:
        log.error(f'ffmpeg failed: {e.stderr.decode(errors="replace")[-2000:]}')
        abort(500, description='ffmpeg transcode failed - see service log')
    except subprocess.TimeoutExpired:
        log.error('ffmpeg timed out after 30 minutes')
        abort(500, description='ffmpeg timed out')

    log.info(f'Video: {w}x{h} -> target short side {target}px @ {bitrate_kbps}kbps, capped at {max_fps}fps')


if __name__ == '__main__':
    # Only used for local testing - the systemd unit (see install.sh)
    # actually runs this via waitress, not Flask's own dev server.
    app.run(host='0.0.0.0', port=8090)
