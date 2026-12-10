"""
BD Downloader - resolve download pages that only work with JavaScript.

Uses a browser that is ALREADY installed (Microsoft Edge or Google Chrome),
started hidden (--headless) with a throw-away profile, and talks to it over
the Chrome DevTools Protocol. Nothing is bundled or installed.

The page is opened like a normal visit (with the user's cookies for that site
and the same Referer). We watch for the moment the page starts a download -
or navigates to a file - cancel the browser's own download and hand the real
link (plus the cookies the page set) back to the download engine.

Captcha / robot-check pages are reported to the user, never solved.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import socket
import ssl
import struct
import subprocess
import tempfile
import time
from urllib.parse import urlparse

import requests

import link_resolver as lr

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
DOC_TYPES = ("text/html", "application/xhtml+xml", "text/plain", "application/json",
             "text/javascript", "application/javascript", "text/css")


def find_browser():
    """Path of an installed Edge or Chrome, or ''. Never downloads one."""
    override = os.environ.get("BD_BROWSER_PATH", "")
    if override and os.path.isfile(override):
        return override
    roots = [os.environ.get(name, "") for name in
             ("ProgramFiles(x86)", "ProgramFiles", "ProgramW6432", "LOCALAPPDATA")]
    tails = (r"Microsoft\Edge\Application\msedge.exe",
             r"Google\Chrome\Application\chrome.exe",
             r"Chromium\Application\chrome.exe",
             r"BraveSoftware\Brave-Browser\Application\brave.exe")
    for tail in tails:
        for root in roots:
            if root:
                path = os.path.join(root, tail)
                if os.path.isfile(path):
                    return path
    for name in ("msedge", "google-chrome", "chromium", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    return ""


# ---------------------------------------------------------- tiny websocket
class _WebSocket:
    """Just enough RFC 6455 for a local DevTools connection."""

    def __init__(self, url, timeout=10):
        parsed = urlparse(url)
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        sock = socket.create_connection((parsed.hostname, port), timeout=timeout)
        if parsed.scheme == "wss":
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=parsed.hostname)
        key = base64.b64encode(os.urandom(16)).decode()
        path = parsed.path + ("?" + parsed.query if parsed.query else "")
        request = (f"GET {path} HTTP/1.1\r\nHost: {parsed.hostname}:{port}\r\n"
                   "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        sock.sendall(request.encode())
        reply = b""
        while b"\r\n\r\n" not in reply:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("DevTools closed the connection")
            reply += chunk
        head, self._buffer = reply.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise ConnectionError("DevTools refused the websocket")
        self.sock = sock

    def send(self, text):
        payload = text.encode("utf-8")
        header = bytearray([0x81])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", length)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def _read(self, count):
        while len(self._buffer) < count:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("DevTools connection closed")
            self._buffer += chunk
        data, self._buffer = self._buffer[:count], self._buffer[count:]
        return data

    def recv(self, timeout):
        """One text message, or None after timeout seconds."""
        self.sock.settimeout(timeout)
        message = b""
        try:
            while True:
                first, second = self._read(2)
                opcode = first & 0x0F
                length = second & 0x7F
                if length == 126:
                    length = struct.unpack(">H", self._read(2))[0]
                elif length == 127:
                    length = struct.unpack(">Q", self._read(8))[0]
                mask = self._read(4) if second & 0x80 else b""
                payload = self._read(length)
                if mask:
                    payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
                if opcode == 0x8:
                    raise ConnectionError("DevTools closed")
                if opcode == 0x9:                       # ping -> pong
                    self.sock.sendall(bytes([0x8A, 0x80]) + os.urandom(4))
                    continue
                if opcode in (0x0, 0x1, 0x2):
                    message += payload
                    if first & 0x80:
                        return message.decode("utf-8", errors="replace")
        except socket.timeout:
            return None

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class _DevTools:
    def __init__(self, ws):
        self.ws = ws
        self.next_id = 0
        self.events = []

    def call(self, method, params=None, timeout=10):
        self.next_id += 1
        my_id = self.next_id
        self.ws.send(json.dumps({"id": my_id, "method": method, "params": params or {}}))
        end = time.time() + timeout
        while time.time() < end:
            raw = self.ws.recv(max(0.05, end - time.time()))
            if raw is None:
                break
            message = json.loads(raw)
            if message.get("id") == my_id:
                return message.get("result") or {}
            if "method" in message:
                self.events.append(message)
        return {}

    def poll(self, timeout):
        raw = self.ws.recv(timeout)
        if raw is None:
            return None
        message = json.loads(raw)
        if "method" in message:
            return message
        return None


# --------------------------------------------------------------- the resolver
def _cookies_for(session, url):
    host = urlparse(url).hostname or ""
    out = []
    for cookie in session.cookies:
        domain = (cookie.domain or "").lstrip(".")
        if domain and host and not (host == domain or host.endswith("." + domain)):
            continue
        out.append({"name": cookie.name, "value": cookie.value or "",
                    "url": url if not domain else None, "domain": domain or None,
                    "path": cookie.path or "/"})
    return out


def _launch(path, profile):
    args = [path, "--headless=new", "--remote-debugging-port=0",
            f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
            "--disable-extensions", "--disable-sync", "--mute-audio",
            "--disable-background-networking", "--disable-component-update",
            "--disable-features=Translate,msEdgeSidebarV2", "about:blank"]
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=CREATE_NO_WINDOW)


def _devtools_port(profile, proc, timeout=15):
    marker = os.path.join(profile, "DevToolsActivePort")
    end = time.time() + timeout
    while time.time() < end:
        if proc.poll() is not None:
            return 0
        try:
            with open(marker, "r", encoding="utf-8") as handle:
                first = handle.readline().strip()
            if first.isdigit():
                return int(first)
        except OSError:
            pass
        time.sleep(0.1)
    return 0


def _is_file_response(response):
    headers = {k.lower(): v for k, v in (response.get("headers") or {}).items()}
    if "attachment" in (headers.get("content-disposition") or "").lower():
        return True
    mime = (response.get("mimeType") or "").lower()
    return bool(mime) and mime not in DOC_TYPES and not mime.startswith(("image/", "font/"))


def resolve_with_browser(page_url, session=None, referer="", timeout=30, stop_event=None):
    """Open page_url in a hidden installed browser and catch the file it starts.

    Returns {"url", "filename", "referer"} or None. Cookies the page set are
    copied into session. Raises LinkError for captcha / robot-check pages."""
    path = find_browser()
    if not path:
        return None
    session = session or requests.Session()
    profile = tempfile.mkdtemp(prefix="bd-resolve-")
    proc = None
    ws = None
    try:
        proc = _launch(path, profile)
        port = _devtools_port(profile, proc)
        if not port:
            return None
        targets = requests.get(f"http://127.0.0.1:{port}/json/list", timeout=5).json()
        page = next((t for t in targets if t.get("type") == "page"), None)
        if not page:
            page = requests.put(f"http://127.0.0.1:{port}/json/new?about:blank", timeout=5).json()
        ws = _WebSocket(page["webSocketDebuggerUrl"])
        tools = _DevTools(ws)
        tools.call("Page.enable")
        tools.call("Network.enable")
        tools.call("Browser.setDownloadBehavior", {"behavior": "deny", "eventsEnabled": True})
        tools.call("Page.setDownloadBehavior", {"behavior": "deny"})
        agent = session.headers.get("User-Agent") or lr.USER_AGENT
        tools.call("Network.setUserAgentOverride", {"userAgent": agent})
        cookies = [{k: v for k, v in c.items() if v is not None}
                   for c in _cookies_for(session, page_url)]
        if cookies:
            tools.call("Network.setCookies", {"cookies": cookies})
        params = {"url": page_url}
        if referer:
            params["referrer"] = referer
        tools.call("Page.navigate", params)

        found = None
        main_url = page_url
        clicked = False
        loaded_at = 0.0
        end = time.time() + timeout
        pending = list(tools.events)
        tools.events.clear()
        while time.time() < end and not found:
            if stop_event is not None and stop_event.is_set():
                break
            event = pending.pop(0) if pending else tools.poll(0.5)
            if event is not None:
                method = event.get("method")
                params = event.get("params") or {}
                if method in ("Page.downloadWillBegin", "Browser.downloadWillBegin"):
                    found = {"url": params.get("url", ""),
                             "filename": params.get("suggestedFilename", "")}
                    break
                if method == "Network.responseReceived" and params.get("type") == "Document":
                    response = params.get("response") or {}
                    if _is_file_response(response) and response.get("url", "").startswith("http"):
                        found = {"url": response["url"], "filename": ""}
                        break
                    if params.get("frameId") and response.get("url", "").startswith("http"):
                        main_url = response.get("url") or main_url
                if method == "Page.loadEventFired":
                    loaded_at = time.time()
                continue
            # nothing happened for a moment: look at the page
            if loaded_at and time.time() - loaded_at > 2:
                html = _evaluate(tools, "document.documentElement.outerHTML") or ""
                wall = lr.classify_page(html)
                links = [c for c in lr.find_page_links(html, main_url) if c[0] >= 60]
                if links:
                    found = {"url": links[0][1], "filename": ""}
                    break
                if wall is not None and wall.kind in (lr.CAPTCHA, lr.LOGIN):
                    raise wall
                if not clicked:
                    clicked = True
                    _click_download_button(tools)
                    loaded_at = time.time() + lr.wait_seconds(html)
        if found and found.get("url"):
            for cookie in (tools.call("Network.getAllCookies").get("cookies") or []):
                try:
                    session.cookies.set(cookie["name"], cookie.get("value", ""),
                                        domain=cookie.get("domain", ""),
                                        path=cookie.get("path", "/"))
                except Exception:                # noqa: BLE001
                    pass
            found["referer"] = main_url
            return found
        return None
    finally:
        if ws is not None:
            ws.close()
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:                    # noqa: BLE001
                try:
                    proc.kill()
                except Exception:                # noqa: BLE001
                    pass
        shutil.rmtree(profile, ignore_errors=True)


def _evaluate(tools, expression):
    result = tools.call("Runtime.evaluate", {"expression": expression, "returnByValue": True})
    return ((result.get("result") or {}).get("value"))


CLICK_SCRIPT = r"""
(() => {
  const words = /^(download|download now|direct download|start download|get file|click here to download|free download)\b/i;
  const bad = /captcha|premium|login|sign in|register|torrent/i;
  const items = Array.from(document.querySelectorAll('a,button,input[type=submit],input[type=button]'));
  for (const el of items) {
    const text = (el.innerText || el.value || el.getAttribute('aria-label') || '').trim();
    if (text && words.test(text) && !bad.test(text) && !el.disabled) { el.click(); return text; }
  }
  return '';
})()
"""


def _click_download_button(tools):
    """Press the page's own "Download" button once (never a captcha)."""
    try:
        return _evaluate(tools, CLICK_SCRIPT)
    except Exception:                            # noqa: BLE001
        return ""
