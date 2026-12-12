"""Temporary directories: creation, removal, and the leftovers removal misses.

Everything this application writes outside the user's own folders lives in a
directory under the system temp root: staged Parquet copies of large feeds,
per-pair diff CSVs, transcoded UTF-8 copies, and the exported report zips.
All of them are created here so that one module owns their lifetime.

Why ``shutil.rmtree(..., ignore_errors=True)`` is not enough
------------------------------------------------------------
That call was the whole cleanup policy, and it leaves things behind. On this
machine the temp root held 10 ``feed_stage_*`` and 27 ``feed_validator_diffs_*``
entries from earlier runs, every one of them empty. An empty one is the
signature of a run that died early rather than a bug in the removal: a stage
directory exists for the seconds between ``mkdtemp`` and the first Parquet
part (the streaming child is still decoding the feed), and a diff directory is
empty until the first pair writes its CSV. Kill the process in that window --
a forced close, an abort inside a native library, a debugger stop -- and what
is left is an empty directory that no code path will ever look at again.

Two more holes came from the same call:

  - It reports nothing. ``ignore_errors=True`` means a removal that fails (on
    the force-exit path it runs while the worker still holds the file it is
    writing; an antivirus scan on a freshly written CSV does the same) is
    indistinguishable from success, so the caller cannot retry, log, or even
    tell that the directory is still there.
  - Nothing removed what the process never got to. There was no start-up
    check and no exit hook, so an abandoned directory stayed forever.

Two measures follow from that, and both are needed:

  - **Retry.** :func:`discard` removes, waits, and tries again. A handle that
    is let go a moment later -- a diff CSV closed by the worker thread as the
    window closes, a mapping dropped by the reader -- turns the second attempt
    into a success. (Retrying is what fixes the force-exit case; it is not
    about delete-pending names: a delete-pending file made with
    ``FILE_SHARE_DELETE`` is removed from its directory immediately, verified
    on this machine, so it never blocks ``os.rmdir``.)
  - **Sweep.** Anything registered here is also removed at interpreter exit,
    and :func:`sweep` clears entries left by runs that never got that far.
    Only names this module created are touched, and only once they are older
    than ``_SWEEP_MIN_AGE``, so a concurrently running instance keeps its
    working directories.

Cost: one ``iterdir()`` of the temp root at start-up, and up to ~0.6 s of
retry delay per directory on the failure path (never on the happy path).
"""

import atexit
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

# Delays between removal attempts, in seconds. The failure this is designed
# for is a handle closing "soon": the diff CSV the worker thread is still
# writing when the window closes, an antivirus scan on a freshly written part.
# The first entry is zero so the happy path pays nothing at all.
_RETRY_DELAYS = (0.0, 0.05, 0.15, 0.4)

# A directory matching one of these prefixes is ours and may be swept. The
# test fixtures are included so a crashed test run does not accumulate
# either; nothing outside this list is ever touched.
_OWN_PREFIXES = (
    "feed_stage_",
    "feed_validator_diffs_",
    "feed_reports_",
    "feed_transcoded_",
    "feed_scale_",
    "feed_ui_test_",
)

# Sweep threshold. One hour, because nothing this application creates lives
# that long: a staged pair is opened and closed inside a single pair's
# validation (a 4.6 GB feed takes ~90 s), and the diff directory receives a
# new file for every pair, so its mtime cannot go an hour without a pair
# finishing. A live run is therefore never a candidate -- and even if it were,
# its open handles would defeat the removal.
_SWEEP_MIN_AGE = 3600

# Download root: ``<temp>/feed_validator``, holding one ``run_*`` tree per
# session. Age is the wrong test here -- a download can run for hours and the
# directory's mtime stops moving while a single file is being appended to --
# but emptiness is the right one. A live session always has a populated tree,
# so a tree with no files at all is a session that died, and removing it
# cannot take data from anyone. Two such trees were found left over from
# sessions that never ran their cleanup.
_DOWNLOAD_ROOT = "feed_validator"
_SESSION_PREFIX = "run_"

# Registered paths still on disk. ``discard`` unregisters on success, so at
# exit this holds only the directories that resisted removal.
_live: set = set()


def make_dir(prefix: str) -> Path:
    """``mkdtemp`` with ``prefix``, registered for removal at exit."""
    path = Path(tempfile.mkdtemp(prefix=prefix))
    _live.add(path)
    return path


