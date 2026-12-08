from collections.abc import Callable, Sequence
import re


def is_scene_break(text: str) -> bool:
    """Recognize standalone, repeated scene dividers, never prose punctuation."""
    return bool(re.fullmatch(r"\s*([*_-])(?:\s*\1){2,}\s*", text))


def split_scenes(items: Sequence[tuple[str, str]]) -> list[list[tuple[str, str]]]:
    groups = []
    current = []
    for item in items:
        if is_scene_break(item[1]):
            if current:
                groups.append(current)
                current = []
            groups.append([item])
        else:
            current.append(item)
    if current:
        groups.append(current)
    return groups


_THAI_CHAR_RE = re.compile(r"[\u0e00-\u0e7f]")
_SENTENCE_SPLIT_RE = re.compile(r'(?<=[.!?])\s+|(?<=[.!?]["”’\')\]])\s+')
_STABLE_ID_CHAPTER_RE = re.compile(r"^b\d+-c(\d+)-p\d+$")


def estimate_tokens(text: str) -> int:
    """Fallback estimate counting Thai characters (~1 token each) and non-Thai text (~1 token per 4 chars)."""
    if not text:
        return 0
    thai = len(_THAI_CHAR_RE.findall(text))
    other = len(text) - thai
    return max(1, thai + (other + 3) // 4)


def _pack_units(units: Sequence[str], separator: str, maximum: int, count: Callable[[str], int]) -> list[str]:
    packed: list[str] = []
    current = ""
    for unit in units:
        if not unit:
            continue
        candidate = f"{current}{separator}{unit}" if current else unit
        if current and count(candidate) > maximum:
            packed.append(current)
            current = unit
        else:
            current = candidate
    if current:
        packed.append(current)
    return packed


def split_oversized_paragraph(
    text: str,
    maximum: int,
    count: Callable[[str], int] = estimate_tokens,
) -> list[str]:
    """Split an oversized paragraph at newline, sentence, or whitespace boundaries."""
    if maximum <= 0:
        raise ValueError("Require maximum > 0")
    if count(text) <= maximum:
        return [text]

    def split_words(segment: str) -> list[str]:
        words = segment.split()
        if len(words) <= 1:
            raise ValueError(f"Cannot split paragraph segment ({count(segment)} tokens > max_tokens={maximum})")
        parts = _pack_units(words, " ", maximum, count)
        if any(count(part) > maximum for part in parts):
            raise ValueError(f"Cannot split paragraph segment ({count(segment)} tokens > max_tokens={maximum})")
        return parts

    def split_sentences(segment: str) -> list[str]:
        sentences = [part.strip() for part in _SENTENCE_SPLIT_RE.split(segment.strip()) if part.strip()]
        if len(sentences) <= 1:
            return split_words(segment)
        expanded: list[str] = []
        for sentence in sentences:
            if count(sentence) > maximum:
                expanded.extend(split_words(sentence))
            else:
                expanded.append(sentence)
        return _pack_units(expanded, " ", maximum, count)

    lines = [line.strip() for line in re.split(r"\r?\n+", text) if line.strip()]
    if len(lines) > 1:
        expanded: list[str] = []
        for line in lines:
            if count(line) > maximum:
                expanded.extend(split_sentences(line))
            else:
                expanded.append(line)
        return _pack_units(expanded, "\n", maximum, count)

    return split_sentences(text)


def _infer_chapter(item_id: str, chapter: int | str | None) -> int | str:
    if chapter is not None:
        return chapter
    match = _STABLE_ID_CHAPTER_RE.match(item_id)
    if match:
        return int(match.group(1))
    return "unknown"


def _oversized_error(item_id: str, paragraph_index: int, cost: int, maximum: int, chapter: int | str | None) -> ValueError:
    resolved_chapter = _infer_chapter(item_id, chapter)
    return ValueError(
        f"Paragraph {item_id} (chapter={resolved_chapter}, paragraph_index={paragraph_index}, "
        f"estimated_tokens={cost}, max_tokens={maximum}) exceeds max_tokens; split it at a source boundary"
    )


def chunk_paragraphs(
    items: Sequence[tuple[str, str]],
    target: int = 1000,
    maximum: int = 1200,
    count: Callable[[str], int] = estimate_tokens,
    *,
    split_oversized: bool = False,
    chapter: int | str | None = None,
) -> list[list[tuple[str, str]]]:
    if target <= 0 or maximum < target:
        raise ValueError("Require 0 < target <= maximum")
    result: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    size = 0
    for paragraph_index, item in enumerate(items, 1):
        if is_scene_break(item[1]):
            if current:
                result.append(current)
            result.append([item])
            current, size = [], 0
            continue
        cost = count(item[1])
        if cost > maximum:
            if not split_oversized:
                raise _oversized_error(item[0], paragraph_index, cost, maximum, chapter)
            try:
                pieces = split_oversized_paragraph(item[1], maximum, count)
            except ValueError as exc:
                raise _oversized_error(item[0], paragraph_index, cost, maximum, chapter) from exc
            sub_items = (
                [(item[0], pieces[0])]
                if len(pieces) == 1
                else [(f"{item[0]}#p{part_no}", piece) for part_no, piece in enumerate(pieces, 1)]
            )
        else:
            sub_items = [item]
        for sub_item in sub_items:
            sub_cost = count(sub_item[1])
            if current and (size + sub_cost > maximum or size >= target):
                result.append(current)
                current, size = [], 0
            current.append(sub_item)
            size += sub_cost
    if current:
        result.append(current)
    return result

