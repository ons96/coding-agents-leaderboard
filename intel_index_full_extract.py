"""Full Artificial Analysis Intelligence Index extractor (no API key needed).

Method (reverse-engineered from AA Next.js chunks):
1. Fetch page HTML, find encrypted-dataset manifest: {"path":"/data/<hash>.txt","key":"<64hex>"}
2. GET the .txt blob (AES-256-GCM, high entropy)
3. IV = SHA256(key_bytes)[:12]  (NOT prepended — derived; see chunk 71794 l.O hook)
4. AES-256-GCM decrypt -> gzip -> JSON. The payload is either
   {"models":[...], ...} (until 2026-12) or a bare list of model dicts
   (2026-12 onward); both are accepted.
5. Flatten to CSV (all fields; sparse evals left empty).

The manifest moved on 2026-12-08: the intelligence-index page stopped carrying
it and /leaderboards/models carries it instead. That page's payload also drops
`slug` (ids are UUIDs), so slugs already published for a model with the same
name are reused and new models get a derived one.

Usage: python3 aa-intel-full-extract.py [--page-url URL] [--out csv_path]
Deps: stdlib + `cryptography` (pip install cryptography).
"""
import csv
import gzip
import hashlib
import json
import os
import re
import sys
import unicodedata
import urllib.request

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126.0 Safari/537.36"}
DEFAULT_URL = "https://artificialanalysis.ai/leaderboards/models"
# Where the manifest used to live, kept as a fallback in case AA moves it back.
LEGACY_URL = "https://artificialanalysis.ai/evaluations/artificial-analysis-intelligence-index"


def get(url: str) -> bytes:
    req = urllib.request.Request(url, headers=UA)
    return urllib.request.urlopen(req, timeout=60).read()


def _slugify(name: str) -> str:
    """Best-effort slug: AA no longer ships one, and CSV consumers key on it."""
    text = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def models_from_payload(data):
    """Return the model list from either payload shape AA has shipped."""
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict):
        for key in ("models", "data", "rows"):
            value = data.get(key)
            if isinstance(value, list):
                return [r for r in value if isinstance(r, dict)]
    return []


