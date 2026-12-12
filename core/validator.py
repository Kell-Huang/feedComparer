"""Batch validator: align DataFrames by normalized SKU and diff common columns.

File reading is delegated to ``FileReader``; diff logic lives in
``ColumnMatchStats``. This class only orchestrates the pipeline:
discover pairs -> read -> normalize SKU -> align -> diff -> aggregate.

Cancellation: ``validate_all_parallel`` accepts an optional ``cancel_event``
(``threading.Event``). When set, the coordinator loop stops collecting new
results from in-flight futures. Currently running pair validations complete
for consistency, but no new pairs are started.

Memory: a pair is never compared as two whole frames. The files are opened as
column sources (``core.columns``), the key column alone drives alignment, and
each column is compared on 8 bytes per row -- a hash of its text, not the text
-- so the working set is one column's digest rather than a feed. Values are
read back only for cells whose digests differ. Large CSV and XML inputs are
staged to Parquet first (see ``FileReader.open_source``), which is what keeps
the peak of a multi-GiB pair from scaling with its size. ``low_memory=None``
picks the path from the file size; ``True``/``False`` force it.

Concurrency follows the same budget: the pool size is capped by the read cost
class of the most expensive file in the batch (``_plan_workers``), because
running four staged pairs at once multiplies the peak by four while the work
itself is CPU- and disk-bound. Small feeds keep the configured count.

There is no explicit ``gc.collect()`` in the hot loop — reference counting
already frees each column's digest and each value chunk, and forcing a full
generational collection per file serialises the worker pool and dominated
runtime on large batches.
"""

import hashlib
import re
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional

import polars as pl

from .logger import DebugLogger
from .normalizer import SKUNormalizer
from .progress import PHASE_VALIDATE, ProgressUpdate
from .reader import (
    SUPPORTED_EXTENSIONS,
    TIER_IN_MEMORY,
    TIER_STAGED,
    TIER_STREAMED,
    FileReader,
    read_tier,
)
from .sku_detector import SKUColumnDetector
from .stats import ColumnMatchStats, truncate2
from .tempdirs import discard, make_dir

_TIER_WORKER_CAP = {TIER_STAGED: 2, TIER_STREAMED: 1}


