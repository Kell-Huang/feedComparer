"""Column-addressable sources for the comparison stage.

A pair is compared **one column group at a time** so that the peak working set
is one group, not one whole feed. The diff engine therefore needs a way to ask
for "these columns" without caring where the bytes come from:

  - ``FrameSource``   an already-materialised frame: Excel, XML and ZIP inputs
                      (their parsers need the whole document anyway) plus any
                      file small enough that the in-memory path is cheaper
                      than staging.
  - ``ParquetSource`` a staged copy on disk, read back with column projection.
                      Staging is what lets a multi-GiB CSV be compared with a
                      peak that does not scale with the file: the file is
                      parsed once into bounded chunks, and every later read
                      touches only the columns it needs.

Both are context managers. ``close()`` on a ``ParquetSource`` deletes the
staged parts, so a pair never leaves gigabytes behind on a crash path — the
validator closes each source in a ``finally``.
"""

import shutil
from pathlib import Path

import polars as pl


class ColumnSource:
    """Header + height + "read these columns" — the whole surface the diff needs."""

    columns: list
    height: int

    def read(self, columns) -> pl.DataFrame:
        raise NotImplementedError

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.close()


class FrameSource(ColumnSource):
    """A frame that is already in memory.

    ``read`` is a ``select``, which shares the kept columns' buffers: asking
    for a group costs a new header, not a copy of the data.
    """

    def __init__(self, df: pl.DataFrame):
        self._df = df
        self.columns = list(df.columns)
        self.height = df.height

    def read(self, columns) -> pl.DataFrame:
        return self._df.select(list(columns))

    def close(self) -> None:
        self._df = None


class ParquetSource(ColumnSource):
    """A staged feed on disk, read back with column projection.

    ``paths`` is a list of part files produced by one staging pass; they are
    read as a single logical table, in write order, which is the original file
    order. Projection happens in the Parquet reader, so a group read only
    decodes the columns it asked for.
    """

    def __init__(self, paths, workdir=None):
        self._paths = [str(p) for p in paths]
        self._workdir = Path(workdir) if workdir is not None else None
        schema = pl.read_parquet_schema(self._paths[0])
        self.columns = list(schema)
        # Row count from the Parquet footer metadata: no column is decoded.
        self.height = (
            pl.scan_parquet(self._paths).select(pl.len()).collect().item()
            if self._paths
            else 0
        )

    def read(self, columns) -> pl.DataFrame:
        return pl.read_parquet(self._paths, columns=list(columns))

    def close(self) -> None:
        if self._workdir is not None:
            shutil.rmtree(self._workdir, ignore_errors=True)
            self._workdir = None
