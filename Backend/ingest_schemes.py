"""
Ingestion, cleaning, chunking, embedding, and Supabase pgvector storage
for Govt_Scheme_cleaned.csv -> public.scheme_chunks.
"""

import argparse
import csv
import hashlib
import html
import json
import logging
import math
import os
import random
import re
import statistics
import sys
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
import tiktoken
from dotenv import load_dotenv

# ------------------------------------------------------------------------------
# Configuration
# ------------------------------------------------------------------------------
BACKEND_DIR = Path(__file__).resolve().parent
load_dotenv(dotenv_path=BACKEND_DIR / ".env")

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().strip("'\"").rstrip("/")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip().strip("'\"")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip().strip("'\"")

EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "BAAI/bge-small-en-v1.5").strip()
EMBEDDING_DIM = int(os.getenv("EMBEDDING_DIM", "384"))
BATCH_SIZE = int(os.getenv("BATCH_SIZE", "32"))
MAX_CHUNK_TOKENS = int(os.getenv("MAX_CHUNK_TOKENS", "400"))
OVERLAP_TOKENS = int(os.getenv("OVERLAP_TOKENS", "50"))
MIN_BODY_CHARS = int(os.getenv("MIN_BODY_CHARS", "10"))
CHUNKER_VERSION = "v1"

TOKENIZER = tiktoken.get_encoding("cl100k_base")

PLACEHOLDERS = {"", "-", "n/a", "na", "none", "null", "nil"}
SECTIONS: List[Tuple[str, str, str]] = [
    ("overview", "details", "Overview"),
    ("benefits", "benefits", "Benefits"),
    ("eligibility", "eligibility", "Eligibility"),
    ("application_process", "application_process", "Application Process"),
    ("documents_required", "documents_required", "Documents Required"),
    ("faqs", "faqs", "FAQs"),
]
ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]")
HTML_TAG_RE = re.compile(r"</?[a-zA-Z][a-zA-Z0-9]*(?:\s[^>]*)?>")
MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
MULTI_BLANK_RE = re.compile(r"\n{3,}")
MODE_LINE_RE = re.compile(r"^\[[^\]]+\]$")
ITEM_START_RE = re.compile(r"^(?:[-*•]\s+|\d+[.)]\s+)")
SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'(\[])")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("ingest_schemes")


# ------------------------------------------------------------------------------
# Cleaning & Token Estimation
# ------------------------------------------------------------------------------
def estimate_tokens(text: str) -> int:
    """Exact token count using tiktoken cl100k_base."""
    if not text:
        return 0
    return len(TOKENIZER.encode(text, disallowed_special=()))


def clean_text(raw: str) -> Tuple[str, bool, bool]:
    """
    Normalize text per Section 3.
    Returns (cleaned_text, had_nbsp, had_zw).
    """
    if not raw:
        return "", False, False

    had_nbsp = "\u00a0" in raw
    had_zw = bool(ZERO_WIDTH_RE.search(raw))

    text = unicodedata.normalize("NFC", raw)
    text = text.replace("\u00a0", " ")
    text = ZERO_WIDTH_RE.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    if HTML_TAG_RE.search(text):
        text = HTML_TAG_RE.sub("", text)
        text = html.unescape(text)

    lines = [MULTI_SPACE_RE.sub(" ", line.rstrip()) for line in text.split("\n")]
    text = "\n".join(lines).strip()
    text = MULTI_BLANK_RE.sub("\n\n", text)

    if text.lower() in PLACEHOLDERS:
        return "", had_nbsp, had_zw
    return text, had_nbsp, had_zw


def parse_tags(raw_tags: str) -> List[str]:
    """Split on commas, strip, drop empty, dedupe case-insensitively preserving order."""
    seen = set()
    result: List[str] = []
    for part in raw_tags.split(","):
        tag = part.strip()
        if not tag or tag.lower() in PLACEHOLDERS:
            continue
        key = tag.lower()
        if key not in seen:
            seen.add(key)
            result.append(tag)
    return result


