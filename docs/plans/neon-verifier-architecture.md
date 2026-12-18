# Deterministic Verifier for `swarmh` — Modular Architecture & Implementation Design

**Status:** Architectural Design Proposal (target codebase: `swarm_harness`, commit `a61b009`)  
**Goal:** Introduce a generic, strictly independent, easily modifiable deterministic verifier module into `swarmh` that supports both **mid-run progress inspection (checkpoints)** and **authoritative decision gating**, without violating any existing hexagonal or event-sourcing invariants.

---

## 1. Executive Summary & Architectural Thesis

> **Design Thesis:** Build the deterministic verifier as a **standalone, pure-Python engine (`swarmh.verifier`)** with zero harness dependencies, wrapped by a **leaf hexagonal adapter (`swarmh.adapters.evaluator_deterministic`)** behind `EvaluatorPort`, and integrated into the Evaluation Plane via a **dual-purpose contract**:
>
> 1. **Mid-run Checkpoints (`evaluation.checkpoint`)** — non-blocking, side-effect-free probes that evaluate pinned run state to answer *"How is the overall run doing right now?"* without advancing phases, triggering decisions, or altering learning scores.
> 2. **Decision Evaluations (`evaluation.request`)** — authoritative evidence bound to exact candidate/criteria/profile digests that gates `truth_wins`, `satisficing`, and `run.terminate(accepted)`.

```text
  Pure Engine (standalone, I/O-free, extractable):
    verify(profile, pinned_subject, snapshot_view, check_registry) -> CanonicalReport

  Harness Role (event-sourced, bounded, auditable):
    bind immutable inputs -> schedule off-thread -> record committed evidence -> apply policy/decision rules
```

### How This Meets Every Requirement

| Requirement | Architectural Answer |
| --- | --- |
| **Generic first, ready for Task #1** | The harness owns generic mechanism (spec validation, pinning, scheduling, reporting, scoring, progress rollup). Task #1 is expressed purely as declarative data (a versioned profile of generic checks), or at most one small registered check function. |
| **Clean, independent module** | `src/swarmh/verifier/` imports **nothing** from `swarmh.core`, `plugins`, `adapters`, `sdk`, or `clients`, and performs **zero** I/O, clock reads, or randomness. Enforced by `.importlinter` + AST architecture guards. |
| **Easy to modify the module itself** | Five explicit internal seams (Check Registry, Spec Compiler, Scoring Policy, Snapshot Reader, Execution Runner) give every common change a single, obvious edit point with zero ripple into the harness. |
| **Mid-run triggering & run health view** | Dedicated `evaluation.checkpoint` primitive and `evaluation.checkpoint.*` events run asynchronously in a bounded worker pool, aggregate per-candidate and run-wide progress (including deltas and staleness markers), and never disrupt active agents, policies, or the run ledger. |

---

## 2. Grounded Analysis of Current `swarmh` (Commit `a61b009`)

### 2.1 Existing Foundations to Reuse (Do Not Duplicate)

`swarmh` already has strong evaluation scaffolding that this design plugs into directly:

- **Driven port & conformance kit:** `EvaluatorPort`, `EvaluationRequest`, `EvaluationResult` (`src/swarmh/core/domain/ports.py:135-218`) and `tests/contract/evaluator_conformance.py`.
- **Firewall rules:** `assert_independent_evaluator`, `is_protected_path`, `is_allowed_path`, `DEFAULT_PROTECTED_PATHS` (`src/swarmh/core/domain/evaluation.py`).
- **Evaluation gateway:** `EvaluationGateway` (`src/swarmh/core/planes/evaluation/gateway.py`) handling `evaluation.{configure,request,completed,show}` with service-principal restriction (`Actor(SERVICE, "evaluator_service")`).
- **Reference adapters:** `ShellEvaluatorAdapter` (`adapters/evaluator_shell/adapter.py`, clean-room overlay pattern) and `DocumentRulesEvaluator` (`adapters/evaluator_document/adapter.py`, ADR 0014). Keep existing adapters intact and backward-compatible.
- **Process diagnostics (separate concern):** `DiagnosticEngine` (`core/planes/evaluation/diagnostics.py`, ADR 0019) already monitors trace pathologies (`premature_convergence`, `stagnation`, etc.). Deterministic artifact verification complements it without replacing it.
- **Immutable tree hand-off:** `candidate.publish` (`core/planes/execution/shared_state.py:442-467`) already resolves `tree_id` to its recorded `tree_commit` head.
- **Executable architecture guards:** 17 `.importlinter` contracts + `tests/arch/test_architecture_guards.py` + `primitives.yaml` surface generation (`task primitives:gen`).

### 2.2 Concrete Gaps & Hazards Discovered in the Current Codebase

Before designing the integration, seven real hazards in the current implementation must be neutralized:

| # | Hazard / Gap in Current Code | Exact Location | Architectural Fix |
| --- | --- | --- | --- |
| **G1** | **Mid-run side-effect cascade:** Emitting `evaluation.requested` transitions `run_state.status` from `running` to `evaluating`, can terminate `emergent` phases, triggers `rule_table`'s `artifact_eval_to_decision`, interferes with `static`'s `eval_requested_for_step`, and feeds `learning/registry.py` scores. | `core/kernel/projections.py:156-163`, `plugins/interaction/coordination.py:503`, `plugins/policy/rule_table.py:93`, `plugins/policy/static.py:175`, `core/learning/registry.py` | Separate **checkpoint** primitive & events (`evaluation.checkpoint`, `evaluation.checkpoint.requested`, `evaluation.checkpoint.completed`) stored in `EvaluationProjection.checkpoints`, completely isolated from run lifecycle, policy decision triggers, `latest_eval_id`, and RSI ledger scoring. |
| **G2** | **Synchronous scheduler blocking:** `EvaluationGateway._on_event` invokes `adapter.evaluate(request)` inline inside the `KernelScheduler` drain loop. | `core/planes/evaluation/gateway.py:518,543-547` | Decouple execution into a **bounded background worker pool** (with synchronous fake executor for unit/integration tests) and serialize completions back onto `CommandBus` through the daemon runtime lock. |
| **G3** | **Ignored evaluator configs & launch-default side effects:** `_build_evaluators()` hardcodes `eval:document` (+ `eval:fake` in fake mode) and ignores `evaluation.configure` profiles; adding any evaluator in `sdk/run_config.py` silently flips the default decision protocol to `best_of_n`. | `core/daemon/serve.py:146-155`, `sdk/run_config.py:25,70-137` | Register `eval:deterministic` in `_build_evaluators()`, validate/pin profiles at `evaluation.configure` via a pure `EvaluatorConfigValidator` hook, and add explicit `usage: "checkpoints_only" \| "decision_only" \| "both"` so `checkpoints_only` never alters default decision protocols or rule tables. |
| **G4** | **No binary/manifest snapshot read port:** `WorkspacePort.read_file` returns decoded `str` only and cannot list files, file modes, or deletions; `CleanRoomContext` only accepts host directories. | `core/domain/ports.py:325`, `core/planes/evaluation/gateway.py:68` | Add a narrow `SnapshotReader` domain port (`manifest(run_id, ref)` + `read_bytes(run_id, ref, path)`) implemented on `GitWorkspaceAdapter` and `FakeWorkspaceAdapter`, plus optional non-git fallback readers, injected at composition time. |
| **G5** | **Evidence freshness & dropped violation bugs:** (a) `find_verified_independent_evaluation` filters `constraints_satisfied is True` *before* selecting max `at_seq`, so an older pass can beat a newer failure for the same revision; (b) `gateway.py:520` drops `EvaluationResult.protected_path_violations` unless embedded in `artifact`; (c) `gateway.py:485` reads candidate history at execution time rather than binding at request commit time. | `core/domain/decision.py:84-161`, `core/planes/evaluation/gateway.py:479-526` | Bind exact candidate revision, publisher, `tree_id`, and `tree_commit` at request commit time; persist `protected_path_violations` inside `artifact` and enforce zero violations for pass; fix shared eligibility filter to select the **newest** applicable non-stale decision evaluation *before* checking `constraints_satisfied is True`. |
| **G6** | **Incomplete producer firewall coverage:** `assert_independent_evaluator` checks original `author_id`, but revision `published_by` (e.g., synthesis/co-authored revisions) and roster IDs should also be checked consistently across configure, request, execution, and completion. | `core/domain/evaluation.py:67-89`, `gateway.py:211,295,389` | Check evaluator ID against roster IDs, original `author_id`, and exact revision `published_by` (including `agent:<id>` aliases) at all four checkpoints. |
| **G7** | **No crash recovery for pending evaluations:** `RunRecovery` resumes health checks, tree ops, approvals, and pending decisions, but not pending evaluations/checkpoints. | `core/daemon/recovery.py:295-312` | Persist pending request bindings in `EvaluationProjection` and resume unfinished jobs in `RunRecovery` for surviving runs only; cancel in-flight jobs on `run.terminated`; never copy pending jobs on `run.fork`. |

