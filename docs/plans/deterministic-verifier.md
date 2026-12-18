# Deterministic verification during a swarm run

**Proposed design** for `swarmh`, based on commit `a61b009`. The checkpoint command,
profile format and worker below are proposed interfaces.

Build **one independent verifier behind `EvaluatorPort`**. Give it a frozen set of
inputs and a versioned list of checks. Use it in two ways. A **checkpoint** answers
“How close are the published candidates to meeting the criteria?” while agents keep
working. A **decision evaluation** produces evidence that the existing decision
protocol can use. The gateway chooses where the result goes. A check author never
needs to know which operation invoked the check.

## What an operator sees

Assume the objective requires a machine-readable result containing an answer.
With a verifier configured, an operator could run these commands while the swarm works.

```bash
swarmh evaluation.checkpoint --run r7
# Returns immediately with eval_id=eval_r7_0003 and status=pending
swarmh evaluation.show --run r7 --eval-id eval_r7_0003
```

A client could display the result like this.

```text
Checkpoint at event 114 · peer_review · criteria v2 · answer v1
3 published candidates · 2 checked · 1 passed all required checks

A r4   2/2 pass    result.json is valid and contains an answer
B r2   1/2 pass    result.json is missing the key "answer"
C r1   unchecked   no immutable artifact published

Since the previous checkpoint, B improved from 0/2 to 1/2.
```

If B publishes r3 during the check, keep the r2 findings and label them
“superseded by r3”. Show r3 as unchecked. If nothing has been published, show the
phase, active agent and hypothesis counts, and “waiting for first candidate”.
These are facts from the run at the request sequence. Count a candidate as passing
only when it passes every required check. Combining successful checks from different
candidates could suggest a solution exists when none of them passes alone.
Passing these two example checks says nothing about the answer’s correctness.

When A and B are ready for a decision, request fresh evidence for those two
candidates. Even a perfect checkpoint cannot be promoted to decision evidence.

```bash
swarmh evaluation.request --run r7 --category artifact --candidate-ids '["A","B"]'
```

## Why the two operations need different events

The [evaluation gateway](../../src/swarmh/core/planes/evaluation/gateway.py)
already resolves evaluators, checks producer identity, records revisions and dispatches
results. The [local daemon](../../src/swarmh/core/daemon/serve.py) registers the
document evaluator and, in fake sessions, a fake evaluator. A separate
[shell adapter](../../src/swarmh/adapters/evaluator_shell/adapter.py) demonstrates
clean-room checks. Keep all three usable.

Sending an ordinary evaluation just to inspect progress has observable effects today.

- [Run state](../../src/swarmh/core/kernel/projections.py) moves from `running` to
  `evaluating`. [Emergent coordination](../../src/swarmh/plugins/interaction/coordination.py)
  can end a phase on an agent's evaluation request, even at pending approval.
- The [rule table](../../src/swarmh/plugins/policy/rule_table.py) can request a
  decision on artifact completion. The [static policy](../../src/swarmh/plugins/policy/static.py)
  may be waiting for a different evaluation to complete.
- The [learning registry](../../src/swarmh/core/learning/registry.py) derives scores
  from `evaluation.completed`. Repeated ordinary evaluations could change what later runs learn.

Separate events keep observations out of these workflows. A dedicated primitive
also lets operators grant permission to inspect progress independently of
permission to initiate a decision evaluation.

| Contract | Checkpoint | Decision evaluation |
| --- | --- | --- |
| Public command | New `evaluation.checkpoint` | Existing `evaluation.request` with `category=artifact` |
| Committed request event | `evaluation.checkpoint.requested` | `evaluation.requested` |
| Normal result event | `evaluation.checkpoint.completed` | `evaluation.completed` |
| Projection | New `evaluation.checkpoints[eval_id]` | Existing `evaluation.requests` and `evaluation.results` |
| Run effects | No lifecycle transition, phase exit, decision, score in the ledger or change to `latest_eval_id` | Existing evaluation lifecycle and policy reactions |

