"""Results panel: seven sub-tabs that render the merged validator output.

Data contract (``render(results)``):

    results['overall']              dict    counters and rates
    results['files']                dict    {display_name: result_dict}
    results['overall_column_stats'] dict
    results['debug_logs']           list    [{time, category, file, message}]
    results['sku_detection_log']    list    [str]
    results['api_log_lines']        list    [str]   (optional; API log)
    results['site1_label']          str     optional
    results['site2_label']          str     optional
    results['site1_path']           str     optional  (full path for tooltips)
    results['site2_path']           str     optional
    results['source']               str     'file' | 'api' | 'manual'

Presentation rules:

  - In the Files table, numbers are right-aligned and set in tabular
    figures, so comma groups line up between rows instead of only agreeing
    at the last digit.
  - Status is a soft pill (``BadgeDelegate``), not a filled cell.
  - The pointer's row is tinted as a whole (``_HoverTable``): the tables have
    no selection, so a row of numbers otherwise has no guide across ten
    columns.
  - With no data the six tabs are replaced by a single placeholder line; an
    empty tab strip at startup read as an unfinished screen.
  - The two sides of the run are named once, in a strip above the Files
    table: the project/site picked in API mode, the folder picked in File
    mode.  Feed URLs cannot supply that -- they carry a host, a tenant token
    and a channel id, none of which is the site -- so the strip reads the
    same ``site1_label`` / ``site2_label`` the Summary and diff tabs use.
    As a column it repeated one value in every row and cost the File column
    230px, which is the width that actually names each pair.
  - Manual-URL runs name no sites (their labels are placeholders), so their
    strip says so; the pasted URLs stay on the File cell's tooltip.

Rendering limits: a run over thousands of files can produce a log with
hundreds of thousands of entries. Feeding all of it to a QPlainTextEdit
allocates a huge document and blocks the UI thread, so the log view is capped
at ``MAX_LOG_LINES`` with an explicit "truncated" banner. The full log is
always present in the exported report.
"""

import csv
from pathlib import Path
from typing import List, Optional, Tuple

from PySide6.QtCore import QEvent, QRect, Qt
from PySide6.QtGui import QColor, QFont, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from .delegates import BadgeDelegate
from .format import format_percent
from .naming import export_stem
from .theme import (
    DANGER,
    PILL_DANGER,
    PILL_SUCCESS,
    PILL_WARNING,
    SUCCESS,
    TEXT_SECONDARY,
    WARNING,
    status_style,
)

DIFF_PREVIEW_LIMIT = 100
MAX_LOG_LINES = 20_000

TAB_SUMMARY = 0

RIGHT = Qt.AlignRight | Qt.AlignVCenter
LEFT = Qt.AlignLeft | Qt.AlignVCenter


def _bold(base: QFont) -> QFont:
    """Bold variant of an existing font.

    A ``QFont`` built with an empty family name leaves the family unset, and
    Qt resolves that to the legacy ``MS Sans Serif`` bitmap face. That face has
    no bold cut, so every paint logs::

        DirectWrite: CreateFontFaceFromHDC() failed ... Family="MS Sans Serif"

    Deriving the bold face from a real font keeps the family and pixel size
    the stylesheet already resolved.
    """
    font = QFont(base)
    font.setBold(True)
    return font


def _tabular(base: QFont) -> QFont:
    """Same face, but with same-width digits.

    Segoe UI defaults to proportional figures, so ``1`` is narrower than ``8``
    and a right-aligned column of ``429,441`` / ``429,439`` / ``429,340`` only
    agrees at its last character -- the comma groups zig-zag.  The OpenType
    ``tnum`` feature keeps every digit the same advance while preserving the
    family, weight and size the stylesheet resolved.
    """
    font = QFont(base)
    # PySide6 parses the tag argument as ``QFont.Tag``; a plain ``"tnum"``
    # string raises a ValueError from the binding in 6.12 despite the stub
    # advertising ``Tag | str``.
    font.setFeature(QFont.Tag("tnum"), 1)
    return font


def _number_cell(
    text: str, alignment=RIGHT, font: Optional[QFont] = None
) -> QTableWidgetItem:
    """Right-aligned cell; the Files table passes its tabular face."""
    item = QTableWidgetItem(text)
    item.setTextAlignment(alignment)
    if font is not None:
        item.setFont(font)
    return item


def _elide(text: str, limit: int) -> str:
    """Trim to ``limit`` characters, marking the cut with an ellipsis."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


# Tooltip cap for a missing-column list. A feed with hundreds of one-sided
# columns would otherwise overflow the tooltip into an unreadable wall.
MAX_TOOLTIP_CHARS = 1000

# Longest "site1 ↔ site2" printed in the Files caption. A QLabel does not
# elide: an 80-character pair of "Project / Site" labels would raise the
# panel's minimum width and push the Files table's own columns. The full
# labels stay on the caption's tooltip.
MAX_CAPTION_CHARS = 96

# Width of the SKU column / error column. A failed pair puts an HTTP error
# with the full feed URL in that cell; content sizing let one such string
# claim ~470px, pushing the last columns past the right edge. The cell elides
# and the tooltip keeps the full message.
ERROR_COLUMN_WIDTH = 240

# Floor for the File column. It carries the pair ordinal and both feed names,
# i.e. the identity of the row. As a Stretch section Qt shrinks it to the
# header's minimum once the fixed columns overflow, which leaves every row as
# the same elided stub. Below this width a horizontal scrollbar is the better
# trade: the table still reads.
MIN_FILE_COLUMN_WIDTH = 320

# Row tint under the pointer. The tables have no selection (a click would make
# one row permanently louder than a run's actual result), so without this the
# eye crossing ten columns of `429,441` / `429,439` has nothing to hold on to.
# Light enough to sit under both banding shades: #ffffff rows and #fbfcfd
# alternate rows.
ROW_HOVER_COLOR = "#f1f5f9"

# status -> (pill label, background, foreground) for the Files table.
FILE_BADGES = {
    "success": ("Compared", PILL_SUCCESS, SUCCESS),
    "skipped": ("Skipped", PILL_WARNING, WARNING),
    "download_failed": ("Download Failed", PILL_DANGER, DANGER),
    "error": ("Failed", PILL_DANGER, DANGER),
}


def _file_badge(status: str) -> Tuple[str, str, str]:
    """Pill payload for a pair status, defaulting to the failure style."""
    return FILE_BADGES.get(status, FILE_BADGES["error"])


def _missing_columns_tooltip(only_f1: list, only_f2: list) -> str:
    """Build a tooltip listing one-sided columns, truncated if very large."""
    lines: List[str] = []
    if only_f1:
        lines.append("Only in Baseline:")
        lines.append(", ".join(only_f1))
    if only_f2:
        if lines:
            lines.append("")
        lines.append("Only in Comparison:")
        lines.append(", ".join(only_f2))
    text = "\n".join(lines)
    return _elide(text, MAX_TOOLTIP_CHARS)


def _split_shared_project(left: str, right: str) -> Tuple[str, str]:
    """Drop a project prefix both API labels share.

    API labels are ``Project / Site``.  ``Proj A / vidaXL NL`` against
    ``Proj A / Amazon NL`` differs only after the slash, so repeating the
    project in both halves pushes the site names -- the part being compared
    -- toward the elided end of the cell.
    """
    left_project, left_sep, left_site = left.partition(" / ")
    right_project, right_sep, right_site = right.partition(" / ")
    if left_sep and right_sep and left_project == right_project:
        return left_site, right_site
    return left, right


def _site_pair(results: dict) -> str:
    """``site1 ↔ site2`` for the run, or ``""`` when there is nothing to say.

    Read from the run's site labels rather than the feed URLs: a feed URL
    carries a host, a tenant token and a channel id, and none of those is the
    site the pair was built from.  Empty when a side is unnamed or both name
    the same site; the caption then says so in one phrase instead of printing
    a one-sided gloss.
    """
    left = (results.get("site1_label") or "").strip()
    right = (results.get("site2_label") or "").strip()
    if not left or not right or left == right:
        return ""
    left, right = _split_shared_project(left, right)
    return f"{left} ↔ {right}"


def _site_caption(results: dict) -> str:
    """What the strip above the Files table says about the run's two sides."""
    source = results.get("source", "file")
    left = (results.get("site1_label") or "").strip()
    right = (results.get("site2_label") or "").strip()

    # Manual runs have no site identity to show: both labels are placeholders
    # made up by the URL tab. Their only provenance is the pair of links.
    if source == "manual":
        return "Manual URLs (pasted links)"
    if left and right and left == right:
        return f"{_elide(left, 64)} on both sides"
    return _elide(_site_pair(results), MAX_CAPTION_CHARS) or "—"


