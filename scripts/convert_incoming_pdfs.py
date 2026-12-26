#!/usr/bin/env python3
"""
Process files dropped into incoming/<book>/:

  - *.pdf / *.PDF  → convert with PyMuPDF + layout cleanup → content/PT/<book>/
  - *.md           → move as-is to content/PT/<book>/

Book folders (matching major works):
  - Parallel-Lives
  - Moralia

Design goals (shared with optimize_formatting.py):
  - drop obvious PDF TOC (leader dots, pure page-number lines)
  - join mid-sentence lines across page breaks
  - balance paragraph length for mobile (~420 chars, split only at sentence ends)
  - never invent mid-sentence headings
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
import unicodedata
from pathlib import Path

import fitz  # PyMuPDF

INCOMING_ROOT = Path("incoming")
CONTENT_ROOT = Path("content") / "PT"

SUBFOLDERS = [
    "Parallel-Lives",
    "Moralia",
]

# Keep CJK pattern for mixed-language PDFs; harmless for pure Latin text
CJK = r"[\u2e80-\u2eff\u2f00-\u2fdf\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]"

HAS_LEADER_DOTS = re.compile(r"[.…·•]{4,}")
JUNK = re.compile(r"^(\d{1,4}|[·•—–\-…]{1,8})$")
PAGE_GLUE = re.compile(r"^\d{1,3}[A-Za-z\u4e00-\u9fff“\"「]")
EXISTING_HEADING = re.compile(r"^#{1,6}\s+")


def safe_name(name: str) -> str:
    name = name or "untitled"
    cleaned = re.sub(r"[^\w\u4e00-\u9fff\-\.]+", "_", name, flags=re.UNICODE)
    return cleaned.strip("_ ")[:120] or "untitled"


def source_stamp(path: Path) -> tuple[int, ...]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def archive_verified(
    source: Path, destination: Path, data: bytes, expected: tuple[int, ...]
) -> bool:
    """Publish complete bytes without replacing any existing destination."""
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"Expected a regular input file: {source}")
    if source_stamp(source) != expected:
        raise OSError(f"Input changed during conversion: {source}")
    if not data.strip():
        raise ValueError(f"Empty output for {source}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    created = False
    staged = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as out:
            staged = Path(out.name)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        if staged.read_bytes() != data:
            raise OSError(f"Staging verification failed for {source}")
        try:
            # Link only if absent, even if another writer won the race.
            os.link(staged, destination)
            created = True
        except FileExistsError:
            pass
        if (destination.is_symlink() or not destination.is_file()
                or destination.read_bytes() != data):
            raise FileExistsError(
                f"Conflict at {destination}. Both files retained. "
                f"Review or rename {source} before retrying."
            )
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)
    if source_stamp(source) != expected:
        raise OSError(f"Input changed during archiving: {source}")
    source.unlink()
    print(f"  {'WROTE' if created else 'IDENTICAL'} {destination}")
    return created


def extract_text(pdf_path: Path) -> str:
    doc = fitz.open(pdf_path)
    parts: list[str] = []
    for page in doc:
        t = page.get_text("text", flags=fitz.TEXT_PRESERVE_WHITESPACE | fitz.TEXT_DEHYPHENATE)
        parts.append(t)
    doc.close()
    return "\n".join(parts)


def fix_spacing(text: str) -> str:
    text = re.sub(rf"({CJK})[ \t]+(?={CJK})", r"\1", text)
    punct = r"[，。！？；：、“”‘’（）【】《》〈〉「」『』、,.!?;:]"
    text = re.sub(rf"({CJK})[ \t]+({punct})", r"\1\2", text)
    text = re.sub(rf"({punct})[ \t]+({CJK})", r"\1\2", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text


def is_toc_line(ln: str) -> bool:
    if not ln:
        return False
    if JUNK.match(ln):
        return True
    if HAS_LEADER_DOTS.search(ln):
        return True
    if PAGE_GLUE.match(ln):
        return True
    return False


def reflow_paragraphs(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n")
    raw_lines = [ln.rstrip() for ln in text.split("\n")]

    filtered: list[str] = []
    for ln in raw_lines:
        if is_toc_line(ln.strip()):
            continue
        filtered.append(ln)

    terminal = re.compile(r"[.。！？；…」』”’]$")
    force_start = re.compile(
        r"^(Chapter\s+[IVXLC\d]+|CHAPTER\s+[IVXLC\d]+|"
        r"Book\s+[IVXLC\d]+|BOOK\s+[IVXLC\d]+|"
        r"Life of |The Life of |"
        r"[0-9]+\.\s|[IVX]+\.\s)"
    )

    paras: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if not buf:
            return
        p = " ".join(buf)
        p = re.sub(r" {2,}", " ", p).strip()
        if p:
            paras.append(p)
        buf.clear()

    for ln in filtered:
        ln = ln.strip()
        if EXISTING_HEADING.match(ln):
            ln = EXISTING_HEADING.sub("", ln).strip()
        if not ln:
            if buf and terminal.search(buf[-1]):
                flush()
            continue
        if is_toc_line(ln):
            continue
        is_force = bool(force_start.match(ln))
        if buf and (is_force or terminal.search(buf[-1])):
            flush()
        if is_force and len(ln) < 80:
            if buf:
                flush()
            paras.append(ln)
            continue
        buf.append(ln)
    flush()

    balanced: list[str] = []
    max_len = 420
    for p in paras:
        if len(p) <= max_len:
            balanced.append(p)
            continue
        parts = re.split(r"(?<=[.。！？；…])", p)
        current = ""
        for part in parts:
            if not part.strip():
                continue
            if current and len(current) + len(part) > max_len:
                balanced.append(current.strip())
                current = part
            else:
                current += part
        if current.strip():
            balanced.append(current.strip())

    final: list[str] = []
    for p in balanced:
        if force_start.match(p) and len(p) < 80:
            if final and final[-1] != "":
                final.append("")
            final.append(f"## {p}")
            final.append("")
            continue
        final.append(p)

    text = "\n\n".join(x for x in final if x is not None)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def clean_layout(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = fix_spacing(text)
    text = reflow_paragraphs(text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def convert_one(pdf_path: Path, out_dir: Path) -> bool:
    expected = source_stamp(pdf_path)
    try:
        raw = extract_text(pdf_path)
        text = clean_layout(raw)
    except Exception as e:
        raise ValueError(f"Conversion failed for {pdf_path.name}: {e}") from e

    if not text or len(text) < 20:
        raise ValueError(f"Insufficient text in {pdf_path.name}")

    base = safe_name(pdf_path.stem)
    out_path = out_dir / f"{base}.md"

    header = (
        f"# {pdf_path.stem}\n\n"
        f"> original PDF: `{pdf_path.name}`  \n"
        f"> folder: `PT/{out_dir.name}`  \n"
        f"> converted with PyMuPDF + layout reflow + mobile balancing\n\n"
    )
    full = header + text

    return archive_verified(pdf_path, out_path, full.encode("utf-8"), expected)


def move_md_one(md_path: Path, out_dir: Path) -> bool:
    """Keep the original line endings and check the exact bytes."""
    expected = source_stamp(md_path)
    data = md_path.read_bytes()
    if not data.decode("utf-8-sig").strip():
        raise ValueError(f"Empty Markdown input: {md_path}")
    return archive_verified(md_path, out_dir / md_path.name, data, expected)


def main() -> int:
    changed = 0
    errors = 0
    total_files = 0

    for sub in SUBFOLDERS:
        src_dir = INCOMING_ROOT / sub
        if not src_dir.is_dir():
            print(f"(no folder) {src_dir}")
            continue

        out_dir = CONTENT_ROOT / sub

        # 1. PDFs → convert
        pdfs = sorted(f for f in src_dir.iterdir() if f.suffix.lower() == ".pdf")
        if pdfs:
            print(f"\n=== {sub} PDFs ({len(pdfs)}) ===")
            for pdf in pdfs:
                total_files += 1
                try:
                    if convert_one(pdf, out_dir):
                        changed += 1
                except (OSError, ValueError) as exc:
                    print(f"  REVIEW: {exc}", file=sys.stderr)
                    errors += 1

        # 2. Markdown → move as-is
        mds = sorted(f for f in src_dir.iterdir() if f.suffix.lower() == ".md")
        if mds:
            print(f"\n=== {sub} Markdown ({len(mds)}) ===")
            for md in mds:
                total_files += 1
                try:
                    if move_md_one(md, out_dir):
                        changed += 1
                except (OSError, ValueError) as exc:
                    print(f"  REVIEW: {exc}", file=sys.stderr)
                    errors += 1

        if not pdfs and not mds:
            print(f"(empty)    {src_dir}")

    print(f"\nDone. scanned={total_files}  written={changed}  review={errors}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
