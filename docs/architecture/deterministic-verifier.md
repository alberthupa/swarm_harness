# Deterministic verifier for live swarm runs

**Design proposal** for `swarmh` at `a61b009`. The checkpoint interface and verifier
configuration below are proposed additions.

Build a pure check engine behind the existing [`EvaluatorPort`](../../src/swarmh/core/domain/ports.py).
Ship **on-demand checkpoints** first. An operator can inspect a running swarm
without advancing the phase or starting a decision. Later, use the same checks
on a fresh snapshot to supply independent evidence to `truth_wins` or `satisficing`.
The verifier reports findings. Control policy decides when to act on them.

## What a checkpoint answers

Suppose three agents are producing a JSON deliverable. The operator wants to
see whether there are competing submissions and whether any one of them
meets all the stated requirements.

```bash
swarmh evaluation.checkpoint --run r7
# Returns immediately with eval_id=cp_114 and status=pending
swarmh evaluation.show --run r7 --eval-id cp_114
```

```text
Run r7   peer_review   through event 113   criteria v2   submission v1
Run check       2 distinct publishers, minimum 2 met
Artifacts       3 published, 2 checked, 1 passed all checks, 1 unavailable

Candidate       Revision   Checks   Finding
A               3          2/2      All required checks passed
B               2          1/2      items has 2 entries, expected 3
C               1          —        No immutable artifact on this revision

Since cp_82     B improved from 0/2 to 1/2. C is new.
```

Before the first publication the same command reports the phase, active agent
count, zero publishers and “waiting for submissions”. The run check already
has an answer. Artifact quality is still unknown. If B publishes revision 3
while the worker runs, show the finding against revision 2 and mark revision 3
unchecked. Never infer a percentage of the task completed from checks passed.

Compare observations only within the same run, scope, criteria and resolved
profile. Compare each candidate with its last observed revision. Count a
passing candidate only when **that candidate** passes every required check.
Two candidates passing complementary halves do not add up to a solution.

## Why a checkpoint needs a separate command

An ordinary [evaluation request](../../src/swarmh/core/planes/evaluation/gateway.py)
has consequences even before it finishes. The [run projection](../../src/swarmh/core/kernel/projections.py)
can enter `evaluating`, and [emergent coordination](../../src/swarmh/plugins/interaction/coordination.py)
can end a phase on an agent request. On completion, the default
[rule table](../../src/swarmh/plugins/policy/rule_table.py) can propose a decision,
the [static policy](../../src/swarmh/plugins/policy/static.py) can advance a waiting
step, and the [learning registry](../../src/swarmh/core/learning/registry.py) can
consume scores. Adding a display flag to the result would be too late.

| Contract | Observe progress | Supply decision evidence |
| --- | --- | --- |
| Command | New `evaluation.checkpoint` | Existing `evaluation.request` with `category=artifact` |
| Scope | Whole run plus current published revisions | Explicit candidate IDs or all current candidates |
| Request event | `evaluation.checkpoint.requested` | `evaluation.requested` |
| Normal terminal event | `evaluation.checkpoint.completed` | `evaluation.completed` |
| Storage in `EvaluationProjection` | New `checkpoints` and `latest_checkpoint_id` | Existing `requests`, `results` and `latest_eval_id` |
| Consumers | Operator, agents and subscribed views | Decision, control, lifecycle and learning |

Keep checkpoint events out of default policy triggers, phase exits, diagnostic
work counts, decision inputs and ledger scoring. Checkpoints never change
run status. A checkpoint pass cannot be promoted to decision evidence.
Keep existing [process diagnostics](control-and-evaluation-planes.md) for
continuous signals such as stagnation. Checkpoints answer explicit questions
about the state at a particular event.

## Module boundaries

```mermaid
flowchart LR
    C[CLI / cockpit / authorized agent / policy] --> B[CommandBus]
    B --> G[EvaluationGateway]
    G --> R[Committed request]
    R -->|scheduler enqueues| W[Bounded worker]
    W -->|EvaluatorPort| A[Deterministic adapter]
    A --> S[Snapshot reader]
    A --> V[Pure check engine]
    W -->|result| D[Daemon completion queue]
    D -->|evaluator_service| B
    G --> E[Committed result]
    E --> P[EvaluationProjection]
    P -->|evaluation.show| C
```

Use the [existing dependency rules](module-map.md). Paths below are relative
to `src/swarmh/`.

