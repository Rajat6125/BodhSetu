"""
myScheme Government Schemes Web Scraper with Flask API and Supabase Integration
================================================================================
Target Portal: https://www.myscheme.gov.in/search
Database Target: Supabase REST API (https://ipxqutjnwyilfbletkir.supabase.co/rest/v1/Govt_Scheme)

Complete, reusable, single-file application containing:
- Direct Supabase REST API database layer (Govt_Scheme table) with upserts
- Dynamic multi-page pagination & URL discovery across all 520+ pages
- Scheme detail, benefits, eligibility, process, documents, FAQs extraction
- CLI batch scraper: python app.py --scrape-all
- Flask REST API for remote control and query
- Resumability & failure recovery
"""

import os
import re
import sys
import time
import json
import uuid
import hashlib
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional, Tuple
from threading import Thread, Lock, Event
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup
from flask import Flask, request, Response

# Load environment variables (.env / Backend/.env)
try:
    from dotenv import load_dotenv
    load_dotenv()
    if os.path.exists(os.path.join(os.path.dirname(__file__), "Backend", ".env")):
        load_dotenv(os.path.join(os.path.dirname(__file__), "Backend", ".env"))
    if os.path.exists(os.path.join(os.path.dirname(__file__), ".env")):
        load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))
except ImportError:
    pass

# ==============================================================================
# CONFIGURATION & LOGGING
# ==============================================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger("myscheme_supabase_scraper")

def get_clean_env(key: str, default: str = "") -> str:
    val = os.getenv(key, default)
    return str(val).strip().strip("'\"") if val else default

# Supabase Configuration
SUPABASE_URL = get_clean_env("SUPABASE_URL", "https://ipxqutjnwyilfbletkir.supabase.co").rstrip("/")
SUPABASE_KEY = get_clean_env("SUPABASE_KEY", "sb_publishable_F2RHMXsrlRD3OYjfHt-YfQ_0x6Sf9O8")
SUPABASE_SCHEME_TABLE = get_clean_env("SUPABASE_SCHEME_TABLE", "Govt_Scheme")

# Server Configuration
FLASK_HOST = get_clean_env("HOST", "0.0.0.0")
FLASK_PORT = int(get_clean_env("PORT") or get_clean_env("FLASK_PORT") or "5000")
FLASK_DEBUG = get_clean_env("FLASK_DEBUG", "false").lower() in ("true", "1", "yes")

# Scraping Constants
BASE_DOMAIN = "myscheme.gov.in"
BASE_URL = "https://www.myscheme.gov.in"
API_SEARCH_URL = "https://www.myscheme.gov.in/api/apisetu/search/schemes"
API_SCHEMES_URL = "https://www.myscheme.gov.in/api/apisetu/schemes"
REQUEST_TIMEOUT = 20
DEFAULT_DELAY = 0.25
MAX_RETRIES = 3

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.myscheme.gov.in/",
    "Origin": "https://www.myscheme.gov.in"
}

# ==============================================================================
# SUPABASE DATABASE LAYER
# ==============================================================================