---

## 3. High-Level Modular Architecture & Dependency Boundaries

The architecture is organized into **three cleanly separated layers** so the verifier module stays completely decoupled from `swarmh` internals while fitting naturally into `swarmh`'s hexagonal architecture.

```mermaid
flowchart TB
    subgraph Clients["Stateless Clients (sdk only)"]
        CLI["CLI: swarmh evaluation.checkpoint / show"]
        MCP["MCP Tools: evaluation_checkpoint / show"]
        WEB["Web Cockpit (WS + Progress Panel)"]
    end

    subgraph Core["swarmh Core (Hexagonal + Event-Sourced)"]
        API["core.api (ControlGateway / McpMapping)"]
        BUS["core.kernel (CommandBus, EventLog, Projections, KernelScheduler)"]
        EVAL["core.planes.evaluation (EvaluationGateway, JobCoordinator, ProgressView)"]
        CTRL["core.planes.control (DecisionEngine, LifecycleManager, PolicyEngine)"]
        DOM["core.domain (EvaluatorPort, SnapshotReader, EvaluatorConfigValidator, Eligibility Rules)"]
    end

    subgraph Adapter["Layer 2: Concrete Adapter Leaf (adapters/)"]
        DET["adapters.evaluator_deterministic\n- DeterministicVerifierAdapter (EvaluatorPort)\n- CleanRoomBuilder + SnapshotAdapters\n- ExecutionRunners (Subprocess / InProcess)\n- Content-Addressed Cache (optional)"]
    end

    subgraph Engine["Layer 1: Independent Pure Module (swarmh.verifier)"]
        VER["swarmh.verifier (stdlib-only, ZERO swarmh imports, ZERO I/O)\n- model.py (Profile, CheckSpec, Finding, CanonicalReport)\n- spec.py (validate, normalize, pin versions, SHA-256 digest)\n- registry.py (CheckHandler registry)\n- checks/ (file, json, text, csv, markdown, ...)\n- scoring.py (verdict & integer basis-point policies)\n- engine.py (pure verify() orchestrator)\n- progress.py (pure scoreboard & checkpoint delta rollup)\n- canonical.py (canonical JSON + SHA-256)"]
    end

    subgraph Daemon["Composition Root (core.daemon)"]
        ROOT["serve.py / runtime.py / recovery.py\n(wires SnapshotReader, WorkerPool, eval:deterministic)"]
    end

    Clients --> API --> BUS
    BUS <--> EVAL
    BUS <--> CTRL
    EVAL --> DOM
    CTRL --> DOM
    DET --> DOM
    DET --> VER
    ROOT --> EVAL
    ROOT --> DET
```

### 3.1 Package Layout (`src/swarmh/`)

```text
src/swarmh/
├── verifier/                               # LAYER 1: Standalone Pure Verifier Module
│   ├── __init__.py                         # Public API surface (verify, compile_profile, CheckRegistry, ...)
│   ├── canonical.py                        # Canonical JSON (sorted keys, UTF-8, no NaN/Inf) + SHA-256
│   ├── model.py                            # Frozen dataclasses: VerificationProfile, CheckSpec, Finding,
│   │                                       #   SubjectDescriptor, CanonicalReport, ProgressSummary
│   ├── ports.py                            # Pure internal protocols: SnapshotView, CheckHandler,
│   │                                       #   ScoringPolicy, CommandExecutor (optional)
│   ├── spec.py                             # Schema validation, default normalization, version pinning, spec_digest
│   ├── registry.py                         # CheckRegistry (built-in registration + custom injection)
│   ├── scoring.py                          # Built-in scoring/verdict policies (all_required, weighted_threshold)
│   ├── engine.py                           # Pure verify(): deterministic check ordering, limit enforcement,
│   │                                       #   verdict derivation, canonical report assembly
│   ├── progress.py                         # Pure run-health aggregation: scoreboard, staleness labeling,
│   │                                       #   checkpoint-to-checkpoint delta computation
│   └── checks/                             # Modular check-kind implementations (1 domain per file)
│       ├── __init__.py
│       ├── filesystem.py                   # file.exists, file.non_empty, file.max_bytes, file.hash_match
│       ├── json_checks.py                  # json.valid, json.has_key, json.value_equals, json.schema_subset
│       ├── text_checks.py                  # text.contains, text.regex_match, text.line_count
│       ├── markdown_checks.py              # markdown.required_headings, markdown.no_empty_sections
│       └── tabular_checks.py               # csv.headers, csv.row_count, csv.unique_column
│
├── adapters/evaluator_deterministic/       # LAYER 2: Hexagonal Leaf Adapter (All OS/Subprocess I/O)
│   ├── __init__.py
│   ├── adapter.py                          # DeterministicVerifierAdapter(EvaluatorPort, EvaluatorConfigValidator)
│   ├── clean_room.py                       # Clean-room assembly from SnapshotReader, protected-path firewall,
│   │                                       #   path-escape / symlink / special-file rejection, input_digest
│   ├── runners.py                          # ExecutionRunner protocol: SubprocessRunner (default), InProcessRunner
│   ├── worker_entry.py                     # Minimal `python -m ...` subprocess entrypoint (stdin JSON -> stdout JSON)
│   ├── snapshots.py                        # SnapshotView adapters: SnapshotReaderView (git/fake), ReadOnlyDirView
│   └── cache.py                            # Optional content-addressed report cache keyed by verification_key
│
├── core/domain/                            # LAYER 3a: Minimal Additive Domain Contracts
│   ├── ports.py                            # Add SnapshotReader, SnapshotEntry, EvaluatorConfigValidator protocols
│   ├── evaluation.py                       # Extend assert_independent_evaluator (publisher + aliases);
│   │                                       #   add shared pure evidence-eligibility filter
│   ├── decision.py                         # Fix find_verified_independent_evaluation (newest-first!)
│   ├── projections.py                      # Extend EvaluationProjection (checkpoints, latest_checkpoint_id,
│   │                                       #   pending_checkpoints, legacy-safe from_dict defaults)
│   └── event_schemas.py                    # Schemas for evaluation.checkpoint.{requested,completed},
│                                           #   evaluation.{failed,superseded}
│
├── core/planes/evaluation/                 # LAYER 3b: Evaluation Plane Integration
│   ├── gateway.py                          # Handle evaluation.checkpoint, config validation hook, commit-time
│   │                                       #   binding, async dispatch, double applicability check, extended show
│   ├── coordinator.py                      # Bounded ThreadPoolExecutor worker queue, coalescing, priority
│   │                                       #   (decision > checkpoint), cancellation on terminate
│   └── progress_bridge.py                  # Thin projection -> swarmh.verifier.progress input mapper (or pure helper)
│
└── core/daemon/                            # LAYER 3c: Composition Root Wiring
    ├── serve.py                            # Register eval:deterministic with SnapshotReader + coordinator
    ├── runtime.py                          # Wire EvaluationCoordinator lifecycle & graceful shutdown
    └── recovery.py                         # Re-enqueue pending evaluations/checkpoints for surviving runs
```