| Owner | Responsibility |
| --- | --- |
| `verifier/` | Standalone Python. Immutable values in `model.py`, check implementations in `checks/`, names and validators in `registry.py`, aggregation and canonical output in `verify.py`. No harness imports or I/O. |
| `adapters/evaluator_deterministic/adapter.py` | Implement `evaluate(EvaluationRequest) -> EvaluationResult`. Translate inputs, prepare a clean room, invoke the engine in an isolated subprocess and translate findings. |
| `core/domain/` | Define the immutable job binding, a narrow snapshot reader protocol and evidence eligibility rules. Keep check kinds and task parameters private to the engine. |
| `core/planes/evaluation/` | Admit work through the gateway, bind the snapshot, coordinate jobs and validate replies. Read other planes through projections. |
| `core/kernel/projections.py` | Fold request, completion and cancellation records. Add backward-compatible defaults to the domain projection codec. |
| `core/daemon/{serve,runtime,recovery}.py` | Register `eval:deterministic` in `_build_evaluators`, inject snapshot readers, a bounded executor and a completion queue, handle shutdown and recovery. |

The daemon wires the adapter to a reader implemented by the Git and fake
workspace adapters. The evaluator imports neither. Today `WorkspacePort.read_file`
returns text. A reader for reproducible artifacts also needs bounded byte
reads and a manifest of changes, modes and deletions between two commits.
Keep the document, shell and fake evaluators usable unchanged.

Put the engine at `swarmh.verifier` so importing it never initializes an
adapter. In [`.importlinter`](../../.importlinter), forbid the engine from
importing any other harness package. Only the deterministic adapter should
import the engine directly in production code. Add that adapter to the
independent leaves. Extend the [architecture tests](../../tests/arch/test_architecture_guards.py)
to reject I/O, clock access and randomness in the engine, and run its fixtures
in a fresh interpreter without loading the daemon or a workspace.

## How to describe the first task

Give each run a versioned **profile**. Start with one profile per run and a
small registry of trusted functions. For example, this fragment checks the
shape of a submission. It makes no claim about the correctness of its items.

```json
{
  "evaluators": [
    {
      "evaluator_id": "eval:deterministic",
      "usage": "checkpoints_only",
      "profile": {
        "id": "submission",
        "version": 1,
        "allowed_paths": ["result.json"],
        "run_checks": [
          {"id": "participation", "kind": "count.min", "field": "publishers", "min": 2}
        ],
        "artifact_checks": [
          {"id": "title", "kind": "json.nonempty_string", "path": "result.json", "key": "title"},
          {"id": "items", "kind": "json.array_length", "path": "result.json", "key": "items", "length": 3}
        ]
      }
    }
  ]
}
```

Run checks evaluate a small, versioned set of facts once per checkpoint.
Here `publishers` counts distinct agent IDs that published any revision through
the snapshot sequence. Artifact checks run independently for each candidate.
Allow a run-only profile for workflows without files. Run facts never contribute
to a candidate's acceptance.

```python
# Illustrative engine API. All arguments are immutable.
class Check(Protocol):
    def __call__(self, subject: Subject, params: Params) -> Finding: ...

def verify(subject: Subject, checks: tuple[CheckSpec, ...], registry: Registry) -> Report: ...
```

A subject contains either run facts or named file bytes and protected-path
violations. A finding contains a check ID, status, stable reason code and
bounded evidence such as a path, expected length and observed length.
The engine owns ordering and aggregation. A check has no way to approve a
candidate, request a retry or access a live run.

For example, B publishes `{"title":"Draft","items":["x","y"]}`. Both checks
read the same bytes. The title passes and the length check returns the
following finding. A client can render it without parsing a log message.

```json
{
  "check_id": "items",
  "status": "fail",
  "code": "length_mismatch",
  "evidence": {"path": "result.json", "key": "items", "expected": 3, "actual": 2}
}
```

| Change needed | Edit |
| --- | --- |
| Require five items instead of three | Change the profile and bump its version. |
| Validate unique invoice numbers in CSV | Add a pure function under `checks/csv.py`, register its parameter validator, scope and implementation version, and add passing and failing fixtures. |
| Read a new artifact store | Implement the snapshot reader and wire it in the daemon. Reuse the same checks. |
| Check after each publication | Change the trigger in policy. Keep the profile and engine unchanged. |

## From configuration to a recorded result

### 1. Approve the rules once

Use the existing `evaluators` field through `config.propose` and
`evaluation.configure`. Supply a pure validator from the adapter. Before
approval, resolve defaults and pin the engine, check versions, limits,
protected paths and trusted reference digests. Reject unknown versions,
duplicate IDs, invalid parameters, undeclared paths and empty profiles.
Revalidate at configuration time and honor the evaluation lock. A request
cannot override the approved rules, load a module or run a command.
Keep private reference data outside the profile and event stream. Expose
only approved feedback fields to participants.

One compatibility detail matters before enabling checkpoints. Today a
nonempty evaluator list can select `best_of_n` and change policy rules in
[`sdk/run_config.py`](../../src/swarmh/sdk/run_config.py). Exclude
`checkpoints_only` entries from **all** decision defaults, compatibility checks,
competition defaults and evaluator selection. Preserve legacy behavior for
old entries. In the gateway, enforce usage even on explicit evaluator IDs
and daemon fallbacks. Registration alone must never activate this verifier.

