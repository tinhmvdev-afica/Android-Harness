"""Static route hypotheses, kept separate from observed device transitions."""
import re

from .engine import HarnessError
from .integrations import evidence_apk_sha
from .navigation import identity


PLAN_VERSION = 1


def method_source(record):
    value = record.get("evidence", {}).get("normalized_result", {})
    if record.get("status") == "ok" and record.get("request", {}).get("operation") == "method" and value.get("body_status") == "available":
        return value.get("source", {}).get("text", "")
    return ""


def grounded_routes(proposal, records):
    sources = {r["id"]: " ".join(method_source(r).split()) for r in records}
    owners = {r["id"]: r.get("request", {}).get("class_name", "") for r in records}
    routes, rejected = [], []
    for item in proposal["routes"]:
        route = {k: item[k] for k in ("source_activity", "target_activity", "trigger", "conditions", "shared_template", "behavior_variants", "citations")}
        citations = route["citations"]
        quotes = " ".join(c["quote"] for c in citations)
        source, target = route["source_activity"], route["target_activity"]
        owns_source = any(owners.get(c["evidence_id"], "").split("$")[0] == source for c in citations)
        names_source = source.rsplit(".", 1)[-1] in quotes
        names_target = target.rsplit(".", 1)[-1] in quotes
        if (not citations or not route["source_activity"] or not route["target_activity"]
                or any(not re.fullmatch(r"[A-Za-z_$][A-Za-z0-9_.$]*", route[key]) for key in ("source_activity", "target_activity"))
                or any(len(" ".join(c["quote"].split())) < 12 or not sources.get(c["evidence_id"])
                       or " ".join(c["quote"].split()) not in sources[c["evidence_id"]] for c in citations)
                or not (owns_source or names_source) or not (names_target or (source == target and owns_source))
                or not re.search(r"Intent|startActivity|navigate|FragmentTransaction|replace\(|add\(|show\(", quotes)):
            rejected.append("Route omitted: missing exact method-body citations for " + route["trigger"])
            continue
        routes.append(dict(route, id="R" + identity(route)[:16], status="code_only", replayable=False))
    return {"routes": routes, "limits": proposal["limits"] + rejected}


def validate_plan(plan, apk_sha256, static_sha256):
    if plan.get("version") != PLAN_VERSION or plan.get("apk_sha256") != apk_sha256 or plan.get("static_sha256") != static_sha256:
        raise HarnessError("Code navigation plan belongs to another APK, static analysis or planner version")
    for record in plan["records"]:
        if record.get("status") == "ok" and evidence_apk_sha(record["evidence"]) != apk_sha256:
            raise HarnessError("Code navigation evidence belongs to another APK")


def sampling_key(capture, control, label):
    family, variant = label.get("template_family", "").strip(), label.get("behavior_variant", "").strip()
    if not family or not variant or family.casefold() == "unknown" or variant.casefold() == "unknown":
        return ""
    return identity([capture.get("activity"), control.get("class"), control.get("resource_id"), family.casefold(), variant.casefold(), label.get("route_id", "")])
