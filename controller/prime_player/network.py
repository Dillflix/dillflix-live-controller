"""Durable bounded network acquisition, using the normal feed chooser."""
import asyncio
import sqlite3
import time
from uuid import uuid4

from ..acquisition import MAX_ACQUISITION_SECONDS
from ..executor.models import ExecutorError
from ..model_diagnostics import capture_model_calls_async
from ..network_policy import NetworkPolicy
from ..planner import parse_time
from ..vpn_servers import ranked_targets
from .matching import selection_state
from .search import choose_search
from .linear import catalogue_capability, read_catalogue
from .client import ANALYSIS_FAILED_MESSAGE, ANALYSIS_PENDING_MESSAGE, COMPATIBILITY_MESSAGES, require_runtime_compatible

NETWORK_ERRORS = {
    "network_permission_required": "VPN setup requires Android and OpenVPN API consent",
    "network_profile_missing": "The configured OpenVPN profile is missing from the device",
    "network_auth_failed": "OpenVPN authentication failed; check provisioned service credentials",
    "network_profile_unqualified": "Update Prime Player to enable first-use VPN switching",
    "network_routing_unconfirmed": "Confirm Prime Video and VPN Bridge app routing for this profile",
    "network_target_unknown": "The configured network target is absent from Prime Player",
    "network_transition_budget": "Network transition rate limit reached; allow the device to settle",
    "network_deadline_expired": "Network acquisition deadline expired",
}


def check_inventory_revision(acquisition, network):
    expected = acquisition.get("inventory_revision")
    actual = network.get("configuration_revision")
    if expected and actual and expected != actual:
        raise ExecutorError("prime_network_inventory", "VPN profiles changed during acquisition")


