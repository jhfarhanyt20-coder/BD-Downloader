"""
VibeDownloader - multi-connection download engine.

Split the file into N byte ranges, download them in parallel and write
each range straight into its own offset of a single .part file.
Supports pause / resume / cancel and keeps a small state file next to
the download so a paused file can continue where it stopped.
"""

import json
import os
import re
import threading
import time

import hashlib

import requests

import link_resolver as lr

CHUNK_SIZE = 512 * 1024                  # fewer Python writes / progress callbacks
MIN_PARALLEL_SIZE = 1024 * 1024          # below 1 MB parallel is pointless
MIN_SEGMENT_SIZE = 256 * 1024
MAX_CONNECTIONS = 16                     # protect servers and weaker PCs
# Idle connections take the tail of a slow segment once this much is left.
STEAL_MIN = 768 * 1024


class RateLimiter:
    """Shared bandwidth cap for one download."""

    def __init__(self, limit_bps=0):
        self.limit = max(0, int(limit_bps or 0))
        self._started = time.time()
        self._budget = 0.0
        self._lock = threading.Lock()

    def set_limit(self, bps):
        # restart the measuring window, otherwise turning the limiter on mid-way
        # lets the download run unthrottled until "time x limit" catches up
        with self._lock:
            self.limit = max(0, int(bps or 0))
            self._started = time.time()
            self._budget = 0.0

    def reset_window(self):
        with self._lock:
            self._started = time.time()
            self._budget = 0.0

    def throttle(self, nbytes):
        """Call after writing nbytes; sleeps to keep the aggregate rate <= limit."""
        if not self.limit:
            return
        with self._lock:
            self._budget += nbytes
            target = (time.time() - self._started) * self.limit
            behind = self._budget - target
            if behind > 0:
                sleep_for = behind / self.limit
        # sleep outside the lock so set_limit() can react instantly
        if behind > 0:
            time.sleep(sleep_for)
USER_AGENT = lr.USER_AGENT
SINGLE_RETRIES = 6                       # reconnects of a one-connection download

# Return values of run()
COMPLETED = "completed"
PAUSED = "paused"
STOPPED = "stopped"
ERROR = "error"


def friendly_error(exc):
    """Turn a requests exception into something a human can read."""
    if isinstance(exc, lr.LinkError):
        return exc.message
    text = str(exc)
    low = text.lower()
    if "403" in text:
        return "Access denied (403). The link expired or needs a login/cookie."
    if "404" in text:
        return "Not found (404). The file was removed or the link is wrong."
    if "429" in text:
        return "Too many requests (429). Wait a bit and press Start."
    if "timed out" in low or "timeout" in low:
        return "Connection timed out. Check the internet and retry."
    if "certificate" in low or "ssl" in low:
        return "SSL certificate problem for this server."
    if "name resolution" in low or "getaddrinfo" in low or "failed to establish" in low:
        return "Could not reach the server. Check the URL / internet."
    if "connection" in low:
        return "Connection was closed by the server."
    return text[:180] if text else "Unknown error"


class Segment:
    """One byte range of the file = one connection."""

    def __init__(self, start, end, index):
        self.start = start
        self.end = end
        self.index = index
        self.done = 0            # bytes already written by this segment
        self.complete = False
        self.error = None
        self.retries = 0         # restarts after a refused connection
        self.retry_at = 0.0

    @property
    def length(self):
        return self.end - self.start + 1


