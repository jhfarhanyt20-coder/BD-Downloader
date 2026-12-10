"""yt-dlp update when GitHub's API rate-limits "yt-dlp -U"."""

import os
import subprocess
import tempfile
import time
import unittest
from unittest import mock

import yt_helper


def _failed_dash_u(*_args, **_kwargs):
    return subprocess.CompletedProcess(
        [], 100, "", "ERROR: Unable to obtain version info (HTTP Error 403: rate limit exceeded)")


class YtDlpUpdateTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="bd-ytdlp-")
        self.exe = os.path.join(self.folder, "yt-dlp.exe")
        with open(self.exe, "wb") as handle:
            handle.write(b"MZ" + b"\0" * 10)

    def patches(self, current, latest, secure=(True, "ok")):
        return [
            mock.patch.object(yt_helper, "ensure_ytdlp", return_value=self.exe),
            mock.patch.object(yt_helper, "ytdlp_version", return_value=current),
            mock.patch.object(yt_helper.subprocess, "run", side_effect=_failed_dash_u),
            mock.patch.object(yt_helper, "latest_ytdlp_version", return_value=latest),
            mock.patch.object(yt_helper, "update_ytdlp_secure", return_value=secure),
        ]

    def run_update(self, *args, **kwargs):
        patchers = self.patches(*args, **kwargs)
        mocks = [p.start() for p in patchers]
        self.addCleanup(lambda: [p.stop() for p in patchers])
        return yt_helper.update_ytdlp(), mocks[-1]

    def test_rate_limit_but_already_latest_is_success(self):
        (ok, message), secure = self.run_update("2026.12.06", "2026.12.06")
        self.assertTrue(ok)
        self.assertIn("up to date", message)
        secure.assert_not_called()

    def test_rate_limit_with_newer_release_downloads_it(self):
        (ok, message), secure = self.run_update("2026.10.26", "2026.12.06")
        self.assertTrue(ok, message)
        secure.assert_called_once()

    def test_offline_gives_plain_message(self):
        (ok, message), _secure = self.run_update("2026.10.26", "")
        self.assertFalse(ok)
        self.assertIn("GitHub is limiting", message)
        self.assertNotIn("ERROR:", message)

    def test_newest_copy_wins(self):
        installed = tempfile.mkdtemp(prefix="bd-inst-")
        data = tempfile.mkdtemp(prefix="bd-data-")
        old = os.path.join(installed, "yt-dlp.exe")
        new = os.path.join(data, "yt-dlp.exe")
        for path in (old, new):
            with open(path, "wb") as handle:
                handle.write(b"MZ")
        now = time.time()
        os.utime(old, (now - 1000, now - 1000))
        with mock.patch.object(yt_helper, "installed_dir", return_value=installed), \
                mock.patch.object(yt_helper, "app_data_dir", return_value=data), \
                mock.patch.object(yt_helper, "resource_dir", return_value=installed):
            self.assertEqual(yt_helper.find_ytdlp(), new)
            os.utime(old, (now + 1000, now + 1000))   # an app update installed a newer one
            self.assertEqual(yt_helper.find_ytdlp(), old)


if __name__ == "__main__":
    unittest.main()
