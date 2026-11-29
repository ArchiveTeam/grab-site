import contextlib
import sqlite3
import re
import re2
import os
import sys
import time
import signal
import posixpath
import random
import functools
import asyncio
import logging
import urllib.parse

from wpull.application.hook import Actions
from wpull.application.plugin import WpullPlugin, PluginFunctions, hook, event
from wpull.pipeline.app import AppSession
from wpull.pipeline.item import URLRecord
from wpull.pipeline.session import ItemSession
from wpull.url import URLInfo

from libgrabsite import wpull_tweaks, dashboard_client, parse_ports
import libgrabsite

# Named under "libgrabsite" explicitly: wpull loads this file as a plugin script, so
# __name__ would be just "wpull_hooks", and the console handlers set up by
# configure_logging() (on the "libgrabsite" logger) would miss the crawl's progress lines.
logger = logging.getLogger("libgrabsite.wpull_hooks")


def working_dir():
    # Read on every call rather than at import, so importing this module does
    # not require the environment and tests can point it elsewhere.
    return os.environ["GRAB_SITE_WORKING_DIR"]


def cf(fname):
    return os.path.join(working_dir(), fname)


def split_url_lines(text):
    """Return the non-blank lines of text, stripped."""
    return [line.strip() for line in text.splitlines() if line.strip()]


def start_netlocs(urls):
    """Return the set of non-empty hostnames of urls."""
    # An empty netloc would expand {any_start_netloc} into a pattern that
    # matches every URL without a host, so leave those out.
    netlocs = (urllib.parse.urlparse(url).netloc for url in urls)
    return {netloc for netloc in netlocs if netloc}


def read_start_urls():
    """Return the crawl's start URLs, without blank entries.

    A START_URL crawl records its URLs in all_start_urls. An --input-file crawl
    records none there, so its URLs come from the copy of the input file in the DIR.
    """
    with open(cf("all_start_urls"), encoding="utf-8") as f:
        urls = split_url_lines(f.read())
    if not urls and os.path.exists(cf("input_file")):
        with open(cf("input_file"), encoding="utf-8") as f:
            urls = split_url_lines(f.read())
    return urls


def re_compile(regexp):
    # Validate with re first, because re2 may be more prone to segfaulting on
    # bad regexps, and because re returns useful errors.
    return _re2_or_re(regexp, re.compile(regexp))


def _re2_or_re(regexp, plain):
    """Compile regexp with re2, falling back to plain (its re.compile result).

    plain must already be a successful re.compile(regexp).
    """
    try:
        return re2.compile(regexp)
    except (re.error, re2.error):
        # Regular expressions with lookaround expressions cannot be compiled with
        # re2, so on error use the re version.
        return plain


def _can_join(pattern):
    """Return True if pattern still compiles when wrapped as one alternative.

    Inline global flags such as (?i) must be at the start of a regexp, so a
    pattern that starts with one is valid alone but not inside a larger
    alternation.
    """
    try:
        re.compile(f"(?:{pattern})")
    except re.error:
        return False
    return True


class CombinedRegexp:
    """Matches a URL if any of several ignore patterns matches it.

    It behaves like one big alternation, but each pattern is compiled on its own
    first. A bad pattern is listed in .rejected and left out, instead of breaking
    the whole set. Patterns that can't be joined safely are searched one by one:

    - patterns with capturing groups, because joining renumbers the groups and
      breaks numbered backreferences such as \\1;
    - patterns that don't compile inside an alternation, such as "(?i)foo".
    """

    def __init__(self, patterns):
        self.accepted = []  # patterns that compiled, in input order
        self.compiled = []  # (pattern, compiled regexp) for each accepted pattern
        self.rejected = []  # (pattern, error message)
        joinable = []  # (pattern, compiled regexp) that go into the joined regexp
        self._separate = []  # compiled regexps searched one at a time
        for pattern in patterns:
            try:
                plain = re.compile(pattern)
            except re.error as e:
                self.rejected.append((pattern, str(e)))
                continue
            rx = _re2_or_re(pattern, plain)
            self.accepted.append(pattern)
            self.compiled.append((pattern, rx))
            if plain.groups or not _can_join(pattern):
                self._separate.append(rx)
            else:
                joinable.append((pattern, rx))

        self._combined = None
        if joinable:
            joined = "|".join(f"(?:{pattern})" for pattern, _ in joinable)
            try:
                self._combined = re_compile(joined)
            except re.error:
                # Not expected, since each pattern was checked alone. Still
                # better to search them one at a time than to drop them.
                self._separate.extend(rx for _, rx in joinable)

    def search(self, url):
        if self._combined is not None:
            match = self._combined.search(url)
            if match:
                return match
        for rx in self._separate:
            match = rx.search(url)
            if match:
                return match
        return None