class MultiConnectionDownloader:
    def __init__(self, url, save_path, connections=8, headers=None, on_progress=None,
                 rate_limiter=None, on_segments=None, dynamic=True,
                 allow_browser=False, resolve_links=True):
        self.url = url                    # the link that serves the bytes (after redirects)
        self.source_url = url             # the link we were given (state file identity)
        self.save_path = save_path
        self.part_path = save_path + ".part"
        self.state_path = save_path + ".vibe.json"
        self.connections = max(1, int(connections or 8))
        self.headers = dict(headers or {})
        self.on_progress = on_progress    # callback(downloaded, total, speed_bps)
        self.on_segments = on_segments    # callback(list of segment dicts)
        self.limiter = rate_limiter       # optional RateLimiter for a bandwidth cap
        # Dynamic segmentation: a finished connection steals the tail of a slow one.
        self.dynamic = bool(dynamic)

        self.total_size = 0
        self.downloaded = 0
        self.speed = 0.0
        self.ranges_ok = False
        self.etag = ""
        self._probe_etag = ""
        self.error = ""
        self.error_kind = ""
        self.allow_browser = bool(allow_browser)
        self.resolve_links = bool(resolve_links)
        self.resolved = None              # link_resolver.Resolved of the last probe
        self.referer = ""
        self.digest = None                # (algorithm, hex) published by the server
        self._session = None
        self._refreshes = 0
        self._refresh_lock = threading.Lock()
        self._last_modified = ""

        self.stop_event = None
        self.pause_event = None
        self.segments = []

        self._lock = threading.Lock()
        self._last_notify = 0.0
        self._last_save = 0.0
        self._last_err = ""
        self._range_fallback_done = False

    # ------------------------------------------------------------------ public
    def run(self, stop_event=None, pause_event=None):
        """Blocking. Returns (status, error_message)."""
        self.stop_event = stop_event or threading.Event()
        self.pause_event = pause_event or threading.Event()

        try:
            self._probe()
        except lr.LinkError as exc:
            self.error_kind = exc.kind
            if self.stop_event.is_set() or self.pause_event.is_set():
                return self._result_when_interrupted()
            return ERROR, exc.message
        except Exception as exc:                 # noqa: BLE001
            return ERROR, friendly_error(exc)

        if not self.total_size:
            return self._run_single()

        if self.ranges_ok and self.total_size >= MIN_PARALLEL_SIZE:
            return self._run_parallel()

        return self._run_single()

    # ------------------------------------------------------------------ helpers
    @property
    def session(self):
        """One HTTP session for the whole download: the cookies every redirect
        sets stay with all connections, and connections are reused."""
        if self._session is None:
            self._session = lr.make_session(self.headers, self.source_url)
        return self._session

    def _headers(self):
        """Per-request headers (User-Agent, cookies... live in the session)."""
        headers = {"Accept-Encoding": "identity"}
        if self.referer:
            headers["Referer"] = self.referer
        return headers

    def _validator(self):
        """If-Range value: a strong ETag, else Last-Modified."""
        if self._probe_etag and not self._probe_etag.strip().startswith("W/"):
            return self._probe_etag
        return self._last_modified

    def _probe(self):
        """Follow redirects / landing pages to the real file, then read its size
        and whether the server accepts byte ranges."""
        if not self.resolve_links:
            self._probe_plain()
            return
        result, _session = lr.resolve(self.source_url, self.headers, session=self.session,
                                      allow_browser=self.allow_browser,
                                      stop_event=self.stop_event)
        self._apply_resolved(result)

    def _apply_resolved(self, result):
        self.resolved = result
        self.url = result.url or self.source_url
        self.referer = result.referer or self.referer
        self.total_size = result.size
        self.ranges_ok = bool(result.ranges and result.size)
        self._probe_etag = result.etag
        self._last_modified = result.last_modified
        self.etag = result.etag or result.last_modified or ""
        self.digest = result.digest
        self._accept_ranges = result.headers.get("Accept-Ranges", "") if result.headers else ""
        self._content_type = result.ctype

    def _probe_plain(self):
        headers = self._headers()
        headers["Range"] = "bytes=0-0"
        with self.session.get(self.url, headers=headers, stream=True,
                              timeout=(15, 30), allow_redirects=True) as resp:
            if resp.status_code >= 400:
                raise lr.classify_http(resp.status_code, resp.url, "", resp.headers)
            result = lr.Resolved()
            lr._fill(result, resp)               # noqa: SLF001
            self._apply_resolved(result)

    def _refresh_link(self, seen_url):
        """A connection got 401/403/410: the CDN token behind the redirect may
        have expired. Ask the original link again for a fresh one (twice max).
        True when self.url changed."""
        with self._refresh_lock:
            if self.url != seen_url:
                return True                      # another connection already refreshed
            if self._refreshes >= 2 or self.source_url == self.url and not (
                    self.resolved and self.resolved.via_page):
                return False
            self._refreshes += 1
            try:
                result, _session = lr.resolve(self.source_url, self.headers,
                                              session=self.session,
                                              allow_browser=False,
                                              stop_event=self.stop_event)
            except Exception:                    # noqa: BLE001
                return False
            if result.size and self.total_size and result.size != self.total_size:
                return False                     # a different file now
            if (self._probe_etag and result.etag
                    and result.etag != self._probe_etag):
                return False
            self.url = result.url
            return True

    # --------------------------------------------------------------- state file
    def _load_state(self):
        if not os.path.exists(self.state_path):
            return None
        try:
            with open(self.state_path, "r", encoding="utf-8") as handle:
                state = json.load(handle)
        except Exception:                        # noqa: BLE001
            return None

        if state.get("url") not in (self.source_url, self.url):
            return None
        if int(state.get("size", -1)) != self.total_size:
            return None
        if self.etag and state.get("etag") and state["etag"] != self.etag:
            return None                       # file changed on the server
        return state

    def _save_state(self):
        if not self.segments:
            return
        state = {
            "url": self.source_url,
            "final_url": self.url,
            "size": self.total_size,
            "etag": self.etag,
            "connections": len(self.segments),
            "segments": [
                {"start": seg.start, "end": seg.end, "done": seg.done}
                for seg in self.segments
            ],
            "saved_at": time.time(),
        }
        try:
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(state, handle)
            os.replace(tmp, self.state_path)
        except Exception:                        # noqa: BLE001
            pass

    def _delete_state(self):
        for path in (self.state_path, self.state_path + ".tmp"):
            try:
                os.remove(path)
            except OSError:
                pass

    def _verify_checksum(self):
        """'' when the file matches the checksum the server published (or none)."""
        if not self.digest or not os.path.exists(self.part_path):
            return ""
        algorithm, expected = self.digest
        try:
            digest = hashlib.new(algorithm)
            with open(self.part_path, "rb") as handle:
                for block in iter(lambda: handle.read(4 * 1024 * 1024), b""):
                    if self._interrupted():
                        return ""
                    digest.update(block)
        except (OSError, ValueError):
            return ""
        if digest.hexdigest().lower() != expected.lower():
            return (f"The downloaded file is damaged: its {algorithm.upper()} checksum "
                    "does not match the one the site published. Press Start to "
                    "download it again.")
        return ""

    def _finish(self):
        """Check the checksum, then move .part -> final file."""
        problem = self._verify_checksum()
        if problem:
            for path in (self.part_path,):
                try:
                    os.remove(path)
                except OSError:
                    pass
            self._delete_state()
            self.downloaded = 0
            self._notify(force=True)
            return ERROR, problem
        try:
            if os.path.exists(self.part_path):
                os.replace(self.part_path, self.save_path)
            self._delete_state()
        except OSError as exc:
            return ERROR, friendly_error(exc)
        self.downloaded = self.total_size or self.downloaded
        self._notify(force=True)
        return COMPLETED, ""

    def _notify(self, force=False):
        now = time.time()
        if not force and now - self._last_notify < 0.2:
            return
        self._last_notify = now
        if self.on_progress:
            try:
                self.on_progress(self.downloaded, self.total_size, int(self.speed))
            except Exception:                    # noqa: BLE001
                pass
        if self.on_segments:
            try:
                self.on_segments(self.segment_snapshot())
            except Exception:                    # noqa: BLE001
                pass

    def segment_snapshot(self):
        """Ranges the progress window draws. Safe to call from the UI thread."""
        with self._lock:
            out = []
            for seg in self.segments:
                length = seg.length
                out.append({
                    "index": seg.index,
                    "start": seg.start,
                    "end": seg.end,
                    "done": seg.done,
                    "complete": seg.complete,
                    "ratio": (seg.done / length) if length else 1.0,
                })
            return out

    def _interrupted(self):
        return (self.stop_event.is_set() or self.pause_event.is_set())

    def _result_when_interrupted(self):
        if self.stop_event.is_set():
            return STOPPED, ""
        return PAUSED, ""

    # ------------------------------------------------------------------ parallel
    def _run_parallel(self):
        state = self._load_state()
        connections = self.connections
        if state:
            try:
                connections = max(1, int(state.get("connections") or connections))
            except (TypeError, ValueError):
                connections = self.connections
        connections = max(1, min(connections, MAX_CONNECTIONS,
                                 max(1, self.total_size // MIN_SEGMENT_SIZE)))

        # Make sure the .part file is exactly the size of the final file.
        try:
            os.makedirs(os.path.dirname(self.part_path) or ".", exist_ok=True)
            with open(self.part_path, "a+b") as handle:
                handle.truncate(self.total_size)
        except OSError as exc:
            return ERROR, friendly_error(exc)

        saved = (state or {}).get("segments") or []
        self.segments = self._segments_from_state(saved, connections)
        # Write the state file at once: it marks the .part as a pre-allocated
        # multi-connection file even if the app is killed in the first seconds.
        self._save_state()
        self._last_save = time.time()

        self.downloaded = sum(seg.done for seg in self.segments)
        self._notify(force=True)

        threads = []
        for seg in list(self.segments):
            if not seg.complete:
                self._spawn_segment(seg, threads)

        last_time = time.time()
        last_bytes = self.downloaded
        while (any(thread.is_alive() for thread in threads)
               or self._recover_refused(threads)):
            if self._interrupted():
                break
            time.sleep(0.2)
            now = time.time()
            elapsed = now - last_time
            if elapsed >= 0.5:
                measured = (self.downloaded - last_bytes) / elapsed
                self.speed = (measured if self.speed <= 0
                              else self.speed * 0.6 + measured * 0.4)
                last_time, last_bytes = now, self.downloaded
                self._notify(force=True)
            if now - self._last_save >= 2:
                self._save_state()
                self._last_save = now
            self._recover_refused(threads)
            self._rebalance(threads)

        for thread in threads:
            thread.join(timeout=5)

        self._save_state()
        self.speed = 0
        self._notify(force=True)

        errors = [seg.error for seg in self.segments if seg.error]
        if errors and not self._interrupted() and not self._range_fallback_done:
            if any("range" in str(err).lower() for err in errors):
                # Server lied about range support - restart as one stream.
                self._range_fallback_done = True
                try:
                    os.remove(self.part_path)
                except OSError:
                    pass
                self._delete_state()
                self.downloaded = 0
                self.segments = []
                self.speed = 0
                return self._run_single()

        if all(seg.complete for seg in self.segments):
            return self._finish()

        if self._interrupted():
            return self._result_when_interrupted()

        return ERROR, (friendly_error(errors[0]) if errors
                       else "Download stopped unexpectedly")

    def _segments_from_state(self, saved, connections):
        """Restore exact ranges (including stolen tails) or rebuild equal splits."""
        restored = []
        if saved and isinstance(saved[0], dict):
            for index, item in enumerate(saved):
                try:
                    start = int(item["start"])
                    end = int(item["end"])
                    done = int(item.get("done") or 0)
                except (KeyError, TypeError, ValueError):
                    restored = []
                    break
                if end < start or start < 0 or end >= self.total_size:
                    restored = []
                    break
                seg = Segment(start, end, index)
                seg.done = max(0, min(done, seg.length))
                if seg.done >= seg.length:
                    seg.done = seg.length
                    seg.complete = True
                restored.append(seg)
            if restored and restored[0].start == 0 and restored[-1].end == self.total_size - 1:
                return restored

        segment_size = self.total_size // connections
        segments = []
        for index in range(connections):
            start = index * segment_size
            end = (self.total_size - 1 if index == connections - 1
                   else (index + 1) * segment_size - 1)
            seg = Segment(start, end, index)
            if index < len(saved) and not isinstance(saved[index], dict):
                try:
                    seg.done = max(0, min(int(saved[index]), seg.length))
                except (TypeError, ValueError):
                    seg.done = 0
            if seg.done >= seg.length:
                seg.done = seg.length
                seg.complete = True
            segments.append(seg)
        return segments

    def _spawn_segment(self, seg, threads):
        thread = threading.Thread(target=self._segment_worker, args=(seg,),
                                  daemon=True)
        seg.thread = thread
        thread.start()
        threads.append(thread)

    # Many servers allow only N connections per client and refuse the rest
    # with 403 / 429 / 503. That must not fail the whole file: use fewer
    # connections and give the refused ranges to whichever connection frees up.
    REFUSED = ("HTTP 403", "HTTP 429", "HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504")
    MAX_SEGMENT_RETRIES = 5

    def _recover_refused(self, threads):
        """Restart refused segments when a slot is free. True while any is waiting."""
        if self._interrupted():
            return False
        alive = [seg for seg in self.segments
                 if getattr(seg, "thread", None) is not None and seg.thread.is_alive()]
        waiting = []
        for seg in self.segments:
            if seg.complete or not seg.error or seg in alive:
                continue
            if not any(code in str(seg.error) for code in self.REFUSED):
                continue
            if seg.retries >= self.MAX_SEGMENT_RETRIES:
                continue
            # only worth it if the server does serve this file to *some* connection
            served = any(other.done > 0 for other in self.segments if other is not seg)
            if not served and seg.done == 0:
                continue
            waiting.append(seg)
        if not waiting:
            return False
        if alive:
            # the server said "too many": stay at the number it accepts
            self.connections = max(1, min(self.connections, len(alive)))
        now = time.time()
        free = self.connections - len(alive)
        for seg in waiting:
            if free <= 0:
                break
            if now < seg.retry_at:
                continue
            seg.retries += 1
            seg.retry_at = now + min(2 * seg.retries, 8)
            seg.error = None
            self._spawn_segment(seg, threads)
            free -= 1
        return True

    def _rebalance(self, threads):
        """Give a free connection the unfinished tail of the slowest segment."""
        if not self.dynamic or self._interrupted():
            return
        if len(self.segments) >= MAX_CONNECTIONS:
            return
        alive = sum(1 for thread in threads if thread.is_alive())
        if alive >= self.connections:
            return
        stolen = self._steal_tail()
        if stolen is not None:
            self._spawn_segment(stolen, threads)

    def _steal_tail(self):
        """Split the fattest in-flight segment. Ranges never overlap."""
        with self._lock:
            candidates = []
            for seg in self.segments:
                if seg.complete or seg.error:
                    continue
                remaining = seg.length - seg.done
                if remaining > STEAL_MIN * 2:
                    candidates.append(seg)
            if not candidates:
                return None
            victim = max(candidates, key=lambda seg: seg.length - seg.done)
            cursor = victim.start + victim.done
            split_at = cursor + max(STEAL_MIN, (victim.end - cursor) // 2)
            if victim.end - split_at < STEAL_MIN:
                return None
            old_end = victim.end
            victim.end = split_at
            stolen = Segment(split_at + 1, old_end, len(self.segments))
            self.segments.append(stolen)
            return stolen

    def _segment_worker(self, seg):
        attempts = 0
        while not self._interrupted():
            with self._lock:
                if seg.done >= seg.length:
                    seg.complete = True
                    return
                start = seg.start + seg.done
                requested_end = seg.end
            if attempts >= 4:
                seg.error = self._last_err or "Connection failed"
                return
            headers = self._headers()
            headers["Range"] = f"bytes={start}-{requested_end}"
            if self._validator():
                headers["If-Range"] = self._validator()
            url = self.url
            try:
                with self.session.get(url, headers=headers, stream=True,
                                      timeout=(15, 30), allow_redirects=True) as resp:
                    if resp.status_code in (401, 403, 410) and self._refresh_link(url):
                        continue                 # fresh CDN link: same range again
                    if resp.status_code != 206:
                        if resp.status_code in (200, 416):
                            # Range was ignored or rejected; the coordinator will
                            # safely restart as a single stream instead of keeping
                            # a possibly corrupt partially-written file.
                            seg.error = f"range-not-supported (HTTP {resp.status_code})"
                            return
                        if resp.status_code in (429, 500, 502, 503, 504):
                            attempts += 1
                            if attempts < 4 and not self._interrupted():
                                time.sleep(min(2 * attempts, 6))
                                continue
                        # Preserve useful HTTP errors rather than misclassifying
                        # access/rate/server errors as a range limitation.
                        seg.error = f"HTTP {resp.status_code}"
                        return

                    response_etag = resp.headers.get("ETag", "")
                    if (self._probe_etag and response_etag
                            and response_etag != self._probe_etag):
                        seg.error = "range-response-mismatch (ETag changed)"
                        return

                    content_range = resp.headers.get("Content-Range", "")
                    range_match = re.match(
                        r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$",
                        content_range.strip(), re.IGNORECASE)
                    if not range_match:
                        seg.error = "range-response-mismatch (missing Content-Range)"
                        return
                    response_start, response_end = int(range_match.group(1)), int(range_match.group(2))
                    response_total = range_match.group(3)
                    if response_start != start or response_end > requested_end:
                        seg.error = "range-response-mismatch (unexpected byte offsets)"
                        return
                    if (self.total_size and response_total != "*"
                            and int(response_total) != self.total_size):
                        seg.error = "range-response-mismatch (file size changed)"
                        return

                    with open(self.part_path, "r+b") as handle:
                        handle.seek(start)
                        finished = False
                        for chunk in resp.iter_content(CHUNK_SIZE):
                            if self._interrupted():
                                return
                            if not chunk:
                                continue
                            with self._lock:
                                remaining = seg.length - seg.done
                                if remaining <= 0:
                                    finished = True
                                    break
                                if len(chunk) > remaining:
                                    chunk = chunk[:remaining]
                                handle.seek(seg.start + seg.done)
                                handle.write(chunk)
                                seg.done += len(chunk)
                                self.downloaded += len(chunk)
                                finished = seg.done >= seg.length
                            if self.limiter:
                                self.limiter.throttle(len(chunk))
                            if finished:
                                break
            except Exception as exc:             # noqa: BLE001
                self._last_err = friendly_error(exc)
                attempts += 1
                if self._interrupted():
                    return
                time.sleep(min(2 * attempts, 6))
                continue

            attempts = 0
            with self._lock:
                if seg.done >= seg.length:
                    seg.complete = True
                    return

    # -------------------------------------------------------------------- single
    def _run_single(self):
        """One connection. Reconnects after a dropped connection (with back-off)
        and continues from the last byte when the server accepts ranges."""
        try:
            os.makedirs(os.path.dirname(self.part_path) or ".", exist_ok=True)
        except OSError as exc:
            return ERROR, friendly_error(exc)

        if os.path.exists(self.state_path):
            # The .part came from a multi-connection run: it is pre-allocated to the
            # full size with holes, so its length says nothing about progress.
            # Resuming from it as one stream would "complete" a corrupt file.
            try:
                os.remove(self.part_path)
            except OSError:
                pass
            self._delete_state()

        attempts = 0
        last_error = ""
        while True:
            status, error, progressed = self._single_pass()
            if status is not None:
                return status, error
            last_error = error
            if self._interrupted():
                return self._result_when_interrupted()
            attempts = 0 if progressed else attempts + 1
            if attempts >= SINGLE_RETRIES:
                return ERROR, last_error or "Connection closed before the file finished"
            delay = min(1.5 * (2 ** attempts), 20)
            end = time.time() + delay
            while time.time() < end:
                if self._interrupted():
                    return self._result_when_interrupted()
                time.sleep(0.1)

    def _single_pass(self):
        """(status, error, progressed). status None = retry after a short wait."""
        offset = 0
        if os.path.exists(self.part_path):
            offset = os.path.getsize(self.part_path)
            if self.total_size:
                offset = min(offset, self.total_size)

        if self.total_size and offset >= self.total_size:
            status, error = self._finish()
            return status, error, False

        headers = self._headers()
        if offset:
            headers["Range"] = f"bytes={offset}-"
            if self._validator():
                headers["If-Range"] = self._validator()

        url = self.url
        try:
            resp = self.session.get(url, headers=headers, stream=True,
                                    timeout=(15, 30), allow_redirects=True)
        except Exception as exc:                 # noqa: BLE001
            return None, friendly_error(exc), False

        if resp.status_code in (401, 403, 410) and self._refresh_link(url):
            resp.close()
            return None, "", True
        if resp.status_code == 416 and offset:
            # our .part is longer than the file: start again
            resp.close()
            self._truncate_part()
            return None, "", True
        if resp.status_code not in (200, 206):
            code = resp.status_code
            resp.close()
            if code in (408, 429, 500, 502, 503, 504):
                return None, f"Server returned HTTP {code}", False
            problem = lr.classify_http(code, url, "", resp.headers)
            return ERROR, (problem.message if problem else f"Server returned HTTP {code}"), False

        if offset and resp.status_code == 200:
            # Server ignored our Range header (or the file changed) -> from scratch.
            offset = 0
        encoded = (resp.headers.get("Content-Encoding") or "identity").lower() != "identity"

        if not self.total_size and not encoded:
            if resp.status_code == 206:
                match = re.search(r"/\s*(\d+)\s*$", resp.headers.get("Content-Range", ""))
                if match:
                    self.total_size = int(match.group(1))
            else:
                length = resp.headers.get("Content-Length")
                if length and length.isdigit():
                    self.total_size = int(length)
        if resp.status_code == 206 and not encoded:
            self.ranges_ok = True

        mode = "r+b" if offset else "wb"
        self.downloaded = offset
        self._notify(force=True)

        last_time = time.time()
        last_bytes = self.downloaded
        progressed = False
        try:
            with open(self.part_path, mode) as handle:
                if offset:
                    handle.seek(offset)
                    handle.truncate()
                for chunk in resp.iter_content(CHUNK_SIZE):
                    if self._interrupted():
                        resp.close()
                        self.speed = 0
                        self._notify(force=True)
                        return (*self._result_when_interrupted(), progressed)
                    if not chunk:
                        continue
                    handle.write(chunk)
                    progressed = True
                    self.downloaded += len(chunk)
                    if self.limiter:
                        self.limiter.throttle(len(chunk))

                    now = time.time()
                    if now - last_time >= 0.5:
                        measured = (self.downloaded - last_bytes) / (now - last_time)
                        self.speed = (measured if self.speed <= 0
                                      else self.speed * 0.6 + measured * 0.4)
                        last_time, last_bytes = now, self.downloaded
                        self._notify(force=True)
        except Exception as exc:                 # noqa: BLE001
            self.speed = 0
            if self._interrupted():
                return (*self._result_when_interrupted(), progressed)
            if not self.ranges_ok:
                self._truncate_part()           # can't continue mid-file: start over
            return None, friendly_error(exc), progressed
        finally:
            try:
                resp.close()
            except Exception:                    # noqa: BLE001
                pass

        self.speed = 0
        if self._interrupted():
            return (*self._result_when_interrupted(), progressed)

        if self.total_size and self.downloaded < self.total_size:
            self._notify(force=True)
            if not self.ranges_ok:
                self._truncate_part()
            return None, "Connection closed before the file finished", progressed

        status, error = self._finish()
        return status, error, progressed

    def _truncate_part(self):
        try:
            with open(self.part_path, "wb"):
                pass
        except OSError:
            pass
        self.downloaded = 0
