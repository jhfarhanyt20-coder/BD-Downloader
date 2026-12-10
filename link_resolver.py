"""
BD Downloader - link resolver.

Turns whatever the user (or the browser extension) gives us into the real file:

* follows HTTP redirect chains hop by hop (301/302/303/307/308, relative
  Location headers, http <-> https), keeping the cookies every hop sets;
* reads "download" landing pages: <meta refresh>, script redirects
  (location.href = ...), "your download starts in 5 seconds" pages, GET
  confirmation forms and the obvious "Download" link of the page;
* optionally asks a browser that is already installed (Edge / Chrome, run
  headless through the DevTools protocol) for pages that only work with
  JavaScript - see browser_resolver.py;
* gives every failure a clear reason (login, captcha, DRM, region, expired
  link...). Captchas, DRM and paywalls are reported, never bypassed.

It also owns the file-name rules: Content-Disposition (RFC 6266 / RFC 5987
filename*), names in the query string (?filename=, S3 response-content-
disposition...) and the last part of the path.
"""

from __future__ import annotations

import base64
import binascii
import html as html_lib
import os
import re
import time
from email.header import decode_header, make_header
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlparse, urlunparse

import requests
from requests.adapters import HTTPAdapter

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36")
NAV_ACCEPT = ("text/html,application/xhtml+xml,application/xml;q=0.9,"
              "image/avif,image/webp,*/*;q=0.8")
MAX_HOPS = 20                   # HTTP redirects in one chain
MAX_PAGES = 4                   # landing pages followed one after another
MAX_PAGE_BYTES = 768 * 1024     # never read more of an HTML page than this
MAX_WAIT_SECONDS = 15           # longest "please wait N seconds" we honour
REDIRECT_CODES = (301, 302, 303, 307, 308)

# Failure kinds (LinkError.kind)
LOGIN = "login"
CAPTCHA = "captcha"
DRM = "drm"
GEO = "geo"
EXPIRED = "expired"
NOT_FOUND = "not_found"
BLOCKED = "blocked"
RATE_LIMIT = "rate_limit"
SERVER = "server"
NETWORK = "network"
PAGE = "page"
LIVE = "live"

FILE_EXTS = {
    "zip", "rar", "7z", "tar", "gz", "tgz", "bz2", "xz", "zst", "iso", "img", "dmg",
    "exe", "msi", "msix", "appx", "apk", "xapk", "apks", "deb", "rpm", "pkg", "jar",
    "pdf", "epub", "mobi", "azw3", "djvu", "doc", "docx", "xls", "xlsx", "ppt", "pptx",
    "odt", "ods", "odp", "rtf", "csv", "txt", "srt", "vtt", "ass",
    "mp4", "m4v", "mkv", "webm", "mov", "avi", "wmv", "flv", "ts", "3gp", "mpg", "mpeg",
    "mp3", "m4a", "aac", "ogg", "opus", "wav", "flac", "wma", "m3u8", "mpd",
    "jpg", "jpeg", "png", "gif", "webp", "bmp", "tif", "tiff", "svg", "psd",
    "bin", "dat", "torrent", "cab", "bat", "sh", "ttf", "otf", "woff2",
}
PAGE_EXTS = {"htm", "html", "php", "asp", "aspx", "jsp", "cgi", "shtml", "do", "action"}
QUERY_NAME_KEYS = ("filename", "file_name", "fileName", "file", "fn", "name",
                   "title", "download", "dl", "attachment")


class LinkError(Exception):
    """A download that cannot work, with a reason a person understands."""

    def __init__(self, kind, message, status=0):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.status = status

    def __str__(self):
        return self.message


class Resolved:
    """The real file behind a link."""

    def __init__(self):
        self.url = ""               # final URL that serves the bytes
        self.source_url = ""        # what we were given
        self.hops = []              # every URL visited, in order
        self.status = 0
        self.headers = {}           # response headers of the file (case-insensitive)
        self.filename = ""          # best file name we could find
        self.ctype = ""
        self.size = 0
        self.ranges = False
        self.etag = ""
        self.last_modified = ""
        self.encoding = ""          # Content-Encoding of the file response
        self.digest = None          # (algorithm, hex) the server published, or None
        self.referer = ""           # Referer the final request needs
        self.via_page = False       # we had to read a landing page
        self.via_browser = False