class FastBatchValidator:
    def __init__(
        self,
        folder1,
        folder2,
        sku_column,
        compare_columns,
        file_pattern=None,
        max_workers=4,
        normalize_sku=True,
        case_sensitive=True,
        debug=True,
        auto_detect_sku=True,
        priority_list=None,
        exclude_keywords=None,
        temp_diff_dir=None,
        export_diff=True,
        low_memory=None,
    ):
        self.folder1 = Path(folder1)
        self.folder2 = Path(folder2)
        self.user_sku_column = sku_column
        self.compare_columns = compare_columns
        self.file_pattern = file_pattern
        self.max_workers = max(1, int(max_workers))
        self.normalize_sku = normalize_sku
        self.case_sensitive = case_sensitive
        self.debug = debug
        self.auto_detect_sku = auto_detect_sku
        self.exclude_keywords = exclude_keywords or []
        # The per-cell diff file is optional: on a feed where most cells differ
        # it can reach millions of rows, and not everyone needs it.
        self.export_diff = bool(export_diff)
        # ``None`` decides per file from its size; True/False force the staged
        # or the in-memory path (tests use it to exercise both on one fixture).
        self.low_memory = low_memory
        # Deferred: only create / adopt a temp dir after folders are validated,
        # otherwise a failed constructor leaks an empty mkdtemp().
        self.temp_diff_dir = temp_diff_dir
        self.lock = threading.Lock()
        self.logger = DebugLogger()
        self.logger.enabled = debug
        self.normalizer = SKUNormalizer()
        self.file_reader = FileReader(self.logger)
        self.sku_detector = SKUColumnDetector(
            user_specified=sku_column if sku_column else None,
            priority_list=priority_list,
        )
        self.logger.info("=" * 70, filename="SYSTEM")
        self.logger.info("VALIDATOR INITIALIZED", filename="SYSTEM")
        self.logger.info(f"Baseline folder : {self.folder1}", filename="SYSTEM")
        self.logger.info(f"Comparison folder: {self.folder2}", filename="SYSTEM")
        self.logger.info(
            f"SKU column (user): '{sku_column if sku_column else 'AUTO-DETECT'}'",
            filename="SYSTEM",
        )
        if priority_list:
            self.logger.info(f"Priority list: {priority_list}", filename="SYSTEM")
        self.logger.info(
            f"Auto-detect SKU : {'ON' if auto_detect_sku else 'OFF'}", filename="SYSTEM"
        )
        self.logger.info(
            f"Compare columns : {compare_columns if compare_columns else 'ALL common'}",
            filename="SYSTEM",
        )
        if self.exclude_keywords:
            self.logger.info(
                f"Exclude keywords: {self.exclude_keywords}", filename="SYSTEM"
            )
        self.logger.info(
            f"Normalization   : {'ON' if normalize_sku else 'OFF'}", filename="SYSTEM"
        )
        self.logger.info(
            f"Case sensitive  : {'YES' if case_sensitive else 'NO'}", filename="SYSTEM"
        )
        self.logger.info(
            "Supported formats: CSV, Excel (.xlsx/.xls), XML, ZIP (containing CSV/Excel/XML)",
            filename="SYSTEM",
        )
        if not self.folder1.exists():
            raise FileNotFoundError(f"Folder not found: {self.folder1}")
        if not self.folder2.exists():
            raise FileNotFoundError(f"Folder not found: {self.folder2}")
        if self.temp_diff_dir is None:
            self.temp_diff_dir = make_dir("feed_validator_diffs_")
        else:
            self.temp_diff_dir = Path(self.temp_diff_dir)
            self.temp_diff_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.matching_files = self._find_files()
        except Exception:
            # The directory was created above, so a constructor that fails
            # after this point would leave it behind with nobody to remove it:
            # the caller never gets an object to call ``cleanup()`` on.
            discard(self.temp_diff_dir)
            raise
        self.logger.info(
            f"Matching file pairs: {len(self.matching_files)}", filename="SYSTEM"
        )
        for f in self.matching_files:
            self.logger.debug(f"  {f}", filename="SYSTEM")

    def _find_files(self):
        if self.file_pattern:
            f1 = {f.name for f in self.folder1.glob(self.file_pattern) if f.is_file()}
            f2 = {f.name for f in self.folder2.glob(self.file_pattern) if f.is_file()}
        else:
            f1 = {
                f.name
                for f in self.folder1.iterdir()
                if f.is_file() and f.suffix.lower() in SUPPORTED_EXTENSIONS
            }
            f2 = {
                f.name
                for f in self.folder2.iterdir()
                if f.is_file() and f.suffix.lower() in SUPPORTED_EXTENSIONS
            }
        only_f1 = f1 - f2
        only_f2 = f2 - f1
        if only_f1:
            self.logger.warn(
                f"Files only in baseline ({len(only_f1)})", filename="SYSTEM"
            )
            for f in sorted(only_f1)[:5]:
                self.logger.warn(f"  - {f}", filename="SYSTEM")
        if only_f2:
            self.logger.warn(
                f"Files only in comparison ({len(only_f2)})", filename="SYSTEM"
            )
            for f in sorted(only_f2)[:5]:
                self.logger.warn(f"  - {f}", filename="SYSTEM")
        return sorted(f1 & f2)

    # ------------------------------------------------------------------
    # SKU handling
    # ------------------------------------------------------------------

    def _normalized_column(self, df: pl.DataFrame, column: str) -> pl.Series:
        """Build the join key for ``column`` using the configured rules.

        The same rule must produce both the comparison key and the join key.
        The previous implementation derived the *sets* from a lightly-cleaned
        string while deriving ``_sku_norm`` from the fully normalized one, so
        with normalization disabled the inner join silently dropped every row.
        """
        if self.normalize_sku:
            series = self.normalizer.normalize_series(df[column])
        else:
            series = (
                df[column].cast(pl.String, strict=False).fill_null("").str.strip_chars()
            )
        if not self.case_sensitive:
            series = series.str.to_lowercase()
        return series

    @staticmethod
    def _positions(key: pl.DataFrame) -> pl.DataFrame:
        """``[_sku_norm, __row]``: first occurrence of every non-blank SKU.

        This is the one table the whole alignment stage is derived from. An
        inner join of the two tables counts the shared SKUs, an anti join
        finds the single-sided ones, and the row index gathers both the
        compared data and the raw spelling of a missing SKU.

        It replaces two Python sets (one per side) plus their intersection
        and two differences. On a five-million-row feed each of those sets
        held a Python string object per SKU -- several hundred megabytes --
        to answer four integers and a list of names that a join answers
        without leaving Polars.
        """
        return (
            key.select("_sku_norm")
            .with_row_index("__row")
            .filter(pl.col("_sku_norm") != "")
            .unique(subset=["_sku_norm"], keep="first")
        )

    def _align(self, key1, key2, sku_col1, sku_col2, filename):
        """Everything one pair needs from its two key columns, in one pass.

        Returns a dict with the aligned row positions (``rows1`` / ``rows2``),
        the five summary counts, and the raw spellings of the single-sided
        SKUs. Positions rather than gathered frames: the diff engine gathers
        one column at a time straight from the source, so no aligned copy of
        the feed is ever built.

        Both sides are gathered by the *same* sorted key frame, so positional
        alignment is guaranteed by construction rather than by two independent
        sorts happening to agree. Blank SKUs are excluded: they would
        otherwise inner-join to each other and be compared as one shared
        product row.
        """
        pos1 = self._positions(key1)
        pos2 = self._positions(key2)

        dup1 = key1.height - pos1.height
        dup2 = key2.height - pos2.height
        if dup1 > 0 or dup2 > 0:
            self.logger.debug(
                f"  Duplicate SKUs: F1={dup1}, F2={dup2}. Keeping first.",
                filename=filename,
            )

        # One join, then one sort. Both sides' positions come out of it
        # already lined up, so the two extra left joins that used to re-attach
        # each side's row index are gone -- and so is the chance of the two
        # joins disagreeing about order.
        common = pos1.join(pos2, on="_sku_norm", how="inner", suffix="_2").sort(
            "_sku_norm"
        )
        rows1 = common["__row"]
        rows2 = common["__row_2"]
        common = common.select("_sku_norm")

        # Anti joins answer "on one side only" directly; materialising the
        # names here is also the last moment the key frames are guaranteed to
        # be in first-occurrence order for the gather.
        only1 = pos1.join(pos2.select("_sku_norm"), on="_sku_norm", how="anti")
        only2 = pos2.join(pos1.select("_sku_norm"), on="_sku_norm", how="anti")

        self.logger.debug(
            f"  Aligned: {common.height} common rows",
            filename=filename,
        )
        return {
            "rows1": rows1,
            "rows2": rows2,
            "unique1": pos1.height,
            "unique2": pos2.height,
            "common": common.height,
            "only1": only1.height,
            "only2": only2.height,
            # A SKU present only in file 2 is "missing from file 1", listed
            # with the spelling file 2 uses -- the one a user can search for.
            "missing_in_file1": sorted(key2[sku_col2].gather(only2["__row"]).to_list()),
            "missing_in_file2": sorted(key1[sku_col1].gather(only1["__row"]).to_list()),
        }

    # ------------------------------------------------------------------
    # Per-pair validation
    # ------------------------------------------------------------------

    def _resolve_sku_columns(self, columns1, columns2, filename):
        """Return (sku_col1, sku_col2) or a skip/error result dict.

        Takes the two headers rather than the frames: the decision only ever
        looked at column names, and the caller no longer materialises a frame
        to get them.
        """
        if self.auto_detect_sku:
            self.logger.detect("Auto-detecting SKU column...", filename=filename)
            if self.user_sku_column:
                if (
                    self.user_sku_column in columns1
                    and self.user_sku_column in columns2
                ):
                    self.logger.detect(
                        f"Using user-specified: '{self.user_sku_column}'",
                        filename=filename,
                    )
                    return self.user_sku_column, self.user_sku_column, None
            sku_col1, sku_col2, confidence = self.sku_detector.detect_common_sku(
                columns1,
                columns2,
                filename,
            )
            if sku_col1 is None:
                self.logger.skip(
                    "SKIPPED: No SKU column detected", filename=filename
                )
                return (
                    None,
                    None,
                    {
                        "status": "skipped",
                        "file": filename,
                        "reason": "No SKU column detected",
                    },
                )
            if confidence < 0.7:
                self.logger.warn(
                    f"Low confidence ({confidence:.2f})", filename=filename
                )
            return sku_col1, sku_col2, None

        if not self.user_sku_column:
            return (
                None,
                None,
                {
                    "status": "error",
                    "file": filename,
                    "error": "No SKU column specified",
                },
            )
        if (
            self.user_sku_column not in columns1
            or self.user_sku_column not in columns2
        ):
            return (
                None,
                None,
                {
                    "status": "skipped",
                    "file": filename,
                    "reason": f"SKU column '{self.user_sku_column}' not found",
                },
            )
        return self.user_sku_column, self.user_sku_column, None

    def _select_compare_columns(
        self, columns1, columns2, sku_col1, sku_col2, filename
    ):
        if self.compare_columns:
            valid_cols = [
                c for c in self.compare_columns if c in columns1 and c in columns2
            ]
            missing = [c for c in self.compare_columns if c not in valid_cols]
            if missing:
                self.logger.warn(
                    f"Requested columns not present in both files: {missing}",
                    filename=filename,
                )
        else:
            common_cols = (set(columns1) & set(columns2)) - {
                sku_col1,
                sku_col2,
                "_sku_norm",
            }
            valid_cols = sorted(common_cols)

        if self.exclude_keywords:
            excluded_cols = [
                c
                for c in valid_cols
                if any(kw.lower() in c.lower() for kw in self.exclude_keywords)
            ]
            if excluded_cols:
                valid_cols = [c for c in valid_cols if c not in excluded_cols]
                self.logger.debug(
                    f"  Excluded columns: {excluded_cols}", filename=filename
                )

        return valid_cols

    def _missing_columns(self, columns1, columns2, sku_col1, sku_col2):
        """Columns present on one side only, as a structure-difference report.

        Returns ``{"only_in_file1": [...], "only_in_file2": [...]}`` with both
        lists sorted for reproducible output.

        Excluded from the report:
          - The SKU columns themselves. When the two sides name their SKU
            column differently (``sku`` vs ``id``) the unmatched name must not
            be reported as a structural difference — it is the join key, not a
            compared column.
          - The internal ``_sku_norm`` key.
          - Columns matching ``exclude_keywords``. An excluded column is one
            the user has declared irrelevant, so its absence on one side is
            not a difference worth surfacing.

        Matching is case-sensitive, consistent with ``_select_compare_columns``
        and the diff engine's column matching.
        """
        sku_skip = {sku_col1, sku_col2, "_sku_norm"}

        def _candidate(names):
            return {
                c
                for c in names
                if c not in sku_skip
                and not any(kw.lower() in c.lower() for kw in self.exclude_keywords)
            }

        set1 = _candidate(columns1)
        set2 = _candidate(columns2)
        return {
            "only_in_file1": sorted(set1 - set2),
            "only_in_file2": sorted(set2 - set1),
        }

    def _diff_path(self, filename: str) -> Path:
        safe_name = re.sub(r"[^\w\-]", "_", filename)[:60]
        digest = hashlib.sha1(filename.encode("utf-8")).hexdigest()[:8]
        return self.temp_diff_dir / f"diff_{safe_name}_{digest}.csv"

    def _sku_frame(self, source, column: str) -> pl.DataFrame:
        """``[raw SKU, _sku_norm]`` for one side — all alignment needs.

        Reading only the key column is what keeps the alignment step cheap on
        a staged pair: one column off disk, not a feed.
        """
        frame = source.read([column]).with_columns(
            pl.col(column).cast(pl.String, strict=False).alias(column)
        )
        return frame.with_columns(
            self._normalized_column(frame, column).alias("_sku_norm")
        )

    def _validate_single_pair(self, filename):
        file1_path = self.folder1 / filename
        file2_path = self.folder2 / filename
        self.logger.info("=" * 70, filename=filename)
        self.logger.info("START PROCESSING", filename=filename)
        self.logger.info(
            f"  Baseline : {file1_path.name} ({file1_path.suffix.upper()})",
            filename=filename,
        )
        self.logger.info(
            f"  Comparison: {file2_path.name} ({file2_path.suffix.upper()})",
            filename=filename,
        )
        source1 = source2 = None
        try:
            source1 = self.file_reader.open_source(
                file1_path, filename, self.low_memory
            )
            source2 = self.file_reader.open_source(
                file2_path, filename, self.low_memory
            )
            rows_file1, rows_file2 = source1.height, source2.height
            self.logger.info(
                f"  File 1: {rows_file1:,} rows, {len(source1.columns)} cols",
                filename=filename,
            )
            self.logger.info(
                f"  File 2: {rows_file2:,} rows, {len(source2.columns)} cols",
                filename=filename,
            )

            sku_col1, sku_col2, abort = self._resolve_sku_columns(
                source1.columns, source2.columns, filename
            )
            if abort is not None:
                return abort
            self.logger.match(f"SKU column File1: '{sku_col1}'", filename=filename)
            self.logger.match(f"SKU column File2: '{sku_col2}'", filename=filename)

            # The key column is the only data alignment needs, so it is read on
            # its own. On a staged pair that is one column off disk instead of
            # a whole feed.
            key1 = self._sku_frame(source1, sku_col1)
            key2 = self._sku_frame(source2, sku_col2)

            valid_cols = self._select_compare_columns(
                source1.columns,
                source2.columns,
                sku_col1,
                sku_col2,
                filename,
            )
            if not valid_cols:
                self.logger.warn(
                    "No comparable columns; every column was excluded or absent",
                    filename=filename,
                )

            missing_columns = self._missing_columns(
                source1.columns, source2.columns, sku_col1, sku_col2
            )

            # Row positions, not gathered frames: the diff reads one column's
            # digest at a time, so these indices plus a digest are the only
            # copies of the compared data in flight. This one call also
            # produces the SKU counts and the raw names of the single-sided
            # SKUs, so the key frames are the only input alignment ever needs.
            aligned = self._align(key1, key2, sku_col1, sku_col2, filename)
            rows1, rows2 = aligned["rows1"], aligned["rows2"]

            if not aligned["common"]:
                self.logger.warn(
                    "No common SKUs between the two files",
                    filename=filename,
                )

            # Gathered once for the whole pair: the export needs the SKU of
            # every mismatching row, and that column does not change per
            # column of data.
            sku_aligned = key1["_sku_norm"].gather(rows1)
            del key1, key2

            diff_csv = self._diff_path(filename) if self.export_diff else None
            writer = (
                ColumnMatchStats.DiffWriter(diff_csv) if diff_csv else None
            )
            try:
                # One call, no column grouping: the engine digests a column at
                # a time and reads values only for the rows that need them, so
                # the in-flight set is bounded by a chunk rather than by a
                # group -- and the group that used to hold a 840 MB Description
                # column on both sides is gone.
                column_stats = ColumnMatchStats.diff_sources(
                    source1,
                    source2,
                    valid_cols,
                    writer=writer,
                    rows1=rows1,
                    rows2=rows2,
                    sku=sku_aligned,
                )
            finally:
                if writer is not None:
                    writer.close()

            total_diffs = sum(s["mismatches"] for s in column_stats.values())
            avg_match_rate = (
                sum(s["match_rate"] for s in column_stats.values()) / len(column_stats)
                if column_stats
                else 0
            )
            valid_rates = [
                s["valid_match_rate"]
                for s in column_stats.values()
                if s.get("valid_match_rate") is not None
            ]
            avg_valid_match_rate = (
                sum(valid_rates) / len(valid_rates) if valid_rates else None
            )

            return {
                "status": "success",
                "file": filename,
                "sku_col1": sku_col1,
                "sku_col2": sku_col2,
                "summary": {
                    "rows_file1": rows_file1,
                    "rows_file2": rows_file2,
                    "unique_skus_file1": aligned["unique1"],
                    "unique_skus_file2": aligned["unique2"],
                    "common_skus": aligned["common"],
                    "only_in_file1": aligned["only1"],
                    "only_in_file2": aligned["only2"],
                    "total_differences": total_diffs,
                    "avg_match_rate": truncate2(avg_match_rate),
                    "avg_valid_match_rate": (
                        truncate2(avg_valid_match_rate)
                        if avg_valid_match_rate is not None
                        else None
                    ),
                    "columns_compared": len(valid_cols),
                },
                "column_stats": column_stats,
                "diff_csv_path": str(diff_csv) if diff_csv else "",
                "missing_in_file1": aligned["missing_in_file1"],
                "missing_in_file2": aligned["missing_in_file2"],
                "missing_columns": missing_columns,
            }
        except Exception as e:
            self.logger.error(f"ERROR: {str(e)}", filename=filename)
            self.logger.debug(
                f"  Traceback: {traceback.format_exc()}", filename=filename
            )
            return {"status": "error", "file": filename, "error": str(e)}
        finally:
            # A staged source deletes its Parquet parts here, so a failed pair
            # cannot leave a copy of the feed behind on disk.
            for source in (source1, source2):
                if source is not None:
                    source.close()

    # ------------------------------------------------------------------
    # Orchestration
    # ------------------------------------------------------------------

    def _plan_workers(self):
        """Worker count for this batch, and the reason it was capped.

        The configured count says how much I/O the machine can usefully
        overlap; it is not a statement about how much memory one pair needs.
        On a batch of large inputs memory is the binding constraint, so the
        ceiling is taken from the read cost class of the most expensive file
        in the batch (see ``core.reader.read_tier``). The plan never raises
        the configured count -- only lowers it.

        Returns ``(workers, None)`` when the setting stands, otherwise
        ``(capped, explanation)`` for the log.
        """
        tier = TIER_IN_MEMORY
        largest = 0
        for name in self.matching_files:
            for folder in (self.folder1, self.folder2):
                path = folder / name
                try:
                    largest = max(largest, path.stat().st_size)
                except OSError:
                    continue
                tier = max(tier, read_tier(path))

        cap = _TIER_WORKER_CAP.get(tier)
        if cap is None or cap >= self.max_workers:
            return self.max_workers, None
        shape = "streaming" if tier == TIER_STREAMED else "staging"
        return cap, (
            f"largest input is {largest / (1024 * 1024):.0f} MB, which takes "
            f"the {shape} path"
        )

    def validate_all_parallel(
        self,
        progress_callback=None,
        cancel_event: Optional[threading.Event] = None,
        progress_base: float = 0.0,
        progress_span: float = 1.0,
    ):
        """Run all matching pairs in a bounded thread pool.

        The pool size is ``_plan_workers()``, not ``max_workers``: a batch
        containing large inputs runs fewer pairs at a time than configured.

        If ``cancel_event`` is set while results are still streaming in, the
        coordinator stops submitting new pairs and returns what has been
        collected. Already-running pair validations finish for consistency.

        ``progress_base`` / ``progress_span`` place this phase inside the
        overall 0..1 progress bar. A download-and-compare run reserves the
        first 60% for downloading and reports base=0.6, span=0.4 here; file
        mode has no download phase and uses the whole bar.
        """

        def _is_cancelled() -> bool:
            return cancel_event is not None and cancel_event.is_set()

        total = len(self.matching_files)
        completed = 0
        workers, cap_reason = self._plan_workers()
        self.logger.info(
            f"STARTING VALIDATION: {total} files, {workers} workers",
            filename="SYSTEM",
        )
        if cap_reason:
            self.logger.info(
                f"  Workers limited to {workers} (configured {self.max_workers}): "
                f"{cap_reason}",
                filename="SYSTEM",
            )
        all_results = {
            "files": {},
            "errors": [],
            "skipped": [],
            "overall": {
                "total_pairs": total,
                "success": 0,
                "failed": 0,
                "skipped": 0,
                "total_skus": 0,
                "total_diffs": 0,
                "total_missing": 0,
                "avg_match_rate": 0,
                "avg_valid_match_rate": None,
            },
            "overall_column_stats": {},
            "debug_logs": [],
            "sku_detection_log": [],
            "temp_diff_dir": str(self.temp_diff_dir),
        }
        all_column_stats = []
        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_file = {
                executor.submit(self._validate_single_pair, f): f
                for f in self.matching_files
            }
            for future in as_completed(future_to_file):
                if _is_cancelled():
                    for f in future_to_file:
                        f.cancel()
                    break

                filename = future_to_file[future]
                completed += 1
                try:
                    result = future.result()
                except Exception as e:
                    result = {"status": "error", "file": filename, "error": str(e)}

                all_results["files"][filename] = result
                if result["status"] == "success":
                    all_results["overall"]["success"] += 1
                    s = result["summary"]
                    all_results["overall"]["total_skus"] += s["common_skus"]
                    all_results["overall"]["total_diffs"] += s["total_differences"]
                    all_results["overall"]["total_missing"] += (
                        s["only_in_file1"] + s["only_in_file2"]
                    )
                    all_column_stats.append(result["column_stats"])
                elif result["status"] == "skipped":
                    all_results["overall"]["skipped"] += 1
                    all_results["skipped"].append(
                        {"file": filename, "reason": result.get("reason", "Unknown")}
                    )
                else:
                    all_results["overall"]["failed"] += 1
                    all_results["errors"].append(
                        {"file": filename, "error": result.get("error", "Unknown")}
                    )

                if progress_callback:
                    progress_callback(
                        ProgressUpdate(
                            phase=PHASE_VALIDATE,
                            index=completed,
                            total=total,
                            label=filename,
                            fraction=(completed / total) if total else 0.0,
                            base=progress_base,
                            span=progress_span,
                        )
                    )

        if all_column_stats:
            all_results["overall_column_stats"] = ColumnMatchStats.calculate_overall(
                all_column_stats
            )
            rates = [
                s["match_rate"] for s in all_results["overall_column_stats"].values()
            ]
            all_results["overall"]["avg_match_rate"] = (
                truncate2(sum(rates) / len(rates)) if rates else 0
            )
            valid_rates = [
                s["valid_match_rate"]
                for s in all_results["overall_column_stats"].values()
                if s.get("valid_match_rate") is not None
            ]
            all_results["overall"]["avg_valid_match_rate"] = (
                truncate2(sum(valid_rates) / len(valid_rates))
                if valid_rates
                else None
            )
        all_results["debug_logs"] = self.logger.get_logs()
        all_results["log_summary"] = self.logger.get_summary()
        all_results["sku_detection_log"] = self.sku_detector.get_log()
        return all_results

    def cleanup(self):
        """Remove the temp diff directory. Safe to call multiple times.

        ``discard`` rather than ``rmtree``: the diff CSVs are open on the
        force-exit path (the worker is still writing one when the window
        closes), and a plain removal there fails silently and leaves the
        directory behind. See ``core.tempdirs``.
        """
        if self.temp_diff_dir:
            discard(self.temp_diff_dir)
