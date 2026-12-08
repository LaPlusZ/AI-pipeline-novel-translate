import re
from novel_translator.schemas import TranslationResponse

_SENTENCE_INITIAL_PREFIX = re.compile(r'(?:^|.*[.!?…][\]\)"\'”’]*\s+)[\[\("\'“‘—-]*', re.DOTALL)


def _is_sentence_initial(source: str, start: int) -> bool:
    return bool(_SENTENCE_INITIAL_PREFIX.fullmatch(source[:start]))


def _term_requires_translation(source: str, original: str) -> bool:
    pattern = r"(?<!\w)" + re.escape(original) + r"(?!\w)"
    if original == original.lower():
        return bool(re.search(pattern, source, re.IGNORECASE))
    matches = list(re.finditer(pattern, source))
    if not matches:
        return False
    lowercase = r"(?<!\w)" + re.escape(original.lower()) + r"(?!\w)"
    if not re.search(lowercase, source):
        return True
    if any(ch.isupper() for ch in original[1:]):
        return True
    return any(not _is_sentence_initial(source, m.start()) for m in matches)


def _has_substantial_english_leak(source: str, translated: str) -> bool:
    source_words = re.findall(r"[A-Za-z]{2,}", source)
    if len(source_words) < 8:
        return False
    translated_words = re.findall(r"[A-Za-z]{2,}", translated)
    if len(translated_words) < 8:
        return False
    translated_en_letters = len(re.findall(r"[A-Za-z]", translated))
    if translated_en_letters < 35:
        return False
    translated_thai_chars = len(re.findall(r"[\u0e00-\u0e7f]", translated))
    if translated_en_letters >= translated_thai_chars:
        return True
    return len(translated_words) / len(source_words) >= 0.5 and translated_en_letters > translated_thai_chars * 0.5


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
        if _has_substantial_english_leak(source, translated):
            raise ValueError("Translation contains substantial untranslated English prose")
        for original, thai in terms:
            if _term_requires_translation(source, original) and thai not in translated:
                raise ValueError(f"Approved term missing: {original} -> {thai}")
        for original, thai in (paragraph_terms or {}).get(paragraph_id, []):
            if thai not in translated:
                raise ValueError(f"Approved term missing for resolved meaning: {original} -> {thai}")

