"""Small, deterministic checks shared by the extractors and the pipeline.

Nothing here talks to a network or a model. Every function is pure and unit-tested.
"""
import re
from datetime import date, datetime

# --------------------------------------------------------------------------- GSTIN
# Format: 2-digit state code + 10-char PAN + entity no. + 'Z' + check character.
GSTIN_RE = re.compile(r"^\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
_B36 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def gstin_check_char(first14):
    """Official GSTN check character: mod-36 over the first 14 characters,
    alternate weights 1,2, each product folded as (p // 36 + p % 36)."""
    total = 0
    for i, ch in enumerate(first14):
        p = _B36.index(ch) * (2 if i % 2 else 1)
        total += p // 36 + p % 36
    return _B36[(36 - total % 36) % 36]


def gstin_format_ok(g):
    return bool(g) and bool(GSTIN_RE.match(g))


def gstin_valid(g):
    """Format AND check character. Catches OCR misreads and made-up GSTINs."""
    return gstin_format_ok(g) and gstin_check_char(g[:14]) == g[14]


def gstin_state(g):
    return g[:2] if g and len(g) >= 2 and g[:2].isdigit() else None


def gstin_pan(g):
    return g[2:12] if g and len(g) >= 12 else None


# Characters OCR commonly swaps, keyed by what the position *should* be.
_TO_DIGIT = {"O": "0", "D": "0", "Q": "0", "I": "1", "L": "1", "T": "1", "S": "5",
             "B": "8", "Z": "2", "G": "6"}
_TO_ALPHA = {v: k for k, v in {"O": "0", "I": "1", "S": "5", "B": "8", "Z": "2", "G": "6"}.items()}
_GSTIN_SLOTS = "DDAAAAADDDDA?Z?"   # D digit, A letter, ? either, Z literal 'Z'


def gstin_repair(g):
    """Try to fix single-class OCR confusions (O/0, I/1, S/5, B/8, Z/2, G/6) by
    position. Returns the repaired GSTIN only if it then passes the checksum."""
    fixed = gstin_positional(g)
    if not fixed:
        return None
    if gstin_valid(fixed):
        return fixed
    # Positions that may hold a letter OR a digit (entity no., check char) can't be fixed
    # by shape alone. Let the checksum choose: accept a single confusable swap only if
    # exactly one candidate passes.
    swaps = {**_TO_DIGIT, **_TO_ALPHA}
    cands = {fixed[:i] + swaps[ch] + fixed[i + 1:] for i, ch in enumerate(fixed) if ch in swaps}
    good = [c for c in cands if gstin_valid(c)]
    return good[0] if len(good) == 1 else None


def gstin_positional(g):
    """Position-aware OCR clean-up only (no checksum requirement). None if the
    result still doesn't have GSTIN shape."""
    if not g or len(g) != 15:
        return None
    out = []
    for ch, slot in zip(g.upper(), _GSTIN_SLOTS):
        if slot == "D" and not ch.isdigit():
            ch = _TO_DIGIT.get(ch, ch)
        elif slot == "A" and ch.isdigit():
            ch = _TO_ALPHA.get(ch, ch)
        elif slot == "Z" and ch == "2":
            ch = "Z"
        out.append(ch)
    fixed = "".join(out)
    return fixed if gstin_format_ok(fixed) else None


# --------------------------------------------------------------------------- IFSC
IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")


def ifsc_valid(s):
    return bool(s) and bool(IFSC_RE.match(s))


def ifsc_repair(s):
    """OCR clean-up by position: 4 bank letters, then a literal 0, then 6 characters."""
    if not s or len(s) != 11:
        return None
    s = s.upper()
    fixed = "".join(_TO_ALPHA.get(c, c) if c.isdigit() else c for c in s[:4]) + \
        ("0" if s[4] in "OQD" else s[4]) + s[5:]
    return fixed if ifsc_valid(fixed) else None


# --------------------------------------------------------------------------- IDs
def norm_id(s):
    return re.sub(r"[^A-Z0-9]", "", (s or "").upper())


def norm_name(s):
    """Company name for comparison: lowercase, legal suffixes and punctuation removed."""
    s = (s or "").lower()
    s = re.sub(r"\b(pvt|private|ltd|limited|llp|inc|co|company|the)\b", " ", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


# Letters OCR confuses with digits. Mapping both sides to the digit makes
# "INV-O0I5" and "INV-0015" the same duplicate key.
_KEY_CONFUSIONS = str.maketrans({"O": "0", "I": "1", "L": "1", "S": "5", "B": "8"})


def invoice_key(s):
    """Duplicate-detection key: uppercase, alphanumerics only, OCR confusions folded."""
    return norm_id(s).translate(_KEY_CONFUSIONS)


# --------------------------------------------------------------------------- amounts
_CUR = r"(?:₹|Rs\.?|INR|Rs)"
# Indian (1,18,590) or Western (118,590) grouping, or plain digits; optional decimals.
AMOUNT_RE = re.compile(
    r"(?<![\w.,/-])(?:" + _CUR + r"\s*)?"
    r"(\d{1,3}(?:,\d{2})*,\d{3}|\d{1,3}(?:,\d{3})+|\d+)"
    r"(\.\d{1,2}|(?<=\d{3}),\d{2}(?!\d))?"                  # ',00' after a grouped amount = OCR'd decimal point
    r"(?![\w%]|[.,]\d)",
    re.I)


def parse_amount(s):
    """'Rs. 1,18,590.00' -> 118590.0 ; returns None if not a clean amount."""
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    m = AMOUNT_RE.search(str(s).strip())
    if not m:
        return None
    return float(m.group(1).replace(",", "") + (m.group(2) or "").replace(",", "."))


def amounts_in(text):
    """All amount-like values in a string, left to right, excluding percentages.
    Each item: (value, raw, money_like) where money_like means it has grouping
    commas, decimals or a currency prefix (bare '560001' pin codes are not)."""
    out = []
    for m in AMOUNT_RE.finditer(text):
        raw = m.group(0).strip()
        val = float(m.group(1).replace(",", "") + (m.group(2) or "").replace(",", "."))
        money_like = ("," in m.group(1)) or bool(m.group(2)) or bool(re.match(_CUR, raw, re.I))
        out.append((val, raw, money_like))
    return out


# --------------------------------------------------------------------------- dates
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
DATE_RE = re.compile(
    r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b"                        # 2026-11-03
    r"|\b(\d{1,2})[-/. ]([A-Za-z]{3,9})[-/., ]+(\d{2,4})\b"           # 03-Nov-2026, 3 November 2026
    r"|\b([A-Za-z]{3,9})[ .]+(\d{1,2}),?[ ]+(\d{4})\b"                # Nov 3, 2026
    r"|\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})\b")                    # 03/11/2026 (day first)


def _mk(y, m, d):
    y = int(y)
    if y < 100:
        y += 2000
    if not 1990 <= y <= 2100:                       # '26-11-0412' inside an invoice number isn't a date
        return None
    try:
        return date(y, int(m), int(d)).isoformat()
    except ValueError:
        return None


def _month(name):
    return _MONTHS.get(name[:3].lower())


def parse_date(s):
    """Find the first date in a string and return it as ISO yyyy-mm-dd, else None.
    Numeric dates are read day-first (Indian convention)."""
    if not s:
        return None
    for m in DATE_RE.finditer(str(s)):
        g = m.groups()
        if g[0]:
            iso = _mk(g[0], g[1], g[2])
        elif g[3]:
            mo = _month(g[4])
            iso = _mk(g[5], mo, g[3]) if mo else None
        elif g[6]:
            mo = _month(g[6])
            iso = _mk(g[8], mo, g[7]) if mo else None
        else:
            iso = _mk(g[11], g[10], g[9])
        if iso:
            return iso
    return None


def to_date(iso):
    try:
        return datetime.strptime(iso, "%Y-%m-%d").date() if iso else None
    except (TypeError, ValueError):
        return None


STATE_NAMES = {"01": "Jammu & Kashmir", "03": "Punjab", "05": "Uttarakhand", "06": "Haryana",
               "07": "Delhi", "08": "Rajasthan", "09": "Uttar Pradesh", "10": "Bihar", "19": "West Bengal",
               "21": "Odisha", "22": "Chhattisgarh", "23": "Madhya Pradesh", "24": "Gujarat",
               "27": "Maharashtra", "29": "Karnataka", "30": "Goa", "32": "Kerala", "33": "Tamil Nadu",
               "36": "Telangana", "37": "Andhra Pradesh"}


def state_name(code):
    return STATE_NAMES.get(code, f"state {code}") if code else "unknown state"


# --------------------------------------------------------------------------- tax type
def tax_type_from_text(s):
    """'IGST @ 18%' -> 'IGST'; 'CGST 9% + SGST 9%' -> 'CGST+SGST'; else None."""
    t = (s or "").upper()
    if "IGST" in t:
        return "IGST"
    if "CGST" in t or "SGST" in t or "UTGST" in t:
        return "CGST+SGST"
    return None


# --------------------------------------------------------------------------- currency
_CURRENCY_MARKERS = [            # (ISO code, pattern) - checked on the total line first, then the whole page
    ("USD", r"US\$|\bUSD\b|\$"),
    ("EUR", r"€|\bEUR\b"),
    ("GBP", r"£|\bGBP\b"),
    ("AED", r"\bAED\b|\bDhs?\b"),
    ("INR", r"₹|\bRs\.?(?=\s|\d|$)|\bINR\b"),
]
ISO_CURRENCY = {"₹": "INR", "RS": "INR", "RS.": "INR", "RUPEES": "INR", "INR": "INR", "$": "USD", "US$": "USD",
                "USD": "USD", "€": "EUR", "EUR": "EUR", "£": "GBP", "GBP": "GBP", "AED": "AED"}


def detect_currency(text, total_line=None):
    """ISO currency of an invoice from the markers printed on it. The total line wins
    (that's the amount we'd pay); otherwise the most frequent marker; default INR."""
    for scope in ([total_line] if total_line else []) + [text or ""]:
        counts = {code: len(re.findall(p, scope)) for code, p in _CURRENCY_MARKERS}
        best = max(counts, key=counts.get)
        if counts[best]:
            return best
    return "INR"


def iso_currency(value):
    """'Rs.' / '₹' / 'usd' / 'US$' -> ISO code (None if unknown/blank)."""
    if not value:
        return None
    v = str(value).strip().upper()
    return ISO_CURRENCY.get(v, v if re.fullmatch(r"[A-Z]{3}", v) else None)


# --------------------------------------------------------------------------- local time
def _tz():
    from datetime import timedelta, timezone
    try:
        import config
        from zoneinfo import ZoneInfo
        return ZoneInfo(config.TIMEZONE)
    except Exception:                                    # no tz database: IST is a fixed offset
        return timezone(timedelta(hours=5, minutes=30))


def now_local():
    """Current time in the business timezone (IST), as a naive datetime for storage/display."""
    return datetime.now(_tz()).replace(tzinfo=None)


def today_local():
    return now_local().date()
