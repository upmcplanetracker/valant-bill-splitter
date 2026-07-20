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
| **Duplicate handling** | Appends a counter (`_1`, `_2`, …) if a file already exists |
| **Content deduplication** | Skips re-writing identical PDFs on re-runs |
| **Dry-run mode** | Preview results without writing any files |
| **Optional cleanup** | Move originals to `processed/` on success, `failed/` on error |
| **Concurrency safety** | Launcher scripts use file locks to prevent overlapping executions |
| **Strict mode** | Abort on data quality issues instead of silently using defaults |
| **Reproducible runs** | Override the as-of date for consistent aging calculations |
| **Privacy-friendly** | No network access; all processing is local |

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

Originals are moved to `processed/` on success, or `failed/` if an error occurs.

### Specify a reference date for aging

```bash
python split_bills.py -i /path/to/input_pdfs -o /path/to/output_bills --as-of-date 2026-07-20
```

Useful for reproducible runs or backdating calculations.

### Strict mode (abort on data quality issues)

```bash
python split_bills.py -i /path/to/input_pdfs -o /path/to/output_bills --strict
```

In strict mode, the script aborts instead of falling back to "Unknown_Patient" or omitting the aging bucket.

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

> **Note:** The launcher scripts include a file lock so only one instance can run at a time.

---

## Command-Line Reference

| Flag | Short | Required | Default | Description |
|------|-------|----------|---------|-------------|
| `--input-dir` | `-i` | **Yes** | — | Directory containing raw Valant PDFs |
| `--output-dir` | `-o` | **Yes** | — | Directory where split bills are saved |
| `--as-of-date` | — | No | Today | Reference date for aging calculations (`YYYY-MM-DD`) |
| `--dry-run` | — | No | `false` | Preview without writing files |
| `--delete-originals` | — | No | `false` | Move originals to `processed/` or `failed/` |
| `--strict` | — | No | `false` | Abort on unknown patients or unparseable dates |
| `--pdf-pattern` | — | No | `Statements_\d{8}_\d{6}_\d+\.pdf$` | Regex for matching input filenames |
| `--verbose` | `-v` | No | `false` | Enable debug logging |

---

## How It Works

1. Scans the input directory for PDFs matching the Valant Statements export pattern.
2. Reads page by page, looking for `ADDRESSEE:` to detect the start of a new patient bill.
3. Collects all pages for each patient into a single PDF.
4. Isolates the **activity table** by searching for boundary markers (`Date Ref`, `0-30 Days`, etc.).
5. Extracts the earliest service date from the table using a tight regex (with a broader fallback in non-strict mode).
6. Calculates days overdue against the as-of date and maps to a standard aging bucket:
   - **0-30 days** → `0-30`
   - **31-60 days** → `31-60`
   - **61-90 days** → `61-90`
   - **90+ days** → `90+`
7. Names the output file: `Patient Name - MM-DD-YYYY - Bucket.pdf`
8. Appends a counter (`_1`, `_2`, …) if the filename already exists.
9. Skips re-writing identical content on re-runs using content hashing.

---

## Output Example

```
output_bills/
├── John Doe - 07-20-2026 - 31-60.pdf
├── Jane Smith - 07-20-2026 - 0-30.pdf
├── Unknown_Patient - 07-20-2026 - 90+.pdf
└── John Doe - 07-20-2026 - 31-60_1.pdf   # duplicate avoided
```

---

## Troubleshooting

| Symptom | Likely Cause | Solution |
|---------|-------------|----------|
| `No matching PDF files found` | Empty directory, wrong path, or filenames don't match the pattern | Check `-i` path; ensure files are named like `Statements_YYYYMMDD_HHMMSS_NNNN.pdf` |
| `Another instance is running` | Previous run still active or crashed | Remove the lock file: `rm /tmp/splitbills.lock` (Linux/macOS) or `del %TEMP%\splitbills.lock` (Windows) |
| Error processing a PDF | Corrupted PDF or unexpected layout | File is moved to `failed/`; inspect and re-save as PDF |
| Bucket always `0-30` | Table markers not found in the PDF | Run with `-v` to inspect extracted text; adjust `--pdf-pattern` if needed |
| Patient name contains an address | The line after `ADDRESSEE:` is a street address | The script strips house numbers automatically; if it fails, inspect the PDF text extraction |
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
The as-of date (today by default, overridable with `--as-of-date`) and the service date from the activity table.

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
- Tighter date extraction with fallback patterns
- Better text handling across page boundaries

---

## License

See the `LICENSE` file for details.

---

## Disclaimer

This tool is **not** affiliated with or endorsed by Valant EHR. It is an independent utility designed to aid in bill processing. You are solely responsible for ensuring HIPAA compliance when handling patient data. Always follow your organization's security and privacy policies.
