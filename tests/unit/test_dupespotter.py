import os
import tempfile
import unittest
from unittest import mock

from tests.unit import _stubs  # noqa: F401
from libgrabsite import dupespotter


class LowerEscapesTests(unittest.TestCase):
    def test_no_percent_unchanged(self):
        self.assertEqual(dupespotter.lower_escapes(b"abc"), b"abc")

    def test_lowercases_only_escapes(self):
        self.assertEqual(dupespotter.lower_escapes(b"A%2FB%3A"), b"A%2fB%3a")

    def test_requires_bytes(self):
        with self.assertRaises(AssertionError):
            dupespotter.lower_escapes("str")


class KillPathTests(unittest.TestCase):
    def test_removes_plain_path(self):
        self.assertEqual(dupespotter.kill_path("foo/bar", b"x foo/bar y"), b"x  y")

    def test_removes_escaped_slash_variant(self):
        self.assertNotIn(b"foo", dupespotter.kill_path("foo/bar", b'{"u":"foo\\/bar"}'))

    def test_removes_quote_plus_variant(self):
        self.assertNotIn(b"foo", dupespotter.kill_path("foo/bar", b"u=foo%2Fbar"))


class ProcessBodyTests(unittest.TestCase):
    URL = "http://example.com/some/long/path"

    def test_requires_bytes(self):
        with self.assertRaises(AssertionError):
            dupespotter.process_body("text", self.URL)

    def test_plain_body_unchanged(self):
        self.assertEqual(
            dupespotter.process_body(b"<p>hello world</p>", self.URL),
            b"<p>hello world</p>",
        )

    def test_html_comments_stripped(self):
        a = dupespotter.process_body(b"<p>x</p><!-- generated in 0.12s -->", self.URL)
        b = dupespotter.process_body(b"<p>x</p><!-- generated in 0.98s -->", self.URL)
        self.assertEqual(a, b)

    def test_long_hex_tokens_stripped(self):
        a = dupespotter.process_body(b"<p>x</p> 1234567890abcdef", self.URL)
        b = dupespotter.process_body(b"<p>x</p> fedcba0987654321", self.URL)
        self.assertEqual(a, b)

    def test_hidden_inputs_stripped(self):
        a = dupespotter.process_body(
            b'<input type="hidden" name="t" value="1">hi', self.URL
        )
        b = dupespotter.process_body(
            b'<input type="hidden" name="t" value="2">hi', self.URL
        )
        self.assertEqual(a, b)

    def test_own_url_path_removed(self):
        a = dupespotter.process_body(b"<a href='/some/long/path'>x</a>", self.URL)
        self.assertNotIn(b"some/long/path", a)

    def test_different_content_stays_different(self):
        a = dupespotter.process_body(b"<p>first page</p>", self.URL)
        b = dupespotter.process_body(b"<p>second page</p>", self.URL)
        self.assertNotEqual(a, b)

    def test_drupal_settings_stripped(self):
        body = b'Drupal jQuery.extend(Drupal.settings, {"a":"%s"});<p>x</p>'
        a = dupespotter.process_body(body % b"one", self.URL)
        b = dupespotter.process_body(body % b"two", self.URL)
        self.assertEqual(a, b)

    def test_canonical_link_stripped(self):
        a = dupespotter.process_body(
            b'<link rel="canonical" href="http://a/1" />x', self.URL
        )
        b = dupespotter.process_body(
            b'<link rel="canonical" href="http://a/2" />x', self.URL
        )
        self.assertEqual(a, b)


class UserAgentTests(unittest.TestCase):
    def test_is_current_windows_chrome_format(self):
        # Chrome freezes the minor version fields to .0.0.0 in its UA string,
        # so only the major version needs updating.  The Safari token is not
        # pinned; only its shape is checked.
        ua = dupespotter.UA
        self.assertTrue(ua.startswith("Mozilla/5.0 (Windows NT 10.0; Win64; x64)"), ua)
        self.assertRegex(ua, r" Chrome/\d+\.0\.0\.0 Safari/\d+(\.\d+)+$")
        major = int(ua.split(" Chrome/")[1].split(".")[0])
        self.assertGreaterEqual(major, 158)


class Md5UrlTests(unittest.TestCase):
    def test_known_value(self):
        self.assertEqual(dupespotter.md5_url("a"), "0cc175b9c0f1b6a831c399e269772661")


class GetBodyTests(unittest.TestCase):
    """get_body caches only downloads that wget completed."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = mock.patch.object(dupespotter, "cache_dir", self._tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.url = "http://a.test/page"
        self.fname = dupespotter.get_cache_filename(self.url)

    def fake_wget(self, returncode, body):
        def run(argv, *args, **kwargs):
            out = argv[argv.index("-O") + 1]
            with open(out, "wb") as f:
                f.write(body)
            return returncode

        return mock.patch.object(dupespotter.subprocess, "call", side_effect=run)

    def test_network_failure_is_not_cached(self):
        with self.fake_wget(4, b""):
            with self.assertRaises(RuntimeError):
                dupespotter.get_body(self.url)
        self.assertFalse(os.path.exists(self.fname))
        self.assertFalse(os.path.exists(self.fname + ".info.json"))

        # The next call tries the download again instead of returning a cached empty body.
        with self.fake_wget(0, b"<html>ok</html>") as call:
            self.assertEqual(dupespotter.get_body(self.url), b"<html>ok</html>")
        self.assertEqual(call.call_count, 1)

    def test_error_page_body_is_kept(self):
        # wget --content-on-error saves an HTTP error page; that body is wanted.
        with self.fake_wget(8, b"<h1>404</h1>"):
            self.assertEqual(dupespotter.get_body(self.url), b"<h1>404</h1>")
        with self.fake_wget(0, b"unused") as call:
            self.assertEqual(dupespotter.get_body(self.url), b"<h1>404</h1>")
        self.assertEqual(call.call_count, 0)

    def test_successful_download_is_cached(self):
        with self.fake_wget(0, b"body"):
            self.assertEqual(dupespotter.get_body(self.url), b"body")
        with self.fake_wget(0, b"unused") as call:
            self.assertEqual(dupespotter.get_body(self.url), b"body")
        self.assertEqual(call.call_count, 0)


if __name__ == "__main__":
    unittest.main()


class WgetArgumentTests(unittest.TestCase):
    """The URL must follow an end-of-options marker so wget never reads it as an option."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        patcher = mock.patch.object(dupespotter, "cache_dir", self._tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.url = "http://a.test/page"

    def test_url_comes_after_an_end_of_options_marker(self):
        seen = {}

        def run(argv, *args, **kwargs):
            seen["argv"] = list(argv)
            with open(argv[argv.index("-O") + 1], "wb") as f:
                f.write(b"ok")
            return 0

        with mock.patch.object(dupespotter.subprocess, "call", side_effect=run):
            dupespotter.get_body(self.url)
        self.assertEqual(seen["argv"][-2:], ["--", self.url])
