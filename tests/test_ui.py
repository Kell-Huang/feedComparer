"""UI tests running against the offscreen Qt platform.

These cover the wiring that cannot be checked by importing modules: the
results panel actually populating, the export producing the expected archive
members, and the run-state being restored after cancellation.
"""

import atexit
import os
import shutil
import tempfile
import zipfile
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import make_test_data as gen
from PySide6.QtWidgets import QApplication, QScrollArea

from core.validator import FastBatchValidator

DATA = Path(__file__).resolve().parent / "data"
STYLE_PATH = Path(__file__).resolve().parent.parent / "styles" / "main.qss"
_APP = None


def _app():
    global _APP
    if _APP is None:
        _APP = QApplication.instance() or QApplication([])
    return _APP


_TEMP_ROOTS = []


def _temp_root() -> Path:
    """A diff directory that outlives the validator for the whole test run.

    The panel and the exporter both read the diff CSVs back off disk, so
    calling validator.cleanup() inside the helper would delete them before
    they are used.
    """
    root = Path(tempfile.mkdtemp(prefix="feed_ui_test_"))
    _TEMP_ROOTS.append(root)
    atexit.register(shutil.rmtree, root, True)
    return root


def _results():
    _app()
    if not (DATA / gen.SITE_A).exists():
        gen.build(DATA)
    validator = FastBatchValidator(
        str(DATA / gen.SITE_A),
        str(DATA / gen.SITE_B),
        None,
        [],
        exclude_keywords=[],
        temp_diff_dir=_temp_root(),
    )
    results = validator.validate_all_parallel()
    results["cleanup"] = validator.cleanup
    results["site1_label"] = ""
    results["site2_label"] = ""
    results["source"] = "file"
    results["api_log_lines"] = ["log line 1", "log line 2"]
    return results


def test_main_window_builds():
    _app()
    from ui.main_window import MainWindow

    window = MainWindow()
    try:
        assert window.mode_tabs.count() == 4
        assert window.mode_tabs.tabText(window.settings_tab_index) == "Settings"
        assert window.minimumWidth() >= 1000
        assert window.results_panel.tabs.count() == 7
    finally:
        window.close()


def test_mode_tabs_are_scrollable():
    """A short window must scroll, not squeeze the tables to nothing."""
    _app()
    from ui.main_window import MainWindow

    window = MainWindow()
    try:
        for tab in (window.file_tab, window.api_tab, window.manual_tab):
            assert tab.findChild(QScrollArea) is not None, tab.objectName()
        assert window.api_tab.pair_table.minimumHeight() >= 100
        assert window.api_tab.channel_list1.minimumHeight() >= 100
        assert window.manual_tab.url_left_edit.minimumHeight() >= 80
    finally:
        window.close()


def test_config_widget_exposes_exclude_keywords():
    from ui.config_widget import ComparisonConfigWidget

    _app()
    widget = ComparisonConfigWidget(exclude_keywords=["stock", "price"])
    config = widget.get_config()
    assert config["exclude_keywords"] == ["stock", "price"], config
    assert config["workers"] == 4
    assert config["auto_detect"] is True

    # The field is user-editable and drives the run.
    widget.exclude_edit.setText("promo, sale")
    assert widget.get_config()["exclude_keywords"] == ["promo", "sale"]

    widget.exclude_edit.setText("")
    assert widget.get_config()["exclude_keywords"] == []


def test_stylesheet_has_no_nested_rules():
    """A selector inserted after a block's opening brace silently kills it.

    Qt does not warn: it drops the malformed rule and the affected widgets
    fall back to the Fusion defaults, which looks like "the style changed"
    rather than "the stylesheet is broken". QSS has no nesting, so a second
    ``{`` before the closing ``}`` is always a mistake.
    """
    text = STYLE_PATH.read_text(encoding="utf-8")
    depth = 0
    for index, char in enumerate(text):
        if char == "{":
            depth += 1
            assert depth == 1, f"nested rule at offset {index}"
        elif char == "}":
            depth -= 1
            assert depth >= 0, f"unbalanced closing brace at offset {index}"
    assert depth == 0, "unterminated rule"


def test_action_bar_buttons_all_have_a_rule():
    """New action-bar buttons must be styled deliberately, not by accident."""
    text = STYLE_PATH.read_text(encoding="utf-8")
    # The primary button is the plain QPushButton default (blue); every other
    # action-bar button has to be named explicitly or it inherits that blue.
    assert "QPushButton {" in text, "the primary button default is missing"
    for name in ("exportBtn", "clearBtn", "cancelRunBtn", "editConfigBtn"):
        assert f"QPushButton#{name}" in text, name


def test_results_panel_renders_all_tabs():
    from ui.results_panel import ResultsPanel

    _app()
    results = _results()
    panel = ResultsPanel()
    panel.render(results)

    assert panel.column_table.rowCount() > 0
    assert panel.file_table.rowCount() == len(results["files"])
    assert panel.diff_table.rowCount() > 0
    assert "VALIDATION SUMMARY" in panel.summary_text.toPlainText()
    assert "DEBUG LOG" in panel.log_text.toPlainText()
    assert panel.get_diff_paths(), "diff CSVs should be discoverable"


def _site_row(left_url, right_url, pair_id="pair_0001"):
    """A merged result dict with the fields the Files tab reads."""
    return {
        "status": "success",
        "pair_id": pair_id,
        "left_url": left_url,
        "right_url": right_url,
        "sku_col1": "sku",
        "sku_col2": "sku",
        "summary": {
            "rows_file1": 2,
            "rows_file2": 2,
            "common_skus": 2,
            "total_differences": 0,
            "only_in_file1": 0,
            "only_in_file2": 0,
        },
        "missing_columns": {},
        "column_stats": {},
    }


def test_sites_column_names_the_two_sites_of_the_run():
    """Feed URLs carry channel ids and tenant tokens, never a site name."""
    from ui.results_panel import _site_pair

    # The shared project is not what is being compared; the sites are.
    assert (
        _site_pair(
            {"site1_label": "Proj A / vidaXL NL", "site2_label": "Proj A / Amazon NL"}
        )
        == "vidaXL NL ↔ Amazon NL"
    )

    # Different projects: both prefixes stay, they are part of the identity.
    assert (
        _site_pair(
            {"site1_label": "Proj A / vidaXL NL", "site2_label": "Proj B / Amazon NL"}
        )
        == "Proj A / vidaXL NL ↔ Proj B / Amazon NL"
    )

    # Nothing to compare: one side unnamed, or both naming the same site.
    assert _site_pair({"site1_label": "", "site2_label": "Amazon NL"}) == ""
    assert _site_pair({"site1_label": "Amazon NL"}) == ""
    assert (
        _site_pair(
            {"site1_label": "Proj A / vidaXL NL", "site2_label": "Proj A / vidaXL NL"}
        )
        == ""
    )

    # A site whose own name contains the separator is not mangled when the
    # other side carries no project prefix to share.
    assert _site_pair({"site1_label": "A / B", "site2_label": "C"}) == "A / B ↔ C"


def test_files_caption_names_the_two_sides_once_instead_of_a_column():
    """A per-row repeated site name was costing the File column 230px."""
    from ui.results_panel import ResultsPanel

    _app()
    panel = ResultsPanel()

    files = {
        "#1 · vidaXL_NL_Lingow.csv ↔ AMAZON_NL_PRODUCT_802253.csv": _site_row(
            "https://transport.productsup.io/cf7871c3eb59dc3fd0e5/channel/404002/"
            "vidaXL_NL_Lingow.csv",
            "https://transport.productsup.io/0e8ae4657f5c4baf8c10/channel/802253/"
            "AMAZON_NL_PRODUCT_802253.csv",
        )
    }

    panel.render(
        {
            "files": files,
            "overall": {},
            "source": "api",
            "site1_label": "Proj A / vidaXL NL",
            "site2_label": "Proj A / Amazon NL",
        }
    )
    headers = [panel.file_table.horizontalHeaderItem(c).text() for c in range(10)]
    assert "Sites" not in headers, headers
    assert panel.file_table.columnCount() == 10
    assert panel.files_caption.text() == "vidaXL NL ↔ Amazon NL"
    # Full labels and both URLs live on the caption, which is one line.
    tooltip = panel.files_caption.toolTip()
    assert "Proj A / vidaXL NL" in tooltip, tooltip
    assert "404002/vidaXL_NL_Lingow.csv" in tooltip, tooltip
    assert panel.files_caption_hint.text() == "Hover a File cell for both URLs"
    # The File cell carries the URLs too: no column owns them any more.
    assert "802253/AMAZON_NL_PRODUCT_802253.csv" in panel.file_table.item(
        0, 0
    ).toolTip()

    # File mode: the two sides are folders, and that is what the caption says.
    panel.render(
        {
            "files": files,
            "overall": {},
            "source": "file",
            "site1_label": "2026-12-01",
            "site2_label": "2026-12-08",
        }
    )
    assert panel.files_caption.text() == "2026-12-01 ↔ 2026-12-08"

    # One site on both sides: a phrase, not a one-sided pair.
    panel.render(
        {
            "files": files,
            "overall": {},
            "source": "api",
            "site1_label": "Proj A / vidaXL NL",
            "site2_label": "Proj A / vidaXL NL",
        }
    )
    assert panel.files_caption.text() == "Proj A / vidaXL NL on both sides"

    # And a later run must replace the caption (stale state).
    panel.render(
        {
            "files": files,
            "overall": {},
            "source": "api",
            "site1_label": "Proj A / vidaXL NL",
            "site2_label": "Proj A / Amazon NL",
        }
    )
    assert panel.files_caption.text() == "vidaXL NL ↔ Amazon NL"
    panel.deleteLater()