class SupabaseManager:
    """Handles communication with the Supabase PostgREST API."""

    def __init__(self, base_url: str, key: str, table_name: str):
        self.base_url = base_url.rstrip("/")
        self.key = key
        self.table_name = table_name
        self.table_url = f"{self.base_url}/rest/v1/{self.table_name}"
        self.session = requests.Session()
        self.session.headers.update({
            "apikey": self.key,
            "Authorization": f"Bearer {self.key}",
            "Content-Type": "application/json"
        })
        self._memory_cache: Dict[str, Dict[str, Any]] = {}
        self._queue: Dict[str, Dict[str, Any]] = {}
        self._jobs: Dict[str, Dict[str, Any]] = {}
        self.table_verified = False
        self.check_table_exists()

    def check_table_exists(self) -> bool:
        """Check if the table is ready and accessible in Supabase."""
        try:
            resp = self.session.get(f"{self.table_url}?limit=1", timeout=5)
            if resp.status_code == 200:
                self.table_verified = True
                return True
            return False
        except Exception:
            return False

    def ping(self) -> bool:
        try:
            resp = self.session.get(f"{self.base_url}/rest/v1/", timeout=5)
            return resp.status_code in (200, 401)
        except Exception:
            return False

    def _format_for_supabase(self, doc: Dict[str, Any]) -> Dict[str, Any]:
        """Format scheme fields to match the exact columns of the Supabase Govt_Scheme table."""
        def to_text(val: Any) -> str:
            if isinstance(val, (list, dict)):
                return json.dumps(val, ensure_ascii=False)
            return str(val) if val is not None else ""

        return {
            "scheme_name": str(doc.get("scheme_name", "")),
            "ministry": str(doc.get("ministry", "")),
            "tags": to_text(doc.get("tags", [])),
            "details": str(doc.get("details", "")),
            "benefits": to_text(doc.get("benefits", [])),
            "eligibility": to_text(doc.get("eligibility", [])),
            "application_process": to_text(doc.get("application_process", [])),
            "documents_required": to_text(doc.get("documents_required", [])),
            "faqs": to_text(doc.get("faqs", [])),
            "sources_and_references": to_text(doc.get("sources_and_references", [])),
            "source_url": str(doc.get("source_url", ""))
        }

    def upsert_scheme(self, doc: Dict[str, Any], refresh: bool = False) -> Tuple[str, Dict[str, Any]]:
        source_url = doc["source_url"]
        self._memory_cache[source_url] = dict(doc)

        payload = self._format_for_supabase(doc)
        action = "inserted"

        try:
            # 1. Check if row with source_url already exists
            check_url = f"{self.table_url}?source_url=eq.{source_url}&select=id"
            check_resp = self.session.get(check_url, timeout=10)

            if check_resp.status_code == 200 and check_resp.json():
                existing_id = check_resp.json()[0]["id"]
                action = "updated"
                patch_url = f"{self.table_url}?id=eq.{existing_id}"
                headers = {"Prefer": "return=representation"}
                resp = self.session.patch(patch_url, headers=headers, json=payload, timeout=10)
                if resp.status_code in (200, 204):
                    return action, payload
            else:
                # 2. Insert new row
                headers = {"Prefer": "return=representation"}
                resp = self.session.post(self.table_url, headers=headers, json=payload, timeout=10)
                if resp.status_code in (200, 201):
                    return action, payload
                else:
                    logger.warning("Supabase insert HTTP %d: %s", resp.status_code, resp.text[:200])

        except Exception as e:
            logger.error("Failed to upsert to Supabase: %s", e)

        return action, doc

    def query_schemes(self, page: int = 1, limit: int = 10, search: str = "",
                      ministry: str = "") -> Tuple[int, List[Dict[str, Any]]]:
        offset = (page - 1) * limit
        try:
            params = [f"limit={limit}", f"offset={offset}", "order=id.desc"]
            if search:
                params.append(f"or=(scheme_name.ilike.*{search}*,details.ilike.*{search}*)")
            if ministry:
                params.append(f"ministry=ilike.*{ministry}*")

            query_str = "&".join(params)
            full_url = f"{self.table_url}?{query_str}"
            resp = self.session.get(full_url, headers={"Prefer": "count=exact"}, timeout=8)

            if resp.status_code == 200:
                items = resp.json()
                cr = resp.headers.get("Content-Range", "")
                total = 0
                if "/" in cr:
                    try:
                        total = int(cr.split("/")[1])
                    except ValueError:
                        total = len(items)
                return total, items
        except Exception as e:
            logger.warning("Supabase query error: %s", e)

        return len(self._memory_cache), list(self._memory_cache.values())[offset:offset + limit]

    def count_schemes(self) -> int:
        try:
            resp = self.session.get(f"{self.table_url}?limit=1", headers={"Prefer": "count=exact"}, timeout=5)
            if resp.status_code == 200:
                cr = resp.headers.get("Content-Range", "")
                if "/" in cr:
                    return int(cr.split("/")[1])
        except Exception:
            pass
        return len(self._memory_cache)


