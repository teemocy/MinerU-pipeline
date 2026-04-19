#!/usr/bin/env python3
"""Consolidate OCR-processed docs from merged/ into root docs/ and images/ directories.

Usage:
    python3 consolidate.py [PROJECT_ROOT]

If PROJECT_ROOT is not given, it defaults to the directory containing this script.

Large documents (>1 MB) are automatically split into sub-files, one per 1st-level
chapter (``#`` heading).  The sub-files are placed in a directory named after the
original document stem.
"""

import re
import shutil
import sys
from pathlib import Path

SPLIT_THRESHOLD = 1_000_000  # bytes (~1 MB)
MAX_SLUG_LEN = 80  # max filename slug length to avoid OS errors
MAX_STEM_LEN = 30  # warn if the original document stem exceeds this
TOC_MIN_CONTENT = 20_000  # bytes – chapter heading must have ≥ this much
                           # content to be considered a real split point
                           # (filters out TOC / glossary entries)

# Patterns that identify a 1st-level chapter heading.
# Auto-detected per document: if the doc has "Part"/"Chapter" headings
# we use those; otherwise we fall back to top-level numbered sections.
PART_CHAPTER_RE = re.compile(
    r"^("
    r"Part\s+[A-Z]"           # Part A, Part B …
    r"|Chapter\s+[A-Z]?\d+"   # Chapter B1, Chapter 1 …
    r")"
)
NUMBERED_SECTION_RE = re.compile(
    r"^\d+\.\s+\S"            # 1. Introduction, 2. Transaction …
)


def _detect_chapter_pattern(content: str) -> re.Pattern:
    """Return the regex that identifies 1st-level headings for this document.

    If the document contains "Part" or "Chapter" headings, use those.
    Otherwise, fall back to top-level numbered sections ("1.", "2.", …).
    """
    for line in content.split("\n"):
        m = re.match(r"^# (.+)", line)
        if not m:
            continue
        heading = m.group(1).strip()
        if PART_CHAPTER_RE.match(heading):
            return PART_CHAPTER_RE
    return NUMBERED_SECTION_RE


def find_docs(merged_dir: Path) -> list[tuple[Path, Path]]:
    """Return list of (markdown_file, images_dir) tuples found in merged_dir."""
    docs = []
    for doc_dir in sorted(merged_dir.iterdir()):
        if not doc_dir.is_dir():
            continue
        md_files = list(doc_dir.glob("*.md"))
        images_dir = doc_dir / "images"
        if md_files and images_dir.is_dir():
            docs.append((md_files[0], images_dir))
    return docs


def copy_images(images_dir: Path, target_images: Path) -> int:
    """Copy all images from images_dir into target_images. Returns count copied."""
    count = 0
    for img in sorted(images_dir.iterdir()):
        if not img.is_file():
            continue
        dest = target_images / img.name
        if dest.exists():
            continue
        shutil.copy2(img, dest)
        count += 1
    return count


def copy_and_rewrite_markdown(
    md_file: Path, target_docs: Path, images_target: Path
) -> None:
    """Copy markdown to target_docs, rewriting image paths to absolute file:// URLs."""
    content = md_file.read_text(encoding="utf-8")
    abs_images = images_target.resolve()

    def replace_path(match: re.Match) -> str:
        filename = match.group(1)
        return f"![](file://{abs_images}/{filename})"

    rewritten = re.sub(r"!\[\]\(images/([^)]+)\)", replace_path, content)

    target_file = target_docs / md_file.name
    target_file.write_text(rewritten, encoding="utf-8")
    return target_file


# ---------------------------------------------------------------------------
# Large-document splitting
# ---------------------------------------------------------------------------

def _sanitize_filename(text: str) -> str:
    """Turn a heading into a safe, readable filename fragment."""
    # Replace anything that is not alphanumeric, underscore, dash or dot
    text = re.sub(r"[^\w\-.]", "_", text)
    # Collapse runs of underscores
    text = re.sub(r"_+", "_", text)
    text = text.strip("_")
    # Truncate to avoid OS filename-length limits
    return text[:MAX_SLUG_LEN]


