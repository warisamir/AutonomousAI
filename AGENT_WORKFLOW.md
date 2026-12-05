# Agent Workflow

This describes the state machine as it is intended to run. The Phase 1 subset (stage model, transition rules, checkpoint and resume) is implemented in `src/repo_agent/domain/stages.py`. Remaining stages are defined there as states but have no executing agent yet.

## 1. Stages

```
START → REPOSITORY_CONNECT → REPOSITORY_CLONE → REPOSITORY_UNDERSTANDING
      → INDEX_CODEBASE → SCAN_REPOSITORY → FINDING_VALIDATION
      → ROOT_CAUSE_ANALYSIS → IMPACT_ANALYSIS → EDGE_CASE_INVESTIGATION
      → SOLUTION_FEASIBILITY → HUMAN_APPROVAL (conditional)
      → CREATE_BRANCH → IMPLEMENT_FIX → WRITE_TESTS
      → EXECUTE_UNIT_TESTS → EXECUTE_INTEGRATION_TESTS → EXECUTE_REGRESSION_TESTS
      → INDEPENDENT_REVIEW
           ├─ REJECTED → back to ROOT_CAUSE_ANALYSIS or IMPLEMENT_FIX (bounded)
           └─ APPROVED → VALIDATION_GATES
                 ├─ FAIL → REPORT_BLOCKER (draft report, no PR)
                 └─ PASS → PUSH_BRANCH → CREATE_PR → PERSIST_REPORT → COMPLETED
```

Terminal states: `COMPLETED`, `FAILED`, `CANCELLED`, `BLOCKED`.

## 2. Transition rules

- A stage may only advance to a stage listed in its allow-list (`domain/stages.py`).
- `HUMAN_APPROVAL` is entered only when the risk policy requires it; otherwise the transition is skipped and recorded.
- Retries of a single stage are counted in `retry_count`; a stage exceeding its configured cap moves to `FAILED` with the reason persisted.
- Review rejections are capped (`MAX_REVIEW_ITERATIONS`); reaching the cap stops the loop and records why.

## 3. Checkpoints

A checkpoint is written:
- when a stage starts and when it completes,
- after each confirmed finding,
- before any source modification and before any test run,
- after each test suite, and after each failed repair iteration,
- before pushing and after GitHub confirms PR creation.

Each checkpoint stores: `thread_id`, sequence number, stage, status, a JSON payload of the stage output, the repository commit SHA under analysis, and a UTC timestamp. Sequence numbers are unique per `thread_id`, so duplicate writes are detectable.

## 4. Resume

1. Load the latest checkpoint for `thread_id`.
2. If the latest checkpoint is `IN_PROGRESS` for stage S, S is re-run from its start (it is idempotent by design, or it is marked for manual review if not).
3. If it is `COMPLETED`, the next stage is taken from the transition table.
4. Before resuming any source-modifying stage, the commit SHA of the working repository is compared with the SHA recorded at analysis time. A mismatch halts resume and requires re-analysis; a patch is never applied to a changed base commit.

Phase 1 implements steps 1–3 and the SHA check as pure functions tested without a server.
