#!/usr/bin/env python3
"""PDF Chapter Splitter — split PDF documents by chapters into sub-documents.

Usage:
    python pdf_chapter_splitter.py <input.pdf> [options]
"""

import argparse
import os
import sys

import pymupdf

# Ensure the tool's own directory is on sys.path for sibling imports
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from detectors import detect_chapters  # noqa: E402
from splitter import split_by_chapters  # noqa: E402
from utils import setup_logging, logger  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Split a PDF document into per-chapter sub-documents.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
examples:
  # View bookmark structure
  python pdf_chapter_splitter.py doc.pdf --toc

  # Split by top-level chapters (auto-detect)
  python pdf_chapter_splitter.py doc.pdf

  # Split at depth 2 (sections within chapters)
  python pdf_chapter_splitter.py doc.pdf --depth 2

  # Dry run — show what would be produced
  python pdf_chapter_splitter.py doc.pdf --dry-run

  # Custom output directory and naming
  python pdf_chapter_splitter.py doc.pdf -o ./out/ -t "{index:02d} - {title}.pdf"
""",
    )
    p.add_argument("input", help="Path to the input PDF file")
    p.add_argument("-o", "--output-dir", default=None, help="Output directory (default: ./output/<pdf_name>/)")
    p.add_argument("-d", "--depth", type=int, default=1, help="Max bookmark depth to split at (default: 1)")
    p.add_argument(
        "-s", "--strategy",
        choices=["auto", "bookmarks", "text", "font"],
        default="auto",
        help="Chapter detection strategy (default: auto)",
    )
    p.add_argument("-t", "--template", default="ch{index:02d}_{title}.pdf", help="Output filename template")
    p.add_argument("--dry-run", action="store_true", help="Show detected chapters without creating files")
    p.add_argument("--toc", action="store_true", help="Print the PDF table of contents and exit")
    p.add_argument("--include-front-matter", action="store_true", help="Extract pages before first chapter")
    p.add_argument("-v", "--verbose", action="store_true", help="Increase logging verbosity")
    return p


def print_toc(doc: pymupdf.Document) -> None:
    """Print the full bookmark table of contents."""
    toc = doc.get_toc()
    if not toc:
        print("This PDF has no bookmarks / table of contents.")
        return

    print(f"Bookmarks ({len(toc)} entries):\n")
    print(f" {'Level':<6} {'Page':<7} {'Title'}")
    print(f" {'-----':<6} {'-----':<7} {'-----'}")
    for level, title, page in toc:
        indent = "  " * (level - 1)
        print(f" {level:<6} {page:<7} {indent}{title}")


def print_chapters(chapters: list, total_pages: int) -> None:
    """Pretty-print detected chapter boundaries."""
    if not chapters:
        print("No chapters detected.")
        return

    print(f"\nDetected {len(chapters)} chapters:\n")
    header = f" {'#':>3}  {'Title':<50} {'Pages':<14} {'Size'}"
    print(header)
    print(" " + "-" * (len(header) - 1))
    for ch in chapters:
        page_range = f"{ch.start_page + 1} - {ch.end_page + 1}"
        size = f"{ch.end_page - ch.start_page + 1} pages"
        title = ch.title[:48] + ".." if len(ch.title) > 50 else ch.title
        print(f" {ch.index:>3}  {title:<50} {page_range:<14} {size}")

    print(f"\nTotal pages in document: {total_pages}")


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    setup_logging(args.verbose)

    if not os.path.isfile(args.input):
        logger.error("File not found: %s", args.input)
        sys.exit(1)

    try:
        doc = pymupdf.open(args.input)
    except Exception as e:
        logger.error("Failed to open PDF: %s", e)
        sys.exit(1)

    # --toc mode: print bookmark structure and exit
    if args.toc:
        print_toc(doc)
        doc.close()
        return

    # Detect chapters
    chapters = detect_chapters(doc, max_depth=args.depth, strategy=args.strategy)

    # Assign sequential indices
    for i, ch in enumerate(chapters, start=1):
        ch.index = i

    # Print what we found
    strategy_used = args.strategy if args.strategy != "auto" else "auto (bookmarks > text > font)"
    print(f"\nStrategy: {strategy_used}, depth: {args.depth}")
    print_chapters(chapters, doc.page_count)

    if not chapters:
        print("\nNothing to split. Try a different --strategy or --depth.")
        doc.close()
        return

    # Dry-run mode: stop here
    if args.dry_run:
        pdf_name = os.path.splitext(os.path.basename(args.input))[0]
        out_dir = args.output_dir or os.path.join("output", pdf_name)
        print(f"\nOutput directory: {out_dir}")
        print("Files to create:")
        from utils import sanitize_filename
        for ch in chapters:
            safe_title = sanitize_filename(ch.title)
            filename = args.template.format(index=ch.index, title=safe_title, page=ch.start_page + 1)
            print(f"  {filename}")
        doc.close()
        return

    # Actually split
    pdf_name = os.path.splitext(os.path.basename(args.input))[0]
    out_dir = args.output_dir or os.path.join("output", pdf_name)

    print(f"\nSplitting into: {out_dir}\n")
    output_paths = split_by_chapters(
        input_path=args.input,
        chapters=chapters,
        output_dir=out_dir,
        name_template=args.template,
        include_front_matter=args.include_front_matter,
    )
    doc.close()

    print(f"\nDone. Created {len(output_paths)} file(s) in {out_dir}")


if __name__ == "__main__":
    main()