After bus authorization, both commands use the same gateway to bind inputs,
execute checks and validate results. Extend `evaluation.show` to return status
and result by ID for either, plus a separate `latest_checkpoint_id` on overview.
Order checkpoints by request sequence so a slow older job cannot replace a newer
observation. Preserve the existing result fields for old clients.

## Keep the verifier independently testable

```mermaid
sequenceDiagram
    participant C as Client or policy
    participant B as CommandBus
    participant G as EvaluationGateway
    participant S as KernelScheduler
    participant W as Worker
    participant V as EvaluatorPort
    C->>B: Request a checkpoint or decision evaluation
    B->>G: Validate and bind input references
    G-->>B: Request event and evaluation ID
    B->>S: Deliver committed event
    S->>W: Enqueue immutable request
    B-->>C: Evaluation ID
    W->>V: evaluate(request)
    V-->>W: EvaluationResult
    W->>G: Return result to coordinator
    G->>B: Internal completion as evaluator_service
    B->>G: Validate against pending request
    G-->>B: Result event for this purpose
    B-->>C: Committed event via subscription
```

The proposed layout fits the [existing module boundaries](../architecture/module-map.md).
Paths are relative to `src/swarmh/`.

| Component | Responsibility |
| --- | --- |
| `adapters/evaluator_deterministic/engine/` | Standalone, standard-library-only package. Immutable input and result types, profile validation, check registry, aggregation and canonical encoding. No imports from the harness, filesystem reads, environment access or clock. |
| `adapters/evaluator_deterministic/adapter.py` | Implement [`EvaluatorPort`](../../src/swarmh/core/domain/ports.py). Translate `EvaluationRequest` into engine input, prepare the clean room through an injected snapshot reader, run the engine in an isolated subprocess and translate the report into `EvaluationResult`. |
| `core/domain/` | Shared request binding, snapshot reader protocol, event schemas and pure rules for evidence eligibility. Keep check names and task parameters private to the verifier. |
| `core/planes/evaluation/` | Gateway and job coordination. Own request identity, pending state via projections, freshness checks and completion via the bus. |
| `core/daemon/{serve,runtime,recovery}.py` | Register `eval:deterministic` in `_build_evaluators`, inject the reader and bounded executor, resume pending work and close workers on shutdown. Preserve existing defaults. |

A narrow `SnapshotReader` exposes a bounded manifest of changes and byte reads at
a recorded commit. Implement it on the Git and fake workspace adapters. The current
`WorkspacePort.read_file` returns text and cannot describe deletions or file modes.
Inject the interface at composition time. The verifier never imports the workspace
or shell adapters, calls another plane, or receives bus credentials. Enforce the
new leaf in [`.importlinter`](../../.importlinter) and test the engine's independence.

## How to add the first task

Start with data. Put a small versioned profile in the existing `evaluators` list
passed from [run configuration](../../src/swarmh/sdk/run_config.py) through
`config.propose` and `evaluation.configure`. This example uses JSON so the same
objects work in a launch file or a test fixture.

```json
{
  "decision": "truth_wins",
  "evaluators": [
    {
      "evaluator_id": "eval:deterministic",
      "usage": "both",
      "profile": {
        "id": "answer",
        "version": 1,
        "allowed_paths": ["result.json"],
        "checks": [
          {"id": "format", "kind": "json.valid", "path": "result.json"},
          {"id": "answer", "kind": "json.has_key", "path": "result.json", "key": "answer"}
        ]
      }
    }
  ]
}
```

The example opts into both operations and explicitly selects `truth_wins`.
Today, adding an evaluator sets the default decision protocol to `best_of_n`
and can change the default policy rules. For observation alone, set
`"usage": "checkpoints_only"` and keep the original decision configuration. Exclude
such entries from launch-time decision validation, default rule selection and
decision evaluator lookup, including explicit ID overrides. Preserve existing
behavior for legacy entries. Initially allow one deterministic profile per run
and require an explicit `usage` on that profile. With `both`, make it the sole
decision evaluator for the run so a weaker alternative cannot satisfy the gate.