### 3.2 Enforced Architectural Contracts (`.importlinter` + AST Guards)

Add explicit executable guards so independence cannot erode over time:

1. **New `.importlinter` contract `verifier-is-standalone`** (`type = forbidden`):
   - `source_modules`: `swarmh.verifier`
   - `forbidden_modules`: `swarmh.core`, `swarmh.plugins`, `swarmh.adapters`, `swarmh.clients`, `swarmh.presets`, `swarmh.sdk`, plus tech/nondeterministic stdlib & third-party modules (`subprocess`, `socket`, `sqlite3`, `urllib`, `http`, `fcntl`, `pty`, `yaml`, `random`, `time`, `datetime`, `os`, `shutil`, `tempfile`).
2. **Update `adapters-are-independent-leaves`**:
   - Add `swarmh.adapters.evaluator_deterministic` to the mutual-independence list so it can **never** import `workspace_git`, `evaluator_shell`, `evaluator_document`, or `storage_sqlite`.
3. **Update `adapters-import-only-domain`**:
   - `swarmh.adapters` may import `swarmh.core.domain` and `swarmh.verifier` (both are pure zero-dependency leaves; no `core.kernel`, `core.planes`, `core.daemon`, `plugins`, or `clients`).
4. **Update `tests/arch/test_architecture_guards.py`**:
   - Add an AST guard asserting `src/swarmh/verifier/` contains zero forbidden imports and zero direct file-open calls (`open`, `Path.read_bytes`, `Path.read_text`).
   - Add negative import-linter tests verifying that importing `swarmh.core.domain` from `swarmh.verifier` or importing `swarmh.adapters.workspace_git` from `swarmh.adapters.evaluator_deterministic` breaks `lint-imports`.

---

## 4. Internal Modularity: Making the Verifier Easy to Modify

A verifier is only truly clean if modifying *the verifier itself* is trivial, safe, and localized. The module is built around **five orthogonal extension seams**:

### Seam 1 — Check Registry (`verifier/registry.py` + `verifier/checks/*.py`)

Every check kind is a tiny, stateless, pure unit registered with:
- a namespaced `kind` string (e.g., `"json.has_key"`, `"csv.unique_column"`),
- an implementation `version` string (pinned into `verification_key` so behavior changes automatically invalidate caches and show up in provenance),
- a pure `validate_params(params)` function (called at `evaluation.configure` time so bad configs fail fast before a run even starts), and
- a pure `run(view: SnapshotView, spec: CheckSpec) -> Finding` callable.

```python
# src/swarmh/verifier/ports.py
class SnapshotView(Protocol):
    """Read-only, bounded view over allowed files of one pinned subject."""
    def list_paths(self) -> tuple[str, ...]: ...
    def exists(self, rel_path: str) -> bool: ...
    def stat_size(self, rel_path: str) -> int | None: ...
    def read_bytes(self, rel_path: str, *, max_bytes: int | None = None) -> bytes | None: ...
    def read_text(self, rel_path: str, *, encoding: str = "utf-8") -> str | None: ...

class CheckHandler(Protocol):
    kind: str
    version: str
    def validate_params(self, params: Mapping[str, Any]) -> Mapping[str, Any]: ...
    def evaluate(self, view: SnapshotView, spec: CheckSpec) -> Finding: ...
```

- **Extensibility:** Built-in checks register via `default_registry()`. Future external check packs can register via Python entry points (`swarmh.verifier.checks`) loaded exclusively by the composition root/adapter (trusted install-time code only — never agent-supplied).

### Seam 2 — Spec Compiler & Schema Evolution (`verifier/spec.py`)

Separates raw user config (YAML/JSON) from the frozen runtime `VerificationProfile`:
- Validates `schema_version`, unique check IDs, non-empty check list, known check kinds, parameter schemas, path rules (`allowed_paths` must never overlap `protected_paths`), and numeric limit bounds.
- Resolves all implicit defaults (limits, scoring policy, check versions, protected paths) into an explicit canonical structure and computes `spec_digest = sha256(canonical_json(normalized_profile))`.
- Any future profile schema change (`schema_version: 2`) adds one migration/parser branch in `spec.py` without breaking replay of v1 profiles.

### Seam 3 — Scoring & Verdict Policy (`verifier/scoring.py`)

Individual checks **never** declare a candidate accepted. They only emit `Finding(status="pass"|"fail"|"error", code=..., evidence=...)`. A pluggable `ScoringPolicy` computes `(verdict, score_bps, required_passed, required_total)` centrally:
- **Integer basis points (`0..10000`)** instead of floating-point arithmetic inside canonical reports, guaranteeing byte-identical canonical JSON across Python builds and architectures. (Mapped to `composite = score_bps / 10000.0` only at the `EvaluationResult.artifact["scores"]` boundary.)
- **Built-in v1 policies:**
  - `all_required` (default): `verdict = "pass"` iff `required_total > 0`, all required checks pass, zero errors, and zero protected-path violations; `score_bps = (10000 * required_passed) // required_total`.
  - `weighted_threshold` (easy v1.1 addition): weighted sum of checks in basis points, plus mandatory `required: true` hard gates and `pass_threshold_bps`.

### Seam 4 — Subject & Snapshot Abstraction (`core/domain/ports.py` + `adapter/snapshots.py`)

Decouples *where bytes come from* from *how checks inspect them*:

```python
# src/swarmh/core/domain/ports.py (additive domain port)
@dataclass(frozen=True, slots=True)
class SnapshotEntry:
    path: str          # normalized relative POSIX path
    mode: str          # e.g. "100644", "100755", "120000" (symlink -> rejected by clean room)
    size: int
    sha256: str        # hex content digest

@runtime_checkable
class SnapshotReader(Protocol):
    def manifest(self, run_id: RunId, ref: str) -> tuple[SnapshotEntry, ...]: ...
    def read_bytes(self, run_id: RunId, ref: str, path: str, *, max_bytes: int) -> bytes | None: ...
```

Supported subject kinds behind one uniform `SnapshotView`:

| Subject Source | Pinned Binding | Eligible for Mid-Run Checkpoint? | Eligible for `truth_wins` Decision Gate? |
| --- | --- | --- | --- |
| **Git Forest Candidate** (`tree_id` + `tree_commit`) | Immutable commit SHA recorded by `candidate.publish` | Yes | **Yes** (primary v1 path) |
| **Named Workspace Tree** (e.g., `integration` tree in `blackboard_collaboration`) | Tree head SHA pinned at `at_seq` | Yes | Yes (when configured as target) |
| **Content-Addressed Publication Blob** (future non-git hand-off) | Immutable blob digest pinned at `candidate.publish` | Yes | Yes (once blob hand-off ships) |
| **Read-Only Working Directory Snapshot** (opt-in fallback for non-forest runs) | Directory manifest hashed at execution start (`provenance: "unpinned_workdir"`) | **Yes** (clearly labeled as unpinned) | **No** (hard-blocked from `truth_wins` to prevent TOCTOU tampering) |