# --------------------------------------------------------------------- session
def make_session(headers=None, url=""):
    """A requests session with browser-like defaults.

    A "Cookie" header (what the extension sends) is moved into the cookie jar,
    scoped to the link's own host, so cookies that redirects set are kept too and
    the user's cookies never leak to another site a redirect points to."""
    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=8, pool_maxsize=32, max_retries=0)
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    session.headers.clear()
    session.headers.update({
        "User-Agent": USER_AGENT,
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "identity",
        "Connection": "keep-alive",
    })
    host = (urlparse(url).hostname or "") if url else ""
    for key, value in (headers or {}).items():
        if value is None:
            continue
        if key.lower() == "cookie":
            add_cookie_header(session, str(value), host)
            continue
        session.headers[key] = str(value)
    return session


def add_cookie_header(session, cookie_header, host):
    for part in (cookie_header or "").split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        if not name:
            continue
        # host-only cookie: sent to this host and its sub-domains, nowhere else
        session.cookies.set(name, value.strip(), domain=host or "", path="/")


def cookie_header_for(session, url):
    """The Cookie header the session would send to url (for yt-dlp / ffmpeg)."""
    try:
        request = requests.Request("GET", url)
        prepared = session.prepare_request(request)
        return prepared.headers.get("Cookie", "")
    except Exception:                            # noqa: BLE001
        return ""


# ------------------------------------------------------------------- filenames
def _repair_utf8(value):
    """UTF-8 bytes sent raw in a header arrive as latin-1 characters ("Ã©")."""
    try:
        fixed = value.encode("latin-1").decode("utf-8")
        return fixed
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value


def _decode_rfc5987(value):
    """charset'lang'percent-encoded  ->  text."""
    value = value.strip().strip('"')
    match = re.match(r"^([\w!#$%&+^`{}~-]*)'[\w-]*'(.*)$", value)
    if not match:
        return unquote(value)
    charset = (match.group(1) or "utf-8").lower()
    raw = match.group(2)
    if not re.search(r"%[0-9A-Fa-f]{2}", raw):
        return _repair_utf8(raw)             # server sent the bytes unescaped
    try:
        return unquote(raw, encoding=charset, errors="strict")
    except (LookupError, UnicodeDecodeError):
        return unquote(raw, encoding="latin-1")


