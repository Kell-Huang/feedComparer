"""Column-addressable sources for the comparison stage.

The diff engine never asks for "the feed"; it asks per column for two things:

  - a **digest** -- a 128-bit hash plus an emptiness flag per row, in source
    order. Comparing two digests answers "which cells are textually equal"
    without either side's text ever being resident.
  - **values at a list of row positions** -- only the cells that turned out to
    need a closer look, and only for the columns that had any.

That split is what keeps the peak flat on a large pair. A 4.3 GB feed has a
single Description column of ~840 MB; grouping columns cannot shrink it, so
the previous design had to hold that column on both sides at once (~2.3 GB
measured). Hashing it costs 8 bytes per row instead, and the text is decoded
again only when a column actually has differences -- and then in bounded row
windows, not whole.

Two implementations, because where the bytes live differs:

  - ``FrameSource``   an already-materialised frame: Excel, XML and ZIP inputs
                      (their parsers need the whole document anyway) plus any
                      file small enough that the in-memory path is cheaper
                      than staging.
  - ``ParquetSource`` a staged copy on disk, so a digest is a projection scan
                      and a value fetch is a row-window slice. Staging is what
                      lets a multi-GiB CSV be compared with a peak that does
                      not scale with the file: the file is parsed once into
                      bounded chunks, and every later read touches only the
                      rows and columns it needs.

Both are context managers. ``close()`` on a ``ParquetSource`` deletes the
staged parts, so a pair never leaves gigabytes behind on a crash path — the
validator closes each source in a ``finally``.
"""

from pathlib import Path

import polars as pl

from .tempdirs import discard

# Two independent 64-bit hashes per value. One would leave a birthday
# collision at ~5e-9 per column pair on a 430k-row feed, which for a diff tool
# means "reported as equal but different" -- a silent wrong answer. The second
# hash costs one extra pass over already-decoded bytes and takes the chance to
# ~1e-28, which is not a number worth reasoning about.
_HASH_SEED_A = 0
_HASH_SEED_B = 1

# Row window for reading values from a staged part. Reading a whole 840 MB
# column to pull 20k cells out of it peaks at 840 MB; the same fetch in 50k-row
# slices peaks at ~200 MB and costs ~0.2 s (measured, 429k rows). Smaller
# windows are worse, not better: each collect carries a fixed ~10 MB of reader
# overhead, so 5k-row windows reached 916 MB across 86 calls.
_VALUE_WINDOW_ROWS = 50_000


def empty_mask(series: pl.Series) -> pl.Series:
    """Boolean mask of values that count as empty.

    Kept in one place: the reference rules live in ``ColumnMatchStats`` but the
    digest has to produce the same flag from either a frame or a Parquet scan,
    and two copies of "what counts as empty" would drift.
    """
    dtype = series.dtype
    if dtype == pl.String:
        return series.is_null() | (series == "")
    if dtype.is_float():
        return series.is_null() | series.is_nan()
    return series.is_null()


def _empty_expr(column: str, dtype: pl.DataType) -> pl.Expr:
    """``empty_mask`` as a lazy expression, for the staged path."""
    col = pl.col(column)
    if dtype == pl.String:
        # len_bytes() is null for a null value, so the OR is widened to true
        # there -- a null must count as empty either way.
        return (col.is_null() | (col.str.len_bytes() == 0)).fill_null(True)
    if dtype.is_float():
        return col.is_null() | col.is_nan()
    return col.is_null()


def _digest_exprs(column: str, dtype: pl.DataType):
    """The three digest expressions for one source column.

    The hash is taken of ``cast(String)``, not of the native value, because
    that is what the comparison is defined on: ``1`` (Int64) and ``"1"``
    (String) are the same cell, and a Parquet scan of an Int64 column would
    otherwise hash differently from a CSV that stored everything as text.
    """
    text = pl.col(column).cast(pl.String, strict=False)
    return [
        text.hash(_HASH_SEED_A).alias("__h0"),
        text.hash(_HASH_SEED_B).alias("__h1"),
        _empty_expr(column, dtype).alias("__empty"),
    ]


class ColumnSource:
    """Header + height + digest + positioned values — the diff's whole surface."""

    columns: list
    height: int

    def digest(self, column: str):
        """``(hash_a, hash_b, is_empty)`` for one column, in source order."""
        raise NotImplementedError

    def values(self, column: str, positions) -> pl.Series:
        """That column's values at ``positions`` (source row indices), in order."""
        raise NotImplementedError

    def read(self, columns) -> pl.DataFrame:
        """Materialise columns. Not used by the diff; kept for diagnostics."""
        raise NotImplementedError

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()


def densify(frame: pl.DataFrame) -> pl.DataFrame:
    """Return ``frame`` as a single chunk per column.

    A CSV read produces one chunk per parsing morsel and a multi-part Parquet
    read produces one chunk per part, so the frames handed to the diff are
    routinely chunked (17 chunks on a 200k-row feed). Gathering a chunked
    string column is ~5x slower than gathering the same column after the
    chunks are merged -- 5.5 ms vs 1.0 ms measured on 200k rows -- because the
    gather has to walk every chunk boundary. ``values`` gathers, and a digest
    walks every chunk, so one rechunk per read pays for itself many times over.

    The copy is bounded by the frame, and ``rechunk`` is a no-op cost when
    there is nothing to do.
    """
    if frame.n_chunks() <= 1:
        return frame
    return frame.rechunk()


