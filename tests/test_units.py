"""Unit tests: validators, the hybrid engine (with mocked readers - no network),
the new controls, and robustness on files that must not crash the process.

Run:  python tests/test_units.py      (stdlib unittest; no API key needed)
"""
import copy
import json
import os
import sys
import tempfile
import unittest
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import config  # noqa: E402
import db  # noqa: E402
import extractor  # noqa: E402
import local_extractor  # noqa: E402
import pipeline  # noqa: E402
import validators as V  # noqa: E402

TODAY = date(2026, 12, 3)
FIX = os.path.join(ROOT, "tests", "fixtures")


def fixture(stem):
    with open(os.path.join(FIX, stem + ".json")) as f:
        return json.load(f)


def engine(x, meta=None):
    """A fake reader that returns a fixed extraction."""
    def fn(b, n):
        return copy.deepcopy(x), dict(meta or {"model": "mock", "latency_ms": 1})
    return fn


class DBTest(unittest.TestCase):
    def setUp(self):
        fd, self.path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.con = db.connect(self.path)

    def tearDown(self):
        self.con.close()
        os.remove(self.path)

    def run_pipe(self, extract_fn, name="invoice.pdf", data=b"%PDF-1.4 test bytes"):
        events = list(pipeline.run(data + name.encode(), name, extract_fn, self.con, today=TODAY))
        return events[-1]["record"]


# --------------------------------------------------------------------------- validators
class Validators(unittest.TestCase):
    def test_gstin_checksum_valid(self):
        for g in ["27AABCA1234F1Z9", "29AAKFB5678K1ZQ", "07AACCZ9012M1ZY", config.BUYER_GSTIN]:
            self.assertTrue(V.gstin_valid(g), g)

    def test_gstin_checksum_invalid(self):
        self.assertFalse(V.gstin_valid("27AABCA1234F1Z5"))     # one wrong check character
        self.assertFalse(V.gstin_valid("27AABCA1234F1Y9"))     # 14th char must be Z
        self.assertFalse(V.gstin_valid("27AABCA1234"))         # too short

    def test_gstin_ocr_repair(self):
        self.assertEqual(V.gstin_repair("O7AACCZ9O12M1ZY"), "07AACCZ9012M1ZY")   # O in digit slots
        self.assertEqual(V.gstin_repair("07AACCZ9012MIZY"), "07AACCZ9012M1ZY")   # checksum picks I->1
        self.assertIsNone(V.gstin_repair("07AACCZ9012M1ZA"))                     # can't invent a check char

    def test_gstin_parts(self):
        self.assertEqual(V.gstin_state("29AAKFB5678K1ZQ"), "29")
        self.assertEqual(V.gstin_pan("29AAKFB5678K1ZQ"), "AAKFB5678K")

    def test_ifsc(self):
        self.assertTrue(V.ifsc_valid("HDFC0001234"))
        self.assertFalse(V.ifsc_valid("HDFC1001234"))
        self.assertEqual(V.ifsc_repair("10BA0001456"), "IOBA0001456")

    def test_amounts(self):
        self.assertEqual(V.parse_amount("Rs. 1,18,590.00"), 118590.0)
        self.assertEqual(V.parse_amount("₹ 2,00,000"), 200000.0)
        self.assertEqual(V.parse_amount("INR 118,590"), 118590.0)
        self.assertEqual(V.parse_amount("1,77,000"), 177000.0)
        self.assertEqual([a[0] for a in V.amounts_in("IGST @ 18% 18,090.00")], [18090.0])   # % ignored

    def test_dates(self):
        for s in ["03-Nov-2026", "03/11/2026", "2026-11-03", "3 November 2026", "Nov 3, 2026", "2026/11/03"]:
            self.assertEqual(V.parse_date(s), "2026-11-03", s)
        self.assertIsNone(V.parse_date("31-Feb-2026"))
        self.assertIsNone(V.parse_date("AOS-26-11-0412"))       # not a date inside an invoice number

    def test_invoice_key_ocr_confusions(self):
        self.assertEqual(V.invoice_key("INV-O0I5"), V.invoice_key("inv 0015"))
        self.assertEqual(V.invoice_key("BP/26/O451"), V.invoice_key("BP-26-0451"))
        self.assertNotEqual(V.invoice_key("INV-0015"), V.invoice_key("INV-0016"))

    def test_tax_type(self):
        self.assertEqual(V.tax_type_from_text("IGST @ 18%"), "IGST")
        self.assertEqual(V.tax_type_from_text("CGST 9% + SGST 9%"), "CGST+SGST")
        self.assertIsNone(V.tax_type_from_text("GST 18%"))