def compile_combined_regexp(patterns):
    """Return a CombinedRegexp for patterns. With no patterns it ignores nothing."""
    return CombinedRegexp(patterns)


def include_ignore_line(line):
    """True for a pattern line: not blank, and not a comment even when indented."""
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


ignore_sets_path = libgrabsite.IGNORE_SETS_DIR


def get_patterns_for_ignore_set(name: str):
    # Validate the name so it can't reach outside ignore_sets_path (e.g. "../x").
    libgrabsite.check_igset_name(name)
    with open(os.path.join(ignore_sets_path, name), "r", encoding="utf-8") as f:
        return f.read().strip("\n").split("\n")


def swallow_exception(f):
    @functools.wraps(f)
    def wrapper(*args, **kwargs):
        try:
            return f(*args, **kwargs)
        except Exception:
            logger.exception("Ignoring error in %s", f.__name__)

    return wrapper


CONTROL_FILE_CACHE_SEC = 1.5


def caching_decorator(f):
    cache = {}

    @functools.wraps(f)
    def wrapper(path):
        timestamp, val = cache.get(path, (-CONTROL_FILE_CACHE_SEC, None))
        if timestamp > (time.monotonic() - CONTROL_FILE_CACHE_SEC):
            # logger.debug("returning cached value %s %s", path, val)
            return val
        val = f(path)
        cache[path] = (time.monotonic(), val)
        # logger.debug("returning new value %s %s", path, val)
        return val

    wrapper.cache_clear = cache.clear
    return wrapper


def clear_file_caches():
    """Reset the cached stat/exists results (for tests and long-running processes)."""
    path_exists_with_cache.cache_clear()
    mtime_with_cache.cache_clear()


@caching_decorator
def path_exists_with_cache(path):
    return os.path.exists(path)


@caching_decorator
def mtime_with_cache(path):
    """Return the file's mtime, or None if it cannot be stat'ed (e.g. deleted)."""
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


class FileChangedWatcher(object):
    """Detects changes to a control file.

    has_changed() only reports; the new mtime is recorded by mark_seen(), which
    callers invoke after successfully parsing the file. A failed parse (e.g. a
    half-written file) is therefore retried on the next poll.
    """

    def __init__(self, fname):
        self.fname = fname
        # Use a bogus mtime so that has_changed() returns True
        # at least once
        self.last_mtime = -1
        self._pending_mtime = None
        self._last_failure = None

    def has_changed(self):
        now_mtime = mtime_with_cache(self.fname)
        if now_mtime is None:
            # Missing/unreadable file: nothing to parse.
            self._pending_mtime = None
            return False
        self._pending_mtime = now_mtime
        return now_mtime != self.last_mtime

    def mark_seen(self):
        if self._pending_mtime is not None:
            self.last_mtime = self._pending_mtime
            self._pending_mtime = None
            logger.info("Imported %s", self.fname)

    def report_failure(self, error):
        """Log a failed parse once per file state; the file is still retried on later polls.

        The same mtime and error repeat on every URL until the file is fixed, so
        only the first occurrence is logged.
        """
        key = (self._pending_mtime, repr(error))
        if key == self._last_failure:
            logger.debug("Still cannot read %s: %s", self.fname, error)
            return
        self._last_failure = key
        logger.error(
            "Could not read %s; keeping the previous value: %s",
            self.fname,
            error,
            exc_info=error,
        )


ICY_FIELD_PATTERN = re2.compile("(?i)^(icy-|ice-|x-audiocast-)")
ICY_VALUE_PATTERN = re2.compile("(?i)^icecast")


