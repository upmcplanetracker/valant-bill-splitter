#!/usr/bin/env python3
"""
Valant EHR Billing PDF Splitter — Production Refactor

Splits consolidated billing PDFs into individual patient bills with
aging buckets.

Fixes in this version:
- Filters out non-service dates (birthdates, typos) by year sanity check.
- Adds "Prepayment activity" as a table boundary anchor.
- Better debug logging for date extraction.
"""

import os
import re
import sys
import shutil
import hashlib
import argparse
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional, Tuple
from dataclasses import dataclass

from pypdf import PdfReader, PdfWriter

# ── Configuration ──────────────────────────────────────────────────────────

BILL_START_MARKER = "ADDRESSEE:"
BILL_START_MARKER_LOWER = BILL_START_MARKER.lower()

DEFAULT_PDF_PATTERN = r'Statements_\d{8}_\d{6}_\d+\.pdf$'

# Simple date capture — we will sanity-check the year afterwards
DATE_PATTERN = re.compile(r'(\d{1,2}/\d{1,2}/\d{4})')

# Table boundary markers
TABLE_START_PATTERNS = [
    r'Date\s+Ref',
    r'Date/Ref',
    r'Service\s+Date',
    r'Prepayment\s+activity',   # appears directly above table in Valant statements
    r'Current:\s*\d+\.\d{2}',  # "Current: 0.00" box just above table
]
TABLE_END_PATTERNS = [
    r'0\s*[-–]\s*30\s+Days',
    r'Aging',
    r'Total\s+Balance',
    r'Please\s+detach',
]

# ── Logging Setup ───────────────────────────────────────────────────────────

def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S"
    )

# ── Data Classes ───────────────────────────────────────────────────────────

@dataclass(frozen=True)
class AgingBucket:
    label: str
    min_days: int

    def __str__(self) -> str:
        return self.label

AGING_BUCKETS = [
    AgingBucket("0-30", 0),
    AgingBucket("31-60", 31),
    AgingBucket("61-90", 61),
    AgingBucket("90+", 90),
]

# ── Core Functions ─────────────────────────────────────────────────────────

def clean_filename(name: str) -> str:
    """Remove filesystem-illegal characters and collapse whitespace."""
    cleaned = re.sub(r"[^\w\s\.-]", "", name)
    cleaned = " ".join(cleaned.split())
    return cleaned if cleaned else "Unknown_Patient"


def calculate_days_overdue(
    text: str,
    as_of_date: datetime,
    strict: bool = False
) -> Optional[str]:
    """
    Isolate the activity table and find the true service date.
    Ignores birthdates and other ancient dates via year sanity check.
    """
    table_text = _isolate_table(text)
    raw_matches = DATE_PATTERN.findall(table_text)

    if not raw_matches:
        if strict:
            raise ValueError(f"Could not determine service date from bill text.")
        logging.warning("No service date found in bill; omitting aging bucket")
        return None

    # Filter to plausible service dates only (reject birthdates, typos, future dates)
    plausible_dates = []
    min_year = as_of_date.year - 5
    max_year = as_of_date.year + 1

    for m in raw_matches:
        try:
            dt = datetime.strptime(m, '%m/%d/%Y')
        except ValueError:
            continue
        if min_year <= dt.year <= max_year:
            plausible_dates.append(dt)
        else:
            logging.debug(f"  Rejected non-service date: {m}")

    if not plausible_dates:
        if strict:
            raise ValueError(
                f"Found {len(raw_matches)} date(s) but none were plausible service dates. "
                f"Raw matches: {raw_matches}"
            )
        logging.warning(
            f"Found {len(raw_matches)} date(s) but none were plausible service dates; "
            f"omitting aging bucket"
        )
        return None

    service_date = min(plausible_dates)
    delta = (as_of_date - service_date).days

    logging.debug(
        f"  Raw dates: {raw_matches} | Plausible: "
        f"{[d.strftime('%m/%d/%Y') for d in plausible_dates]} | "
        f"Earliest: {service_date.strftime('%m/%d/%Y')} | Delta: {delta} days"
    )

    for bucket in reversed(AGING_BUCKETS):
        if delta >= bucket.min_days:
            return bucket.label

    return AGING_BUCKETS[0].label


