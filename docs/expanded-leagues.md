# Expanded sports discovery (0.19.0)

## World Juniors hockey (schema 27)

1. Update and restart the [Dillflix Teamarr fork](https://github.com/Dillflix/teamarr/pull/7).
   The Bell Media provider supplies the IIHF World Junior Championship through
   the standard games feed. The league is seeded on startup for both new and
   existing installations. If your `TEAMARR_BROADCAST_CONFIG` explicitly sets
   `controller.league_apps`, merge `"iihf_juniors": "prime_video"` into that map.
   With default routes no configuration change is needed.
2. [Back up the running controller](operations.md#back-up-a-running-installation)
   before rebuilding. Use your existing Compose files, environment and volumes.
   Schema 27 adds the tournament once to the full previous 38-league preset,
   including reordered selections and shared stream plans. It preserves custom
   and empty lists. Older versions require the pre-upgrade database to roll back.
3. In **Settings → Leagues in your schedule**, check **IIHF World Juniors**.
   On the next refresh, search Events for **World Juniors** or a country.
   To prefer Canada, for example, create a rule for this league and Canada,
   leave the phase at **Any**, and move it above less important rules.
   TSN supplies round names, but not a reliable regular/playoffs classification.
   The upgrade does not reorder your priorities.

### Deploy on the systemd-managed host

From the existing Dillflix **Teamarr** checkout on `main`, after applying any
explicit route change above, rebuild the local image and check startup:

```bash
(
set -euo pipefail
git pull --ff-only origin main
docker compose up -d --build teamarr
docker compose ps -a teamarr
docker compose logs --tail=30 teamarr
)
```

Once Teamarr is ready, run the following with the existing controller running
and its `.env` in place. This saves a verified backup before the upgrade. The
systemd unit uses the existing Prime Player socket and Compose configuration.

```bash
(
set -euo pipefail
cd /appdata/dillflix-live-controller
mkdir -p backups
DILLFLIX_BACKUP="controller-$(date -u +%Y%m%dT%H%M%SZ).sqlite3"
docker compose exec -T controller python -m controller.ops backup "/tmp/$DILLFLIX_BACKUP"
docker compose exec -T controller python -m controller.ops verify "/tmp/$DILLFLIX_BACKUP"
docker compose cp "controller:/tmp/$DILLFLIX_BACKUP" "backups/$DILLFLIX_BACKUP"
git pull --ff-only origin main
docker compose build controller
sudo systemctl restart dillflix-controller.service
docker compose ps -a controller
docker compose logs --tail=30 controller
)
```

### Verify the schedule

To check the next seven days from the controller host without starting playback,
run this from the controller checkout using the deployed Compose configuration:

```bash
docker compose exec -T controller python - <<'PY'
import asyncio
import os
from controller.teamarr import TeamarrClient

client = TeamarrClient(os.environ["TEAMARR_URL"], os.getenv("TEAMARR_TOKEN", ""))
items, _ = asyncio.run(client.fetch_snapshot(["iihf_juniors"], sources=["games"]))
print(len(items), "World Juniors entries")
for item in items:
    print(item["start_time"], item["title"], item["status"],
          [route["app"] for route in item["viewing_options"]])
PY
```

Unresolved knockout slots appear only once TSN provides both countries and a
start time. Cached scores and status can lag. Prime searches use both U20 team
labels, then the usual country names. A bare national matchup needs the model
to establish the competition. Pregame shows and condensed editions are not
games. A configured route is not subscription evidence: the public schedule
still requires confirmed access, and playback requires a matching live feed.
Check **Activity → Entitlement checks** for the account-specific result.
No Prime Player upgrade is needed.

## Soccer cups (schema 19)

Discovery now also includes EFL Cup / Carabao Cup (`eng.league_cup`) and
DFB-Pokal (`ger.dfb_pokal`), bringing the default selection to 38 competitions.
Update Teamarr and the controller together. Schema 19 adds both cups once when
the saved selection matches the previous 36 defaults, preserving their order.
Custom and empty selections remain unchanged; enable the cups in Settings.
Back up the controller database before upgrading; older versions cannot open
schema 19. Restore the backup to roll back.

If Teamarr has an explicit `controller.league_apps` map, merge these entries:

```json
{
  "eng.league_cup": "prime_video",
  "ger.dfb_pokal": "prime_video"
}
```

Both use Teamarr's existing ESPN soccer providers. Prime Video entitlement and
live availability checks still apply; a DAZN listing alone does not establish
availability through the Prime channel.

## Schema 19 startup recovery

Schema 19 expanded device discovery selections but omitted the canonical
`fleet_plan` metadata. Multi-stream installations could then fail startup with
`Saved stream plans differ from the shared plan`. Schema 20 repairs this exact
mismatch, including databases already upgraded to schema 19. It changes only
the shared discovery list after verifying that all stream planning fields agree
with the expected expansion. Other conflicts remain errors; watch plans,
priorities, playback state and custom discovery lists are not overwritten.

For the existing systemd-managed installation, retain its `.env`, Compose
configuration and data volume. Teamarr needs no additional update for this fix.
Run on the deployment host:

```bash
(
set -euo pipefail
cd /appdata/dillflix-live-controller
git switch main
git pull --ff-only origin main
docker compose build controller
sudo systemctl restart dillflix-controller.service
docker compose ps -a controller
docker compose logs --tail=60 controller
)
```

The systemd unit starts the stack with its established Compose files. A successful
oneshot service status alone does not prove application readiness; confirm that
the container stays running and the existing web URL responds. Older controllers
cannot open schema 20; retain the pre-upgrade backup for rollback.

## Original expansion

The controller adds the following 25 competitions to the existing 11 defaults.
Teamarr already supplies their providers; no new provider API keys are required.

| Competition | Teamarr league code | Provider |
| --- | --- | --- |
| EFL League One | `eng.3` | espn |
| EFL League Two | `eng.4` | espn |
| UEFA Europa League | `uefa.europa` | espn |
| UEFA Conference League | `uefa.europa.conf` | espn |
| Premier League | `eng.1` | espn |
| Serie A | `ita.1` | espn |
| La Liga | `esp.1` | espn |
| MLS | `usa.1` | espn |
| NWSL | `usa.nwsl` | espn |
| FA Cup | `eng.fa` | espn |
| WNBA | `wnba` | espn |
| NCAA Men's Basketball | `mens-college-basketball` | espn |
| NCAA Women's Basketball | `womens-college-basketball` | espn |
| PWHL | `pwhl` | bellmedia |
| CHL | `chl` | bellmedia |
| OHL | `ohl` | bellmedia |
| WHL | `whl` | bellmedia |
| QMJHL | `qmjhl` | bellmedia |
| NCAA Men's Hockey | `mens-college-hockey` | espn |
| NCAA Women's Hockey | `womens-college-hockey` | espn |
| United Rugby Championship | `urc` | espn |
| Premiership Rugby | `prem` | espn |
| NRL | `nrl` | espn |
| Australian AFL | `afl` | squiggle |
| PLL | `pll` | espn |

Use these canonical league codes, not Teamarr display aliases such as `epl`,
`mls`, `ncaam` or `ncaah`. CHL and its three constituent leagues are distinct
provider competitions. The controller preserves their opaque event IDs and does
not merge events by display names.

## Upgrade and enable

1. Back up the controller database and Teamarr configuration using the existing
   deployment procedures.
2. Deploy the matching Dillflix Teamarr feed update and restart Teamarr.
3. If `TEAMARR_BROADCAST_CONFIG` omits `controller.league_apps`, the new routes
   are automatic. If it contains an explicit map, merge the entries below into
   that map, keeping all other leagues, sources and configuration fields.
   An explicit empty map still disables routes.
4. Deploy controller 0.19.0 and restart it. Schema 14 adds the new competitions
   only when the saved selection matches the previous 11 defaults (order does
   not matter). Older eight-league defaults pass through schema 13 first.
   Custom and empty selections remain unchanged; enable desired leagues under
   **Settings → Leagues in your schedule**. New installations start with all 36.
5. Refresh the browser. Check schedule and team-directory health, then verify
   actual event entitlement. Public and admin apps share the same discovery
   selection; existing public action permissions and admin priority still apply.

Merge these **entries** into `controller.league_apps`; this is not a replacement
for the complete broadcast configuration:

```json
{
  "eng.3": "prime_video",
  "eng.4": "prime_video",
  "uefa.europa": "prime_video",
  "uefa.europa.conf": "prime_video",
  "eng.1": "prime_video",
  "ita.1": "prime_video",
  "esp.1": "prime_video",
  "usa.1": "prime_video",
  "usa.nwsl": "prime_video",
  "eng.fa": "prime_video",
  "wnba": "prime_video",
  "mens-college-basketball": "prime_video",
  "womens-college-basketball": "prime_video",
  "pwhl": "prime_video",
  "chl": "prime_video",
  "ohl": "prime_video",
  "whl": "prime_video",
  "qmjhl": "prime_video",
  "mens-college-hockey": "prime_video",
  "womens-college-hockey": "prime_video",
  "urc": "prime_video",
  "prem": "prime_video",
  "nrl": "prime_video",
  "afl": "prime_video",
  "pll": "prime_video"
}
```

A configured `prime_video` route is permission to search Prime Video, not proof
of subscription access or a live broadcast. Selected television coverage,
TSN+ exclusives, Sportsnet+ digital content, and DAZN/Fubo packages may differ
from the Prime channel catalog. Existing entitlement checks continue to gate
actions in both apps; no broadcaster-based fallback or standalone app launch
has been added.

Up to 100 leagues can be selected per controller device. The controller retains
20-league feed batches, including leagues retained by watch-plan commitments,
and publishes only after every batch succeeds. An unavailable batch preserves
the previous complete schedule. Teamarr's feed accepts up to 100 league filters.

No Prime Player update is needed for this change. Production subscription
availability, upstream schedules and device playback require live acceptance;
the regression suite uses synthetic events and mocked provider responses.