# ------------------------------------------------------------------------------
# Chunking
# ------------------------------------------------------------------------------
def _split_words(text: str, max_tokens: int, overlap_tokens: int) -> List[str]:
    words = text.split()
    parts: List[str] = []
    cur: List[str] = []
    for w in words:
        candidate = " ".join(cur + [w])
        if cur and estimate_tokens(candidate) > max_tokens:
            parts.append(" ".join(cur))
            overlap_words = cur[-max(1, overlap_tokens // 2):] if overlap_tokens > 0 else []
            cur = overlap_words + [w]
        else:
            cur.append(w)
    if cur:
        parts.append(" ".join(cur))
    return parts


def _split_sentences(text: str, max_tokens: int, overlap_tokens: int) -> List[str]:
    sentences = SENTENCE_SPLIT_RE.split(text)
    if len(sentences) == 1:
        return _split_words(text, max_tokens, overlap_tokens)

    parts: List[str] = []
    cur_sents: List[str] = []
    for sent in sentences:
        if estimate_tokens(sent) > max_tokens:
            if cur_sents:
                parts.append(" ".join(cur_sents))
                cur_sents = []
            parts.extend(_split_words(sent, max_tokens, overlap_tokens))
            continue
        candidate = " ".join(cur_sents + [sent])
        if cur_sents and estimate_tokens(candidate) > max_tokens:
            parts.append(" ".join(cur_sents))
            cur_sents = [sent]
        else:
            cur_sents.append(sent)
    if cur_sents:
        parts.append(" ".join(cur_sents))
    return parts


def _pack_units(units: List[str], max_tokens: int, overlap_tokens: int, sep: str = "\n") -> List[str]:
    """Greedily pack natural units up to max_tokens; split oversized units cleanly."""
    chunks: List[str] = []
    cur: List[str] = []
    for unit in units:
        unit = unit.strip()
        if not unit:
            continue
        if estimate_tokens(unit) > max_tokens:
            if cur:
                chunks.append(sep.join(cur))
                cur = []
            chunks.extend(_split_sentences(unit, max_tokens, overlap_tokens))
            continue
        candidate = sep.join(cur + [unit])
        if cur and estimate_tokens(candidate) > max_tokens:
            chunks.append(sep.join(cur))
            cur = [unit]
        else:
            cur.append(unit)
    if cur:
        chunks.append(sep.join(cur))
    return chunks


def _split_list_items(text: str) -> List[str]:
    """Group multi-line bullet/numbered items together."""
    items: List[str] = []
    cur: List[str] = []
    for line in text.split("\n"):
        if ITEM_START_RE.match(line.strip()) and cur:
            items.append("\n".join(cur))
            cur = [line]
        else:
            cur.append(line)
    if cur:
        items.append("\n".join(cur))
    return items if len(items) > 1 else text.split("\n\n")


def _chunk_application_process(body: str, max_tokens: int, overlap_tokens: int) -> List[str]:
    blocks: List[Tuple[Optional[str], str]] = []
    cur_mode: Optional[str] = None
    cur_lines: List[str] = []
    for line in body.split("\n"):
        if MODE_LINE_RE.match(line.strip()):
            if cur_lines:
                blocks.append((cur_mode, "\n".join(cur_lines).strip()))
                cur_lines = []
            cur_mode = line.strip()
        else:
            cur_lines.append(line)
    if cur_lines or cur_mode:
        blocks.append((cur_mode, "\n".join(cur_lines).strip()))

    out: List[str] = []
    for mode, content in blocks:
        full = f"{mode}\n{content}".strip() if mode else content
        if estimate_tokens(full) <= max_tokens:
            if full:
                out.append(full)
        else:
            mode_tokens = estimate_tokens(mode) + 2 if mode else 0
            sub_parts = _pack_units(_split_list_items(content), max(50, max_tokens - mode_tokens), overlap_tokens)
            for part in sub_parts:
                out.append(f"{mode}\n{part}".strip() if mode else part)
    return out


def _chunk_faqs(body: str, max_tokens: int, overlap_tokens: int) -> List[str]:
    # Split into Q+A pairs
    pairs: List[str] = []
    cur: List[str] = []
    for line in body.split("\n"):
        if line.strip().startswith("Q:") and cur:
            pairs.append("\n".join(cur).strip())
            cur = [line]
        else:
            cur.append(line)
    if cur:
        pairs.append("\n".join(cur).strip())

    out: List[str] = []
    cur_pack: List[str] = []
    for pair in pairs:
        if not pair:
            continue
        if estimate_tokens(pair) > max_tokens:
            if cur_pack:
                out.append("\n\n".join(cur_pack))
                cur_pack = []
            # Split oversized Q+A pair at sentence boundaries, repeating Q:
            lines = pair.split("\n", 1)
            q_line = lines[0] if lines[0].strip().startswith("Q:") else ""
            ans = lines[1] if len(lines) > 1 else pair
            q_tokens = estimate_tokens(q_line) + 2 if q_line else 0
            for part in _split_sentences(ans, max(50, max_tokens - q_tokens), overlap_tokens):
                out.append(f"{q_line}\n{part}".strip() if q_line else part)
            continue
        candidate = "\n\n".join(cur_pack + [pair])
        if cur_pack and estimate_tokens(candidate) > max_tokens:
            out.append("\n\n".join(cur_pack))
            cur_pack = [pair]
        else:
            cur_pack.append(pair)
    if cur_pack:
        out.append("\n\n".join(cur_pack))
    return out


def chunk_scheme(
    row: Dict[str, str],
    max_tokens: int,
    overlap_tokens: int,
    min_body_chars: int,
    model_name: str,
    model_dim: int,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Clean and chunk one scheme row. Returns (chunks, stats)."""
    scheme_id = int(row["id"])
    scheme_name, _, _ = clean_text(row["scheme_name"])
    ministry, _, _ = clean_text(row["ministry"])
    source_url = row["source_url"].strip()
    tags = parse_tags(row["tags"])
    sources_ref, _, _ = clean_text(row["sources_and_references"])

    empties: List[str] = []
    nbsp_count = 0
    zw_count = 0
    chunks: List[Dict[str, Any]] = []
    chunk_index = 0

    for sec_key, col_name, sec_label in SECTIONS:
        body, had_nbsp, had_zw = clean_text(row[col_name])
        if had_nbsp:
            nbsp_count += 1
        if had_zw:
            zw_count += 1
        if not body:
            empties.append(col_name)
            continue
        if len(body) < min_body_chars and len(body.split()) < 2:
            empties.append(col_name)
            continue

        header_lines = [
            f"Scheme: {scheme_name}",
            f"Ministry: {ministry}",
            f"Section: {sec_label}",
        ]
        if sec_key == "overview" and tags:
            header_lines.append(f"Tags: {', '.join(tags)}")
        header = "\n".join(header_lines) + "\n\n"
        body_budget = max(80, max_tokens - estimate_tokens(header))

        if estimate_tokens(body) <= body_budget:
            bodies = [body]
        elif sec_key == "application_process":
            bodies = _chunk_application_process(body, body_budget, overlap_tokens)
        elif sec_key == "faqs":
            bodies = _chunk_faqs(body, body_budget, overlap_tokens)
        else:
            bodies = _pack_units(_split_list_items(body), body_budget, overlap_tokens)

        for sec_part, b in enumerate(bodies):
            full_text = header + b
            tok_count = estimate_tokens(full_text)
            c_hash = hashlib.sha256(
                f"{full_text}\0{model_name}\0{model_dim}\0{CHUNKER_VERSION}".encode("utf-8")
            ).hexdigest()
            chunks.append(
                {
                    "scheme_id": scheme_id,
                    "chunk_index": chunk_index,
                    "content": full_text,
                    "content_hash": c_hash,
                    "embedding_model": model_name,
                    "metadata": {
                        "scheme_name": scheme_name,
                        "ministry": ministry,
                        "tags": tags,
                        "source_url": source_url,
                        "sources_and_references": sources_ref or None,
                        "section": sec_key,
                        "section_part": sec_part,
                        "chunker_version": CHUNKER_VERSION,
                        "token_count": tok_count,
                    },
                }
            )
            chunk_index += 1

    return chunks, {"empties": empties, "nbsp": nbsp_count, "zw": zw_count}


# ------------------------------------------------------------------------------
# Embedding & Supabase REST Client
# ------------------------------------------------------------------------------
def load_embedder(model_name: str):
    from sentence_transformers import SentenceTransformer

    model = SentenceTransformer(model_name)
    dim = model.get_sentence_embedding_dimension()
    if dim != EMBEDDING_DIM:
        raise ValueError(f"Model {model_name} dim {dim} != EMBEDDING_DIM {EMBEDDING_DIM}")
    return model


def embed_texts(model, texts: List[str], batch_size: int) -> List[List[float]]:
    vecs = model.encode(texts, batch_size=batch_size, normalize_embeddings=True, show_progress_bar=False)
    out: List[List[float]] = []
    for v in vecs:
        lst = [float(x) for x in v]
        if len(lst) != EMBEDDING_DIM or any(math.isnan(x) or math.isinf(x) for x in lst):
            raise ValueError(f"Invalid embedding vector (dim={len(lst)}, expected={EMBEDDING_DIM})")
        out.append(lst)
    return out


def _request_with_retry(method: str, url: str, headers: Dict[str, str], **kwargs) -> requests.Response:
    for attempt in range(5):
        try:
            resp = requests.request(method, url, headers=headers, timeout=30, **kwargs)
            if resp.status_code in (429, 500, 502, 503, 504):
                raise requests.HTTPError(f"HTTP {resp.status_code}: {resp.text[:200]}", response=resp)
            resp.raise_for_status()
            return resp
        except (requests.ConnectionError, requests.Timeout, requests.HTTPError) as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status and status not in (429, 500, 502, 503, 504):
                raise
            if attempt == 4:
                raise
            delay = (2 ** attempt) + random.uniform(0, 0.5)
            time.sleep(delay)
    raise RuntimeError("Unreachable")


def sync_scheme_rest(
    scheme_id: int,
    chunks: List[Dict[str, Any]],
    embedder,
    batch_size: int,
    reembed: bool,
) -> Dict[str, int]:
    """Idempotent per-scheme sync via Supabase REST (upsert-first, delete-obsolete-after)."""
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
    }
    base = f"{SUPABASE_URL}/rest/v1/scheme_chunks"

    # 1. Read existing rows for this scheme
    r = _request_with_retry(
        "GET",
        f"{base}?scheme_id=eq.{scheme_id}&select=chunk_index,content_hash,embedding_model",
        headers=headers,
    )
    existing = {row["chunk_index"]: row for row in r.json()}

    to_embed: List[Dict[str, Any]] = []
    skipped = 0
    for c in chunks:
        ex = existing.get(c["chunk_index"])
        if (
            not reembed
            and ex is not None
            and ex.get("content_hash") == c["content_hash"]
            and ex.get("embedding_model") == c["embedding_model"]
        ):
            skipped += 1
        else:
            to_embed.append(c)

    inserted = 0
    updated = 0
    if to_embed:
        texts = [c["content"] for c in to_embed]
        vectors = embed_texts(embedder, texts, batch_size=batch_size)
        now_iso = datetime.now(timezone.utc).isoformat()
        payload = []
        for c, vec in zip(to_embed, vectors):
            if c["chunk_index"] in existing:
                updated += 1
            else:
                inserted += 1
            payload.append(
                {
                    "scheme_id": c["scheme_id"],
                    "chunk_index": c["chunk_index"],
                    "content": c["content"],
                    "embedding": vec,
                    "content_hash": c["content_hash"],
                    "embedding_model": c["embedding_model"],
                    "metadata": c["metadata"],
                    "updated_at": now_iso,
                }
            )
        upsert_headers = {**headers, "Prefer": "resolution=merge-duplicates"}
        _request_with_retry("POST", f"{base}?on_conflict=scheme_id,chunk_index", headers=upsert_headers, json=payload)

    # 2. Delete obsolete chunk_index >= len(chunks)
    deleted = 0
    obsolete_indices = [idx for idx in existing if idx >= len(chunks)]
    if obsolete_indices:
        _request_with_retry(
            "DELETE",
            f"{base}?scheme_id=eq.{scheme_id}&chunk_index=gte.{len(chunks)}",
            headers=headers,
        )
        deleted = len(obsolete_indices)

    return {
        "embedded": len(to_embed),
        "inserted": inserted,
        "updated": updated,
        "skipped": skipped,
        "deleted": deleted,
    }


# ------------------------------------------------------------------------------
# CLI Entry Point
# ------------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(description="Ingest Govt_Scheme_cleaned.csv into Supabase scheme_chunks.")
    parser.add_argument("--csv", default=str(BACKEND_DIR / "Govt_Scheme_cleaned.csv"))
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--ids", default="", help="Comma-separated scheme IDs to process")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--batch-size", type=int, default=BATCH_SIZE)
    parser.add_argument("--reembed", action="store_true")
    parser.add_argument("--report-json", default="")
    args = parser.parse_args()

    target_ids = {int(x.strip()) for x in args.ids.split(",") if x.strip()} if args.ids else None
    embedder = None if args.dry_run else load_embedder(EMBEDDING_MODEL)

    rows_read = 0
    valid_schemes = 0
    invalid_schemes = 0
    empties_per_col: Dict[str, int] = {}
    chunks_per_section: Dict[str, int] = {}
    token_counts: List[int] = []
    total_nbsp = 0
    total_zw = 0
    totals = {"embedded": 0, "inserted": 0, "updated": 0, "skipped": 0, "deleted": 0}
    failures: List[Dict[str, Any]] = []
    samples: Dict[str, Any] = {}

    with open(args.csv, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            rows_read += 1
            raw_id = (row.get("id") or "").strip()
            if not raw_id.isdigit():
                invalid_schemes += 1
                continue
            sid = int(raw_id)
            if target_ids is not None and sid not in target_ids:
                continue
            if not (row.get("scheme_name") or "").strip():
                invalid_schemes += 1
                continue

            chunks, stats = chunk_scheme(
                row, MAX_CHUNK_TOKENS, OVERLAP_TOKENS, MIN_BODY_CHARS, EMBEDDING_MODEL, EMBEDDING_DIM
            )
            if not chunks:
                invalid_schemes += 1
                continue

            valid_schemes += 1
            total_nbsp += stats["nbsp"]
            total_zw += stats["zw"]
            for col in stats["empties"]:
                empties_per_col[col] = empties_per_col.get(col, 0) + 1
            for c in chunks:
                sec = c["metadata"]["section"]
                chunks_per_section[sec] = chunks_per_section.get(sec, 0) + 1
                token_counts.append(c["metadata"]["token_count"])

            if args.dry_run and sid in (3738, 2447, 3154):
                samples[str(sid)] = chunks[0]

            if not args.dry_run:
                try:
                    res = sync_scheme_rest(sid, chunks, embedder, args.batch_size, args.reembed)
                    for k in totals:
                        totals[k] += res[k]
                except Exception as exc:
                    logger.error("Failed scheme_id=%s: %s", sid, exc)
                    failures.append({"scheme_id": sid, "error": str(exc)})

            if args.limit and valid_schemes >= args.limit:
                break

    token_counts.sort()
    p95 = token_counts[int(0.95 * len(token_counts))] if token_counts else 0
    report = {
        "dry_run": args.dry_run,
        "model": EMBEDDING_MODEL,
        "dim": EMBEDDING_DIM,
        "rows_read": rows_read,
        "valid_schemes": valid_schemes,
        "invalid_schemes": invalid_schemes,
        "total_chunks": len(token_counts),
        "chunks_per_section": chunks_per_section,
        "empties_per_col": empties_per_col,
        "token_stats": {
            "min": token_counts[0] if token_counts else 0,
            "median": int(statistics.median(token_counts)) if token_counts else 0,
            "p95": p95,
            "max": token_counts[-1] if token_counts else 0,
            "total_tokens": sum(token_counts),
        },
        "nbsp_cells": total_nbsp,
        "zw_cells": total_zw,
        "db_totals": totals,
        "failures": failures,
    }
    print(json.dumps(report, indent=2))
    if args.report_json:
        Path(args.report_json).write_text(json.dumps({"report": report, "samples": samples}, indent=2), encoding="utf-8")

    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
