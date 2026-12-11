# Rolling Artifacts — proposal

**Codename:** Rolling Artifacts — a CI artifact that is **not pinned to a commit**.
A normal artifact is immutable and scoped to one `(PR, sha, workflow, job)` run; a
rolling artifact is **mutable and scoped to its `name` alone**, so it survives across
commits *and across workflows*. A job reads the latest version at start, runs, and
publishes an updated version at finish. The motivating case is a **fuzzing corpus**:
it is not an output *of* a commit, it floats *alongside* the workflow and accretes
coverage over time.

> "Rolling" is the chosen name: the artifact reads the *latest* version and *rolls it
> forward*, and "rolling corpus" is standing fuzzing terminology (libFuzzer), so the
> name travels. The implementation is a single boolean field, `rolling`, on the
> existing `Artifact.Config`.

This is a self-contained proposal. It covers the data-model change (§2), the stable
S3 key and how it rides the existing trust tiers (§3), the security model —
read-whole / write-trusted-only (§4), the validation and scheduling changes in
`parser.py` / `validator.py` (§5), lifecycle and concurrency with a deliberately
documented limitation (§6), and a worked fuzzing example (§7). File/line references
are against the current tree; the changes must be implemented and tested before
rollout.

---

## 1. Why normal artifacts don't fit

A normal artifact is **immutable and run-pinned**. The provide path uploads to a key
built from the current run — `env.get_s3_prefix()` resolves to
`PRs/{PR}/{sha}/{workflow}` or `REFs/{branch}/{sha}/{workflow}`, plus the providing
job's name (`praktika/runner.py:1238`). The require path downloads from the *same
run's* prefix plus the **providing job's** name (`praktika/runner.py:494,517`, via
`artifact._provided_by`). Three structural facts make this the wrong shape for a
corpus:

1. **The key embeds `sha`.** Every commit gets a fresh, empty namespace. A corpus
   must outlive the commit — the whole value of a corpus is accumulated coverage.
2. **`requires` must be `provides`-d *in the same workflow*.** The parser asserts it
   (`praktika/parser.py:178-180`): *"Artifact … has no job providing it."* A fuzz
   corpus is produced by a **push/master** workflow but **read** by a **pull_request**
   workflow — cross-workflow production is exactly what the current validator forbids.
3. **`requires` creates an intra-run ordering edge and feeds the job digest.** A
   corpus is an *external* input that changes every run; it should neither re-order
   the DAG nor be baked into the job's cache key.

Rolling Artifacts change precisely these three things and nothing else — the S3
upload/download plumbing, tagging and report machinery are reused verbatim.

---

## 2. The data-model change: one field

Add a single boolean field, `rolling: bool = False`, to `Artifact.Config`
(`praktika/artifact.py:20-28`). Per the repo convention it goes **before** `ext`, so
`ext` stays the last init field.

When `rolling` is set, the artifact is no longer pinned to a commit: it is stored at a
stable key scoped to its `name` alone (not `PR`/`sha`/workflow/job), so it rolls across
commits and is shared across workflows. The `name` becomes the global identity — two
workflows sharing a corpus declare the same `name`.

Three invariants follow from this and hold throughout: a rolling artifact is
**cross-workflow** (produced in one workflow, consumed in others — §3, §4.2),
**non-ordering** (a rolling `requires` never adds a DAG edge or blocks on a producer —
§5.2), and **may be cyclic** (the same job, or two jobs, may both `require` and
`provide` the same rolling artifact — read-modify-write across runs, no self-cycle
error — §5.2).

`rolling` is only meaningful for `Artifact.Type.S3` artifacts (GH/PHONY are rejected
in the validator, §5.4). Everything else — `compress_zst`, `path` globs, `ext["tags"]`
— keeps working unchanged. A rolling artifact is still `is_s3_artifact() == True`, so
no `Artifact.Type` dispatch site needs touching. (A dedicated `Type.S3_ROLLING` enum
member was considered and rejected: it would force every `== Artifact.Type.S3`
check — validator, parser, runner — to learn the new member, for no gain over a flag.)

### Semantics side-by-side

