"""Resolve approved, meaning-scoped glossary entries before translating a batch."""
import re


def contains_term(text, term):
    return bool(re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", text, re.IGNORECASE))


def resolve_glossary(client, context, record_usage, max_attempts: int = 1):
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    rules = context.get("conditional_glossary", [])
    candidates = [{"paragraph_id": pid, **rule} for pid, text in context["targets"]
                  for rule in rules if contains_term(text, rule["term"])]
    if not candidates:
        return context
    if len(candidates) > 500 or sum(len(text) for _, text in context["targets"]) > 60000:
        raise ValueError("Glossary disambiguation exceeds the batch limit")
    base_request = {
        "targets": context["targets"],
        "candidates": candidates,
        "reference_before": context.get("reference_before", []),
        "reference_after": context.get("reference_after", []),
    }
    if context.get("scene_reference"):
        base_request["scene_reference"] = [
            (item["paragraph_id"], item["source"])
            for item in context["scene_reference"]
            if isinstance(item, dict) and "paragraph_id" in item and "source" in item
        ]
    expected = {(item["paragraph_id"], item["term"].casefold()): item for item in candidates}
    sources = dict(context["targets"])
    feedback = ""
    for attempt in range(max_attempts):
        request = dict(base_request)
        if feedback:
            request["repair"] = {"reason": feedback}
        try:
            try:
                report = client.resolve_terms(request)
            finally:
                record_usage(*getattr(client, "usage", (0, 0)))
            resolved = {}
            seen = set()
            normalized_decisions = []
            for decision in report.decisions:
                key = (decision.paragraph_id, decision.term.casefold())
                if key not in expected or key in seen:
                    raise ValueError("Invalid or duplicate glossary decision ID")
                canonical_term = expected[key]["term"]
                if (decision.source_quote not in sources[decision.paragraph_id]
                        or not contains_term(decision.source_quote, canonical_term)):
                    raise ValueError("Glossary decision lacks matching source evidence")
                seen.add(key)
                if decision.sense == "apply":
                    resolved.setdefault(decision.paragraph_id, []).append((canonical_term, expected[key]["thai"]))
                dumped = decision.model_dump()
                dumped["term"] = canonical_term
                normalized_decisions.append(dumped)
            if seen != set(expected):
                raise ValueError("Missing glossary decisions")
            return {**context, "paragraph_glossary": resolved, "term_decisions": normalized_decisions}
        except ValueError as exc:
            feedback = str(exc)[:2000]
            if attempt + 1 >= max_attempts:
                raise
    raise AssertionError("unreachable")
