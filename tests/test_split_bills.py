"""Failure-injection tests for split_bills.py. All PDFs are generated; no real data."""

import contextlib
import errno
import json
import logging
import os
import signal
import sys
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import split_bills as sb  # noqa: E402

NAME = "Statements_20261201_101010_1.pdf"


def bill(name, amount="10.00", marker="ADDRESSEE:"):
    """Text lines of a one-page statement."""
    return [f"{marker} {name}", "Date Ref", f"11/01/2026 visit {amount}", "0 - 30 Days"]


def build_pdf(pages, as_form=False, compress=False, page_extra=None):
    """
    Minimal PDF, one page per list of lines. as_form draws the text through a
    form, so every page has the same content stream. page_extra maps a page
    index to raw page-dictionary entries. Returns (bytes, object offsets,
    page object numbers).
    """
    objs = {1: b"<</Type/Catalog/Pages 2 0 R>>",
            3: b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"}
    kids = []

    def add(body):
        num = max(max(objs) + 1, 4)
        objs[num] = body
        return num

    def stream(data, entries=b""):
        if compress:
            data, entries = zlib.compress(data), entries + b"/Filter/FlateDecode"
        return b"<<%s/Length %d>>\nstream\n%s\nendstream" % (entries, len(data), data)

    for i, lines in enumerate(pages):
        text = b" ".join(b"(%s) Tj T*" % line.encode("latin-1") for line in lines)
        content = b"BT /F1 12 Tf 14 TL 50 750 Td " + text + b" ET" if lines else b"0 0 9 9 re f"
        res = b"/Font<</F1 3 0 R>>"
        if as_form:
            form = add(stream(content, b"/Type/XObject/Subtype/Form/BBox[0 0 612 792]"
                                       b"/Resources<<" + res + b">>"))
            content, res = b"q /Fm0 Do Q", res + b"/XObject<</Fm0 %d 0 R>>" % form
        body = add(stream(content))
        kids.append(add(b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents %d 0 R"
                        b"/Resources<<%s>>%s>>" % (body, res, (page_extra or {}).get(i, b""))))
    objs[2] = b"<</Type/Pages/Count %d/Kids[%s]>>" % (
        len(kids), b" ".join(b"%d 0 R" % k for k in kids))

    out, offsets = b"%PDF-1.4\n", {}
    for num in sorted(objs):
        offsets[num] = len(out)
        out += b"%d 0 obj\n%s\nendobj\n" % (num, objs[num])
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % offsets[n] for n in sorted(objs))
    out += b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return out, offsets, kids


class SplitterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.inp, self.out = Path(tmp.name, "in"), Path(tmp.name, "out")
        self.inp.mkdir()
        self.out.mkdir()
        self.src = self.inp / NAME
        self.manifest = self.out / sb.MANIFEST_NAME
        for name in ("pypdf", "root"):
            self.addCleanup(logging.getLogger(name).setLevel, logging.getLogger(name).level)
        logging.getLogger("pypdf").setLevel(logging.CRITICAL)

    def run_cli(self, *args, inp=None, out=None):
        """Run main(); returns (exit code, log text)."""
        argv = ["split_bills.py", "-i", str(inp or self.inp), "-o", str(out or self.out), *args]
        with mock.patch.object(sys, "argv", argv), \
                mock.patch.object(sb, "_install_signal_handlers"), \
                self.assertLogs(level="INFO") as logs:
            code = sb.main()
        return code, "\n".join(logs.output)

    def write(self, *pages, **kwargs):
        self.src.write_bytes(build_pdf(pages, **kwargs)[0])

    def bills(self, directory=None):
        return sorted(p.name.split(" - ")[0] for p in (directory or self.out).glob("*.pdf"))

    # ── Bill identity ──

    def test_bills_with_identical_streams_are_all_written(self):
        self.write(bill("Al A"), bill("Bo B"), bill("Cy C"), as_form=True)
        self.assertEqual(self.run_cli("--delete-originals")[0], 0)
        self.assertEqual(self.bills(), ["Al A", "Bo B", "Cy C"])

    def test_rerun_writes_nothing_new(self):
        self.write(bill("Al A"), bill("Bo B"))
        self.run_cli()
        self.run_cli("--as-of-date", "2026-12-31")
        self.assertEqual(self.bills(), ["Al A", "Bo B"])

    def _write_as_old_version(self):
        with mock.patch.object(sb, "compute_content_key", sb.compute_legacy_key):
            self.run_cli()

    def test_upgrade_does_not_duplicate_old_bills(self):
        self.write(bill("Al A"), bill("Bo B"))
        self._write_as_old_version()
        self.run_cli()
        self.assertEqual(self.bills(), ["Al A", "Bo B"])
        self.assertIn(sb.KEY_V2_PREFIX, self.manifest.read_text())

    def test_upgrade_with_bills_moved_away_skips_with_warning(self):
        self.write(bill("Al A"))
        self._write_as_old_version()
        for p in self.out.glob("*.pdf"):
            p.unlink()
        self.assertIn("--force if it is missing", self.run_cli()[1])
        self.assertEqual(self.bills(), [])

    def test_upgrade_writes_bills_the_old_version_dropped(self):
        self.write(bill("Al A"), bill("Bo B"), as_form=True)
        self._write_as_old_version()
        self.assertEqual(self.bills(), ["Al A"])
        self.run_cli()
        self.assertEqual(self.bills(), ["Al A", "Bo B"])

    # ── Input ──

    def test_unreadable_page_rejects_file(self):
        data, offsets, kids = build_pdf([bill("Al A"), bill("Bo B"), bill("Cy C")])
        at = offsets[kids[1]]
        self.src.write_bytes(data[:at] + b"#" * 20 + data[at + 20:])
        code, _ = self.run_cli("--delete-originals")
        self.assertEqual((code, self.bills(), self.src.exists()), (1, [], True))

    def test_damaged_stream_rejects_file(self):
        for as_form in (False, True):
            with self.subTest(as_form=as_form):
                data, _, _ = build_pdf([bill("Al A"), bill("Bo B")], as_form=as_form, compress=True)
                at = data.index(b"stream\n", data.index(b"/Type/Page/")) + 7
                self.src.write_bytes(data[:at + 8] + b"\0" * 8 + data[at + 16:])
                code, log = self.run_cli("--delete-originals")
                self.assertEqual((code, self.bills(), self.src.exists()), (1, [], True))
                self.assertIn("page data is damaged", log)

    def test_space_before_colon_still_starts_a_bill(self):
        self.write(bill("Al A"), bill("Bo B", marker="ADDRESSEE :"))
        self.run_cli()
        self.assertEqual(self.bills(), ["Al A", "Bo B"])

    def test_page_without_text_warns(self):
        self.write(bill("Al A"), [])
        code, log = self.run_cli("--strict")
        self.assertEqual((code, self.bills()), (1, []))
        self.assertIn("may belong to another patient", log)
        self.assertIn("no readable text", self.run_cli()[1])

    def test_two_patients_on_one_page(self):
        self.write(bill("Al A") + bill("Bo B"))
        code, _ = self.run_cli("--strict")
        self.assertEqual((code, self.bills()), (1, []))
        self.assertIn("2 different names", self.run_cli()[1])

    def test_internal_link_does_not_embed_other_patient(self):
        page2 = build_pdf([bill("Al A"), bill("Bo Secret")])[2][1]
        link = (b"/Annots[<</Type/Annot/Subtype/Link/Rect[0 0 9 9]/Dest[%d 0 R/Fit]>>"
                b"<</Type/Annot/Subtype/Link/Rect[0 0 9 9]/A<</S/GoTo/D[%d 0 R/Fit]>>>>"
                b"<</Type/Annot/Subtype/Link/Rect[0 0 9 9]/A<</S/URI/URI(pay)>>>>]"
                % (page2, page2))
        self.write(bill("Al A"), bill("Bo Secret"), page_extra={0: link})
        self.run_cli()
        data = next(self.out.glob("Al A*")).read_bytes()
        self.assertNotIn(b"Secret", data)
        self.assertIn(b"/URI (pay)", data)

    def test_file_replaced_during_run_is_not_moved(self):
        self.write(bill("Al A"))
        replacement = build_pdf([bill("Zed Z")])[0]
        real = Path.read_bytes

        def read_then_replace(path):
            data = real(path)
            path.write_bytes(replacement)
            return data

        with mock.patch.object(Path, "read_bytes", read_then_replace):
            self.assertEqual(self.run_cli("--delete-originals")[0], 1)
        self.run_cli("--delete-originals")
        self.assertEqual(self.bills(), ["Al A", "Zed Z"])

    def test_own_output_is_not_treated_as_input(self):
        self.write(bill("Al A"))
        for _ in range(2):
            self.run_cli("--pdf-pattern", r".*\.pdf$", "--delete-originals", out=self.inp)
        self.assertEqual(self.bills(self.inp), ["Al A"])

    # ── Clock and environment ──

    def test_future_mtime(self):
        self.write(bill("Al A"))
        os.utime(self.src, (time.time() + 20, time.time() + 20))
        self.run_cli("--min-age", "60")
        self.assertEqual(self.bills(), [])
        self.run_cli()
        self.assertEqual(self.bills(), ["Al A"])

    def test_unknown_tz_stops_run_unless_date_is_given(self):
        self.write(bill("Al A"))
        with mock.patch.dict(os.environ, {"TZ": "America/NewYork"}):
            code, log = self.run_cli()
            self.assertEqual((code, self.bills()), (1, []))
            self.assertIn("TZ='America/NewYork'", log)
            self.assertEqual(self.run_cli("--as-of-date", "2026-12-01")[0], 0)
        for tz in ("", "UTC", "EST5EDT", "<-03>3"):
            with mock.patch.dict(os.environ, {"TZ": tz}):
                sb._today()

    def test_missing_output_directory_warns(self):
        self.write(bill("Al A"))
        self.assertIn("mount is missing", self.run_cli(out=self.out / "new")[1])

    # ── Manifest ──

    def test_torn_line_does_not_swallow_next_record(self):
        self.write(bill("Al A"))
        self.manifest.write_bytes(b'\xff\x00{"key": "ab')
        self.assertEqual(self.run_cli()[0], 0)
        self.assertIn("file", json.loads(self.manifest.read_bytes().splitlines()[-1]))
        for p in self.out.glob("*.pdf"):
            p.unlink()
        self.run_cli()
        self.assertEqual(self.bills(), [])

    def test_crash_before_record_with_reused_name(self):
        self.write(bill("Al A"))
        self.run_cli()
        next(self.out.glob("*.pdf")).unlink()
        self.write(bill("Al A", amount="99.00"))

        def crash(*_args, **_kwargs):
            raise SystemExit(9)

        with mock.patch.object(sb.Manifest, "record", crash), self.assertRaises(SystemExit):
            self.run_cli()
        self.run_cli()
        self.assertEqual(self.bills(), ["Al A"])

    # ── Filesystem ──

    @unittest.skipIf(os.name == "nt", "POSIX only")
    def test_directory_fsync(self):
        for code, raises in ((errno.EINVAL, False), (errno.EIO, True)):
            with self.subTest(code=code), \
                    mock.patch.object(sb.os, "fsync", side_effect=OSError(code, "x")):
                with self.assertRaises(OSError) if raises else contextlib.nullcontext():
                    sb._fsync_dir(self.out)

    @unittest.skipIf(os.name == "nt", "POSIX only")
    def test_everything_written_is_owner_only(self):
        self.write(bill("Al A"))
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        self.manifest.touch(0o644)  # as left by earlier versions
        out = self.out / "new"
        self.run_cli("--delete-originals")
        self.run_cli("--force", out=out)  # original moved away: only creates the directory
        paths = [*self.out.iterdir(), out, self.inp / "processed"]
        self.assertGreaterEqual(len(paths), 5)
        self.assertEqual([p.name for p in paths if p.stat().st_mode & 0o077], [])

    def test_nfs_link_retry_is_not_a_collision(self):
        real, calls = os.link, []

        def link(src, dst):
            real(src, dst)
            calls.append(dst)
            if len(calls) == 1:
                raise FileExistsError(errno.EEXIST, "retransmitted")

        self.write(bill("Al A"))
        with mock.patch.object(sb.os, "link", link):
            self.run_cli()
        self.assertEqual(self.bills(), ["Al A"])

    def test_move_across_filesystems(self):
        self.write(bill("Al A"))
        original = self.src.read_bytes()
        with mock.patch.object(sb.os, "rename", side_effect=OSError(errno.EXDEV, "x")):
            with mock.patch.object(sb.shutil, "copyfileobj", side_effect=OSError(errno.ENOSPC, "x")):
                self.assertEqual(self.run_cli("--delete-originals")[0], 1)
            self.assertEqual(list((self.inp / "processed").iterdir()), [])
            self.assertEqual(self.run_cli("--delete-originals")[0], 0)
        self.assertFalse(self.src.exists())
        self.assertEqual((self.inp / "processed" / NAME).read_bytes(), original)

    def test_move_across_filesystems_resumes_after_kill(self):
        self.write(bill("Al A"))
        original = self.src.read_bytes()
        done = self.inp / "processed"
        done.mkdir()
        (done / f"{sb.TMP_PREFIX}old.pdf").write_bytes(b"cut off")
        real = Path.unlink

        def killed(path, *args, **kwargs):
            if path == self.src.resolve():
                raise SystemExit(9)
            real(path, *args, **kwargs)

        with mock.patch.object(sb.os, "rename", side_effect=OSError(errno.EXDEV, "x")):
            with mock.patch.object(Path, "unlink", killed), self.assertRaises(SystemExit):
                self.run_cli("--delete-originals")
            self.assertEqual(self.run_cli("--delete-originals")[0], 0)
            self.assertFalse(self.src.exists())
            self.assertEqual([p.name for p in done.iterdir()], [NAME])
            # A different export under the same name is still kept next to it
            self.write(bill("Bo B"))
            self.assertEqual(self.run_cli("--delete-originals")[0], 0)
        self.assertEqual(len(list(done.iterdir())), 2)
        self.assertEqual((done / NAME).read_bytes(), original)

    def test_min_age_must_be_finite(self):
        for value in ("nan", "inf", "-1", "x"):
            with self.subTest(value=value), self.assertRaises(sb.argparse.ArgumentTypeError):
                sb._parse_min_age(value)

    @unittest.skipIf(os.name == "nt", "POSIX only")
    def test_sighup_cleans_up_unless_ignored(self):
        for start, installed in ((signal.SIG_DFL, True), (signal.SIG_IGN, False)):
            old = {s: signal.getsignal(s) for s in (signal.SIGHUP, signal.SIGTERM)}
            try:
                signal.signal(signal.SIGHUP, start)
                sb._install_signal_handlers()
                self.assertEqual(signal.getsignal(signal.SIGHUP) is not start, installed)
            finally:
                for s, handler in old.items():
                    signal.signal(s, handler)

    @unittest.skipIf(os.name == "nt", "POSIX only")
    def test_lock_errors_are_told_apart(self):
        self.write(bill("Al A"))
        for code, text in ((errno.ENOLCK, "cannot lock"), (errno.EAGAIN, "Another instance")):
            with self.subTest(code=code), \
                    mock.patch("fcntl.flock", side_effect=OSError(code, "x")):
                exit_code, log = self.run_cli()
                self.assertEqual(exit_code, 1)
                self.assertIn(text, log)

    def test_clean_filename(self):
        self.assertLessEqual(len(sb.clean_filename("漢" * 150).encode()), sb.MAX_NAME_BYTES)
        self.assertEqual(sb.clean_filename("..Al A Jr."), "Al A Jr.")
        self.assertEqual(sb.clean_filename("///"), sb.UNKNOWN_PATIENT)


if __name__ == "__main__":
    unittest.main()
