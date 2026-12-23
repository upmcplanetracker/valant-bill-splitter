# Valant EHR PDF Bill Splitter

A Python tool that splits combined-patient billing PDFs exported from Valant EHR into individual patient-facing bills. Each output file is named with the patient name, the run date, and the actual aging bucket based on the real service date — bypassing the known Valant bug where all columns display "0-30".

---

## Features

| Feature | Description |
|---------|-------------|
| **Cross-platform** | Linux, macOS, and Windows |
| **Multi-page bills** | Correctly reassembles bills that span several pages |
| **Real aging buckets** | Reads service dates from the activity table; ignores the buggy "0-30 Days" header |
| **Four standard buckets** | 0-30, 31-60, 61-90, 90+ (configurable) |
| **Smart filename sanitization** | Removes characters unsafe for the filesystem |
| **Duplicate handling** | Appends a counter (`_1`, `_2`, …) if a file already exists; never overwrites |
| **Content deduplication** | Bills already written by any earlier run are skipped, so re-runs and retries never create duplicates |
| **Crash-safe writes** | Bills appear complete or not at all; an interrupted run is safe to simply re-run |
| **Dry-run mode** | Preview results (including `_1` names and skips) without writing any files |
| **Optional cleanup** | Move originals to `processed/` only when every bill from them was written |
| **Concurrency safety** | A lock in the output directory prevents overlapping runs, however they are started |
| **Strict mode** | Abort on data quality issues instead of silently using defaults |
| **Reproducible runs** | Override the as-of date for consistent aging calculations |
| **Privacy-friendly** | No network access; all processing is local. Links between pages are removed so a bill never carries another patient's page |

---

## Requirements

- Python 3.9 or newer
- pip (Python package manager)

---

## Installing Python

### Linux (Ubuntu / Debian)

```bash
sudo apt update
sudo apt install python3 python3-venv python3-pip
```

### macOS

```bash
brew install python
```

### Windows

Download the installer from [python.org](https://www.python.org/downloads/) and **check "Add Python to PATH"** during installation.

> **Note:** On many Linux distributions, only `python3` is available — `python` may not exist. Use `python3` throughout if `python` gives a "command not found" error.

---

## Setup

### 1. Clone the repository

```bash
git clone https://github.com/upmcplanetracker/valant-bill-splitter.git
cd valant-bill-splitter
```

### 2. Create a virtual environment

```bash
python3 -m venv venv
```

### 3. Activate the virtual environment

You **must** activate the virtual environment before installing dependencies or running the script.

| Platform | Command |
|----------|---------|
| Linux / macOS | `source venv/bin/activate` |
| Windows (PowerShell) | `venv\Scripts\Activate.ps1` |
| Windows (Command Prompt) | `venv\Scripts\activate.bat` |

### 4. Install dependencies

```bash
pip install -r requirements.txt
```

---

## Usage

### Basic run

Place your Valant-exported PDF(s) in the input directory, then run:

```bash
python split_bills.py -i /path/to/input_pdfs -o /path/to/output_bills
```

Only files matching the Valant Statements export pattern (`Statements_YYYYMMDD_HHMMSS_NNNN.pdf`) are processed.

### Dry run (preview only)

```bash
python split_bills.py -i /path/to/input_pdfs -o /path/to/output_bills --dry-run
```

### Delete originals after successful splitting

```bash
python split_bills.py -i /path/to/input_pdfs -o /path/to/output_bills --delete-originals
```

An original is moved to `processed/` only if every bill in it was written (or had already been written by an earlier run). If anything goes wrong, the original stays in the input directory so the next run retries it; bills that were already written are skipped, not duplicated. If `processed/` already has a file with the same name, the new one is saved as `..._1.pdf` rather than overwriting it.

### Specify a reference date for aging

```bash
python split_bills.py -i /path/to/input_pdfs -o /path/to/output_bills --as-of-date 2026-07-20
```

Useful for reproducible runs or backdating calculations. Without it, "today" is taken from the machine's local timezone — see [Running on a schedule or in a container](#running-on-a-schedule-or-in-a-container).

### Strict mode (abort on data quality issues)

```bash
python split_bills.py -i /path/to/input_pdfs -o /path/to/output_bills --strict
```

In strict mode, each input file is fully checked before anything is written. If a patient name or service date can't be found, pages appear before the first `ADDRESSEE:`, a page has no readable text (it could be the start of another patient's bill), or one page names several patients, nothing from that file is written and the run stops with exit code 1.

