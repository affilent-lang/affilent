#!/usr/bin/env python3
"""
One-time setup: compress browser_profile and upload to Railway volume via the running service.
Run this AFTER deploying the Railway service.

Usage:
  python upload_profile.py --service-url https://your-app.up.railway.app
"""

import argparse
import io
import os
import tarfile
from pathlib import Path

import httpx

PROFILE_DIR = Path(__file__).parent.parent / "browser_profile"


def compress_profile() -> bytes:
    print(f"Compressing {PROFILE_DIR}...")
    buf = io.BytesIO()
    # Exclude cache dirs to keep size down
    EXCLUDE = {"Cache", "Code Cache", "GPUCache", "ShaderCache", "DawnCache",
                "BlobStorage", "logs", "Crashpad"}
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for item in PROFILE_DIR.rglob("*"):
            if any(part in EXCLUDE for part in item.parts):
                continue
            if item.is_file():
                tar.add(item, arcname=item.relative_to(PROFILE_DIR.parent))
    data = buf.getvalue()
    print(f"Compressed: {len(data)/1024/1024:.1f} MB")
    return data


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--service-url", required=True, help="Railway service URL")
    parser.add_argument("--api-key", required=True, help="VPS API key for auth")
    args = parser.parse_args()

    data = compress_profile()

    url = args.service_url.rstrip("/") + "/upload-profile"
    print(f"Uploading to {url}...")
    resp = httpx.post(
        url,
        content=data,
        headers={"X-Upload-Key": args.api_key, "Content-Type": "application/gzip"},
        timeout=120,
    )
    print(f"Response: {resp.status_code} {resp.text}")


if __name__ == "__main__":
    main()
