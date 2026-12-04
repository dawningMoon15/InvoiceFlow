"""Does a confidence score mean what it says?

Run:  python tests/calibration.py              (built-in reader; needs Tesseract + pdftoppm)
      python tests/calibration.py --engine hybrid   (needs GEMINI_API_KEY; slow, uses free-tier calls)
Writes calibration_results.json.

The clean samples produce no reading errors, so they can't test confidence. Here every
sample is re-rendered as a progressively worse phone photo / scan (lower resolution, blur,
noise, skew, uneven light, heavy JPEG) to create errors on purpose. Each field reading is
then a (confidence, correct?) pair, and we check:

  1. Reliability: in each confidence band, what share of readings were actually right?
     A well-calibrated 0.99 should be right ~99% of the time.
  2. The decision gate: of readings at/above CONFIDENCE_MIN (0.75, which pass without a
     human), how many were wrong? These are the *silent* errors that matter for AP.
  3. Whether low scores catch the errors (share of wrong readings scored below the gate).
"""
import io
import json
import math
import os
import random
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import numpy as np  # noqa: E402
from PIL import Image, ImageFilter  # noqa: E402

import config  # noqa: E402
import db  # noqa: E402
import extractor  # noqa: E402
import pipeline  # noqa: E402
import local_extractor  # noqa: E402
from eval_extraction import same  # noqa: E402

FIELDS = ["vendor_name", "vendor_gstin", "invoice_number", "invoice_date", "due_date", "po_number",
          "vendor_bank_account", "vendor_ifsc", "subtotal", "tax_amount", "total_amount"]
CRITICAL = set(config.CRITICAL_FIELDS) | set(config.CONFLICT_FIELDS)
SEVERITY = {   # dpi, max rotation°, blur radius, noise σ, JPEG quality, light falloff
    "mild":    (150, 1.0, 0.4, 5, 80, 0.15),
    "medium":  (110, 2.5, 0.8, 10, 60, 0.30),
    "harsh":   (90, 4.0, 1.0, 14, 45, 0.40),
    "extreme": (75, 5.0, 1.3, 18, 35, 0.45),
}
PAYMENT_FIELDS = ["vendor_name", "vendor_gstin", "invoice_number", "po_number", "vendor_bank_account",
                  "total_amount"]
TODAY = __import__("datetime").date(2026, 12, 3)
BANDS = [(0.0, 0.5), (0.5, 0.75), (0.75, 0.9), (0.9, 0.95), (0.95, 0.99), (0.99, 1.01)]


def sources():
    """(name, ground truth, first-page image) for every single-page sample with ground truth."""
    out = []
    for gdir, fdirs in ((os.path.join(ROOT, "tests", "ground_truth"), ["sample_invoices"]),
                        (os.path.join(ROOT, "tests", "holdout"), [os.path.join("tests", "holdout")])):
        for f in sorted(os.listdir(gdir)):
            if not f.endswith(".json") or f.startswith("R5"):        # R5 is two pages; totals on page 2
                continue
            stem = f[:-5]
            path = next((os.path.join(ROOT, d, stem + e) for d in fdirs for e in (".pdf", ".jpg")
                         if os.path.exists(os.path.join(ROOT, d, stem + e))), None)
            if not path:
                continue
            with open(os.path.join(gdir, f)) as fh:
                gt = json.load(fh)
            out.append((stem, gt, path))
    return out


def render(path, dpi):
    if path.endswith(".jpg"):
        img = Image.open(path).convert("L")
        return img.resize((int(img.width * dpi / 150), int(img.height * dpi / 150)))
    with tempfile.TemporaryDirectory() as td:
        subprocess.run(["pdftoppm", "-r", str(dpi), "-png", "-f", "1", "-l", "1", "-singlefile", path,
                        os.path.join(td, "p")], check=True)
        return Image.open(os.path.join(td, "p.png")).convert("L").copy()


def degrade(path, level, seed):
    dpi, rot, blur, noise, q, fall = SEVERITY[level]
    rng = random.Random(seed)
    img = render(path, dpi).rotate(rng.uniform(-rot, rot), expand=True, fillcolor=200, resample=Image.BICUBIC)
    a = np.asarray(img, dtype=np.float32)
    h, w = a.shape
    yy, xx = np.mgrid[0:h, 0:w]
    a = a * (1 - fall * ((xx / w) * rng.uniform(0.3, 1) + (yy / h) * rng.uniform(0.3, 1)) / 2)
    a += np.random.default_rng(seed).normal(0, noise, a.shape)
    img = Image.fromarray(np.clip(a, 0, 255).astype(np.uint8)).filter(ImageFilter.GaussianBlur(blur))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=q)
    return buf.getvalue()


def wilson(k, n, z=1.96):
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    r = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return ((c - r) / d, (c + r) / d)


