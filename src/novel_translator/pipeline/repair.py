"""Retry only failed paragraphs and retain validated results until the chunk is complete."""
import logging
from novel_translator.pipeline.validator import validate, validate_structure
from novel_translator.schemas import Translation, TranslationResponse
from novel_translator.memory.glossary import resolve_glossary

log = logging.getLogger(__name__)


def _scope_repair_request(context: dict, all_targets: list[tuple[str, str]], pending: list[tuple[str, str]], feedback: list[dict]) -> dict:
    request = {**context, "targets": pending}
    if not feedback:
        return request
    request["repair"] = {"errors": feedback}
    pending_ids = {pid for pid, _ in pending}
    if len(pending) < len(all_targets):
        target_index = {pid: idx for idx, (pid, _) in enumerate(all_targets)}
        indices = [target_index[pid] for pid, _ in pending if pid in target_index]
        if indices:
            first_idx, last_idx = min(indices), max(indices)
            orig_before = list(context.get("reference_before", []))
            orig_after = list(context.get("reference_after", []))
            ref_before = [item for item in (orig_before + list(all_targets[:first_idx])) if item[0] not in pending_ids][-2:]
            ref_after = [item for item in (list(all_targets[last_idx + 1:]) + orig_after) if item[0] not in pending_ids][:2]
            if ref_before or "reference_before" in context:
                request["reference_before"] = ref_before
            if ref_after or "reference_after" in context:
                request["reference_after"] = ref_after
        if "paragraph_glossary" in request and isinstance(request["paragraph_glossary"], dict):
            request["paragraph_glossary"] = {
                pid: terms for pid, terms in request["paragraph_glossary"].items() if pid in pending_ids
            }
        if "term_decisions" in request and isinstance(request["term_decisions"], list):
            request["term_decisions"] = [
                d for d in request["term_decisions"]
                if isinstance(d, dict) and d.get("paragraph_id") in pending_ids
            ]
    return request


def translate_with_repairs(cloud, context, max_attempts, record_usage):
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")
    targets = context["targets"]
    context = dict(context)
    reused = context.pop("approved_messages", {})
    accepted = {pid: Translation(paragraph_id=pid, text=reused[pid]) for pid, _ in targets if pid in reused}
    cached_targets = [(pid, text) for pid, text in targets if pid in accepted]
    if cached_targets:
        validate(TranslationResponse(paragraphs=list(accepted.values())), cached_targets, context["mandatory_glossary"])
        log.info("Reused %s approved system messages", len(cached_targets))
    pending = [(pid, text) for pid, text in targets if pid not in accepted]
    context = resolve_glossary(cloud, {**context, "targets": pending}, record_usage, max_attempts=max_attempts)
    if not pending:
        return TranslationResponse(paragraphs=[accepted[pid] for pid, _ in targets])
    feedback = []
    terms = context["mandatory_glossary"]
    for attempt in range(max_attempts):
        request = _scope_repair_request(context, targets, pending, feedback)
        try:
            try:
                response = cloud.translate(request)
            finally:
                record_usage(*getattr(cloud, "usage", (0, 0)))
        except ValueError as exc:
            partial = getattr(exc, "paragraphs", None)
            if partial:
                pending_map = dict(pending)
                feedback = []
                returned_ids = set()
                for item in partial:
                    pid = item.paragraph_id
                    if pid not in pending_map or pid in returned_ids:
                        continue
                    returned_ids.add(pid)
                    try:
                        validate(TranslationResponse(paragraphs=[item]), [(pid, pending_map[pid])], terms,
                                 context.get("paragraph_glossary"))
                    except ValueError as item_exc:
                        feedback.append({"paragraph_id": pid, "reason": str(item_exc)[:2000],
                                         "previous_translation": item.text[:6000]})
                    else:
                        accepted[pid] = item
                reason = str(exc)[:2000] or "Response was not valid translation JSON. Return exactly the requested IDs in order with Thai text."
                for pid, _ in pending:
                    if pid not in returned_ids:
                        feedback.append({"paragraph_id": pid, "reason": reason})
                pending = [(pid, source) for pid, source in pending if pid not in accepted]
            else:
                feedback = [{"paragraph_id": pid, "reason": "Response was not valid translation JSON. Return exactly the requested IDs in order with Thai text."}
                            for pid, _ in pending]
        else:
            try:
                validate_structure(response, pending)
            except ValueError as exc:
                # ID or ordering errors make the entire returned batch ambiguous.
                feedback = [{"paragraph_id": pid, "reason": str(exc)[:2000]} for pid, _ in pending]
            else:
                feedback = []
                for item, target in zip(response.paragraphs, pending):
                    try:
                        validate(TranslationResponse(paragraphs=[item]), [target], terms, context.get("paragraph_glossary"))
                    except ValueError as exc:
                        feedback.append({"paragraph_id": item.paragraph_id, "reason": str(exc)[:2000],
                                         "previous_translation": item.text[:6000]})
                    else:
                        accepted[item.paragraph_id] = item
                pending = [(pid, source) for pid, source in pending if pid not in accepted]
                if not pending:
                    merged = TranslationResponse(paragraphs=[accepted[pid] for pid, _ in targets])
                    validate(merged, targets, terms, context.get("paragraph_glossary"))
                    return merged
        log.warning("Translation attempt %s failed validation; %s paragraphs require repair", attempt + 1, len(pending))
    details = "; ".join(f"{error['paragraph_id']}: {error['reason']}" for error in feedback)
    raise ValueError(f"Translation validation failed after {max_attempts} attempts: {details}")
