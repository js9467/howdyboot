#!/usr/bin/env python3
"""List and proxy (resized) images and transcoded videos from a Google Drive folder.

Credentials are read from the environment or a mounted secrets directory.
Never log or print secret values.
"""
from __future__ import annotations

import io
import json
import os
import queue
import re
import shutil
import subprocess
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
VIDEO_CACHE_CONTROL = "public, max-age=604800, stale-while-revalidate=86400"
MAX_VIDEO_BYTES = int(os.environ.get("MAX_VIDEO_BYTES", str(400 * 1024 * 1024)))
VIDEO_HEIGHT = int(os.environ.get("VIDEO_HEIGHT", "720"))
VIDEO_MAXRATE = os.environ.get("VIDEO_MAXRATE", "1500k")
VIDEO_BUFSIZE = os.environ.get("VIDEO_BUFSIZE", "3000k")
VIDEO_CRF = os.environ.get("VIDEO_CRF", "23")
VIDEO_AUDIO_BITRATE = os.environ.get("VIDEO_AUDIO_BITRATE", "128k")
FFMPEG_BIN = os.environ.get("FFMPEG_BIN", "ffmpeg")
FFMPEG_TIMEOUT = int(os.environ.get("FFMPEG_TIMEOUT", "900"))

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
VIDEO_MIMES = {
    "video/mp4",
    "video/quicktime",
    "video/x-m4v",
    "video/webm",
    "video/3gpp",
    "video/mpeg",
    "video/x-msvideo",
    "video/x-matroska",
    "video/hevc",
    "video/h264",
    "video/h265",
    "video/mp2t",
    "video/avi",
}
VIDEO_EXTS = {".mov", ".mp4", ".m4v", ".webm", ".mkv", ".avi", ".3gp", ".mts", ".m2ts", ".hevc"}
FILE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,}$")
FOLDER_MIME = "application/vnd.google-apps.folder"
SAFE_MTIME_RE = re.compile(r"[^A-Za-z0-9_-]+")
RANGE_RE = re.compile(r"bytes=(\d*)-(\d*)$")

_cache = {
    "expires": 0.0,
    "photos": [],
    "videos": [],
    "ids": {},
    "video_ids": {},
    "lock": threading.Lock(),
}
_drive_sema = threading.BoundedSemaphore(MAX_CONCURRENT_DRIVE)
_warm_lock = threading.Lock()
_warming = False
_video_queue: queue.Queue = queue.Queue()
_video_queued: set[str] = set()
_video_failed: dict[str, float] = {}
_video_state_lock = threading.Lock()
_video_thread: threading.Thread | None = None
_video_thread_lock = threading.Lock()
VIDEO_FAIL_COOLDOWN = 300


class VideoTooLarge(Exception):
    def __init__(self, size: int) -> None:
        super().__init__(f"video_too_large:{size}")
        self.size = size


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

    def download_media_to_path(self, file_id: str, dest: Path, max_bytes: int) -> int:
        """Stream a Drive file to disk. Raises VideoTooLarge if it exceeds max_bytes."""
        meta = self.get_json(
            f"files/{file_id}",
            {"fields": "size,mimeType", "supportsAllDrives": "true"},
        )
        try:
            declared = int(meta.get("size") or 0)
        except (TypeError, ValueError):
            declared = 0
        if declared and declared > max_bytes:
            raise VideoTooLarge(declared)
        params = {"alt": "media", "supportsAllDrives": "true"}
        url = self._url(f"files/{file_id}", params)
        return self._request_to_path(url, dest, max_bytes=max_bytes, timeout=300)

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

    def _request_to_path(self, url: str, dest: Path, max_bytes: int, timeout: int) -> int:
        last_exc: Exception | None = None
        for attempt in range(DRIVE_RETRIES):
            acquired = _drive_sema.acquire(timeout=30)
            if not acquired:
                last_exc = TimeoutError("drive_semaphore_timeout")
                continue
            written = 0
            tmp = dest.with_suffix(dest.suffix + ".part")
            try:
                req = urllib.request.Request(url, headers=self._token_header())
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    with tmp.open("wb") as out:
                        while True:
                            chunk = resp.read(256 * 1024)
                            if not chunk:
                                break
                            written += len(chunk)
                            if written > max_bytes:
                                raise VideoTooLarge(written)
                            out.write(chunk)
                tmp.replace(dest)
                return written
            except VideoTooLarge:
                _unlink_quiet(tmp)
                _unlink_quiet(dest)
                raise
            except urllib.error.HTTPError as exc:
                last_exc = exc
                _unlink_quiet(tmp)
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
                _unlink_quiet(tmp)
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


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