### 2. Capture one consistent snapshot

Declare `evaluation.checkpoint` in [`primitives.yaml`](../../primitives.yaml).
Use the same authority and budget checks as `evaluation.request`, with separate
per-run permissions. It writes an audited record and needs no structural
change. Allow it during `running` and `evaluating`. Extend read-only
`evaluation.show` to return pending or terminal records by ID, and expose
`latest_checkpoint_id` separately in the overview.

Inside the [command handler](command-bus.md), capture the following from the
same projection snapshot. Commit these values with the request before
doing any external work.

- **Identity** includes run ID, unique evaluation ID, purpose, phase, approved
  objective and criteria revision, evaluator ID and version, and a digest plus
  immutable reference to the resolved profile.
- **Observation** includes `through_seq = projections.at_seq` and the bounded
  run facts for checkpoints. Keep the request event sequence (`at_seq`) and
  completion sequence separate. In the example the request is event 114 and
  observes events through 113.
- **Artifacts** include the base commit and sorted candidate IDs with revision,
  publication sequence, original author, publisher and immutable source.
  Read the exact entry in [`CandidateRecord.revisions`](../../src/swarmh/core/kernel/projections.py).
  The top-level record can retain an earlier commit when a later revision
  omits it.

For managed workspaces, use [`tree.commit` followed by `candidate.publish` with
`tree_id`](workspace-and-git-forest.md). This binds the recorded head at
publication. Never follow a branch, a bare user-supplied commit or a mutable
`artifact_ref` path. Without a managed tree, run checks still work. Mark
unbound artifacts unavailable in the first release. To support them later, add a
publication step that saves bounded bytes via `StoragePort` and binds a
content digest to the revision. The reader verifies that digest on every load.

### 3. Run checks without blocking the swarm

Today `EvaluationGateway.execute_request_event` calls the evaluator inline
and builds history from current projections. For this adapter the scheduler
callback should only enqueue the committed job. Pass the frozen binding via
a versioned `EvaluationRequest.metadata` entry. A checkpoint coordinator
can issue one `process` call for run facts and one `artifact` call for all
bound candidates, skipping empty scopes and combining the replies under
one checkpoint ID. No worker reads live projections or holds bus credentials.

