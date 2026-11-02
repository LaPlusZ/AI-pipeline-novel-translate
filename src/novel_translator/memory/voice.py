"""Character voice profiles stored compatibly in the existing speech_notes column."""
import json


def read_voice(notes):
    try:
        data = json.loads(notes)
        if isinstance(data, dict) and data.get("format") == "voice-v1":
            clean = json.loads(write_voice(data["voice"], data["rules"]))
            return clean["voice"], clean["rules"]
    except (ValueError, TypeError, KeyError):
        pass
    return notes or "", []


def write_voice(voice, rules):
    if not isinstance(voice, str) or len(voice) > 2000 or "\x00" in voice:
        raise ValueError("Voice notes must be at most 2,000 characters")
    if not isinstance(rules, list) or len(rules) > 10:
        raise ValueError("Choose at most 10 pronoun rules")
    clean = []
    for rule in rules:
        if not isinstance(rule, dict):
            raise ValueError("Invalid pronoun rule")
        start, end = rule.get("start"), rule.get("end")
        if type(start) is not int or start < 1 or (end is not None and (type(end) is not int or end < start)):
            raise ValueError("Check rule chapter range")
        row = {"start": start, "end": end}
        for key in ("counterpart", "self", "other", "tone"):
            value = rule.get(key, "")
            if not isinstance(value, str) or len(value) > 255 or "\x00" in value:
                raise ValueError("Rule text must be at most 255 characters")
            row[key] = value.strip()
        if not row["counterpart"] or not any(row[k] for k in ("self", "other", "tone")):
            raise ValueError("Specify the conversation partner and pronouns or tone")
        clean.append(row)
    return json.dumps({"format": "voice-v1", "voice": voice.strip(), "rules": clean}, ensure_ascii=False)