# --------------------------------------------------------------------------- hybrid engine
class Hybrid(DBTest):
    def setUp(self):
        super().setUp()
        self.base = fixture("01_happy_acme")
        self.base["field_source"] = {}

    def scanned(self, **changes):
        """Built-in reading of a scan (forces the AI to be consulted)."""
        x = copy.deepcopy(self.base)
        x["is_scanned"] = True
        x.update(changes)
        return x

    def test_ai_not_called_for_confident_digital_pdf(self):
        calls = []

        def ai(b, n):
            calls.append(n)
            return self.base, {}
        x, meta = extractor.hybrid_extract(b"x", "a.pdf", local_fn=engine(self.base), ai_fn=ai)
        self.assertEqual(calls, [])
        self.assertFalse(meta["ai_called"])
        self.assertIn("AI not called", meta["ai_reason"])

    def test_no_key_means_no_ai_but_reason_shown(self):
        x, meta = extractor.hybrid_extract(b"x", "a.pdf", local_fn=engine(self.scanned()), ai_fn=None)
        self.assertFalse(meta["ai_called"])
        self.assertIn("no API key", meta["ai_reason"])

    def test_agree_no_hold(self):
        fn = lambda b, n: extractor.hybrid_extract(b, n, local_fn=engine(self.scanned()),  # noqa: E731
                                                   ai_fn=engine(self.base))
        rec = self.run_pipe(fn)
        self.assertEqual(rec["decision"], "APPROVE", rec["reason_codes"])
        x = rec["extraction"]
        self.assertEqual(x["field_source"]["total_amount"], "both")
        self.assertAlmostEqual(x["field_confidence"]["total_amount"], 0.99)
        self.assertNotIn("ENGINE_CONFLICT", rec["reason_codes"])

    def test_conflict_on_total_holds(self):
        ai = copy.deepcopy(self.base)
        ai["total_amount"] = 181590.0
        fn = lambda b, n: extractor.hybrid_extract(b, n, local_fn=engine(self.scanned()),  # noqa: E731
                                                   ai_fn=engine(ai))
        rec = self.run_pipe(fn)
        self.assertEqual(rec["decision"], "HOLD")
        self.assertIn("ENGINE_CONFLICT", rec["reason_codes"])
        x = rec["extraction"]
        self.assertEqual(x["field_source"]["total_amount"], "conflict")
        self.assertEqual(x["field_confidence"]["total_amount"], 0.5)
        msg = next(r["msg"] for r in rec["reasons"] if r["code"] == "ENGINE_CONFLICT")
        self.assertIn("118590", msg)
        self.assertIn("181590", msg)

    def test_local_misses_invoice_number_ai_finds_it(self):
        local = self.scanned(invoice_number=None)
        local["field_confidence"]["invoice_number"] = 0.0
        fn = lambda b, n: extractor.hybrid_extract(b, n, local_fn=engine(local),  # noqa: E731
                                                   ai_fn=engine(self.base))
        rec = self.run_pipe(fn)
        self.assertEqual(rec["decision"], "APPROVE", rec["reason_codes"])
        self.assertEqual(rec["invoice_number"], "INV-A-7781")
        self.assertEqual(rec["extraction"]["field_source"]["invoice_number"], "AI")

    def test_ai_failure_falls_back_to_local(self):
        def broken(b, n):
            raise extractor.ExtractionError("HTTP 503")
        x, meta = extractor.hybrid_extract(b"x", "a.pdf", local_fn=engine(self.scanned()), ai_fn=broken)
        self.assertFalse(meta["ai_called"])
        self.assertIn("failed", meta["ai_reason"])
        self.assertEqual(x["total_amount"], 118590.0)


