"""Core-layer tests: readers, normalizer, diff engine, validator.

Assertions are exact counts, not "something happened", so a regression in the
diff semantics fails loudly. Expected numbers are documented next to each
check and mirror the constants in ``make_test_data.py``.
"""

import tempfile
from pathlib import Path

import make_test_data as gen
import polars as pl

from core.columns import FrameSource, ParquetSource, densify
from core.logger import DebugLogger
from core.normalizer import SKUNormalizer
from core.reader import FileReader, _CSV_CHUNK_ROWS
from core.sku_detector import SKUColumnDetector
from core.stats import ColumnMatchStats, truncate2
from core.validator import FastBatchValidator

DATA = Path(__file__).resolve().parent / "data"
SITE_A = DATA / gen.SITE_A
SITE_B = DATA / gen.SITE_B


def _ensure_data():
    if not SITE_A.exists() or not SITE_B.exists():
        gen.build(DATA)


def _validate(**kwargs):
    _ensure_data()
    kwargs.setdefault("exclude_keywords", [])
    kwargs.setdefault("debug", True)
    validator = FastBatchValidator(str(SITE_A), str(SITE_B), None, [], **kwargs)
    try:
        return validator.validate_all_parallel()
    finally:
        validator.cleanup()


# ---------------------------------------------------------------------------
# Normalizer
# ---------------------------------------------------------------------------


def test_normalizer_vectorized_matches_reference():
    """The fast path must produce byte-identical output to the reference."""
    normalizer = SKUNormalizer()
    cases = [
        "0012",
        "12",
        "12.0",
        "12.",
        "0.0",
        "-12",
        "-0",
        "1.2.3",
        "12.50",
        "  7  ",
        "A\u00a0B",
        "１００",
        "",
        "0",
        "00",
        "-12.0",
        "abc",
        "12 34",
        "000",
        "1000",
        "-0012",
        # Signed zeros: the numeric rules strip the sign along with the zeros
        # (``-000`` is "0", not "-"), and the vectorised path used to emit a
        # bare "-" for the decimal forms.
        "-000",
        "-000.0",
        "-00.00",
        "000.000",
        "0001.000",
        "1,234",
        "a\u2013b",
        None,
    ]
    series = pl.Series("sku", cases, dtype=pl.String)
    vectorized = normalizer.normalize_series(series).to_list()
    reference = [normalizer.normalize(c) for c in cases]
    assert vectorized == reference, list(zip(cases, vectorized, reference))


def test_normalizer_expected_values():
    normalizer = SKUNormalizer()
    assert normalizer.normalize("0012") == "12"
    assert normalizer.normalize("12.0") == "12"
    assert normalizer.normalize("12.50") == "12.50"
    assert normalizer.normalize("1.2.3") == "1.2.3"
    assert normalizer.normalize(None) == ""
    assert normalizer.normalize(float("nan")) == ""
    assert normalizer.normalize("１００") == "100"


# ---------------------------------------------------------------------------
# Reader
# ---------------------------------------------------------------------------


def test_reader_handles_every_format():
    _ensure_data()
    reader = FileReader(DebugLogger())

    csv_df = reader._read_file(SITE_A / "feed_main.csv", "feed_main.csv")
    assert csv_df.height == gen.MAIN_SKUS_A, csv_df.height
    assert csv_df.columns == [
        "sku",
        "title",
        "price",
        "stock",
        "currency",
        "updated_at",
    ]

    # GBK must be transcoded, not mojibake'd.
    gbk_df = reader._read_file(SITE_A / "feed_gbk.csv", "feed_gbk.csv")
    assert gbk_df.columns[1] == "名称", gbk_df.columns
    assert gbk_df["名称"].to_list() == ["商品一", "商品二"]

    # Delimiter detection must not be fooled by the embedded comma.
    semi_df = reader._read_file(SITE_A / "feed_semicolon.csv", "feed_semicolon.csv")
    assert semi_df.columns == ["sku", "name", "qty"], semi_df.columns
    assert semi_df["name"].to_list()[0] == "Widget, large"

    pipe_df = reader._read_file(SITE_A / "feed_pipe.csv", "feed_pipe.csv")
    assert pipe_df.columns == ["sku", "name", "qty"], pipe_df.columns

    # Namespaced XML: g:id / g:price must lose their prefix.
    xml_df = reader._read_file(SITE_A / "feed_xml.xml", "feed_xml.xml")
    assert set(xml_df.columns) == {"id", "title", "price"}, xml_df.columns
    assert xml_df.height == 3

    # Malformed XML: recover parser must still find both items.
    broken_df = reader._read_file(SITE_A / "feed_broken.xml", "feed_broken.xml")
    assert broken_df.height == 2, broken_df.height

    # Excel with null cells used to raise on fill_null("").
    xlsx_df = reader._read_file(SITE_A / "feed_excel.xlsx", "feed_excel.xlsx")
    assert xlsx_df.height == 5, xlsx_df.height
    assert xlsx_df["note"].to_list()[-1] == ""

    zip_df = reader._read_file(SITE_A / "feed_zip.zip", "feed_zip.zip")
    assert zip_df.columns == ["sku", "price"], zip_df.columns


def test_reader_column_discovery_is_header_only():
    _ensure_data()
    reader = FileReader(DebugLogger())
    for name, expected in [
        ("feed_main.csv", ["sku", "title", "price", "stock", "currency", "updated_at"]),
        ("feed_excel.xlsx", ["sku", "price", "note"]),
        ("feed_zip.zip", ["sku", "price"]),
    ]:
        columns = reader.read_columns(SITE_A / name)
        assert columns == expected, (name, columns)


def test_reader_csv_values_are_strings():
    """Values must survive as text so 'N/A' cannot be coerced to null."""
    _ensure_data()
    reader = FileReader(DebugLogger())
    df = reader._read_file(SITE_A / "feed_main.csv", "feed_main.csv")
    assert df.schema["price"] == pl.String, df.schema