supabase_db = SupabaseManager(SUPABASE_URL, SUPABASE_KEY, SUPABASE_SCHEME_TABLE)

# ==============================================================================
# DATA PARSING & EXTRACTION UTILITIES
# ==============================================================================

def normalize_url(url: str) -> str:
    if not url:
        return ""
    url = url.strip()
    if not url.startswith("http://") and not url.startswith("https://"):
        url = "https://" + url.lstrip("/")
    parsed = urlparse(url)
    return f"https://{parsed.netloc.lower()}{parsed.path.rstrip('/')}"

def extract_slug_from_url(url: str) -> Optional[str]:
    norm = normalize_url(url)
    match = re.search(r'myscheme\.gov\.in/schemes/([a-zA-Z0-9_\-]+)', norm, re.I)
    return match.group(1).lower() if match else None

def is_valid_myscheme_url(url: str) -> bool:
    if not url:
        return False
    norm = normalize_url(url)
    parsed = urlparse(norm)
    if parsed.netloc not in ("www.myscheme.gov.in", "myscheme.gov.in"):
        return False
    return parsed.path.startswith("/schemes/") and bool(extract_slug_from_url(norm))

def parse_slate_ast(nodes: Any) -> str:
    if not nodes:
        return ""
    if isinstance(nodes, str):
        return nodes.strip()
    if isinstance(nodes, dict):
        text = nodes.get("text", "")
        children = nodes.get("children", [])
        child_text = "".join(parse_slate_ast(c) for c in children)
        combined = (text + child_text).strip()
        node_type = nodes.get("type")
        if node_type in ("paragraph", "list_item", "heading_one", "heading_two", "heading_three"):
            return combined + "\n" if combined else ""
        return combined
    if isinstance(nodes, list):
        extracted = [parse_slate_ast(item) for item in nodes]
        return "\n".join(t for t in extracted if t).strip()
    return str(nodes).strip()

def clean_markdown_list(md_text: Optional[str]) -> List[str]:
    if not md_text:
        return []
    lines = md_text.strip().split("\n")
    items = []
    current_item: List[str] = []

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if re.match(r"^(\d+\.|\-|\*|\>)\s+", stripped):
            if current_item:
                items.append(" ".join(current_item).strip())
                current_item = []
            clean_line = re.sub(r"^(\d+\.|\-|\*|\>)\s+", "", stripped)
            current_item.append(clean_line)
        else:
            if current_item:
                current_item.append(stripped)
            else:
                items.append(stripped)

    if current_item:
        items.append(" ".join(current_item).strip())

    return [re.sub(r"<br\s*/?>", " ", it).strip() for it in items if it.strip()]

def parse_benefits(md_text: Optional[str], ast_nodes: Optional[List[Dict[str, Any]]] = None) -> List[Any]:
    if md_text:
        md_text = md_text.strip()
        sections = re.split(r"(?:^|\n)>\s*\*\*([^*]+)\*\*\s*\n*", md_text)
        if len(sections) > 1:
            results = []
            if sections[0].strip():
                clean_pre = re.sub(r"<br\s*/?>", "\n", sections[0].strip()).strip()
                results.append({"title": "General", "description": clean_pre})
            for i in range(1, len(sections), 2):
                title = sections[i].strip()
                desc = sections[i + 1].strip() if i + 1 < len(sections) else ""
                desc = re.sub(r"<br\s*/?>", "\n", desc).strip()
                results.append({"title": title, "description": desc})
            return results

        sections = re.split(r"(?:^|\n)#{1,4}\s+([^\n]+)\n+", md_text)
        if len(sections) > 1:
            results = []
            if sections[0].strip():
                results.append({"title": "General", "description": sections[0].strip()})
            for i in range(1, len(sections), 2):
                title = sections[i].strip()
                desc = sections[i + 1].strip() if i + 1 < len(sections) else ""
                results.append({"title": title, "description": desc.strip()})
            return results

        list_items = clean_markdown_list(md_text)
        if list_items:
            return list_items

    if ast_nodes:
        ast_results = []
        for node in ast_nodes:
            children = node.get("children", []) if isinstance(node, dict) else []
            if node.get("type") in ("ol_list", "ul_list") and children:
                for li in children:
                    li_children = li.get("children", [])
                    bold_title = ""
                    rest_text = ""
                    for child in li_children:
                        if child.get("bold"):
                            bold_title += child.get("text", "")
                        else:
                            rest_text += child.get("text", "")
                    if bold_title.strip() and rest_text.strip():
                        ast_results.append({
                            "title": bold_title.strip().rstrip(":"),
                            "description": rest_text.strip().lstrip(":- ")
                        })
                    else:
                        full_li = parse_slate_ast(li)
                        if full_li:
                            ast_results.append(full_li)
            else:
                txt = parse_slate_ast(node)
                if txt:
                    ast_results.append(txt)
        if ast_results:
            return ast_results

    return []