All checks are required in the first version. With `{}` the format check passes
and the answer check fails. With `{"answer": 42}` both pass. To require a particular value,
add a comparison against an approved reference. For a different output format,
replace this profile. Nothing in the gateway assumes JSON artifacts.

**Adding a check kind** means implementing one pure function, registering its
parameter validator and implementation version, and adding fixtures. For example,
a `csv.unique_column` check would take a path and column name, then return the
duplicate row numbers as evidence. Put it in `engine/checks/csv.py` and add
one entry in `engine/registry.py`. Leave the gateway, CLI and policies untouched.

```python
# Illustrative engine interface. Inputs and outputs are immutable values.
class Check(Protocol):
    def __call__(self, snapshot: Snapshot, spec: CheckSpec) -> Finding: ...

def verify(snapshot: Snapshot, profile: Profile, registry: Registry) -> Report: ...
```

`Snapshot` exposes only declared paths and bytes. `CheckSpec` contains the validated
parameters for one check. A `Finding` holds a check ID, `pass | fail | error`,
a stable reason code and bounded evidence such as a path or row. The engine
evaluates every check in ID order. It derives counts from the findings so a
check cannot declare a candidate accepted. A missing required file in a valid snapshot
is a failure. A missing snapshot, timeout or broken verifier is an inability to
assess. Keep those conditions visible separately.

Validate the profile before `evaluation.configured` commits, using a pure validator
supplied by the adapter. Reject empty lists, duplicate IDs, unknown kinds, invalid
parameters, paths outside the allowed set and unsupported versions. Pin resolved
defaults, engine and check versions, protected paths, limits and reference digests
in the approved configuration. Apply the existing evaluation lock and approval
rules. Requests can select candidates, never supply code, paths, alternate criteria
or weaker checks. Only trusted, installed check implementations can run.

## From request to reproducible evidence

### 1. Bind the input in the command handler

Resolve the configured profile and approved objective revision from the same
projection snapshot. Fail closed on missing configuration or a mismatched
`criteria_revision`. A checkpoint always uses the configured deterministic
profile. The gateway must enforce its `usage` even when a caller names a
registered evaluator directly. Registering an adapter alone grants no run
permission to use it.

For either command, default to all published candidates in stable ID order.
Allow an explicit `candidate_ids` subset and label its scope in the report.
Reject unknown IDs. Commit the following binding with the request, before any I/O.

- Run-scoped `eval_id`, purpose, category, phase, approved criteria revision,
  evaluator ID and version, and resolved profile digest with its immutable config reference.
- Base SHA when available. For each candidate, record ID, revision, original
  author, publisher, publication sequence, tree ID and commit. Read publication
  fields from the **exact revision entry** in
  [the candidate projection](../../src/swarmh/core/kernel/projections.py). The
  top-level record can carry a previous commit forward if the new revision omitted it.
- For checkpoints, the phase and run counters shown in the response. The committed
  request event's sequence becomes `at_seq`. Record completion sequence separately.

Use the [existing tree hand-off](../architecture/workspace-and-git-forest.md)
for the first implementation. Publish with `tree_id` after `tree.commit` so
`candidate.publish` binds the recorded head. Never follow a moving branch or read
a live `artifact_ref` path. Require a recorded tree ID and its validated commit
for tree-backed evidence. For runs without a workspace forest, a later provider
can bind a content-addressed blob **at publication**. Until then, report unbound
revisions as unchecked. An empty or unbound decision batch cannot qualify.
In the example, publish C with a snapshot or explicitly target A and B.
If a checkpoint has no checkable inputs, complete it with counts and reasons
without starting a subprocess.

### 2. Run outside the scheduler

Today `EvaluationGateway.execute_request_event` calls `adapter.evaluate` inline
and constructs history from the current projection. For this adapter, enqueue only
the committed binding from the scheduler callback. Return the ID without waiting
for a worker. Queue completions back to the daemon for serialized bus dispatch.
Keep a synchronous executor fake for tests. Pass the binding through a typed,
versioned entry in `EvaluationRequest.metadata`. Workers must never select
“latest” again.