def test_reader_csv_tolerates_unescaped_quotes():
    """A stray quote inside a description column must not fail the whole read.

    Feed description columns often carry HTML / apostrophes whose unescaped
    double quotes break strict CSV quote pairing; the reader should fall back
    to a lenient reader instead of raising "field is not properly escaped".
    """
    reader = FileReader(DebugLogger())
    content = (
        'sku,name,price,stock,CC description,url\n'
        '1,Tipi Tent,100,5,"The Tent ... pole (36.6\\) and poles (113.4\\")\\n",https://x/1\n'
        '2,Tent2,200,3,normal description,https://x/2\n'
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "dirty.csv"
        path.write_text(content, encoding="utf-8")
        df = reader._read_csv_with_retry(path, "dirty.csv")
    assert df.height == 2
    assert df.width == 6
    assert "CC description" in df.columns
    # The quote and backslash survive as ordinary characters.
    assert '"' in df["CC description"][0]


def test_reader_csv_keeps_quoted_delimiters():
    """A quoted field wrapping the delimiter must stay a single field.

    The lenient fallback must not disable quote handling entirely (that would
    split ``"Laptop, 15 inch"`` into two columns); it keeps quote awareness so
    a delimiter inside quotes is protected.
    """
    reader = FileReader(DebugLogger())
    content = (
        'sku,name,description\n'
        '1,"Laptop, 15 inch",good\n'
        '2,Phone,ok\n'
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "quoted.csv"
        path.write_text(content, encoding="utf-8")
        df = reader._read_csv_with_retry(path, "quoted.csv")
    assert df.width == 3
    assert df["name"][0] == "Laptop, 15 inch"


def test_reader_csv_preserves_newlines_inside_quotes():
    """A newline embedded in a quoted field must survive the lenient fallback.

    splitlines()-based preprocessing would silently drop the ``\\n``; feeding
    the text as a single stream to csv.reader keeps it intact.
    """
    reader = FileReader(DebugLogger())
    content = (
        'sku,description\n'
        '1,"line one\nline two"\n'
        '2,plain\n'
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "newline.csv"
        path.write_text(content, encoding="utf-8")
        df = reader._read_csv_with_retry(path, "newline.csv")
    assert df.height == 2
    # The embedded newline survives as whatever the file actually stored
    # (write_text normalises \n to the platform's line ending on disk).
    assert df["description"][0].replace("\r\n", "\n") == "line one\nline two"


def test_reader_csv_lenient_deduplicates_headers():
    """Repeated column names must not crash the lenient fallback.

    Polars' own reader renames later duplicates to ``name_duplicated_N``; the
    stdlib fallback must match that instead of raising DuplicateError.
    """
    reader = FileReader(DebugLogger())
    content = "sku,name,name\n1,a,b\n"
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "dup.csv"
        path.write_text(content, encoding="utf-8")
        df = reader._read_csv_lenient(path.read_bytes(), ",", "dup.csv")
    assert df.columns == ["sku", "name", "name_duplicated_0"]
    assert df["name_duplicated_0"][0] == "b"


def test_reader_csv_lenient_chunking_loses_no_rows():
    """The chunked fallback must not drop or duplicate rows at chunk boundaries.

    A row count larger than the chunk size exercises multiple chunks plus a
    partial final chunk, catching off-by-one boundary errors in the parser.
    """
    reader = FileReader(DebugLogger())
    n_rows = _CSV_CHUNK_ROWS * 2 + 123  # several chunks + a ragged tail
    content = "sku,name\n" + "".join(
        f"{i},name{i}\n" for i in range(n_rows)
    )
    df = reader._read_csv_lenient(content.encode("utf-8"), ",", "many.csv")
    assert df.height == n_rows
    assert df["sku"][0] == "0"
    assert df["sku"][n_rows - 1] == str(n_rows - 1)


# ---------------------------------------------------------------------------
# Diff engine
# ---------------------------------------------------------------------------


def test_values_equal_semantics():
    eq = ColumnMatchStats._values_equal
    assert eq("100", "100.0")
    assert eq("1,234.50", "1234.5")
    assert eq("１００", "100")
    assert eq("2024-01-01", "2024/01/01")
    assert eq("true", "TRUE")
    assert eq("0.0", "0")
    assert not eq("abc", "ABC")
    assert not eq("12", "13")
    assert not eq("", "x")


def test_stats_counters_are_consistent():
    df1 = pl.DataFrame({"_sku_norm": ["a", "b", "c"], "v": ["1", "", "x"]})
    df2 = pl.DataFrame({"_sku_norm": ["a", "b", "c"], "v": ["1.0", "y", "x"]})
    with tempfile.TemporaryDirectory() as tmp:
        writer = ColumnMatchStats.DiffWriter(Path(tmp) / "d.csv")
        try:
            stats = ColumnMatchStats.calculate(df1, df2, ["v"], writer=writer)
        finally:
            writer.close()
        s = stats["v"]
        assert s["total_compared"] == 3
        assert s["exact_matches"] + s["mismatches"] == s["total_compared"]
        assert s["exact_matches"] == 2  # '1'=='1.0', 'x'=='x'
        assert s["mismatches"] == 1  # '' vs 'y'
        assert s["only_file1_nan"] == 1


# ---------------------------------------------------------------------------
# SKU detector
# ---------------------------------------------------------------------------


def test_detector_rejects_unrelated_columns():
    detector = SKUColumnDetector()
    assert detector.detect_sku_column(["name", "price"])[0] is None
    assert detector.detect_sku_column(["sku", "name"])[0] == "sku"
    assert detector.detect_sku_column(["g:id", "title"])[0] == "g:id"


def test_detector_excludes_known_non_sku_ids():
    detector = SKUColumnDetector()
    assert detector.detect_sku_column(["category_id", "ean"])[0] == "ean"


# ---------------------------------------------------------------------------
# Logger
# ---------------------------------------------------------------------------


def test_logger_is_bounded():
    logger = DebugLogger(max_entries=10)
    for i in range(25):
        logger.info(f"entry {i}")
    assert len(logger.get_logs()) == 10
    assert logger.dropped == 15
    assert logger.get_summary()["DROPPED"] == 15


def test_logger_keeps_errors_when_debug_disabled():
    logger = DebugLogger()
    logger.enabled = False
    logger.info("hidden")
    logger.error("visible")
    messages = [entry["message"] for entry in logger.get_logs()]
    assert messages == ["visible"], messages


# ---------------------------------------------------------------------------
# Validator
# ---------------------------------------------------------------------------


def test_validator_pairs_and_overall():
    results = _validate()
    assert results["overall"]["total_pairs"] == 11, results["overall"]
    assert results["overall"]["success"] == 10
    assert results["overall"]["skipped"] == 1
    assert results["overall"]["failed"] == 0


def test_validator_main_file_exact_counts():
    results = _validate()
    result = results["files"]["feed_main.csv"]
    assert result["status"] == "success"
    assert result["sku_col1"] == "sku"

    summary = result["summary"]
    assert summary["rows_file1"] == gen.MAIN_SKUS_A
    assert summary["rows_file2"] == gen.MAIN_SKUS_B
    assert summary["common_skus"] == gen.MAIN_COMMON
    assert summary["only_in_file1"] == gen.MAIN_ONLY_A
    assert summary["only_in_file2"] == gen.MAIN_ONLY_B
    assert summary["total_differences"] == gen.MAIN_TOTAL_DIFFS
    assert summary["columns_compared"] == 5

    stats = result["column_stats"]
    assert stats["price"]["mismatches"] == 5
    assert stats["title"]["mismatches"] == 1
    assert stats["stock"]["mismatches"] == 1
    assert stats["stock"]["only_file2_nan"] == 1
    assert stats["currency"]["match_rate"] == 100
    assert stats["updated_at"]["match_rate"] == 100

    # Missing SKUs are reported using the original representation from the
    # file they came from, so a zero-padded source stays zero-padded.
    assert result["missing_in_file2"] == ["00036", "00037", "00038"]
    assert result["missing_in_file1"] == ["39", "40"]


def test_validator_missing_columns():
    """One-sided columns surface as a sorted structure-difference report.

    The SKU column, the internal _sku_norm key and excluded keywords must all
    be omitted, and matching must be case-sensitive so a column that merely
    differs by case is still reported.
    """
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        dir_a = root / "a"
        dir_b = root / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        # A has "extra_a"; B has "extra_b"; both share "sku"/"title".
        # "color" (A) vs "Color" (B) differ only by case -> still reported.
        header_a = ["sku", "title", "extra_a", "color"]
        header_b = ["sku", "title", "extra_b", "Color"]
        rows_a = [["1", "Widget", "x", "red"]]
        rows_b = [["1", "Widget", "y", "blue"]]
        import csv

        for path, header, rows in (
            (dir_a / "feed.csv", header_a, rows_a),
            (dir_b / "feed.csv", header_b, rows_b),
        ):
            with open(path, "w", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                w.writerow(header)
                w.writerows(rows)

        validator = FastBatchValidator(
            str(dir_a),
            str(dir_b),
            "sku",
            [],
            exclude_keywords=["extra_b"],
        )
        try:
            results = validator.validate_all_parallel()
        finally:
            validator.cleanup()

    result = results["files"]["feed.csv"]
    assert result["status"] == "success"
    missing = result["missing_columns"]
    # extra_b is excluded by keyword; sku and _sku_norm are never reported.
    assert missing["only_in_file1"] == ["color", "extra_a"]
    assert missing["only_in_file2"] == ["Color"]


def test_valid_match_rate_excludes_both_empty():
    """Calibre A: rows empty on both sides never inflate the match rate.

    A column where most rows are empty on both sides must not read as ~100%
    matched. The valid rate is computed over rows with a value on at least one
    side, and a one-sided empty counts as a mismatch.
    """
    # 10 rows: 6 empty on both, 1 matching value, 1 mismatching value, and 2
    # one-sided empties (one per side).
    sku = pl.Series("_sku_norm", [str(i) for i in range(10)])
    col1 = pl.Series(
        "col",
        [None, None, None, None, None, None, "A", "B", "C", None],
    )
    col2 = pl.Series(
        "col",
        [None, None, None, None, None, None, "A", "X", None, "D"],
    )
    df1 = pl.DataFrame([sku, col1])
    df2 = pl.DataFrame([sku, col2])

    stats = ColumnMatchStats.calculate(df1, df2, ["col"])
    s = stats["col"]

    # Both-empty rows are counted but must not feed the valid rate.
    assert s["both_nan"] == 6
    # Non-empty matches: exactly one ("A" == "A").
    assert s["exact_matches"] == 7  # 6 both-empty + 1 real match
    # Mismatches: "B" vs "X" plus the two one-sided empties.
    assert s["mismatches"] == 3

    # Valid rate = (exact_matches - both_nan) / (total - both_nan)
    #           = (7 - 6) / (10 - 6) = 1 / 4 = 25%.
    assert s["valid_match_rate"] == 25.0
    assert s["valid_status"] == "BAD"

    # The original rate still counts the empties as matches.
    assert s["match_rate"] == 70.0


def test_valid_match_rate_none_when_all_empty():
    """A column empty on both sides everywhere has no valid rate (not 0%)."""
    sku = pl.Series("_sku_norm", ["1", "2", "3"])
    empty = pl.Series("col", [None, None, None])
    df = pl.DataFrame([sku, empty])

    stats = ColumnMatchStats.calculate(df, df, ["col"])
    s = stats["col"]
    assert s["both_nan"] == 3
    assert s["valid_match_rate"] is None
    assert s["valid_status"] is None


def test_truncate2_never_rounds_up():
    """Match rates truncate to two decimals instead of banker's rounding."""
    assert truncate2(100) == 100.0
    assert truncate2(99.999) == 99.99
    assert truncate2(99.994) == 99.99  # not rounded up to 100.00
    assert truncate2(99.6) == 99.6
    assert truncate2(25.0) == 25.0
    assert truncate2(0.001) == 0.0
    assert truncate2(0) == 0.0
    assert truncate2(None) is None
    assert truncate2(-1.239) == -1.23  # truncates toward zero, sign preserved


def test_validator_diff_csv_contents():
    _ensure_data()
    validator = FastBatchValidator(
        str(SITE_A), str(SITE_B), None, [], exclude_keywords=[]
    )
    try:
        results = validator.validate_all_parallel()
        path = Path(results["files"]["feed_main.csv"]["diff_csv_path"])
        assert path.exists(), path
        lines = path.read_text(encoding="utf-8-sig").strip().splitlines()
        assert lines[0] == "sku,column,value_file1,value_file2"
        assert len(lines) - 1 == gen.MAIN_TOTAL_DIFFS, len(lines) - 1
    finally:
        validator.cleanup()


def test_validator_numeric_equivalence():
    results = _validate()
    result = results["files"]["feed_numeric.csv"]
    assert result["summary"]["common_skus"] == 7
    # Only 'abc' vs 'ABC' is a genuine difference.
    assert result["summary"]["total_differences"] == 1, result["summary"]


def test_validator_skips_file_without_sku_column():
    results = _validate()
    result = results["files"]["feed_nosku.csv"]
    assert result["status"] == "skipped", result


def test_validator_duplicate_skus_keep_first():
    results = _validate()
    result = results["files"]["feed_dup.csv"]
    # Duplicate '1' (10 then 999) collapses to the first row, which matches.
    assert result["summary"]["common_skus"] == 2
    assert result["summary"]["total_differences"] == 0


def test_validator_exclude_keywords():
    results = _validate(exclude_keywords=["stock", "price"])
    result = results["files"]["feed_main.csv"]
    assert result["summary"]["columns_compared"] == 3
    assert result["summary"]["total_differences"] == 1  # title only


def test_validator_explicit_compare_columns():
    _ensure_data()
    validator = FastBatchValidator(
        str(SITE_A), str(SITE_B), None, ["price"], exclude_keywords=[]
    )
    try:
        results = validator.validate_all_parallel()
    finally:
        validator.cleanup()
    result = results["files"]["feed_main.csv"]
    assert result["summary"]["columns_compared"] == 1
    assert result["summary"]["total_differences"] == 5


def test_validator_case_sensitivity_applies_to_sku_matching():
    """``case_sensitive`` governs SKU keys, not cell values.

    With it enabled 'ABC' and 'abc' are different products and nothing lines
    up; with it disabled they merge into one row.
    """
    with tempfile.TemporaryDirectory() as tmp:
        left = Path(tmp) / "a"
        right = Path(tmp) / "b"
        left.mkdir()
        right.mkdir()
        (left / "f.csv").write_text("sku,price\nABC,10\n", encoding="utf-8")
        (right / "f.csv").write_text("sku,price\nabc,10\n", encoding="utf-8")

        strict = FastBatchValidator(
            str(left), str(right), None, [], exclude_keywords=[], case_sensitive=True
        )
        try:
            strict_result = strict.validate_all_parallel()["files"]["f.csv"]
        finally:
            strict.cleanup()
        assert strict_result["summary"]["common_skus"] == 0, strict_result["summary"]

        loose = FastBatchValidator(
            str(left), str(right), None, [], exclude_keywords=[], case_sensitive=False
        )
        try:
            loose_result = loose.validate_all_parallel()["files"]["f.csv"]
        finally:
            loose.cleanup()
        assert loose_result["summary"]["common_skus"] == 1, loose_result["summary"]
        assert loose_result["summary"]["total_differences"] == 0


def test_validator_without_normalization_keeps_join_key_consistent():
    """Regression: the join key used to be normalized even when disabled.

    With normalization off the comparison sets came from a lightly cleaned
    string while ``_sku_norm`` came from the fully normalized one, so the
    inner join dropped every row and the file silently reported 0 common SKUs.
    """
    with tempfile.TemporaryDirectory() as tmp:
        left = Path(tmp) / "a"
        right = Path(tmp) / "b"
        left.mkdir()
        right.mkdir()
        for folder in (left, right):
            (folder / "f.csv").write_text(
                "sku,price\n0012,10\n0013,20\n",
                encoding="utf-8",
            )
        validator = FastBatchValidator(
            str(left), str(right), None, [], exclude_keywords=[], normalize_sku=False
        )
        try:
            results = validator.validate_all_parallel()
        finally:
            validator.cleanup()
        result = results["files"]["f.csv"]
        assert result["status"] == "success", result
        assert result["summary"]["common_skus"] == 2, result["summary"]
        assert result["summary"]["total_differences"] == 0


def test_validator_cancellation_returns_cancelled():
    import threading

    _ensure_data()
    event = threading.Event()
    event.set()
    validator = FastBatchValidator(
        str(SITE_A), str(SITE_B), None, [], exclude_keywords=[]
    )
    try:
        results = validator.validate_all_parallel(cancel_event=event)
    finally:
        validator.cleanup()
    assert results["overall"]["success"] == 0, results["overall"]
    assert results["overall"]["total_pairs"] == 11


def test_validator_missing_folder_raises():
    try:
        FastBatchValidator("does/not/exist", "nor/this", None, [])
    except FileNotFoundError:
        return
    raise AssertionError("expected FileNotFoundError")


def test_validator_temp_dir_is_not_leaked_on_bad_constructor():
    """A failed constructor must not leave an empty mkdtemp behind."""
    import glob
    import tempfile

    before = set(glob.glob(str(Path(tempfile.gettempdir()) / "feed_validator_diffs_*")))
    try:
        FastBatchValidator("does/not/exist", "nor/this", None, [])
    except FileNotFoundError:
        pass
    after = set(glob.glob(str(Path(tempfile.gettempdir()) / "feed_validator_diffs_*")))
    assert after == before, after - before


def test_diff_export_can_be_skipped():
    """With no path the comparison still runs; only the file is skipped."""
    import tempfile

    import polars as pl

    from core.stats import ColumnMatchStats

    left = pl.DataFrame(
        {
            "sku": ["A", "B"],
            "_sku_norm": ["a", "b"],
            "title": ["x", "y"],
            "price": ["1", "2"],
        }
    )
    right = pl.DataFrame(
        {
            "sku": ["A", "B"],
            "_sku_norm": ["a", "b"],
            "title": ["x", "z"],
            "price": ["1", "9"],
        }
    )

    with tempfile.TemporaryDirectory() as tmp:
        with_file = Path(tmp) / "diff.csv"
        writer = ColumnMatchStats.DiffWriter(with_file)
        try:
            written = ColumnMatchStats.calculate(
                left, right, ["title", "price"], writer=writer
            )
        finally:
            writer.close()
        skipped = ColumnMatchStats.calculate(left, right, ["title", "price"])

        assert written == skipped  # same numbers either way
        assert written["title"]["mismatches"] == 1
        assert written["price"]["mismatches"] == 1
        assert with_file.exists()
        assert list(Path(tmp).iterdir()) == [with_file]  # nothing else created


def test_diff_file_always_has_a_header():
    """A run with no differences still leaves a readable file."""
    import tempfile

    import polars as pl

    from core.stats import ColumnMatchStats

    left = pl.DataFrame({"sku": ["A"], "_sku_norm": ["a"], "title": ["x"]})
    right = left.clone()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "same.csv"
        writer = ColumnMatchStats.DiffWriter(path)
        try:
            ColumnMatchStats.calculate(left, right, ["title"], writer=writer)
        finally:
            writer.close()
        assert path.read_text(encoding="utf-8-sig").splitlines() == [
            "sku,column,value_file1,value_file2"
        ]


def test_validator_can_skip_the_diff_export():
    from core.validator import FastBatchValidator

    data = Path(__file__).resolve().parent / "data"
    if not (data / gen.SITE_A).exists():
        gen.build(data)

    validator = FastBatchValidator(
        str(data / gen.SITE_A),
        str(data / gen.SITE_B),
        None,
        [],
        exclude_keywords=[],
        export_diff=False,
    )
    try:
        results = validator.validate_all_parallel()
    finally:
        validator.cleanup()

    for name, result in results["files"].items():
        if result["status"] != "success":
            continue
        assert result["diff_csv_path"] == "", name
        # The numbers are still produced, which is the point of the switch.
        assert result["column_stats"], name
    # And the overall aggregation is unaffected.
    assert results["overall_column_stats"]


def test_date_gate_accepts_exactly_what_strptime_accepts():
    """The shape gate must not change which strings count as dates."""
    from datetime import datetime

    from core.stats import ColumnMatchStats as S

    accepted = [
        "2024-01-05",
        "2024/01/05",
        "2024-1-5",
        "2024-01-05 10:00:00",
        "2024-01-05T10:00:00",
        "2024-01-05T10:00:00.123456",
    ]
    for value in accepted:
        assert S._looks_like_date(value, allow_compact=False), value
        assert S._to_datetime(value, allow_compact=False) is not None, value

    rejected = [
        "Blue T-Shirt",
        "SKU-2024",
        "2024",
        "",
        "01/05/2024",
        "999-01-01",
    ]  # %Y needs four digits
    for value in rejected:
        assert not S._looks_like_date(value, allow_compact=False), value
        assert S._to_datetime(value, allow_compact=False) is None, value

    # Compact dates only when the other side is already a real date.
    assert not S._looks_like_date("20240105", allow_compact=False)
    assert S._to_datetime("20240105", allow_compact=False) is None
    assert S._to_datetime("20240105", allow_compact=True) == datetime(2024, 1, 5)


def test_equivalence_still_holds_after_the_date_gate():
    from core.stats import ColumnMatchStats as S

    assert S._values_equal("2024-01-05", "2024/01/05")
    assert S._values_equal("2024-01-05 10:00:00", "2024-01-05T10:00:00")
    assert not S._values_equal("2024-01-05", "2024-01-06")
    assert not S._values_equal("Blue T-Shirt", "Red Hoodie")
    assert S._values_equal("11.00", "11")


# ---------------------------------------------------------------------------
# Column sources: the staged (low-memory) path must be a pure optimisation
# ---------------------------------------------------------------------------


def _pair_snapshot(low_memory, force_streaming):
    """Run the fixture pair and return everything that must not vary.

    Forcing the staging thresholds to zero makes *every* file take the staged
    path, so the small fixtures exercise exactly the code a multi-GiB feed
    would, including the stdlib CSV parser and the streaming XML walk.
    """
    import shutil

    import core.reader as reader_mod

    _ensure_data()
    saved = (
        reader_mod._STAGE_THRESHOLD_BYTES,
        reader_mod._POLARS_STAGE_LIMIT,
        reader_mod._XML_STAGE_THRESHOLD_BYTES,
    )
    if force_streaming:
        reader_mod._STAGE_THRESHOLD_BYTES = 0
        reader_mod._POLARS_STAGE_LIMIT = 0
        reader_mod._XML_STAGE_THRESHOLD_BYTES = 0

    tmp = Path(tempfile.mkdtemp(prefix="fc_pair_"))
    validator = None
    try:
        validator = FastBatchValidator(
            str(SITE_A),
            str(SITE_B),
            None,
            [],
            debug=False,
            max_workers=1,
            export_diff=True,
            temp_diff_dir=tmp,
            low_memory=low_memory,
        )
        result = validator.validate_all_parallel()
        snapshot = {}
        for name, res in result["files"].items():
            if res["status"] != "success":
                snapshot[name] = (res["status"], res.get("reason"))
                continue
            snapshot[name] = (
                Path(res["diff_csv_path"]).read_bytes(),
                res["summary"],
                res["column_stats"],
                res["missing_in_file1"],
                res["missing_in_file2"],
                res["missing_columns"],
            )
        return snapshot
    finally:
        if validator is not None:
            validator.cleanup()
        (
            reader_mod._STAGE_THRESHOLD_BYTES,
            reader_mod._POLARS_STAGE_LIMIT,
            reader_mod._XML_STAGE_THRESHOLD_BYTES,
        ) = saved
        shutil.rmtree(tmp, ignore_errors=True)


def test_staged_path_matches_the_in_memory_path():
    """Same pair, same numbers, same diff bytes — whichever way it is read."""
    in_memory = _pair_snapshot(low_memory=False, force_streaming=False)
    staged = _pair_snapshot(low_memory=True, force_streaming=False)

    assert len(in_memory) > 5  # the fixture set really is being compared
    assert staged == in_memory


def test_streaming_csv_and_xml_parsers_match_the_strict_ones():
    """The bounded parsers are the default above the size thresholds, so their
    output must be indistinguishable from the parsers they replace."""
    in_memory = _pair_snapshot(low_memory=False, force_streaming=False)
    streamed = _pair_snapshot(low_memory=True, force_streaming=True)

    assert streamed == in_memory


def test_staged_parts_are_deleted_after_a_pair():
    """Staging writes a copy of the feed to disk; it must not outlive the pair."""
    before = set(Path(tempfile.gettempdir()).glob("feed_stage_*"))
    _pair_snapshot(low_memory=True, force_streaming=False)
    leftover = set(Path(tempfile.gettempdir()).glob("feed_stage_*")) - before
    assert not leftover


def test_densify_merges_chunks_without_changing_values():
    """A chunked read must compare exactly like a single-chunk one.

    The diff gathers every compared column out of the frame it was handed; a
    CSV read hands back one chunk per morsel, and gathering across chunk
    boundaries measured ~5x slower, so the sources densify on the way out.
    """
    frame = pl.DataFrame({"a": ["x", "y", "z"], "b": [1, 2, 3]})
    chunked = pl.concat([frame.slice(0, 2), frame.slice(2)], rechunk=False)
    assert chunked.n_chunks() > 1

    merged = densify(chunked)
    assert merged.n_chunks() == 1
    assert merged.equals(chunked)


def test_digest_equality_matches_text_equality():
    """A digest is only useful if equal keys mean equal text.

    The comparison is defined on the string form, so the digest must be taken
    of ``cast(String)``: an Int64 ``1`` and a String ``"1"`` are the same cell,
    and Parquet stores them differently. NaN and null must never collide with
    a value, which is why emptiness travels beside the hash instead of inside
    it.
    """
    left = pl.DataFrame(
        {"v": ["a", "", None, "4", "x", "2.5"]},
        schema_overrides={"v": pl.String},
    )
    right = pl.DataFrame({"v": [1, 2, 3, 4, 5, 6]}, schema_overrides={"v": pl.Int64})

    src_left = FrameSource(left)
    src_right = FrameSource(right)
    hla, hlb, e_left = src_left.digest("v")
    hra, hrb, e_right = src_right.digest("v")

    # "" and None are both empty, and both are empty on one side only here.
    assert e_left.to_list() == [False, True, True, False, False, False]
    assert e_right.to_list() == [False, False, False, False, False, False]

    same = (hla == hra) & (hlb == hrb)
    # "4" == cast(4), everything else differs.
    assert same.to_list() == [False, False, False, True, False, False]

    # The same text on both sides hashes identically.
    twin = FrameSource(pl.DataFrame({"v": ["a", "", None, "4", "x", "2.5"]}))
    ta, tb, te = twin.digest("v")
    assert ((hla == ta) & (hlb == tb)).to_list() == [True] * 6
    assert te.to_list() == [False, True, True, False, False, False]


def test_parquet_source_values_return_the_requested_order():
    """Aligned positions are a permutation, so the fetch must not reorder them.

    Reading is done over sorted row ranges and scattered back; getting that
    inversion wrong would silently pair every row with the wrong comparison
    value, which is the one failure mode a diff tool cannot detect downstream.
    """
    frame = pl.DataFrame(
        {"sku": [f"k{i}" for i in range(500)], "v": [str(i) for i in range(500)]}
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "part.parquet"
        frame.write_parquet(path, row_group_size=64)
        source = ParquetSource([path], tmp)

        assert source.height == 500
        # Unordered, duplicated, and straddling several row windows.
        positions = [499, 0, 250, 3, 128, 64, 400, 3]
        got = source.values("v", positions)
        assert got.to_list() == [str(p) for p in positions]

        # An all-rows request and an empty one must both behave.
        assert source.values("v", list(range(500))).to_list() == [
            str(i) for i in range(500)
        ]
        assert source.values("v", []).len() == 0

        # The digest is in source order and agrees with the frame.
        ha, hb, empty = source.digest("v")
        ref_a, ref_b, ref_empty = FrameSource(frame).digest("v")
        assert (ha == ref_a).all()
        assert (hb == ref_b).all()
        assert (empty == ref_empty).all()


def test_staged_and_in_memory_diff_agree():
    """The Parquet path and the frame path must produce the same stats and file."""
    frame1 = pl.DataFrame(
        {
            "sku": ["1", "2", "3", "4"],
            "v": ["a", "100", None, "x"],
            "w": ["p", "q", "r", "s"],
        }
    )
    frame2 = pl.DataFrame(
        {
            "sku": ["1", "2", "3", "4"],
            "v": ["a", "100.0", "y", "x"],
            "w": ["p", "Q", "r", "s"],
        }
    )
    rows = pl.Series("r", [0, 1, 2, 3], dtype=pl.UInt32)
    sku = frame1["sku"]

    with tempfile.TemporaryDirectory() as tmp:
        d1 = Path(tmp) / "a.parquet"
        d2 = Path(tmp) / "b.parquet"
        frame1.write_parquet(d1)
        frame2.write_parquet(d2)

        in_memory = ColumnMatchStats.calculate(
            frame1, frame2, ["v", "w"], rows1=rows, rows2=rows, sku=sku
        )
        staged = ColumnMatchStats.diff_sources(
            ParquetSource([d1], tmp),
            ParquetSource([d2], tmp),
            ["v", "w"],
            rows1=rows,
            rows2=rows,
            sku=sku,
        )

        for col in ("v", "w"):
            assert staged[col] == in_memory[col]

        path_a = Path(tmp) / "a.csv"
        path_b = Path(tmp) / "b.csv"
        for path, fn in ((path_a, "frame"), (path_b, "staged")):
            with ColumnMatchStats.DiffWriter(path) as writer:
                if fn == "frame":
                    ColumnMatchStats.calculate(
                        frame1,
                        frame2,
                        ["v", "w"],
                        writer=writer,
                        rows1=rows,
                        rows2=rows,
                        sku=sku,
                    )
                else:
                    ColumnMatchStats.diff_sources(
                        ParquetSource([d1], tmp),
                        ParquetSource([d2], tmp),
                        ["v", "w"],
                        writer=writer,
                        rows1=rows,
                        rows2=rows,
                        sku=sku,
                    )
        assert path_a.read_bytes() == path_b.read_bytes()


def test_streamed_xml_matches_the_in_memory_parser():
    """Every document shape must stream to exactly what the slow path builds."""
    cases = {
        # Nested elements, attributes and a key missing from one row.
        "catalog": (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            "<catalog>"
            '<product id="1"><title>A</title><price>10</price></product>'
            '<product id="2"><title>B</title><price>20</price><extra>x</extra></product>'
            "</catalog>"
        ),
        # Byte-order mark plus a namespace-free product feed.
        "bom": (
            "\ufeff<products>"
            "<product><id>1</id><name>A</name></product>"
            "<product><id>2</id><name>B</name></product>"
            "</products>"
        ),
        # Namespaced tags (``g:id``) must flatten the same way.
        "namespaced": (
            '<rss xmlns:g="http://base.google.com/ns/1.0"><channel>'
            "<item><g:id>1</g:id><title>A</title></item>"
            "<item><g:id>2</g:id><title>B</title></item>"
            "</channel></rss>"
        ),
        # Rows nested one level deeper than the root.
        "nested": (
            "<feed><list>"
            "<entry><id>1</id></entry><entry><id>2</id></entry>"
            "</list></feed>"
        ),
    }
    reader = FileReader(DebugLogger())
    for name, xml in cases.items():
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "feed.xml"
            path.write_bytes(xml.encode("utf-8"))
            in_memory = reader._xml_dataframe(path.read_bytes(), "feed.xml")

            workdir = Path(tmp) / "stage"
            workdir.mkdir()
            parts = reader._stage_xml(path, "feed.xml", workdir)
            assert parts, name  # these shapes must all be streamable
            streamed = pl.read_parquet([str(p) for p in parts])

        assert streamed.columns == in_memory.columns, name
        assert streamed.rows() == in_memory.rows(), name


def test_unstreamable_xml_falls_back_instead_of_failing():
    """A document the streaming walk cannot classify is read the old way."""
    xml = "<rows><sku>S1</sku><sku>S2</sku></rows>"  # leaves have no fields
    reader = FileReader(DebugLogger())
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "feed.xml"
        path.write_bytes(xml.encode("utf-8"))
        workdir = Path(tmp) / "stage"
        workdir.mkdir()
        assert reader._stage_xml(path, "feed.xml", workdir) is None
        source = reader.open_source(path, "feed.xml", low_memory=True)
        try:
            assert isinstance(source, FrameSource)
            assert source.columns == []  # what the in-memory parser makes of it
        finally:
            source.close()


def test_lenient_file_and_byte_parsers_agree():
    """The disk parser must read exactly what the byte parser reads."""
    content = (
        "sku,title,price\n"
        '1,"Laptop, 15 inch",10\n'
        '2,"multi\nline",20\n'
        '3,unbalanced "quote,30\n'
    )
    reader = FileReader(DebugLogger())
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "dirty.csv"
        path.write_bytes(content.encode("utf-8"))
        from_bytes = reader._read_csv_lenient(path.read_bytes(), ",", "dirty.csv")
        from_path = reader._read_csv_lenient_path(path, ",", "dirty.csv")

    assert from_path.equals(from_bytes)
    assert from_path.height == 3


def test_chunked_stage_matches_the_streaming_engine():
    """Both staging parsers must build the same table, in the same order.

    The streaming engine is the default for large CSV; the chunked stdlib
    parser is the fallback for files it refuses. They are two independent
    implementations, so a difference here would make a pair's result depend
    on which one happened to read it.
    """
    content = (
        "sku,title,price,title\n"
        '1,"Laptop, 15""",10,first\n'
        '2,"multi\nline",,second\n'
        "\n"
        "3,plain,30,third\n"
    )
    reader = FileReader(DebugLogger())
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "feed.csv"
        path.write_text(content, encoding="utf-8")

        sink_dir = Path(tmp) / "sink"
        sink_dir.mkdir()
        sink_parts = reader._stage_csv_sink(path, "feed.csv", sink_dir)
        assert sink_parts  # a well-formed file must not fall back

        chunk_dir = Path(tmp) / "chunk"
        chunk_dir.mkdir()
        chunk_parts = reader._stage_csv_chunked(path, "feed.csv", chunk_dir)

        sunk = pl.read_parquet([str(p) for p in sink_parts])
        chunked = pl.read_parquet([str(p) for p in chunk_parts])

    assert sunk.columns == chunked.columns
    # Three data rows plus the blank line, which both parsers keep as an
    # empty row rather than dropping.
    assert sunk.height == chunked.height == 4
    # The engine reports an empty cell as null and the stdlib reader as "";
    # the diff layer treats them as the same emptiness, so compare them that
    # way rather than pretending the two parsers agree on representation.
    assert sunk.with_columns(pl.all().fill_null("")).equals(
        chunked.with_columns(pl.all().fill_null(""))
    )
    # A header repeated on both paths is renamed identically.
    assert sunk.columns[3] == "title_duplicated_0"


def test_chunk_bytes_bounds_a_wide_row_chunk():
    """Wide rows must split by size, not only by row count.

    A row cap is meaningless when rows differ in width by orders of magnitude:
    200k rows of a narrow feed is a few MB, the same count of a catalogue feed
    with multi-KB descriptions is gigabytes. The byte budget is what keeps a
    staged part bounded, so a chunk of 60 wide rows under a small budget has to
    come out as several frames -- while the rows themselves survive unchanged.
    """
    from core.reader import _csv_frames

    width = 4000
    rows = 60
    content = "sku,description\n" + "".join(
        f"{i},{'x' * width}\n" for i in range(rows)
    )

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "wide.csv"
        path.write_text(content, encoding="utf-8")
        with open(path, "r", encoding="utf-8", newline="") as fh:
            header, frames = _csv_frames(fh, ",", 1_000_000, chunk_bytes=20_000)
            chunks = list(frames)

    assert header == ["sku", "description"]
    assert len(chunks) > 1, "a byte budget that never splits is not a budget"
    # Every chunk stayed within the budget apart from the row that crossed it.
    for chunk in chunks[:-1]:
        assert chunk.height * width <= 20_000 + width
    total = pl.concat(chunks)
    assert total.height == rows
    assert total["description"].str.len_chars().max() == width
    assert total["sku"].to_list() == [str(i) for i in range(rows)]


def test_unparseable_csv_falls_back_to_the_chunked_stage():
    """A feed the strict reader rejects must still be staged, not fail."""
    content = (
        "sku,title,price\n"
        '1,ok,10\n'
        '2,unbalanced "quote,20\n'
    )
    reader = FileReader(DebugLogger())
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "dirty.csv"
        path.write_text(content, encoding="utf-8")

        sink_dir = Path(tmp) / "sink"
        sink_dir.mkdir()
        assert reader._stage_csv_sink(path, "dirty.csv", sink_dir) is None
        # The refused attempt must not leave a half-written part behind.
        assert not list(sink_dir.iterdir())

        parts = reader._stage_csv_stream(path, "dirty.csv", sink_dir)
        staged = pl.read_parquet([str(p) for p in parts])
    assert staged.height == 2
    assert staged["sku"].to_list() == ["1", "2"]


def test_capped_sink_child_stages_clean_and_refuses_dirty():
    """The capped child must reach the same verdict as the inline attempt."""
    import core.reader as reader_mod

    saved = (
        reader_mod._SINK_CHILD_MIN_BYTES,
        reader_mod._SINK_CHILD_CAP_MIN,
    )
    # Force the child path on a tiny input without letting the cap bite: this
    # test is about the plumbing, not about an abort.
    reader_mod._SINK_CHILD_MIN_BYTES = 1
    reader_mod._SINK_CHILD_CAP_MIN = 256 * 1024 * 1024
    reader = FileReader(DebugLogger())
    try:
        with tempfile.TemporaryDirectory() as tmp:
            clean = Path(tmp) / "clean.csv"
            clean.write_text("sku,title\n1,ok\n2,fine\n", encoding="utf-8")
            clean_dir = Path(tmp) / "clean_parts"
            clean_dir.mkdir()
            parts = reader._stage_csv_sink(clean, "clean.csv", clean_dir)
            assert parts is not None, "the child refused a file the engine can read"
            assert pl.read_parquet([str(p) for p in parts]).height == 2

            dirty = Path(tmp) / "dirty.csv"
            dirty.write_text(
                'sku,title\n1,ok\n2,unbalanced "quote\n', encoding="utf-8"
            )
            dirty_dir = Path(tmp) / "dirty_parts"
            dirty_dir.mkdir()
            assert reader._stage_csv_sink(dirty, "dirty.csv", dirty_dir) is None
            # Neither a half-written part nor a stray temp file may survive.
            assert not list(dirty_dir.iterdir())
    finally:
        (
            reader_mod._SINK_CHILD_MIN_BYTES,
            reader_mod._SINK_CHILD_CAP_MIN,
        ) = saved


def test_sink_cap_only_applies_to_large_inputs():
    """The cap is off below the threshold and scales with the file above it."""
    import os

    import core.reader as reader_mod

    size = reader_mod._SINK_CHILD_MIN_BYTES
    assert reader_mod.FileReader._sink_cap_bytes(size - 1) is None

    big = 8 * 1024 ** 3
    cap = reader_mod.FileReader._sink_cap_bytes(big)
    assert cap == int(big * reader_mod._SINK_CHILD_CAP_RATIO)
    # The floor keeps a merely-large file from being capped below the ~1 GB a
    # staging job needs before it can produce anything.
    assert reader_mod.FileReader._sink_cap_bytes(
        reader_mod._SINK_CHILD_MIN_BYTES
    ) == reader_mod._SINK_CHILD_CAP_MIN

    os.environ[reader_mod._SINK_CHILD_DISABLE_ENV] = "1"
    try:
        assert reader_mod.FileReader._sink_cap_bytes(big) is None
    finally:
        os.environ.pop(reader_mod._SINK_CHILD_DISABLE_ENV, None)



# ---------------------------------------------------------------------------
# Concurrency plan: big inputs get fewer workers, small ones keep the setting
# ---------------------------------------------------------------------------


def _patch_reader_thresholds(**overrides):
    """Temporarily replace the staging thresholds; returns a restore callable."""
    import core.reader as reader_mod

    saved = {
        name: getattr(reader_mod, name)
        for name in (
            "_STAGE_THRESHOLD_BYTES",
            "_POLARS_STAGE_LIMIT",
            "_XML_STAGE_THRESHOLD_BYTES",
        )
    }
    for name, value in overrides.items():
        setattr(reader_mod, name, value)

    def restore():
        for name, value in saved.items():
            setattr(reader_mod, name, value)

    return restore


def test_read_tier_classifies_inputs_by_read_cost():
    """One definition of "large" drives both the read path and the pool size."""
    import core.reader as reader_mod

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        csv_path = root / "feed.csv"
        csv_path.write_bytes(b"x" * 10)
        xml_path = root / "feed.xml"
        xml_path.write_bytes(b"x" * 10)
        # A workbook is always parsed whole: staging it would add a copy.
        book = root / "book.xlsx"
        book.write_bytes(b"x" * 10)

        # Nothing is staged at the real thresholds.
        assert reader_mod.read_tier(csv_path) == reader_mod.TIER_IN_MEMORY
        assert reader_mod.read_tier(xml_path) == reader_mod.TIER_IN_MEMORY
        assert reader_mod.read_tier(book) == reader_mod.TIER_IN_MEMORY

        restore = _patch_reader_thresholds(
            _STAGE_THRESHOLD_BYTES=5,
            _POLARS_STAGE_LIMIT=5,
            _XML_STAGE_THRESHOLD_BYTES=5,
        )
        try:
            # 10 bytes: over the staging line and over the streaming line.
            assert reader_mod.read_tier(csv_path) == reader_mod.TIER_STREAMED
            # XML stages through iterparse, which is not the slow path.
            assert reader_mod.read_tier(xml_path) == reader_mod.TIER_STAGED
            assert reader_mod.read_tier(book) == reader_mod.TIER_IN_MEMORY

            reader_mod._STAGE_THRESHOLD_BYTES = 20
            reader_mod._POLARS_STAGE_LIMIT = 1 << 30
            reader_mod._XML_STAGE_THRESHOLD_BYTES = 20
            assert reader_mod.read_tier(csv_path) == reader_mod.TIER_IN_MEMORY
        finally:
            restore()

    # A missing file must not decide anything.
    assert reader_mod.read_tier(Path(tempfile.gettempdir()) / "nope.csv") == (
        reader_mod.TIER_IN_MEMORY
    )


def test_worker_plan_caps_concurrency_for_large_inputs():
    """Staging four big pairs at once multiplies the peak, not the progress."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for side in ("a", "b"):
            (root / side).mkdir()
            for name in ("one.csv", "two.csv"):
                (root / side / name).write_text(
                    "sku,title\n1,x\n", encoding="utf-8"
                )

        def plan(max_workers):
            validator = FastBatchValidator(
                str(root / "a"),
                str(root / "b"),
                "sku",
                [],
                max_workers=max_workers,
                debug=False,
            )
            try:
                return validator._plan_workers()
            finally:
                validator.cleanup()

        # Staging tier: two pairs at a time, whatever was configured.
        restore = _patch_reader_thresholds(
            _STAGE_THRESHOLD_BYTES=0, _POLARS_STAGE_LIMIT=1 << 30
        )
        try:
            assert plan(8)[0] == 2
        finally:
            restore()

        # Streaming tier: one at a time -- the parse is Python-bound.
        restore = _patch_reader_thresholds(
            _STAGE_THRESHOLD_BYTES=0, _POLARS_STAGE_LIMIT=0
        )
        try:
            workers, reason = plan(8)
            assert workers == 1
            assert "streaming" in reason
            # The cap only ever lowers: a single worker stays a single worker.
            assert plan(1)[0] == 1
        finally:
            restore()


def test_worker_plan_keeps_the_setting_for_small_feeds():
    """Ordinary feeds keep the configured count -- that path is unchanged."""
    _ensure_data()
    validator = FastBatchValidator(
        str(SITE_A), str(SITE_B), None, [], max_workers=4, debug=False
    )
    try:
        assert validator._plan_workers() == (4, None)
    finally:
        validator.cleanup()


def test_capped_pool_processes_every_pair_identically():
    """The cap changes how many pairs run at once, not what they report."""
    import core.validator as validator_mod

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for side, bump in (("a", 0), ("b", 1)):
            (root / side).mkdir()
            for i in range(3):
                rows = ["sku,title,price"]
                for sku in range(1, 50):
                    price = 10 + sku % 7 + (bump if sku % 5 == 0 else 0)
                    rows.append(f"{sku},Product {sku},{price}")
                (root / side / f"pair{i}.csv").write_text(
                    "\n".join(rows) + "\n", encoding="utf-8"
                )

        def run(use_cap):
            saved_cap = dict(validator_mod._TIER_WORKER_CAP)
            restore = _patch_reader_thresholds(_STAGE_THRESHOLD_BYTES=0)
            if not use_cap:
                validator_mod._TIER_WORKER_CAP.clear()
            try:
                validator = FastBatchValidator(
                    str(root / "a"),
                    str(root / "b"),
                    "sku",
                    [],
                    max_workers=8,
                    debug=False,
                )
                try:
                    plan = validator._plan_workers()[0]
                    results = validator.validate_all_parallel()
                    return plan, {
                        name: res["summary"]
                        for name, res in results["files"].items()
                    }
                finally:
                    validator.cleanup()
            finally:
                restore()
                validator_mod._TIER_WORKER_CAP.clear()
                validator_mod._TIER_WORKER_CAP.update(saved_cap)

        capped_plan, capped = run(use_cap=True)
        full_plan, full = run(use_cap=False)

    assert (capped_plan, full_plan) == (2, 8)  # the cap is what differs
    assert len(capped) == 3  # no pair is dropped when the pool shrinks
    assert capped == full


# ---------------------------------------------------------------------------
# Temp-directory lifecycle
# ---------------------------------------------------------------------------


def test_discard_removes_everything_it_is_given():
    """Files, directories, nested trees — and it says so."""
    from core import tempdirs

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "tree"
        (root / "nested").mkdir(parents=True)
        (root / "part_00000.parquet").write_bytes(b"x" * 1024)
        (root / "nested" / "diff.csv").write_text("a,b", encoding="utf-8")

        assert tempdirs.discard(root) is True
        assert not root.exists()

        # A second call is a no-op, not an error: the GUI's cleanup closure is
        # invoked from more than one path and must stay idempotent.
        assert tempdirs.discard(root) is True


def test_discard_removes_a_read_only_file():
    """rmtree refuses a read-only file on Windows; the hook clears the flag."""
    import os

    from core import tempdirs

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "ro"
        root.mkdir()
        locked = root / "part_00000.parquet"
        locked.write_bytes(b"x" * 16)
        os.chmod(locked, 0o444)

        assert tempdirs.discard(root) is True
        assert not root.exists()


def test_discard_waits_for_a_handle_to_close():
    """The leak this module exists for: removal must survive a busy file.

    A Python file object on Windows does not grant delete sharing, so the
    first attempt fails exactly like a Parquet part whose mapping outlives the
    reader. The retry loop is what turns that into a deletion.
    """
    import threading

    from core import tempdirs

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "busy"
        root.mkdir()
        busy = root / "diff.csv"
        busy.write_text("sku,column\n1,2\n", encoding="utf-8")

        handle = open(busy, "r", encoding="utf-8")
        released = threading.Event()

        def release():
            released.wait(0.08)
            handle.close()

        thread = threading.Thread(target=release)
        thread.start()
        # First attempt happens immediately and fails; a later one succeeds.
        removed = tempdirs.discard(root)
        released.set()
        thread.join()

        assert removed is True, "discard gave up while the handle was still open"
        assert not root.exists()


def test_sweep_removes_only_stale_own_entries():
    """Fresh directories and other tools' directories are never touched."""
    import os
    import time

    from core import tempdirs

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        stale = root / "feed_stage_stale"
        fresh = root / "feed_validator_diffs_fresh"
        foreign = root / "some_other_tool"
        for path in (stale, fresh, foreign):
            path.mkdir()
            (path / "keep.bin").write_bytes(b"x" * 100)

        # Backdate the stale one two hours; the sweep threshold here is one.
        old = time.time() - 7200
        os.utime(stale, (old, old))

        removed, freed = tempdirs.sweep(min_age_seconds=3600, root=root)

        assert removed == 1, (removed, freed)
        assert freed == 100, freed
        assert not stale.exists()
        assert fresh.exists()  # ours, but in use right now
        assert foreign.exists()  # not ours


def test_created_dirs_are_registered_for_exit_cleanup():
    """Whatever ``make_dir``/``make_file`` creates is tracked until removed."""
    from core import tempdirs

    with tempfile.TemporaryDirectory() as tmp:
        before = set(tempdirs._live)
        workdir = tempdirs.make_dir("feed_stage_")
        fd, tmp_file = tempdirs.make_file("feed_transcoded_", ".csv")
        try:
            assert workdir.parent == Path(tempfile.gettempdir())
            assert {workdir, tmp_file} <= set(tempdirs._live)
            assert set(tempdirs._live) - before == {workdir, tmp_file}
        finally:
            import os

            os.close(fd)
            tempdirs.discard(workdir)
            tempdirs.discard(tmp_file)
        assert not (set(tempdirs._live) & {workdir, tmp_file})


def test_sweep_removes_abandoned_download_sessions_only():
    """A dead session tree goes; a live one and a brand-new one stay.

    The download root is swept by a different rule than the staged dirs: it
    cannot use age alone, because a multi-hour download leaves its directory
    mtime behind, so the test is "no files at all, and old".
    """
    import os
    import time

    from core import tempdirs

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        sessions = root / "feed_validator"
        dead = sessions / "run_dead"
        live = sessions / "run_live"
        young = sessions / "run_young"
        for path in (dead, live, young):
            (path / "left").mkdir(parents=True)
            (path / "right").mkdir()
            (path / "left" / "_cache").mkdir()
        (live / "left" / "feed.csv").write_bytes(b"sku|price\n1|2\n")

        old = time.time() - 7200
        os.utime(dead, (old, old))

        removed, _freed = tempdirs.sweep(min_age_seconds=3600, root=root)

        assert removed == 1, removed
        assert not dead.exists()
        assert live.exists()  # has files: a run in progress looks like this
        assert young.exists()  # empty, but only just created
