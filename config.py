"""All business rules live here so they are easy to explain and change."""

# --------------------------------------------------------------------------- money rules
# Amount tolerance: an invoice may exceed the PO's remaining balance by up to
# 2% of that balance, capped at INR 5,000 (covers rounding, freight, small price drift).
TOLERANCE_PCT = 0.02
TOLERANCE_CAP_INR = 5000

# Rounding slack when checking that the arithmetic adds up.
MATH_SLACK_INR = 1.0

# Valid Indian GST slabs (used to sanity-check the tax line).
GST_RATES = [0.05, 0.12, 0.18, 0.28]

# --------------------------------------------------------------------------- reading rules
# If the reader is less than this confident about a critical field, a human checks it
# (and, in Hybrid mode, the AI is asked to read the document too).
CONFIDENCE_MIN = 0.75

# Fields an invoice cannot be processed without.
REQUIRED_FIELDS = ["vendor_name", "invoice_number", "total_amount"]
# Fields whose confidence gates the decision.
CRITICAL_FIELDS = ["vendor_name", "invoice_number", "total_amount"]
# If the two engines disagree on one of these, a human decides (ENGINE_CONFLICT -> HOLD).
CONFLICT_FIELDS = ["invoice_number", "total_amount", "po_number", "vendor_bank_account", "vendor_gstin"]
# An LLM's self-reported confidence is not calibrated: one engine alone never scores above this.
AI_CONFIDENCE_CAP = 0.90

# Vendor name fuzzy-match threshold (0-1) when GSTIN is not on the invoice.
NAME_MATCH_MIN = 0.85

# Average OCR word confidence below which a scan counts as "poorly read": the process then
# won't REJECT it as "not an invoice" or "unknown vendor" (a misread isn't a fact) - it HOLDs.
READ_QUALITY_MIN = 0.75

# --------------------------------------------------------------------------- the buyer (us)
BUYER_NAME = "Northwind Retail Pvt Ltd"
BUYER_GSTIN = "29AAACN7788Q1ZB"
BUYER_STATE_CODE = BUYER_GSTIN[:2]          # 29 = Karnataka

# --------------------------------------------------------------------------- controls
NEAR_DUP_WINDOW_DAYS = 45                  # same vendor + same amount within this window
NEAR_DUP_AMOUNT_SLACK = 1.0                # INR
DATE_MAX_AGE_DAYS = 180                    # older invoices get a warning (stale / re-presented)

# --------------------------------------------------------------------------- input limits
MAX_FILE_MB = 10
MAX_PAGES = 3                              # read up to this many pages per invoice
ALLOWED_EXTENSIONS = ["pdf", "png", "jpg", "jpeg"]

TIMEZONE = "Asia/Kolkata"                    # all timestamps shown and stored in IST
MANUAL_MINUTES_PER_INVOICE = 12              # ROI assumption: a clerk's time per invoice by hand
MSME_PAY_DAYS = 45                           # MSMED Act s.15 / Income-tax s.43B(h)
DEFAULT_MODEL = "gemini-3.5-flash"           # if Google stops serving it, the app falls back automatically
AI_TIMEOUT_S = 30                            # Hybrid: after this the built-in reading is used

# --------------------------------------------------------------------------- label synonyms
# The built-in reader finds these labels on the page, then takes the nearest value
# to the right (same line) or directly below that has the right shape for the field.
# Earlier entries in a list are more specific and win ties.
FIELD_LABELS = {
    "invoice_number": ["tax invoice no", "invoice number", "invoice no", "invoice #", "invoice num",
                       "credit note number", "credit note no", "credit note #", "debit note no", "cn no",
                       "inv no", "inv #", "bill number", "bill no", "invoice ref", "ref no", "reference no",
                       "ref"],
    "invoice_date": ["invoice date", "date of invoice", "inv date", "bill date", "dated", "date of issue",
                     "issue date", "date"],
    "due_date": ["due date", "payment due", "due on", "due by", "pay by"],
    "po_number": ["purchase order no", "purchase order number", "purchase order", "po reference",
                  "po number", "po no", "po #", "p.o. no", "p.o.", "order ref", "order reference",
                  "against your order", "your order", "order no", "po"],
    "vendor_gstin": ["supplier gstin", "vendor gstin", "gstin/uin", "gstin", "gst no", "gst reg no",
                     "gst"],
    "vendor_bank_account": ["bank account number", "bank account no", "account number", "account no",
                            "a/c number", "a/c no", "acct no", "bank a/c", "a/c", "account"],
    "vendor_ifsc": ["ifsc code", "ifsc"],
    "subtotal": ["sub total", "sub-total", "subtotal", "taxable value", "taxable amount",
                 "amount before tax", "total before tax"],
    "tax_amount": ["total tax", "total gst", "tax amount", "igst", "cgst", "sgst", "utgst", "gst", "tax"],
    "total_amount": ["grand total", "total amount due", "total amount payable", "amount payable",
                     "net amount payable", "net amount", "invoice total", "balance due", "total amount",
                     "amount due", "total"],
}

