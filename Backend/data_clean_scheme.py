"""
Clean and Chunk Govt_Scheme_rows.csv for RAG Feeding
===================================================
Reads Backend/Govt_Scheme_rows.csv and produces:
1. Backend/Govt_Scheme_cleaned.csv   - Clean, human-readable CSV (no raw JSON/HTML/MD noise)
2. Backend/Govt_Scheme_rag_chunks.jsonl - Section-first, context-injected chunks ready for embedding
"""

import ast
import csv
import html
import json
import re
from pathlib import Path
from typing import Any, Dict, List

csv.field_size_limit(10**7)

BASE_DIR = Path(__file__).resolve().parent
INPUT_CSV = BASE_DIR / "Govt_Scheme_rows.csv"
CLEANED_CSV = BASE_DIR / "Govt_Scheme_cleaned.csv"
RAG_CHUNKS_JSONL = BASE_DIR / "Govt_Scheme_rag_chunks.jsonl"


def safe_parse_cell(value: Any) -> Any:
    """Safely parse JSON, double-encoded JSON, Python literals, or plain text."""
    if value is None:
        return []
    if isinstance(value, (list, dict)):
        return value

    text = str(value).strip()
    if not text or text.lower() in ("null", "none", "nan", "[]", "{}"):
        return []

    for _ in range(2):
        if isinstance(text, str) and text.startswith(("[", "{", '"')):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, str):
                    text = parsed.strip()
                    continue
                return parsed
            except json.JSONDecodeError:
                break

    if text.startswith(("[", "{")):
        try:
            return ast.literal_eval(text)
        except (ValueError, SyntaxError):
            pass

    return text


def clean_text(text: Any) -> str:
    """Strip HTML tags/entities, markdown syntax noise, and extra whitespace."""
    if text is None:
        return ""
    s = html.unescape(str(text))

    # Convert HTML breaks/blocks to newlines before stripping tags
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"</?(p|div|li|tr|h[1-6])[^>]*>", "\n", s, flags=re.IGNORECASE)
    s = re.sub(r"<[^>]+>", "", s)

    # Convert markdown links [Label](URL) -> "Label (URL)" (or just Label if URL is same)
    def _replace_md_link(match: re.Match) -> str:
        label = match.group(1).strip()
        url = match.group(2).strip()
        if not label:
            return url
        if url in label or label == url:
            return label
        return f"{label} ({url})"

    s = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", _replace_md_link, s)

    # Remove markdown formatting markers
    s = re.sub(r"\*\*(.*?)\*\*", r"\1", s)
    s = re.sub(r"__(.*?)__", r"\1", s)
    s = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", s)
    s = re.sub(r"(?m)^\s*>\s?", "", s)

    # Normalize whitespace
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r" *\n *", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def format_list_items(items: Any) -> str:
    """Convert lists of strings or dicts into clean bullet lines."""
    parsed = safe_parse_cell(items)
    if not parsed:
        return ""
    if isinstance(parsed, str):
        return clean_text(parsed)

    lines: List[str] = []
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict):
                title = clean_text(item.get("title", ""))
                desc = clean_text(item.get("description", ""))
                if title and desc:
                    lines.append(f"- {title}: {desc}")
                elif title or desc:
                    lines.append(f"- {title or desc}")
            else:
                txt = clean_text(item)
                if txt:
                    lines.append(f"- {txt}")
    elif isinstance(parsed, dict):
        for k, v in parsed.items():
            k_clean = clean_text(k)
            v_clean = clean_text(v)
            if k_clean or v_clean:
                lines.append(f"- {k_clean}: {v_clean}")

    return "\n".join(lines)


