"""Enumerate one logical write, one competing request and at most one gateway restart."""
import argparse
from collections import Counter, deque
from dataclasses import asdict, dataclass, replace
from enum import IntEnum
from hashlib import sha256
import json
from pathlib import Path


class Row(IntEnum):
    ABSENT = 0
    PERMITTED = 1
    UNKNOWN = 2
    CONFIRMED_SUCCESS = 3
    CONFIRMED_FAILURE = 4
    CANCELLED_BEFORE_DISPATCH = 5


@dataclass(frozen=True)
class Operation:
    phase: str = "permit_queued"
    durable: Row = Row.ABSENT
    pending: Row = Row.ABSENT
    lease_active: bool = True
    detached: bool = False
    submits: int = 0
    effects: int = 0
    reply: str = "none"
    restarted: bool = False
    duplicate: str = ""


def terminal(state, requested):
    return replace(state, phase="terminal_queued", pending=requested)


def transitions(state, mutant):
    # SQLite serializes competing requests. Once a row exists, both duplicate paths reject.
    if state.durable != Row.ABSENT and not state.duplicate:
        yield "conflicting_scope_409", replace(state, duplicate="scope_conflict")
        if mutant == "retry_unknown" and state.durable == Row.UNKNOWN and state.effects and state.restarted:
            yield "retry_unknown", replace(state, phase="permit_ready", durable=Row.PERMITTED,
                                           duplicate="retried", lease_active=True, detached=False)
        else:
            yield "same_scope_409", replace(state, duplicate="already_recorded")

    if not state.restarted:
        # Simulated crash drops outstanding packets. The next owner updates state=1 to state=2.
        recovered = Row.UNKNOWN if state.durable == Row.PERMITTED else state.durable
        yield "crash_and_open", replace(state, phase="recovered", durable=recovered, pending=Row.ABSENT,
                                        lease_active=False, detached=True, restarted=True)

    if state.phase in ("permit_queued", "permit_ready") and not state.detached:
        yield "cancel", replace(state, detached=True)
        yield "authorization_revoked", replace(state, detached=True, lease_active=False)
        if state.lease_active:
            yield "lease_expires", replace(state, lease_active=False)

    if state.phase == "permit_queued":
        yield "permit_unavailable", replace(state, phase="done")
        yield "commit_permit", replace(state, phase="permit_ready", durable=Row.PERMITTED)
    elif state.phase == "permit_ready":
        if state.detached:
            yield "detached_permit_reply", terminal(state, Row.CANCELLED_BEFORE_DISPATCH)
        elif not state.lease_active and mutant != "skip_lease_check":
            yield "lease_recheck_503", terminal(state, Row.CANCELLED_BEFORE_DISPATCH)
        else:
            yield "deadline_at_callback", terminal(state, Row.CANCELLED_BEFORE_DISPATCH)
            yield "transport_refused_before_submit", terminal(state, Row.CANCELLED_BEFORE_DISPATCH)
            yield "submit_write", replace(state, phase="in_flight", submits=state.submits + 1)
    elif state.phase in ("in_flight", "applied"):
        if state.phase == "in_flight":
            yield "peer_applies_write", replace(state, phase="applied", effects=state.effects + 1)
        else:
            yield "validated_success", terminal(replace(state, reply="success"), Row.CONFIRMED_SUCCESS)
        # A negative response does not establish that an external write had no effect.
        yield "validated_negative", terminal(replace(state, reply="negative"), Row.CONFIRMED_FAILURE)
        yield "reply_missing", terminal(state, Row.CONFIRMED_FAILURE if mutant == "lost_as_failure" else Row.UNKNOWN)
        yield "cancel_after_submit", terminal(state, Row.UNKNOWN)
        yield "deadline_after_submit", terminal(state, Row.UNKNOWN)
        yield "revoke_after_submit", terminal(replace(state, lease_active=False), Row.UNKNOWN)
    elif state.phase == "terminal_queued":
        yield "persist_terminal", replace(state, phase="done", durable=state.pending, pending=Row.ABSENT)
        # Queue refusal and SQLite write failure both leave the committed permit as the durable fence.
        yield "terminal_update_failed", replace(state, phase="done", pending=Row.ABSENT)


def violation(before, event, after):
    if event == "submit_write":
        if before.durable != Row.PERMITTED or before.detached or not before.lease_active:
            return "invalid_dispatch_authority"
        if after.submits > 1:
            return "duplicate_dispatch"
    if after.effects > after.submits or after.effects > 1:
        return "duplicate_external_effect"
    if after.durable == Row.CANCELLED_BEFORE_DISPATCH and after.submits:
        return "cancelled_after_submission"
    if after.durable == Row.CONFIRMED_SUCCESS and after.reply != "success":
        return "success_without_positive_reply"
    if after.durable == Row.CONFIRMED_FAILURE and after.reply != "negative":
        return "failure_without_negative_reply"
    if event == "crash_and_open" and before.durable == Row.PERMITTED and after.durable != Row.UNKNOWN:
        return "unresolved_permit_not_recovered"
    if event.endswith("_409") and replace(after, duplicate=before.duplicate) != before:
        return "rejected_duplicate_mutated_owner"
    if event == "persist_terminal" and before.durable != Row.PERMITTED:
        return "terminal_update_without_permit"
    return None