def parse_application_process(app_list: Any) -> List[Dict[str, Any]]:
    if not app_list or not isinstance(app_list, list):
        return []

    procedures = []
    for entry in app_list:
        if not isinstance(entry, dict):
            continue
        mode = entry.get("mode", "General")
        steps = []
        if entry.get("process_md"):
            steps = clean_markdown_list(entry.get("process_md"))
        elif entry.get("process"):
            for p in entry.get("process", []):
                txt = parse_slate_ast(p)
                if txt:
                    steps.append(txt)
        procedures.append({"mode": mode, "steps": steps})
    return procedures

def extract_scheme_document(raw_scheme: Dict[str, Any],
                            raw_docs: Optional[Dict[str, Any]] = None,
                            raw_faqs: Optional[Dict[str, Any]] = None,
                            slug: Optional[str] = None) -> Dict[str, Any]:
    en = raw_scheme.get("en", {})
    basic = en.get("basicDetails", {})
    content = en.get("schemeContent", {})
    elig = en.get("eligibilityCriteria", {})
    app_proc = en.get("applicationProcess", [])

    slug = slug or raw_scheme.get("slug") or basic.get("schemeShortTitle", "").lower()
    canonical_url = f"{BASE_URL}/schemes/{slug.lower()}"

    scheme_name = (basic.get("schemeName") or "").strip()

    ministry = ""
    min_obj = basic.get("nodalMinistryName")
    if isinstance(min_obj, dict):
        ministry = min_obj.get("label", "")
    elif isinstance(min_obj, str):
        ministry = min_obj

    if not ministry and basic.get("nodalDepartmentName"):
        dep_obj = basic.get("nodalDepartmentName")
        ministry = dep_obj.get("label", "") if isinstance(dep_obj, dict) else str(dep_obj)
    if not ministry and basic.get("implementingAgency"):
        ministry = str(basic.get("implementingAgency"))
    ministry = ministry.strip()

    tags: List[str] = []
    for t in (basic.get("tags") or []):
        clean_t = str(t).strip()
        if clean_t and clean_t not in tags:
            tags.append(clean_t)

    details = (content.get("detailedDescription_md") or "").strip()
    if not details and content.get("detailedDescription"):
        details = parse_slate_ast(content.get("detailedDescription"))
    if not details:
        details = (content.get("briefDescription") or "").strip()

    benefits = parse_benefits(
        content.get("benefits_md"),
        content.get("benefits") if isinstance(content.get("benefits"), list) else None
    )

    eligibility = clean_markdown_list(elig.get("eligibilityDescription_md"))
    if not eligibility and elig.get("eligibilityDescription"):
        for el in elig.get("eligibilityDescription", []):
            txt = parse_slate_ast(el)
            if txt:
                eligibility.append(txt)

    application_process = parse_application_process(app_proc)

    documents_required: List[str] = []
    if raw_docs:
        docs_en = raw_docs.get("data", {}).get("en", {}) if "data" in raw_docs else raw_docs.get("en", {})
        if docs_en.get("documentsRequired_md"):
            documents_required = clean_markdown_list(docs_en.get("documentsRequired_md"))
        elif docs_en.get("documents_required"):
            for d in docs_en.get("documents_required", []):
                txt = parse_slate_ast(d)
                if txt:
                    documents_required.append(txt)

    faqs: List[Dict[str, str]] = []
    if raw_faqs:
        faqs_en = raw_faqs.get("data", {}).get("en", {}).get("faqs", []) if "data" in raw_faqs else raw_faqs.get("faqs", [])
        for item in faqs_en:
            if not isinstance(item, dict):
                continue
            q = (item.get("question") or "").strip()
            a = (item.get("answer_md") or "").strip()
            if not a and item.get("answer"):
                a = parse_slate_ast(item.get("answer"))
            if q or a:
                faqs.append({"question": q, "answer": a})

    sources_and_references: List[Dict[str, str]] = []
    for ref in content.get("references", []):
        if isinstance(ref, dict):
            title = (ref.get("title") or "").strip()
            url = (ref.get("url") or "").strip()
            if title or url:
                sources_and_references.append({"title": title, "url": url})
        elif isinstance(ref, str) and ref.strip():
            sources_and_references.append({"title": "Reference", "url": ref.strip()})

    return {
        "scheme_name": scheme_name,
        "ministry": ministry,
        "tags": tags,
        "details": details,
        "benefits": benefits,
        "eligibility": eligibility,
        "application_process": application_process,
        "documents_required": documents_required,
        "faqs": faqs,
        "sources_and_references": sources_and_references,
        "source_url": canonical_url
    }

