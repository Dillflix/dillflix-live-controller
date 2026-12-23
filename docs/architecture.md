# Architecture and delivery scope

The controller owns scheduling, persistent intent, result matching and durable Play/status/Cancel tokens. Prime Player owns application execution and runtime evidence. `controller/prime_player/` implements bounded asynchronous service RPCs and label matching; `controller/executor/` contains the shared token API, store and worker. There is one real execution path. See [workflow and setup](prime-player.md).

Prime acquisition is capped at 300 seconds across search, VPN fallback, runtime
startup and verification. Schema 22 tightens existing shared/device policies and
pending coordinator deadlines. The executor also enforces the cap from its
persisted acceptance time, including after restart and for direct API requests;
submitted request bodies/hashes and remote operation IDs remain immutable.
Timeout enters the normal cancellation path and does not imply playback stopped
until cleanup is acknowledged. It does not count as proof an event has ended.

Teamarr supplies the scheduled catalog and event lifecycle. Optional [dynamic idle sports](idle-sports.md) adds a separate Prime-catalogue source with per-device, short-lived nominations, below scheduled and manual intent. A fresh native Prime `Ended` signal also completes the selected EVENT when it matches the owning, previously verified live playback attempt. A station ending does not complete its TV programme. Stopping, switching, pausing, errors and missing evidence do not complete events. The controller does not collect screenshots, accessibility labels or MediaSession state for execution. Screen streaming is a separate view-only feature.

Prime completion is written atomically to the executor report and durable content status. Its source is `prime_player`, the operation becomes `completed`, and the next planning cycle selects the next eligible event and removes the completed reservation. Session, attempt, requested/resolved content, native current content, freshness, live resolution and current intent/ownership must all match. Completion invalidates outstanding lifecycle lookups and stops further feed revalidation for that event, preserving it across restarts and later Teamarr live responses. Evidence age does not reopen a completed event.

## Responsibilities

Catalogue planning is prepared in a read-only WAL snapshot before requesting
the writer slot. Schema 23 tracks catalogue, content-status and entitlement
generations with SQLite triggers; the handoff checks these plus the device fields
used by catalogue projection. Relevant changes discard preparation and rebuild
it before the mutation body runs. Unrelated heartbeats, logs and executor polling
do not invalidate preparation. Preparation retries are bounded; mutation
bodies and post-commit effects are never replayed. Allocation and intent checks
still run atomically under the writer lock. Plan cleanup and crossed lifecycle
time boundaries refresh only affected entries. Single-event entitlement results
and pinned status checks query their own IDs instead of the full catalogue.

Preparation is scoped to the operation. A blocked playback tick does no catalogue
projection; an active stream includes peer catalogues only for an idle fleet
allocation. The read/write fence includes availability and allocation inputs so
concurrent resume/claim changes rebuild preparation. Completion cleanup that
opens a new allocation defers it to the next tick instead of projecting under
the writer. Entitlement preparation reads only unfinished work and denials due
for rescheduling, for one stream; an in-flight check skips projection entirely.
This prevents every worker from rebuilding both catalogues on every tick.

Production catalogue projections are reused per event across coordinator ticks,
overview and display reads. Schema 24 records an event's revision when its source,
status or entitlement changes. The covering contents-ID index and this compact
revision table identify misses without reading all source snapshots. A single
status/check update rebuilds only that event. Each key also includes that event's
pin and manual completion, discovery settings and account scope; different stream
pins do not duplicate the rest of the catalogue. Deletion revisions survive as
tombstones, so reinserting an ID cannot reuse a cached identity.
Rollback to a schema-23 image requires its pre-upgrade database backup, since
older versions reject schema 24; preserve both during deployment.

Misses are fetched and projected in a batch, outside the cache lock. Concurrent
readers coalesce only the same event identities; unrelated cold builds cannot
block existing cached views. Overlapping batches publish their own misses before
waiting on peers to avoid wait cycles. A scheduled start, evidence expiry or
backwards clock movement invalidates the affected event even without a write.
Callers receive independent objects from compact immutable JSON. Retention is
bounded to 64 MiB/16,384 event entries, including revisions and stream variants;
oversized events are returned without retention. Only read-only snapshots can
populate it, so rolled-back writes cannot publish stale data. Demo observations
retain their per-read simulated timestamps and bypass this production cache.

The one-second coordinator still checks current ownership, intent, requests,
deadlines and allocation under its transaction; decisions and playback evidence
are not cached. Monitoring projects only the observed event, including when it
must validate a route or confirm completion inside a write transaction.

Slow overview reads log separate catalogue, cards, activity/job, stream, team,
entitlement and preview timings. Response logging measures JSON encoding and
total HTTP time separately, including web-worker queueing. Slow cache reads also
report hits, built/waited event counts, retained bytes and lookup/build/wait/decode
times, distinguishing invalidation, contention and copying. These diagnostics
contain durations and stage names, never response bodies or credentials.

Schema 25 adds a covering entitlement index for routine card, queue and seed
reads, keeping those scans out of the table containing large retained audit
bodies. Feed replacement deactivates only missing active rows. Import receipts
still advance, but unchanged upstream observation timestamps do not invalidate
event projections or planning preparation: lifecycle freshness continues to use
the earlier of the receipt and upstream observation. Changed snapshots,
availability, source evidence and actual receipt-based observations still
invalidate their entries. No-op updates do not advance planning generations.

The cache retains only the newest revision of each event/scope/pin variant.
Source snapshots are stored separately from presentation fields within each
entry. Admin/public overviews decode only the presentation fields instead of
decoding and immediately discarding every complete source record. Execution,
matching and planning still receive the complete unmodified snapshots.
Concurrent older WAL readers can still compute and return their snapshot's
correct value without replacing the newer cached revision. Memory remains
bounded. Exhausted optimistic preparation raises `PreparationChanged`, not a
fabricated SQLite lock error. Workers defer to their next pass without changing
queue state; HTTP commands return a retryable 503 before any mutation executes.
Actual SQLite lock errors retain their holder diagnostics. Rollback from schema
25 to an older image requires the pre-upgrade database backup.

Playback and entitlement preparation now retain compact planning projections as
well. Ranking, allocation and report validation do not decode every provider
snapshot on each tick. After selection, the complete source is loaded for only
that event from the same fenced write transaction. Catalogue/route preparation
and the durable playback request still receive the original, unmodified source.
Explicit full-item callers retain their previous contract. The display endpoint
also ranks compact projections and hydrates only its bounded visible cards;
away/home detail and score positions are preserved. All reads still apply current
intent, ownership and lifecycle boundaries; this is not a timed response cache.

Teams, job history, configuration export, artwork reads and previews use
`query_only` snapshots, like the overview. They neither reserve a writer nor
invoke commit hooks. Feed imports encode snapshots, consolidate teams and compute
entitlement identities before the atomic publication transaction. This keeps
catalogue construction and unrelated read traffic out of routine writer holds.

