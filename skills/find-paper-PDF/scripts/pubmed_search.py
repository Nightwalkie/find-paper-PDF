#!/usr/bin/env python3
"""
Search PubMed by author name, return metadata+affiliations as NDJSON.
Called by Claude as part of the find-paper-PDF skill workflow.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from difflib import SequenceMatcher
from collections import Counter

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

EUTILS_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
UA = "find-paper-PDF/1.0 (mailto:anonymous)"
TIMEOUT = 30
MAX_RETRIES = 3
RETRY_DELAY = 2.0  # seconds

# NCBI rate limit: 3 requests/sec without API key, 10/sec with.
# We use 3/sec conservatively.
EUTILS_RATE = 0.34  # seconds between requests

# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

_results: list[dict] = []


def emit(obj: dict) -> None:
    """Write one JSON line to stdout, flush immediately."""
    # Force UTF-8 on Windows (avoids GBK encoding errors for Unicode chars)
    json_str = json.dumps(obj, ensure_ascii=False)
    sys.stdout.buffer.write((json_str + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


def emit_result(paper: dict) -> None:
    """Emit a paper result line and store for summary."""
    _results.append(paper)
    emit(paper)


def emit_progress(msg: str) -> None:
    """Write a progress message to stderr."""
    print(f"[pubmed_search] {msg}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

_last_request: float = 0.0


def _rate_limit() -> None:
    """Enforce NCBI rate limit."""
    global _last_request
    now = time.monotonic()
    wait = _last_request + EUTILS_RATE - now
    if wait > 0:
        time.sleep(wait)
    _last_request = time.monotonic()


def _get(url: str, timeout: int = TIMEOUT) -> bytes:
    """GET a URL with retry and rate limiting."""
    last_err: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        _rate_limit()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            last_err = e
            if attempt < MAX_RETRIES:
                emit_progress(f"retry {attempt}/{MAX_RETRIES} for {url[:80]}... ({e})")
                time.sleep(RETRY_DELAY)
    raise last_err  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Author name normalisation
# ---------------------------------------------------------------------------


def normalise_author(name: str) -> list[dict]:
    """Normalise an author name and generate PubMed query variants.

    Because we don't know whether the user typed "Wei Zhang" (Last First, Chinese
    order) or "Jane Doe" (First Last, Western order), we generate BOTH orders
    and let PubMed results decide which one is correct.

    Returns a list of dicts with keys:
      - query_full:    full name for [Author] search, e.g. "Zhang Wei"
      - query_initials: initials form for [Author] search, e.g. "Zhang W"
      - label:         human-readable label for logging
    """
    name = name.strip().strip(",")
    name = re.sub(r"[^\w\s\-]", " ", name)
    name = re.sub(r"\s+", " ", name).strip()

    parts = name.split()

    if len(parts) == 1:
        return [{
            "query_full": parts[0],
            "query_initials": parts[0],
            "label": f"single-name: {parts[0]}",
        }]

    # Generate BOTH order hypotheses: (last, first, middle)
    # Hypothesis A: Last First (Chinese order) — parts[0] is surname
    # Hypothesis B: First Last (Western order) — parts[-1] is surname
    hypotheses = []

    # A: Last First order (e.g. Zhang Wei → Last=Zhang, First=Wei)
    last_a = parts[0]
    first_a = " ".join(parts[1:])
    initials_a = " ".join(p[0] for p in parts[1:])
    hypotheses.append((last_a, first_a, initials_a, "Last-First-order"))

    # B: First Last order (e.g. Wei Zhang → Last=Zhang, First=Wei)
    if len(parts) >= 2 and parts[-1] != parts[0]:
        last_b = parts[-1]
        first_b = " ".join(parts[:-1])
        initials_b = " ".join(p[0] for p in parts[:-1])
        hypotheses.append((last_b, first_b, initials_b, "Western-order"))

    # Deduplicate (if both orders are the same, keep one)
    seen: set[str] = set()
    variants: list[dict] = []
    for last, first, initials, label in hypotheses:
        full = f"{last} {first}"
        init_q = f"{last} {initials}" if initials else last
        key = full.lower()
        if key not in seen:
            seen.add(key)
            variants.append({
                "query_full": full,
                "query_initials": init_q,
                "label": f"{label}: '{full}' / '{init_q}'",
            })
    return variants


# ---------------------------------------------------------------------------
# Institution matching
# ---------------------------------------------------------------------------


def normalise_institution(raw: str) -> list[str]:
    """Extract key terms from an institution string for fuzzy matching.

    Returns a list of normalised key terms (lowercase, common typos fixed).
    """
    # Common typo fixes
    TYPO_FIXES = {
        "nineth": "ninth",
        "opthalmology": "ophthalmology",
        "opthamology": "ophthalmology",
        "ophtalmology": "ophthalmology",
        "opthalmic": "ophthalmic",
        "univeristy": "university",
        "univerisity": "university",
        "unviersity": "university",
        "colleage": "college",
        "collegue": "college",
        "hospitel": "hospital",
        "hospitle": "hospital",
        "hopital": "hospital",
        "shanghai": "shanghai",
        "shanghia": "shanghai",
    }

    # Strip common prefixes
    raw = re.sub(r"(?i)^(the|department of|dept\.? of|dept\.?)\s+", "", raw.strip())
    raw = re.sub(r"(?i),\s*(china|pr china|people's republic of china)$", "", raw)

    terms: list[str] = []
    for term in re.split(r"[,;/\s]+", raw.lower()):
        term = term.strip().strip(".").strip(",")
        if not term or term in ("the", "of", "and", "&", "in", "at", "a", "an", "for", "-", ""):
            continue
        # Fix typos
        term = TYPO_FIXES.get(term, term)
        terms.append(term)
    return terms


def institution_similarity(user_terms: list[str], affiliation: str) -> float:
    """Score how well an affiliation string matches the user's institution terms.

    Returns 0.0 to 1.0. Threshold ~0.5 for a match.
    """
    if not user_terms or not affiliation:
        return 0.0

    affil_lower = affiliation.lower()

    # Score: what fraction of user terms appear in the affiliation?
    matched = 0
    for term in user_terms:
        # Direct substring match
        if term in affil_lower:
            matched += 1
        else:
            # Fuzzy match each word in the affiliation against this term
            affil_words = re.split(r"[,;/\s]+", affil_lower)
            best = max(
                (SequenceMatcher(None, term, w).ratio() for w in affil_words if w),
                default=0.0,
            )
            if best > 0.80:
                matched += 0.5  # partial credit for fuzzy match

    return matched / len(user_terms) if user_terms else 0.0


# ---------------------------------------------------------------------------
# Field outlier detection
# ---------------------------------------------------------------------------

# Map journal names and title keywords to broad fields
OPHTHALMOLOGY_KEYWORDS = [
    "ophthalmol", "eye", "retina", "retinal", "myopia", "myopic",
    "cornea", "corneal", "sclera", "scleral", "choroid", "choroidal",
    "glaucoma", "cataract", "optom", "vision", "visual",
    "ocular", "lacrimal", "orbital", "strabismus", "amblyopia",
    "macula", "macular", "uveitis", "keratitis", "conjunctiv",
    "vitreo", "refractive", "astigmatism", "presbyopia",
    "optic nerve", "intraocular",
]

BIOMED_GENERAL_KEYWORDS = [
    "metabolom", "genom", "proteom", "cell", "molecul", "genetic",
    "epigen", "transcriptom", "bioinformatic", "computational",
    "aging", "ageing", "biomarker", "inflamm", "immun",
    "stem cell", "regenerat", "neuroscien", "develop",
]


def _score_field_match(title: str, journal: str, keywords: list[str]) -> int:
    """Count how many keywords match the title + journal."""
    text = f"{title or ''} {journal or ''}".lower()
    return sum(1 for kw in keywords if kw in text)


def detect_outlier(paper: dict, all_papers: list[dict]) -> tuple[bool, str, str]:
    """Determine if a paper is a field outlier relative to the author's body of work.

    Returns (is_outlier, detected_field, dominant_field).
    """
    title = (paper.get("title") or "").lower()
    journal = (paper.get("journal") or "").lower()

    # Count field hits
    ophth_hits = _score_field_match(title, journal, OPHTHALMOLOGY_KEYWORDS)
    biomed_hits = _score_field_match(title, journal, BIOMED_GENERAL_KEYWORDS)

    # Determine dominant field from all papers
    all_fields: list[str] = []
    for p in all_papers:
        t = (p.get("title") or "").lower()
        j = (p.get("journal") or "").lower()
        o = _score_field_match(t, j, OPHTHALMOLOGY_KEYWORDS)
        b = _score_field_match(t, j, BIOMED_GENERAL_KEYWORDS)
        if o > 0:
            all_fields.append("ophthalmology")
        elif b > 0:
            all_fields.append("biomedical")
        else:
            all_fields.append("other")

    field_counts = Counter(all_fields)
    dominant = field_counts.most_common(1)[0][0] if field_counts else "unknown"

    # Determine this paper's field
    if ophth_hits > 0:
        paper_field = "ophthalmology"
    elif biomed_hits > 0:
        paper_field = "biomedical"
    else:
        paper_field = "other"

    # A paper is an outlier if its field differs from the dominant field
    # AND the dominant field makes up >50% of the author's papers
    total = len(all_fields) if all_fields else 1
    is_outlier = (paper_field != dominant) and (field_counts.get(dominant, 0) / total > 0.5)

    return is_outlier, paper_field, dominant


# ---------------------------------------------------------------------------
# PubMed search
# ---------------------------------------------------------------------------


MAX_RESULTS = 300  # Hard limit — prevent overwhelming output

def search_pubmed(query: str) -> list[str]:
    """Search PubMed and return a list of PMIDs (capped at MAX_RESULTS)."""
    encoded = urllib.parse.quote(query)
    url = (
        f"{EUTILS_BASE}/esearch.fcgi"
        f"?db=pubmed&retmax={MAX_RESULTS}&retmode=json&sort=pub+date"
        f"&term={encoded}"
    )
    data = json.loads(_get(url).decode("utf-8"))
    result = data.get("esearchresult", {})
    idlist = result.get("idlist", [])
    count = int(result.get("count", 0))
    if count > MAX_RESULTS:
        emit_progress(
            f"PubMed query returned {count} results (capped at {MAX_RESULTS}). "
            f"Narrow the search (date range or institution) to avoid missing papers."
        )
    emit_progress(f"PubMed query: {query[:80]}... → {count} results, fetched {len(idlist)}")
    return idlist


def fetch_summaries(pmids: list[str]) -> dict:
    """Fetch ESummary for a list of PMIDs. Returns dict keyed by PMID."""
    if not pmids:
        return {}
    chunks = [pmids[i:i + 50] for i in range(0, len(pmids), 50)]
    all_results: dict = {}
    for chunk in chunks:
        ids = ",".join(chunk)
        url = f"{EUTILS_BASE}/esummary.fcgi?db=pubmed&retmode=json&id={ids}"
        data = json.loads(_get(url).decode("utf-8"))
        results = data.get("result", {})
        for pmid in chunk:
            if pmid in results and pmid != "uids":
                all_results[pmid] = results[pmid]
    return all_results


def fetch_affiliations(pmids: list[str]) -> dict[str, list[str]]:
    """Fetch full XML records and extract affiliations for each PMID.

    Returns {pmid: [affiliation_strings]}.
    """
    if not pmids:
        return {}
    chunks = [pmids[i:i + 20] for i in range(0, len(pmids), 20)]
    result: dict[str, list[str]] = {}
    for chunk in chunks:
        ids = ",".join(chunk)
        url = f"{EUTILS_BASE}/efetch.fcgi?db=pubmed&retmode=xml&id={ids}"
        xml_bytes = _get(url)
        try:
            root = ET.fromstring(xml_bytes)
            for article in root.findall(".//PubmedArticle"):
                pmid_el = article.find(".//PMID")
                pmid = pmid_el.text if pmid_el is not None else ""
                if not pmid:
                    continue
                affs: list[str] = []
                for aff in article.findall(".//Affiliation"):
                    if aff.text:
                        affs.append(aff.text.strip())
                result[pmid] = affs
        except ET.ParseError as e:
            emit_progress(f"XML parse error for chunk {chunk}: {e}")
    return result


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------


def run(
    author: str,
    institution: str,
    date_from: str,
    out_dir: Path,
    date_to: str = "",
) -> dict:
    """Run the full search pipeline. Returns a summary dict."""
    out_dir.mkdir(parents=True, exist_ok=True)

    # --- Normalise inputs ---
    name_variants = normalise_author(author)
    inst_terms = normalise_institution(institution)
    for v in name_variants:
        emit_progress(f"Name variant: {v['label']}")
    emit_progress(f"Institution terms: {inst_terms}")

    # Collect all surname candidates for author-position matching later
    all_surname_parts: set[str] = set()
    for v in name_variants:
        # First word of query_full is the surname in PubMed's "Last First" format
        surname = v["query_full"].split()[0].lower()
        all_surname_parts.add(surname)

    # Use key institution terms as affiliation filters (for initials-based fallback)
    key_terms = [t for t in inst_terms if len(t) > 3 and t not in
                 ("department", "people", "medicine", "school", "center", "science")]

    if date_from and date_to:
        date_filter = f"{date_from}:{date_to}[Date - Publication]"
    elif date_from:
        date_filter = f"{date_from}:3000/12/31[Date - Publication]"
    elif date_to:
        date_filter = f"1900/01/01:{date_to}[Date - Publication]"
    else:
        date_filter = ""
    all_pmids_set: set[str] = set()

    def _build_query(base: str, extra: str = "") -> str:
        """Build a PubMed query, omitting empty filter clauses."""
        parts = [base]
        if extra:
            parts.append(extra)
        if date_filter:
            parts.append(date_filter)
        return " AND ".join(parts)

    # --- Full-name search only (try ALL name orders) ---
    # No initials fallback — only exact full-name matches are accepted.
    for v in name_variants:
        query = _build_query(f'"{v["query_full"]}"[Author]')
        pmids = search_pubmed(query)
        all_pmids_set.update(pmids)
        if pmids:
            emit_progress(f"  → {len(pmids)} PMIDs from {v['label']} (full-name match)")

    if not all_pmids_set:
        emit_progress("No full-name matches found for any name order. Search stopped.")
        emit({"summary": True, "total": 0, "kept": 0, "outliers": 0,
              "error": "No full-name matches. Try a different name order or check spelling."})
        return {"total": 0}

    all_pmids = list(all_pmids_set)

    if not all_pmids:
        emit_progress("No PMIDs found.")
        emit({"summary": True, "total": 0, "kept": 0, "outliers": 0,
              "excluded": {"wrong_field": 0, "wrong_institution": 0, "duplicate": 0}})
        return {"total": 0}

    emit_progress(f"Fetching metadata for {len(all_pmids)} PMIDs...")

    # --- Fetch metadata ---
    summaries = fetch_summaries(all_pmids)
    affiliations = fetch_affiliations(all_pmids)

    # --- Parse papers ---
    papers: list[dict] = []
    for pmid in all_pmids:
        s = summaries.get(pmid)
        if not s:
            continue

        # Extract DOI
        doi = ""
        for aid in s.get("articleids", []):
            if aid.get("idtype") == "doi":
                doi = aid.get("value", "")

        # Authors list
        authors = [a["name"] for a in s.get("authors", [])]

        # Find our author's position (match against all surname candidates)
        author_positions = [
            i + 1 for i, a in enumerate(authors)
            if any(surname in a.lower() for surname in all_surname_parts)
        ]

        # Determine if author is first/last/corresponding
        is_last = len(authors) > 0 and (len(authors) in author_positions)
        is_first = 1 in author_positions

        paper = {
            "pmid": pmid,
            "doi": doi,
            "title": s.get("title", ""),
            "journal": s.get("source", ""),
            "pubdate": s.get("pubdate", ""),
            "authors": authors,
            "author_positions": author_positions,
            "is_first_author": is_first,
            "is_last_author": is_last,
            "affiliations": affiliations.get(pmid, []),
            "outlier": False,
            "outlier_reason": "",
            "excluded": False,
            "exclude_reason": "",
        }
        papers.append(paper)

    # --- Deduplicate by DOI ---
    seen_dois: set[str] = set()
    deduped: list[dict] = []
    duplicate_count = 0
    for paper in papers:
        doi = paper.get("doi", "")
        if doi and doi in seen_dois:
            duplicate_count += 1
            continue
        if doi:
            seen_dois.add(doi)
        deduped.append(paper)

    if duplicate_count:
        emit_progress(f"Removed {duplicate_count} duplicate DOIs")

    # --- Sort by date (newest first) ---
    deduped.sort(key=lambda p: p.get("pubdate", ""), reverse=True)

    # --- Build affiliation summary for Claude ---
    # Count how often each distinct affiliation appears, so Claude can spot
    # the author's primary institutions.
    affil_counter: Counter = Counter()
    for paper in deduped:
        for a in paper.get("affiliations", []):
            # Normalise: lowercase, strip email/correspondence markers
            clean = re.sub(r"\s+", " ", a.lower().replace("*", "").replace("†", "").strip())
            affil_counter[clean] += 1
    common_affiliations = [
        {"affiliation": a, "paper_count": c}
        for a, c in affil_counter.most_common(15)
        if c >= 1
    ]

    # --- Emit all papers (Claude will judge institution match) ---
    for paper in deduped:
        clean = {k: v for k, v in paper.items() if not k.startswith("_")}
        emit_result(clean)

    # --- Summary ---
    summary = {
        "summary": True,
        "total": len(deduped),
        "duplicates_removed": duplicate_count,
        "common_affiliations": common_affiliations,
        "all_dois": [p["doi"] for p in deduped if p.get("doi")],
        "user_institution_query": institution,
    }
    emit(summary)
    return summary


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Search PubMed for papers by author, filter by institution."
    )
    ap.add_argument("--author", required=True, help="Author full name")
    ap.add_argument("--institution", required=True, help="Institution/department")
    ap.add_argument("--date-from", default="", required=False, help="Start date YYYY-MM-DD (optional)")
    ap.add_argument("--date-to", default="", help="End date YYYY-MM-DD (optional)")
    ap.add_argument("--out", default="./output", help="Output directory for temp files")
    args = ap.parse_args()

    # Validate date formats if provided
    date_re = r"^\d{4}-\d{2}-\d{2}$"
    for label, val in [("date-from", args.date_from), ("date-to", args.date_to)]:
        if val and not re.match(date_re, val):
            emit_progress(f"ERROR: {label} must be YYYY-MM-DD format, got '{val}'")
            sys.exit(3)

    out_dir = Path(args.out)
    run(args.author, args.institution, args.date_from, out_dir, date_to=args.date_to)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as e:
        emit_progress(f"FATAL: {e}")
        emit({"summary": True, "total": 0, "kept": 0, "error": str(e)})
        sys.exit(1)