class FrameSource(ColumnSource):
    """A frame that is already in memory.

    Digests are computed over the resident columns; a value fetch is a gather,
    which copies only the requested rows.
    """

    def __init__(self, df: pl.DataFrame):
        # Densified once, here, rather than per read: everything downstream
        # walks the columns in order, and a chunked column makes that walk pay
        # a boundary check per chunk. The caller's reference is dropped as soon
        # as open_source returns, so the original chunked frame does not
        # outlive the merged one.
        self._df = densify(df)
        self.columns = list(df.columns)
        self.height = df.height

    def digest(self, column: str):
        series = self._df[column]
        text = series.cast(pl.String, strict=False)
        return (
            text.hash(_HASH_SEED_A),
            text.hash(_HASH_SEED_B),
            empty_mask(series),
        )

    def values(self, column: str, positions) -> pl.Series:
        pos = _as_positions(positions)
        if len(pos) == 0:
            return pl.Series(column, [], dtype=self._df[column].dtype)
        return self._df[column].gather(pos).rename(column)

    def read(self, columns) -> pl.DataFrame:
        return self._df.select(list(columns))

    def close(self) -> None:
        self._df = None


def _as_positions(positions) -> pl.Series:
    """Normalise a positions argument to a UInt32 Series (a gather index)."""
    if isinstance(positions, pl.Series):
        return positions.cast(pl.UInt32)
    return pl.Series(list(positions), dtype=pl.UInt32)


class ParquetSource(ColumnSource):
    """A staged feed on disk, addressed per column and per row window.

    ``paths`` is a list of part files produced by one staging pass; they are
    read as a single logical table, in write order, which is the original file
    order.
    """

    def __init__(self, paths, workdir=None):
        self._paths = [str(p) for p in paths]
        self._workdir = Path(workdir) if workdir is not None else None
        self._schema = dict(pl.read_parquet_schema(self._paths[0]))
        self.columns = list(self._schema)
        # Row count from the Parquet footer metadata: no column is decoded.
        self.height = (
            pl.scan_parquet(self._paths).select(pl.len()).collect().item()
            if self._paths
            else 0
        )

    def digest(self, column: str):
        """Streaming projection: only the hashes and the flag land in memory.

        Measured on the 840 MB Description column: 0.19 s and a 241 MB
        transient, against 0.15 s and 840 MB for decoding the column itself.
        The bytes are read exactly once and never accumulate: what comes back
        is 8 bytes per row per hash.

        One column per scan, deliberately. Hashing a batch of eight in a single
        scan was measured 1.7 s faster on the reference pair and 645 MB heavier
        -- the decoder holds every column of the batch in flight at once, and
        how much that costs depends on which columns happen to be adjacent,
        which is not something a memory budget can rely on.
        """
        frame = (
            pl.scan_parquet(self._paths)
            .select(_digest_exprs(column, self._schema[column]))
            .collect()
        )
        return frame["__h0"], frame["__h1"], frame["__empty"]

    def values(self, column: str, positions) -> pl.Series:
        """Values at ``positions``, read one bounded row window at a time.

        The requested positions are arbitrary (they come from an alignment
        permutation), so they are sorted first, read window by window over
        sorted row ranges, and scattered back into the caller's order. Every
        window is a slice the Parquet reader can satisfy without touching the
        rest of the file.
        """
        # Imported here, not at module level: the staging child process imports
        # this module only to reach ``FileReader``, and numpy pulls in OpenBLAS,
        # which is enough extra commit charge to trip the child's own cap.
        import numpy as np

        pos = _as_positions(positions)
        if len(pos) == 0:
            return pl.Series(column, [], dtype=self._schema[column])

        raw = pos.to_numpy()
        order = np.argsort(raw, kind="stable")
        ordered = raw[order]

        parts = []
        start = 0
        while start < ordered.size:
            base = int(ordered[start])
            stop = base + _VALUE_WINDOW_ROWS
            end = int(np.searchsorted(ordered, stop, side="left"))
            if end <= start:  # a single position far from the rest
                end = start + 1
            window = (
                pl.scan_parquet(self._paths)
                .slice(base, stop - base)
                .select(pl.col(column))
                .collect()[column]
            )
            parts.append(window.gather(_as_positions(ordered[start:end] - base)))
            start = end

        merged = parts[0] if len(parts) == 1 else pl.concat(parts)
        if not np.array_equal(order, np.arange(raw.size)):
            merged = merged.gather(_as_positions(np.argsort(order, kind="stable")))
        return merged.rename(column)

    def read(self, columns) -> pl.DataFrame:
        return densify(pl.read_parquet(self._paths, columns=list(columns)))

    def close(self) -> None:
        """Delete the staged parts. See ``core.tempdirs`` for why this retries.

        The parts are read while the diff runs, and the close can happen on
        the force-exit path, where the worker may still be reading one. A
        plain ``rmtree`` would then fail silently and leave a copy of the feed
        on disk; ``discard`` waits out the reader and, failing that, retries
        at interpreter exit.
        """
        if self._workdir is not None:
            discard(self._workdir)
            self._workdir = None
