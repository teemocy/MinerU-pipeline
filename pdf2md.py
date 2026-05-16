#!/usr/bin/env python3
"""End-to-end PDF-to-Markdown conversion pipeline.

Splits large PDFs intelligently by hierarchical bookmark chapters, processes
each chunk with MinerU (vlm-http-client backend), merges results, and
post-processes the final markdown.

Usage:
    python3 pdf2md.py <input.pdf> -o <output_dir> [options]

Examples:
    # Basic usage
    python3 pdf2md.py document.pdf -o output/

    # Custom page threshold
    python3 pdf2md.py document.pdf -o output/ --page-threshold 300

    # Remote MinerU server
    python3 pdf2md.py document.pdf -o output/ --server-url http://gpu-server:30000
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf

# ---------------------------------------------------------------------------
# Module path setup – allow imports from sibling packages
# ---------------------------------------------------------------------------
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_SCRIPT_DIR, "pdf_chapter_splitter"))

from detectors import detect_by_text_patterns  # noqa: E402
from utils import sanitize_filename  # noqa: E402


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
DEFAULT_PAGE_THRESHOLD = 500
DEFAULT_SERVER_URL = "http://127.0.0.1:30000"
DEFAULT_MINERU_CMD = "mineru"
DEFAULT_BACKEND = "vlm-http-client"
MD_SPLIT_THRESHOLD = 1_000_000  # 1 MB


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------
@dataclass
class TocNode:
    """A node in the bookmark hierarchy tree."""

    title: str
    start_page: int  # 0-based
    end_page: int = -1  # 0-based inclusive, computed after tree is built
    level: int = 1
    children: list["TocNode"] = field(default_factory=list)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="End-to-end PDF-to-Markdown conversion pipeline",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
examples:
  python3 pdf2md.py document.pdf -o output/
  python3 pdf2md.py document.pdf -o output/ --page-threshold 300
  python3 pdf2md.py document.pdf -o output/ --server-url http://gpu-server:30000
  python3 pdf2md.py document.pdf -o output/ --keep-temps
""",
    )
    parser.add_argument("input_pdf", help="Path to the input PDF file")
    parser.add_argument("-o", "--output-dir", required=True, help="Output directory")
    parser.add_argument(
        "--page-threshold",
        type=int,
        default=DEFAULT_PAGE_THRESHOLD,
        help=f"Max pages per chunk before splitting (default: {DEFAULT_PAGE_THRESHOLD})",
    )
    parser.add_argument(
        "--server-url",
        default=DEFAULT_SERVER_URL,
        help=f"MinerU backend server URL (default: {DEFAULT_SERVER_URL})",
    )
    parser.add_argument(
        "--mineru-cmd",
        default=DEFAULT_MINERU_CMD,
        help=f"MinerU CLI command (default: {DEFAULT_MINERU_CMD})",
    )
    parser.add_argument(
        "-b",
        "--backend",
        default=DEFAULT_BACKEND,
        help=(
            "MinerU backend: pipeline (local), vlm-http-client (remote server), "
            f"vlm-auto-engine (local GPU) (default: {DEFAULT_BACKEND})"
        ),
    )
    parser.add_argument(
        "--keep-temps",
        action="store_true",
        help="Keep temporary files after completion",
    )
    return parser.parse_args()


# ---------------------------------------------------------------------------
# Step 1: Smart PDF splitting
# ---------------------------------------------------------------------------
def build_toc_tree(doc: pymupdf.Document) -> list[TocNode]:
    """Build a hierarchical tree from the raw PDF TOC (bookmarks).

    De-duplicates consecutive entries pointing to the same page.  Front
    matter (pages before the first bookmark) is merged into the first root
    node by extending its start_page back to 0.

    Returns an empty list if the PDF has no bookmarks.
    """
    raw_toc = doc.get_toc()  # [[level, title, page_1based], ...]
    if not raw_toc:
        return []

    # De-duplicate: collapse consecutive entries with the same page number
    deduped: list[tuple[int, str, int]] = []
    prev_page = -1
    for level, title, page in raw_toc:
        if page != prev_page:
            deduped.append((level, title, page))
            prev_page = page

    # Build tree using a stack of ancestor nodes
    root_nodes: list[TocNode] = []
    stack: list[TocNode] = []

    for level, title, page_1based in deduped:
        node = TocNode(
            title=title,
            start_page=page_1based - 1,  # convert to 0-based
            level=level,
        )
        # Pop until we find the parent (stack top level < current level)
        while stack and stack[-1].level >= level:
            stack.pop()

        if stack:
            stack[-1].children.append(node)
        else:
            root_nodes.append(node)
        stack.append(node)

    # Merge front matter into the first root node
    if root_nodes and root_nodes[0].start_page > 0:
        root_nodes[0].start_page = 0

    return root_nodes