For rule-based RedZone, the independent status adapter queries the original day's
NFL results and broadcast links in one paginated Teamarr snapshot. Completion
requires a nonempty union of saved/current linked identities, with every game
present and explicitly final/cancelled. It reports `teamarr_related_events`,
preserving the oldest supplied status acquisition time. No games, missing games,
unknown status, overrides or expired estimates do not establish completion.
Nonterminal checks preserve fresh listing evidence and its launch eligibility.
This runs in the shared status worker, never during a UI or overlay read.

### Capture overlay

The optional broadcast overlay is a read-only projection of one stream's
accepted playback and current executor request. It reads retained records in one
snapshot without constructing the catalogue, polling a player or changing
intent. Fresh physical playback takes precedence over a desired replacement;
acknowledged or uncertain Play dispatch suppresses the card only within its
existing ownership and deadline. Merely entering a launch phase is insufficient.
The capture process polls off-thread, enforces a five-second maximum lease and
renders fixed public copy. Expired/unavailable data hides the card independently
of HTTP progress. One optional GStreamer overlay precedes the hardware fanout;
video/audio keep their existing outputs. See [deployment and state table](broadcast-overlay.md).

### Shared plan and independent streams

The optional server-side device registry binds stable IDs to player sockets and
ADB serials. A controller runtime and executor worker belong to exactly one
binding; serial mismatches are rejected before player mutations. Coordinator
leases, worker locks, attempts, manual ownership and network state remain device-scoped. Feed discovery,
subscription discovery, lifecycle lookup and database maintenance run once for
the shared catalogue. All configured streams use the same Prime account.

Schema 15 adds a canonical `fleet_plan` metadata record. Plan, rules, team ranks,
manual completions, public permissions and global preferences are projected to
device payloads in the same transaction; revisions advance on affected streams.
VPN location policy is shared; automation mode and actual playback are independent. Existing clients
can still address `living-room`; selected-device overviews include safe stream
summaries, and the shared schedule may use access confirmed on any stream.
Execution still requires that stream's own access and network evidence.

Schema 18 shares VPN policy with the other planning preferences. Upgrade adopts
the primary stream's saved policy (or the first configured stream with a policy
when the primary has none), archives prior values in `legacy_device_vpn_policies`,
and projects the policy to all streams. Subsequent edits and undo from any stream
update all revisions atomically, and new streams inherit the policy. Logical
targets such as `toronto` resolve through each player's own profile inventory;
pairing, OpenVPN profile UUIDs and connection evidence remain local to that player.

Schema 17 consolidates subscription discovery into one account catalogue and one
background queue. Existing current-identity positive receipts are reused across
streams; adding a device does not seed another schedule scan. The legacy
`event_entitlements.device_id` column stores a stable account anchor from
`entitlement_account`, not the player that must execute a check. Original
per-device receipts are retained in `entitlement_migration_archive` until their
events leave the normal retention window. Source device/session/network evidence
remains in receipts. Older controllers cannot reopen this schema.

Only the root runtime starts the entitlement worker. It selects an available
player, prefers idle screens, and can use another player when one is busy or
unavailable. One shared dispatch lock, account lease and atomic job claim prevent
duplicate background searches; manual checks from either stream coalesce into the
same job. All streams read the same compact entitlement projection and queue.
Foreground positive evidence from either player settles that shared job and fences
late background results. Local route failures stay in each device's `prime_access`.
The selected player still checks its current feed, network, session and live
playback before reporting success. Prepared playback data is not transferred
between player sessions.

Allocation reserves an event within the coordinator's write transaction before
catalogue work starts. Other streams exclude pending assignments and retained
physical attempts. Existing playback keeps its claim through uncertain monitoring
or pause; it is not safe to launch a duplicate merely because observation is late.
Idle streams are assigned eligible unclaimed events using shared priorities and
their individual access. Forecasts account for the number of active streams but
cannot promise future provider access or device availability.

An issued catalogue check keeps a bounded reservation while schedule status is
temporarily unknown. Its original deadline, plan revision, intent, event identity,
route and subscription eligibility still apply. Completion, pause and manual
control invalidate it. A ready result retains the normal 60-second handoff window;
the coordinator must still confirm current launch eligibility. Superseded reads
are discarded without recording an entitlement failure or imposing its retry
delay. Exports retain the rejected guard values and every stream's allocation.

Player services use independent state/socket directories and hold a per-serial
host lease before provisioning. Adding a stream never provisions another capture
output automatically. See [setup and acceptance](multiple-streams.md).

Catalogue work is scheduled only after its staging transaction commits. WAL
readers must never reject a newly queued probe because its own transaction is
still uncommitted. Rollback does not dispatch the probe.

A busy playback-monitor response defers the read for five seconds without
withdrawing existing evidence or extending its expiry. Expired evidence, changed
sessions and negative playback observations still require revalidation.

During launch verification, busy or uncertain health or attempt reads retain the original
playback attempt and retry observation after five seconds. They do not fail the
launch or trigger cancellation, stopping, another play request, or network
fallback. The original navigation deadline and ownership/cancellation checks
still apply; successful verification clears the observation error.

Network acquisition also retains its operation ID and original deadline when a
health or VPN-status read is busy or unavailable. Read-only inspection retries
every two seconds, rechecking intent, cancellation and policy revision. A player
service restart does not itself fail the job or send VPN cancellation. Only an
explicit `not_found` status permits submission of the saved request, using a fresh
control receipt; terminal failure and expired deadlines still settle normally.

Admin/public overviews, executor reports and queue selection use SQLite read-only
snapshots instead of reserving the writer lock. Executor maintenance and queue reads
run off the event loop. SQLite BUSY/LOCKED errors defer the worker with 1, 2, 4, then
5-second backoff, reloading durable intent on each retry. Navigation and monitoring
do not convert lock contention into playback failure. Existing persisted attempt IDs
and cancellation receipts control reconciliation; a lost post-launch database write
does not cause a second Play request. Other database errors still stop the worker
visibly. Health/diagnostics expose `executor_database` state and the next retry time.

Controller background loops are supervised independently. An escaping exception
(including failure to claim the catalog lease or to save an error report) restarts
that loop with 1, 2, 4, 8, 16, 32, then 60-second backoff. A run lasting a minute
resets this backoff. Shutdown cancellation still drains in-flight database work
and never restarts a loop. Worker health is held in memory so a failed database
write cannot conceal the error or prevent a restart. `/api/health` and diagnostic
exports include each worker's state, failure count, error type, SQLite error code
when available, and next retry time. `/healthz` remains web-process liveness.

Schedule health is evaluated at read time: a successful feed older than two refresh
intervals (at least 60 seconds), or a retrying/stopped feed worker, is degraded.
The overview's existing schedule warning then appears even if the last persisted
health record still says successful. Reading health does not renew evidence or
modify the retained catalog; a fresh complete snapshot clears the overdue warning.

