"""Durable frontier and verified routes for a single attested APK survey."""
from collections import deque
import hashlib
import json
import re

from .engine import now
from .integrations import write_json


STATIC_AD = "static_ad_activity"


def public_observations(runtime):
    history = runtime["history"]
    private = {c["id"] for c in runtime["captures"] if c["private"]}
    private.update(h["capture_id"] for h in history if h["observation"]["private"] is True)
    public = {h["capture_id"]: h["observation"] for h in history
              if h.get("review_mode") != STATIC_AD and h["observation"]["private"] is False and h["capture_id"] not in private}
    return public, private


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


def interaction_signature(layout):
    stable = []
    for item in layout:
        resource = item.get("resource-id", item.get("resourceId", ""))
        actionable = any(str(flag).upper() in {"CLICKABLE", "LONG-CLICKABLE", "SCROLLABLE"} for flag in item.get("interactions", []))
        if (not actionable and re.search(r"/(?:tv_)?(?:[a-z_]*timer|time|kcal|calories|countdown)$", resource, re.I)
                and re.fullmatch(r"\d[\d:.,]*", item.get("text", ""))):
            item = dict(item, text="<live-counter>")
        stable.append(item)
    return semantic_signature(stable)


def interaction_family(capture):
    return identity([capture.get("activity"), [(c.get("class"), c.get("resource_id"), c.get("clickable"), c.get("scrollable"))
        for c in capture["controls"]]])