def compute_end_pages(
    nodes: list[TocNode],
    total_pages: int,
    lower_bound: int = 0,
    upper_bound: int | None = None,
) -> None:
    """Assign end_page to each node while preserving page order.

    PDF outlines are not always sorted by page number.  We normalize each
    sibling list into page order before computing boundaries, and we cap child
    ranges to the page span available inside the parent node.
    """
    if upper_bound is None:
        upper_bound = total_pages - 1

    ordered = sorted(nodes, key=lambda node: node.start_page)
    nodes[:] = [
        node
        for node in ordered
        if lower_bound <= node.start_page <= upper_bound
    ]

    for i, node in enumerate(nodes):
        if i + 1 < len(nodes):
            next_start = nodes[i + 1].start_page - 1
        else:
            next_start = upper_bound
        node.end_page = min(next_start, upper_bound)
        compute_end_pages(
            node.children,
            total_pages,
            lower_bound=node.start_page,
            upper_bound=node.end_page,
        )


def fixed_size_split(
    start: int, end: int, threshold: int, title_prefix: str
) -> list[tuple[int, int, str]]:
    """Split a page range into fixed-size chunks of at most *threshold* pages.

    Returns list of (start_page, end_page, title) tuples.  The last chunk
    gets the remaining pages.
    """
    results: list[tuple[int, int, str]] = []
    page = start
    sub_idx = 1
    while page <= end:
        chunk_end = min(page + threshold - 1, end)
        results.append((page, chunk_end, f"{title_prefix} [part {sub_idx}]"))
        page = chunk_end + 1
        sub_idx += 1
    return results


def _collect_chunks_from_tree(
    nodes: list[TocNode], threshold: int
) -> list[tuple[int, int, str]]:
    """Walk the TocNode tree recursively to produce page-range chunks.

    - Node ≤ threshold pages → emit as single chunk
    - Node > threshold + has children → recurse into children
    - Node > threshold + no children → fixed-size split
    - Trailing pages after last child are captured as a separate chunk
    """
    results: list[tuple[int, int, str]] = []

    for node in nodes:
        children = [
            child
            for child in node.children
            if child.end_page >= child.start_page and child.start_page >= node.start_page
        ]
        page_count = node.end_page - node.start_page + 1

        if page_count <= 0:
            # Skip zero-width ranges (shouldn't happen but be safe)
            continue

        if page_count <= threshold:
            results.append((node.start_page, node.end_page, node.title))
        elif children:
            # Oversized but has children – recurse into sub-chapters
            results.extend(_collect_chunks_from_tree(children, threshold))

            # Capture trailing pages after last child
            last_child_end = children[-1].end_page
            if last_child_end < node.end_page:
                trailing_count = node.end_page - last_child_end
                if trailing_count <= threshold:
                    results.append(
                        (last_child_end + 1, node.end_page, f"{node.title} (appendix)")
                    )
                else:
                    results.extend(
                        fixed_size_split(
                            last_child_end + 1,
                            node.end_page,
                            threshold,
                            f"{node.title} (appendix)",
                        )
                    )
        else:
            # Oversized with no children – fixed-size split
            results.extend(
                fixed_size_split(node.start_page, node.end_page, threshold, node.title)
            )

    return results


def _extract_range_to_file(
    doc: pymupdf.Document,
    start: int,
    end: int,
    output_path: Path,
) -> Path:
    """Extract pages [start, end] (0-based inclusive) from *doc* to a new PDF."""
    chunk_doc = pymupdf.open()
    chunk_doc.insert_pdf(doc, from_page=start, to_page=end)
    chunk_doc.save(str(output_path))
    chunk_doc.close()
    return output_path