### Re-write bills that were already written

```bash
python split_bills.py -i /path/to/input_pdfs -o /path/to/output_bills --force
```

Normally, bills already recorded in the output directory's manifest are skipped (see [Re-runs, retries and interruptions](#re-runs-retries-and-interruptions)). `--force` writes them again (with a `_1`, `_2`, … suffix if the name is taken).

### Skip files that are still being copied

```bash
python split_bills.py -i /path/to/input_pdfs -o /path/to/output_bills --min-age 60
```

Ignores input PDFs modified in the last 60 seconds; they are picked up on the next run. Recommended when the input folder is filled by a sync tool, network copy, or scanner while scheduled runs are active.

### Verbose logging

```bash
python split_bills.py -i /path/to/input_pdfs -o /path/to/output_bills -v
```

---

## Launcher Scripts

Provided launcher scripts automatically activate the virtual environment, switch to the project directory, and pass all arguments through to `split_bills.py`.

### Linux / macOS

```bash
chmod +x run.sh
./run.sh -i /path/to/input_pdfs -o /path/to/output_bills --dry-run
./run.sh -i /path/to/input_pdfs -o /path/to/output_bills --delete-originals
```

### Windows

```cmd
run.bat -i C:\path\to\input_pdfs -o C:\path\to\output_bills --dry-run
run.bat -i C:\path\to\input_pdfs -o C:\path\to\output_bills --delete-originals
```

> **Note:** Only one run at a time can use an output directory. The lock lives in the output directory (`.split_bills.lock`, plus one in the input directory with `--delete-originals`) and is taken by `split_bills.py` itself, so it also covers cron, systemd, containers, and direct `python` calls. The operating system releases it when the process exits for any reason, so there is never a stale lock to delete.

---

## Command-Line Reference

| Flag | Short | Required | Default | Description |
|------|-------|----------|---------|-------------|
| `--input-dir` | `-i` | **Yes** | — | Directory containing raw Valant PDFs |
| `--output-dir` | `-o` | **Yes** | — | Directory where split bills are saved |
| `--as-of-date` | — | No | Today | Reference date for aging calculations (`YYYY-MM-DD`) |
| `--dry-run` | — | No | `false` | Preview without writing files |
| `--delete-originals` | — | No | `false` | Move originals to `processed/` after all their bills are written |
| `--strict` | — | No | `false` | Abort on unknown patients, unparseable dates, or stray pages; writes nothing from the failing file |
| `--force` | — | No | `false` | Write bills even if an earlier run already wrote them |
| `--min-age` | — | No | `0` | Skip input files modified less than this many seconds ago |
| `--pdf-pattern` | — | No | `Statements_\d{8}_\d{6}_\d+\.pdf$` | Regex for matching input filenames |
| `--verbose` | `-v` | No | `false` | Enable debug logging |

---

## How It Works

1. Scans the input directory for PDFs matching the Valant Statements export pattern.
2. Rejects files that are truncated (no `%%EOF` trailer), damaged (unreadable pages or page data), or password-protected.
3. Reads every page, looking for `ADDRESSEE:` to detect the start of a new patient bill, and collects each patient's pages. The whole file is read and checked before any bill is written.
4. Isolates the **activity table** by searching for boundary markers (`Date Ref`, `0-30 Days`, etc.).
5. Extracts `MM/DD/YYYY` dates from the table, discards dates more than 5 years before or 1 year after the as-of date (birthdates, typos), and uses the earliest remaining one as the service date.
6. Calculates days overdue against the as-of date and maps to a standard aging bucket:
   - **0–30 days** → `0-30`
   - **31–60 days** → `31-60`
   - **61–90 days** → `61-90`
   - **91+ days** → `90+`