# ==============================================================================
# SCRAPER CORE ENGINE
# ==============================================================================

class MySchemeScraper:
    def __init__(self, db: SupabaseManager, session: Optional[requests.Session] = None):
        self.db = db
        self.session = session or requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)

    def fetch_with_retry(self, url: str, params: Optional[Dict[str, Any]] = None) -> Optional[requests.Response]:
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                resp = self.session.get(url, params=params, timeout=REQUEST_TIMEOUT)
                if resp.status_code == 200:
                    return resp
                if resp.status_code in (429, 500, 502, 503, 504):
                    backoff = (2 ** (attempt - 1)) * 1.0
                    time.sleep(backoff)
                    continue
                return resp
            except Exception:
                backoff = (2 ** (attempt - 1)) * 1.0
                time.sleep(backoff)
        return None

    def get_search_page(self, from_offset: int = 0, size: int = 10) -> Optional[Dict[str, Any]]:
        params = {
            "lang": "en",
            "q": "[]",
            "keyword": "",
            "sort": "",
            "from": from_offset,
            "size": size
        }
        resp = self.fetch_with_retry(API_SEARCH_URL, params=params)
        if resp and resp.status_code == 200:
            try:
                return resp.json().get("data", {})
            except Exception:
                pass
        return None

    def scrape_single_scheme(self, url: str) -> Tuple[bool, Optional[Dict[str, Any]], Optional[str]]:
        if not is_valid_myscheme_url(url):
            return False, None, f"Invalid or unsafe URL: {url}."

        slug = extract_slug_from_url(url)
        if not slug:
            return False, None, f"Could not determine scheme slug from URL: {url}"

        detail_url = f"{API_SCHEMES_URL}?slug={slug}&lang=en"
        resp = self.fetch_with_retry(detail_url)
        if not resp or resp.status_code != 200:
            return False, None, f"Failed to retrieve scheme details for {slug}"

        try:
            body = resp.json()
            data = body.get("data", {})
            if isinstance(data, list):
                data = data[0] if data else {}
            if not data:
                return False, None, f"No scheme data returned for slug '{slug}'"

            scheme_id = data.get("_id")

            raw_docs = None
            if scheme_id:
                doc_url = f"{API_SCHEMES_URL}/{scheme_id}/documents?lang=en"
                d_resp = self.fetch_with_retry(doc_url)
                if d_resp and d_resp.status_code == 200:
                    raw_docs = d_resp.json()

            raw_faqs = None
            if scheme_id:
                faq_url = f"{API_SCHEMES_URL}/{scheme_id}/faqs?lang=en"
                f_resp = self.fetch_with_retry(faq_url)
                if f_resp and f_resp.status_code == 200:
                    raw_faqs = f_resp.json()

            doc = extract_scheme_document(data, raw_docs=raw_docs, raw_faqs=raw_faqs, slug=slug)
            return True, doc, None

        except Exception as e:
            return False, None, str(e)

    def scrape_all_schemes(self, start_page: int = 1, end_page: Optional[int] = None,
                           max_schemes: Optional[int] = None, delay: float = DEFAULT_DELAY,
                           stop_event: Optional[Event] = None, progress_callback = None) -> Dict[str, Any]:
        """
        Traverse search pages and scrape/upsert every scheme directly into Supabase.
        """
        first_from = (start_page - 1) * 10
        init_data = self.get_search_page(from_offset=first_from, size=10)
        if not init_data:
            raise RuntimeError("Failed to reach myScheme search endpoint.")

        page_info = init_data.get("hits", {}).get("page", {})
        total_schemes_online = page_info.get("total", 0)
        total_pages_online = page_info.get("totalPages", 520)

        effective_end = total_pages_online
        if end_page is not None and end_page < total_pages_online:
            effective_end = end_page

        logger.info("Starting scrape: %d total schemes on portal across %d pages", total_schemes_online, total_pages_online)
        print(f"\n==================================================================")
        print(f"MYSCEME -> SUPABASE BULK SCRAPER")
        print(f"Target Portal Schemes : {total_schemes_online}")
        print(f"Pages to Process      : {start_page} to {effective_end}")
        print(f"Destination Supabase  : {self.db.table_url}")
        print(f"==================================================================\n")

        processed_schemes = 0
        inserted_count = 0
        updated_count = 0
        failed_count = 0
        seen_slugs = set()

        for page_num in range(start_page, effective_end + 1):
            if stop_event and stop_event.is_set():
                logger.info("Scraping halted via stop event.")
                break

            from_offset = (page_num - 1) * 10
            page_data = self.get_search_page(from_offset=from_offset, size=10) if page_num != start_page else init_data
            if not page_data:
                continue

            items = page_data.get("hits", {}).get("items", [])
            print(f"--- [Page {page_num}/{effective_end}] Discovered {len(items)} schemes ---")

            for item in items:
                if stop_event and stop_event.is_set():
                    break

                fields = item.get("fields", {})
                slug = (fields.get("slug") or "").strip().lower()
                scheme_title = fields.get("schemeName", slug)
                if not slug or slug in seen_slugs:
                    continue

                seen_slugs.add(slug)
                url = f"{BASE_URL}/schemes/{slug}"

                # Scrape detailed information
                success, doc, err = self.scrape_single_scheme(url)
                if success and doc:
                    action, _ = self.db.upsert_scheme(doc)
                    if action == "inserted":
                        inserted_count += 1
                    else:
                        updated_count += 1
                    processed_schemes += 1
                    print(f"  [✓ {action.upper()}] {scheme_title} ({slug})")
                else:
                    failed_count += 1
                    print(f"  [✗ FAILED] {scheme_title}: {err}")

                if progress_callback:
                    progress_callback({
                        "pages_processed": page_num,
                        "schemes_processed": processed_schemes,
                        "inserted": inserted_count,
                        "updated": updated_count,
                        "failed": failed_count
                    })

                if max_schemes and processed_schemes >= max_schemes:
                    break

                time.sleep(delay)

            if max_schemes and processed_schemes >= max_schemes:
                print(f"\nReached max schemes limit ({max_schemes}). Finishing.")
                break

        print(f"\n==================================================================")
        print(f"SCRAPE FINISHED")
        print(f"Total Processed in Supabase : {processed_schemes}")
        print(f"Inserted New                : {inserted_count}")
        print(f"Updated Existing            : {updated_count}")
        print(f"Failed                      : {failed_count}")
        print(f"==================================================================\n")

        return {
            "processed": processed_schemes,
            "inserted": inserted_count,
            "updated": updated_count,
            "failed": failed_count
        }