| Module | Responsibility |
| --- | --- |
| `controller/teamarr.py` | Fetch a complete paginated Teamarr catalog and cached team rosters; validate provider identities |
| `controller/planner.py` | Project catalog cards, qualify viewing options, rank live candidates, and preview estimated manual windows |
| `controller/service.py` | Apply revisioned commands, retain commitments, expose read models, and refresh the catalog/team directory |
| `controller/coordinator.py` | Stage playback intent, deliver/inspect requests, validate results, enforce deadlines, retry cancellation, and reconcile observations |
| `controller/recovery.py` | Compare coverage routes, track playback evidence recovery, and probe an unavailable playback service |
| `controller/playback.py` | Adapter protocol and persistent simulator |
| `controller/executor/` | Durable tokens, public API, worker scheduling and cancellation obligations |
| `controller/prime_player/` | Async service client, label matching, launch/status orchestration and read-only diagnostics |
| `controller/prime_ownership.py` | Service ownership receipts and manual input bridge |
| `controller/content_status.py` | Independent lifecycle lookup contract, evidence validation/persistence, freshness projection, and refresh worker |
| `controller/database.py` | Versioned SQLite migrations, records, edit history, activity, command receipts, and leases |
| `controller/maintenance.py` | Retain recent history while preserving user and recovery references |
| `controller/ops.py`, `controller/storage_lock.py` | Consistent SQLite backups, validation, offline restore, and cooperative process exclusion |
| `controller/soak.py` | Isolated accelerated multi-day recovery and retention exercise |
| `controller/screen.py`, `controller/screen_capture.py` | Shared, on-demand view-only ADB/scrcpy capture; independent of planner and playback evidence |
| `controller/fixtures.py` | Explicit sample lifecycle transitions, independent of estimated end times |
| `controller/api.py` | Same-origin HTTP API, update notifications, and built frontend |
| `controller/current_playback.py`, `controller/artwork.py` | Accepted live-event projection and matchup/provider artwork selection |
| `frontend/src` | React interface using server state rather than an independent browser watch plan |

## Event-loop responsiveness

Content-status preparation and result writes, entitlement dependency probes,
claims/progress/completion, catalogue health/result persistence and playback
monitor persistence run through cancellation-drained worker calls. Each complete
SQLite transaction stays on its worker thread; shutdown waits for an in-flight
transaction before releasing ownership. Page-update streams read WAL snapshots
in workers rather than taking the writer lock. Large overview/events responses
and diagnostic redaction/JSON rendering are also constructed off the event loop.
The thread-stack watchdog remains enabled to identify further synchronous paths.

Schema 16 stores a compact entitlement read projection alongside full retained
evidence. Insert/update triggers maintain it in the same transaction; migration
backfills existing records once. Page, ticker and planner reads use this summary
instead of repeatedly parsing full model/catalogue responses in SQLite. Shared
browsing projects each stream once and reuses decoded event snapshots for lifecycle
evaluation. Neither optimization caches playback freshness or creates new evidence.
Routine catalogue reimports and positive-playback checks also use the compact
identity projection. Entitlement queue sorting reads scheduling columns and loads
the full retained evidence only for the selected check, keeping bulk response
decoding outside routine writer transactions.
Browser polling and update notifications share one in-flight overview read with
a 30-second timeout; a later poll cannot permanently discard a slower response.

For physical acceptance using the deployed supervisor and persisted adaptation,
see [production recovery acceptance](production-recovery-acceptance.md).

## Selection rules

Public access defaults to proxy authentication. Explicit guest mode permits only
the public HTTP page, assets and API without identity, attributing requests to
Guest in the user priority tier. By default, admin HTTP and WebSocket routes
require the admin proxy in guest mode; a missing proxy secret never grants
legacy admin access in that mode. Explicit `CONTROLLER_ADMIN_AUTH_MODE=trusted-lan`
permits direct admin HTTP and WebSocket access without identity. Guest API
actions retain their user actor and priority even in this mode. See
[public/guest configuration](public-app.md).

An executor-accepted launch remains pending when its event status temporarily becomes unknown and the planner has no other eligible selection. Acceptance is established by the persisted executor job identity, independently of display phases such as searching, network recovery or verifying. It retains the same request, intent and deadline. Fresh, valid playback verification can complete that existing request during the uncertainty. Explicit lifecycle changes, withdrawn routes, changed intent, manual control and the original deadline still invalidate it. Unknown status never authorizes an unaccepted or new launch, even if its display phase resembles an active request.

1. Candidates need live status and at least one permitted viewing option. Prime events with fresh scheduled status can also initiate search once their scheduled start is reached. Active Teamarr broadcasts explicitly reporting unknown status can do the same while their feed evidence is fresh; Prime must confirm an entitled live match before playback is requested. Locked-feed evidence temporarily excludes unchanged viewing options. A recent failed attempt temporarily defers that content. Inactive catalog entries remain candidates only when already observed or manually committed, and do not qualify for the unknown-broadcast search exception.
2. The first eligible admin watch-plan entry wins, then the first eligible user request. Order within each source tier only matters during overlap; all other entries remain reserved for their remaining live windows. Legacy entries are admin-owned. Both the planner and preview enforce this order; the public API cannot change admin ownership. See [public access](public-app.md).
3. Otherwise, the first enabled matching rule wins. Conditions within a rule are ANDed. Within that tier, the best team rank wins, followed by the current event, scheduled start, and opaque content ID for stable ties.
4. Existing verified playback on a still-permitted route is retained if its content status becomes unknown, unless a higher manual choice is confirmed live. Missing playback evidence grants a bounded recovery grace instead. Editing a future reservation does not accidentally clear this protection.
5. Automatic changes respect minimum viewing time, cooldown, and same-tier switching while current playback remains verified. Manual choices bypass automatic dwell restrictions.
6. If no eligible live event exists, the controller waits. It never selects a replay as filler.

The phase matcher uses explicit provider season metadata. It does not guess playoffs from dates or title strings. Missing stage metadata is `unknown`; rules requiring a stage will not match it. Broadcast and session entries can have no teams. A team's ranking key is `provider:league:id`, preventing provider IDs shared by two leagues from colliding.

Expected viewing windows are estimates only. They cannot guarantee uninterrupted viewing of two overlapping live events. The interface makes the chosen overlap order explicit. Confirmed ended and cancelled entries are removed from the watch plan. Delays, postponements, unknown status, and failures preserve commitments.

Prime selection also inspects the matched parent event's broadcast choices before
advancing playback intent. The chosen child GTI retains its parent association and
original Teamarr viewing-option ID. The deployment policy prefers English or
unlabeled feeds, skips explicit other languages, and keeps unlabeled audio language
unknown. Each child needs its own entitlement and LIVE evidence. Prepared results
remain fenced by plan revision, intent, service session, runtime generation and age.

When that parent supplies no playable preferred broadcast, selection continues
through other independently matched parent tiles in the search response. It stops
on a suitable live feed; failed, incomplete or ambiguous alternatives prevent a
definitive exclusion. Both preflight and direct launches use this loop and retain
each parent's evidence. See [multiple-parent selection](prime-parent-selection.md).

A LIVE/ENTITLED listing marked UNAVAILABLE is only a fallback trial. It does not
end the bounded search-label scan: an available matching feed from a later label
takes priority before Play or network fallback. If no better feed is found, the
trial retains its original response, query and observation/receipt timestamps.
New evidence for the same parent replaces that fallback, and uncertainty or a
failed search cannot silently authorize it. The existing query and deadline
bounds remain; exhausting labels does not prove catalogue-wide absence.

