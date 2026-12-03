"""Shared compact screenshot prompts and cross-screen return hypotheses."""
import re
import unicodedata


VISION_V2 = "List ALL visible navigation, dialog, and action controls in Vietnamese; no account or profile values."
FLOW_V2 = ("Infer direct, plausible screen-to-screen navigation from visible controls. Include supported "
           "Back/dismiss and tab links. Leave unsupported destinations empty. No edges based on listing order.")
VIEW_BYTES = 2400

# The observer describes controls in Vietnamese. OS navigation is never evidence of a specific parent.
_SYSTEM = re.compile(r"(?:điều hướng hệ thống|thanh điều hướng android|system navigation|android navigation|hệ thống\s*:)", re.I)
_BACK = re.compile(r"(?<!\w)(quay lại|trở lại|đóng|hủy|huỷ|back|close|dismiss|cancel|×|✕)(?!\w)", re.I)
_RETURN_PROMPT = (
    "Review possible return navigation using BOTH screenshots' annotations. Each pair has an already "
    "proposed parent-to-child edge; that edge alone proves nothing about returning. For each pair return "
    "an empty string unless BOTH witnesses exist: the parent has a visible selectable entry specifically "
    "naming the child's subject, AND the child has an in-app Back/Close control that plausibly dismisses "
    "this view to its caller. If supported, return ONLY the shortest verbatim distinctive subject label "
    "shared by the parent's entry and the child's title. Generic words, read-only mentions, Android system "
    "buttons, destructive exits, completion, ads, redirects, and names of subsequent items do not qualify. "
    "Multiple callers are conditional on where the child was opened. Do not fill gaps by symmetry."
)


def compact_notes(notes, max_bytes=VIEW_BYTES):
    selected, used = [], 0
    for note in sorted(set(notes)):
        note = note.strip()
        room = max_bytes - used
        if not note or room <= 0:
            continue
        encoded = note.encode("utf-8")
        if len(encoded) > room and selected:
            continue
        piece = encoded[:room].decode("utf-8", errors="ignore")
        if piece:
            selected.append(piece)
            used += len(piece.encode("utf-8")) + 4
    return selected


def flow_context(screens, sources):
    return {"screens": {s: screens[s] for s in sources},
            "destination_vocabulary": {s: view["name"] for s, view in screens.items()}}


def _normal(text):
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def _mentions(label, text):
    return bool(re.search(r"(?<!\w)" + re.escape(_normal(label)) + r"(?!\w)", _normal(text)))


def _exit(view):
    for control in view["controls"]:
        app_text = _SYSTEM.split(control, maxsplit=1)[0]
        for match in _BACK.finditer(app_text):
            before, after = app_text[:match.start()], app_text[match.end():]
            if re.search(r"(?:không (?:có|thấy)|no|without)\s+(?:nút\s+|button\s+)?$", before, re.I):
                continue
            if (re.search(r"(?:android|hệ thống|system)\s*[-–—:/·]?\s*$", before, re.I)
                    or re.match(r"\s*(?:[(\[–—-]\s*|của\s+)?(?:android|system|hệ thống)\b", after, re.I)):
                continue
            if not after.strip() or re.match(r"\s*[,;.:)/(·–—-]", after):
                return match.group()
    return ""


def return_hypotheses(views, forward_edges, query, limit=300):
    """Resolve missing inverses after all sources are known. Never consume newly added edges."""
    pairs = set(forward_edges)
    exits = {sid: _exit(view) for sid, view in views.items()}
    candidates = [(parent, child) for parent, child in sorted(pairs)
                  if parent in views and child in views and parent != child and exits[child]
                  and views[parent]["controls"] and (child, parent) not in pairs]
    if limit <= 0:
        return []
    additions = []
    callers = {}
    for start in range(0, len(candidates), 16):
        batch = {f"P{i + 1}": pair for i, pair in enumerate(candidates[start:start + 16])}
        screen_ids = sorted({sid for pair in batch.values() for sid in pair})
        data = {"pairs": {k: {"parent": p, "child": c, "exit": exits[c]} for k, (p, c) in batch.items()},
                "views": {sid: views[sid] for sid in screen_ids}}
        schema = {"type": "object", "additionalProperties": False, "required": list(batch),
                  "properties": {k: {"type": "string"} for k in batch}}
        result = query(_RETURN_PROMPT, data, schema)
        for key, (parent, child) in batch.items():
            subject = result[key].strip()
            if (len(subject) < 2 or len(subject) > 180 or _BACK.fullmatch(subject)
                    or not _mentions(subject, views[child]["name"])
                    or not any(_mentions(subject, _SYSTEM.split(c, maxsplit=1)[0]) for c in views[parent]["controls"])):
                continue
            additions.append((child, parent, exits[child], subject))
            callers.setdefault(child, set()).add(_normal(views[parent]["name"]))
    # One visible Back button cannot distinguish between two different callers.
    return [edge for edge in additions if len(callers[edge[0]]) == 1][:limit]