def make_file(prefix: str, suffix: str = ""):
    """``mkstemp`` with ``prefix``/``suffix``, registered for removal at exit.

    Returns ``(fd, path)`` exactly like ``mkstemp`` so callers keep their
    ``os.fdopen`` pattern; the file is removed by :func:`discard` once the
    caller closes it.
    """
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=suffix)
    path = Path(name)
    _live.add(path)
    return fd, path


def discard(path) -> bool:
    """Remove a file or directory tree, retrying while a handle lets go.

    Returns ``True`` when the path is gone. On ``False`` the path stays
    registered, so the interpreter-exit hook gets another chance after every
    other object has released its handles.
    """
    path = Path(path)
    for delay in _RETRY_DELAYS:
        if delay:
            time.sleep(delay)
        _remove_once(path)
        if not path.exists():
            _live.discard(path)
            return True
    return False


def _remove_once(path: Path) -> None:
    """One removal attempt. Never raises: the caller decides what to do next."""
    if not path.exists():
        return
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, **{_RMTREE_ERROR_HOOK: _force_writable})
        return
    try:
        path.unlink()
    except OSError:
        pass


def _force_writable(func, path, exc):
    """``rmtree`` error hook: clear read-only, then retry that one entry.

    ``shutil.rmtree`` on Windows cannot delete a read-only file, and a feed
    copied with the attribute set (a downloaded archive unpacked by another
    tool) would otherwise stop the whole tree from being removed.
    """
    if isinstance(exc, FileNotFoundError):
        return
    try:
        os.chmod(path, stat.S_IWRITE)
    except OSError:
        pass
    try:
        func(path)
    except OSError:
        pass


# ``onexc`` replaced ``onerror`` in 3.12 with the same positional signature but
# an exception instance instead of ``sys.exc_info()``. The hook above only
# tests for ``FileNotFoundError``, which is true of both, so the only thing
# that needs selecting is the keyword name.
_RMTREE_ERROR_HOOK = "onexc" if sys.version_info >= (3, 12) else "onerror"


def sweep(min_age_seconds: float = _SWEEP_MIN_AGE, root=None) -> tuple:
    """Delete stale temp entries this module created.

    Returns ``(removed, bytes)``. Only directories matching ``_OWN_PREFIXES``
    and older than ``min_age_seconds`` are considered; anything in use is
    protected twice over, by the age check and by that run's open handles.
    Session trees under the download root get their own rule -- empty *and*
    old, see :func:`_sweep_empty_sessions`.
    """
    root = Path(root) if root is not None else Path(tempfile.gettempdir())
    removed = 0
    freed = 0
    now = time.time()
    try:
        entries = list(root.iterdir())
    except OSError:
        return 0, 0
    for entry in entries:
        if entry.name == _DOWNLOAD_ROOT:
            count, size = _sweep_empty_sessions(entry, min_age_seconds)
            removed += count
            freed += size
            continue
        if not any(entry.name.startswith(prefix) for prefix in _OWN_PREFIXES):
            continue
        try:
            age = now - entry.stat().st_mtime
        except OSError:
            continue
        if age < min_age_seconds:
            continue
        freed += _tree_size(entry)
        if discard(entry):
            removed += 1
    return removed, freed


def _sweep_empty_sessions(root: Path, min_age_seconds: float) -> tuple:
    """Remove the abandoned ``run_*`` trees under the download root.

    The test is "no files anywhere in the tree, and the tree itself is old".
    Both halves are needed: a session that has just created its ``left`` /
    ``right`` / ``_cache`` directories is empty too, and its download has not
    started yet, so it must be spared by the age check. A session that is
    actually running has files -- at worst the one it is downloading -- so it
    can never be mistaken for an abandoned one.
    """
    removed = 0
    freed = 0
    now = time.time()
    for session in list(root.iterdir()) if root.is_dir() else []:
        if not session.name.startswith(_SESSION_PREFIX):
            continue
        if _tree_size(session):
            continue
        try:
            if now - session.stat().st_mtime < min_age_seconds:
                continue
        except OSError:
            continue
        if discard(session):
            removed += 1
    if root.is_dir():
        try:
            root.rmdir()  # only succeeds once every session is gone
        except OSError:
            pass
    return removed, freed


def _tree_size(path: Path) -> int:
    """Bytes held by ``path``; best effort, used for the log line only."""
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            try:
                total += (Path(dirpath) / name).stat().st_size
            except OSError:
                pass
    return total


def _discard_all_remaining() -> None:
    """Interpreter-exit hook: last chance for paths that outlived ``discard``."""
    for path in list(_live):
        for delay in _RETRY_DELAYS[1:]:
            _remove_once(path)
            if not path.exists():
                break
            time.sleep(delay)


atexit.register(_discard_all_remaining)
