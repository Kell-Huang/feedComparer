"""Data models shared between core and UI layers."""

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional

from .tempdirs import discard


class PairSource(Enum):
    API = "api"
    MANUAL = "manual"


@dataclass
class DownloadPair:
    """A logical (left=baseline, right=comparison) pair to download and diff.

    Contracts:
      - left/right extension must match after download, otherwise the pair
        cannot be matched by FastBatchValidator (filename-intersection based).
      - left_name/right_name should be non-empty; downloader is responsible
        for fallback naming (e.g. ``url_1``). Empty names degrade gracefully
        in display_name rather than being silently rewritten here.
    """

    pair_id: str
    left_name: str
    left_url: str
    right_name: str
    right_url: str

    @property
    def display_name(self) -> str:
        left = self.left_name or f"<{self.left_url}>"
        right = self.right_name or f"<{self.right_url}>"
        return f"{left} vs {right}"

    @property
    def ordinal(self) -> str:
        """The user-facing sequence number: ``#1`` for ``pair_0001``.

        Display only. Every key the pipeline uses stays ``pair_id`` (the
        downloader writes ``pair_0001.csv``) or the filename itself; nothing
        parses this string back. It exists because the downloader deliberately
        gives both sides the same file name, so ``display_name`` reads
        identically for every pair whose feeds share a name -- and an id that
        differs only in its last digits is not something a reader can scan.
        """
        tail = self.pair_id.rsplit("_", 1)[-1]
        return f"#{int(tail)}" if tail.isdigit() else f"#{self.pair_id}"

    @property
    def label(self) -> str:
        """``#1 · feed.csv ↔ feed.csv`` — the ordinal, then both file names.

        This is what the UI shows wherever a pair needs to be identified: the
        ordinal sits at the start of the cell, where a reader's eye lands
        first, instead of being appended as a suffix after two identical
        names. ``display_name`` is kept for the callers that want the bare
        names (log lines written by the downloader).
        """
        left = self.left_name or f"<{self.left_url}>"
        right = self.right_name or f"<{self.right_url}>"
        return f"{self.ordinal} · {left} ↔ {right}"


@dataclass
class DownloadResult:
    """Outcome of downloading one pair.

    Contract:
      - success=True  -> left_path and right_path are non-None, error is empty.
      - success=False -> error is non-empty. left_path / right_path may still
        hold partial results for diagnostics.
      - cancelled=True -> the run was aborted by the user. ``error`` is
        "Cancelled"; callers must not report this as a failure.
    """

    pair: DownloadPair
    success: bool
    error: str = ""
    left_path: Optional[Path] = None
    right_path: Optional[Path] = None
    cancelled: bool = False


@dataclass
class DownloadSession:
    """Aggregated result of downloading all pairs before diffing.

    Contract: ``pairs`` must have unique ``pair_id`` values. Uniqueness is
    enforced by the downloader (which owns id generation), not by this model.
    """

    source: PairSource
    site1_label: str = ""
    site2_label: str = ""
    base_dir: Optional[Path] = None
    pairs: list = field(default_factory=list)  # list[DownloadPair]
    results: list = field(default_factory=list)  # list[DownloadResult]

    @property
    def successful(self) -> list:
        return [r for r in self.results if r.success]

    @property
    def failed(self) -> list:
        """Pairs that genuinely failed. Cancelled pairs are excluded."""
        return [r for r in self.results if not r.success and not r.cancelled]

    @property
    def cancelled(self) -> list:
        return [r for r in self.results if r.cancelled]

    def cleanup(self):
        """Remove the entire run directory tree. Safe to call multiple times.

        The tree holds downloaded feeds, so it is removed through
        ``core.tempdirs.discard``: an HTTP session or a reader can still hold
        one of those files when the user closes the window mid-download, and
        a plain ``rmtree`` would then fail silently. The container directory
        (``<temp>/feed_validator``) is removed too once it is empty, so a
        finished session leaves nothing behind at all.
        """
        if not self.base_dir:
            return
        base = Path(self.base_dir)
        discard(base)
        parent = base.parent
        if parent.name == "feed_validator" and not base.exists():
            try:
                parent.rmdir()  # only succeeds when no other run is present
            except OSError:
                pass