Prepare a fresh clean room per candidate as specified in
[the evaluation architecture](../../arch_summary.md#12-evaluation-plane). Start from the
pinned base, apply allowed changes including deletions, detect protected changes
and restore protected inputs from the base. Reject traversal, symlink escapes
and unsupported file types. A protected edit or deletion vetoes a pass, even if
the restored tests pass. Exclude secrets, network access and mutable dependencies.
Limit input bytes, subprocess time, memory and output. The first checks only parse
data. Executing candidate code would require a separately isolated runner.

For each candidate, hash a canonical manifest of sorted paths, file modes and
byte digests, including the base and trusted inputs. Use SHA-256 for all digests. Encode the
manifest and resolved profile as sorted-key UTF-8 JSON with fixed separators
and no non-finite numbers.
Include protected change records in the input digest, since restoring those
files can make two different submissions byte-identical. With the same input
and profile digests, completed checks must yield identical ordered findings and
verdicts. Keep job IDs, elapsed time, transient errors and log paths outside
that comparison. Replay folds the saved events without invoking a verifier.

### 3. Record the outcome through the gateway

Reuse the internal `evaluation.completed` **command**, restricted to
`service:evaluator_service`. Its handler selects the **event** from the stored
request purpose and validated outcome. Extend the command schema with
optional binding digest, outcome and error fields. For this adapter require
a matching pending request. Verify run, ID, category, version, candidate set,
sequence and digest of the stored binding. Record actual input digests separately.
Recheck [producer independence](../adr/0007-control-evaluation-planes-scheduler-and-truth-firewall.md)
against the roster, original author and revision publisher, including agent aliases,
at admission, execution and completion. Reject forged or mismatched results.

For a checkpoint, record `evaluation.checkpoint.completed` with a status of
`complete`, `partial`, `waiting` or `error`. Include per-candidate findings
and counts of unavailable or errored candidates. Store checkpoint reports
exclusively in `evaluation.checkpoints`.
Compare successive observations only for the same scope, criteria, profile and
candidate identity. A new candidate has no prior score. Display both the original
snapshot and any revisions that have changed since it was taken.

For a complete decision evaluation, translate the report into the existing
artifact shape. A request targeting B alone would produce these fields.

```json
{
  "constraints_satisfied": {"B": false},
  "scores": {"B": {"composite": 0.5}},
  "protected_path_violations": {},
  "findings": {"B": [
    {"id": "answer", "status": "fail", "code": "missing_key", "path": "result.json"},
    {"id": "format", "status": "pass", "code": "valid_json"}
  ]}
}
```

Compute `composite` as passed checks divided by required checks. Only a nonempty
set of all passes with zero protected violations yields `constraints_satisfied=true`.
Persist input and profile digests alongside the findings. Explicitly map
`EvaluationResult.protected_path_violations` into the artifact because the current
gateway forwards only the artifact, process and recommendation fields. Cap details
and keep large sanitized evidence in `StoragePort` blobs referenced by digest.

**Applicability must be checked twice.** On completion, a changed target revision,
criteria, profile or phase makes a pending decision evaluation obsolete. Store it
as history using `evaluation.superseded`. Use `evaluation.failed` for an incomplete
batch or infrastructure error. Both close the pending request, restore `running`
only if still `evaluating`, and leave the last usable result untouched. Neither
emits the success event that triggers decisions. A valid failing verdict still
emits `evaluation.completed` so policy can react to a real failed check.

At decision and termination time, match evidence to the current candidate,
publication, criteria, profile and evaluator identity again. Share this pure
filter between decision plugin inputs, [`DecisionEngine`](../../src/swarmh/core/planes/control/decision_engine.py)
and [`LifecycleManager`](../../src/swarmh/core/planes/control/lifecycle_manager.py).
For `"usage": "both"`, select the newest applicable decision report **before** testing
its pass flag. Otherwise [the current lookup](../../src/swarmh/core/domain/decision.py)
can find an older pass after a newer failure. Require matching fields even where
legacy records omit them. Preserve the existing rules for other runs and decision
protocols. Choose `truth_wins` or `satisficing` when acceptance must require proof.
The verifier itself never accepts, terminates or revises a candidate.

## Triggering and recovering checks

- **On demand first.** Declare `evaluation.checkpoint` in
  [`primitives.yaml`](../../primitives.yaml) as a non-structural command with
  the same default rights and budget checks as `evaluation.request`. Honor per-run
  overrides. Accept it in an active run, including while a decision evaluation
  is pending. Surface it through the generated CLI and authorized MCP tools.
  A cockpit button uses the same primitive and event subscription.
- **Optional automation later.** A control policy may propose the same command
  after `candidate.published` or on a scheduler deadline. Debounce bursts, skip
  unchanged inputs and ignore checkpoint events as triggers. Keep process
  diagnostics separate. For a run-level check such as “has every active agent
  submitted a candidate?”, a later `category=process` evaluator can read a
  bounded trace ending at `at_seq`. Its findings cannot qualify an artifact.
- **Bound work.** Allow one pending checkpoint and one pending decision evaluation
  per run for this verifier. Coalesce checkpoints for the same phase, profile,
  criteria and publication set, ignoring new request IDs and timestamps. Return
  `busy` for a different concurrent checkpoint. Prioritize decisions in a bounded
  queue. If admission fails after commit, record an error so no job hangs.
  A failed or superseded decision request must release policy wait flags,
  including the static policy’s `eval_requested_for_step`. Report the reason
  and allow an explicit retry.
- **Recover from events.** Keep pending bindings in the projection. Allocate
  IDs across both request types from the highest ID recorded for the run.
  Follow [ADR 0015](../adr/0015-git-forest-two-step-tree-ops-and-cwd-rebind.md)
  in `RunRecovery`. Requeue unfinished work for surviving runs only, using the
  original inputs and versions. Missing inputs or versions produce a recorded
  error. Deduplicate terminal writes by run and evaluation ID. On termination
  cancel pending work, mark it cancelled in the fold and discard late replies.
  Forked runs inherit history only and must request their own pending work.

## Implementation order and proof

| Step | Change | Test that establishes the boundary |
| --- | --- | --- |
| 1. Engine | Build the profile validator, two example checks and pure report function. | Run fixtures without a daemon. Shuffle input order and repeat in a fresh process. Compare canonical report bytes and reject malformed profiles. |
| 2. Adapter | Add the snapshot reader, fake, isolated worker and daemon registration. | Run the [evaluator conformance suite](../../tests/contract/evaluator_conformance.py) plus Git fixtures for protected deletion, path escape and a head moving after publication. |
| 3. Checkpoint | Support `checkpoints_only`, add the primitive, events, projection, worker scheduling, recovery and `evaluation.show`. | Block a fake worker, publish r3, then release r2. Commands still flow, r2 is historical and no phase, decision, truth gate or ledger score changes. Test unchanged launch defaults, empty runs, duplicate delivery, timeouts and restart. |
| 4. Decision evidence | Enable `"usage": "both"`, wire `evaluation.request` and enforce applicability at both gates. | A checkpoint pass cannot authorize acceptance. A current decision pass can. Reconfigure criteria or publish again and acceptance fails. Verify that a newer failure supersedes a pass. |
| 5. Clients and compatibility | Add cockpit presentation and opt-in triggers after manual checks work. | Replay old and new logs from zero and a snapshot. Assert identical projections, no worker calls and unchanged fake, shell and document behavior. |

Before implementation, record the event and adapter boundaries in an ADR. Update
event schemas, projection serialization with empty defaults for legacy snapshots,
and architecture guards together. Regenerate surfaces with `task primitives:gen`
and run `task check`. The first useful milestone ends at step 3. At that point an operator
can inspect a live run without triggering a decision.
