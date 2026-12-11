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
columns are compared in groups sized to a byte budget, so the working set is
one group rather than a feed. Large CSV and XML inputs are staged to Parquet
first (see ``FileReader.open_source``), which is what keeps the peak of a
multi-GiB pair from scaling with its size. ``low_memory=None`` picks the path
from the file size; ``True``/``False`` force it.

There is no explicit ``gc.collect()`` in the hot loop — reference counting
already frees each group, and forcing a full generational collection per file
serialises the worker pool and dominated runtime on large batches.
"""

import hashlib
import re
import shutil
import tempfile
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional

import polars as pl

from .logger import DebugLogger
from .normalizer import SKUNormalizer
from .progress import PHASE_VALIDATE, ProgressUpdate
from .reader import SUPPORTED_EXTENSIONS, FileReader
from .sku_detector import SKUColumnDetector
from .stats import ColumnMatchStats, truncate2

# Column groups are sized from a byte budget rather than a column count: the
# same 16 columns are nothing on a 10k-row feed and half a gigabyte on a
# 10M-row one. 24 bytes per cell approximates a Polars string view plus the
# average short feed value. There is no upper column cap on purpose — a feed
# that fits the budget stays a single group, which is exactly the old shape.
_GROUP_TARGET_BYTES = 96 * 1024 * 1024
_BYTES_PER_CELL = 24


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
            self.temp_diff_dir = Path(tempfile.mkdtemp(prefix="feed_validator_diffs_"))
        else:
            self.temp_diff_dir = Path(self.temp_diff_dir)
            self.temp_diff_dir.mkdir(parents=True, exist_ok=True)
        self.matching_files = self._find_files()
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
    def _norm_set(df: pl.DataFrame) -> set:
        """The distinct normalized SKUs, blanks excluded.

        This used to build a normalized -> raw dict for every row just to take
        its keys; on a 150k-row feed that dict held two strings per SKU. Only
        the set is needed here, and the raw names are looked up later for the
        handful of SKUs that are actually missing.
        """
        return set(df["_sku_norm"].filter(df["_sku_norm"] != "").unique().to_list())

    @staticmethod
    def _raw_names(df: pl.DataFrame, raw_col: str, keys) -> list:
        """Original SKU spellings for ``keys``, sorted, with a fallback."""
        if not keys:
            return []
        wanted = list(keys)
        pairs = (
            df.select([raw_col, "_sku_norm"])
            .filter(pl.col("_sku_norm").is_in(wanted))
            .unique(subset=["_sku_norm"], keep="first")
        )
        mapping = dict(zip(pairs["_sku_norm"].to_list(), pairs[raw_col].to_list()))
        return sorted(mapping.get(key, key) for key in wanted)

    def _shared_rows(self, df1, df2, filename):
        """Row positions that align two frames on the shared normalized SKU set.

        Returns ``(rows1, rows2)``: for every common SKU, in sorted key order,
        the position of its first occurrence in each frame. Gathering those
        positions produces the row-aligned pair the diff engine reads, so both
        sides are ordered by the *same* key frame and positional alignment is
        guaranteed by construction rather than by two independent sorts
        agreeing.

        Positions are returned rather than gathered frames: the diff engine
        gathers one column at a time straight from the source, so no aligned
        copy of the feed is ever built. Returning the frames would put a second
        full copy of the data in memory for the whole comparison.

        Blank SKUs are excluded from the key frame. They would otherwise
        inner-join to each other and be compared as if they were one shared
        product row.

        The inputs are the two key frames from ``_sku_frame``: ``_sku_norm``
        plus the raw SKU column, nothing else. Every compared column stays out
        of this step, so alignment costs one column per side no matter how
        wide the feed is.
        """
        dup1 = df1.height - df1["_sku_norm"].n_unique()
        dup2 = df2.height - df2["_sku_norm"].n_unique()
        if dup1 > 0 or dup2 > 0:
            self.logger.debug(
                f"  Duplicate SKUs: F1={dup1}, F2={dup2}. Keeping first.",
                filename=filename,
            )

        # First occurrence of every SKU, kept as a row index rather than as a
        # copy of the row. ``df.unique()`` on the whole frame materialised a
        # deduplicated copy of every compared column on both sides -- data
        # that was copied only to be discarded again once the join had picked
        # the rows out. Building the position table from the key column alone
        # keeps that intermediate to two columns instead of all of them.
        pos1 = (
            df1.select("_sku_norm")
            .with_row_index("__row")
            .unique(subset=["_sku_norm"], keep="first")
        )
        pos2 = (
            df2.select("_sku_norm")
            .with_row_index("__row")
            .unique(subset=["_sku_norm"], keep="first")
        )

        keys = (
            pos1.select("_sku_norm")
            .join(pos2.select("_sku_norm"), on="_sku_norm", how="inner")
            .filter(pl.col("_sku_norm") != "")
            .sort("_sku_norm")
        )

        rows1 = keys.join(pos1, on="_sku_norm", how="left", maintain_order="left")[
            "__row"
        ]
        rows2 = keys.join(pos2, on="_sku_norm", how="left", maintain_order="left")[
            "__row"
        ]

        self.logger.debug(
            f"  Aligned: {keys.height} common rows",
            filename=filename,
        )
        return rows1, rows2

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

    @staticmethod
    def _column_groups(columns, row_count: int):
        """Split the compared columns into memory-bounded groups.

        The budget is in bytes, not columns: the same 16 columns are nothing
        on a 10k-row feed and half a gigabyte on a 10M-row one. A feed that
        fits in one group still takes exactly the old single-pass path.
        """
        if not columns:
            return []
        per_column = max(row_count, 1) * _BYTES_PER_CELL
        size = max(1, _GROUP_TARGET_BYTES // per_column)
        return [columns[i : i + size] for i in range(0, len(columns), size)]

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

            norm_set1 = self._norm_set(key1)
            norm_set2 = self._norm_set(key2)

            common_norm = norm_set1 & norm_set2
            only_1 = norm_set1 - norm_set2
            only_2 = norm_set2 - norm_set1

            if not common_norm:
                self.logger.warn(
                    "No common SKUs between the two files",
                    filename=filename,
                )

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

            # Look the raw spellings up while the key frames are still around,
            # and only for the SKUs that are actually missing.
            missing_in_file1 = self._raw_names(key2, sku_col2, only_2)
            missing_in_file2 = self._raw_names(key1, sku_col1, only_1)

            # Row positions, not gathered frames: the diff materialises one
            # column at a time, so a group read plus these indices is the only
            # copy of the compared data in flight.
            rows1, rows2 = self._shared_rows(key1, key2, filename)
            # Gathered once for the whole pair: the export needs the SKU of
            # every mismatching row, and that column does not change per group.
            sku_aligned = key1["_sku_norm"].gather(rows1)
            del key1, key2

            diff_csv = self._diff_path(filename) if self.export_diff else None
            writer = (
                ColumnMatchStats.DiffWriter(diff_csv) if diff_csv else None
            )
            column_stats = {}
            try:
                for group in self._column_groups(valid_cols, rows1.len()):
                    group1 = source1.read(group)
                    group2 = source2.read(group)
                    column_stats.update(
                        ColumnMatchStats.calculate(
                            group1,
                            group2,
                            group,
                            writer=writer,
                            rows1=rows1,
                            rows2=rows2,
                            sku=sku_aligned,
                        )
                    )
                    del group1, group2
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
                    "unique_skus_file1": len(norm_set1),
                    "unique_skus_file2": len(norm_set2),
                    "common_skus": len(common_norm),
                    "only_in_file1": len(only_1),
                    "only_in_file2": len(only_2),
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
                "missing_in_file1": missing_in_file1,
                "missing_in_file2": missing_in_file2,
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

    def validate_all_parallel(
        self,
        progress_callback=None,
        cancel_event: Optional[threading.Event] = None,
        progress_base: float = 0.0,
        progress_span: float = 1.0,
    ):
        """Run all matching pairs in a bounded thread pool.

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
        self.logger.info(
            f"STARTING VALIDATION: {total} files, {self.max_workers} workers",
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
        with ThreadPoolExecutor(max_workers=self.max_workers) as executor:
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
        """Remove the temp diff directory. Safe to call multiple times."""
        if self.temp_diff_dir and Path(self.temp_diff_dir).exists():
            shutil.rmtree(self.temp_diff_dir, ignore_errors=True)
