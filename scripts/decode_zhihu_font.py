#!/usr/bin/env python3
"""Restore Zhihu Yanxuan text encoded with a per-article web font."""

import argparse
import hashlib
import json
import struct
import sys
import unicodedata
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


WINDOWS_REFERENCE_FONT = Path(r"C:\Windows\Fonts\NotoSansSC-VF.ttf")
REFERENCE_FONT_NAMES = (
    "NotoSansSC-Regular.otf",
    "NotoSansSC-Regular.ttf",
    "NotoSansCJKsc-Regular.otf",
    "SourceHanSansSC-Regular.otf",
    "SourceHanSansSC-Regular.ttf",
)
MAX_GLYPH_DISTANCE = 84
MIN_GLYPH_MARGIN = 6
KNOWN_GLYPH_FINGERPRINTS = {
    "b65a642d77a246d0f37992c03ec5b43d3ab31cb652e85c9f8442d343b2f8fa4c": "上",
    "7957ae363d78a589cd592a2b2acdf56b012c2573dd7af8ab0dbbdedf943b3538": "由",
}


def u16(data, offset):
    return struct.unpack_from(">H", data, offset)[0]


def u32(data, offset):
    return struct.unpack_from(">I", data, offset)[0]


def cmap_codepoints(font_path):
    data = Path(font_path).read_bytes()
    num_tables = u16(data, 4)
    cmap_offset = None
    for index in range(num_tables):
        entry = 12 + index * 16
        if data[entry : entry + 4] == b"cmap":
            cmap_offset = u32(data, entry + 8)
            break
    if cmap_offset is None:
        raise ValueError("字体没有 cmap 表")

    subtable = None
    count = u16(data, cmap_offset + 2)
    for index in range(count):
        entry = cmap_offset + 4 + index * 8
        platform = u16(data, entry)
        encoding = u16(data, entry + 2)
        offset = cmap_offset + u32(data, entry + 4)
        if u16(data, offset) == 4 and (platform, encoding) in ((3, 1), (0, 3), (0, 4)):
            subtable = offset
            if platform == 3:
                break
    if subtable is None:
        raise ValueError("字体没有可用的 Unicode cmap format 4 子表")

    seg_count = u16(data, subtable + 6) // 2
    end_codes = subtable + 14
    start_codes = end_codes + seg_count * 2 + 2
    id_deltas = start_codes + seg_count * 2
    id_range_offsets = id_deltas + seg_count * 2
    result = set()
    for segment in range(seg_count):
        start = u16(data, start_codes + segment * 2)
        end = u16(data, end_codes + segment * 2)
        delta = u16(data, id_deltas + segment * 2)
        range_offset = u16(data, id_range_offsets + segment * 2)
        if start == 0xFFFF:
            continue
        for codepoint in range(start, end + 1):
            if range_offset == 0:
                glyph = (codepoint + delta) & 0xFFFF
            else:
                location = id_range_offsets + segment * 2 + range_offset + 2 * (codepoint - start)
                glyph = u16(data, location)
                if glyph:
                    glyph = (glyph + delta) & 0xFFFF
            if glyph:
                result.add(codepoint)
    return result


def find_reference_font(explicit):
    if explicit:
        path = Path(explicit)
        if path.is_file():
            return path
        raise FileNotFoundError(f"指定的参考字体不存在: {path}")
    if WINDOWS_REFERENCE_FONT.is_file():
        return WINDOWS_REFERENCE_FONT
    search_roots = [
        Path(r"C:\Windows\Fonts"),
        Path("/usr/share/fonts"),
        Path("/usr/local/share/fonts"),
        Path.home() / ".fonts",
        Path.home() / "Library/Fonts",
        Path("/Library/Fonts"),
    ]
    for root in search_roots:
        if not root.exists():
            continue
        for name in REFERENCE_FONT_NAMES:
            matches = list(root.rglob(name))
            if matches:
                return matches[0]
    raise FileNotFoundError(
        "未找到兼容参考字体。请安装 Noto Sans SC/Source Han Sans SC，"
        "或用 --reference-font 指定；不能用微软雅黑替代。"
    )


def load_font(path):
    font = ImageFont.truetype(str(path), 64)
    try:
        axes = font.get_variation_axes()
        values = []
        for axis in axes:
            name = axis.get("name", b"")
            if isinstance(name, bytes):
                name = name.decode("ascii", "ignore")
            values.append(400 if "weight" in name.lower() else axis["default"])
        font.set_variation_by_axes(values)
    except (AttributeError, OSError, KeyError):
        pass
    return font


