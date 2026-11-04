import re
from novel_translator.schemas import TranslationResponse


def validate_structure(response: TranslationResponse, targets: list[tuple[str, str]]) -> None:
    expected = [id for id, _ in targets]
    actual = [p.paragraph_id for p in response.paragraphs]
    if len(actual) != len(set(actual)):
        raise ValueError("Duplicate paragraph IDs in translation")
    if set(actual) != set(expected):
        raise ValueError(f"Paragraph IDs mismatch: missing={set(expected)-set(actual)}, unexpected={set(actual)-set(expected)}")
    if actual != expected:
        raise ValueError("Paragraph order changed")


def validate(response: TranslationResponse, targets: list[tuple[str, str]], terms: list[tuple[str, str]] = (),
             paragraph_terms: dict | None = None) -> None:
    validate_structure(response, targets)
    for (paragraph_id, source), item in zip(targets, response.paragraphs):
        translated = item.text
        if source.strip() and not translated.strip():
            raise ValueError("Nonempty source has empty translation")
        if len(re.findall(r"[A-Za-z]", source)) >= 12 and not re.search(r"[\u0e00-\u0e7f]", translated):
            raise ValueError("Translation contains no Thai script for an English paragraph")
        if re.search(r"[\u4e00-\u9fff]", translated):
            raise ValueError("Translation contains unexpected Chinese characters")
        if source.strip().casefold() == translated.strip().casefold() and re.search(r"[A-Za-z]", source):
            raise ValueError("Translation copied the English source unchanged")
        for original, thai in terms:
            pattern = r"(?<!\w)" + re.escape(original) + r"(?!\w)"
            lowercase = r"(?<!\w)" + re.escape(original.lower()) + r"(?!\w)"
            if (re.search(pattern, source) and thai not in translated
                    and not (original != original.lower() and re.search(lowercase, source))):
                raise ValueError(f"Approved term missing: {original} -> {thai}")
        for original, thai in (paragraph_terms or {}).get(paragraph_id, []):
            if thai not in translated:
                raise ValueError(f"Approved term missing for resolved meaning: {original} -> {thai}")