# --------------------------------------------------------------------------- reason codes
# Every finding the pipeline emits carries one of these stable codes plus a readable message.
# The dashboard counts and charts by code; the label is what a manager sees.
REASON_CODES = {
    # receive
    "FILE_RECEIVED": "File received",
    "FILE_EMPTY": "Empty file",
    "FILE_TOO_LARGE": "File too large",
    "UNSUPPORTED_FILE": "Unsupported file type",
    # read
    "READ_OK": "Document read",
    "ENGINE_INFO": "Which reader ran and why",
    "EXTRACTION_FAILED": "Could not read document",
    "NOT_AN_INVOICE": "Not an invoice",
    "ENGINE_CONFLICT": "Readers disagree",
    # validate
    "FIELDS_OK": "Required fields present",
    "MISSING_FIELD": "Required field missing",
    "LOW_CONFIDENCE": "Low reading confidence",
    "MATH_OK": "Arithmetic checks out",
    "MATH_MISMATCH": "Arithmetic does not add up",
    "GST_RATE_UNUSUAL": "Unusual GST rate",
    "TAX_NOT_SEPARATE": "Tax not shown separately",
    "CREDIT_NOTE": "Credit note (not a payment)",
    "AMOUNT_INVALID": "Zero or invalid amount",
    "CURRENCY_MISMATCH": "Not in INR",
    "DATE_ANOMALY": "Date looks wrong",
    # vendor
    "VENDOR_MATCHED": "Vendor matched",
    "VENDOR_UNKNOWN": "Vendor not in master",
    "VENDOR_BLOCKED": "Vendor blocked",
    "VENDOR_NAME_MISMATCH": "Name doesn't match GSTIN",
    "BANK_OK": "Bank details match",
    "BANK_MISMATCH": "Bank details changed",
    "IFSC_INVALID": "IFSC malformed",
    # GST
    "GSTIN_OK": "GSTIN valid",
    "GSTIN_INVALID": "GSTIN fails checksum",
    "GSTIN_MISMATCH": "GSTIN differs from master",
    "PAN_MISMATCH": "GSTIN belongs to another entity",
    "TAX_TYPE_OK": "Tax type correct",
    "TAX_TYPE_MISMATCH": "Wrong tax type (ITC risk)",
    "TAX_TYPE_UNCLEAR": "Tax type not stated",
    # duplicates
    "NO_DUPLICATE": "Not a duplicate",
    "DUP_INVOICE_KEY": "Duplicate invoice number",
    "DUP_FILE": "Same file sent again",
    "NEAR_DUPLICATE": "Possible duplicate (same amount)",
    # PO
    "PO_MATCHED": "PO matched",
    "PO_NOT_FOUND": "PO not in register",
    "PO_WRONG_VENDOR": "PO belongs to another vendor",
    "PO_CLOSED": "PO closed",
    "PO_INFERRED": "PO inferred, needs confirmation",
    "PO_AMBIGUOUS": "Several POs could fit",
    "PO_MISSING": "No PO can cover it",
    # amount
    "SPLIT_BILLING": "Partial/split billing",
    "WITHIN_BALANCE": "Within PO balance",
    "WITHIN_TOLERANCE": "Over balance, within tolerance",
    "OVER_PO_BALANCE": "Over PO balance",
    "TDS_APPLIED": "TDS deducted",
    "MSME_DUE": "MSME payment deadline",
    # system
    "STAGE_ERROR": "Internal error (routed to human)",
    "DECISION": "Decision",
}