# ==============================================================================
# BACKGROUND JOB MANAGER
# ==============================================================================

class BackgroundJobManager:
    def __init__(self, db: SupabaseManager):
        self.db = db
        self.lock = Lock()
        self.is_running = False
        self.current_job_id: Optional[str] = None
        self.active_thread: Optional[Thread] = None
        self.stop_event = Event()

    def start_job(self, config: Dict[str, Any]) -> Tuple[bool, str, Optional[str]]:
        with self.lock:
            if self.is_running:
                return False, "", "A scraping job is already running."

            job_id = str(uuid.uuid4())
            self.current_job_id = job_id
            self.is_running = True
            self.stop_event.clear()

            job_doc = {
                "job_id": job_id,
                "status": "running",
                "config": config,
                "schemes_successfully_scraped": 0,
                "records_inserted": 0,
                "records_updated": 0,
                "schemes_failed": 0,
                "started_at": datetime.now(timezone.utc).isoformat()
            }
            self.db._jobs[job_id] = job_doc

            def worker():
                scraper = MySchemeScraper(self.db)
                def on_progress(p):
                    self.db._jobs[job_id].update({
                        "schemes_successfully_scraped": p["schemes_processed"],
                        "records_inserted": p["inserted"],
                        "records_updated": p["updated"],
                        "schemes_failed": p["failed"]
                    })
                try:
                    scraper.scrape_all_schemes(
                        start_page=config.get("start_page", 1),
                        end_page=config.get("end_page"),
                        max_schemes=config.get("max_schemes"),
                        delay=config.get("delay", DEFAULT_DELAY),
                        stop_event=self.stop_event,
                        progress_callback=on_progress
                    )
                    self.db._jobs[job_id]["status"] = "stopped" if self.stop_event.is_set() else "completed"
                except Exception as e:
                    self.db._jobs[job_id]["status"] = "failed"
                    self.db._jobs[job_id]["last_error"] = str(e)
                finally:
                    with self.lock:
                        self.is_running = False
                        self.current_job_id = None

            self.active_thread = Thread(target=worker, daemon=True)
            self.active_thread.start()
            return True, job_id, None

    def stop_current_job(self) -> bool:
        with self.lock:
            if not self.is_running:
                return False
            self.stop_event.set()
            return True

    def get_status(self) -> Dict[str, Any]:
        with self.lock:
            running_id = self.current_job_id

        if running_id and running_id in self.db._jobs:
            return self.db._jobs[running_id]
        if self.db._jobs:
            return list(self.db._jobs.values())[-1]
        return {"status": "idle", "message": "No scraping jobs active."}


