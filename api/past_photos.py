#!/usr/bin/env python3
"""List and proxy (resized) images from a Google Drive folder for howdyboot.com.

Credentials are read from the environment or a mounted secrets directory.
Never log or print secret values.
"""
from __future__ import annotations

import io
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

FOLDER_ID = os.environ.get("DRIVE_FOLDER_ID", "1GdLUebeSSHBWxoYlkQOBHtcjxC7wVObC")
LISTEN_HOST = os.environ.get("LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "8081"))
CACHE_TTL = int(os.environ.get("DRIVE_CACHE_TTL", "60"))
SECRETS_DIR = Path(os.environ.get("SECRETS_DIR", "/secrets"))
PHOTO_CACHE_DIR = Path(os.environ.get("PHOTO_CACHE_DIR", "/var/cache/howdyboot-photos"))
THUMB_MAX = int(os.environ.get("THUMB_MAX", "720"))
LARGE_MAX = int(os.environ.get("LARGE_MAX", "1600"))
JPEG_QUALITY = int(os.environ.get("JPEG_QUALITY", "75"))
MAX_CONCURRENT_DRIVE = int(os.environ.get("MAX_CONCURRENT_DRIVE", "3"))
DRIVE_RETRIES = int(os.environ.get("DRIVE_RETRIES", "4"))
IMAGE_CACHE_CONTROL = "public, max-age=604800, stale-while-revalidate=86400"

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
SAFE_MTIME_RE = re.compile(r"[^A-Za-z0-9_-]+")

_cache = {"expires": 0.0, "photos": [], "ids": {}, "lock": threading.Lock()}
_drive_sema = threading.BoundedSemaphore(MAX_CONCURRENT_DRIVE)
_warm_lock = threading.Lock()
_warming = False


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
        self._token_lock = threading.Lock()

    def configured(self) -> bool:
        return bool(self.api_key or self.sa_path)

    def _token_header(self) -> dict[str, str]:
        if not self.sa_path:
            return {}
        now = time.time()
        with self._token_lock:
            if not self._token or now >= self._token_exp:
                self._token = access_token_from_service_account(self.sa_path)
                self._token_exp = now + 3000
            return {"Authorization": f"Bearer {self._token}"}

    def invalidate_token(self) -> None:
        with self._token_lock:
            self._token = None
            self._token_exp = 0.0

    def _url(self, path: str, params: dict) -> str:
        if self.api_key and "key" not in params:
            params = dict(params)
            params["key"] = self.api_key
        return f"https://www.googleapis.com/drive/v3/{path}?{urllib.parse.urlencode(params)}"

    def get_json(self, path: str, params: dict) -> dict:
        body, _headers = self._request(self._url(path, params), timeout=25)
        return json.loads(body.decode())

    def get_media(self, file_id: str) -> tuple[bytes, str]:
        params = {"alt": "media", "supportsAllDrives": "true"}
        body, headers = self._request(self._url(f"files/{file_id}", params), timeout=45)
        content_type = headers.get("Content-Type", "application/octet-stream")
        return body, content_type

    def _request(self, url: str, timeout: int) -> tuple[bytes, object]:
        """Fetch a URL, reading the body before releasing the Drive semaphore."""
        last_exc: Exception | None = None
        for attempt in range(DRIVE_RETRIES):
            acquired = _drive_sema.acquire(timeout=30)
            if not acquired:
                last_exc = TimeoutError("drive_semaphore_timeout")
                continue
            try:
                req = urllib.request.Request(url, headers=self._token_header())
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return resp.read(), resp.headers
            except urllib.error.HTTPError as exc:
                last_exc = exc
                code = exc.code
                try:
                    exc.close()
                except Exception:
                    pass
                if code == 401 and self.sa_path:
                    self.invalidate_token()
                if code in (401, 403, 429, 500, 502, 503, 504) and attempt < DRIVE_RETRIES - 1:
                    _backoff(attempt, retry_after=_retry_after(exc))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
                last_exc = exc
                if attempt < DRIVE_RETRIES - 1:
                    _backoff(attempt)
                    continue
                raise
            finally:
                _drive_sema.release()
        assert last_exc is not None
        raise last_exc


def _retry_after(exc: urllib.error.HTTPError) -> float | None:
    raw = exc.headers.get("Retry-After") if exc.headers else None
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


def _backoff(attempt: int, retry_after: float | None = None) -> None:
    delay = retry_after if retry_after is not None else (0.5 * (2 ** attempt))
    time.sleep(min(delay, 8.0))


CLIENT = DriveClient()


def list_photos() -> list[dict]:
    now = time.time()
    with _cache["lock"]:
        if now < _cache["expires"]:
            return list(_cache["photos"])
    photos = []
    if CLIENT.configured():
        try:
            photos = _walk_folder(FOLDER_ID)
        except Exception as exc:
            with _cache["lock"]:
                if _cache["photos"]:
                    return list(_cache["photos"])
            raise exc
    photos.sort(key=lambda p: (p.get("modifiedTime") or "", p.get("name") or ""), reverse=True)
    for photo in photos:
        fid = photo["id"]
        photo["url"] = f"/api/past-photos/{fid}?size=thumb"
        photo["thumbUrl"] = f"/api/past-photos/{fid}?size=thumb"
        photo["largeUrl"] = f"/api/past-photos/{fid}?size=large"
    with _cache["lock"]:
        _cache["photos"] = photos
        _cache["ids"] = {p["id"]: p for p in photos}
        _cache["expires"] = time.time() + CACHE_TTL
    schedule_prewarm(photos)
    return list(photos)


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
                        }
                    )
            token = data.get("nextPageToken")
            if not token:
                break
    return photos