# --------------------------------------------------------------------------- AI model resolution
class ModelResolution(unittest.TestCase):
    """Google keeps retired models in ListModels but 404s them for new keys: probe, then fall back."""
    def setUp(self):
        self._list, self._probe = extractor.list_models, extractor.probe_model

    def tearDown(self):
        extractor.list_models, extractor.probe_model = self._list, self._probe

    def fake(self, listed, serving):
        extractor.list_models = lambda key: listed
        extractor.probe_model = lambda key, m: (True, "") if m in serving else (False, "HTTP 404: not available")

    def test_preferred_model_works(self):
        self.fake(["gemini-2.5-flash", "gemini-flash-latest"], {"gemini-2.5-flash", "gemini-flash-latest"})
        self.assertEqual(extractor.resolve_model("k", "gemini-2.5-flash")[:2], ("gemini-2.5-flash", True))

    def test_retired_model_falls_back(self):
        self.fake(["gemini-2.5-flash", "gemini-flash-latest", "gemini-3.0-flash"], {"gemini-flash-latest"})
        model, ok, msg = extractor.resolve_model("k", "gemini-2.5-flash")
        self.assertEqual((model, ok), ("gemini-flash-latest", True))
        self.assertIn("Using gemini-flash-latest", msg)

    def test_newest_flash_when_no_alias(self):
        self.fake(["gemini-2.5-flash", "gemini-3.0-flash", "gemini-3.0-flash-lite", "gemini-3.0-flash-tts"],
                  {"gemini-3.0-flash", "gemini-3.0-flash-lite"})
        self.assertEqual(extractor.resolve_model("k", "gemini-2.5-flash")[0], "gemini-3.0-flash")

    def test_nothing_answers_turns_ai_off(self):
        self.fake(["gemini-2.5-flash"], set())
        model, ok, _ = extractor.resolve_model("k", "gemini-2.5-flash")
        self.assertEqual((model, ok), (None, False))


class GeminiCall(unittest.TestCase):
    """Request shape and graceful degradation, with the HTTP layer mocked."""
    def setUp(self):
        self._post = extractor._post

    def tearDown(self):
        extractor._post = self._post

    def ok_response(self):
        body = {"vendor_name": "Acme Office Supplies Pvt Ltd", "invoice_number": "INV-A-7781",
                "total_amount": 118590, "invoice_date": "03-Nov-2026", "line_items": [],
                "field_confidence": {"total_amount": 0.97}, "is_scanned": False, "is_invoice": True}
        return {"candidates": [{"content": {"parts": [{"thought": True, "text": "thinking…"},
                                                      {"text": json.dumps(body)}]}}]}

    def test_low_thinking_requested_and_thought_parts_skipped(self):
        sent = []

        def fake(url, key, body, timeout=90):
            sent.append(body["generationConfig"])
            return self.ok_response()
        extractor._post = fake
        x, meta = extractor.gemini_extract(b"%PDF", "a.pdf", "k", "gemini-3.5-flash", timeout=30)
        self.assertEqual(sent[0]["thinkingConfig"], {"thinkingLevel": "low"})
        self.assertEqual(x["total_amount"], 118590.0)
        self.assertEqual(x["invoice_date"], "2026-11-03")
        self.assertEqual(x["field_confidence"]["total_amount"], config.AI_CONFIDENCE_CAP)   # capped

    def test_unsupported_setting_is_dropped_on_400(self):
        import io
        import urllib.error
        sent = []

        def fake(url, key, body, timeout=90):
            sent.append(dict(body["generationConfig"]))
            if "thinkingConfig" in body["generationConfig"]:
                raise urllib.error.HTTPError(url, 400, "bad", {}, io.BytesIO(b'{"error":{"message":"thinking"}}'))
            return self.ok_response()
        extractor._post = fake
        x, meta = extractor.gemini_extract(b"%PDF", "a.pdf", "k", "m", timeout=30)
        self.assertEqual(meta["attempts"], 2)
        self.assertNotIn("thinkingConfig", sent[1])
        self.assertIn("response_schema", sent[1])

    def test_timeout_raises_clearly(self):
        def fake(url, key, body, timeout=90):
            raise TimeoutError("The read operation timed out")
        extractor._post = fake
        with self.assertRaises(extractor.ExtractionError) as ctx:
            extractor.gemini_extract(b"%PDF", "a.pdf", "k", "m", timeout=30)
        self.assertIn("didn't answer", str(ctx.exception))