def find_icy_reason(response) -> str | None:
    """Return the ignore tag if the response looks like an Icecast/SHOUTcast stream.

    wpull's FTP responses have no HTTP status line or headers, so they never match.
    """
    if getattr(response, "version", None) == "ICY":
        return "[icy version]"
    fields = getattr(response, "fields", None)
    if fields is None:
        return None
    for field, value in fields.get_all():
        if ICY_FIELD_PATTERN.match(field):
            return "[icy field]"
        # Header names are case-insensitive (RFC 9110), so "server" must match too.
        if field.lower() == "server" and ICY_VALUE_PATTERN.match(value):
            return "[icy server]"
    return None


def _header(response, name):
    """Return the first value of header name, or None if it is absent.

    Header names are case-insensitive (RFC 9110), so the comparison lowercases.
    Responses without headers (FTP) have no header to find.
    """
    fields = getattr(response, "fields", None)
    if fields is None:
        return None
    for field, value in fields.get_all():
        if field.lower() == name:
            return value
    return None


def response_text(response) -> str:
    """Return the response's status text: the HTTP reason phrase, or the FTP reply text."""
    reason = getattr(response, "reason", None)
    if reason is not None:
        return reason
    reply = getattr(response, "reply", None)
    text = getattr(reply, "text", None)
    return text if text is not None else ""


def get_content_length(response) -> int:
    value = _header(response, "content-length")
    if value is None:
        return -1
    try:
        return int(value)
    except ValueError:
        return -1


def has_content_type_video(response) -> bool:
    value = _header(response, "content-type")
    return value is not None and value.lower().startswith("video/")


def response_status_code(response) -> int:
    statcode = 0

    try:
        # duck typing: assume the response is
        # wpull.protocol.http.request.Response
        statcode = response.status_code
    except (AttributeError, KeyError):
        pass

    try:
        # duck typing: assume the response is
        # wpull.protocol.ftp.request.Response
        statcode = response.reply.code
    except (AttributeError, KeyError):
        pass

    return statcode


# Excluded vob, mpeg, mpg, avi because they are not found on the general web
video_exts = set("webm mp4 m4v mkv ts 3gp 3g2 flv mov wmv ogv ogm".split(" "))


def has_video_ext(url: str) -> bool:
    # Only the path counts: the query string and fragment are not part of the
    # filename, and dots in the host or in directory names must be ignored.
    path = urllib.parse.urlparse(url).path
    ext = posixpath.splitext(path)[1]
    return ext[1:].lower() in video_exts


