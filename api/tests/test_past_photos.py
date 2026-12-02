#!/usr/bin/env python3
"""Unit tests for the Howdy Boot past-photos sidecar."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from PIL import Image, ImageChops

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import past_photos as pp  # noqa: E402


def make_jpeg(width: int, height: int, color=(200, 80, 120), exif=None) -> bytes:
    im = Image.new("RGB", (width, height), color)
    # Unique corner so we can detect orientation.
    im.putpixel((0, 0), (0, 255, 0))
    im.putpixel((width - 1, 0), (0, 0, 255))
    buf = io.BytesIO()
    kwargs = {"format": "JPEG", "quality": 90}
    if exif is not None:
        kwargs["exif"] = exif
    im.save(buf, **kwargs)
    return buf.getvalue()


class ResizeTests(unittest.TestCase):
    def test_downscales_long_edge_and_writes_plain_jpeg(self):
        src = make_jpeg(2000, 1000)
        out = pp.resize_image(src, max_edge=720)
        im = Image.open(io.BytesIO(out))
        self.assertEqual(im.format, "JPEG")
        self.assertNotEqual(im.format, "MPO")
        self.assertEqual(im.size, (720, 360))
        self.assertLess(len(out), len(src))

    def test_does_not_upscale_small_images(self):
        src = make_jpeg(400, 300)
        out = pp.resize_image(src, max_edge=720)
        im = Image.open(io.BytesIO(out))
        self.assertEqual(im.size, (400, 300))

    def test_applies_exif_orientation(self):
        # Orientation 6 = rotate 90 CW, so 80x40 becomes 40x80.
        exif = Image.Exif()
        exif[274] = 6
        src = make_jpeg(80, 40, exif=exif)
        out = pp.resize_image(src, max_edge=720)
        im = Image.open(io.BytesIO(out))
        # Transpose is applied: 80x40 with orientation 6 becomes 40x80.
        self.assertEqual(im.size, (40, 80))

    def test_output_is_single_frame_jpeg(self):
        src = make_jpeg(120, 80)
        out = pp.resize_image(src, max_edge=120)
        im = Image.open(io.BytesIO(out))
        self.assertEqual(im.format, "JPEG")
        # No extra MPO frames.
        self.assertFalse(getattr(im, "n_frames", 1) > 1)


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev = pp.PHOTO_CACHE_DIR
        pp.PHOTO_CACHE_DIR = Path(self.tmp.name)

    def tearDown(self):
        pp.PHOTO_CACHE_DIR = self.prev
        self.tmp.cleanup()

    def test_cache_key_includes_id_mtime_and_size(self):
        a = pp.cache_path("abc1234567", "2026-12-02T14:18:28.623Z", "thumb")
        b = pp.cache_path("abc1234567", "2026-12-02T15:00:00.000Z", "thumb")
        c = pp.cache_path("abc1234567", "2026-12-02T14:18:28.623Z", "large")
        d = pp.cache_path("otherid5678", "2026-12-02T14:18:28.623Z", "thumb")
        names = {a.name, b.name, c.name, d.name}
        self.assertEqual(len(names), 4)
        self.assertTrue(a.name.endswith("_thumb.jpg"))

    def test_fetcher_called_once_on_repeat(self):
        calls = []

        def fetcher(file_id):
            calls.append(file_id)
            return make_jpeg(900, 600), "image/jpeg"

        first = pp.get_resized_image("idABCDEFGHIJ", "thumb", "2026-01-01T00:00:00Z", fetcher=fetcher)
        second = pp.get_resized_image("idABCDEFGHIJ", "thumb", "2026-01-01T00:00:00Z", fetcher=fetcher)
        self.assertEqual(first, second)
        self.assertEqual(calls, ["idABCDEFGHIJ"])
        # A different mtime is a new object and must refetch.
        pp.get_resized_image("idABCDEFGHIJ", "thumb", "2026-02-01T00:00:00Z", fetcher=fetcher)
        self.assertEqual(len(calls), 2)


class HandlerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_dir = pp.PHOTO_CACHE_DIR
        pp.PHOTO_CACHE_DIR = Path(self.tmp.name)
        self.prev_configured = pp.CLIENT.configured
        pp.CLIENT.configured = lambda: True  # type: ignore
        jpeg = make_jpeg(800, 600)
        self.blob = jpeg
        info = {
            "id": " testhandle01"  # placeholder
        }
        self.fid = "testhandle01ab"
        photo = {
            "id": self.fid,
            "name": "IMG_5713.HEIC",
            "mimeType": "image/jpeg",
            "modifiedTime": "2026-12-02T14:00:00Z",
            "url": f"/api/past-photos/{self.fid}?size=thumb",
            "thumbUrl": f"/api/past-photos/{self.fid}?size=thumb",
            "largeUrl": f"/api/past-photos/{self.fid}?size=large",
        }
        with pp._cache["lock"]:
            pp._cache["photos"] = [photo]
            pp._cache["videos"] = []
            pp._cache["ids"] = {self.fid: photo}
            pp._cache["video_ids"] = {}
            pp._cache["expires"] = time.time() + 60

        def fetcher(file_id):
            if file_id != self.fid:
                raise AssertionError("unexpected id")
            return self.blob, "image/jpeg"

        self.prev_get = pp.CLIENT.get_media
        pp.CLIENT.get_media = fetcher  # type: ignore
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), pp.Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        pp.CLIENT.get_media = self.prev_get
        pp.CLIENT.configured = self.prev_configured
        pp.PHOTO_CACHE_DIR = self.prev_dir
        with pp._cache["lock"]:
            pp._cache["photos"] = []
            pp._cache["videos"] = []
            pp._cache["ids"] = {}
            pp._cache["video_ids"] = {}
            pp._cache["expires"] = 0
        self.tmp.cleanup()

    def _get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=10) as resp:
            return resp.status, resp.read(), dict(resp.headers)

    def test_list_includes_thumb_and_large_urls(self):
        status, body, _ = self._get("/api/past-photos")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(len(data["photos"]), 1)
        self.assertEqual(data.get("videos"), [])
        photo = data["photos"][0]
        self.assertTrue(photo["thumbUrl"].endswith("?size=thumb"))
        self.assertTrue(photo["largeUrl"].endswith("?size=large"))

    def test_thumb_is_jpeg_with_long_cache(self):
        status, body, headers = self._get(f"/api/past-photos/{self.fid}?size=thumb")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Content-Type"), "image/jpeg")
        cc = headers.get("Cache-Control") or ""
        self.assertIn("max-age=604800", cc)
        im = Image.open(io.BytesIO(body))
        self.assertEqual(im.format, "JPEG")
        self.assertLessEqual(max(im.size), pp.THUMB_MAX)

    def test_large_is_within_cap(self):
        status, body, _ = self._get(f"/api/past-photos/{self.fid}?size=large")
        self.assertEqual(status, 200)
        im = Image.open(io.BytesIO(body))
        self.assertLessEqual(max(im.size), pp.LARGE_MAX)

    def test_unknown_id_is_404(self):
        try:
            urllib.request.urlopen(self.base + "/api/past-photos/doesnotexist999", timeout=10)
            self.fail("expected HTTPError")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 404)

    def test_health(self):
        status, body, headers = self._get("/health")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertTrue(data["ok"])
        self.assertEqual(headers.get("Cache-Control"), "no-store")



def make_hevc_mov(path: Path, seconds: float = 1.0) -> None:
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"testsrc=duration={seconds}:size=640x360:rate=15",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
        "-c:v", "libx265", "-crf", "32", "-tag:v", "hvc1", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "64k", "-shortest",
        str(path),
    ]
    proc = __import__("subprocess").run(cmd, check=False, capture_output=True)
    if proc.returncode != 0 or not path.is_file():
        raise unittest.SkipTest("ffmpeg/libx265 not available to generate a test MOV")


class VideoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev = pp.PHOTO_CACHE_DIR
        pp.PHOTO_CACHE_DIR = Path(self.tmp.name)
        self.prev_max = pp.MAX_VIDEO_BYTES
        self.fid = "testvideo01ab"
        self.mtime = "2026-12-02T18:00:00Z"

    def tearDown(self):
        pp.PHOTO_CACHE_DIR = self.prev
        pp.MAX_VIDEO_BYTES = self.prev_max
        self.tmp.cleanup()

    def test_not_listed_until_artifacts_exist(self):
        video = {"id": self.fid, "name": "clip.MOV", "mimeType": "video/quicktime", "modifiedTime": self.mtime, "size": 12}
        self.assertFalse(pp.video_artifacts_ready(video))

    def test_too_large_is_rejected(self):
        pp.MAX_VIDEO_BYTES = 1000
        video = {"id": self.fid, "name": "huge.mov", "mimeType": "video/quicktime", "modifiedTime": self.mtime, "size": 5000}
        with self.assertRaises(pp.VideoTooLarge):
            pp.transcode_video(video, downloader=lambda *a, **k: (_ for _ in ()).throw(pp.VideoTooLarge(5000)))

    def test_transcode_hevc_to_h264_mp4_and_poster(self):
        src = Path(self.tmp.name) / "in.mov"
        try:
            make_hevc_mov(src, 1.0)
        except unittest.SkipTest:
            raise
        def downloader(file_id, dest, max_bytes):
            dest.write_bytes(src.read_bytes())
            return dest.stat().st_size
        video = {"id": self.fid, "name": "clip.MOV", "mimeType": "video/quicktime", "modifiedTime": self.mtime, "size": src.stat().st_size}
        mp4, poster = pp.transcode_video(video, downloader=downloader)
        self.assertTrue(mp4.is_file())
        self.assertTrue(poster.is_file())
        self.assertGreater(mp4.stat().st_size, 0)
        im = Image.open(poster)
        self.assertEqual(im.format, "JPEG")
        probe = __import__("subprocess").run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name,height", "-of", "csv=p=0", str(mp4)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertIn("h264", probe.stdout)
        height = int(probe.stdout.strip().split(",")[-1])
        self.assertLessEqual(height, 720)
        # Cache hit should not call the downloader again
        calls = []
        def boom(file_id, dest, max_bytes):
            calls.append(file_id)
            raise AssertionError("should use cache")
        again, poster2 = pp.transcode_video(video, downloader=boom)
        self.assertEqual(again, mp4)
        self.assertEqual(calls, [])


class VideoHandlerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.prev_dir = pp.PHOTO_CACHE_DIR
        pp.PHOTO_CACHE_DIR = Path(self.tmp.name)
        self.prev_configured = pp.CLIENT.configured
        pp.CLIENT.configured = lambda: True  # type: ignore
        self.fid = "testvideo01ab"
        self.mtime = "2026-12-02T18:00:00Z"
        src = Path(self.tmp.name) / "in.mov"
        make_hevc_mov(src, 1.0)
        def downloader(file_id, dest, max_bytes):
            dest.write_bytes(src.read_bytes())
            return dest.stat().st_size
        video = {"id": self.fid, "name": "clip.MOV", "mimeType": "video/quicktime", "modifiedTime": self.mtime, "size": src.stat().st_size}
        pp.transcode_video(video, downloader=downloader)
        item = pp._decorate_video(video)
        with pp._cache["lock"]:
            pp._cache["photos"] = []
            pp._cache["videos"] = [item]
            pp._cache["ids"] = {}
            pp._cache["video_ids"] = {self.fid: item}
            pp._cache["expires"] = time.time() + 60
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), pp.Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        pp.CLIENT.configured = self.prev_configured
        pp.PHOTO_CACHE_DIR = self.prev_dir
        with pp._cache["lock"]:
            pp._cache["photos"] = []
            pp._cache["videos"] = []
            pp._cache["ids"] = {}
            pp._cache["video_ids"] = {}
            pp._cache["expires"] = 0
        self.tmp.cleanup()

    def test_list_includes_ready_video_urls(self):
        with urllib.request.urlopen(self.base + "/api/past-photos", timeout=10) as resp:
            data = json.loads(resp.read())
        self.assertEqual(len(data["videos"]), 1)
        video = data["videos"][0]
        self.assertTrue(video["url"].endswith("/api/past-videos/" + self.fid))
        self.assertTrue(video["posterUrl"].endswith("?size=poster"))

    def test_unready_video_is_omitted(self):
        with pp._cache["lock"]:
            pp._cache["videos"] = []
            pp._cache["video_ids"] = {}
        with urllib.request.urlopen(self.base + "/api/past-photos", timeout=10) as resp:
            data = json.loads(resp.read())
        self.assertEqual(data["videos"], [])

    def test_mp4_has_range_support_and_long_cache(self):
        req = urllib.request.Request(self.base + f"/api/past-videos/{self.fid}", headers={"Range": "bytes=0-1023"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = resp.read()
            headers = dict(resp.headers)
            status = resp.status
        self.assertEqual(status, 206)
        self.assertEqual(len(body), 1024)
        self.assertEqual(headers.get("Content-Type"), "video/mp4")
        self.assertTrue((headers.get("Content-Range") or "").startswith("bytes 0-1023/"))
        self.assertEqual(headers.get("Accept-Ranges"), "bytes")
        self.assertIn("max-age=604800", headers.get("Cache-Control") or "")

    def test_poster_is_jpeg(self):
        with urllib.request.urlopen(self.base + f"/api/past-videos/{self.fid}?size=poster", timeout=10) as resp:
            body = resp.read()
            headers = dict(resp.headers)
        self.assertEqual(headers.get("Content-Type"), "image/jpeg")
        im = Image.open(io.BytesIO(body))
        self.assertEqual(im.format, "JPEG")


if __name__ == "__main__":
    unittest.main()
