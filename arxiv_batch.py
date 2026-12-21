# coding: utf-8
"""Ingest the real arXiv astro-ph announcement directly from its daily listing.

AstroBrief is a daily announcement consumer, not a historical arXiv database.
The public `/list/astro-ph/new` page is therefore the source of truth for both
batch membership and paper metadata. One page request provides the announced
batch date, section boundaries, arXiv IDs, titles, authors, subjects, and
abstracts. The production path intentionally does not depend on the Atom API.
"""
from __future__ import annotations

import datetime as dt
import os
import re
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup

ARXIV_NEW_LIST = "https://arxiv.org/list/astro-ph/new"


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _user_agent() -> str:
    repository = os.environ.get("GITHUB_REPOSITORY", "").strip()
    contact = os.environ.get("ASTROBRIEF_CONTACT", "").strip()
    if repository:
        return f"AstroBrief/1.0 (+https://github.com/{repository})"
    if contact:
        return f"AstroBrief/1.0 ({contact})"
    return "AstroBrief/1.0"


def _parse_batch_date(soup: BeautifulSoup) -> str:
    for heading in soup.find_all("h3"):
        text = _clean(heading.get_text(" ", strip=True))
        match = re.match(r"Showing new listings for (.+)$", text, flags=re.I)
        if not match:
            continue
        date_text = match.group(1).strip()
        try:
            parsed = dt.datetime.strptime(date_text, "%A, %d %B %Y").date()
        except ValueError as exc:
            raise RuntimeError(
                f"Could not parse arXiv announcement date {date_text!r}"
            ) from exc
        weekday = date_text.split(",", 1)[0].strip()
        if parsed.strftime("%A") != weekday:
            raise RuntimeError(
                f"arXiv announcement weekday/date mismatch: {date_text!r}"
            )
        return parsed.isoformat()
    raise RuntimeError("arXiv new-list page did not expose an announcement date")


def _parse_section_starts(soup: BeautifulSoup) -> dict[str, int]:
    starts: dict[str, int] = {}
    for anchor in soup.find_all("a", href=re.compile(r"^#item\d+$")):
        href = str(anchor.get("href") or "")
        text = _clean(anchor.get_text(" ", strip=True)).lower()
        item = int(href.removeprefix("#item"))
        if text.startswith("new submissions"):
            starts["new"] = item
        elif text.startswith("cross-lists"):
            starts["cross"] = item
        elif text.startswith("replacements"):
            starts["replacement"] = item

    if "new" not in starts:
        raise RuntimeError("arXiv new-list page did not expose the New submissions boundary")
    return starts


def _extract_categories(subjects_text: str) -> list[str]:
    """Extract ordered arXiv category codes from the listing's Subjects text."""
    categories: list[str] = []
    for value in re.findall(r"\(([^()]+)\)", subjects_text):
        code = value.strip()
        if not re.fullmatch(r"[A-Za-z0-9.-]+", code):
            continue
        if "." not in code and "-" not in code:
            continue
        if code not in categories:
            categories.append(code)
    return categories


def _extract_authors(authors_div) -> list[str]:
    linked = [
        _clean(anchor.get_text(" ", strip=True))
        for anchor in authors_div.find_all("a")
        if _clean(anchor.get_text(" ", strip=True))
    ]
    if linked:
        return linked

    text = _clean(authors_div.get_text(" ", strip=True))
    text = re.sub(r"^Authors?:\s*", "", text, flags=re.I)
    return [part.strip() for part in text.split(",") if part.strip()]


def _extract_arxiv_id_from_href(href: str) -> str | None:
    """Extract a modern or legacy arXiv ID from an abstract URL.

    arXiv still exposes legacy identifiers such as ``astro-ph/0601001`` in
    replacement listings. Accept both those slash-containing identifiers and
    modern ``YYMM.NNNNN`` IDs, for relative or canonical absolute URLs.
    """
    raw = (href or "").strip()
    if not raw:
        return None

    parsed = urlsplit(raw)
    if parsed.scheme and parsed.scheme.lower() not in {"http", "https"}:
        return None
    if parsed.netloc and parsed.netloc.lower() not in {"arxiv.org", "www.arxiv.org"}:
        return None

    if not parsed.path.startswith("/abs/"):
        return None
    paper_id = parsed.path.removeprefix("/abs/").strip("/")
    paper_id = re.sub(r"v\d+$", "", paper_id)
    if not paper_id:
        return None

    modern = re.fullmatch(r"\d{4}\.\d{4,5}", paper_id)
    legacy = re.fullmatch(r"[A-Za-z0-9.-]+/\d{7}", paper_id)
    if not (modern or legacy):
        return None
    return paper_id


