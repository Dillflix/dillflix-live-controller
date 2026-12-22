"""Durable playback coordination, independent of executor implementation."""

import json
import time
import uuid
from datetime import UTC, datetime, timedelta

from .database import encode
from .planner import parse_time, is_idle, idle_blocked, retained_idle_identity
from .recovery import PlaybackRecovery, compatible_options


class PlaybackCoordinator(PlaybackRecovery):
    @staticmethod
    def keep_pending_launch(device, job, item):
        """Preserve an issued launch through unknown status, within its deadline."""
        return bool(
            job
            and item
            and job["state"] == "pending"
            # Acceptance is durable identity; progress is only a display phase.
            and job["executor_job_id"]
            and job["intent"] == device["intent_version"]
            and job["content_id"] == device.get("desired")
            and job["deadline_at"] is not None
            and job["deadline_at"] > time.time()
            and (item["lifecycle"]["state"] == "unknown" or is_idle(item))
            and (not is_idle(item) or retained_idle_identity(device, item, datetime.now(UTC)))
            and not device.get("manual_control")
            and not device.get("input_handoff")
            and device["automation"] == "active"
            and compatible_options(
                json.loads(job["payload"])["allowed_viewing_options"], item["viewing_options"]
            )
        )

    def owns_device(self, db, device_id):
        row = db.execute(
            "SELECT owner,expires FROM leases WHERE resource=?", (f"device:{device_id}",)
        ).fetchone()
        return row is not None and row["owner"] == self.owner and row["expires"] > time.time()

    def prepare_playback(self, db, request_id=None):
        from .fleet import available_stream, planning_devices
        device = self.db.device(db, self.device_id)
        if request_id is not None:
            job = db.execute("SELECT state,device_id FROM jobs WHERE id=?", (request_id,)).fetchone()
            if not job or job["state"] != "pending" or not self.owns_device(db, job["device_id"]):
                return {}
        elif not available_stream(self, device["id"], device):
            return {}
        return self.prepare_planning(db, device_ids=planning_devices(self, db, device), include_snapshot=False)

    def stage_playback(self):
        real = datetime.now(UTC)
        with self.db.transaction(prepare=self.prepare_playback, version=self.planning_version) as db:
            if not self.db.lease(db, "device:" + self.device_id, self.owner, time.time()):
                return False
            d = self.db.device(db, self.device_id)
            self.prune_completed_plan(db, d)
            recovery_id = (d.get("recovery") or {}).get("content_id")
            if recovery_id and recovery_id not in {d.get("desired"), (d.get("observed") or {}).get("content_id")}:
                d["recovery"] = None
                if d.get("retry_playback") == recovery_id:
                    d["retry_playback"] = None
                self.db.save_device(db, d)
            if d.get("manual_control") or d.get("input_handoff") or d["automation"] == "paused":
                return True
            if d.get("executor_health", {}).get("state") == "offline":
                d["reason"] = "Playback service unavailable; waiting for recovery. Watch plan retained."
                self.db.save_device(db, d)
                return True
            if self.executor and hasattr(self.executor, "player_recovery_ready"):
                if not self.executor.player_recovery_ready(db, d):
                    return True
            from .fleet import planning_devices
            if not set(planning_devices(self, db, d)).issubset(db.prepared):
                # Eligibility changed during the read/write handoff. The next
                # tick also handles allocation changed by completion cleanup;
                # never rebuild a full catalogue under the writer.
                return True
            items = self.planning_items(db, d["id"])
            indexed = {i["content_id"]: i for i in items}
            now = self.now(db)
            from .fleet import select_for_stream
            decision = select_for_stream(self, db, d, items, now, real)
            d["force_switch"] = False
            target = decision["content_id"]
            d["reason"] = decision["reason"]
            d["next_candidate"] = decision.get("next_candidate")
            pending = db.execute(
                "SELECT * FROM jobs WHERE device_id=? AND intent=? AND state='pending'",
                (d["id"], d["intent_version"]),
            ).fetchone()
            if decision.get("selection_only") and not pending:
                # An already-issued read may finish under its original budget.
                # Its stale nomination is never permission for a new Play.
                self.db.save_device(db, d)
                return True
            if decision.get("retry_after") and decision.get("prime_readiness") and self.executor:
                # Catalogue waiting is an observation, not a new playback intent.
                self.db.save_device(db, d)
                return True
            if decision.get("retry_after"):
                # Preserve the requested event while its launch is backed off.
                # Fence fallback work issued by an older controller version,
                # then let cancellation drain before the due retry is delivered.
                if target != d.get("desired") or pending:
                    d["intent_version"] += 1
                    d["desired"] = target
                    db.execute(
                        "UPDATE jobs SET state='superseded' WHERE device_id=? AND state='pending'",
                        (d["id"],),
                    )
                d["playback_state"] = "waiting" if decision.get("prime_readiness") else "failed"
                self.db.save_device(db, d)
                return True
            pending_item = indexed.get(d.get("desired"))
            retain_pending = self.keep_pending_launch(d, pending, pending_item)
            may_hold = ((not idle_blocked(decision) or is_idle(indexed.get(target, {})))
                        if is_idle(pending_item or {}) else (not target or is_idle(indexed.get(target, {}))))
            if may_hold and retain_pending:
                target = pending["content_id"]
                d["reason"] = "Continuing the accepted playback request; event status temporarily unavailable"
                if d.get("stream_assignment") is not None:
                    d["stream_assignment"]["content_id"] = target
            observed = d.get("observed") or {}
            if observed.get("verified") and observed.get("content_id") == d.get("retry_playback"):
                d["retry_playback"] = None
            previous_job = db.execute(
                "SELECT * FROM jobs WHERE id=?", (observed.get("request_id"),)
            ).fetchone()
            options = indexed[target]["viewing_options"] if target else []
            changed_pending = bool(
                pending
                and target == pending["content_id"]
                and not compatible_options(json.loads(pending["payload"])["allowed_viewing_options"], options)
            )
            handoff = bool(
                target
                and observed.get("content_id") == target
                and previous_job
                and not compatible_options(
                    json.loads(previous_job["payload"])["allowed_viewing_options"],
                    options,
                    observed.get("viewing_option_id"),
                )
            )
            recovery = d.get("recovery") or {}
            retry_due = recovery.get("retry_after") and real >= parse_time(recovery["retry_after"])
            retry = bool(
                target
                and observed.get("content_id") == target
                and not observed.get("verified")
                and (retry_due or d.get("retry_playback") == target)
                and indexed[target]["playable"]
            )
            idle_retirement = bool(
                not target and previous_job and observed.get('request_id')
                and observed.get('content_id') == d.get('desired')
                and d.get('preferences', {}).get('idle_sports_enabled')
                and is_idle(indexed.get(d.get('desired'), {}))
                and indexed[d['desired']]['lifecycle']['state'] not in {'ended', 'cancelled'}
                and d['desired'] not in d.get('manual_completions', {})
            )
            if (idle_retirement and hasattr(self.playback, 'prepare_recovery')
                    and (recovery.get('retry_after') and not retry_due
                         or not self.playback.prepare_recovery(
                             db, observed.get('request_id'), parse_time(recovery.get('retry_after'))
                             or real - timedelta(seconds=self.settings.observation_ttl), require_loss=True))):
                # No replacement plus expired catalogue proof is not a Stop
                # request. Keep this attempt monitored while discovery retries.
                d['reason'] = 'Programme guide unavailable; retaining playback while discovery retries'
                self.db.save_device(db, d)
                return True
            if (
                retry
                and not handoff
                and d.get("retry_playback") != target
                and hasattr(self.playback, "prepare_recovery")
                and not self.playback.prepare_recovery(
                    db, observed.get("request_id"), parse_time(recovery["retry_after"]),
                    require_loss=is_idle(indexed.get(target, {})),
                )
            ):
                d["reason"] = "Rechecking the current playback attempt before recovery"
                self.db.save_device(db, d)
                return True
            missing_job = bool(target and not pending and d["playback_state"] == "navigating")
            needs_request = (
                target != d.get("desired")
                or changed_pending
                or missing_job
                or (
                    not pending
                    and (handoff or retry or (target and d["playback_state"] in {"waiting", "failed"}))
                )
            )
            # Retaining unknown current playback is not permission to reopen it.
            if target and not indexed[target]["playable"]:
                needs_request = False
            if needs_request and target:
                # Ranking thousands of events needs no source bodies. Only the
                # chosen request/route needs the complete, unchanged snapshot.
                indexed[target] = self.with_source(db, indexed[target])
            if needs_request and target and self.executor:
                preparation = self.executor.prepare_selection(db, d, indexed[target])
                if preparation["state"] not in {"ready", "network_acquisition_required"}:
                    d["reason"] = "Checking Prime catalogue before switching playback"
                    d["next_candidate"] = decision
                    self.db.save_device(db, d)
                    return True
            if needs_request:
                d["intent_version"] += 1
                d["desired"] = target
                db.execute(
                    "UPDATE jobs SET state='superseded' WHERE device_id=? AND state='pending'", (d["id"],)
                )
                if self.executor and not target and previous_job:
                    db.execute(
                        "UPDATE jobs SET state='cancelled',cancel_sent=0 WHERE id=?", (previous_job["id"],)
                    )
                if target:
                    item = indexed[target]
                    request_id = str(uuid.uuid4())
                    payload = {
                        "schema_version": 1,
                        "request_id": request_id,
                        "device_id": d["id"],
                        "intent_version": d["intent_version"],
                        "content_id": target,
                        "mode": "live",
                        "content_snapshot_schema_version": 1,
                        "content_snapshot": item["snapshot"],
                        "allowed_viewing_options": item["viewing_options"],
                        "purpose": "route_handoff"
                        if handoff or changed_pending
                        else "recovery"
                        if retry
                        else "selection",
                        "previous_request_id": observed.get("request_id"),
                    }
                    if retry and not handoff:
                        recovery["attempts"] = recovery.get("attempts", 0) + 1
                        d["recovery"] = recovery
                    d["retry_playback"] = None
                    d.setdefault("prime_access", {}).pop(target, None)
                    budget = self.settings.navigation_timeout
                    if self.executor and hasattr(self.executor, "navigation_budget"):
                        budget = self.executor.navigation_budget(item["viewing_options"], budget, item["snapshot"])
                    if self.settings.mode == "demo" and item["snapshot"].get("_simulation", {}).get(
                        "stall_navigation"
                    ):
                        budget = 3  # Short, visible deadline for the explicit timeout scenario.
                    db.execute(
                        "INSERT INTO jobs(id,device_id,intent,content_id,state,ready_at,payload,deadline_at,progress) "
                        "VALUES (?,?,?,?,?,?,?,?,?)",
                        (
                            request_id,
                            d["id"],
                            d["intent_version"],
                            target,
                            "pending",
                            time.time() + self.settings.simulation_delay,
                            encode(payload),
                            time.time() + budget,
                            "queued",
                        ),
                    )
                    d["automatic_attempt"] = (
                        None
                        if decision["manual"]
                        else {
                            "content_id": target,
                            "intent_version": d["intent_version"],
                            "revision": d["revision"],
                            "deadline_at": time.time() + budget,
                            "options": item["viewing_options"],
                            "deferred_retries": {
                                cid: failure["retry_after"]
                                for cid, failure in d["failures"].items()
                                if failure.get("retry_after") and real < parse_time(failure["retry_after"])
                            },
                        }
                    )
                    d["playback_state"] = "navigating"
                    self.log(
                        db,
                        now.isoformat(),
                        f"Opening {item['title']}",
                        "Updating coverage for the same event"
                        if handoff or changed_pending
                        else "Recovering live playback"
                        if retry
                        else decision["reason"],
                        "navigation",
                    )
                else:
                    d["playback_state"], d["observed"] = "waiting", None
                    self.log(db, now.isoformat(), "Waiting for live sports", decision["reason"])
            if not target:
                # Also reconcile records left by older versions, where desired
                # was already cleared but playback recovery survived forever.
                d["playback_state"], d["observed"] = "waiting", None
                d["recovery"] = d["retry_playback"] = d["automatic_attempt"] = None
            elif d.get("recovery") and d["recovery"].get("content_id") != target:
                d["recovery"] = None
            self.db.save_device(db, d)
            return True

    def fail_attempt(self, db, d, job, reason, state="failed", device_recovery=False):
        if d.get("player_recovery") or device_recovery:
            db.execute("UPDATE jobs SET state='device_recovery',progress='device_recovery',error=? WHERE id=?",
                       (reason, job["id"]))
            d["playback_state"] = "waiting"
            d["reason"] = (d.get("player_recovery") or {}).get("reason", "Reevaluating playback after player recovery; watch plan retained")
            return
        prior = d["failures"].get(job["content_id"], {})
        attempts = prior.get("attempts", 0) + 1
        wait = 5 if attempts == 1 else 15 if attempts == 2 else 300
        d["failures"][job["content_id"]] = {
            "attempts": attempts,
            "retry_after": (datetime.now(UTC) + timedelta(seconds=wait)).isoformat(),
            "reason": reason,
        }
        db.execute("UPDATE jobs SET state=?,progress=?,error=? WHERE id=?", (state, state, reason, job["id"]))
        d["playback_state"] = "failed"
        self.log(
            db,
            self.now(db).isoformat(),
            f"Playback {state.replace('_', ' ')}",
            f"{reason}. Watch plan retained; retry after {wait} seconds.",
            "failure",
            d["id"],
        )

    def observation_error(self, job, observation, *, now=None):
        if not isinstance(observation, dict):
            return "Playback verification is missing"
        identity = {
            "device_id": job["device_id"],
            "request_id": job["id"],
            "intent_version": job["intent"],
            "content_id": job["content_id"],
        }
        if any(observation.get(k) != v for k, v in identity.items()):
            return "Playback observation identity does not match the request"
        if (
            observation.get("presentation") != "live"
            or observation.get("verified") is not True
            or observation.get("health") != "healthy"
        ):
            return "Requested live playback was not verified"
        options = json.loads(job["payload"])["allowed_viewing_options"]
        if observation.get("viewing_option_id") not in {o["id"] for o in options}:
            return "Playback used an option outside the permitted set"
        try:
            observed = parse_time(observation.get("observed_at"))
            until = parse_time(observation.get("valid_until"))
            now = now or datetime.now(UTC)
            if (
                not observed
                or not until
                or not (
                    observed <= now + timedelta(seconds=5)
                    and until > now
                    and until > observed
                    and now - observed < timedelta(seconds=self.settings.playback_evidence_ttl)
                )
            ):
                return "Playback observation is stale or has invalid timing"
        except (TypeError, ValueError, AttributeError):
            return "Playback observation has invalid timing"
        return None

    def receive_playback_report(self, request_id, report):
        """One guarded path for inspection responses and future callbacks."""
        with self.db.transaction(prepare=lambda db: self.prepare_playback(db, request_id),
                                 version=self.planning_version) as db:
            job = db.execute("SELECT * FROM jobs WHERE id=?", (request_id,)).fetchone()
            if not job or job["state"] != "pending" or not self.owns_device(db, job["device_id"]):
                return False
            d = self.db.device(db, job["device_id"])
            if d["id"] not in db.prepared:
                return False
            items = self.planning_items(db, d["id"])
            from .fleet import select_for_stream
            decision = select_for_stream(self, db, d, items, self.now(db), datetime.now(UTC), reserve=False)
            item = next((i for i in items if i["content_id"] == job["content_id"]), None)
            chosen = next((i for i in items if i["content_id"] == decision["content_id"]), {})
            may_hold = ((not idle_blocked(decision) or is_idle(chosen)) if is_idle(item or {})
                        else not decision["content_id"] or is_idle(chosen))
            holding = may_hold and self.keep_pending_launch(d, job, item)
            if (
                d.get("manual_control")
                or d.get("input_handoff")
                or d["automation"] == "paused"
                or job["intent"] != d["intent_version"]
                or job["content_id"] != d["desired"]
                or (decision["content_id"] != job["content_id"] and not holding)
                or not item
                or (not item["playable"] and not holding)
                or not compatible_options(
                    json.loads(job["payload"])["allowed_viewing_options"], item["viewing_options"]
                )
            ):
                db.execute("UPDATE jobs SET state='superseded' WHERE id=?", (request_id,))
                return False
            readiness = report.get("state") if isinstance(report, dict) else None
            finished = None
            try:
                finished = parse_time(report.get("finished_at")) if isinstance(report, dict) else None
            except (TypeError, ValueError):
                pass
            completed_search = (
                readiness in {"waiting_for_feed", "access_unknown", "feeds_unavailable", "feeds_locked", "no_matching_feed"}
                and finished is not None
                and job["deadline_at"] is not None
                and finished.timestamp() <= min(job["deadline_at"], time.time())
            )
            if job["deadline_at"] is not None and job["deadline_at"] <= time.time() and not completed_search:
                self.fail_attempt(db, d, job, "Navigation exceeded its deadline", "timed_out", device_recovery=bool(report and report.get("device_recovery")))
            elif not isinstance(report, dict) or any(
                report.get(k) != v
                for k, v in {
                    "request_id": job["id"],
                    "device_id": job["device_id"],
                    "intent_version": job["intent"],
                    "content_id": job["content_id"],
                }.items()
            ):
                self.fail_attempt(
                    db, d, job, "Executor response identity does not match the request", "rejected"
                )
            elif completed_search:
                from .event_attempts import attempt_status, record_failure
                if report.get("nontechnical_failure") is True:
                    record_failure(d, job["content_id"], job["id"], readiness, finished.isoformat())
                reason = {
                    "waiting_for_feed": "Waiting for the live feed; search will retry in 60 seconds",
                    "access_unknown": "Prime access or readiness is unknown; search will retry in 60 seconds",
                    "feeds_unavailable": "Matching Prime feeds are unavailable; watch-plan entry retained",
                    "feeds_locked": "Matching feeds are not entitled; watch-plan entry retained",
                    "no_matching_feed": "No matching Prime feed found; automatic retry suppressed; watch-plan entry retained",
                }[readiness]
                if readiness == "access_unknown" and report.get("reason"):
                    reason = str(report["reason"])[:1000] + "; search will retry in 60 seconds"
                budget = attempt_status(d, job["content_id"])
                if budget and budget["exhausted"]:
                    reason = budget["message"]
                d.setdefault("prime_access", {})[job["content_id"]] = {
                    "state": readiness,
                    "scope": d.get("prime_network_scope"),
                    "expires_at": (time.time() + (self.executor.network_policy.ttl if self.executor else 300))
                    if d.get("prime_network_scope") or report.get("nontechnical_failure") else None,
                    "reason": reason,
                    "observed_at": finished.isoformat(),
                    "retry_after": (finished + timedelta(seconds=60)).isoformat()
                    if readiness in {"waiting_for_feed", "access_unknown"}
                    else None,
                    "options": json.loads(job["payload"])["allowed_viewing_options"],
                }
                d["failures"].pop(job["content_id"], None)
                d["playback_state"], d["reason"] = "waiting", reason
                if d.get("observed"):
                    d["observed"]["verified"] = False
                db.execute(
                    "UPDATE jobs SET state=?,progress=?,executor_job_id=?,error=NULL WHERE id=?",
                    (readiness, readiness, report.get("executor_job_id"), request_id),
                )
                self.log(
                    db,
                    self.now(db).isoformat(),
                    reason,
                    report.get("reason") or "Prime search completed without launching playback",
                    "navigation",
                    d["id"],
                )
            elif report.get("state") in {"accepted", "navigating"}:
                progress = report.get("phase") or report["state"]
                if report.get("progress_reason"):
                    d["reason"] = report["progress_reason"]
                    self.db.save_device(db, d)
                if job["progress"] != progress:
                    self.log(
                        db,
                        self.now(db).isoformat(),
                        report.get("progress_reason") or "Playback request " + report["state"],
                        "Playback verification is pending" if progress == "verifying" else "Preparing the requested live coverage",
                        "navigation",
                        d["id"],
                    )
                db.execute(
                    "UPDATE jobs SET executor_job_id=?,progress=?,error=NULL WHERE id=?",
                    (report.get("executor_job_id"), progress, request_id),
                )
            elif report.get("state") == "playing_verified":
                error = self.observation_error(job, report.get("observation"))
                if error:
                    self.fail_attempt(db, d, job, error, "rejected")
                else:
                    same_event = (d.get("observed") or {}).get("content_id") == job["content_id"]
                    d["observed"] = report["observation"]
                    d["playback_state"] = "verified"
                    if not same_event:
                        d["started_at"], d["last_switch_at"] = (
                            self.now(db).isoformat(),
                            datetime.now(UTC).isoformat(),
                        )
                    self.note_verified_playback(d, datetime.now(UTC))
                    d["failures"].pop(job["content_id"], None)
                    db.execute(
                        "UPDATE jobs SET state='verified',progress='playing_verified',executor_job_id=?,error=NULL WHERE id=?",
                        (report.get("executor_job_id"), request_id),
                    )
                    self.log(
                        db,
                        self.now(db).isoformat(),
                        "Live playback verified" if self.executor else "Simulated live playback verified",
                        "Requested content and live presentation matched the observation",
                        "verified",
                        d["id"],
                    )
            else:
                self.fail_attempt(
                    db, d, job, str(report.get("reason") or "Executor did not verify live playback")[:1000],
                    device_recovery=bool(report.get("device_recovery"))
                )
            self.db.save_device(db, d)
            return db.execute("SELECT state FROM jobs WHERE id=?", (request_id,)).fetchone()[0] in {
                "pending",
                "verified",
            }

    def deliver_pending(self):
        with self.db.transaction() as db:
            jobs = [
                dict(r)
                for r in db.execute("SELECT * FROM jobs WHERE state='pending' AND device_id=?", (self.device_id,))
            ]
        for job in jobs:
            with self.db.transaction() as db:
                if not self.owns_device(db, job["device_id"]):
                    return
                if not self.executor_available(db):
                    return
                d = self.db.device(db, job["device_id"])
                if (
                    d.get("manual_control")
                    or d.get("input_handoff")
                    or d["automation"] == "paused"
                    or job["intent"] != d["intent_version"]
                ):
                    continue
                if job["deadline_at"] is None:
                    job["deadline_at"] = time.time() + self.settings.navigation_timeout
                    db.execute("UPDATE jobs SET deadline_at=? WHERE id=?", (job["deadline_at"], job["id"]))
                if job["ready_at"] > time.time():
                    continue
            # Calls happen after committing coordinator state; never hold a DB lock across executor I/O.
            try:
                report = self.inspect_playback(job["id"])
                if report is None and time.time() >= job["deadline_at"]:
                    with self.db.transaction() as db:
                        d = self.db.device(db, job["device_id"])
                        self.fail_attempt(db, d, job, "Navigation exceeded its deadline", "timed_out", device_recovery=bool(report and report.get("device_recovery")))
                        self.db.save_device(db, d)
                    continue
                if report is None:
                    with self.db.transaction() as db:
                        db.execute(
                            "UPDATE jobs SET delivery_attempts=delivery_attempts+1 WHERE id=?", (job["id"],)
                        )
                    report = self.playback.submit(json.loads(job["payload"]))
                if not self.receive_playback_report(job["id"], report):
                    continue
                if report.get("state") in {"accepted", "navigating"}:
                    report = self.inspect_playback(job["id"])
                    if report is not None:
                        self.receive_playback_report(job["id"], report)
            except Exception as exc:
                with self.db.transaction() as db:
                    if self.owns_device(db, job["device_id"]):
                        db.execute(
                            "UPDATE jobs SET ready_at=?,progress='retrying',error=? WHERE id=? AND state='pending'",
                            (
                                time.time() + min(2 ** min(job["delivery_attempts"] + 1, 4), 15),
                                f"{type(exc).__name__}: executor delivery or inspection failed",
                                job["id"],
                            ),
                        )

    def inspect_playback(self, request_id):
        report = self.playback.inspect(request_id)
        # A historical successful job alone is not a current device observation.
        if isinstance(report, dict) and report.get("state") == "playing_verified":
            observation = self.playback.observe(report["device_id"])
            if isinstance(observation, dict) and observation.get("request_id") == request_id:
                report = {**report, "observation": observation}
        return report

    def cancel_obsolete(self):
        with self.db.transaction() as db:
            if not self.owns_device(db, self.device_id) or not self.executor_available(db):
                return
            jobs = [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM jobs WHERE device_id=? AND state IN ('cancelled','superseded','failed','timed_out','rejected','waiting_for_feed','access_unknown','feeds_unavailable','feeds_locked','no_matching_feed') AND cancel_sent=0", (self.device_id,)
                )
            ]
        for job in jobs:
            try:
                self.playback.cancel(job["id"])
            except Exception:
                continue  # Durable cancellation remains queued for a later tick/restart.
            with self.db.transaction() as db:
                db.execute("UPDATE jobs SET cancel_sent=1 WHERE id=?", (job["id"],))

    def tick(self):
        with self.playback_lock:
            self._tick()

    def _tick(self):
        with self.db.transaction() as db:
            if not self.db.lease(db, "device:" + self.device_id, self.owner, time.time()):
                return
        self.reconcile_input_handoff()
        self.refresh_playback_observation()
        if not self.stage_playback():
            return
        self.cancel_obsolete()
        self.deliver_pending()
        self.cancel_obsolete()
