"""Multi-format file readers for CSV / Excel / XML / ZIP inputs.

The DebugLogger instance is shared with the caller. All read methods take an
explicit ``filename`` argument so log output stays correct under concurrent
access; relying on a shared ``logger.current_file`` races across threads.

Type policy
-----------
CSV and XML sources are read as **strings** (``infer_schema_length=0``).
A feed comparison tool must compare what the feed actually says, so letting
Polars infer numeric/datetime dtypes is counter-productive: a column whose
first 100 rows are integers but whose row 5000 is ``"N/A"`` would silently
turn that value into ``null`` under ``ignore_errors=True``, hiding a real
difference. Strings also make the cross-format comparisons in
``ColumnMatchStats`` (numeric / date / bool equivalence) work uniformly.

Excel keeps native dtypes because the workbook itself carries them and both
sides of a pair are read the same way.

Encoding policy
---------------
Polars' CSV reader only accepts UTF-8 (``utf8`` / ``utf8-lossy``), so the
previous encoding-retry loop could never read a GBK file. We sniff the
encoding from a 1 MB prefix with an incremental decoder (which tolerates a
multi-byte character split across the sample boundary), pass UTF-8 files
straight to Polars so it can stream them, and stream-transcode anything else
to a temporary UTF-8 file so memory stays bounded for large inputs.

Memory policy
-------------
Reading a CSV with Polars costs about 3x the file size at peak: the reader
holds the file and then builds the frame. That is fine for a normal feed and
hopeless for a multi-GiB one. ``open_source`` therefore returns a
*column source* rather than a frame, and files above a size threshold are
staged to Parquet first — parsed once in a single streaming pass, then read
back one column group at a time. The thresholds and their trade-offs are
documented next to ``_STAGE_THRESHOLD_BYTES``. Files below the threshold take
exactly the old path, so a normal run is unaffected.
"""

import codecs
import csv
import io
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import polars as pl

from .columns import ColumnSource, FrameSource, ParquetSource
from .logger import DebugLogger
from .tempdirs import discard, make_dir, make_file

SUPPORTED_EXTENSIONS = {".csv", ".xlsx", ".xls", ".xml", ".zip"}
ARCHIVE_EXTENSIONS = {".csv", ".xlsx", ".xls", ".xml"}

# Encoding candidates, in preference order. latin-1 is the last resort because
# it can decode any byte sequence and therefore never fails.
_ENCODINGS = ("utf-8-sig", "utf-8", "gb18030", "big5", "cp1252", "latin-1")
_UTF8_ENCODINGS = {"utf-8", "utf-8-sig"}

_SNIFF_SAMPLE_SIZE = 1 << 20  # 1 MB
_TRANSCODE_CHUNK = 1 << 20  # 1 MB

_DELIMITERS = "|;\t,~^"
_DELIMITER_CANDIDATES = ("|", "\t", ";", ",", "~", "^")

# Single pass: strip the XML declaration (only at the very start) and every
# character outside the XML 1.0 legal set. One regex pass = one string copy
# instead of the previous four.
_XML_CLEAN_RE = re.compile(
    r"\A\s*<\?xml[^>]*\?>"
    r"|[^\u0009\u000A\u000D\u0020-\uD7FF\uE000-\uFFFD\U00010000-\U0010FFFF]",
    re.IGNORECASE,
)

_REPEATING_TAGS = ("item", "product", "offer", "record", "row", "entry")

# ---------------------------------------------------------------------------
# Staging thresholds
# ---------------------------------------------------------------------------
#
# Staging trades disk and one extra parse for a peak that no longer scales with
# the file. It is only worth paying when the in-memory path would actually be
# expensive, so the decision is made from the file size on disk:
#
#   <= _STAGE_THRESHOLD_BYTES      read straight into memory, exactly as before
#   >  _STAGE_THRESHOLD_BYTES      stage to Parquet, compare by column group
#
# Within the staged path there is a second split. The Polars reader is roughly
# 30x faster than the stdlib one but needs the whole file in memory while it
# parses (a 196 MB CSV peaks at 615 MB just to read), so it is used only up to
# _POLARS_STAGE_LIMIT. Above that the file is sunk to Parquet by the streaming
# engine, which peaks between 0.6 and 1.5 GB from 317 MB to 2.7 GB of input,
# or -- for feeds the strict reader cannot represent -- walked by the stdlib
# reader, which keeps a flat peak (600 MB on a 4.3 GB feed with 64 MB chunks)
# at a rate that tracks rows per GB rather than bytes: 37 s/GB on narrow
# feeds, 13-15 s/GB on a 111-column catalogue feed.
_STAGE_THRESHOLD_BYTES = 128 * 1024 * 1024
_POLARS_STAGE_LIMIT = 256 * 1024 * 1024
# XML amplifies far more than CSV during the in-memory parse (raw bytes ->
# decoded text -> element tree -> list of dicts -> frame, ~11x measured), so
# the point where staging pays off arrives much earlier.
_XML_STAGE_THRESHOLD_BYTES = 32 * 1024 * 1024

# Read cost classes. A byte count says how big a file is; this says what
# reading it costs, which is what the validator's concurrency plan needs:
# a 200 MB CSV peaks near a gigabyte while it is staged, and running four of
# those at once multiplies the footprint without multiplying the throughput.
TIER_IN_MEMORY = 0  # whole file materialised (below thresholds, Excel, ZIP)
TIER_STAGED = 1  # staged through a C-level parser; bounded by file size
TIER_STREAMED = 2  # staged through the stdlib CSV loop; flat but Python-bound