def _sites_tooltip(result: dict, site1: str, site2: str, names: bool = True) -> str:
    """Full site labels (when they mean something) plus both feed URLs."""
    lines: List[str] = []
    if names and (site1 or site2):
        if site1 and site2 and site1 == site2:
            lines.append(f"{site1} (both sides)")
        elif site1 and site2:
            lines.append(f"{site1}  ↔  {site2}")
        else:
            lines.append(site1 or site2)
        lines.append("")
    for side, url in (
        ("Baseline", result.get("left_url", "") or ""),
        ("Comparison", result.get("right_url", "") or ""),
    ):
        if url:
            lines.append(f"{side}: {url}")
    return "\n".join(lines).strip()


def _file_tooltip(display_name: str, result: dict) -> str:
    """Pair label plus the two source URLs.

    The Sites column that used to own this text is gone, so every File cell
    carries it; provenance stays one hover away without spending a column.
    """
    lines = [display_name]
    for side, url in (
        ("Baseline", result.get("left_url", "") or ""),
        ("Comparison", result.get("right_url", "") or ""),
    ):
        if url:
            lines.append(f"{side}: {url}")
    return "\n".join(lines)


def _muted_number(text: str = "—", font: Optional[QFont] = None) -> QTableWidgetItem:
    """Right-aligned placeholder for a cell the run never filled."""
    item = _number_cell(text, font=font)
    item.setForeground(QColor(TEXT_SECONDARY))
    return item


class _HoverTable(QTableWidget):
    """A results table that tints the whole row under the pointer.

    Qt's ``QTableWidget::item:hover`` lights one cell. Across ten columns the
    row is the unit being read, so the tint covers the row at the viewport
    level instead: ``paintEvent`` multiplies the row's strip with a very light
    grey after the cells are drawn.

    Setting the items' background role would be the obvious route, but the
    stylesheet's ``QTableWidget::item`` rule replaces the panel painting, so
    the role never reaches the screen. Multiply keeps dark text dark (the row's
    foreground is already near-black) and only pulls the white/banded
    background toward the tint.

    The tables run with ``NoSelection`` -- a clicked row would stay louder
    than the result it describes -- so the hover tint is the only pointer
    feedback a row has.
    """

    def __init__(self, *args):
        super().__init__(*args)
        self._hover_row = -1
        # Move events are delivered to the viewport, and only with tracking
        # enabled when no button is down.
        self.viewport().setMouseTracking(True)

    def hover_row(self) -> int:
        return self._hover_row

    def set_hover_row(self, row: int) -> None:
        """Move the tint to ``row``; ``-1`` clears it."""
        if not 0 <= row < self.rowCount():
            row = -1
        if row == self._hover_row:
            return
        previous, self._hover_row = self._hover_row, row
        # Repaint the two rows that changed rather than the whole table.
        for target in (previous, row):
            if 0 <= target < self.rowCount():
                rect = self.visualRect(self.model().index(target, 0))
                if rect.isValid():
                    self.viewport().update(
                        0, rect.top(), self.viewport().width(), rect.height()
                    )

    def paintEvent(self, event):
        super().paintEvent(event)
        row = self._hover_row
        if not 0 <= row < self.rowCount():
            return
        rect = self.visualRect(self.model().index(row, 0))
        if not rect.isValid():
            return
        painter = QPainter(self.viewport())
        painter.setCompositionMode(QPainter.CompositionMode_Multiply)
        painter.fillRect(
            QRect(0, rect.top(), self.viewport().width(), rect.height()),
            QColor(ROW_HOVER_COLOR),
        )
        painter.end()

    def mouseMoveEvent(self, event):
        self.set_hover_row(self.rowAt(int(event.position().y())))
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        self.set_hover_row(-1)
        super().leaveEvent(event)