## State and recovery

`preferences.event_attempt_limit` is shared fleet configuration (integer 1–10,
default 2, including the initial cycle). Each device persists `event_attempts`
by opaque content ID independently of its expiring `prime_access` network cache.
Only accepted, conclusive, error-free completed selection outcomes consume a
cycle. A network preflight and its individual locations never count separately;
missing/unconnectable configured profiles, deadlines, transport failures, runtime
recovery, upcoming feeds and unknown availability do not consume the budget.
Duplicate completion receipts are idempotent. Existing access TTL controls the
wait between conclusive failures; exhaustion itself has no TTL and is checked
by both automatic and watch-plan selection, including fleet allocation.
The plan entry remains. Explicit Play now on a stream or verified playback
resets that event's count on that stream. Session, network, route, schedule and
unrelated configuration changes do not reset it. Retention removes counters
only when the associated catalog entry is pruned. Legacy configurations default
to 2 without rewriting stored configuration or requiring a schema migration;
old settings clients preserve a separately configured limit.

The device record separates configuration revision, manual plan, desired content, monotonically increasing intent version, and observed playback. A configuration edit increments the revision; ordinary status observations do not. A stale client gets HTTP 409 rather than overwriting another browser's changes.

Command receipts are persisted with a payload hash. While its receipt remains retained, repeating the exact command returns the previous receipt even after the configuration revision changes. Reusing a retained ID with different content is rejected. A transaction saves desired intent and a pending job together. Before accepting an asynchronous playback result, the worker reevaluates selection and checks that the intent and content still match. Superseded requests cannot become observed playback.

The SQLite lease prevents a second coordinator from acting on the same device. Pending requests survive restart; the next owner can resume them after graceful lease release or expiry. The coordinator calls the playback adapter outside database transactions, inspects each request before delivery, and uses the original request ID and payload for uncertain retries. The simulator has its own durable jobs and per-device intent watermark, so a lost acknowledgement or a process exit between executor success and controller persistence can be reconciled. A current device observation is required to adopt an old success report.

Request acceptance and navigation are progress, not playback verification. Results must match request/device/content/intent identity; verified observations must also identify an allowed viewing option, healthy live presentation, and valid observation/expiry timestamps. Newly returned native evidence must be younger than 15 seconds; stored verified Prime evidence expires after five minutes and honors an earlier reported expiry. The controller never updates observation timestamps itself. An observation outage retains the last identity as unverified and does not imply event completion. Fresh matching evidence can recover verification without opening a new request. Pausing does not turn expired evidence into verification.

Navigation has a persisted wall-clock deadline, normally 120 seconds from staging. Transport/inspection failures retry with the same request ID and bounded backoff without resetting that deadline. Expiry records a timed-out attempt, queues cancellation, and enables live fallback. The explicit demo timeout scenario uses three seconds. Pending schema-2 jobs receive a deadline on their first delivery check after upgrade.

When playback evidence expires but the service remains reachable, a durable recovery grace holds the current live/unknown event if its route is still permitted. The default grace is 60 seconds, then 120, 240, and at most 300 seconds following repeated reopen attempts without sustained recovery. Thirty seconds of fresh healthy observations reset this budget. A brief recovery uses the original request and does not reset viewing timers. After grace, only confirmed live content can be opened again; the planner can choose a confirmed fallback or wait if all candidates are unknown. Manual commitments remain intact. A higher eligible manual choice takes precedence immediately; Play now on an unverified live event explicitly bypasses grace.

A health response confirming that the monitored attempt belongs to a replaced
player session releases that attempt's grace immediately. The new network/runtime
scope is recorded even when the old-session check fails. The coordinator still
reconciles the old attempt and requires current catalogue readiness before another
launch; temporary unknown/buffering responses in the same session retain grace,
and replacement never overrides pause or manual control.

For Prime pause, buffering or temporarily unknown status, verification is withdrawn
immediately but the reopen deadline cannot precede the original five-minute evidence
expiry. Repeat failures do not renew that deadline. At the deadline the coordinator
queues a final check on the existing worker, without cancelling an active monitor or
changing intent. Only a recently completed check acquired after the deadline permits
automatic same-event recovery. Matching resumed evidence keeps the original request
and viewing timers. Route changes and explicit Play now retain their precedence.

An exception from `observe` marks the playback service offline. Persisted probes back off through 5, 10, 20, 40, and 60 seconds; only contact-state transitions are logged. While offline, the controller does not stage, submit, inspect, or cancel navigation jobs. It continues aging playback evidence and refreshing content status. A successful contact, including a null observation, restores reachability without claiming verified playback. Selection is reevaluated using the latest watch plan before delivery resumes. Existing deadlines do not extend during an outage; overdue pending work times out after reconnect. Submit/inspect failures with a functioning observation channel retain ordinary per-job retry behavior.

Coverage compatibility is checked before staging and before accepting results or fresh observations. Withdrawal of the observed option or a change to its `id`, `app`, `channel`, `stream_title`, `listing_url`, `broadcast_id`, `presentation`, or `coverage_type` requests the same content with its latest complete snapshot and every current permitted option. Pending work is superseded if any originally issued option becomes incompatible. Option reordering, added alternatives, display metadata, and estimated end changes do not trigger a handoff. Estimated ends never withdraw coverage by themselves. A successful same-event handoff preserves original viewing/cooldown timestamps and manual protection; it is not a new event or proof of completion. The real executor records unsupported apps and tries permitted Prime routes within one bounded deadline/action budget.

Cancellation is a durable obligation until the adapter acknowledges it. The simulator remembers cancellation even if it precedes submission; old intent cannot replace newer intent. Cancellation stops playback still owned by its request; an older cancellation cannot stop newer content. An approved switch is not reversed by the previous event's dwell timer while awaiting verification, but current eligibility and manual order are still reevaluated before accepting results.

Both simulator and real-executor boundaries are covered by controlled tests. Model HTTP and ADB have finite async deadlines; controller adapter work runs in a drained thread. Real requests/tokens/intent fences and each input dispatch are persisted. Interrupted uncertain keys are never replayed. This does not establish exactly-once physical effects or real hardware/model accuracy.

Failure simulation has a short retry burst at 5 and 15 seconds, followed by 5-minute probes, while allowing another live event to fill the gap. A failed manual target remains reserved. Pause cancels pending jobs and retains the plan and current observation; it pauses automation, not the TV itself.

Schema version 2 adds a team directory and edit history; schema 3 adds job progress/deadlines/cancellation state and separate simulator tables; schema 4 adds content-status evidence and retry scheduling; schema 5 protects manual ownership; schema 6 adds real executor jobs, action journals and device fences. Migrations run in a transaction, preserve earlier records, and reject a newer unsupported schema version. Existing simulated observations and their requests are adopted on upgrade; migrations never fabricate fresh content-status evidence. Undo stores scoped before/after snapshots with the originating command in the same transaction, retaining the latest 50 edits per device. It restores only the plan or configuration, never observed playback, automation mode, time, or job state. Current live eligibility is reevaluated normally. The request names the latest available edit and the current revision; a different edit or stale revision is rejected. Undo itself remains idempotent. A demo scenario reset clears that device's edit history.