def main():
    engine = "hybrid" if "--engine" in sys.argv and "hybrid" in sys.argv else "built-in"
    fn = local_extractor.extract
    if engine == "hybrid":
        key = os.environ.get("GEMINI_API_KEY")
        if not key:
            sys.exit("Set GEMINI_API_KEY for --engine hybrid.")
        model, ok, msg = extractor.resolve_model(key, os.environ.get("GEMINI_MODEL", config.DEFAULT_MODEL))
        print("Gemini:", msg)
        fn = lambda b, n: extractor.hybrid_extract(  # noqa: E731
            b, n, ai_fn=lambda bb, nn: extractor.gemini_extract(bb, nn, key, model, timeout=60))
    obs, docs, t0 = [], 0, time.time()
    decisions = []
    for i, (stem, gt, path) in enumerate(sources()):
        for j, level in enumerate(SEVERITY):
            data = degrade(path, level, seed=1000 * i + j)
            try:
                x, _ = fn(data, stem + ".jpg")
            except Exception as e:                       # unreadable -> every field missed (conf 0)
                x = {"field_confidence": {}, "_error": str(e)}
            docs += 1
            # Decision-level check: run the full rules on this reading, alone in a fresh ledger.
            fd, dbp = tempfile.mkstemp(suffix=".db")
            os.close(fd)
            con = db.connect(dbp)

            def replay(b, n, x=x):
                if "_error" in x:
                    raise extractor.ExtractionError(x["_error"])
                return json.loads(json.dumps(x)), {"model": engine}
            rec = list(pipeline.run(data, stem + ".jpg", replay, con, today=TODAY))[-1]["record"]
            con.close()
            os.remove(dbp)
            wrong_pay = [f for f in PAYMENT_FIELDS if x.get(f) not in (None, "") and not same(f, x.get(f), gt.get(f))]
            decisions.append({"doc": stem, "level": level, "decision": rec["decision"],
                              "codes": rec["reason_codes"], "wrong_payment_fields": wrong_pay})
            conf = x.get("field_confidence") or {}
            for f in FIELDS:
                got, want = x.get(f), gt.get(f)
                obs.append({"doc": stem, "level": level, "field": f, "got": got, "want": want,
                            "conf": float(conf.get(f) or 0), "returned": got not in (None, ""),
                            "correct": same(f, got, want), "source": (x.get("field_source") or {}).get(f)})
        print(f"  {stem:32s} done ({int(time.time() - t0)} s)", flush=True)

    returned = [o for o in obs if o["returned"]]
    print(f"\n{engine}: {docs} degraded documents, {len(obs)} field slots, {len(returned)} values returned")
    print(f"\nReliability (values returned):\n{'band':>12s} {'n':>5s} {'right':>6s} {'accuracy':>9s}  {'95% CI':>15s}  {'mean conf':>9s}")
    table = []
    for lo, hi in BANDS:
        b = [o for o in returned if lo <= o["conf"] < hi]
        k = sum(o["correct"] for o in b)
        ci = wilson(k, len(b))
        mc = sum(o["conf"] for o in b) / len(b) if b else 0
        label = f"{lo:.2f}-{min(hi, 1):.2f}" if hi <= 1 else "0.99"
        table.append({"band": label, "n": len(b), "correct": k, "accuracy": k / len(b) if b else None,
                      "ci_low": ci[0], "ci_high": ci[1], "mean_conf": mc})
        if b:
            print(f"{label:>12s} {len(b):5d} {k:6d} {k / len(b):9.1%}  [{ci[0]:5.1%}, {ci[1]:5.1%}]  {mc:9.2f}")
    ece = sum(abs(t["accuracy"] - t["mean_conf"]) * t["n"] for t in table if t["n"]) / max(1, len(returned))

    gate = config.CONFIDENCE_MIN
    passed = [o for o in returned if o["conf"] >= gate]
    silent = [o for o in passed if not o["correct"]]
    wrong = [o for o in returned if not o["correct"]]
    crit_passed = [o for o in passed if o["field"] in CRITICAL]
    crit_silent = [o for o in crit_passed if not o["correct"]]
    caught = [o for o in wrong if o["conf"] < gate]
    print(f"\nExpected calibration error: {ece:.3f}")
    print(f"At/above the {gate} gate: {len(passed)} readings, {len(silent)} wrong "
          f"({len(silent) / max(1, len(passed)):.1%}; 95% CI up to {wilson(len(silent), len(passed))[1]:.1%})")
    print(f"  critical fields: {len(crit_passed)} readings, {len(crit_silent)} wrong")
    print(f"Wrong readings flagged by a low score: {len(caught)} of {len(wrong)}")
    if silent:
        print("\nSilent errors (scored ≥ gate but wrong):")
        for o in silent[:25]:
            print(f"  {o['doc']:28s} {o['level']:8s} {o['field']:20s} conf {o['conf']:.2f}  got {o['got']!r}  want {o['want']!r}")
    dc = {d: sum(1 for x in decisions if x["decision"] == d) for d in ("APPROVE", "HOLD", "REJECT")}
    bad_approvals = [d for d in decisions if d["decision"] == "APPROVE" and d["wrong_payment_fields"]]
    wrong_docs = [d for d in decisions if d["wrong_payment_fields"]]
    print(f"\nDecisions on the degraded set (each document alone): {dc}")
    print(f"Documents with a wrong payment-relevant reading: {len(wrong_docs)}; "
          f"of those APPROVED automatically: {len(bad_approvals)}")
    for d in bad_approvals:
        print(f"  UNSAFE APPROVE {d['doc']} {d['level']}: wrong {d['wrong_payment_fields']}")
    for d in wrong_docs:
        if d not in bad_approvals:
            print(f"  caught  {d['doc']:28s} {d['level']:8s} wrong {d['wrong_payment_fields']} -> {d['decision']} "
                  f"{d['codes'][:4]}")
    with open(os.path.join(ROOT, "calibration_results.json"), "w") as f:
        json.dump({"engine": engine, "documents": docs, "field_slots": len(obs), "returned": len(returned),
                   "reliability": table, "ece": ece, "gate": gate,
                   "passed_gate": len(passed), "silent_errors": len(silent),
                   "critical_passed_gate": len(crit_passed), "critical_silent_errors": len(crit_silent),
                   "wrong_total": len(wrong), "wrong_caught_by_low_score": len(caught),
                   "silent_examples": silent[:50], "decisions": dc,
                   "docs_with_wrong_payment_field": len(wrong_docs),
                   "unsafe_approvals": bad_approvals}, f, indent=2, default=str)
    print("\nSaved calibration_results.json")


if __name__ == "__main__":
    main()
