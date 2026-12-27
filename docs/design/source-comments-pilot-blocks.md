# Source-comment pilot (ADR-0029): every block over 5 lines that was cut or moved in `src/phaze/tasks/`

Companion to [`0029-source-comments-state-constraints.md`](0029-source-comments-state-constraints.md).
One row per comment or docstring block of more than 5 lines (counted in the base) whose content
was deleted, shortened or moved by bead `phaze-qozs9`.

- **Base** is commit `b2e3c32c`. The old text of every row is readable there with
  `git show b2e3c32c:src/phaze/tasks/<file> | sed -n '<lines>p'`, so a clone without the beads
  database still has it.
- **Action:** *tightened* = the present-tense rule stays at the site and only history or repetition
  went; *deleted* = nothing stays at the site; *moved* = the rationale now lives in the named ADR
  section and the site keeps a pointer.
- **Where it lives now** names the place that holds what the site no longer says: a bead, a
  commit, a doc, another docstring, or the code itself.
- **No block was moved.** Every rationale too long for its site turned out to be a story whose
  content a bead, a commit or an existing doc already held, so it was deleted with a pointer
  instead. Two numbers found only in a bead comment trail (the band-cursor wrap bound in
  `release_awaiting_cloud.py`, the clone percentages in `_saq_reap.py`) were kept in the source
  rather than deleted.