def _rsc_text(html: str) -> str:
    """Join the decoded Next.js RSC flight chunks."""
    pushes = re.findall(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', html)
    parts = []
    for raw in pushes:
        try:
            parts.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    return "".join(parts)


def models_from_rsc(html: str) -> list:
    """Extract `initialModels` from the RSC payload of /leaderboards/models.

    2026-12-26: AA dropped the encrypted-dataset manifest from that page and
    renders the leaderboard from the flight payload instead. The array carries
    intelligenceIndex plus cost and time per task for every model.
    """
    text = _rsc_text(html)
    if not text:
        return []
    key = '"initialModels":'
    start = text.find(key)
    while start != -1:
        i = text.find("[", start + len(key))
        if i == -1:
            return []
        depth = 0
        instr = False
        esc = False
        j = i
        while j < len(text):
            ch = text[j]
            if instr:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    instr = False
            else:
                if ch == '"':
                    instr = True
                elif ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                    if depth == 0:
                        break
            j += 1
        if depth == 0:
            try:
                rows = json.loads(text[i:j + 1])
            except json.JSONDecodeError:
                rows = []
            out = []
            for r in rows:
                if not isinstance(r, dict) or not (r.get("name") or (r.get("release") or {}).get("name")):
                    continue
                rel = r.get("release") or {}
                row = {
                    "id": r.get("id"),
                    "name": r.get("name") or rel.get("name"),
                    "shortName": r.get("shortName"),
                    "creator": r.get("modelCreatorName"),
                    "isReasoning": r.get("isReasoning"),
                    "isOpenWeights": r.get("isOpenWeights"),
                    "deprecated": r.get("deprecated"),
                    "intelligenceIndex": r.get("intelligenceIndex"),
                    "modelCreatorColor": r.get("modelCreatorColor"),
                    "modelCreatorLogo": r.get("modelCreatorLogo"),
                    "modelCreatorName": r.get("modelCreatorName"),
                    "contextWindowTokens": r.get("contextWindowTokens"),
                    "parameters": r.get("parameters"),
                    "priceClass": r.get("priceClass"),
                    "omniscience": r.get("omniscience"),
                    "price1mInputTokens": r.get("price1mInputTokens"),
                    "price1mOutputTokens": r.get("price1mOutputTokens"),
                    "cacheHitPrice": r.get("cacheHitPrice"),
                    "cacheWritePrice": r.get("cacheWritePrice"),
                    "intelligenceIndexCostPerTask": r.get("intelligenceIndexCostPerTask"),
                    "intelligenceIndexTimePerTask": r.get("intelligenceIndexTimePerTask"),
                    "release": rel,
                    "scores": r.get("scores"),
                    "suffix": r.get("suffix"),
                }
                out.append({k: v for k, v in row.items() if v is not None})
            if out:
                return out
        start = text.find(key, start + len(key))
    return []


def models_from_page(html: str) -> tuple:
    """Return (models, source). Prefer the encrypted manifest, else RSC data."""
    norm = html.replace('\\"', '"')
    m = re.search(r'"manifest":\{"path":"([^"]+\.txt)","key":"([0-9a-f]{64})"\}', norm)
    if m:
        path, keyhex = m.group(1), m.group(2)
        print(f"manifest: {path} key={keyhex[:12]}...", file=sys.stderr)
        blob = get("https://artificialanalysis.ai" + path)
        print(f"blob bytes: {len(blob)}", file=sys.stderr)
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        key = bytes.fromhex(keyhex)
        iv = hashlib.sha256(key).digest()[:12]
        raw = gzip.decompress(AESGCM(key).decrypt(iv, blob, None))
        rows = models_from_payload(json.loads(raw))
        if rows:
            return rows, "manifest"
        print("manifest payload carried no model rows; trying RSC initialModels", file=sys.stderr)
    rows = models_from_rsc(html)
    if rows:
        return rows, "rsc-initialModels"
    return [], "none"


def assign_slugs(models, known=None):
    """Give every model a unique slug, reusing published ones where possible.

    The 2026-12 payload identifies models by UUID only. Reusing the slug already
    published for the same name keeps existing links and the free-models
    dashboard stable; anything new is derived from the name. Pure function so it
    can be tested without the network.
    """
    known = known or {}
    seen = set()
    for row in models:
        name = row.get("name") or row.get("shortName") or ""
        slug = known.get(name) or row.get("slug") or _slugify(name) or str(row.get("id") or "")
        base, n = slug, 2
        while slug in seen:
            slug = f"{base}-{n}"
            n += 1
        seen.add(slug)
        row["slug"] = slug
        if not row.get("creator") and row.get("modelCreatorName"):
            row["creator"] = row["modelCreatorName"]
    return models


def load_known_slugs(path) -> dict:
    """name -> slug from the CSV already on disk, so slugs survive a refetch."""
    known = {}
    if not path or not os.path.exists(path):
        return known
    try:
        with open(path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                if row.get("name") and row.get("slug"):
                    known[str(row["name"])] = str(row["slug"])
    except (OSError, csv.Error):
        return {}
    return known


# AA Intelligence Index v5.0.1: (weight, tasks excluding repeats).
# Methodology: artificialanalysis.ai/methodology/intelligence-benchmarking
# Time per Task = weighted avg decode minutes per task; Cost/Task weighted same way.
AA_INDEX_V5 = {
    "briefcase": (0.15, 91),
    "automationBench": (0.05, 657),
    "gdpPdf": (0.05, 100),  # 100x5 with repeats
    "frontierCode20": (0.15, 132),  # 132x3 with repeats
    "terminalBench40": (0.10, 66),  # 66x3 with repeats
    "terminalBenchScience": (0.15, 70),  # 70x3 with repeats
    "critptAgentic": (0.10, 40),  # 40x5 with repeats (hard subset)
    "omniscience": (0.15, 3000),
    "hleDiamond": (0.10, 1000),
}


def est_metrics(m: dict) -> dict:
    """Per-task cost/time/token estimates from canonical token counts + pricing.

    Weighted over AA_INDEX_V5 of (suite_tokens*price/N)*weight.
    cost = sum_w (input*pIn + (answer+reasoning)*pOut)/1e6/N, split into
    input/output/reasoning parts. time_min = sum_w (answer+reasoning)/speed/N/60.
    tokens = sum_w (answer+reasoning)/N. Rough: ignores prefill speed,
    retries, infra variance, caching. Empty strings when no data.
    """
    out = {"cost": "", "input": "", "output": "", "reasoning": "", "time": "",
           "out_tok": "", "ans_tok": "", "rea_tok": ""}
    try:
        pin = float(m.get("price1mInputTokens") or 0)
        pout = float(m.get("price1mOutputTokens") or 0)
        spd = float(m.get("outputSpeed") or 0)
    except (TypeError, ValueError):
        return out
    if not (pin or pout):
        return out
    tc = m.get("canonicalEvalTokenCounts") or {}
    cost = inp = outp = rea = tsec = otok = atok = rtok = 0.0
    hit = False
    for ev_name, (w, n) in AA_INDEX_V5.items():
        ev = tc.get(ev_name)
        if not isinstance(ev, dict):
            continue
        try:
            i = float(ev.get("input") or 0)
            a = float(ev.get("answer") or 0)
            r = float(ev.get("reasoning") or 0)
        except (TypeError, ValueError):
            continue
        if not (i or a or r):
            continue
        hit = True
        cost += w * (i * pin + (a + r) * pout) / 1e6 / n
        inp += w * i * pin / 1e6 / n
        outp += w * a * pout / 1e6 / n
        rea += w * r * pout / 1e6 / n
        otok += w * (a + r) / n
        atok += w * a / n
        rtok += w * r / n
        if spd > 0 and (a or r):
            tsec += w * (a + r) / spd / n
    if not hit:
        return out
    out["cost"] = round(cost, 6)
    out["input"] = round(inp, 6)
    out["output"] = round(outp, 6)
    out["reasoning"] = round(rea, 6)
    out["out_tok"] = round(otok, 1)
    out["ans_tok"] = round(atok, 1)
    out["rea_tok"] = round(rtok, 1)
    if tsec > 0:
        # ponytail: minutes to match AA Time per Task display (was seconds)
        out["time"] = round(tsec / 60, 2)
    return out


def main() -> None:
    page_url = sys.argv[sys.argv.index("--page-url") + 1] if "--page-url" in sys.argv else DEFAULT_URL
    out = sys.argv[sys.argv.index("--out") + 1] if "--out" in sys.argv else "/tmp/opencode/aa-intel-630.csv"
    html = get(page_url).decode("utf-8", errors="replace")
    models, source = models_from_page(html)
    if not models:
        sys.exit("ERROR: no model rows in manifest or RSC initialModels (site changed?)")
    assign_slugs(models, load_known_slugs(out))
    print(f"source: {source}; models: {len(models)} ({sum(1 for r in models if r.get('intelligenceIndex') is not None)} scored)", file=sys.stderr)

    cols = ["id", "slug", "name", "shortName", "creator", "releaseDate", "sizeClass",
            "isReasoning", "isOpenWeights", "deprecated",
            "intelligenceIndex", "intelligenceIndexIsEstimated"]
    seen, extra = set(cols), []
    for r in models:
        for k in r:
            if k not in seen:
                seen.add(k)
                extra.append(k)
    cols += sorted(extra) + [
        "est_cost_per_task_usd", "est_cost_input_usd", "est_cost_output_usd",
        "est_cost_reasoning_usd", "est_time_per_task_min",
        "est_output_tokens_per_task", "est_answer_tokens_per_task",
        "est_reasoning_tokens_per_task",
    ]
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in models:
            est = est_metrics(r)
            # The 2026-12 payload ships measured per-task cost/time directly and
            # no longer ships canonical token counts to estimate them from.
            if est["cost"] == "" and r.get("intelligenceIndexCostPerTask") is not None:
                est["cost"] = round(float(r["intelligenceIndexCostPerTask"]), 4)
            if est["time"] == "" and r.get("intelligenceIndexTimePerTask") is not None:
                est["time"] = round(float(r["intelligenceIndexTimePerTask"]) / 60, 2)
            row = {k: ("" if v is None else (json.dumps(v) if isinstance(v, (dict, list)) else v))
                   for k, v in r.items()}
            row["est_cost_per_task_usd"] = est["cost"]
            row["est_cost_input_usd"] = est["input"]
            row["est_cost_output_usd"] = est["output"]
            row["est_cost_reasoning_usd"] = est["reasoning"]
            row["est_time_per_task_min"] = est["time"]
            row["est_output_tokens_per_task"] = est["out_tok"]
            row["est_answer_tokens_per_task"] = est["ans_tok"]
            row["est_reasoning_tokens_per_task"] = est["rea_tok"]
            w.writerow(row)
    print(f"wrote {out}", file=sys.stderr)


if __name__ == "__main__":
    main()