# Bounds on one staged part. The row cap alone is meaningless for a catalogue
# feed whose rows carry multi-KB descriptions: 200k such rows is 2 GB of text,
# and the frame built from them peaked at 9.4 GB on a real 4.3 GB Amazon feed
# -- the whole pair, in memory at once, twice over. The byte budget is what
# actually bounds a part; the row cap only stops a narrow feed from producing
# millions of one-line parts.
_STAGE_CHUNK_ROWS = 200_000
_STAGE_CHUNK_BYTES = 64 * 1024 * 1024
# Rows per row group in a staged Parquet part, for the same reason: it is the
# writer's buffer size, and a row count is a poor proxy for bytes. 5k keeps a
# 4.3 GB wide feed at 1.4 GB instead of 3.4 GB with no time cost.
_STAGE_ROW_GROUP = 5_000
# A rejected streaming attempt is expensive in proportion to the file (see
# _stage_csv_sink), and its cost is not stable run to run -- the same 4.3 GB
# input has measured 1.3 GB to 3.2 GB of working set. From this size on the
# attempt therefore runs in a child process with a commit cap, so the worst
# case is a number we choose rather than one we observe:
#
#   cap = max(1 GB, 0.45 x file size)
#
# On the 4.3 GB feeds behind that measurement: the clean one needs 1.4 GB and
# still succeeds, the defective one is stopped at 2.0 GB instead of reaching
# 5.1 GB of commit, and the fallback parser still runs at 600 MB. The child
# costs one interpreter start (~0.7 s) on inputs this large. Below the
# threshold the attempt stays inline: at that size the damage is bounded by the
# file anyway, and the spawn would be a measurable share of the work.
_SINK_CHILD_MIN_BYTES = 512 * 1024 * 1024
_SINK_CHILD_CAP_RATIO = 0.45
_SINK_CHILD_CAP_MIN = 1024 * 1024 * 1024
# Escape hatch: set this to keep the attempt in-process (the pre-cap behaviour).
_SINK_CHILD_DISABLE_ENV = "FEED_NO_SINK_CHILD"
_SINK_CHILD_EXIT_NO_CAP = 4
_SINK_CHILD_SCRIPT = Path(__file__).with_name("_sink_attempt.py")
_XML_STAGE_CHUNK_ROWS = 50_000
# Cleared rows per container before ElementTree drops the processed siblings.
_XML_CLEAR_EVERY = 2_000


def read_tier(file_path) -> int:
    """Cost class of reading ``file_path`` -- see the ``TIER_*`` constants.

    Only CSV and XML have a staged path. Excel and ZIP are always parsed
    whole by their libraries, so their tier is the in-memory one no matter
    how large they are -- staging them would add a copy, not remove one.
    """
    path = Path(file_path)
    suffix = path.suffix.lower()
    if suffix not in {".csv", ".xml"}:
        return TIER_IN_MEMORY
    try:
        size = path.stat().st_size
    except OSError:
        return TIER_IN_MEMORY
    if suffix == ".csv":
        if size > _POLARS_STAGE_LIMIT:
            return TIER_STREAMED
        return TIER_STAGED if size > _STAGE_THRESHOLD_BYTES else TIER_IN_MEMORY
    return TIER_STAGED if size > _XML_STAGE_THRESHOLD_BYTES else TIER_IN_MEMORY


class _XmlFallback(Exception):
    """Raised when the streaming XML path cannot represent a document.

    Only used to hand control back to the in-memory parser; never escapes
    :meth:`FileReader.open_source`.
    """


def _clean_tag(tag: str) -> str:
    """Strip ``{namespace}`` URIs and short ``g:`` style prefixes from a tag."""
    if not isinstance(tag, str):
        return str(tag)
    if "}" in tag:
        tag = tag.split("}", 1)[1]
    if ":" in tag:
        head, _, tail = tag.partition(":")
        if len(head) <= 3:
            tag = tail
    return tag


def _dedupe_headers(names: list) -> list:
    """Rename repeated column names to ``name_duplicated_N`` like Polars.

    ``pl.DataFrame(rows, schema=list_of_names)`` raises ``DuplicateError`` for
    a repeated name, whereas Polars' own CSV reader silently renames the later
    occurrences. Match that behaviour so the lenient fallback stays at least
    as tolerant as the strict path it replaces.
    """
    seen: dict = {}
    result = []
    for name in names:
        if name in seen:
            seen[name] += 1
            result.append(f"{name}_duplicated_{seen[name] - 1}")
        else:
            seen[name] = 0
            result.append(name)
    return result


# ---------------------------------------------------------------------------
# Chunked parsing for the lenient CSV fallback
# ---------------------------------------------------------------------------

# Number of parsed rows accumulated before pushing into a Polars frame. Kept
# small enough that the Python-side list-of-lists overhead stays bounded to a
# single chunk for very large (multi-GiB) inputs, while large enough that the
# per-chunk DataFrame + concat overhead stays negligible.
_CSV_CHUNK_ROWS = 200_000


def _parse_rows_in_chunks(
    reader, header: list, chunk_rows: int = _CSV_CHUNK_ROWS, chunk_bytes: int = 0
):
    """Yield DataFrames built from ``reader`` in bounded-size chunks.

    ``csv.reader`` already resolves quote-aware records (including embedded
    newlines), so here we only need to buffer a bounded number of *parsed rows*
    before handing them to Polars and releasing the Python objects. Each chunk
    is padded/truncated to the header width first.

    A chunk ends at whichever of ``chunk_rows`` or ``chunk_bytes`` is reached
    first. The byte count is the sum of the field lengths plus one separator
    per field, i.e. the row's size on disk -- close enough to its size in
    memory (a Polars string view is 16 bytes plus the text) to bound the chunk
    to a predictable order of magnitude, and cheap to compute next to parsing
    the row in the first place.
    """
    chunk = []
    size = 0
    for row in reader:
        if len(row) < len(header):
            row.extend([""] * (len(header) - len(row)))
        elif len(row) > len(header):
            row = row[: len(header)]
        chunk.append(row)
        size += sum(map(len, row)) + len(row)
        if len(chunk) >= chunk_rows or (chunk_bytes and size >= chunk_bytes):
            yield pl.DataFrame(chunk, schema=header, orient="row")
            chunk = []
            size = 0
    if chunk:
        yield pl.DataFrame(chunk, schema=header, orient="row")


def _fill_empty_strings(df: pl.DataFrame) -> pl.DataFrame:
    """Replace nulls with "" for string columns only.

    ``DataFrame.fill_null("")`` raises for numeric/datetime columns, so the
    previous blanket call could not read an Excel file with a sparse numeric
    column at all.
    """
    str_cols = [name for name, dtype in df.schema.items() if dtype == pl.String]
    if str_cols:
        df = df.with_columns([pl.col(c).fill_null("") for c in str_cols])
    return df