# --------------------------------------------------------------------------- controls
class Controls(DBTest):
    def test_tax_type_mismatch_holds(self):
        x = fixture("01_happy_acme")          # Acme is in Maharashtra (27); we're in Karnataka (29)
        x["tax_type"], x["tax_description"] = "CGST+SGST", "CGST 9% + SGST 9%"
        rec = self.run_pipe(engine(x))
        self.assertEqual(rec["decision"], "HOLD")
        self.assertIn("TAX_TYPE_MISMATCH", rec["reason_codes"])

    def test_tax_type_correct_passes(self):
        rec = self.run_pipe(engine(fixture("02_split_part1_brightpath")))   # intra-state CGST+SGST
        self.assertEqual(rec["decision"], "APPROVE", rec["reason_codes"])

    def test_gstin_invalid_holds(self):
        x = fixture("01_happy_acme")
        x["vendor_gstin"] = "27AABCA1234F1Z5"
        rec = self.run_pipe(engine(x))
        self.assertEqual(rec["decision"], "HOLD")
        self.assertIn("GSTIN_INVALID", rec["reason_codes"])

    def test_gstin_other_entity_holds(self):
        x = fixture("01_happy_acme")
        x["vendor_gstin"] = "27" + "AAKFB5678K" + "1Z"
        x["vendor_gstin"] += V.gstin_check_char(x["vendor_gstin"])           # valid GSTIN, BrightPath's PAN
        x["vendor_name"] = "Acme Office Supplies Pvt Ltd"
        rec = self.run_pipe(engine(x))
        self.assertEqual(rec["decision"], "HOLD")
        self.assertTrue({"PAN_MISMATCH", "GSTIN_MISMATCH"} & set(rec["reason_codes"]), rec["reason_codes"])

    def test_near_duplicate_holds(self):
        first = self.run_pipe(engine(fixture("09_grand_total_no_decimals")), "a.pdf")
        self.assertEqual(first["decision"], "APPROVE", first["reason_codes"])
        again = self.run_pipe(engine(fixture("10_near_duplicate_sunrise")), "b.pdf")
        self.assertEqual(again["decision"], "HOLD")
        self.assertIn("NEAR_DUPLICATE", again["reason_codes"])

    def test_near_duplicate_outside_window_passes(self):
        self.run_pipe(engine(fixture("09_grand_total_no_decimals")), "a.pdf")
        late = fixture("10_near_duplicate_sunrise")
        late["invoice_date"] = "2027-01-30"                                  # 86 days later
        rec = self.run_pipe(engine(late), "b.pdf")
        self.assertNotIn("NEAR_DUPLICATE", rec["reason_codes"])

    def test_ocr_confused_invoice_number_is_exact_duplicate(self):
        self.run_pipe(engine(fixture("01_happy_acme")), "a.pdf")
        x = fixture("01_happy_acme")
        x["invoice_number"] = "INV-A-778I"                                   # OCR read 1 as I
        rec = self.run_pipe(engine(x), "b.pdf")
        self.assertEqual(rec["decision"], "REJECT")
        self.assertIn("DUP_INVOICE_KEY", rec["reason_codes"])

    def test_line_arithmetic(self):
        x = fixture("01_happy_acme")
        x["line_items"][0]["amount"] = 48000                                 # 20 x 2450 != 48000
        rec = self.run_pipe(engine(x))
        self.assertIn("MATH_MISMATCH", rec["reason_codes"])

    def test_date_anomaly_is_warning_only(self):
        x = fixture("09_grand_total_no_decimals")
        x["due_date"] = "2026-10-01"                                         # before the invoice date
        rec = self.run_pipe(engine(x))
        self.assertEqual(rec["decision"], "APPROVE")
        self.assertIn("DATE_ANOMALY", [r["code"] for r in rec["reasons"]])

    def test_every_finding_has_a_known_code(self):
        rec = self.run_pipe(engine(fixture("06_bank_change_zenith")))
        for st in rec["stages"]:
            for f in st["findings"]:
                self.assertIn(f["code"], config.REASON_CODES)


