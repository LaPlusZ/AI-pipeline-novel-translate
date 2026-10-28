import re
from novel_translator.schemas import TranslationResponse


def validate(response: TranslationResponse, targets: list[tuple[str, str]], terms: list[tuple[str, str]] = ()) -> None:
    expected = [id for id, _ in targets]
    actual = [p.paragraph_id for p in response.paragraphs]
    if len(actual) != len(set(actual)):
        raise ValueError("Duplicate paragraph IDs in translation")
    if set(actual) != set(expected):
        raise ValueError(f"Paragraph IDs mismatch: missing={set(expected)-set(actual)}, unexpected={set(actual)-set(expected)}")
    if actual != expected:
        raise ValueError("Paragraph order changed")
    for source, translated in zip((text for _, text in targets), (p.text for p in response.paragraphs)):
        if source.strip() and not translated.strip():
            raise ValueError("Nonempty source has empty translation")
        for original, thai in terms:
            if re.search(r"(?<!\w)" + re.escape(original) + r"(?!\w)", source, re.IGNORECASE) and thai not in translated:
                raise ValueError(f"Approved term missing: {original} -> {thai}")

