"""Report observed copy language and the placement's audience setting."""

from __future__ import annotations

import re
from collections import Counter

_LANGUAGE_NAMES = {"en": "English", "es": "Spanish", "mr": "Marathi", "te": "Telugu", "hi": "Hindi"}
_MARKERS = {
    "en": {"the", "your", "in", "with", "visit", "try", "app", "find", "new", "from", "you", "get", "check"},
    "es": {"prueba", "modo", "comparte", "tu", "para", "el", "una", "los", "del", "puedes", "prueba", "enlace"},
    "mr": {"आहात", "भेट", "द्या", "मध्ये", "आणि", "नाशिकमध्ये", "पंचवटी"},
    "hi": {"है", "करें", "लिए", "के", "आप", "और", "में", "यह"},
}


def _copy_language(copy: str) -> str | None:
    if re.search(r"[\u0c00-\u0c7f]", copy):
        return "te"
    words = re.findall(r"[a-záéíóúñ]+|[\u0900-\u097f]+", copy.casefold())
    counts = Counter({code: sum(word in markers for word in words) for code, markers in _MARKERS.items()})
    (best, score), (_, second) = counts.most_common(2)
    return best if score >= 2 and score > second else None


def language_notes(bundle: dict, store) -> list[dict]:
    notes = []
    for candidate in bundle["candidates"]:
        aid, sid = candidate["ad_variant_id"], candidate["scope_id"]
        ad, scope = store.ads_by_id[aid], store.case_scopes_by_id[sid]
        audience = scope.get("audience") or ""
        language = (scope.get("language") or "").split("-")[0].lower()
        preference = re.search(r"preferred language:\s*([a-z]+)|([a-z]+)\s+preferred", audience, re.I)
        explicit = next((part for part in preference.groups() if part), None) if preference else None
        inferred = _copy_language(ad.get("ad_copy") or "")
        audience_label = explicit or _LANGUAGE_NAMES.get(language) or scope.get("language")
        copy_label = _LANGUAGE_NAMES.get(inferred)
        if audience_label and copy_label:
            aligned = audience_label.casefold() == copy_label.casefold()
            detail = (f"{aid} uses {copy_label} copy in {sid}, whose audience language is "
                      f"{audience_label}. The copy {'matches' if aligned else 'differs from'} that language.")
        elif audience_label:
            aligned = None
            detail = f"{sid} specifies {audience_label}. The language of {aid}'s copy is unclear from the available text."
        else:
            aligned = None
            detail = f"No explicit audience language is recorded for {sid}."
        notes.append({"ad_id": aid, "scope_id": sid, "copy_language": copy_label,
                      "audience_language": audience_label, "match": aligned, "detail": detail})
    return notes
