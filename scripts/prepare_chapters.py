#!/usr/bin/env python3
"""Split one verified full novel into ordered UTF-8 chapter TXT files."""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import Sequence


STRONG_HEADING = re.compile(
    r"^(?:"
    r"第[0-9一二三四五六七八九十百千万零〇两]{1,8}[章节回幕卷](?:\s+.*|[：:].*)?"
    r"|(?:序章|楔子|引子|尾声)(?:\s+.*|[：:].*)?"
    r"|番外(?:[0-9一二三四五六七八九十]*)(?:\s+.*|[：:].*)?"
    r"|chapter\s+\d+(?:\s+.*)?"
    r")$",
    re.IGNORECASE,
)
NUMBER_HEADING = re.compile(r"^(?:\d{1,3}|[一二三四五六七八九十百]{1,5})[.、．]?$", re.IGNORECASE)
GENERATED_FILE = re.compile(r"^\d{3,}-.*\.txt$", re.IGNORECASE)


class ChapterError(RuntimeError):
    pass


def paragraphs_from_text(text: str) -> list[str]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    return [part.strip() for part in re.split(r"\n\s*\n", normalized) if part.strip()]


def safe_file_title(value: str, fallback: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")
    return cleaned[:80].rstrip(" .") or fallback


def display_heading(raw: str, order: int) -> str:
    value = raw.strip()
    if NUMBER_HEADING.fullmatch(value):
        return f"第{order}章"
    return value


def split_at_headings(paragraphs: list[str]) -> list[tuple[str, list[str]]]:
    numeric_count = sum(1 for paragraph in paragraphs if NUMBER_HEADING.fullmatch(paragraph))
    marker_indexes = [
        index
        for index, paragraph in enumerate(paragraphs)
        if STRONG_HEADING.fullmatch(paragraph)
        or (numeric_count >= 2 and NUMBER_HEADING.fullmatch(paragraph))
    ]
    if len(marker_indexes) < 2:
        return []

    chapters: list[tuple[str, list[str]]] = []
    for marker_position, start in enumerate(marker_indexes):
        end = marker_indexes[marker_position + 1] if marker_position + 1 < len(marker_indexes) else len(paragraphs)
        content = paragraphs[start:end]
        if marker_position == 0 and start > 0:
            content = paragraphs[:start] + content
        if content:
            chapters.append((display_heading(paragraphs[start], len(chapters) + 1), content))
    return chapters if len(chapters) >= 2 else []


def split_single_paragraph(text: str) -> list[list[str]]:
    midpoint = len(text) // 2
    boundaries = [match.end() for match in re.finditer(r"[。！？!?]\s*", text)]
    if not boundaries:
        boundary = midpoint
    else:
        boundary = min(boundaries, key=lambda value: abs(value - midpoint))
    if boundary <= 0 or boundary >= len(text):
        raise ChapterError("The full text is too short to split into multiple chapters")
    return [[text[:boundary].strip()], [text[boundary:].strip()]]


def split_by_size(paragraphs: list[str], target_chars: int) -> list[tuple[str, list[str]]]:
    total_chars = sum(len(paragraph) for paragraph in paragraphs)
    desired_count = max(2, math.ceil(total_chars / target_chars))
    balanced_target = max(1, math.ceil(total_chars / desired_count))
    chunks: list[list[str]] = []
    current: list[str] = []
    current_chars = 0

    for paragraph in paragraphs:
        if current and current_chars >= balanced_target and len(chunks) < desired_count - 1:
            chunks.append(current)
            current = []
            current_chars = 0
        current.append(paragraph)
        current_chars += len(paragraph)
    if current:
        chunks.append(current)

    if len(chunks) < 2:
        if len(paragraphs) == 1:
            chunks = split_single_paragraph(paragraphs[0])
        else:
            half = total_chars / 2
            running = 0
            split_index = 1
            best_distance = float("inf")
            for index, paragraph in enumerate(paragraphs[:-1], start=1):
                running += len(paragraph)
                distance = abs(running - half)
                if distance < best_distance:
                    split_index = index
                    best_distance = distance
            chunks = [paragraphs[:split_index], paragraphs[split_index:]]

    return [(f"第{index}章", chunk) for index, chunk in enumerate(chunks, start=1) if chunk]


def prepare_chapters(input_path: Path, output_directory: Path, target_chars: int) -> dict[str, object]:
    try:
        text = input_path.expanduser().resolve().read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ChapterError(f"Cannot read verified UTF-8 text: {input_path}") from exc
    paragraphs = paragraphs_from_text(text)
    if not paragraphs:
        raise ChapterError("The verified full text is empty")

    chapters = split_at_headings(paragraphs)
    strategy = "source-headings"
    if len(chapters) < 2:
        chapters = split_by_size(paragraphs, target_chars)
        strategy = "paragraph-boundaries"
    if len(chapters) < 2:
        raise ChapterError("Publishing requires at least two chapter files")

    directory = output_directory.expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    for existing in directory.iterdir():
        if existing.is_file() and not existing.is_symlink() and GENERATED_FILE.fullmatch(existing.name):
            existing.unlink()

    width = max(3, len(str(len(chapters))))
    manifest_chapters: list[dict[str, object]] = []
    for order, (title, content) in enumerate(chapters, start=1):
        chapter_title = safe_file_title(title, f"第{order}章")
        content_path = directory / f"{order:0{width}d}-{chapter_title}.txt"
        content_path.write_text("\n\n".join(content).strip() + "\n", encoding="utf-8")
        manifest_chapters.append(
            {
                "order": order,
                "title": chapter_title,
                "content_path": str(content_path),
            }
        )

    return {
        "ok": True,
        "strategy": strategy,
        "chapter_count": len(manifest_chapters),
        "output_directory": str(directory),
        "chapters": manifest_chapters,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="verified complete decoded UTF-8 TXT")
    parser.add_argument("output_directory", type=Path, help="novel chapter directory")
    parser.add_argument("--target-chars", type=int, default=6000)
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.target_chars < 1000:
        print("target-chars must be at least 1000", file=sys.stderr)
        return 2
    try:
        result = prepare_chapters(args.input, args.output_directory, args.target_chars)
    except Exception as exc:
        print(f"Chapter preparation failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"Prepared {result['chapter_count']} chapters in {result['output_directory']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
