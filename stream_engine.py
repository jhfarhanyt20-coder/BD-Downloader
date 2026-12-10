"""
BD Downloader - our own HLS (m3u8) and DASH (mpd) stream downloader.

Used when yt-dlp cannot handle a page or a stream link. Pieces are fetched in
parallel (several connections), kept in a work folder next to the target so a
paused / closed download continues where it stopped, then joined:

* with FFmpeg (bundled with the app) into one .mp4 - this also handles
  AES-128 encrypted HLS (the standard, non-DRM "clear key" kind) and separate
  audio tracks;
* without FFmpeg, unencrypted single-track streams are simply joined (.ts / .mp4).

DRM-protected streams (Widevine, PlayReady, FairPlay, SAMPLE-AES) and live
streams are reported with a clear message; DRM is never bypassed.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlparse

import link_resolver as lr

COMPLETED = "completed"
PAUSED = "paused"
STOPPED = "stopped"
ERROR = "error"
CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
MAX_SEGMENTS = 50000


class StreamError(Exception):
    pass


def is_stream_url(url):
    path = (urlparse(url or "").path or "").lower()
    return path.endswith((".m3u8", ".mpd"))


def stream_kind(url, ctype="", text=""):
    low_ct = (ctype or "").lower()
    path = (urlparse(url or "").path or "").lower()
    head = (text or "")[:400].lstrip("﻿ \r\n\t")
    if path.endswith(".m3u8") or "mpegurl" in low_ct or head.startswith("#EXTM3U"):
        return "hls"
    if path.endswith(".mpd") or "dash+xml" in low_ct or "<MPD" in head:
        return "dash"
    return ""


# ------------------------------------------------------------------------ HLS
def _attrs(text):
    out = {}
    for match in re.finditer(r'([A-Z0-9-]+)=("([^"]*)"|[^,]*)', text):
        out[match.group(1)] = match.group(3) if match.group(3) is not None else match.group(2)
    return out


def parse_master(text, base):
    """[{'url', 'bandwidth', 'height', 'audio'}], {group: audio_url}"""
    variants, audio = [], {}
    lines = [line.strip() for line in text.splitlines()]
    for index, line in enumerate(lines):
        if line.startswith("#EXT-X-MEDIA:"):
            attrs = _attrs(line.split(":", 1)[1])
            if attrs.get("TYPE") == "AUDIO" and attrs.get("URI"):
                group = attrs.get("GROUP-ID", "")
                if group not in audio or attrs.get("DEFAULT") == "YES":
                    audio[group] = urljoin(base, attrs["URI"])
        elif line.startswith("#EXT-X-STREAM-INF:"):
            attrs = _attrs(line.split(":", 1)[1])
            uri = next((l for l in lines[index + 1:] if l and not l.startswith("#")), "")
            if not uri:
                continue
            height = 0
            match = re.match(r"(\d+)x(\d+)", attrs.get("RESOLUTION", ""))
            if match:
                height = int(match.group(2))
            variants.append({"url": urljoin(base, uri),
                             "bandwidth": int(attrs.get("BANDWIDTH") or 0),
                             "height": height, "audio": attrs.get("AUDIO", "")})
    return variants, audio


def pick_variant(variants, quality="best"):
    if not variants:
        return None
    if quality == "audio":
        return min(variants, key=lambda v: v["bandwidth"])
    cap = int(quality) if str(quality).isdigit() else 0
    pool = [v for v in variants if cap and v["height"] and v["height"] <= cap] or variants
    return max(pool, key=lambda v: (v["height"], v["bandwidth"]))


def parse_media(text, base):
    """Segments of a media playlist. Raises LinkError for DRM / live."""
    segments, key, init = [], None, None
    pending_range = None
    duration_total = 0.0
    next_offset = 0
    ended = "#EXT-X-ENDLIST" in text
    if "#EXT-X-PLAYLIST-TYPE:VOD" in text:
        ended = True
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-KEY:"):
            attrs = _attrs(line.split(":", 1)[1])
            method = attrs.get("METHOD", "NONE").upper()
            keyformat = attrs.get("KEYFORMAT", "identity").lower()
            if method == "NONE":
                key = None
            elif method == "AES-128" and keyformat == "identity":
                key = {"uri": urljoin(base, attrs.get("URI", "")), "iv": attrs.get("IV", "")}
            else:
                raise lr.LinkError(lr.DRM, "This video is protected by DRM (copy "
                                   "protection). BD Downloader cannot download it.")
        elif line.startswith("#EXT-X-MAP:"):
            attrs = _attrs(line.split(":", 1)[1])
            init = {"url": urljoin(base, attrs.get("URI", "")),
                    "range": _byterange(attrs.get("BYTERANGE", ""), 0)}
        elif line.startswith("#EXT-X-BYTERANGE:"):
            pending_range = line.split(":", 1)[1]
        elif line.startswith("#EXTINF:"):
            try:
                duration_total += float(line.split(":", 1)[1].split(",")[0])
            except ValueError:
                pass
        elif not line.startswith("#"):
            byte_range = None
            if pending_range:
                byte_range = _byterange(pending_range, next_offset)
                next_offset = byte_range[1] + 1
                pending_range = None
            segments.append({"url": urljoin(base, line), "range": byte_range,
                             "key": key, "index": len(segments)})
    if not ended:
        raise lr.LinkError(lr.LIVE, "This is a live stream. Live streams can only be "
                           "recorded by yt-dlp; the stream engine downloads finished "
                           "videos.")
    if not segments:
        raise StreamError("The playlist has no video pieces")
    return segments, init, duration_total


def _byterange(value, default_offset):
    if not value:
        return None
    length, _, offset = value.partition("@")
    start = int(offset) if offset else default_offset
    return (start, start + int(length) - 1)


# ----------------------------------------------------------------------- DASH
def _iso_duration(text):
    match = re.match(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?", text or "")
    if not match:
        return 0.0
    days, hours, minutes, seconds = match.groups()
    return (int(days or 0) * 86400 + int(hours or 0) * 3600 + int(minutes or 0) * 60
            + float(seconds or 0))


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _child(node, name):
    for item in node:
        if _local(item.tag) == name:
            return item
    return None


def _children(node, name):
    return [item for item in node if _local(item.tag) == name]


def _base(node, base):
    item = _child(node, "BaseURL")
    if item is not None and (item.text or "").strip():
        return urljoin(base, item.text.strip())
    return base


def _template(text, rep_id, bandwidth, number=None, time_value=None):
    def sub(match):
        name, fmt = match.group(1), match.group(2)
        value = {"RepresentationID": rep_id, "Bandwidth": bandwidth,
                 "Number": number, "Time": time_value}.get(name)
        if value is None:
            return match.group(0)
        if fmt:
            return ("%" + fmt.lstrip("%")) % int(value)
        return str(value)
    out = re.sub(r"\$(RepresentationID|Bandwidth|Number|Time)(%0\d+d)?\$", sub, text)
    return out.replace("$$", "$")


def parse_mpd(text, base, quality="best"):
    """[{'kind': 'video'|'audio', 'init': url|None, 'segments': [url...]} ...]"""
    try:
        root = ET.fromstring(text.encode("utf-8") if isinstance(text, str) else text)
    except ET.ParseError as exc:
        raise StreamError(f"Damaged DASH manifest ({exc})") from exc
    if any(_local(node.tag) == "ContentProtection" for node in root.iter()):
        raise lr.LinkError(lr.DRM, "This video is protected by DRM (copy protection). "
                           "BD Downloader cannot download it.")
    if (root.get("type") or "static") == "dynamic":
        raise lr.LinkError(lr.LIVE, "This is a live stream; the stream engine "
                           "downloads finished videos only.")
    base = _base(root, base)
    period = _child(root, "Period")
    if period is None:
        raise StreamError("The DASH manifest has no Period")
    base = _base(period, base)
    total = _iso_duration(period.get("duration") or root.get("mediaPresentationDuration"))
    tracks = []
    best = {}
    for aset in _children(period, "AdaptationSet"):
        aset_base = _base(aset, base)
        for rep in _children(aset, "Representation"):
            mime = (rep.get("mimeType") or aset.get("mimeType") or
                    aset.get("contentType") or "").lower()
            kind = "video" if "video" in mime else "audio" if "audio" in mime else ""
            if not kind:
                continue
            height = int(rep.get("height") or aset.get("height") or 0)
            bandwidth = int(rep.get("bandwidth") or 0)
            cap = int(quality) if str(quality).isdigit() else 0
            if kind == "video" and cap and height and height > cap:
                continue
            if kind == "video" and quality == "audio":
                continue
            score = (height, bandwidth)
            if kind not in best or score > best[kind][0]:
                best[kind] = (score, aset, rep, aset_base)
    for kind, (_score, aset, rep, aset_base) in best.items():
        tracks.append(_dash_track(kind, aset, rep, aset_base, total))
    if not tracks:
        raise StreamError("No video or audio found in the DASH manifest")
    return tracks


def _first(*nodes):
    """First node that exists (an Element without children is falsy!)."""
    for node in nodes:
        if node is not None:
            return node
    return None


def _dash_track(kind, aset, rep, base, total):
    rep_base = _base(rep, base)
    rep_id = rep.get("id") or ""
    bandwidth = rep.get("bandwidth") or "0"
    template = _first(_child(rep, "SegmentTemplate"), _child(aset, "SegmentTemplate"))
    seg_list = _first(_child(rep, "SegmentList"), _child(aset, "SegmentList"))
    track = {"kind": kind, "init": None, "segments": []}
    if template is not None:
        media = template.get("media") or ""
        init = template.get("initialization")
        if init:
            track["init"] = urljoin(rep_base, _template(init, rep_id, bandwidth))
        start = int(template.get("startNumber") or 1)
        timescale = int(template.get("timescale") or 1)
        timeline = _child(template, "SegmentTimeline")
        if timeline is not None:
            number, current = start, 0
            for item in _children(timeline, "S"):
                if item.get("t") is not None:
                    current = int(item.get("t"))
                duration = int(item.get("d") or 0)
                repeat = int(item.get("r") or 0)
                if repeat < 0:
                    repeat = 0
                for _ in range(repeat + 1):
                    track["segments"].append(urljoin(rep_base, _template(
                        media, rep_id, bandwidth, number, current)))
                    number += 1
                    current += duration
                    if len(track["segments"]) > MAX_SEGMENTS:
                        raise StreamError("Too many pieces in the DASH manifest")
        else:
            duration = int(template.get("duration") or 0)
            if not duration or not total:
                raise StreamError("Cannot count the pieces of this DASH stream")
            count = int(math.ceil(total * timescale / duration))
            if count > MAX_SEGMENTS:
                raise StreamError("Too many pieces in the DASH manifest")
            for number in range(start, start + count):
                track["segments"].append(urljoin(rep_base, _template(
                    media, rep_id, bandwidth, number, (number - start) * duration)))
    elif seg_list is not None:
        init = _child(seg_list, "Initialization")
        if init is not None and init.get("sourceURL"):
            track["init"] = urljoin(rep_base, init.get("sourceURL"))
        for item in _children(seg_list, "SegmentURL"):
            if item.get("media"):
                track["segments"].append(urljoin(rep_base, item.get("media")))
    else:
        track["segments"].append(rep_base)            # one whole file
    return track


# ------------------------------------------------------------------ downloader
def _piece_ext(init):
    """FFmpeg only joins pieces whose names end in a media extension."""
    return ".m4s" if init else ".ts"


class StreamDownloader:
    """Download an HLS or DASH stream into save_path (normally .mp4)."""

    def __init__(self, url, save_path, headers=None, connections=8, on_progress=None,
                 rate_limiter=None, ffmpeg=None, quality="best", session=None):
        self.url = url
        self.save_path = save_path
        self.headers = dict(headers or {})
        self.connections = max(1, min(int(connections or 8), 16))
        self.on_progress = on_progress
        self.limiter = rate_limiter
        self.ffmpeg = ffmpeg
        self.quality = quality or "best"
        self.session = session or lr.make_session(self.headers, url)
        self.work = save_path + ".parts"
        self.downloaded = 0
        self.total_size = 0
        self.speed = 0.0
        self.final_path = save_path
        self.stop_event = None
        self.pause_event = None
        self._lock = threading.Lock()
        self._done_pieces = 0
        self._all_pieces = 0
        self._last_notify = 0.0
        self._speed_mark = (time.time(), 0)

    # -------------------------------------------------------------- utilities
    def _interrupted(self):
        return self.stop_event.is_set() or self.pause_event.is_set()

    def _result_when_interrupted(self):
        return (STOPPED, "") if self.stop_event.is_set() else (PAUSED, "")

    def _get_text(self, url):
        try:
            resp = self.session.get(url, timeout=(15, 30), allow_redirects=True,
                                    headers={"Accept-Encoding": "gzip, deflate"})
        except Exception as exc:                 # noqa: BLE001
            raise lr.network_error(exc) from exc
        with resp:
            if resp.status_code >= 400:
                raise lr.classify_http(resp.status_code, resp.url, resp.text[:20000],
                                       resp.headers)
            return resp.text, resp.url

    def _notify(self, force=False):
        now = time.time()
        if not force and now - self._last_notify < 0.3:
            return
        self._last_notify = now
        mark_time, mark_bytes = self._speed_mark
        if now - mark_time >= 0.5:
            measured = (self.downloaded - mark_bytes) / (now - mark_time)
            self.speed = measured if self.speed <= 0 else self.speed * 0.6 + measured * 0.4
            self._speed_mark = (now, self.downloaded)
        if self._done_pieces:
            estimate = int(self.downloaded / self._done_pieces * self._all_pieces)
            self.total_size = max(estimate, self.downloaded)
        if self.on_progress:
            try:
                self.on_progress(self.downloaded, self.total_size, int(self.speed))
            except Exception:                    # noqa: BLE001
                pass

    # ------------------------------------------------------------------- run
    def run(self, stop_event=None, pause_event=None):
        self.stop_event = stop_event or threading.Event()
        self.pause_event = pause_event or threading.Event()
        try:
            text, final = self._get_text(self.url)
            kind = stream_kind(final, "", text)
            if kind == "dash":
                return self._run_dash(text, final)
            if kind != "hls":
                return ERROR, "The link is not an HLS (m3u8) or DASH (mpd) stream."
            return self._run_hls(text, final)
        except lr.LinkError as exc:
            return ERROR, exc.message
        except StreamError as exc:
            return ERROR, str(exc)
        except Exception as exc:                 # noqa: BLE001
            if self._interrupted():
                return self._result_when_interrupted()
            return ERROR, f"Stream download failed: {str(exc)[:160]}"

    def _run_hls(self, text, base):
        audio_url = None
        if "#EXT-X-STREAM-INF" in text:
            variants, audio_groups = parse_master(text, base)
            chosen = pick_variant(variants, self.quality)
            if not chosen:
                raise StreamError("The playlist lists no video quality")
            audio_url = audio_groups.get(chosen["audio"]) if chosen["audio"] else None
            text, base = self._get_text(chosen["url"])
        video_segments, video_init, _duration = parse_media(text, base)
        tracks = [("v", video_segments, video_init)]
        if audio_url:
            audio_text, audio_base = self._get_text(audio_url)
            audio_segments, audio_init, _ = parse_media(audio_text, audio_base)
            tracks.append(("a", audio_segments, audio_init))
        encrypted = any(seg["key"] for _name, segs, _init in tracks for seg in segs)
        if (encrypted or len(tracks) > 1) and not self.ffmpeg:
            return ERROR, ("This stream needs FFmpeg to be joined. Open Options and "
                           "install FFmpeg, then press Start again.")
        self._prepare_work([len(segs) for _n, segs, _i in tracks])
        self._all_pieces = sum(len(segs) + (1 if init else 0) for _n, segs, init in tracks)
        for name, segments, init in tracks:
            jobs = []
            if init:
                jobs.append((init["url"], init["range"], os.path.join(self.work, name, "init.mp4")))
            ext = _piece_ext(init)
            for seg in segments:
                jobs.append((seg["url"], seg["range"],
                             os.path.join(self.work, name, f"{seg['index']:06d}{ext}")))
            status, error = self._fetch_all(jobs)
            if status != COMPLETED:
                return status, error
            keys = self._fetch_keys(name, segments)
            if keys is None:
                return self._result_when_interrupted() if self._interrupted() else (
                    ERROR, "Could not download the stream's key.")
            self._write_local_playlist(name, segments, init, keys)
        return self._join(tracks_names=[t[0] for t in tracks],
                          fmp4=bool(video_init), encrypted=encrypted)

    def _run_dash(self, text, base):
        tracks = parse_mpd(text, base, self.quality)
        if len(tracks) > 1 and not self.ffmpeg:
            return ERROR, ("This video keeps sound and picture apart; FFmpeg is needed "
                           "to join them. Install FFmpeg from Options and retry.")
        names = []
        self._prepare_work([len(t["segments"]) for t in tracks])
        self._all_pieces = sum(len(t["segments"]) + (1 if t["init"] else 0) for t in tracks)
        for track in tracks:
            name = "v" if track["kind"] == "video" else "a"
            names.append(name)
            jobs = []
            if track["init"]:
                jobs.append((track["init"], None, os.path.join(self.work, name, "init.mp4")))
            for index, url in enumerate(track["segments"]):
                jobs.append((url, None, os.path.join(self.work, name, f"{index:06d}.m4s")))
            status, error = self._fetch_all(jobs)
            if status != COMPLETED:
                return status, error
            self._concat(name, os.path.join(self.work, name + ".mp4"))
        return self._join_dash(names)

    # ----------------------------------------------------------- work folder
    def _prepare_work(self, counts):
        marker = os.path.join(self.work, "stream.json")
        state = {"url": self.url, "counts": counts}
        try:
            with open(marker, "r", encoding="utf-8") as handle:
                old = json.load(handle)
            if old != state:
                shutil.rmtree(self.work, ignore_errors=True)
        except (OSError, ValueError):
            pass
        for name in ("v", "a"):
            os.makedirs(os.path.join(self.work, name), exist_ok=True)
        with open(marker, "w", encoding="utf-8") as handle:
            json.dump(state, handle)

    def _fetch_all(self, jobs):
        """Download pieces with several connections; finished pieces are skipped."""
        todo = []
        for job in jobs:
            if os.path.exists(job[2]):
                with self._lock:
                    self.downloaded += os.path.getsize(job[2])
                    self._done_pieces += 1
            else:
                todo.append(job)
        self._notify(force=True)
        errors = []
        index = [0]

        def worker():
            while not self._interrupted() and not errors:
                with self._lock:
                    if index[0] >= len(todo):
                        return
                    job = todo[index[0]]
                    index[0] += 1
                problem = self._fetch_piece(*job)
                if problem:
                    errors.append(problem)
                    return

        threads = [threading.Thread(target=worker, daemon=True)
                   for _ in range(min(self.connections, max(1, len(todo))))]
        for thread in threads:
            thread.start()
        while any(thread.is_alive() for thread in threads):
            time.sleep(0.2)
            self._notify()
        self._notify(force=True)
        if self._interrupted():
            return self._result_when_interrupted()
        if errors:
            return ERROR, errors[0]
        return COMPLETED, ""

    def _fetch_piece(self, url, byte_range, target):
        headers = {"Accept-Encoding": "identity"}
        if byte_range:
            headers["Range"] = f"bytes={byte_range[0]}-{byte_range[1]}"
        tmp = target + ".tmp"
        last = ""
        for attempt in range(5):
            if self._interrupted():
                return ""
            got = 0
            try:
                with self.session.get(url, headers=headers, stream=True, timeout=(15, 30),
                                      allow_redirects=True) as resp:
                    if resp.status_code >= 400:
                        problem = lr.classify_http(resp.status_code, resp.url, "", resp.headers)
                        last = problem.message if problem else f"HTTP {resp.status_code}"
                        if resp.status_code in (403, 404, 410, 401, 451):
                            return last
                        raise IOError(last)
                    with open(tmp, "wb") as handle:
                        for chunk in resp.iter_content(256 * 1024):
                            if self._interrupted():
                                return ""
                            if chunk:
                                handle.write(chunk)
                                got += len(chunk)
                                with self._lock:
                                    self.downloaded += len(chunk)
                                if self.limiter:
                                    self.limiter.throttle(len(chunk))
                os.replace(tmp, target)
                with self._lock:
                    self._done_pieces += 1
                return ""
            except Exception as exc:             # noqa: BLE001
                with self._lock:
                    self.downloaded -= got
                last = last or lr.network_error(exc).message
                time.sleep(min(1.5 * (2 ** attempt), 15))
        return last or "A piece of the stream could not be downloaded"

    def _fetch_keys(self, name, segments):
        keys = {}
        for seg in segments:
            key = seg["key"]
            if not key or key["uri"] in keys:
                continue
            path = os.path.join(self.work, name, f"key{len(keys)}.bin")
            if not os.path.exists(path):
                if self._fetch_piece(key["uri"], None, path):
                    return None
                self._done_pieces -= 1           # keys are not counted as pieces
            keys[key["uri"]] = os.path.basename(path)
        return keys

    def _write_local_playlist(self, name, segments, init, keys):
        lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-TARGETDURATION:30",
                 "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-MEDIA-SEQUENCE:0"]
        if init:
            lines.append('#EXT-X-MAP:URI="init.mp4"')
        current = None
        for seg in segments:
            key = seg["key"]
            marker = (key["uri"], key["iv"]) if key else None
            if marker != current:
                if key:
                    iv = f',IV={key["iv"]}' if key["iv"] else ""
                    lines.append(f'#EXT-X-KEY:METHOD=AES-128,URI="{keys[key["uri"]]}"{iv}')
                else:
                    lines.append("#EXT-X-KEY:METHOD=NONE")
                current = marker
            lines.append("#EXTINF:10.0,")
            lines.append(f"{seg['index']:06d}{_piece_ext(init)}")
        lines.append("#EXT-X-ENDLIST")
        with open(os.path.join(self.work, name, "local.m3u8"), "w", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")

    def _concat(self, name, target):
        folder = os.path.join(self.work, name)
        pieces = sorted(p for p in os.listdir(folder) if p.endswith((".ts", ".m4s")))
        with open(target, "wb") as out:
            init = os.path.join(folder, "init.mp4")
            if os.path.exists(init):
                with open(init, "rb") as handle:
                    shutil.copyfileobj(handle, out, 1024 * 1024)
            for piece in pieces:
                with open(os.path.join(folder, piece), "rb") as handle:
                    shutil.copyfileobj(handle, out, 1024 * 1024)

    # ------------------------------------------------------------------ join
    def _ffmpeg(self, args):
        process = subprocess.run([self.ffmpeg, "-hide_banner", "-loglevel", "error", "-y"] + args,
                                 capture_output=True, text=True, timeout=6 * 3600,
                                 creationflags=CREATE_NO_WINDOW)
        if process.returncode != 0:
            raise StreamError("FFmpeg could not join the stream: "
                              + (process.stderr or "").strip()[-200:])

    def _target(self, ext):
        stem, _old = os.path.splitext(self.save_path)
        return stem + ext

    def _finish(self, produced):
        self.final_path = produced
        shutil.rmtree(self.work, ignore_errors=True)
        try:
            self.downloaded = os.path.getsize(produced)
        except OSError:
            pass
        self.total_size = self.downloaded
        self.speed = 0
        self._notify(force=True)
        return COMPLETED, ""

    def _join(self, tracks_names, fmp4, encrypted):
        if self.ffmpeg:
            target = self._target(".mp4")
            tmp = target + ".joining.mp4"
            args = []
            for name in tracks_names:
                args += ["-allowed_extensions", "ALL",
                         "-protocol_whitelist", "file,crypto,data",
                         "-i", os.path.join(self.work, name, "local.m3u8")]
            if len(tracks_names) > 1:
                args += ["-map", "0:v?", "-map", "1:a?"]
            args += ["-c", "copy", "-f", "mp4", tmp]
            self._ffmpeg(args)
            os.replace(tmp, target)
            return self._finish(target)
        target = self._target(".mp4" if fmp4 else ".ts")
        self._concat("v", target + ".joining")
        os.replace(target + ".joining", target)
        return self._finish(target)

    def _join_dash(self, names):
        target = self._target(".mp4")
        if len(names) == 1 or not self.ffmpeg:
            os.replace(os.path.join(self.work, names[0] + ".mp4"), target)
            return self._finish(target)
        tmp = target + ".joining.mp4"
        self._ffmpeg(["-i", os.path.join(self.work, "v.mp4"),
                      "-i", os.path.join(self.work, "a.mp4"),
                      "-map", "0:v?", "-map", "1:a?", "-c", "copy", "-f", "mp4", tmp])
        os.replace(tmp, target)
        return self._finish(target)