class NetworkAcquisition:
    @property
    def network_policy(self):
        # Read this executor's device without a nested write
        # transaction: catalogue callers may already hold BEGIN IMMEDIATE.
        db = sqlite3.connect(self.db.path)
        db.row_factory = sqlite3.Row
        try:
            value = self.db.device(db, self.device_id)["preferences"].get("vpn_policy")
        finally:
            db.close()
        return NetworkPolicy(value if value is not None else self.config.prime_network_policy)

    def navigation_budget(self, options, default, snapshot=None):
        policy = self.network_policy
        return policy.timeout if policy.rule(options, snapshot) else min(default, MAX_ACQUISITION_SECONDS)

    def _network_allowed(self, token, acquisition):
        with self.db.snapshot() as db:
            self.store.allowed(db, token, navigation=True)
        if acquisition["policy_revision"] != self.network_policy.revision:
            raise ExecutorError("prime_network_policy_changed", "Network policy changed; reevaluate the watch plan")
        if time.time() >= acquisition["deadline_at"]:
            raise ExecutorError("prime_network_deadline", "Network acquisition deadline expired")

    def _save_network(self, token, acquisition):
        self._network_allowed(token, acquisition)
        self.save_workflow(token, network_acquisition=acquisition)

    async def _network_read(self, token, acquisition, read):
        """Losing an observation does not cancel a durable network operation."""
        while True:
            await self.database_call(self._network_allowed, token, acquisition)
            try:
                value = await read()
            except ExecutorError as exc:
                # This wrapper is only for reads. Mutations retain their own
                # idempotency and uncertain-delivery reconciliation below.
                if exc.code not in {"prime_busy", "prime_transport_unknown", "prime_operation_unknown"}:
                    raise
                await self.database_call(self.defer_launch_observation, token, exc)
                await asyncio.sleep(2)
                continue
            await self.database_call(self._network_allowed, token, acquisition)
            return value

    async def network_transition(self, token, acquisition, target):
        """One operation ID and exact request survive transport/process failures."""
        op = acquisition.get("operation")
        if not op:
            if acquisition["transitions"] >= (await self.database_call(lambda: self.network_policy)).maximum:
                raise ExecutorError("prime_network_exhausted", "Configured network transition limit reached")
            op = {"operation_id": uuid4().hex, "target_id": target,
                  "deadline_at": acquisition["deadline_at"], "interrupt_playback": True}
            selected = next((p for p in acquisition.get("remaining_servers", []) if p["target_id"] == target), {})
            acquisition.setdefault("server_history", []).append({**selected, "target_id": target, "operation_id": op["operation_id"]})
            acquisition.update(operation=op, transitions=acquisition["transitions"] + 1,
                               retry_server=False)
            await self.database_call(self._save_network, token, acquisition)  # Must precede the first RPC.
        while True:
            await self.database_call(self._network_allowed, token, acquisition)
            health = await self._network_read(token, acquisition, lambda: self.check_session(control=True))
            self.player.require(health, "vpn_status", "vpn_connect", "vpn_cancel")
            if health.get("api_version", 0) < 12 or not health.get("network", {}).get("enabled"):
                raise ExecutorError("prime_network_disabled", "Managed networking is not enabled in Prime Player")
            status = await self._network_read(token, acquisition, lambda: self.player.vpn_status(op["operation_id"]))
            await self.database_call(self._network_allowed, token, acquisition)
            if status["state"] == "not_found":
                require_runtime_compatible(health)
                # A status retry may cross a player restart. Acquire the current
                # control receipt before submitting the original operation ID.
                health = await self._network_read(token, acquisition, lambda: self.check_session(control=True))
                require_runtime_compatible(health)
                check_inventory_revision(acquisition, health["network"])
                receipt = self.player.control_ownership(health)
                if receipt.get("mode") != "automatic" or not receipt.get("acknowledged"):
                    raise ExecutorError("prime_ownership_unavailable", "Waiting for automatic device ownership")
                def invalidate_observation():
                    with self.db.transaction() as db:
                        row = self.store.allowed(db, token, navigation=True)
                        device = self.db.device(db, row["device_id"])
                        if device.get("observed"):
                            device["observed"]["verified"] = False
                        self.db.save_device(db, device)
                await self.database_call(invalidate_observation)
                try:
                    await self.mutation(token, "PRIME_NETWORK_TRANSITION",
                                        lambda: self.player.vpn_connect(op, receipt))
                except ExecutorError as exc:
                    if exc.code not in {"prime_transport_unknown", "prime_operation_unknown"}:
                        raise
                # Inspect this ID, including after uncertain delivery. Never
                # allocate a new request ID merely because the response was lost.
            elif status["state"] == "ready":
                latest = await self._network_read(token, acquisition, lambda: self.check_session(control=True))
                network = latest.get("network", {})
                check_inventory_revision(acquisition, network)
                if (latest["session_id"] != status.get("session_id") or network.get("context_id") != status.get("context_id")
                        or network.get("state") != "ready"
                        or (network.get("context") or {}).get("target_id") != target):
                    raise ExecutorError("prime_network_context_changed", "Completed transition no longer owns the network context")
                acquisition.update(operation=None, last_operation=op, context_id=status["context_id"], target_id=target)
                await self.database_call(self._save_network, token, acquisition)
                return latest
            elif status["state"] in {"failed", "cancelled"}:
                # A settled, server-specific failure can leave no ready context.
                # Persist the failed target before considering the next server.
                # Never rotate on uncertain dispatch, cancellation, auth failure,
                # runtime failure, or a general bridge/ownership problem.
                if (status["state"] == "failed" and target != "direct"
                        and acquisition.get("policy_matches")
                        and status.get("error") in {"network_connection_failed", "network_profile_missing"}
                        and status.get("failed_phase") in {"changing_network", "reconciling_network"}
                        and status.get("dispatch") in {"not_sent", "settled"}):
                    acquisition.setdefault("failed_servers", []).append({
                        "target_id": target, "operation_id": op["operation_id"], "error": status["error"],
                    })
                    acquisition.update(operation=None, last_operation=op, retry_server=True)
                    await self.database_call(self._save_network, token, acquisition)
                    return None
                if status.get('error') == 'prime_javascript_analysis_pending':
                    # The operation is terminal, but the player still owns its
                    # independently progressing analysis. Resume from fresh
                    # health rather than polling this failed operation forever.
                    acquisition.update(operation=None, last_operation=op)
                    await self.database_call(self._save_network, token, acquisition)
                    raise ExecutorError('prime_runtime_recovering', ANALYSIS_PENDING_MESSAGE)
                if status.get('error') == 'prime_javascript_analysis_failed':
                    raise ExecutorError('prime_runtime_unsupported', ANALYSIS_FAILED_MESSAGE, retryable=False)
                if status.get('error') in {'prime_javascript_contracts_unresolved', 'prime_runtime_contracts_unresolved'}:
                    raise ExecutorError('prime_runtime_unsupported', COMPATIBILITY_MESSAGES['prime_runtime_unsupported'],
                                        retryable=False)
                message = NETWORK_ERRORS.get(status.get("error"), "Prime network transition failed; inspect its operation status")
                if status.get("failed_phase") == "starting_prime":
                    message = "Network connected, but Prime initialization did not complete"
                raise ExecutorError("prime_network_transition_failed", message)
            await self.database_call(self.store.phase, token, "network_" + status.get("phase", "pending"))
            await asyncio.sleep(2)

    async def acquire_network_catalogue(self, token, request):
        rule = (await self.database_call(lambda: self.network_policy)).rule(request["allowed_viewing_options"], request["content_snapshot"])
        if not rule:
            return None
        workflow = (await self.database_call(self.store.report, token)).get("prime_player") or {}
        acquisition = workflow.get("network_acquisition")
        if not acquisition:
            acquisition = {"policy_revision": (await self.database_call(lambda: self.network_policy)).revision, "tried": [], "transitions": 0,
                           "deadline_at": min(parse_time(request["deadline_at"]).timestamp(), time.time() + (await self.database_call(lambda: self.network_policy)).timeout),
                           "operation": None, "policy_matches": rule.get("matched_policies", []), "attempts": []}
            await self.database_call(self._save_network, token, acquisition)
        def read_timezone():
            with self.db.snapshot() as db:
                timezone = self.db.device(db, request["device_id"])["preferences"]["timezone"]
            return timezone
        timezone = await self.database_call(read_timezone)
        while True:
            await self.database_call(self._network_allowed, token, acquisition)
            health = await self._network_read(token, acquisition, lambda: self.check_session(control=True))
            network = health.get("network", {})
            if not network.get("enabled"):
                raise ExecutorError("prime_network_disabled", "Configured network acquisition requires enabled Prime Player networking")
            if acquisition.get("operation"):
                await self.network_transition(token, acquisition, acquisition["operation"]["target_id"])
                continue
            check_inventory_revision(acquisition, network)
            retry = acquisition.get("retry_server")
            if network.get("state") != "ready" and not retry:
                require_runtime_compatible(health)
                # Startup/adoption already belongs to the player. Do not replace it.
                await self.database_call(self.store.phase, token, "network_recovering")
                await asyncio.sleep(2)
                continue
            target = (network.get("context") or {}).get("target_id")
            if retry or target in acquisition["tried"]:
                previous = acquisition.get("last_state")
                choices = [t for t in rule["targets"] if t not in acquisition["tried"]]
                if "matched_policies" in rule and previous in rule["fallback_on"]:
                    inventory = await self._network_read(token, acquisition, self.player.vpn_locations)
                    if not isinstance(inventory, dict) or not isinstance(inventory.get("locations"), list):
                        raise ExecutorError("prime_network_inventory", "Invalid player VPN inventory")
                    revision = inventory.get("revision")
                    if revision != acquisition.setdefault("inventory_revision", revision):
                        raise ExecutorError("prime_network_inventory", "VPN profiles changed during acquisition")
                    check_inventory_revision(acquisition, network)
                    failed = [s["target_id"] for s in acquisition.get("failed_servers", [])]
                    servers, missing, skipped = ranked_targets(
                        rule["matched_policies"], inventory, acquisition["tried"] + failed)
                    acquisition.update(remaining_servers=servers, unavailable_targets=missing,
                                       skipped_servers=skipped)
                    choices = [s["target_id"] for s in servers]
                    await self.database_call(self._save_network, token, acquisition)
                if previous not in rule["fallback_on"] or not choices:
                    if acquisition.get("failed_servers"):
                        raise ExecutorError("prime_network_transition_failed", "VPN server failures prevented a complete feed check")
                    await self.database_call(self.complete_search, token, previous or "access_unknown", error=acquisition.get("last_error"))
                    return False
                await self.network_transition(token, acquisition, choices[0])
                continue
            session, context = health["session_id"], network["context_id"]
            await self.database_call(self.save_workflow, token, session_id=session, network_context_id=context,
                               ownership=self.player.ownership(health, automatic=True))
            prepared = (await self.database_call(self.prepared_catalogue, request, session, generation=health.get("compatibility", {}).get("generation"), network_context_id=context))
            if prepared:
                return prepared
            evidence = {"id": "network-" + uuid4().hex, "network_context_id": context}
            received = {}

            async def current(capability):
                await self.database_call(self._network_allowed, token, acquisition)
                value = await self.check_session(session, capabilities=(capability,))
                await self.database_call(self._network_allowed, token, acquisition)
                if value.get("network", {}).get("context_id") != context:
                    raise ExecutorError("prime_network_context_changed", "Network changed during feed acquisition")
                return value

            async def search(query):
                value = await current(catalogue_capability(request))
                await self.database_call(self.store.phase, token, "searching")
                results = await self.mutation(token, "PRIME_SEARCH", lambda: read_catalogue(
                    self.player, request, query, self.config.prime_search_timeout,
                    self.player.ownership(value, automatic=True)))
                self.require_catalogue_generation(value, results)
                if results.get("session_id") != session:
                    raise ExecutorError("prime_stale_result", "Search belongs to a replaced session")
                received[query] = time.time()
                evidence.update(query=query, results=results, received_at=received[query])
                await self.database_call(self.store.phase, token, "matching")
                return results

            async def broadcasts(results, content_id):
                value = await current("broadcasts")
                self.require_catalogue_generation(value, results)
                await self.database_call(self.store.phase, token, "broadcasts")
                result = await self.mutation(token, "PRIME_BROADCASTS", lambda: self.player.broadcasts(
                    content_id, self.player.ownership(value, automatic=True)))
                await self.database_call(self.store.phase, token, "matching")
                return result

            async with capture_model_calls_async(lambda e: self.save_model_call(token, e), recorder=self.model_captures.record,
                                     context={"source": "network_acquisition", "token": token, "content_id": request["content_id"],
                                              "network_context_id": context, "target_id": target}):
                results, selected, audit = await choose_search(request, timezone, self.matcher, search, broadcasts,
                                                             lambda a: self.database_call(self.save_workflow, token, selection=a))
            await current("play")
            state = selection_state(selected, audit)
            evidence.update(results=results, selected=selected, audit=audit, selected_at=time.time(),
                            query=results["query"], received_at=received[results["query"]])
            await self.database_call(self.save_workflow, token, selection=audit, catalogue=results)
            reason = state
            acquisition.setdefault("attempts", []).append({"target_id": target, "context_id": context, "state": reason, "audit": audit})
            if state == "ready":
                await self.database_call(self._save_network, token, acquisition)
                return evidence
            acquisition["tried"].append(target)
            acquisition.update(last_state=state, last_error=audit.get("error"))
            await self.database_call(self._save_network, token, acquisition)

    async def interrupt_network(self, token, workflow):
        operation = (workflow.get("network_acquisition") or {}).get("operation")
        if not operation:
            return False
        health = await self.check_session(control=True)
        receipt = self.player.control_ownership(health)
        result = await self.player.vpn_cancel(operation["operation_id"], receipt)
        if not result.get("acknowledged"):
            raise ExecutorError("prime_network_settling", "Waiting for network transition cleanup before releasing input")
        await self.database_call(self.save_cancellation, token, network_cancelled=operation["operation_id"])
        return True
