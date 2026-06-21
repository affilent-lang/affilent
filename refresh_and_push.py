#!/usr/bin/env python3
"""
Hotmart session auto-refresher for Railway.
Runs headlessly using persistent browser_profile stored in Railway volume.
Refreshes JWT every 36h and pushes session.json to VPS.

Env vars required:
  VPS_URL       https://vmi3299043.contaboserver.net
  VPS_API_KEY   afl_QwFn3hiqro-PbkGkgmQvdlh3sDAWKdrbNd9ffdRFWuU
  PROFILE_DIR   /data/browser_profile  (Railway volume mount)
"""

import asyncio
import base64
import io
import json
import os
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
from playwright.async_api import async_playwright

MARKET_URL  = "https://app.hotmart.com/market/search"
PROFILE_DIR = Path(os.getenv("PROFILE_DIR", "/data/browser_profile"))
SESSION_FILE = Path("/tmp/session.json")
VPS_URL     = os.getenv("VPS_URL", "").rstrip("/")
VPS_API_KEY = os.getenv("VPS_API_KEY", "")
REFRESH_INTERVAL_H = int(os.getenv("REFRESH_INTERVAL_H", "36"))


def _log(msg: str) -> None:
    print(f"[refresher] {msg}", flush=True)


def _is_jwt_expired(token: str) -> bool:
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return True
        padding = "=" * (4 - len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + padding))
        return time.time() > (payload.get("exp", 0) - 3600)
    except Exception:
        return True


async def refresh_session() -> bool:
    if not PROFILE_DIR.exists():
        _log(f"ERROR: PROFILE_DIR {PROFILE_DIR} not found. Upload browser_profile first.")
        return False

    _log(f"Launching headless Chromium with profile: {PROFILE_DIR}")
    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE_DIR),
            headless=True,
            args=[
                "--no-sandbox",
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
            ],
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            viewport={"width": 1280, "height": 800},
            ignore_default_args=["--enable-automation"],
        )
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
        )

        page = context.pages[0] if context.pages else await context.new_page()

        try:
            _log(f"Navigating to {MARKET_URL}...")
            try:
                await page.goto(MARKET_URL, wait_until="networkidle", timeout=60_000)
            except Exception:
                pass
            await page.wait_for_timeout(4_000)

            current_url = page.url
            _log(f"Landed on: {current_url}")

            if "sso" in current_url or "login" in current_url:
                _log("Session expired — Google profile no longer valid. Manual re-setup needed.")
                return False

            jwt = None
            for attempt in range(6):
                try:
                    jwt = await page.evaluate("""() => {
                        const t = localStorage.getItem('token');
                        if (t) return t;
                        for (const k of Object.keys(localStorage)) {
                            if (k.startsWith('oidc.')) {
                                try {
                                    const obj = JSON.parse(localStorage.getItem(k));
                                    if (obj && obj.id_token) return obj.id_token;
                                    if (obj && obj.access_token) return obj.access_token;
                                } catch(e) {}
                            }
                        }
                        return null;
                    }""")
                except Exception:
                    pass
                if jwt and not _is_jwt_expired(jwt):
                    break
                _log(f"  JWT not ready, waiting... ({attempt+1}/6)")
                await page.wait_for_timeout(3_000)

            if not jwt or _is_jwt_expired(jwt):
                _log("Could not get a valid JWT from marketplace.")
                return False

            await context.storage_state(path=str(SESSION_FILE))
            _log(f"session.json saved ({SESSION_FILE.stat().st_size} bytes)")
            return True

        finally:
            await context.close()


async def push_to_vps() -> bool:
    if not VPS_URL or not VPS_API_KEY:
        _log("VPS_URL or VPS_API_KEY not set — skipping push")
        return False

    content = SESSION_FILE.read_bytes()
    endpoint = f"{VPS_URL}/api/internal/push-session"
    _log(f"Pushing {len(content)} bytes to {endpoint}...")

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            endpoint,
            content=content,
            headers={
                "X-API-Key": VPS_API_KEY,
                "Content-Type": "application/octet-stream",
            },
        )

    if resp.is_success:
        _log(f"Push OK: {resp.json()}")
        return True
    else:
        _log(f"Push FAILED: {resp.status_code} {resp.text}")
        return False


UPLOAD_KEY = os.getenv("UPLOAD_KEY", "")


def _start_upload_server():
    """Tiny HTTP server to receive browser_profile tarball (one-time setup)."""
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != "/upload-profile":
                self.send_response(404); self.end_headers(); return
            key = self.headers.get("X-Upload-Key", "")
            if UPLOAD_KEY and key != UPLOAD_KEY:
                self.send_response(403); self.end_headers(); return
            length = int(self.headers.get("Content-Length", 0))
            data = self.rfile.read(length)
            PROFILE_DIR.mkdir(parents=True, exist_ok=True)
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
                tar.extractall(str(PROFILE_DIR.parent))
            _log(f"Profile extracted to {PROFILE_DIR} ({len(data)//1024}KB received)")
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
        def log_message(self, *args): pass

    port = int(os.getenv("PORT", "8080"))
    server = HTTPServer(("0.0.0.0", port), Handler)
    _log(f"Upload server listening on :{port}")
    server.serve_forever()


async def main():
    _log(f"Session refresher started. Interval: {REFRESH_INTERVAL_H}h")
    _log(f"VPS: {VPS_URL}")
    _log(f"Profile: {PROFILE_DIR}")

    # Start upload server in background thread (for one-time profile upload)
    t = threading.Thread(target=_start_upload_server, daemon=True)
    t.start()

    # Wait a bit so profile can be uploaded before first refresh attempt
    if not PROFILE_DIR.exists():
        _log("Profile not found — waiting 60s for upload...")
        await asyncio.sleep(60)

    while True:
        _log("=" * 50)
        _log("Starting refresh cycle...")

        ok = await refresh_session()
        if ok:
            await push_to_vps()
        else:
            _log("Refresh failed — will retry next cycle")

        sleep_seconds = REFRESH_INTERVAL_H * 3600
        next_run = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() + sleep_seconds))
        _log(f"Next refresh at {next_run} (sleeping {REFRESH_INTERVAL_H}h)")
        await asyncio.sleep(sleep_seconds)


if __name__ == "__main__":
    asyncio.run(main())
