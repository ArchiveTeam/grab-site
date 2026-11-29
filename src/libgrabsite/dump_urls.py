import contextlib
import os
import sys
import urllib.parse
import click
import sqlite3

from libgrabsite.cli_common import print_version


@click.command()
@click.option(
    "--version",
    is_flag=True,
    callback=print_version,
    expose_value=False,
    is_eager=True,
    help="Print version and exit.",
)
@click.argument("wpull_db_file", type=str)
@click.argument(
    "status", type=click.Choice(["done", "error", "in_progress", "skipped", "todo"])
)
def main(wpull_db_file, status):
    """
    Dumps URLs of a particular crawl status from a wpull.db file.

    WPULL_DB_FILE is the path to the wpull.db file.

    STATUS is one of "done", "error", "in_progress", "skipped", or "todo".
    """
    if not os.path.isfile(wpull_db_file):
        sys.exit(f"No such file: {wpull_db_file}")
    # Read-only, so sqlite3 can't create an empty file for a mistyped path.
    uri = "file:{}?mode=ro".format(urllib.parse.quote(os.path.abspath(wpull_db_file)))
    with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
        c = conn.cursor()

        # Only the schema probe is guarded: a missing table raises here.
        # Errors while iterating rows are not schema mismatches, so they
        # must not trigger the 1.x fallback.
        try:
            # query for wpull 2.0+ wpull.db (also used by wpull 5.x)
            rows = c.execute(
                "SELECT url_strings.url FROM queued_urls "
                "JOIN url_strings ON queued_urls.url_string_id=url_strings.id "
                "WHERE status=?;",
                (status,),
            )
        except sqlite3.OperationalError:
            # query for wpull 1.x wpull.db
            rows = c.execute(
                "SELECT url_strings.url FROM urls "
                "JOIN url_strings ON urls.url_str_id=url_strings.id "
                "WHERE status=?;",
                (status,),
            )

        for row in rows:
            print(row[0])


if __name__ == "__main__":
    main()