def split_large_doc(md_file: Path) -> None:
    """Split *md_file* into per-chapter sub-files if it exceeds the threshold.

    Only headings that match ``CHAPTER_HEADING_RE`` are treated as 1st-level
    chapter boundaries.  Headings inside the Table-of-Contents region are
    automatically skipped by requiring that a split point must have at least
    ``TOC_MIN_CONTENT`` bytes of content before the next chapter heading.

    Sub-files are written to a sibling directory named after the document stem.
    The complete rewritten markdown is also saved in the split directory alongside
    the chapter files.  The original single file in docs/ is kept as well.
    """
    if md_file.stat().st_size <= SPLIT_THRESHOLD:
        return

    content = md_file.read_text(encoding="utf-8")
    lines = content.split("\n")
    stem = md_file.stem  # original document name (without .md)

    # Warn if the original document name is too long
    if len(stem) > MAX_STEM_LEN:
        print(f"    WARNING: document name is long ({len(stem)} chars): {stem}")
        print(f"             Consider renaming the source in merged/ to something shorter.")

    # Auto-detect the chapter pattern for this document
    chapter_re = _detect_chapter_pattern(content)

    # ------------------------------------------------------------------
    # 1.  Find every chapter-level heading position.
    # ------------------------------------------------------------------
    chapter_starts: list[tuple[int, str]] = []  # (line_no, heading_text)
    for i, line in enumerate(lines):
        m = re.match(r"^# (.+)", line)
        if not m:
            continue
        heading_text = m.group(1).strip()
        if chapter_re.match(heading_text):
            chapter_starts.append((i, heading_text))

    if not chapter_starts:
        return

    # ------------------------------------------------------------------
    # 2.  Compute content size for each chapter (from this heading to the
    #     NEXT chapter-level heading).  Only keep headings with enough
    #     content to be a real chapter (filters out TOC entries).
    # ------------------------------------------------------------------
    real_chapters: list[tuple[int, int, str]] = []  # (start, end, heading)
    for idx, (start, text) in enumerate(chapter_starts):
        next_chapter_start = len(lines)
        for j in range(idx + 1, len(chapter_starts)):
            next_chapter_start = chapter_starts[j][0]
            break
        content_size = len("\n".join(lines[start:next_chapter_start]).encode("utf-8"))
        if content_size >= TOC_MIN_CONTENT:
            real_chapters.append((start, next_chapter_start, text))

    if not real_chapters:
        return

    # ------------------------------------------------------------------
    # 3.  Expand chapter ranges to span from one real heading to the next.
    # ------------------------------------------------------------------
    expanded: list[tuple[int, int, str]] = []
    for idx, (start, _end, heading) in enumerate(real_chapters):
        end = real_chapters[idx + 1][0] if idx + 1 < len(real_chapters) else len(lines)
        expanded.append((start, end, heading))

    # Merge any preamble (content before first real chapter) into it.
    if expanded[0][0] > 0:
        s, e, t = expanded[0]
        expanded[0] = (0, e, t)

    if len(expanded) <= 1:
        return

    # ------------------------------------------------------------------
    # 4.  Write chapter files.
    # ------------------------------------------------------------------
    out_dir = md_file.parent / md_file.stem
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir()

    for idx, (start, end, heading) in enumerate(expanded):
        chunk = "\n".join(lines[start:end]).strip("\n")
        if not chunk:
            continue

        slug = _sanitize_filename(heading)
        filename = f"{stem}_{idx + 1:03d}_{slug}.md"
        (out_dir / filename).write_text(chunk + "\n", encoding="utf-8")

    # Save the complete rewritten markdown alongside the split chapters
    full_copy = out_dir / f"{stem}_full.md"
    full_copy.write_text(content, encoding="utf-8")

    print(f"    split     -> {out_dir.name}/ ({len(expanded)} chapters + full copy)")


def main() -> None:
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent
    merged_dir = root / "merged"
    target_docs = root / "docs"
    target_images = root / "images"

    if not merged_dir.is_dir():
        print(f"Error: {merged_dir} not found")
        sys.exit(1)

    target_docs.mkdir(exist_ok=True)
    target_images.mkdir(exist_ok=True)

    docs = find_docs(merged_dir)
    if not docs:
        print("No docs found in merged/")
        sys.exit(1)

    print(f"Found {len(docs)} document(s)\n")

    total_images = 0
    output_files: list[Path] = []
    for md_file, images_dir in docs:
        name = md_file.parent.name
        img_count = len(list(images_dir.iterdir()))
        copied = copy_images(images_dir, target_images)
        total_images += copied

        out = copy_and_rewrite_markdown(md_file, target_docs, target_images)
        output_files.append(out)

        print(f"  {name}")
        print(f"    markdown  -> {out.name} ({md_file.stat().st_size / 1024:.0f} KB)")
        print(f"    images    -> {copied}/{img_count} copied")

    # Split large documents
    print("\nSplitting large documents (>1 MB)...")
    for out in output_files:
        split_large_doc(out)

    print(f"\nDone: {len(docs)} docs, {total_images} images consolidated")
    print(f"  docs/   -> {target_docs}")
    print(f"  images/ -> {target_images}")


if __name__ == "__main__":
    main()