class GrabSitePlugin(WpullPlugin):
    # Defaults so accept_url works even if update_ignores never got to run
    # (or failed). Nothing is ignored until the ignore files load.
    combined_ignore_regexp = CombinedRegexp([])
    compiled_ignores = []
    _ws_dropping = False
    _scrapers_removed = False
    _scrape_restore_warned = False

    def activate(self):
        wpull_tweaks.activate(self.app_session)
        self.loop = asyncio.get_running_loop()
        self.enable_stdio_capture()
        self.add_signal_handlers()
        self.init_job_data()
        logger.info(
            "Starting crawl %s of %s", self.job_data["ident"], self.job_data["url"]
        )
        self.init_ws()
        self.setup_watchers()
        self.all_start_urls = set(read_start_urls())
        self.all_start_netlocs = start_netlocs(self.all_start_urls)
        self.open_skip_logs()
        self.update_ignores()
        super().activate()

    def open_skip_logs(self):
        # Append, so a resumed crawl keeps the entries the interrupted run wrote.
        self.skipped_videos = open(cf("skipped_videos"), "a", encoding="utf-8")
        self.skipped_max_content_length = open(
            cf("skipped_max_content_length"), "a", encoding="utf-8"
        )

    def enable_stdio_capture(self):
        self.real_stdout_write = sys.stdout.buffer.write
        self.real_stderr_write = sys.stderr.buffer.write
        sys.stdout.buffer.write = self.stdout_write_both
        sys.stderr.buffer.write = self.stderr_write_both

    def print_to_terminal(self, s):
        self.real_stdout_write((s + "\n").encode("utf-8"))
        sys.stdout.buffer.flush()

    def graceful_stop_callback(self):
        logger.info("SIGINT received; stopping after in-progress downloads")
        self.print_to_terminal(
            "\n^C detected, creating 'stop' file, please wait for exit..."
        )
        with open(cf("stop"), "wb") as _f:
            pass

    def forceful_stop_callback(self):
        # Stopping the event loop here would end wpull's run_until_complete() with
        # a RuntimeError, skipping its shutdown. Stopping wpull's application instead
        # lets the run finish: no new URLs are started, and each worker stops once its
        # in-flight request completes (so this can take as long as the read timeout).
        # The exit hook then runs as usual.
        logger.warning("SIGTERM received; stopping now")
        try:
            application = self.app_session.factory["Application"]
        except KeyError:
            # Without wpull's application object, fall back to the graceful stop.
            self.graceful_stop_callback()
            return
        application.stop()

    def add_signal_handlers(self):
        try:
            self.loop.add_signal_handler(signal.SIGINT, self.graceful_stop_callback)
            self.loop.add_signal_handler(signal.SIGTERM, self.forceful_stop_callback)
        except NotImplementedError:
            # Not supported on Windows
            pass

    def setup_watchers(self):
        self.watchers = {}
        for f in ["igsets", "ignores", "delay", "concurrency", "max_content_length"]:
            self.watchers[f] = FileChangedWatcher(cf(f))

    def put_ws_queue(self, obj):
        # The sender serializes later, while job_data keeps changing; copy it now
        # so each event carries the counters as they were when it happened.
        if "job_data" in obj:
            obj = {**obj, "job_data": dict(obj["job_data"])}
        try:
            self.ws_queue.put_nowait(obj)
        except asyncio.QueueFull:
            # The dashboard is slower than the crawl. Say so once, and set the flag
            # before logging: the log line is written to stderr, which comes back here.
            if not self._ws_dropping:
                self._ws_dropping = True
                logger.warning(
                    "Dashboard queue is full; dropping events until it has room"
                )
            return
        self._ws_dropping = False

    def stdout_write_both(self, message):
        assert isinstance(message, bytes), message
        try:
            self.real_stdout_write(message)
            self.put_ws_queue(
                {
                    "type": "stdout",
                    "job_data": self.job_data,
                    "message": message.decode("utf-8", errors="replace"),
                }
            )
        except Exception as e:
            self.real_stderr_write((str(e) + "\n").encode("utf-8"))

    def stderr_write_both(self, message):
        assert isinstance(message, bytes), message
        try:
            self.real_stderr_write(message)
            self.put_ws_queue(
                {
                    "type": "stderr",
                    "job_data": self.job_data,
                    "message": message.decode("utf-8", errors="replace"),
                }
            )
        except Exception as e:
            self.real_stderr_write((str(e) + "\n").encode("utf-8"))

    def count_pending_urls(self):
        """URLs left to do in wpull.db when resuming; 0 for a new crawl."""
        path = cf("wpull.db")
        if not os.path.isfile(path):
            return 0
        uri = "file:{}?mode=ro".format(urllib.parse.quote(os.path.abspath(path)))
        try:
            with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
                try:
                    row = conn.execute(
                        "SELECT COUNT(*) FROM queued_urls "
                        "WHERE status IN ('todo', 'in_progress')"
                    ).fetchone()
                except sqlite3.OperationalError:
                    row = conn.execute(
                        "SELECT COUNT(*) FROM urls "
                        "WHERE status IN ('todo', 'in_progress')"
                    ).fetchone()
            return int(row[0])
        except Exception:
            logger.warning("Could not count pending URLs in wpull.db", exc_info=True)
            return 0

    def init_job_data(self):
        with open(cf("id"), encoding="utf-8") as f:
            ident = f.read().strip()
        with open(cf("start_url"), encoding="utf-8") as f:
            start_url = f.read().strip()
        self.job_data = {
            "ident": ident,
            "url": start_url,
            "started_at": os.stat(cf("start_url")).st_mtime,
            # The counters below start at 0 in every process, so rates are
            # measured from here rather than from started_at.
            "resumed_at": time.time(),
            "max_content_length": -1,
            "suppress_ignore_reports": True,
            "video": True,
            "scrape": True,
            "concurrency": 2,
            "bytes_downloaded": 0,
            # URLs restored from wpull.db are dequeued without a queued_url event.
            "items_queued": self.count_pending_urls(),
            "items_downloaded": 0,
            "delay_min": 0,
            "delay_max": 0,
            "r1xx": 0,
            "r2xx": 0,
            "r3xx": 0,
            "r4xx": 0,
            "r5xx": 0,
            "runk": 0,
        }

    def init_ws(self):
        self.ws_queue = asyncio.Queue(maxsize=250)

        ws_host = os.environ.get("GRAB_SITE_HOST", "127.0.0.1")
        # An IPv6 address must be bracketed in a URL: ws://[::1]:29000.
        if ":" in ws_host and not ws_host.startswith("["):
            ws_host = f"[{ws_host}]"
        # GRAB_SITE_PORT may list several ports for gs-server; connect to the first.
        ws_port = parse_ports()[0]
        ws_url = f"ws://{ws_host}:{ws_port}"
        logger.debug("Dashboard target is %s", ws_url)

        self.loop.create_task(dashboard_client.sender(self, ws_url))

    def _apply_if_changed(self, name, apply):
        """Call apply(fname) when the named control file has changed.

        A file that fails to parse is not marked seen, so it is retried, but the
        failure is logged once per file state (see FileChangedWatcher.report_failure).
        """
        watcher = self.watchers[name]
        if not watcher.has_changed():
            return
        try:
            apply(watcher.fname)
        except Exception as e:
            watcher.report_failure(e)
            return
        watcher.mark_seen()

    def update_max_content_length(self):
        def apply(fname):
            with open(fname, "r", encoding="utf-8") as f:
                limit = int(f.read().strip())
            if limit < -1:
                raise ValueError(f"max_content_length must be >= -1, got {limit}")
            self.job_data["max_content_length"] = limit
            logger.info("Max content length set to %s", limit)

        self._apply_if_changed("max_content_length", apply)

    def update_delay(self):
        def apply(fname):
            with open(fname, "r", encoding="utf-8") as f:
                content = f.read()
            self.job_data["delay_min"], self.job_data["delay_max"] = (
                libgrabsite.parse_delay(content)
            )
            logger.info(
                "Delay set to %s-%s ms",
                self.job_data["delay_min"],
                self.job_data["delay_max"],
            )

        self._apply_if_changed("delay", apply)

    def update_concurrency(self):
        def apply(fname):
            with open(fname, "r", encoding="utf-8") as f:
                concurrency = int(f.read().strip())
            if concurrency < 1:
                logger.warning(
                    "Concurrency %s is below 1; using 1 instead", concurrency
                )
                concurrency = 1
            self.job_data["concurrency"] = concurrency
            logger.info("Concurrency set to %s", concurrency)
            self.app_session.factory["PipelineSeries"].concurrency = concurrency

        self._apply_if_changed("concurrency", apply)

    @property
    def stop_path(self):
        return cf("stop")

    def should_stop(self):
        return path_exists_with_cache(self.stop_path)

    def should_ignore_url(self, url, record_info):
        return self.combined_ignore_regexp.search(url)

    @property
    def igoff_path(self):
        return cf("igoff")

    def update_igoff(self):
        self.job_data["suppress_ignore_reports"] = path_exists_with_cache(
            self.igoff_path
        )

    @property
    def video_path(self):
        return cf("video")

    def update_video(self):
        self.job_data["video"] = path_exists_with_cache(self.video_path)

    @property
    def scrape_path(self):
        return cf("scrape")

    @swallow_exception
    def update_scrape(self):
        scrape = path_exists_with_cache(self.scrape_path)
        if scrape and self._scrapers_removed:
            # The scrapers were emptied when scraping was turned off, and cannot be
            # rebuilt here, so scraping stays off.
            if not self._scrape_restore_warned:
                self._scrape_restore_warned = True
                logger.warning(
                    "Scraping cannot be turned back on once it is off; "
                    "start a new crawl to scrape for new URLs"
                )
            scrape = False
        if scrape != self.job_data.get("scrape"):
            logger.info("Scraping for new URLs is %s", "on" if scrape else "off")
        self.job_data["scrape"] = scrape
        if not scrape and not self._scrapers_removed:
            # Empty the list of scrapers, which will stop scraping for new URLs
            # but still keep going through what is already in the queue.
            self.app_session.factory["DemuxDocumentScraper"]._document_scrapers = []
            self._scrapers_removed = True

    def update_ignores(self):
        # Check both (no short-circuit) so each records its pending mtime.
        igsets_changed = self.watchers["igsets"].has_changed()
        ignores_changed = self.watchers["ignores"].has_changed()
        if not (igsets_changed or ignores_changed):
            return

        try:
            self._rebuild_ignores()
        except Exception:
            # Keep the previous ignore set. This runs on every URL, so it must
            # not raise, and the files are marked seen below so the error is
            # logged once per change to them rather than once per URL.
            logger.exception("Could not load ignores; keeping the previous set")
        finally:
            self.watchers["igsets"].mark_seen()
            self.watchers["ignores"].mark_seen()

    def _rebuild_ignores(self):
        ignores = set()

        try:
            with open(cf("igsets"), "r", encoding="utf-8") as f:
                igset_names = libgrabsite.split_igsets(f.read())
        except OSError as e:
            # Still apply the user's own ignores file below.
            logger.error("Could not read igsets, using no ignore sets: %s", e)
            igset_names = []

        for name in igset_names:
            try:
                patterns = get_patterns_for_ignore_set(name)
            except (OSError, ValueError) as e:
                # Skip just this set; the others still apply.
                logger.error("Skipping ignore set %r: %s", name, e)
                continue
            for pattern in patterns:
                if include_ignore_line(pattern):
                    ignores.update(self.ignore_pattern_to_regexp_strings(pattern))

        with open(cf("ignores"), "r", encoding="utf-8") as f:
            lines = f.read().strip("\n").split("\n")
            for pattern in lines:
                if include_ignore_line(pattern):
                    ignores.update(self.ignore_pattern_to_regexp_strings(pattern))

        combined = compile_combined_regexp(sorted(ignores))
        for pattern, error in combined.rejected:
            logger.error("Skipping invalid ignore pattern %r: %s", pattern, error)

        self.print_to_terminal(f"Using these {len(combined.accepted)} ignores:")
        for ig in sorted(combined.accepted):
            self.print_to_terminal(f"\t{ig}")

        self.compiled_ignores = combined.compiled
        self.combined_ignore_regexp = combined

    def ignore_pattern_to_regexp_strings(self, pattern):
        if "{any_start_netloc}" not in pattern:
            return [pattern]

        return [
            pattern.replace("{any_start_netloc}", re.escape(netloc))
            for netloc in self.all_start_netlocs
        ]

    def get_specific_ignore_pattern(self, url):
        for pattern, regexp in self.compiled_ignores:
            if regexp.search(url):
                # We can't use regexp.pattern because that quickly causes segfaults
                return pattern

    @hook(PluginFunctions.accept_url)
    def accept_url(self, item_session: ItemSession, verdict: bool, reasons: dict):
        record_info = item_session.url_record
        url_info = item_session.request.url_info
        url = url_info.raw

        self.update_ignores()

        if url.startswith("data:"):
            # data: URLs aren't something you can grab, so drop them to avoid ignore
            # checking and ignore logging.
            return False

        # Don't apply ignores to any of the start URLs
        if url in self.all_start_urls:
            # Return original verdict instead of True to avoid infinite retries
            return verdict

        should_ignore = self.should_ignore_url(url, record_info)
        if should_ignore:
            if not self.job_data["suppress_ignore_reports"]:
                pattern = self.get_specific_ignore_pattern(url)
                self.maybe_log_ignore(url, pattern)
            return False

        # If we get here, none of our ignores apply. Return the original verdict.
        return verdict

    def handle_result(self, url_info, record_info, error_info, response):
        self.update_igoff()

        # response_body_size() returns None when the size is unknown (and
        # response is None for errors raised before any response arrived).
        self.job_data["bytes_downloaded"] += (
            wpull_tweaks.response_body_size(response) or 0
        )

        response_code = 0
        response_message = ""
        if error_info:
            response_message = str(error_info)
        elif response:
            response_code = response_status_code(response)
            response_message = response_text(response)
        response_code_str = str(response_code)

        if len(response_code_str) == 3 and response_code_str[0] in "12345":
            self.job_data[f"r{response_code_str[0]}xx"] += 1
        else:
            self.job_data["runk"] += 1

        self.put_ws_queue(
            {
                "type": "download",
                "job_data": self.job_data,
                "url": url_info.raw,
                "response_code": response_code,
                "response_message": response_message,
            }
        )

        if self.should_stop():
            logger.info("Stop file found; stopping")
            return Actions.STOP

        return Actions.NORMAL

    def maybe_log_ignore(self, url, pattern):
        if not self.job_data["suppress_ignore_reports"]:
            self.print_to_terminal(f"IGNOR {url}\n   by {pattern}")
            self.put_ws_queue(
                {
                    "type": "ignore",
                    "job_data": self.job_data,
                    "url": url,
                    "pattern": pattern,
                }
            )

    @event(PluginFunctions.queued_url)
    def queued_url(self, _url_info: URLInfo):
        self.job_data["items_queued"] += 1

    @event(PluginFunctions.dequeued_url)
    def dequeued_url(self, _url_info: URLInfo, _record_info: URLRecord):
        self.job_data["items_downloaded"] += 1

    @hook(PluginFunctions.handle_response)
    def handle_response(self, item_session: ItemSession):
        url_info = item_session.request.url_info
        record_info = item_session.url_record
        response = item_session.response
        error_info = None
        return self.handle_result(url_info, record_info, error_info, response)

    @hook(PluginFunctions.handle_error)
    def handle_error(self, item_session: ItemSession, error_info: BaseException):
        url_info = item_session.request.url_info
        logger.debug("Error fetching %s: %r", url_info.raw, error_info)
        record_info = item_session.url_record
        response = item_session.response
        return self.handle_result(url_info, record_info, error_info, response)

    @hook(PluginFunctions.handle_pre_response)
    def handle_pre_response(self, item_session: ItemSession):
        url_info = item_session.request.url_info
        response = item_session.response
        self.update_scrape()

        url = url_info.raw

        self.update_max_content_length()
        limit = self.job_data["max_content_length"]
        if limit != -1:
            length = get_content_length(response)
            if length > limit:
                self.skipped_max_content_length.write(url + "\n")
                self.skipped_max_content_length.flush()
                self.maybe_log_ignore(
                    url, f"[content-length {length} over limit {limit}]"
                )
                return Actions.FINISH

        self.update_video()
        if not self.job_data["video"]:
            if has_content_type_video(response) or has_video_ext(url):
                self.skipped_videos.write(url + "\n")
                self.skipped_videos.flush()
                self.maybe_log_ignore(url, "[video]")
                return Actions.FINISH

        icy_reason = find_icy_reason(response)
        if icy_reason:
            self.maybe_log_ignore(url, icy_reason)
            return Actions.FINISH

        # Nothing matched, allow download
        self.print_to_terminal(url + " ...")
        return Actions.NORMAL

    @hook(PluginFunctions.exit_status)
    def exit_status(self, _app_session: AppSession, code: int) -> int:
        logger.info("")
        logger.info(
            "Finished grab %s %s with exit code %s",
            self.job_data["ident"],
            self.job_data["url"],
            code,
        )
        logger.info("Output is in directory:\n%s", working_dir())
        return code

    @hook(PluginFunctions.wait_time)
    def wait_time(self, _seconds: float, _item_session: ItemSession, _error):
        self.update_delay()
        self.update_concurrency()
        return (
            random.uniform(self.job_data["delay_min"], self.job_data["delay_max"])
            / 1000
        )

    @event(PluginFunctions.get_urls)
    def get_urls(self, item_session: ItemSession):
        url_info = item_session.request.url_info
        url = url_info.raw
        extra_urls = None
        # If we see this URL, also queue the URL for the :orig quality image
        if url.startswith("https://pbs.twimg.com/media/"):
            new_url = re.sub(":[a-z]{1,10}$", "", url) + ":orig"
            # see wpull/item.py:LinkType
            extra_urls = [dict(url=new_url, link_type="media", inline=True)]
        # Quora shows login-required screen unless you add ?share=1
        elif url.startswith("https://www.quora.com/") and "?" not in url:
            new_url = url + "?share=1"
            extra_urls = [dict(url=new_url, link_type="html")]
        return extra_urls