def smart_split(
    input_pdf: Path,
    threshold: int,
    output_dir: Path,
) -> list[Path]:
    """Split *input_pdf* into chunk PDFs of at most *threshold* pages.

    Strategy:
    1. If PDF ≤ threshold pages → return as-is (single chunk).
    2. Try hierarchical bookmark-based splitting.
    3. Fallback: text pattern detection → fixed-size split.
    4. Final pass: fixed-size split any remaining oversized chunks.

    Returns ordered list of chunk PDF file paths.
    """
    doc = pymupdf.open(str(input_pdf))
    total_pages = doc.page_count

    if total_pages <= threshold:
        # No splitting needed – copy to output dir as single chunk
        chunk_path = output_dir / f"c0001_{input_pdf.stem}.pdf"
        shutil.copy2(input_pdf, chunk_path)
        doc.close()
        print(f"  PDF has {total_pages} pages (≤ {threshold}), no splitting needed.")
        return [chunk_path]

    print(f"  PDF has {total_pages} pages, threshold = {threshold}")

    # --- Attempt 1: bookmark-based hierarchical splitting ---
    ranges: list[tuple[int, int, str]] = []
    tree = build_toc_tree(doc)

    if tree:
        compute_end_pages(tree, total_pages)
        ranges = _collect_chunks_from_tree(tree, threshold)
        level_count = _count_levels(tree)
        print(f"  Bookmark-based split ({level_count} levels, {len(ranges)} chunks)")
    else:
        # --- Attempt 2: text pattern detection ---
        chapters = detect_by_text_patterns(doc)
        if chapters:
            print(f"  Text-pattern split ({len(chapters)} chapters)")
            for ch in chapters:
                pages = ch.end_page - ch.start_page + 1
                if pages <= threshold:
                    ranges.append((ch.start_page, ch.end_page, ch.title))
                else:
                    ranges.extend(
                        fixed_size_split(
                            ch.start_page, ch.end_page, threshold, ch.title
                        )
                    )
            # Merge front matter (pages before first chapter) into first chunk
            if chapters and chapters[0].start_page > 0:
                first_start, first_end, first_title = ranges[0]
                ranges[0] = (0, first_end, first_title)
        else:
            # --- Attempt 3: pure fixed-size split ---
            print("  No bookmarks or text patterns found, fixed-size split")
            ranges = fixed_size_split(0, total_pages - 1, threshold, input_pdf.stem)

    # --- Final pass: fix any remaining oversized chunks ---
    final_ranges: list[tuple[int, int, str]] = []
    for start, end, title in ranges:
        pages = end - start + 1
        if pages > threshold:
            final_ranges.extend(fixed_size_split(start, end, threshold, title))
        else:
            final_ranges.append((start, end, title))

    # --- Extract each range to a chunk PDF ---
    chunk_paths: list[Path] = []
    for idx, (start, end, title) in enumerate(final_ranges):
        pages = end - start + 1
        slug = sanitize_filename(title, max_length=60)
        filename = f"c{idx + 1:04d}_{slug}.pdf"
        chunk_path = output_dir / filename
        _extract_range_to_file(doc, start, end, chunk_path)
        chunk_paths.append(chunk_path)
        print(
            f"    chunk {idx + 1:3d}: pages {start + 1:>5d}-{end + 1:<5d} "
            f"({pages:>4d}p) \"{title[:60]}\""
        )

    doc.close()
    return chunk_paths


def _count_levels(nodes: list[TocNode], current: int = 1) -> int:
    """Return the maximum depth of the TocNode tree."""
    if not nodes:
        return current
    child_max = 0
    for node in nodes:
        if node.children:
            child_max = max(child_max, _count_levels(node.children, current + 1))
    return max(current, child_max) if child_max else current


# ---------------------------------------------------------------------------
# Step 2: MinerU OCR processing
# ---------------------------------------------------------------------------
def process_chunk(
    chunk_path: Path,
    output_dir: Path,
    mineru_cmd: str,
    server_url: str,
    backend: str,
) -> bool:
    """Run MinerU on a single chunk PDF.

    Returns True on success, False on failure.
    """
    cmd = [mineru_cmd, "-p", str(chunk_path), "-o", str(output_dir), "-b", backend]

    # For http-client backends, pass the server URL via -u
    if "http-client" in backend:
        cmd.extend(["-u", server_url])

    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True)
        return True
    except subprocess.CalledProcessError as e:
        print(f"    FAILED: {e.stderr[:500] if e.stderr else 'unknown error'}")
        return False


def process_all_chunks(
    chunks: list[Path],
    process_out_dir: Path,
    mineru_cmd: str,
    server_url: str,
    backend: str,
) -> bool:
    """Process all chunks sequentially.  Returns True if all succeeded."""
    total = len(chunks)
    print(f"\nStep 2: OCR processing ({total} chunks)")
    print(f"  Backend: {backend}")
    if "http-client" in backend:
        print(f"  Server: {server_url}")

    for i, chunk_path in enumerate(chunks, 1):
        label = f"[{i}/{total}]"
        print(f"  {label} Processing {chunk_path.name}...", end="", flush=True)

        success = process_chunk(
            chunk_path, process_out_dir, mineru_cmd, server_url, backend
        )
        if success:
            print(" OK")
        else:
            print(f"\n  Processing failed for chunk {i}. Aborting.")
            return False

    return True


