#!/usr/bin/env python3
"""List and proxy images from a Google Drive folder for howdyboot.com.

Credentials are read from the environment or a mounted secrets directory.
Never log or print secret values.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FOLDER_ID = os.environ.get("DRIVE_FOLDER_ID", "1GdLUebeSSHBWxoYlkQOBHtcjxC7wVObC")
LISTEN_HOST = os.environ.get("LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8081"))
CACHE_TTL = int(os.environ.get("DRIVE_CACHE_TTL", "60"))
SECRETS_DIR = Path(os.environ.get("SECRETS_DIR", "/secrets"))
IMAGE_MIMES = {
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/gif",
    "image/webp",
    "image/bmp",
    "image/heic",
    "image/heif",
    "image/tiff",
    "image/avif",
}
FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,}$")
FOLDER_MIME = "application/vnd.google-apps.folder"

_cache = {"expires": 0.0, "photos": [], "ids": set()}


def _read_secret_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""
    except OSError:
        return ""


def load_api_key() -> str:
    key = os.environ.get("DRIVE_API_KEY", "").strip()
    if key:
        return key
    for name in ("drive_api_key", "DRIVE_API_KEY"):
        key = _read_secret_file(SECRETS_DIR / name)
        if key:
            return key
    return ""


def load_service_account_path() -> Path | None:
    env = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    candidates = []
    if env:
        candidates.append(Path(env))
    candidates.extend(
        [
            SECRETS_DIR / "service-account.json",
            SECRETS_DIR / "drive-service-account.json",
        ]
    )
    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


def access_token_from_service_account(sa_path: Path) -> str:
    """Create a JWT and exchange it for an access token using stdlib + openssl."""
    data = json.loads(sa_path.read_text(encoding="utf-8"))
    email = data["client_email"]
    token_uri = data.get("token_uri", "https://oauth2.googleapis.com/token")
    now = int(time.time())
    header = {"alg": "RS256", "typ": "JWT"}
    claim = {
        "iss": email,
        "scope": "https://www.googleapis.com/auth/drive.readonly",
        "aud": token_uri,
        "iat": now,
        "exp": now + 3600,
    }

    def b64url(raw: bytes) -> str:
        import base64

        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    signing_input = f"{b64url(json.dumps(header, separators=(',', ':')).encode())}.{b64url(json.dumps(claim, separators=(',', ':')).encode())}"
    import subprocess
    import tempfile

    with tempfile.NamedTemporaryFile("w", delete=False) as keyfile:
        keyfile.write(data["private_key"])
        key_path = keyfile.name
    try:
        os.chmod(key_path, 0o600)
        proc = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", key_path],
            input=signing_input.encode(),
            check=True,
            capture_output=True,
        )
    finally:
        try:
            os.remove(key_path)
        except OSError:
            pass
    jwt = f"{signing_input}.{b64url(proc.stdout)}"
    body = urllib.parse.urlencode(
        {
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": jwt,
        }
    ).encode()
    req = urllib.request.Request(
        token_uri,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode())
    return payload["access_token"]


class DriveClient:
    def __init__(self) -> None:
        self.api_key = load_api_key()
        self.sa_path = load_service_account_path()
        self._token = None
        self._token_exp = 0.0

    def configured(self) -> bool:
        return bool(self.api_key or self.sa_path)

    def _token_header(self) -> dict[str, str]:
        if not self.sa_path:
            return {}
        now = time.time()
        if not self._token or now >= self._token_exp:
            self._token = access_token_from_service_account(self.sa_path)
            self._token_exp = now + 3000
        return {"Authorization": f"Bearer {self._token}"}

    def _url(self, path: str, params: dict) -> str:
        if self.api_key and "key" not in params:
            params = dict(params)
            params["key"] = self.api_key
        return f"https://www.googleapis.com/drive/v3/{path}?{urllib.parse.urlencode(params)}"

    def get_json(self, path: str, params: dict) -> dict:
        req = urllib.request.Request(self._url(path, params), headers=self._token_header())
        with urllib.request.urlopen(req, timeout=25) as resp:
            return json.loads(resp.read().decode())

    def get_media(self, file_id: str) -> tuple[bytes, str]:
        params = {"alt": "media", "supportsAllDrives": "true"}
        req = urllib.request.Request(self._url(f"files/{file_id}", params), headers=self._token_header())
        with urllib.request.urlopen(req, timeout=45) as resp:
            content_type = resp.headers.get("Content-Type", "application/octet-stream")
            return resp.read(), content_type


CLIENT = DriveClient()


def list_photos() -> list[dict]:
    now = time.time()
    if now < _cache["expires"]:
        return _cache["photos"]
    photos = []
    if CLIENT.configured():
        try:
            photos = _walk_folder(FOLDER_ID)
        except Exception as exc:
            # Keep last good cache if a refresh fails.
            if _cache["photos"]:
                return _cache["photos"]
            raise exc
    photos.sort(key=lambda p: (p.get("modifiedTime") or "", p.get("name") or ""), reverse=True)
    _cache["photos"] = photos
    _cache["ids"] = {p["id"] for p in photos}
    _cache["expires"] = now + CACHE_TTL
    return photos


def _walk_folder(folder_id: str) -> list[dict]:
    photos: list[dict] = []
    stacks = [folder_id]
    while stacks:
        current = stacks.pop()
        token = None
        while True:
            params = {
                "q": f"'{current}' in parents and trashed = false",
                "fields": "nextPageToken,files(id,name,mimeType,modifiedTime)",
                "pageSize": "1000",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if token:
                params["pageToken"] = token
            data = CLIENT.get_json("files", params)
            for item in data.get("files") or []:
                mime = (item.get("mimeType") or "").lower()
                if mime == FOLDER_MIME:
                    stacks.append(item["id"])
                elif mime in IMAGE_MIMES or mime.startswith("image/"):
                    photos.append(
                        {
                            "id": item["id"],
                            "name": item.get("name") or "Photo",
                            "mimeType": item.get("mimeType") or "image/jpeg",
                            "modifiedTime": item.get("modifiedTime") or "",
                            "url": f"/api/past-photos/{item['id']}",
                        }
                    )
            token = data.get("nextPageToken")
            if not token:
                break
    return photos


class Handler(BaseHTTPRequestHandler):
    server_version = "howdyboot-past-photos/1"

    def log_message(self, fmt: str, *args) -> None:
        # Request logs only; never include env or secret material.
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _send(self, status: int, body: bytes, content_type: str, cache: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        if cache:
            self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict, cache: str = "public, max-age=30") -> None:
        body = json.dumps(payload, separators=(",", ":")).encode()
        self._send(status, body, "application/json; charset=utf-8", cache)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path in ("/health", "/api/past-photos/health"):
            self._send_json(200, {"ok": True, "configured": CLIENT.configured()}, "no-store")
            return
        if path == "/api/past-photos":
            try:
                photos = list_photos()
            except Exception:
                self._send_json(502, {"photos": [], "error": "drive_unavailable"}, "no-store")
                return
            self._send_json(200, {"photos": photos})
            return
        prefix = "/api/past-photos/"
        if path.startswith(prefix):
            file_id = urllib.parse.unquote(path[len(prefix) :])
            if not FILE_ID_RE.match(file_id):
                self._send_json(404, {"error": "not_found"}, "no-store")
                return
            try:
                photos = list_photos()
            except Exception:
                self._send_json(502, {"error": "drive_unavailable"}, "no-store")
                return
            if file_id not in _cache["ids"]:
                self._send_json(404, {"error": "not_found"}, "no-store")
                return
            try:
                data, content_type = CLIENT.get_media(file_id)
            except urllib.error.HTTPError as exc:
                self._send_json(exc.code if exc.code in (404, 403) else 502, {"error": "fetch_failed"}, "no-store")
                return
            except Exception:
                self._send_json(502, {"error": "fetch_failed"}, "no-store")
                return
            self._send(200, data, content_type.split(";")[0], "public, max-age=3600")
            return
        self._send_json(404, {"error": "not_found"}, "no-store")


def main() -> None:
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    print(f"past-photos listening on {LISTEN_HOST}:{LISTEN_PORT} folder={FOLDER_ID} configured={CLIENT.configured()}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