| file | base lines | first words | action | where the cut content lives now |
|---|---|---|---|---|
| controller.py | 14-23 | "phaze-48ghg.7: repowise's health index flags" | tightened | the coupling note stays in 3 lines; the commit-share figures stay in `models/file.py`'s `FileRecord` docstring and bead phaze-48ghg.7 |
| controller.py | 25-30 | "Docker invocation (set by Plan 13's" | deleted | `docker-compose.yml` (`command: uv run saq phaze.tasks.controller.settings`) |
| controller.py | 91-102 | "phaze-sekvl: docker-compose gives `worker` and `api`" | tightened | the race and why the retry exists stay; the compose `depends_on` detail is bead phaze-sekvl's description |
| controller.py | 105-110 | "Only retry the failure shape this race" | tightened | rule stays; the asyncpg exception names are SQLAlchemy's wrapping, visible in the code's `DBAPIError` |
| controller.py | 176-183 | "phaze-cws5: wire the KSTAGE-04/D-02 lifecycle backstop" | tightened | rule stays in the docstring; the "nothing ever called it, vulture-whitelisted" story is bead phaze-cws5 |
| controller.py | 219-235 | "phaze-mvq8z.5: the reloadable-config store" | tightened | the implementer decision (fail fast) and the deferred DB-override layer stay; bead ids phaze-mvq8z.5/.6 kept |
| controller.py | 266-271 | "Shared async engine pool for all fileless" | tightened | pool rationale is `phaze.database.build_async_engine`'s docstring; the "25-line clone" history is bead phaze-bk9el.12 |
| controller.py | 311-316 | "Phase 45 (L-01/L-02): attach the control-side" | tightened | rule stays; phase ids are in `git log` |
| controller.py | 433-439 | "Module-level Queue construction. SAQ's" | tightened | rule stays; the hook chain is `_shared/queue_factory.py`'s docstring |
| controller.py | 479-484 | "phaze-o0n6: the SIBLING of reap_stuck_aborting_jobs" | tightened | rule stays |
| controller.py | 530-536 | "phaze-uqyn: every-minute sweep that re-runs" | tightened | rule stays; the list of other processes is bead phaze-uqyn |
| controller.py | 538-551 | "Phase 42 (D-01): the every-5-min ``reenqueue_discovered``" | tightened | both DO NOT re-add rules stay; the retired Phase-49 `release_awaiting_cloud` drain cron history is in `git log -S reenqueue_discovered` |
| controller.py | 553-561 | "Phase 54 (D-01/D-03, KSUBMIT-04; phaze-i3pkb.1)" | tightened | the sole-result-writer and NARROW rules stay; the D-02..D-08 list is `reconcile_cloud_jobs.py`'s module docstring |
| functions.py | 1-21 | "SAQ task: process_file -- essentia analysis" | tightened | the leak, the per-file child and the import boundary stay; the pebble ProcessPool / Manager-queue history is in `git log -S pebble -- src/phaze/tasks/functions.py` |
| functions.py | 95-102 | "phaze-p0l9: the worker's accepted set MUST agree" | tightened | the rule and all three consequences stay; the "previously music-only" story is bead phaze-p0l9 and commit `6b7dbafc` |
| functions.py | 190-199 | "Phase 101: the shared driver" | tightened | the 50.7%-94.69% figures stay with a pointer to `docs/spikes/phaze-zaf2l-where-phaze-spends-time.md` §3b, which holds them; the drainer history is in `git log` |
| functions.py | 217-227 | "phaze-mvq8z.7: ONE read of the RELOADABLE snapshot" | tightened | rule stays; reload semantics are `docs/design/0019-runtime-config-hot-reload.md` §5/§7 |
| functions.py | 229-238 | "The SAQ liveness touch gets its OWN cadence" | tightened | the rule, the sweep consequence and why the deadline must be the live one stay |
| functions.py | 309-318 | "The inner-timeout and child-crash outcomes are terminal" | tightened | the consequences stay in the present tense; "the report POST used to run unprotected" is bead phaze-x3dg |
| functions.py | 366-373 | "CR-01 defense-in-depth: the scratch copy is gone" | tightened | the strand-in-PUSHED consequence and the scratch-dir skew diagnosis stay; the CR-01 / T-50 labels are in `git log` |
| functions.py | 478-485 | "``scratch_state[\"extracted_audio_path\"]`` is written the MOMENT" | tightened | why it is an out-parameter stays; "the original inline code got this for free" is bead phaze-vu88k.7 |
| functions.py | 584-593 | "Build the wire payload from the ``analyze_file`` result dict" | tightened | the import boundary and partial-PUT rule stay; the dropped `sampled` field is bead phaze-w55w1 |
| functions.py | 686-691 | "Split out of ``process_file`` (phaze-vu88k.7)" | tightened | the exception-ownership rule stays; the split is bead phaze-vu88k.7 |
| functions.py | 516-521 | "phaze-3ea41 (review correction): thread the agent's" | tightened | why the scratch dir and not /tmp stays |
| functions.py | 749-759 | "Phase 50 (D-11): when the control plane pinned" | tightened | the read-path rule, the NFC/NFD scope and why it is not offloaded stay |
| functions.py | 768-783 | "phaze-3ea41: the video-audio extraction scratch file" | tightened | both rules stay (always delete; holds cleanup_path and nothing else, because read_path is the archive original) |
| push.py | 1-27 | "SAQ task: push_file -- rsync-over-SSH push" | tightened | every transport invariant stays; RESEARCH / Plan 50-04 pointers are in `git log` (Phase 50) |
| push.py | 58-65 | "phaze-2qpn: rsync's --timeout is an I/O-INACTIVITY timeout" | tightened | the rule and the kill-a-healthy-transfer consequence stay; the old ~630s fixed cap is bead phaze-2qpn |
| push.py | 68-75 | "WR-03: the SAQ job-net timeout a producer MUST stamp" | tightened | the layering rule and its reason stay |
| push.py | 126-144 | "The single source of truth for a pushed file's compute-scratch path" | tightened | the seam, the failure mode and the MUST stay; "before this function they were two f-strings" is bead phaze-l0ec0 |
| push.py | 165-175 | "D-04 (MCOMP-03): the host + scratch dir + user come from the payload" | tightened | rule stays; "byte-identical to every pre-existing caller" is history in `git log` |
| push.py | 205-211 | "D-04: the remote target (``push_ssh_host`` + ``cloud_scratch_dir``)" | tightened | required set and the keep-the-field rule stay |
| push.py | 221-227 | "WR-03: the timeout layering MUST stay inner(rsync) < outer(asyncio)" | tightened | rule and consequence stay |
| push.py | 250-261 | "phaze-c53x: every raise here ... is now acked" | tightened | the ack rule, the SUBMITTED-forever consequence and both no-report cases stay; the sibling-task list is visible in each task |
| push.py | 289-303 | "phaze-2qpn: size-derived total wall-clock budget" | tightened | the stat fallback, the off-load reason and the zero-await ordering rule stay (phaze-2yjf, phaze-piqai) |
| s3_upload.py | 52-57 | "phaze-g37f: the asyncio.wait_for guard is applied PER PART" | tightened | rule and the every-multi-part-file-times-out consequence stay |
| s3_upload.py | 89-102 | "phaze-oj7x: the EXPLICIT SAQ retries a producer MUST stamp" | tightened | retries=0, the dead-URL replay, the key release and the must-be-explicit rule all stay |
| s3_upload.py | 132-136 | "phaze-2yjf: open() off-loop too, not just the reads" | tightened | rule stays; "phaze-1lvp only off-loaded fh.read" is bead phaze-2yjf |
| s3_upload.py | 147-154 | "phaze-1lvp: read each 64 MiB (default) part off-loop" | tightened | rule and the false-DEAD consequence stay |
| s3_upload.py | 215-231 | "phaze-lssv: a terminal/transfer failure" | tightened | both rules (callback; the httpx.HTTPError/OSError tuple) and their consequences stay; "previously bypassed this handler" is bead phaze-7lxp |
| s3_upload.py | 243-249 | "phaze-jsrt: the completion callback sits OUTSIDE" | deleted | the same rule and consequence are the function docstring's last paragraph, which stays (base lines 194-200) |
| heartbeat.py | 15-20 | "phaze-mvq8z.9 -- ADR-0019 (runtime config hot-reload) §14" | tightened | rule stays with a filename pointer to `docs/design/0019-runtime-config-hot-reload.md` §14 |
| heartbeat.py | 22-35 | "Phase 46 — why a background task, not a SAQ CronJob" | tightened | the never-a-CronJob rule and the DEAD consequence stay; the "~50 min" incident and the pebble history are in `git log` (Phase 46) |
| heartbeat.py | 239-251 | "phaze-xuec1 -- liveness must reflect the ability to CONSUME the queue" | tightened | rule, withhold-then-SIGTERM stay; the dated incident (1h41m of false-alive beats) is bead phaze-xuec1 |
| heartbeat.py | 329-333 | "phaze-kaf2 -- the try/except above catches RAISES, not HANGS" | tightened | rule stays |
| heartbeat.py | 361-367 | "``PHAZE_AGENT_HEARTBEAT=false`` exists to stop a worker REPORTING" | tightened | rule stays; "send_heartbeat was the only caller" is bead phaze-mvq8z.21 |
| reconcile_cloud_jobs.py | 36-50 | "phaze-1q4g -- A NODE-LOSS RE-DRIVE IS BOUNDED, NOT FREE" | tightened | the separate budget, the pod bound and the `podReplacementPolicy: Failed` rule stay; the 8-pods-over-5-days incident is `docs/k8s-burst.md` (node-loss bullet) and `docs/spikes/phaze-wcrb-oom-multiplier-forensics.md` §5 |
| reconcile_cloud_jobs.py | 69-84 | "A REAL SECOND BYPASS, found here and FIXED by phaze-2mwyo" | tightened | the `cloud_budget` rule and why the reaper must keep deleting stay; the two-chains forensics is `docs/k8s-burst.md` ("The budget now OUTLIVES the sidecar row"). The old text also carried a file-id prefix from live data, now gone from the source |
| reconcile_cloud_jobs.py | 86-104 | "phaze-202e -- NO WALL CLOCK MAY KILL A RUN" | tightened | the rule and its reason stay; the 2026-07-28 incident figures are `docs/configuration.md` (`active_deadline_seconds`) and `docs/design/0012-verification-fidelity-and-operator-attribution.md` §3 table ("The three incidents") |
| reconcile_cloud_jobs.py | 212-227 | "The per-row reconcile unit's shared environment" | tightened | what is deliberately left out stays; the CodeScene finding count is bead phaze-bk9el.8 |
| reconcile_cloud_jobs.py | 297-301 | "phaze-202e narrowed the ONE caller" | tightened | rule stays |
| reconcile_cloud_jobs.py | 348-352 | "THE REPLACEMENT FOR THE WALL CLOCK" | tightened | rule stays; incident as for 86-104 |
| reconcile_cloud_jobs.py | 473-484 | "D-04/D-12: swap the retired FileRecord.state write" | tightened | the CAS-owns-status rule and the attempts-marker rule stay; "fixing the shadow violation live on main today" is history in `git log` |
| reconcile_cloud_jobs.py | 537-554 | "phaze-nq3c: COMMIT before returning" | tightened | both rules (commit releases the advisory lock; persist the node-loss verdict) and their consequences stay; "the ONLY non-committing exit" is bead phaze-nq3c |
| reconcile_cloud_jobs.py | 658-674 | "phaze-32wz (pending-vs-vanished, the TOCTOU this closes)" | tightened | the record and the hold/terminalize rule stay |
| reconcile_cloud_jobs.py | 684-693 | "Why a SEPARATE counter rather than making node loss charge" | tightened | the reason stays; the pod-count formula stays in the module docstring; incident as for 36-50 |
| reconcile_cloud_jobs.py | 716-726 | "phaze-mwbz3: the still-terminating deferral below commits" | tightened | the fallback rule stays; the why is the comment in `_redrive_under_ceiling` (base 547-554), which stays |
| reconcile_cloud_jobs.py | 889-902 | "phaze-1b39 / phaze-32wz: this row has PENDING CONFIRMATION" | tightened | both entry cases and the hold/terminalize rule stay |
| reconcile_cloud_jobs.py | 946-962 | "Admission state alone says nothing about progress" | tightened | the wedge and never-a-wall-clock rules stay; the phaze-uui9 gate history is bead phaze-uui9; incident as for 86-104 |
| reconcile_cloud_jobs.py | 1074-1081 | "phaze-pe41d: an unrecognised condition set" | tightened | rule stays |
| reconcile_cloud_jobs.py | 1098-1110 | "Phase 70 (MKUE-01/D-04): ``kube`` is THIS row's owning backend" | tightened | the per-cluster rule stays; "a pure decomposition, not a behaviour change" is bead phaze-vu88k.7 |
| reconcile_cloud_jobs.py | 1159-1169 | "The every-minute cron body (D-01/D-03; phaze-i3pkb.1), Phase-69 SCHED-05 form" | tightened | the per-backend rule and the double-owner reason stay |
| release_awaiting_cloud.py | 1-19 | "Control-side tiered multi-backend drain" | tightened | the single-driver, snapshot and one-transaction rules stay; the Phase 49/50/69 history is in `git log` |
| release_awaiting_cloud.py | 88-98 | "DRAIN-02: the per-probe availability timeout" | tightened | the must-equal rule, why it is not imported, and the hung-probe consequence stay |
| release_awaiting_cloud.py | 135-139 | "phaze-2al7q.3: ONE cursor per band" | tightened | rule, reason and the ceil(70k / 500) production-scale bound stay; the single-cursor history is bead phaze-2al7q.3 |
| release_awaiting_cloud.py | 202-211 | "Both halves of the D-04 budget" | tightened | both halves and the reaper reason stay |
| release_awaiting_cloud.py | 287-310 | "The environment ONE tick's paged FIFO walk routes against" | tightened | the frozen-bindings rule and what is left out stay; the finding count is bead phaze-bk9el.27 |
| release_awaiting_cloud.py | 684-711 | "phaze-9sqa: the FIFO fetch is a PAGED keyset walk" | tightened | the walk, the per-band cursor bound and the sole-transaction-owner rule stay; the decomposition history is beads phaze-1i0h6.9 and phaze-bk9el.27 |
| release_awaiting_cloud.py | 794-802 | "CR-02 safety net (T-50-cron-raise)" | tightened | rule stays |
| agent_worker.py | 17-35 | "Queue name resolution (D-16 step 5 + D-18)" | tightened | the dual-source guard stays; the Docker invocation example (with an example queue name) is `docker-compose.agent.yml` |
| agent_worker.py | 138-158 | "The compute-only startup janitor's worker" | tightened | both liveness rules (durable jobs survive restart; age alone is not a proxy) stay; "the original docstring's safety claim predates Phase 36" is bead phaze-8z4u |
| agent_worker.py | 189-194 | "Design (bead phaze-xuec1, \"Startup ordering\")" | tightened | rule stays; the dated incident and the host names it named are bead phaze-xuec1 |
| agent_worker.py | 251-267 | "The age ceiling (phaze-8z4u)" | tightened | both rules and the skip-on-probe-failure rule stay; the retired `analysis_inner_timeout_sec` name is bead phaze-w55w1 |
| agent_worker.py | 317-325 | "phaze-mvq8z.5: the reloadable-config store" | tightened | the implementer decision (fail fast) stays verbatim in substance |
| agent_worker.py | 327-332 | "phaze-mvq8z.8: re-apply configure_logging" | tightened | the ordering rule stays |
| agent_worker.py | 338-343 | "phaze-mvq8z.9: hand the store to the heartbeat loop via ctx" | tightened | rule stays with a pointer to `docs/design/0019-runtime-config-hot-reload.md` §14 |
| agent_worker.py | 391-398 | "D-14: run the compute-only scratch janitor off-loop" | tightened | rule stays |
| agent_worker.py | 427-435 | "Bound concurrent essentia analysis children" | tightened | the live-resize rule stays; the pebble history is in `git log` |
| agent_worker.py | 606-611 | "quick-260707-g84 memory-safety ceiling" | tightened | the ceiling rule and the OOM consequence stay; "PR #218" history is in `git log -S 'PR #218'` |
| agent_worker.py | 625-630 | "Phase 36: built via the single `build_pipeline_queue` seam" | tightened | rule stays |
| agent_worker.py | 641-649 | "The pause check does NOT return on a bounce" | tightened | the rule and the error-storm consequence stay; "an earlier version of this docstring claimed" is bead phaze-35eiv |
| _shared/deterministic_key.py | 3-7 | "Generalizes the Phase-32 ``process_file:<file_id>`` deterministic-key fix" | tightened | rule and reason stay; the 2026-06-11 queue-doubling incident is `docs/architecture.md` |
| _shared/deterministic_key.py | 30-52 | "NOTE -- WHY ALL FOUR ``except Exception`` HANDLERS HERE ARE DELIBERATELY BROAD" | tightened | the do-not-narrow rule, its structural reason and T-45-03 stay in 12 lines |
| _shared/deterministic_key.py | 98-104 | "Each builder maps a job's kwargs" | tightened | the must-cover rule stays; the Phase 53/55 sequencing is in `git log` |
| _shared/deterministic_key.py | 157-162 | "THE WRITE-SIDE HALF of the replay-safety invariant" | tightened | rule stays; the 430 / 2,512 row figures are `docs/design/0004-ledger-replay-safety.md` (lines 28-31) |
| _shared/deterministic_key.py | 278-280 | "Extracted from :func:`increment_completed`" | deleted | the extraction is bead phaze-bk9el.27; the module docstring still explains the broad catch |
| _shared/deterministic_key.py | 325-341 | "Two best-effort actions, both gated on" | tightened | both actions, the terminal-clears rule and the ownership-guard pointer stay |
| _shared/stage_control.py | 20-31 | "``SENTINEL = 9999999999`` is a fixed epoch-seconds value" | tightened | both rules stay; the 37-RESEARCH / Plan pointers are planning history in `git log` |
| _shared/stage_control.py | 44-58 | "So a stage pause parks the QUEUED backlog" | tightened | the retry-bypass gap, why widening `_PAUSE_SQL` cannot fix it, and the second enforcement point all stay |
| scan.py | 3-16 | "scan_directory (Phase 27 D-11..D-14)" | tightened | rules stay; the retired `services/ingestion.py` lineage is in `git log` |
| scan.py | 94-102 | "Mirrors ``_count_ingestible`` (phaze-bfd1)" | tightened | the zero-yield starvation reason stays; the order in which the two walks were moved off-loop is beads phaze-bfd1 and phaze-j54q |
| scan.py | 117-125 | "This whole function is dispatched via ``asyncio.to_thread``" | tightened | the false-DEAD consequence stays |
| scan.py | 135-147 | "Clamped to ``agent_file_chunk_max`` (phaze-flxrz)" | tightened | the clamp and the crash-loop consequence stay |
| scan.py | 167-172 | "phaze-0p90: count per-FILE read failures too" | tightened | the listable-dirs/unreadable-files case and its consequence stay; the dated incident id is quick task 260608 in `docs/audits/documentation-inventory.tsv` |
| scan.py | 193-198 | "phaze-bfd1: the entire synchronous os.walk runs OFF the event loop" | tightened | reduced to a pointer to `_count_ingestible`'s docstring, which keeps the reason |
| scan.py | 377-380 | "phaze-vu88k.7: the same four phases" | tightened | the single-handler rule stays; "a pure decomposition" is bead phaze-vu88k.7 |
| scan.py | 408-419 | "os.walk silently swallows a PermissionError" | tightened | rule and consequence stay |
| execution_filesystem.py | 16-24 | "Sibling names (phaze-i2eqh)" | tightened | the fixed-length rule, its consequence and the legacy-marker recognition stay; the ~53-byte / 205-byte figures are bead phaze-i2eqh and `git show b2e3c32c:src/phaze/tasks/execution_filesystem.py` |
| _shared/queue_defaults.py | 3-35 | "Background ... SAQ 0.26.3's ``Worker.__init__`` does **not** accept" | tightened | the constraint (Worker rejects the keys; apply per Job; never clobber an explicit value) stays in 10 lines; the "previously passed ... the fix" story is `git show b2e3c32c:src/phaze/tasks/_shared/queue_defaults.py` lines 11-27 |
| _shared/queue_defaults.py | 37-69 | "Per-function job policy (phaze-plpnf, re-shaped by phaze-w55w1)" | tightened | the NULL-bounds replay mechanism, its consequence, the pin-and-cap rule and the execute entry stay; the dated 2026-08-11 log observation and the old 7200s producer policy are bead phaze-plpnf |
| _shared/queue_defaults.py | 103-109 | "phaze-w55w1 changed ``timeout`` from a FLOOR" | tightened | the pin-never-floor rule and why stay |
| _shared/queue_defaults.py | 172-176 | "The hook is registered via ``Queue.register_before_enqueue(...)`` from each role's settings module" | deleted | the registration site it named was wrong (registration is in `tasks/_shared/queue_factory.py`, whose docstring says so); the remaining sentence stays |
| tag_write.py | 3-15 | "DIST-01 gives the application server NO media mount" | tightened | the constraint (no api mount; the agent does the disk work; the mount must be read-write, and the test that pins it) stays; the symptom of the pre-fix bug (`[Errno 2]` under a permissions toast) is bead phaze-6bkk |
| tag_write.py | 132-137 | "IMPLEMENTER'S DECISION, NOT THE OPERATOR'S (bead phaze-2zeu0)" | kept | unchanged: an attribution with its four parts |
| submit_cloud_job.py | 19-27 | "The seat that allocates the pod's TELEMETRY IDENTITY (phaze-w15ju)" | tightened | rule and reason stay; the 84.4% measurement is `docs/design/0017-telemetry-export-topology.md` (line 315) |
| submit_cloud_job.py | 114-131 | "phaze-w15ju: allocate this pod's BOUNDED TELEMETRY IDENTITY" | tightened | the commit-before-POST order, its crash reasoning and the separate-session rule stay; the duplicated "why this seat" paragraph points at the module docstring |
| _saq_reap.py | 15-42 | "``'aborting'`` was the first such status found" / "WHAT IS DELIBERATELY *NOT* SHARED, AND WHY" | tightened | the write-once rule and the keep-the-alias constraint stay in 8 lines; the 2,413 / 2,411 figures are `docs/configuration.md` and `docs/architecture.md`; the clone-diff analysis (~24% / ~18%, 19 of 23 lines, zero co-changes) is bead phaze-bk9el.27 and `git show b2e3c32c:src/phaze/tasks/_saq_reap.py` lines 21-42 |
| _saq_reap.py | 52-61 | "The bound is PER-ROW" | tightened | rule and race consequence stay; the then-7200s / 900s history is bead phaze-lqkz |
| _saq_reap.py | 62-73 | "``timeout: 0`` rows are EXCLUDED" | tightened | the exclusion, the COALESCE trap and the not-NULLIF rule stay |
| cue_write.py | 3-20 | "``POST /cue/{tracklist_id}/generate`` used to call ``write_cue_file`` inside the api process" | tightened | the no-mount constraint, the record-every-write rule and the outcome contract stay; the pre-fix symptom and the fire-and-forget history are beads phaze-6bkk and phaze-bujj6 |
| _shared/queue_factory.py | 1-20 | "Single ``PostgresQueue`` construction seam for the pipeline (Phase 36)" | tightened | the one-seam rule, the hook order and the no-`queue.redis` rule stay; the Redis-to-Postgres migration framing is in `git log` |
| aborting_reaper.py | 30-52 | "THREE GUARDS, all load-bearing" | tightened | replaced by a pointer to `tasks/_saq_reap.py`, which holds all four guards in full (its lines 44-77 at base); the CAS reason this reaper depends on most stays |
| aborting_reaper.py | 59-64 | "SIBLING (phaze-o0n6)" | deleted | folded into the pointer above; "byte-equivalent to the literal it replaced" is bead phaze-o0n6 and `git show b2e3c32c:src/phaze/tasks/aborting_reaper.py` |
| metadata_extraction.py | 92-97 | "phaze-j8bj: mutagen's full tag parse" | tightened | rule and the false-DEAD consequence stay |
| active_reaper.py | 30-33 | "That last point CORRECTS the optimistic note" | tightened | the conclusion (the sweep does not keep up) stays; the note it corrected is no longer in `services/queue_introspection.py` |
| active_reaper.py | 86-90 | "phaze-w55w1: ``process_file`` was the motivating example" | tightened | the exclusion and who owns `process_file`'s liveness stay |
| ledger_reaper.py | 140-144 | "phaze-qyqig: every row this reap actually deletes" | tightened | the must-count rule stays; the 176-row figure stays in this module's docstring |
