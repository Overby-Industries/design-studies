# Fleet Integration

How the system repos fit together, and the contract between them. The
runnable proof is [`integration/run_scenario.py`](../../integration/run_scenario.py).

```mermaid
flowchart LR
    REG[space-reclamation\ndebris registry] -- "entry -> OTF-1 assignment" --> COORD
    NAV[satnav-swarm\nranging + conjunction screen] -- "OTF-1 location" --> NODES
    COORD[starlifter-os\nfleet coordinator] <-- "OTF-1 assignment / ack / status" --> NODES
    subgraph NODES[Nodes]
      MINER[miner-automation\nMinerPodFSM]
      DEPOT[outpost-core\ndepot / outpost]
      RECL[reclaimer pods]
    end
    RECL -- "OTF-1 event (capture)" --> DEPOT
    DEPOT -- "ADV-1 advisory-request\n(Tier 1 only)" --> RT[ai-roundtable]
    RT -- "ADV-1 recommendation\n(human approves)" --> COORD
```

## One wire format: OTF-1

Every packet between components is [OTF-1](https://github.com/Overby-Industries/telemetry-protocol).
No repo defines a competing format; each one either *produces* OTF-1 or
*consumes* it.

| Repo | Produces | Consumes |
|---|---|---|
| `space-reclamation` | `assignment` (from a registry entry) | `event` (feedstock + ODCI totals) |
| `satnav-swarm` | `location` object (the position half of `status`/`event`) | ranges, ephemeris |
| `outpost-core` | `status`, `ack`, ADV-1 requests | `assignment`, `event` |
| `miner-automation` | `status` (`MinerPodTelemetry.h`) | `assignment` (via `minerPodAckReason`) |
| `ai-roundtable` | ADV-1 recommendation | ADV-1 request |

## Two tiers, never mixed

From `starlifter-os/docs/ai-advisory-layer-draft.md`:

- **Tier 0** — time-critical hazards (imminent conjunction, containment
  failure, emergency docking). Deterministic code, no AI, no human approval
  in the loop. `satnav_swarm.screen_conjunctions` labels close approaches
  `tier0` / `tier1`; `outpost_core` treats priority 10 as Tier 0 and refuses
  to generate an advisory for it.
- **Tier 1** — deliberative decisions (equal-priority contention for a
  docking port, task prioritization). Sent to `ai-roundtable` as an ADV-1
  request. The request **always carries a `defaultChoice`** that applies if
  no human approves a recommendation by `decideBy`, so nothing blocks on the
  roundtable, and a recommendation is schema-locked to
  `requiresHumanApproval: true`.

## Gaps found while integrating

- OTF-1 `nodeType` has no `outpost`; the depot advertises as `refinery`
  (see `outpost-core/docs/otf1-gap.md`).
- OTF-1 `location` has no coordinates, only altitude/inclination/zone, so a
  position fix can be reported coarsely but not fully. Relative formation
  data (satnav-swarm's main output for a swarm) has no OTF-1 home yet.
- ai-roundtable's session engine (the `roundtable` Python package) consumes
  ADV-1 requests and is checked here, but only with scripted agents: it has
  never been run against a live LLM provider, its roles are first drafts, and
  its Jac walker is not yet type-checked (see ai-roundtable's README).
  Nothing yet carries a human's approval back to the requester.

## Running the scenario

Check out the repos side by side, then:

```
pip install jsonschema
python design-studies/integration/run_scenario.py
```

Needs siblings `outpost-core`, `satnav-swarm`, `space-reclamation`,
`ai-roundtable` and `telemetry-protocol`. Every packet it builds is checked
with telemetry-protocol's own validator (`tools/validate.py`), which holds
timestamps to OTF-1's rules (a real date and time, UTC year 0000 to 9999)
rather than only to the schema's string shape. ADV-1 timestamps, which ADV-1
defines as the same shape as OTF-1's, are held to the same rule.

What the scenario proves about the roundtable:

- A scripted session on the depot's own request produces a recommendation
  that passes ADV-1's checks and still requires human approval.
- A session with no valid votes produces no recommendation, so the request's
  `defaultChoice` stands.
- A request asked after its `decideBy` is refused, so a late roundtable
  cannot override the default.

### In CI

The workflow (`.github/workflows/integration.yml`) checks out each sibling's
branch of **the same name as the branch under test** when it exists, and its
default branch otherwise. So a change that spans repos -- say a new field in
`telemetry-protocol` plus the code that uses it -- is tested together, on
branches named alike, instead of failing until every other PR has merged. A
branch with no counterpart elsewhere, `main`, and the weekly run all test
against the siblings' default branches.

Merge order still matters once on `main`: the check on `main` runs against
the siblings' `main`, so merge the repos a change depends on before this one.
