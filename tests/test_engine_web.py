"""Download engine against a local test web server: redirect chains, cookies,
landing pages, file names, ranges, broken connections, checksums, clear
errors, HLS / DASH and (when Edge/Chrome is installed) JavaScript pages."""

import base64
import gzip
import hashlib
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import browser_resolver
import link_resolver as lr
import stream_engine
from downloader import COMPLETED, ERROR, PAUSED, MultiConnectionDownloader

DATA = bytes((i * 131 + (i >> 9)) % 256 for i in range(3 * 1024 * 1024 + 517))
SMALL = b"hello from the real file\n" * 200
SEGMENTS = [bytes([65 + n]) * (40000 + n * 777) for n in range(6)]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    log = []
    drops = {}          # path -> how many more times to cut the connection
    token = [0]
    etag = ['"v1"']

    def log_message(self, *_args):
        pass

    # ------------------------------------------------------------ helpers
    def _cookies(self):
        out = {}
        for part in (self.headers.get("Cookie") or "").split(";"):
            if "=" in part:
                key, value = part.split("=", 1)
                out[key.strip()] = value.strip()
        return out

    def _send(self, code, body=b"", ctype="text/html; charset=utf-8", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _redirect(self, code, location, headers=None):
        self.send_response(code)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def _file(self, data, extra=None, ranges=True, etag=None, drop_after=None):
        extra = dict(extra or {})
        header = self.headers.get("Range", "")
        if ranges and header.startswith("bytes="):
            start_s, end_s = header[6:].split(",")[0].split("-")
            start = int(start_s or 0)
            end = min(int(end_s) if end_s else len(data) - 1, len(data) - 1)
            if_range = self.headers.get("If-Range")
            if if_range and etag and if_range != etag:
                start, end = 0, len(data) - 1
                code = 200
            else:
                code = 206
            if start >= len(data):
                self._send(416, b"", "application/octet-stream",
                           {"Content-Range": f"bytes */{len(data)}"})
                return
            body = data[start:end + 1]
            self.send_response(code)
            if code == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
        else:
            body = data
            self.send_response(200)
        self.send_header("Content-Type", extra.pop("Content-Type", "application/octet-stream"))
        if ranges:
            self.send_header("Accept-Ranges", "bytes")
        if etag:
            self.send_header("ETag", etag)
        self.send_header("Content-Length", str(len(body)))
        for key, value in extra.items():
            self.send_header(key, value)
        self.end_headers()
        if drop_after is not None:
            self.wfile.write(body[:drop_after])
            self.wfile.flush()
            self.close_connection = True
            try:
                self.connection.shutdown(2)
            except OSError:
                pass
            return
        self.wfile.write(body)

    # --------------------------------------------------------------- routes
    def do_GET(self):                            # noqa: C901 - a test router
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)
        self.__class__.log.append((path, dict(self.headers)))
        cookies = self._cookies()

        # redirect chain: 301 -> 302 (sets cookie) -> 307 (relative) -> 308 -> file
        if path == "/chain/start":
            return self._redirect(301, "/chain/two")
        if path == "/chain/two":
            return self._redirect(302, "three?x=1", {"Set-Cookie": "session=abc; Path=/"})
        if path == "/chain/three":
            return self._redirect(307, "/chain/four")
        if path == "/chain/four":
            return self._redirect(308, "/files/real.bin")
        if path == "/files/real.bin":
            if cookies.get("session") != "abc":
                return self._send(403, b"<html>no cookie</html>")
            return self._file(DATA, {"Content-Disposition": 'attachment; filename="real.bin"'},
                              etag=self.etag[0])
        if path == "/loop":
            return self._redirect(302, "/loop")
        if path == "/needs-user-cookie":
            if cookies.get("login") != "yes":
                return self._send(401, b"<html>login</html>")
            return self._redirect(302, query.get("to", ["/plain.bin"])[0])
        if path == "/plain.bin":
            return self._file(SMALL)
        if path == "/echo-cookie.bin":
            return self._file(SMALL, {"X-Got-Cookie": self.headers.get("Cookie", "")})

        # names
        if path == "/name/star":
            return self._file(SMALL, {"Content-Disposition":
                                      "attachment; filename=\"fallback.txt\"; "
                                      "filename*=UTF-8''%E0%A6%AC%E0%A6%87.pdf"})
        if path == "/name/latin1":
            return self._file(SMALL, {"Content-Disposition":
                                      "attachment; filename*=iso-8859-1'en'caf%E9.zip"})
        if path == "/name/percent":
            return self._file(SMALL, {"Content-Disposition":
                                      'attachment; filename="my%20report%202026.pdf"'})
        if path == "/name/query":
            return self._file(SMALL)
        if path == "/name/none":
            return self._file(SMALL, {"Content-Type": "application/zip"})

        # landing pages
        if path == "/page/meta":
            return self._send(200, b'<html><head><meta http-equiv="refresh" '
                                   b'content="0; url=/files/meta.zip"></head>'
                                   b'<body>Your download will start</body></html>')
        if path == "/files/meta.zip":
            if "/page/meta" not in (self.headers.get("Referer") or ""):
                return self._send(403, b"<html>hotlink</html>")
            return self._file(SMALL, {"Content-Type": "application/zip"})
        if path == "/page/js":
            return self._send(200, b"<html><script>setTimeout(function(){"
                                   b"window.location.href = '/files/js.exe';}, 1000);"
                                   b"</script><p>Download starts in 1 seconds</p></html>",
                              headers={"Set-Cookie": "wait=ok; Path=/"})
        if path == "/files/js.exe":
            if cookies.get("wait") != "ok":
                return self._send(403, b"<html>expired</html>")
            return self._file(SMALL, {"Content-Type": "application/x-msdownload"})
        if path == "/page/form":
            return self._send(200, b'<html><form id="download-form" action="/confirm" '
                                   b'method="get"><input type="hidden" name="id" value="42">'
                                   b'<input type="hidden" name="confirm" value="t">'
                                   b'<input type="submit" value="Download anyway"></form></html>')
        if path == "/confirm":
            if query.get("id") == ["42"] and query.get("confirm") == ["t"]:
                return self._file(SMALL, {"Content-Disposition":
                                          'attachment; filename="big file.iso"'})
            return self._send(400, b"bad")
        if path == "/page/anchor":
            return self._send(200, b'<html><a href="/premium">Premium download</a>'
                                   b'<a href="/broken.zip" class="btn">Mirror</a>'
                                   b'<a href="/files/anchor.7z" class="download-btn">'
                                   b'<span>Download</span> now</a></html>')
        if path == "/files/anchor.7z":
            return self._file(SMALL)
        if path == "/page/first-fails":
            return self._send(200, b'<html><a href="/gone.zip" download>Download</a>'
                                   b'<a href="/plain.bin" download>Download (server 2)</a>'
                                   b'</html>')
        if path == "/page/only-js":
            return self._send(200, b"<html><body>Preparing...<script>"
                                   b"setTimeout(function(){var p=['/files','/js-only.bin'];"
                                   b"location.assign(p.join(''));}, 300);</script></body></html>")
        if path == "/files/js-only.bin":
            return self._file(SMALL, {"Content-Disposition": 'attachment; filename="js-only.bin"'})

        # walls / errors
        if path == "/page/captcha":
            return self._send(200, b'<html><div class="g-recaptcha" data-sitekey="x"></div>'
                                   b'Please complete the captcha</html>')
        if path == "/page/cloudflare":
            return self._send(403, b"<html><title>Just a moment...</title>"
                                   b"<script src='/cdn-cgi/challenge-platform/x'></script></html>")
        if path == "/page/login":
            return self._send(200, b'<html><form method="post"><input type="password" '
                                   b'name="p"></form>Please log in</html>')
        if path == "/signed.bin":
            return self._send(403, b"<Error><Code>AccessDenied</Code></Error>",
                              "application/xml")
        if path == "/geo.bin":
            return self._send(451, b"<html>Not available in your country</html>")
        if path == "/missing.bin":
            return self._send(404, b"<html>404</html>")
        if path == "/just-a-page":
            return self._send(200, b"<html><title>Welcome</title><p>Hello</p></html>")

        # transfer behaviour
        if path == "/drop-norange.bin":
            left = self.drops.get(path, 0)
            if left:
                self.drops[path] = left - 1
                return self._file(DATA, ranges=False, drop_after=300000)
            return self._file(DATA, ranges=False)
        if path == "/drop-range.bin":           # big: parallel connections
            left = self.drops.get(path, 0)
            if left and self.headers.get("Range", "bytes=0-0") != "bytes=0-0":
                self.drops[path] = left - 1
                return self._file(DATA, ranges=True, etag='"d"', drop_after=1200000)
            return self._file(DATA, ranges=True, etag='"d"')
        if path == "/drop-single.bin":          # under 1 MB: one connection
            left = self.drops.get(path, 0)
            if left and not self.headers.get("Range"):
                self.drops[path] = left - 1
                return self._file(DATA[:900000], ranges=True, etag='"s"', drop_after=600000)
            return self._file(DATA[:900000], ranges=True, etag='"s"')
        if path == "/chunked.bin":
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for start in range(0, len(SMALL), 1000):
                piece = SMALL[start:start + 1000]
                self.wfile.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            return None
        if path == "/gzip.txt":
            body = gzip.compress(SMALL)
            return self._send(200, body, "text/plain",
                              {"Content-Encoding": "gzip", "Accept-Ranges": "bytes"})
        if path == "/digest-good.bin":
            digest = base64.b64encode(hashlib.sha256(DATA).digest()).decode()
            return self._file(DATA, {"Digest": f"SHA-256={digest}"})
        if path == "/digest-bad.bin":
            digest = base64.b64encode(hashlib.sha256(b"other").digest()).decode()
            return self._file(DATA, {"Digest": f"SHA-256={digest}"})
        if path == "/etag.bin":
            return self._file(DATA, etag=self.etag[0])

        # expiring CDN token: every visit of /cdn/get hands out a new token that
        # works for 3 requests only
        if path == "/cdn/get":
            self.token[0] += 1
            return self._redirect(302, f"/cdn/file.bin?token={self.token[0]}&uses=0")
        if path == "/cdn/file.bin":
            token = query.get("token", ["0"])[0]
            used = self.__class__.drops.get("token" + token, 0)
            if used >= 3:
                return self._send(403, b"<html>token expired</html>")
            self.__class__.drops["token" + token] = used + 1
            return self._file(DATA, etag='"cdn"')

        # HLS
        if path == "/hls/master.m3u8":
            return self._send(200, b"#EXTM3U\n"
                                   b"#EXT-X-STREAM-INF:BANDWIDTH=200000,RESOLUTION=320x180\nlow.m3u8\n"
                                   b"#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=1280x720\nhigh/index.m3u8\n",
                              "application/vnd.apple.mpegurl")
        if path == "/hls/high/index.m3u8":
            lines = ["#EXTM3U", "#EXT-X-TARGETDURATION:4", "#EXT-X-MEDIA-SEQUENCE:0"]
            for n in range(len(SEGMENTS)):
                lines += ["#EXTINF:4.0,", f"seg{n}.ts"]
            lines.append("#EXT-X-ENDLIST")
            return self._send(200, "\n".join(lines).encode(), "application/vnd.apple.mpegurl")
        if path.startswith("/hls/high/seg"):
            n = int(path.rsplit("seg", 1)[1].split(".")[0])
            if self.drops.get("seg", 0) and n == 2:
                self.drops["seg"] -= 1
                return self._send(503, b"busy")
            return self._file(SEGMENTS[n], {"Content-Type": "video/mp2t"}, ranges=False)
        if path == "/hls/live.m3u8":
            return self._send(200, b"#EXTM3U\n#EXTINF:4,\na.ts\n", "application/vnd.apple.mpegurl")
        if path == "/hls/drm.m3u8":
            return self._send(200, b'#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://x",'
                                   b'KEYFORMAT="com.apple.streamingkeydelivery"\n#EXTINF:4,\na.ts\n'
                                   b"#EXT-X-ENDLIST\n", "application/vnd.apple.mpegurl")
        if path.startswith("/hlsgen/"):
            folder = self.server.hls_folder
            name = path.split("/hlsgen/", 1)[1]
            full = os.path.join(folder, name)
            if not os.path.isfile(full):
                return self._send(404, b"no")
            with open(full, "rb") as handle:
                return self._file(handle.read(), ranges=False)

        # DASH
        if path == "/dash/manifest.mpd":
            mpd = ('<?xml version="1.0"?><MPD xmlns="urn:mpeg:dash:schema:mpd:2011" '
                   'type="static" mediaPresentationDuration="PT24S"><Period>'
                   '<AdaptationSet mimeType="video/mp4">'
                   '<SegmentTemplate initialization="init-$RepresentationID$.mp4" '
                   'media="chunk-$RepresentationID$-$Number%03d$.m4s" startNumber="1" '
                   'duration="4" timescale="1"/>'
                   '<Representation id="lo" bandwidth="1000" height="240"/>'
                   '<Representation id="hi" bandwidth="9000" height="720"/>'
                   '</AdaptationSet></Period></MPD>')
            return self._send(200, mpd.encode(), "application/dash+xml")
        if path.startswith("/dash/init-hi.mp4"):
            return self._file(b"INIT", ranges=False)
        if path.startswith("/dash/chunk-hi-"):
            n = int(path.rsplit("-", 1)[1].split(".")[0])
            return self._file(SEGMENTS[n - 1], ranges=False)
        if path == "/dash/drm.mpd":
            mpd = ('<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static"><Period>'
                   '<AdaptationSet mimeType="video/mp4"><ContentProtection '
                   'schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"/>'
                   '<Representation id="a" bandwidth="1"/></AdaptationSet></Period></MPD>')
            return self._send(200, mpd.encode(), "application/dash+xml")
        return self._send(404, b"not found")


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        pass                                     # cut connections are part of the tests


class EngineWebTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = QuietServer(("127.0.0.1", 0), Handler)
        cls.server.daemon_threads = True
        cls.server.hls_folder = ""
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"
        # the same server under another host name, to check cookies don't leak
        cls.other = f"http://localhost:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        Handler.log = []
        Handler.drops = {}
        self.folder = tempfile.mkdtemp(prefix="bd-engine-test-")

    def tearDown(self):
        shutil.rmtree(self.folder, ignore_errors=True)

    def download(self, url, name="out.bin", connections=4, headers=None, **kw):
        path = os.path.join(self.folder, name)
        engine = MultiConnectionDownloader(url, path, connections=connections,
                                           headers=headers, **kw)
        status, error = engine.run(threading.Event(), threading.Event())
        return status, error, path, engine

    def read(self, path):
        with open(path, "rb") as handle:
            return handle.read()

    # ------------------------------------------------------------ redirects
    def test_redirect_chain_keeps_cookies_and_uses_ranges(self):
        status, error, path, engine = self.download(self.base + "/chain/start")
        self.assertEqual(status, COMPLETED, error)
        self.assertEqual(self.read(path), DATA)
        self.assertTrue(engine.url.endswith("/files/real.bin"))
        self.assertEqual(engine.resolved.filename, "real.bin")
        ranged = [h for p, h in Handler.log if p == "/files/real.bin" and "Range" in h]
        self.assertGreaterEqual(len(ranged), 3, "parallel ranges on the final URL")
        # the connections went straight to the final URL, not through the chain again
        starts = [p for p, _h in Handler.log if p == "/chain/start"]
        self.assertEqual(len(starts), 1)

    def test_redirect_loop_is_a_clear_error(self):
        status, error, _path, engine = self.download(self.base + "/loop")
        self.assertEqual(status, ERROR)
        self.assertIn("loop", error.lower())
        self.assertEqual(engine.error_kind, lr.PAGE)

    def test_user_cookies_follow_the_link_but_never_leak_to_another_host(self):
        url = self.base + "/needs-user-cookie?to=" + self.other + "/echo-cookie.bin"
        result, session = lr.resolve(url, {"Cookie": "login=yes"})
        self.assertEqual(result.headers.get("X-Got-Cookie"), "")
        self.assertEqual(result.url, self.other + "/echo-cookie.bin")
        session.close()
        same = self.base + "/needs-user-cookie?to=/echo-cookie.bin"
        result, session = lr.resolve(same, {"Cookie": "login=yes"})
        self.assertIn("login=yes", result.headers.get("X-Got-Cookie"))
        session.close()

    # ---------------------------------------------------------------- names
    def test_file_names(self):
        cases = {
            "/name/star": "বই.pdf",
            "/name/latin1": "café.zip",
            "/name/percent": "my report 2026.pdf",
            "/name/query?filename=Setup%20v2.exe&x=1": "Setup v2.exe",
            "/name/query?response-content-disposition=attachment%3B%20filename%3D%22s3.tar.gz%22":
                "s3.tar.gz",
        }
        for route, expected in cases.items():
            result, session = lr.resolve(self.base + route)
            session.close()
            self.assertEqual(result.filename, expected, route)
        self.assertEqual(lr.disposition_filename('attachment; filename="a\\"b.txt"'), 'a"b.txt')
        self.assertEqual(lr.disposition_filename("attachment; filename=my file.zip"), "my file.zip")
        self.assertEqual(lr.disposition_filename(
            'attachment; filename="=?UTF-8?B?w6l0w6kucGRm?="'), "été.pdf")
        info = lr.probe(self.base + "/name/none")
        self.assertEqual(info["ctype"], "application/zip")
        self.assertEqual(info["size"], len(SMALL))

    # -------------------------------------------------------- landing pages
    def test_meta_refresh_page_with_referer(self):
        status, error, path, engine = self.download(self.base + "/page/meta", "m.zip")
        self.assertEqual(status, COMPLETED, error)
        self.assertEqual(self.read(path), SMALL)
        self.assertTrue(engine.resolved.via_page)

    def test_script_redirect_wait_page_keeps_page_cookie(self):
        started = time.time()
        status, error, path, _engine = self.download(self.base + "/page/js", "j.exe")
        self.assertEqual(status, COMPLETED, error)
        self.assertEqual(self.read(path), SMALL)
        self.assertGreaterEqual(time.time() - started, 1.0, "honours 'starts in 1 seconds'")

    def test_get_confirmation_form(self):
        result, session = lr.resolve(self.base + "/page/form")
        session.close()
        self.assertEqual(result.filename, "big file.iso")

    def test_download_anchor_not_premium_or_mirror(self):
        result, session = lr.resolve(self.base + "/page/anchor")
        session.close()
        self.assertTrue(result.url.endswith("/files/anchor.7z"), result.url)

    def test_first_link_broken_uses_next(self):
        result, session = lr.resolve(self.base + "/page/first-fails")
        session.close()
        self.assertTrue(result.url.endswith("/plain.bin"), result.url)

    # ------------------------------------------------------------- failures
    def assert_kind(self, route, kind, **kw):
        with self.assertRaises(lr.LinkError) as ctx:
            lr.resolve(self.base + route, **kw)
        self.assertEqual(ctx.exception.kind, kind, ctx.exception.message)
        self.assertTrue(ctx.exception.message)
        return ctx.exception

    def test_clear_errors(self):
        self.assert_kind("/page/captcha", lr.CAPTCHA)
        self.assert_kind("/page/cloudflare", lr.CAPTCHA)
        self.assert_kind("/page/login", lr.LOGIN)
        self.assert_kind("/needs-user-cookie", lr.LOGIN)
        self.assert_kind("/signed.bin?X-Amz-Expires=60&X-Amz-Signature=ab", lr.EXPIRED)
        self.assert_kind("/geo.bin", lr.GEO)
        self.assert_kind("/missing.bin", lr.NOT_FOUND)
        error = self.assert_kind("/just-a-page", lr.PAGE)
        self.assertIn("Welcome", error.message)
        status, message, _p, _e = self.download(self.base + "/geo.bin")
        self.assertEqual(status, ERROR)
        self.assertIn("country", message)

    # ------------------------------------------------------------- transfer
    def test_broken_connection_without_ranges_restarts(self):
        Handler.drops["/drop-norange.bin"] = 2
        status, error, path, _e = self.download(self.base + "/drop-norange.bin")
        self.assertEqual(status, COMPLETED, error)
        self.assertEqual(self.read(path), DATA)

    def test_broken_connection_with_ranges_resumes(self):
        Handler.drops["/drop-range.bin"] = 1
        status, error, path, _e = self.download(self.base + "/drop-range.bin", connections=1)
        self.assertEqual(status, COMPLETED, error)
        self.assertEqual(self.read(path), DATA)
        starts = [int(h["Range"][6:].split("-")[0]) for p, h in Handler.log
                  if p == "/drop-range.bin" and h.get("Range", "bytes=0-0") != "bytes=0-0"]
        self.assertGreater(max(starts), 0, "continued after the cut, not from 0")

    def test_single_connection_drop_resumes_with_range(self):
        Handler.drops["/drop-single.bin"] = 1
        status, error, path, _e = self.download(self.base + "/drop-single.bin")
        self.assertEqual(status, COMPLETED, error)
        self.assertEqual(self.read(path), DATA[:900000])
        resumed = [h["Range"] for p, h in Handler.log
                   if p == "/drop-single.bin" and h.get("Range", "").startswith("bytes=5")]
        self.assertTrue(resumed, "continued from where the connection broke")

    def test_chunked_response_without_length(self):
        status, error, path, _e = self.download(self.base + "/chunked.bin")
        self.assertEqual(status, COMPLETED, error)
        self.assertEqual(self.read(path), SMALL)

    def test_gzip_response_is_saved_decoded(self):
        status, error, path, engine = self.download(self.base + "/gzip.txt", "g.txt")
        self.assertEqual(status, COMPLETED, error)
        self.assertEqual(self.read(path), SMALL)
        self.assertFalse(engine.ranges_ok)

    def test_checksum_good_and_bad(self):
        status, error, path, _e = self.download(self.base + "/digest-good.bin", "good.bin")
        self.assertEqual(status, COMPLETED, error)
        self.assertEqual(self.read(path), DATA)
        status, error, path, _e = self.download(self.base + "/digest-bad.bin", "bad.bin")
        self.assertEqual(status, ERROR)
        self.assertIn("checksum", error)
        self.assertFalse(os.path.exists(path))

    def test_pause_and_resume_after_restart(self):
        path = os.path.join(self.folder, "resume.bin")
        pause = threading.Event()
        from downloader import RateLimiter
        engine = MultiConnectionDownloader(self.base + "/etag.bin", path, connections=4,
                                           rate_limiter=RateLimiter(1500000))
        engine.on_progress = lambda done, total, speed: pause.set() if done > 600000 else None
        status, _error = engine.run(threading.Event(), pause)
        self.assertEqual(status, PAUSED)
        self.assertTrue(os.path.exists(path + ".vibe.json"))
        done_before = engine.downloaded
        Handler.log = []
        again = MultiConnectionDownloader(self.base + "/etag.bin", path, connections=4)
        status, error = again.run(threading.Event(), threading.Event())
        self.assertEqual(status, COMPLETED, error)
        self.assertEqual(self.read(path), DATA)
        fetched = 0
        for p, headers in Handler.log:
            spec = headers.get("Range", "")
            if p == "/etag.bin" and spec.startswith("bytes=") and spec != "bytes=0-0":
                start, end = spec[6:].split("-")
                fetched += int(end) - int(start) + 1
        self.assertLess(fetched, len(DATA) - done_before + 4096, "did not start over")

    def test_changed_file_is_not_mixed_into_old_part(self):
        path = os.path.join(self.folder, "changed.bin")
        pause = threading.Event()
        from downloader import RateLimiter
        engine = MultiConnectionDownloader(self.base + "/etag.bin", path, connections=4,
                                           rate_limiter=RateLimiter(1500000))
        engine.on_progress = lambda done, total, speed: pause.set() if done > 600000 else None
        self.assertEqual(engine.run(threading.Event(), pause)[0], PAUSED)
        Handler.etag[0] = '"v2"'
        try:
            again = MultiConnectionDownloader(self.base + "/etag.bin", path, connections=4)
            status, error = again.run(threading.Event(), threading.Event())
        finally:
            Handler.etag[0] = '"v1"'
        self.assertEqual(status, COMPLETED, error)
        self.assertEqual(self.read(path), DATA)

    def test_expired_cdn_token_is_refreshed(self):
        status, error, path, engine = self.download(self.base + "/cdn/get", connections=4)
        self.assertEqual(status, COMPLETED, error)
        self.assertEqual(self.read(path), DATA)
        self.assertGreaterEqual(engine._refreshes, 1)          # noqa: SLF001

    def test_speed_limit(self):
        from downloader import RateLimiter
        started = time.time()
        status, error, _path, _e = self.download(self.base + "/plain.bin", connections=1,
                                                 rate_limiter=RateLimiter(4000))
        self.assertEqual(status, COMPLETED, error)
        self.assertGreaterEqual(time.time() - started, 0.9)

    # ------------------------------------------------------------ HLS / DASH
    def stream(self, route, name="video.mp4", ffmpeg=None, quality="best"):
        path = os.path.join(self.folder, name)
        runner = stream_engine.StreamDownloader(self.base + route, path, connections=3,
                                                ffmpeg=ffmpeg, quality=quality)
        status, error = runner.run(threading.Event(), threading.Event())
        return status, error, runner

    def test_hls_master_best_quality_joined_without_ffmpeg(self):
        Handler.drops["seg"] = 1                  # one piece fails once, then works
        status, error, runner = self.stream("/hls/master.m3u8")
        self.assertEqual(status, COMPLETED, error)
        self.assertTrue(runner.final_path.endswith(".ts"))
        self.assertEqual(self.read(runner.final_path), b"".join(SEGMENTS))
        self.assertFalse(os.path.exists(runner.work))

    def test_hls_live_and_drm_are_reported(self):
        status, error, _r = self.stream("/hls/live.m3u8")
        self.assertEqual(status, ERROR)
        self.assertIn("live", error.lower())
        status, error, _r = self.stream("/hls/drm.m3u8")
        self.assertEqual(status, ERROR)
        self.assertIn("DRM", error)

    def test_dash_segment_template(self):
        status, error, runner = self.stream("/dash/manifest.mpd", "dash.mp4")
        self.assertEqual(status, COMPLETED, error)
        self.assertEqual(self.read(runner.final_path), b"INIT" + b"".join(SEGMENTS))
        status, error, _r = self.stream("/dash/drm.mpd", "drm.mp4")
        self.assertEqual(status, ERROR)
        self.assertIn("DRM", error)

    def test_hls_aes128_with_ffmpeg(self):
        ffmpeg = shutil.which("ffmpeg") or os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "ffmpeg.exe")
        if not os.path.isfile(ffmpeg):
            self.skipTest("FFmpeg not available")
        folder = tempfile.mkdtemp(prefix="bd-hls-gen-")
        try:
            key = os.path.join(folder, "enc.key")
            with open(key, "wb") as handle:
                handle.write(bytes(range(16)))
            info = os.path.join(folder, "key.info")
            with open(info, "w", encoding="utf-8") as handle:
                handle.write(f"enc.key\n{key}\n")
            subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                            "-f", "lavfi", "-i", "testsrc=duration=6:size=160x120:rate=10",
                            "-f", "lavfi", "-i", "sine=duration=6",
                            "-c:v", "libx264", "-c:a", "aac", "-shortest",
                            "-hls_time", "2", "-hls_playlist_type", "vod",
                            "-hls_key_info_file", info,
                            "-hls_segment_filename", os.path.join(folder, "s%02d.ts"),
                            os.path.join(folder, "enc.m3u8")],
                           check=True, capture_output=True, timeout=120)
            self.server.hls_folder = folder
            status, error, runner = self.stream("/hlsgen/enc.m3u8", "enc.mp4", ffmpeg=ffmpeg)
            self.assertEqual(status, COMPLETED, error)
            probe = subprocess.run([ffmpeg, "-hide_banner", "-i", runner.final_path],
                                   capture_output=True, text=True, timeout=60)
            self.assertIn("Video: h264", probe.stderr)
            self.assertIn("Audio: aac", probe.stderr)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    # --------------------------------------------------------------- browser
    def test_javascript_only_page_through_installed_browser(self):
        if not browser_resolver.find_browser():
            self.skipTest("No Edge/Chrome installed")
        # the link is built by script, so plain reading of the page finds nothing
        with self.assertRaises(lr.LinkError):
            lr.resolve(self.base + "/page/only-js")
        result, session = lr.resolve(self.base + "/page/only-js", allow_browser=True,
                                     browser_timeout=40)
        session.close()
        self.assertTrue(result.via_browser)
        self.assertTrue(result.url.endswith("/files/js-only.bin"), result.url)
        self.assertEqual(result.filename, "js-only.bin")


class ResolverUnitTests(unittest.TestCase):
    def test_wait_seconds(self):
        self.assertEqual(lr.wait_seconds("Your download will start in 5 seconds"), 5)
        self.assertEqual(lr.wait_seconds("var countdown = 10;"), 10)
        self.assertEqual(lr.wait_seconds("<p>Hello</p>"), 0)

    def test_published_digest(self):
        value = base64.b64encode(hashlib.md5(b"x").digest()).decode()
        self.assertEqual(lr.published_digest({"x-goog-hash": f"crc32c=AAAA,md5={value}"}),
                         ("md5", hashlib.md5(b"x").hexdigest()))
        self.assertIsNone(lr.published_digest({"Content-MD5": value}, status=206))

    def test_pick_variant(self):
        variants = [{"url": "a", "bandwidth": 1, "height": 360, "audio": ""},
                    {"url": "b", "bandwidth": 5, "height": 1080, "audio": ""},
                    {"url": "c", "bandwidth": 3, "height": 720, "audio": ""}]
        self.assertEqual(stream_engine.pick_variant(variants)["url"], "b")
        self.assertEqual(stream_engine.pick_variant(variants, "720")["url"], "c")


if __name__ == "__main__":
    unittest.main()