class MisreadIsNotReject(DBTest):
    """A bad scan of a real vendor's invoice must HOLD, not REJECT: a misread isn't a fact."""
    def scan(self, **changes):
        x = fixture("01_happy_acme")
        x.update(is_scanned=True, read_quality=0.55, **changes)
        return x

    def test_garbled_vendor_on_poor_scan_holds(self):
        x = self.scan(vendor_name="Acrne 0ffice", vendor_gstin=None)
        x["field_confidence"]["vendor_name"] = 0.4
        rec = self.run_pipe(engine(x))
        self.assertEqual(rec["decision"], "HOLD")
        self.assertIn("VENDOR_UNKNOWN", rec["reason_codes"])

    def test_unknown_vendor_on_clean_pdf_still_rejects(self):
        x = fixture("01_happy_acme")
        x.update(vendor_name="Shadow Supplies LLP", vendor_gstin=None)
        x["field_confidence"]["vendor_name"] = 0.6
        rec = self.run_pipe(engine(x))
        self.assertEqual(rec["decision"], "REJECT")

    def test_unreadable_scan_is_not_called_non_invoice(self):
        x = self.scan(is_invoice=False, invoice_number=None, total_amount=None)
        rec = self.run_pipe(engine(x))
        self.assertEqual(rec["decision"], "HOLD")
        self.assertIn("EXTRACTION_FAILED", rec["reason_codes"])


class GrillFixes(DBTest):
    """Holes found by the red-team review: credit notes, currency, impersonation, TDS, MSME, IST, payment file."""
    def test_credit_note_holds_and_never_bills(self):
        x = fixture("09_grand_total_no_decimals")
        x.update(document_type="credit_note", invoice_number="CN-1")
        rec = self.run_pipe(engine(x))
        self.assertEqual(rec["decision"], "HOLD")
        self.assertIn("CREDIT_NOTE", rec["reason_codes"])
        self.assertEqual(db.get_po(self.con, "PO-2026-1005")["billed_to_date"], 0)
        ok, msg = db.review(self.con, rec["id"], "APPROVE", "x", "PO-2026-1005", "A")
        self.assertFalse(ok)

    def test_negative_or_zero_totals(self):
        x = fixture("09_grand_total_no_decimals")
        x.update(total_amount=-17700.0, subtotal=-15000.0, tax_amount=-2700.0, line_items=[])
        self.assertIn("CREDIT_NOTE", self.run_pipe(engine(x), "a.pdf")["reason_codes"])
        x.update(total_amount=0.0, subtotal=0.0, tax_amount=0.0, invoice_number="Z-0")
        self.assertIn("AMOUNT_INVALID", self.run_pipe(engine(x), "b.pdf")["reason_codes"])

    def test_ledger_refuses_non_positive_billing(self):
        with self.assertRaises(ValueError):
            db.add_billing(self.con, "PO-2026-1005", -100)

    def test_currency_detection(self):
        self.assertEqual(V.detect_currency("Rs. 2,36,000.00"), "INR")
        self.assertEqual(V.detect_currency("₹ 1,18,590"), "INR")
        self.assertEqual(V.detect_currency("Amount (USD) ... Bengaluru Rs. reference", "TOTAL (USD) 1,416.00"), "USD")
        self.assertEqual(V.detect_currency("Grand Total $1,420"), "USD")
        self.assertEqual(V.detect_currency("Total 1,000"), "INR")          # no marker: INR

    def test_foreign_currency_holds(self):
        x = fixture("01_happy_acme")
        x["currency"] = "USD"
        rec = self.run_pipe(engine(x))
        self.assertEqual(rec["decision"], "HOLD")
        self.assertIn("CURRENCY_MISMATCH", rec["reason_codes"])

    def test_name_of_another_vendor_holds(self):
        x = fixture("01_happy_acme")
        x["vendor_name_printed"], x["vendor_name_printed_conf"] = "BrightPath Logistics", 0.95
        self.assertIn("VENDOR_NAME_MISMATCH", self.run_pipe(engine(x))["reason_codes"])

    def test_trade_name_only_warns(self):
        x = fixture("01_happy_acme")
        x["vendor_name_printed"], x["vendor_name_printed_conf"] = "Zephyr Stationers", 0.95
        rec = self.run_pipe(engine(x))
        self.assertEqual(rec["decision"], "APPROVE")
        self.assertIn("VENDOR_NAME_MISMATCH", [r["code"] for r in rec["reasons"] if r["level"] == "warn"])

    def test_same_name_no_finding(self):
        rec = self.run_pipe(engine(fixture("01_happy_acme")))
        self.assertNotIn("VENDOR_NAME_MISMATCH", [r["code"] for r in rec["reasons"]])

    def test_tds_on_taxable_value(self):
        rec = self.run_pipe(engine(fixture("06_bank_change_zenith")))        # 194J @2% on 50,000
        self.assertEqual((rec["tds_section"], rec["tds_amount"], rec["net_payable"]), ("194J", 1000, 58000))
        rec = self.run_pipe(engine(fixture("01_happy_acme")), "g.pdf")        # goods: no TDS
        self.assertEqual((rec["tds_amount"], rec["net_payable"]), (0, 118590))

    def test_msme_due_date(self):
        rec = self.run_pipe(engine(fixture("09_grand_total_no_decimals")))   # Sunrise is MSME; 05-Nov + 45 d
        self.assertEqual(rec["pay_by"], "2026-12-20")
        msme = [r for r in rec["reasons"] if r["code"] == "MSME_DUE"]
        self.assertEqual(msme, [])                                            # 17 days left: pass, not a warning
        x = fixture("09_grand_total_no_decimals")
        x.update(invoice_date="2026-10-15", invoice_number="SPPL/OLD/1")
        rec = self.run_pipe(engine(x), "late.pdf")
        self.assertIn("MSME_DUE", [r["code"] for r in rec["reasons"] if r["level"] == "warn"])

    def test_ist_clock(self):
        from datetime import datetime, timezone
        drift = (V.now_local() - datetime.now(timezone.utc).replace(tzinfo=None)).total_seconds()
        self.assertAlmostEqual(drift, 5.5 * 3600, delta=5)

    def test_payment_file(self):
        self.run_pipe(engine(fixture("02_split_part1_brightpath")))
        rows = db.payment_rows(self.con)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["gross_amount"], r["tds_amount"], r["net_payable"]), (354000, 6000, 348000))
        self.assertEqual(r["pay_to_account"], "91802003347765")
        self.assertEqual(r["approved_by"], "rules (straight-through)")