Configuration transfer has its own version-1 document format, separate from database and feed schema versions. Import validates the complete document, previews changes and unresolved team IDs, then replaces rules, team rankings, and preferences in one undoable command. Plan and automation records are outside its scope. Export excludes connection credentials and playback state. Unknown team identities are retained to support imports before a directory has populated.

## Operations

Online backup uses SQLite's backup API to include committed WAL content, then verifies and atomically publishes one standalone file. Restore requires exclusive filesystem ownership and no live leases, verifies the source/target mode and schema, saves a rollback snapshot, checkpoints the old WAL, and atomically replaces the database. Controllers hold a shared guard for their lifetime; individual database transactions also participate. The guard is supported on local Linux filesystems.

Restore preserves saved user data and history, but pauses automation, clears playback claims, cancels pending work, and advances revision/intent beyond the backup and readable target. Simulator observations and old process leases are cleared; content-status checks become due. Real executor history newer than the backup is retained from the readable target. The restored process queues cancellation, fences old intents and waits for stop acknowledgment before clearing its input-handoff barrier.

Maintenance runs at startup and hourly in a drained background task. It keeps the newest 1,000 completed jobs and 10,000 command receipts per device by default, with explicit exemptions for current playback, pending/cancellation work, highest simulator intents, and undo references. Simulator receipts are deleted only when a higher durable intent prevents old work from executing. A purged command's original revision remains stale, so retries return 409 without replay; command IDs are not reserved forever after receipt eviction.

Inactive catalog entries last seen more than seven days ago can be removed only when not referenced by watch plans, recent undo snapshots, current playback, or outstanding work. Undo history expires after the same configurable retention window. Manual-completion markers alone do not pin events. Orphan entitlement records (including once-per-event markers and model evidence), status records, completion markers and obsolete failure entries are then deleted. Confirmed completed reservations are removed automatically. Current entitlement queue totals exclude ended/cancelled and out-of-window events immediately; retained results are available under Historical checks. Estimated end times never establish completion. Active entries and team identities stay retained. SQLite reuses freed pages; there is no automatic vacuum or backup rotation. Policy and the last pass are exposed through `/api/v1/maintenance`.

The isolated soak runner advances fixture/evidence clocks through unique daily catalogs, outages, handoffs, pauses, restarts, and restore cycles. It asserts runtime/retention invariants using a temporary database, with no external calls. This complements regression tests; it does not establish real-time uptime, device correctness, or host I/O durability. See [operations.md](operations.md) for commands, limits, and remaining host checks.

## Catalog and freshness

Manual completion is an explicit device-scoped user decision, stored in the device's `manual_completions` map using opaque content IDs and real UTC decision timestamps. Its lifecycle projection is terminal (`ended`, source `manual_completion`, timestamp basis `manual`) with no invented provider observation or expiry. It takes precedence over cached feed and asynchronous status responses without modifying either source. Completed reservations are removed from that device's plan; independent lookups skip its manual completions unless another device still needs the same content. Retention protects completion IDs and undo references.

The revisioned, idempotent completion command supersedes matching pending navigation and clears matching desired/observed playback and recovery state. It preserves unrelated pending work, manual-control ownership, configuration, and automation mode, and sends no physical stop command. Active automation reevaluates eligible live candidates; paused automation stays paused. Undo restores the reservation and completion intent together and requests a fresh status check, never old playback observations. Schema 7 prevents older releases from ignoring this manual decision; existing device records default to an empty completion map without altering saved settings or plans.

Raw Teamarr entries are preserved without reconstructing their nested event, session, broadcast, team, artwork, or extension fields. A new catalog becomes active only after every page succeeds. HTTP errors preserve the previous complete snapshot. Feed absence never creates a completion observation.

The content-status adapter is separate from discovery. A worker collects the union of desired, observed, and manually committed content across device records, regardless of each catalog entry's active flag. It refreshes due IDs on a separate cadence, including during pause, with a separate lease. Each pass limits work to 50 IDs and eight concurrent lookups, with a five-second timeout per lookup. Calls occur outside database transactions. Records persist the current request ID, accepted observation, last attempt/success, sanitized error, failure count, and next check time. Late results cannot overwrite newer requests or survive loss of the lease.

Results identify the content and request, source, timestamp basis, observation time, and expiry. A fresh unknown result is distinct from a failed or missing lookup. Failure preserves accepted evidence until expiry; it never manufactures completion. Unknown also cannot erase previously confirmed terminal evidence. New explicit evidence can correct a terminal state. Comparable observations from the same source/basis cannot go backwards in time or disagree at the same timestamp. Evidence from a new source preserves that source's own timestamp rather than comparing it to an unrelated feed receipt time.

The simulator uses explicit fixture transitions in demo mode and cached Teamarr status in Teamarr mode. Teamarr observations have `observed_at: null`, their feed receipt time in `received_at`, and `timestamp_basis: feed_received`; provider freshness remains unknown. Polling cached evidence never changes its timestamp or extends expiry. The planner accepts nonterminal evidence for at most 120 seconds, or until an earlier source expiry, and then treats it as unknown. Explicit terminal facts remain retained through expiry/outages. Provider timestamps and declared expiry remain intact in the record; `effective_valid_until` exposes the controller's bounded freshness window. Untracked discovery cards use catalog evidence, with fresh independent evidence or retained terminal facts taking precedence when available.

Demo clock/scenario controls refresh the simulated tracked statuses before returning. A scenario reset clears those demo status records, invalidating in-flight results. Status refresh preserves the original catalog payload and observed playback. Confirmed terminal evidence removes matching reservations, increments affected device revisions, and records an activity entry. Cleanup also runs at startup and before planning, including while paused or under manual control. Stale edits are rejected; an old plan undo cannot silently recreate completed reservations. Broadcasts with unknown status remain unavailable to Play now, even inside scheduled windows. Future unknown broadcasts still appear under Upcoming.

When the saved schedule observation expires, the Teamarr status adapter fetches a bounded historical window around the event's original start, limited to its source and league, and matches the exact opaque content ID across validated pages. This is separate from current discovery and does not reactivate old catalog entries or replace their snapshots. The new response must explicitly report final/cancelled to complete an event. Missing entries, transport errors, and elapsed estimates never imply completion. Historical checks retry at least 60 seconds apart after successful responses. The adapter uses Teamarr's existing feed API and upstream caching; it does not claim provider observation times or bypass provider failures. Prime's confirmed native completion takes precedence without a historical fetch. Playback verification and event completion remain distinct sources of evidence.