CLIENT = DriveClient()


def _is_video_item(mime: str, name: str) -> bool:
    if mime in VIDEO_MIMES or mime.startswith("video/"):
        return True
    ext = Path(name or "").suffix.lower()
    return ext in VIDEO_EXTS


def _is_image_item(mime: str) -> bool:
    return mime in IMAGE_MIMES or mime.startswith("image/")


def list_photos() -> list[dict]:
    now = time.time()
    with _cache["lock"]:
        if now < _cache["expires"]:
            return list(_cache["photos"])
    photos: list[dict] = []
    videos: list[dict] = []
    if CLIENT.configured():
        try:
            photos, videos = _walk_folder(FOLDER_ID)
        except Exception as exc:
            with _cache["lock"]:
                if _cache["photos"] or _cache["videos"]:
                    return list(_cache["photos"])
            raise exc
    photos.sort(key=lambda p: (p.get("modifiedTime") or "", p.get("name") or ""), reverse=True)
    videos.sort(key=lambda p: (p.get("modifiedTime") or "", p.get("name") or ""), reverse=True)
    for photo in photos:
        fid = photo["id"]
        photo["url"] = f"/api/past-photos/{fid}?size=thumb"
        photo["thumbUrl"] = f"/api/past-photos/{fid}?size=thumb"
        photo["largeUrl"] = f"/api/past-photos/{fid}?size=large"
    ready = []
    pending = []
    for video in videos:
        if video_artifacts_ready(video):
            ready.append(_decorate_video(video))
        else:
            pending.append(video)
    with _cache["lock"]:
        _cache["photos"] = photos
        _cache["videos"] = ready
        _cache["ids"] = {p["id"]: p for p in photos}
        _cache["video_ids"] = {v["id"]: v for v in ready}
        _cache["expires"] = time.time() + CACHE_TTL
    schedule_prewarm(photos)
    schedule_video_jobs(pending)
    return list(photos)


def list_ready_videos() -> list[dict]:
    """Return videos that have already been transcoded. Triggers a listing refresh."""
    list_photos()
    with _cache["lock"]:
        return list(_cache.get("videos") or [])


def _decorate_video(video: dict) -> dict:
    fid = video["id"]
    item = dict(video)
    item["url"] = f"/api/past-videos/{fid}"
    item["posterUrl"] = f"/api/past-videos/{fid}?size=poster"
    return item


