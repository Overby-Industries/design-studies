#!/usr/bin/env python3
"""End-to-end scenario across the Overby repos, with every packet checked
against the real schemas.

    registry entry (space-reclamation)
      -> OTF-1 capture assignment to a reclaimer
      -> reclaimer position fixed by ranging (satnav-swarm) -> OTF-1 status
      -> OTF-1 capture event handed to a depot (outpost-core)
      -> depot + registry agree on the feedstock totals
      -> two equal-priority vehicles contend for a port
         -> Tier 1 advisory request (validated by ai-roundtable's ADV-1 rules)
         -> ai-roundtable's session engine answers it with a recommendation
            (a scripted backend stands in for the LLM agents)

OTF-1 packets are checked with telemetry-protocol's own validator, so every
timestamp is held to OTF-1's rules (a real RFC 3339 instant, UTC year 0000 to
9999), not only to the schema's shape. ADV-1 timestamps, which ADV-1 defines
as the same shape as OTF-1's, are held to the same rule.

Expects sibling checkouts under --workspace (default: the folder holding this
repo): outpost-core, satnav-swarm, space-reclamation, ai-roundtable,
telemetry-protocol. Needs only `pip install jsonschema`.

    python integration/run_scenario.py [--workspace DIR] [--quiet]
"""
import argparse
import importlib.util
import json
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPOS = ["outpost-core", "satnav-swarm", "space-reclamation", "ai-roundtable", "telemetry-protocol"]
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _load_file(name: str, path: Path):
    """Import one file as module `name`. telemetry-protocol and ai-roundtable
    both ship a tools/validate.py, so they cannot both be imported by path."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_modules(workspace: Path):
    missing = [r for r in REPOS if not (workspace / r).is_dir()]
    if missing:
        raise SystemExit(f"missing sibling checkouts under {workspace}: {', '.join(missing)}")
    for r in ("outpost-core", "satnav-swarm", "space-reclamation/tools", "ai-roundtable"):
        sys.path.insert(0, str(workspace / r))
    import otf1_bridge
    import outpost_core
    import satnav_swarm
    otf1 = _load_file("otf1_validate", workspace / "telemetry-protocol/tools/validate.py")
    adv = _load_file("adv1_validate", workspace / "ai-roundtable/tools/validate.py")
    return otf1, otf1_bridge, outpost_core, satnav_swarm, adv


def run(workspace: Path, log=print) -> dict:
    otf1, bridge, outpost, satnav, adv = load_modules(workspace)
    otf1_validator = otf1.make_validator()
    checked = []

    def ok(name, pkt):
        errs = otf1.problems(otf1_validator, pkt)
        assert not errs, f"{name} is not valid OTF-1:\n" + "\n".join(errs)
        checked.append(name)
        log(f"  valid OTF-1 {pkt.get('kind', 'event'):<10} {name}")
        return pkt

    now = datetime(2026, 11, 21, 12, 0, 0, tzinfo=timezone.utc)
    fmt = outpost.advisory.fmt

    log("0. timestamps: outpost-core writes what telemetry-protocol reads")
    probe = json.loads((workspace / "telemetry-protocol/examples/node-status.json").read_text(encoding="utf-8"))
    check_timestamp_rules(otf1, otf1_validator, fmt, now, probe)
    entry = json.loads((workspace / "space-reclamation/data/examples/example-entry.json").read_text(encoding="utf-8"))

    log("1. space-reclamation -> assignment")
    offer = ok("capture assignment", bridge.entry_to_assignment(
        entry, task_id="T-0042", node="A1", coordinator="fleet-coordinator", seq=95,
        timestamp=fmt(now), accept_by=fmt(now + timedelta(seconds=10))))

    log("2. satnav-swarm: fix the reclaimer from ranges, report its location")
    anchors = [(0.0, 0.0, 0.0), (100.0, 0.0, 0.0), (0.0, 100.0, 0.0), (0.0, 0.0, 100.0), (80.0, 90.0, 70.0)]
    r_orbit = 6378.137 + 825.0
    truth = (r_orbit, 0.0, 0.0)
    # Anchors are offsets (km) from the reclaimer's orbital position in this toy frame.
    shifted = [(truth[0] + a[0], truth[1] + a[1], truth[2] + a[2]) for a in anchors]
    ranges = [math.dist(truth, s) for s in shifted]
    fix = satnav.solve_position(shifted, ranges)
    assert fix.converged and math.dist(fix.position, truth) < 1e-6
    inc = math.radians(51.6)
    loc = satnav.location_from_earth_state(fix.position, (0.0, 7.4 * math.cos(inc), 7.4 * math.sin(inc)))
    assert loc["zone"] == offer["task"]["location"]["zone"] == "LEO"
    status = {"version": "OTF-1", "kind": "status", "timestamp": fmt(now + timedelta(seconds=5)),
              "source": {"id": "A1", "role": "node"}, "seq": 412,
              "node": {"type": "reclaimer", "mode": "nominal", "phase": "Capturing",
                       "link": "connected", "capabilities": ["capture", "deorbit"]},
              "location": loc, "task": {"id": "T-0042", "state": "active", "progress": 0.4}}
    ok("reclaimer status", status)

    log("3. outpost-core: depot answers its own offer, ingests the capture")
    depot = outpost.OutpostNode("depot-1", outpost.PowerBudget(capacity_wh=10_000, soc_wh=9_000))
    ok("depot status", depot.status(now))
    depot_offer = {**offer, "destination": "depot-1",
                   "task": {**offer["task"], "id": "T-0043", "action": "process"}}
    ok("depot offer", depot_offer)
    ok("depot ack", depot.handle_assignment(depot_offer, now))
    event = {"version": "OTF-1", "timestamp": fmt(now + timedelta(seconds=22)),
             "mission": {"id": "orbital-demo-1", "podId": "A1", "type": "reclaimer"},
             "location": loc, "target": offer["task"]["target"], "action": "captured",
             "outcome": {"processedKg": 5.0, "repurposedAs": "shield_block", "status": "stored"},
             "certifications": {"SMESSC": True, "ODCI_contribution": 5.0}, "taskId": "T-0042"}
    ok("capture event", event)
    depot.ingest_event(event)
    summary = bridge.feedstock_summary([event])
    assert dict(depot.inventory_kg) == summary["kg_by_product"] == {"shield_block": 5.0}
    log(f"   depot inventory == registry feedstock summary: {summary['kg_by_product']}")

    log("4. outpost-core -> ai-roundtable: equal-priority contention becomes a Tier 1 advisory")
    sched = outpost.DockingCoordinator([outpost.Port("P0")]).schedule([
        outpost.DockRequest("A1", "dock", 5, eta_s=0, duration_s=600),
        outpost.DockRequest("M1", "dock", 5, eta_s=30, duration_s=600)])
    (contention,) = sched.contentions
    request = outpost.contention_to_advisory(contention, "depot-1", now, now + timedelta(hours=1))
    problems = adv.check(request)
    assert not problems, problems
    adv1_timestamps_ok(otf1, request, "timestamp", "decideBy")
    log(f"   advisory {request['id']}: default '{request['defaultChoice']}' stands unless a human approves")

    emergency = outpost.DockingCoordinator([outpost.Port("P0")]).schedule([
        outpost.DockRequest("A1", "dock", 10, 0, 600), outpost.DockRequest("M1", "dock", 10, 0, 600)])
    assert outpost.contention_to_advisory(emergency.contentions[0], "depot-1", now, now + timedelta(hours=1)) is None
    log("   emergency contention stays deterministic (Tier 0): no advisory generated")

    log("5. ai-roundtable: that same request through the session engine (scripted agents)")
    recommendation = run_roundtable(request, now, adv, otf1, log)

    return {"otf1_packets_checked": checked, "feedstock": summary, "advisory": request,
            "recommendation": recommendation}


def check_timestamp_rules(otf1, validator, fmt, now: datetime, probe: dict):
    """The fleet agrees on what a timestamp is: outpost-core's writer and
    telemetry-protocol's reader round-trip, and the validator used for every
    packet below refuses instants OTF-1 refuses (so a bad clock fails here
    instead of passing as a well-shaped string)."""
    for t in (now, now + timedelta(milliseconds=250), datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone.utc)):
        text = fmt(t)
        ms = otf1.parse_timestamp_ms(text)
        assert ms is not None and ms == (t - EPOCH) // timedelta(milliseconds=1), text
    try:
        fmt(datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone(timedelta(hours=-1))))
    except ValueError:
        pass
    else:
        raise AssertionError("an instant in the UTC year 10000 was given an OTF-1 form")
    assert not otf1.problems(validator, {**probe, "timestamp": fmt(now)}), "probe packet should be valid"
    for bad in ("2026-02-30T00:00:00Z", "10000-01-01T00:00:00Z", "9999-12-31T23:59:59-01:00"):
        assert otf1.problems(validator, {**probe, "timestamp": bad}), f"validator accepted timestamp {bad}"


def adv1_timestamps_ok(otf1, packet: dict, *fields):
    for f in fields:
        assert otf1.parse_timestamp_ms(packet[f]) is not None, \
            f"ADV-1 {packet['kind']} {f} {packet[f]!r} is not an OTF-1 timestamp"


def run_roundtable(request: dict, now: datetime, adv, otf1, log):
    """Run ai-roundtable's session engine on `request` and check what comes back
    against the ADV-1 contract. The agents are a ScriptedBackend, so this proves
    the plumbing between the repos (not that any real model reasons well).
    Then check the two ways the request's defaultChoice is meant to stand: a
    roundtable that cannot reach an answer, and a request whose decideBy has
    passed."""
    import roundtable

    def proposal(choice, conf, why):
        return {"choice": choice, "rationale": why, "risks": [], "confidence": conf}

    script = {
        "propose": {
            "Logistics Officer": [proposal("swap", 0.6, "M1's cargo is needed first"),
                                  proposal("swap", 0.7, "A1 can wait with no mission impact")],
            "Resource Economist": [proposal("swap", 0.7, "Less idle power draw at the depot")],
        },
        "critique": {"Safety Officer": {
            "issues": ["M1's arrival ETA is less certain than A1's"],
            "test_matrix": [{"case": "M1 arrives late", "risk": "port P0 sits idle",
                             "mitigation": "revert to A1 first if M1's ETA slips"}]}},
        "vote": {
            "Logistics Officer": {"choice": "swap", "rationale": "cargo first", "confidence": 0.7},
            "Resource Economist": {"choice": "swap", "rationale": "power", "confidence": 0.7},
            "Safety Officer": {"choice": "default", "rationale": "ETA uncertainty", "confidence": 0.5},
        },
    }
    result = roundtable.run_session(request, roundtable.ScriptedBackend(script), now=now)
    rec = result.recommendation
    problems = adv.check(rec, request)
    assert not problems, problems
    adv1_timestamps_ok(otf1, rec, "timestamp")
    assert result.problems == [], result.problems
    assert rec["requestId"] == request["id"]
    assert rec["requiresHumanApproval"] is True and rec["recommendation"] == "swap"
    log(f"   valid ADV-1 recommendation: '{rec['recommendation']}' from {', '.join(result.participants)}")
    log(f"   {rec['nextActions'][0]}")

    # No agent votes: no quorum, so no recommendation and the default stands.
    silent = {**script, "vote": {}}
    try:
        roundtable.run_session(request, roundtable.ScriptedBackend(silent), now=now)
    except roundtable.NoRecommendation:
        log(f"   no quorum: no recommendation, '{request['defaultChoice']}' stands")
    else:
        raise AssertionError("a roundtable with no valid votes still recommended something")

    # Asked after decideBy: refused, so a late roundtable cannot override the default.
    late = just_after(request["decideBy"], otf1)
    try:
        roundtable.run_session(request, roundtable.ScriptedBackend(script), now=late)
    except roundtable.RequestRejected:
        log(f"   after decideBy: request refused, '{request['defaultChoice']}' stands")
    else:
        raise AssertionError("the roundtable answered a request whose decideBy had passed")
    return rec


def just_after(text: str, otf1) -> datetime:
    """One second past an OTF-1 timestamp, as a datetime."""
    return EPOCH + timedelta(milliseconds=otf1.parse_timestamp_ms(text) + 1000)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--workspace", type=Path, default=Path(__file__).resolve().parent.parent.parent)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)
    result = run(args.workspace.resolve(), log=(lambda *_: None) if args.quiet else print)
    print(f"OK: {len(result['otf1_packets_checked'])} OTF-1 packets valid; scenario consistent across repos")
    return 0


if __name__ == "__main__":
    sys.exit(main())