# --------------------------------------------------------------------------- robustness
class Robustness(DBTest):
    def run_file(self, path, name=None):
        with open(path, "rb") as f:
            b = f.read()
        events = list(pipeline.run(b, name or os.path.basename(path), local_extractor.extract, self.con, today=TODAY))
        return events[-1]["record"]

    def r(self, name):
        return os.path.join(ROOT, "sample_invoices", "robustness", name)

    def test_not_an_invoice(self):
        rec = self.run_file(self.r("R1_not_an_invoice.pdf"))
        self.assertEqual(rec["decision"], "REJECT")
        self.assertIn("NOT_AN_INVOICE", rec["reason_codes"])

    def test_blank_pdf(self):
        rec = self.run_file(self.r("R2_blank.pdf"))
        self.assertEqual(rec["decision"], "HOLD")
        self.assertIn("EXTRACTION_FAILED", rec["reason_codes"])

    def test_password_protected_pdf(self):
        rec = self.run_file(self.r("R3_password_protected.pdf"))
        self.assertEqual(rec["decision"], "HOLD")
        self.assertIn("password", " ".join(r["msg"] for r in rec["reasons"]).lower())

    def test_corrupt_pdf(self):
        rec = self.run_file(self.r("R4_corrupt.pdf"))
        self.assertEqual(rec["decision"], "HOLD")
        self.assertIn("EXTRACTION_FAILED", rec["reason_codes"])

    def test_multipage_invoice(self):
        rec = self.run_file(self.r("R5_multipage_sunrise.pdf"))
        self.assertEqual(rec["decision"], "APPROVE", rec["reasons"])
        self.assertEqual(rec["total"], 95580.0)
        self.assertEqual(len(rec["extraction"]["line_items"]), 12)

    def test_oversize_file_rejected(self):
        big = b"%PDF-1.4\n" + os.urandom(15 * 1024 * 1024)
        rec = self.run_pipe(local_extractor.extract, "huge.pdf", big)
        self.assertEqual(rec["decision"], "REJECT")
        self.assertIn("FILE_TOO_LARGE", rec["reason_codes"])
        self.assertIsNotNone(rec["id"])                                       # still saved

    def test_unsupported_and_empty(self):
        self.assertIn("UNSUPPORTED_FILE", self.run_pipe(local_extractor.extract, "invoice.docx")["reason_codes"])
        events = list(pipeline.run(b"", "empty.pdf", local_extractor.extract, self.con, today=TODAY))
        self.assertIn("FILE_EMPTY", events[-1]["record"]["reason_codes"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