def _parse_listing_entries(soup: BeautifulSoup) -> list[dict]:
    """Parse every displayed article across New, Cross-list, and Replacement dl blocks."""
    content = soup.find("div", id="content") or soup
    listings = content.find_all("dl")
    if not listings:
        raise RuntimeError("arXiv new-list page did not contain the article listings")

    pairs = []
    for section_index, listing in enumerate(listings, start=1):
        dt_list = listing.find_all("dt", recursive=False)
        dd_list = listing.find_all("dd", recursive=False)
        if len(dt_list) != len(dd_list):
            raise RuntimeError(
                f"arXiv listing section {section_index} dt/dd mismatch: "
                f"{len(dt_list)} ids vs {len(dd_list)} metadata blocks"
            )
        pairs.extend(zip(dt_list, dd_list))

    if not pairs:
        raise RuntimeError("arXiv article listings were empty")

    # `?show=2000` should expose the entire daily page. The page-level total
    # includes New submissions, Cross-lists, and Replacements, so validate only
    # after concatenating all listing sections.
    page_text = _clean(content.get_text(" ", strip=True))
    total_match = re.search(r"Total of\s+(\d+)\s+entries", page_text, flags=re.I)
    if total_match and int(total_match.group(1)) != len(pairs):
        raise RuntimeError(
            f"arXiv listing appears incomplete: page says {total_match.group(1)} entries "
            f"but {len(pairs)} were parsed across {len(listings)} sections"
        )

    entries: list[dict] = []
    for index, (dt_node, dd_node) in enumerate(pairs, start=1):
        abs_anchor = dt_node.find("a", attrs={"title": "Abstract"})
        paper_id = None
        href = ""
        if abs_anchor is not None:
            href = str(abs_anchor.get("href") or "")
            paper_id = _extract_arxiv_id_from_href(href)

        # Be tolerant of harmless anchor-attribute changes while remaining
        # fail-closed on malformed or non-arXiv abstract links.
        if paper_id is None:
            for anchor in dt_node.find_all("a", href=True):
                candidate_href = str(anchor.get("href") or "")
                candidate_id = _extract_arxiv_id_from_href(candidate_href)
                if candidate_id is not None:
                    href = candidate_href
                    paper_id = candidate_id
                    break

        if paper_id is None:
            raise RuntimeError(
                f"Could not parse arXiv ID for listing item {index} "
                f"(abstract href={href!r})"
            )

        title_div = dd_node.select_one("div.list-title")
        authors_div = dd_node.select_one("div.list-authors")
        subjects_div = dd_node.select_one("div.list-subjects")
        abstract_node = dd_node.select_one("p.mathjax") or dd_node.find("p")
        if None in (title_div, authors_div, subjects_div, abstract_node):
            raise RuntimeError(
                f"Incomplete arXiv metadata block for {paper_id}: "
                "title/authors/subjects/abstract are all required"
            )

        title = _clean(title_div.get_text(" ", strip=True))
        title = re.sub(r"^Title:\s*", "", title, flags=re.I)
        authors = _extract_authors(authors_div)
        subjects_text = _clean(subjects_div.get_text(" ", strip=True))
        subjects_text = re.sub(r"^Subjects?:\s*", "", subjects_text, flags=re.I)
        categories = _extract_categories(subjects_text)
        abstract = _clean(abstract_node.get_text(" ", strip=True))

        if not title or not authors or not abstract or not categories:
            raise RuntimeError(
                f"Incomplete parsed metadata for {paper_id}: "
                f"title={bool(title)} authors={bool(authors)} "
                f"categories={bool(categories)} abstract={bool(abstract)}"
            )
        if not any(cat == "astro-ph" or cat.startswith("astro-ph.") for cat in categories):
            raise RuntimeError(
                f"Listing item {paper_id} has no astro-ph category: {categories}"
            )

        entries.append(
            {
                "id": paper_id,
                "title": title,
                "authors": authors,
                "subjects": "; ".join(categories),
                "categories": categories,
                "primary_category": categories[0],
                "abstract": abstract,
                "main_page": f"https://arxiv.org/abs/{paper_id}",
                "pdf": f"https://arxiv.org/pdf/{paper_id}.pdf",
            }
        )
    return entries


