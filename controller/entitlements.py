"""Durable, low-priority entitlement enrichment of the imported Teamarr catalogue."""

import asyncio
import json
import logging
import time
from datetime import UTC, datetime
from functools import partial
from uuid import uuid4

from fastapi import HTTPException

from .database import PreparationChanged, encode
from .entitlement_store import account_id, identity
from .executor.models import ExecutorError
from .model_diagnostics import capture_model_calls_async
from .planner import allowed_options, parse_time
from .prime_player.entitlement import choose_entitlement
from .prime_player.identity_cache import EventMatchCache
from .prime_player.labels import prime_option, search_queries
from .prime_player.search import choose_search
from .prime_player.linear import catalogue_capability, read_catalogue

log = logging.getLogger(__name__)
SEARCH_SECONDS = 15
CHECK_SECONDS = 120
DISPATCH_INTERVAL = 5
DEFER_SECONDS = 60
SERVICE_ERRORS = frozenset({
    "prime_unavailable", "prime_incompatible", "prime_api_incompatible", "prime_runtime_recovering",
    "prime_runtime_unsupported", "prime_network_recovering", "prime_ownership_unavailable",
    "prime_device_mismatch", "prime_transport_unknown",
})


def retry_delay(failures):
    return min(5 * 60 * 2 ** min(max(failures - 1, 0), 6), 5 * 60 * 60)


def no_listing(evidence):
    audit = evidence.get("audit") or {}
    attempts = audit.get("search_attempts") or []
    return (not evidence.get("error") and not audit.get("error") and audit.get("search_queries_exhausted") is True
            and audit.get("match_status") == "no_match" and bool(attempts)
            and all(a.get("state") == "no_matching_feed" and not a.get("error") for a in attempts))


def no_listing_retry(now, start):
    # One useful start-time check, but never a burst after a recent search.
    next_check = now + 24 * 60 * 60
    if start and now < start < next_check:
        next_check = max(start, now + 60 * 60)
    return next_check


def queue_priority(row, item, device, prefer_retry=True):
    """Urgent events first; zero-valued initial deadlines must not starve retries."""
    committed = {entry["content_id"] for entry in device["plan"]}
    urgent = item["lifecycle"]["state"] == "live" or item["content_id"] in committed
    return (-row["manual"], not urgent, (row["failures"] > 0) != prefer_retry,
            parse_time(item["start_time"]).timestamp(), row["next_check"], row["content_id"])


class Deferred(Exception):
    """Playback has priority; keep this job without counting an access failure."""


class Settled(Exception):
    """Foreground evidence completed this event while background work was running."""