class _FilesTable(_HoverTable):
    """Files table whose File column keeps a readable floor.

    File is the descriptive column: the pair ordinal and both feed names.  As
    a Stretch section Qt shrinks it to the header's minimum as soon as the
    fixed columns overflow, which turns every row into the same elided stub --
    the one column that names the pair becomes the least readable one.  Below
    ``MIN_FILE_COLUMN_WIDTH`` a horizontal scrollbar is the better trade.

    The fit is driven by the viewport's resize rather than the widget's:
    appearing/disappearing scrollbars resize the viewport without resizing
    the table, and those are exactly the transitions that cross the floor.
    """

    def __init__(self, *args):
        super().__init__(*args)
        self.viewport().installEventFilter(self)

    def eventFilter(self, watched, event):
        if watched is self.viewport() and event.type() == QEvent.Type.Resize:
            self.fit_file_column()
        return super().eventFilter(watched, event)

    def fit_file_column(self):
        """Stretch File while it can keep the floor, fix it at the floor when not."""
        header = self.horizontalHeader()
        if self.columnCount() < 2:
            return
        other_width = sum(
            self.columnWidth(column)
            for column in range(1, self.columnCount())
            if not self.isColumnHidden(column)
        )
        stretch = QHeaderView.ResizeMode.Stretch
        interactive = QHeaderView.ResizeMode.Interactive
        if self.viewport().width() - other_width >= MIN_FILE_COLUMN_WIDTH:
            if header.sectionResizeMode(0) != stretch:
                header.setSectionResizeMode(0, stretch)
        else:
            if header.sectionResizeMode(0) != interactive:
                header.setSectionResizeMode(0, interactive)
            if self.columnWidth(0) != MIN_FILE_COLUMN_WIDTH:
                self.setColumnWidth(0, MIN_FILE_COLUMN_WIDTH)