def _isolate_table(text: str) -> str:
    """Attempt to isolate the activity table from surrounding text."""
    start_idx = None
    end_idx = None

    for pattern in TABLE_START_PATTERNS:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            start_idx = match.end()
            break

    for pattern in TABLE_END_PATTERNS:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            end_idx = match.start()
            break

    if start_idx is not None and end_idx is not None and start_idx < end_idx:
        return text[start_idx:end_idx]

    if start_idx is not None:
        return text[start_idx:]
    if end_idx is not None:
        return text[:end_idx]

    return text


def extract_patient_name(text: str, strict: bool = False) -> str:
    """
    Pull patient name from the line containing ADDRESSEE:.
    """
    lines = [line.strip() for line in text.split("\n") if line.strip()]

    for i, line in enumerate(lines):
        if BILL_START_MARKER_LOWER not in line.lower():
            continue

        marker_start = line.lower().find(BILL_START_MARKER_LOWER)
        marker_end = marker_start + len(BILL_START_MARKER)
        after = line[marker_end:].strip()

        if after:
            logging.debug(f"Found patient name on same line: {after}")
            return after

        if i + 1 < len(lines):
            next_line = lines[i + 1]
            if re.match(r'^\d+\s', next_line):
                parts = next_line.split(',', 1)
                if parts[0].strip():
                    logging.debug(f"Found patient name from address line: {parts[0].strip()}")
                    return parts[0].strip()
            logging.debug(f"Found patient name on next line: {next_line}")
            return next_line

    if strict:
        raise ValueError(
            f"Could not extract patient name. Marker '{BILL_START_MARKER}' "
            f"not found or no valid name following it."
        )

    logging.warning("Patient name not found; using 'Unknown_Patient'")
    return "Unknown_Patient"


def compute_pdf_hash(writer: PdfWriter) -> str:
    """Compute MD5 hash of PDF bytes for deduplication."""
    from io import BytesIO
    buf = BytesIO()
    writer.write(buf)
    return hashlib.md5(buf.getvalue()).hexdigest()


def _save_bill(
    writer: PdfWriter,
    patient_name: str,
    bucket: Optional[str],
    output_dir: Path,
    as_of_date: datetime,
    dry_run: bool,
    seen_hashes: set,
) -> Tuple[bool, str]:
    """Write the PDF with proper naming, or print dry-run message."""
    safe_name = clean_filename(patient_name)
    date_str = as_of_date.strftime("%m-%d-%Y")

    bucket_str = f" - {bucket}" if bucket else ""
    filename = f"{safe_name} - {date_str}{bucket_str}.pdf"
    output_path = output_dir / filename

    counter = 1
    base_path = output_path
    while output_path.exists():
        output_path = base_path.with_name(
            base_path.stem.replace(f"_{counter-1}", "") + f"_{counter}.pdf"
        )
        counter += 1

    content_hash = compute_pdf_hash(writer)
    if content_hash in seen_hashes:
        logging.info(f"  [SKIP] Duplicate content: {output_path.name}")
        return True, f"[DUPLICATE] {output_path.name}"

    if dry_run:
        logging.info(f"  [DRY-RUN] Would save: {output_path.name}")
        return True, f"[DRY-RUN] {output_path.name}"

    output_dir.mkdir(parents=True, exist_ok=True)
    with open(output_path, "wb") as f:
        writer.write(f)

    seen_hashes.add(content_hash)
    logging.info(f"  -> Saved: {output_path.name}")
    return True, output_path.name


def process_pdf(
    file_path: Path,
    output_dir: Path,
    as_of_date: datetime,
    dry_run: bool,
    strict: bool,
    seen_hashes: set,
) -> Tuple[int, int]:
    """Process a single consolidated PDF."""
    logging.info(f"\nProcessing: {file_path.name}")

    try:
        reader = PdfReader(str(file_path))
    except Exception as e:
        logging.error(f"ERROR: Cannot read {file_path.name}: {e}")
        return 0, 1

    current_writer: Optional[PdfWriter] = None
    current_patient = ""
    current_full_text = ""
    bills_extracted = 0

    for page_num, page in enumerate(reader.pages, 1):
        text = page.extract_text() or ""

        if BILL_START_MARKER_LOWER in text.lower():
            if current_writer:
                try:
                    bucket = calculate_days_overdue(current_full_text, as_of_date, strict)
                    success, _ = _save_bill(
                        current_writer, current_patient, bucket,
                        output_dir, as_of_date, dry_run, seen_hashes
                    )
                    if success:
                        bills_extracted += 1
                except Exception as e:
                    logging.error(f"  ERROR saving bill for '{current_patient}': {e}")

            current_writer = PdfWriter()
            current_writer.add_page(page)
            try:
                current_patient = extract_patient_name(text, strict)
            except Exception as e:
                logging.error(f"  ERROR on page {page_num}: {e}")
                current_patient = "Unknown_Patient"
            current_full_text = text
        else:
            if current_writer:
                current_writer.add_page(page)
                current_full_text += "\n" + text

    if current_writer:
        try:
            bucket = calculate_days_overdue(current_full_text, as_of_date, strict)
            success, _ = _save_bill(
                current_writer, current_patient, bucket,
                output_dir, as_of_date, dry_run, seen_hashes
            )
            if success:
                bills_extracted += 1
        except Exception as e:
            logging.error(f"  ERROR saving final bill for '{current_patient}': {e}")

    return bills_extracted, 0