def _csv_frames(stream, separator: str, chunk_rows: int, chunk_bytes: int = 0):
    """Read one CSV header and return ``(header, chunk iterator)``.

    ``stream`` is any text iterator: a file opened with ``newline=""`` or an
    ``io.StringIO``. ``csv.reader`` resolves quote-aware records from it,
    including newlines embedded in a quoted field, so the caller only has to
    consume bounded chunks.

    ``chunk_bytes`` bounds a chunk by the text it holds rather than by its row
    count. A row count alone says nothing about memory when rows differ in
    width by two orders of magnitude: 200k rows of a narrow feed is a few MB,
    the same 200k rows of a catalogue with multi-KB HTML descriptions is
    several GB. ``0`` disables the byte bound, which is what the in-memory
    path wants -- it is building exactly one frame and the row cap is enough.
    """
    reader = csv.reader(stream, delimiter=separator)
    try:
        header = _dedupe_headers(next(reader))
    except StopIteration:
        raise ValueError("CSV is empty") from None
    return header, _parse_rows_in_chunks(reader, header, chunk_rows, chunk_bytes)


def _empty_frame(header: list) -> pl.DataFrame:
    """A zero-row frame carrying the CSV's column names and String schema."""
    return pl.DataFrame(
        {name: [] for name in header},
        schema={name: pl.String for name in header},
    )


def _record_from_element(item) -> dict:
    """Flatten one repeating element into a record dict.

    Nested elements are flattened as ``parent_child``. Attributes are kept
    with an ``@`` prefix. Namespace URIs and prefixes are stripped so that
    ``g:id`` and ``{http://...}id`` both become ``id``.
    """
    record = {}
    for child in item:
        child_tag = _clean_tag(child.tag)
        grandchildren = list(child)
        if grandchildren:
            for subchild in grandchildren:
                key = f"{child_tag}_{_clean_tag(subchild.tag)}"
                record[key] = (subchild.text or "").strip()
        else:
            record[child_tag] = (child.text or "").strip()
    for key, val in item.attrib.items():
        record[f"@{_clean_tag(key)}"] = val
    return record


def _record_keys(item) -> list:
    """The field names :func:`_record_from_element` would produce.

    Same names, same order, no values: the first pass over a staged XML file
    exists only to learn the column set, and flattening every row into a dict
    of stripped strings to throw the dict away doubles the cost of that pass.
    Repeated names are left in place -- the caller de-duplicates in first-seen
    order, which is the order ``dict`` insert would have produced anyway.
    """
    keys = []
    for child in item:
        child_tag = _clean_tag(child.tag)
        if len(child):
            keys.extend(f"{child_tag}_{_clean_tag(grand.tag)}" for grand in child)
        else:
            keys.append(child_tag)
    keys.extend(f"@{_clean_tag(name)}" for name in item.attrib)
    return keys


def _element_records(root) -> list:
    """Flatten repeating child elements under ``root`` into record dicts."""
    items = []
    for tag in _REPEATING_TAGS:
        items = root.findall(f".//{tag}")
        if not items:
            items = root.findall(f".//{{*}}{tag}")
        if items:
            break
    if not items:
        items = list(root)

    return [_record_from_element(item) for item in items]


def _iter_xml_records(stream, keys_only: bool = False):
    """Yield record dicts from a binary XML stream, one element at a time.

    The in-memory parser decodes the whole file, builds a full element tree,
    turns it into a list of dicts and finally a frame: four copies of the feed
    alive at once, ~11x the raw size. This walks the document instead and
    hands each completed repeating element to the caller as soon as it closes,
    clearing it behind itself, so the tree never grows past a few hundred
    elements.

    ``keys_only`` yields the field-name list of each record instead of the
    record itself. The staging pass that discovers columns does not need the
    values, and skipping them halves its work.

    Layout detection mirrors :func:`_element_records`: the first element whose
    tag is one of ``_REPEATING_TAGS`` wins; failing that, direct children of
    the root are the rows. A document that mixes both shapes (a wrapper *and*
    row elements directly under the root) cannot be classified until the end,
    so it raises :class:`_XmlFallback` and the caller uses the in-memory
    parser instead of guessing.
    """
    flatten = _record_keys if keys_only else _record_from_element
    stack = []
    mode = None  # None until the layout is known, then "repeating" / "root"
    target_tag = None
    container = None
    root_records = []
    since_clear = 0

    for event, elem in ET.iterparse(stream, events=("start", "end")):
        if event == "start":
            stack.append(elem)
            continue

        stack.pop()
        tag = _clean_tag(elem.tag)
        parent = stack[-1] if stack else None

        if mode == "repeating":
            if tag == target_tag:
                yield flatten(elem)
                elem.clear()
                since_clear += 1
                if container is not None and since_clear >= _XML_CLEAR_EVERY:
                    # Drop the siblings already yielded: the parser appends
                    # later rows to this same container, so clearing its child
                    # list frees the old ones without disturbing the walk.
                    container.clear()
                    since_clear = 0
            continue

        if mode == "root":
            if tag == target_tag:
                yield flatten(elem)
                elem.clear()
                since_clear += 1
                if container is not None and since_clear >= _XML_CLEAR_EVERY:
                    container.clear()
                    since_clear = 0
            continue

        if tag in _REPEATING_TAGS:
            mode, target_tag, container = "repeating", tag, parent
            root_records = []
            yield flatten(elem)
            elem.clear()
        elif len(stack) == 1:
            # A direct child of the document root, with no repeating tag seen
            # anywhere yet. A leaf is a row; a wrapper is held back in case the
            # whole document turns out to be ``list(root)``.
            if len(elem):
                root_records.append(flatten(elem))
                elem.clear()
            else:
                if root_records:
                    # Wrapper *and* row elements directly under the root: the
                    # two candidate layouts disagree, so stop and let the
                    # in-memory parser decide.
                    raise _XmlFallback("mixed root layout")
                mode, target_tag, container = "root", tag, parent
                yield flatten(elem)
                elem.clear()

    for record in root_records:
        yield record