def test_files_caption_elides_a_very_long_pair_without_widening_the_panel():
    """A QLabel does not elide by itself; a 120-character pair would set the width."""
    from ui.results_panel import MAX_CAPTION_CHARS, ResultsPanel

    _app()
    panel = ResultsPanel()
    left = "Distribution Project Northern Europe / vidaXL Netherlands"
    right = "Distribution Project Southern Europe / Amazon Netherlands"
    panel.render(
        {
            "files": {
                "#1 · a.csv ↔ b.csv": _site_row("https://x/a.csv", "https://x/b.csv")
            },
            "overall": {},
            "source": "api",
            "site1_label": left,
            "site2_label": right,
        }
    )
    caption = panel.files_caption.text()
    assert len(caption) <= MAX_CAPTION_CHARS, caption
    assert caption.endswith("…"), caption
    # Nothing is lost: both full labels are one hover away.
    assert left in panel.files_caption.toolTip()
    assert right in panel.files_caption.toolTip()
    panel.deleteLater()


def test_files_caption_hint_does_not_promise_urls_a_local_run_never_had():
    """Local folders carry no URLs; the hint must state what is behind it."""
    from ui.results_panel import ResultsPanel

    _app()
    panel = ResultsPanel()

    row = _site_row("", "")
    panel.render(
        {
            "files": {"#1 · feed_main.csv ↔ feed_main.csv": row},
            "overall": {},
            "source": "file",
            "site1_label": "2026-12-01",
            "site2_label": "2026-12-08",
        }
    )
    assert panel.files_caption_hint.text() == "Hover a File cell for the full name"
    # The File cell tooltip still explains the row, just without links.
    assert panel.file_table.item(0, 0).toolTip().startswith("#1 · ")

    # Nothing rendered: an instruction over an empty table is noise.
    panel.render({"files": {}, "overall": {}, "source": "file"})
    assert panel.files_caption_hint.text() == ""
    panel.deleteLater()


def test_files_caption_says_manual_and_keeps_urls_on_the_file_cell():
    """Manual runs know their own URLs; the width is better spent on names."""
    from ui.results_panel import ResultsPanel

    _app()
    panel = ResultsPanel()

    pair = _site_row(
        "https://transport.productsup.io/cf7871c3eb59dc3fd0e5/channel/404002/"
        "vidaXL_NL_Lingow.csv",
        "https://transport.productsup.io/0e8ae4657f5c4baf8c10/channel/802253/"
        "AMAZON_NL_PRODUCT_802253.csv",
    )
    files = {"#1 · vidaXL_NL_Lingow.csv ↔ AMAZON_NL_PRODUCT_802253.csv": pair}

    # Manual labels are placeholders ("Manual Site 1"), so they are never
    # printed -- the caption says where the real provenance lives instead.
    panel.render(
        {
            "files": files,
            "overall": {},
            "source": "manual",
            "site1_label": "Manual Site 1",
            "site2_label": "Manual Site 2",
        }
    )
    assert panel.files_caption.text().startswith("Manual URLs")
    assert "Manual Site" not in panel.files_caption.toolTip()
    # Provenance is not lost: the File cell carries both URLs.
    tooltip = panel.file_table.item(0, 0).toolTip()
    assert "404002/vidaXL_NL_Lingow.csv" in tooltip, tooltip
    assert "802253/AMAZON_NL_PRODUCT_802253.csv" in tooltip, tooltip
    assert tooltip.splitlines()[0].startswith("#1 · "), tooltip
    panel.deleteLater()


def test_files_status_is_a_pill_and_failed_rows_show_placeholders():
    """A failed row is not a row of zeros, and its error is not the loudest text."""
    from PySide6.QtCore import Qt

    from ui.results_panel import ERROR_COLUMN_WIDTH, ResultsPanel

    _app()
    panel = ResultsPanel()

    long_error = (
        "HTTP 404 for https://transport.productsup.io/0e8ae4657f5c4baf8c10/channel/"
        "802253/AMAZON_NL_OUTDOOR.csv"
    )
    files = {
        "#1 · a.csv ↔ b.csv": _site_row("https://x/a.csv", "https://x/b.csv"),
        "#2 · c.csv ↔ d.csv": {
            "status": "download_failed",
            "pair_id": "pair_0002",
            "error": long_error,
        },
    }
    panel.render({"files": files, "overall": {}, "source": "api"})

    compared = panel.file_table.item(0, 1)
    assert compared.text() == "Compared"
    assert compared.data(Qt.UserRole)[0] == "Compared"
    assert compared.textAlignment() & Qt.AlignHCenter

    failed = panel.file_table.item(1, 1)
    assert failed.text() == "Download Failed"
    assert failed.data(Qt.UserRole)[0] == "Download Failed"
    assert failed.toolTip() == long_error

    # Zero differences is the good outcome: muted, not black or red.
    assert panel.file_table.item(0, 6).text() == "0"
    assert panel.file_table.item(0, 6).foreground().color().name() == "#667085"

    # A failed row never produced numbers; a dash says so in every slot.
    for column in range(3, 10):
        item = panel.file_table.item(1, column)
        assert item.text() == "—", (column, item.text())
        assert item.foreground().color().name() == "#667085", column

    # The error keeps its full text for the tooltip and the model; the column
    # is bounded and Qt elides the paint.
    err_item = panel.file_table.item(1, 2)
    assert err_item.text() == long_error
    assert err_item.toolTip() == long_error
    assert err_item.foreground().color().name() == "#667085"
    assert panel.file_table.columnWidth(2) == ERROR_COLUMN_WIDTH
    panel.deleteLater()


def test_files_numbers_are_tabular_and_headers_are_short_with_full_tooltips():
    """Proportional digits cannot align by comma group; long headers cost width."""
    from ui.results_panel import ResultsPanel

    _app()
    panel = ResultsPanel()

    result = _site_row("https://x/a.csv", "https://x/b.csv")
    result["summary"].update(
        rows_file1=429441,
        rows_file2=429439,
        common_skus=429340,
        total_differences=1187,
        only_in_file1=99,
        only_in_file2=97,
    )
    panel.render(
        {"files": {"#1 · a.csv ↔ b.csv": result}, "overall": {}, "source": "api"}
    )

    headers = [panel.file_table.horizontalHeaderItem(c) for c in range(10)]
    assert [header.text() for header in headers[2:]] == [
        "SKU / Error",
        "Baseline Rows",
        "Comparison Rows",
        "Common",
        "Differences",
        "Only Baseline",
        "Only Comparison",
        "Missing",
    ], [header.text() for header in headers]
    # The words dropped from the header stay on its tooltip.
    assert "but not in the comparison" in headers[7].toolTip()
    assert "but not in the baseline" in headers[8].toolTip()

    # Every numeric cell (and the dash placeholders) carries the tabular face.
    from PySide6.QtGui import QFont

    tabular = QFont.Tag("tnum")
    for column in range(3, 10):
        font = panel.file_table.item(0, column).font()
        assert font.isFeatureSet(tabular), column
        assert font.family(), column
    # The bold difference figure keeps both the face and the feature.
    diff_font = panel.file_table.item(0, 6).font()
    assert diff_font.bold()
    assert diff_font.isFeatureSet(tabular)
    panel.deleteLater()


