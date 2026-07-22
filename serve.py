#!/usr/bin/env python3
"""
Production entrypoint for app.py, served via waitress instead of Flask's
own development server. Waitress is pure-Python (no C build toolchain
needed inside a minimal Debian LXC CT, unlike gunicorn) and is more than
enough for a single-client, low-traffic home-LAN service like this one.
"""
import os
from waitress import serve
from app import app

if __name__ == '__main__':
    port = int(os.environ.get('SERVICE_PORT', 8090))
    # threads=2 is plenty: this service only ever expects one Pi calling
    # it, one file at a time - not tuned for real concurrency.
    serve(app, host='0.0.0.0', port=port, threads=2)
