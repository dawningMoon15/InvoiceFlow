"""Field-level extraction accuracy against ground truth, per engine.

Run:  python tests/eval_extraction.py
Writes eval_results.json in the repo root.

- Ground truth = what is actually printed on each sample (tests/ground_truth/*.json,
  written by tools/make_invoices.py).
- A field is correct if the engine's value equals the printed value (amounts within
  ₹1, IDs ignoring punctuation/case, names ignoring legal suffixes). If nothing is
  printed, the engine must return null - inventing a value counts as wrong.
- Engines: built-in reader always; hybrid and Gemini-only too if GEMINI_API_KEY is set.
"""
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import config  # noqa: E402
import extractor  # noqa: E402
import local_extractor  # noqa: E402
import validators as V  # noqa: E402

FIELDS = ["vendor_name", "vendor_gstin", "invoice_number", "invoice_date", "due_date", "po_number",
          "vendor_bank_account", "vendor_ifsc", "subtotal", "tax_amount", "total_amount", "tax_type",
          "currency", "document_type",
          "line_items_total"]          # sum of the line amounts read (catches dropped/extra rows)
GT = os.path.join(ROOT, "tests", "ground_truth")
HOLDOUT = os.path.join(ROOT, "tests", "holdout")      # layouts never used to tune the reader
LAYOUT = {"01": "classic", "02": "classic", "03": "classic", "06": "classic", "09": "classic",
          "10": "classic", "R5": "classic (2 pages)", "04": "minimal", "05": "minimal (scan)",
          "07": "columns", "08": "columns", "11": "columns (photo)",
          "H1": "HOLDOUT stacked", "H2": "HOLDOUT key:value", "H3": "HOLDOUT stacked (scan)"}
# Layouts written after the first version of the reader: the closest thing we have to "unseen".
NEW_LAYOUT_FILES = {"07", "08", "09", "10", "11", "R5"}


def same(field, got, want):
    if want in (None, ""):
        return got in (None, "")
    if got in (None, ""):
        return False
    if field in ("subtotal", "tax_amount", "total_amount", "line_items_total"):
        return abs(float(got) - float(want)) <= config.MATH_SLACK_INR
    if field == "vendor_name":
        return V.norm_name(got) == V.norm_name(want)
    return V.norm_id(str(got)) == V.norm_id(str(want))


def find_file(stem):
    for folder in ("sample_invoices", os.path.join("sample_invoices", "robustness"), os.path.join("tests", "holdout")):
        for ext in (".pdf", ".jpg", ".png"):
            p = os.path.join(ROOT, folder, stem + ext)
            if os.path.exists(p):
                return p
    return None


def secret(name, default=None):
    v = os.environ.get(name)
    if v:
        return v
    try:
        import tomllib
        with open(os.path.join(ROOT, ".streamlit", "secrets.toml"), "rb") as f:
            return tomllib.load(f).get(name, default)
    except Exception:
        return default