job_manager = BackgroundJobManager(supabase_db)

# ==============================================================================
# FLASK REST API
# ==============================================================================

app = Flask(__name__)

def json_response(data: Any, status: int = 200) -> Response:
    def serialize_obj(o):
        if isinstance(o, datetime):
            return o.isoformat()
        raise TypeError(f"Object of type {type(o)} is not JSON serializable")

    return Response(
        response=json.dumps(data, default=serialize_obj, ensure_ascii=False),
        status=status,
        mimetype="application/json"
    )

@app.route("/api/health", methods=["GET"])
def health_check():
    supabase_ok = supabase_db.ping()
    scheme_count = supabase_db.count_schemes()
    return json_response({
        "status": "healthy" if supabase_ok else "offline",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "database": {
            "type": "Supabase REST API",
            "url": SUPABASE_URL,
            "table": SUPABASE_SCHEME_TABLE,
            "connected": supabase_ok,
            "total_schemes_in_db": scheme_count
        },
        "active_job": {
            "running": job_manager.is_running,
            "job_id": job_manager.current_job_id
        }
    }, status=200 if supabase_ok else 503)

@app.route("/api/scraper/start", methods=["POST"])
def start_scraping():
    payload = request.get_json(silent=True) or {}
    start_page = int(payload.get("start_page", 1))
    end_page = int(payload["end_page"]) if "end_page" in payload and payload["end_page"] else None
    max_schemes = int(payload["max_schemes"]) if "max_schemes" in payload and payload["max_schemes"] else None
    delay = float(payload.get("delay", DEFAULT_DELAY))

    config = {
        "start_page": start_page,
        "end_page": end_page,
        "max_schemes": max_schemes,
        "delay": delay
    }
    started, job_id, err = job_manager.start_job(config)
    if not started:
        return json_response({"error": err, "running_job_id": job_manager.current_job_id}, 409)

    return json_response({
        "message": "Scraping job started; saving data directly to Supabase",
        "job_id": job_id,
        "config": config
    }, 202)