# ── CLI & Main ─────────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Split Valant EHR billing PDFs into individual patient bills."
    )

    parser.add_argument(
        "-i", "--input-dir",
        required=True,
        help="Directory containing consolidated PDF statements"
    )

    parser.add_argument(
        "-o", "--output-dir",
        required=True,
        help="Directory to write individual patient bills"
    )

    parser.add_argument(
        "--as-of-date",
        type=lambda s: datetime.strptime(s, "%Y-%m-%d"),
        default=datetime.now(),
        help="Date to use for aging calculations (YYYY-MM-DD). Defaults to today."
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be created without writing files"
    )

    parser.add_argument(
        "--delete-originals",
        action="store_true",
        help="Move original PDFs to 'processed/' subdirectory after successful splitting"
    )

    parser.add_argument(
        "--strict",
        action="store_true",
        help="Abort on unknown patients, unparseable dates, or other data quality issues"
    )

    parser.add_argument(
        "--pdf-pattern",
        default=DEFAULT_PDF_PATTERN,
        help=f"Regex pattern for matching input PDF filenames (default: {DEFAULT_PDF_PATTERN})"
    )

    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Enable debug logging"
    )

    return parser.parse_args()


def main() -> int:
    args = parse_args()
    setup_logging(args.verbose)

    input_dir = Path(args.input_dir)
    output_dir = Path(args.output_dir)
    as_of_date: datetime = args.as_of_date

    if not input_dir.is_dir():
        logging.error(f"Input directory does not exist: {input_dir}")
        return 1

    pdf_pattern = re.compile(args.pdf_pattern)
    pdfs = [f for f in input_dir.iterdir() if f.is_file() and pdf_pattern.match(f.name)]

    if not pdfs:
        logging.warning(
            f"No matching PDF files found in {input_dir} "
            f"(pattern: {args.pdf_pattern})"
        )
        return 0

    logging.info(f"Found {len(pdfs)} PDF(s) to process")
    logging.info(f"Using as-of date: {as_of_date.strftime('%Y-%m-%d')}")
    if args.dry_run:
        logging.info("DRY RUN: No files will be written")
    if args.strict:
        logging.info("STRICT MODE: Will abort on data quality issues")

    processed_dir = input_dir / "processed"
    if not args.dry_run and args.delete_originals:
        processed_dir.mkdir(exist_ok=True)

    seen_hashes: set = set()
    total_bills = 0
    total_errors = 0

    for pdf_path in sorted(pdfs):
        try:
            bills, errors = process_pdf(
                pdf_path, output_dir, as_of_date,
                args.dry_run, args.strict, seen_hashes
            )
            total_bills += bills
            total_errors += errors
        except Exception as e:
            logging.error(f"FATAL ERROR processing {pdf_path.name}: {e}")
            total_errors += 1
            if args.strict:
                logging.error("Aborting due to strict mode")
                return 1
            continue

        if args.delete_originals and not args.dry_run and errors == 0:
            dest = processed_dir / pdf_path.name
            shutil.move(str(pdf_path), str(dest))
            logging.info(f"  !! Moved to processed/: {pdf_path.name}")

    logging.info("\n" + "=" * 50)
    logging.info(f"Done. Bills extracted: {total_bills}")
    if total_errors:
        logging.warning(f"Errors encountered: {total_errors}")
    if args.dry_run:
        logging.info("(This was a dry run — no files were written)")

    return 0 if total_errors == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