def format_application_process(app_proc: Any) -> List[Dict[str, str]]:
    """Convert application_process JSON into clean numbered steps per mode."""
    parsed = safe_parse_cell(app_proc)
    if not parsed:
        return []
    if isinstance(parsed, str):
        cleaned = clean_text(parsed)
        return [{"mode": "General", "text": cleaned}] if cleaned else []

    blocks: List[Dict[str, str]] = []
    if isinstance(parsed, list):
        for entry in parsed:
            if isinstance(entry, dict):
                mode = clean_text(entry.get("mode", "General")) or "General"
                steps = entry.get("steps", [])
                if isinstance(steps, str):
                    steps = [steps]
                step_lines = []
                for idx, step in enumerate(steps or [], start=1):
                    st = clean_text(step)
                    if st:
                        step_lines.append(f"{idx}. {st}")
                if step_lines:
                    blocks.append({"mode": mode, "text": "\n".join(step_lines)})
            else:
                txt = clean_text(entry)
                if txt:
                    blocks.append({"mode": "General", "text": txt})
    return blocks


def format_faqs(faqs_raw: Any) -> List[Dict[str, str]]:
    """Extract each FAQ as an independent Q&A pair."""
    parsed = safe_parse_cell(faqs_raw)
    if not isinstance(parsed, list):
        return []

    qa_pairs: List[Dict[str, str]] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        q = clean_text(item.get("question", ""))
        a = clean_text(item.get("answer", ""))
        if q and a:
            qa_pairs.append({"question": q, "answer": a})
    return qa_pairs


def format_references(refs_raw: Any) -> str:
    """Convert sources_and_references JSON into readable lines."""
    parsed = safe_parse_cell(refs_raw)
    if not parsed:
        return ""
    if isinstance(parsed, str):
        return clean_text(parsed)

    lines: List[str] = []
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict):
                title = clean_text(item.get("title", "Reference")) or "Reference"
                url = clean_text(item.get("url", ""))
                if url:
                    lines.append(f"- {title}: {url}")
                elif title:
                    lines.append(f"- {title}")
            else:
                txt = clean_text(item)
                if txt:
                    lines.append(f"- {txt}")
    return "\n".join(lines)


def recursive_split(text: str, max_chars: int = 800, overlap: int = 120) -> List[str]:
    """Split long text on natural boundaries with overlap."""
    text = clean_text(text)
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    chunks: List[str] = []
    start = 0
    text_len = len(text)

    while start < text_len:
        end = min(start + max_chars, text_len)
        if end < text_len:
            split_pos = -1
            for sep in ("\n\n", "\n", ". ", " "):
                pos = text.rfind(sep, start, end)
                if pos > start + (max_chars // 2):
                    split_pos = pos + len(sep)
                    break
            if split_pos != -1:
                end = split_pos

        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)

        if end >= text_len:
            break

        start = max(end - overlap, start + 1)

    return chunks


def clean_row_for_csv(row: Dict[str, Any]) -> Dict[str, str]:
    """Return a clean, human-readable version of a Govt_Scheme row for CSV output."""
    tags_parsed = safe_parse_cell(row.get("tags"))
    if isinstance(tags_parsed, list):
        tags_str = ", ".join(clean_text(t) for t in tags_parsed if clean_text(t))
    else:
        tags_str = clean_text(tags_parsed)

    app_blocks = format_application_process(row.get("application_process"))
    app_str = "\n\n".join(f"[{b['mode']}]\n{b['text']}" for b in app_blocks)

    faq_pairs = format_faqs(row.get("faqs"))
    faq_str = "\n\n".join(f"Q: {qa['question']}\nA: {qa['answer']}" for qa in faq_pairs)

    return {
        "id": clean_text(row.get("id", "")),
        "scheme_name": clean_text(row.get("scheme_name", "")),
        "ministry": clean_text(row.get("ministry", "")),
        "tags": tags_str,
        "details": clean_text(row.get("details", "")),
        "benefits": format_list_items(row.get("benefits")),
        "eligibility": format_list_items(row.get("eligibility")),
        "application_process": app_str,
        "documents_required": format_list_items(row.get("documents_required")),
        "faqs": faq_str,
        "sources_and_references": format_references(row.get("sources_and_references")),
        "source_url": clean_text(row.get("source_url", "")),
    }


