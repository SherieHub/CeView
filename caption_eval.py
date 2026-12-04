"""
CeView caption evaluation (RQ3): CeView caption agent vs. a zero-shot LLM baseline.

What it does
------------
1. generate  Builds N business profiles from the labelled CSV (test split, excluding
             Out of Scope), then for each profile x market (South Korea, Japan, USA):
               - CeView:   POST {ceview_url}/internal/generation/caption  (the real agent)
               - Baseline: the same Groq model, one plain prompt, no CeView pipeline
             Writes profiles.json, captions_ceview.jsonl, captions_baseline.jsonl.
             Safe to re-run: finished (profile, market) pairs are skipped.

2. score     Computes, for every caption of both systems:
               - grounding     SBERT cosine(caption, business description)
                               (paraphrase-multilingual-MiniLM-L12-v2, handles KO/JA)
               - length_ok     IG <= 2,200 | TikTok <= 300 | Facebook <= 500 characters
               - hashtags_ok   IG 10-30 | TikTok 3-5 | Facebook 1-3 hashtags
               - language_ok   >= 50% of letters in the target script
                               (Hangul for KR, kana/kanji for JP, Latin for US)
               - distinctness  mean pairwise cosine between the 3 options of one
                               platform (lower = options differ more)
             Writes per_caption.csv, summary.json, summary.md.
             Grounding is compared CeView vs baseline with a paired Wilcoxon test
             (pairs = same profile, market and platform).

Running it (Colab or local)
---------------------------
  # 1. Start CeView's caption service (repo: backend/fastapi-sbert)
  git clone https://github.com/SherieHub/CeView && cd CeView/backend/fastapi-sbert
  pip install -r requirements.txt
  export GROQ_API_KEY=...            # required
  export SERPAPI_API_KEY=...         # optional; without it research uses templates
  nohup uvicorn app.main:app --host 127.0.0.1 --port 8000 > sbert.log 2>&1 &
  curl http://127.0.0.1:8000/healthz   # wait until {"status":"ok"}

  # 2. Generate (same GROQ_API_KEY is used for the baseline)
  python caption_eval.py generate --csv Business_Classification_Data.csv --n 30

  # 3. Score
  pip install sentence-transformers scipy pandas
  python caption_eval.py score

Send back: summary.json, summary.md, per_caption.csv, captions_ceview.jsonl,
captions_baseline.jsonl, profiles.json.
"""
from __future__ import annotations

import argparse
import csv
import itertools
import json
import os
import random
import re
import sys
import time
from pathlib import Path

CATEGORIES = [
    "Coastal & Island", "Adventure & Nature", "Cultural & Heritage",
    "Theme Parks / Entertainment", "Urban & City", "Culinary & Gastronomy",
    "Accommodation & Staycation",
]
MARKETS = {"KR": "South Korea", "JP": "Japan", "US": "USA"}
PLATFORMS = ("instagram", "tiktok", "facebook")
MAX_CHARS = {"instagram": 2200, "tiktok": 300, "facebook": 500}
HASHTAG_RANGE = {"instagram": (10, 30), "tiktok": (3, 5), "facebook": (1, 3)}
DEFAULT_MODEL = "openai/gpt-oss-120b"          # CeView's DEFAULT_GROQ_MODEL
GROQ_BASE_URL = "https://api.groq.com/openai/v1"
ENCODER = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"


# ----------------------------------------------------------------- profiles
def _truthy(v: str) -> bool:
    return str(v).strip().lower() in {"1", "1.0", "true", "yes", "y"}


