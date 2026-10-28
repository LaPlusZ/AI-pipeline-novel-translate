from collections.abc import Callable, Sequence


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