class FileReader:
    """Read CSV, Excel, XML and ZIP-embedded inputs into Polars DataFrames."""

    def __init__(self, logger: DebugLogger):
        self.logger = logger

    # ------------------------------------------------------------------
    # Encoding
    # ------------------------------------------------------------------

    @staticmethod
    def _sniff_encoding(sample: bytes) -> str:
        """Detect the most likely encoding for a byte sample.

        Uses an incremental decoder with ``final=False`` so a multi-byte
        character split across the sample boundary does not produce a false
        negative.
        """
        for enc in _ENCODINGS:
            try:
                decoder = codecs.getincrementaldecoder(enc)()
                decoder.decode(sample, final=False)
                return enc
            except (UnicodeDecodeError, LookupError):
                continue
        return "latin-1"

    def _detect_encoding(self, file_path: Path) -> str:
        try:
            with open(file_path, "rb") as f:
                sample = f.read(_SNIFF_SAMPLE_SIZE)
        except OSError:
            return "utf-8"
        return self._sniff_encoding(sample)

    def _transcode_to_temp(self, file_path: Path, encoding: str) -> Path:
        """Stream-decode ``file_path`` into a temporary UTF-8 file."""
        fd, tmp_path = make_file("feed_transcoded_", ".csv")
        try:
            with (
                open(file_path, "rb") as src,
                os.fdopen(fd, "w", encoding="utf-8", newline="") as dst,
            ):
                decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
                while True:
                    chunk = src.read(_TRANSCODE_CHUNK)
                    if not chunk:
                        break
                    dst.write(decoder.decode(chunk))
                dst.write(decoder.decode(b"", final=True))
        except Exception:
            discard(tmp_path)
            raise
        return tmp_path

    # ------------------------------------------------------------------
    # Delimiters
    # ------------------------------------------------------------------

    @staticmethod
    def _sniff_delimiter(sample_text: str) -> str:
        try:
            return csv.Sniffer().sniff(sample_text, delimiters=_DELIMITERS).delimiter
        except Exception:
            return ","

    def _detect_separator(self, file_path: Path) -> str:
        """Auto-detect the CSV delimiter of a file on disk."""
        encoding = self._detect_encoding(file_path)
        try:
            with open(file_path, "r", encoding=encoding, errors="replace") as f:
                sample = f.read(8192)
        except OSError:
            return ","
        return self._sniff_delimiter(sample)

    def _detect_separator_from_bytes(self, data: bytes) -> str:
        """Auto-detect the CSV delimiter from an in-memory payload."""
        text = data.decode(self._sniff_encoding(data), errors="replace")
        return self._sniff_delimiter(text[:8192])

    # ------------------------------------------------------------------
    # CSV
    # ------------------------------------------------------------------

    @staticmethod
    def _csv_options(separator: str) -> dict:
        return {
            # Read every column as a string: see the module docstring.
            "infer_schema_length": 0,
            "separator": separator,
            "has_header": True,
            # Disable Polars' default null-string list (e.g. "null", "N/A") so a
            # literal cell whose text is "null" is kept verbatim. Note this does
            # NOT keep empty fields as "" — empty cells become null because
            # ``empty_string_is_null`` defaults to True. The downstream stats
            # layer already normalises null and "" as equivalent, so this is
            # intentional.
            "null_values": [],
            "truncate_ragged_lines": True,
            "encoding": "utf8",
        }

    def _read_csv_bytes(self, raw: bytes, separator: str) -> pl.DataFrame:
        """Parse an in-memory CSV payload. Non-UTF-8 payloads are transcoded."""
        encoding = self._sniff_encoding(raw)
        if encoding not in _UTF8_ENCODINGS:
            raw = raw.decode(encoding, errors="replace").encode("utf-8")
        elif encoding == "utf-8-sig":
            raw = raw.decode("utf-8-sig").encode("utf-8")
        return pl.read_csv(raw, **self._csv_options(separator))

    def _read_csv_path(
        self, file_path: Path, separator: str, n_rows: int = None
    ) -> pl.DataFrame:
        """Parse a CSV on disk, letting Polars stream it when it is UTF-8."""
        encoding = self._detect_encoding(file_path)
        options = self._csv_options(separator)
        if n_rows is not None:
            options["n_rows"] = n_rows
        if encoding in _UTF8_ENCODINGS:
            return pl.read_csv(str(file_path), **options)

        self.logger.debug(
            f"  Non-UTF-8 source detected ({encoding}); transcoding to UTF-8",
            filename=file_path.name,
        )
        tmp_path = self._transcode_to_temp(file_path, encoding)
        try:
            return pl.read_csv(str(tmp_path), **options)
        finally:
            discard(tmp_path)

    def _read_csv_lenient(
        self,
        raw_bytes: bytes,
        separator: str,
        filename: str,
    ) -> pl.DataFrame:
        """Parse in-memory CSV with Python's stdlib csv, tolerating bad quotes.

        Polars raises on an unescaped quote ("field is not properly escaped"),
        and disabling quote handling with ``quote_char=None`` would break
        quoted fields that legitimately wrap a delimiter. The stdlib reader is
        the middle ground: it keeps quote awareness (so ``"a,b"`` stays one
        field) but does not abort on an unbalanced quote — it recovers as well
        as it can. Used only as a fallback when the strict Polars parse fails.

        This byte-based variant serves ZIP members, whose payload is already
        in memory. Callers reading from disk should use
        :meth:`_read_csv_lenient_path`, which never materialises the file.
        """
        encoding = self._sniff_encoding(raw_bytes)
        text = raw_bytes.decode(encoding, errors="replace")
        return self._concat_csv(
            io.StringIO(text),
            separator,
            # splitlines keeps this path byte-identical to the previous
            # behaviour, including lone-CR line endings.
            split_lines=True,
        )

    def _read_csv_lenient_path(
        self,
        file_path: Path,
        separator: str,
        filename: str,
    ) -> pl.DataFrame:
        """Lenient parse of a file on disk, decoded incrementally.

        The previous implementation read the whole file into ``bytes``, decoded
        all of it into one ``str`` and then split it into a list of lines —
        three full copies of the feed before a single row was parsed. Opening
        the file as text and letting ``csv.reader`` pull lines from it keeps
        one buffer of the file alive instead of three.
        """
        encoding = self._detect_encoding(file_path)
        with open(
            file_path, "r", encoding=encoding, errors="replace", newline=""
        ) as stream:
            return self._concat_csv(stream, separator)

    @staticmethod
    def _concat_csv(stream, separator: str, split_lines: bool = False):
        """Concatenate a chunked lenient parse into one frame.

        ``split_lines`` reproduces the historical ``str.splitlines`` split for
        byte payloads. File handles are iterated directly: opening with
        ``newline=""`` gives universal-newline splitting without translating
        the endings, which is what the ``csv`` module expects.
        """
        source = stream.read().splitlines(keepends=True) if split_lines else stream
        header, frames = _csv_frames(source, separator, _CSV_CHUNK_ROWS)
        collected = list(frames)
        if not collected:
            return _empty_frame(header)
        if len(collected) == 1:
            return collected[0]
        return pl.concat(collected, how="vertical")

    def _read_csv_with_retry(
        self,
        file_path: Path,
        filename: str,
        is_zip: bool = False,
        zip_file=None,
        csv_name: str = None,
    ) -> pl.DataFrame:
        # Zip members are already in memory; on-disk files are streamed by
        # Polars to keep peak memory bounded for large inputs.
        if is_zip:
            with zip_file.open(csv_name) as f:
                raw_bytes = f.read()
            sep = self._detect_separator_from_bytes(raw_bytes)
            read_strict = lambda delimiter: self._read_csv_bytes(raw_bytes, delimiter)
        else:
            sep = self._detect_separator(file_path)
            read_strict = lambda delimiter: self._read_csv_path(file_path, delimiter)

        def _read_lenient(delimiter: str) -> pl.DataFrame:
            # Only reached when strict parsing fails; the fallback re-reads the
            # file with the stdlib parser instead of holding the bytes twice.
            if is_zip:
                self.logger.debug(
                    "  Falling back to lenient parse of the ZIP member",
                    filename=filename,
                )
                return self._read_csv_lenient(raw_bytes, delimiter, filename)
            self.logger.debug(
                "  Falling back to the streaming lenient parse",
                filename=filename,
            )
            return self._read_csv_lenient_path(file_path, delimiter, filename)

        try:
            df = read_strict(sep)
        except Exception:
            # Strict parsing failed (e.g. an unescaped quote inside a long
            # description column). Fall back to the stdlib reader, which keeps
            # quote awareness but does not abort on an unbalanced quote.
            self.logger.debug(
                "  Strict CSV parse failed; retrying with lenient stdlib reader",
                filename=filename,
            )
            try:
                df = _read_lenient(sep)
            except Exception as e:
                source = f"{file_path}::{csv_name}" if is_zip else str(file_path)
                raise ValueError(f"Cannot read CSV: {source} - {e}") from e

        if df.width == 1:
            # A single column usually means the sniffer guessed wrong (common
            # with single-column or heavily-quoted files).
            self.logger.debug(
                "  Only 1 column detected, retrying other delimiters...",
                filename=filename,
            )
            best_df = df
            for delimiter in _DELIMITER_CANDIDATES:
                if delimiter == sep:
                    continue
                try:
                    candidate = read_strict(delimiter)
                except Exception:
                    try:
                        candidate = _read_lenient(delimiter)
                    except Exception:
                        continue
                if candidate.width > best_df.width:
                    best_df = candidate
                if best_df.width >= 3:
                    break
            df = best_df
        return df

    # ------------------------------------------------------------------
    # XML
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_xml_root(text: str, filename: str, logger: DebugLogger):
        """Parse XML text, degrading from strict to lenient parsers."""
        try:
            return ET.fromstring(text), "ElementTree"
        except ET.ParseError:
            pass

        try:
            import lxml.etree as lxml_etree
        except ImportError:
            raise ValueError(
                "Malformed XML and lxml is not installed, so recovery parsing "
                "is unavailable. Install lxml (see requirements.txt)."
            ) from None

        try:
            parser = lxml_etree.XMLParser(recover=True, huge_tree=True)
            return lxml_etree.fromstring(text, parser=parser), "lxml (recover)"
        except Exception:
            pass

        try:
            parser = lxml_etree.HTMLParser(recover=True)
            root = lxml_etree.fromstring(text, parser=parser)
            if root is not None and root.tag == "html":
                body = root.find("body")
                if body is not None and len(body) > 0:
                    root = body
            return root, "lxml (HTML fallback)"
        except Exception as e:
            raise ValueError(f"Could not parse XML: {e}") from e

    def _xml_dataframe(self, raw_bytes: bytes, filename: str) -> pl.DataFrame:
        if raw_bytes[:3] == b"\xef\xbb\xbf":
            raw_bytes = raw_bytes[3:]

        text = raw_bytes.decode("utf-8", errors="replace")
        text = _XML_CLEAN_RE.sub("", text)

        root, parser_name = self._parse_xml_root(text, filename, self.logger)
        self.logger.debug(f"  Parsed with {parser_name}", filename=filename)

        if root is None:
            raise ValueError("Could not find repeating data elements in XML")

        records = _element_records(root)
        if not records:
            raise ValueError("No data extracted from XML")

        df = pl.from_dicts(records, infer_schema_length=None)
        df = _fill_empty_strings(df).select(pl.all().cast(pl.String, strict=False))
        self.logger.debug(
            f"  XML converted: {df.height:,} rows, {df.width} cols",
            filename=filename,
        )
        return df

    def _read_xml_file(self, file_path: Path, filename: str) -> pl.DataFrame:
        self.logger.debug("  Parsing XML file...", filename=filename)
        with open(file_path, "rb") as f:
            raw_bytes = f.read()
        return self._xml_dataframe(raw_bytes, filename)

    # ------------------------------------------------------------------
    # ZIP
    # ------------------------------------------------------------------

    def _read_zip_file(self, file_path: Path, filename: str) -> pl.DataFrame:
        """Read the first supported file from a ZIP archive."""
        self.logger.debug(f"  Opening ZIP file: {file_path.name}", filename=filename)
        with zipfile.ZipFile(file_path, "r") as zf:
            for name in zf.namelist():
                if name.endswith("/"):
                    continue
                ext = Path(name).suffix.lower()
                if ext not in ARCHIVE_EXTENSIONS:
                    continue
                self.logger.debug(f"  Reading '{name}' from ZIP", filename=filename)
                if ext == ".csv":
                    return self._read_csv_with_retry(
                        file_path,
                        filename,
                        is_zip=True,
                        zip_file=zf,
                        csv_name=name,
                    )
                if ext in {".xlsx", ".xls"}:
                    with zf.open(name) as f:
                        return self._read_excel_bytes(f.read())
                # .xml: reuse the same extraction path as a plain XML file so
                # both produce identical columns.
                with zf.open(name) as f:
                    return self._xml_dataframe(f.read(), filename)
        raise ValueError(
            f"No supported file (CSV/Excel/XML) found inside ZIP: {file_path.name}"
        )

    # ------------------------------------------------------------------
    # Excel
    # ------------------------------------------------------------------

    @staticmethod
    def _excel_options() -> dict:
        return {
            # Same policy as CSV: keep the raw textual representation so a
            # mixed column cannot have values coerced to null by inference.
            "infer_schema_length": 0,
            "has_header": True,
        }

    def _read_excel_path(self, path: Path) -> pl.DataFrame:
        try:
            df = pl.read_excel(str(path), **self._excel_options())
        except Exception as e:
            raise ValueError(
                f"Cannot read Excel file {path.name}: {e}. Excel support "
                "requires the 'fastexcel' package (see requirements.txt)."
            ) from e
        return _fill_empty_strings(df)

    def _read_excel_bytes(self, raw: bytes) -> pl.DataFrame:
        try:
            df = pl.read_excel(raw, **self._excel_options())
        except Exception as e:
            raise ValueError(f"Cannot read Excel member inside ZIP: {e}") from e
        return _fill_empty_strings(df)

    # ------------------------------------------------------------------
    # Staging
    # ------------------------------------------------------------------

    def should_stage(self, file_path) -> bool:
        """Whether this file is big enough that staging pays for itself.

        A thin wrapper over :func:`read_tier`: one definition of the size
        thresholds drives both the read path and the concurrency plan, so the
        two can never disagree about which files are the expensive ones.
        """
        return read_tier(file_path) != TIER_IN_MEMORY

    def open_source(self, file_path, filename=None, low_memory=None) -> ColumnSource:
        """Open a file as a column-addressable source.

        ``low_memory`` forces the staged path on or off; ``None`` decides from
        the file size (see :meth:`should_stage`). A file that is not staged is
        read exactly as before and wrapped in a :class:`FrameSource`.
        """
        path = Path(file_path)
        filename = filename or path.name
        if low_memory is None:
            low_memory = self.should_stage(path)
        if low_memory:
            staged = self._try_stage(path, filename)
            if staged is not None:
                return staged
        return FrameSource(self._read_file(path, filename))

    def _try_stage(self, path: Path, filename: str):
        """Stage ``path`` into Parquet parts, or return None to fall back."""
        suffix = path.suffix.lower()
        if suffix not in {".csv", ".xml"}:
            return None

        workdir = make_dir("feed_stage_")
        try:
            if suffix == ".csv":
                parts = self._stage_csv(path, filename, workdir)
            else:
                parts = self._stage_xml(path, filename, workdir)
            if not parts:
                discard(workdir)
                return None
        except Exception:
            discard(workdir)
            raise

        self.logger.debug(
            f"  Staged to {len(parts)} Parquet part(s) for column-wise reads",
            filename=filename,
        )
        return ParquetSource(parts, workdir)

    def _stage_csv(self, path: Path, filename: str, workdir: Path) -> list:
        """Write a CSV to Parquet parts, choosing the cheapest safe parser."""
        if path.stat().st_size <= _POLARS_STAGE_LIMIT:
            # The Polars reader needs the whole file in memory while parsing
            # (about 3x the file size at peak) but is far faster than the
            # stdlib one, so it is the better trade while that peak is small.
            self.logger.debug(
                "  Staging with the Polars reader", filename=filename
            )
            df = self._read_csv_with_retry(path, filename)
            part = workdir / "part_00000.parquet"
            df.write_parquet(part)
            return [part]

        self.logger.debug(
            "  Staging with the streaming parser", filename=filename
        )
        return self._stage_csv_stream(path, filename, workdir)

    def _stage_csv_stream(self, path: Path, filename: str, workdir: Path) -> list:
        """Stage a large CSV with the cheapest parser that can read it.

        Two implementations produce the same Parquet. The streaming engine is
        two orders of magnitude faster and its buffers are bounded by the row
        group size rather than by the file (1.4 GB on a 4.3 GB feed with
        ``_STAGE_ROW_GROUP``); the stdlib chunk loop holds one byte-budgeted
        chunk. The engine cannot represent every real-world feed -- an
        unescaped quote is a parse error to it, where the stdlib reader
        recovers a row -- so a failure hands the file to the chunk loop instead
        of failing the pair.
        """
        if self._detect_encoding(path) in _UTF8_ENCODINGS:
            parts = self._stage_csv_sink(path, filename, workdir)
            if parts is not None:
                return parts
        return self._stage_csv_chunked(path, filename, workdir)

    def _stage_csv_sink(self, path: Path, filename: str, workdir: Path):
        """Stage through Polars' streaming engine; ``None`` if it refuses.

        ``scan_csv().sink_parquet()`` decodes and writes in one pass and never
        materialises the feed, which is what turns a 1 GB staging job from
        ~90 s into ~2 s. ``maintain_order`` is explicit: alignment dedups by
        first occurrence, so a reordered file would silently change which
        duplicate row is compared.

        ``row_group_size`` is the knob that decides how much the writer holds
        before flushing, and by default it is a row count -- which means a feed
        with multi-KB descriptions holds gigabytes. Measured on a 4.3 GB,
        111-column catalogue feed: 100k rows per group peaked at 3.4 GB, 25k at
        2.0 GB, 5k at 1.4 GB, and the 5k run was also the fastest (3.4 s vs
        3.6 s) for 4% more Parquet. The same buffer is allocated even when the
        file is eventually rejected, so a doomed attempt is expensive too.

        How expensive: on the same 4.3 GB feed a *successful* sink peaks at
        1.36 GB (0.31x the file), while the *rejected* one peaked at 4.8 GB
        (1.1x). The reason is that the rejection does not short-circuit the
        pipeline: the sink records the error, but the source keeps decoding and
        the decoded batches stay resident until the plan is torn down, so the
        attempt ends up materialising roughly the whole file. A 2.15 GB copy of
        the same feed with the bad record moved to 4% still ran 2.12 s and
        peaked at 2.5 GB -- as much as a clean file of that size, not a quarter
        of it. Because teardown timing varies, the same input has measured
        anywhere between 1.5 GB and 5.0 GB, and how much of the arena survives
        the exception varies too (382 MB to 970 MB left behind). The cost is
        therefore ~1.1-1.2x the file size rather than a constant, which is why
        a 10 GB feed with a late defect can cost 10 GB.

        Sampling cannot avoid it: the offending field occupies a few dozen
        bytes, so any bounded head or window probe misses it (an 8 MB window
        covers 0.1% of a 4.6 GB feed, and the defect here sat at 34%).
        Serialising the two sides does not help either -- the attempt is a
        per-file cost, not an additive one (measured 4.78 GB serial vs 4.88 GB
        concurrent).

        What does work is not letting it use this process's heap: from
        ``_SINK_CHILD_MIN_BYTES`` up the attempt runs in a child with a Job
        Object commit cap (``_stage_csv_sink_capped``), so the worst case is
        chosen rather than observed. Below that size the file bounds the damage
        on its own and the inline attempt is the cheaper answer.
        """
        separator = self._resolve_separator(path, "utf-8")
        part = workdir / "part_00000.parquet"
        cap = self._sink_cap_bytes(path.stat().st_size)
        if cap is not None:
            return self._stage_csv_sink_capped(
                path, filename, part, separator, cap
            )
        return self._stage_csv_sink_inline(path, filename, part, separator)

    @staticmethod
    def _sink_cap_bytes(size: int):
        """Commit cap for a capped attempt, or ``None`` to run it inline."""
        if os.name != "nt":
            return None
        if os.environ.get(_SINK_CHILD_DISABLE_ENV):
            return None
        if size < _SINK_CHILD_MIN_BYTES:
            return None
        return max(_SINK_CHILD_CAP_MIN, int(size * _SINK_CHILD_CAP_RATIO))

    def _stage_csv_sink_capped(
        self, path: Path, filename: str, part: Path, separator: str, cap: int
    ):
        """Run the streaming attempt in a child process under a commit cap.

        An exceeded cap normally ends in Polars aborting on a failed
        allocation rather than raising, so the exit status -- not an exception
        -- is the signal. Every failure mode (abort, refused file, child that
        could not start, cap that could not be applied) returns ``None``, which
        is the same answer the inline attempt gives when the engine refuses the
        feed: the caller falls back to the chunked parser.
        """
        cap_mb = cap >> 20
        cmd = [
            sys.executable,
            str(_SINK_CHILD_SCRIPT),
            str(path),
            str(part),
            separator,
            str(cap),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                errors="replace",
                stdin=subprocess.DEVNULL,
                # A GUI build has no console of its own; without this the child
                # would flash one on every large staging job.
                creationflags=(
                    subprocess.CREATE_NO_WINDOW
                    if os.name == "nt"
                    else 0
                ),
            )
        except OSError as e:
            self.logger.debug(
                f"  Could not start the staging child ({e}); using the "
                "in-process attempt",
                filename=filename,
            )
            return None

        if proc.returncode == 0 and part.exists():
            self.logger.debug(
                f"  Staged with the streaming engine (cap {cap_mb} MB)",
                filename=filename,
            )
            return [part]

        if proc.returncode == _SINK_CHILD_EXIT_NO_CAP:
            # The sandbox could not be applied, so the child never attempted
            # anything. Retry inline rather than falling back to a 60 s parse.
            self.logger.debug(
                "  Staging child could not apply its memory cap; using the "
                "in-process attempt",
                filename=filename,
            )
            return self._stage_csv_sink_inline(
                path, filename, part, separator
            )

        detail = (proc.stderr or "").strip().splitlines()
        self.logger.debug(
            f"  Streaming stage stopped at {cap_mb} MB "
            f"(exit {proc.returncode}); using the chunked parser"
            + (f" [{detail[-1][:120]}]" if detail else ""),
            filename=filename,
        )
        part.unlink(missing_ok=True)
        return None

    def _stage_csv_sink_inline(
        self, path: Path, filename: str, part: Path, separator: str
    ):
        """The uncapped attempt, shared by the small-file path and the retry."""
        try:
            pl.scan_csv(str(path), **self._csv_options(separator)).sink_parquet(
                part, maintain_order=True, row_group_size=_STAGE_ROW_GROUP
            )
        except Exception as e:
            # Includes unescaped quotes, ragged rows shorter than the header,
            # and anything else the strict reader rejects but the stdlib one
            # tolerates. The message is kept for the debug log; the caller
            # retries, so this is not an error.
            self.logger.debug(
                f"  Streaming stage refused the file ({type(e).__name__}); "
                "using the chunked parser",
                filename=filename,
            )
            part.unlink(missing_ok=True)
            return None
        self.logger.debug("  Staged with the streaming engine", filename=filename)
        return [part]

    def _stage_csv_chunked(self, path: Path, filename: str, workdir: Path) -> list:
        """Stream-parse a CSV into Parquet parts without holding the file.

        Each chunk is parsed, written, and dropped, so the peak is one chunk
        regardless of how large the input is. This is the fallback for feeds
        the streaming engine rejects, and the only path that can read a
        non-UTF-8 file of this size. Cost scales with rows rather than bytes:
        37 s/GB on narrow feeds, 13-15 s/GB on a 111-column one (55-65 s for
        4.3 GB), where the 64 MB byte budget holds the peak at ~600 MB.
        """
        encoding = self._detect_encoding(path)
        separator = self._resolve_separator(path, encoding)
        parts = []
        with open(path, "r", encoding=encoding, errors="replace", newline="") as f:
            header, frames = _csv_frames(
                f, separator, _STAGE_CHUNK_ROWS, _STAGE_CHUNK_BYTES
            )
            for frame in frames:
                part = workdir / f"part_{len(parts):05d}.parquet"
                frame.write_parquet(part)
                parts.append(part)
        if not parts:
            part = workdir / "part_00000.parquet"
            _empty_frame(header).write_parquet(part)
            parts.append(part)
        return parts

    @staticmethod
    def _header_width(path: Path, encoding: str, separator: str) -> int:
        """Column count of the first line, without parsing the file."""
        try:
            with open(path, "r", encoding=encoding, errors="replace", newline="") as f:
                first = f.readline()
        except OSError:
            return 0
        if not first:
            return 0
        try:
            return len(next(csv.reader([first], delimiter=separator)))
        except (csv.Error, StopIteration):
            return 0

    def _resolve_separator(self, path: Path, encoding: str) -> str:
        """Sniff the delimiter, retrying when it yields a single column.

        A one-column header almost always means the sniffer guessed wrong.
        Checking the header alone costs one line, where re-parsing the whole
        file per candidate would cost a full pass each.
        """
        separator = self._detect_separator(path)
        best, best_width = separator, self._header_width(path, encoding, separator)
        if best_width > 1:
            return separator
        for candidate in _DELIMITER_CANDIDATES:
            if candidate == separator:
                continue
            width = self._header_width(path, encoding, candidate)
            if width > best_width:
                best, best_width = candidate, width
            if best_width >= 3:
                break
        return best

    def _stage_xml(self, path: Path, filename: str, workdir: Path) -> list:
        """Stream an XML feed into Parquet parts.

        Two passes: the first collects the column names, because every part
        must be written with the same schema for them to be read back as one
        table. A document the streaming walk cannot classify, or one that is
        not well-formed, returns ``None`` so the caller falls back to the
        in-memory parser (which also has the ``lxml`` recovery path).
        """
        try:
            columns = self._xml_columns(path)
        except (_XmlFallback, ET.ParseError):
            self.logger.debug(
                "  Streaming XML parse unavailable; using the in-memory parser",
                filename=filename,
            )
            return None
        if not columns:
            # Degenerate document (nothing but empty repeating elements). Let
            # the in-memory parser produce whatever it produces today rather
            # than inventing a new outcome here.
            return None

        parts = []
        buffer = []
        with open(path, "rb") as f:
            for record in _iter_xml_records(f):
                buffer.append(record)
                if len(buffer) >= _XML_STAGE_CHUNK_ROWS:
                    parts.append(self._write_xml_part(buffer, columns, workdir, len(parts)))
                    buffer = []
        if buffer:
            parts.append(self._write_xml_part(buffer, columns, workdir, len(parts)))
        if not parts:
            return None

        self.logger.debug(
            f"  Streamed XML: {len(parts)} part(s), {len(columns)} cols",
            filename=filename,
        )
        return parts

    def _xml_columns(self, path: Path) -> list:
        """Column names in first-seen order, matching ``from_dicts``."""
        columns, seen = [], set()
        with open(path, "rb") as f:
            for keys in _iter_xml_records(f, keys_only=True):
                for key in keys:
                    if key not in seen:
                        seen.add(key)
                        columns.append(key)
        return columns

    @staticmethod
    def _write_xml_part(records, columns, workdir: Path, index: int) -> Path:
        """One Parquet part, every column String, missing keys as ""."""
        data = {name: [r.get(name, "") for r in records] for name in columns}
        frame = pl.DataFrame(data, schema={name: pl.String for name in columns})
        part = workdir / f"part_{index:05d}.parquet"
        frame.write_parquet(part)
        return part

    # ------------------------------------------------------------------
    # Column discovery
    # ------------------------------------------------------------------

    def read_columns(self, file_path) -> list:
        """Return the column names of a file without reading its rows.

        CSV and Excel only touch the header row, so this stays fast even for
        very large inputs. XML / ZIP require a structural parse because their
        column names cannot be inferred from a prefix.

        Excel note: Polars has no header-only mode (``n_rows`` is not a
        ``read_excel`` parameter), so modern workbooks are opened with
        openpyxl in read-only mode, which streams instead of loading the
        sheet. Legacy ``.xls`` (OLE2) is not supported by openpyxl and falls
        back to a full read.
        """
        path = Path(file_path)
        suffix = path.suffix.lower()
        if suffix == ".csv":
            separator = self._detect_separator(path)
            return list(self._read_csv_path(path, separator, n_rows=0).columns)
        if suffix in {".xlsx", ".xlsm"}:
            header = self._xlsx_header(path)
            if header:
                return header
        if suffix in {".xlsx", ".xls", ".xlsm"}:
            return list(self._read_excel_path(path).columns)
        return list(self._read_file(path, filename=path.name).columns)

    @staticmethod
    def _xlsx_header(path: Path) -> list:
        """Read just the first row of an xlsx workbook. Empty list on failure."""
        try:
            from openpyxl import load_workbook
        except ImportError:
            return []
        try:
            workbook = load_workbook(path, read_only=True, data_only=True)
        except Exception:
            return []
        try:
            sheet = workbook.worksheets[0]
            for row in sheet.iter_rows(min_row=1, max_row=1, values_only=True):
                return [
                    str(cell) if cell is not None else f"column_{idx + 1}"
                    for idx, cell in enumerate(row)
                ]
            return []
        finally:
            workbook.close()

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------

    def _read_file(self, file_path: Path, filename: str) -> pl.DataFrame:
        suffix = file_path.suffix.lower()
        if suffix == ".xml":
            return self._read_xml_file(file_path, filename)
        if suffix == ".zip":
            return self._read_zip_file(file_path, filename)
        if suffix == ".csv":
            df = self._read_csv_with_retry(file_path, filename)
        elif suffix in {".xlsx", ".xls", ".xlsm"}:
            df = self._read_excel_path(file_path)
        else:
            raise ValueError(f"Unsupported format: {suffix}")

        self.logger.debug(
            f"  Read OK: rows={df.height:,}, cols={df.width}",
            filename=filename,
        )
        return df
