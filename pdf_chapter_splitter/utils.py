"""Shared utilities: data structures, filename sanitization, logging."""

import logging
import re
import unicodedata
from dataclasses import dataclass


@dataclass
class ChapterBoundary:
    """Represents a detected chapter boundary in a PDF document."""

    title: str
    start_page: int   # 0-based index
    end_page: int     # 0-based index, inclusive
    level: int        # bookmark nesting depth (1 = top-level)
    index: int = 0    # sequential chapter number, assigned by caller


def sanitize_filename(title: str, max_length: int = 80) -> str:
    """Convert a chapter title to a safe filename."""
    # Normalize unicode
    text = unicodedata.normalize("NFKD", title)
    # Replace common separator-like chars
    text = re.sub(r"[/\\:\*\?\"<>\|]", "_", text)
    # Collapse whitespace
    text = re.sub(r"\s+", "_", text)
    # Strip leading/trailing underscores and dots
    text = text.strip("_. ")
    # Truncate
    if len(text) > max_length:
        text = text[:max_length].rstrip("_. ")
    return text or "untitled"


def setup_logging(verbose: bool = False) -> None:
    """Configure logging for the tool."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(levelname)s: %(message)s",
    )


logger = logging.getLogger("pdf_chapter_splitter")