def main():
    key = secret("GEMINI_API_KEY")
    model = secret("GEMINI_MODEL", config.DEFAULT_MODEL)
    engines = {"built-in": local_extractor.extract}
    if key:
        resolved, ok, msg = extractor.resolve_model(key, model)
        print("Gemini:", msg)
        model = resolved or model
    if key and ok is not False:
        ai = lambda b, n: extractor.gemini_extract(b, n, key, model)  # noqa: E731
        engines["hybrid"] = lambda b, n: extractor.hybrid_extract(b, n, ai_fn=ai)
        engines["gemini"] = ai
    else:
        print("No working Gemini key/model: evaluating the built-in reader only.\n")

    stems = [(GT, f[:-5]) for f in sorted(os.listdir(GT)) if f.endswith(".json")]
    if os.path.isdir(HOLDOUT):
        stems += [(HOLDOUT, f[:-5]) for f in sorted(os.listdir(HOLDOUT)) if f.endswith(".json")]
    results = {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "fields": FIELDS, "engines": {}}
    for ename, fn in engines.items():
        per_field = {f: [0, 0] for f in FIELDS}
        per_file, wrong = {}, []
        new_layout, hold = [0, 0], [0, 0]
        for gdir, stem in stems:
            with open(os.path.join(gdir, stem + ".json")) as f:
                gt = json.load(f)
            path = find_file(stem)
            with open(path, "rb") as f:
                b = f.read()
            t0 = time.time()
            try:
                x, meta = fn(b, os.path.basename(path))
                err = None
            except Exception as e:
                x, meta, err = {}, {}, str(e)
            ms = int((time.time() - t0) * 1000)
            if x.get("vendor_name_printed"):        # score the name as printed, not the master lookup
                x = dict(x, vendor_name=x["vendor_name_printed"])
            for d in (x, gt):
                amts = [i.get("amount") for i in d.get("line_items") or [] if i.get("amount") is not None]
                d["line_items_total"] = round(sum(amts), 2) if amts else None
            hits = 0
            for fld in FIELDS:
                ok = same(fld, x.get(fld), gt.get(fld))
                if gdir != HOLDOUT:
                    per_field[fld][0] += ok
                    per_field[fld][1] += 1
                hits += ok
                if not ok:
                    wrong.append({"file": stem, "field": fld, "got": x.get(fld), "want": gt.get(fld)})
            if gdir == HOLDOUT:
                hold[0] += hits
                hold[1] += len(FIELDS)
                continue                       # holdout is reported separately, not in the totals
            if stem[:2] in NEW_LAYOUT_FILES:
                new_layout[0] += hits
                new_layout[1] += len(FIELDS)
            per_file[stem] = {"correct": hits, "of": len(FIELDS), "ms": ms, "layout": LAYOUT.get(stem[:2], "?"),
                              "ai_called": bool(meta.get("ai_called")), "error": err}
        tot_ok = sum(v[0] for v in per_field.values())
        tot = sum(v[1] for v in per_field.values())
        results["engines"][ename] = {
            "overall_accuracy": round(tot_ok / tot, 4), "correct": tot_ok, "of": tot,
            "accuracy_on_new_layouts": round(new_layout[0] / new_layout[1], 4) if new_layout[1] else None,
            "holdout_accuracy": round(hold[0] / hold[1], 4) if hold[1] else None,
            "holdout_correct": hold[0], "holdout_of": hold[1],
            "per_field": {f: round(v[0] / v[1], 4) for f, v in per_field.items()},
            "per_file": per_file, "errors": wrong,
        }

    # ---- print
    names = list(results["engines"])
    print(f"{'field':22s}" + "".join(f"{n:>12s}" for n in names))
    for fld in FIELDS:
        print(f"{fld:22s}" + "".join(f"{results['engines'][n]['per_field'][fld]:>12.0%}" for n in names))
    print("-" * (22 + 12 * len(names)))
    print(f"{'ALL FIELDS':22s}" + "".join(f"{results['engines'][n]['overall_accuracy']:>12.1%}" for n in names))
    print(f"{'new layouts only':22s}" + "".join(f"{results['engines'][n]['accuracy_on_new_layouts']:>12.1%}"
                                                for n in names))
    print(f"{'HOLDOUT (unseen)':22s}" + "".join(
        f"{results['engines'][n]['holdout_accuracy']:>12.1%}" if results['engines'][n]['holdout_accuracy'] is not None
        else f"{'-':>12s}" for n in names))
    print()
    for n in names:
        e = results["engines"][n]
        print(f"[{n}] per file:")
        for stem, r in e["per_file"].items():
            extra = (" AI called" if r["ai_called"] else "") + (f" ERROR {r['error']}" if r["error"] else "")
            print(f"   {stem:32s} {r['correct']:2d}/{r['of']}  {r['ms']:6d} ms  {r['layout']}{extra}")
        if e["errors"]:
            print(f"[{n}] misses:")
            for w in e["errors"]:
                print(f"   {w['file']:32s} {w['field']:20s} got {w['got']!r}  want {w['want']!r}")
        print()
    with open(os.path.join(ROOT, "eval_results.json"), "w") as f:
        json.dump(results, f, indent=2, default=str)
    print("Saved eval_results.json")


if __name__ == "__main__":
    main()