Team-directory refresh runs in an independent task with its own lease and health record. It refreshes all selected and committed leagues except F1 hourly, plus up to 16 other leagues already seen in team data. A provider team ID, qualified by provider and league, joins directory rows to event teams. Teamarr's cache database row ID is never used for that identity. Teams encountered in feed snapshots are retained, and cache rows with absent city/nickname fields do not overwrite richer feed metadata. Each league refresh validates fully before writing; errors or empty rosters do not delete old teams or rankings. The directory's completeness depends on the Teamarr cache.

Schema 14 expands prior default discovery selections from 11 to 36 leagues,
preserving custom/empty selections and all playback state. Each device may select
up to 100 leagues. Discovery retains 20-league requests for compatibility with
older Teamarr feed limits, deduplicates opaque content IDs across batches, and
publishes only when every batch succeeds and the selection is still current.
League routing remains a Teamarr configuration decision, separate from the
controller's Prime entitlement gate.

## UI transport

The admin and public Events pages share a client-only calendar presentation and
Cards/Calendar preference. Both layouts share search, sport and entitlement filters
and action handlers. Live/Upcoming tabs apply only to Cards; Calendar combines both
in one schedule and labels live events individually. Returning to Cards restores
its selected tab. The calendar groups start times by the configured timezone; retained
nonterminal events that started before today remain accessible under Today.
Selecting an event opens its normal card and existing entitlement/action gates.
Desktop shows seven date columns; phones use a day picker. Date navigation never
requests Prime searches or changes playback state. Public overview includes the
schedule clock so demo and production dates match the admin interface.

Default Teamarr discovery spans seven days from the current clock, preserving
cursor pagination, atomic replacement and the upstream live-event lookback.
Explicit historical status windows remain unchanged. Newly discovered events
use the existing one-time entitlement queue and daily missing-listing retries;
the wider import does not increase search concurrency.

The browser fetches `/overview` and listens to SSE invalidation notices. It also polls every 10 seconds to recover from a lost notification. Update sequence numbers represent activity invalidations, not a complete event-sourcing stream; clients fetch a fresh snapshot after reconnecting. GET requests use a generation guard so older responses cannot overwrite newer state.

Mutations include command IDs and the observed configuration revision. The interface refreshes after saving and on a conflict; it does not silently merge another browser's plan. A successful mutation means the command was accepted, not that live playback was verified. Demo status is visible throughout the interface.

Open rule drafts, overlap reviews, and import previews retain the revision they were reviewed against, even if SSE refreshes the underlying overview. An overlap review offers Refresh preview; rule/import conflicts require reopening the review. The team selector uses the retained directory, and ranking controls preserve saved identities absent from it. Unranked teams share a tie-break value rather than acquiring implicit preferences from list order.

## Device screen

Version 0.7 added an opt-in live screen view, separate from autonomous navigation. Opening the panel establishes a same-origin WebSocket to a configured device. A server-side capture bridge starts the pinned scrcpy server over ADB with audio/control/power-on disabled. Unique process/socket/file ownership prevents cleanup from stopping another scrcpy client. The browser cannot choose an ADB address or send input commands.

One capture session serves up to eight viewers. New viewers receive codec configuration and wait for a keyframe. Rotation/encoder configuration changes reset browser decoding. Per-viewer packet/byte limits, read/send timeouts, decoder stall detection, media retention limits, and reconnect backoff bound failure behavior. Closing the last viewer stops the capture and removes its ADB forward; background tabs release their viewers. Shutdown cleanup is protected from a cancelled WebSocket request scope. The bridge never globally disconnects ADB or kills unrelated sessions.

This screen feed does not write to the catalog, watch plan, jobs, observed playback, or content-status evidence. A visible image cannot prove event identity, live presentation, or completion; those require the executor's independent matching and evidence checks. Protected surfaces may appear black. See [screen-mirroring.md](screen-mirroring.md) for settings, deployment, and hardware-validation limits.

## Production work remaining

- Continue validating the actual household catalog, coverage routes, images, timezones, and proxy behavior after successful initial Teamarr testing.
- Validate the implemented real executor against the target TV and inference service, and historical status lookups against deployed Teamarr/provider responses.
- Verify the implemented coverage handoff and prolonged-outage policies against real provider route changes, executor navigation, and device heartbeat evidence.
- Add richer tournament/session/major filters.
- Validate implemented retention and backup/restore on the target filesystem/container deployment, and run real-time endurance trials. Confirmed completed-plan cleanup is automatic; unresolved commitments remain protected.
- Validate simultaneous physical-device playback, recovery and account concurrency for each added model. Natural-language actions can eventually translate into the same previewable API commands.
- Build and exercise the Docker image on the target host; test Safari, physical touch devices, and deployment restart behavior.

Application authentication is intentionally delegated to the existing nginx proxy. The initial deployment uses a single process and local SQLite on persistent storage. No Fire TV credentials, screenshots, or manual input text are stored. Manual ownership is stored separately from event playback intent.

Public mutations compare the browser Origin with Host and the request scheme,
using a forwarded scheme only from an authenticated proxy. An optional configured
`CONTROLLER_PUBLIC_ORIGIN` supplies the external origin for TLS termination; it
does not relax Host/Fetch Metadata checks, change authentication, or affect admin
origins. Unconfigured and direct LAN deployments keep their existing behavior.


## Manual device control

Version 0.8 stores `manual_control` in the device record and a SHA-256 owner-token digest in metadata. Schema 5 marks this ownership contract so older releases cannot open a database and ignore it. Taking control increments intent, cancels pending navigation, pauses automation, and clears desired/observed playback and viewing timers. The manual plan remains unchanged. Plan/rule edits continue; Play now and ordinary automation mutations cannot override an active manual session. Stage, delivery, and result acceptance also check the manual override independently of the pause flag.

The session uses a real UTC deadline (1–1,440 minutes, default 15), independent of the demo clock. Extensions reset the remaining duration from the time of acceptance. Expiry restores the automation mode in effect before the first takeover. Takeovers retain that return mode. Closing a tab only disconnects its input transport. Restart retains the deadline; an independent lifespan worker expires sessions even without a browser. Offline database restore clears ownership and leaves automation paused.

The input gateway owns an asyncio lock and one input connection. Every write rechecks the current session, owner digest and deadline under that lock. Release, expiry and takeover revoke the connection; cleanup drains before the API operation finishes. New input cannot pass after revocation. Inputs are allowlisted key taps or bounded printable ASCII text. Each tap writes paired down/up events; no long-held keys or persistent repeats exist. A monotonic socket sequence rejects duplicates, token-bucket rate limits bound repeat input, and delivery failures close the transport without replay. Raw commands and text are never saved. Origin/Host validation applies alongside existing nginx authentication.

A control-only pinned scrcpy server shares the process-lifecycle implementation with capture. Video/audio/automatic power-on/clipboard synchronization are disabled for input. After connection, the gateway explicitly sends a paired `KEYCODE_WAKEUP` tap under the same ownership, deadline and executor input gates as user commands, before reporting ready. Each authorized reconnect repeats this wake-only tap; an uncertain wake write closes the connection. It uses a unique server, file and forward, so takeover does not restart shared video. The browser stores its random ownership credential in per-tab session storage and sends it in the initial WebSocket message, never a URL. Only a digest reaches persistent storage. A successful write means transport delivery, not proof that a TV application handled the command.