7. Names the output file: `Patient Name - MM-DD-YYYY - Bucket.pdf` (patient name capped at 100 characters).
8. Skips the bill if its content was already written by this or an earlier run.
9. Writes it to a temporary file, flushes it to disk, then gives it its final name, adding a counter (`_1`, `_2`, …) if that name is taken.
10. Records the bill in the output directory's manifest, then (with `--delete-originals`) moves the original to `processed/`.

---

## Output Example

```
output_bills/
├── John Doe - 07-20-2026 - 31-60.pdf
├── Jane Smith - 07-20-2026 - 0-30.pdf
├── Unknown_Patient - 07-20-2026 - 90+.pdf
├── John Doe - 07-20-2026 - 31-60_1.pdf   # a second, different bill for the same patient
└── .split_bills_manifest.jsonl          # record of bills already written (keep it)
```

---

## Re-runs, retries and interruptions

It is always safe to re-run the splitter on the same input, whether after an error, a crash, a power cut, `Ctrl+C`, or a container restart:

- **No partial bills.** Each bill is written to a hidden temporary file (`.split_bills_tmp_*`) and only renamed into place once it is fully on disk. Leftover temporary files from a killed run are removed at the start of the next run.
- **No duplicates.** Every bill is identified by a fingerprint of its page content (text, images and layout), which is stored inside the output PDF and appended to `.split_bills_manifest.jsonl` in the output directory. A later run skips any bill already listed there, even if the as-of date (and therefore the filename) has changed, or the same bill appears in a newer export. Moving or deleting bills from the output directory does not make them get written again; use `--force` for that.
- **No lost originals.** An original only moves to `processed/` once every bill from it is safely written, and only if the file did not change during the run. Otherwise it stays put and is retried next run.

**Permissions.** Bills, the manifest and any folder the splitter creates are readable by your user only. Bills written by earlier versions, and folders that already existed, keep their permissions; to tighten them: `chmod -R go= /path/to/output_bills`. If another account has to read the bills, give it access yourself (e.g. `chmod g+r`).

Keep the manifest file with the output directory. If it is deleted, bills still present in the output directory are re-detected from their embedded fingerprint; bills that were moved away will be written again. Bills created by versions of this tool before the manifest was added carry no fingerprint and are not recognized. Manifests from the first fingerprint format are upgraded as bills are matched.

> **Repeat statements:** a new statement whose pages are identical to an earlier one (for example, an unchanged balance and no printed statement date) counts as already written and is skipped. Check the `already written (skipped)` count, and use `--force` if you want a new copy.

---

## Running on a schedule or in a container

- **Use `--strict`:** nobody is watching the warnings, and a page filed under the wrong patient ends up in that patient's mail. With `--strict` a doubtful file is rejected and the run exits `1`. It also stops there, so newer statements wait until you move or fix that file: make sure a failed run reaches you. For example, daily at 06:10 from `crontab -e` (cron mails you the log if mail is set up):

      MAILTO=you@example.com
      TZ=America/New_York
      10 6 * * * /path/to/valant-bill-splitter/run.sh -i /path/to/input_pdfs -o /path/to/output_bills --strict --min-age 60 --delete-originals

- **Timezone:** the default as-of date is today in the machine's local timezone. Containers usually default to UTC, which in the evening (US time) is already tomorrow, shifting filenames and aging by a day. Set `TZ` (e.g. `TZ=America/New_York`) or pass `--as-of-date`. The timezone in use is printed at startup. An unknown `TZ` (typo, or no `tzdata` in the image) stops the run instead of silently becoming UTC.
- **Mounted shares:** a missing output mount looks like an empty directory, so earlier bills are not recognized. The run warns when it has to create the output directory; with systemd, add `RequiresMountsFor=`.
- **Files arriving while a run starts:** use `--min-age` so files still being copied are left for the next run.
- **Stopping:** `SIGTERM` (e.g. `podman stop`, `systemctl stop`) is handled; the run stops cleanly and the next run resumes where it left off.
- **Exit codes:** `0` = success (including "nothing to do"); `1` = at least one file or bill failed, strict-mode abort, or another run holds the lock; `2` = invalid command-line arguments; `129`/`130`/`143` = stopped by `SIGHUP` (terminal closed)/`Ctrl+C`/`SIGTERM` (safe to re-run).

---

