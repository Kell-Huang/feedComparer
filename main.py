"""Feed Validator application entry point.

Responsibilities:
  - Initialise the Qt application and global palette.
  - Load the stylesheet from ``styles/main.qss`` (with a safe fallback).
  - Install an excepthook so uncaught exceptions surface on stderr instead
    of silently aborting the Qt event loop.
  - Tune mimalloc (via Polars) to purge on free, before Polars is imported.
  - Sweep temporary directories a previous run could not remove.
  - Show MainWindow.
"""

import os
import sys
import traceback
from pathlib import Path

# Stdlib-only, so importing it here cannot pull Polars in ahead of the
# mimalloc setting above.
from core.tempdirs import sweep

# Polars ships with mimalloc, which keeps freed pages in its arena and hands
# them back to the OS on a timer: 10 s by default. That window is exactly the
# one that hurts here, because a rejected CSV sink attempt is followed at once
# by the slow fallback parse -- so the whole failed-parse buffer (~2 GB on a
# 4.3 GB feed) stays resident for the first 10 s of a 60 s job. Purging on
# every free returns it immediately:
#
#   two-feed 8.9 GB run    peak           after error
#   default                4.58-4.95 GB   2.0 GB for ~10 s, then 350 MB
#   PURGE_DELAY=0          3.19 GB        250 MB within 50 ms   (+4% elapsed)
#
# This has to be set before the first ``import polars``: mimalloc reads it once
# when the extension loads, and Polars is pulled in below through
# ``ui.main_window``. ``setdefault`` keeps an externally chosen value.
os.environ.setdefault("MIMALLOC_PURGE_DELAY", "0")

APP_ROOT = Path(__file__).resolve().parent
STYLE_PATH = APP_ROOT / "styles" / "main.qss"
CONFIG_PATH = APP_ROOT / "platform_config.json"

# Fail with an actionable message instead of a bare ImportError traceback when
# the environment has not been set up yet.
try:
    from PySide6.QtGui import QColor, QPalette
    from PySide6.QtWidgets import QApplication, QMessageBox

    from ui.dialogs import show_message
    from ui.main_window import MainWindow
    from ui.theme import app_icon, load_stylesheet
except ModuleNotFoundError as exc:
    sys.stderr.write(
        f"Missing dependency: {exc.name}\n\n"
        "Install the project requirements first:\n"
        f'    "{sys.executable}" -m pip install -r '
        f"\"{APP_ROOT / 'requirements.txt'}\"\n"
    )
    raise SystemExit(1) from exc


def _install_excepthook() -> None:
    """Route uncaught exceptions to stderr so the GUI stays responsive.

    SystemExit is not routed here: Python's interpreter raises it directly
    out of ``sys.exit()`` without consulting excepthook. KeyboardInterrupt
    is delegated to the default handler so Ctrl+C keeps its usual behaviour.
    """

    def _hook(exc_type, exc_value, exc_tb):
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        sys.stderr.write("Unhandled exception:\n")
        traceback.print_exception(exc_type, exc_value, exc_tb)

    sys.excepthook = _hook


def _build_palette() -> QPalette:
    """Baseline palette. QSS overrides most visuals; palette covers dialogs."""
    role = QPalette.ColorRole
    group = QPalette.ColorGroup
    palette = QPalette()
    palette.setColor(role.Window, QColor("#f0f2f5"))
    palette.setColor(role.WindowText, QColor("#1a1a2e"))
    palette.setColor(role.Base, QColor("#ffffff"))
    palette.setColor(role.AlternateBase, QColor("#fafbfc"))
    palette.setColor(role.Text, QColor("#1a1a2e"))
    palette.setColor(role.Button, QColor("#f0f0f0"))
    palette.setColor(role.ButtonText, QColor("#1a1a2e"))
    palette.setColor(role.Highlight, QColor("#4096ff"))
    palette.setColor(role.HighlightedText, QColor("#ffffff"))
    palette.setColor(group.Disabled, role.Text, QColor("#8c8c8c"))
    palette.setColor(group.Disabled, role.ButtonText, QColor("#8c8c8c"))
    return palette


def _load_stylesheet() -> str:
    """Read main.qss through the theme loader (resolves @ASSETS@).

    Returns an empty string if the file is missing or unreadable, so a broken
    stylesheet degrades to the palette defaults instead of aborting startup.
    """
    if not STYLE_PATH.exists():
        sys.stderr.write(f"Warning: stylesheet not found at {STYLE_PATH}\n")
        return ""
    try:
        return load_stylesheet()
    except Exception as e:
        sys.stderr.write(f"Warning: failed to read stylesheet: {e}\n")
        return ""


def _sweep_temp_dirs() -> None:
    """Clear staged/diff directories a previous run could not remove.

    A run that ends normally removes its own directories, but one that was
    killed -- an abort inside a native library, a forced close, a debugger
    stop -- leaves them behind, and stale Parquet copies of multi-GB feeds are
    worth reclaiming. The sweep only touches entries this application created
    and only once they are hours old, so it can never disturb a run that is
    still in progress.
    """
    try:
        removed, freed = sweep()
    except Exception as e:  # never let housekeeping block start-up
        sys.stderr.write(f"Warning: temp sweep failed: {e}\n")
        return
    if removed:
        sys.stderr.write(
            f"Swept {removed} stale temp dir(s), {freed / 1048576:.1f} MB freed\n"
        )


def main() -> int:
    _install_excepthook()
    _sweep_temp_dirs()

    app = QApplication(sys.argv)
    app.setApplicationName("Feed Validator")
    app.setOrganizationName("Feed Validator")
    app.setStyle("Fusion")
    app.setPalette(_build_palette())
    app.setWindowIcon(app_icon())

    qss = _load_stylesheet()
    if qss:
        app.setStyleSheet(qss)

    if not CONFIG_PATH.exists():
        sys.stderr.write(
            f"Warning: {CONFIG_PATH.name} not found. "
            "API mode will use empty credentials.\n"
        )

    try:
        window = MainWindow()
    except Exception as e:
        traceback.print_exc()
        show_message(
            None,
            "Startup Error",
            f"Failed to initialise the application:\n\n{e}",
            QMessageBox.Critical,
        )
        return 1

    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
