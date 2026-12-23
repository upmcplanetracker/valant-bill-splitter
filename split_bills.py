#!/usr/bin/env python3
"""
Valant EHR Billing PDF Splitter — Production Refactor

Splits consolidated billing PDFs into individual patient bills with
aging buckets.

Robustness guarantees:
- Each input file is fully parsed and validated before any bill is written,
  so a bad page or (in --strict) a data-quality issue writes nothing.
- Damaged inputs (missing pages, undecodable page data) are rejected rather
  than split with bills missing.
- Bills are written to a temp file, fsynced, then published under a name that
  is never overwritten; an interrupted run never leaves a truncated bill.
- Every written bill carries a content key (PDF metadata) and is recorded in
  an append-only manifest in the output directory, so re-runs, retries and
  container restarts skip bills that were already written.
- An original is moved to processed/ only after every bill from it was
  written (or was already written) and synced to disk, and only if the file
  did not change while it was being split.
- A lock in the output directory (and input directory with
  --delete-originals) prevents overlapping runs, however they are launched.
"""

import contextlib
import errno
import filecmp
import hashlib
import io
import itertools
import json
import logging
import os
import re
import argparse
import shutil
import signal
import sys
import tempfile
import time
import zlib
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pypdf import PageObject, PdfReader, PdfWriter
from pypdf.generic import ArrayObject, NameObject, StreamObject

# ── Configuration ──────────────────────────────────────────────────────────

BILL_START_MARKER = "ADDRESSEE:"
# Text extraction may put a space before the colon, depending on the PDF and pypdf version
BILL_START_RE = re.compile(r'ADDRESSEE\s*:', re.IGNORECASE)
UNKNOWN_PATIENT = "Unknown_Patient"

DEFAULT_PDF_PATTERN = r'Statements_\d{8}_\d{6}_\d+\.pdf$'

# Simple date capture — we will sanity-check the year afterwards.
# Digit look-arounds stop matches inside longer numbers (e.g. "112/01/20261").
DATE_PATTERN = re.compile(r'(?<!\d)(\d{1,2}/\d{1,2}/\d{4})(?!\d)')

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

# Files the splitter keeps in the output directory (dotfiles, never matched as bills)
MANIFEST_NAME = ".split_bills_manifest.jsonl"
LOCK_NAME = ".split_bills.lock"
TMP_PREFIX = ".split_bills_tmp_"

# PDF Info key carrying the bill's content key, so outputs are self-describing
CONTENT_KEY_META = "/ValantSplitKey"
# Keys without this prefix were written by versions that hashed content streams only
KEY_V2_PREFIX = "v2:"

# "/Name Do" in a content stream: draws the image or form called Name
XOBJECT_DRAW_RE = re.compile(rb'/([^\s/<>\[\](){}%]+)\s+Do\b')

# Files whose mtime is this close to (or after) the manifest's last write are re-checked
RECOVERY_SLACK_SECONDS = 5

# errno values meaning "this filesystem cannot fsync a directory", not "the write failed"
FSYNC_UNSUPPORTED = {errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS}
# errno values meaning "someone else holds the lock"
LOCK_HELD = {errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES, errno.EDEADLK}

# Keep "<name> - MM-DD-YYYY - 61-90_NNN.pdf" well under the 255-byte filename limit
MAX_NAME_LEN = 100
MAX_NAME_BYTES = 200

# A complete PDF ends with %%EOF (optionally followed by whitespace)
EOF_SCAN_BYTES = 2048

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
    AgingBucket("90+", 91),
]


@dataclass
class Bill:
    """One patient bill: the pages that belong to it and their extracted text."""
    patient: str
    first_page: int
    pages: List[PageObject] = field(default_factory=list)
    text: str = ""


class InputError(Exception):
    """An input file cannot be split safely; nothing from it is written."""


class AlreadySplitError(Exception):
    """An input file is itself a bill written by this tool."""


# ── Core Functions ─────────────────────────────────────────────────────────

def clean_filename(name: str) -> str:
    """
    Remove filesystem-illegal characters, collapse whitespace, cap length in
    characters and bytes (the filesystem limit), and never return a dotfile.
    """
    cleaned = re.sub(r"[^\w\s\.-]", "", name)
    cleaned = " ".join(cleaned.split()).lstrip(". ")[:MAX_NAME_LEN]
    cleaned = cleaned.encode("utf-8")[:MAX_NAME_BYTES].decode("utf-8", "ignore").strip()
    return cleaned if cleaned else UNKNOWN_PATIENT


