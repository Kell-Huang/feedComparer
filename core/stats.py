"""Column-level diff statistics and diff CSV streaming.

Baseline comparison semantics:

  - Empty values (None / NaN / "") on both sides are treated as matching.
  - Numeric-like values are compared via float() fallback, so ``100``
    equals ``"100"`` and ``100.5`` equals ``"100.5"``.
    Note: float() loses precision beyond ~15 significant digits, so very
    large integer IDs may compare equal when they differ in low digits.
    This is a pre-existing behavior and is preserved intentionally.
  - Lists are compared by exact sequence, not as sets.

Normalization enhancements (only add matches; never introduce mismatches):

  - Bool: ``True``/``False`` match ``"true"``/``"false"`` (case-insensitive).
    Plain ``1``/``"1"`` are NOT treated as bool.
  - Date/datetime: native objects and ISO-like strings are unified via
    _to_datetime. Native date -> midnight datetime. Native datetime objects
    compare at full precision (no day-level collapsing).
      * Both sides are strings: only separator formats are accepted
        (``%Y-%m-%d`` / ``%Y/%m/%d``). Compact ``%Y%m%d`` is rejected here
        to avoid misclassifying numeric product codes as dates.
      * At least one side is native date/datetime: compact ``%Y%m%d`` is
        also accepted, since the other side is unambiguously date-like.
      * String fractional seconds beyond microseconds are truncated; Polars
        Datetime('ns') -> String casts are handled.
  - Thousands separators: strict ``\\d{1,3}(,\\d{3})+`` format only.
  - Full-width digits: ``"１００"`` matches ``100`` via NFKC.

Known edge case: two non-date strings that both parse to the same day via
separator formats (e.g. ``"2024-01-01"`` vs ``"2024/01/01"``) are treated
as equal. Exclude such columns from comparison if this is undesired.

Performance
-----------
Comparison runs in two tiers. Tier one is fully vectorized: empty detection
and exact string equality are evaluated by Polars over the whole column. Only
the cells that survive tier one (i.e. the ones that look different) are handed
to the Python equivalence rules. On real feeds the vast majority of cells are
identical, so this removes the per-cell interpreter overhead that previously
dominated runtime.
"""

import csv
import math
import re
import unicodedata
from collections import defaultdict
from datetime import date, datetime
from functools import lru_cache
from typing import Dict, List

import numpy as np
import polars as pl

# A column with no differences must not allocate; every branch below can then
# use ``.size`` without an is-None check.
_EMPTY_INDEX = np.empty(0, dtype=np.uint32)


def truncate2(value: float) -> float:
    """Truncate (floor toward zero) a percentage to two decimals.

    Match rates are reported to two decimals, but Python's ``round`` uses
    banker's rounding and a value like 99.999% would display as 100.00%,
    implying a perfect match when it is not. Truncation keeps the honest
    figure: 99.999 -> 99.99, never 100.00.
    """
    if value is None:
        return value
    if value == 0:
        return 0.0
    # ``int`` truncates toward zero for both positive and negative inputs,
    # matching "floor toward zero" so the sign is preserved.
    return int(value * 100) / 100.0


def _rate_status(rate: float) -> str:
    """Map a match percentage to a human status label."""
    if rate == 100:
        return "PERFECT"
    if rate >= 95:
        return "GOOD"
    if rate >= 80:
        return "FAIR"
    if rate >= 50:
        return "POOR"
    return "BAD"