def test_files_table_keeps_the_file_column_readable():
    """File is the row's identity; it must not collapse to an elided stub."""
    from ui.results_panel import ResultsPanel

    app = _app()
    panel = ResultsPanel()
    panel.resize(980, 420)
    panel.show()
    app.processEvents()

    files = {
        f"#1 · vidaXL_NL_Lingow_{i}.csv ↔ AMAZON_NL_PRODUCT_802253.csv": _site_row(
            "https://transport.productsup.io/cf7871/channel/404002/a.csv",
            "https://transport.productsup.io/0e8ae4/channel/802253/b.csv",
        )
        for i in range(3)
    }
    panel.render({"files": files, "overall": {}, "source": "api"})
    app.processEvents()

    assert panel.file_table.columnWidth(0) >= 320
    panel.close()
    panel.deleteLater()


def test_files_hover_tints_the_whole_row_including_the_status_cell():
    """A row, not a cell, is what the eye reads across ten columns.

    Two silent failures are covered here: painting the row through the items'
    background role reaches nothing (the stylesheet's ``QTableWidget::item``
    rule owns the panel), and the pill delegate used to skip the cell
    background entirely, which left the status column as a hole in a tinted
    row.
    """
    from ui.results_panel import ResultsPanel

    app = _app()
    panel = ResultsPanel()
    panel.resize(1200, 360)
    panel.show()
    panel.render(_results())
    app.processEvents()
    panel.tabs.setCurrentIndex(4)
    app.processEvents()

    table = panel.file_table
    assert table.rowCount() >= 3
    header = table.horizontalHeader()

    def sample(image, row, column):
        """A pixel inside the row, to the left of any right-aligned number."""
        rect = table.visualRect(table.model().index(row, 0))
        scale = image.width() / max(table.width(), 1)
        x = header.sectionViewportPosition(column) + 3
        y = header.height() + rect.center().y()
        return image.pixelColor(int(x * scale), int(y * scale)).name()

    plain = table.grab().toImage()
    table.set_hover_row(1)
    app.processEvents()
    hovered = table.grab().toImage()
    # The pill column is the one the delegate paints; the others prove the
    # tint spans the row rather than stopping at the first numeric cell.
    for column in (1, 3, 6):
        assert sample(hovered, 1, column) != sample(plain, 1, column), column
    # Untouched neighbours keep their own banding.
    assert sample(hovered, 0, 3) == sample(plain, 0, 3)
    assert sample(hovered, 2, 3) == sample(plain, 2, 3)

    table.set_hover_row(-1)
    app.processEvents()
    cleared = table.grab().toImage()
    assert sample(cleared, 1, 3) == sample(plain, 1, 3)
    # Out-of-range requests clear instead of sticking to the last row.
    table.set_hover_row(99)
    assert table.hover_row() == -1

    # A new run must not inherit the pointer's row.
    table.set_hover_row(1)
    panel.render(_results())
    assert table.hover_row() == -1

    panel.close()
    panel.deleteLater()


def test_results_panel_handles_empty_results():
    from ui.results_panel import ResultsPanel

    _app()
    panel = ResultsPanel()
    panel.render(
        {
            "files": {},
            "overall": {},
            "overall_column_stats": {},
            "debug_logs": [],
            "sku_detection_log": [],
            "source": "file",
        }
    )
    assert panel.column_table.rowCount() == 1  # single message row
    assert panel.file_table.rowCount() == 1
    assert panel.diff_table.rowCount() == 1
    assert panel.files_caption.text() == "—"
    # Re-rendering real data must clear the spans from the empty state.
    panel.render(_results())
    assert panel.file_table.rowCount() > 1
    # `clear()` resets the caption too, or the next run inherits the old pair.
    panel.clear()
    assert panel.files_caption.text() == ""
    assert panel.files_caption.toolTip() == ""


def test_results_panel_show_render_error_exists():
    """MainWindow calls this on a render failure; it used to not exist."""
    from ui.results_panel import ResultsPanel

    _app()
    panel = ResultsPanel()
    panel.show_render_error("Traceback: boom")
    assert "boom" in panel.summary_text.toPlainText()


def test_export_writes_expected_archive_members():
    _app()
    from ui.main_window import MainWindow

    window = MainWindow()
    try:
        results = _results()
        window._current_results = results
        window.results_panel.render(results)

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "report.zip"
            window._export_to_zip(str(target), results)

            assert target.exists()
            with zipfile.ZipFile(target) as zf:
                names = set(zf.namelist())
                assert "Summary.csv" in names, names
                assert "Files.csv" in names, names
                assert "Column_Match_Rates.csv" in names, names
                assert "Debug_Log.csv" in names, names
                assert any(n.startswith("diff_") for n in names), names

                # Single-sided SKU detail: one file per side, header "SKU",
                # and the body carries the raw (deduplicated) spellings.
                only_base = [n for n in names if n.startswith("only_baseline_")]
                only_comp = [n for n in names if n.startswith("only_comparison_")]
                assert only_base, names
                assert only_comp, names
                base_body = zf.read(only_base[0]).decode("utf-8-sig").splitlines()
                assert base_body[0] == "SKU", base_body[0]
                assert len(base_body) > 1, "single-sided SKU list must not be empty"

                # ...and each file carries the right side. The validator names
                # its sets by where a SKU is *missing*, so the baseline list
                # comes from ``missing_in_file2``; reading those keys by
                # intuition silently swaps the two files.
                from ui.naming import export_stem

                checked = 0
                for display_name, pair in results["files"].items():
                    if pair.get("status") != "success":
                        continue
                    # Same stem for all three per-pair files; these dicts carry
                    # no pair_id, so the stem falls back to the display name.
                    stem = export_stem(display_name)
                    for member, key in (
                        (f"only_baseline_{stem}.csv", "missing_in_file2"),
                        (f"only_comparison_{stem}.csv", "missing_in_file1"),
                    ):
                        if member not in names:
                            continue
                        got = zf.read(member).decode("utf-8-sig").splitlines()[1:]
                        want = [str(s) for s in (pair.get(key) or [])]
                        assert got == want, (member, got[:3], want[:3])
                        checked += 1
                assert checked >= 2, (checked, names)

                diff_name = next(n for n in names if n.startswith("diff_"))
                header = zf.read(diff_name).decode("utf-8-sig").splitlines()[0]
                assert header == "sku,column,Baseline,Comparison", header

                # No display punctuation may reach the file names: ``#``,
                # ``·`` and ``↔`` are legal on NTFS but need quoting in a shell.
                for name in names:
                    assert "#" not in name, name
                    assert "·" not in name, name
                    assert "↔" not in name, name

                summary = zf.read("Summary.csv").decode("utf-8-sig")
                assert "total_pairs" in summary
    finally:
        window.close()


def test_pair_stem_is_compact_ascii_and_unique():
    """``feed_feed_pair_0001``: names first, id last, nothing to quote."""
    from ui.naming import export_stem, pair_stem

    # Both sides are usually called the same thing; keep both, strip the
    # extension once (the caller adds it back).
    assert pair_stem("pair_0001", "feed.csv", "feed.csv") == "feed_feed_pair_0001"
    assert (
        pair_stem("pair_0002", "Baseline Nov.csv", "comparison-nov.csv")
        == "Baseline_Nov_comparison-nov_pair_0002"
    )

    # Display punctuation and directory parts never reach the file name.
    assert pair_stem("pair_0003", "#1 feed.csv", "#2 feed.csv") == (
        "1_feed_2_feed_pair_0003"
    )
    assert pair_stem("pair_0003", "a ↔ b.csv", "c.csv") == "a_b_c_pair_0003"
    assert pair_stem("pair_0004", "C:\\feeds\\nov feed.csv", "") == (
        "nov_feed_pair_0004"
    )

    # No id means the compact form would collide across pairs, so it degrades
    # to the sanitised display name instead of ``..._pair`` for every row.
    assert export_stem("a vs b") == "a_vs_b"

    # Truncation eats the names, never the id.
    long_stem = pair_stem("pair_0005", "x" * 200, "y" * 200)
    assert long_stem.endswith("_pair_0005"), long_stem
    assert len(long_stem) <= 80, len(long_stem)

    # ...and the cap holds even when the id is the absurdly long part: the
    # budget is computed from the tail, it does not just hope for the best.
    for id_length in (3, 9, 40, 71, 200, 500):
        assert len(pair_stem("p" * id_length, "x" * 300, "y" * 300)) <= 80

    # The fallback strips the extension of *both* sides, not just the last,
    # otherwise it hands back a ``diff_...csv.csv``.
    assert export_stem("site_a.csv vs site_b.csv") == "site_a_vs_site_b"