def parse_announcement_page(html: str) -> tuple[str, list[dict], dict[str, int]]:
    """Parse one complete `/list/astro-ph/new` page into production candidates."""
    soup = BeautifulSoup(html, "html.parser")
    batch_date = _parse_batch_date(soup)
    starts = _parse_section_starts(soup)
    all_entries = _parse_listing_entries(soup)

    new_start = starts["new"]
    cross_start = starts.get("cross")
    replacement_start = starts.get("replacement")

    if new_start != 0:
        raise RuntimeError(f"Unexpected arXiv New submissions boundary: #item{new_start}")

    if replacement_start is None:
        candidate_total = len(all_entries)
    else:
        candidate_total = replacement_start - 1
    if candidate_total < 1 or candidate_total > len(all_entries):
        raise RuntimeError(
            f"Invalid replacement boundary {replacement_start!r} for {len(all_entries)} entries"
        )

    if cross_start is None:
        new_count = candidate_total
    else:
        new_count = cross_start - 1
        if new_count < 0 or new_count > candidate_total:
            raise RuntimeError(
                f"Invalid cross-list boundary {cross_start!r} for {candidate_total} candidates"
            )
    cross_count = candidate_total - new_count

    candidates = all_entries[:candidate_total]
    ids = [paper["id"] for paper in candidates]
    if len(ids) != len(set(ids)):
        raise RuntimeError("Duplicate arXiv IDs appeared inside the new/cross-list candidate set")

    counts = {"new": new_count, "cross": cross_count, "total": candidate_total}
    return batch_date, candidates, counts


def parse_announcement_manifest(html: str) -> tuple[str, list[str], dict[str, int]]:
    batch_date, papers, counts = parse_announcement_page(html)
    return batch_date, [paper["id"] for paper in papers], counts


def fetch_announcement_page() -> tuple[str, list[dict], dict[str, int]]:
    response = requests.get(
        ARXIV_NEW_LIST,
        params={"show": 2000},
        headers={"User-Agent": _user_agent()},
        timeout=120,
    )
    response.raise_for_status()
    batch_date, papers, counts = parse_announcement_page(response.text)
    print(
        f"[INFO] arXiv announcement batch {batch_date}: "
        f"{counts['new']} new + {counts['cross']} cross-list = "
        f"{counts['total']} candidates (metadata parsed from listing page)"
    )
    return batch_date, papers, counts


def fetch_announcement_manifest() -> tuple[str, list[str], dict[str, int]]:
    batch_date, papers, counts = fetch_announcement_page()
    return batch_date, [paper["id"] for paper in papers], counts


def fetch_daily_papers() -> tuple[str, list[dict]]:
    batch_date, papers, _counts = fetch_announcement_page()
    issue_title = f"Latest astro-ph submissions for {batch_date}"
    print(f"[INFO] Parsed complete listing metadata for all {len(papers)} candidates")
    return issue_title, papers


