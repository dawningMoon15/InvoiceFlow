"""All business rules live here so they are easy to explain and change."""

# Amount tolerance: an invoice may exceed the PO's remaining balance by up to
# 2% of that balance, capped at INR 5,000 (covers rounding, freight, small price drift).
TOLERANCE_PCT = 0.02
TOLERANCE_CAP_INR = 5000

# If the AI is less than this confident about a critical field, a human checks it.
CONFIDENCE_MIN = 0.75

# Fields an invoice cannot be processed without.
REQUIRED_FIELDS = ["vendor_name", "invoice_number", "total_amount"]

# Valid Indian GST slabs (used to sanity-check the tax line).
GST_RATES = [0.05, 0.12, 0.18, 0.28]

# Vendor name fuzzy-match threshold (0-1) when GSTIN is not on the invoice.
NAME_MATCH_MIN = 0.85

# Rounding slack when checking that the arithmetic adds up.
MATH_SLACK_INR = 1.0

DEFAULT_MODEL = "gemini-2.5-flash"