def _fix_plain_name(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        value = re.sub(r'\\(.)', r"\1", value[1:-1])
    value = value.strip().strip('"').strip("'")
    if "=?" in value and "?=" in value:                  # RFC 2047 "=?UTF-8?B?...?="
        try:
            value = str(make_header(decode_header(value)))
        except Exception:                        # noqa: BLE001
            pass
    if re.search(r"%[0-9A-Fa-f]{2}", value):             # many servers percent-encode
        try:
            value = unquote(value, errors="strict")
        except UnicodeDecodeError:
            pass
    else:
        value = _repair_utf8(value)
    return value


def _split_params(header):
    """'attachment; filename="a;b.zip"; x=1' -> [('filename', '"a;b.zip"'), ...]"""
    params = []
    for match in re.finditer(r';\s*([^=;\s]+)\s*=\s*("(?:\\.|[^"\\])*"|[^;]*)', ";" + header):
        params.append((match.group(1).lower(), match.group(2)))
    return params


def disposition_filename(disposition):
    """File name from a Content-Disposition value ('' when there is none)."""
    if not disposition:
        return ""
    star = plain = ""
    for key, value in _split_params(disposition):
        if key == "filename*" and not star:
            star = _decode_rfc5987(value)
        elif key == "filename" and not plain:
            plain = _fix_plain_name(value)
    if not star and not plain:
        # broken headers such as 'attachment; filename=my file.zip' without quotes
        match = re.search(r'filename\s*=\s*"?([^";]+)"?', disposition, re.I)
        if match:
            plain = _fix_plain_name(match.group(1))
    return (star or plain).strip()


def filename_from_headers(headers):
    return disposition_filename((headers or {}).get("Content-Disposition", ""))


def filename_from_url(url):
    """Name hidden in the query string (?filename=..., S3 response-content-
    disposition) or the last part of the path."""
    try:
        parsed = urlparse(url or "")
    except ValueError:
        return ""
    query = parse_qs(parsed.query, keep_blank_values=False)
    for key, values in query.items():
        if key.lower() == "response-content-disposition" and values:
            name = disposition_filename(values[0])
            if name:
                return name
    lowered = {key.lower(): values for key, values in query.items()}
    for key in QUERY_NAME_KEYS:
        values = lowered.get(key.lower())
        if not values:
            continue
        candidate = os.path.basename(values[0].replace("\\", "/")).strip()
        ext = os.path.splitext(candidate)[1].lower().lstrip(".")
        if candidate and ext in FILE_EXTS:
            return candidate
    base = unquote(os.path.basename(parsed.path or ""))
    return base


def best_filename(headers, url):
    return filename_from_headers(headers) or filename_from_url(url)


# -------------------------------------------------------------------- checksum
_DIGEST_NAMES = {"sha-256": "sha256", "sha256": "sha256", "sha-512": "sha512",
                 "sha512": "sha512", "sha-1": "sha1", "sha": "sha1", "md5": "md5",
                 "crc32c": None}


def _b64_to_hex(value):
    value = value.strip().strip(":").strip('"')
    try:
        return binascii.hexlify(base64.b64decode(value, validate=True)).decode()
    except (binascii.Error, ValueError):
        return ""


def published_digest(headers, status=200):
    """(hashlib name, hex) when the server states a checksum of the whole file."""
    headers = headers or {}
    for header in ("Repr-Digest", "Digest"):
        value = headers.get(header, "")
        for item in value.split(","):
            if "=" not in item:
                continue
            algo, encoded = item.split("=", 1)
            name = _DIGEST_NAMES.get(algo.strip().lower())
            hex_value = _b64_to_hex(encoded) if name else ""
            if name and hex_value:
                return name, hex_value
    for item in headers.get("x-goog-hash", "").split(","):
        if item.strip().lower().startswith("md5="):
            hex_value = _b64_to_hex(item.split("=", 1)[1])
            if hex_value:
                return "md5", hex_value
    value = headers.get("x-amz-checksum-sha256", "")
    if value and _b64_to_hex(value):
        return "sha256", _b64_to_hex(value)
    if status == 200 and headers.get("Content-MD5"):
        hex_value = _b64_to_hex(headers["Content-MD5"])
        if hex_value:
            return "md5", hex_value
    return None


# ------------------------------------------------------------ failure reasons
CAPTCHA_MARKERS = ("g-recaptcha", "recaptcha/api", "hcaptcha.com", "h-captcha",
                   "challenges.cloudflare.com/turnstile", "cf-turnstile",
                   "captcha", "are you a robot", "verify you are human")
BOT_WALL_MARKERS = ("cf-chl-", "challenge-platform", "just a moment...",
                    "checking your browser", "ddos-guard", "attention required!")
GEO_MARKERS = ("not available in your country", "not available in your region",
               "geo-restricted", "georestricted", "geo restricted", "geoblock",
               "unavailable in your location", "not available in your location")
EXPIRED_MARKERS = ("request has expired", "link has expired", "link expired",
                   "url has expired", "signature expired", "token expired",
                   "expired token", "this link is no longer valid", "download link expired")
LOGIN_MARKERS = ('type="password"', "type='password'", "sign in to continue",
                 "please log in", "please login", "login required", "you must be logged in",
                 "log in to download", "sign in to download")
PAYWALL_MARKERS = ("subscribe to download", "premium only", "premium users only",
                   "purchase to download", "upgrade to premium")


def _looks_signed(url):
    query = (urlparse(url).query or "").lower()
    return any(key in query for key in ("expires=", "x-amz-expires", "x-amz-signature",
                                        "signature=", "token=", "exp=", "e=", "sig=",
                                        "hdnts=", "hdnea=", "policy=", "md5=", "st="))


def classify_http(status, url="", body="", headers=None):
    """LinkError for an HTTP error status (None for success / redirects)."""
    low = (body or "").lower()
    headers = headers or {}
    if status < 400:
        return None
    if any(marker in low for marker in EXPIRED_MARKERS):
        return LinkError(EXPIRED, "The download link has expired. Get a fresh link "
                         "from the page and add it again.", status)
    if status in (403, 429, 503) and (any(m in low for m in BOT_WALL_MARKERS)
                                      or headers.get("cf-mitigated") == "challenge"):
        return LinkError(CAPTCHA, "The site shows a robot check (captcha). Open the "
                         "page in your browser, pass the check, then download with "
                         "the browser extension.", status)
    if any(marker in low for marker in GEO_MARKERS) or status == 451:
        return LinkError(GEO, "This file is not available in your country or region.",
                         status)
    if status == 401:
        return LinkError(LOGIN, "This file needs a login. Sign in on the site and "
                         "download with the browser extension so your login is used.",
                         status)
    if status == 403:
        if _looks_signed(url):
            return LinkError(EXPIRED, "Access denied (403): the link has probably "
                             "expired. Get a fresh link from the page.", status)
        if any(marker in low for marker in LOGIN_MARKERS):
            return LinkError(LOGIN, "This file needs a login. Sign in on the site and "
                             "use the browser extension.", status)
        return LinkError(BLOCKED, "Access denied (403). The link expired or the site "
                         "needs your login/cookies - try the browser extension.", status)
    if status in (404, 410):
        if status == 410 or _looks_signed(url):
            return LinkError(EXPIRED, f"The link has expired or the file was removed "
                             f"(HTTP {status}).", status)
        return LinkError(NOT_FOUND, "Not found (404). The file was removed or the "
                         "link is wrong.", status)
    if status == 402 or any(marker in low for marker in PAYWALL_MARKERS):
        return LinkError(LOGIN, "This file is behind a paywall or a premium account.",
                         status)
    if status == 429:
        return LinkError(RATE_LIMIT, "Too many requests (429). Wait a little and "
                         "press Start again.", status)
    if status >= 500:
        return LinkError(SERVER, f"The site's server has a problem (HTTP {status}). "
                         "Try again later.", status)
    return LinkError(BLOCKED, f"The server refused the download (HTTP {status}).", status)


def classify_page(text):
    """LinkError when an HTML page is a wall (login / captcha / region), else None."""
    low = (text or "").lower()
    if any(marker in low for marker in BOT_WALL_MARKERS):
        return LinkError(CAPTCHA, "The site shows a robot check (captcha). Pass it in "
                         "your browser, then download with the browser extension.")
    if any(marker in low for marker in CAPTCHA_MARKERS) and "captcha" in low:
        return LinkError(CAPTCHA, "The download page asks for a captcha. Solve it in "
                         "your browser; the extension then hands the file to BD "
                         "Downloader.")
    if any(marker in low for marker in GEO_MARKERS):
        return LinkError(GEO, "This file is not available in your country or region.")
    if any(marker in low for marker in EXPIRED_MARKERS):
        return LinkError(EXPIRED, "The download link has expired. Get a fresh link.")
    if any(marker in low for marker in PAYWALL_MARKERS):
        return LinkError(LOGIN, "This file is behind a paywall or a premium account.")
    if any(marker in low for marker in LOGIN_MARKERS):
        return LinkError(LOGIN, "The link opens a login page. Sign in on the site and "
                         "download with the browser extension.")
    return None


def network_error(exc):
    text = str(exc)
    low = text.lower()
    if "timed out" in low or "timeout" in low:
        return LinkError(NETWORK, "Connection timed out. Check the internet and retry.")
    if "certificate" in low or "ssl" in low:
        return LinkError(NETWORK, "SSL certificate problem for this server.")
    if ("name resolution" in low or "getaddrinfo" in low or "failed to establish" in low
            or "nodename" in low):
        return LinkError(NETWORK, "Could not reach the server. Check the URL / internet.")
    if "too many redirects" in low:
        return LinkError(PAGE, "The link redirects in a loop.")
    return LinkError(NETWORK, "Connection problem: " + (text[:160] or "unknown error"))


# ------------------------------------------------------------- landing pages
def _attr(tag, name):
    match = re.search(r'\b' + name + r'\s*=\s*("([^"]*)"|\'([^\']*)\'|([^\s>]+))', tag, re.I)
    if not match:
        return ""
    value = match.group(2) if match.group(2) is not None else (
        match.group(3) if match.group(3) is not None else match.group(4))
    return html_lib.unescape(value or "").strip()


def _clean_js_url(raw):
    raw = raw.strip()
    raw = raw.replace("\\/", "/").replace("\\u0026", "&").replace("\\x26", "&")
    raw = raw.replace("\\u002F", "/").replace("\\u002f", "/")
    return html_lib.unescape(raw)


def _usable(url):
    low = (url or "").strip().lower()
    return bool(low) and not low.startswith(("javascript:", "mailto:", "tel:", "data:",
                                             "#", "about:", "blob:"))


def _ext_of(url):
    try:
        path = urlparse(url).path
    except ValueError:
        return ""
    return os.path.splitext(unquote(path))[1].lower().lstrip(".")


def wait_seconds(text):
    """'download starts in 10 seconds' / 'var countdown = 5' -> 10 / 5 (0 = none)."""
    low = (text or "").lower()
    for pattern in (r"(?:wait|starts?|begin|ready|in)\D{0,40}?(\d{1,3})\s*(?:seconds|secs?\b|s\b)",
                    r"(?:countdown|timer|seconds|wait_time|waittime|counter)\s*[=:]\s*(\d{1,3})\b"):
        match = re.search(pattern, low)
        if match:
            value = int(match.group(1))
            if 0 < value <= 120:
                return value
    return 0


def find_page_links(text, base_url):
    """Candidate real-file links on a landing page, best first.

    Returns a list of (score, url, how). Script / meta redirects win; then
    GET confirmation forms; then anchors that look like the download."""
    text = text or ""
    found = {}

    def add(url, score, how):
        url = _clean_js_url(url)
        if not _usable(url):
            return
        absolute = urljoin(base_url, url)
        if not absolute.lower().startswith(("http://", "https://")):
            return
        if absolute.split("#", 1)[0] == base_url.split("#", 1)[0]:
            return
        ext = _ext_of(absolute)
        if ext in FILE_EXTS:
            score += 25
        elif ext in ("css", "js", "ico", "xml", "json", "woff", "eot"):
            return
        if absolute not in found or found[absolute][0] < score:
            found[absolute] = (score, how)

    # <meta http-equiv="refresh" content="3; url=...">
    for tag in re.findall(r"<meta\b[^>]*>", text, re.I):
        if _attr(tag, "http-equiv").lower() == "refresh":
            content = _attr(tag, "content")
            match = re.search(r"url\s*=\s*['\"]?([^'\";]+)", content, re.I)
            if match:
                add(match.group(1), 90, "meta-refresh")

    # script redirects
    js_patterns = (
        r"(?:window|document|top|self)?\.?location(?:\.href)?\s*=\s*[\"']([^\"']+)[\"']",
        r"location\.(?:replace|assign)\(\s*[\"']([^\"']+)[\"']",
        r"window\.open\(\s*[\"']([^\"']+)[\"']",
    )
    for pattern in js_patterns:
        for match in re.finditer(pattern, text, re.I):
            add(match.group(1), 80, "script")

    # JSON / data attributes: "downloadUrl": "...", data-download-url="..."
    for match in re.finditer(r"[\"'](?:download_?url|downloadLink|download_link|"
                             r"directLink|direct_link|fileUrl|file_url|dlUrl)[\"']\s*:\s*"
                             r"[\"']([^\"']+)[\"']", text, re.I):
        add(match.group(1), 75, "json")
    for match in re.finditer(r"\bdata-(?:download-?url|url|href|link|file)\s*=\s*"
                             r"[\"']([^\"']+)[\"']", text, re.I):
        add(match.group(1), 55, "data-attr")

    # GET confirmation forms (e.g. "this file is too big to scan - download anyway")
    for form in re.finditer(r"<form\b([^>]*)>(.*?)</form>", text, re.I | re.S):
        attrs, inner = form.group(1), form.group(2)
        if (_attr(attrs, "method") or "get").lower() != "get":
            continue
        action = _attr(attrs, "action")
        label = (attrs + inner).lower()
        if not action or "download" not in label:
            continue
        fields = []
        for tag in re.findall(r"<input\b[^>]*>", inner, re.I):
            if _attr(tag, "type").lower() in ("hidden", "submit") and _attr(tag, "name"):
                fields.append((_attr(tag, "name"), _attr(tag, "value")))
        absolute = urljoin(base_url, html_lib.unescape(action))
        if fields:
            parts = list(urlparse(absolute))
            parts[4] = (parts[4] + "&" if parts[4] else "") + urlencode(fields)
            absolute = urlunparse(parts)
        add(absolute, 70, "form")

    # anchors
    for match in re.finditer(r"<a\b([^>]*)>(.*?)</a>", text, re.I | re.S):
        attrs, inner = match.group(1), match.group(2)
        href = _attr(attrs, "href")
        if not _usable(href):
            continue
        label = re.sub(r"<[^>]+>", " ", inner)
        label = html_lib.unescape(" ".join(label.split())).lower()
        attr_low = attrs.lower()
        score = 0
        if re.search(r"\bdownload\b", attr_low):
            score += 40          # download attribute / id / class
        if re.search(r"download|direct link|click here|get file|start download", label):
            score += 35
        if re.search(r"mirror|torrent|magnet|premium|login|sign ?in|register", label):
            score -= 30
        if _ext_of(urljoin(base_url, href)) in FILE_EXTS:
            score += 20
        if score >= 30:
            add(href, score, "link")

    # <iframe src="...file.zip"> used by some "download starting" pages
    for tag in re.findall(r"<iframe\b[^>]*>", text, re.I):
        src = _attr(tag, "src")
        if src and _ext_of(urljoin(base_url, src)) in FILE_EXTS:
            add(src, 65, "iframe")

    ranked = sorted(((score, url, how) for url, (score, how) in found.items()),
                    key=lambda item: -item[0])
    return ranked


def page_title(text):
    match = re.search(r"<title[^>]*>(.*?)</title>", text or "", re.I | re.S)
    if not match:
        return ""
    return html_lib.unescape(" ".join(match.group(1).split()))[:200]


# -------------------------------------------------------------------- resolve
def _is_page(resp):
    ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    disposition = (resp.headers.get("Content-Disposition") or "").lower()
    if "attachment" in disposition:
        return False
    return ctype in ("text/html", "application/xhtml+xml")


def _read_text(resp, limit=MAX_PAGE_BYTES):
    data = bytearray()
    try:
        for chunk in resp.iter_content(64 * 1024, decode_unicode=False):
            if chunk:
                data.extend(chunk)
            if len(data) >= limit:
                break
    except Exception:                            # noqa: BLE001
        pass
    encoding = resp.encoding or "utf-8"
    if encoding.lower() in ("iso-8859-1", "latin-1"):
        meta = re.search(rb"charset\s*=\s*['\"]?([\w-]+)", bytes(data[:4096]), re.I)
        encoding = meta.group(1).decode() if meta else "utf-8"
    try:
        return bytes(data).decode(encoding, errors="replace")
    except LookupError:
        return bytes(data).decode("utf-8", errors="replace")


def _fill(result, resp):
    headers = resp.headers
    result.url = resp.url
    result.status = resp.status_code
    result.headers = headers
    result.ctype = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
    result.encoding = (headers.get("Content-Encoding") or "").strip().lower()
    result.etag = headers.get("ETag", "")
    result.last_modified = headers.get("Last-Modified", "")
    result.digest = published_digest(headers, resp.status_code)
    if resp.status_code == 206:
        match = re.search(r"/\s*(\d+)\s*$", headers.get("Content-Range", ""))
        result.size = int(match.group(1)) if match else 0
        result.ranges = True
    else:
        length = headers.get("Content-Length") or ""
        result.size = int(length) if length.isdigit() else 0
        result.ranges = ("bytes" in headers.get("Accept-Ranges", "").lower()
                         and result.size > 0)
    if result.encoding and result.encoding != "identity":
        # compressed on the wire: sizes and byte ranges refer to the compressed body
        result.ranges = False
        result.size = 0
    result.filename = best_filename(headers, resp.url)


def _get(session, url, referer, ranged, timeout, nav):
    headers = {}
    if referer:
        headers["Referer"] = referer
    if nav:
        headers["Accept"] = NAV_ACCEPT
        headers["Upgrade-Insecure-Requests"] = "1"
    if ranged:
        headers["Range"] = "bytes=0-0"
    return session.get(url, headers=headers, stream=True, timeout=timeout,
                       allow_redirects=False)


def follow(session, url, referer="", ranged=True, timeout=(15, 30), hops=None, nav=False):
    """Follow HTTP redirects by hand (cookies of every hop stay in the session).

    Returns the final open response (the caller must close it)."""
    visited = hops if hops is not None else []
    current = url
    for _ in range(MAX_HOPS + 1):
        visited.append(current)
        try:
            resp = _get(session, current, referer, ranged, timeout, nav)
        except requests.RequestException as exc:
            raise network_error(exc) from exc
        if resp.status_code in REDIRECT_CODES and resp.headers.get("Location"):
            location = resp.headers["Location"].strip()
            resp.close()
            target = urljoin(current, location)
            if not target.lower().startswith(("http://", "https://")):
                raise LinkError(PAGE, "The link redirects to something that is not a "
                                "web address (" + target[:60] + ").")
            if visited.count(target) >= 2:
                raise LinkError(PAGE, "The link redirects in a loop.")
            current = target
            continue
        if ranged and resp.status_code == 416:
            # empty file, or a server that hates "bytes=0-0": ask normally
            resp.close()
            ranged = False
            visited.pop()
            continue
        return resp
    raise LinkError(PAGE, f"Too many redirects (more than {MAX_HOPS}).")


def resolve(url, headers=None, session=None, allow_browser=False, deadline=None,
            stop_event=None, browser_timeout=30):
    """Find the real file behind url. Returns (Resolved, session).

    Raises LinkError with a clear reason when it cannot work."""
    session = session or make_session(headers, url)
    referer = ""
    for key, value in (headers or {}).items():
        if key.lower() == "referer":
            referer = str(value)
    result = Resolved()
    result.source_url = url
    current = url
    pages_seen = []
    last_page_text = ""
    last_page_url = ""
    alternatives = []           # other links of the last landing page

    for depth in range(MAX_PAGES + 3):
        if stop_event is not None and stop_event.is_set():
            raise LinkError(NETWORK, "Stopped")
        if len(pages_seen) > MAX_PAGES:
            break
        nav = depth > 0 or _ext_of(current) not in FILE_EXTS
        try:
            resp = follow(session, current, referer=referer, ranged=True,
                          hops=result.hops, nav=nav)
        except LinkError:
            if alternatives:
                current = alternatives.pop(0)
                continue
            raise
        try:
            if resp.status_code >= 400:
                body = _read_text(resp, 64 * 1024)
                problem = classify_http(resp.status_code, resp.url, body, resp.headers)
                if alternatives and problem.kind not in (CAPTCHA, GEO):
                    current = alternatives.pop(0)
                    continue
                raise problem
            if not _is_page(resp):
                _fill(result, resp)
                result.referer = referer
                return result, session
            if resp.status_code == 206:
                # we asked for one byte of an HTML page - fetch the page itself
                resp.close()
                resp = follow(session, resp.url, referer=referer, ranged=False, nav=True)
                if resp.status_code >= 400:
                    raise classify_http(resp.status_code, resp.url, _read_text(resp, 64 * 1024),
                                        resp.headers)
                if not _is_page(resp):
                    _fill(result, resp)
                    result.referer = referer
                    return result, session
            page_url = resp.url
            text = _read_text(resp)
        finally:
            resp.close()

        result.via_page = True
        last_page_text, last_page_url = text, page_url
        pages_seen.append(page_url)
        candidates = [c for c in find_page_links(text, page_url) if c[1] not in pages_seen]
        wall = classify_page(text)
        strong = [c for c in candidates if c[0] >= 60]
        if wall is not None and not strong:
            raise wall
        if not candidates:
            break
        delay = wait_seconds(text)
        if delay:
            limit = MAX_WAIT_SECONDS
            if deadline is not None:
                limit = min(limit, max(0, deadline - time.time() - 2))
            _sleep(min(delay, limit) + 0.5, stop_event)
        referer = page_url
        current = candidates[0][1]
        alternatives = [c[1] for c in candidates[1:4]]
        if deadline is not None and time.time() > deadline:
            break

    if allow_browser and last_page_url:
        try:
            import browser_resolver
            found = browser_resolver.resolve_with_browser(
                last_page_url, session=session, referer=referer,
                timeout=browser_timeout, stop_event=stop_event)
        except LinkError:
            raise
        except Exception:                        # noqa: BLE001
            found = None
        if found:
            resp = follow(session, found["url"], referer=found.get("referer") or last_page_url,
                          ranged=True, hops=result.hops)
            try:
                if resp.status_code >= 400:
                    raise classify_http(resp.status_code, resp.url, "", resp.headers)
                if not _is_page(resp):
                    _fill(result, resp)
                    if found.get("filename") and not filename_from_headers(resp.headers):
                        result.filename = found["filename"]
                    result.referer = found.get("referer") or last_page_url
                    result.via_browser = True
                    return result, session
            finally:
                resp.close()

    wall = classify_page(last_page_text)
    if wall is not None:
        raise wall
    title = page_title(last_page_text)
    raise LinkError(PAGE, "The link opens a web page, not a file"
                    + (f' ("{title[:60]}")' if title else "")
                    + ". Open it in the browser and click its download button - the "
                    "extension hands the file to BD Downloader.")


def _sleep(seconds, stop_event):
    end = time.time() + max(0.0, seconds)
    while time.time() < end:
        if stop_event is not None and stop_event.is_set():
            return
        time.sleep(min(0.2, end - time.time()) if end > time.time() else 0)


def probe(url, headers=None, allow_browser=False, budget=20):
    """Name / type / size of a link, for the "Download File Info" window.
    Returns a dict; never raises (error goes into "error")."""
    info = {"header_name": "", "url_name": "", "ctype": "", "size": 0,
            "final_url": url, "error": "", "error_kind": ""}
    try:
        result, session = resolve(url, headers, allow_browser=allow_browser,
                                  deadline=time.time() + budget)
        session.close()
        info["header_name"] = filename_from_headers(result.headers)
        info["url_name"] = filename_from_url(result.url) or filename_from_url(url)
        info["ctype"] = result.ctype
        info["size"] = result.size
        info["final_url"] = result.url
    except LinkError as exc:
        info["error"] = exc.message
        info["error_kind"] = exc.kind
        info["url_name"] = filename_from_url(url)
    except Exception as exc:                     # noqa: BLE001
        info["error"] = str(exc)[:200]
        info["url_name"] = filename_from_url(url)
    return info