class EntitlementChecks:
    def entitlement_key(self, key, device_id=None):
        # Queue/progress belong to the shared Prime account, not the viewer's TV.
        return key

    def seed_entitlements(self, db, *, seeds=None):
        if not self.executor:
            return
        # Unchanged entries keep their result, including reimports. Changed
        # entries must be requeued when the read model invalidates that result.
        # Deduplication lasts for the catalogue retention window, not forever.
        scope = account_id(db, self.root.device_id)
        records = {r["content_id"]: r for r in db.execute(
            "SELECT e.content_id,e.state,v.evidence FROM event_entitlements e INDEXED BY entitlement_summary "
            "JOIN entitlement_read_models v ON v.device_id=e.device_id AND v.content_id=e.content_id "
            "WHERE e.device_id=?", (scope,)
        )}
        if seeds is None:
            seeds = {}
            for row in db.execute("SELECT id,snapshot FROM contents WHERE active=1 AND source='teamarr'"):
                snapshot = json.loads(row["snapshot"])
                if any(prime_option(o) for o in snapshot.get("viewing_options", [])):
                    seeds[row["id"]] = identity({"snapshot": snapshot, "viewing_options": allowed_options(snapshot)})
        for content_id, fingerprint in seeds.items():
            previous = records.get(content_id)
            if previous is None:
                db.execute(
                    "INSERT OR IGNORE INTO event_entitlements(device_id,content_id,next_check) VALUES (?,?,0)",
                    (scope, content_id),
                )
            if previous is None or previous["state"] not in {"complete", "retry"}:
                continue  # Preserve queued/manual, in-flight and stopped work.
            evidence = json.loads(previous["evidence"])
            if evidence.get("identity") and evidence["identity"] != fingerprint:
                # Keep the old evidence for audit; entitlement_views already
                # exposes it as unknown. Never carry an old no-listing delay
                # or a completed job's NULL deadline into the new check.
                db.execute(
                    "UPDATE event_entitlements SET state='queued',next_check=0,check_id=NULL "
                    "WHERE device_id=? AND content_id=?",
                    (scope, content_id),
                )

    def entitlement_views(self, db, device_id, items):
        if not self.executor:
            for item in items:
                item["entitlement"] = None
            return items
        device_id = account_id(db, self.root.device_id)
        ids = tuple(i["content_id"] for i in items)
        if not ids:
            return items
        scope = "(" + ",".join("?" for _ in ids) + ")" if len(ids) <= 64 else "(SELECT id FROM contents)"
        params = (device_id, *ids) if len(ids) <= 64 else (device_id,)
        records = {r["content_id"]: r for r in db.execute(
            f"""SELECT e.content_id,e.status,e.state,e.checked_at,e.next_check,v.evidence AS view_evidence
                FROM event_entitlements e INDEXED BY entitlement_summary JOIN entitlement_read_models v
                ON v.device_id=e.device_id AND v.content_id=e.content_id
                WHERE e.device_id=? AND e.content_id IN {scope}""", params
        )}
        for item in items:
            if item.get("source") == "prime_idle":
                fresh = item["lifecycle"]["state"] == "live" and not item["lifecycle"].get("stale")
                item["entitlement"] = {"status": "entitled" if fresh else "unknown",
                    "state": "complete" if fresh else "retry", "checked_at": item["lifecycle"].get("observed_at"),
                    "next_check_at": None, "blocked": False, "result": None,
                    "reason": "Fresh Prime live catalogue" if fresh else "Awaiting fresh Prime catalogue",
                    "can_check": False}
                continue
            row = records.get(item["content_id"])
            relevant = any(prime_option(o) for o in item["viewing_options"])
            if not self.executor or not relevant:
                item["entitlement"] = None
                continue
            # The full evidence can include large catalogue response bodies.
            # Read only the fields used by cards/planning, not those bodies on every tick.
            evidence = {}
            if row:
                evidence = json.loads(row["view_evidence"])
            stale = bool(evidence.get("identity") and evidence["identity"] != identity(item))
            status = row["status"] if row and not stale else "unknown"
            # A Prime-only denial cannot disable another permitted application.
            blocked = status == "unentitled" and all(prime_option(o) for o in item["viewing_options"])
            item["entitlement"] = {
                "status": status, "state": row["state"] if row else "queued",
                "checked_at": row["checked_at"] if row else None,
                "next_check_at": datetime.fromtimestamp(row["next_check"], UTC).isoformat()
                if row and row["next_check"] else None,
                "blocked": blocked,
                "result": "no_listing" if not stale and no_listing(evidence) else None,
                "reason": "Event details changed; recheck entitlement" if stale else evidence.get("reason"),
                "can_check": item["lifecycle"]["state"] not in {"ended", "cancelled"},
            }
        return items

    def entitlement_command(self, device_id, command):
        def apply(db, device):
            scope = account_id(db, self.root.device_id)
            if not self.executor:
                raise HTTPException(409, "Entitlement checks require Prime Player")
            item = next(iter(self.items(db, device_id, content_ids={command.content_id})), None)
            if not item:
                raise HTTPException(404, "Content is not in the catalogue")
            if not item.get("entitlement") or not item["entitlement"]["can_check"]:
                raise HTTPException(422, "This event cannot be checked for Prime entitlement")
            db.execute(
                "INSERT OR IGNORE INTO event_entitlements(device_id,content_id,next_check) VALUES (?,?,0)",
                (scope, command.content_id),
            )
            # Keep both in-flight work and its last observation; another click coalesces.
            db.execute(
                "UPDATE event_entitlements SET state='queued',next_check=0,manual=1 "
                "WHERE device_id=? AND content_id=? AND state!='checking'",
                (scope, command.content_id),
            )
        return self.mutate(device_id, command.command_id, command.expected_revision,
                           command.model_dump(), apply)

    def entitlement_blocker(self, db, device, *, device_read=True, allow_idle_uncertainty=False):
        """Routine monitoring owns device I/O, not matching already fetched data."""
        workflow = self.executor
        if not workflow or workflow.stopping:
            return "Playback service is not running"
        for field, reason in (
            ("manual_control", "Manual control is active"),
            ("input_handoff", "Device control is changing"),
            ("player_recovery", "Prime runtime recovery is in progress"),
        ):
            if device.get(field):
                return reason
        recovery = device.get("recovery") or {}
        observed = device.get('observed') or {}
        idle_uncertainty = bool(
            allow_idle_uncertainty and str(device.get('desired', '')).startswith('prime_idle:')
            and observed.get('content_id') == device.get('desired')
            and db.execute("SELECT 1 FROM executor_jobs j JOIN executor_devices d "
                           "ON d.device_id=j.device_id AND d.current_token=j.token "
                           "WHERE j.request_id=? AND j.device_id=? AND j.intent=? "
                           "AND j.state='playing_verified' AND j.cancel_requested=0 AND j.retired_at IS NULL",
                           (observed.get('request_id'), device['id'], device['intent_version'])).fetchone()
        )
        # Retained retry history is not active device work. It can outlive the
        # old assignment, or remain during the stable-playback observation window.
        current = {device.get("desired"), (device.get("observed") or {}).get("content_id")} - {None}
        if not idle_uncertainty and recovery.get("since") and recovery.get("content_id") in current:
            return "Playback recovery is in progress"
        if device.get("playback_state") == 'navigating' or (
                device.get('playback_state') == 'unverified' and not idle_uncertainty):
            return "Waiting for playback to become stable"
        if device.get("prime_network", {}).get("state") == "transitioning":
            return "Network location is changing"
        for name in ("catalogue_task", "player_recovery_task"):
            task = getattr(workflow, name, None)
            if task and not task.done():
                return "Foreground catalogue or recovery work has priority"
        if db.execute("SELECT 1 FROM jobs WHERE device_id=? AND state='pending' LIMIT 1", (device["id"],)).fetchone():
            return "A playback request has priority"
        if db.execute(
            "SELECT 1 FROM executor_jobs WHERE device_id=? AND cancel_requested=1 UNION ALL "
            "SELECT 1 FROM executor_jobs WHERE device_id=? AND cancel_requested=0 "
            "AND state IN ('accepted','navigating') LIMIT 1", (device["id"], device["id"]),
        ).fetchone():
            return "Playback launch or cancellation has priority"
        if not device_read:
            return None
        if workflow.input_lock.locked():
            return "Waiting for the current device operation"
        if workflow.active and not workflow.active.done():
            return "Playback monitoring has priority"
        if db.execute(
            "SELECT 1 FROM executor_jobs WHERE device_id=? AND cancel_requested=1 UNION ALL "
            "SELECT 1 FROM executor_jobs WHERE device_id=? AND cancel_requested=0 "
            "AND state IN ('accepted','navigating') UNION ALL "
            "SELECT 1 FROM executor_jobs WHERE device_id=? AND cancel_requested=0 "
            "AND state='playing_verified' AND next_check<=? LIMIT 1",
            (device["id"], device["id"], device["id"], time.time()),
        ).fetchone():
            return "Playback monitoring has priority"
        return None

    def entitlement_idle(self, db, device):
        return self.entitlement_blocker(db, device) is None

    def entitlement_progress(self, db, phase, *, content_id=None, reason=None):
        self.db.set_meta(db, self.entitlement_key("entitlement_worker"), {
            "phase": phase, "content_id": content_id, "reason": reason,
            "updated_at": time.time(), "device_id": self.device_id,
        })

    def entitlement_service_failure(self, db, device_id, error):
        key = "entitlement_service:" + device_id
        previous = self.db.meta(db, key, {})
        failures = previous.get("failures", 0) + 1
        value = {"error": error.detail(), "failures": failures, "at": time.time(),
                 "next_probe": time.time() + min(300, 30 * 2 ** min(failures - 1, 4))}
        self.db.set_meta(db, key, value)
        self.entitlement_progress(db, "waiting", reason="Prime search unavailable: " + str(error))

    def entitlement_write(self, function, *args):
        with self.db.transaction() as db:
            return function(db, *args)

    def entitlement_dependency(self, device_id):
        with self.db.snapshot() as db:
            return self.db.meta(db, "entitlement_service:" + device_id, {})

    async def entitlement_service_ready(self, workflow, device_id):
        """Probe one shared dependency before claiming any event job."""
        blocked = await self.playback_work(self.entitlement_dependency, device_id)
        if blocked.get("next_probe", 0) > time.time():
            return False
        try:
            async with workflow.input_lock:
                health = await workflow.player.health()
                if health.get("serial") != self.settings.screen_adb_serial:
                    raise ExecutorError("prime_device_mismatch", "Prime Player device differs")
                workflow.player.require(health, "search")
                workflow.player.ownership(health, automatic=True)
        except ExecutorError as exc:
            await self.playback_work(self.entitlement_write, self.entitlement_service_failure, device_id, exc)
            return False
        def repair_dependency():
            with self.db.transaction() as db:
                scope = account_id(db, self.root.device_id)
                self.db.set_meta(db, "entitlement_service:" + device_id, {})
                # Older deployments charged shared outages to individual events.
                # Preserve that history, but don't leave them behind hours of backoff
                # after the dependency has recovered.
                repair = blocked or not self.db.meta(db, "entitlement_service_repaired:" + device_id, False)
                for row in (db.execute("SELECT content_id,evidence FROM event_entitlements "
                                       "WHERE device_id=? AND state='retry'", (scope,)).fetchall() if repair else []):
                    if (json.loads(row["evidence"]).get("error") or {}).get("code") in SERVICE_ERRORS:
                        db.execute("UPDATE event_entitlements SET state='queued',next_check=0 "
                                   "WHERE device_id=? AND content_id=?", (scope, row["content_id"]))
                self.db.set_meta(db, "entitlement_service_repaired:" + device_id, True)
        await self.playback_work(repair_dependency)
        return True

    def entitlement_queue(self, db, device, items):
        if not self.executor:
            return None
        now = time.time()
        scope = account_id(db, self.root.device_id)
        projected = {i["content_id"]: i for i in items}
        rows, history_rows = [], []
        counts = {s: 0 for s in ("queued", "checking", "retry", "complete", "stopped")}
        failures = 0
        for r in db.execute("SELECT e.content_id,e.state,e.failures,e.started_at,e.next_check,e.manual,"
                            "v.evidence AS view_evidence "
                            "FROM event_entitlements e INDEXED BY entitlement_summary JOIN contents c ON c.id=e.content_id "
                            "JOIN entitlement_read_models v ON v.device_id=e.device_id AND v.content_id=e.content_id "
                            "WHERE e.device_id=? ORDER BY "
                            "CASE e.state WHEN 'checking' THEN 0 WHEN 'retry' THEN 1 WHEN 'queued' THEN 2 ELSE 3 END,"
                            "e.manual DESC,e.next_check,e.content_id", (scope,)):
            item = projected.get(r["content_id"])
            if not item or not item.get("entitlement"):
                continue
            evidence = json.loads(r["view_evidence"])
            error, last_deferral = evidence.get("error"), evidence.get("last_deferral")
            terminal = item["lifecycle"]["state"] in {"ended", "cancelled"}
            eligible = not terminal and bool(item["active"] or r["manual"])
            if eligible:
                counts[r["state"]] += 1
                failures += int(r["state"] == "retry" and bool(error))
            (rows if eligible else history_rows).append({"content_id": r["content_id"], "title": item["title"],
                         "entitlement": item["entitlement"], "failures": r["failures"],
                         "error": error, "last_deferral": last_deferral,
                         "started_at": datetime.fromtimestamp(r["started_at"], UTC).isoformat()
                         if r["started_at"] else None,
                         "eligible": eligible,
                         "history_reason": "Event ended or cancelled" if terminal else
                         "Outside the imported schedule window" if not eligible else None,
                         "due": r["next_check"] is not None and r["next_check"] <= now,
                         "manual": bool(r["manual"])})
        worker = self.db.meta(db, self.entitlement_key("entitlement_worker", device["id"]), {})
        candidates = self.entitlement_players(db)
        worker_id = worker.get("device_id", self.root.device_id)
        service = {} if candidates else self.db.meta(db, "entitlement_service:" + worker_id, {})
        reason = worker.get("reason")
        phase = worker.get("phase", "starting")
        due = [r for r in rows if r["eligible"] and r["due"] and r["entitlement"]["state"] in {"queued", "retry"}]
        dispatch = self.db.meta(db, self.entitlement_key("entitlement_dispatch_after", device["id"]), 0)
        if not worker or now - worker["updated_at"] > CHECK_SECONDS + 30:
            phase, reason = "unavailable", "Entitlement worker has not reported progress recently"
        elif counts["checking"] and phase == "idle":
            phase, reason = "waiting", "Waiting to recover an interrupted check"
        elif not counts["checking"]:
            blocker = None if candidates else "All players are busy or unavailable"
            if len(self.root.runtimes) == 1:
                blocker = self.entitlement_blocker(db, device)
            if due and blocker:
                phase, reason = "waiting", blocker
            elif due and not any(r["manual"] for r in due) and now < dispatch:
                phase, reason = "waiting", "Brief pause between automatic checks"
            elif due:
                phase, reason = "ready", "Queued work is ready to run"
            elif any(r["eligible"] and r["entitlement"]["state"] == "retry" for r in rows):
                phase, reason = "waiting", "Waiting for scheduled retries"
            elif any(r["eligible"] and r["entitlement"]["state"] == "queued" for r in rows):
                phase, reason = "waiting", "Waiting to resume deferred checks"
            else:
                phase, reason = "idle", "No checks are due"
            if worker.get("phase") == "error":
                phase, reason = "error", worker.get("reason")
        if service:
            phase, reason = "waiting", "Prime search unavailable: " + service["error"]["message"]
        return {"scope": "account", "worker_device_id": worker_id,
                "worker_device_name": self.db.device(db, worker_id)["name"],
                "phase": phase, "reason": reason, "counts": counts, "failed_jobs": failures,
                "service_error": service.get("error"),
                "service_probe_at": datetime.fromtimestamp(service["next_probe"], UTC).isoformat() if service else None,
                "updated_at": datetime.fromtimestamp(worker["updated_at"], UTC).isoformat() if worker else None,
                "dispatch_after": datetime.fromtimestamp(service["next_probe"] if service else dispatch, UTC).isoformat()
                if service or dispatch > now else None,
                "rows": rows, "history_rows": history_rows}

    def prepare_entitlement_planning(self, db):
        scope = account_id(db, self.root.device_id)
        if db.execute("SELECT 1 FROM event_entitlements WHERE device_id=? AND state='checking' "
                      "AND (started_at IS NULL OR started_at>=?) LIMIT 1",
                      (scope, time.time() - CHECK_SECONDS - 30)).fetchone():
            return self.prepare_planning(db, device_ids=(self.device_id,), content_ids=set(), include_snapshot=False)
        # Cleanup still covers every queued/retry event, including completion
        # before its retry deadline. Settled positives/history need no projection.
        ids = {row[0] for row in db.execute(
            "SELECT content_id FROM event_entitlements WHERE device_id=? AND "
            "(state IN ('queued','retry','checking') OR "
            "(state='complete' AND status='unentitled' AND manual=0))", (scope,))}
        return self.prepare_planning(db, device_ids=(self.device_id,), content_ids=ids, include_snapshot=False)

    def prepare_entitlement_check(self):
        if not self.executor:
            return
        now = time.time()
        with self.db.transaction(prepare=self.prepare_entitlement_planning, version=self.planning_version) as db:
            device = self.db.device(db, self.device_id)
            scope = account_id(db, self.root.device_id)
            if not self.db.lease(db, "entitlements:account", self.root.owner, now, CHECK_SECONDS + 60):
                return
            self.entitlement_progress(db, "idle")
            # Upgrade existing no-listing deadlines to daily checks from the last
            # check, including legacy scans; never errors, manual or active work.
            if not self.db.meta(db, "entitlement_no_listing_v2", False):
                for old in db.execute("SELECT e.*,c.snapshot FROM event_entitlements e "
                                      "JOIN contents c ON c.id=e.content_id "
                                      "WHERE e.state='retry' AND e.status='unknown' AND e.manual=0").fetchall():
                    evidence = json.loads(old["evidence"])
                    audit = evidence.get("audit") or {}
                    snapshot = json.loads(old["snapshot"])
                    attempts = audit.get("search_attempts") or []
                    if (old["checked_at"] and (no_listing(evidence)
                            or [a.get("query") for a in attempts] == search_queries(snapshot))):
                        audit["search_queries_exhausted"] = True
                        if no_listing(evidence):
                            evidence["reason"] = "No Prime listing found"
                            evidence["retry_failures"] = 0
                            checked = parse_time(old["checked_at"]).timestamp()
                            start = parse_time(snapshot["start_time"]).timestamp()
                            db.execute("UPDATE event_entitlements SET next_check=?,evidence=? "
                                       "WHERE device_id=? AND content_id=?",
                                       (no_listing_retry(checked, start), encode(evidence),
                                        old["device_id"], old["content_id"]))
                self.db.set_meta(db, "entitlement_no_listing_v2", True)
            # A lost response after restart is unknown. Never immediately replay it.
            for row in db.execute(
                "SELECT * FROM event_entitlements WHERE device_id=? AND state='checking' AND started_at<?",
                (scope, now - CHECK_SECONDS - 30),
            ).fetchall():
                self.finish_entitlement(db, row, "unknown", {"reason": "Check interrupted; retry scheduled"})
            if db.execute("SELECT 1 FROM event_entitlements WHERE device_id=? AND state='checking' LIMIT 1",
                          (scope,)).fetchone():
                return
            items = {i["content_id"]: i for i in self.planning_items(db, device["id"])}
            # Completed denials from older releases must also discover listings
            # added later. Base the deadline on the original check, not restart
            # time; repeated imports must never push it into the future.
            for old in db.execute("SELECT content_id,checked_at FROM event_entitlements WHERE device_id=? "
                                  "AND state='complete' AND status='unentitled' AND manual=0",
                                  (scope,)).fetchall():
                item = items.get(old["content_id"])
                if not item or not item["active"]:
                    continue
                checked = parse_time(old["checked_at"])
                start = parse_time(item["start_time"])
                db.execute("UPDATE event_entitlements SET state='retry',next_check=? "
                           "WHERE device_id=? AND content_id=?",
                           (no_listing_retry(checked.timestamp(), start.timestamp() if start else None)
                            if checked else 0, scope, old["content_id"]))
            # Completion cleanup is independent of retry deadlines and playback priority.
            stoppable = {r[0] for r in db.execute(
                "SELECT content_id FROM event_entitlements WHERE device_id=? AND state IN ('queued','retry')", (scope,))}
            for item in items.values():
                if item["content_id"] in stoppable and item["lifecycle"]["state"] in {"ended", "cancelled"}:
                    db.execute("UPDATE event_entitlements SET state='stopped',next_check=NULL,manual=0 "
                               "WHERE device_id=? AND content_id=? AND state IN ('queued','retry')",
                               (scope, item["content_id"]))
            due = db.execute(
                "SELECT e.content_id,e.manual,e.failures,e.next_check FROM event_entitlements e "
                "JOIN contents c ON c.id=e.content_id "
                "WHERE (c.active=1 OR e.manual=1) AND e.device_id=? AND e.state IN ('queued','retry') "
                "AND e.next_check<=? ORDER BY e.manual DESC,e.next_check,e.content_id", (scope, now),
            ).fetchall()
            if not due or not self.entitlement_idle(db, device):
                return
            prefer_retry = not self.db.meta(db, "entitlement_last_retry:" + scope, False)
            due = sorted((r for r in due if r["content_id"] in items),
                         key=lambda r: queue_priority(r, items[r["content_id"]], device, prefer_retry))
            row = None
            for candidate in due:
                item = items.get(candidate["content_id"])
                if item and item["lifecycle"]["state"] in {"ended", "cancelled"}:
                    db.execute("UPDATE event_entitlements SET state='stopped',next_check=NULL WHERE device_id=? AND content_id=?",
                               (scope, candidate["content_id"]))
                    continue
                if item and (item["active"] or candidate["manual"]) and item.get("entitlement"):
                    row = dict(db.execute("SELECT * FROM event_entitlements WHERE device_id=? AND content_id=?",
                                          (scope, candidate["content_id"])).fetchone())
                    break
            if not row or not self.entitlement_idle(db, device):
                return
            if not row["manual"] and now < self.db.meta(db, self.entitlement_key("entitlement_dispatch_after"), 0):
                return
            item = self.with_source(db, items[row["content_id"]])
        return row, item, device

    def entitlement_players(self, db):
        """Choose a usable player for the single queue; prefer an idle screen."""
        candidates = []
        for runtime in self.root.runtimes.values():
            device = self.db.device(db, runtime.device_id)
            dependency = self.db.meta(db, "entitlement_service:" + runtime.device_id, {})
            if (dependency.get("next_probe", 0) <= time.time()
                    and runtime.entitlement_idle(db, device)):
                candidates.append((bool(device.get("observed")), runtime.device_id, runtime))
        return [runtime for _, _, runtime in sorted(candidates, key=lambda value: value[:2])]

    async def check_entitlement_once(self):
        # The root worker owns dispatch. The same lock also coalesces explicit
        # invocations through different runtimes, including health-before-claim.
        async with self.root.entitlement_lock:
            def available():
                with self.db.snapshot() as db:
                    return self.entitlement_players(db)
            candidates = await self.playback_work(available)
            if not candidates:
                # Expire interrupted/ended work even while every player is busy.
                await self.playback_work(self.root.prepare_entitlement_check)
                await self.playback_work(self.entitlement_write, lambda db:
                    self.entitlement_progress(db, "waiting", reason="All players are busy or unavailable"))
            for runtime in candidates:
                if await runtime._check_entitlement_once():
                    break

    async def _check_entitlement_once(self):
        prepared = await self.playback_work(self.prepare_entitlement_check)
        if prepared is None:
            return True  # Nothing due; do not rebuild the same queue on every player.
        row, item, device = prepared
        workflow = self.executor
        if not await self.entitlement_service_ready(workflow, device["id"]):
            return
        def claim(row):
            with self.db.transaction() as db:
                current = db.execute("SELECT * FROM event_entitlements WHERE device_id=? AND content_id=?",
                                     (row["device_id"], row["content_id"])).fetchone()
                if (not current or current["state"] not in {"queued", "retry"}
                        or current["check_id"] != row["check_id"]
                        or not self.entitlement_idle(db, self.db.device(db, device["id"]))):
                    return
                row = dict(current)
                now = time.time()
                row.update(check_id=uuid4().hex, started_at=now)
                db.execute(
                    "UPDATE event_entitlements SET state='checking',check_id=?,started_at=?,next_check=NULL,manual=0 "
                    "WHERE device_id=? AND content_id=?", (row["check_id"], now, row["device_id"], row["content_id"]),
                )
                self.db.set_meta(db, self.entitlement_key("entitlement_dispatch_after"), now + DISPATCH_INTERVAL)
                self.db.set_meta(db, "entitlement_last_retry:" + row["device_id"], row["failures"] > 0)
                self.entitlement_progress(db, "searching", content_id=row["content_id"])
            return row

        row = await self.playback_work(claim, row)
        if row is None:
            return True
        evidence = {"identity": identity(item), "device_id": device["id"]}
        request = {"content_snapshot": item["snapshot"], "allowed_viewing_options": item["viewing_options"]}
        context = {"source": "schedule_entitlement", "device_id": device["id"],
                   "content_id": item["content_id"], "check_id": row["check_id"]}

        def check_priority():
            with self.db.snapshot() as db:
                current_check = db.execute(
                    "SELECT check_id FROM event_entitlements WHERE device_id=? AND content_id=?",
                    (row["device_id"], row["content_id"]),
                ).fetchone()
                if not current_check or current_check[0] != row["check_id"]:
                    raise Settled()
                current = self.db.device(db, device["id"])
                blocker = self.entitlement_blocker(db, current, device_read=False)
                if blocker:
                    raise Deferred(blocker)

        def progress(phase, reason=None):
            with self.db.transaction() as db:
                self.entitlement_progress(db, phase, content_id=row["content_id"], reason=reason)

        async def before_match():
            await self.playback_work(check_priority)
            await self.playback_work(progress, "matching", "Matching fetched catalogue results; playback monitoring can continue")

        async def wait_for_read():
            # Keep earlier search/matching progress while a routine monitor runs.
            # Launch, manual control and recovery still defer the entire job.
            waiting = False
            while True:
                await self.playback_work(check_priority)
                def read_blocker():
                    with self.db.snapshot() as db:
                        return self.entitlement_blocker(db, self.db.device(db, device["id"]))
                blocker = await self.playback_work(read_blocker)
                if not blocker:
                    break
                if not waiting:
                    await self.playback_work(progress, "waiting", blocker)
                    waiting = True
                # The whole job's deadline bounds this wait. A slow ordinary
                # monitor must not reset otherwise valid matching progress.
                await asyncio.sleep(0.25)

        async def search(query):
            await wait_for_read()
            await self.playback_work(progress, "searching", "Reading Prime catalogue data")
            async with workflow.input_lock:
                health = await workflow.player.health()
                if health.get("serial") != self.settings.screen_adb_serial:
                    raise ExecutorError("prime_device_mismatch", "Prime Player device differs")
                workflow.player.require(health, catalogue_capability(request))
                ownership = workflow.player.ownership(health, automatic=True)
                result = await read_catalogue(workflow.player, request, query, SEARCH_SECONDS, ownership)
                after = await workflow.player.health()
                if after["session_id"] != health["session_id"] or result.get("session_id") != after["session_id"]:
                    raise ExecutorError("prime_stale_result", "Prime session changed during entitlement check")
                if workflow.player.ownership(after, automatic=True) != ownership:
                    raise ExecutorError("prime_stale_result", "Prime ownership changed during entitlement check")
                workflow.require_catalogue_generation(after, result)
                evidence.update(session_id=result.get("session_id"), generation=result.get("generation"),
                                network_context_id=result.get("network_context_id"), search_id=result.get("search_id"))
                return result

        broadcast_cache = {}

        async def fetch_broadcasts(results, content_id):
            # Only catalogue reads, fenced just like search. No resolve/play and
            # no network changes are authorized by an entitlement check.
            await wait_for_read()
            await self.playback_work(progress, "searching", "Reading alternate Prime broadcast access")
            async with workflow.input_lock:
                await self.playback_work(check_priority)
                health = await workflow.player.health()
                workflow.player.require(health, "broadcasts")
                if health.get("serial") != self.settings.screen_adb_serial:
                    raise ExecutorError("prime_device_mismatch", "Prime Player device differs")
                if health["session_id"] != results.get("session_id"):
                    raise ExecutorError("prime_stale_result", "Prime session changed during broadcast check")
                ownership = workflow.player.ownership(health, automatic=True)
                workflow.require_catalogue_generation(health, results)
                cache_key = (results.get("session_id"), results.get("generation"),
                             results.get("network_context_id"), content_id, encode(ownership))
                if cache_key in broadcast_cache:
                    return broadcast_cache[cache_key]
                response = await workflow.player.broadcasts(content_id, ownership)
                after = await workflow.player.health()
                if after["session_id"] != health["session_id"] or workflow.player.ownership(after, automatic=True) != ownership:
                    raise ExecutorError("prime_stale_result", "Prime ownership changed during broadcast check")
                workflow.require_catalogue_generation(after, results)
                broadcast_cache[cache_key] = response
                return response

        status = "unknown"
        deferred = None
        try:
            async with asyncio.timeout(CHECK_SECONDS):
                async with capture_model_calls_async(lambda _: None, recorder=workflow.model_captures.record, context=context):
                    _, selected, audit = await choose_search(
                        request, device["preferences"]["timezone"], workflow.matcher, search, None,
                        lambda a: evidence.update(audit=a),
                        select=partial(choose_entitlement, EventMatchCache(workflow.matcher),
                                       before_match=before_match, fetch_broadcasts=fetch_broadcasts,
                                       broadcast_matcher=workflow.matcher),
                        exhaust_denials=True,
                    )
                await self.playback_work(check_priority)
                if selected:
                    status = {"ENTITLED": "entitled", "UNENTITLED": "unentitled"}.get(
                        selected.get("entitlement_status"), "unknown")
                evidence.update(reason={"entitled": "Included with your subscription",
                                        "unentitled": "Subscription required for the matching feeds",
                                        "unknown": "Entitlement unconfirmed"}[status], audit=audit)
        except Settled:
            pass
        except Deferred as exc:
            deferred = str(exc)
        except ExecutorError as exc:
            if exc.code in SERVICE_ERRORS:
                deferred = "Prime search unavailable: " + str(exc)
                await self.playback_work(self.entitlement_write, self.entitlement_service_failure, device["id"], exc)
            else:
                evidence.update(reason="Entitlement check failed; retry scheduled", error=exc.detail())
        except asyncio.CancelledError:
            evidence["reason"] = "Check interrupted; retry scheduled"
            raise
        except Exception as exc:
            evidence.update(reason="Entitlement check failed; retry scheduled",
                            error=exc.detail() if isinstance(exc, ExecutorError) else {"code": type(exc).__name__})
        finally:
            def persist(status):
                with self.db.transaction() as db:
                    current_item = next(iter(self.items(db, device["id"], content_ids={item["content_id"]})), None)
                    if current_item and identity(current_item) != evidence["identity"]:
                        status = "unknown"
                        evidence["reason"] = "Event details changed during the check"
                        evidence.pop("audit", None)
                    if current_item and current_item["lifecycle"]["state"] in {"ended", "cancelled"}:
                        db.execute("UPDATE event_entitlements SET state='stopped',next_check=NULL WHERE check_id=?", (row["check_id"],))
                    elif deferred:
                        retained = json.loads(row["evidence"])
                        retained["last_deferral"] = {"reason": deferred, "at": datetime.now(UTC).isoformat()}
                        db.execute("UPDATE event_entitlements SET state='queued',next_check=?,manual=?,evidence=? WHERE check_id=?",
                                   (time.time() + DEFER_SECONDS, row["manual"], encode(retained), row["check_id"]))
                    else:
                        self.finish_entitlement(db, row, status, evidence)
                    self.entitlement_progress(db, "waiting" if deferred else "idle", reason=deferred)
            await self.playback_work(persist, status)
        return True

    def finish_entitlement(self, db, row, status, evidence):
        failures = row["failures"] + 1 if status == "unknown" else 0
        previous = json.loads(row["evidence"])
        short_failures = previous.get("retry_failures", row["failures"]) + 1 if status == "unknown" else 0
        evidence["retry_failures"] = short_failures
        next_check = time.time() + retry_delay(short_failures) if status == "unknown" else None
        if status == "unentitled" or (status == "unknown" and no_listing(evidence)):
            if status == "unknown":
                evidence["reason"] = "No Prime listing found"
            evidence["retry_failures"] = 0
            content = db.execute("SELECT snapshot FROM contents WHERE id=?", (row["content_id"],)).fetchone()
            start = json.loads(content[0]).get("start_time") if content else None
            next_check = no_listing_retry(time.time(), parse_time(start).timestamp() if start else None)
        db.execute(
            "UPDATE event_entitlements SET state=?,status=?,failures=?,next_check=?,checked_at=?,evidence=? "
            "WHERE device_id=? AND content_id=? AND check_id=?",
            ("retry" if next_check is not None else "complete", status, failures,
             next_check,
             datetime.now(UTC).isoformat(), encode(evidence), row["device_id"], row["content_id"], row["check_id"]),
        )

    async def run_entitlements(self):
        while True:
            try:
                await self.check_entitlement_once()
            except PreparationChanged:
                pass  # Keep queue state intact and prepare again on the next pass.
            except Exception as exc:
                log.exception("Schedule entitlement worker failed")
                reason = f"Entitlement worker failed: {type(exc).__name__}"
                try:
                    await self.playback_work(self.entitlement_write,
                                             lambda db: self.entitlement_progress(db, "error", reason=reason))
                except Exception:
                    log.exception("Could not persist entitlement worker failure; will retry")
            await asyncio.sleep(2)