Playback ticks now run in a drained worker thread and serialize with manual handoff through a playback lock. Slow synchronous adapter calls do not block the HTTP event loop. Shutdown waits for in-flight calls before releasing leases/database ownership; real HTTP adapters must impose finite request budgets because thread cancellation cannot terminate a network call.

Taking control records a durable `input_handoff` fence and sets the session's `input_ready=false`. Manual authorization waits until `cancel_device()` confirms all autonomous input through that intent has stopped and matching active playback is cancelled. Failures retain the barrier across restart and session release; worker ticks and remote reconnect retry it. Release/expiry drains the manual transport while still paused, then restores automation. The simulator stores the device cancellation watermark independently of job history and rejects late requests at/below it.

With `PLAYBACK_ADAPTER=prime-player`, automatic operations include the service's current automatic ownership envelope. A durable cancellation fence rejects late controller results. If a request is interrupted, an out-of-band service cancellation interrupts the remote operation before the local mutation lock is released. Scoped stop is dispatched at most once; uncertain delivery is fenced and retained as unknown, never replayed as another Back action. The manual gateway then obtains its own acknowledged receipt before wake, keys or text. Release drains input and acknowledges automatic ownership before resuming the planner. Physical remotes remain external actors.

Native stop confirmation is separate from input quiescence. The Cancel response reports `stopped`, `page_exited`, `already_inactive`, `not_current`, or `unknown`. A matching Stop receipt's confirmed page exit is retained as `page_exited` even without a native stop event; it does not complete the sporting event or establish native player idleness for another launch. Current playback verification uses the saved service session, attempt, resolved title ID and original observation age. The optional text LLM chooses among eligible labels; it does not establish playback state.

## League discovery

Schema 8 fences releases that ignore `preferences.discovery_leagues`. Legacy
records default to NFL, NHL, MLB, NBA, CFL, UEFA Champions League and F1. The
setting uses the existing revisioned configuration commands, export/import and
undo. Each device filters ordinary `games` discovery immediately; other source
families remain configured in Teamarr. Saved/current targets remain available.
Feed refreshes request the union of selections and leagues needed by pinned
commitments, batching within Teamarr's 20-league limit. Every page is validated
before atomic replacement. A selection changed during fetch discards that result.
Cursor requests carry no filters. Zero selected leagues explicitly omits the
`games` source rather than falling back to Teamarr's defaults.


## Prime Player ownership boundary

When configured, `PrimeOwnership` acquires an acknowledged service receipt before the manual remote becomes available. Prime Player revokes automatic work and fences resolver callbacks; the gateway forwards bounded keys/text with that receipt and an increasing sequence. Release drains writes, then releases only the matching durable manual session. A failed acknowledgement grants no input. HTTP worker cancellation is drained before cleanup. Screen streaming remains read-only. See [deployment constraints](prime-player-ownership.md).


## Prime startup and recovery contract (0.14.3)

An identity-matching `playing` launch/attempt result from Prime Player is sufficient
for startup acceptance. The controller does not require another playback inspection.
The initial observation timestamp records receipt of that startup result; subsequent
`playback_status` monitoring supplies current observation timestamps and expiry.
Prime monitoring allows 60 seconds for a native playback check. Incoming sample
freshness remains 15 seconds; stored verified evidence expires five minutes after
its observation, so normal collection does not itself trigger recovery. Failed or
contradictory status immediately revokes it, and missing updates still expire.
A saved successful startup does not renew monitoring evidence across controller
restarts. Cancellation reads service identity and ownership even when runtime health
has failed or ownership is blocked, and only acknowledges controller cancellation
after the service confirms its input barrier. Uncertain stop is fenced, never replayed;
native stopping may remain unknown.

In Prime Player mode, a fresh `scheduled` event with a permitted Prime route becomes
a search candidate once its start time arrives. Its Teamarr lifecycle stays scheduled.
Catalogue matching requires an entitled LIVE event with a content ID before a
launch; Prime Player must resolve the live action and verify startup. Active Teamarr
broadcasts explicitly reporting `unknown` (such as rule-based RedZone coverage)
also qualify for this check after their start time, provided their Teamarr lifecycle
evidence is fresh. Their lifecycle stays unknown. Expired status, unknown ordinary
events/sessions, future starts, delayed, postponed, suspended and terminal statuses
do not qualify via this exception. Expected end times never prove completion or
withdraw a broadcast. Failed matches use the existing retry policy.

A playable watch-plan commitment keeps its priority during launch retry backoff.
The controller retains that desired event and waits for the retry deadline rather
than launching an automatic event or a lower plan entry in the gap. Removing or
reordering the plan, confirmed completion, or loss of all permitted routes still
changes selection normally. Automatic candidates continue to use failure backoff
to allow other automatic events. Prime launch failures preserve the service's
bounded reason in the activity detail and durable job error.

Expired nonterminal status records copied from Teamarr use current catalog evidence
regardless of whether the event is selected/tracked. Selecting an event must not
change the precedence of an expired feed copy. This fallback preserves catalog
receipt age and retained terminal observations; it does not renew stale evidence.

## Prime catalogue checks and launch outcomes

Upcoming subscription observations use a separate durable queue; see
[schedule entitlement](schedule-entitlement.md). They never advance playback intent.

API 11 catalogue search runs before the coordinator changes playback intent. The
latest probe is stored under a device-scoped metadata key, independent of executor
tokens, and carries the full result, matching audit and timing evidence. Search is
non-navigational and shares the RPC lane with native monitoring. A ready result
is consumed only after the current plan, configuration, snapshot, routes and
service session are rechecked; its brief expiry prevents indefinitely reusing it.

ENTITLED/LIVE permits a live launch attempt. ENTITLED/UPCOMING waits and retries
in 60 seconds. Missing/conflicting entitlement or native state is unknown and
refreshes. UNENTITLED matches (`feeds_locked`, retained outcome spelling) and no
matching feed exclude unchanged routes until explicit retry or route change.
Catalogue ENDED prevents new live launches; it never proves sporting completion.
Pagination remains deferred and no-match is not a catalogue-wide absence claim.

Only a ready selection advances intent. Replacement cancellation fences old work
without stopping its verified playback first. Play uses a content ID and fresh
player resolution. Explicit `not_invoked` refusal becomes waiting, retaining the
full reason in diagnostics; uncertain delivery remains an attempt-inspection and
failure/recovery condition. External executor requests use the same catalogue
policy inside their already-authorized workflow. No UI action/handle is required.

Waiting and unknown catalogue checks preserve current playback and its observation.
The latest complete response is included in diagnostic exports; bounded persistent
RPC records allow comparing native state and timings across retries. Research
instrumentation is not included in this production path.


### Player inspection recovery

Native inspection degradation is device recovery, not an event-access failure.
The controller retains the watch plan and event failure counts, displays the
player recovery reason, and blocks new planning launches while it checks player
health every 60 seconds. Recovery probes are read-only and serialized with player
RPCs. Existing attempts retain their identity and retry verification without
resending Play; their original navigation deadlines still apply. An attempt that
expires during device recovery does not add an event failure penalty. Once player
health allows inspection again, planning reevaluates current intent and live
status. Manual control and cancellation remain available throughout recovery.

