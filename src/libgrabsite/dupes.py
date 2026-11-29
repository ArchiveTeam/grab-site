"""
Duplicate page content database.
"""

import logging
import os

logger = logging.getLogger(__name__)


class DupesOnDisk:
    _closed = False

    def __init__(self, filename):
        import lmdb

        last_error = None
        # lmdb creates a directory by default; if the path is an existing
        # file, open it as a single-file environment instead of failing.
        subdir = not os.path.isfile(filename)
        # Try 1TB, 2GB, 1GB, 512MB, 256MB, 128MB, then give up.
        # "Must be <2GB on 32-bit" https://lmdb.readthedocs.org/en/release/
        # but sometimes needs to be even lower.
        for map_size in (
            1024**4,
            2**31 - 1,
            2**30 - 1,
            2**29 - 1,
            2**28 - 1,
            2**27 - 1,
        ):
            try:
                self._env = lmdb.open(
                    filename,
                    subdir=subdir,
                    # Can't use writemap=True on OS X because it does not fully support sparse files
                    # https://acid.readthedocs.org/en/latest/engines.html
                    #
                    # Don't use writemap=True elsewhere to avoid creating enormous sparse files
                    # that will inevitably get copied without hole-skipping and fill up a disk.
                    writemap=False,
                    sync=False,
                    metasync=False,
                    # http://lmdb.readthedocs.org/en/release/#lmdb.Environment
                    map_size=map_size,
                )
            except (OverflowError, lmdb.MemoryError, lmdb.Error) as e:
                last_error = e
            else:
                logger.info("Created lmdb db with map_size=%s", map_size)
                last_error = None
                break
        if last_error is not None:
            raise last_error

    def close(self):
        """Close the LMDB environment. Calling it again does nothing."""
        if not self._closed:
            self._closed = True
            self._env.close()

    def get_old_url(self, digest):
        with self._env.begin() as txn:
            maybe_url = txn.get(digest)
            if maybe_url is None:
                return maybe_url
            return maybe_url.decode("utf-8")

    def set_old_url(self, digest, url):
        with self._env.begin(write=True) as txn:
            return txn.put(digest, url.encode("utf-8"))


class DupesInMemory:
    def __init__(self):
        self._digests = {}

    def get_old_url(self, digest):
        return self._digests.get(digest)

    def set_old_url(self, digest, url):
        self._digests[digest] = url
