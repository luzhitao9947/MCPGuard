"""Bounded FIFO callback model for one two-route catalog and one existing left-route holder."""
import argparse
from collections import Counter, deque
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
from pathlib import Path


LEFT, RIGHT = 1, 2
BOTH = LEFT | RIGHT
ROUTES = ((LEFT, "left"), (RIGHT, "right"))


@dataclass(frozen=True)
class Request:
    phase: str = "queued"
    other_holds_left: bool = True
    queued: bool = True
    reserved: bool = False
    waiting: int = BOTH
    held: int = 0
    transferring: int = 0
    continued: int = 0
    approved_or_finished: int = 0
    callbacks: tuple = ()
    attached: int = 0
    committed: str = ""
    route_acquires: tuple = (0, 0)
    route_releases: tuple = (0, 0)
    global_acquires: int = 0
    global_releases: int = 0


def count_routes(counts, mask):
    return tuple(count + bool(mask & bit) for count, (bit, _) in zip(counts, ROUTES))


def depart(request, routes):
    held = request.held & ~routes
    release_global = request.reserved and not held and request.queued
    return replace(request, held=held, route_releases=count_routes(request.route_releases, routes),
                   reserved=request.reserved and not release_global,
                   global_releases=request.global_releases + release_global)


def finish(request, route):
    updated = depart(request, route)
    completed = request.approved_or_finished | route
    updated = replace(updated, approved_or_finished=completed)
    if completed == BOTH and request.phase == "forwarding":
        return replace(updated, phase="draining", committed="catalog")
    return updated


def stop(request, response):
    # stop_work detaches approval waiters but release_request owns remaining slots.
    return replace(request, phase="draining", committed=response, queued=False,
                   attached=0, transferring=0)


def reap(request, omit_release):
    releases = request.held
    if omit_release and request.committed == "queue_timeout" and request.callbacks and request.held == RIGHT:
        releases = 0
    return replace(request, phase="released", queued=False, held=0, reserved=False,
                   attached=0, transferring=0, route_releases=count_routes(request.route_releases, releases),
                   global_releases=request.global_releases + request.reserved)


def events(request, omit_release, allow_late_page):
    if request.callbacks:
        route = request.callbacks[0]
        next_reply = replace(request, callbacks=request.callbacks[1:], attached=request.attached & ~route)
        if not (request.attached & route):
            yield "detached_reply", next_reply
        elif request.phase == "forwarding":
            yield "approval_complete", finish(next_reply, route)
            yield "approval_at_deadline", stop(next_reply, "deadline")
            if request.queued:
                yield "approval_at_queue_expiry", stop(next_reply, "queue_timeout")
        else:
            yield "approval_after_close", next_reply

    if request.phase == "released":
        return
    if request.phase == "draining":
        yield "send_complete", reap(request, omit_release)
        yield "closed_while_committed", replace(request, phase="cancelled")
        return
    if request.phase == "cancelled":
        yield "cancel_ready", reap(request, omit_release)
        if request.queued:
            yield "remove_closed_waiter", replace(request, queued=False)
        for route, name in ROUTES:
            if request.transferring & route:
                # branch_finished detaches the transfer. Deferred cleanup owns its reservation.
                yield "upstream_after_close", replace(request, transferring=request.transferring & ~route)
                if allow_late_page and not request.continued & route:
                    yield f"{name}_late_next_page", replace(request, continued=request.continued | route)
        return

    if request.other_holds_left:
        yield "holder_complete", replace(request, other_holds_left=False)
    ready = request.waiting & (RIGHT if request.other_holds_left else BOTH)
    if ready:
        pending = request.waiting & ~ready
        yield f"admit_{ready}", replace(request, phase="forwarding", waiting=pending, queued=bool(pending),
            held=request.held | ready, transferring=request.transferring | ready, reserved=True,
            route_acquires=count_routes(request.route_acquires, ready),
            global_acquires=request.global_acquires + (not request.reserved))
        yield "timer_arm_failed", stop(request, "timer_failure")
    for route, name in ROUTES:
        if request.transferring & route:
            if not request.continued & route:
                yield f"{name}_next_page", replace(request, continued=request.continued | route)
            returned = replace(request, transferring=request.transferring & ~route)
            yield f"{name}_await_approval", replace(returned, callbacks=request.callbacks + (route,), attached=request.attached | route)
            yield f"{name}_no_approval_pending", finish(returned, route)
    yield "connection_closed", replace(request, phase="cancelled")
    yield "authorization_revoked", stop(request, "revoked")
    yield "request_deadline", stop(request, "deadline")
    if request.queued:
        yield "queue_timeout", stop(request, "queue_timeout")