# ---------------------------------------------------------------------------
# Step 3: Merge results
# ---------------------------------------------------------------------------
def merge_results(
    process_out_dir: Path,
    chunks: list[Path],
    final_out_dir: Path,
    pdf_name: str,
) -> Path:
    """Merge all chunk results into a single markdown + images directory.

    Images are consolidated into {final_out_dir}/images/ with chunk-index
    prefixes to avoid naming collisions.  Chunk markdowns are joined with
    source-comment separators.

    Returns the path to the merged markdown file.
    """
    print(f"\nStep 3: Merging results")

    images_dir = final_out_dir / "images"
    images_dir.mkdir(exist_ok=True)

    merged_md_path = final_out_dir / f"{pdf_name}.md"
    merged_parts: list[str] = []
    total_images = 0

    for i, chunk_path in enumerate(chunks):
        chunk_stem = chunk_path.stem

        # Find markdown file for this chunk.
        # MinerU may place output in {chunk_stem}/auto/{original_name}.md
        # or directly as {chunk_stem}.md.  We search broadly and match
        # by checking if the chunk_stem appears in the path (not just stem).
        all_md = list(process_out_dir.rglob("*.md"))
        chunk_md_files = [
            f for f in all_md if chunk_stem in f.stem or chunk_stem in str(f.parent)
        ]

        if not chunk_md_files:
            print(f"  WARNING: No markdown found for {chunk_stem}, skipping.")
            continue

        md_file = chunk_md_files[0]
        content = md_file.read_text(encoding="utf-8")
        chunk_images_dir = md_file.parent / "images"

        # Copy and rename images with chunk prefix
        img_count = 0
        if chunk_images_dir.exists() and chunk_images_dir.is_dir():
            for img in sorted(chunk_images_dir.iterdir()):
                if not img.is_file():
                    continue
                new_name = f"c{i + 1:04d}_{img.name}"
                dest = images_dir / new_name
                if not dest.exists():
                    shutil.copy2(img, dest)
                # Rewrite image references in markdown
                content = content.replace(f"images/{img.name}", f"images/{new_name}")
                content = content.replace(f"./images/{img.name}", f"images/{new_name}")
                img_count += 1

        total_images += img_count
        merged_parts.append(f"<!-- Source: {chunk_stem} -->\n{content}")
        print(f"  [{i + 1}/{len(chunks)}] {chunk_stem}: {img_count} images")

    merged_md_path.write_text("\n\n".join(merged_parts), encoding="utf-8")

    size_kb = merged_md_path.stat().st_size / 1024
    print(f"  Merged markdown: {merged_md_path.name} ({size_kb:.0f} KB)")
    print(f"  Total images: {total_images}")

    return merged_md_path


# ---------------------------------------------------------------------------
# Step 4: Post-processing
# ---------------------------------------------------------------------------
def rewrite_image_paths(md_path: Path) -> None:
    """Rewrite image paths in markdown to absolute file:// URLs.

    Transforms  ![](images/xxx)  →  ![](file:///abs/path/images/xxx)
    In-place file modification.
    """
    content = md_path.read_text(encoding="utf-8")
    abs_images = (md_path.parent / "images").resolve()

    def replace_path(match: re.Match) -> str:
        filename = match.group(1)
        return f"![](file://{abs_images}/{filename})"

    rewritten = re.sub(r"!\[\]\(images/([^)]+)\)", replace_path, content)
    md_path.write_text(rewritten, encoding="utf-8")
    print(f"  Image paths rewritten to file:// URLs")