Runtime adaptation is a separate capability-scoped recovery condition. A transient
adaptation state does not disable capabilities the player still reports available.
The existing read-only health probe lane also polls adaptation while automation is
active, retaining bounded timing and revision metadata across controller restarts.
When the blocked catalogue capability becomes available, its retry becomes due;
the coordinator rechecks current intent and performs a fresh catalogue check.
Existing playback evidence and event failure counters are retained. Prepared
catalogues and the final pre-Play check also require the current compatibility
generation, when supplied by the player, in addition to service-session identity.

A confirmed incompatible runtime pauses new stream selections and route acquisition
while read-only health probes continue. This takes precedence over a pending network
label; it does not manufacture an event refusal or consume route changes. Existing
saved incompatibility records acquire a probe on upgrade. Full runtime recovery
releases this hold and reevaluates current intent; manual control and cancellation
remain available. Network operations preserve explicit JavaScript/native contract
failure causes instead of replacing them with generic startup deadlines.

Player cold JavaScript analysis is explicitly reported as `analyzing`. It is
device recovery: no event failure penalty or replacement network transition is
issued while the player completes its bounded host analysis. A pending network
operation that reports `prime_javascript_analysis_pending` retains that meaning
instead of becoming a generic network failure. `analysis_failed` suspends new
selections with an analysis-budget explanation while read-only health probes
continue; a changed runtime/adapter can recover without editing the watch plan.
Both states preserve capability checks, current intent, manual ownership and
the existing acquisition deadline. The controller does not extend that deadline
or publish unvalidated playback because analysis is running.


## Plex title and artwork integration (0.16.1)

`current_playback.py` projects accepted live observations in a caller-owned
transaction. `plex/` owns independently revisioned connection/binding settings,
validated default assets, desired generations, per-slot delivery and retries.
The database before-commit hook reconciles write transactions, including content
lifecycle changes that do not write a device. It uses a savepoint and performs
no external I/O. Only a changed desired state/deadline emits a post-commit wake-up.
A separate async worker handles images and Plex without the playback lock.
It first verifies a single-item title edit, then applies artwork. Each write has
a durable attempt and read-back verification; uncertain attempts are checked
before further mutations. The default title is `Dillflix Live`, sharing the
artwork fallback deadline. Server/item binding and title/image read-back checks
remain; before/after comparisons of media or descriptive properties were removed
in 0.16.1. Legacy fingerprints are discarded and suspensions caused solely by
those retired checks are released during reconciliation.
See [Plex setup and runtime semantics](plex-artwork.md). Schema 9 migrations
default the integration off; backup restore disables it and clears runtime intent.

The now-playing diagnostic endpoint exposes that same projection without player
or Plex I/O. Matchup thumbnail derivation takes precedence, then a valid provider
cover URL is used verbatim (including tennis coverage with no matchup). The
integration calls the projection directly and never polls its HTTP endpoint.

The device-scoped [display API](display-api.md) combines that accepted-playback
projection with entitled schedule cards in one read-only WAL snapshot. It keeps
current, retained and desired identities separate, exposes original evidence
expiry, and provides bounded presentation fields without device or provider I/O.
Its authentication remains the existing admin API boundary.

### Entitlement admission

For real Prime routes, new scheduler selections and Add to plan/Play now commands
require confirmed entitlement from matched event discovery. Unknown, queued,
ambiguous, no-listing and failed checks remain background work under their existing
retry schedules. Plan previews use the same admission rule. Existing commitments
are retained while awaiting confirmation, and current playback retains its existing monitoring/recovery policy. A background
check failure must not prevent recovery of already-owned playback. Entitlement does not imply
availability: entitled/unavailable feeds still use the bounded trial and network
policy paths. Simulation and non-Prime routes do not require Prime evidence.


### Launch latency and progress

Prepared Prime selections have a 60-second handoff window measured from completed matching/selection, not from receipt of the raw search response. Matching may itself take most of a minute. Original search observation timestamps remain intact; the handoff still requires the same intent, content/options snapshot, player session, runtime generation and network context. The final launch uses the same 60-second decision-age limit and resolves the selected ID again; it does not replay a cached playback handle. A changed network still requires new catalogue evidence.

Asynchronous playback, network acquisition, model capture, catalogue refresh, Plex delivery, content-status lookup and manual-control bookkeeping await complete synchronous database units in worker threads. Cancellation drains a started unit before releasing its caller's ownership. Read-only projections use WAL snapshots where no reconciliation or write is required. Model captures enqueue immutable snapshots and drain in order, including on cancellation.

Capture writes tolerate up to five seconds of SQLite writer contention off the
event loop. Failed writes report their transaction phase, SQLite error code and
symbolic name without copying SQL or sensitive exception text into diagnostics.
Detailed entitlement evidence remains capped; its compact index covers all events.

A completed catalogue selection is bound to the validated network context used by
its results, including a context discovered by the probe's initial health request.
The original signature and network scope are retained for diagnostics. A context change after the
read invalidates the result, as do existing intent/revision/route/snapshot fences.

Executor operations retain `phase_started_at` across repeated updates of the same phase. Overview projects stored phases and player startup progress without device RPCs. The playback banner distinguishes search, feed selection, broadcast lookup, network switching, Prime initialization and live verification, with elapsed time for the current phase. Activity records phase changes instead of describing every navigating phase as verification.


### Interactive latency

Watch-plan Add prepares the selected event's compact projection on the selected
runtime. Remove/reorder do not prepare a catalogue; Play now retains the compact
candidate set needed for selection. Preview loads the plan plus the proposed
entry once. Source snapshots remain complete when actual playback is staged.

State, rules, activity, watch-plan and event reads avoid unrelated overview work.
After an edit, the admin UI reads a focused interaction state (device, undo and
plan preview), then refreshes the broad overview in the background. Public edits
use a separate allowlisted state response. Pre-edit overview reads are invalidated
and older revisions cannot overwrite acknowledged edits. Device/player progress
is still obtained through normal retained-state refreshes.

Manual ownership checks use query-only snapshots, including the check immediately
before input dispatch after acquiring the executor's input lock. Takeover,
expiry, cancellation acknowledgement and sequence fencing remain required.
A ready remote reconnect reuses its existing player receipt; the initial wake is
validated by the player and invalidates that receipt on failure. User inputs have
a ten-second RPC budget and twelve-second browser acknowledgement deadline. The
player's existing ADB input subprocess retains its eight-second bound. Brief key
bursts are queued locally (at most eight, one-second lifetime, 125ms drain spacing),
never replayed after uncertain delivery or reconnection. Expired queued keys are
discarded with visible feedback.

Slow transactions report preparation, writer wait, body, commit-hook and commit
times separately. Slow input delivery is logged without key/text or credentials.
These separate application overhead from physical device/network latency; passing
unit/browser checks does not establish latency on production Fire TV hardware.