### Seam 5 — Execution Runner / Sandbox Strategy (`adapter/runners.py`)

Decouples *how the verifier executes* from the checks themselves:

```python
class ExecutionRunner(Protocol):
    name: str
    def env_fingerprint(self) -> str: ...
    def run(
        self,
        profile: VerificationProfile,
        clean_room_dir: Path,
        manifest: tuple[SnapshotEntry, ...],
        timeout_seconds: float,
    ) -> tuple[CanonicalReport, ExecutionTelemetry]: ...
```

- **`SubprocessRunner` (v1 production default):** Launches `python -I -m swarmh.adapters.evaluator_deterministic.worker_entry` in the clean-room directory with minimal sanitized env (`PATH`, `PYTHONNOUSERSITE=1`, `PYTHONDONTWRITEBYTECODE=1`, `LC_ALL=C.UTF-8`), hard wall-clock timeout, bounded stdout/stderr, JSON I/O over stdin/stdout, and optional best-effort POSIX resource limits (`RLIMIT_AS`, `RLIMIT_CPU`, `RLIMIT_FSIZE`, advertised in the runner's capability descriptor so cross-platform portability never blocks Phase 2).
- **`InProcessRunner` (fast test & trusted-pure mode):** Calls `swarmh.verifier.engine.verify()` directly in-process over an in-memory `SnapshotView` for sub-millisecond deterministic unit/integration tests.
- **Future `ContainerRunner` / opt-in `CommandCheckRunner`:** Can be added later as a new runner class without modifying `swarmh.verifier`, `EvaluationGateway`, or `CommandBus`.

### 4.1 Modification Playbook (Single Edit Point Guarantee)

| What you want to change | Edit ONLY here | Do NOT touch |
| --- | --- | --- |
| Add a new task using existing checks | Run config (`swarm.yaml` / `evaluation.configure`) | All Python code |
| Add a new deterministic check kind (e.g., `sql.valid`, `xml.xpath`) | 1 file in `verifier/checks/` + 1 line in `verifier/registry.py` + unit fixture | `engine.py`, adapter, gateway, CLI, policies, projections |
| Change how pass/fail or scores are aggregated | `verifier/scoring.py` (+ register policy name) | Checks, adapter, gateway, decision plugins |
| Swap or harden isolation (e.g., add container/bubblewrap runner) | `adapters/evaluator_deterministic/runners.py` + daemon config | `swarmh.verifier`, gateway, kernel |
| Support a new artifact source (e.g., blob store or S3) | `adapters/evaluator_deterministic/snapshots.py` + `SnapshotReader` impl | `swarmh.verifier`, checks, gateway |
| Add automated mid-run trigger rules | Control policy config (`rule_table` rules) | `swarmh.verifier`, adapter, gateway |

---

## 5. Data Contracts, Canonical Hashing & Anti-Gaming

### 5.1 Core Frozen Types (`swarmh/verifier/model.py`)

```python
@dataclass(frozen=True, slots=True)
class CheckSpec:
    id: str                              # unique within profile; checks execute in sorted(id) order
    kind: str                            # e.g. "json.valid", "json.has_key", "file.exists"
    params: Mapping[str, Any]            # validated, JSON-canonical parameters
    required: bool = True
    weight_bps: int = 0                  # used by weighted scoring policies
    visibility: str = "public"           # "public" | "operator_only" (held-out / anti-overfitting)

@dataclass(frozen=True, slots=True)
class VerificationProfile:
    schema_version: int                  # 1
    id: str                              # e.g. "answer_contract"
    version: int                         # integer profile version
    allowed_paths: tuple[str, ...]       # candidate-editable paths admitted to clean room
    protected_paths: tuple[str, ...]     # base-overlaid immutable paths (veto if touched)
    run_checks: tuple[CheckSpec, ...]    # evaluated once per checkpoint over bounded run facts (never gate-eligible)
    artifact_checks: tuple[CheckSpec, ...]  # evaluated independently per pinned candidate/tree, sorted by id
    scoring: Mapping[str, Any]           # {"policy": "all_required"}
    limits: Mapping[str, int | float]    # max_files, max_file_bytes, max_total_bytes, timeout_seconds
    engine_version: str                  # pinned at configure time
    check_versions: Mapping[str, str]    # kind -> pinned handler version
    spec_digest: str                     # SHA-256 of canonical profile excluding spec_digest

@dataclass(frozen=True, slots=True)
class Finding:
    check_id: str
    kind: str
    status: str                          # "pass" | "fail" | "error"
    code: str                            # stable machine code, e.g. "missing_key", "invalid_json"
    message: str                         # short deterministic human summary (bounded length)
    evidence: Mapping[str, Any]          # bounded canonical details (relative paths, keys, row nums)
    visibility: str = "public"

@dataclass(frozen=True, slots=True)
class CanonicalReport:
    """Strictly content-addressed report: identical verification_key => byte-identical JSON.

    Excludes candidate/run identity (`subject_id`, `subject_revision`, `eval_id`, `at_seq`),
    which live in `EvidenceEnvelope` so two distinct candidates with identical clean-room bytes
    produce identical `CanonicalReport` bytes and share cache hits safely.
    """
    schema_version: int                  # 1
    verification_key: str                # SHA-256 of canonical inputs + spec + versions + env_fp
    scope: str                           # "artifact" | "run"
    spec_id: str
    spec_version: int
    spec_digest: str
    input_digest: str                    # clean-room manifest digest (artifact) or run_facts_digest (run)
    verdict: str                         # "pass" | "fail" | "incomplete" | "error"
    score_bps: int                       # 0..10000 (artifact_checks only; run_checks never feed artifact scores)
    required_passed: int
    required_total: int
    findings: tuple[Finding, ...]        # sorted by check_id
    protected_path_violations: tuple[str, ...]

@dataclass(frozen=True, slots=True)
class EvidenceEnvelope:
    """Run/subject binding & non-canonical execution metadata wrapping a CanonicalReport."""
    eval_id: str
    run_id: str
    purpose: str                         # "checkpoint" | "decision"
    subject_id: str                      # candidate_id, tree_id, or "run"
    subject_revision: int | None
    requested_at_seq: int
    through_seq: int                     # observed truncation seq (distinct from requested_at_seq)
    report: CanonicalReport
    telemetry: Mapping[str, Any]         # elapsed_ms, worker_id, etc. (excluded from canonical digest)
```

### 5.2 Determinism & Reproducibility Contract

1. **Canonical Encoding (`verifier/canonical.py`):**
   - `json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")`.
   - All digests are lowercase hex SHA-256.
2. **Explicit Digests (`base_manifest_digest`, `protected_changes_digest`, `input_digest`):**
   - Compute three explicit SHA-256 digests:
     - `base_manifest_digest`: sorted manifest of `(rel_path, mode, size, content_sha256)` for the pinned `base_sha`.
     - `protected_changes_digest`: sorted canonical list of `(rel_path, change_kind: added|modified|deleted)` touching `protected_paths`.
     - `input_digest`: canonical hash of the assembled clean-room manifest + `base_manifest_digest` + `protected_changes_digest`.
   - *Why hash `protected_changes_digest` and `base_manifest_digest` explicitly?* Because clean-room assembly restores protected files from `base`, making a cheating candidate (that edited a protected file) byte-identical to a clean candidate in the restored tree. Including both digests explicitly guarantees distinct keys and full provenance!
3. **Verification Key (`verification_key`):**
   - For artifact evaluations: `sha256(canonical_json({scope: "artifact", spec_digest, base_manifest_digest, input_digest, protected_changes_digest, engine_version, check_versions, runner_env_fingerprint}))`.
   - For run-fact checkpoint evaluations: `sha256(canonical_json({scope: "run", spec_digest, run_facts_digest, engine_version, check_versions}))`, where `run_facts_digest` hashes the canonical bounded run facts observed through `through_seq` (distinct from request `at_seq`).
   - **Guarantee:** Two completed runs with identical `verification_key` MUST produce byte-identical `CanonicalReport` JSON (even across different candidates or runs, because `subject_id` and `subject_revision` live in `EvidenceEnvelope`, not `CanonicalReport`).
4. **Quarantining Non-Determinism & Scope Separation:**
   - Wall-clock timestamps, `eval_id`, `subject_id`, `subject_revision`, elapsed milliseconds, worker thread/PID, temp paths, and transient infra errors live strictly in `EvidenceEnvelope` / `ExecutionTelemetry` — **never** inside `CanonicalReport`.
   - `run_checks` produce a separate `run_report` section in checkpoints only and are **strictly excluded** from artifact `required_total`, `score_bps`, `constraints_satisfied`, and the `decision` gate path.
5. **Four-State Verdict Semantics:**
   - `pass`: valid pinned subject + `required_total > 0` + all required checks `pass` + zero `error`s + zero `protected_path_violations`. Only `pass` maps to `constraints_satisfied[subject_id] = True`.
   - `fail`: valid subject failed one or more required checks OR had a protected-path violation (even if checks pass on restored files!).
   - `incomplete`: subject missing, unbound (no recorded `tree_commit`), or empty run. Never treated as `pass`.
   - `error`: timeout, memory cap exceeded, malformed runner output, or unknown check error. Never treated as `pass`.

### 5.3 Visibility & Anti-Gaming Controls for Mid-Run Feedback

When a verifier runs mid-run, operators often want **both** actionable feedback for agents *and* protection against overfitting to hidden grading checks:
- Each `CheckSpec` has `visibility: "public" | "operator_only"` (default `"public"`).
- **Zero-leak storage & event boundary (covers ALL agent-readable paths — `evaluation.show`, MCP, snapshots, event streams, and replay):**
  - Detailed findings and evidence for `operator_only` checks are **never** written into the shared `evaluation.checkpoint.completed` / `evaluation.completed` event payload or agent-readable `EvaluationProjection` fields.
  - Instead, `operator_only` findings are persisted via `StoragePort.save_blob` under a deterministic internal key (`eval_private/<eval_id>.json`), while the shared committed event payload carries only `public` findings plus a digest-free aggregate count (`hidden_checks: {passed: 2, total: 3}` — **omitting `blob_ref` and raw digests** from agent-visible payloads so agents cannot probe or correlate private blobs).
  - Because `StoragePort` itself has no built-in ACL, `ControlGateway`, `evaluation.show`, MCP, and every blob-read endpoint strictly enforce principal checks (`ActorKind in {USER, OPERATOR}` only) before loading any `eval_private/*` blob. `swarm_agent` actors never see `operator_only` details, blob keys, or blob contents on any surface.
- **Anti-tampering at request time:** Callers of `evaluation.checkpoint` / `evaluation.request` can select `candidate_ids` or `target_tree`, but can **never** pass check code, alternate profiles, relaxed limits, or modified `protected_paths`. Only the approved config committed via `evaluation.configure` (guarded by the `evaluation` lock and approval mode) is trusted.

---

## 6. Mid-Run Triggering & Overall Run Health Architecture

### 6.1 Why Checkpoints and Decision Evaluations Must Be Separate Contracts

Reusing `evaluation.request` for mid-run checks breaks existing `swarmh` invariants (`projections.py:156`, `coordination.py:503`, `rule_table.py:93`, `static.py:175`, `learning/registry.py`). Therefore, **one engine and one gateway serve two explicitly distinct contracts**:

| Dimension | Mid-Run Checkpoint (`purpose="checkpoint"`) | Decision Evaluation (`purpose="decision"`) |
| --- | --- | --- |
| **Public Primitive** | New `evaluation.checkpoint` | Existing `evaluation.request` (`category="artifact"`) |
| **Committed Request Event** | `evaluation.checkpoint.requested` | `evaluation.requested` |
| **Terminal Result Events** | `evaluation.checkpoint.completed` (status: `complete \| partial \| waiting \| error \| cancelled`) | `evaluation.completed` (valid pass or valid fail), `evaluation.superseded`, `evaluation.failed` |
| **Projection Storage** | `EvaluationProjection.checkpoints[eval_id]` + `latest_checkpoint_id` | Existing `EvaluationProjection.requests` / `results` + `latest_eval_id` |
| **Run Lifecycle Effect** | **None** (`run_state.status` stays `running`) | Transitions `running -> evaluating -> running` |
| **Phase / Policy / Decision Effect** | **None** (never triggers `decision.request` or `emergent` phase exit) | Existing policy & decision triggers apply |
| **Learning / RSI Ledger Effect** | **None** (excluded from `learning/registry.py` score derivation) | Existing RSI evidence rules apply |
| **Truth-Wins Gate Eligibility** | **Never** (cannot be promoted to decision evidence) | Eligible iff non-stale, current revision/criteria/profile, `constraints_satisfied == True`, zero violations |

### 6.2 Non-Blocking Mid-Run Execution Sequence

```mermaid
sequenceDiagram
    participant A as Actor (Operator / Agent / Policy)
    participant B as CommandBus
    participant G as EvaluationGateway
    participant O as PendingEffect Outbox
    participant C as EvaluationCoordinator (EffectDispatcher + Worker Pool)
    participant V as DeterministicVerifierAdapter
    participant E as swarmh.verifier (Subprocess)
    participant Q as Daemon Serialized Completion Queue

    A->>B: evaluation.checkpoint(run_id, candidate_ids?, tree_id?)
    B->>G: _handle_checkpoint(ctx)
    Note over G: Validate usage, quota & firewall.<br/>Pin through_seq, run facts,<br/>profile digest, criteria_rev,<br/>candidate revisions + tree_commits.
    G-->>B: commit evaluation.checkpoint.requested + PendingEffectSpec("evaluation.execute")
    B-->>A: return {eval_id: "cp_...", status: "pending", at_seq, through_seq}

    B->>O: post-commit dispatch PendingEffect("evaluation.execute")
    O->>C: enqueue(immutable_binding, priority=CHECKPOINT)
    Note over O,C: Returns immediately;<br/>scheduler, timers, and agents stay unblocked!

    C->>V: evaluate(bound EvaluationRequest)
    V->>V: SnapshotReader -> clean room + digests
    V->>E: subprocess verify(profile, manifest)
    E-->>V: CanonicalReport + ExecutionTelemetry
    V-->>C: EvaluationResult (operator_only blobs persisted)

    C->>Q: push_completion(run_id, eval_id, result)
    Note over Q: Single thread-safe handoff;<br/>worker threads never call bus.dispatch directly!
    Q->>B: serialized internal evaluation.completed (actor=service:evaluator_service)
    B->>G: _handle_completed(ctx)
    Note over G: Re-verify pending binding digest<br/>& producer firewall.<br/>Route by purpose -> checkpoint event.
    G-->>B: commit evaluation.checkpoint.completed
    B-->>A: WebSocket / subscription event + evaluation.show
```

### 6.3 "How Overall Run Is Doing" — Progress & Trajectory View

A mid-run checkpoint evaluates two clean, non-overlapping layers — **run checks** (evaluated once against bounded run facts through `through_seq = projections.at_seq`, useful even before the first artifact is published) and **artifact checks** (evaluated independently per pinned candidate or workspace tree) — aggregated purely by `swarmh.verifier.progress.summarize_run_progress(...)`:

```text
Checkpoint cp_r7_0004 · at_seq=114 (through_seq=113) · phase=peer_review · criteria v2 · profile answer@v1
Run status: running · active agents: 3 · hypotheses: 4 · published candidates: 3
Run checks:    [participation] PASS (2 distinct publishers, min 2 met)
Artifacts:     2 checked · 1 passed all required · 1 failed · 1 unchecked · best score: 100.0%

Candidate  Rev   Freshness          Verdict     Checks   Score   Key Finding
---------  ----  -----------------  ----------  -------  ------  ----------------------------------------
cand-a     r4    current            PASS        3/3      100%    all checks passed
cand-b     r2    superseded by r3   FAIL        2/3       67%    [answer] missing_key: result.json "answer"
cand-c     r1    current            INCOMPLETE  0/3        0%    no pinned tree_commit published

Delta vs cp_r7_0002 (at_seq=82):
  cand-b: 1/3 (33%) -> 2/3 (67%)  [+1 check: format now passes]
  cand-a: new passing candidate   [3/3]
```

**Critical Rollup Invariants:**
1. **No cross-candidate cherry-picking:** Run-level "passing" counts candidates that individually pass *all* required artifact checks. Candidate A passing check 1 and Candidate B passing check 2 is **0 passing candidates**, never 2/2. Run checks never contribute to any candidate's decision acceptance.
2. **Staleness transparency without data loss:** If `cand-b` publishes `r3` while `r2` is being verified, keep `r2`'s checkpoint findings intact and annotate `freshness: "superseded_by_r3"` while showing `r3` as `unchecked`.
3. **Graceful empty/early runs:** If triggered before any candidate is published (or before any tree commit exists), run checks still execute against bounded run facts (phase, active agents, hypotheses, claims, distinct publishers), while artifact status reports `status: "waiting"` (`"waiting for first checkable artifact"`) without spawning an artifact subprocess.
4. **Scoped comparisons only:** Compute deltas only against the most recent earlier checkpoint sharing the same `(scope, criteria_revision, spec_digest)` and same `subject_id`. Never compare scores across different profiles or criteria revisions.
5. **Monotonic ordering:** Order `latest_checkpoint_id` by **`requested_at_seq`**, never completion time, so a slow older job cannot overwrite a newer checkpoint summary.

### 6.4 Trigger Modes, Quota, Coalescing & Backpressure

1. **Phase 1 (On-Demand First):**
   - **CLI:** `swarmh evaluation.checkpoint --run <id> [--candidate-ids ...] [--tree-id ...]` + `swarmh evaluation.show --run <id> [--eval-id ...] [--checkpoints]`.
   - **MCP:** Auto-generated `evaluation_checkpoint` and `evaluation_show` tools via `primitives.yaml` -> `task primitives:gen` (respecting `default_permissions` + per-run `permission_overrides`).
   - **Web Cockpit:** A *"Run Check"* button sending `evaluation.checkpoint` over the existing loopback WebSocket RPC and rendering the live scoreboard from `evaluation.checkpoint.completed` events.
2. **Phase 2 (Optional Opt-In Automation):**
   - Control policies (`rule_table`) can optionally propose `evaluation.checkpoint` on `candidate.published`, `tree.merged`, or periodic `deadline.reached` timers.
   - Guardrails: configurable debounce window, skip if the pinned `(spec_digest, run_facts_digest, subject_commits)` matches the latest completed checkpoint, and **hard rule** that `evaluation.checkpoint.*` events never trigger another checkpoint.
3. **Bounded Concurrency & Per-Run Quota (`EvaluationCoordinator` + `ResourceGovernor`):**
   - **Per-run checkpoint quota & rate limit:** Configure `max_checkpoints_per_run` and `min_checkpoint_interval_seconds` (checked in `ResourceGovernor` / gateway admission, with user/operator override option) so swarm agents cannot spam expensive checks in a loop.
   - **In-flight caps:** Per run, at most **1 pending checkpoint** and **1 pending decision evaluation** for `eval:deterministic`.
   - **Coalescing:** If an identical checkpoint request arrives (same phase, criteria, profile digest, run facts, and pinned subject set) while one is already pending, return the existing `eval_id` (`coalesced: true`) instead of launching duplicate work.
   - **Busy rejection:** If a *different* checkpoint is requested while one is already running, reject cleanly with `error_code: "checkpoint_busy"` (naming the active `eval_id`).
   - **Bounded Priority Queue & Thread-Safe Completion Handoff:** Place an explicit bounded `queue.PriorityQueue(maxsize=...)` ahead of a fixed worker thread pool (e.g., `2..4` workers), because `ThreadPoolExecutor(max_workers=...)` alone neither bounds queued submissions nor enforces priority. Queue items sort by `(priority, seq)` with `decision` (`priority=0`) ahead of `checkpoint` (`priority=1`), rejecting excess checkpoints cleanly with `error_code: "evaluator_queue_full"`. Worker threads **never** call `CommandBus.dispatch` directly; they push finished results into a single thread-safe daemon completion queue drained serially under `LocalSwarmd._runtime_lock`.

---

## 7. Configuration & First-Task Onboarding Path

### 7.1 Run Configuration Contract (`usage` Mode)

Add an explicit `usage` field to deterministic evaluator entries in `evaluators` (`swarm.yaml` / `swarm.json` / `evaluation.configure`):

- `"usage": "checkpoints_only"` — Enables mid-run verification & progress visibility only. **Excluded** from `sdk/run_config.py` default decision switching (keeps `majority` instead of flipping to `best_of_n`), excluded from default evaluation-before-decision rules, and rejected if targeted by `evaluation.request`.
- `"usage": "decision_only"` — Authoritative decision gates only; rejected for `evaluation.checkpoint`.
- `"usage": "both"` — Powers both mid-run checkpoints and authoritative decision gates. When `"both"` is active for `eval:deterministic`, disallow weaker fallback decision evaluators in the same run so the gate cannot be bypassed.

#### Example: Generic Day-1 Profile (Observation-Only First)

```json
{
  "interaction": "peer_review",
  "decision": "majority",
  "evaluators": [
    {
      "evaluator_id": "eval:deterministic",
      "usage": "checkpoints_only",
      "profile": {
        "schema_version": 1,
        "id": "generic_deliverable",
        "version": 1,
        "allowed_paths": ["output/**"],
        "protected_paths": ["tests/**", "eval/**", "benchmarks/**"],
        "scoring": { "policy": "all_required" },
        "limits": {
          "max_files": 200,
          "max_file_bytes": 2097152,
          "timeout_seconds": 15
        },
        "run_checks": [
          { "id": "00_participation", "kind": "run.min_publishers", "min": 2 }
        ],
        "artifact_checks": [
          { "id": "01_exists", "kind": "file.exists", "path": "output/result.json" },
          { "id": "02_valid_json", "kind": "json.valid", "path": "output/result.json" },
          { "id": "03_has_answer", "kind": "json.has_key", "path": "output/result.json", "key": "answer" }
        ]
      }
    }
  ]
}
```

Switching to strict truth-gated acceptance later requires changing only two lines in config: `"decision": "truth_wins"` and `"usage": "both"`.

### 7.2 Three Graduated Tiers for Your First Concrete Task

| Tier | When to use | What you write | Harness core changes |
| --- | --- | --- | --- |
| **Tier 0: Data-Only Profile** | Output is JSON, CSV, Markdown, text, or structured files with schema/format/invariant constraints | A JSON/YAML profile composing built-in checks (`file.*`, `json.*`, `csv.*`, `text.*`, `markdown.*`) | **Zero** |
| **Tier 1: One Pure Custom Check** | Your task has a domain-specific deterministic invariant (e.g., graph acyclicity, solver solution check, exact numeric tolerance against a pinned reference) | One ~25-line pure `CheckHandler` in `src/swarmh/verifier/checks/<task>.py` + register in `registry.py` + unit test | **Zero** |
| **Tier 2: Trusted External Command (Opt-In Later)** | Verification requires compiling/running an external tool or test runner against clean-room files | Enable an admin-configured `command.exec` check backed by `SubprocessRunner` (strict allowlist, no network, immutable protected tests) | **Zero** (already behind `ExecutionRunner`) |

---

## 8. Security, Truth-Wins Firewall, Replay & Crash Recovery

### 8.1 Defense-in-Depth Producer ≠ Evaluator & Clean-Room Firewall

1. **Identity firewall at 4 layers:** `evaluation.configure` (reject roster IDs), `evaluation.request`/`checkpoint` (reject roster IDs, original `author_id`, revision `published_by`, and `agent:<id>` aliases; log `evaluation.denied`), `DeterministicVerifierAdapter.evaluate` (adapter self-check), and internal `evaluation.completed` (re-verify on commit).
2. **Clean-room hardening (`adapter/clean_room.py`):**
   - Materialize `base_sha` from `SnapshotReader`.
   - Reject any candidate path with `..`, absolute prefix, symlink mode (`120000`), or non-regular file mode.
   - Apply only `allowed_paths` additions, modifications, and **deletions**.
   - Detect any addition, modification, or deletion touching `protected_paths`, record in `protected_path_violations`, and **overlay protected paths from `base_sha`**.
   - Any non-empty `protected_path_violations` forces `verdict = "fail"` and `constraints_satisfied[cid] = False`, even if all checks pass on the restored files.
   - Enforce `max_files`, `max_file_bytes`, and `max_total_bytes` *before* reading into memory.

### 8.2 Double Applicability Check & Fixing the Truth-Wins Gate

Evidence applicability must be enforced in **two places** using one shared pure helper in `core/domain/evaluation.py`:

1. **At completion (`EvaluationGateway._handle_completed`):**
   - Verify the incoming result matches a pending request's `(run_id, eval_id, purpose, category, evaluator_id, evaluator_version, criteria_revision, spec_digest, candidate_set, binding_digest)`. Reject forged or mismatched payloads.
   - For **decision evaluations**:
     - If any target candidate moved to a newer revision, OR `approved_objective_revision` changed, OR evaluator config/profile digest changed, OR phase changed while in flight -> emit **`evaluation.superseded`** (store as historical record, do not overwrite `latest_eval_id` with invalid pass, revert `evaluating -> running`).
     - If an infrastructure error/timeout/incomplete batch prevented assessment -> emit **`evaluation.failed`** (revert `evaluating -> running`, release policy wait flags such as `StaticPhaseScriptPolicy.eval_requested_for_step`, preserve last valid result).
     - If all candidates were validly assessed (even if they *failed* checks!) -> emit **`evaluation.completed`** so policies and decision plugins can react to genuine failures.
2. **At decision & termination (`DecisionEngine` + `LifecycleManager` + decision plugins):**
   - Replace the current order in `core/domain/decision.py:find_verified_independent_evaluation`:
     1. Ensure every decision lifecycle event (`evaluation.requested`, `evaluation.completed`, `evaluation.failed`, `evaluation.superseded`, and termination `cancelled`) folds deterministically into `EvaluationProjection.requests` (and terminal records into `results` / `closures`) with explicit `status: "pending" | "completed" | "failed" | "superseded" | "cancelled"` so retries are always visible from folded state alone.
     2. Locate the **newest** decision request/record (by `(requested_at_seq, eval_id)`) for `(candidate_id, current_revision, current_criteria_revision, configured_decision_spec_digest)` — including `pending`, `failed`, `superseded`, or `cancelled` retries, never `checkpoints`.
     3. Accept **ONLY IF** that newest applicable decision record has `status == "completed"` (`evaluation.completed`), satisfies producer independence (`evaluator_id != author_id` and `!= published_by`), has `constraints_satisfied[cid] is True`, and has zero `protected_path_violations[cid]`.
   - This guarantees that neither a newer failing evaluation nor a pending, failed, or superseded retry can silently expose an older pass for the same revision.

### 8.3 Replay, Fork & Crash Recovery (Two-Layer Durability: Outbox Enqueue + Projection Scan)

- **Deterministic Replay (`core/kernel/replay.py`):** Replaying an event log folds `evaluation.checkpoint.{requested,completed}` and `evaluation.{requested,completed,failed,superseded}` purely from stored events. **Zero worker threads or verifier subprocesses are ever invoked during replay.**
- **Legacy Snapshot Compatibility:** `EvaluationProjection.from_dict()` defaults `checkpoints={}`, `pending_checkpoints={}`, and `latest_checkpoint_id=None` when loading snapshots written before this feature.
- **Two-Layer Crash Recovery (`RestartReconciler` + `RunRecovery`):**
  - *Why two layers are required:* `CommandBus._drain_pending_effects` (`core/kernel/bus.py:870-877`) marks a `PendingEffect` `COMPLETED` as soon as `EffectDispatcher.dispatch` returns (i.e., when the job is enqueued). Therefore the outbox alone protects against a crash *before enqueue*, whereas a crash *after enqueue and before terminal commit* would lose the in-flight worker unless `RunRecovery` also scans unfinished projection records.
  - **Layer A (Post-commit enqueue durability):** `EvaluationGateway._handle_request` and `_handle_checkpoint` atomically emit `PendingEffectSpec(kind="evaluation.execute", target_id=eval_id, payload=immutable_binding, supports_dedup=True)`. `EvaluationCoordinator` implements `EffectDispatcher`, deduplicating by `(run_id, eval_id)`. `RestartReconciler` replays any effect that crashed before enqueue.
  - **Layer B (In-flight crash recovery):** On daemon boot, `RunRecovery` scans `EvaluationProjection` (`requests` and `checkpoints`) for any record still in `status == "pending"` belonging to a surviving active run and requeues its **original immutable binding** into `EvaluationCoordinator` (deduplicated by `(run_id, eval_id)`, never re-resolving "latest"). If a pinned commit or profile version is missing on disk, the worker enqueues a clean terminal error completion so nothing hangs.
  - Use a dedicated checkpoint ID prefix (`cp_<run>_<seq>`) separate from `eval_<run>_<seq>` (allocated from the highest recorded sequence in `EvaluationProjection`).
- **Termination & Forking:**
  - On `run.terminated`, `EvaluationCoordinator` cancels pending jobs for that run, marks unfinished `evaluation.execute` effects cancelled, folds pending records to `cancelled`, and discards any late worker replies from the completion queue.
  - On `run.fork` (`ForkService`), child runs inherit completed evaluation/checkpoint history only — pending in-flight requests and pending effects are cleared on fork so the child explicitly requests its own work.

---

## 9. Primitives, Events & Generated Surfaces

### 9.1 `primitives.yaml` Additions (then run `task primitives:gen`)

1. **New public primitive `evaluation.checkpoint`:**
   - `category: evaluation`, `structural: false`, `policy_action: EVALUATE`.
   - `default_permissions`: `user: allow`, `operator: allow`, `swarm_agent: allow` (configurable via per-run overrides), `policy: allow`, `service: deny`.
   - `params`:
     - `candidate_ids` (`array<string>`, optional — defaults to all published candidates in sorted ID order)
     - `tree_id` (`string`, optional — verify a specific workspace tree head, e.g., `integration`)
     - `evaluator_id` (`string`, optional — defaults to configured deterministic evaluator)
     - `criteria_revision` (`integer`, optional — fail-closed if mismatched with approved objective revision)
2. **Extended read-only `evaluation.show`:**
   - Optional `eval_id` now resolves either a decision evaluation or a checkpoint (returning `purpose`, `status`, `result`, and live staleness comparison against current candidate revisions).
   - Overview response adds `latest_checkpoint_id` and `checkpoints` alongside existing `latest_eval_id`, `results`, and `evaluators` (strictly additive for backward compatibility).
   - Visibility redaction applied based on `ctx.envelope.actor.kind`.
3. **Extended internal `evaluation.completed` (`service:evaluator_service` only):**
   - Additive optional fields: `purpose` (`"decision" | "checkpoint"`), `binding_digest`, `outcome` (`"complete" | "partial" | "waiting" | "failed" | "superseded" | "cancelled"`), `error` (bounded object), `input_digests`, `spec_digest`, `telemetry`.

### 9.2 Event Catalog Additions

| Event Type | Purpose |
| --- | --- |
| `evaluation.checkpoint.requested` | Commits immutable checkpoint binding & run counters at `at_seq` |
| `evaluation.checkpoint.completed` | Records non-authoritative checkpoint scoreboard, findings, and status |
| `evaluation.failed` | Closes a pending decision evaluation that errored/timed out without triggering decisions |
| `evaluation.superseded` | Closes a pending decision evaluation invalidated by newer candidate/criteria/profile/phase |

---

## 10. Phased Implementation Plan & Verification Proof

Every phase ends with a clean `task check` (format, lint, strict mypy, unit/module/contract/integration tests, `.importlinter`, and AST architecture guards):
every plane is independent PR!

| Phase | Deliverables | Key Files | Proof / Exit Criteria |
| --- | --- | --- | --- |
| **Phase 1: Standalone Pure Engine** | `swarmh.verifier` package: models, canonical hashing, profile compiler/validator, `CheckRegistry`, `all_required` scoring, pure `verify()`, progress rollup, and initial generic checks (`file.*`, `json.*`, `text.*`, `markdown.*`, `csv.*`). | `src/swarmh/verifier/*`, `.importlinter`, `tests/arch/test_architecture_guards.py`, `tests/unit/verifier/*` | Zero-daemon unit tests; shuffle check & file order across fresh processes and assert byte-identical `CanonicalReport` JSON; malformed profiles rejected; `lint-imports` + AST guards pass. |
| **Phase 2: Adapter, SnapshotReader & Isolated Runner** | `SnapshotReader` domain port implemented on `GitWorkspaceAdapter` & `FakeWorkspaceAdapter`; `adapters/evaluator_deterministic` with clean-room builder, protected-path veto, `SubprocessRunner` (hard wall timeout + byte caps; POSIX `rlimit` optional) + `InProcessRunner`, and daemon registration. | `core/domain/ports.py`, `adapters/workspace_{git,fake}/`, `adapters/evaluator_deterministic/*`, `core/daemon/serve.py` | Passes `tests/contract/evaluator_conformance.py` + Git fixtures for protected deletion, symlink/path-escape rejection, timeout/byte caps, and branch head moving after publication. |
| **Phase 3: Mid-Run Checkpoints (First Usable Milestone)** | `evaluation.checkpoint` primitive (`primitives.yaml` + `task primitives:gen`), `run_checks` + `artifact_checks`, checkpoint events & projection, `PendingEffectSpec("evaluation.execute")` + `EvaluationCoordinator` (`EffectDispatcher` + serialized completion queue + coalescing + per-run quota), `usage: "checkpoints_only"`, blob-backed `operator_only` redaction across all agent surfaces, extended `evaluation.show`, and `RestartReconciler`/`RunRecovery`. | `primitives.yaml`, `core/kernel/projections.py`, `core/planes/evaluation/{gateway,coordinator}.py`, `sdk/run_config.py`, `core/daemon/{runtime,recovery}.py` | Block a fake worker, publish `r3`, release `r2`: other commands still flow, `r2` is labeled `superseded_by_r3`, `run_state.status` stays `running`, no phase exit / decision / ledger score changes; test pre-publication `run_checks`, `operator_only` non-leakage on agent paths, quota/busy/coalescing, restart recovery, and unchanged launch defaults. |
| **Phase 4: Authoritative Decision Gating & Truth-Wins Hardening** | Enable `usage: "both"`; wire `evaluation.request` through async coordinator; add `evaluation.{failed,superseded}`; fix newest-first `find_verified_independent_evaluation` shared across `DecisionEngine`, `LifecycleManager`, and decision plugins; release policy wait flags on failure/supersession. | `core/domain/{evaluation,decision}.py`, `core/planes/control/{decision_engine,lifecycle_manager}.py`, `plugins/policy/static.py`, `plugins/decision/*` | A passing checkpoint **cannot** authorize `truth_wins` acceptance; a current decision pass **can**; a newer failing evaluation supersedes an older pass; changing criteria or publishing a new revision invalidates acceptance. |
| **Phase 5: Cockpit UX, Opt-In Automation & Replay Compatibility** | Web cockpit "Run Check" button & live scoreboard panel; opt-in `rule_table` checkpoint triggers with debounce; ADR documenting boundaries; legacy snapshot/log replay verification. | `docs/adr/0023-deterministic-verifier.md`, `clients/web/static/*`, `plugins/policy/rule_table.py`, `tests/integration/test_verifier_replay.py` | Replay legacy and new event logs from seq 0 and mid-stream snapshots: identical projections, zero worker invocations, unchanged `fake`/`shell`/`document` adapter behavior. |

**Milestone Note:** Phase 3 already delivers full mid-run operational value — you can attach a generic profile to any live run, trigger `swarmh evaluation.checkpoint`, and inspect overall run health safely while agents keep working.

---

## 11. Settled Defaults & Remaining Open Decisions

**Settled defaults (agreed across peer review):**
- **Non-git working-directory runs:** Supported for opt-in mid-run checkpoints via a point-in-time read-only snapshot manifest labeled `provenance: "unpinned_workdir"`; strictly non-authoritative and hard-blocked from `decision` / `truth_wins` gates.
- **Purpose naming:** Standardized on `purpose: "checkpoint" | "decision"` across events, projections, and internal `evaluation.completed`.
- **Execution recovery:** Two-layer durability — `PendingEffectSpec("evaluation.execute")` guarantees post-commit enqueue, and `RunRecovery` scans `EvaluationProjection` for `pending` records whose terminal commit did not survive a crash (deduplicated by `(run_id, eval_id)`), with a bounded `PriorityQueue` ahead of worker threads and a single thread-safe daemon completion queue.
- **Hidden check redaction:** `operator_only` findings are stored strictly in private `StoragePort` blobs (`eval_private/<eval_id>.json`) gated by principal checks at every API/read surface, and completely excluded (along with `blob_ref`/digests) from shared agent-visible event payloads.

**Open decisions to confirm before implementation:**
1. **First-task check set:** Which check kinds does your first task need beyond `file.*` / `json.*` / `text.*` / `csv.*` / `markdown.*` and `run.*` facts (e.g., numeric tolerance comparison against a reference artifact, or a custom domain invariant)? -> i will want to throw it at Kaggle, so there will have to be adhoc scripts that check if we climb leaderboards
2. **Agent-triggered checkpoints default:** Should `swarm_agent` be allowed to invoke `evaluation.checkpoint` by default (bounded by per-run quota + `operator_only` redaction), or restricted to `user`/`operator`/`policy` unless opted in per run? by default
3. **Caching scope:** Should the optional `verification_key` report cache live in-memory per daemon process only in v1, or persist as blobs in `StoragePort` across restarts? persist as blobs
