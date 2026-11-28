import faulthandler
import logging

faulthandler.enable()

import re
import glob
import os
import sys
import urllib.parse
import urllib.request
import shutil
import binascii
import datetime
import shlex
import click
from click.core import ParameterSource
import libgrabsite
from libgrabsite.cli_common import print_version

logger = logging.getLogger(__name__)


def configure_logging():
    """Send libgrabsite's messages to stdout (info) and stderr (warnings and up)."""
    lib_logger = logging.getLogger("libgrabsite")
    if lib_logger.handlers:
        return
    lib_logger.setLevel(libgrabsite.log_level())
    out = logging.StreamHandler(sys.stdout)
    out.setFormatter(logging.Formatter("%(message)s"))
    out.addFilter(lambda record: record.levelno < logging.WARNING)
    err = logging.StreamHandler(sys.stderr)
    err.setLevel(logging.WARNING)
    err.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    lib_logger.addHandler(out)
    lib_logger.addHandler(err)


def validate_delay(ctx, param, value):
    try:
        libgrabsite.parse_delay(value)
    except ValueError as e:
        raise click.BadParameter(str(e)) from e
    return value


def validate_non_negative_or_inf(ctx, param, value):
    try:
        libgrabsite.parse_non_negative_or_inf(value)
    except ValueError as e:
        raise click.BadParameter(str(e)) from e
    return value


def validate_concurrent(ctx, param, value):
    # The default -1 means "not given", so it is the only value below 1 allowed.
    if value != -1 and value < 1:
        raise click.BadParameter("must be at least 1")
    return value


def is_http_url(url):
    """Return True for an absolute http:// or https:// URL with a host."""
    parts = urllib.parse.urlsplit(url)
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def replace_2arg(args, arg, replacement):
    try:
        idx = args.index(arg)
    except ValueError:
        # arg is not present: nothing to replace
        return
    args.pop(idx)
    args.pop(idx)
    for r in reversed(replacement):
        args.insert(idx, r)


def patch_dns_inet_is_multicast():
    """
    Patch dnspython's dns.inet.is_multicast to not raise ValueError:
    https://github.com/ArchiveTeam/grab-site/issues/111
    """
    import dns.inet

    is_multicast_dnspython = dns.inet.is_multicast

    def is_multicast(text):
        try:
            return is_multicast_dnspython(text)
        except Exception:
            return False

    dns.inet.is_multicast = is_multicast


def load_resume_state(working_dir):
    """Read the identity of an interrupted crawl back from its control files."""
    if not os.path.isdir(working_dir):
        logger.error("--resume: %s is not a directory", working_dir)
        sys.exit(1)

    def read(name):
        with open(os.path.join(working_dir, name), "r", encoding="utf-8") as f:
            return f.read()

    try:
        state = {"id": read("id").strip(), "start_url": read("start_url").strip()}
        state["all_start_urls"] = read("all_start_urls").split()
        if not os.path.exists(os.path.join(working_dir, "wpull.db")):
            raise FileNotFoundError("wpull.db")
    except FileNotFoundError as e:
        logger.error(
            "--resume: %s does not look like a crawl directory (missing %s)",
            working_dir,
            e.filename or e,
        )
        sys.exit(1)

    try:
        state["warc_name"] = read("warc_name").strip()
    except FileNotFoundError:
        # Crawls started before warc_name was recorded: infer it from the CDX file.
        cdx = sorted(glob.glob(os.path.join(working_dir, "*.cdx")))
        if not cdx:
            logger.error("--resume: cannot determine the WARC name in %s", working_dir)
            sys.exit(1)
        state["warc_name"] = os.path.basename(cdx[0])[: -len(".cdx")]
    return state


REMOTE_INPUT_TIMEOUT_SECS = 60


def _write_text(working_dir, name, text):
    with open(os.path.join(working_dir, name), "w", encoding="utf-8") as f:
        f.write(text)


def _set_marker(working_dir, name, present):
    """Create the empty control file name when present, and remove it otherwise."""
    path = os.path.join(working_dir, name)
    if present:
        open(path, "w", encoding="utf-8").close()
    else:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass


def _write_igsets(working_dir, igsets, no_global_igset):
    _write_text(
        working_dir,
        "igsets",
        "{}{}".format("" if no_global_igset else "global,", igsets),
    )


def _write_ignores(working_dir, import_ignores):
    with open(os.path.join(working_dir, "ignores"), "w", encoding="utf-8") as f:
        if import_ignores is not None:
            with open(import_ignores, "r", encoding="utf-8") as src:
                f.write(src.read())


# Options whose values are stored in control files. A resumed crawl keeps the stored
# values, unless the option is given again on the command line.
RESUME_OPTION_PARAMS = (
    "concurrency",
    "concurrent",
    "delay",
    "max_content_length",
    "igsets",
    "ignore_sets",
    "no_global_igset",
    "video",
    "igon",
    "import_ignores",
)


def explicit_options(ctx):
    """Return the names in RESUME_OPTION_PARAMS given on the command line, not defaults."""
    if ctx is None:
        return set()
    return {
        name
        for name in RESUME_OPTION_PARAMS
        if ctx.get_parameter_source(name) == ParameterSource.COMMANDLINE
    }


def apply_resume_overrides(
    working_dir,
    explicit,
    *,
    concurrency,
    delay,
    max_content_length,
    igsets,
    no_global_igset,
    video,
    igon,
    import_ignores,
):
    """Write the control files for options that were given again when resuming.

    Anything not in explicit keeps the value from the original run, including
    control files edited by hand while the crawl was stopped.
    """
    if explicit & {"concurrency", "concurrent"}:
        _write_text(working_dir, "concurrency", str(concurrency))
    if "delay" in explicit:
        _write_text(working_dir, "delay", delay)
    if "max_content_length" in explicit:
        _write_text(working_dir, "max_content_length", str(max_content_length))
    if explicit & {"igsets", "ignore_sets", "no_global_igset"}:
        _write_igsets(working_dir, igsets, no_global_igset)
    if "video" in explicit:
        _set_marker(working_dir, "video", video)
    if "igon" in explicit:
        _set_marker(working_dir, "igoff", not igon)
    if "import_ignores" in explicit:
        _write_ignores(working_dir, import_ignores)


def _read_journal_offset(journal):
    with open(journal, "r", encoding="utf-8") as f:
        for line in f:
            if line.startswith("offset:"):
                return int(line[len("offset:") :])
    raise ValueError("%s has no offset line" % journal)


def recover_warc_journals(working_dir, warc_name):
    """Undo the partial record left by a crawl that was killed while writing a WARC.

    wpull writes <warc>-wpullinc before each record and deletes it afterwards. A
    kill in between leaves the journal behind, and wpull will not start while one
    exists. The journal's offset is the WARC's length before that record, so
    truncating to it removes the partial record. Returns the WARC files changed.
    """
    prefix = os.path.join(working_dir, warc_name)
    changed = []
    for journal in sorted(glob.glob(glob.escape(prefix) + "*-wpullinc")):
        offset = _read_journal_offset(journal)
        warc = journal[: -len("-wpullinc")]
        if os.path.exists(warc) and os.path.getsize(warc) > offset:
            with open(warc, "r+b") as f:
                f.truncate(offset)
            changed.append(warc)
        os.remove(journal)
    return changed


def check_new_dir(working_dir):
    """Exit unless working_dir is absent or an empty directory, so a new crawl can use it.

    An existing crawl's files must not be overwritten, and makedirs would crash on it.
    """
    if not os.path.lexists(working_dir):
        return
    if os.path.isdir(working_dir) and not os.listdir(working_dir):
        return
    logger.error(
        "%s already exists and is not an empty directory; use --resume to continue "
        "a crawl there, or choose another --dir",
        working_dir,
    )
    sys.exit(1)