def build_profiles(csv_path: Path, n: int, seed: int) -> list[dict]:
    with open(csv_path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    cols = list(rows[0].keys())
    offer, experience, features = cols[3], cols[4], cols[5]   # the three free-text answers

    pool = [r for r in rows
            if r.get("split", "").strip().lower() == "test" and not _truthy(r.get("Out of Scope", "0"))]
    random.Random(seed).shuffle(pool)
    profiles = []
    for i, r in enumerate(pool[:n]):
        name = r["Business name"].strip()
        btype = r["Business type"].strip()
        loc = r["Location (city / municipality)"].strip()
        desc = (f"{name} is a {btype} in {loc}. Offers: {r[offer].strip()}. "
                f"Guest experience: {r[experience].strip()}. "
                f"Facilities and features: {r[features].strip()}.")
        profiles.append({
            "profile_id": f"P{i + 1:03d}",
            "business_name": name,
            "business_description": desc,
            "business_services": [s.strip() for s in r[offer].split(",") if s.strip()][:10],
            "market_category": ", ".join(c for c in CATEGORIES if _truthy(r.get(c, "0"))),
        })
    if len(profiles) < n:
        print(f"Only {len(profiles)} eligible test profiles (asked for {n}).")
    return profiles


# ------------------------------------------------------------------ generate
def _done_keys(path: Path) -> set[tuple[str, str]]:
    if not path.exists():
        return set()
    keys = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rec = json.loads(line)
            keys.add((rec["profile_id"], rec["market"]))
    return keys


def _retry(fn, tries: int = 5, wait: int = 20):
    for attempt in range(1, tries + 1):
        try:
            return fn()
        except Exception as exc:  # rate limits, timeouts, malformed JSON
            if attempt == tries:
                raise
            print(f"    attempt {attempt} failed ({str(exc)[:120]}); waiting {wait * attempt}s")
            time.sleep(wait * attempt)


def ceview_captions(url: str, profile: dict, market: str) -> dict:
    import requests
    body = {
        "business_name": profile["business_name"],
        "business_description": profile["business_description"],
        "business_services": profile["business_services"],
        "market_category": profile["market_category"],
        "target_market": market,
    }
    r = requests.post(f"{url.rstrip('/')}/internal/generation/caption", json=body, timeout=600)
    r.raise_for_status()
    caps = r.json()["captions"]
    return {p: caps.get(p, {}).get("options", []) for p in PLATFORMS}


def _extract_json(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("no JSON object in baseline reply")
    return json.loads(m.group(0))


def baseline_captions(client, model: str, profile: dict, market: str) -> dict:
    prompt = (
        f"Write social media captions that promote this business to travelers from {market}.\n"
        f"Business: {profile['business_name']}\n"
        f"Description: {profile['business_description']}\n\n"
        f"Write 3 different captions each for Instagram, TikTok and Facebook, in the language "
        f"travelers from {market} use.\n"
        'Return only JSON: {"instagram": ["...","...","..."], "tiktok": ["...","...","..."], '
        '"facebook": ["...","...","..."]}'
    )
    reply = client.chat.completions.create(
        model=model, temperature=0.7, max_tokens=8192,
        messages=[{"role": "user", "content": prompt}],
    )
    data = _extract_json(reply.choices[0].message.content or "")
    return {p: [str(c) for c in data.get(p, [])][:3] for p in PLATFORMS}


def cmd_generate(a) -> None:
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    prof_path = out / "profiles.json"
    if prof_path.exists():
        profiles = json.loads(prof_path.read_text(encoding="utf-8"))
        print(f"Reusing {len(profiles)} profiles from {prof_path}")
    else:
        profiles = build_profiles(Path(a.csv), a.n, a.seed)
        prof_path.write_text(json.dumps(profiles, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Wrote {len(profiles)} profiles to {prof_path}")
    if a.dry_run:
        return

    key = os.environ.get("GROQ_API_KEY")
    if not key:
        sys.exit("Set GROQ_API_KEY first.")
    from openai import OpenAI
    client = OpenAI(api_key=key, base_url=GROQ_BASE_URL)
    model = os.environ.get("GROQ_MODEL", DEFAULT_MODEL)

    jobs = [("ceview", out / "captions_ceview.jsonl"), ("baseline", out / "captions_baseline.jsonl")]
    for system, path in jobs:
        done = _done_keys(path)
        for p, (mk, market) in itertools.product(profiles, MARKETS.items()):
            if (p["profile_id"], mk) in done:
                continue
            print(f"[{system}] {p['profile_id']} {mk}")
            try:
                if system == "ceview":
                    caps = _retry(lambda: ceview_captions(a.ceview_url, p, market))
                else:
                    caps = _retry(lambda: baseline_captions(client, model, p, market))
                rec = {"profile_id": p["profile_id"], "market": mk, "system": system, "captions": caps}
            except Exception as exc:
                rec = {"profile_id": p["profile_id"], "market": mk, "system": system,
                       "captions": {}, "error": str(exc)[:300]}
                print(f"    FAILED: {rec['error']}")
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            time.sleep(a.pause)
    print("Done. Next: python caption_eval.py score")


# --------------------------------------------------------------------- score
HASHTAG = re.compile(r"#[^\s#]+")
SCRIPTS = {
    "KR": re.compile(r"[가-힣ᄀ-ᇿ㄰-㆏]"),
    "JP": re.compile(r"[぀-ヿ一-鿿]"),
    "US": re.compile(r"[A-Za-z]"),
}


def target_script_share(text: str, market: str) -> float:
    body = HASHTAG.sub(" ", text)
    letters = [ch for ch in body if ch.isalpha()]
    if not letters:
        return 0.0
    return sum(1 for ch in letters if SCRIPTS[market].match(ch)) / len(letters)


def caption_checks(text: str, platform: str, market: str) -> dict:
    tags = len(HASHTAG.findall(text))
    lo, hi = HASHTAG_RANGE[platform]
    share = target_script_share(text, market)
    return {
        "chars": len(text),
        "hashtags": tags,
        "length_ok": len(text) <= MAX_CHARS[platform],
        "hashtags_ok": lo <= tags <= hi,
        "script_share": round(share, 3),
        "language_ok": share >= 0.5,
    }


def _load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def _msd(xs) -> str:
    import statistics as st
    xs = list(xs)
    if not xs:
        return "n/a"
    return f"{st.mean(xs):.3f} ± {st.stdev(xs):.3f}" if len(xs) > 1 else f"{xs[0]:.3f}"


def cmd_score(a, encode=None) -> None:
    import numpy as np
    import pandas as pd

    out = Path(a.out)
    profiles = {p["profile_id"]: p for p in json.loads((out / "profiles.json").read_text(encoding="utf-8"))}
    records = _load(out / "captions_ceview.jsonl") + _load(out / "captions_baseline.jsonl")
    failures = {s: sum(1 for r in records if r["system"] == s and r.get("error")) for s in ("ceview", "baseline")}

    if encode is None:
        from sentence_transformers import SentenceTransformer
        model = SentenceTransformer(ENCODER)
        encode = lambda texts: model.encode(texts, normalize_embeddings=True, batch_size=64)

    rows = []
    for r in records:
        for platform in PLATFORMS:
            for i, text in enumerate(r["captions"].get(platform, [])):
                if not text.strip():
                    continue
                rows.append({"system": r["system"], "profile_id": r["profile_id"], "market": r["market"],
                             "platform": platform, "option": i + 1, "caption": text,
                             **caption_checks(text, platform, r["market"])})
    df = pd.DataFrame(rows)
    if df.empty:
        sys.exit("No captions to score.")

    cap_vecs = np.asarray(encode(df["caption"].tolist()))
    pid_list = list(profiles)
    desc_vecs = dict(zip(pid_list, np.asarray(encode([profiles[p]["business_description"] for p in pid_list]))))
    df["grounding"] = [float(v @ desc_vecs[pid]) for v, pid in zip(cap_vecs, df["profile_id"])]
    df["_vec"] = list(cap_vecs)

    # distinctness: mean pairwise cosine among the options of one platform
    dist = []
    for key, g in df.groupby(["system", "profile_id", "market", "platform"]):
        vecs = list(g["_vec"])
        if len(vecs) >= 2:
            sims = [float(x @ y) for x, y in itertools.combinations(vecs, 2)]
            dist.append({"system": key[0], "pairwise_similarity": sum(sims) / len(sims)})
    dist = pd.DataFrame(dist)
    df.drop(columns="_vec").to_csv(out / "per_caption.csv", index=False, encoding="utf-8")

    # paired grounding test: mean per (profile, market, platform), CeView vs baseline
    unit = df.groupby(["system", "profile_id", "market", "platform"])["grounding"].mean().unstack(0).dropna()
    paired = {}
    if {"ceview", "baseline"} <= set(unit.columns) and len(unit) >= 5:
        from scipy.stats import wilcoxon
        diff = unit["ceview"] - unit["baseline"]
        stat = wilcoxon(unit["ceview"], unit["baseline"])
        paired = {"pairs": int(len(diff)), "mean_difference": round(float(diff.mean()), 4),
                  "ceview_higher_share": round(float((diff > 0).mean()), 3),
                  "wilcoxon_statistic": float(stat.statistic), "p_value": float(stat.pvalue)}

    summary = {"n_profiles": len(profiles), "failed_requests": failures, "paired_grounding": paired, "systems": {}}
    for system, g in df.groupby("system"):
        s = {"captions": int(len(g)), "grounding": _msd(g["grounding"])}
        s["grounding_by_market"] = {m: _msd(x["grounding"]) for m, x in g.groupby("market")}
        s["length_ok_by_platform"] = {p: round(float(x["length_ok"].mean()), 3) for p, x in g.groupby("platform")}
        s["hashtags_ok_by_platform"] = {p: round(float(x["hashtags_ok"].mean()), 3) for p, x in g.groupby("platform")}
        s["language_ok_by_market"] = {m: round(float(x["language_ok"].mean()), 3) for m, x in g.groupby("market")}
        if not dist.empty:
            s["option_pairwise_similarity"] = _msd(dist.loc[dist["system"] == system, "pairwise_similarity"])
        summary["systems"][system] = s
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    lines = ["| Metric | CeView | Zero-shot baseline |", "|---|---|---|"]
    def get(system, *keys):
        d = summary["systems"].get(system, {})
        for k in keys:
            d = d.get(k, {}) if isinstance(d, dict) else {}
        return d if d != {} else None

    def row(label, *ks):
        lines.append(f"| {label} | {get('ceview', *ks) or 'n/a'} | {get('baseline', *ks) or 'n/a'} |")
    row("Captions scored", "captions")
    row("Grounding (cosine to profile)", "grounding")
    for m in MARKETS:
        row(f"Grounding, {m}", "grounding_by_market", m)
    for p in PLATFORMS:
        row(f"Length within limit, {p}", "length_ok_by_platform", p)
        row(f"Hashtag count in range, {p}", "hashtags_ok_by_platform", p)
    for m in MARKETS:
        row(f"Target-language captions, {m}", "language_ok_by_market", m)
    row("Similarity between options (lower = more distinct)", "option_pairwise_similarity")
    lines.append(f"| Failed requests | {failures['ceview']} | {failures['baseline']} |")
    if paired:
        lines.append("")
        lines.append(f"Paired grounding (n = {paired['pairs']}): mean difference {paired['mean_difference']:+.4f}, "
                     f"CeView higher in {paired['ceview_higher_share']:.0%} of pairs, "
                     f"Wilcoxon p = {paired['p_value']:.4g}")
    (out / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


# ---------------------------------------------------------------------- main
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate")
    g.add_argument("--csv", required=True)
    g.add_argument("--n", type=int, default=30)
    g.add_argument("--seed", type=int, default=42)
    g.add_argument("--ceview-url", default="http://127.0.0.1:8000")
    g.add_argument("--pause", type=float, default=2.0, help="seconds between requests")
    g.add_argument("--dry-run", action="store_true", help="only build profiles.json")
    g.add_argument("--out", default="caption_eval_out")
    s = sub.add_parser("score")
    s.add_argument("--out", default="caption_eval_out")
    a = ap.parse_args()
    cmd_generate(a) if a.cmd == "generate" else cmd_score(a)


if __name__ == "__main__":
    main()