| | Normal S3 artifact | **Rolling** artifact |
|---|---|---|
| S3 key scope | `(PR, sha, workflow, job)` | **`name` alone** — no sha/workflow; shared across workflows |
| Mutability | immutable, write-once per run | mutable, overwritten each publish |
| Lifetime | run-scoped (`PRs/`//`REFs/` expiry) | long-lived (must **not** inherit run expiry, §6) |
| `requires` in same workflow must be `provides`-d | **yes** (asserted) | **no** — external input |
| `requires` creates DAG ordering edge | yes | **no** — read of a *previous* run |
| `requires` contributes to job digest | yes | **no** — like `run_after` |
| Missing on download | hard fail (unless `optional`) | **warn + skip** (first run has no corpus) |
| `provides` allowed in `pull_request` workflow | yes | **no, hard error** (§4) |

---

## 3. Storage layout — a stable key keyed by name alone

A rolling artifact is written to a key that embeds **no `sha`, no `PR`, and no
workflow** — only the artifact `name`, under the **trusted** tier:

```text
s3://<artifact-bucket>/
  _rolling/<name>/                            # stable, trusted-only-write, shared across workflows
    corpus.tar.zst                            #   latest version (overwritten in place)
  PRs/{PR}/{sha}/{workflow}/{job}/...         # normal run-pinned artifacts (unchanged)
  REFs/{branch}/{sha}/{workflow}/{job}/...    # normal run-pinned artifacts (unchanged)
```

**The `name` is the only coordinate**, which is what makes a corpus usable *across*
workflows: the push/master workflow and the pull_request workflow are different
workflows, so any workflow-scoped key would isolate them and the PR workflow could
never read what push wrote. Keying by `name` alone means every workflow that declares
a rolling artifact with that name reads and writes the *same* object — sharing is just
"use the same name." The trade-off is that `name` becomes a **project-global
identifier** for rolling artifacts (normal artifact names only need to be unique
within a workflow); a mismatch between two declarations of the same rolling name is a
**hard error** (§5.4).

A new prefix helper (keyed by the artifact name only, no `sha`/`PR`/workflow) is added
next to `get_s3_prefix` (`praktika/_environment.py:459-480`); the provide/require
paths in `runner.py` select it instead of `get_s3_prefix()` when `artifact.rolling` is
set — the only change to the transfer code. Branch scoping (one corpus for `main` vs.
per release branch) is deferred to an open question (§8); the default is **branch- and
workflow-agnostic**, one corpus per `name`.

The `_rolling/` prefix is a **new top-level trust partition**, a sibling of `PRs/`
and `REFs/`. It must be added to the per-pool S3 write-Deny allow-lists the same way
`REFs/` is — trusted pools may write it, PR pools may not (§4, and the allow-list
pattern from commits `51d8f4c` / `3c8eaf4`). Scaffold the grant in `projects.py` and
the `project_init.py` scaffold, visible in config, not hidden in a core Deny — per the
repo's "visible allow-list over hidden deny" stance.

---

## 4. Security model — read whole, write trusted-only

The instinct — *allow it in `.requires` everywhere, prohibit it in `.provides` in a PR
workflow* — is exactly right, and it is already **physically enforced** by the
trust-tier split this repo shipped. The validator rule is a fail-fast friendly
duplicate of a boundary that already exists in IAM.

### 4.1 Write (provides) is trusted-only — enforced twice

- **Physically (primary):** `_rolling/` lives in the trusted write partition. An
  untrusted `pr-*` pool is **denied write** to it, exactly as it is denied write to
  `REFs/`. A PR job *cannot* publish to the shared corpus even if someone writes the
  YAML — the S3 PUT is refused. This is the real boundary.
- **At config-parse time (fail-fast, hard error):** the validator rejects `provides`
  of a rolling artifact in a `pull_request` workflow (§5.3), so the author gets a clear
  error at generation time instead of a runtime 403. This mirrors the existing PR-only
  check for `enable_gh_summary_comment` (`praktika/validator.py:489-494`).

### 4.2 Read (requires) is whole — PR included

The bucket is whole-bucket public-read (for the report viewer), so a PR fuzz job
reads the latest trusted corpus via its normal read path — no new grant, no trust
violation. The corpus is **input**, never an authorization signal. This is the same
"write-split by trust, read-whole" stance taken for Native Analytics
(`docs/proposals/native-analytics.md` §2).

### 4.3 Why PR must not write the corpus (the threat)

A `pull_request` runs **untrusted code from a fork**. If a PR could publish to the
shared `_rolling/` corpus it could **poison** it — inject crafted inputs, truncate
coverage, or balloon its size — and that poison would then flow into every future
trusted fuzz run and every other PR. Confining writes to trusted (`push` / `schedule`
/ `merge_queue`) workflows means only post-merge, reviewed code mutates the shared
asset. A PR fuzz job still *runs* against the latest corpus (catching regressions);
it simply discards its findings rather than persisting them to the shared key. (If
per-PR corpus accumulation is ever wanted, a PR job may write a *normal* run-pinned
artifact into its own `PRs/{PR}/...` tier — that is quarantined by construction and
never seen by trusted runs.)

### 4.4 Trust is derived from tier, not from the writer

As with analytics, trust comes from *which prefix the object sits in*, not from "a
trusted component wrote it." A rolling artifact in `_rolling/` is trusted because PR
pools are denied write there; nothing a PR job does can launder untrusted data into
it.

---

## 5. Parser, validator and scheduler changes

Five edits, all small and localized.

### 5.1 Exempt rolling `requires` from the "must be provided here" assert

Today `praktika/parser.py:171-191` asserts every required artifact has a `provided_by`
job in the same workflow. Rolling requires are external inputs (produced by another
workflow, or by a previous run), so they are exempt: the artifact must still be
**declared** in `workflow.artifacts` (so its key, path and `rolling` flag are known),
but the "some job provides it" requirement is lifted.

### 5.2 No ordering edge for rolling requires; cycles are allowed

In the `needs`-edge construction (`praktika/parser.py:202-232`), skip rolling
artifacts entirely:

- **No ordering.** A rolling `requires` is a read of the *previously published*
  version, not a dependency on any job in this run's DAG. It adds **no edge** and
  never blocks a job on a producer — within a run or across workflows.
- **Cycles allowed.** Because requires adds no edge, the normal
  requires⇄provides acyclicity rule does not apply: **the same job (or two jobs) may
  both `require` and `provide` the same rolling artifact** — the read-modify-write
  pattern (read corpus → fuzz → write corpus). There is no self-cycle to detect and no
  "provided by multiple jobs" conflict to raise for the read side.
- **Cross-run only.** Rolling data flow is strictly across runs/workflows; if you need
  A→B ordering *within* a single run, use a normal run-pinned artifact or `run_after`.

### 5.3 Hard-error on rolling `provides` in a pull_request workflow

In `Validator.validate()` (`praktika/validator.py`, the `for workflow in workflows:`
loop), gated on `workflow.is_event_pull_request()`, reject any job whose `provides`
names a rolling artifact — a failed `evaluate_check` is a hard validation error, so a
PR workflow that tries to publish a rolling artifact never generates. Mirrors the
existing PR-only check at `validator.py:489-494`.

### 5.4 Rolling implies S3, and names must not collide

- In the artifact loop of `Validator.validate()` (`praktika/validator.py:342-363`),
  reject `rolling` on non-S3 artifacts (hard error).
- **Hard-error on colliding rolling names.** Because `name` is the global storage
  identity (§3), two declarations of the same rolling `name` with a different `path`
  or `compress_zst` would silently read/write the same object with conflicting
  expectations. Scan all workflows and hard-error on any such conflict. Identical
  re-declarations (same `name`, same `path`, same `compress_zst`) are the normal
  sharing case and pass.

### 5.5 Read-on-require tolerates absence; exclude rolling requires from the digest

- In the runner's require download, treat a missing rolling object as **non-fatal**
  regardless of the `optional` field — warn and continue so the job sees an empty/
  absent corpus on its first ever run. (The `optional` field keeps governing the
  *provide* side: a fuzz job that produced no new corpus skips the upload with a
  warning instead of failing.)
- A rolling input changes every run and is not a function of the commit; it must not
  enter the job digest / cache key (otherwise the first cached hit would freeze the
  corpus forever). Exclude rolling-required artifacts from the digest exactly as
  `run_after` is excluded — the fuzz job's digest stays a pure function of its code, so
  it re-runs per commit and always picks up the live corpus.

---

## 6. Lifecycle, retention and concurrency

- **Retention.** `_rolling/` objects must **not** inherit the ephemeral
  `PRs/`//`REFs/` lifecycle expiry — a corpus deleted after N days defeats the
  purpose. Give `_rolling/` its own lifecycle rule (no expiry, or a long one), and
  rely on the job itself to bound size via corpus minimization. Enable S3 bucket
  **versioning** on the prefix so a bad publish is one `aws s3api` rollback away.
- **Overwrite-in-place, last-writer-wins.** A publish overwrites the stable key.
  Two trusted runs finishing concurrently (two quick pushes) can clobber each other.
  For a corpus this is **benign and self-healing**: the corpus is additive, so the
  next run re-reads whatever won and re-merges — no data is permanently lost that the
  fuzzer wouldn't rediscover. **Documented limitation (by design):** rolling
  artifacts are *not* transactionally serialized. If strict serialization is ever
  required, run the producing job in a dedicated single-concurrency `schedule`
  workflow rather than adding locking machinery. (Per the repo's "prefer a documented
  limitation over edge-case code" stance.)
- **Size discipline.** The producing job owns minimization (e.g. `-merge=1` for
  libFuzzer) so the corpus trends toward a stable size rather than growing without
  bound.

---

## 7. Worked example — a fuzzing corpus across two workflows

Declare one rolling artifact named `fuzz_corpus` (type S3, `path="corpus/*"`,
`compress_zst=True`, `rolling=True`) in **both** workflows — the identical `name` is
the shared storage identity.

- **Push/master workflow (trusted):** one `Fuzz` job that both **requires**
  `fuzz_corpus` (reads the latest published corpus — an external input, no DAG edge)
  and **provides** `fuzz_corpus` (publishes the merged/minimized corpus back).
  requires+provides on the same job is allowed for rolling artifacts (§5.2): no
  self-edge, read-modify-write across runs.
- **Pull-request workflow (untrusted):** the same `Fuzz` job **requires**
  `fuzz_corpus` only. Adding it to `provides` is a hard validation error (§5.3) and
  would be denied by IAM anyway (§4).

On the **first ever** push run, `_rolling/fuzz_corpus/` is empty — the require
resolves to "nothing," the job warns and fuzzes from scratch, then publishes the first
corpus. Every subsequent run (push or PR) reads it; only trusted runs write it back.

---

## 8. Decisions table

| Component | Choice |
|---|---|
| Feature name | **Rolling Artifacts** (`Artifact.Config.rolling: bool = False`) |
| Model change | one boolean field on `Artifact.Config`, before `ext`; still `is_s3_artifact()` |
| Storage key | `_rolling/<name>/` — keyed by **name alone** (no `PR`/`sha`/workflow); shared across workflows; new top-level trust partition |
| Trust write | trusted-only: denied to PR pools by the shipped write-Deny; grant scaffolded in `projects.py` |
| Trust read | whole-bucket read; PR workflows may `require` it |
| `provides` in PR workflow | **hard error** — validator fail-fast (mirrors `enable_gh_summary_comment`) + IAM Deny |
| Colliding rolling names | **hard error** — same `name` with divergent `path`/`compress_zst` across workflows rejected at validation |
| `requires` cross-workflow | **allowed** — exempt from the parser's "must be provided here" assert |
| DAG / digest | rolling require creates **no** ordering edge and is **excluded** from the job digest (like `run_after`) |
| Missing on read | warn + skip (first run); `optional` still governs the publish side |
| Concurrency | overwrite-in-place, last-writer-wins; documented limitation, not locked |
| Retention | own lifecycle rule (long/no expiry) + bucket versioning; does **not** inherit `PRs/`//`REFs/` expiry |

---

## 9. Open questions for review

1. **Branch scoping.** One corpus per `name` (draft, shared across branches and
   workflows) vs. per `(name, branch)` — do release branches need isolated corpora, or
   is a single shared corpus across branches fine (and even desirable for coverage)?
   Note any scoping dimension added here re-isolates what §3 deliberately unified, so
   it must be a dimension both the producing and consuming workflows agree on.
2. **Prefix home.** Top-level `_rolling/` (new lifecycle rule) vs. nesting under a
   long-lived subtree of `REFs/`. A new top-level sibling is cleanest for the Deny
   allow-list and the distinct retention policy.
3. **Versioning granularity.** Single overwritten key + S3 versioning (draft) vs.
   append timestamped objects and resolve "latest" on read (keeps explicit history at
   the cost of a LIST on every read).
4. **Should any other kind of asset use this?** Rolling baselines (perf numbers,
   golden outputs), long-lived build caches — the same mechanism fits; confirm the
   fuzzing corpus is the only day-one consumer so the feature ships minimal.

## References

- Artifact model: `praktika/artifact.py:20-28`
- Job `requires`/`provides`: `praktika/job.py:50-73`
- S3 prefix construction (the sha-pinning this removes): `praktika/_environment.py:459-480`
- Provide/require S3 transfer: `praktika/runner.py:1209-1301`, `:404-540`
- "required ⇒ provided here" assert to relax: `praktika/parser.py:171-191`
- PR-only validator precedent: `praktika/validator.py:489-494`
- Trust-tier write split and analytics security model: [`docs/proposals/native-analytics.md`](native-analytics.md), [`docs/s3-layout.md`](../s3-layout.md)