def build_meaningful_chunks(row: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Convert one Govt_Scheme row into small, context-injected RAG chunks."""
    scheme_id = clean_text(row.get("id", ""))
    scheme_name = clean_text(row.get("scheme_name", "")) or "Unknown Scheme"
    ministry = clean_text(row.get("ministry", ""))
    source_url = clean_text(row.get("source_url", ""))

    tags_raw = safe_parse_cell(row.get("tags"))
    if isinstance(tags_raw, list):
        tags = [clean_text(t) for t in tags_raw if clean_text(t)]
    elif tags_raw:
        tags = [clean_text(tags_raw)]
    else:
        tags = []

    header_parts = [f"Scheme: {scheme_name}"]
    if ministry:
        header_parts.append(f"Ministry: {ministry}")
    if tags:
        header_parts.append(f"Tags: {', '.join(tags[:6])}")
    base_header = " | ".join(header_parts)

    chunks: List[Dict[str, Any]] = []

    def add_section_chunks(section_name: str, body_text: str, max_chars: int = 800) -> None:
        if not body_text:
            return
        sub_chunks = recursive_split(body_text, max_chars=max_chars, overlap=120)
        for idx, sub in enumerate(sub_chunks, start=1):
            part_label = f" (Part {idx}/{len(sub_chunks)})" if len(sub_chunks) > 1 else ""
            full_text = f"{base_header} | Section: {section_name}{part_label}\n\n{sub}"
            safe_sec = re.sub(r"[^a-z0-9]+", "_", section_name.lower()).strip("_")
            chunks.append({
                "chunk_id": f"{scheme_id or 'row'}_{safe_sec}_{idx}",
                "text": full_text,
                "metadata": {
                    "scheme_id": scheme_id,
                    "scheme_name": scheme_name,
                    "ministry": ministry,
                    "section": section_name,
                    "tags": tags,
                    "source_url": source_url,
                },
            })

    add_section_chunks("Overview", clean_text(row.get("details", "")))
    add_section_chunks("Benefits", format_list_items(row.get("benefits")))
    add_section_chunks("Eligibility", format_list_items(row.get("eligibility")))
    add_section_chunks("Documents Required", format_list_items(row.get("documents_required")))

    for proc in format_application_process(row.get("application_process")):
        add_section_chunks(f"Application Process ({proc['mode']})", proc["text"])

    for idx, qa in enumerate(format_faqs(row.get("faqs")), start=1):
        qa_text = f"Q: {qa['question']}\nA: {qa['answer']}"
        add_section_chunks(f"FAQ {idx}", qa_text, max_chars=900)

    return chunks


def main() -> None:
    if not INPUT_CSV.exists():
        raise FileNotFoundError(f"Input file not found: {INPUT_CSV}")

    seen_urls = set()
    cleaned_rows: List[Dict[str, str]] = []
    all_chunks: List[Dict[str, Any]] = []
    skipped_empty = 0
    skipped_dups = 0

    with open(INPUT_CSV, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or []
        for row in reader:
            name = clean_text(row.get("scheme_name", ""))
            url = clean_text(row.get("source_url", ""))

            if not name:
                skipped_empty += 1
                continue
            if url and url in seen_urls:
                skipped_dups += 1
                continue
            if url:
                seen_urls.add(url)

            cleaned_rows.append(clean_row_for_csv(row))
            all_chunks.extend(build_meaningful_chunks(row))

    with open(CLEANED_CSV, "w", encoding="utf-8-sig", newline="") as f_out:
        writer = csv.DictWriter(f_out, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(cleaned_rows)

    with open(RAG_CHUNKS_JSONL, "w", encoding="utf-8") as f_jsonl:
        for chunk in all_chunks:
            f_jsonl.write(json.dumps(chunk, ensure_ascii=False) + "\n")

    avg_len = round(sum(len(c["text"]) for c in all_chunks) / max(len(all_chunks), 1))
    print(f"Input rows processed: {len(cleaned_rows) + skipped_empty + skipped_dups}")
    print(f"Skipped empty scheme_name: {skipped_empty}")
    print(f"Skipped duplicate source_url: {skipped_dups}")
    print(f"Cleaned CSV rows written: {len(cleaned_rows)} -> {CLEANED_CSV}")
    print(f"RAG chunks generated: {len(all_chunks)} (avg {avg_len} chars/chunk) -> {RAG_CHUNKS_JSONL}")


if __name__ == "__main__":
    main()