class ResultsPanel(QWidget):
    """Renders merged validator results; exposes diff CSV paths for export."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("ResultsPanel")
        self._results: Optional[dict] = None
        self._diff_csv_paths: List[Tuple[str, str, str]] = []
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.placeholder = QLabel(
            "No results yet — choose a mode above and start a run."
        )
        self.placeholder.setObjectName("ResultsPlaceholder")
        self.placeholder.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.placeholder)

        self.tabs = QTabWidget()
        self.tabs.setObjectName("ResultsTabs")

        # Rich text so the key/value pairs align in a proportional font.
        # A monospaced QPlainTextEdit made the summary read like log output.
        self.summary_text = QTextBrowser()
        self.summary_text.setObjectName("SummaryText")
        self.summary_text.setOpenExternalLinks(False)
        self.tabs.addTab(self.summary_text, "Summary")

        # Column rates are aggregated across every pair by default, which made
        # it impossible to tell which files a row belonged to. The scope picker
        # narrows the table to a single pair, where the columns are unambiguous.
        self._rate_scopes: List[Tuple[str, dict, str]] = []
        rate_tab = QWidget()
        rate_layout = QVBoxLayout(rate_tab)
        rate_layout.setContentsMargins(0, 0, 0, 0)
        rate_layout.setSpacing(0)

        scope_bar = QWidget()
        scope_bar.setObjectName("ScopeBar")
        scope_layout = QHBoxLayout(scope_bar)
        scope_layout.setContentsMargins(12, 6, 12, 6)
        scope_layout.setSpacing(8)
        scope_label = QLabel("Showing")
        scope_label.setObjectName("scopeLabel")
        scope_layout.addWidget(scope_label)
        self.rate_scope_combo = QComboBox()
        self.rate_scope_combo.setObjectName("rateScopeCombo")
        self.rate_scope_combo.setMinimumWidth(280)
        self.rate_scope_combo.currentIndexChanged.connect(
            lambda _index: self._apply_rate_scope()
        )
        scope_layout.addWidget(self.rate_scope_combo)
        self.rate_caption = QLabel()
        self.rate_caption.setObjectName("scopeCaption")
        scope_layout.addWidget(self.rate_caption, stretch=1)
        rate_layout.addWidget(scope_bar)

        self.column_table = _HoverTable(0, 10)
        self.column_table.setObjectName("ColumnTable")
        # Header wording: "Status" was vague next to a quality badge, and
        # "Matches/Mismatches/Total" read as the same thing three times.
        self.column_table.setHorizontalHeaderLabels(
            [
                "Column",
                "Quality",
                "Match %",
                "Valid Match %",
                "Matched",
                "Different",
                "Compared",
                "Empty (both)",
                "Empty (one side)",
                "In Pairs",
            ]
        )
        self._configure_table(self.column_table, stretch_column=0)
        # "100.00%" needs more room than the content-driven sizing gave it on
        # a table whose other columns are short.
        rate_header = self.column_table.horizontalHeader()
        rate_header.setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        rate_header.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        self.column_table.setColumnWidth(2, 96)
        self.column_table.setColumnWidth(3, 110)
        self.column_table.setItemDelegateForColumn(1, BadgeDelegate(self.column_table))
        pairs_header = self.column_table.horizontalHeaderItem(9)
        if pairs_header is not None:
            pairs_header.setToolTip(
                "How many pairs contain this column. Only meaningful in the "
                "aggregate view; hidden when a single pair is selected."
            )
        valid_header = self.column_table.horizontalHeaderItem(3)
        if valid_header is not None:
            valid_header.setToolTip(
                "Match percentage excluding rows that are empty on both sides. "
                "A one-sided empty counts as a mismatch."
            )
        rate_layout.addWidget(self.column_table, stretch=1)
        self.tabs.addTab(rate_tab, "Column Match Rates")

        # Log lines are fixed-width columns; wrapping destroys the alignment
        # and makes the timestamps impossible to scan.
        self.log_text = QPlainTextEdit()
        self.log_text.setObjectName("LogText")
        self.log_text.setReadOnly(True)
        self.log_text.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.tabs.addTab(self.log_text, "Debug Log")

        self.sku_log_text = QPlainTextEdit()
        self.sku_log_text.setObjectName("SkuLogText")
        self.sku_log_text.setReadOnly(True)
        self.sku_log_text.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.tabs.addTab(self.sku_log_text, "SKU Detection")

        # The two sides of the run are named once, above the table, not in a
        # column: "vidaXL NL ↔ Amazon NL" is the same string in every row and
        # used to cost the File column 230px while saying nothing per row.
        files_tab = QWidget()
        files_layout = QVBoxLayout(files_tab)
        files_layout.setContentsMargins(0, 0, 0, 0)
        files_layout.setSpacing(0)

        caption_bar = QWidget()
        caption_bar.setObjectName("FilesCaptionBar")
        caption_layout = QHBoxLayout(caption_bar)
        caption_layout.setContentsMargins(12, 6, 12, 6)
        caption_layout.setSpacing(8)
        caption_label = QLabel("Sites")
        caption_label.setObjectName("filesCaptionLabel")
        caption_layout.addWidget(caption_label)
        self.files_caption = QLabel()
        self.files_caption.setObjectName("filesCaptionValue")
        caption_layout.addWidget(self.files_caption, stretch=1)
        caption_hint = QLabel()
        caption_hint.setObjectName("filesCaptionHint")
        self.files_caption_hint = caption_hint
        caption_layout.addWidget(caption_hint)
        files_layout.addWidget(caption_bar)

        self.file_table = _FilesTable(0, 10)
        self.file_table.setObjectName("FileTable")
        # These two columns hold SKUs present on one side only. "Miss F2"
        # read as "F2 is missing"; "Only Baseline" states which side the SKUs
        # are on, and keeps the header order matching the data order.
        #
        # "Only in" / "SKU Column" were dropped to buy the File column the
        # width to name each pair; the full wording is on each header's
        # tooltip, so nothing is lost but the repeated preposition.
        #
        # "File" starts with the pair ordinal ("#1 · feed.csv ↔ feed.csv").
        # The downloader gives both sides the same name, so a table of pairs
        # would otherwise be a column of identical strings, distinguishable
        # only by a suffix at the far right — past where the eye lands.
        self.file_table.setHorizontalHeaderLabels(
            [
                "File",
                "Status",
                "SKU / Error",
                "Baseline Rows",
                "Comparison Rows",
                "Common",
                "Differences",
                "Only Baseline",
                "Only Comparison",
                "Missing",
            ]
        )
        self._configure_table(self.file_table, stretch_column=0)
        self.file_table.setItemDelegateForColumn(1, BadgeDelegate(self.file_table))
        # One HTTP error string can be longer than every numeric column put
        # together; letting it size the column pushed the last three past the
        # right edge. Bounded, elided, with the message on the tooltip.
        self.file_table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.Interactive
        )
        self.file_table.setColumnWidth(2, ERROR_COLUMN_WIDTH)
        error_header = self.file_table.horizontalHeaderItem(2)
        if error_header is not None:
            error_header.setToolTip(
                "The SKU column of a compared pair, or the error/reason for a "
                "pair that failed or was skipped. Long messages are elided; "
                "hover the cell for the full text."
            )
        only_baseline_header = self.file_table.horizontalHeaderItem(7)
        if only_baseline_header is not None:
            only_baseline_header.setToolTip(
                "SKUs present in the baseline feed but not in the comparison "
                "feed. Their columns are listed on the Column Structure tab."
            )
        only_comparison_header = self.file_table.horizontalHeaderItem(8)
        if only_comparison_header is not None:
            only_comparison_header.setToolTip(
                "SKUs present in the comparison feed but not in the baseline "
                "feed. Their columns are listed on the Column Structure tab."
            )
        missing_header = self.file_table.horizontalHeaderItem(9)
        if missing_header is not None:
            missing_header.setToolTip(
                "Columns present on one side only, excluding the SKU column "
                "and excluded columns. The full list is on the Column "
                "Structure tab and in Column_Structure.csv in the report."
            )
        files_layout.addWidget(self.file_table, stretch=1)
        self.tabs.addTab(files_tab, "Files")

        # Columns present on one side only, per pair. The Files tab shows a
        # compact count; this tab holds the full per-column list so a large
        # structural drift (dozens of extra columns) stays readable.
        self.structure_table = _HoverTable(0, 3)
        self.structure_table.setObjectName("StructureTable")
        self.structure_table.setHorizontalHeaderLabels(
            ["File", "Side", "Missing Columns"]
        )
        self._configure_table(self.structure_table, stretch_column=2)
        self.tabs.addTab(self.structure_table, "Column Structure")

        # A caption spells out which side each value column belongs to; the
        # two value columns are otherwise indistinguishable without hovering.
        diff_tab = QWidget()
        diff_layout = QVBoxLayout(diff_tab)
        diff_layout.setContentsMargins(0, 0, 0, 0)
        diff_layout.setSpacing(0)
        # The preview used to mix every pair into one 100-row window, so a
        # first pair with many differences hid all the others. The picker
        # narrows the table (and the row cap) to one pair at a time.
        self._diff_scopes: List[Tuple[str, List[Tuple[str, str]]]] = []
        scope_bar = QWidget()
        scope_bar.setObjectName("ScopeBar")
        scope_layout = QHBoxLayout(scope_bar)
        scope_layout.setContentsMargins(12, 6, 12, 6)
        scope_layout.setSpacing(8)
        scope_label = QLabel("Showing")
        scope_label.setObjectName("scopeLabel")
        scope_layout.addWidget(scope_label)
        self.diff_scope_combo = QComboBox()
        self.diff_scope_combo.setObjectName("diffScopeCombo")
        self.diff_scope_combo.setMinimumWidth(260)
        self.diff_scope_combo.currentIndexChanged.connect(
            lambda _index: self._apply_diff_scope()
        )
        scope_layout.addWidget(self.diff_scope_combo)
        self.diff_scope_note = QLabel()
        self.diff_scope_note.setObjectName("scopeCaption")
        scope_layout.addWidget(self.diff_scope_note)
        self.diff_caption = QLabel()
        self.diff_caption.setObjectName("DiffCaption")
        # Right-aligned so the "Left / Right" legend does not run into the
        # row-count note sitting next to the picker.
        self.diff_caption.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        scope_layout.addWidget(self.diff_caption, stretch=1)
        diff_layout.addWidget(scope_bar)

        self.diff_table = _HoverTable(0, 5)
        self.diff_table.setObjectName("DiffTable")
        self.diff_table.setHorizontalHeaderLabels(
            ["SKU", "Column", "Baseline", "Comparison", "Pair"]
        )
        self._configure_table(self.diff_table, stretch_column=2)
        header = self.diff_table.horizontalHeader()
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        diff_layout.addWidget(self.diff_table, stretch=1)
        self.tabs.addTab(diff_tab, "Differences")

        layout.addWidget(self.tabs)
        self.tabs.setCurrentIndex(TAB_SUMMARY)
        self.tabs.setVisible(False)

    @staticmethod
    def _configure_table(table: QTableWidget, stretch_column: int) -> None:
        """Size columns to their content and stretch the descriptive one."""
        table.verticalHeader().setVisible(False)
        table.verticalHeader().setDefaultSectionSize(28)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.NoSelection)
        table.setWordWrap(False)
        table.setShowGrid(False)
        # Very light banding; dense numeric rows are hard to track otherwise.
        table.setAlternatingRowColors(True)
        header = table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(stretch_column, QHeaderView.ResizeMode.Stretch)
        header.setHighlightSections(False)

    @staticmethod
    def _align_headers(table: QTableWidget, mapping) -> None:
        """Align header text to match its column's cell alignment.

        Qt centres header text by default, which left the "Column" heading
        floating over the middle of a stretched column while its values sat at
        the left edge.
        """
        for column, alignment in mapping.items():
            item = table.horizontalHeaderItem(column)
            if item is not None:
                item.setTextAlignment(alignment)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def render(self, results: dict) -> None:
        self._results = results
        self._diff_csv_paths = []
        # The tables are reused across runs; a tint left on the pointer's row
        # would move to whichever pair lands there next.
        for table in (
            self.column_table,
            self.file_table,
            self.structure_table,
            self.diff_table,
        ):
            table.set_hover_row(-1)
        self._render_summary(results)
        self._render_column_rates(results)
        self._render_logs(results)
        self._render_sku_log(results)
        self._render_files(results)
        self._render_structure(results)
        self._render_diffs(results)
        self.placeholder.setVisible(False)
        self.tabs.setVisible(True)

    def clear(self) -> None:
        self._results = None
        self._diff_csv_paths = []
        self._rate_scopes = []
        self.summary_text.clear()
        self.log_text.clear()
        self.sku_log_text.clear()
        self.rate_scope_combo.blockSignals(True)
        self.rate_scope_combo.clear()
        self.rate_scope_combo.blockSignals(False)
        self.rate_caption.clear()
        self.files_caption.clear()
        self.files_caption.setToolTip("")
        self.files_caption_hint.clear()
        self.diff_caption.clear()
        self.diff_scope_note.clear()
        self._diff_scopes = []
        self.diff_scope_combo.blockSignals(True)
        self.diff_scope_combo.clear()
        self.diff_scope_combo.blockSignals(False)
        self.column_table.clearSpans()
        self.file_table.clearSpans()
        self.structure_table.clearSpans()
        self.diff_table.clearSpans()
        self.column_table.setRowCount(0)
        self.file_table.setRowCount(0)
        self.structure_table.setRowCount(0)
        self.diff_table.setRowCount(0)
        for table in (
            self.column_table,
            self.file_table,
            self.structure_table,
            self.diff_table,
        ):
            table.set_hover_row(-1)
        self.diff_table.setHorizontalHeaderLabels(
            ["SKU", "Column", "Baseline", "Comparison", "Pair"]
        )
        self.tabs.setCurrentIndex(TAB_SUMMARY)
        self.tabs.setVisible(False)
        self.placeholder.setVisible(True)

    def show_render_error(self, traceback_text: str) -> None:
        """Surface a rendering failure instead of raising inside the handler."""
        self.placeholder.setVisible(False)
        self.tabs.setVisible(True)
        self.summary_text.setPlainText(
            "The run completed but the results could not be rendered.\n\n"
            "This is a UI bug. The Debug Log tab holds the traceback, and the "
            "exported report still contains the full data.\n\n" + traceback_text
        )
        self.log_text.setPlainText(traceback_text)
        self.tabs.setCurrentIndex(TAB_SUMMARY)

    def get_diff_paths(self) -> List[Tuple[str, str, str]]:
        """Return [(display_name, diff_csv_path, export_stem), ...] for export.

        The stem is computed here because this is the only place that still has
        the result dict in hand (``pair_id`` plus both file names); the export
        itself only sees the path.
        """
        return list(self._diff_csv_paths)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _show_empty_message(table: QTableWidget, cols: int, message: str) -> None:
        """Render a single centred message row spanning all columns."""
        table.clearSpans()
        table.setRowCount(1)
        # Without this the row keeps the cells from the previous render: the
        # span hides them visually, but they are still there to be read (and
        # reappear the moment a span is cleared).
        table.clearContents()
        item = QTableWidgetItem(message)
        item.setTextAlignment(Qt.AlignCenter)
        item.setForeground(QColor(TEXT_SECONDARY))
        table.setSpan(0, 0, 1, cols)
        table.setItem(0, 0, item)

    # ------------------------------------------------------------------
    # Renderers
    # ------------------------------------------------------------------

    def _render_summary(self, results: dict) -> None:
        overall = results.get("overall", {})
        total_pairs = overall.get("total_pairs", 0)
        success = overall.get("success", 0)
        skipped = overall.get("skipped", 0)
        validation_failed = overall.get("validation_failed", overall.get("failed", 0))
        download_failed = overall.get("download_failed", 0)
        total_skus = overall.get("total_skus", 0)
        total_diffs = overall.get("total_diffs", 0)
        total_missing = overall.get("total_missing", 0)
        avg_rate = overall.get("avg_match_rate", 0)
        avg_valid_rate = overall.get("avg_valid_match_rate")

        source = results.get("source", "file")
        site1 = results.get("site1_label", "") or "—"
        site2 = results.get("site2_label", "") or "—"
        mode_label = {
            "file": "File Mode",
            "api": "API Mode",
            "manual": "Manual URL Mode",
        }.get(source, source)

        def kv(label, value):
            return (
                "<tr>"
                '<td style="color:#667085; padding:3px 24px 3px 0;">{}</td>'
                '<td style="color:#1f2937; padding:3px 0;"><b>{}</b></td>'
                "</tr>"
            ).format(label, value)

        parts = [
            '<div style="font-size:13px;">',
            '<p style="color:#1f2937; font-size:15px; font-weight:600; '
            'margin:0 0 12px 0;">VALIDATION SUMMARY</p>',
            '<table cellspacing="0" cellpadding="0">',
            kv("Mode", mode_label),
        ]
        if source == "file":
            # Name the folders: "Site 1 / Site 2" is meaningless in file mode,
            # and without labels the reader cannot tell the sides apart.
            if site1 != "—":
                parts.append(kv("Baseline folder", site1))
            if site2 != "—":
                parts.append(kv("Comparison folder", site2))
        elif source in ("api", "manual"):
            parts.append(kv("Site 1", site1))
            parts.append(kv("Site 2", site2))
        parts.append("</table>")

        parts.append(
            '<p style="margin:14px 0 4px 0; color:#1f2937;">'
            f"{total_pairs} pairs · {success} compared · {skipped} skipped · "
            f"{download_failed} download failed · "
            f"{validation_failed} validation failed</p>"
        )

        parts.append('<table cellspacing="0" cellpadding="0" style="margin-top:10px;">')
        parts.append(kv("Common SKUs compared", f"{total_skus:,}"))
        parts.append(kv("Differences found", f"{total_diffs:,}"))
        parts.append(kv("Missing SKUs", f"{total_missing:,}"))
        parts.append(kv("Overall match rate", format_percent(avg_rate)))
        parts.append(
            kv(
                "Overall valid match rate",
                format_percent(avg_valid_rate) if avg_valid_rate is not None else "—",
            )
        )
        parts.append("</table>")

        parts.append(
            '<p style="margin-top:18px; color:#98a2b3; font-size:12px;">'
            "Column Match Rates has the per-column detail; Files has per-pair "
            "results and errors.</p>"
        )
        parts.append("</div>")
        self.summary_text.setHtml("".join(parts))

    def _render_column_rates(self, results: dict) -> None:
        overall_stats = results.get("overall_column_stats", {})
        if not isinstance(overall_stats, dict):
            overall_stats = {}

        # Always clear previous spans; otherwise a stale span from an earlier
        # empty-result render collapses the first row of the next non-empty
        # render into a single cell.
        self.column_table.clearSpans()

        self._build_rate_scopes(results, overall_stats)
        if not self._rate_scopes:
            self.rate_scope_combo.blockSignals(True)
            self.rate_scope_combo.clear()
            self.rate_scope_combo.blockSignals(False)
            self.rate_scope_combo.setEnabled(False)
            self.rate_caption.clear()
            self._show_empty_message(
                self.column_table,
                10,
                "No columns compared. All pairs may have failed to download "
                "or share no common columns.",
            )
            return

        self.rate_scope_combo.setEnabled(True)
        self._apply_rate_scope()

    def _build_rate_scopes(self, results: dict, overall_stats: dict) -> None:
        """Fill the scope picker: the aggregate first, then one row per pair."""
        files = results.get("files", {}) or {}
        per_pair = [
            (name, result)
            for name, result in sorted(files.items())
            if result.get("status") == "success" and result.get("column_stats")
        ]

        scopes: List[Tuple[str, dict, str]] = []
        if overall_stats:
            count = len(per_pair)
            caption = (
                f"Aggregated across {count} pair{'' if count == 1 else 's'}"
                if count
                else "Aggregated across all pairs"
            )
            scopes.append(("All pairs", overall_stats, caption))

        for name, result in per_pair:
            stats = result["column_stats"]
            columns = len(stats)
            scopes.append(
                (
                    name,
                    stats,
                    f"{columns} column{'' if columns == 1 else 's'} compared in this pair",
                )
            )

        self._rate_scopes = scopes
        combo = self.rate_scope_combo
        combo.blockSignals(True)
        combo.clear()
        for label, _stats, _caption in scopes:
            combo.addItem(label)
        combo.setCurrentIndex(0)
        # Long file names are elided in the combo; keep the full value reachable.
        for index, (label, _stats, _caption) in enumerate(scopes):
            combo.setItemData(index, label, Qt.ToolTipRole)
        combo.blockSignals(False)

    def _apply_rate_scope(self) -> None:
        """Render the column table for the scope currently chosen."""
        index = self.rate_scope_combo.currentIndex()
        if index < 0 or index >= len(self._rate_scopes):
            return

        label, stats_by_col, caption = self._rate_scopes[index]
        # Index 0 is the aggregate; every other entry is a single pair, where
        # a "Pairs" count is always 1 and would just be noise.
        is_aggregate = index == 0 and label == "All pairs"

        self.rate_caption.setText(caption)
        self.rate_caption.setToolTip(caption)
        self.column_table.setColumnHidden(9, not is_aggregate)

        self._align_headers(
            self.column_table,
            {0: LEFT, 1: Qt.AlignCenter, **{c: RIGHT for c in range(2, 10)}},
        )

        self.column_table.clearSpans()
        sorted_cols = sorted(
            stats_by_col.items(),
            key=lambda kv: kv[1].get("match_rate", 0),
        )
        self.column_table.setRowCount(len(sorted_cols))

        for row, (col, stats) in enumerate(sorted_cols):
            rate = stats.get("match_rate", 0)
            label_text, background, foreground = status_style(
                stats.get("status", "BAD")
            )

            self.column_table.setItem(row, 0, QTableWidgetItem(col))

            badge = QTableWidgetItem(label_text)
            # The delegate paints the pill, but the item's own alignment is
            # kept in sync with the centred header so the two cannot drift if
            # the delegate is ever removed.
            badge.setTextAlignment(Qt.AlignCenter)
            badge.setData(Qt.UserRole, (label_text, background, foreground))
            badge.setToolTip(f"{format_percent(rate, suffix=False)}% match")
            self.column_table.setItem(row, 1, badge)

            rate_item = _number_cell(format_percent(rate))
            rate_item.setForeground(QColor(foreground))
            rate_item.setFont(_bold(self.column_table.font()))
            self.column_table.setItem(row, 2, rate_item)

            valid_rate = stats.get("valid_match_rate")
            if valid_rate is None:
                valid_item = _number_cell("—")
                valid_item.setForeground(QColor(TEXT_SECONDARY))
            else:
                valid_label, valid_bg, valid_fg = status_style(
                    stats.get("valid_status", "BAD")
                )
                valid_item = _number_cell(format_percent(valid_rate))
                valid_item.setForeground(QColor(valid_fg))
                valid_item.setFont(_bold(self.column_table.font()))
                valid_item.setToolTip(
                    f"{format_percent(valid_rate, suffix=False)}% of rows with a value on at least one side"
                )
            self.column_table.setItem(row, 3, valid_item)

            self.column_table.setItem(
                row, 4, _number_cell(f"{stats.get('exact_matches', 0):,}")
            )
            self.column_table.setItem(
                row, 5, _number_cell(f"{stats.get('mismatches', 0):,}")
            )
            self.column_table.setItem(
                row, 6, _number_cell(f"{stats.get('total_compared', 0):,}")
            )
            self.column_table.setItem(
                row, 7, _number_cell(f"{stats.get('both_nan', 0):,}")
            )
            one_side = stats.get("only_file1_nan", 0) + stats.get("only_file2_nan", 0)
            self.column_table.setItem(row, 8, _number_cell(f"{one_side:,}"))

            file_count = stats.get("file_count", 1)
            pairs_item = _number_cell(f"{file_count:,}")
            pairs_item.setToolTip(f"Column present in {file_count} pair(s)")
            self.column_table.setItem(row, 9, pairs_item)

    def _render_logs(self, results: dict) -> None:
        lines: List[str] = []

        api_lines = results.get("api_log_lines") or []
        if api_lines:
            lines.extend(["=" * 110, "API LOG", "=" * 110, ""])
            lines.extend(api_lines)
            lines.append("")

        debug_logs = results.get("debug_logs") or []
        lines.extend(["=" * 110, "DEBUG LOG", "=" * 110, ""])

        shown = debug_logs
        truncated = False
        if len(debug_logs) > MAX_LOG_LINES:
            shown = debug_logs[:MAX_LOG_LINES]
            truncated = True

        for entry in shown:
            time_str = entry.get("time", "")
            category = entry.get("category", "")
            file_name = entry.get("file", "")
            message = entry.get("message", "")
            if len(file_name) > 38:
                file_name = file_name[:35] + "..."
            lines.append(f"{time_str:<14s} [{category:<6s}] {file_name:<40s} {message}")

        if truncated:
            lines.append("")
            lines.append(
                f"... {len(debug_logs) - MAX_LOG_LINES:,} more entries not shown "
                f"(view cap is {MAX_LOG_LINES:,}). The exported report contains "
                f"the complete log."
            )

        lines.append("")
        lines.append("=" * 110)
        log_summary = results.get("log_summary", {})
        if log_summary:
            lines.append(f"LOG SUMMARY: {log_summary}")
        lines.append("=" * 110)

        self.log_text.setPlainText("\n".join(lines))

    def _render_sku_log(self, results: dict) -> None:
        sku_log = results.get("sku_detection_log", [])
        if sku_log:
            shown = sku_log[:MAX_LOG_LINES]
            lines = ["=" * 80, "SKU COLUMN DETECTION LOG", "=" * 80, ""] + list(shown)
            if len(sku_log) > MAX_LOG_LINES:
                lines.append(
                    f"... {len(sku_log) - MAX_LOG_LINES:,} more entries not shown."
                )
            self.sku_log_text.setPlainText("\n".join(lines))
        else:
            self.sku_log_text.setPlainText("(no SKU detection entries)")

    def _render_files(self, results: dict) -> None:
        files = results.get("files", {})
        self.file_table.clearSpans()
        self._render_files_caption(results)

        if not files:
            self._show_empty_message(
                self.file_table,
                self.file_table.columnCount(),
                "No files were processed. This usually means every pair "
                "failed to download.",
            )
            self.file_table.fit_file_column()
            return

        self._align_headers(
            self.file_table,
            {0: LEFT, 1: Qt.AlignCenter, 2: LEFT, **{c: RIGHT for c in range(3, 10)}},
        )
        self.file_table.setRowCount(len(files))

        # The numeric columns share one face so their digits line up; the
        # difference figure is the same face emboldened, not the table's
        # proportional default re-derived from scratch.
        number_font = _tabular(self.file_table.font())
        difference_font = _bold(number_font)

        for row, (display_name, result) in enumerate(files.items()):
            # No Sites column any more, so the File cell carries the pair's
            # two URLs; the caption above the table names the sites.
            name_item = QTableWidgetItem(display_name)
            name_item.setToolTip(_file_tooltip(display_name, result))
            self.file_table.setItem(row, 0, name_item)

            status = result.get("status", "error")
            badge_label, badge_bg, badge_fg = _file_badge(status)
            status_item = QTableWidgetItem(badge_label)
            status_item.setTextAlignment(Qt.AlignCenter)
            status_item.setData(Qt.UserRole, (badge_label, badge_bg, badge_fg))
            detail = result.get("error") or result.get("reason") or ""
            if detail:
                status_item.setToolTip(detail)
            self.file_table.setItem(row, 1, status_item)

            if status == "success":
                sku_col1 = result.get("sku_col1", "") or ""
                sku_col2 = result.get("sku_col2", "") or ""
                sku_info = (
                    sku_col1 if sku_col1 == sku_col2 else f"{sku_col1} / {sku_col2}"
                )
                self.file_table.setItem(row, 2, QTableWidgetItem(sku_info))

                s = result.get("summary", {})
                self.file_table.setItem(
                    row,
                    3,
                    _number_cell(f"{s.get('rows_file1', 0):,}", font=number_font),
                )
                self.file_table.setItem(
                    row,
                    4,
                    _number_cell(f"{s.get('rows_file2', 0):,}", font=number_font),
                )
                self.file_table.setItem(
                    row,
                    5,
                    _number_cell(f"{s.get('common_skus', 0):,}", font=number_font),
                )

                diffs = s.get("total_differences", 0)
                diff_item = _number_cell(f"{diffs:,}", font=number_font)
                if diffs > 0:
                    diff_item.setForeground(QColor(DANGER))
                    diff_item.setFont(difference_font)
                else:
                    # Zero is the good outcome; red is reserved for rows that
                    # actually found differences.
                    diff_item.setForeground(QColor(TEXT_SECONDARY))
                self.file_table.setItem(row, 6, diff_item)

                self.file_table.setItem(
                    row,
                    7,
                    _number_cell(f"{s.get('only_in_file1', 0):,}", font=number_font),
                )
                self.file_table.setItem(
                    row,
                    8,
                    _number_cell(f"{s.get('only_in_file2', 0):,}", font=number_font),
                )

                missing = result.get("missing_columns", {}) or {}
                missing_f1 = missing.get("only_in_file1", []) or []
                missing_f2 = missing.get("only_in_file2", []) or []
                missing_count = len(missing_f1) + len(missing_f2)
                if missing_count:
                    missing_item = _number_cell(f"{missing_count:,}", font=number_font)
                    missing_item.setForeground(QColor(WARNING))
                    tooltip = _missing_columns_tooltip(missing_f1, missing_f2)
                    missing_item.setToolTip(tooltip)
                    self.file_table.setItem(row, 9, missing_item)
                else:
                    self.file_table.setItem(row, 9, _muted_number(font=number_font))

                diff_path = result.get("diff_csv_path")
                if diff_path and Path(diff_path).exists():
                    self._diff_csv_paths.append(
                        (
                            display_name,
                            diff_path,
                            export_stem(
                                display_name,
                                result.get("pair_id", ""),
                                result.get("left_name", ""),
                                result.get("right_name", ""),
                            ),
                        )
                    )
                continue

            # Failed or skipped: the reason sits in the SKU/error column, the
            # numbers are not "0", they were never produced. A muted dash says
            # that without competing with real zeros in the rows above.
            reason_item = QTableWidgetItem(detail)
            reason_item.setForeground(QColor(TEXT_SECONDARY))
            if detail:
                reason_item.setToolTip(detail)
            self.file_table.setItem(row, 2, reason_item)
            for column in range(3, 10):
                self.file_table.setItem(row, column, _muted_number(font=number_font))

        # Row content changes the column widths (ResizeToContents), so the
        # File floor is applied once the table is populated, not only on the
        # next viewport resize.
        self.file_table.fit_file_column()

    def _render_files_caption(self, results: dict) -> None:
        """Name the run's two sides once, above the Files table."""
        site1 = (results.get("site1_label") or "").strip()
        site2 = (results.get("site2_label") or "").strip()
        self.files_caption.setText(_site_caption(results))

        files = results.get("files", {})
        first = next(iter(files.values()), {}) if files else {}
        tooltip = _sites_tooltip(
            first,
            site1,
            site2,
            names=results.get("source", "file") != "manual",
        )
        self.files_caption.setToolTip(tooltip)

        # A local-folder run has no URLs, so promising them would send the
        # user to a tooltip holding only the file name the cell already
        # shows. The hint states what is actually behind the pointer.
        if not files:
            self.files_caption_hint.clear()
        elif any(r.get("left_url") or r.get("right_url") for r in files.values()):
            self.files_caption_hint.setText("Hover a File cell for both URLs")
        else:
            self.files_caption_hint.setText("Hover a File cell for the full name")

    def _render_structure(self, results: dict) -> None:
        """Fill the Column Structure tab with per-pair missing-column lists."""
        files = results.get("files", {})
        self.structure_table.clearSpans()

        rows = []
        for display_name, result in files.items():
            if result.get("status") != "success":
                continue
            missing = result.get("missing_columns", {}) or {}
            f1 = missing.get("only_in_file1", []) or []
            f2 = missing.get("only_in_file2", []) or []
            if f1:
                rows.append((display_name, "Only in Baseline", ", ".join(f1)))
            if f2:
                rows.append((display_name, "Only in Comparison", ", ".join(f2)))

        if not rows:
            self._show_empty_message(
                self.structure_table,
                3,
                "No structural column differences — every compared pair shares "
                "the same column set.",
            )
            return

        self._align_headers(self.structure_table, {0: LEFT, 1: LEFT, 2: LEFT})
        self.structure_table.setRowCount(len(rows))
        for row, (name, side, cols) in enumerate(rows):
            name_item = QTableWidgetItem(name)
            name_item.setToolTip(name)
            self.structure_table.setItem(row, 0, name_item)
            side_item = QTableWidgetItem(side)
            side_item.setForeground(QColor(TEXT_SECONDARY))
            self.structure_table.setItem(row, 1, side_item)
            cols_item = QTableWidgetItem(cols)
            cols_item.setToolTip(cols)
            self.structure_table.setItem(row, 2, cols_item)

    def _render_diffs(self, results: dict) -> None:
        site1_label = results.get("site1_label", "") or "Baseline"
        site2_label = results.get("site2_label", "") or "Comparison"
        site1_path = results.get("site1_path", "") or ""
        site2_path = results.get("site2_path", "") or ""
        self.diff_table.setHorizontalHeaderLabels(
            ["SKU", "Column", site1_label, site2_label, "Pair"]
        )
        self.diff_table.clearSpans()

        # Spell out which side each value column belongs to. With two value
        # columns side by side, a header alone does not say which folder (or
        # which site) it came from once the labels are long enough to elide.
        left = f"Left: {site1_label}" + (f"  ({site1_path})" if site1_path else "")
        right = f"Right: {site2_label}" + (f"  ({site2_path})" if site2_path else "")
        self.diff_caption.setText(f"{_elide(left, 72)}      {_elide(right, 72)}")
        self.diff_caption.setToolTip(f"{left}\n{right}")

        for column, label_text, path in (
            (2, site1_label, site1_path),
            (3, site2_label, site2_path),
        ):
            header_item = self.diff_table.horizontalHeaderItem(column)
            if header_item is not None:
                header_item.setToolTip(f"{label_text}\n{path}" if path else label_text)

        self._diff_scopes = self._build_diff_scopes()
        combo = self.diff_scope_combo
        combo.blockSignals(True)
        combo.clear()
        for label, _paths in self._diff_scopes:
            combo.addItem(label)
        combo.setCurrentIndex(0)
        combo.setEnabled(len(self._diff_scopes) > 1)
        combo.blockSignals(False)

        if not self._diff_scopes:
            if results.get("diff_export_enabled") is False:
                message = (
                    "Difference export was turned off for this run. "
                    "Tick 'Export Differences' before starting to "
                    "get the per-cell detail."
                )
            else:
                message = "No cell-level differences to preview."
            self._show_empty_message(self.diff_table, 5, message)
            return

        self._apply_diff_scope()

    def _build_diff_scopes(self) -> List[Tuple[str, List[Tuple[str, str, str]]]]:
        """The aggregate first, then one entry per pair that has a diff file."""
        if not self._diff_csv_paths:
            return []
        scopes: List[Tuple[str, List[Tuple[str, str, str]]]] = []
        if len(self._diff_csv_paths) > 1:
            scopes.append(("All pairs", list(self._diff_csv_paths)))
        for display_name, diff_path, stem in self._diff_csv_paths:
            scopes.append((display_name, [(display_name, diff_path, stem)]))
        return scopes

    def _apply_diff_scope(self) -> None:
        """Render the preview for the selected scope, capped per scope."""
        index = self.diff_scope_combo.currentIndex()
        if index < 0 or index >= len(self._diff_scopes):
            return
        label, paths = self._diff_scopes[index]

        preview_rows: List[List[str]] = []
        for display_name, diff_path, _stem in paths:
            if len(preview_rows) >= DIFF_PREVIEW_LIMIT:
                break
            try:
                with open(diff_path, "r", encoding="utf-8-sig") as f:
                    reader = csv.reader(f)
                    next(reader, None)
                    for row in reader:
                        if len(preview_rows) >= DIFF_PREVIEW_LIMIT:
                            break
                        if len(row) < 4:
                            continue
                        preview_rows.append(
                            [row[0], row[1], row[2], row[3], display_name]
                        )
            except Exception:
                continue

        total = len(paths)
        shown = len(preview_rows)
        if label == "All pairs":
            note = f"first {shown} of up to {DIFF_PREVIEW_LIMIT} rows, {total} pairs"
        else:
            note = f"{shown} of up to {DIFF_PREVIEW_LIMIT} rows from this pair"
        self.diff_scope_note.setText(note)

        if not preview_rows:
            self._show_empty_message(
                self.diff_table, 5, "No cell-level differences in this pair."
            )
            return

        self.diff_table.clearSpans()
        self.diff_table.setRowCount(shown)
        for row_idx, (sku, column, v1, v2, pair_name) in enumerate(preview_rows):
            self.diff_table.setItem(row_idx, 0, QTableWidgetItem(str(sku)))
            self.diff_table.setItem(row_idx, 1, QTableWidgetItem(column))

            item_v1 = QTableWidgetItem(str(v1))
            item_v2 = QTableWidgetItem(str(v2))
            if v1 != v2:
                item_v1.setBackground(QColor("#fdf2f0"))
                item_v2.setBackground(QColor("#eefaf2"))
            self.diff_table.setItem(row_idx, 2, item_v1)
            self.diff_table.setItem(row_idx, 3, item_v2)
            self.diff_table.setItem(row_idx, 4, QTableWidgetItem(pair_name))
