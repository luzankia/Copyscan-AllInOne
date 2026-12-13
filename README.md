# CopyScan - All in One

Automated pipeline for comic, manga and webtoon image folders: integrity check, manual review in the browser, cleanup, renaming, renumbering, `.cbz` compression and final move.

Run it from the **console** or from a **web dashboard**. Works on Windows and Linux (mostly tested on Windows).

---

## Quick start

**1. Install**

```shell
git clone https://github.com/luzankia/Copyscan-AllInOne.git
cd Copyscan-AllInOne
pip install -r requirements.txt
```

* **ImageMagick 7+** (`magick` in your PATH): needed for Step 1 only. If it is missing, you are offered to skip that step.
* **7-Zip** (`7z` or `7za` in your PATH): optional, preferred for Step 7. If it is missing, Python's `zipfile` is offered as a fallback.

**2. Configure**

Copy `config.example.yaml` to `config.yaml` and set your paths. Every key is checked at startup, so a missing or mistyped value stops the run with a clear message.

Optional templates: `exception.example.txt` and `batchexception.example.txt` (Step 8 CSV files), `credit_hashes.example.json` and `credit_banners.example.json` (hash databases, created automatically if absent).

**3. Run**

```shell
python main.py            # console
python main.py --serve    # web dashboard
```

---

## Folder layout

```text
Root/
  └─ Site/
      └─ Serie/
          └─ Chapter/        <- "Leaf" folder
                ├─ 001.jpg
                └─ ...
```

With `--local`, chapters sit directly under the root (`Root/Chapter/`) and Step 8 is skipped.

---

## Two ways to run

### Console

`python main.py` runs the steps in the terminal. Questions are asked in the console, and Step 2 opens its own browser tab.

### Dashboard

`python main.py --serve` (or `python dashboard.py`) starts a web dashboard with three tabs:

* **Run**: options (folders, local mode, steps to run), live progress and log, a list of issues found by each step, and a Stop button. Folders can be picked with the 📁 server-side browser.
* **Review**: Step 2 (manual review). It opens by itself when the workflow reaches Step 2.
* **Hashes**: maintenance of the credit hash databases.

State lives on the server, so reloading the page (or opening it from another computer) shows the same run.

To reach it from another device, use `--network` (or `web_ui_network_access: true`); a PIN is then mandatory.

---

## Workflow steps

| Step | What it does |
|---|---|
| 0 | *(local mode only)* Extract the `.cbz` archives found in the root |
| 1 | Integrity check of every image with ImageMagick |
| 2 | Manual review in the browser (see below) |
| 3 | Delete files matching `delete_regex` (e.g. `.nomedia`) |
| 4 | Remove empty folders |
| 5 / 5.1 | Rename chapter folders with `rename_regex` / strip trailing hash suffixes |
| 6 | Close gaps in numeric file names (`002, 003` -> `001, 002`) |
| 7 | Compress each chapter into a `.cbz` |
| 8 | Rename / suffix series folders from the CSV files |
| 9 | Move the results to `dest_dir` and clean up |

Each step can be switched off in `steps_active`, or skipped for one run with `--skip-step`.

---

## Step 2: manual review

* **Gallery** of every chapter with its current first page.
* **Chapter editor**: delete pages, **fuse** two by two (H = stacked, V = side by side, with a validation step), **split** a page on a grid of markers, **rename** a file by clicking its label.
* **Known credit pages and banners** are detected with perceptual hashes. Use **Remember Credit** to delete a page and teach it, or **Remove Above / Below** to crop an embedded banner.
* **Trash**: nothing is deleted outright. Deletions, fusions, splits and banner crops go to `trash_dir`, restorable from the 🗑 page until the next Step 2 run purges it.
* Keyboard shortcuts are configurable (`keyboard_shortcuts`). The layout adapts to touch screens, with an **Auto-next** toggle.

---

## Hash databases

`credit_hashes.json` (whole pages) and `credit_banners.json` (top / bottom slices) grow as you review. To add, review or prune entries, use the **Hashes** tab, or run the standalone tool:

```shell
python hash_maintenance.py
```

---

## Command line options

| Option | Effect |
|---|---|
| `--config <path>` | Use another `config.yaml` |
| `--root-dir` / `--dest-dir` | Override `root_dir` / `dest_dir` |
| `--log-path <path>` | Override `log_path` |
| `--local` | Flat layout (`Root/Chapter`); uses `local_steps` if defined |
| `--skip-step <steps>` | Skip steps, e.g. `--skip-step 2 5.1 6` |
| `--serve` | Start the dashboard (with `--port`, `--no-browser`, `--network`) |

Relative project paths in `config.yaml` are resolved against the script's folder, not the current directory.

---

## Configuration

`config.example.yaml` documents every key. The main ones:

| Key | Purpose |
|---|---|
| `root_dir` / `dest_dir` | Input / output folders |
| `steps_active` / `local_steps` | Steps to run (normal mode / local mode) |
| `credit_hashes_path`, `credit_banners_path` + thresholds | Hash databases and match distances |
| `trash_dir` | Trash folder |
| `csv_1_path` / `csv_2_path` | Step 8 mappings |
| `web_port` | Preferred port (the next free one is used if busy) |
| `web_ui_network_access` / `web_ui_pin` | Open the UI to the network / PIN asked of remote clients |
| `web_ui_browse_roots` | Confine the dashboard's folder browser and runs |
| `delete_regex` / `rename_regex` | Rules for Steps 3 and 5 |

---

## Security

* By default the server listens on `127.0.0.1` only.
* With network access enabled, remote clients must enter the PIN once per session. The run refuses to start without a PIN. Failed attempts are logged and rate-limited.
* `mask_security_popups: true` auto-accepts every confirmation dialog, including deletions. Enable it only once you trust your review routine.

---

## Troubleshooting

* **Missing config key or wrong type**: compare with `config.example.yaml`.
* **Web UI not at the expected URL**: if `web_port` is busy, the next free port is used. The real URL is printed at startup.
* **Deleted something by mistake**: open the 🗑 Trash page and restore it, before the next Step 2 run.
* **Hashes look wrong**: check the config and database paths printed at startup by `hash_maintenance.py`.
* **AVIF files fail Step 1**: your ImageMagick build needs `libavif` support.
* **Logs**: written to `log_path` (disable with `log_enabled: false`).
