"""Chapter detection strategies: bookmark, text-pattern, font-size, and hybrid."""

import re
from collections import Counter

import pymupdf

from utils import ChapterBoundary, logger

# ---------- bookmark-based detection ----------

def detect_by_bookmarks(doc: pymupdf.Document, max_depth: int = 1) -> list[ChapterBoundary]:
    """Detect chapters using PDF bookmark/outline entries."""
    toc = doc.get_toc()
    if not toc:
        return []

    # Filter entries by requested depth
    chapters = [
        (level, title, page)
        for level, title, page in toc
        if level <= max_depth
    ]

    if not chapters:
        return []

    # De-duplicate: collapse entries that point to the same start page
    deduped: list[tuple[int, str, int]] = []
    prev_page = -1
    for level, title, page in chapters:
        if page != prev_page:
            deduped.append((level, title, page))
            prev_page = page
    chapters = deduped

    total_pages = doc.page_count
    boundaries: list[ChapterBoundary] = []
    for i, (level, title, page_num) in enumerate(chapters):
        start = page_num - 1  # convert 1-based to 0-based
        if i + 1 < len(chapters):
            end = chapters[i + 1][2] - 2  # page before next chapter
        else:
            end = total_pages - 1

        # Clamp
        start = max(0, start)
        end = min(end, total_pages - 1)

        boundaries.append(ChapterBoundary(
            title=title,
            start_page=start,
            end_page=end,
            level=level,
        ))

    return boundaries


# ---------- text-pattern-based detection ----------

# Patterns ordered from most specific to least specific
_PATTERNS = [
    # ARM AMBA style: "Chapter A1 Introduction"
    re.compile(r"^Chapter\s+([A-Z]\d+)\s+(.+)", re.MULTILINE),
    # Generic: "Chapter 1" possibly followed by title on same line
    re.compile(r"^Chapter\s+(\d+)[.:]?\s*(.*)", re.MULTILINE),
    # Numbered section at line start: "1. Introduction"
    re.compile(r"^(\d+)\.\s+([A-Z][A-Za-z\s&\-]+)", re.MULTILINE),
]


def _validate_heading(page: pymupdf.Page, match_text: str) -> bool:
    """Check if matched text uses a larger or bold font (heuristic)."""
    blocks = page.get_text("dict")["blocks"]
    for block in blocks:
        if block["type"] != 0:  # text block
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                text = span.get("text", "").strip()
                if match_text in text and len(text) > 3:
                    size = span.get("size", 0)
                    flags = span.get("flags", 0)
                    is_bold = bool(flags & 2 ** 4)
                    # Heading if font >= 12pt or bold with font >= 10pt
                    if size >= 12 or (is_bold and size >= 10):
                        return True
    return False


def detect_by_text_patterns(doc: pymupdf.Document) -> list[ChapterBoundary]:
    """Detect chapters by scanning page text for heading patterns."""
    boundaries: list[ChapterBoundary] = []
    seen_pages: set[int] = set()

    for page_idx in range(doc.page_count):
        page = doc[page_idx]
        text = page.get_text()
        if not text:
            continue

        for pattern in _PATTERNS:
            for match in pattern.finditer(text):
                matched_line = match.group(0).strip()
                # Validate via font size to reduce false positives
                if _validate_heading(page, match.group(1)):
                    title = matched_line
                    if page_idx not in seen_pages:
                        boundaries.append(ChapterBoundary(
                            title=title,
                            start_page=page_idx,
                            end_page=0,  # filled in below
                            level=1,
                        ))
                        seen_pages.add(page_idx)
                    break  # one match per page is enough

    # Fill end_page values
    for i in range(len(boundaries)):
        if i + 1 < len(boundaries):
            boundaries[i].end_page = boundaries[i + 1].start_page - 1
        else:
            boundaries[i].end_page = doc.page_count - 1

    return boundaries


# ---------- font-size heuristic detection ----------

def _body_font_size(doc: pymupdf.Document, sample_pages: int = 20) -> float:
    """Estimate the body text font size by sampling pages."""
    sizes: list[float] = []
    step = max(1, doc.page_count // sample_pages)
    for idx in range(0, doc.page_count, step):
        blocks = doc[idx].get_text("dict")["blocks"]
        for block in blocks:
            if block["type"] != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    sizes.append(span.get("size", 0))
    if not sizes:
        return 10.0
    return float(Counter(sizes).most_common(1)[0][0])


def detect_by_font_size(doc: pymupdf.Document) -> list[ChapterBoundary]:
    """Last-resort detection using font size anomalies."""
    body_size = _body_font_size(doc)
    threshold = body_size * 1.4
    boundaries: list[ChapterBoundary] = []
    seen_pages: set[int] = set()

    for page_idx in range(doc.page_count):
        blocks = doc[page_idx].get_text("dict")["blocks"]
        for block in blocks:
            if block["type"] != 0:
                continue
            for line in block.get("lines", []):
                for span in line.get("spans", []):
                    text = span.get("text", "").strip()
                    size = span.get("size", 0)
                    if size >= threshold and len(text) > 3 and page_idx not in seen_pages:
                        boundaries.append(ChapterBoundary(
                            title=text,
                            start_page=page_idx,
                            end_page=0,
                            level=1,
                        ))
                        seen_pages.add(page_idx)

    for i in range(len(boundaries)):
        if i + 1 < len(boundaries):
            boundaries[i].end_page = boundaries[i + 1].start_page - 1
        else:
            boundaries[i].end_page = doc.page_count - 1

    return boundaries


# ---------- hybrid orchestrator ----------

def detect_chapters(
    doc: pymupdf.Document,
    max_depth: int = 1,
    strategy: str = "auto",
) -> list[ChapterBoundary]:
    """Detect chapter boundaries using the chosen strategy.

    Args:
        doc: Open PyMuPDF document.
        max_depth: Maximum bookmark depth to consider (1 = top-level).
        strategy: One of "auto", "bookmarks", "text", "font".

    Returns:
        List of ChapterBoundary objects.
    """
    if strategy in ("auto", "bookmarks"):
        results = detect_by_bookmarks(doc, max_depth)
        if results:
            logger.info("Detected %d sections via bookmarks (depth=%d)", len(results), max_depth)
            return results
        logger.info("No usable bookmarks found")

    if strategy in ("auto", "text"):
        results = detect_by_text_patterns(doc)
        if results:
            logger.info("Detected %d chapters via text patterns", len(results))
            return results
        if strategy == "text":
            return []

    if strategy in ("auto", "font"):
        results = detect_by_font_size(doc)
        if results:
            logger.info("Detected %d chapters via font-size heuristic", len(results))
            return results

    return []