def test_zip_name_folds_the_underscores_a_slash_leaves_behind():
    """``Project A / Amazon EU`` must not become ``Project_A___Amazon_EU``.

    A slash and the spaces on either side are replaced one by one, so the
    separator arrives as three underscores.  Harmless, but it reads like a
    broken name in a save dialog, so the runs are folded.
    """
    from ui.naming import safe_filename

    assert (
        safe_filename("Project A / Amazon EU") == "Project_A_Amazon_EU"
    ), safe_filename("Project A / Amazon EU")
    assert safe_filename("a__b") == "a_b"
    # Still a single underscore where the caller put one on purpose, and the
    # rest of the contract is untouched.
    assert safe_filename("Nov feed.csv") == "Nov_feed.csv"
    assert safe_filename("a:b/c") == "a_b_c"
    assert safe_filename("") == "unnamed"
    assert safe_filename("   ") == "unnamed"
    # Strip here only works on underscores and only on the ends, so a name
    # that is nothing but underscores is the one case it can empty out --
    # hence the fallback above.  Dots are deliberately not filler here.
    assert safe_filename("____") == "unnamed"
    assert safe_filename("...") == "..."
    # Nothing resembling a path separator survives, so a hostile label cannot
    # climb out of the directory the zip is written to.
    assert "/" not in safe_filename("../../etc/passwd")
    assert "\\" not in safe_filename("..\\..\\windows")


def test_export_disambiguates_two_pairs_that_slug_to_the_same_name():
    """A pair without an id is named after its display name, which can collide.

    Without the guard in the exporter the second write lands on the first
    one's file name and that pair silently disappears from the report.
    """
    _app()
    from ui.main_window import MainWindow

    window = MainWindow()
    try:
        diff_csv = _temp_root() / "diff.csv"
        diff_csv.write_text(
            "sku,column,Baseline,Comparison\n1,title,a,b\n", encoding="utf-8"
        )
        results = {
            "files": {
                "a b": {"status": "success", "diff_csv_path": str(diff_csv)},
                "a_b": {"status": "success", "diff_csv_path": str(diff_csv)},
            },
            "overall": {},
            "site1_label": "",
            "site2_label": "",
        }
        window._current_results = results
        window.results_panel.render(results)

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "report.zip"
            window._export_to_zip(str(target), results)
            names = zipfile.ZipFile(target).namelist()

        diffs = sorted(n for n in names if n.startswith("diff_"))
        assert diffs == ["diff_a_b.csv", "diff_a_b_2.csv"], diffs
    finally:
        window.close()


def test_report_names_per_pair_files_by_file_then_pair_id():
    """Every per-pair member shares one stem: ``<kind>_<l>_<r>_<pair_id>.csv``."""
    import re

    _app()
    from ui.main_window import MainWindow

    window = MainWindow()
    try:
        results = _results()
        for number, result in enumerate(results["files"].values(), start=1):
            result["pair_id"] = f"pair_{number:04d}"
            result["left_name"] = result["right_name"] = "feed.csv"
        window._current_results = results
        window.results_panel.render(results)

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "report.zip"
            window._export_to_zip(str(target), results)
            names = set(zipfile.ZipFile(target).namelist())

        diff_re = re.compile(r"^diff_feed_feed_pair_\d{4}\.csv$")
        sku_re = re.compile(r"^only_(baseline|comparison)_feed_feed_pair_\d{4}\.csv$")
        diffs = [n for n in names if n.startswith("diff_")]
        skus = [n for n in names if n.startswith("only_")]
        assert diffs, names
        assert skus, names
        for name in diffs:
            assert diff_re.match(name), name
        for name in skus:
            assert sku_re.match(name), name
    finally:
        window.close()


def test_cancel_restores_ui_state():
    _app()
    from ui.main_window import MainWindow

    window = MainWindow()
    try:
        window._set_all_running(True)
        assert not window.run_btn.isEnabled()

        window._on_cancelled()

        assert window.run_btn.isEnabled()
        assert window.clear_btn.isEnabled()
        assert "Cancelled" in window.status_label.text()
        assert window._current_worker is None
    finally:
        window.close()


def test_config_lives_on_the_settings_tab():
    """One shared config block, on its own tab, out of every mode form."""
    _app()
    from PySide6.QtWidgets import QGroupBox

    from ui.main_window import MainWindow

    window = MainWindow()
    try:
        # No mode tab carries its own copy any more.
        for tab in (window.file_tab, window.api_tab, window.manual_tab):
            assert tab.findChild(QGroupBox, "configGroup") is None, tab.objectName()
        # The file filter is part of the shared config now, so it is always
        # shown rather than toggling as the user switches modes.
        assert not window.settings_widget.filter_combo.isHidden()
        assert window._settings_page.findChild(QGroupBox, "configGroup") is not None
    finally:
        window.close()


def test_settings_tab_cannot_start_a_run():
    """Run is disabled on Settings and the summary says what the config does."""
    _app()
    from ui.main_window import MainWindow

    window = MainWindow()
    try:
        assert window.run_btn.isEnabled()
        window.mode_tabs.setCurrentIndex(window.settings_tab_index)
        assert not window.run_btn.isEnabled()
        assert not window.edit_config_btn.isEnabled()
        assert "SKU:" in window.config_summary.text()

        # Back on a mode tab it is usable again, and Edit is redundant there.
        window.mode_tabs.setCurrentIndex(0)
        assert window.run_btn.isEnabled()
        assert window.edit_config_btn.isEnabled()

        # The summary tracks the live widget, not a stale snapshot.
        window.settings_widget.exclude_edit.setText("promo")
        window.mode_tabs.setCurrentIndex(1)
        assert "promo" in window.config_summary.text()
    finally:
        window.close()


def test_action_bar_always_visible_and_wired():
    """Run/Export/Clear live outside the scrolling tabs and drive the right tab."""
    _app()
    import ui.api_mode_tab as api_mod
    import ui.file_mode_tab as file_mod
    import ui.main_window as mw_mod
    import ui.manual_url_tab as manual_mod

    stubs = (mw_mod, file_mod, api_mod, manual_mod)
    originals = [mod.show_message for mod in stubs]
    for mod in stubs:
        mod.show_message = lambda *args, **kwargs: 0
    try:
        window = mw_mod.MainWindow()
        try:
            # The action bar is a sibling of the tab widget, not inside a
            # scroll area, so it cannot scroll out of view.
            assert window.run_btn.parent() is not None
            assert not window.run_btn.parent().findChild(QScrollArea)

            # Invalid form -> no payload, no crash.
            config = window.settings_widget.get_config()
            assert window.file_tab.build_run_payload(config) is None

            window.file_tab.f1_edit.setText("tests/data/site_a")
            window.file_tab.f2_edit.setText("tests/data/site_b")
            payload = window.file_tab.build_run_payload(config)
            assert payload["mode"] == "file"
            assert payload["config"]["exclude_keywords"] == ["stock", "price"]

            # Label follows the active tab.
            window.mode_tabs.setCurrentIndex(1)
            assert "Download" in window.run_btn.text()
            window.mode_tabs.setCurrentIndex(0)
            assert "Start" in window.run_btn.text()

            # Running disables the shared buttons and restores them after.
            window._set_all_running(True)
            assert not window.run_btn.isEnabled()
            assert not window.clear_btn.isEnabled()
            window._set_all_running(False)
            assert window.run_btn.isEnabled()
            assert window.clear_btn.isEnabled()
        finally:
            window.close()
    finally:
        for mod, original in zip(stubs, originals):
            mod.show_message = original


