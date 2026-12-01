"""Durable frontier and verified routes for a single attested APK survey."""
from collections import deque
import hashlib
import json
import re

from .engine import now
from .integrations import write_json


def identity(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def selector(control):
    # Bounds and ephemeral C#### IDs must never become a saved selector.
    return {key: control.get(key, "") for key in ("resource_id", "class", "text", "description", "labels")}


def locate(controls, saved):
    matches = [c for c in controls if selector(c) == saved]
    return matches[0] if len(matches) == 1 else None


def state_id(capture):
    return identity([capture.get("activity"), capture.get("navigation_signature") or capture["content_signature"] or capture.get("png_sha256")])[:20]


def semantic_signature(layout):
    # Scroll offsets, banner geometry and focus must not create a new branch frontier per pixel.
    return identity([{k: item.get(k) for k in ("class", "resource-id", "resourceId", "text", "content-desc", "contentDesc", "interactions")}
        | {"state": sorted(s for s in item.get("state", []) if str(s).upper() != "FOCUSED")}
        for item in layout if not item.get("off-screen")])


def repeat_group(name, control, purpose):
    if re.search(r"lịch|calendar", name, re.I):
        if re.fullmatch(r"(?:[1-9]|[12][0-9]|3[01])", control.get("text", "")):
            return "calendar_day_value"
        if re.search(r"tháng|month|năm|year", purpose, re.I) and re.search(r"trước|sau|tiếp|previous|next", purpose, re.I):
            return "calendar_period:" + (control.get("resource_id") or purpose)
    return ""


def tab_navigation(purpose, control=None):
    resource = (control or {}).get("resource_id", "")
    return bool(re.search(r"/(?:tab_|tag_|bottom_nav|navigation_bar_item)", resource, re.I) or re.search(r"\btab\b|bottom navigation", purpose, re.I))


class Navigation:
    def __init__(self, path, apk_sha256):
        self.path = path
        self.data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {
            "schema_version": 1, "apk_sha256": apk_sha256, "nodes": {}, "edges": [], "attempts": {}}
        if self.data["apk_sha256"] != apk_sha256:
            raise ValueError("Navigation graph belongs to another APK")
        for node in self.data["nodes"].values():
            for branch in node["branches"].values():
                if branch["kind"] == "tap":
                    if tab_navigation(branch["purpose"], branch["selector"]):
                        branch["priority"] = -1
                    elif branch["priority"] == -1:
                        branch["priority"] = 1
                if node.get("state_kind") == "loading" and branch["kind"] == "back" and branch["status"] == "pending" and not branch.get("action_id"):
                    branch.update(status="blocked", reason="Transient loading state: wait for automatic progress before testing exit")
                elif node.get("state_kind") in {"screen", "dialog"} and branch["status"] == "blocked" and not branch.get("action_id") and branch.get("reason", "").startswith("Transient/ad screen:"):
                    branch.update(status="pending", reason="Reinspect a temporary occlusion before input")
        self.refresh_routes()

    def refresh_routes(self):
        latest = {}
        for edge in self.data["edges"]:
            key = edge["source"], edge["id"]
            if key not in latest or int(edge["action_id"][2:]) > int(latest[key]["action_id"][2:]):
                latest[key] = edge
        for edge in self.data["edges"]:
            if edge["target"] != latest[edge["source"], edge["id"]]["target"]:
                edge.update(replayable=False, invalidated_reason="Destination changed with navigation context; recompute route")

    def save(self):
        self.data["updated_at"] = now()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        write_json(temporary, self.data)
        temporary.replace(self.path)

    def observe(self, capture, observation, candidates):
        sid = state_id(capture)
        node = self.data["nodes"].setdefault(sid, {"id": sid, "branches": {}})
        new_ad_visit = observation.get("ad_visit") is not None and node.get("ad_visit") != observation["ad_visit"]
        node.update(name=observation["name"], capture_id=capture["id"], private=observation["private"],
                    activity=capture.get("activity"), state_kind=observation.get("state_kind", "screen"))
        if observation.get("ad_visit"):
            node["ad_visit"] = observation["ad_visit"]
        for candidate in candidates:
            key = identity([candidate["selector"], candidate["kind"], candidate["direction"]])
            candidate = dict(candidate, id=key, source=sid)
            previous = node["branches"].get(key)
            candidate["stale_retries"] = previous.get("stale_retries", 0) if previous else 0
            if (previous and candidate.get("ad_exit") and candidate["status"] == "pending"
                    and ((new_ad_visit and previous["status"] in {"visited", "no_change"})
                         or (candidate["kind"] == "back" and previous["status"] == "no_change"
                             and previous.get("ad_back_tries", 0) < 3 and previous.get("last_back_capture") != capture["id"]))):
                candidate["ad_back_tries"] = 0 if new_ad_visit else previous.get("ad_back_tries", 0)
                node["branches"][key] = candidate
                continue
            if (previous and previous["status"] == "blocked" and (previous.get("reason") == "Blocked effect: unknown" or previous.get("reason", "").startswith(("Transient loading state:", "Transient/ad screen:"))) and not previous.get("action_id")
                    and candidate["status"] == "pending"):
                # A fresh inspection may resolve an unknown effect; no input has ever been sent here.
                node["branches"][key] = candidate
            elif (previous and previous["status"] == "blocked" and previous.get("input_sent") is False
                    and "Stale" in previous.get("reason", "") and previous.get("stale_retries", 0) < 1):
                candidate["stale_retries"] += 1
                node["branches"][key] = candidate
            # An uncertain sent input is never requeued on resume.
            elif not previous or previous["status"] == "pending":
                node["branches"][key] = candidate
        self.coalesce()
        self.save()
        return sid

    def coalesce(self):
        known, samples = {}, {}
        replayable = {e["action_id"] for e in self.data["edges"] if e["replayable"]}
        for node in self.data["nodes"].values():
            if node["private"]:
                continue
            family = (node["name"].casefold(), node.get("activity"))
            for branch in node["branches"].values():
                if branch["status"] not in {"visited", "no_change"}:
                    continue
                if branch.get("repeat_group"):
                    samples[(family, branch["repeat_group"])] = branch
                target = self.data["nodes"].get(branch.get("target"))
                if branch["status"] == "visited" and branch["action_id"] in replayable and branch["kind"] in {"tap", "back"} and target and not target["private"]:
                    key = family, "back" if branch["kind"] == "back" else branch["id"]
                    if key not in known or int(branch["action_id"][2:]) > int(known[key]["action_id"][2:]):
                        known[key] = branch
        for node in self.data["nodes"].values():
            if node["private"]:
                continue
            family = (node["name"].casefold(), node.get("activity"))
            for branch in node["branches"].values():
                if branch["status"] not in {"pending", "known_route"}:
                    continue
                sample = samples.get((family, branch.get("repeat_group")))
                route = known.get((family, "back" if branch["kind"] == "back" else branch["id"]))
                if sample:
                    branch.update(status="sampled_repeat", covered_by=sample["action_id"],
                        reason="Repeated calendar data values; representative transition recorded, other values not tested")
                elif route:
                    # A validated selector is a route hint across viewports, never an invented observed edge.
                    branch.update(status="known_route", target=route["target"], evidence_action=route["action_id"])
                elif branch["status"] == "known_route":
                    branch.update(status="pending", reason="Route hint invalidated; requires a fresh observation")

    def path_to_frontier(self, start, tabs_only=False):
        queue = deque([(start, [])])
        seen = {start}
        while queue:
            sid, route = queue.popleft()
            node = self.data["nodes"][sid]
            if any(b["status"] == "pending" and (not tabs_only or b["priority"] == -1) for b in node["branches"].values()):
                return route
            hints = [dict(b, replayable=True) for b in node["branches"].values() if b["status"] == "known_route"]
            for edge in self.data["edges"] + hints:
                if edge["source"] == sid and edge["replayable"] and edge["target"] not in seen:
                    seen.add(edge["target"])
                    queue.append((edge["target"], route + [edge]))
        return None

    def choose(self, sid, preferred=None):
        branches = self.data["nodes"][sid]["branches"].values()
        pending = [b for b in branches if b["status"] == "pending"]
        if self.data["nodes"][sid].get("state_kind") == "advertisement" and pending:
            return min(pending, key=lambda b: b["priority"]), False
        if not any(b["priority"] == -1 for b in pending) and any(
                b["status"] == "pending" and b["priority"] == -1 for n in self.data["nodes"].values() for b in n["branches"].values()):
            route = self.path_to_frontier(sid, tabs_only=True)
            if route:
                return route[0], True
            exits = [b for b in pending if b["kind"] == "back" or b["priority"] == 8]
            if exits:
                return min(exits, key=lambda b: b["priority"]), False
        if pending:
            # Discover tabs before deep branches, then explore visible links and scroll.
            return min(pending, key=lambda b: (b["priority"], b["id"] != preferred, b["id"])), False
        route = self.path_to_frontier(sid)
        if route:
            return route[0], True
        return None, False

    def begin(self, sid, branch, action_id):
        self.data["attempts"][action_id] = {"source": sid, "branch_id": branch["id"], "status": "intent_recorded"}
        if branch["id"] in self.data["nodes"][sid]["branches"]:
            self.data["nodes"][sid]["branches"][branch["id"]]["status"] = "uncertain"
        self.save()

    def blocked(self, sid, branch, reason):
        node = self.data["nodes"][sid]
        if branch["id"] in node["branches"]:
            node["branches"][branch["id"]].update(status="blocked", reason=reason)
        # A route that no longer works must not be used forever.
        for edge in self.data["edges"]:
            if edge["source"] == sid and edge["id"] == branch["id"]:
                edge.update(replayable=False, invalidated_reason=reason)
        self.save()

    def result(self, sid, branch, action):
        attempt = self.data["attempts"][action["intent_id"]]
        attempt.update(action_id=action["id"], status=action["status"], to_capture=action.get("to_capture"))
        status = "awaiting_review" if action["status"] in {"executed", "no_change"} else "blocked"
        node = self.data["nodes"][sid]
        if branch["id"] in node["branches"]:
            node["branches"][branch["id"]].update(status=status, action_id=action["id"], reason=action.get("reason", ""), input_sent=action.get("input_sent", True))
            if branch["kind"] == "back" and node.get("state_kind") == "advertisement" and action.get("input_sent") is True:
                stored = node["branches"][branch["id"]]
                stored["ad_back_tries"] = stored.get("ad_back_tries", 0) + 1
                stored["last_back_capture"] = action.get("from_capture", node["capture_id"])
        if status == "blocked":
            self.blocked(sid, branch, action.get("reason", action["status"]))
        self.save()

    def review(self, action, before, after, observation):
        source, target = state_id(before), state_id(after)
        attempt = next((a for a in self.data["attempts"].values() if a.get("action_id") == action["id"]), None)
        if not attempt:
            return
        branch = self.data["nodes"][source]["branches"].get(attempt["branch_id"])
        if not branch:
            return
        unchanged = source == target
        branch.update(status="no_change" if unchanged else "visited", target=target)
        if self.data["nodes"][source].get("state_kind") == "advertisement" and observation.get("state_kind") != "advertisement":
            for other in self.data["nodes"][source]["branches"].values():
                if other["status"] in {"pending", "known_route"}:
                    other.update(status="blocked", reason="Ad instance closed; this control is no longer available")
        attempt["status"] = "reviewed"
        self.data["nodes"].setdefault(target, {"id": target, "name": observation["name"],
            "private": observation["private"], "capture_id": after["id"], "branches": {}})
        if not unchanged:
            self.data["edges"].append({**{k: branch[k] for k in ("id", "selector", "kind", "direction", "purpose")},
                "source": source, "target": target, "action_id": action["id"], "from_capture": before["id"], "to_capture": after["id"],
                "replayable": branch["kind"] in {"tap", "swipe", "back"} and not observation["private"],
                "confidence": "EXTRACTED"})
        else:
            for edge in self.data["edges"]:
                if edge["source"] == source and edge["id"] == branch["id"] and int(edge["action_id"][2:]) < int(action["id"][2:]):
                    edge.update(replayable=False, invalidated_reason="Latest input made no observable navigation progress")
        self.refresh_routes()
        self.coalesce()
        self.save()

    def summary(self):
        counts = {}
        for node in self.data["nodes"].values():
            for branch in node["branches"].values():
                counts[branch["status"]] = counts.get(branch["status"], 0) + 1
        return {"states": len(self.data["nodes"]), "verified_edges": len(self.data["edges"]), "branches": counts,
                "known_frontier_exhausted": bool(self.data["nodes"]) and not any(counts.get(s, 0) for s in ("pending", "uncertain", "awaiting_review")),
                "frontier": [{"state": n["id"], "name": n["name"], "purpose": b["purpose"], "status": b["status"],
                    "reason": b.get("reason", "")} for n in self.data["nodes"].values() if not n["private"]
                    for b in n["branches"].values() if b["status"] not in {"visited", "no_change", "known_route"}]}

    def exports(self, root, package, version):
        (root / "graphify-out").mkdir(exist_ok=True)
        (root / ".codex/android").mkdir(parents=True, exist_ok=True)
        public = {key: n for key, n in self.data["nodes"].items() if not n["private"]}
        links = [e for e in self.data["edges"] if e["replayable"] and e["source"] in public and e["target"] in public]
        graph = {"directed": True, "multigraph": True, "graph": {"apk_sha256": self.data["apk_sha256"]},
            "nodes": [{"id": key, "label": n["name"] + " [" + key[:6] + "]", "type": "screen",
                "source_file": "analysis/runtime.json", "community": 0} for key, n in public.items()],
            "links": [{**e, "key": e["action_id"], "relation": e["purpose"], "weight": 1.0} for e in links]}
        write_json(root / "graphify-out/graph.json", graph)
        ui_map = {"app": package, "appVersion": version, "apk_sha256": self.data["apk_sha256"], "updatedAt": now(), "screens": {}}
        for edge in links:
            if edge["kind"] != "tap":
                continue
            saved = edge["selector"]
            fields = {out: saved[key] for key, out in (("resource_id", "resourceId"), ("description", "contentDesc"), ("text", "text")) if saved[key]}
            if not fields:
                continue
            candidates = {identity(b["selector"]): b["selector"] for b in public[edge["source"]]["branches"].values()}
            if sum(all(s[key] == saved[key] for key in ("resource_id", "description", "text")) for s in candidates.values()) != 1:
                continue
            source = public[edge["source"]]
            ambiguous = any(other["name"].casefold() != source["name"].casefold()
                and any(all(b["selector"][key] == saved[key] for key in ("resource_id", "description", "text"))
                    for b in other["branches"].values()) for other in public.values())
            if ambiguous and edge["source"] not in ui_map["screens"]:
                continue
            screen = ui_map["screens"].setdefault(edge["source"], {"name": public[edge["source"]]["name"], "identifiedBy": fields,
                "elements": {}, "navigatesTo": {}})
            screen["elements"][edge["id"]] = {**fields, "interactions": ["clickable"], "verified": True, "evidence": edge["action_id"]}
            screen["navigatesTo"][edge["id"]] = edge["target"]
        write_json(root / ".codex/android/ui-map.json", ui_map)
