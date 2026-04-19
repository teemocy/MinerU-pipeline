"""PDF splitting logic: create sub-PDFs per chapter."""

import os

import pymupdf

from utils import ChapterBoundary, sanitize_filename, logger


def split_by_chapters(
    input_path: str,
    chapters: list[ChapterBoundary],
    output_dir: str,
    name_template: str = "ch{index:02d}_{title}.pdf",
    include_front_matter: bool = False,
) -> list[str]:
    """Split a PDF into per-chapter sub-documents.

    Args:
        input_path: Path to the source PDF.
        chapters: Detected chapter boundaries.
        output_dir: Directory for output files.
        name_template: Filename template with {index}, {title}, {page} placeholders.
        include_front_matter: Also extract pages before the first chapter.

    Returns:
        List of output file paths.
    """
    os.makedirs(output_dir, exist_ok=True)
    doc = pymupdf.open(input_path)
    output_paths: list[str] = []

    # Handle front matter (pages before first chapter)
    if include_front_matter and chapters and chapters[0].start_page > 0:
        fm_end = chapters[0].start_page - 1
        fm_path = os.path.join(output_dir, "00_front_matter.pdf")
        _extract_pages(doc, 0, fm_end, fm_path)
        output_paths.append(fm_path)
        logger.info("Front matter: pages 1-%d -> %s", fm_end + 1, fm_path)

    for ch in chapters:
        safe_title = sanitize_filename(ch.title)
        filename = name_template.format(
            index=ch.index,
            title=safe_title,
            page=ch.start_page + 1,
        )
        out_path = os.path.join(output_dir, filename)
        _extract_pages(doc, ch.start_page, ch.end_page, out_path)
        output_paths.append(out_path)
        page_count = ch.end_page - ch.start_page + 1
        logger.info(
            "Ch %d: %s (pages %d-%d, %d pages) -> %s",
            ch.index, ch.title, ch.start_page + 1, ch.end_page + 1, page_count, filename,
        )

    doc.close()
    return output_paths


def _extract_pages(
    doc: pymupdf.Document,
    start: int,
    end: int,
    output_path: str,
) -> None:
    """Extract a page range from *doc* into a new PDF at *output_path*."""
    out_doc = pymupdf.open()
    out_doc.insert_pdf(doc, from_page=start, to_page=end)
    out_doc.save(output_path)
    out_doc.close()