def test_api_mode_has_two_independent_projects():
    """API mode exposes one project selector per side, with composite labels."""
    _app()
    import ui.api_mode_tab as api_mod
    import ui.main_window as mw_mod

    stubs = (mw_mod, api_mod)
    originals = [mod.show_message for mod in stubs]
    for mod in stubs:
        mod.show_message = lambda *args, **kwargs: 0
    try:
        window = mw_mod.MainWindow()
        tab = window.api_tab
        try:
            # Two independent project selectors, each with a refresh button.
            # The combo is editable (type-to-filter) instead of pairing a
            # separate search box.
            assert tab.project1_combo is not tab.project2_combo
            assert tab.project1_combo.objectName() == "project1Combo"
            assert tab.project2_combo.objectName() == "project2Combo"
            assert tab.project1_combo.isEditable()
            assert tab.project2_combo.isEditable()
            assert tab.project1_combo.completer() is not None

            # Populating side 1 must not touch side 2. The project list is
            # account-global, so both sides share the same source data.
            projects = [{"id": 11, "name": "Alpha"}, {"id": 12, "name": "Beta"}]
            tab._on_projects_received(projects, 1)
            assert tab.project1_combo.count() == 2
            assert tab.project2_combo.count() == 0

            tab._on_projects_received(projects, 2)
            assert tab.project2_combo.count() == 2

            # Selecting a project must not leave stale downstream state, but
            # build_run_payload still reports the composite label.
            tab.project1_combo.setCurrentIndex(0)  # Alpha
            tab.project2_combo.setCurrentIndex(1)  # Beta
            tab._on_sites_received(
                [{"id": 101, "name": "shopA"}], 1
            )
            tab._on_sites_received(
                [{"id": 201, "name": "shopB"}], 2
            )
            tab.site1_combo.setCurrentIndex(0)
            tab.site2_combo.setCurrentIndex(0)

            config = window.settings_widget.get_config()
            # No pairs yet -> payload is None.
            assert tab.build_run_payload(config) is None

            # Add a pair so the payload is valid, then check the labels embed
            # the project name (composite "Project / Site").
            left = {"name": "feed_a", "link": "https://x/a.csv"}
            right = {"name": "feed_b", "link": "https://y/b.csv"}
            tab._append_pair(left, right)
            payload = tab.build_run_payload(config)
            assert payload["mode"] == "api"
            assert payload["site1_label"] == "Alpha / shopA"
            assert payload["site2_label"] == "Beta / shopB"

            # Changing a project clears all pairs (both sides reference
            # channels that no longer exist).
            tab.project1_combo.setCurrentIndex(1)  # Alpha -> Beta
            assert tab._pairs == []
        finally:
            window.close()
    finally:
        for mod, original in zip(stubs, originals):
            mod.show_message = original


def test_api_mode_site_change_cascades_and_filter_unselects():
    """Changing a site clears its channels/pairs; the editable combo keeps its
    full model (filtering is delegated to the QCompleter, not item removal)."""
    _app()
    import ui.api_mode_tab as api_mod
    import ui.main_window as mw_mod

    stubs = (mw_mod, api_mod)
    originals = [mod.show_message for mod in stubs]
    for mod in stubs:
        mod.show_message = lambda *args, **kwargs: 0
    try:
        window = mw_mod.MainWindow()
        tab = window.api_tab
        try:
            projects = [{"id": 11, "name": "Alpha"}]
            tab._on_projects_received(projects, 1)
            tab._on_projects_received(projects, 2)
            tab.project1_combo.setCurrentIndex(0)
            tab.project2_combo.setCurrentIndex(0)

            tab._on_sites_received(
                [{"id": 101, "name": "shopA"}, {"id": 102, "name": "shopC"}], 1
            )
            tab._on_sites_received([{"id": 201, "name": "shopB"}], 2)
            tab.site1_combo.setCurrentIndex(0)
            tab.site2_combo.setCurrentIndex(0)

            # Channels + a pair referencing them.
            ch1 = {"name": "ch1", "link": "https://x/1.csv"}
            ch2 = {"name": "ch2", "link": "https://y/2.csv"}
            tab._channels1 = [ch1]
            tab._channels2 = [ch2]
            tab._populate_channel_list(tab.channel_list1, tab._channels1)
            tab._populate_channel_list(tab.channel_list2, tab._channels2)
            tab._append_pair(ch1, ch2)
            assert len(tab._pairs) == 1

            # Switching site 1 clears its channels and every pair, but leaves
            # site 2's channels intact.
            tab.site1_combo.setCurrentIndex(1)  # shopA -> shopC
            assert tab._pairs == []
            assert tab._channels1 == []
            assert tab.channel_list1.count() == 0
            assert len(tab._channels2) == 1

            # The editable combo keeps the full model; a filter is applied by
            # the QCompleter, not by dropping items from the combo itself.
            tab._on_projects_received(
                [{"id": 11, "name": "Alpha"}, {"id": 12, "name": "Beta"}], 1
            )
            tab.project1_combo.setCurrentIndex(0)  # Alpha selected
            assert tab.project1_combo.count() == 2
            assert tab.project1_combo.currentIndex() == 0
        finally:
            window.close()
    finally:
        for mod, original in zip(stubs, originals):
            mod.show_message = original


def test_api_mode_channel_search_filters_list():
    """The channel search box hides non-matching items without dropping them."""
    _app()
    import ui.api_mode_tab as api_mod
    import ui.main_window as mw_mod

    stubs = (mw_mod, api_mod)
    originals = [mod.show_message for mod in stubs]
    for mod in stubs:
        mod.show_message = lambda *args, **kwargs: 0
    try:
        window = mw_mod.MainWindow()
        tab = window.api_tab
        try:
            channels = [
                {"name": "feed_en", "link": "https://x/en.csv"},
                {"name": "feed_de", "link": "https://x/de.csv"},
                {"name": "feed_fr", "link": "https://x/fr.csv"},
            ]
            tab._channels1 = channels
            tab._populate_channel_list(tab.channel_list1, channels)
            assert tab.channel_list1.count() == 3

            # Filtering hides non-matching items but keeps the full model.
            tab._filter_channels(1, "en")
            visible = [
                i for i in range(tab.channel_list1.count())
                if not tab.channel_list1.item(i).isHidden()
            ]
            assert len(visible) == 1
            assert tab.channel_list1.item(visible[0]).text() == "feed_en"

            # Clearing the filter reveals everything again.
            tab._filter_channels(1, "")
            assert all(
                not tab.channel_list1.item(i).isHidden()
                for i in range(tab.channel_list1.count())
            )
        finally:
            window.close()
    finally:
        for mod, original in zip(stubs, originals):
            mod.show_message = original


class _DummyWorker:
    def __init__(self):
        self.stop_requested = False

    def request_stop(self):
        self.stop_requested = True


def test_pair_table_shows_live_status():
    """The last pairing column turns into a status column while running."""
    _app()
    from PySide6.QtWidgets import QProgressBar

    from core.models import DownloadPair
    from core.progress import PAIR_DONE, PAIR_DOWNLOADING, PAIR_FAILED, PairStatus
    from ui.main_window import MainWindow

    window = MainWindow()
    try:
        tab = window.manual_tab
        tab._pairs = [
            DownloadPair(
                "pair_0001", "a.csv", "http://x/a.csv", "b.csv", "http://x/b.csv"
            ),
            DownloadPair(
                "pair_0002", "c.csv", "http://x/c.csv", "d.csv", "http://x/d.csv"
            ),
        ]
        tab._render_pairs()
        assert tab.pair_table.horizontalHeaderItem(4).text() == ""

        tab.set_running(True)
        assert tab.pair_status.active
        assert tab.pair_table.horizontalHeaderItem(4).text() == "Status"
        assert tab.pair_table.item(0, 4).text() == "Queued"

        tab.update_pair_status(PairStatus(0, PAIR_DOWNLOADING, 0.42, "1 MB / 2 MB"))
        bar = tab.pair_table.cellWidget(0, 4)
        assert bar is not None
        found = bar if isinstance(bar, QProgressBar) else bar.findChild(QProgressBar)
        assert found is not None and found.value() == 42

        tab.update_pair_status(PairStatus(0, PAIR_DONE, 1.0))
        assert "Done" in tab.pair_table.item(0, 4).text()

        tab.update_pair_status(PairStatus(1, PAIR_FAILED, 0.0, "", "HTTP 404"))
        failed_item = tab.pair_table.item(1, 4)
        assert "404" in failed_item.text()
        assert failed_item.toolTip() == "HTTP 404"

        tab.set_running(False)
        assert not tab.pair_status.active
        assert tab.pair_table.horizontalHeaderItem(4).text() == ""
        assert tab.pair_table.cellWidget(0, 4) is not None  # Remove button back
    finally:
        window._current_worker = None
        window.close()


def test_progress_update_drives_bar_and_status():
    _app()
    from core.progress import PHASE_DOWNLOAD, PHASE_VALIDATE, ProgressUpdate
    from ui.main_window import MainWindow

    window = MainWindow()
    try:
        window._on_progress(
            ProgressUpdate(
                PHASE_DOWNLOAD,
                1,
                4,
                "feed_uk.csv vs feed_de.csv",
                0.5,
                "2.4 MB / 4.8 MB",
                base=0.0,
                span=0.6,
            )
        )
        assert window.progress_bar.value() == 30  # 60% * 50%
        text = window.status_label.text()
        assert "1/4" in text and "feed_uk.csv" in text and "2.4 MB" in text

        window._on_progress(
            ProgressUpdate(
                PHASE_VALIDATE,
                5,
                10,
                "feed_main.csv",
                0.5,
                base=0.6,
                span=0.4,
            )
        )
        assert window.progress_bar.value() == 80  # 60% + 40% * 50%
        assert "5/10" in window.status_label.text()
    finally:
        window._current_worker = None
        window.close()


