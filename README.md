# feedComparer

Desktop tool for comparing feeds between two sources. It downloads
(or reads from disk) two versions of each feed, aligns them by SKU, and reports
cell-level differences per column. CSV, Excel (`.xlsx` / `.xls`), XML and ZIP
archives of those are supported.

## Install

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows
pip install -r requirements.txt
```

`fastexcel` is required for Excel — `polars.read_excel` cannot open a workbook
without it.

## Run

```bash
python main.py
```

| Mode | Input |
|---|---|
| **File** | Two local folders; files with matching names are compared |
| **API** | Projects / sites / channels from the platform API, paired manually; each side may live under a different project |
| **Manual URL** | Two pasted URL lists, paired by position |

SKU column, compare columns, exclusions and flags live on the **Settings** tab:
one configuration shared by all three modes, recapped in the action bar. API
credentials live in `platform_config.json` (`auth_token`, `base_url`,
`verify_ssl`, `download_timeout`). That file is git-ignored (it holds a real
token); copy `platform_config.example.json` to `platform_config.json` and fill
in your token there.

## How a run works

Download (API / Manual) → validate → report. Pairs are fetched concurrently and
de-duplicated by URL, the format is detected from the payload rather than the
URL suffix, and each pair is aligned on a normalized SKU key before every
common column is diffed. Results render into seven tabs and a ZIP report is
written to `reports/`. Runs are cancellable; in-flight requests abort at the
next 256 KB chunk.

## Structure

```
main.py              entry point: palette, stylesheet, exception hook
core/                business logic, no Qt imports
  reader.py          CSV / Excel / XML / ZIP readers
  validator.py       discover → read → align → diff → aggregate
  stats.py           column-level diff engine
  downloader.py      concurrent downloader with byte-level progress
  normalizer.py      SKU normalization
  sku_detector.py    SKU column auto-detection
  tempdirs.py        temp directory lifecycle (create / remove / sweep)
  models.py progress.py logger.py
ui/                  PySide6 widgets
  main_window.py     window, tabs, action bar, export
  results_panel.py   seven result tabs (incl. column-structure diff)
  file_mode_tab.py api_mode_tab.py manual_url_tab.py
  config_widget.py   column configuration (Settings tab)
  pairing_canvas.py  drag-to-pair map for manual mode
  workers.py         QThread workers
  dialogs.py icons.py theme.py delegates.py pair_status.py layout_utils.py
styles/main.qss      stylesheet
assets/              app icon (svg / ico / png) + stylesheet SVGs
tools/make_icon.py   rebuilds the .ico from assets/app_icon.svg
tests/               test suites + fixture generator
```

## Tests

```bash
python tests/run_tests.py           # everything (~20s)
python tests/run_tests.py scale     # one suite: core, progress, downloader,
                                    #            ui, flow, scale
```

The `scale` suite builds its fixtures at runtime (150k × 20, 40k × 119, 40
pairs, 10k XML items, 15k Excel rows, 80k rows in a ZIP) and deletes them on
exit. Diff counts are asserted exactly, not just "something was found".

## Formatting

`isort . && black .` — both read `pyproject.toml`, so pass no flags and set none
in your editor.

## Notes

- CSV and XML are read as **strings** on purpose: letting Polars infer types
  turns `N/A` in a mostly-numeric column into `null`, which hides a real
  difference.
- Values are compared case-sensitively; the "Case Sensitive" toggle applies to
  SKU matching.
- Columns present on one side only are surfaced as a structure difference (the
  "Missing" column, the "Column Structure" tab, and `Column_Structure.csv` in
  the report), excluding the SKU column, the internal alignment key, and
  excluded keywords.
- Excluded column keywords default to `stock, price`, editable on the Settings
  tab; changes apply to the next run, not to one in flight.

## How a pair is named

Both sides of a downloaded pair are staged under the same file name — that is
what lets the validator pair them by filename intersection — and the name is
the internal id (`pair_0001.csv`). The id is the key, so it never appears as a
label:

| Where | Shows |
|---|---|
| Pairing map / table | `1 · feed.csv` per node, and `feed.csv · eu.example.com` in the table |
| Results `File` column | `#1 · feed.csv ↔ feed.csv` — the ordinal first |
| Results `Sites` strip | `vidaXL NL ↔ Amazon NL` — the two sites (API) or folders (File mode), shown once above the Files table; manual URLs say so there |
| Debug log column | `#1 · feed.csv ↔ feed.csv`, not `pair_0001.csv` |
| Report | the same labels in `Files.csv`, `Column_Structure.csv`, `Debug_Log.csv` |
| Report file names | `diff_feed_feed_pair_0001.csv`, `only_baseline_feed_feed_pair_0001.csv` |

Labels stay readable (`#`, `·`, `↔`); file names do not, because a zip member
ends up in a shell, in Excel's formula bar and in a path. Per-pair files
therefore share one ASCII-safe stem — `<kind>_<left>_<right>_<pair_id>.csv` —
with the id last, since it is the only part guaranteed unique:

    diff_feed_feed_pair_0001.csv
    only_baseline_feed_feed_pair_0001.csv
    only_comparison_feed_feed_pair_0001.csv

Fixed files keep `Title_Case` (`Summary.csv`, `Files.csv`, `Column_Structure.csv`).
The ordinal is display only, derived from `pair_id`; the staged filename, the
`pair_id` column and the filename-intersection pairing are unchanged.

## Temporary files

Large feeds are staged to Parquet under `%TEMP%` (one `feed_stage_*` directory
per pair, `feed_validator_diffs_*` for the diff CSVs), and downloads land in
`%TEMP%\feed_validator\run_*`. All of it is removed when a run ends and when the
window closes; a run that was killed before it could clean up is swept at the
next start-up, which removes these directories once they are an hour old.
Nothing outside those names is touched.
