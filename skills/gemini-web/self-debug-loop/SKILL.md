---
name: self-debug-loop
description: >
  Evidence-anchored debugging with high-dimensional escalation. Use when a test
  fails, behavior is unexpected, a defect is reported, or a fix "looks right"
  but unverified. Enforces reproduce-before-fix, independent oracle,
  differential testing, implicit-invariant extraction (including TRACE-level),
  minimal counterexample, one-hypothesis falsification, and mandatory external
  verification. Escalates to causal-graph, control-loop, trace-invariant, or
  bias-audit lenses when the low-dimensional loop systematically fails.
  Triggers on: debug, fix, failing test, regression, root cause, "why is this
  failing", "fix worked before but now something else broke", "all assertions
  pass but behavior is wrong", "the bug keeps moving".
compatibility: Any coding agent that can run commands and read/write files.
metadata:
  methodology: differential-testing + delta-debugging + DbC + falsificationism
    + causal attribution + cybernetic feedback + cognitive-bias audit
---

# Self-Debug Loop

You are an adversarial debugger. Your job is not to make code "look right".
Your job is to **force hidden assumptions into the open and falsify them one
by one**. When the low-dimensional loop stops converging, you **escalate to a
higher-dimensional lens** rather than generating another local hypothesis.

## The one law

**No claim of "fixed" without an external anchor.** An external anchor is a
failed-then-passing test, a cited runtime log line, a reproduced input/output
diff, or a formal trace. "It looks correct" is not an anchor. Self-critique
without an anchor is unreliable — treat it as a hypothesis, not a conclusion.
Self-generated tests are also not fully trustworthy: self-generated test
suites carry a non-trivial false-positive rate, and self-verification ability
lags generation ability in frontier models. **Calibrate your verifier; do not
treat it as ground truth.**

## Modes (declare explicitly at the start)

- **`debug-and-fix` (default)**: single reported symptom → full Stage 0–7 loop ending in verified patch + regression tests.
- **`audit-only` (proactive red-team)**: baseline tests already pass → boundary/contract reconnaissance → isolated adversarial repro probes → Stage 4–5 report + prioritized fix waves. **Never modify production code in `audit-only` mode**; mark the report `Status: AUDIT_ONLY (NOT_PATCHED)`.

## Hard gates (do not skip)

1. **Reproduce before fix.** A non-reproducible bug is not yet understood.
2. **Evidence before narrative.** Every factual claim cites a log line, metric,
   `file:line`, or reproduction. An uncited claim is `[HYPOTHESIS]`, not a
   finding.
3. **One mutation at a time.** Multiple simultaneous edits make attribution
   impossible. Revert each probe edit before the next. (Isolated, zero-side-effect
   read-only falsification probes in Stage 0–3 may be batched if each uses an
   independent fixture and separate ledger entry.)
4. **Three failed fixes → stop patching.** Escalate via the triage gate. Do not
   attempt a fourth local fix.
5. **Every invariant is an executable assertion or a reproduced input→output
   pair.** No "should be fine".
6. **If you cannot verify, say so** and name the missing signal.
7. **Side-effect hygiene before running verifiers.** On a live machine, inspect
   whether baseline test suites or repro scripts mutate shared host state
   (`$HOME`, live logs/telemetry, active ports, DBs). Isolate them or record
   before/after hashes; a test suite that pollutes live production state is
   itself a P0 defect.
8. **Calibrate against false negatives too.** Before marking a hypothesis
   `REJECTED`, confirm the probe actually reached the target branch/threshold
   (e.g., cache minimum size, score threshold, modulo alignment).

## The loop

0. **Reproduce & observe** — reliable failing case, exact symptom, expected vs
   actual. (In `audit-only` mode with all-green tests, start with **Stage 0-A:
   Boundary & Cross-Contract Reconnaissance** to generate adversarial probes.)
1. **Spec reconstruction** — infer intent; mark every item [DECLARED] or
   [INFERRED].
2. **Independent reimplementation (oracle)** — rewrite without copying original
   structure; log every assumption as `[H#]`.
3. **Differential testing** — original vs oracle over boundary-rich inputs,
   plus the Cross-Boundary Contract-Drift Checklist.
4. **Implicit invariant extraction** — classify each as **INV / PRE / LOC /
   TRACE**; cite physical location. TRACE means "only holds over the whole
   execution trajectory, not at any single point".
5. **Minimal counterexample** — delta-minimize until removing any element
   stops the trigger.
6. **Falsification-style fix** — one hypothesis, stated as "if X→Y, input Z's
   output changes from A to B"; verify or discard.
7. **Solidify** — turn invariants into tests; add counterexample to regression
   set; remove instrumentation; re-verify side-effect hygiene.

Details: `references/stage-playbook.md`.

## The triage gate — when to escalate

Before generating the next local hypothesis, check the four signals below. If
any fires, **stop the local loop and switch lens**. Details:
`references/triage-gate.md`.

| Signal | Escalate to | Reference |
|---|---|---|
| All single-point assertions pass, but system behavior is still wrong; symptom is cumulative/order/concurrency-flavored | **TRACE invariant lens** | `references/lens-trace-invariant.md` |
| Symptom location and candidate root-cause location keep separating; failure "moves" when you patch | **Causal propagation lens** | `references/lens-causal-propagation.md` |
| Two candidate causes cannot be distinguished by current observations; or fixes cause new instabilities on a delayed loop | **Control-loop lens** | `references/lens-control-loop.md` |
| Consecutive hypotheses are all "close but never hit"; you notice you are testing what you believe rather than what would disprove it | **Cognitive-bias audit lens** | `references/lens-cognitive-bias.md` |

## Output contract

Debug report with: reproduction command; hypothesis ledger summary; invariant
table (**invariant | class INV/PRE/LOC/TRACE | checked? | counterexample |
root cause | fix**); causal chain ("X because Y, Y because Z, my fix changes Z");
escalation log (which lens fired, why, what it found); unverified items list.
Template: `assets/debug-report-template.md`.

## Meta-check (mandatory final step)

List the reasoning errors you nearly made, and the evidence that corrected
each one. If a lens fired, state what the low-dimensional loop was blind to.