def explore(mutant=None):
    initial = Operation()
    todo = deque([(initial, ())])
    found = {initial}
    coverage, terminals, examples = Counter(), Counter(), {}
    while todo:
        state, path = todo.popleft()
        edges = list(transitions(state, mutant))
        if not edges:
            if state.phase not in {"done", "recovered"} or state.pending != Row.ABSENT:
                raise AssertionError(f"Unresolved terminal at {path}")
            terminals[state.durable.name] += 1
        for event, following in edges:
            sequence = path + (event,)
            coverage[event] += 1
            problem = violation(state, event, following)
            if problem:
                return {"violation": problem, "path": sequence, "before": asdict(state), "after": asdict(following)}
            if following.durable == Row.UNKNOWN and following.effects:
                if "reply_missing" in sequence and "persist_terminal" in sequence:
                    examples.setdefault("lost_after_effect", sequence)
                if "terminal_update_failed" in sequence and following.restarted:
                    examples.setdefault("writeback_failed_then_crash", sequence)
                if following.restarted and event == "same_scope_409":
                    examples.setdefault("recovered_replay_refused", sequence)
            if following.durable == Row.CANCELLED_BEFORE_DISPATCH:
                if "lease_recheck_503" in sequence:
                    examples.setdefault("lease_expiry_before_dispatch", sequence)
                if "detached_permit_reply" in sequence:
                    examples.setdefault("detached_permit", sequence)
            if following.durable == Row.CONFIRMED_FAILURE and following.effects:
                examples.setdefault("negative_reply_after_effect", sequence)
            if following not in found:
                found.add(following)
                todo.append((following, sequence))
    return {"violation": None, "states": len(found), "transitions": sum(coverage.values()),
            "event_counts": coverage, "terminal_counts": terminals, "witnesses": examples}


def checked_report(directory):
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    payload = (directory / "report.json").read_bytes()
    if sha256(payload).hexdigest() != manifest["sha256"]["report.json"]:
        raise ValueError(f"Changed evidence: {directory}")
    return {"gateway_sha256": manifest["gateway_sha256"], "report_sha256": manifest["sha256"]["report.json"],
            "report": json.loads(payload)}


def check_evidence(results):
    inputs = {name: checked_report(results / name) for name in (
        "v23-s6-cancelled-20261205", "v23-s11-late-permit-20261212", "v23-s7-transition-20261205",
        "v23-s6-tool-effect-20261205")}
    ledger, late, owner, effect = [item["report"] for item in inputs.values()]
    if not (ledger["concurrent_statuses"] == [200, 409] and ledger["different_arguments_rejected"] and
            ledger["interrupted_dispatch_recovered_as_unknown"] and not ledger["crash_replay_dispatched"] and
            ledger["simultaneous_ledger_owner_rejected"] and ledger["durable_states"] == [2, 2, 3, 3] and
            ledger["client_disconnect_before_dispatch"] == {"durable_state": 5, "dispatches": 0, "repeat_http": 409}):
        raise ValueError("Duplicate, interruption or cancellation observation mismatch")
    if not (late["held_sqlite_operation_http"] == 503 and late["held_operation_state"] == 5 and
            late["held_operation_dispatches"] == 0 and late["repeated_operation_http"] == 409 and
            owner["cross_instance_duplicate_writes"] == 0 and owner["stale_revocation_lease_rejected"] and
            effect["actual_synthetic_writes"] == 1 and effect["lost_response_http"] == 502 and effect["outcome"] == "unknown"):
        raise ValueError("Lease or unknown-outcome observation mismatch")
    return inputs


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--evidence", type=Path)
    args = cli.parse_args()
    reference = explore()
    if reference["violation"] or len(reference["witnesses"]) != 6:
        raise SystemExit(f"Reference model failed: {reference}")
    controls = {}
    for mutation, expected in (("skip_lease_check", "invalid_dispatch_authority"),
                               ("lost_as_failure", "failure_without_negative_reply"),
                               ("retry_unknown", "duplicate_dispatch")):
        result = explore(mutation)
        if result["violation"] != expected:
            raise SystemExit(f"Mutation did not produce expected counterexample: {mutation}")
        controls[mutation] = result
    print(json.dumps({"reference": reference, "negative_controls": controls,
                      "observations": check_evidence(args.evidence) if args.evidence else {}}, indent=2))