For each artifact, follow [the clean-room rules in §12](../../arch_summary.md#12-evaluation-plane).
Start from the pinned base, apply allowed changes including deletions,
record edits to protected paths and restore those paths from the base.
Any protected edit vetoes a pass. Reject traversal, symlinks and unsupported
file types. Give the worker only declared data, no secrets or network access.
Bound CPU, memory, wall time, input bytes and output size. The first release
parses data only. Running candidate code requires a separate sandbox design.

**Reproducibility contract.** Hash the resolved profile and each subject
separately with SHA-256. Encode metadata as UTF-8 JSON with sorted keys,
fixed separators and finite values. For files include sorted relative paths,
modes, byte digests, missing paths and protected changes. For run checks hash
the exact facts supplied to the engine. Evaluate checks in ID order using
pinned parser behavior. Hash the tuple of profile digest, subject kind and
subject digest to identify a verification. Identical keys must produce
byte-identical canonical findings and verdicts. Keep candidate IDs, revisions,
event sequences and job IDs in a separate record linking the report to the
publication. Two candidates with identical inputs can have the same report
while each still needs its own evidence. Keep timing and infrastructure
errors outside the canonical report.

### 4. Validate and publish findings

Return replies through the daemon to the existing internal
`evaluation.completed` **command** as `service:evaluator_service`. Extend its
schema with a binding digest, outcome and bounded error details. Use
`category=process` for the overall checkpoint and carry both sections in a
new `checkpoint` object. Reserve the top-level `artifact` field for decision
results. Keep these additions optional for legacy adapters. For new jobs
require an exact pending match on run, ID, request sequence, evaluator version,
profile and targets. Derive the **event** from the stored purpose. Reject
unknown or mismatched replies. Enforce [producer independence](../adr/0007-control-evaluation-planes-scheduler-and-truth-firewall.md)
at configuration, request, execution and completion, covering the roster,
original author, revision publisher and agent aliases.

| Condition | Checkpoint display | Decision path |
| --- | --- | --- |
| Requirement met or violated on valid input | `pass` or `fail` per check, with reasons | Completed evidence, including genuine failures |
| Required file absent in a valid snapshot | `fail` with the missing path | Constraint false |
| No publication or no immutable source | Waiting or unavailable, with counts | Reject empty or unbound target sets |
| Worker error, missing pinned object or timeout | Error on affected subjects, keep other findings | `evaluation.failed`, no usable evidence |
| Revision, criteria, profile or phase changed | Keep historical findings and identify changes | `evaluation.superseded`, no decision trigger |

Close checkpoints with a status of `complete`, `partial`, `waiting` or `error`.
A complete report can contain failing checks. Mark each changed target
individually at read time, even if it changed after completion.
Store counts, digests and bounded findings in the event. Keep larger sanitized
details in content-addressed blobs. Explicitly forward
`EvaluationResult.protected_path_violations` through the gateway and projection.
Today the completion mapping drops that field.

## Enabling acceptance later

Add `usage: both` only after checkpoint isolation is proven. Initially require
nonempty artifact checks, a single decision evaluator and an explicit
truth-based protocol for this mode. Request fresh evidence using, for example,
`swarmh evaluation.request --run r7 --category artifact --candidate-ids '["A","B"]'`.
Only the artifact checks run. The sample would produce these decision fields.

```json
{
  "constraints_satisfied": {"A": true, "B": false},
  "scores": {"A": {"composite": 1.0}, "B": {"composite": 0.5}}
}
```

Use the fraction of required checks passed as a descriptive score. A pass
requires every check to pass and zero protected violations. Only complete,
current batches emit `evaluation.completed`. Failure and supersession events
close the pending job, release the matching static policy wait and return
the run to `running` only if still `evaluating`. Allow an explicit retry.

Check freshness again when building decision plugin inputs, at `decision.result`
and at `run.terminate(accepted)`. Share a pure domain predicate across these
paths. For the new mode, find the newest decision request for this candidate
and current binding **before** testing whether it passed. A pending, failed
or superseded retry cannot expose an older pass. Require every binding field.
The [existing lookup](../../src/swarmh/core/domain/decision.py) searches for a
qualifying pass and tolerates missing revision data in legacy records. Retain
that behavior for legacy runs.

## Scheduling and recovery

- Start with manual triggers. Later a policy can propose the same command
  after `candidate.published` or on a scheduler deadline. Debounce bursts,
  skip unchanged facts and publications, and ignore checkpoint events.
- Allow one pending checkpoint per run alongside one decision evaluation.
  Coalesce identical pending observations by facts, publications, phase,
  criteria and profile. Return `busy` for conflicting requests. Put a bounded
  priority queue ahead of the worker pool, reserve capacity for decisions
  and record an error if enqueueing fails after commit.
- Use a separate checkpoint ID namespace. Order reports by request sequence.
  Deduplicate terminal writes by run and job ID. On termination cancel work
  in the projection, stop workers and discard late replies.
- [Replay](persistence-and-replay.md) folds saved events without invoking
  workers. During [live recovery](../adr/0013-crash-recovery-of-in-memory-runtime.md),
  scan the evaluation projection for requests without a terminal result.
  Requeue them for surviving runs using their original bindings. Record an
  error if pinned inputs or implementations are gone. Forks inherit
  historical observations only.

**Crash test.** Kill the daemon after enqueue and before the result commits.
The [bus](../../src/swarmh/core/kernel/bus.py) marks an outbox effect complete
when its dispatcher returns. With asynchronous workers that only proves
the queue accepted the job. The request remains pending in the projection
until the terminal event commits. Restart must recover that job even with
an empty outbox. Deliver the reply twice and assert one terminal event.

## Implementation sequence and acceptance tests

| Stage | What to ship | Proof |
| --- | --- | --- |
| 1. Engine | Profile validation, the three example checks and canonical reports | Run fixtures without the daemon. Shuffle input order and repeat in a fresh process. Compare canonical bytes. |
| 2. Live checkpoint | Gateway, run facts, bounded executor, projection, recovery, CLI and authorized MCP surface | Check before the first publication. Block a worker and confirm agents can still publish. Test timeout, restart, duplicate delivery, cancellation and old-log replay. |
| 3. Artifact snapshots | Fake and Git readers, clean room and per-revision findings | Run the [evaluator conformance kit](../../tests/contract/evaluator_conformance.py). Test protected deletions, moving heads, missing files, unbound revisions and publication during a check. |
| 4. Decision integration | Explicit opt-in, freshness checks and failure handling | A checkpoint pass cannot authorize acceptance. A fresh decision pass can. Publish again, change criteria or record a newer failure and verify that both acceptance gates refuse. |
| 5. Automation | Cockpit controls and optional policy triggers | Test burst coalescing and concurrent decisions. Compare a run with and without checkpoints under the same policy. |

**Release checkpoint support after stage 3.** Verify that adding the profile
and taking checkpoints leaves launch defaults, phase, policy, decision
evidence and ledger scores unchanged. Record the event contract in an ADR
before implementation. Update schemas and compatibility fixtures with each
stage, regenerate surfaces with `task primitives:gen` and run `task check`.
