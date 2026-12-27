# Dillflix Controller

Dynamic Prime-sourced idle sports can fill otherwise idle streams; see [idle sports](docs/idle-sports.md) for requirements, priority and evidence policy.

For incident exports and persistent player/controller boot services, see [diagnostics and recovery](docs/diagnostics.md).
Chooser model calls are automatically retained for later dataset preparation; see [capture and JSONL export](docs/model-capture.md).

A self-hosted live-sports planner with a responsive web interface. It reads the unified feed from **Dillflix/teamarr**, maintains an ordered watch plan, chooses live content from configurable priorities, and prepares durable playback requests.

**0.14.0 integrates [Dillflix Prime Player](https://github.com/Dillflix/dillflix-prime-player)** for search, live playback and current status. The controller retains scheduling, durable intent and Play/status/Cancel APIs, with label matching and an optional text LLM for ambiguous results. Automated playback and manual input use the same acknowledged service ownership boundary.

Real playback is opt-in: `PLAYBACK_ADAPTER=prime-player`, Prime Player API 11 / 0.1.0a26 or newer (including the `broadcasts` capability), and a shared Unix socket. The screenshot navigator, accessibility/MediaSession collectors and bundled probe have been removed. See [setup and acceptance](docs/prime-player.md) and [API semantics](docs/executor-api-handoff.md). Target-TV and deployment acceptance remain pending.

## What works

- [National Squash League and Beatdown MMA](docs/dazn-sports.md) broadcast discovery
  through DAZN Canada, with competition priorities and existing Prime entitlement checks.

- [Multiple Fire TV streams](docs/multiple-streams.md) with one shared watch plan
  and priorities. Each stream receives a different eligible event and has its own
  playback worker, player service, recovery, screen and manual controls. Existing
  single-stream configuration remains valid; additional hardware requires separate
  root/runtime qualification before activation.

- A separate [public app with PlexSSO integration](docs/public-app.md) at `/public/`:
  Now playing and Live/Upcoming events, optional public Play now/Add to plan,
  admin-first playback priority, and actor attribution. Choose proxy authentication
  or explicit guest mode (`CONTROLLER_PUBLIC_AUTH_MODE=guest`) for public access
  without login. Public actions default off; admin access stays separate.
  For direct LAN testing without nginx or PlexSSO, also set
  `CONTROLLER_ADMIN_AUTH_MODE=trusted-lan`; both apps then work without login.
  See [test launch and rollback](docs/public-lan-test.md).

- Optional [browser HLS viewing](docs/live-streams.md) in the public app, with a
  dynamic feed catalog, quality selection and audio. Watching a feed does not
  change the shared device or its watch plan.
- Optional [Plex title and artwork updates](docs/plex-artwork.md), configured in Settings,
  with a separate library item, defaults and update status for each stream,
  driven by accepted playback with durable five-minute fallback and narrow, verified API writes.
- A read-only [now-playing diagnostic endpoint](docs/now-playing.md), including
  matchup thumbnails and provider artwork for tennis coverage.
- A compact [LED display API](docs/display-api.md) with verified playback,
  startup/status labels, entitled schedule entries, scores and team artwork.
- An opt-in [public video overlay](docs/broadcast-overlay.md) for the capture
  pipeline, with per-stream waiting, switching, recovery and standby cards.
  Verified or started playback hides it; operational details stay off the feed.

- Live Prime playback using service results, deterministic or LLM label matching, durable tokens, scoped cancellation/stop, and current attempt monitoring.

- **Take control** with a selectable duration (including 4 hours, up to 24 hours), mobile D-pad, focused keyboard shortcuts, and text entry. Extend the session, resume automation, or finish with automation paused. Sessions survive restarts; other browsers must explicitly take over. See [manual control](docs/manual-control.md).
- An optional live device-screen panel with inline phone video, fullscreen, automatic reconnect, shared capture across viewers, and cleanup when the panel or tab is hidden. See [screen setup](docs/screen-mirroring.md).
- Events page with Cards/Calendar views, entitlement filters, league filters, search, structured team names, provider logos, event details, and manual selection. Cards has Live/Upcoming tabs; Calendar combines both in one schedule, with live events labelled individually. The calendar shows a week on desktop and a day picker on phones; selecting an event opens its existing actions. Both interfaces remember the view choice, and the public interface continues to show only entitled events.
- Teamarr discovery requests the next seven days, with its existing live-event lookback. New events enter the existing entitlement queue once; browsing dates never triggers device searches. Missing Prime listings retain their daily retry policy. Calendar dates use the configured display timezone, and estimated end times remain estimates.
- A persistent watch plan that automatically removes confirmed ended or cancelled events. The first eligible manual entry wins an overlap; the others resume while still live. Play now moves an event to the front without deleting other commitments.
- Ordered priority rules for leagues, season stages, teams, content kind, and coverage sources, all editable in the UI. Team rankings break ties within a rule.
- A persistent, searchable team directory. Rank preferred teams even when they have no event in the schedule window; unranked teams tie.
- Durable undo for watch-plan, priority, team-ranking, and settings edits, including after a restart.
- Online SQLite backups, integrity verification, and guarded offline restore with a rollback copy and automation paused.
- Automatic history retention that preserves commitments, undo, current playback, and unresolved recovery work.
- Configuration export and reviewed import, with validation, cross-mode warnings, and protection against overwriting newer edits.
- Minimum viewing time, automatic-switch cooldown, same-priority switching, and timezone settings.
- An overall unsuccessful playback limit, shared in Settings and defaulting to
  **two complete cycles per event on each stream**, including the first attempt.
  A cycle checks the applicable direct/VPN routes. Conclusive unavailable,
  locked or missing-feed results count once; technical errors, uncertain results,
  upcoming feeds and incomplete VPN setup do not. After the limit, automatic
  selection skips the event but retains its watch-plan entry. **Play now** resets
  that event's count on the selected stream. Verified playback also clears it.
  Counts survive restarts, network changes, schedule refreshes and plan reordering.
  Increasing the limit permits additional cycles; lowering it applies immediately.
- Prime acquisition has a **five-minute maximum shared deadline** for catalogue
  search, network fallback, app startup and playback verification. A retry,
  controller restart or location change does not renew that request's budget.
  Existing longer saved policies and pending requests are tightened on upgrade;
  shorter configured deadlines remain in effect. Timeout requests cancellation
  and retains cleanup obligations until the player acknowledges them.
- Separate desired and observed playback, pause/resume, decision history, and side-effect-free selection/conflict previews.
- Versioned SQLite migrations, optimistic concurrency, command idempotency, a durable request queue, and a coordinator lease.
- A separate persistent playback simulator with idempotent delivery, restart reconciliation, cancellation retries, and navigation deadlines. Acknowledgement alone does not verify playback.
- Validation of observed content, request, device, intent, permitted option, live presentation, and freshness. Expired evidence becomes unverified without completing the event.
- Independent status checks for desired playback, observed playback, and every reservation, including entries outside the discovery window. Status evidence and retry state survive restarts; status health is separate from schedule health.
- Same-event coverage handoff when a route is withdrawn or its playback locator changes, preserving the watch plan and viewing timers. Every currently permitted option is sent again.
- Durable playback recovery grace, increasing retry delays, and service-outage probes. Reconnection rechecks the latest manual intent before navigation resumes.
- Demo scenarios for overlaps, overtime, delays, route failures, navigation timeout, rejected replay results, coverage handoff, service/status outages, stale status, and an empty live schedule.
- Teamarr pagination, expired-cursor recovery, atomic catalog replacement, and retention of the previous complete catalog when an HTTP refresh fails.

The controller never offers replay or start-over. An expected end time is only a planning estimate. It never completes a manual commitment because an estimate elapsed, an entry disappeared from the feed, or playback temporarily failed.

Rendered screenshots: [desktop](docs/screenshots/desktop.png) and [phone](docs/screenshots/phone.png).

## Run the demo with Docker

Clone the repository and start the demo:

```bash
git clone https://github.com/Dillflix/dillflix-live-controller.git
cd dillflix-live-controller
cp .env.example .env
docker compose up -d --build
```

Open **http://CONTROLLER_HOST_IP:8790** from your PC, or **http://localhost:8790** on the server itself. The demo clock starts at an illustrative Sunday afternoon; sample events are fictional.

Compose binds `0.0.0.0:8790` by default for LAN access. Set `CONTROLLER_BIND_ADDRESS=127.0.0.1` for a host-local authenticated nginx deployment, or another host address/`CONTROLLER_PORT` as needed. The UI uses your existing proxy authentication; direct access is intended for a trusted LAN. See [nginx configuration](docs/nginx.conf.example). For containerized nginx, attach both services to your chosen shared network and proxy to the controller service.

State is stored in the `controller-data` volume. Rebuilding the container preserves it. Demo and Teamarr modes use separate database files. Pause is also retained across restarts.

CI builds the Docker image from an owner-only checkout and checks application
imports and web assets as the non-root runtime user.

## Update an existing installation

**IIHF World Juniors hockey** (`iihf_juniors`): update the [Dillflix Teamarr
fork](https://github.com/Dillflix/teamarr/pull/7) first and [back up the controller](docs/operations.md#back-up-a-running-installation)
before upgrading. Schema 27 adds the tournament to the previous 38-league
default on all streams. Custom selections stay unchanged. See [setup and
verification](docs/expanded-leagues.md#world-juniors-hockey-schema-27) for the
Prime route, country priorities and a feed check.

Schema 20 fixes a schema-19 startup failure on installations with a shared
multi-stream plan. It updates the shared discovery selection only when every
saved stream matches the exact cup expansion; unrelated plan conflicts still
stop startup. Installations already failing on schema 19 recover on upgrade
without restoring the database. See [recovery commands](docs/expanded-leagues.md#schema-19-startup-recovery).

Schema 19 adds EFL Cup / Carabao Cup (`eng.league_cup`) and DFB-Pokal
(`ger.dfb_pokal`) to discovery, expanding previous 36-league defaults to 38.
Custom selections stay unchanged. Update Teamarr too and add the two Prime Video
routes if using an explicit broadcast map. See [cup upgrade instructions](docs/expanded-leagues.md#soccer-cups-schema-19).
Back up before upgrading; older controllers cannot open schema 19.

Schema 17 shares one subscription catalogue and discovery queue across streams
using the same Prime account. Existing results are retained; adding a player no
longer repeats the schedule scan. The shared worker uses an available player,
while route selection and live playback verification remain per device. Older
controllers cannot open the upgraded database; use a pre-upgrade backup for rollback.

Multi-stream support introduced schema 15 and an optional server-side device
registry. Existing `living-room` history and player socket remain valid. Do not
enable a second stream until its player is qualified; see the [additive setup and
rollback procedure](docs/multiple-streams.md). Schema 15 prevents older controller
versions from opening a database whose shared-plan/device ownership they do not
understand. Back up before upgrading.

Version 0.19.0 adds 25 soccer, basketball, hockey, rugby, AFL and PLL competitions.
Schema 14 expands previous default discovery selections to all 36 supported
defaults; custom and empty selections are preserved. The selection limit is now
100. Update the Dillflix Teamarr fork as well, and merge the new routes if using
an explicit broadcast configuration. See the complete [league codes and upgrade
steps](docs/expanded-leagues.md). Individual events still require confirmed
Prime Video entitlement before public/admin Play now or Add to plan.

Soccer discovery includes EFL Championship (`eng.2`), Bundesliga (`ger.1`) and
2. Bundesliga (`ger.2`). Schema 13 adds these to existing selections that match
the previous eight default leagues. Custom selections are preserved; enable the
new leagues under Settings when desired. Both apps display their full names,
and league priorities and preferred-team rankings use the existing provider IDs.
Update Teamarr alongside the controller. If `TEAMARR_BROADCAST_CONFIG` contains
an explicit `controller.league_apps` map, retain its existing entries and add
`"eng.2": "prime_video"`, `"ger.1": "prime_video"`, and `"ger.2": "prime_video"`.
Configured routes still require the corresponding channel subscription and
successful live-feed discovery in Prime Video.

Version 0.18.3 reuses event identity decisions across background entitlement
queries. Finding an unentitled feed does not stop the remaining queries from
looking for an entitled alternative. Team events now use at most three searches:
the original query, full team names, then short team names. Title-only events
still use their title. No database migration or Prime Player update is required.

Version 0.18.2 reuses confirmed foreground entitlement, repairs the playing event's
record on its next monitor, prioritizes live/planned events and overdue retries, and
replaces one-check-per-minute pacing with serialized checks at least five seconds
apart. Search now has a 15-second budget and reports catalogue timeouts explicitly.
No database migration or Prime Player update is required.

Version 0.18.1 fixes background entitlement checks repeatedly returning to Queued
when playback monitoring becomes due, and adds the **Activity → Entitlement checks**
queue with waiting reasons, errors and manual retries. See [schedule entitlement checks](docs/schedule-entitlement.md).
Event footers now combine entitlement and queue state; Check replaces Play now/Add
to plan until entitlement is confirmed. Stable playback monitoring defaults to 30
seconds; update any explicit `EXECUTOR_MONITOR_INTERVAL_SECONDS=5` in `.env` to `30`.
Version 0.18.0 added admin rechecks and subscription gating for Play now/Add to plan in both apps.
Unknown results retry from five minutes up to five hours; conclusive results are
checked once. Schema 12 migrates automatically and preserves the watch plan.

Version 0.16.9 removes confirmed completed/cancelled entries from the watch plan,
including existing entries at startup. Stale retained events now query Teamarr's
historical feed window by exact content ID to obtain current status. No Teamarr
or player upgrade is required. Missing results and failed lookups preserve the
reservation. Marking an event finished removes it immediately; undo restores the
reservation and completion intent together. No database migration is required.

Version 0.16.3 recognizes automatic runtime adaptation reported by updated Prime
Player services. Recovery preserves the watch plan and continues available
operations; an incompatible contract remains a distinct diagnostic. No controller
database migration is required. See [recovery status](docs/diagnostics.md#prime-compatibility-failures).

Version 0.16.1 removes before/after Plex media-property comparisons while retaining
title and artwork verification in the schema-9 [Plex integration](docs/plex-artwork.md).
Existing enabled installations reconcile the current event title on startup;
the default title is **Dillflix Live**. No new database migration is required.
Suspensions caused by the removed property checks resume automatically on upgrade.
For other suspended updates, correct the issue and choose **Retry Plex update**
in the Plex settings.
Back up the database before upgrading; Plex updates remain disabled until configured.

From your existing checkout:

```bash
git pull --ff-only
docker compose up -d --build
```

Keep your existing `.env` and `controller-data` volume. Version 0.12.0 upgrades to schema 8, retaining plans, settings, catalog, receipts, history, manual sessions and manual event completions alongside executor records and durable input fences. Both the 0.8.1 hotfix and 0.9–0.11 databases are supported. Real navigation stays off until configured using [executor setup](docs/executor-setup.md). The Compose bind default now permits access from another PC; use `CONTROLLER_BIND_ADDRESS=127.0.0.1` if access should go exclusively through host-local nginx. Refresh the browser after updating. Newer database schemas are rejected by older releases. See [CHANGELOG.md](CHANGELOG.md).

Configuration export under **Settings → Configuration backup** saves priorities, preferred teams, and switching/display preferences. Import shows a review before replacing those fields; it preserves the watch plan and automation mode. It is a configuration transfer, not a complete database backup, and contains no Teamarr credentials. Unresolved team IDs are retained with a warning so preferences survive temporary directory gaps.

**Undo last edit** restores the latest saved plan or configuration edit. It is shared across browsers for the device, survives restarts, and retains up to 50 recent edits. It does not rewind live playback or restore an earlier pause/resume state. Repeated undo walks backwards through available edits. Loading a demo scenario clears that sample history.

## Backup and maintenance

See [docs/operations.md](docs/operations.md) for complete Docker/local backup and restore commands, retention settings, and the accelerated recovery runner. Backups can be taken while running; restore requires the controller to be stopped and returns with automation paused. Retention runs at startup and hourly, preserving manual commitments and recovery obligations.

## Exercise playback recovery

In demo mode, load **Navigation timeout** or **Replay result rejected** from the scenario controls. The controller records the failed attempt, preserves the watch plan, and selects another eligible live event. The timeout scenario uses a three-second deadline so the transition is easy to observe. Normal requests use `NAVIGATION_TIMEOUT_SECONDS`, which defaults to 120 and has a minimum of 5.

The playback details show request purpose, observed coverage, service contact, progress, delivery attempts, the pending deadline, and the latest request error. Activity retains earlier failure reasons after a fallback starts. Request acceptance and navigation are distinct from verified live playback. A playback observation expires after at most 15 seconds without fresh playback evidence; the interface then shows **Last observed**. No new content-status conclusion is inferred from that outage.

Load **Same-event coverage change**, wait for golf to be verified, then use **+15 min**. The fixture explicitly withdraws its TSN option. The controller requests the same golf event with the remaining valid option, preserving its manual protection and original viewing timers. An estimated coverage end alone never triggers a handoff or completes an event; the source must withdraw the option or change its playback locator.

Load **Playback service outage** to disconnect the simulator after initial playback, or use **Disconnect simulator**. The controller stops new navigation and probes at increasing intervals of 5, 10, 20, 40, then 60 seconds. Playback evidence still expires. You can edit your plan during the outage; **Reconnect simulator** prompts a check and the latest live selection is honored. Probe and recovery state survive controller restart. These controls are unavailable in Teamarr mode.

When the service responds but playback evidence is missing, the controller first waits for recovery. The initial grace is `PLAYBACK_RECOVERY_GRACE_SECONDS` (default 60, minimum 5). Repeated losses after recovery attempts increase the wait, up to 300 seconds; 30 seconds of healthy observations reset that budget. After grace, selection can reopen a confirmed live target, choose a confirmed live fallback, or wait. Unknown event status never authorizes a new playback request. Fresh verified playback can continue through a status outage. A higher live manual choice takes precedence, and **Play now** can explicitly retry an unverified live target without waiting for grace.

Prime paused, buffering or temporarily unknown playback waits through the remaining
five-minute evidence window before an automatic reopen. The current request remains
unverified and continues monitoring. A final read-only check must finish before
recovery can replace it; resumed playback keeps the original request and viewing
timers. See [Prime monitoring and recovery](docs/prime-player.md#persistence-and-monitoring).

The simulator stores executor state separately from controller jobs. On restart or an uncertain delivery outcome, the controller inspects the original request before resending the same ID. Cancellation is durable and retried; it ends pending navigation and matching active playback without stopping a newer target. Manual input waits for an acknowledged device cancellation barrier. Playback calls run in a drained worker thread so slow adapter calls do not block the HTTP event loop. In real mode the embedded adapters use durable token records; model HTTP and ADB run asynchronously with finite deadlines, and physical input shares the manual-control gate.

## Exercise independent content status

Load **Reserved event outside feed** in demo mode. The Canadiens game is absent from discovery but stays in the watch plan and remains playable through an independent simulated lookup. Advancing the demo clock eventually returns an explicit ended observation and allows live fallback. **Status lookup unavailable** demonstrates a lookup failure while the schedule is healthy; the reservation remains saved.

Settings shows content-status health independently of schedule and team-directory health. Event details show the status source, observation time, effective expiry, lookup error, and whether the entry is outside the current feed. Missing or failed lookups retain still-valid evidence; expired nonterminal evidence becomes unknown. Already-confirmed terminal evidence survives outages, and a newer explicit observation can correct it.

`STATUS_INTERVAL_SECONDS` defaults to 15 (minimum 5). Lookups have a five-second timeout and bounded retry backoff. They continue while automation is paused. The internal lookup contract carries `content_id` and the complete original Teamarr entry, preserving identifiers for a future real service. Real mode uses acquired Prime Video completion evidence plus unchanged Teamarr feed facts through the same internal boundary.

**Teamarr evidence retains its original freshness.** When saved feed evidence expires, the status worker queries Teamarr for the event's original historical window and matches its exact content ID. Explicit final/cancelled results remove the reservation; missing results and failed lookups keep it unknown. Real mode also monitors the requested Prime Video content for scoped completion. Teamarr supplies no provider observation timestamp: `observed_at` is null, `received_at` is the feed read, and `timestamp_basis` is `feed_received`. Native Prime completion uses `device_observed` acquisition times. See [evidence policy](docs/executor-api-handoff.md#reading-status).

## Connect the Teamarr catalog

Rule-based **NFL RedZone** completes when every linked NFL game has an explicit
final or cancelled result. The status worker checks the saved game identities
and any newly linked games through Teamarr, including after the broadcast leaves
discovery. An unrelated evening game does not keep RedZone open. Missing games,
unknown/delayed/postponed results, failed lookups and elapsed estimated end times
do not complete it. Date-specific override broadcasts retain the existing
explicit/manual completion policy. No Teamarr or player upgrade is required.
Existing retained RedZone entries reconcile on the next status check.

Inactive unknown entries remain available in the watch plan but are excluded from
schedule browsing. Live coverage uses live status or current launch eligibility,
not the start time alone. Once a stream has no playback target, its old playback
recovery is cleared and the capture overlay displays **Waiting for live sports**.

**College Football:** update Teamarr and the controller, then enable **Settings →
Leagues in your schedule → College Football** on existing installations. New
installations include it by default. The feed and team-directory code is
`college-football`. Events, priority rules (including regular season and playoffs),
and preferred college teams use the same scheduling and Prime Player workflow as
other leagues. Prime matching still requires a playable live result; a schedule
entry alone does not establish availability. If Teamarr uses an explicit
`controller.league_apps` mapping in `TEAMARR_BROADCAST_CONFIG`, add
`"college-football": "prime_video"` alongside its other routes. Existing controller
league selections are preserved on upgrade.

Version 0.13.0 adds **continuous DAZN tennis coverage through Prime Video**.
Teamarr imports the actual Canadian broadcast listings, including day/session
titles and artwork; Tennis is available in Events and Priorities. Update
Teamarr first. See [tennis setup and validation](docs/tennis-coverage.md).

Set these values in `.env` and recreate the service:

```dotenv
CONTROLLER_MODE=teamarr
TEAMARR_URL=http://your-teamarr-host:9195
FEED_INTERVAL_SECONDS=60
```

```bash
docker compose up -d --build
```

`TEAMARR_URL` is the server root, without `/api/v1`. It must be reachable **from inside the controller container**. A hostname such as `teamarr` works only on a Docker network shared with that service; `localhost` inside a container points to that container. `TEAMARR_TOKEN` optionally supplies a bearer token if your Teamarr proxy requires one.

The adapter reads `GET /api/v1/events/feed`, covering the current time through seven days ahead, with Teamarr's normal lookback semantics. It uses schema version 1. Its first request specifies the window, selected leagues and page size; subsequent requests use the opaque cursor alone. One expired snapshot is retried from the beginning.

Choose **Settings → Leagues in your schedule** to enable or disable individual
competitions, including IIHF World Juniors. Changes persist, are included
in configuration export/import, and support **Undo last edit**. A new selection
is fetched on the next scheduled refresh. Disabled leagues stop supplying new
automatic candidates; saved watch-plan entries and current playback remain
protected and their leagues continue to be fetched while needed. RedZone, golf
coverage and special broadcasts retain their separate Teamarr configuration.

Use the matching Teamarr update for NBA/CFL/Champions League/F1 routes. This
installation accesses DAZN, Sportsnet and TSN exclusively through **Prime Video**,
so every new league's configured route is `prime_video`. Formula 1 is delivered
as separate provider-confirmed practice, qualifying, sprint and race sessions.
Only sessions within the seven-day discovery window appear; an empty league on
a quiet week is expected. Their scheduled times do not establish live status.

The team directory reads `GET /api/v1/cache/leagues/{league}/teams` on startup and hourly, independently of feed ingestion. It requests the selected leagues and leagues retained for commitments, excluding Formula 1, plus up to 16 additional leagues already known from team data. It also remembers teams encountered in events. These are Teamarr's cached rosters; an unpopulated cache can return no teams. Failed or empty refreshes never delete known teams or preferences. Settings shows directory health separately from schedule health. Provider team IDs are used for matching; Teamarr's local cache row IDs are not.

Teamarr mode defaults to simulated playback. To control the TV, follow [Prime Video executor setup](docs/executor-setup.md). In Prime Player mode, a fresh active broadcast such as RedZone with unknown status can enter the existing Prime catalogue check once its start time arrives, through priorities, the watch plan, or Play now. Its lifecycle stays unknown; only a matching entitled LIVE Prime result permits a playback attempt. Stale or withdrawn listings do not qualify through this rule. Failed feed refreshes retain the previous catalog and show degraded health; upstream fetch errors represented by Teamarr as successful empty feeds remain an upstream limitation.

## Develop locally

Use Python 3.12+ and Node.js 24, then:

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[test]'
cd frontend
npm ci
npm run build
cd ..
python -m uvicorn controller.api:create_app --factory --host 0.0.0.0 --port 8790
```

For hot reload, run the API with `--reload`, and run `npm run dev` from `frontend` in a second terminal. Vite proxies API calls to port 8790. The Python server does not automatically load `.env`; export variables in your shell when running outside Compose.

Use **one API worker**. It coordinates the shared watch plan and runs an independent
playback worker for each configured device. Existing installations keep
`living-room`; use the [add-stream helper](docs/multiple-streams.md) to add devices.

## API

Interactive request schemas are available at `/docs`; the generated OpenAPI document is at `/openapi.json`. Response shapes and the playback request contract are documented in [docs/contracts.md](docs/contracts.md).

| Endpoint | Purpose |
| --- | --- |
| `POST /v1/playbacks` | Accept real playback and return a durable token |
| `GET /v1/playbacks/{token}` | Launch progress, playback evidence and event completion |
| `POST /v1/playbacks/cancel` | Cancel navigation/active playback or fence a device intent |
| `GET /api/health` | Process health, adapter mode and executor worker state |
| `GET /api/v1/maintenance` | Retention policy and last maintenance outcome |
| `GET /api/v1/overview` | One consistent snapshot for the web interface |
| `GET /api/v1/events` | Catalog cards, lifecycle observations, options, and metadata |
| `GET /api/v1/teams?league=nhl` | Persistent team directory and independent refresh health |
| `GET /api/v1/devices/{id}/state` | Plan, configuration revision, desired target, and observed playback |
| `GET /api/v1/devices/{id}/display` | Read-only compact playback and entitled schedule for LED displays |
| `GET /api/v1/devices/{id}/screen` | Screen configuration and capture status; no device contact |
| `WS /api/v1/devices/{id}/screen/stream` | On-demand view-only H.264 stream over the authenticated origin |
| `POST /api/v1/devices/{id}/control` | Take, explicitly take over, extend, or end manual control |
| `WS /api/v1/devices/{id}/control/input` | Exclusive session-owned remote key taps and text |
| `GET /api/v1/devices/{id}/watch-plan` | Ordered commitments and estimated overlap timeline |
| `POST /api/v1/devices/{id}/watch-plan/preview` | Preview a proposed command without saving it |
| `POST` or `PATCH /api/v1/devices/{id}/watch-plan` | Add, play now, reorder, or remove |
| `DELETE /api/v1/devices/{id}/watch-plan/{entry_id}` | Remove with command ID and expected revision query parameters |
| `GET` or `PUT /api/v1/devices/{id}/rules` | Rules, per-league team ranks, and preferences |
| `POST /api/v1/devices/{id}/undo` | Undo the latest available plan or configuration edit |
| `GET /api/v1/devices/{id}/configuration` | Export versioned configuration JSON |
| `GET /api/v1/devices/{id}/broadcast-overlay` | Small retained-state public overlay projection with a five-second lease |
| `POST /api/v1/devices/{id}/configuration/import/preview` | Validate and review an import without saving |
| `POST /api/v1/devices/{id}/configuration/import` | Apply a reviewed configuration at its expected revision |
| `POST /api/v1/devices/{id}/automation` | Pause or resume automation |
| `POST /api/v1/devices/{id}/completions` | Manually mark an event finished for this device; undoable |
| `POST /api/v1/devices/{id}/simulate` | Explain a selection without changing playback |
| `GET /api/v1/devices/{id}/activity` | Recent decisions and actions |
| `GET /api/v1/devices/{id}/jobs` | Recent playback requests, including original Teamarr payloads |
| `GET /api/v1/updates` | SSE invalidation notifications; clients fetch current state |
| `POST /api/v1/simulation` | Demo clock/scenario controls; unavailable in Teamarr mode |

## Checks

```bash
. .venv/bin/activate
python -m pytest -q
cd frontend
npm run test:browser
```

The browser runner builds the interface, starts a temporary demo API/database, checks desktop and phone workflows, and stops the API. Set `CONTROLLER_TEST_PYTHON` if Python is not on the active path. Linux x64 uses the npm-packaged Chromium; other platforms require `npx playwright install chromium`. `TEST_BASE_URL` can target a separate **disposable demo instance**: the tests deliberately reset its sample watch plan.

Coverage includes database upgrades, persistent undo, configuration round trips, stale previews across browsers, team-directory failures and provider IDs, API persistence, manual overlaps, overtime, failed playback fallback, unknown status, original payload preservation, and pagination failures. Playback tests cover lost acknowledgements, restart reconciliation, cancellation retry, intent fencing, late results, deadlines, rejected replay/wrong-content observations, and observation expiry/recovery. Status tests cover out-of-window commitments, timestamp preservation, failed/missing/unknown lookups, bounded timeouts, late/invalid results, lease loss, restart persistence, and explicit terminal corrections. Desktop, 390 px phone, and 320 px phone layouts are checked for horizontal overflow. These browser tests use Chromium viewport emulation, not physical phone or Safari testing.

## Real playback and remaining validation

The [API guide](docs/executor-api-handoff.md), [OpenAPI contract](docs/executor-api.openapi.yaml), and [setup guide](docs/prime-player.md) cover Play, token status and Cancel. Cancellation acknowledges input quiescence independently of native stop confirmation. Fresh Prime `Ended` for the owning, previously verified live attempt completes the selected event and lets scheduling advance. Pause, stop, errors and missing evidence remain recovery conditions. Teamarr and explicit manual completion also supply lifecycle evidence.

See [the roadmap](docs/roadmap.md) and [architecture](docs/architecture.md) for boundaries and remaining host validation. Run the target-TV procedure before relying on unattended navigation. Real model accuracy, Prime account availability, protected video visibility, physical mobile browsers, Docker/nginx and live endurance have not been validated in this development environment. Other streaming app adapters and independent sports-results providers remain future integrations.

Source repository: [Dillflix/dillflix-live-controller](https://github.com/Dillflix/dillflix-live-controller). This application is versioned and deployed independently of Teamarr.


## Prime Player manual ownership (optional)

With Prime Player API 11 / 0.1.0a23, set `PRIME_PLAYER_SOCKET` to its Unix socket to require an acknowledged service handoff before remote input. Wake, keys and text then go through Prime Player. There is no direct-input fallback when configured. See [setup and validation](docs/prime-player-ownership.md). The same gateway is used by the `prime-player` workflow. Simulator mode can also use the service for manual input.