def calculate_days_overdue(
    text: str,
    as_of_date: date,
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
            raise ValueError("Could not determine service date from bill text.")
        logging.warning("No service date found in bill; omitting aging bucket")
        return None

    # Filter to plausible service dates only (reject birthdates, typos, future dates)
    plausible_dates = []
    min_year = as_of_date.year - 5
    max_year = as_of_date.year + 1

    for m in raw_matches:
        try:
            dt = datetime.strptime(m, '%m/%d/%Y').date()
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
        marker = BILL_START_RE.search(line)
        if not marker:
            continue

        after = line[marker.end():].strip()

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

    logging.warning(f"Patient name not found; using '{UNKNOWN_PATIENT}'")
    return UNKNOWN_PATIENT


def _drawn_xobjects(content: bytes, resources: Any, seen: Set[int]) -> Iterator[StreamObject]:
    """
    Images and forms that `content` draws, in drawing order, including those
    nested in forms. Unused entries of a shared resource dictionary are left
    out because they belong to other pages.
    """
    resources = resources.get_object() if resources is not None else {}
    xobjects = resources.get("/XObject")
    xobjects = xobjects.get_object() if xobjects is not None else {}
    for raw_name in dict.fromkeys(XOBJECT_DRAW_RE.findall(content)):
        obj = xobjects.get("/" + raw_name.decode("latin-1"))
        obj = obj.get_object() if obj is not None else None
        if not isinstance(obj, StreamObject) or id(obj) in seen:
            continue
        seen.add(id(obj))
        yield obj
        if obj.get("/Subtype") == "/Form":
            # A form without its own resources uses those of the page
            yield from _drawn_xobjects(obj.get_data(), obj.get("/Resources", resources), seen)


def _page_content(page: PageObject) -> bytes:
    """Decoded content stream(s) of a page."""
    contents = page.get_contents()
    return contents.get_data() if contents is not None else b""


def _check_stream(stream: Any) -> None:
    """
    Raise InputError if a Flate stream is damaged. pypdf only logs a warning
    and returns whatever it could salvage, which would drop or misfile a bill.
    """
    stream = stream.get_object()
    if not isinstance(stream, StreamObject):
        raise InputError("page data is missing")
    filters = stream.get("/Filter")
    filters = filters.get_object() if filters is not None else None
    first = filters[0] if isinstance(filters, ArrayObject) and filters else filters
    if first not in ("/FlateDecode", "/Fl"):
        return
    try:
        zlib.decompressobj().decompress(stream._data)
    except zlib.error as e:
        raise InputError(f"page data is damaged ({e})") from e


def check_page(page: PageObject) -> None:
    """Raise InputError if the page's content, or a form or image it draws, is damaged."""
    contents = page.get("/Contents")
    if contents is None:
        return
    contents = contents.get_object()
    for stream in contents if isinstance(contents, ArrayObject) else [contents]:
        _check_stream(stream)
    for obj in _drawn_xobjects(_page_content(page), page.get("/Resources"), set()):
        _check_stream(obj)


def compute_legacy_key(pages: List[PageObject]) -> str:
    """Key used before v2 (content streams only); needed to honour existing manifests."""
    h = hashlib.sha256()
    for page in pages:
        data = _page_content(page)
        h.update(len(data).to_bytes(8, "big"))
        h.update(data)
    return h.hexdigest()


def compute_content_key(pages: List[PageObject]) -> str:
    """
    SHA-256 over what each page shows: its content stream, the images and
    forms it draws, and its characters.

    The content stream alone is not enough: pages drawn through a form or
    image can share an identical stream ("/Fm0 Do"), as can pages using
    differently encoded font subsets. Fonts are not hashed because a
    re-export may subset them differently, and characters are sorted without
    whitespace so that a pypdf upgrade that changes text layout does not
    change the key. Independent of run date and output filename.
    """
    h = hashlib.sha256()

    def add(data: bytes) -> None:
        h.update(len(data).to_bytes(8, "big"))
        h.update(data)

    for page in pages:
        content = _page_content(page)
        add(content)
        for obj in _drawn_xobjects(content, page.get("/Resources"), set()):
            # Images stay encoded: decoding may need optional libraries
            add(obj.get_data() if obj.get("/Subtype") == "/Form" else obj._data)
        chars = sorted(c for c in (page.extract_text() or "") if not c.isspace())
        add("".join(chars).encode("utf-8", "surrogatepass"))
    return KEY_V2_PREFIX + h.hexdigest()


def detach_from_document(page: PageObject) -> None:
    """
    Remove references from a page to other pages of the statement file
    (internal links, form-field trees, article threads). pypdf copies
    whatever a page refers to, so these would embed other patients' pages in
    this patient's bill. Web links and the visible appearance are kept.
    """
    for page_key in ("/B", "/AA"):
        page.pop(NameObject(page_key), None)
    annots = page.get("/Annots")
    annots = annots.get_object() if annots is not None else None
    for ref in annots or []:
        annot = ref.get_object()
        if not hasattr(annot, "pop"):
            continue
        for annot_key in ("/Dest", "/P", "/Parent", "/Popup", "/IRT", "/AA"):
            annot.pop(NameObject(annot_key), None)
        action = annot.get("/A")
        action = action.get_object() if action is not None else None
        if action is not None and (action.get("/S") != "/URI" or "/Next" in action):
            annot.pop(NameObject("/A"), None)


# ── Filesystem Helpers ─────────────────────────────────────────────────────

def _fsync_dir(directory: Path) -> None:
    """
    Persist directory entries (new/renamed files). No-op where unsupported
    (Windows, some SMB/FUSE mounts); real I/O errors propagate.
    """
    if os.name == "nt":
        return
    fd = os.open(str(directory), os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError as e:
        if e.errno not in FSYNC_UNSUPPORTED:
            raise
    finally:
        os.close(fd)


def _current_umask() -> int:
    """Read the process umask (os.umask has no read-only form)."""
    mask = os.umask(0)
    os.umask(mask)
    return mask


def _candidate_name(stem: str, counter: int) -> str:
    """'stem.pdf', then 'stem_1.pdf', 'stem_2.pdf', …"""
    return f"{stem}.pdf" if counter == 0 else f"{stem}_{counter}.pdf"


def _next_free_name(directory: Path, stem: str, taken: Set[str]) -> str:
    """First candidate name that neither exists on disk nor is in `taken`."""
    counter = 0
    while True:
        name = _candidate_name(stem, counter)
        if name not in taken and not (directory / name).exists():
            return name
        counter += 1


def _publish_noclobber(tmp: Path, dest: Path) -> bool:
    """
    Atomically expose `tmp` as `dest` without overwriting an existing file.

    Returns False if `dest` already exists. Uses a hard link (atomic
    create-if-absent); falls back to exists-check + os.replace on
    filesystems without hard links (FAT/exFAT, some SMB shares), which is
    safe because the run lock excludes concurrent writers.
    """
    try:
        os.link(str(tmp), str(dest))
        return True
    except FileExistsError:
        # A retransmitted NFS LINK reports "exists" for the link it just made
        with contextlib.suppress(OSError):
            return os.path.samefile(tmp, dest)
        return False
    except OSError:
        if dest.exists():
            return False
        os.replace(str(tmp), str(dest))
        return True


def write_pdf_atomic(writer: PdfWriter, output_dir: Path, stem: str, umask: int) -> Path:
    """
    Write `writer` to `output_dir` under the first free name derived from
    `stem`. The file appears complete or not at all; existing files are
    never overwritten.
    """
    fd, tmp_name = tempfile.mkstemp(prefix=TMP_PREFIX, suffix=".pdf", dir=str(output_dir))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            writer.write(f)
            f.flush()
            os.fsync(f.fileno())
        # mkstemp creates 0600; keep the permissions a plain open() would give
        try:
            os.chmod(str(tmp), 0o666 & ~umask)
        except OSError as e:
            logging.debug(f"  Could not set permissions on {tmp.name}: {e}")

        counter = 0
        while True:
            dest = output_dir / _candidate_name(stem, counter)
            if _publish_noclobber(tmp, dest):
                break
            counter += 1
        _fsync_dir(output_dir)
        return dest
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


def sweep_stale_tmp(output_dir: Path) -> None:
    """Remove temp files left in a directory by a run killed mid-write (call under lock)."""
    for p in output_dir.glob(f"{TMP_PREFIX}*"):
        try:
            p.unlink()
            logging.info(f"Removed stale temp file from interrupted run: {p.name}")
        except FileNotFoundError:
            pass
        except OSError as e:
            logging.warning(f"Could not remove stale temp file {p.name}: {e}")


def move_to_processed(src: Path, processed_dir: Path) -> Path:
    """
    Move an original into processed/ without overwriting an earlier one. If
    processed/ is on another filesystem, the copy is complete and on disk
    before the original is removed; a copy that a killed run completed without
    getting to remove the original is reused instead of archived twice.
    """
    processed_dir.mkdir(exist_ok=True)
    sweep_stale_tmp(processed_dir)
    names = (processed_dir / f"{src.stem}{f'_{n}' if n else ''}{src.suffix}"
             for n in itertools.count())
    existing = list(itertools.takewhile(Path.exists, names))
    dest = processed_dir / f"{src.stem}{f'_{len(existing)}' if existing else ''}{src.suffix}"
    try:
        os.rename(str(src), str(dest))
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        for copy in existing:
            if filecmp.cmp(str(src), str(copy), shallow=False):
                with open(copy, "rb+") as f:  # the killed run may not have synced it
                    os.fsync(f.fileno())
                _fsync_dir(processed_dir)
                src.unlink()
                _fsync_dir(src.parent)
                return copy
        tmp = processed_dir / f"{TMP_PREFIX}{src.name}"
        try:
            with open(src, "rb") as fin, open(tmp, "wb") as fout:
                shutil.copyfileobj(fin, fout)
                fout.flush()
                os.fsync(fout.fileno())
            with contextlib.suppress(OSError):
                shutil.copystat(str(src), str(tmp))
            os.replace(str(tmp), str(dest))
        finally:
            with contextlib.suppress(FileNotFoundError):
                tmp.unlink()
        _fsync_dir(processed_dir)
        src.unlink()
    _fsync_dir(processed_dir)
    _fsync_dir(src.parent)
    return dest


class RunLock:
    """
    Exclusive, non-blocking advisory lock on `<directory>/.split_bills.lock`.

    The OS releases it when the process exits for any reason (crash, kill,
    container stop), so a stale lock file on disk never blocks a later run.
    """

    def __init__(self, directory: Path):
        self.path = directory / LOCK_NAME
        self._fh = None

    def acquire(self) -> bool:
        """
        Take the lock; False if another process holds it. Raises OSError if
        the lock file cannot be opened or the filesystem cannot lock.
        """
        fh = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            fh.close()
            if e.errno in LOCK_HELD:
                return False
            raise OSError(e.errno, f"cannot lock ({e.strerror})", str(self.path)) from e
        self._fh = fh
        return True

    def release(self) -> None:
        """Drop the lock (closing the handle releases it on every platform)."""
        if self._fh is not None:
            self._fh.close()
            self._fh = None


class Manifest:
    """
    Content keys of bills already written to the output directory.

    Stored as append-only JSON Lines; a torn final line from a killed run is
    ignored, and output PDFs missing from the manifest are recovered from
    their embedded content key. With persist=False (dry run) nothing is
    written to disk.
    """

    def __init__(self, output_dir: Path, persist: bool):
        self.output_dir = output_dir
        self.path = output_dir / MANIFEST_NAME
        self.persist = persist
        self.keys: Dict[str, str] = {}

    def load(self) -> None:
        """Read the manifest, then index any output PDFs it does not list."""
        if not self.output_dir.is_dir():
            return
        last_write: Optional[float] = None
        if self.path.exists():
            last_write = self.path.stat().st_mtime
            # errors="replace": a block damaged by power loss must cost one line, not the run
            with open(self.path, encoding="utf-8", errors="replace") as f:
                for lineno, line in enumerate(f, 1):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                        self.keys[str(rec["key"])] = str(rec["file"])
                    except (ValueError, KeyError, TypeError):
                        logging.warning(
                            f"Ignoring unreadable manifest line {lineno} "
                            f"(likely a write cut off by an interrupted run)"
                        )
        self._recover_unlisted_outputs(last_write)

    def _recover_unlisted_outputs(self, last_write: Optional[float]) -> None:
        """
        Pick up bills published just before a crash but not yet recorded. A
        listed name is re-checked if the file is newer than the manifest: it
        may be a new bill reusing the name of one that was moved away.
        """
        listed = set(self.keys.values())
        for p in sorted(self.output_dir.iterdir()):
            if (not p.is_file() or p.suffix.lower() != ".pdf"
                    or p.name.startswith(TMP_PREFIX)):
                continue
            try:
                if (p.name in listed and last_write is not None
                        and p.stat().st_mtime < last_write - RECOVERY_SLACK_SECONDS):
                    continue
                with open(p, "rb") as fh:
                    meta = PdfReader(fh).metadata
                    key = meta.get(CONTENT_KEY_META) if meta else None
            except Exception as e:
                logging.warning(
                    f"Could not check whether {p.name} is a recorded bill ({e}); "
                    f"if it is not, it may be written again"
                )
                continue
            if key and str(key) not in self.keys:
                logging.info(f"Recovered unrecorded output into manifest: {p.name}")
                self.record(str(key), p.name, source="(recovered)")

    def record(self, key: str, filename: str, source: str) -> None:
        """
        Remember `key`; on disk, append one fsynced line, first ending any
        line left incomplete by a crash or full disk so it cannot swallow this one.
        """
        self.keys[key] = filename
        if not self.persist:
            return
        line = json.dumps({
            "key": key,
            "file": filename,
            "source": source,
            "written": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        })
        data = line.encode("utf-8") + b"\n"
        with open(self.path, "a+b") as f:
            size = f.seek(0, os.SEEK_END)
            if size:
                f.seek(size - 1)
                if f.read(1) != b"\n":
                    data = b"\n" + data
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if not size:
            _fsync_dir(self.output_dir)


@dataclass
class RunContext:
    """Per-run settings and state shared by every input file."""
    output_dir: Path
    as_of_date: date
    dry_run: bool
    strict: bool
    force: bool
    manifest: Manifest
    umask: int
    run_keys: Set[str] = field(default_factory=set)
    planned_names: Set[str] = field(default_factory=set)
    legacy_claims: Dict[str, str] = field(default_factory=dict)


# ── Processing ─────────────────────────────────────────────────────────────

def load_pdf(file_path: Path) -> PdfReader:
    """Open an input PDF, refusing truncated or undecryptable files."""
    data = file_path.read_bytes()
    if b"%%EOF" not in data[-EOF_SCAN_BYTES:]:
        raise InputError("missing %%EOF trailer — file is truncated or still being copied")
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted and not reader.decrypt(""):
        raise InputError("PDF is password-protected")
    if reader.metadata and reader.metadata.get(CONTENT_KEY_META):
        raise AlreadySplitError()

    # pypdf skips page objects it cannot read; compare with the count the file declares
    declared = reader.trailer["/Root"]["/Pages"].get("/Count")
    readable = sum(1 for _ in reader.pages)
    if declared is not None and int(declared) != readable:
        raise InputError(f"file declares {int(declared)} page(s) but {readable} are readable")
    return reader


def split_into_bills(reader: PdfReader, strict: bool) -> Tuple[List[Bill], List[int]]:
    """
    Group pages into bills. Returns (bills, orphan_page_numbers).

    Text extraction errors propagate so the caller can reject the whole
    file before anything is written.
    """
    bills: List[Bill] = []
    orphans: List[int] = []

    for page_num, page in enumerate(reader.pages, 1):
        try:
            check_page(page)
        except InputError as e:
            raise InputError(f"page {page_num}: {e}") from e
        text = page.extract_text() or ""
        markers = list(BILL_START_RE.finditer(text))
        if markers:
            try:
                patient = extract_patient_name(text, strict)
                if strict and clean_filename(patient) == UNKNOWN_PATIENT:
                    raise ValueError(f"Patient name {patient!r} has no usable characters.")
            except ValueError as e:
                raise ValueError(f"page {page_num}: {e}") from e
            names = {clean_filename(extract_patient_name(text[m.start():])) for m in markers}
            if len(names) > 1:
                if strict:
                    raise ValueError(
                        f"page {page_num}: {len(names)} different names after '{BILL_START_MARKER}'"
                    )
                logging.warning(
                    f"  Page {page_num} has {len(names)} different names after "
                    f"'{BILL_START_MARKER}'; saved as one bill for '{patient}' — check it"
                )
            bills.append(Bill(patient=patient, first_page=page_num, pages=[page], text=text))
        elif bills:
            if not text.strip() and _page_content(page).strip():
                if strict:
                    raise ValueError(
                        f"page {page_num}: no readable text, so it may belong to another patient"
                    )
                logging.warning(
                    f"  Page {page_num} has no readable text; kept with the bill for "
                    f"'{bills[-1].patient}' — check that it belongs there"
                )
            bills[-1].pages.append(page)
            bills[-1].text += "\n" + text
        else:
            orphans.append(page_num)

    return bills, orphans


def build_stem(patient_name: str, as_of_date: date, bucket: Optional[str]) -> str:
    """'<Patient> - MM-DD-YYYY[ - <bucket>]' (no extension)."""
    bucket_str = f" - {bucket}" if bucket else ""
    return f"{clean_filename(patient_name)} - {as_of_date.strftime('%m-%d-%Y')}{bucket_str}"


def _written_under_legacy_key(bill: Bill, key: str, ctx: RunContext) -> bool:
    """
    True if an earlier version of this tool already wrote this bill.

    Legacy keys can be shared by different bills, so the recorded file is
    compared when it is still there; otherwise the match is trusted for one
    bill per run and logged as a warning.
    """
    legacy = compute_legacy_key(bill.pages)
    name = ctx.manifest.keys.get(legacy)
    if name is None or ctx.legacy_claims.get(legacy, key) != key:
        return False
    path = ctx.output_dir / name
    comparable = False
    if path.is_file():
        try:
            with open(path, "rb") as f:
                recorded = PdfReader(f)
                # A different embedded key means a later bill reused the name
                comparable = (recorded.metadata or {}).get(CONTENT_KEY_META) == legacy
                if comparable and compute_content_key(list(recorded.pages)) != key:
                    return False
        except Exception as e:
            logging.warning(f"  Existing bill '{name}' is unreadable ({e}); writing a new copy")
            return False
    if not comparable:
        logging.warning(
            f"  '{bill.patient}' (p.{bill.first_page}) matches '{name}' from an earlier version, "
            f"which is no longer in the output directory to compare; use --force if it is missing"
        )
    ctx.legacy_claims[legacy] = key
    ctx.manifest.record(key, name, source="(upgraded)")
    return True


def _save_bill(bill: Bill, bucket: Optional[str], source_name: str, ctx: RunContext) -> bool:
    """
    Write one bill unless its content was already written.
    Returns True if written (or would be, in dry run), False if skipped.
    """
    key = compute_content_key(bill.pages)

    if key in ctx.run_keys or (not ctx.force and (
            key in ctx.manifest.keys or _written_under_legacy_key(bill, key, ctx))):
        name = ctx.manifest.keys.get(key, "?")
        gone = "" if ctx.dry_run or (ctx.output_dir / name).exists() else ", since moved or deleted"
        logging.info(
            f"  [SKIP] Already written as '{name}'{gone} "
            f"(pages from {source_name} p.{bill.first_page})"
        )
        return False

    stem = build_stem(bill.patient, ctx.as_of_date, bucket)

    if ctx.dry_run:
        name = _next_free_name(ctx.output_dir, stem, ctx.planned_names)
        ctx.planned_names.add(name)
        ctx.run_keys.add(key)
        ctx.manifest.record(key, name, source_name)
        logging.info(f"  [DRY-RUN] Would save: {name}")
        return True

    writer = PdfWriter()
    for page in bill.pages:
        detach_from_document(page)
        writer.add_page(page)
    writer.add_metadata({CONTENT_KEY_META: key})

    output_path = write_pdf_atomic(writer, ctx.output_dir, stem, ctx.umask)
    ctx.run_keys.add(key)
    ctx.manifest.record(key, output_path.name, source_name)
    logging.info(f"  -> Saved: {output_path.name}")
    return True


def process_pdf(file_path: Path, ctx: RunContext) -> Tuple[int, int, int]:
    """
    Process a single consolidated PDF.

    Returns (bills_written, bills_skipped_as_duplicates, errors). The whole
    file is parsed and validated first; in strict mode any data-quality
    issue fails the file before a single bill is written.
    """
    logging.info(f"Processing: {file_path.name}")

    try:
        reader = load_pdf(file_path)
        bills, orphans = split_into_bills(reader, ctx.strict)
        if not bills:
            raise InputError(f"no '{BILL_START_MARKER}' marker on any page; nothing to split")
        if orphans and ctx.strict:
            raise InputError(f"page(s) {orphans} come before the first '{BILL_START_MARKER}'")
        buckets = [calculate_days_overdue(b.text, ctx.as_of_date, ctx.strict) for b in bills]
    except AlreadySplitError:
        raise
    except Exception as e:
        logging.error(f"  ERROR: {file_path.name}: {e} — nothing written from this file")
        return 0, 0, 1

    errors = 0
    if orphans:
        logging.error(
            f"  ERROR: page(s) {orphans} come before the first '{BILL_START_MARKER}' "
            f"and belong to no bill; original will be left in place"
        )
        errors += 1

    written = skipped = 0
    for bill, bucket in zip(bills, buckets):
        try:
            if _save_bill(bill, bucket, file_path.name, ctx):
                written += 1
            else:
                skipped += 1
        except Exception as e:
            logging.error(f"  ERROR saving bill for '{bill.patient}' (p.{bill.first_page}): {e}")
            errors += 1

    return written, skipped, errors


# ── CLI & Main ─────────────────────────────────────────────────────────────

def _parse_as_of(value: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid date '{value}' (expected YYYY-MM-DD)")


def _parse_regex(value: str) -> "re.Pattern[str]":
    try:
        return re.compile(value)
    except re.error as e:
        raise argparse.ArgumentTypeError(f"invalid regex '{value}': {e}")


def _parse_min_age(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid number of seconds '{value}'")
    if not 0 <= seconds < float("inf"):  # NaN would silently switch the check off
        raise argparse.ArgumentTypeError("--min-age must be a finite number >= 0")
    return seconds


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
        type=_parse_as_of,
        default=None,
        help="Date to use for aging calculations (YYYY-MM-DD). Defaults to today "
             "in the local timezone (set TZ in containers)."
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
        "--force",
        action="store_true",
        help="Write bills even if the manifest shows they were written by an earlier run"
    )

    parser.add_argument(
        "--min-age",
        type=_parse_min_age,
        default=0.0,
        metavar="SECONDS",
        help="Skip input files modified less than SECONDS ago (still being copied). Default: 0"
    )

    parser.add_argument(
        "--pdf-pattern",
        type=_parse_regex,
        default=re.compile(DEFAULT_PDF_PATTERN),
        help=f"Regex pattern for matching input PDF filenames (default: {DEFAULT_PDF_PATTERN})"
    )

    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Enable debug logging"
    )

    return parser.parse_args()


def _today() -> date:
    """
    Today in the local timezone. The C library silently treats an unknown TZ
    (typo, or no tzdata in a slim container) as UTC, which shifts filenames
    and aging by a day every evening, so an unusable TZ is an error instead.
    """
    tz = os.environ.get("TZ", "").lstrip(":")
    # Unset, UTC, a file path that exists, or a POSIX rule such as EST5EDT
    if (tz in ("", "UTC", "GMT") or (os.path.isabs(tz) and os.path.exists(tz))
            or re.match(r"(<[^>]+>|[A-Za-z]{3,})[+-]?\d", tz)):
        return date.today()
    try:
        return datetime.now(ZoneInfo(tz)).date()
    except (ZoneInfoNotFoundError, ValueError, OSError) as e:
        raise InputError(
            f"timezone TZ='{tz}' is unknown on this system; fix TZ, install tzdata, "
            f"or pass --as-of-date"
        ) from e


def _file_signature(path: Path) -> Tuple[int, int, int]:
    """Identity of a file's current content: changes if it is replaced or rewritten."""
    st = path.stat()
    return st.st_ino, st.st_size, st.st_mtime_ns


def _install_signal_handlers() -> None:
    """
    Turn SIGTERM (container stop, systemd, kill) and SIGHUP (terminal or SSH
    session closed; not on Windows) into SystemExit so cleanup runs.
    """
    def _handler(signum, _frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, _handler)
    # Left ignored under nohup, which is how the user asked to survive it
    if hasattr(signal, "SIGHUP") and signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
        signal.signal(signal.SIGHUP, _handler)


def _select_inputs(input_dir: Path, pattern: "re.Pattern[str]", min_age: float) -> List[Path]:
    """Matching input files, oldest-name first, minus files still being written."""
    now = time.time()
    selected: List[Path] = []
    unmatched_pdfs = 0
    for f in sorted(input_dir.iterdir()):
        if not f.is_file():
            continue
        if not pattern.match(f.name):
            if f.suffix.lower() == ".pdf":
                unmatched_pdfs += 1
                if f.name.lower().startswith("statement"):
                    logging.warning(f"Not processed, name does not match --pdf-pattern: {f.name}")
                logging.debug(f"Ignoring (pattern mismatch): {f.name}")
            continue
        try:
            age = now - f.stat().st_mtime
        except FileNotFoundError:
            logging.warning(f"Skipping {f.name}: it was removed while the run was starting")
            continue
        # abs(): a file server's clock may be slightly ahead of this machine's
        if abs(age) < min_age:
            logging.warning(
                f"Skipping {f.name}: modified {age:.0f}s ago (< --min-age {min_age:.0f}s); "
                f"it will be picked up on a later run"
            )
            continue
        if age < -60:
            logging.warning(f"{f.name} has a modification time in the future; check the clocks")
        selected.append(f)
    if unmatched_pdfs:
        logging.info(f"Ignored {unmatched_pdfs} PDF(s) not matching --pdf-pattern (use -v to list)")
    return selected


def main() -> int:
    args = parse_args()
    setup_logging(args.verbose)
    _install_signal_handlers()
    try:
        return run(args)
    except (InputError, OSError) as e:
        logging.error(f"Cannot continue: {e}")
        return 1


def run(args: argparse.Namespace) -> int:
    """Process every matching input file; returns the exit code."""
    # Absolute, so the log shows where bills really go (run.sh changes directory)
    input_dir = Path(args.input_dir).resolve()
    output_dir = Path(args.output_dir).resolve()
    as_of_date: date = args.as_of_date or _today()
    logging.info(f"Input: {input_dir} | Output: {output_dir}")

    if not input_dir.is_dir():
        logging.error(f"Input directory does not exist: {input_dir}")
        return 1
    if output_dir.exists() and not output_dir.is_dir():
        logging.error(f"Output path exists and is not a directory: {output_dir}")
        return 1

    locks: List[RunLock] = []
    try:
        if not output_dir.exists():
            logging.warning(
                f"Output directory does not exist{'' if args.dry_run else ' and will be created'}: "
                f"{output_dir} — if it should be a mounted share, the mount is missing and "
                f"bills written earlier will not be recognized"
            )
        if not args.dry_run:
            output_dir.mkdir(parents=True, exist_ok=True)
            lock_dirs = [output_dir]
            if args.delete_originals and not os.path.samefile(input_dir, output_dir):
                lock_dirs.append(input_dir)
            for d in lock_dirs:
                lock = RunLock(d)
                if not lock.acquire():
                    logging.error(f"Another instance is running (lock held: {lock.path}). Exiting.")
                    return 1
                locks.append(lock)
            sweep_stale_tmp(output_dir)

        manifest = Manifest(output_dir, persist=not args.dry_run)
        manifest.load()

        pdfs = _select_inputs(input_dir, args.pdf_pattern, args.min_age)
        if not pdfs:
            logging.warning(
                f"No matching PDF files found in {input_dir} "
                f"(pattern: {args.pdf_pattern.pattern})"
            )
            return 0

        logging.info(f"Found {len(pdfs)} PDF(s) to process")
        logging.info(
            f"Using as-of date: {as_of_date.isoformat()} "
            f"(local timezone: {time.strftime('%Z')})"
        )
        if args.dry_run:
            logging.info("DRY RUN: No files will be written")
        if args.strict:
            logging.info("STRICT MODE: Will abort on data quality issues")

        ctx = RunContext(
            output_dir=output_dir,
            as_of_date=as_of_date,
            dry_run=args.dry_run,
            strict=args.strict,
            force=args.force,
            manifest=manifest,
            umask=_current_umask(),
        )
        processed_dir = input_dir / "processed"
        total_written = total_skipped = total_errors = 0

        for pdf_path in pdfs:
            try:
                signature = _file_signature(pdf_path)
                written, skipped, errors = process_pdf(pdf_path, ctx)
            except AlreadySplitError:
                logging.info(f"  Ignored: {pdf_path.name} is a bill written by this tool")
                continue
            except Exception as e:
                logging.error(f"FATAL ERROR processing {pdf_path.name}: {e}")
                written, skipped, errors = 0, 0, 1

            total_written += written
            total_skipped += skipped
            total_errors += errors

            if errors:
                if args.strict:
                    logging.error("Aborting due to strict mode")
                    return 1
                continue

            if args.delete_originals and not args.dry_run:
                try:
                    if _file_signature(pdf_path) != signature:
                        raise InputError("it changed while being split; the next run will read it again")
                    dest = move_to_processed(pdf_path, processed_dir)
                    logging.info(f"  Moved original to processed/{dest.name}")
                except Exception as e:
                    logging.error(f"  ERROR moving {pdf_path.name} to processed/: {e}")
                    total_errors += 1

        logging.info("=" * 50)
        logging.info(
            f"Done. Bills {'to write' if args.dry_run else 'written'}: {total_written}, "
            f"already written (skipped): {total_skipped}"
        )
        if total_errors:
            logging.warning(f"Errors encountered: {total_errors} (affected originals left in place)")
        if args.dry_run:
            logging.info("(This was a dry run — no files were written)")

        return 0 if total_errors == 0 else 1
    finally:
        for lock in locks:
            lock.release()


if __name__ == "__main__":
    sys.exit(main())