def cache_path(file_id: str, modified_time: str, size: str) -> Path:
    safe_mtime = SAFE_MTIME_RE.sub("-", modified_time or "unknown")[:40]
    return PHOTO_CACHE_DIR / f"{file_id}_{safe_mtime}_{size}.jpg"


def ensure_cache_dir() -> None:
    PHOTO_CACHE_DIR.mkdir(parents=True, exist_ok=True)


def resize_image(data: bytes, max_edge: int, quality: int = JPEG_QUALITY) -> bytes:
    """Decode any supported still image (including iPhone MPO) to a plain JPEG.

    Applies EXIF orientation, downscales so the long edge is at most max_edge
    (never upscales), and strips auxiliary MPO frames that break iOS Safari.
    """
    im = Image.open(io.BytesIO(data))
    im = ImageOps.exif_transpose(im)
    if im.mode not in ("RGB", "L"):
        im = im.convert("RGB")
    elif im.mode == "L":
        im = im.convert("RGB")
    w, h = im.size
    long_edge = max(w, h)
    if long_edge > max_edge and long_edge > 0:
        scale = max_edge / float(long_edge)
        new_size = (max(1, round(w * scale)), max(1, round(h * scale)))
        im = im.resize(new_size, Image.Resampling.LANCZOS)
    out = io.BytesIO()
    im.save(
        out,
        format="JPEG",
        quality=quality,
        optimize=True,
        progressive=True,
        subsampling=2,
    )
    return out.getvalue()


def max_edge_for_size(size: str) -> int:
    if size == "large":
        return LARGE_MAX
    return THUMB_MAX