## Troubleshooting

| Symptom | Likely Cause | Solution |
|---------|-------------|----------|
| `No matching PDF files found` | Empty directory, wrong path, or filenames don't match the pattern | Check `-i` path; ensure files are named like `Statements_YYYYMMDD_HHMMSS_NNNN.pdf` |
| `Another instance is running` | Another run is using the same output (or input) directory | Wait for it to finish. The lock is released automatically when that process exits; there is no lock file to delete |
| `missing %%EOF trailer` | File is truncated or was still being copied | Re-export or re-copy the file; consider `--min-age` for scheduled runs. The original stays in place |
| `page(s) but … are readable` / `page data is damaged` | The PDF is damaged, so splitting it would lose or misfile a bill | Re-export it from Valant. The original stays in place |
| `cannot lock` | The output (or input) filesystem does not support file locks | Use a local folder, or enable locking on the NFS/SMB mount |
| `no readable text; kept with the bill for` | An image-only page followed that patient's bill | Open the bill and check that the page belongs to that patient. `--strict` rejects the file instead |
| `nothing written from this file` | Corrupted, password-protected, or unexpected layout | Original stays in the input directory; inspect it, fix, and re-run |
| `belong to no bill` | Pages before the first `ADDRESSEE:` (e.g. a cover page) | The other bills are written but the original is not moved, so the stray pages aren't lost; check them, then move the original yourself |
| `[SKIP] Already written` | The bill was written by an earlier run | Expected on re-runs. Use `--force` to write it again |
| Bucket missing or always `0-30` | Service date not found in the activity table | Run with `-v` to see which dates were found and rejected |
| Patient name looks like an address | The text after `ADDRESSEE:` is empty and the next line starts with a number | The script uses the text before the first comma on that line; inspect the PDF text extraction with `-v` |
| `ModuleNotFoundError: No module named 'pypdf'` | Dependencies not installed | Run `pip install -r requirements.txt` inside the activated venv |
| `externally-managed-environment` | Virtual environment not activated | Activate venv first, then run `pip install` |

---

## FAQ

**Can I process multiple PDFs at once?**
Yes. All matching PDF files in the input directory are processed sequentially.

**Does this tool send any data over the internet?**
No. Everything runs offline on your machine.

**What if a patient has more than one bill in the same PDF?**
Each `ADDRESSEE:` starts a new bill. Multiple bills for the same patient generate separate files with duplication counters if needed.

**Is the aging bucket based on today's date or the export date?**
The as-of date (today in the local timezone by default, overridable with `--as-of-date`) and the service date from the activity table.

**Can I change the aging buckets?**
Yes. Edit the `AGING_BUCKETS` list in `split_bills.py`.

**Do I have to name my PDFs in a special way?**
By default, only files matching `Statements_YYYYMMDD_HHMMSS_NNNN.pdf` are processed. Use `--pdf-pattern` to override.

**What changed from the original version?**
- Paths are now required CLI arguments (no hardcoded defaults)
- Added `--as-of-date` for reproducible runs
- Added `--strict` mode for data quality enforcement
- Added content deduplication on re-runs
- Replaced `print()` with proper logging
- Cross-platform date formatting
- Year sanity check on extracted dates (ignores birthdates and typos)
- Better text handling across page boundaries
- Crash-safe output writes, persistent manifest so re-runs never duplicate bills
- Originals are only moved to `processed/` when every bill was written; never overwritten there
- Strict mode now really aborts, and writes nothing from a file that fails validation
- Run lock moved from the launcher scripts into the script itself
- `91+` days is `90+` (90 days is now `61-90`)
- Added `--force` and `--min-age`

**How do I run the tests?**
`python -m unittest discover tests` inside the activated venv. They use generated PDFs only.

---

## License

See the `LICENSE` file for details.

---

## Disclaimer

This tool is **not** affiliated with or endorsed by Valant EHR. It is an independent utility designed to aid in bill processing. You are solely responsible for ensuring HIPAA compliance when handling patient data. Always follow your organization's security and privacy policies.

## Hobby project

I'm a hobbyist. This isn't meant for sale, and I never intend to make money from this repository. No thanks needed: I'm not doing this for attention.