def test_log_does_not_steal_status_while_running():
    """Progress owns the status line during a run; logs only append."""
    _app()
    from ui.main_window import MainWindow

    window = MainWindow()
    try:
        window.status_label.setText("progress text")
        window._current_worker = _DummyWorker()
        window._on_api_log("log line while running")
        assert window.status_label.text() == "progress text"
        assert "log line while running" in window._log_lines

        window._current_worker = None
        window._on_api_log("log line while idle")
        assert window.status_label.text() == "log line while idle"
    finally:
        window._current_worker = None
        window.close()


def test_cancel_button_only_visible_during_run():
    _app()
    from ui.main_window import MainWindow

    window = MainWindow()
    try:
        assert not window.cancel_btn.isVisible()

        window._set_all_running(True)
        assert not window.cancel_btn.isHidden()
        assert window.cancel_btn.isEnabled()

        dummy = _DummyWorker()
        window._current_worker = dummy
        window.cancel_btn.click()
        assert dummy.stop_requested is True
        assert not window.cancel_btn.isEnabled()
        assert "Cancelling" in window.status_label.text()

        window._current_worker = None
        window._set_all_running(False)
        assert window.cancel_btn.isHidden()
    finally:
        window._current_worker = None
        window.close()


def test_no_empty_family_fonts():
    """Guard against fonts with an unset family.

    A QFont built with an empty family name resolves to the legacy
    "MS Sans Serif" bitmap face, which has no bold cut. Qt then logs a
    DirectWrite failure on every paint of that widget.
    """
    root = Path(__file__).resolve().parent.parent
    offenders = []
    for path in sorted(root.joinpath("ui").glob("*.py")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if "QFont('')" in line or 'QFont("")' in line:
                offenders.append(f"{path.name}:{number}")
    assert not offenders, f"empty-family QFont at {offenders}"


def test_channel_destination_url_handles_both_response_shapes():
    """The platform keys feed destinations by id; an older shape used "2".

    Reading only ``feed_destinations["2"]`` left every channel's link empty
    against the current API, so API Mode could not add a single pair — it
    reported "One of the selected channels has no downloadable URL".
    """
    from ui.workers import destination_url

    current = {
        "4711": {
            "destination_id": 12,
            "active": True,
            "urls": ["https://x/channel/321/criteo_de.csv"],
        },
        "4712": {"destination_id": 12, "active": False, "urls": []},
        "4713": {"destination_id": 47, "active": False, "urls": []},
    }
    assert destination_url(current) == "https://x/channel/321/criteo_de.csv"

    # An inactive destination must never be used, even if it has urls.
    assert (
        destination_url({"1": {"active": False, "urls": ["https://x/off.csv"]}}) == ""
    )
    # Active but empty: nothing to download.
    assert destination_url({"1": {"active": True, "urls": []}}) == ""
    # Several active: the first wins.
    assert (
        destination_url(
            {
                "1": {"active": True, "urls": ["https://x/first.csv"]},
                "2": {"active": True, "urls": ["https://x/second.csv"]},
            }
        )
        == "https://x/first.csv"
    )

    # Legacy shape, still accepted.
    assert destination_url({"2": ["https://x/legacy.csv"]}) == "https://x/legacy.csv"
    assert destination_url({"2": "https://x/legacy.csv"}) == "https://x/legacy.csv"
    assert destination_url({}) == ""
    assert destination_url(None) == ""


def test_folder_labels_are_short_and_unambiguous():
    """File mode names the two sides after their folders."""
    from ui.workers import folder_labels

    assert folder_labels("D:/feeds/site_a", "D:/feeds/site_b") == ("site_a", "site_b")
    # Same basename on both sides: prepend the parent so they stay distinct.
    assert folder_labels("D:/old/site_a", "D:/new/site_a") == (
        "old/site_a",
        "new/site_a",
    )
    # Still identical: fall back to the full paths.
    first, second = folder_labels("D:/a/site", "E:/a/site")
    assert first != second


def test_rate_scope_switches_between_aggregate_and_single_pair():
    """The aggregate view cannot name its files; the picker must resolve it."""
    from ui.results_panel import ResultsPanel

    _app()
    results = _results()
    results["site1_label"] = "site_a"
    results["site2_label"] = "site_b"
    panel = ResultsPanel()
    panel.render(results)

    combo = panel.rate_scope_combo
    successful = [
        name
        for name, res in results["files"].items()
        if res.get("status") == "success" and res.get("column_stats")
    ]
    assert combo.count() == 1 + len(successful), combo.count()
    assert combo.itemText(0) == "All pairs"
    assert not panel.column_table.isColumnHidden(9)  # Pairs column visible
    assert "Aggregated across" in panel.rate_caption.text()

    # Pick the first individual pair: its own columns, no Pairs column.
    combo.setCurrentIndex(1)
    assert "compared in this pair" in panel.rate_caption.text()
    assert panel.column_table.isColumnHidden(9)
    pair_stats = results["files"][combo.itemText(1)]["column_stats"]
    assert panel.column_table.rowCount() == len(pair_stats)

    # Back to the aggregate restores the merged row count and the column.
    combo.setCurrentIndex(0)
    assert not panel.column_table.isColumnHidden(9)
    assert panel.column_table.rowCount() == len(results["overall_column_stats"])


def test_diff_preview_names_both_sides():
    """The two value columns must say which folder each side came from."""
    from ui.results_panel import ResultsPanel

    _app()
    results = _results()
    results["site1_label"] = "site_a"
    results["site2_label"] = "site_b"
    results["site1_path"] = "D:/feeds/site_a"
    results["site2_path"] = "D:/feeds/site_b"
    panel = ResultsPanel()
    panel.render(results)

    headers = [panel.diff_table.horizontalHeaderItem(i).text() for i in range(5)]
    assert headers[2] == "site_a", headers
    assert headers[3] == "site_b", headers
    caption = panel.diff_caption.text()
    assert "site_a" in caption and "site_b" in caption
    assert "D:/feeds/site_a" in panel.diff_caption.toolTip()
    assert "D:/feeds/site_b" in panel.diff_caption.toolTip()


def test_clear_resets_scope_picker():
    from ui.results_panel import ResultsPanel

    _app()
    panel = ResultsPanel()
    panel.render(_results())
    assert panel.rate_scope_combo.count() > 0
    panel.clear()
    assert panel.rate_scope_combo.count() == 0
    assert panel.rate_caption.text() == ""
    assert panel.diff_caption.text() == ""


def _stub_manual_modals(module):
    """Silence the modal prompts in the manual tab, returning the originals."""
    originals = (module.show_message, module.show_question)
    module.show_message = lambda *args, **kwargs: 0
    module.show_question = lambda *args, **kwargs: True
    return originals


def _restore_manual_modals(module, originals):
    module.show_message, module.show_question = originals


def _manual_tab_with_pairs(left_text, right_text):
    """Build a manual tab, fill both sides and generate the initial pairing."""
    import ui.manual_url_tab as manual_mod
    from ui.main_window import MainWindow

    originals = _stub_manual_modals(manual_mod)
    window = MainWindow()
    tab = window.manual_tab
    tab.url_left_edit.setPlainText(left_text)
    tab.url_right_edit.setPlainText(right_text)
    tab._on_generate_pairs()
    return window, tab, (manual_mod, originals)


def test_manual_generate_dedupes_urls_and_pairs_by_position():
    _app()
    window, tab, (module, originals) = _manual_tab_with_pairs(
        "https://x/a.csv\nhttps://x/b.csv\nhttps://x/a.csv",
        "https://y/x.csv\nhttps://y/y.csv",
    )
    try:
        assert tab._left_nodes == ["https://x/a.csv", "https://x/b.csv"]
        assert tab._right_nodes == ["https://y/x.csv", "https://y/y.csv"]
        assert tab._links == [(0, 0), (1, 1)]
        assert [p.pair_id for p in tab._pairs] == ["pair_0001", "pair_0002"]
        # Both views render the same model.
        assert tab.canvas.links() == tab._links
        assert tab.pair_table.rowCount() == 2
    finally:
        window.close()
        _restore_manual_modals(module, originals)


def test_manual_view_toggle_swaps_map_and_table():
    _app()
    window, tab, (module, originals) = _manual_tab_with_pairs(
        "https://x/a.csv",
        "https://y/x.csv",
    )
    try:
        # Map is the default editor; the table is hidden but still populated.
        assert not tab.canvas.isHidden()
        assert tab.pair_table.isHidden()
        assert tab.pair_table.rowCount() == 1

        tab.view_table_btn.click()
        assert tab.pair_table.isVisible() or not tab.pair_table.isHidden()
        assert tab.canvas.isHidden()

        tab.view_map_btn.click()
        assert tab.canvas.isHidden() is False
        assert tab.pair_table.isHidden()
    finally:
        window.close()
        _restore_manual_modals(module, originals)


def test_manual_editing_urls_marks_the_map_stale_without_dropping_links():
    _app()
    window, tab, (module, originals) = _manual_tab_with_pairs(
        "https://x/a.csv\nhttps://x/b.csv",
        "https://y/x.csv\nhttps://y/y.csv",
    )
    try:
        assert tab.stale_label.isHidden()

        tab.url_left_edit.setPlainText(
            "https://x/a.csv\nhttps://x/b.csv\nhttps://x/c.csv"
        )
        assert not tab.stale_label.isHidden()
        # The hand-built pairing survives until the user regenerates.
        assert len(tab._pairs) == 2

        tab._on_generate_pairs()
        assert tab.stale_label.isHidden()
        assert len(tab._pairs) == 2  # min(3 left, 2 right)
    finally:
        window.close()
        _restore_manual_modals(module, originals)


def test_manual_remove_row_updates_both_views():
    _app()
    window, tab, (module, originals) = _manual_tab_with_pairs(
        "https://x/a.csv\nhttps://x/b.csv",
        "https://y/x.csv\nhttps://y/y.csv",
    )
    try:
        tab._remove_pair(0)
        assert tab._links == [(1, 1)]
        assert tab.canvas.links() == [(1, 1)]
        assert tab.pair_table.rowCount() == 1
        assert tab._pairs[0].pair_id == "pair_0001"
    finally:
        window.close()
        _restore_manual_modals(module, originals)


def test_manual_canvas_edit_rebuilds_the_pair_list():
    """A drag in the map has to reach the table and the run payload."""
    _app()
    window, tab, (module, originals) = _manual_tab_with_pairs(
        "https://x/a.csv\nhttps://x/b.csv",
        "https://y/x.csv\nhttps://y/y.csv",
    )
    try:
        tab.canvas.links_changed.emit([(0, 1)])
        assert tab._links == [(0, 1)]
        assert len(tab._pairs) == 1
        assert tab._pairs[0].left_name == "a.csv"
        assert tab._pairs[0].right_name == "y.csv"
        assert tab.pair_table.rowCount() == 1
        assert (
            tab.build_run_payload(window.settings_widget.get_config())["pairs"][
                0
            ].right_url
            == "https://y/y.csv"
        )
    finally:
        window.close()
        _restore_manual_modals(module, originals)


def test_message_dialog_uses_badge_and_single_primary_action():
    """The flat dialog replaced QMessageBox, which looked nothing like the app."""
    _app()
    from PySide6.QtWidgets import QLabel, QPushButton

    from ui.dialogs import MessageDialog

    dialog = MessageDialog(None, "Validation Failed", "Something broke.", "error")
    try:
        badge = dialog.findChild(QLabel, "dlgBadgeError")
        assert badge is not None
        assert not badge.pixmap().isNull(), "severity glyph should render"
        assert dialog.findChild(QLabel, "dlgTitle").text() == "Validation Failed"
        assert dialog.findChild(QLabel, "dlgBody").text() == "Something broke."

        primary = dialog.findChildren(QPushButton, "dlgPrimaryBtn")
        assert [b.text() for b in primary] == ["OK"]
        assert not dialog.findChildren(QPushButton, "dlgSecondaryBtn")
        # Fixed width keeps short messages from stretching into a wide banner.
        assert dialog.width() == 440
    finally:
        dialog.deleteLater()


def test_question_dialog_defaults_to_the_safe_button():
    _app()
    from PySide6.QtWidgets import QPushButton

    from ui.dialogs import MessageDialog

    dialog = MessageDialog(
        None,
        "Replace Pairing",
        "Continue?",
        "question",
        [("No", False, True), ("Yes", True, False)],
    )
    try:
        secondary = dialog.findChildren(QPushButton, "dlgSecondaryBtn")
        primary = dialog.findChildren(QPushButton, "dlgPrimaryBtn")
        assert [b.text() for b in secondary] == ["No"]
        assert [b.text() for b in primary] == ["Yes"]
        # Enter must not confirm a destructive action.
        assert secondary[0].isDefault()
        assert not primary[0].isDefault()

        primary[0].click()
        assert dialog.choice == 1
    finally:
        dialog.deleteLater()


def test_app_icon_asset_loads():
    _app()
    from ui.theme import app_icon

    icon = app_icon()
    assert not icon.isNull()
    sizes = {size.width() for size in icon.availableSizes()}
    # The .ico ships every size, so the shell is not downscaling one bitmap.
    assert {16, 32, 256} <= sizes, sizes


def test_match_rate_keeps_two_decimals():
    """99.6% must not read as 100%: that would claim there are no differences."""
    from ui.format import format_percent

    assert format_percent(100) == "100.00%"
    assert format_percent(99.6) == "99.60%"
    assert format_percent(99.999) == "99.99%"  # truncated, never rounded up
    assert format_percent(99.994) == "99.99%"  # truncated, not banker's rounded
    assert format_percent(0.9) == "0.90%"
    assert format_percent(0) == "0.00%"
    assert format_percent(None) == "0.00%"
    assert format_percent(150) == "100.00%"  # clamped
    assert format_percent(-5) == "0.00%"



def test_export_differences_is_a_config_option():
    _app()
    from ui.config_widget import ComparisonConfigWidget

    widget = ComparisonConfigWidget(["stock"])
    assert widget.get_config()["export_diff"] is True  # on by default

    widget.export_diff_check.setChecked(False)
    assert widget.get_config()["export_diff"] is False

    widget.set_running(True)
    assert not widget.export_diff_check.isEnabled()  # locked mid-run
    widget.deleteLater()


def test_differences_tab_explains_a_disabled_export():
    """With the export off there are no files, and the tab has to say why."""
    _app()
    from ui.results_panel import ResultsPanel

    panel = ResultsPanel()
    panel.render(
        {
            "files": {
                "a.csv": {
                    "status": "success",
                    "pair_id": "p1",
                    "summary": {},
                    "column_stats": {"title": {}},
                    "diff_csv_path": "",
                },
            },
            "overall": {
                "total_pairs": 1,
                "success": 1,
                "skipped": 0,
                "total_skus": 1,
                "total_diffs": 0,
                "total_missing": 0,
                "avg_match_rate": 100,
            },
            "overall_column_stats": {},
            "debug_logs": [],
            "sku_detection_log": [],
            "source": "file",
            "diff_export_enabled": False,
        }
    )
    text = panel.diff_table.item(0, 0).text()
    assert "turned off" in text, text
    panel.deleteLater()


def test_differences_tab_says_nothing_to_show_when_export_was_on():
    _app()
    from ui.results_panel import ResultsPanel

    panel = ResultsPanel()
    panel.render(
        {
            "files": {
                "a.csv": {
                    "status": "success",
                    "pair_id": "p1",
                    "summary": {},
                    "column_stats": {},
                    "diff_csv_path": "",
                },
            },
            "overall": {
                "total_pairs": 1,
                "success": 1,
                "skipped": 0,
                "total_skus": 1,
                "total_diffs": 0,
                "total_missing": 0,
                "avg_match_rate": 100,
            },
            "overall_column_stats": {},
            "debug_logs": [],
            "sku_detection_log": [],
            "source": "file",
            "diff_export_enabled": True,
        }
    )
    text = panel.diff_table.item(0, 0).text()
    assert "No cell-level differences" in text, text
    panel.deleteLater()


def _horizontal(alignment) -> str:
    from PySide6.QtCore import Qt

    if alignment & Qt.AlignRight:
        return "right"
    if alignment & Qt.AlignHCenter:
        return "center"
    return "left"


def test_table_headers_align_with_their_cells():
    """Every column heading sits over the same edge as the values below it.

    Qt centres header text unless told otherwise, so a right-aligned number
    column ends up with its heading floating over the middle. Checked for the
    two data tables; the diff table is left-aligned throughout.
    """
    _app()
    from ui.results_panel import ResultsPanel

    panel = ResultsPanel()
    panel.render(_results())

    for name, table in (("rates", panel.column_table), ("files", panel.file_table)):
        assert table.rowCount() > 0, name
        for column in range(table.columnCount()):
            header = table.horizontalHeaderItem(column)
            cell = table.item(0, column)
            if header is None or cell is None:
                continue
            assert _horizontal(header.textAlignment()) == _horizontal(
                cell.textAlignment()
            ), (
                f"{name} column {column} ({header.text()}): header "
                f"{_horizontal(header.textAlignment())} vs cell "
                f"{_horizontal(cell.textAlignment())}"
            )
    panel.deleteLater()


def test_differences_tab_scopes_to_a_single_pair():
    """The preview used to mix every pair into one 100-row window."""
    _app()
    from ui.results_panel import ResultsPanel

    panel = ResultsPanel()
    results = _results()
    panel.render(results)

    combo = panel.diff_scope_combo
    pair_names = [name for name, _path, _stem in panel.get_diff_paths()]
    assert combo.count() == len(pair_names) + 1  # "All pairs" + each
    assert combo.itemText(0) == "All pairs"

    # Every individual scope shows only its own rows. Some pairs have no
    # differences at all, so the assertion is "whatever is shown belongs to
    # this pair", not "something is shown".
    scoped_rows = 0
    for index in range(1, combo.count()):
        combo.setCurrentIndex(index)
        pair = combo.itemText(index)
        shown = {
            panel.diff_table.item(row, 4).text()
            for row in range(panel.diff_table.rowCount())
            if panel.diff_table.item(row, 4) is not None
        }
        assert shown <= {pair}, (pair, shown)
        scoped_rows += panel.diff_table.rowCount()
    assert scoped_rows > 0, "no pair produced any preview rows"
    assert "this pair" in panel.diff_scope_note.text()

    # Back to the aggregate: rows from several pairs again.
    combo.setCurrentIndex(0)
    assert panel.diff_table.rowCount() > 0
    assert "pairs" in panel.diff_scope_note.text()
    panel.deleteLater()


def test_differences_tab_hides_the_picker_for_a_single_pair():
    _app()
    from ui.results_panel import ResultsPanel

    results = _results()
    one_name = next(iter(results["files"]))
    only_one = {
        "files": {one_name: results["files"][one_name]},
        "overall": results["overall"],
        "overall_column_stats": results["overall_column_stats"],
        "debug_logs": [],
        "sku_detection_log": [],
        "source": "file",
        "diff_export_enabled": True,
    }
    panel = ResultsPanel()
    panel.render(only_one)

    # One pair means one scope, and a disabled picker rather than a menu with
    # a single meaningless entry.
    assert panel.diff_scope_combo.count() == 1
    assert not panel.diff_scope_combo.isEnabled()
    panel.deleteLater()


# ---------------------------------------------------------------------------
# Pair labelling
# ---------------------------------------------------------------------------
# The downloader gives both sides of a pair the same file name and stages them
# under an internal id (``pair_0001.csv``). Those two facts are what make a
# multi-pair run hard to read, and fixing them is a display concern only: the
# filenames, the ``pair_id`` and the validator's filename-intersection pairing
# are untouched. These tests pin the display side and, just as importantly,
# pin that the keys underneath did not move.


def _fake_session(count: int, name: str = "feed.csv"):
    """``count`` pairs that all share one file name, as a real run would."""
    from core.models import (
        DownloadPair,
        DownloadResult,
        DownloadSession,
        PairSource,
    )

    pairs, results = [], []
    for n in range(1, count + 1):
        pair = DownloadPair(
            f"pair_{n:04d}",
            name,
            f"https://site{n}.example.com/export/{name}",
            name,
            f"https://other{n}.example.com/export/{name}",
        )
        pairs.append(pair)
        results.append(
            DownloadResult(
                pair=pair,
                success=True,
                left_path=Path(f"left/pair_{n:04d}.csv"),
                right_path=Path(f"right/pair_{n:04d}.csv"),
            )
        )
    return DownloadSession(source=PairSource.MANUAL, pairs=pairs, results=results)


def test_pair_label_leads_with_the_ordinal():
    """``#1`` first: the eye lands on the left edge, not on a suffix."""
    from core.models import DownloadPair

    pair = DownloadPair("pair_0002", "feed.csv", "https://a/x", "feed.csv", "https://b/y")
    assert pair.ordinal == "#2"
    assert pair.label == "#2 · feed.csv ↔ feed.csv"
    # The bare names are still available, and unchanged.
    assert pair.display_name == "feed.csv vs feed.csv"

    # An id that is not of the usual shape still gets a label rather than an
    # exception: the downloader owns id generation, not this property.
    odd = DownloadPair("custom", "a.csv", "u", "b.csv", "v")
    assert odd.ordinal == "#custom"


def test_merge_results_keys_by_label_and_keeps_filenames_intact():
    """Three same-named pairs must be distinguishable, and still pairable."""
    from ui.workers import DownloadAndCompareWorker

    session = _fake_session(3)
    validator_results = {
        "files": {
            f"pair_{n:04d}.csv": {
                "status": "success",
                "summary": {},
                "column_stats": {},
                "debug_logs": [],
            }
            for n in range(1, 4)
        },
        "overall": {"failed": 0},
        "debug_logs": [
            {"time": "10:00:00", "category": "INFO", "file": "pair_0002.csv",
             "message": "START PROCESSING"},
            {"time": "10:00:01", "category": "INFO", "file": "SYSTEM",
             "message": "unchanged"},
        ],
    }

    worker = DownloadAndCompareWorker.__new__(DownloadAndCompareWorker)
    merged = worker._merge_results(validator_results, session)

    labels = list(merged["files"])
    assert labels == [
        "#1 · feed.csv ↔ feed.csv",
        "#2 · feed.csv ↔ feed.csv",
        "#3 · feed.csv ↔ feed.csv",
    ], labels
    # No internal id is smuggled into the visible name, and no suffix is
    # needed to make it unique.
    assert not any("pair_000" in label for label in labels), labels
    assert len(set(labels)) == 3

    # The key the pipeline actually uses did not move: results still carry
    # pair_id, and each entry still knows which staged file produced it.
    assert [r["pair_id"] for r in merged["files"].values()] == [
        "pair_0001",
        "pair_0002",
        "pair_0003",
    ]
    assert all(r["left_url"] for r in merged["files"].values())

    # The log column is relabelled too; SYSTEM lines are left alone.
    logs = merged["debug_logs"]
    assert logs[0]["file"] == "#2 · feed.csv ↔ feed.csv", logs[0]
    assert logs[1]["file"] == "SYSTEM", logs[1]


def test_merge_results_is_idempotent_and_leaves_the_payload_alone():
    """``Files.csv`` must not change if the same payload is merged twice.

    The merge used to write its relabelled map back into the validator payload
    (``validator_results["files"] = merged_files``). A second merge then saw
    label keys instead of staged filenames, matched nothing, and exported the
    label as ``Pair_ID`` with no URLs -- a silently different ``Files.csv``.
    """
    from ui.workers import DownloadAndCompareWorker

    session = _fake_session(3)
    validator_results = {
        "files": {
            f"pair_{n:04d}.csv": {"status": "success", "summary": {},
                                  "column_stats": {}}
            for n in range(1, 4)
        },
        "overall": {"failed": 0},
        "debug_logs": [],
    }

    worker = DownloadAndCompareWorker.__new__(DownloadAndCompareWorker)
    first = worker._merge_results(validator_results, session)

    # The payload is an input: its keys still name the staged files.
    assert list(validator_results["files"]) == [
        "pair_0001.csv",
        "pair_0002.csv",
        "pair_0003.csv",
    ], validator_results["files"]

    def rows(merged):
        return [
            (key, r["pair_id"], r["file"], r.get("left_url"), r.get("right_url"))
            for key, r in merged["files"].items()
        ]

    second = worker._merge_results(validator_results, session)
    assert rows(second) == rows(first)
    assert [r["pair_id"] for _, r in second["files"].items()] == [
        "pair_0001",
        "pair_0002",
        "pair_0003",
    ]
    assert all(
        r["left_url"].startswith("https://site") for _, r in second["files"].items()
    )

    # The fallback also holds when a *merged* payload comes back around: its
    # keys are labels, and the id on the row is what recovers the pair.
    again = worker._merge_results(first, session)
    assert rows(again) == rows(first)


def test_report_exports_column_structure_as_one_file():
    """The Column Structure tab travels with the report, as a single CSV."""
    _app()
    from ui.main_window import MainWindow

    window = MainWindow()
    try:
        results = _results()
        window._current_results = results
        window.results_panel.render(results)

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "report.zip"
            window._export_to_zip(str(target), results)

            with zipfile.ZipFile(target) as zf:
                assert "Column_Structure.csv" in zf.namelist(), zf.namelist()
                body = zf.read("Column_Structure.csv").decode("utf-8-sig")
                header = body.splitlines()[0]
                assert header == "File,Pair_ID,Side,Column_Count,Columns", header
    finally:
        window.close()