def check(before, state):
    if before.continued != state.continued:
        if before.phase != "forwarding":
            return "post_terminal_page"
        route = before.continued ^ state.continued
        if (route not in (LEFT, RIGHT) or before.continued & route or not before.transferring & route or
                state.held != before.held or state.route_acquires != before.route_acquires):
            return "invalid_page_reservation"
    if before.phase in ("draining", "cancelled", "released"):
        if state.phase in ("queued", "forwarding") or state.committed != before.committed:
            return "terminal_resurrection"
        if state.route_acquires != before.route_acquires:
            return "post_terminal_admission"
    if state.phase == "released" and (state.held or state.attached or state.transferring or state.reserved or state.queued):
        return "released_owner_still_live"
    for i, (route, _) in enumerate(ROUTES):
        acquired, released = state.route_acquires[i], state.route_releases[i]
        if not (0 <= released <= acquired <= 1) or acquired - released != bool(state.held & route):
            return "route_release_mismatch"
    if state.global_acquires - state.global_releases != state.reserved or (state.held and not state.reserved):
        return "global_release_mismatch"
    if int(state.reserved) + state.other_holds_left > 2 or (state.other_holds_left and state.held & LEFT):
        return "capacity_exceeded"
    if state.attached & state.transferring or (state.attached | state.transferring) & ~state.held:
        return "work_without_reservation"
    if state.phase in ("queued", "forwarding"):
        if state.queued != bool(state.waiting) or state.held != (state.transferring | state.attached):
            return "lost_work_or_wrong_queue"
        if (state.waiting | state.held | state.approved_or_finished) != BOTH or state.waiting & state.held or (
                state.waiting | state.held) & state.approved_or_finished:
            return "lost_or_duplicated_branch"
    if state.committed == "catalog" and state.approved_or_finished != BOTH:
        return "premature_catalog_commit"
    return None


def explore(omit_release=False, allow_late_page=False):
    todo = deque([(Request(), ())])
    visited = {Request()}
    counts, terminal = Counter(), Counter()
    witnesses = {}
    while todo:
        request, path = todo.popleft()
        successors = list(events(request, omit_release, allow_late_page))
        if not successors:
            if request.phase != "released" or request.callbacks:
                raise AssertionError(f"Nonterminal dead end: {path}")
            terminal[request.committed or "cancelled_before_commit"] += 1
        for event, following in successors:
            sequence = (*path, event)
            counts[event] += 1
            violation = check(request, following)
            if violation:
                return {"violation": violation, "path": sequence, "before": asdict(request), "after": asdict(following)}
            if event == "detached_reply" and request.phase == "released":
                witnesses.setdefault(request.committed or "cancelled_before_commit", sequence)
            if following not in visited:
                visited.add(following)
                todo.append((following, sequence))
    return {"violation": None, "states": len(visited), "transitions": sum(counts.values()),
            "transition_counts": counts, "released_terminals": terminal, "detached_after_reap": witnesses}


def check_real_cases(root):
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    def read(name):
        body = (root / name).read_bytes()
        if sha256(body).hexdigest() != manifest["sha256"][name]:
            raise ValueError(f"Input digest mismatch: {name}")
        return json.loads(body)

    report = read("report.json")
    if {row["terminal"] for row in report["held_approval"]} != {"cancel", "timeout"}:
        raise ValueError("Missing held-approval case")
    for row in report["held_approval"]:
        measured = read(f"approval-{row['terminal']}-metrics.json")
        if row["late_waiting_route_dispatches"] or not row["recovered_catalog"] or any(measured[key] for key in (
                "mcpguard_proxy_request_contexts", "mcpguard_proxy_active_requests", "mcpguard_proxy_queued_requests",
                "mcpguard_upstream_requests", "mcpguard_pin_worker_pending")):
            raise ValueError("Held-approval case did not drain")
    return {"gateway_sha256": manifest["gateway_sha256"], "held_approval": report["held_approval"],
            "pending_revocation_http": report["security"]["pending_revocation_http"]}


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--real-cases", type=Path, action="append", default=[])
    args = cli.parse_args()
    verified = explore()
    negative = explore(omit_release=True)
    late = explore(allow_late_page=True)
    if late["violation"] != "post_terminal_page" or not all(
            verified["transition_counts"].get(name) for name in ("left_next_page", "right_next_page", "upstream_after_close")):
        raise SystemExit("Missing page continuation interleavings")
    if verified["violation"] or negative["violation"] != "route_release_mismatch":
        raise SystemExit(f"Unexpected invariant result: {verified}, {negative}")
    if not {"cancelled_before_commit", "queue_timeout", "deadline", "revoked"} <= verified["detached_after_reap"].keys():
        raise SystemExit("Missing late-reply interleavings")
    result = {"reference": verified, "omit_release_control": negative, "late_page_control": late,
              "real_cases": [check_real_cases(root) for root in args.real_cases]}
    print(json.dumps(result, indent=2))
