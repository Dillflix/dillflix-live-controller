"""Durable event-to-Prime orchestration; no ADB, vision, or app execution engine.

Catalogue checks precede playback intent changes. Launches use fresh resolution;
monitoring stays scoped to the saved service session and playback attempt.
"""

import asyncio
import json
import math
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from ..database import encode, is_database_busy
from ..entitlement_store import record_entitled
from ..executor.models import ExecutorError
from ..executor.store import utc
from ..executor.worker import PlaybackWorker
from ..model_capture import ModelCaptureStore
from ..model_diagnostics import capture_model_calls_async
from ..planner import parse_time
from .catalogue import SELECTION_HANDOFF_SECONDS, CatalogueChecks, renew_idle_evidence
from .client import COMPATIBILITY_MESSAGES, PrimePlayerClient, correlated
from .matching import EventMatcher, selection_state, unavailable_live_trial
from .match_context import IDENTITY_CONTRACT
from .network import NetworkAcquisition
from .search import choose_search
from .linear import airing_valid_until, catalogue_capability, choose_airing, is_idle, is_linear, read_catalogue, timestamp


class PrimePlaybackWorkflow(NetworkAcquisition, CatalogueChecks, PlaybackWorker):
    def __init__(self, database, settings, *, player=None, matcher=None):
        super().__init__(database, settings)
        self.model_captures = ModelCaptureStore(database.path)
        self.player = player or PrimePlayerClient(
            self.config.prime_socket, expected_serial=settings.screen_adb_serial, device_id=self.device_id
        )
        self.matcher = matcher or EventMatcher(self.config)

    async def close_resources(self):
        # Closing the client never restarts, detaches, or terminates Prime Player.
        recovery_task = getattr(self, "player_recovery_task", None)
        if recovery_task and not recovery_task.done():
            recovery_task.cancel()
            await asyncio.gather(recovery_task, return_exceptions=True)
        task = getattr(self, "catalogue_task", None)
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await self.matcher.close()
        await self.player.close()

    def recover(self):
        with self.db.transaction() as db:
            db.execute("DELETE FROM metadata WHERE key=?", ("prime_catalogue_probe:" + self.device_id,))
            device = self.db.device(db, self.device_id)
            contract_key = "prime_catalogue_contract:" + self.device_id
            legacy_contract = self.db.meta(db, "prime_catalogue_contract") if self.device_id == "living-room" else None
            if self.db.meta(db, contract_key, legacy_contract) != 15:
                device["prime_access"] = {}
                self.db.save_device(db, device)
                self.db.set_meta(db, contract_key, 15)
            if self.device_id == "living-room":
                self.db.set_meta(db, "prime_catalogue_contract", 15)
            scope = device.get("prime_network_scope")
            if scope and (not self.network_policy.enabled or scope.get("policy_revision") != self.network_policy.revision):
                device["prime_access"] = {}
                device.pop("prime_network_scope", None)
                self.db.save_device(db, device)
            for row in db.execute(
                "SELECT * FROM executor_jobs WHERE device_id=? AND request IS NOT NULL AND cancel_requested=0",
                (self.device_id,),
            ).fetchall():
                report = json.loads(row["report"])
                workflow = report.get("prime_player") or {}
                if report["operation"]["state"] in {"accepted", "navigating"}:
                    report["operation"]["deadline_at"] = self.store.navigation_deadline(row).isoformat()
                if report["observation"]:
                    report["observation"]["verified"] = False
                report["observation_status"]["state"] = "unavailable"
                if report["operation"]["state"] in {
                    "waiting_for_feed",
                    "access_unknown",
                    "feeds_unavailable",
                    "feeds_locked",
                    "no_matching_feed",
                }:
                    continue
                if row["touched_device"] and not workflow.get("attempt_id") and not workflow.get("network_acquisition"):
                    # An interrupted search has no playback attempt to reconcile.
                    # Quiesce it before any new search; do not repeat on startup.
                    report["operation"].update(
                        state="failed",
                        phase="restart_interrupted",
                        finished_at=utc(),
                        error=ExecutorError(
                            "restart_interrupted", "Search interrupted by controller restart"
                        ).detail(),
                    )
                    self.store.write(
                        db, row["token"], report, state="failed", cancel_requested=1, next_check=0
                    )
                else:
                    self.store.write(db, row["token"], report, next_check=0)
            db.execute(
                "UPDATE executor_actions SET state='uncertain',error='process_restart' WHERE state='dispatching' "
                "AND token IN (SELECT token FROM executor_jobs WHERE device_id=?)", (self.device_id,),
            )

    def save_workflow(self, token, **fields):
        with self.db.transaction() as db:
            row = self.store.allowed(db, token)
            report = json.loads(row["report"])
            report.setdefault("prime_player", {}).update(fields)
            self.store.write(db, token, report)

    def save_model_call(self, token, evidence):
        # Diagnostic writes must survive cancellation without granting navigation
        # authority or changing the job's state/cancellation fields.
        with self.db.transaction() as db:
            row = self.store.get_row(db, token)
            if row["request"] is None:
                return
            report = json.loads(row["report"])
            prime = report.setdefault("prime_player", {})
            calls = [c for c in prime.get("model_calls", []) if c["call_id"] != evidence["call_id"]]
            prime["model_calls"] = [*calls, evidence][-3:]
            self.store.write(db, token, report)

    async def mutation(self, token, action, function):
        async with self.input_lock:
            action_id = (await self.database_call(self.store.journal, token, action))
            task = asyncio.create_task(function())
            try:
                result = await asyncio.shield(task)
            except asyncio.CancelledError:
                # Stop remote work out of band: search holds input_lock locally,
                # but the service cancellation lane can interrupt its runtime.
                cleanup = asyncio.create_task(self.interrupt(token))
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                # A failed barrier remains a durable cancellation obligation.
                await asyncio.gather(cleanup, return_exceptions=True)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await self.database_call(self.store.journal_done, action_id, "interrupted_delivery")
                raise
            except Exception:
                await self.database_call(self.store.journal_done, action_id, "delivery_unconfirmed")
                raise
            else:
                await self.database_call(self.store.journal_done, action_id)
                def check_navigation():
                    with self.db.snapshot() as db:
                        self.store.allowed(db, token, navigation=True)
                await self.database_call(check_navigation)
                return result

    def record_player_health(self, health):
        inspection = health.get("playback_inspection") or {}
        degraded = inspection.get("state") == "degraded"
        with self.db.transaction() as db:
            device = self.db.device(db, self.device_id)
            previous = device.get("player_recovery")
            if not degraded and not previous:
                return False
            if degraded:
                reason = (
                    "Player inspection cooling down; checking recovery every 60 seconds. Watch plan retained."
                    if inspection.get("recovery") == "retry_after_cooldown" else
                    "Player inspection unavailable; checking recovery every 60 seconds. Watch plan retained."
                )
                device["player_recovery"] = {
                    "session_id": health["session_id"], "inspection": inspection,
                    "reason": reason, "checked_at": utc(),
                    "next_probe_at": time.time() + 60,
                }
                device["reason"] = reason
                if device.get("observed"):
                    device["observed"]["verified"] = False
                if not previous:
                    self.db.log(db, utc(), "Player recovery pending", reason, "recovery", device["id"])
            elif previous:
                device["player_recovery"] = None
                self.db.log(db, utc(), "Player inspection available",
                            "Reevaluating current intent and live status before any new launch",
                            "recovery", device["id"])
            self.db.save_device(db, device)
        return degraded

    def player_recovery_ready(self, db, device):
        self.store.require_device(device["id"])
        recovery = device.get("player_recovery")
        adaptation = device.get("prime_runtime_adaptation") or {}
        if adaptation.get('state') == 'contract_incompatible' and adaptation.get('next_probe_at') is None:
            # Older controllers persisted terminal incompatibility without a
            # health probe. Upgrade must not turn that record into a permanent hold.
            adaptation['next_probe_at'] = 0
        task = getattr(self, "player_recovery_task", None)
        due = [
            value for value in (recovery, adaptation)
            if value and value.get("next_probe_at") is not None and value["next_probe_at"] <= time.time()
        ]
        if due and (not task or task.done()):
            for value in due:
                value["next_probe_at"] = time.time() + 60
            self.db.save_device(db, device)
            if self.loop and self.loop.is_running() and not self.stopping:
                def schedule():
                    task = getattr(self, "player_recovery_task", None)
                    if not task or task.done():
                        self.player_recovery_task = asyncio.create_task(self.probe_player_recovery())
                self.loop.call_soon_threadsafe(schedule)
        if not recovery:
            if adaptation.get('state') == 'contract_incompatible':
                device['reason'] = COMPATIBILITY_MESSAGES['prime_runtime_unsupported']
                self.db.save_device(db, device)
                return False
            return True
        device["reason"] = recovery["reason"]
        self.db.save_device(db, device)
        return False

    async def probe_player_recovery(self):
        try:
            async with asyncio.timeout(15):
                async with self.input_lock:
                    await self.check_session()
        except (ExecutorError, TimeoutError):
            pass  # Retain recovery and its next probe; never turn this into event failure.

    async def check_session(self, expected=None, *, capabilities=(), control=False):
        health = await (self.player.control_health() if control else self.player.health())
        if health.get("serial") != self.settings.screen_adb_serial:
            raise ExecutorError("prime_device_mismatch", "Prime Player serial differs from the configured device",
                                retryable=False)
        # Even an obsolete attempt must publish the replacement runtime's current
        # network scope. Rejecting it first left recovery and catalogue staging
        # using the retired context until their next search.
        await self.database_call(lambda: self.record_runtime_adaptation(health))
        if expected and health["session_id"] != expected:
            raise ExecutorError(
                "prime_session_changed",
                "Prime Player restarted; the old attempt must not be replayed",
                retryable=False,
            )
        self.player.require(health, *capabilities)
        if not control and await self.database_call(lambda: self.record_player_health(health)):
            raise ExecutorError("prime_device_recovery", "Player inspection unavailable; waiting for device recovery")
        return health

    @correlated
    async def navigate(self, row):
        token, request = row["token"], json.loads(row["request"])
        try:
            # Keep the submitted request/hash immutable for idempotent replay.
            # Persisted acceptance time also fences jobs accepted before upgrade.
            deadline = self.store.navigation_deadline(row)
            request = {**request, "deadline_at": deadline.isoformat()}
            budget = (deadline - datetime.now(UTC)).total_seconds()
            if budget <= 0:
                raise ExecutorError("navigation_expired", "Playback workflow deadline passed")
            async with asyncio.timeout(budget):
                while True:
                    workflow = (await self.database_call(self.store.report, token)).get("prime_player") or {}
                    if not workflow.get("attempt_id"):
                        if not await self.select_and_launch(token, request):
                            return
                    # Reconcile the original attempt after uncertain delivery or restart.
                    # Only a definitively failed, settled trial permits another location.
                    if not await self.verify_launch(token):
                        return
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            await self.database_call(self.store.fail, token, ExecutorError("navigation_timeout", "Prime playback workflow timed out"))
        except ExecutorError as exc:
            if exc.code in {"prime_device_recovery", "prime_runtime_recovering"}:
                def persist_recovery(exc=exc):
                    with self.db.transaction() as db:
                        current = self.store.get_row(db, token)
                        report = json.loads(current["report"])
                        report.setdefault("prime_player", {})["device_recovery"] = True
                        report["observation_status"] = {"state": "unavailable", "checked_at": utc(), "error": exc.detail()}
                        adaptation = self.db.device(db, self.device_id).get("prime_runtime_adaptation") or {}
                        delay = adaptation.get("retry_after_seconds", 15) if exc.code == "prime_runtime_recovering" else 60
                        self.store.write(db, token, report, next_check=time.time() + delay)
                await self.database_call(persist_recovery)
            else:
                if exc.code == 'prime_runtime_unsupported':
                    # Persist the device-level classification before termination;
                    # a crash between these writes must not penalize the event.
                    await self.database_call(self.save_workflow, token, device_recovery=True)
                await self.database_call(self.store.fail, token, exc)
        except Exception as exc:
            if is_database_busy(exc):
                raise
            await self.database_call(self.store.fail, token, ExecutorError("prime_workflow_failed", "Prime playback workflow failed"))

    async def select_and_launch(self, token, request):
        acquired = await self.acquire_network_catalogue(token, request)
        if acquired is False:
            return False
        health = await self.check_session(
            capabilities=(catalogue_capability(request), "play", "playback_status", "cancel", "stop")
        )
        if health.get("api_version", 0) < 11:
            raise ExecutorError(
                "prime_api_incompatible",
                "Prime Player API 11 or newer is required for catalogue search and launch refusal evidence",
                retryable=False,
            )
        ownership = self.player.ownership(health, automatic=True)
        session = health["session_id"]
        def read_timezone():
            with self.db.snapshot() as db:
                self.store.allowed(db, token, navigation=True)
                timezone = self.db.device(db, request["device_id"])["preferences"]["timezone"]
            return timezone
        timezone = await self.database_call(read_timezone)
        await self.database_call(self.save_workflow, token, session_id=session, source="prime_player", selection=None, ownership=ownership,
            network_context_id=health.get("network", {}).get("context_id"))
        await self.database_call(self.store.phase, token, "searching")
        prepared = acquired or (await self.database_call(self.prepared_catalogue, request, session, generation=health.get("compatibility", {}).get("generation"),
            network_context_id=health.get("network", {}).get("context_id"),))
        if prepared:
            results, selected, audit = prepared["results"], prepared["selected"], prepared["audit"]
            selected_at = time.monotonic() - (time.time() - prepared.get("selected_at", prepared["received_at"]))
            await self.database_call(self.save_workflow, token, catalogue_probe_id=prepared["id"], catalogue=results, query=prepared["query"])
        else:
            async def search(query):
                current = await self.check_session(session, capabilities=(catalogue_capability(request),))
                receipt = self.player.ownership(current, automatic=True)
                await self.database_call(self.save_workflow, token, query=query)
                await self.database_call(self.store.phase, token, "searching")
                results = await self.mutation(
                    token, "PRIME_SEARCH",
                    lambda: read_catalogue(self.player, request, query, self.config.prime_search_timeout, receipt),
                )
                if results.get("session_id") != session:
                    raise ExecutorError("prime_stale_result", "Search result belongs to another session")
                self.require_catalogue_generation(current, results)
                await self.database_call(self.store.phase, token, "matching")
                await self.database_call(self.save_workflow, token, catalogue=results)
                return results

            async def fetch_broadcasts(results, content_id):
                current = await self.check_session(session, capabilities=("broadcasts",))
                self.require_catalogue_generation(current, results)
                receipt = self.player.ownership(current, automatic=True)
                await self.database_call(self.store.phase, token, "broadcasts")
                result = await self.mutation(
                    token, "PRIME_BROADCASTS", lambda: self.player.broadcasts(content_id, receipt)
                )
                await self.database_call(self.store.phase, token, "matching")
                return result

            async with capture_model_calls_async(
                lambda evidence: self.save_model_call(token, evidence),
                recorder=self.model_captures.record,
                context={"source": "playback", "device_id": request["device_id"],
                         "content_id": request["content_id"], "request_id": request["request_id"],
                         "intent_version": request["intent_version"], "token": token},
            ):
                results, selected, audit = await choose_search(
                    request, timezone, self.matcher, search, fetch_broadcasts,
                    lambda audit: self.database_call(self.save_workflow, token, selection=audit),
                )
            selected_at = time.monotonic()
        await self.database_call(self.save_workflow, token,
            selection=audit,
            catalogue=results,
            query=results.get("query"),
            search_id=results.get("search_id"),
            search_generation=results.get("generation"),
            search_observed_at=results.get("observed_at"),)
        if not selected:
            await self.database_call(self.complete_search, token, selection_state(selected, audit), error=audit.get("error"))
            return False
        if selected.get("identity_contract") != IDENTITY_CONTRACT:
            # Prepared pre-upgrade decisions must be reacquired under the new contract.
            raise ExecutorError("prime_event_identity_unproven", "Catalogue identity requires revalidation")
        if selected["readiness"] != "ready":
            await self.database_call(self.complete_search, token, selected["readiness"], selected)
            return False
        if time.monotonic() - selected_at > SELECTION_HANDOFF_SECONDS:
            raise ExecutorError("prime_stale_result", "Catalogue selection is stale; refresh before launch")
        if is_idle(request) and (not timestamp(results.get("observed_at")) or not
                0 <= (datetime.now(UTC) - timestamp(results["observed_at"])).total_seconds() < 60):
            raise ExecutorError("prime_stale_result", "Idle sports catalogue evidence expired before launch")
        if is_linear(request) and not airing_valid_until(selected, datetime.now(UTC)):
            raise ExecutorError("prime_linear_airing_unverified", "TV airing guide evidence expired before launch")
        health = await self.check_session(session, capabilities=("play",))
        self.require_catalogue_generation(health, results)
        ownership = self.player.ownership(health, automatic=True)
        if is_idle(request):
            await self.database_call(self.save_catalogue_refresh, token, request, selected, results, audit)
        attempt = uuid4().hex
        await self.database_call(self.save_workflow, token, attempt_id=attempt, selected=selected, launch_outcome=None, ownership=ownership)
        await self.database_call(self.store.phase, token, "launching")
        async def play_selected():
            if is_idle(request) and not 0 <= (datetime.now(UTC) - timestamp(results["observed_at"])).total_seconds() < 60:
                raise ExecutorError("prime_stale_result", "Idle sports catalogue evidence expired before Play")
            if is_linear(request) and not airing_valid_until(selected, datetime.now(UTC)):
                raise ExecutorError("prime_linear_airing_unverified", "TV airing evidence expired before Play")
            return await self.player.play(selected["content_id"], attempt, ownership)
        try:
            outcome = await self.mutation(
                token, "PRIME_PLAY", play_selected
            )
            self.validate_outcome(outcome, (await self.database_call(self.store.report, token))["prime_player"])
            await self.database_call(self.save_workflow, token, launch_outcome=outcome)
        except ExecutorError as exc:
            # Delivery uncertainty is resolved by read-only inspection, not a
            # fresh request that could replace playback a second time.
            if exc.code not in {"prime_transport_unknown", "prime_operation_unknown"}:
                raise
            await self.database_call(self.save_workflow, token, launch_error=exc.detail())
        return True

    def complete_search(self, token, state, selected=None, *, error=None):
        from ..event_attempts import CONCLUSIVE_FAILURES
        with self.db.transaction() as db:
            row = self.store.allowed(db, token, navigation=True)
            report = json.loads(row["report"])
            report["prime_player"].update(selected=selected, readiness=state)
            acquisition = report["prime_player"].get("network_acquisition") or {}
            report["prime_player"]["nontechnical_failure"] = bool(
                state in CONCLUSIVE_FAILURES and not error
                and not acquisition.get("unavailable_targets")
            )
            report["operation"].update(
                state=state, phase=state, finished_at=utc(), updated_at=utc(), error=error
            )
            self.store.write(db, token, report, state=state)

    @staticmethod
    def validate_outcome(outcome, workflow):
        if workflow.get("network_context_id") and outcome.get("network_context_id") != workflow["network_context_id"]:
            raise ExecutorError("prime_network_context_changed", "Playback result belongs to another network context")
        if (
            outcome.get("session_id") != workflow["session_id"]
            or outcome.get("attempt_id") != workflow["attempt_id"]
            or outcome.get("requested_id") != workflow["selected"]["content_id"]
        ):
            raise ExecutorError(
                "prime_attempt_mismatch", "Prime attempt identity does not match the selection"
            )
        if outcome.get("evidence", {}).get("launch", {}).get("disposition") == "not_invoked":
            return
        if (
            (workflow["selected"].get("parent_content_id") or workflow["selected"].get("linear_airing"))
            and outcome.get("resolved_id")
            and outcome["resolved_id"] != workflow["selected"]["content_id"]
        ):
            raise ExecutorError(
                "prime_broadcast_mismatch", "Prime resolved a different broadcast than selected"
            )
        resolution = outcome.get("evidence", {}).get("resolution", {})
        if resolution and resolution.get("playbackClass") != "live_watch_now":
            raise ExecutorError(
                "prime_non_live_resolution", "Prime did not resolve the live Watch Now action"
            )

    async def verify_launch(self, token):
        await self.database_call(self.store.phase, token, "verifying")
        while True:
            def check_navigation():
                with self.db.snapshot() as db:
                    return json.loads(self.store.allowed(db, token, navigation=True)["request"])
            request = await self.database_call(check_navigation)
            workflow = (await self.database_call(self.store.report, token))["prime_player"]
            await self.revalidate_identity(token, request, workflow)
            try:
                if workflow.get("network_context_id"):
                    current = await self.check_session(workflow["session_id"], capabilities=("playback_status",))
                    if current.get("network", {}).get("context_id") != workflow["network_context_id"]:
                        raise ExecutorError("prime_network_context_changed", "Playback network changed before verification")
            except ExecutorError as exc:
                return (await self.database_call(self.defer_launch_observation, token, exc))
            cleanup = workflow.get("unavailable_trial_cleanup")
            if cleanup:
                return await self.finish_unavailable_trial(token, workflow, cleanup["outcome"])
            outcome = workflow.get("launch_outcome") or {}
            try:
                if outcome.get("state") != "playing":
                    await self.check_session(workflow["session_id"])
                    outcome = await self.player.attempt(workflow["attempt_id"])
            except ExecutorError as exc:
                return (await self.database_call(self.defer_launch_observation, token, exc))
            self.validate_outcome(outcome, workflow)
            await self.database_call(self.save_workflow, token, launch_outcome=outcome)
            if outcome["state"] == "failed" and unavailable_live_trial(workflow.get("selected") or {}):
                return await self.finish_unavailable_trial(token, workflow, outcome)
            if (
                outcome["state"] == "failed"
                and outcome.get("evidence", {}).get("launch", {}).get("disposition") == "not_invoked"
            ):
                reason = outcome.get("reason")
                message = "Prime refused live playback"
                if isinstance(reason, str) and reason.strip():
                    message += ": " + reason.strip()[:800]
                await self.database_call(self.complete_search, token,
                    "access_unknown",
                    workflow.get("selected"),
                    error=ExecutorError("prime_launch_refused", message).detail(),)
                return
            if outcome["state"] in {"failed", "unknown", "cancelled", "stopped"}:
                reason = outcome.get("reason")
                message = "Prime could not verify the requested playback"
                if isinstance(reason, str) and reason.strip():
                    message += ": " + reason.strip()[:800]
                raise ExecutorError("prime_device_recovery_expired" if workflow.get("device_recovery") else "prime_launch_unverified", message)
            if outcome["state"] == "playing":
                resolution = outcome.get("evidence", {}).get("resolution", {})
                if resolution.get("playbackClass") != "live_watch_now" or not outcome.get("resolved_id"):
                    raise ExecutorError(
                        "prime_non_live_resolution", "Verified launch lacks live resolution evidence"
                    )
                await self.refresh_linear_airing(token, request, workflow)
                await self.database_call(self.record_launch, token, outcome)
                return
            await asyncio.sleep(2)

    def defer_launch_observation(self, token, error):
        """A lost read cannot establish failure of a durable player operation."""
        if error.code not in {"prime_busy", "prime_transport_unknown", "prime_operation_unknown"}:
            raise error
        with self.db.transaction() as db:
            # Preserve cancellation, ownership and the original deadline fences.
            row = self.store.allowed(db, token, navigation=True)
            report = json.loads(row["report"])
            report["observation_status"] = {
                "state": "unavailable", "checked_at": utc(), "error": error.detail(),
            }
            self.store.write(db, token, report, next_check=time.time() + 5)
        return False

    async def finish_unavailable_trial(self, token, workflow, outcome):
        """Settle a definitive failure before advancing the persisted network plan."""
        cleanup = workflow.get("unavailable_trial_cleanup") or {"outcome": outcome}
        await self.database_call(self.save_workflow, token, unavailable_trial_cleanup=cleanup)
        if (outcome.get("evidence", {}).get("launch", {}).get("disposition") != "not_invoked"
                and not cleanup.get("stopped")):
            health = await self.check_session(workflow["session_id"], capabilities=("stop",))
            stopped = await self.mutation(token, "PRIME_STOP_FAILED_TRIAL", lambda: self.player.stop_attempt(
                workflow["session_id"], workflow["attempt_id"], self.player.ownership(health, automatic=True)))
            if (stopped.get("stopped") is not True or stopped.get("session_id") != workflow["session_id"]
                    or stopped.get("attempt_id") != workflow["attempt_id"]):
                raise ExecutorError("prime_trial_cleanup_unconfirmed", "Failed playback trial has not settled")
            cleanup["stopped"] = stopped
            await self.database_call(self.save_workflow, token, unavailable_trial_cleanup=cleanup)
        acquisition = workflow.get("network_acquisition")
        history = list(workflow.get("unavailable_trials") or [])
        if not any(item["attempt_id"] == outcome["attempt_id"] for item in history):
            history.append({"attempt_id": outcome["attempt_id"], "network_context_id": workflow.get("network_context_id"),
                            "selected": workflow["selected"], "outcome": outcome})
        if not acquisition:
            await self.database_call(self.save_workflow, token, unavailable_trials=history, unavailable_trial_cleanup=None)
            await self.database_call(self.complete_search, token, "feeds_unavailable", workflow["selected"])
            return False
        await self.database_call(self._network_allowed, token, acquisition)
        health = await self.check_session(workflow["session_id"])
        network = health.get("network", {})
        if network.get("context_id") != workflow.get("network_context_id"):
            raise ExecutorError("prime_network_context_changed", "Network changed while settling playback trial")
        target = network["context"]["target_id"]
        if target not in acquisition["tried"]:
            acquisition["tried"].append(target)
        acquisition.update(last_state="feeds_unavailable", last_error=None)
        # One durable update prevents a restart from replaying this failed trial.
        await self.database_call(self.save_workflow, token, unavailable_trials=history, network_acquisition=acquisition,
                           attempt_id=None, launch_outcome=None, launch_error=None, unavailable_trial_cleanup=None)
        return True

    def record_playback_entitlement(self, db, row, workflow):
        record_entitled(db, row["device_id"], json.loads(row["request"]), workflow["selected"],
                        source="verified_playback", provenance={
                            "session_id": workflow["session_id"],
                            "attempt_id": workflow["attempt_id"],
                            "network_context_id": workflow.get("network_context_id"),
                        })

    def monitor_delay(self, request, workflow, now):
        delay = self.config.monitor_interval
        if is_linear(request):
            until = airing_valid_until(workflow['selected'], now)
            # Leave time for the read itself. A fixed 30-second sleep can
            # outlive guide evidence that was already old on receipt.
            if until:
                delay = min(delay, max(1, (until - now).total_seconds() / 2))
        return delay

    def record_launch(self, token, outcome):
        """Accept Prime Player's startup proof; current status belongs to monitoring."""
        now = datetime.now(UTC)
        with self.db.transaction() as db:
            row = self.store.allowed(db, token, navigation=True)
            report = json.loads(row["report"])
            workflow = report["prime_player"]
            self.validate_outcome(outcome, workflow)
            if is_linear(json.loads(row["request"])) and not airing_valid_until(workflow["selected"], now):
                raise ExecutorError("prime_linear_airing_unverified", "TV airing guide evidence expired during startup")
            if (outcome.get("state") == "playing" and
                    outcome.get("evidence", {}).get("resolution", {}).get("playbackClass") == "live_watch_now"):
                self.record_playback_entitlement(db, row, workflow)
            report["observation"] = {
                "device_id": row["device_id"],
                "request_id": row["request_id"],
                "intent_version": row["intent"],
                "content_id": row["content_id"],
                "viewing_option_id": workflow["selected"]["viewing_option_id"],
                "presentation": "live",
                "verified": True,
                "simulated": False,
                "health": "healthy",
                "observed_at": now.isoformat(),
                "valid_until": min(now + timedelta(seconds=self.settings.playback_evidence_ttl),
                                   airing_valid_until(workflow["selected"], now) or datetime.max.replace(tzinfo=UTC)).isoformat(),
                "evidence": {
                    "method": "device_observation",
                    "evidence_id": f"prime:{workflow['session_id']}:{workflow['attempt_id']}",
                    "summary": "Prime Player verified live startup; timestamp is result receipt time",
                    "confidence": None,
                    "captured_at": now.isoformat(),
                },
            }
            report["operation"].update(
                state="playing_verified",
                phase="verified",
                updated_at=utc(),
                finished_at=utc(),
                error=None,
            )
            report["observation_status"] = {"state": "fresh", "checked_at": utc(), "error": None}
            self.db.log(
                db,
                utc(),
                "Prime playback verified",
                "Prime Player accepted live startup",
                "verified",
                row["device_id"],
            )
            self.store.write(
                db,
                token,
                report,
                state="playing_verified",
                next_check=time.time() + self.monitor_delay(json.loads(row['request']), workflow, now),
            )

    def record_status(self, token, status, *, guide_error=None):
        now = datetime.now(UTC)
        with self.db.transaction() as db:
            row = self.store.allowed(db, token)
            report = json.loads(row["report"])
            if (
                report["content_status"].get("effective_state") == "ended"
                and (report["content_status"].get("observation") or {}).get("source") == "prime_player"
            ):
                return False
            previously_verified = bool((report.get("observation") or {}).get("verified"))
            workflow = report["prime_player"]
            launch = workflow.get("launch_outcome") or {}
            if (
                status.get("session_id") != workflow["session_id"]
                or status.get("attempt_id") != workflow["attempt_id"]
                or status.get("requested_id") != workflow["selected"]["content_id"]
                or status.get("resolved_id") != launch.get("resolved_id")
            ):
                raise ExecutorError(
                    "prime_status_mismatch", "Current status belongs to another session or attempt"
                )
            if workflow.get("network_context_id") and status.get("network_context_id") != workflow["network_context_id"]:
                raise ExecutorError("prime_network_context_changed", "Status belongs to another network context")
            workflow["playback_status"] = status
            observed, fresh = None, False
            try:
                age = status.get("observation_age_seconds")
                if type(age) in {float, int} and math.isfinite(age) and age >= 0:
                    observed = parse_time(status["observed_at"]) - timedelta(seconds=age)
                    fresh = 0 <= (now - observed).total_seconds() < self.settings.observation_ttl
            except (ValueError, TypeError, KeyError, OverflowError):
                pass
            # Programme identity and actual playback loss are different facts.
            # Only a fresh, attempt-bound negative sample permits automatic idle
            # retirement; a guide timeout or unknown native result does not.
            workflow['native_monitor'] = {
                'checked_at': now.isoformat(),
                'loss_confirmed': bool(fresh and not status.get('error')
                                       and status.get('state') in {'not_current', 'stopped', 'ended', 'paused', 'buffering'}),
            }
            workflow['guide_monitor'] = {'checked_at': now.isoformat(), 'error': guide_error}
            device = self.db.device(db, row["device_id"])
            owner = db.execute(
                "SELECT current_token FROM executor_devices WHERE device_id=?", (row["device_id"],)
            ).fetchone()
            ended = bool(
                fresh
                and not is_linear(json.loads(row["request"]))
                and status.get("state") == "ended"
                and status.get("is_playing") is False
                and status.get("matches_attempt") is True
                and not status.get("error")
                and status.get("current_content_id") == launch.get("resolved_id")
                and launch.get("state") == "playing"
                and launch.get("evidence", {}).get("resolution", {}).get("playbackClass") == "live_watch_now"
                and row["state"] == "playing_verified"
                and device["intent_version"] == row["intent"]
                and device["automation"] == "active"
                and owner
                and owner[0] == token
            )
            if ended:
                self.record_completion(db, row, report, observed, now)
                return False
            verified = bool(
                fresh
                and not guide_error
                and (not is_linear(json.loads(row["request"])) or airing_valid_until(workflow["selected"], now))
                and launch.get("state") == "playing"
                and launch.get("evidence", {}).get("resolution", {}).get("playbackClass") == "live_watch_now"
                and status.get("state") == "playing"
                and status.get("is_playing") is True
                and status.get("matches_attempt") is True
                and status.get("current_content_id") == launch.get("resolved_id")
            )
            if verified:
                if (not status.get("error") and device["intent_version"] == row["intent"]
                        and owner and owner[0] == token):
                    self.record_playback_entitlement(db, row, workflow)
                report["observation"] = {
                    "device_id": row["device_id"],
                    "request_id": row["request_id"],
                    "intent_version": row["intent"],
                    "content_id": row["content_id"],
                    "viewing_option_id": workflow["selected"]["viewing_option_id"],
                    "presentation": "live",
                    "verified": True,
                    "simulated": False,
                    "health": "healthy",
                    "observed_at": observed.isoformat(),
                    "valid_until": min(observed + timedelta(seconds=self.settings.playback_evidence_ttl),
                                       airing_valid_until(workflow["selected"], now) or datetime.max.replace(tzinfo=UTC)).isoformat(),
                    "evidence": {
                        "method": "device_observation",
                        "evidence_id": f"prime:{workflow['session_id']}:{workflow['attempt_id']}",
                        "summary": "Selected live event; Prime verified live resolution and current bound playback progression",
                        "confidence": None,
                        "captured_at": observed.isoformat(),
                    },
                }
                report["operation"].update(
                    state="playing_verified",
                    phase="verified",
                    updated_at=utc(),
                    finished_at=report["operation"]["finished_at"] or utc(),
                    error=None,
                )
            elif report["observation"]:
                report["observation"]["verified"] = False
            reason = (
                None
                if verified
                else (
                    str(status.get("error"))[:500]
                    if status.get("error")
                    else guide_error['message'] if guide_error
                    else "Prime playback evidence is stale"
                    if not fresh
                    else "Prime playback is not verified: " + str(status.get("state", "unknown"))
                )
            )
            report["observation_status"] = {
                "state": "fresh" if verified else "unavailable",
                "checked_at": utc(),
                "error": None if verified else ExecutorError("prime_playback_unverified", reason).detail(),
            }
            if previously_verified and not verified:
                self.db.log(
                    db, utc(), "Playback monitoring lost verification", reason, "recovery", row["device_id"]
                )
            elif verified and not previously_verified and report["operation"]["finished_at"]:
                self.db.log(
                    db,
                    utc(),
                    "Prime playback verified",
                    "Current attempt-bound playback is playing",
                    "verified",
                    row["device_id"],
                )
            # Pause/stop/error/unknown and unconfirmed Ended remain recovery conditions.
            self.store.write(
                db,
                token,
                report,
                state="playing_verified" if verified else row["state"],
                next_check=time.time() + self.monitor_delay(json.loads(row['request']), workflow, now),
            )
            return verified

    def record_completion(self, db, row, report, observed, now):
        """Publish one bound native Ended observation atomically to both read models."""
        stamp = now.isoformat()
        workflow = report["prime_player"]
        evidence = {
            "content_id": row["content_id"],
            "state": "ended",
            "source": "prime_player",
            "simulated": False,
            "timestamp_basis": "device_observed",
            "observed_at": observed.isoformat(),
            "received_at": stamp,
            "valid_until": (observed + timedelta(seconds=self.settings.status_ttl)).isoformat(),
            "evidence": {
                "method": "device_observation",
                "decision": "confirmed",
                "evidence_id": f"prime-ended:{workflow['session_id']}:{workflow['attempt_id']}",
                "summary": "Prime reported Ended for the currently bound live playback attempt",
                "confidence": None,
                "captured_at": observed.isoformat(),
            },
        }
        report["content_status"].update(
            lookup_state="ok",
            effective_state="ended",
            stale=False,
            observation=evidence,
            checked_at=stamp,
            error=None,
        )
        if report["observation"]:
            report["observation"]["verified"] = False
        report["observation_status"] = {"state": "fresh", "checked_at": stamp, "error": None}
        report["operation"].update(
            state="completed", phase="event_ended", updated_at=stamp, finished_at=stamp, error=None
        )
        self.store.write(db, row["token"], report, state="completed", next_check=0)
        # Replace the lookup request ID too: a feed lookup issued before this
        # observation must not overwrite it when its response arrives later.
        db.execute(
            "INSERT INTO content_status(content_id,request_id,observation,last_success,next_check) VALUES (?,?,?,?,0) "
            "ON CONFLICT(content_id) DO UPDATE SET request_id=excluded.request_id,observation=excluded.observation,"
            "last_success=excluded.last_success,error=NULL,failures=0,next_check=0",
            (row["content_id"], uuid4().hex, encode(evidence), stamp),
        )
        self.db.log(
            db,
            stamp,
            "Event completed by Prime",
            "The selected live feed reported Ended. Watch plan retained.",
            "completion",
            row["device_id"],
        )

    async def revalidate_identity(self, token, request, workflow):
        """Recheck old mappings once, using retained evidence without device commands."""
        selected = workflow.get("selected") or {}
        if is_linear(request) and not selected.get("linear_airing"):
            raise ExecutorError("prime_event_identity_unproven", "TV playback requires a bound station and airing")
        if selected.get("identity_contract") == IDENTITY_CONTRACT:
            return
        parent_id = selected.get("parent_content_id") or selected.get("content_id")
        catalogue = workflow.get("catalogue") or {}
        items = [i for c in catalogue.get("containers", []) for i in c.get("items", [])
                 if i.get("content_id") == parent_id]
        def timezone():
            with self.db.snapshot() as db:
                self.store.allowed(db, token)
                return self.db.device(db, request["device_id"])["preferences"]["timezone"]
        zone = await self.database_call(timezone)
        async with capture_model_calls_async(
            lambda evidence: self.save_model_call(token, evidence), recorder=self.model_captures.record,
            context={"source": "identity_revalidation", "device_id": request["device_id"], "token": token},
        ):
            choice, audit = await self.matcher.choose(request, {**catalogue, "containers": [{"items": items}]}, zone)
        await self.database_call(self.save_workflow, token, identity_revalidation=audit)
        if not choice or choice["content_id"] != parent_id or choice["viewing_option_id"] != selected.get("viewing_option_id"):
            raise ExecutorError("prime_event_identity_unproven", "Retained feed does not establish the requested event")
        selected = {**selected, "identity_contract": IDENTITY_CONTRACT}
        # save_workflow checks the current token; a delayed result cannot adopt a newer intent.
        await self.database_call(self.save_workflow, token, selected=selected)
        workflow["selected"] = selected

    def save_catalogue_refresh(self, token, request, selected, results, audit):
        with self.db.transaction() as db:
            row = self.store.allowed(db, token)
            if row["state"] != "playing_verified":
                self.store.allowed(db, token, navigation=True)
            device = self.db.device(db, row["device_id"])
            if device["intent_version"] != row["intent"]:
                raise ExecutorError("superseded", "Idle sports intent changed")
            if is_idle(request) and renew_idle_evidence(db, self.db, device, request, results, selected) is None:
                raise ExecutorError("prime_stale_result", "Idle sports evidence no longer matches the nomination")
            report = json.loads(row["report"])
            report.setdefault("prime_player", {}).update(selected=selected, catalogue=results, selection=audit)
            self.store.write(db, token, report)

    async def refresh_linear_airing(self, token, request, workflow):
        # Native EVENT playback is bound to its launch identity. Catalogue
        # admission is checked before Play; only a station needs ongoing guide
        # proof because its programme can change without changing playback ID.
        if not is_linear(request):
            return
        selected = workflow["selected"]
        now = datetime.now(UTC)
        until = airing_valid_until(selected, now)
        if until and (until - now).total_seconds() > self.config.monitor_interval:
            return
        async with self.input_lock:
            health = await self.check_session(workflow["session_id"], capabilities=("linear_catalog",))
            self.require_catalogue_generation(health, workflow["catalogue"])
            ownership = self.player.ownership(health, automatic=True)
            results = await read_catalogue(self.player, request, request["content_snapshot"]["title"],
                                           self.config.prime_search_timeout,
                                           ownership)
            after = await self.check_session(workflow["session_id"], capabilities=("linear_catalog",))
            self.require_catalogue_generation(after, results)
            if (results.get("session_id") != workflow["session_id"]
                    or self.player.ownership(after, automatic=True) != ownership):
                raise ExecutorError("prime_stale_result", "Live TV guide session or ownership changed")
        choice, audit = choose_airing(request, results)
        if (not choice or choice["readiness"] != "ready" or choice["content_id"] != selected["content_id"]
                or choice["viewing_option_id"] != selected["viewing_option_id"]
                or choice["linear_airing"]["airing_id"] != selected["linear_airing"]["airing_id"]):
            raise ExecutorError("prime_linear_airing_unverified", "Current guide no longer confirms the selected TV airing")
        await self.database_call(self.save_catalogue_refresh, token, request, choice, results, audit)
        workflow.update(selected=choice, catalogue=results, selection=audit)

    @correlated
    async def monitor(self, row):
        token = row["token"]
        try:
            workflow = await self.database_call(lambda: self.store.report(token)["prime_player"])
            request = json.loads(row["request"])
            await self.revalidate_identity(token, request, workflow)
            guide_error = None
            try:
                await self.refresh_linear_airing(token, request, workflow)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if is_database_busy(exc):
                    raise
                guide_error = (exc.detail() if isinstance(exc, ExecutorError) else
                               ExecutorError('prime_linear_airing_unverified', 'Guide unavailable').detail())
            await self.check_session(workflow["session_id"], capabilities=("playback_status",))
            async with self.input_lock:
                # A station guide read can exceed observation_ttl. Take the
                # playback sample last. Native events need no guide read.
                status = await self.player.status(workflow["attempt_id"], self.config.prime_status_timeout)
            await self.database_call(lambda: self.record_status(token, status, guide_error=guide_error))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if is_database_busy(exc):
                raise
            error = (
                exc
                if isinstance(exc, ExecutorError)
                else ExecutorError("prime_status_unknown", "Status unavailable")
            )
            def persist_error():
                with self.db.transaction() as db:
                    row = self.store.get_row(db, token)
                    report = json.loads(row["report"])
                    if error.code == "prime_busy":
                        # Contention did not observe playback. Retain the last
                        # evidence without extending its timestamp or lifetime;
                        # store projection still expires it at valid_until.
                        observation = report.get("observation")
                        if observation and parse_time(observation["valid_until"]) <= datetime.now(UTC):
                            observation["verified"] = False
                        report["observation_status"] = {
                            "state": "unavailable", "checked_at": utc(), "error": error.detail(),
                        }
                        self.store.write(db, token, report, next_check=time.time() + 5)
                        return
                    if report["observation"] and report["observation"].get("verified"):
                        self.db.log(
                            db,
                            utc(),
                            "Playback monitoring unavailable",
                            error.message,
                            "recovery",
                            row["device_id"],
                        )
                    if report["observation"]:
                        report["observation"]["verified"] = False
                    report["observation_status"] = {
                        "state": "unavailable",
                        "checked_at": utc(),
                        "error": error.detail(),
                    }
                    self.store.write(db, token, report, next_check=time.time() + self.config.monitor_interval)
            await self.database_call(persist_error)

    def save_cancellation(self, token, **fields):
        with self.db.transaction() as db:
            row = self.store.get_row(db, token)
            report = json.loads(row["report"])
            report.setdefault("prime_player", {}).update(fields)
            self.store.write(db, token, report)

    def prepare_recovery(self, db, request_id, after, *, require_loss=False):
        """Require a completed read-only check before replacing the old attempt.

        Called in the coordinator's staging transaction. Queue the check on the
        existing worker; never cancel an in-flight monitor or perform RPC here.
        """
        row = db.execute("SELECT * FROM executor_jobs WHERE request_id=?", (request_id,)).fetchone()
        if row:
            self.store.require_device(row["device_id"])
        if not row or row["cancel_requested"] or row["state"] != "playing_verified":
            return True
        report = json.loads(row["report"])
        checked = parse_time(report["observation_status"].get("checked_at"))
        in_flight = self.active_token == row["token"] and self.active and not self.active.done()
        recent = (
            checked and 0 <= (datetime.now(UTC) - checked).total_seconds() < self.settings.observation_ttl
        )
        if recent and checked >= after and not in_flight:
            # A resumed result may arrive between the coordinator's observation
            # read and this staging transaction. Let the next tick adopt it.
            if require_loss:
                # A replaced service session cannot resume this bound attempt.
                # Cancellation already refuses to Stop a different session.
                if (report['observation_status'].get('error') or {}).get('code') == 'prime_session_changed':
                    return True
                native = (report.get('prime_player') or {}).get('native_monitor') or {}
                native_checked = parse_time(native.get('checked_at'))
                return bool(native.get('loss_confirmed') and native_checked
                            and (report['observation_status'].get('error') or {}).get('code')
                            == 'prime_playback_unverified'
                            and native_checked >= checked - timedelta(seconds=1))
            return not bool((report.get("observation") or {}).get("verified"))
        if not in_flight:
            db.execute("UPDATE executor_jobs SET next_check=0 WHERE token=?", (row["token"],))
            self.notify()
        return False

    @correlated
    async def interrupt(self, token, *, force=False):
        """Fence remote work without waiting on the local mutation lock."""
        report = (await self.database_call(self.store.report, token))
        workflow = report.get("prime_player") or {}
        if await self.interrupt_network(token, workflow):
            health = await self.check_session(control=True)
            return self.player.ownership(health)
        health = await self.check_session(control=True, capabilities=("cancel",))
        receipt = self.player.control_ownership(health)
        if workflow.get("session_id") != health["session_id"]:
            # An old service token cannot address the new service lifetime.
            return self.player.ownership(health)
        previous = workflow.get("ownership") or {}
        if receipt.get("acknowledged") is True and (
            receipt["mode"] == "manual"
            or (not force and any(receipt.get(k) != previous.get(k) for k in ("epoch", "handoff_id")))
        ):
            # A newer acknowledged transition has already fenced this work.
            return receipt
        result = await self.player.cancel_work(workflow["session_id"], workflow.get("attempt_id"), receipt)
        acknowledged = self.player.ownership({"session_id": health["session_id"], "ownership": result})
        await self.database_call(self.save_cancellation, token, cancellation_receipt=acknowledged)
        return acknowledged

    @correlated
    async def cancel_one(self, token):
        async with self.input_lock:
            def read_cancellation():
                with self.db.snapshot() as db:
                    row = self.store.get_row(db, token)
                    report = json.loads(row["report"])
                    owner = db.execute(
                        "SELECT current_token FROM executor_devices WHERE device_id=?", (row["device_id"],)
                    ).fetchone()
                    owns = bool(owner and owner[0] == token and row["touched_device"])
                return row, report, owns
            row, report, owns = await self.database_call(read_cancellation)
            if row["cancel_requested"] == 2:
                return
            active = "not_current" if row["touched_device"] else "already_inactive"
            if owns:
                workflow = report.get("prime_player") or {}
                receipt = await self.interrupt(token)
                attempt = workflow.get("attempt_id")
                if workflow.get("session_id") != receipt["session_id"] or receipt["mode"] != "automatic":
                    active = "not_current"
                elif workflow.get("replacement_request_id"):
                    # The acknowledged barrier quiesces the old request. The new
                    # launch will replace playback; do not stop it in advance.
                    active = "unknown"
                    await self.database_call(self.save_cancellation, token, playback_preserved_for_replacement=True)
                elif (workflow.get("launch_outcome") or {}).get("evidence", {}).get("launch", {}).get(
                    "disposition"
                ) == "not_invoked":
                    active = "not_current"
                elif attempt:
                    active = "unknown"
                    # Persist before dispatch. A lost response must never replay
                    # a physical Back/stop action after restart or retry.
                    if not workflow.get("stop_dispatched"):
                        await self.database_call(self.save_cancellation, token, stop_dispatched=True)
                        try:
                            result = await self.player.stop_attempt(workflow["session_id"], attempt, receipt)
                        except ExecutorError as exc:
                            await self.database_call(self.save_cancellation, token, stop_error=exc.detail())
                            # The preceding barrier is insufficient after a lost
                            # stop response: fence/drain that operation as well.
                            await self.interrupt(token, force=True)
                        else:
                            await self.database_call(self.save_cancellation, token, stop_result=result)
                            if result.get("stopped") is True and (
                                result.get("session_id") == workflow["session_id"]
                                and result.get("attempt_id") == attempt
                            ):
                                active = "stopped"
                            elif result.get("reason") == "attempt_not_current":
                                active = "not_current"
                    else:
                        result = workflow.get("stop_result") or {}
                        if result.get("stopped") is True and (
                            result.get("session_id") == workflow["session_id"]
                            and result.get("attempt_id") == attempt
                        ):
                            active = "stopped"
                        elif result.get("reason") == "attempt_not_current":
                            active = "not_current"
                        else:
                            # Recover uncertain stop by fencing input, not replaying
                            # stop. A native stop confirmation remains unknown.
                            await self.interrupt(token, force=True)
                else:
                    # No launch is bound to this token. A catalogue read alone
                    # cannot prove what unrelated content is playing or stopped.
                    active = "unknown"
            await self.database_call(self.store.acknowledge_cancel, token, active)
