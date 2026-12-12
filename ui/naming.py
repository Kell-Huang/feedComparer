"""File names for the per-pair CSVs inside an exported report.

The report is a zip the user opens, greps, and occasionally quotes in a
shell, so machine-facing names have to be short, ASCII-safe and predictable.
The display strings the UI uses (``#1 · feed.csv ↔ feed.csv``) are the exact
opposite: ``#``, ``·`` and ``↔`` read well on screen but need quoting in a
terminal and confuse Excel's formula bar.  So the two are kept apart:

    display   ``#1 · feed.csv ↔ feed.csv``      (tables, logs, ``File`` columns)
    stem      ``feed_feed_pair_0001``           (everything that hits disk)

Rule for the zip as a whole: fixed files keep ``Title_Case`` (``Summary.csv``,
``Files.csv``, ``Column_Structure.csv``); per-pair files are lowercase and
share one stem, so a listing reads as a family:

    diff_feed_feed_pair_0001.csv
    only_baseline_feed_feed_pair_0001.csv
    only_comparison_feed_feed_pair_0001.csv

Order inside the stem is left, right, id.  Two feeds downloaded for one pair
are usually called exactly the same thing, so the id is what actually
identifies the file; it sits last so a directory listing sorts by feed name
first, which is how a human scans the folder.
"""

import re

# Long enough that real feed names survive intact, short enough that
# ``diff_<stem>.csv`` stays well inside any path limit once the report dir
# itself is prepended.
MAX_STEM = 80

# Smallest slice of the stem the feed names may keep (two characters each plus
# one separator).  The id gets the rest: a name that has been cut to ``x_y`` is
# still usable, a truncated id is not -- it stops being unique.
MIN_HEAD = 9

# Anything that is not a letter (unicode included, so CJK feed names survive),
# a digit, ``_``, ``-`` or ``.`` becomes a separator.  This covers spaces,
# ``·``, ``↔``, ``#`` and the Windows-illegal ``<>:"/\|?*`` in one pass.
_UNSAFE = re.compile(r"[^\w.-]+", re.UNICODE)

# Feed extensions are dropped wherever they end a token, not just at the end of
# the string: a display name reads ``site_a.csv vs site_b.csv``, and stripping
# only the trailing one would leave ``site_a.csv_vs_site_b``, which the caller
# then turns into ``diff_site_a.csv_vs_site_b.csv``.  The lookahead keeps
# ``data.csvx`` (not an extension) intact.
_EXTENSION = re.compile(
    r"\.(?:csv|txt|tsv|dat|parquet|gz|zip)(?![0-9A-Za-z])", re.IGNORECASE
)


def slug(name: str) -> str:
    """Reduce one file name to a safe stem: ``..\\Nov Feed.csv`` -> ``Nov_Feed``.

    The extension is dropped because it is re-added by the caller (otherwise a
    diff file reads ``diff_feed.csv.csv``), and any directory part is dropped
    because a URL-derived name can still carry a slash.

    May return ``""`` for a name that is nothing but separators.  That is
    deliberate -- the fallback belongs to the layer that actually builds a
    file name (``or "pair"``), not here, so a caller that forgets it fails
    loudly instead of quietly sharing a name with its neighbour.
    """
    base = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    base = _EXTENSION.sub("", base)
    base = _UNSAFE.sub("_", base)
    base = re.sub(r"_{2,}", "_", base).strip("_.")
    return base[:MAX_STEM]


def pair_stem(pair_id: str, left_name: str = "", right_name: str = "") -> str:
    """``feed_feed_pair_0001`` — the stem every per-pair export shares.

    ``pair_id`` is used verbatim (four-digit zero padding) rather than a
    shortened ordinal: the report already carries a ``Pair_ID`` column with
    this exact string, so the file name and the column can be matched by
    search.  A shortened id would also sort wrong past 99 pairs.
    """
    tail = slug(pair_id) or "pair"
    # The id is only ever shortened when it alone would break the cap; it is
    # never shortened to make room for a name.
    if len(tail) > MAX_STEM - MIN_HEAD:
        tail = tail[: MAX_STEM - MIN_HEAD]
    names = [part for part in (slug(left_name), slug(right_name)) if part]
    if not names:
        return tail

    # Trim the names, never the id: truncating the tail would make two pairs
    # collide, which is the one thing a file name must not do.  ``half`` has no
    # floor above 1 so that two trimmed names plus their separator always fit
    # the budget -- a floor would let the stem overshoot MAX_STEM.
    budget = max(MIN_HEAD - 1, MAX_STEM - len(tail) - 1)
    if len("_".join(names)) > budget:
        if len(names) == 2:
            half = max(1, (budget - 1) // 2)
            names = [part[:half] for part in names]
        else:
            names = [names[0][:budget]]
    return "_".join(names + [tail])


def export_stem(
    display_name: str,
    pair_id: str = "",
    left_name: str = "",
    right_name: str = "",
) -> str:
    """Stem for one pair's exports.

    Compact naming needs an id to guarantee uniqueness.  Results that never
    came from a ``DownloadPair`` (tests, hand-built dicts) have none, so they
    fall back to the sanitised display name instead of collapsing every pair
    onto ``..._pair``.
    """
    if pair_id:
        return pair_stem(pair_id, left_name, right_name)
    return slug(display_name) or "pair"


def safe_filename(name: str) -> str:
    """Strip characters that are illegal in file names, and collapse spaces.

    Kept for the one place that still needs the *whole* name back — the
    default name of the report zip itself, which the user sees in a save
    dialog and may want to read.

    Runs of underscores are folded into one, because a label like
    ``Project A / Amazon EU`` has its slash *and* both surrounding spaces
    replaced independently, which would otherwise land as three underscores
    in the middle of the zip name -- readable, but it looks like a bug.

    A name made of nothing but underscores (``____``) reduces to the empty
    string and falls back to ``unnamed``.  Dots are not stripped here --
    ``slug`` does that because it has to drop extensions; this function keeps
    the name legible, and only the underscore is treated as filler.
    """
    cleaned = re.sub(r'[<>:"/\\|?*]', "_", str(name or ""))
    cleaned = re.sub(r"\s+", "_", cleaned)
    # The fold and the strip do different jobs: ``strip`` only touches the
    # ends, so it is what turns an all-underscore name into ``""``; the fold
    # is what fixes the inside (``a____b`` -> ``a_b``).  They do not
    # interact -- folding can only shorten a run, which cannot change what
    # ``strip`` meets at either end -- and the two orderings agree on every
    # input.  Folding first is simply the order that reads down the page.
    cleaned = re.sub(r"_{2,}", "_", cleaned).strip("_")
    return cleaned or "unnamed"