class ColumnMatchStats:
    """Column-level diff statistics."""

    _THOUSANDS_RE = re.compile(r"^[+-]?\d{1,3}(,\d{3})+(\.\d+)?$")
    _SEP_DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d")
    _COMPACT_DATE_FORMAT = "%Y%m%d"
    # Every accepted format starts with a four-digit year. `%Y` matches
    # exactly four digits, so this shape check is not an approximation: it
    # rejects precisely the strings strptime would reject anyway.
    _DATE_SHAPE_RE = re.compile(r"^\d{4}[-/]\d{1,2}[-/]\d{1,2}")
    _COMPACT_DATE_RE = re.compile(r"^\d{8}$")
    _ISO_DATETIME_FORMATS = (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M:%S.%f",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M:%S.%f",
    )
    _NANOSECOND_RE = re.compile(r"(\.\d{6})\d+")
    # Rows per write. Chunking is what keeps the peak memory flat when a
    # column differs on every row: one chunk is built, written, and dropped
    # instead of holding every diff row of the feed in memory.
    _WRITE_CHUNK_ROWS = 200_000

    @staticmethod
    def _is_empty(val) -> bool:
        """Check if a value is empty (None, NaN, or empty string)."""
        if val is None:
            return True
        if isinstance(val, float) and val != val:  # NaN without numpy
            return True
        if val == "":
            return True
        return False

    @staticmethod
    def _to_bool(val):
        """Return bool only for unambiguous bool representations, else None."""
        if isinstance(val, bool):
            return val
        if isinstance(val, str):
            s = val.strip().lower()
            if s == "true":
                return True
            if s == "false":
                return False
        return None

    @staticmethod
    def _normalize_nanos(s: str) -> str:
        """Truncate fractional seconds beyond 6 digits (microseconds)."""
        return ColumnMatchStats._NANOSECOND_RE.sub(r"\1", s)

    @staticmethod
    def _to_datetime(val, allow_compact: bool):
        """Parse to datetime for comparison. Returns None if not parseable.

        - Native datetime: returned as-is (full precision preserved).
        - Native date: promoted to midnight of that day.
        - Strings: separator date formats always accepted; compact YYYYMMDD
          accepted only when ``allow_compact`` is True (i.e. at least one
          side of the comparison is a native date/datetime).
        """
        if isinstance(val, datetime):
            return val
        if isinstance(val, date):
            return datetime(val.year, val.month, val.day)
        if isinstance(val, str):
            s = val.strip()
            if not s or not ColumnMatchStats._looks_like_date(s, allow_compact):
                return None
            return ColumnMatchStats._parse_date_string(s, allow_compact)
        return None

    @staticmethod
    def _looks_like_date(s: str, allow_compact: bool) -> bool:
        """Cheap shape gate before the expensive parsing.

        Without it, every pair of differing values paid for twelve strptime
        calls — a product title was probed as six date formats twice. One
        regex match is ~70x cheaper and rejects exactly what strptime would.
        """
        if ColumnMatchStats._DATE_SHAPE_RE.match(s):
            return True
        return bool(allow_compact and ColumnMatchStats._COMPACT_DATE_RE.match(s))

    @staticmethod
    @lru_cache(maxsize=4096)
    def _parse_date_string(s: str, allow_compact: bool):
        """strptime itself, cached: a feed repeats the same dates many times."""
        for fmt in ColumnMatchStats._SEP_DATE_FORMATS:
            try:
                return datetime.strptime(s, fmt)
            except ValueError:
                continue
        if allow_compact:
            try:
                return datetime.strptime(s, ColumnMatchStats._COMPACT_DATE_FORMAT)
            except ValueError:
                pass
        s_trunc = ColumnMatchStats._normalize_nanos(s)
        for fmt in ColumnMatchStats._ISO_DATETIME_FORMATS:
            try:
                return datetime.strptime(s_trunc, fmt)
            except ValueError:
                continue
        return None

    @staticmethod
    def _values_equal(v1, v2) -> bool:
        # Fast path: direct Python equality.
        if v1 == v2:
            return True

        # Numeric fallback. Failures here do NOT short-circuit, so later
        # normalization paths (bool/date) can still run.
        try:
            return float(v1) == float(v2)
        except (ValueError, TypeError):
            pass

        # Enhancement: full-width digits via NFKC (only when non-ASCII).
        try:
            s1 = str(v1)
            s2 = str(v2)
            if not s1.isascii() or not s2.isascii():
                n1 = float(unicodedata.normalize("NFKC", s1).strip())
                n2 = float(unicodedata.normalize("NFKC", s2).strip())
                return n1 == n2
        except (ValueError, TypeError):
            pass

        # Enhancement: strict thousands separators.
        try:
            s1_raw = str(v1).strip()
            s2_raw = str(v2).strip()
            s1_clean = (
                s1_raw.replace(",", "")
                if ColumnMatchStats._THOUSANDS_RE.match(s1_raw)
                else s1_raw
            )
            s2_clean = (
                s2_raw.replace(",", "")
                if ColumnMatchStats._THOUSANDS_RE.match(s2_raw)
                else s2_raw
            )
            if s1_clean != s1_raw or s2_clean != s2_raw:
                return float(s1_clean) == float(s2_clean)
        except (ValueError, TypeError):
            pass

        # Enhancement: bool normalization.
        b1 = ColumnMatchStats._to_bool(v1)
        b2 = ColumnMatchStats._to_bool(v2)
        if b1 is not None and b2 is not None:
            return b1 == b2

        # Enhancement: date/datetime normalization.
        # Two native datetimes already failed exact equality, so no further
        # comparison path should reinterpret them.
        if isinstance(v1, datetime) and isinstance(v2, datetime):
            return False
        # Compact YYYYMMDD is only accepted when at least one side is native.
        both_strings = isinstance(v1, str) and isinstance(v2, str)
        allow_compact = not both_strings
        dt1 = ColumnMatchStats._to_datetime(v1, allow_compact=allow_compact)
        dt2 = ColumnMatchStats._to_datetime(v2, allow_compact=allow_compact)
        if dt1 is not None and dt2 is not None:
            return dt1 == dt2

        return False

    # ------------------------------------------------------------------
    # Vectorized helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _empty_mask(series: pl.Series) -> pl.Series:
        """Boolean mask of values that count as empty."""
        dtype = series.dtype
        if dtype == pl.String:
            return series.is_null() | (series == "")
        if dtype.is_float():
            return series.is_null() | series.is_nan()
        return series.is_null()

    # ------------------------------------------------------------------
    # Diff rows
    # ------------------------------------------------------------------

    @staticmethod
    def _as_text(series: pl.Series) -> pl.Series:
        """Column values as text, matching what ``str()`` used to produce.

        Polars renders booleans as "true"/"false" where Python writes
        "True"/"False"; the diff file is a user-facing artefact, so keep the
        Python spelling rather than silently changing it.
        """
        if series.dtype == pl.Boolean:
            return (
                series.cast(pl.String, strict=False)
                .str.replace_all("true", "True")
                .str.replace_all("false", "False")
            )
        return series.cast(pl.String, strict=False).fill_null("")

    @staticmethod
    def _diff_frame(
        sku: pl.Series,
        s1: pl.Series,
        s2: pl.Series,
        e1: pl.Series,
        e2: pl.Series,
        column: str,
        chunk: List[int],
    ) -> pl.DataFrame:
        """One chunk of diff rows, built with gathers so Polars does the rest.

        ``sku`` is the aligned key column, already in comparison order, so a
        chunk needs no frame around it — only the rows being written.

        The old loop ran ``str()`` three times per differing cell and handed
        the result to the csv module; this builds the same four columns with
        vectorised gathers and lets the Rust writer serialise them.
        """
        mask1 = e1.gather(chunk)
        mask2 = e2.gather(chunk)
        frame = pl.DataFrame(
            {
                "sku": sku.gather(chunk).cast(pl.String, strict=False).fill_null(""),
                "value_file1": ColumnMatchStats._as_text(s1.gather(chunk)),
                "value_file2": ColumnMatchStats._as_text(s2.gather(chunk)),
            }
        )
        return frame.with_columns(
            [
                pl.when(mask1 & ~mask2)
                .then(pl.lit("EMPTY"))
                .otherwise(pl.col("value_file1"))
                .alias("value_file1"),
                pl.when(mask2 & ~mask1)
                .then(pl.lit("EMPTY"))
                .otherwise(pl.col("value_file2"))
                .alias("value_file2"),
                pl.lit(column, dtype=pl.String).alias("column"),
            ]
        ).select(["sku", "column", "value_file1", "value_file2"])

    # ------------------------------------------------------------------
    # Diff output
    # ------------------------------------------------------------------

    class DiffWriter:
        """Append-only diff export, shared across column groups.

        The header is written when the file is opened, so a pair with no
        differences — or one whose every column was excluded — still leaves a
        readable file. Groups append rows without a header, so the result is
        byte-identical to writing the whole feed in one pass.
        """

        def __init__(self, path):
            self._stream = open(path, "wb")
            self._closed = False
            # The chunk is empty, so only the column order and the header
            # names matter, not the values passed in.
            empty = pl.Series([], dtype=pl.String)
            ColumnMatchStats._diff_frame(
                empty,
                empty,
                empty,
                pl.Series([], dtype=pl.Boolean),
                pl.Series([], dtype=pl.Boolean),
                "",
                [],
            ).write_csv(self._stream, include_header=True, include_bom=True)

        def append(self, frame: pl.DataFrame) -> None:
            frame.write_csv(self._stream, include_header=False)

        def close(self) -> None:
            if not self._closed:
                self._closed = True
                self._stream.close()

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            self.close()

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    @staticmethod
    def calculate(
        df1: pl.DataFrame,
        df2: pl.DataFrame,
        compare_cols: List[str],
        writer=None,
        rows1=None,
        rows2=None,
        sku=None,
    ) -> Dict:
        """Compare columns and stream differences to ``writer``.

        ``df1`` / ``df2`` hold the columns being compared — nothing else is
        needed, which is what lets the caller hand over one column group at a
        time instead of a whole feed. When ``rows1`` / ``rows2`` are given they
        select, in the same order, the rows of each side that line up (see
        ``FastBatchValidator._shared_rows``); when omitted the frames are
        assumed to be aligned by position already.

        ``sku`` is the aligned key column. The caller computes it once for the
        whole pair; gathering it again per group would copy a string column per
        group for no gain.

        Positions are preferred over pre-gathered frames on purpose: gathering
        both sides up front materialises two extra copies of the whole feed
        and holds them for the entire diff, which is precisely what a
        full-column comparison of a large pair cannot afford. Here only the
        column being compared is ever materialised, so the in-flight set stays
        at one column regardless of how many columns the feed has.

        ``writer`` is a :class:`ColumnMatchStats.DiffWriter`. Pass ``None`` to
        compute the numbers without writing the file — the detail export is
        optional, and skipping it avoids a lot of I/O on a feed where most
        cells differ.
        """
        stats = {}
        if rows1 is None:
            row_count = df1.height
            if sku is None:
                sku = df1["_sku_norm"]
        else:
            row_count = rows1.len()
            if sku is None:
                # One gather of the key column only: the export needs the SKU
                # of every mismatching row, and that is a string column, not a
                # frame.
                sku = df1["_sku_norm"].gather(rows1)
        values_equal = ColumnMatchStats._values_equal

        for col in compare_cols:
            if col not in df1.columns or col not in df2.columns:
                continue

            s1 = df1[col] if rows1 is None else df1[col].gather(rows1)
            s2 = df2[col] if rows2 is None else df2[col].gather(rows2)

            e1 = ColumnMatchStats._empty_mask(s1)
            e2 = ColumnMatchStats._empty_mask(s2)

            both_empty = e1 & e2
            only1 = e1 & ~e2
            only2 = ~e1 & e2

            t1 = s1.cast(pl.String, strict=False).fill_null("")
            t2 = s2.cast(pl.String, strict=False).fill_null("")

            # Tier one: cells that are non-empty and textually identical
            # are exact matches without any Python involvement.
            same_text = t1 == t2
            exact_fast = (~e1) & (~e2) & same_text
            # Tier two candidates: non-empty on both sides, different text.
            need_check = (~e1) & (~e2) & (~same_text)

            both_nan = int(both_empty.sum())
            only1_count = int(only1.sum())
            only2_count = int(only2.sum())

            # Row positions stay as numpy arrays: a column where most
            # cells differ produced three Python lists of 150k ints here
            # (need_idx, the failing set, the sorted union), which cost
            # more than the data they described.
            need_idx = need_check.arg_true().to_numpy()
            failing = _EMPTY_INDEX
            if need_idx.size:
                sub1 = s1.gather(need_idx).to_list()
                sub2 = s2.gather(need_idx).to_list()
                equal = np.fromiter(
                    (values_equal(a, b) for a, b in zip(sub1, sub2)),
                    dtype=bool,
                    count=need_idx.size,
                )
                failing = need_idx[~equal]

            # Tier-two rows that passed the equivalence rules are matches
            # too. Omitting them made the counters fail to add up to
            # total_compared (e.g. "11.00" vs "11" counted as neither).
            equivalent = int(need_idx.size - failing.size)
            exact_matches = both_nan + int(exact_fast.sum()) + equivalent
            mismatches = only1_count + only2_count + int(failing.size)
            total_compared = row_count

            # Emit mismatch rows in DataFrame order for a stable diff file.
            only1_idx = only1.arg_true().to_numpy()
            only2_idx = only2.arg_true().to_numpy()
            if writer is not None and (
                only1_idx.size or only2_idx.size or failing.size
            ):
                # union1d sorts and de-duplicates, same as the old
                # sorted(set(...)) but without the Python objects.
                mismatch_idx = np.union1d(np.union1d(only1_idx, only2_idx), failing)
                for start in range(
                    0, mismatch_idx.size, ColumnMatchStats._WRITE_CHUNK_ROWS
                ):
                    chunk = mismatch_idx[
                        start : start + ColumnMatchStats._WRITE_CHUNK_ROWS
                    ].tolist()
                    frame = ColumnMatchStats._diff_frame(
                        sku, s1, s2, e1, e2, col, chunk
                    )
                    writer.append(frame)

            match_rate = (
                (exact_matches / total_compared * 100) if total_compared > 0 else 0
            )
            # Valid match rate (calibre A): exclude rows that are empty on
            # both sides. Two feeds often share a mostly-empty optional
            # column; counting those empties as "matches" inflated the
            # headline rate and hid how the actually-populated cells fared.
            # Here the denominator is "at least one side has a value", and
            # a one-sided empty still counts as a mismatch (only1/only2 are
            # part of ``mismatches``, never of ``exact_matches``).
            valid_total = total_compared - both_nan
            valid_matches = exact_matches - both_nan
            valid_match_rate = (
                (valid_matches / valid_total * 100) if valid_total > 0 else None
            )

            stats[col] = {
                "total_compared": total_compared,
                "exact_matches": exact_matches,
                "mismatches": mismatches,
                "both_nan": both_nan,
                "only_file1_nan": only1_count,
                "only_file2_nan": only2_count,
                "match_rate": truncate2(match_rate),
                "status": _rate_status(match_rate),
                "valid_match_rate": (
                    truncate2(valid_match_rate)
                    if valid_match_rate is not None
                    else None
                ),
                "valid_status": (
                    _rate_status(valid_match_rate)
                    if valid_match_rate is not None
                    else None
                ),
            }
        return stats

    @staticmethod
    def calculate_overall(all_column_stats):
        overall = defaultdict(
            lambda: {
                "total_compared": 0,
                "exact_matches": 0,
                "mismatches": 0,
                "both_nan": 0,
                "only_file1_nan": 0,
                "only_file2_nan": 0,
                "file_count": 0,
            }
        )
        for file_stats in all_column_stats:
            for col, stats in file_stats.items():
                overall[col]["total_compared"] += stats["total_compared"]
                overall[col]["exact_matches"] += stats["exact_matches"]
                overall[col]["mismatches"] += stats["mismatches"]
                overall[col]["both_nan"] += stats.get("both_nan", 0)
                overall[col]["only_file1_nan"] += stats.get("only_file1_nan", 0)
                overall[col]["only_file2_nan"] += stats.get("only_file2_nan", 0)
                overall[col]["file_count"] += 1
        for col in overall:
            total = overall[col]["total_compared"]
            matches = overall[col]["exact_matches"]
            both_nan = overall[col]["both_nan"]
            overall[col]["match_rate"] = (
                truncate2(matches / total * 100) if total > 0 else 0
            )
            overall[col]["status"] = _rate_status(overall[col]["match_rate"])
            # Valid rate aggregates the same calibre-A counters: empty-on-both
            # rows are excluded from both numerator and denominator.
            valid_total = total - both_nan
            valid_matches = matches - both_nan
            if valid_total > 0:
                overall[col]["valid_match_rate"] = truncate2(
                    valid_matches / valid_total * 100
                )
                overall[col]["valid_status"] = _rate_status(
                    overall[col]["valid_match_rate"]
                )
            else:
                overall[col]["valid_match_rate"] = None
                overall[col]["valid_status"] = None
        return dict(overall)