def get_resized_image(file_id: str, size: str, modified_time: str, fetcher=None) -> bytes:
    """Return a cached, resized JPEG, fetching from Drive only on a miss."""
    if size not in ("thumb", "large"):
        size = "thumb"
    ensure_cache_dir()
    path = cache_path(file_id, modified_time, size)
    try:
        if path.is_file() and path.stat().st_size > 0:
            return path.read_bytes()
    except OSError:
        pass

    get_media = fetcher or CLIENT.get_media
    data, _content_type = get_media(file_id)
    try:
        jpeg = resize_image(data, max_edge_for_size(size))
    except UnidentifiedImageError as exc:
        raise ValueError("unsupported_image") from exc

    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_bytes(jpeg)
        tmp.replace(path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return jpeg


def schedule_prewarm(photos: list[dict]) -> None:
    global _warming
    with _warm_lock:
        if _warming or not photos:
            return
        _warming = True

    def _run() -> None:
        global _warming
        try:
            # Thumbs first so the grid can be served from disk; larges after.
            for size in ("thumb", "large"):
                for photo in photos:
                    fid = photo.get("id") or ""
                    if not FILE_ID_RE.match(fid):
                        continue
                    try:
                        get_resized_image(fid, size, photo.get("modifiedTime") or "")
                    except Exception as exc:
                        print(
                            f"prewarm failed id={fid} size={size} err={type(exc).__name__}",
                            flush=True,
                        )
        finally:
            with _warm_lock:
                _warming = False

    threading.Thread(target=_run, name="photo-prewarm", daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    server_version = "howdyboot-past-photos/2"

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
        started = time.time()
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query)
        if path in ("/health", "/api/past-photos/health"):
            self._send_json(200, {"ok": True, "configured": CLIENT.configured()}, "no-store")
            return
        if path == "/api/past-photos":
            try:
                photos = list_photos()
            except Exception as exc:
                print(f"list_photos failed err={type(exc).__name__}", flush=True)
                self._send_json(502, {"photos": [], "error": "drive_unavailable"}, "no-store")
                return
            self._send_json(200, {"photos": photos})
            return
        prefix = "/api/past-photos/"
        if path.startswith(prefix):
            file_id = urllib.parse.unquote(path[len(prefix) :])
            size = (query.get("size") or ["thumb"])[0].strip().lower()
            if size not in ("thumb", "large"):
                size = "thumb"
            if not FILE_ID_RE.match(file_id):
                self._send_json(404, {"error": "not_found"}, "no-store")
                return
            try:
                photos = list_photos()
            except Exception as exc:
                print(f"list_photos failed err={type(exc).__name__}", flush=True)
                self._send_json(502, {"error": "drive_unavailable"}, "no-store")
                return
            info = _cache["ids"].get(file_id)
            if not info:
                self._send_json(404, {"error": "not_found"}, "no-store")
                return
            try:
                data = get_resized_image(file_id, size, info.get("modifiedTime") or "")
            except urllib.error.HTTPError as exc:
                print(
                    f"drive fetch HTTP {exc.code} id={file_id} size={size}",
                    flush=True,
                )
                self._send_json(exc.code if exc.code in (404, 403) else 502, {"error": "fetch_failed"}, "no-store")
                return
            except Exception as exc:
                print(
                    f"resize/fetch failed id={file_id} size={size} err={type(exc).__name__}",
                    flush=True,
                )
                self._send_json(502, {"error": "fetch_failed"}, "no-store")
                return
            elapsed_ms = int((time.time() - started) * 1000)
            # Log timing/size only — never credentials or paths to the key.
            sys.stderr.write(
                "%s - GET %s %s %db %dms\n"
                % (self.address_string(), path, size, len(data), elapsed_ms)
            )
            self._send(200, data, "image/jpeg", IMAGE_CACHE_CONTROL)
            return
        self._send_json(404, {"error": "not_found"}, "no-store")


def main() -> None:
    try:
        ensure_cache_dir()
    except OSError as exc:
        print(f"photo cache dir unavailable err={type(exc).__name__} — continuing without persist", flush=True)
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    print(
        f"past-photos listening on {LISTEN_HOST}:{LISTEN_PORT} folder={FOLDER_ID} "
        f"configured={CLIENT.configured()} thumb={THUMB_MAX} large={LARGE_MAX} "
        f"drive_limit={MAX_CONCURRENT_DRIVE}",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
