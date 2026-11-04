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


def estimate_tokens(text: str) -> int:
    """Fallback estimate; replace with a model tokenizer for strict budgets."""
    return max(1, (len(text) + 3) // 4)


def chunk_paragraphs(items: Sequence[tuple[str, str]], target: int = 1000, maximum: int = 1200,
                     count: Callable[[str], int] = estimate_tokens) -> list[list[tuple[str, str]]]:
    if target <= 0 or maximum < target:
        raise ValueError("Require 0 < target <= maximum")
    result: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    size = 0
    for item in items:
        if is_scene_break(item[1]):
            if current:
                result.append(current)
            result.append([item])
            current, size = [], 0
            continue
        cost = count(item[1])
        if cost > maximum:
            raise ValueError(f"Paragraph {item[0]} exceeds max_tokens; split it at a source boundary")
        if current and (size + cost > maximum or size >= target):
            result.append(current)
            current, size = [], 0
        current.append(item)
        size += cost
    if current:
        result.append(current)
    return result