def glyph_feature(font, char):
    bbox = font.getbbox(char)
    if not bbox or bbox[2] <= bbox[0] or bbox[3] <= bbox[1]:
        return None
    canvas = Image.new("L", (80, 80), 0)
    ImageDraw.Draw(canvas).text((6 - bbox[0], 6 - bbox[1]), char, font=font, fill=255)
    content = canvas.getbbox()
    if not content:
        return None
    glyph = canvas.crop(content).resize((24, 24), Image.Resampling.LANCZOS)
    if hasattr(glyph, "get_flattened_data"):
        pixels = list(glyph.get_flattened_data())
    else:
        pixels = list(glyph.getdata())
    threshold = sum(pixels) / len(pixels)
    bits = 0
    for index, value in enumerate(pixels):
        if value > threshold:
            bits |= 1 << index
    return bits


def glyph_fingerprint(feature):
    return hashlib.sha256(feature.to_bytes(72, "little")).hexdigest()


def candidate_characters():
    ranges = ((0x3000, 0x303F), (0x4E00, 0x9FA5), (0xFF00, 0xFFEF))
    chars = [chr(codepoint) for start, end in ranges for codepoint in range(start, end + 1)]
    chars.extend("‘’“”—…·")
    return list(dict.fromkeys(chars))


def build_mapping(raw_text, encoded_font, reference_font):
    encoded_codepoints = cmap_codepoints(encoded_font)
    targets = sorted({char for char in raw_text if ord(char) in encoded_codepoints})
    custom = load_font(encoded_font)
    reference = load_font(reference_font)
    reference_features = []
    seen_features = set()
    for candidate in candidate_characters():
        feature = glyph_feature(reference, candidate)
        if feature is not None and feature not in seen_features:
            reference_features.append((candidate, feature))
            seen_features.add(feature)

    mapping = {}
    confidence = {}
    ambiguous = []
    for target in targets:
        feature = glyph_feature(custom, target)
        if feature is None:
            ambiguous.append((target, "空字形"))
            continue
        known_char = KNOWN_GLYPH_FINGERPRINTS.get(glyph_fingerprint(feature))
        if known_char:
            mapping[target] = known_char
            confidence[target] = {"distance": 0, "margin": 999, "source": "known-glyph"}
            continue
        scores = sorted(
            ((feature ^ candidate_feature).bit_count(), candidate)
            for candidate, candidate_feature in reference_features
        )
        best_score, best_char = scores[0]
        second_score, second_char = scores[1]
        margin = second_score - best_score
        if best_score > MAX_GLYPH_DISTANCE or margin < MIN_GLYPH_MARGIN:
            ambiguous.append(
                (target, f"best={best_char}/{best_score}, second={second_char}/{second_score}, margin={margin}")
            )
            continue
        mapping[target] = best_char
        confidence[target] = {"distance": best_score, "margin": margin, "source": "matched"}
    if ambiguous:
        details = ", ".join(f"U+{ord(char):04X}({reason})" for char, reason in ambiguous)
        raise ValueError(f"有 {len(ambiguous)} 个字形无法可靠还原: {details}")
    return mapping, confidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw_text")
    parser.add_argument("encoded_font")
    parser.add_argument("output")
    parser.add_argument("--reference-font")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    raw_path = Path(args.raw_text)
    font_path = Path(args.encoded_font)
    output_path = Path(args.output)
    raw_text = raw_path.read_text(encoding="utf-8")
    reference_path = find_reference_font(args.reference_font)
    mapping, confidence = build_mapping(raw_text, font_path, reference_path)
    decoded = unicodedata.normalize("NFKC", raw_text.translate(str.maketrans(mapping)))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(decoded, encoding="utf-8")

    report = {
        "decoded_characters": sum(raw_text.count(char) for char in mapping),
        "mapped_glyphs": len(mapping),
        "reference_font": str(reference_path),
        "output": str(output_path),
        "max_distance": max((item["distance"] for item in confidence.values()), default=0),
        "min_margin": min((item["margin"] for item in confidence.values()), default=0),
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print(f"已还原 {report['decoded_characters']} 个字符，输出到 {output_path}")


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"解码失败: {error}", file=sys.stderr)
        raise SystemExit(1)