def behavior_signature(capture):
    return identity([capture.get("activity"), sorted({json.dumps([c.get("class"), c.get("resource_id"), c.get("clickable"), c.get("scrollable")])
        for c in capture["controls"]})])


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
        upgrade_selector_guard = self.data.get("selector_guard_version", 0) < 2
        for node in self.data["nodes"].values():
            for branch in node["branches"].values():
                if branch["kind"] == "wait" and branch["status"] == "uncertain" and branch.get("input_sent") is False:
                    branch.update(status="blocked",reason="Interrupted observation; no reviewed after-image")
                if upgrade_selector_guard and branch["status"] == "blocked" and branch.get("input_sent") is False and "Stale UI structure" in branch.get("reason", ""):
                    branch.update(status="pending", stale_retries=0, reason="Recheck the live semantic selector after geometry-only invalidation")
                if branch["kind"] == "tap":
                    if tab_navigation(branch["purpose"], branch["selector"]):
                        branch["priority"] = -1
                    elif branch["priority"] == -1:
                        branch["priority"] = 1
                if node.get("state_kind") == "loading" and branch["kind"] == "back" and branch["status"] == "pending" and not branch.get("action_id"):
                    branch.update(status="blocked", reason="Transient loading state: wait for automatic progress before testing exit")
                elif node.get("state_kind") in {"screen", "dialog"} and branch["status"] == "blocked" and not branch.get("action_id") and branch.get("reason", "").startswith("Transient/ad screen:"):
                    branch.update(status="pending", reason="Reinspect a temporary occlusion before input")
        self.data["selector_guard_version"] = 2
        self.refresh_routes()

    def set_code_plan(self, plan):
        if plan["apk_sha256"] != self.data["apk_sha256"]:
            raise ValueError("Code plan belongs to another APK")
        self.data["code_plan"] = {"routes": plan["routes"], "limits": plan["limits"]}
        self.save()

    def code_distance(self, branch):
        routes = self.data.get("code_plan", {}).get("routes", [])
        matched = next((r for r in routes if r["id"] == branch.get("code_route")), None)
        if not matched:
            return 100
        if matched["id"] not in self.data.get("code_route_visits", {}):
            return 0
        visited = {n.get("activity") for n in self.data["nodes"].values() if not n["private"] and n.get("state_kind") not in {"loading", "advertisement", "system_gate"}}
        queue, seen = deque([(matched["target_activity"], 0)]), set()
        while queue:
            activity, distance = queue.popleft()
            if activity in seen:
                continue
            seen.add(activity)
            if activity not in visited:
                return distance
            if any(r["source_activity"] == activity and r["id"] not in self.data.get("code_route_visits", {}) for r in routes):
                return distance+1
            queue.extend((r["target_activity"], distance+1) for r in routes if r["source_activity"] == activity)
        # Same-Activity destinations still get tried once through their live selectors.
        return 101

    def sampling_context(self, activity):
        groups = {}
        for node in self.data["nodes"].values():
            if node["private"] or node.get("activity") != activity:
                continue
            for b in node["branches"].values():
                if b.get("sample_key"):
                    groups[b["sample_key"]] = {k: b.get(k) for k in ("template_family", "behavior_variant", "code_route")}
        return list(groups.values())[:30]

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
                    activity=capture.get("activity"), state_kind=observation.get("state_kind", "screen"),
                    interaction_family=interaction_family(capture), behavior_signature=behavior_signature(capture),
                    has_counter_fields=capture.get("has_counter_fields", False))
        if observation.get("ad_visit"):
            node["ad_visit"] = observation["ad_visit"]
        for candidate in candidates:
            key_parts = [candidate["selector"], candidate["kind"], candidate["direction"]]
            if candidate.get("ambiguous_control"):
                key_parts.append(candidate["control_id"])
            key = identity(key_parts)
            candidate = dict(candidate, id=key, source=sid)
            previous = node["branches"].get(key)
            if previous:
                # Refresh grouping after a new visual inspection without replaying prior actions.
                for field in ("sample_key", "template_family", "behavior_variant", "code_route", "priority"):
                    previous[field] = candidate.get(field, previous.get(field, ""))
            if previous and candidate.get("capture_id"):
                previous.update(capture_id=candidate["capture_id"], control_id=candidate["control_id"])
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
                    and any(term in previous.get("reason", "") for term in ("Stale", "Command failed", "Timeout", "timed out", "layout unavailable", "layout failed"))
                    and previous.get("stale_retries", 0) < 1):
                candidate["stale_retries"] += 1
                node["branches"][key] = candidate
            # An uncertain sent input is never requeued on resume.
            elif (previous and candidate["kind"] == "back" and candidate["status"] == "pending"
                    and previous["status"] == "blocked" and previous.get("input_sent") is False):
                node["branches"][key] = candidate
            elif not previous or previous["status"] in {"pending", "unreachable"}:
                node["branches"][key] = candidate
        self.defer_unstable()
        self.coalesce()
        self.save()
        return sid

    def coalesce(self):
        self.coalesce_templates()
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

    def sample_destination(self, branch):
        edge = next((e for e in self.data["edges"] if e["action_id"] == branch.get("action_id") and e["replayable"]), None)
        if branch.get("status") != "visited" or not edge:
            return None
        queue, seen = deque([(edge["target"], edge["to_capture"])]), set()
        while queue:
            sid, capture_id = queue.popleft()
            if (sid, capture_id) in seen:
                continue
            seen.add((sid, capture_id))
            node = self.data["nodes"].get(sid)
            if not node or node["private"]:
                continue
            if node.get("state_kind") not in {"loading", "advertisement", "system_gate"}:
                if node.get("behavior_signature") and sid != branch["source"]:
                    return node
                continue
            queue.extend((e["target"], e["to_capture"]) for e in self.data["edges"] if e["source"] == sid
                and e["from_capture"] == capture_id and e["replayable"])
        return None

    def coalesce_templates(self):
        samples = {}
        routes = {r["id"]: r for r in self.data.get("code_plan", {}).get("routes", [])}
        visits = {}
        for node in self.data["nodes"].values():
            if node["private"]:
                continue
            for branch in node["branches"].values():
                target = self.sample_destination(branch) if branch.get("sample_key") or branch.get("code_route") else None
                route = routes.get(branch.get("code_route"))
                if target and route and target.get("activity") == route["target_activity"] and node.get("activity") == route["source_activity"]:
                    visits[route["id"]] = branch["action_id"]
                if target and branch.get("sample_key"):
                    samples.setdefault(branch["sample_key"], []).append((branch, target))
        self.data["code_route_visits"] = visits
        for node in self.data["nodes"].values():
            if node["private"]:
                continue
            for branch in node["branches"].values():
                if branch["status"] not in {"pending", "known_route", "sampled_template"}:
                    continue
                choices = samples.get(branch.get("sample_key"), [])
                signatures = {n["behavior_signature"] for _, n in choices}
                if len(signatures) == 1:
                    sample, target = min(choices, key=lambda pair: int(pair[0]["action_id"][2:]))
                    branch.update(status="sampled_template", covered_by=sample["action_id"], sample_target=target["id"],
                        reason="Cùng mẫu và biến thể hành vi; đã mở mục đại diện " + sample["action_id"] + "; mục này chưa kiểm chứng riêng")
                elif branch["status"] == "sampled_template":
                    branch.update(status="pending", reason="Representative route changed or behavior differs; inspect this item separately")
                    branch.pop("covered_by", None)

    def path_to_frontier(self, start, tabs_only=False, code_guided=False, names=None):
        queue = deque([(start, [])])
        seen = {start}
        choices = []
        while queue:
            sid, route = queue.popleft()
            node = self.data["nodes"][sid]
            pending = [b for b in node["branches"].values() if b["status"] == "pending" and (not tabs_only or b["priority"] == -1)]
            if pending and (names is None or node['name'] in names):
                if not code_guided:
                    return route
                choices.append((min(self.code_distance(b) for b in pending), len(route), route))
            hints = [dict(b, replayable=True) for b in node["branches"].values() if b["status"] == "known_route"]
            for edge in self.data["edges"] + hints:
                if edge["source"] == sid and edge["replayable"] and edge["target"] not in seen:
                    seen.add(edge["target"])
                    queue.append((edge["target"], route + [edge]))
        return min(choices, key=lambda x: x[:2])[2] if choices else None

    def choose(self, sid, preferred=None, *, allow_fallback=True):
        branches = self.data["nodes"][sid]["branches"].values()
        pending = [b for b in branches if b["status"] == "pending"]
        if self.data["nodes"][sid].get("state_kind") == "advertisement" and pending:
            return min(pending, key=lambda b: b["priority"]), False
        if not any(b["priority"] == -1 for b in pending) and any(
                b["status"] == "pending" and b["priority"] == -1 for n in self.data["nodes"].values() for b in n["branches"].values()):
            route = self.path_to_frontier(sid, tabs_only=True)
            if route:
                return self.data["nodes"][sid]["branches"].get(route[0]["id"], route[0]), True
            exits = [b for b in pending if b["kind"] == "back" or b["priority"] == 8]
            if exits:
                return min(exits, key=lambda b: b["priority"]), False
        if pending and all(b['kind'] == 'back' or b['priority'] >= 2 for b in pending):
            names = {n['name'] for n in self.data['nodes'].values() if n['name'] != self.data['nodes'][sid]['name']
                and not n['private'] and any(b['status'] == 'pending' and b['kind'] == 'tap' and b['priority'] < 2
                    for b in n['branches'].values())}
            if names:
                # Visit known functional branches before another viewport of a repeated collection.
                route = self.path_to_frontier(sid, names=names)
                if route:
                    return self.data['nodes'][sid]['branches'].get(route[0]['id'], route[0]), True
                exits = [b for b in pending if b['kind'] == 'back']
                if exits:
                    return exits[0], False
        if pending:
            if self.data.get("code_plan", {}).get("routes") and not any(b["priority"] < 0 for b in pending):
                route = self.path_to_frontier(sid, code_guided=True)
                if route:
                    return self.data["nodes"][sid]["branches"].get(route[0]["id"], route[0]), True
            # Discover tabs before deep branches, then explore visible links and scroll.
            return min(pending, key=lambda b: (b["priority"], self.code_distance(b), b["id"] != preferred, b["id"])), False
        route = self.path_to_frontier(sid, code_guided=bool(self.data.get("code_plan", {}).get("routes")))
        if route:
            return self.data["nodes"][sid]["branches"].get(route[0]["id"], route[0]), True
        if not allow_fallback:
            return None, False
        frontier = sorted((n["id"], b["id"]) for n in self.data["nodes"].values()
            for b in n["branches"].values() if b["status"] == "pending")
        key = identity([sid, frontier])
        tried = self.data.setdefault("backtrack_returns", [])
        back = [b for b in branches if b["kind"] == "back" and b["status"] in {"visited", "no_change", "known_route"}]
        if frontier and back and key not in tried and self.data["nodes"][sid].get("state_kind") != "advertisement":
            # Back depends on the live stack; try it once when cached graph routes cannot return.
            tried.append(key)
            self.save()
            return back[0], True
        return None, False

    def unreachable(self, reason):
        for node in self.data["nodes"].values():
            for branch in node["branches"].values():
                if branch["status"] == "pending":
                    branch.update(status="unreachable", reason=reason)
        self.save()

    def trapped_in_dynamic_cycle(self, capture):
        edges = self.data["edges"][-6:]
        if len(edges) < 6 or edges[-1]["to_capture"] != capture["id"]:
            return False
        current = self.data["nodes"][state_id(capture)]
        if any(b["status"] == "pending" and b["kind"] != "back" for b in current["branches"].values()):
            return False
        activities = [self.data["nodes"][edge[key]].get("activity") for edge in edges for key in ("source", "target")]
        unique = set(activities)
        unstable = {n.get("activity") for n in self.data["nodes"].values()
                    if n.get("interaction_family") in self.data.get("unstable_families", [])}
        return (None not in unique and 1 < len(unique) <= 3 and all(activities.count(a) >= 2 for a in unique)
                and bool(unique.intersection(unstable)))

    def defer_unstable(self):
        families = self.data.get("unstable_families", [])
        for node in self.data["nodes"].values():
            if node.get("interaction_family") in families and node.get("state_kind") != "advertisement":
                for branch in node["branches"].values():
                    if branch["status"] == "pending" and branch["kind"] != "back":
                        branch.update(status="blocked", reason="Dynamic UI changed across two fresh inspections; use Back and inspect this branch when paused/stable")

    def clear_dynamic_blocks(self):
        self.data.update(unstable_families=[], stale_streaks={})
        for node in self.data["nodes"].values():
            for branch in node["branches"].values():
                transient = branch.get("reason", "").startswith("Dynamic UI changed") or (branch.get("input_sent") is False
                    and any(term in branch.get("reason", "") for term in ("Stale", "Command failed", "Timeout", "timed out", "layout unavailable", "layout failed")))
                if branch["status"] == "blocked" and transient and branch.get("input_sent") is not True:
                    branch.update(status="pending", stale_retries=0, reason="Reinspect after manual stabilization")
        self.save()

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
        if node.get("state_kind") != "advertisement":
            family = node["interaction_family"]
            streaks = self.data.setdefault("stale_streaks", {})
            activity = node.get("activity") or family
            streaks[activity] = (streaks.get(activity, 0) + 1 if action["status"] == "blocked"
                and action.get("input_sent") is False and "Stale" in action.get("reason", "") else 0)
            if streaks[activity] >= 2 and family not in self.data.setdefault("unstable_families", []):
                self.data["unstable_families"].append(family)
        if branch["id"] in node["branches"]:
            node["branches"][branch["id"]].update(status=status, action_id=action["id"], purpose=action.get("purpose", branch["purpose"]),
                reason=action.get("reason", ""), input_sent=action.get("input_sent", True))
            if action["status"] in {"executed","no_change"}:
                node["branches"][branch["id"]]["stale_retries"] = 0
            if branch["kind"] == "back" and node.get("state_kind") == "advertisement" and action.get("input_sent") is True:
                stored = node["branches"][branch["id"]]
                stored["ad_back_tries"] = stored.get("ad_back_tries", 0) + 1
                stored["last_back_capture"] = action.get("from_capture", node["capture_id"])
        if status == "blocked":
            self.blocked(sid, branch, action.get("reason", action["status"]))
        self.defer_unstable()
        self.save()

    def review(self, action, before, after, observation, *, static_ad=False):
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
        self.data["nodes"][target].update(activity=after.get("activity"), state_kind=observation.get("state_kind", "screen"),
            behavior_signature=behavior_signature(after))
        if not unchanged:
            self.data["edges"].append({**{k: branch[k] for k in ("id", "selector", "kind", "direction", "purpose")},
                "source": source, "target": target, "action_id": action["id"], "from_capture": before["id"], "to_capture": after["id"],
                "replayable": branch["kind"] in {"tap", "swipe", "back", "wait"} and observation["private"] is False and not static_ad,
                "confidence": "EXTRACTED", **({"review_mode": STATIC_AD} if static_ad else {})})
        else:
            for edge in self.data["edges"]:
                if edge["source"] == source and edge["id"] == branch["id"] and int(edge["action_id"][2:]) < int(action["id"][2:]):
                    edge.update(replayable=False, invalidated_reason="Latest input made no observable navigation progress")
        self.refresh_routes()
        self.coalesce()
        self.save()

    def restore_static_ad_privacy(self, history):
        static = {h["capture_id"] for h in history if h.get("review_mode") == STATIC_AD}
        if not static:
            return
        visually_reviewed = {h["capture_id"] for h in history if h.get("review_mode") != STATIC_AD}
        unchecked = static - visually_reviewed
        for node in self.data["nodes"].values():
            if node.get("capture_id") in unchecked and node["private"] is False:
                node["private"] = None
        for edge in self.data["edges"]:
            if edge.get("from_capture") in static or edge.get("to_capture") in static:
                edge.update(replayable=False, review_mode=STATIC_AD)

    def summary(self):
        counts = {}
        for node in self.data["nodes"].values():
            for branch in node["branches"].values():
                counts[branch["status"]] = counts.get(branch["status"], 0) + 1
        return {"states": len(self.data["nodes"]), "verified_edges": sum(e.get("review_mode") != STATIC_AD for e in self.data["edges"]), "branches": counts,
                "code_plan": dict(self.data.get("code_plan", {"routes": [], "limits": []}),
                    reviewed_route_actions=self.data.get("code_route_visits", {})),
                "template_samples": [{"state":n["id"], "purpose":b["purpose"], "family":b.get("template_family"),
                    "variant":b.get("behavior_variant"), "representative_action":b["covered_by"], "status":"sampled_not_tested"}
                    for n in self.data["nodes"].values() if not n["private"] for b in n["branches"].values() if b["status"] == "sampled_template"],
                "known_frontier_exhausted": bool(self.data["nodes"]) and not any(counts.get(s, 0) for s in ("pending", "uncertain", "awaiting_review")),
                "frontier": [{"state": n["id"], "name": n["name"], "purpose": b["purpose"], "status": b["status"],
                    "reason": b.get("reason", "")} for n in self.data["nodes"].values() if n["private"] is False
                    for b in n["branches"].values() if b["status"] not in {"visited", "no_change", "known_route"}]}

    def exports(self, root, package, version):
        (root / "graphify-out").mkdir(exist_ok=True)
        (root / ".codex/android").mkdir(parents=True, exist_ok=True)
        public = {key: n for key, n in self.data["nodes"].items() if n["private"] is False}
        links = [e for e in self.data["edges"] if e["replayable"] and e["source"] in public and e["target"] in public]
        graph = {"directed": True, "multigraph": True, "graph": {"apk_sha256": self.data["apk_sha256"]},
            "nodes": [{"id": key, "label": n["name"] + " [" + key[:6] + "]", "type": "screen",
                "source_file": "analysis/runtime.json", "community": 0} for key, n in public.items()],
            "links": [{**e, "key": e["action_id"], "relation": e["purpose"], "weight": 1.0} for e in links]}
        code_routes = self.data.get("code_plan", {}).get("routes", [])
        classes = sorted({r[k] for r in code_routes for k in ("source_activity", "target_activity")})
        graph["nodes"].extend({"id":"code:"+name,"label":"[CODE] "+name,"type":"code_screen",
            "source_file":"runtime/code-plan.json","community":1} for name in classes)
        graph["links"].extend({"source":"code:"+r["source_activity"],"target":"code:"+r["target_activity"],
            "key":r["id"],"relation":"[CODE ONLY] "+r["trigger"],"confidence":"INFERRED","replayable":False,
            "evidence_ids":[c["evidence_id"] for c in r["citations"]],"weight":0.5} for r in code_routes)
        write_json(root / "graphify-out/graph.json", graph)
        ui_map = {"app": package, "appVersion": version, "apk_sha256": self.data["apk_sha256"], "updatedAt": now(), "screens": {}}
        for edge in links:
            if edge["kind"] != "tap":
                continue
            saved = edge["selector"]
            fields = {out: saved[key] for key, out in (("resource_id", "resourceId"), ("description", "contentDesc"), ("text", "text")) if saved[key]}
            if not fields:
                continue
            candidates = {identity(b["selector"]): b["selector"] for b in public[edge["source"]]["branches"].values() if b["kind"] == "tap"}
            if sum(all(s[key] == saved[key] for key in ("resource_id", "description", "text")) for s in candidates.values()) != 1:
                continue
            source = public[edge["source"]]
            ambiguous = any(other["name"].casefold() != source["name"].casefold()
                and any(all(b["selector"][key] == saved[key] for key in ("resource_id", "description", "text"))
                    for b in other["branches"].values() if b["kind"] == "tap") for other in public.values())
            if ambiguous and edge["source"] not in ui_map["screens"]:
                continue
            screen = ui_map["screens"].setdefault(edge["source"], {"name": public[edge["source"]]["name"], "identifiedBy": fields,
                "elements": {}, "navigatesTo": {}})
            screen["elements"][edge["id"]] = {**fields, "interactions": ["clickable"], "verified": True, "evidence": edge["action_id"]}
            screen["navigatesTo"][edge["id"]] = edge["target"]
        write_json(root / ".codex/android/ui-map.json", ui_map)