def split_large_doc(md_path: Path) -> None:
    """Split *md_path* into per-chapter sub-files if it exceeds 1 MB.

    Also saves the complete rewritten markdown in the split directory.
    """
    if md_path.stat().st_size <= MD_SPLIT_THRESHOLD:
        return

    content = md_path.read_text(encoding="utf-8")
    lines = content.split("\n")
    stem = md_path.stem

    # Patterns for detecting chapter headings
    part_chapter_re = re.compile(
        r"^(" r"Part\s+[A-Z]" r"|Chapter\s+[A-Z]?\d+" r")"
    )
    numbered_section_re = re.compile(r"^\d+\.\s+\S")

    # Auto-detect chapter pattern
    chapter_re = numbered_section_re
    for line in lines:
        m = re.match(r"^# (.+)", line)
        if m and part_chapter_re.match(m.group(1).strip()):
            chapter_re = part_chapter_re
            break

    # Find chapter-level headings
    chapter_starts: list[tuple[int, str]] = []
    for i, line in enumerate(lines):
        m = re.match(r"^# (.+)", line)
        if not m:
            continue
        heading = m.group(1).strip()
        if chapter_re.match(heading):
            chapter_starts.append((i, heading))

    if not chapter_starts:
        return

    # Filter out TOC entries (require minimum content size)
    toc_min_content = 20_000
    real_chapters: list[tuple[int, int, str]] = []
    for idx, (start, text) in enumerate(chapter_starts):
        next_start = len(lines)
        for j in range(idx + 1, len(chapter_starts)):
            next_start = chapter_starts[j][0]
            break
        size = len("\n".join(lines[start:next_start]).encode("utf-8"))
        if size >= toc_min_content:
            real_chapters.append((start, next_start, text))

    if not real_chapters:
        return

    # Expand chapter ranges
    expanded: list[tuple[int, int, str]] = []
    for idx, (start, _end, heading) in enumerate(real_chapters):
        end = real_chapters[idx + 1][0] if idx + 1 < len(real_chapters) else len(lines)
        expanded.append((start, end, heading))

    # Merge preamble into first chapter
    if expanded[0][0] > 0:
        s, e, t = expanded[0]
        expanded[0] = (0, e, t)

    if len(expanded) <= 1:
        return

    # Write chapter files + full copy
    out_dir = md_path.parent / md_path.stem
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir()

    max_slug_len = 80

    def _sanitize(text: str) -> str:
        text = re.sub(r"[^\w\-.]", "_", text)
        text = re.sub(r"_+", "_", text)
        text = text.strip("_")
        return text[:max_slug_len]

    for idx, (start, end, heading) in enumerate(expanded):
        chunk = "\n".join(lines[start:end]).strip("\n")
        if not chunk:
            continue
        slug = _sanitize(heading)
        filename = f"{stem}_{idx + 1:03d}_{slug}.md"
        (out_dir / filename).write_text(chunk + "\n", encoding="utf-8")

    # Save complete rewritten markdown alongside chapter files
    full_copy = out_dir / f"{stem}_full.md"
    full_copy.write_text(content, encoding="utf-8")

    print(f"  Large document split -> {out_dir.name}/ ({len(expanded)} chapters + full copy)")


def post_process(md_path: Path) -> None:
    """Run post-processing on the final merged markdown."""
    print(f"\nStep 4: Post-processing")
    rewrite_image_paths(md_path)
    split_large_doc(md_path)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> None:
    args = parse_args()

    input_pdf = Path(args.input_pdf).resolve()
    if not input_pdf.exists() or not input_pdf.is_file():
        print(f"Error: Input PDF not found: {input_pdf}")
        sys.exit(1)

    final_out_dir = Path(args.output_dir).resolve()
    final_out_dir.mkdir(parents=True, exist_ok=True)

    temp_dir = Path(tempfile.mkdtemp(prefix="pdf2md_"))
    splits_dir = temp_dir / "splits"
    splits_dir.mkdir()
    process_out_dir = temp_dir / "mineru_outputs"
    process_out_dir.mkdir()

    try:
        print(f"=== pdf2md: Converting {input_pdf.name} ===")
        print(f"Output: {final_out_dir}\n")

        # Step 1: Smart split
        print("Step 1: Smart splitting")
        chunks = smart_split(input_pdf, args.page_threshold, splits_dir)

        if not chunks:
            print("No chunks created. Exiting.")
            sys.exit(1)

        # Step 2: OCR
        success = process_all_chunks(
            chunks, process_out_dir, args.mineru_cmd, args.server_url, args.backend
        )
        if not success:
            sys.exit(1)

        # Step 3: Merge
        md_path = merge_results(process_out_dir, chunks, final_out_dir, input_pdf.stem)

        # Step 4: Post-process
        post_process(md_path)

        print(f"\nDone. Output: {final_out_dir}")

    finally:
        if not args.keep_temps:
            shutil.rmtree(temp_dir, ignore_errors=True)
        else:
            print(f"Temporary files kept at: {temp_dir}")


if __name__ == "__main__":
    main()
