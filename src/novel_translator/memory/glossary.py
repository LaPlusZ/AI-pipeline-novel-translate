"""Resolve approved, meaning-scoped glossary entries before translating a batch."""
import re


def contains_term(text, term):
    return bool(re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", text, re.IGNORECASE))


def resolve_glossary(client, context, record_usage):
    rules = context.get("conditional_glossary", [])
    candidates = [{"paragraph_id": pid, **rule} for pid, text in context["targets"]
                  for rule in rules if contains_term(text, rule["term"])]
    if not candidates:
        return context
    if len(candidates) > 500 or sum(len(text) for _, text in context["targets"]) > 60000:
        raise ValueError("Glossary disambiguation exceeds the batch limit")
    request = {"targets": context["targets"], "candidates": candidates,
               "reference_before": context.get("reference_before", []),
               "reference_after": context.get("reference_after", [])}
    try:
        report = client.resolve_terms(request)
    finally:
        record_usage(*getattr(client, "usage", (0, 0)))
    expected = {(item["paragraph_id"], item["term"]): item for item in candidates}
    sources = dict(context["targets"])
    resolved = {}
    seen = set()
    for decision in report.decisions:
        key = (decision.paragraph_id, decision.term)
        if key not in expected or key in seen:
            raise ValueError("Invalid or duplicate glossary decision ID")
        if (decision.source_quote not in sources[decision.paragraph_id]
                or not contains_term(decision.source_quote, decision.term)):
            raise ValueError("Glossary decision lacks matching source evidence")
        seen.add(key)
        if decision.sense == "apply":
            resolved.setdefault(decision.paragraph_id, []).append((decision.term, expected[key]["thai"]))
    if seen != set(expected):
        raise ValueError("Missing glossary decisions")
    return {**context, "paragraph_glossary": resolved,
            "term_decisions": [item.model_dump() for item in report.decisions]}
