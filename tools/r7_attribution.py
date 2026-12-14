"""Attribute one trusted, two-role call chain. No trust is derived from trace IDs alone."""
import json
import sys

from tools.l4_decision_sites import decision_sites
from tools.o7_spool import EVENTS, FIELDS


ROOT = "mcp.gateway.receive"
UPSTREAM = "mcp.upstream.request"
SECURITY = "mcp.security.inspect"
IDENTITY = ("mcpguard.instance.id", "mcp.tenant.id", "mcp.client.id", "mcpguard.authorization.generation",
            "mcpguard.credential.generation")
WHITELIST = (FIELDS - {"mcp.security.reason"}) | set(IDENTITY) | {"mcp.method", "mcp.tool.name"}


class Gap(Exception):
    pass


def require(ok, reason):
    if not ok:
        raise Gap(reason)


def single(items, reason):
    items = list(items)
    require(len(items) == 1, reason)
    return items[0]


def request(rows, trace, parent, binding):
    # The channel is selected by the trusted collector, never by an attribute of the span.
    root = single((row for row in rows if row["event"] == ROOT), "missing_or_ambiguous_terminal")
    require(parent and root.get("parent_span_id") == parent, "broken_parent")
    require(len({row["span_id"] for row in rows}) == len(rows), "duplicate_span")
    for row in rows:
        attrs = row["attributes"]
        require(row["trace_id"] == trace and row["event"] in EVENTS, "foreign_observation")
        require([attrs.get(key) for key in IDENTITY] == binding["identity"], "unverified_principal")
        require(attrs.get("mcp.tool.name") == binding["resource"] + "__search", "foreign_tool")
        if row is not root:
            require(row.get("parent_span_id") == root["span_id"], "broken_request_group")
            require(attrs.get("mcp.upstream.name") == binding["resource"], "foreign_resource")
    require(root["attributes"].get("mcp.method") == "tools/call", "wrong_method")
    return root


def project(envelope):
    trace = envelope["trace"]
    entry, worker = envelope["bindings"]
    channels = envelope["channels"]
    outer = channels.get(entry["identity"][0], [])
    inner = channels.get(worker["identity"][0], [])
    result = {"trace": trace, "status": "ABSTAIN", "root_cause": "unresolved"}
    try:
        require(entry["identity"][0] != worker["identity"][0] and
                entry["identity"][1] == worker["identity"][1], "invalid_delegation_scope")
        require(set(channels) <= {entry["identity"][0], worker["identity"][0]}, "unregistered_channel")
        first = request(outer, trace, envelope["parent"], entry)
        observed = [row for row in outer if row["event"] == UPSTREAM]
        outer_status = first["attributes"].get("http.response.status_code")
        if not observed:
            require(not inner and not envelope["handoffs"] and outer_status == 403, "incomplete_delegation")
            terminal, rows, site = first, outer, entry
            consequence = "entry_rejected"
        else:
            require(len(observed) == 2 and all(not row["failed"] for row in outer if row["event"] == SECURITY),
                    "incomplete_outer_request")
            sent = single((row for row in observed if row["attributes"].get("mcp.method") == "tools/call"),
                          "missing_or_ambiguous_dispatch")
            link = single(envelope["handoffs"], "missing_or_ambiguous_handoff")
            require(link["trace"] == trace and link["from"] == sent["span_id"] and
                    link["route"] == entry["resource"] and link["to"] != sent["span_id"], "broken_handoff")
            terminal = request(inner, trace, link["to"], worker)
            rows, site = inner, worker
            require(outer_status == 200 and sent["attributes"].get("http.response.status_code") == 200 and
                    sent["attributes"].get("mcp.transport.result") == "ok", "bridge_return_unverified")
            error = sent["attributes"].get("mcp.upstream.tool_error", False)
            require(first["failed"] == sent["failed"] == error == terminal["failed"], "contradictory_return")
            consequence = "propagated_tool_error" if error else "completed"
        result["linked_span"] = terminal["span_id"]
        data = terminal["attributes"]
        upstream = [row for row in rows if row["event"] == UPSTREAM]
        denials = [row for row in rows if row["event"] == SECURITY and row["failed"] and
                   row["attributes"].get("mcp.security.decision") == "DENY"]
        business = [row for row in upstream if row["attributes"].get("mcp.method") == "tools/call"]
        catalog = [row for row in upstream if row["attributes"].get("mcp.method") == "tools/list"]
        require(len(business) <= 1 and len(catalog) <= 1 and len(catalog) + len(business) == len(upstream),
                "ambiguous_dispatch_history")
        legacy, = decision_sites(rows)["decision_sites"]
        gateway = site["identity"][0]
        decision, failure, cause, boundary = None, None, None, None
        if denials:
            allows = sum(r["event"] == SECURITY and not r["failed"] and
                         r["attributes"].get("mcp.security.decision") == "ALLOW" for r in rows)
            require(len(denials) == 1 and terminal["failed"] and data.get("http.response.status_code") == 403 and
                    allows == len(upstream) and not any(row["failed"] for row in upstream), "ambiguous_denial")
            decision, failure, boundary = gateway, "gateway", "policy_denied"
            if business:
                require(catalog, "missing_preflight")
                cause = "response_policy"
            elif catalog:
                cause = "catalog_gate"
            elif site is entry:
                cause = "admission_policy"
            else:
                state = envelope.get("control", {})
                require(state.get("instance_id") == gateway and state.get("sole_resource") == site["resource"] and
                        state.get("authorization_generation") == site["identity"][3] and
                        state.get("revoked_tools") in (0, 1) and (state["revoked_tools"] == 0 or
                        state.get("result") == "published" and state.get("completed") == state.get("submitted")
                        and state.get("completed")), "unverified_control")
                cause = "revoked" if state["revoked_tools"] == 1 else "admission_policy"
        else:
            require(business and catalog and not catalog[0]["failed"], "missing_business_evidence")
            call = business[0]
            require(call["failed"] == terminal["failed"], "contradictory_terminal")
            if call["failed"]:
                candidate = single((item for item in legacy["candidates"] if item["evidence"] == "observed" and
                                    item["supporting_span"] == call["span_id"]), "unknown_failure_boundary")
                boundary = cause = candidate["boundary"]
                failure = "resource" if candidate["phase"] == "application" else "transport"
            else:
                require(legacy["status"] == "HEALTHY" and data.get("http.response.status_code") == 200 and
                        call["attributes"].get("mcp.transport.result") == "ok" and
                        call["attributes"].get("http.response.status_code") == 200, "unconfirmed_success")
        result.update(status="LOCATED" if failure else "HEALTHY", decision_gateway=decision,
                      protected_resource=[gateway, site["resource"]], failure_location=failure, boundary=boundary,
                      inferred_cause=cause, consequence=consequence, gateway_http=data["http.response.status_code"],
                      root_cause="unresolved" if failure else None)
    except Gap as error:
        result["gap"] = str(error)
    return result


def classify(envelope):
    historical = decision_sites([row for channel in envelope["channels"].values() for row in channel])
    projection = project(envelope)
    return {**historical, "attribution": projection}


if __name__ == "__main__":
    print(json.dumps([classify(item) for item in json.load(sys.stdin)]))