def parse_status_codes(value):
    """Parse a comma-separated list of HTTP status codes such as "404,410", each 100-599."""
    codes = []
    for part in value.split(","):
        text = part.strip()
        if not re.fullmatch(r"[0-9]{3}", text) or not 100 <= int(text) <= 599:
            raise ValueError(
                f"--permanent-error-status-codes {value!r} must be a comma-separated "
                "list of HTTP status codes such as 404,410"
            )
        codes.append(int(text))
    return codes


def write_control_files(
    working_dir,
    input_file,
    input_file_is_remote,
    id,
    claim_start_url,
    start_url,
    warc_name,
    concurrency,
    max_content_length,
    igsets,
    no_global_igset,
    video,
    igon,
    import_ignores,
    delay,
):
    dir_input_file = os.path.join(working_dir, "input_file")
    if input_file is not None:
        # wpull -i doesn't support URLs, so download the input file ourselves if necessary
        if input_file_is_remote:
            # TODO: use wpull with correct user agent instead of urllib.request
            # wpull -O fails: https://github.com/chfoo/wpull/issues/275
            logger.info("Downloading input file from %s", input_file)
            # The timeout bounds each socket operation, so a stalled server
            # can't hang the start-up forever.
            with urllib.request.urlopen(
                input_file, timeout=REMOTE_INPUT_TIMEOUT_SECS
            ) as u:
                with open(dir_input_file, "wb") as f:
                    shutil.copyfileobj(u, f, 1024 * 1024)
        else:
            shutil.copyfile(input_file, dir_input_file)

    with open("{}/id".format(working_dir), "w", encoding="utf-8") as f:
        f.write(id)

    with open("{}/start_url".format(working_dir), "w", encoding="utf-8") as f:
        f.write(claim_start_url)

    with open("{}/all_start_urls".format(working_dir), "w", encoding="utf-8") as f:
        for u in start_url:
            f.write(u + "\n")

    _write_text(working_dir, "concurrency", str(concurrency))
    _write_text(working_dir, "max_content_length", str(max_content_length))
    _write_igsets(working_dir, igsets, no_global_igset)
    if video:
        _set_marker(working_dir, "video", True)
    if not igon:
        _set_marker(working_dir, "igoff", True)
    _write_ignores(working_dir, import_ignores)
    _write_text(working_dir, "delay", delay)

    with open("{}/scrape".format(working_dir), "w", encoding="utf-8") as f:
        pass

    with open("{}/warc_name".format(working_dir), "w", encoding="utf-8") as f:
        f.write(warc_name)


def _find_wpull():
    """Return the best guess at the wpull executable.

    Console scripts from pip/pipx live beside the interpreter that runs
    grab-site, so check there first, then fall back to PATH, then to the
    bare name so the printed command still reads sensibly.
    """
    candidate = os.path.join(os.path.dirname(sys.executable), "wpull")
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return shutil.which("wpull") or "wpull"