def parse_recent_manifest(html: str, batch_date: str) -> list[str]:
    """Read one complete announcement day (new + cross-lists) from /recent."""
    target = dt.date.fromisoformat(batch_date)
    soup = BeautifulSoup(html, "html.parser")
    content = soup.find("div", id="content") or soup
    active = False
    total = None
    ids = []
    for node in content.find_all(["h3", "dt"]):
        if node.name == "h3":
            heading = _clean(node.get_text(" ", strip=True))
            match = re.match(r"^(\w{3}, \d{1,2} \w{3} \d{4})\s*\((.*?)\)$", heading)
            if not match:
                continue
            day = dt.datetime.strptime(match.group(1), "%a, %d %b %Y").date()
            if active:
                break
            if day == target:
                counts = re.search(r"showing\s+(\d+)\s+of\s+(\d+)\s+entries", match.group(2))
                if not counts or counts[1] != counts[2] or int(counts[2]) < 1:
                    raise RuntimeError(f"Incomplete recent listing: {heading}")
                total = int(counts[2])
                active = True
        elif active:
            paper_id = next(
                (pid for link in node.find_all("a", href=True)
                 if (pid := _extract_arxiv_id_from_href(str(link["href"])))),
                None,
            )
            if not paper_id:
                raise RuntimeError("Recent listing contains an unrecognized paper ID")
            ids.append(paper_id)
    if total is None or len(ids) != total or len(set(ids)) != total:
        raise RuntimeError(f"Missing or incomplete recent batch {batch_date}: expected {total}, found {len(ids)}")
    return ids


def fetch_historical_papers(batch_date: str, expected_count: int) -> tuple[str, list[dict]]:
    """Recover a recent announcement by exact IDs, never by submission date."""
    import time
    import xml.etree.ElementTree as ET

    if expected_count < 1:
        raise ValueError("A positive expected candidate count is required for backfill")
    headers = {"User-Agent": _user_agent()}
    response = requests.get("https://arxiv.org/list/astro-ph/recent",
                            params={"show": 2000}, headers=headers, timeout=120)
    response.raise_for_status()
    ids = parse_recent_manifest(response.text, batch_date)
    if len(ids) != expected_count:
        raise RuntimeError(f"Backfill count mismatch: expected {expected_count}, got {len(ids)}")
    print(f"[INFO] Recovered announcement manifest {batch_date}: {len(ids)} IDs")
    atom = "{http://www.w3.org/2005/Atom}"
    arxiv = "{http://arxiv.org/schemas/atom}"
    by_id = {}
    for start in range(0, len(ids), 40):
        chunk = ids[start:start + 40]
        if start:
            time.sleep(3.1)
        for attempt in range(3):
            response = requests.get(
                "https://export.arxiv.org/api/query",
                params={"id_list": ",".join(chunk), "max_results": len(chunk)},
                headers=headers, timeout=120,
            )
            if response.status_code not in (429, 500, 502, 503, 504) or attempt == 2:
                response.raise_for_status()
                break
            time.sleep(15 * (attempt + 1))
        root = ET.fromstring(response.content)
        received = {}
        for entry in root.findall(f"{atom}entry"):
            raw = _clean(entry.findtext(f"{atom}id", default=""))
            paper_id = _extract_arxiv_id_from_href(raw)
            if paper_id not in chunk or paper_id in received:
                raise RuntimeError(f"Unexpected or duplicate API ID: {raw}")
            title = _clean(entry.findtext(f"{atom}title", default=""))
            abstract = _clean(entry.findtext(f"{atom}summary", default=""))
            authors = [_clean(node.findtext(f"{atom}name", default=""))
                       for node in entry.findall(f"{atom}author")]
            categories = [node.get("term", "") for node in entry.findall(f"{atom}category")]
            primary_node = entry.find(f"{arxiv}primary_category")
            primary = primary_node.get("term", "") if primary_node is not None else ""
            if not (title and abstract and authors and all(authors) and primary
                    and primary in categories and all(categories)
                    and any(cat == "astro-ph" or cat.startswith("astro-ph.") for cat in categories)):
                raise RuntimeError(f"Incomplete historical metadata for {paper_id}")
            ordered = [primary] + [cat for cat in categories if cat != primary]
            received[paper_id] = {
                "id": paper_id, "title": title, "authors": authors,
                "subjects": "; ".join(ordered), "categories": ordered,
                "primary_category": primary, "abstract": abstract,
                "main_page": f"https://arxiv.org/abs/{paper_id}",
                "pdf": f"https://arxiv.org/pdf/{paper_id}.pdf",
            }
        if set(received) != set(chunk):
            raise RuntimeError(f"Missing historical metadata IDs: {sorted(set(chunk) - set(received))}")
        by_id.update(received)
    print(f"[OK] Recovered complete metadata for {len(by_id)} papers")
    return f"Latest astro-ph submissions for {batch_date}", [by_id[pid] for pid in ids]