@app.route("/api/scraper/status", methods=["GET"])
def scraper_status():
    return json_response(job_manager.get_status(), 200)

@app.route("/api/scraper/stop", methods=["POST"])
def stop_scraper():
    stopped = job_manager.stop_current_job()
    if stopped:
        return json_response({"message": "Stop signal sent to active scraping job."}, 200)
    return json_response({"message": "No active scraping job to stop."}, 400)

@app.route("/api/scraper/scheme", methods=["POST"])
def scrape_single():
    payload = request.get_json(silent=True) or {}
    url = payload.get("url")
    if not url or not is_valid_myscheme_url(url):
        return json_response({"error": "Valid scheme URL required (https://www.myscheme.gov.in/schemes/<slug>)"}, 400)

    scraper = MySchemeScraper(supabase_db)
    success, doc, err = scraper.scrape_single_scheme(url)
    if not success or not doc:
        return json_response({"error": f"Failed to scrape scheme: {err}"}, 502)

    action, saved_doc = supabase_db.upsert_scheme(doc)
    return json_response({
        "status": "success",
        "action": action,
        "scheme": saved_doc
    }, 201 if action == "inserted" else 200)

@app.route("/api/schemes", methods=["GET"])
def list_schemes():
    page = max(1, int(request.args.get("page", 1)))
    limit = min(100, max(1, int(request.args.get("limit", 10))))
    search = request.args.get("search", "").strip()
    ministry = request.args.get("ministry", "").strip()

    total, schemes = supabase_db.query_schemes(page=page, limit=limit, search=search, ministry=ministry)
    total_pages = (total + limit - 1) // limit if total > 0 else 0

    return json_response({
        "page": page,
        "limit": limit,
        "total": total,
        "totalPages": total_pages,
        "schemes": schemes
    }, 200)

@app.route("/api/stats", methods=["GET"])
def get_stats():
    return json_response({
        "database": "Supabase",
        "table": SUPABASE_SCHEME_TABLE,
        "total_schemes_in_db": supabase_db.count_schemes(),
        "active_job": job_manager.is_running
    }, 200)

# ==============================================================================
# CLI EXECUTION MODES
# ==============================================================================

if __name__ == "__main__":
    if "--scrape-all" in sys.argv:
        # Batch scrape mode directly from terminal
        max_limit = None
        if "--max" in sys.argv:
            m_idx = sys.argv.index("--max")
            if m_idx + 1 < len(sys.argv):
                max_limit = int(sys.argv[m_idx + 1])

        start_pg = 1
        if "--page" in sys.argv:
            p_idx = sys.argv.index("--page")
            if p_idx + 1 < len(sys.argv):
                start_pg = int(sys.argv[p_idx + 1])

        scraper = MySchemeScraper(supabase_db)
        scraper.scrape_all_schemes(start_page=start_pg, max_schemes=max_limit)
        sys.exit(0)

    if "--scrape-one" in sys.argv:
        idx = sys.argv.index("--scrape-one")
        if idx + 1 < len(sys.argv):
            target_url = sys.argv[idx + 1]
            scraper = MySchemeScraper(supabase_db)
            ok, res_doc, err_msg = scraper.scrape_single_scheme(target_url)
            if ok and res_doc:
                act, saved = supabase_db.upsert_scheme(res_doc)
                print(f"\n[✓ SUCCESS] Scraped and {act} scheme into Supabase table '{SUPABASE_SCHEME_TABLE}':")
                print(json.dumps(saved, indent=2, default=str))
            else:
                print(f"[✗ ERROR] Scraping failed: {err_msg}")
        sys.exit(0)

    logger.info("Starting myScheme Supabase API on %s:%d ...", FLASK_HOST, FLASK_PORT)
    app.run(host=FLASK_HOST, port=FLASK_PORT, debug=FLASK_DEBUG)