@click.command()
@click.option(
    "--concurrency",
    default=2,
    type=click.IntRange(min=1),
    metavar="NUM",
    help="Use this many connections to fetch in parallel (default: 2).",
)
@click.option(
    "--concurrent",
    default=-1,
    callback=validate_concurrent,
    metavar="NUM",
    help="Alias for --concurrency.",
)
@click.option(
    "--delay",
    default="0",
    metavar="DELAY",
    callback=validate_delay,
    help="Time to wait between requests, in milliseconds (default: 0).  "
    'Can be "NUM", or "MIN-MAX" to use a random delay between MIN and MAX '
    "for each request.  Delay applies to each concurrent fetcher, not globally.",
)
@click.option(
    "--recursive/--1",
    default=True,
    help="--recursive (default: true) to crawl under last /path/ component "
    "recursively, or --1 to get just START_URL.",
)
@click.option(
    "--offsite-links/--no-offsite-links",
    default=True,
    help="--offsite-links (default: true) to grab all links to a depth of 1 "
    "on other domains, or --no-offsite-links to disable.",
)
@click.option(
    "--igsets",
    default="",
    metavar="LIST",
    help='Comma-separated list of ignore sets to use in addition to "global".',
)
@click.option("--ignore-sets", default="", metavar="LIST", help="Alias for --igsets.")
@click.option(
    "--no-global-igset", is_flag=True, help='Do not add the "global" ignore set.'
)
@click.option(
    "--import-ignores",
    default=None,
    metavar="FILE",
    help="Copy this file to DIR/ignores before the crawl begins.",
)
@click.option(
    "--igon/--igoff",
    default=False,
    help="--igon (default: false) to print all URLs being ignored to the terminal "
    "and dashboard.",
)
@click.option("--debug", is_flag=True, help="Print a lot of debugging information.")
@click.option(
    "--video/--no-video",
    default=True,
    help="--no-video (default: false) to skip the download of videos by both "
    "mime type and file extension.  Skipped videos are logged to "
    "DIR/skipped_videos",
)
@click.option(
    "-i",
    "--input-file",
    default=None,
    type=str,
    help="Load list of URLs-to-grab from a local file or from a URL; like wget -i. "
    "File must be a newline-delimited list of URLs. "
    "Combine with --1 to avoid a recursive crawl on each URL.",
)
@click.option(
    "--max-content-length",
    default=-1,
    type=click.IntRange(min=-1),
    metavar="N",
    help="Skip the download of any response that claims a Content-Length "
    "larger than N (default: -1, don't skip anything).",
)
@click.option(
    "--level",
    default="inf",
    metavar="NUM",
    callback=validate_non_negative_or_inf,
    help="Recurse this many levels (default: inf).",
)
@click.option(
    "--page-requisites-level",
    default="5",
    metavar="NUM",
    callback=validate_non_negative_or_inf,
    help="Recursive this many levels for page requisites (default: 5).",
)
@click.option(
    "--warc-max-size",
    default=5368709120,
    type=click.IntRange(min=1),
    metavar="BYTES",
    help="Try to limit each WARC file to around BYTES bytes before rolling over "
    "to a new WARC file (default: 5368709120, which is 5GiB).",
)
@click.option(
    "--ua",
    default="Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:103.0) Gecko/20100101 Firefox/103.0",
    metavar="STRING",
    help="Send User-Agent: STRING instead of pretending to be Firefox on Windows.",
)
@click.option(
    "--wpull-args",
    default="",
    metavar="ARGS",
    help=r"String containing additional arguments to pass to wpull; "
    r"see ~/.local/bin/wpull --help.  ARGS is split with shlex.split "
    r"and individual arguments can contain spaces if quoted, e.g. "
    r'--wpull-args="--youtube-dl \"--youtube-dl-exe=/My Documents/youtube-dl\""',
)
@click.option(
    "--sitemaps/--no-sitemaps",
    default=True,
    help="--sitemaps (default: true) to queue URLs from sitemap.xml "
    "at the root of the site, or --no-sitemaps to disable.",
)
@click.option(
    "--dupespotter/--no-dupespotter",
    default=True,
    help="--dupespotter (default: true) to skip the extraction of links "
    "from pages that look like duplicates of earlier pages, or "
    "--no-dupespotter to disable.  Disable this for sites that are "
    "directory listings.",
)
@click.option(
    "--id",
    default=None,
    type=str,
    metavar="ID",
    help="Use id ID for the crawl instead of a random 128-bit id. "
    "This must be unique for every crawl.",
)
@click.option(
    "--dir",
    default=None,
    type=str,
    metavar="DIR",
    help="Put control files, temporary files, and unfinished WARCs in DIR, which "
    "must not exist yet or must be empty; use --resume to continue a crawl in it "
    "(default: a directory name based on the URL, date, and first 8 "
    "characters of the id).",
)
@click.option(
    "--resume",
    is_flag=True,
    help="Resume an interrupted crawl in the existing directory given by --dir.  "
    "The URL queue, control files, and WARC progress are reused; "
    "START_URL and --input-file are taken from the directory.  "
    "Options given again on the command line replace the stored values for "
    "--concurrency, --delay, --max-content-length, --igsets, --no-global-igset, "
    "--video, --igon and --import-ignores.  Other options (e.g. --level, --ua) "
    "are not remembered and must be repeated.",
)
@click.option(
    "--finished-warc-dir",
    default=None,
    type=str,
    metavar="FINISHED_WARC_DIR",
    help="Absolute path to a directory into which finished .warc.gz and .cdx "
    "files will be moved.",
)
@click.option(
    "--permanent-error-status-codes",
    default="401,403,404,405,410",
    type=str,
    metavar="STATUS_CODES",
    help="A comma-separated list of HTTP status codes to treat as a permanent "
    "error and therefore *not* retry (default: 401,403,404,405,410)",
)
@click.option(
    "--which-wpull-args-partial",
    is_flag=True,
    help="Print a partial list of wpull arguments that would be used and exit.  "
    "Excludes grab-site-specific features, and removes DIR/ from paths.  "
    "Useful for reporting bugs on wpull without grab-site involvement.",
)
@click.option(
    "--which-wpull-command",
    is_flag=True,
    help="Populate DIR/ but don't start wpull; instead print the command that would "
    "have been used to start wpull with all of the grab-site functionality.",
)
@click.option(
    "--version",
    is_flag=True,
    callback=print_version,
    expose_value=False,
    is_eager=True,
    help="Print version and exit.",
)
@click.argument("start_url", nargs=-1, required=False)
def main(
    concurrency,
    concurrent,
    delay,
    recursive,
    offsite_links,
    igsets,
    ignore_sets,
    no_global_igset,
    import_ignores,
    igon,
    debug,
    video,
    level,
    page_requisites_level,
    max_content_length,
    sitemaps,
    dupespotter,
    warc_max_size,
    ua,
    input_file,
    wpull_args,
    start_url,
    id,
    dir,
    resume,
    finished_warc_dir,
    permanent_error_status_codes,
    which_wpull_args_partial,
    which_wpull_command,
):
    """
    Runs a crawl on one or more URLs.  For additional help, see

    https://github.com/ArchiveTeam/grab-site/blob/master/README.md#usage
    """
    configure_logging()

    # Check GRAB_SITE_PORT before anything is created, so a bad value doesn't
    # leave a half-made DIR behind.
    try:
        libgrabsite.parse_ports()
        permanent_error_codes = parse_status_codes(permanent_error_status_codes)
    except ValueError as e:
        logger.error("%s", e)
        sys.exit(1)

    if resume:
        if not dir:
            logger.error("--resume requires --dir; see --help")
            sys.exit(1)
        if input_file or start_url or id:
            logger.error(
                "--resume takes START_URL, --input-file and --id from DIR; "
                "do not specify them"
            )
            sys.exit(1)
        resume_state = load_resume_state(os.path.abspath(dir))
        id = resume_state["id"]
        warc_name = resume_state["warc_name"]
        claim_start_url = resume_state["start_url"]
        start_url = tuple(resume_state["all_start_urls"])
        if not start_url:
            input_file = os.path.join(os.path.abspath(dir), "input_file")
    elif not (input_file or start_url):
        logger.error("Neither START_URL nor --input-file was given; see --help")
        sys.exit(1)
    elif input_file and start_url:
        logger.error("Specify either START_URL or --input-file, not both; see --help")
        sys.exit(1)

    span_hosts_allow = "page-requisites,linked-pages"
    if not offsite_links:
        span_hosts_allow = "page-requisites"

    if concurrent != -1:
        concurrency = concurrent

    if ignore_sets != "":
        igsets = ignore_sets

    # Check ignore set names before anything is created, so a typo fails fast
    # and a name like ../something can't read files outside the ignore sets.
    for name in libgrabsite.split_igsets(igsets):
        try:
            libgrabsite.check_igset_name(name)
        except ValueError as e:
            logger.error("%s", e)
            sys.exit(1)
        if not os.path.isfile(os.path.join(libgrabsite.IGNORE_SETS_DIR, name)):
            available = ", ".join(sorted(os.listdir(libgrabsite.IGNORE_SETS_DIR)))
            logger.error("Unknown ignore set %r; available: %s", name, available)
            sys.exit(1)

    input_file_is_remote = bool(input_file) and bool(
        re.match("^(ftp|https?)://", input_file)
    )
    # Check local files before anything is created, so a bad path doesn't leave
    # a half-made DIR behind (which a re-run would then refuse to use).
    if import_ignores is not None and not os.path.isfile(import_ignores):
        logger.error("--import-ignores %r is not a file", import_ignores)
        sys.exit(1)
    if (
        not resume
        and input_file
        and not input_file_is_remote
        and not os.path.isfile(input_file)
    ):
        logger.error("--input-file %r is not a file", input_file)
        sys.exit(1)
    if not resume:
        for url in start_url:
            if not is_http_url(url):
                logger.error("START_URL must be an http:// or https:// URL, not %r", url)
                sys.exit(1)
        if start_url:
            claim_start_url = start_url[0]
        elif input_file_is_remote:
            claim_start_url = input_file
        else:
            claim_start_url = "file://" + os.path.abspath(input_file)

        if not id:
            id = binascii.hexlify(os.urandom(16)).decode("utf-8")
        ymd = datetime.datetime.now(datetime.timezone.utc).isoformat()[:10]
        no_proto_no_trailing = claim_start_url.split("://", 1)[1].rstrip("/")[:100]
        # Only characters that need no quoting in shells or cmd.exe, so the
        # names (and the default DIR) can be typed without escaping.
        unwanted_chars_re = r"[^-_a-zA-Z0-9\.,+]"
        warc_name = "{}-{}-{}".format(
            re.sub(unwanted_chars_re, "-", no_proto_no_trailing).lstrip("-"),
            ymd,
            id[:8],
        )

    # make absolute because wpull will start in temp/
    if not dir:
        working_dir = os.path.abspath(warc_name)
    else:
        working_dir = os.path.abspath(dir)

    LIBGRABSITE = os.path.dirname(libgrabsite.__file__)
    args = [
        "--debug" if debug else "--quiet",
        "-U",
        ua,
        "--header",
        "Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "--header",
        "Accept-Language: en-US,en;q=0.5",
        "--no-check-certificate",
        "--no-robots",
        "--inet4-only",
        "--dns-timeout",
        "20",
        "--connect-timeout",
        "20",
        "--read-timeout",
        "900",
        "--session-timeout",
        str(86400 * 2),
        "--tries",
        "3",
        "--waitretry",
        "5",
        "--max-redirect",
        "8",
        "--output-file",
        "{}/wpull.log".format(working_dir),
        "--database",
        "{}/wpull.db".format(working_dir),
        "--plugin-script",
        "{}/wpull_hooks.py".format(LIBGRABSITE),
        "--save-cookies",
        "{}/cookies.txt".format(working_dir),
        "--delete-after",
        "--page-requisites",
        "--no-parent",
        "--concurrent",
        str(concurrency),
        "--warc-file",
        "{}/{}".format(working_dir, warc_name),
        "--warc-max-size",
        str(warc_max_size),
        "--warc-cdx",
        "--strip-session-id",
        "--escaped-fragment",
        "--level",
        level,
        "--page-requisites-level",
        page_requisites_level,
        "--span-hosts-allow",
        span_hosts_allow,
        "--load-cookies",
        "{}/default_cookies.txt".format(LIBGRABSITE),
    ]

    if os.name != "nt" and sys.platform != "cygwin":
        args += ["--debug-manhole"]

    if finished_warc_dir is not None:
        # wpull runs in DIR/temp, so a relative path would land inside temp/.
        args += ["--warc-move", os.path.abspath(finished_warc_dir)]

    if sitemaps:
        args += ["--sitemaps"]

    if recursive:
        args += ["--recursive"]

    if resume:
        # wpull reuses the existing database (releasing in-progress URLs back to
        # the queue) and, with --warc-append, skips WARC files that already exist.
        args += ["--warc-append"]

    if wpull_args:
        args += shlex.split(wpull_args)

    DIR_input_file = os.path.join(working_dir, "input_file")
    if start_url:
        args.extend(start_url)
    else:
        args += ["--input-file", DIR_input_file]

    if which_wpull_args_partial:
        replace_2arg(args, "--output-file", ["--output-file", "wpull.log"])
        replace_2arg(args, "--database", ["--database", "wpull.db"])
        replace_2arg(args, "--plugin-script", [])
        replace_2arg(args, "--save-cookies", ["--save-cookies", "cookies.txt"])
        replace_2arg(args, "--load-cookies", [])
        replace_2arg(args, "--warc-file", ["--warc-file", warc_name])
        try:
            args.remove("--quiet")
        except ValueError:
            pass
        print(" ".join(shlex.quote(a) for a in args))
        return

    # Create DIR and DIR files only after which_wpull_args_* checks
    temp_dir = os.path.join(working_dir, "temp")
    if resume:
        try:
            recovered = recover_warc_journals(working_dir, warc_name)
        except (OSError, ValueError) as e:
            logger.error(
                "Cannot undo the interrupted WARC write in %s: %s; remove the "
                "*-wpullinc file named there after checking the WARC by hand",
                working_dir,
                e,
            )
            sys.exit(1)
        for path in recovered:
            logger.warning(
                "Truncated %s to remove a partial record from the interrupted run",
                path,
            )
        apply_resume_overrides(
            working_dir,
            explicit_options(click.get_current_context(silent=True)),
            concurrency=concurrency,
            delay=delay,
            max_content_length=max_content_length,
            igsets=igsets,
            no_global_igset=no_global_igset,
            video=video,
            igon=igon,
            import_ignores=import_ignores,
        )
        # A fresh temp/ avoids stale "resp_cb" files from the interrupted run.
        shutil.rmtree(temp_dir, ignore_errors=True)
        os.makedirs(temp_dir)
        # DIR/stop was created by the graceful stop that ended the previous run;
        # if it survived, the resumed crawl would stop on its first response.
        try:
            os.remove(os.path.join(working_dir, "stop"))
        except FileNotFoundError:
            pass
        logger.info("Resuming crawl in %s", working_dir)
    else:
        check_new_dir(working_dir)
        os.makedirs(working_dir, exist_ok=True)
        os.makedirs(temp_dir, exist_ok=True)
        write_control_files(
            working_dir,
            input_file,
            input_file_is_remote,
            id,
            claim_start_url,
            start_url,
            warc_name,
            concurrency,
            max_content_length,
            igsets,
            no_global_igset,
            video,
            igon,
            import_ignores,
            delay,
        )

    # We don't actually need to write control files for this mode to work, but the
    # only reason to use this is if you're starting wpull manually with modified
    # arguments, and wpull_hooks.py requires the control files.
    if which_wpull_command:
        bin = _find_wpull()
        print(
            "GRAB_SITE_WORKING_DIR={} DUPESPOTTER_ENABLED={} {} {}".format(
                working_dir,
                int(dupespotter),
                bin,
                " ".join(shlex.quote(a) for a in args),
            )
        )
        return

    patch_dns_inet_is_multicast()

    # Mutate argv, environ, cwd before we turn into wpull
    sys.argv[1:] = args
    os.environ["GRAB_SITE_WORKING_DIR"] = working_dir
    os.environ["DUPESPOTTER_ENABLED"] = "1" if dupespotter else "0"
    # We can use --warc-tempdir= to put WARC-related temporary files in a temp
    # directory, but wpull also creates non-WARC-related "resp_cb" temporary
    # files in the cwd, so we must start wpull in temp/ anyway.
    os.chdir(temp_dir)

    # Modify NO_DOCUMENT_STATUS_CODES
    # https://github.com/chfoo/wpull/issues/143
    from wpull.processor.web import WebProcessor

    WebProcessor.NO_DOCUMENT_STATUS_CODES = tuple(permanent_error_codes)

    import wpull.application.main

    # Don't let wpull install a handler for SIGINT or SIGTERM,
    # because we install our own in wpull_hooks.py.
    wpull.application.main.main(use_signals=False)


if __name__ == "__main__":
    main()