def _walk_folder(folder_id: str) -> tuple[list[dict], list[dict]]:
    photos: list[dict] = []
    videos: list[dict] = []
    stacks = [folder_id]
    while stacks:
        current = stacks.pop()
        token = None
        while True:
            params = {
                "q": f"'{current}' in parents and trashed = false",
                "fields": "nextPageToken,files(id,name,mimeType,modifiedTime,size)",
                "pageSize": "1000",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if token:
                params["pageToken"] = token
            data = CLIENT.get_json("files", params)
            for item in data.get("files") or []:
                mime = (item.get("mimeType") or "").lower()
                name = item.get("name") or ""
                if mime == FOLDER_MIME:
                    stacks.append(item["id"])
                    continue
                entry = {
                    "id": item["id"],
                    "name": name or "File",
                    "mimeType": item.get("mimeType") or "",
                    "modifiedTime": item.get("modifiedTime") or "",
                    "size": int(item["size"]) if str(item.get("size") or "").isdigit() else 0,
                }
                if _is_video_item(mime, name):
                    videos.append(entry)
                elif _is_image_item(mime):
                    entry["name"] = name or "Photo"
                    entry["mimeType"] = item.get("mimeType") or "image/jpeg"
                    photos.append(entry)
            token = data.get("nextPageToken")
            if not token:
                break
    return photos, videos


def cache_path(file_id: str, modified_time: str, size: str, ext: str = ".jpg") -> Path:
    safe_mtime = SAFE_MTIME_RE.sub("-", modified_time or "unknown")[:40]
    if not ext.startswith("."):
        ext = "." + ext
    return PHOTO_CACHE_DIR / f"{file_id}_{safe_mtime}_{size}{ext}"


def video_mp4_path(file_id: str, modified_time: str) -> Path:
    return cache_path(file_id, modified_time, "video", ".mp4")


def video_poster_path(file_id: str, modified_time: str) -> Path:
    return cache_path(file_id, modified_time, "poster", ".jpg")


def video_artifacts_ready(video: dict) -> bool:
    fid = video.get("id") or ""
    mtime = video.get("modifiedTime") or ""
    if not FILE_ID_RE.match(fid):
        return False
    mp4 = video_mp4_path(fid, mtime)
    poster = video_poster_path(fid, mtime)
    try:
        return mp4.is_file() and mp4.stat().st_size > 0 and poster.is_file() and poster.stat().st_size > 0
    except OSError:
        return False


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


def ensure_video_worker() -> None:
    global _video_thread
    with _video_thread_lock:
        if _video_thread is not None and _video_thread.is_alive():
            return
        _video_thread = threading.Thread(target=_video_worker_loop, name="video-transcode", daemon=True)
        _video_thread.start()


def schedule_video_jobs(videos: list[dict]) -> None:
    if not videos:
        return
    ensure_video_worker()
    now = time.time()
    for video in videos:
        fid = video.get("id") or ""
        if not FILE_ID_RE.match(fid):
            continue
        size = int(video.get("size") or 0)
        if size and size > MAX_VIDEO_BYTES:
            print(f"video skip too_large id={fid} bytes={size}", flush=True)
            continue
        key = f"{fid}:{(video.get('modifiedTime') or '')}"
        with _video_state_lock:
            if key in _video_queued:
                continue
            failed_at = _video_failed.get(key, 0.0)
            if failed_at and (now - failed_at) < VIDEO_FAIL_COOLDOWN:
                continue
            _video_queued.add(key)
        _video_queue.put(video)


def _video_worker_loop() -> None:
    while True:
        video = _video_queue.get()
        if video is None:
            continue
        fid = video.get("id") or ""
        mtime = video.get("modifiedTime") or ""
        key = f"{fid}:{mtime}"
        try:
            transcode_video(video)
            with _video_state_lock:
                _video_failed.pop(key, None)
            # Make the video visible on the next listing without waiting for TTL.
            with _cache["lock"]:
                _cache["expires"] = 0.0
            print(f"video ready id={fid}", flush=True)
        except VideoTooLarge as exc:
            print(f"video skip too_large id={fid} bytes={exc.size}", flush=True)
            with _video_state_lock:
                _video_failed[key] = time.time() + 86400
        except Exception as exc:
            print(f"video transcode failed id={fid} err={type(exc).__name__}", flush=True)
            with _video_state_lock:
                _video_failed[key] = time.time()
        finally:
            with _video_state_lock:
                _video_queued.discard(key)
            _video_queue.task_done()


def transcode_video(video: dict, downloader=None) -> tuple[Path, Path]:
    """Download a Drive video once, transcode to H.264/AAC 720p MP4, and write a poster.

    Cached by file id + modifiedTime. One caller should run this at a time.
    """
    fid = video["id"]
    mtime = video.get("modifiedTime") or ""
    ensure_cache_dir()
    mp4 = video_mp4_path(fid, mtime)
    poster = video_poster_path(fid, mtime)
    if video_artifacts_ready(video):
        return mp4, poster

    declared = int(video.get("size") or 0)
    if declared and declared > MAX_VIDEO_BYTES:
        raise VideoTooLarge(declared)

    src = cache_path(fid, mtime, "src", ".bin")
    started = time.time()
    try:
        download = downloader or CLIENT.download_media_to_path
        written = download(fid, src, MAX_VIDEO_BYTES)
        print(f"video downloaded id={fid} bytes={written}", flush=True)
        _run_ffmpeg_transcode(src, mp4)
        _run_ffmpeg_poster(mp4, poster)
        elapsed_ms = int((time.time() - started) * 1000)
        try:
            mp4_bytes = mp4.stat().st_size
            poster_bytes = poster.stat().st_size
        except OSError:
            mp4_bytes = 0
            poster_bytes = 0
        print(
            f"video transcoded id={fid} mp4={mp4_bytes}b poster={poster_bytes}b {elapsed_ms}ms",
            flush=True,
        )
        return mp4, poster
    finally:
        _unlink_quiet(src)
        _unlink_quiet(src.with_name(src.name + ".part"))
        _unlink_quiet(mp4.with_name(mp4.stem + ".tmp.mp4"))
        _unlink_quiet(poster.with_name(poster.stem + ".tmp.jpg"))


def _run_ffmpeg_transcode(src: Path, dest: Path) -> None:
    tmp = dest.with_name(dest.stem + ".tmp.mp4")
    _unlink_quiet(tmp)
    # Scale so the long edge is at most VIDEO_HEIGHT*16/9 x VIDEO_HEIGHT (720p),
    # never upscale, and keep even dimensions for H.264.
    vf = (
        f"scale='min(iw,trunc({VIDEO_HEIGHT}*16/9/2)*2)':'min(ih,{VIDEO_HEIGHT})'"
        f":force_original_aspect_ratio=decrease,"
        f"scale=trunc(iw/2)*2:trunc(ih/2)*2"
    )
    cmd = [
        FFMPEG_BIN,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "1",
        "-i",
        str(src),
        "-vf",
        vf,
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        str(VIDEO_CRF),
        "-maxrate",
        VIDEO_MAXRATE,
        "-bufsize",
        VIDEO_BUFSIZE,
        "-profile:v",
        "high",
        "-level",
        "4.0",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        VIDEO_AUDIO_BITRATE,
        "-ac",
        "2",
        "-ar",
        "44100",
        "-movflags",
        "+faststart",
        "-max_muxing_queue_size",
        "1024",
        "-f",
        "mp4",
        str(tmp),
    ]
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            timeout=FFMPEG_TIMEOUT,
            env=_ffmpeg_env(),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        _unlink_quiet(tmp)
        raise RuntimeError("ffmpeg_failed") from exc
    if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size <= 0:
        err = (proc.stderr or b"")[:300].decode("utf-8", "replace")
        _unlink_quiet(tmp)
        raise RuntimeError(f"ffmpeg_failed:{err}")
    tmp.replace(dest)


def _run_ffmpeg_poster(src: Path, dest: Path) -> None:
    tmp = dest.with_name(dest.stem + ".tmp.jpg")
    _unlink_quiet(tmp)
    cmd = [
        FFMPEG_BIN,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-ss",
        "0.4",
        "-i",
        str(src),
        "-frames:v",
        "1",
        "-q:v",
        "4",
        str(tmp),
    ]
    proc = subprocess.run(
        cmd,
        check=False,
        capture_output=True,
        timeout=60,
        env=_ffmpeg_env(),
    )
    if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size <= 0:
        # Fall back to the first frame if 0.4s is past the end of a very short clip.
        _unlink_quiet(tmp)
        cmd[cmd.index("-ss") : cmd.index("-ss") + 2] = ["-ss", "0"]
        proc = subprocess.run(cmd, check=False, capture_output=True, timeout=60, env=_ffmpeg_env())
    if proc.returncode != 0 or not tmp.is_file() or tmp.stat().st_size <= 0:
        _unlink_quiet(tmp)
        raise RuntimeError("poster_failed")
    tmp.replace(dest)


def _ffmpeg_env() -> dict[str, str]:
    env = os.environ.copy()
    env["OMP_NUM_THREADS"] = "1"
    return env


def _parse_byte_range(header: str | None, size: int) -> tuple[int, int] | None:
    if not header:
        return None
    match = RANGE_RE.match(header.strip())
    if not match:
        raise ValueError("invalid_range")
    start_s, end_s = match.groups()
    if start_s == "" and end_s == "":
        raise ValueError("invalid_range")
    if start_s == "":
        suffix = int(end_s)
        if suffix <= 0:
            raise ValueError("invalid_range")
        start = max(0, size - suffix)
        end = size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else size - 1
    if start >= size or start < 0 or end < start:
        raise ValueError("invalid_range")
    end = min(end, size - 1)
    return start, end


class Handler(BaseHTTPRequestHandler):
    server_version = "howdyboot-past-photos/3"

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

    def _send_file(
        self,
        path: Path,
        content_type: str,
        cache: str,
        head_only: bool = False,
    ) -> None:
        try:
            size = path.stat().st_size
        except OSError:
            self._send_json(404, {"error": "not_found"}, "no-store")
            return
        range_header = self.headers.get("Range")
        start, end = 0, size - 1
        status = 200
        if range_header:
            try:
                parsed = _parse_byte_range(range_header, size)
            except ValueError:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                return
            if parsed is not None:
                start, end = parsed
                status = 206
        length = end - start + 1
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", cache)
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head_only:
            return
        with path.open("rb") as fh:
            fh.seek(start)
            remaining = length
            while remaining > 0:
                chunk = fh.read(min(65536, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle_request(head_only=True)

    def do_GET(self) -> None:  # noqa: N802
        self._handle_request(head_only=False)

    def _handle_request(self, head_only: bool) -> None:
        started = time.time()
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query)
        if path in ("/health", "/api/past-photos/health"):
            if head_only:
                self._send_json(200, {"ok": True, "configured": CLIENT.configured()}, "no-store")
                return
            self._send_json(200, {"ok": True, "configured": CLIENT.configured()}, "no-store")
            return
        if path in ("/api/past-photos", "/api/past-videos"):
            try:
                photos = list_photos()
                videos = list_ready_videos()
            except Exception as exc:
                print(f"list_photos failed err={type(exc).__name__}", flush=True)
                self._send_json(502, {"photos": [], "videos": [], "error": "drive_unavailable"}, "no-store")
                return
            self._send_json(200, {"photos": photos, "videos": videos})
            return
        video_prefix = "/api/past-videos/"
        if path.startswith(video_prefix):
            self._serve_video(path[len(video_prefix) :], query, started, head_only)
            return
        prefix = "/api/past-photos/"
        if path.startswith(prefix):
            self._serve_photo(path[len(prefix) :], query, started, head_only)
            return
        self._send_json(404, {"error": "not_found"}, "no-store")

    def _serve_photo(self, file_id: str, query: dict, started: float, head_only: bool) -> None:
        file_id = urllib.parse.unquote(file_id)
        size = (query.get("size") or ["thumb"])[0].strip().lower()
        if size not in ("thumb", "large"):
            size = "thumb"
        if not FILE_ID_RE.match(file_id):
            self._send_json(404, {"error": "not_found"}, "no-store")
            return
        try:
            list_photos()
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
        sys.stderr.write(
            "%s - GET %s %s %db %dms\n"
            % (self.address_string(), f"/api/past-photos/{file_id}", size, len(data), elapsed_ms)
        )
        if head_only:
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", IMAGE_CACHE_CONTROL)
            self.end_headers()
            return
        self._send(200, data, "image/jpeg", IMAGE_CACHE_CONTROL)

    def _serve_video(self, file_id: str, query: dict, started: float, head_only: bool) -> None:
        file_id = urllib.parse.unquote(file_id)
        size = (query.get("size") or ["video"])[0].strip().lower()
        if size not in ("video", "poster"):
            size = "video"
        if not FILE_ID_RE.match(file_id):
            self._send_json(404, {"error": "not_found"}, "no-store")
            return
        try:
            list_photos()
        except Exception as exc:
            print(f"list_photos failed err={type(exc).__name__}", flush=True)
            self._send_json(502, {"error": "drive_unavailable"}, "no-store")
            return
        info = _cache["video_ids"].get(file_id)
        if not info:
            self._send_json(404, {"error": "not_found"}, "no-store")
            return
        mtime = info.get("modifiedTime") or ""
        path = video_poster_path(file_id, mtime) if size == "poster" else video_mp4_path(file_id, mtime)
        content_type = "image/jpeg" if size == "poster" else "video/mp4"
        if not path.is_file():
            self._send_json(404, {"error": "not_found"}, "no-store")
            return
        elapsed_ms = int((time.time() - started) * 1000)
        try:
            nbytes = path.stat().st_size
        except OSError:
            nbytes = 0
        sys.stderr.write(
            "%s - GET /api/past-videos/%s %s %db %dms\n"
            % (self.address_string(), file_id, size, nbytes, elapsed_ms)
        )
        self._send_file(path, content_type, VIDEO_CACHE_CONTROL, head_only=head_only)


def main() -> None:
    try:
        ensure_cache_dir()
    except OSError as exc:
        print(f"photo cache dir unavailable err={type(exc).__name__} — continuing without persist", flush=True)
    ensure_video_worker()
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    print(
        f"past-photos listening on {LISTEN_HOST}:{LISTEN_PORT} folder={FOLDER_ID} "
        f"configured={CLIENT.configured()} thumb={THUMB_MAX} large={LARGE_MAX} "
        f"drive_limit={MAX_CONCURRENT_DRIVE} video_height={VIDEO_HEIGHT} "
        f"max_video_bytes={MAX_VIDEO_BYTES}",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
