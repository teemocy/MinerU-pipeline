#!/usr/bin/env python3
"""
MinerU Document Preprocessing Pipeline
Splits a PDF into chunks, processes each with MinerU (vlm-http-client backend),
and merges the resulting Markdown and images.
"""

import argparse
import os
import sys
import shutil
import subprocess
import tempfile
from pathlib import Path
import pymupdf

def parse_args():
    parser = argparse.ArgumentParser(description="MinerU Preprocessing Pipeline using vlm-http-client")
    parser.add_argument("input_pdf", help="Path to the input PDF file")
    parser.add_argument("-o", "--output-dir", required=True, help="Path to the output directory")
    parser.add_argument("--server-url", default="http://127.0.0.1:30000", help="URL of the MinerU backend server")
    parser.add_argument("--chunk-size", type=int, default=20, help="Number of pages per chunk")
    parser.add_argument("--mineru-cmd", default="mineru", help="MinerU CLI command (e.g. mineru or magic-pdf)")
    parser.add_argument("--keep-temps", action="store_true", help="Keep temporary workspace after completion")
    return parser.parse_args()

def split_pdf(input_pdf: Path, chunk_size: int, output_dir: Path) -> list[Path]:
    print(f"Splitting {input_pdf.name} into chunks of {chunk_size} pages...")
    try:
        doc = pymupdf.open(input_pdf)
    except Exception as e:
        print(f"Failed to open PDF: {e}")
        sys.exit(1)

    total_pages = len(doc)
    chunks = []
    
    for i in range(0, total_pages, chunk_size):
        start_page = i
        end_page = min(i + chunk_size - 1, total_pages - 1)
        
        chunk_doc = pymupdf.open()
        chunk_doc.insert_pdf(doc, from_page=start_page, to_page=end_page)
        
        chunk_name = f"chunk_{i//chunk_size + 1:04d}.pdf"
        chunk_path = output_dir / chunk_name
        chunk_doc.save(chunk_path)
        chunk_doc.close()
        
        chunks.append(chunk_path)
        print(f"  Created {chunk_name} (Pages {start_page+1}-{end_page+1})")
        
    doc.close()
    return chunks

def process_chunk(chunk_path: Path, output_dir: Path, mineru_cmd: str, server_url: str) -> bool:
    print(f"\nProcessing {chunk_path.name} with MinerU...")
    
    # Run mineru command
    env = os.environ.copy()
    env["MINERU_SERVER_URL"] = server_url
    
    cmd = [
        mineru_cmd,
        "-p", str(chunk_path),
        "-o", str(output_dir),
        "-b", "vlm-http-client"
    ]
    
    print(f"Running: {' '.join(cmd)}")
    try:
        result = subprocess.run(cmd, env=env, check=True, capture_output=True, text=True)
        print("  MinerU processing completed successfully.")
        return True
    except subprocess.CalledProcessError as e:
        print(f"  MinerU processing failed for {chunk_path.name}")
        print(f"  Error Output:\n{e.stderr}")
        return False

def merge_results(temp_out_dir: Path, chunks: list[Path], final_out_dir: Path, pdf_name: str):
    print(f"\nMerging results into {final_out_dir}...")
    final_out_dir.mkdir(parents=True, exist_ok=True)
    images_dir = final_out_dir / "images"
    images_dir.mkdir(exist_ok=True)
    
    merged_md_path = final_out_dir / f"{pdf_name}.md"
    merged_content = []
    
    for i, chunk_path in enumerate(chunks):
        chunk_stem = chunk_path.stem
        
        # Searching for the markdown file generated for this chunk
        md_files = list(temp_out_dir.rglob(f"*.md"))
        
        # Filter for this specific chunk
        chunk_md_files = [f for f in md_files if chunk_stem in f.stem]
        if not chunk_md_files:
            print(f"  Warning: No markdown file found for {chunk_stem}. Skipping.")
            continue
            
        md_file = chunk_md_files[0]
        chunk_images_dir = md_file.parent / "images"
        
        content = md_file.read_text(encoding="utf-8")
        
        # Move images and rename them to avoid collision (prepend chunk index)
        if chunk_images_dir.exists() and chunk_images_dir.is_dir():
            for img in chunk_images_dir.iterdir():
                if img.is_file():
                    # Prefix image name with chunk index to ensure uniqueness
                    new_img_name = f"c{i+1:04d}_{img.name}"
                    new_img_path = images_dir / new_img_name
                    shutil.copy2(img, new_img_path)
                    
                    # Replace image references in markdown
                    content = content.replace(f"images/{img.name}", f"images/{new_img_name}")
                    content = content.replace(f"./images/{img.name}", f"images/{new_img_name}")
                    
        merged_content.append(f"<!-- Source: {chunk_stem} -->\n{content}")
        
    with open(merged_md_path, "w", encoding="utf-8") as f:
        f.write("\n\n".join(merged_content))
        
    print(f"Successfully merged {len(chunks)} chunks into {merged_md_path}")

def main():
    args = parse_args()
    
    input_pdf = Path(args.input_pdf).resolve()
    if not input_pdf.exists():
        print(f"Error: Input PDF {input_pdf} does not exist.")
        sys.exit(1)
        
    final_out_dir = Path(args.output_dir).resolve()
    
    # Create temp workspace
    temp_dir = Path(tempfile.mkdtemp(prefix="mineru_pipeline_"))
    splits_dir = temp_dir / "splits"
    splits_dir.mkdir()
    process_out_dir = temp_dir / "mineru_outputs"
    process_out_dir.mkdir()
    
    try:
        # Step 1: Split
        chunks = split_pdf(input_pdf, args.chunk_size, splits_dir)
        
        if not chunks:
            print("No chunks created. Exiting.")
            sys.exit(1)
            
        # Step 2: Process
        for chunk in chunks:
            success = process_chunk(chunk, process_out_dir, args.mineru_cmd, args.server_url)
            if not success:
                print(f"Processing failed for chunk {chunk.name}. Stopping pipeline.")
                sys.exit(1)
                
        # Step 3: Merge
        merge_results(process_out_dir, chunks, final_out_dir, input_pdf.stem)
        
    finally:
        # Step 4: Cleanup
        if not args.keep_temps:
            print(f"Cleaning up temporary workspace: {temp_dir}")
            shutil.rmtree(temp_dir, ignore_errors=True)
        else:
            print(f"Keeping temporary workspace: {temp_dir}")

if __name__ == "__main__":
    main()
