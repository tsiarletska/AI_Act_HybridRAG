"""E9: how much retrieval recall is lost when the answer context shrinks from top-8 to fewer chunks.

No LLM calls: only query embeddings (gemini-embedding-2), each question embedded once.

Arm A (checks the E5-based estimate): structural chunks, dense ranking only, no resolver; a gold unit
  counts as found when >= 50% of its own 5-grams are in the first k chunks (E5's scoring, imported).
Arm B (what the app gets): the production search (hybrid BM25 0.25 + dense + glossary + resolver),
  gold matched by chunk ID, on two dev sets:
  - evals/retrieval_cases.yaml (50 questions, the set E5 used);
  - evals/e2e_cases.yaml, split dev, expect answer, with gold, without multi_turn (398 questions,
    first turn as typed, i.e. without the guard's rewrite).
Dev only: the test sets are frozen.

usage: uv run --env-file .env python -m evals.topk_sweep [--out evals/results/topk_sweep_dev.json]
"""

from __future__ import annotations

import argparse
import json
import time
from datetime import UTC, datetime
from pathlib import Path

import yaml

from app.ingest.chunker import load_chunks
from app.retrieval.search import Retriever
from evals.chunking_eval import PROD, own_texts, score, shingles, wc
from evals.run_retrieval_eval import matches

KS = range(1, 9)
EMBEDDER = "gemini2"


def e2e_dev_cases(path: str = "evals/e2e_cases.yaml") -> list[dict]:
    cases = yaml.safe_load(Path(path).read_text())
    return [dict(id=c["id"], q=c["turns"][0], gold=c["gold"], category=c["category"]) for c in cases
            if c["split"] == "dev" and c["expect"] == "answer" and c.get("gold") and c["category"] != "multi_turn"]


def freeze_queries(r: Retriever, questions: list[str]) -> None:
    """Embed every question once with patient retries, so a transient API error can never
    silently degrade a run to BM25-only."""
    emb, cache = r.embedder, {}
    for q in questions:
        for attempt in range(6):
            try:
                cache[q] = emb.embed_query(q)
                break
            except Exception:
                if attempt == 5:
                    raise
                time.sleep(2 ** attempt)
    emb.embed_query = lambda q: cache[q].copy()


def arm_a(r: Retriever, cases: list[dict]) -> dict:
    prod = load_chunks(PROD)
    own = own_texts(prod)
    unit_sh = {c.id: shingles(own[c.id]) for c in prod}
    agg = {k: {"hit": 0, "words": 0} for k in KS}
    for case in cases:
        ranked = [r.chunks[i] for i in r.rankings(case["q"], pool=50, titles=False)["dense"]]
        assert r.dense_ok, "dense retrieval failed"
        gunits = [unit_sh[c.id] for c in prod if matches(c, case["gold"])]
        gall = set().union(*gunits) if gunits else set()
        for k in KS:
            agg[k]["hit"] += score([c.text for c in ranked[:k]], gunits, gall)[0]
            agg[k]["words"] += sum(wc(c.text) for c in ranked[:k])
    n = len(cases)
    return {k: {"recall": round(v["hit"] / n, 3), "avg_words": round(v["words"] / n)} for k, v in agg.items()}


def arm_b(r: Retriever, cases: list[dict]) -> dict:
    first = []
    for case in cases:
        hits = r.search(case["q"], k=max(KS))
        assert r.dense_ok, "dense retrieval failed"
        first.append(next((n for n, h in enumerate(hits, 1) if matches(h.chunk, case["gold"])), None))
    n = len(cases)
    return {"recall": {k: round(sum(1 for f in first if f and f <= k) / n, 3) for k in KS},
            "misses_at_8": [c["id"] for c, f in zip(cases, first) if f is None]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="evals/results/topk_sweep_dev.json")
    args = ap.parse_args()
    dev = yaml.safe_load(Path("evals/retrieval_cases.yaml").read_text())
    e2e = e2e_dev_cases()
    r = Retriever(embedder=EMBEDDER)
    freeze_queries(r, [c["q"] for c in dev + e2e])
    res = {
        "run_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "embedder": EMBEDDER,
        "n_dev": len(dev),
        "n_e2e_dev": len(e2e),
        "arm_A_dense_E5_scoring_dev": arm_a(r, dev),
        "arm_B_product_dev": arm_b(r, dev),
        "arm_B_product_e2e_dev": arm_b(r, e2e),
    }
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(res, indent=2, ensure_ascii=False))
    print(f"dev {len(dev)} questions, e2e dev {len(e2e)} questions")
    print(f"{'k':>2} {'A recall':>9} {'words':>6} {'B dev':>7} {'B e2e':>7}")
    for k in KS:
        a = res["arm_A_dense_E5_scoring_dev"][k]
        print(f"{k:>2} {a['recall']:>9.2f} {a['avg_words']:>6} {res['arm_B_product_dev']['recall'][k]:>7.3f} "
              f"{res['arm_B_product_e2e_dev']['recall'][k]:>7.3f}")
    print(f"-> {args.out}")


if __name__ == "__main__":
    main()
