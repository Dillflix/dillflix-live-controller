"""Bounded async client for the existing Prime Player Unix HTTP/RPC service.

No SDK/device runtime is embedded here and no mutation is retried by transport.
"""

import asyncio
import json
import logging
import math
import time
import uuid
from contextvars import ContextVar
from functools import wraps

import httpx

from ..diagnostic_log import request_body
from ..executor.models import ExecutorError

rpc_context = ContextVar("prime_rpc_context", default={})

COMPATIBILITY_MESSAGES = {
    "prime_network_recovering": "Prime network transition is pending; watch plan retained",
    "prime_network_disabled": "Managed networking must be enabled in Prime Player",
    "prime_runtime_recovering": "Prime runtime update is being handled automatically; watch plan retained",
    "prime_runtime_unsupported": "Prime runtime dependencies could not be validated; watching for a compatible runtime or adapter update",
    "prime_api_incompatible": "Prime Player API unsupported; player service update required",
    "prime_incompatible": "Prime Player compatibility unavailable; inspect player diagnostics",
}
RECOVERING_ADAPTATION_STATES = frozenset({"observing", "discovering", "analyzing", "validating", "backoff"})
BLOCKED_ADAPTATION_STATES = frozenset({"contract_incompatible", "analysis_failed"})
ANALYSIS_PENDING_MESSAGE = "Prime runtime analysis is in progress; watch plan retained"
ANALYSIS_FAILED_MESSAGE = "Prime runtime analysis exhausted its recovery budget; waiting for a changed runtime or adapter"
RECOVERY_MESSAGES = {
    "acquisition": "Prime runtime resource download failed; automatic retry scheduled; watch plan retained",
    "packaging": "Prime runtime resource packaging could not be validated; automatic retry scheduled; watch plan retained",
    "loaded_image": "Prime loaded-library verification failed; automatic recovery scheduled; watch plan retained",
}


def recovery_message(adaptation):
    if adaptation.get("state") == "analyzing":
        return ANALYSIS_PENDING_MESSAGE
    return RECOVERY_MESSAGES.get(
        adaptation.get("failure_category"), COMPATIBILITY_MESSAGES["prime_runtime_recovering"]
    )


def blocked_runtime_message(adaptation):
    if adaptation.get("state") == "analysis_failed":
        return ANALYSIS_FAILED_MESSAGE
    return COMPATIBILITY_MESSAGES["prime_runtime_unsupported"]


def require_runtime_compatible(health):
    """Runtime analysis/failure is not a network transition or an event refusal."""
    adaptation = adaptation_status(health)
    if adaptation and adaptation['state'] == 'analyzing':
        raise ExecutorError('prime_runtime_recovering', ANALYSIS_PENDING_MESSAGE)
    if adaptation and adaptation['state'] in BLOCKED_ADAPTATION_STATES:
        raise ExecutorError('prime_runtime_unsupported', blocked_runtime_message(adaptation),
                            retryable=False)


def adaptation_status(health):
    """Keep only bounded health metadata; a runtime label grants no capability."""
    value = health.get("compatibility", {}).get("adaptation")
    if not isinstance(value, dict) or not isinstance(value.get("state"), str) or value["state"] not in (
        RECOVERING_ADAPTATION_STATES | BLOCKED_ADAPTATION_STATES | {"ready"}
    ):
        return None
    delay = value.get("retry_after_seconds", 15)
    if type(delay) not in (int, float) or not math.isfinite(delay):
        delay = 15
    revision = value.get("revision")
    return {
        "state": value["state"],
        "failure_category": value.get("failure_category") if value.get("failure_category") in (
            *RECOVERY_MESSAGES, "api_contract", "engine_contract", "analysis"
        ) else None,
        "retry_after_seconds": max(5, min(300, delay)),
        "revision": revision[:200] if isinstance(revision, str) else revision if type(revision) is int else None,
        "reason": value.get("reason", "")[:500] if isinstance(value.get("reason", ""), str) else "",
    }


def correlated(function):
    @wraps(function)
    async def wrapped(self, row, *args, **kwargs):
        correlation = (
            {"token": row}
            if isinstance(row, str)
            else {"token": row["token"], "request_id": row["request_id"]}
        )
        reset = rpc_context.set({"device_id": self.device_id, **correlation})
        try:
            return await function(self, row, *args, **kwargs)
        finally:
            rpc_context.reset(reset)

    return wrapped


class PrimePlayerClient:
    def __init__(self, socket_path, *, transport=None, expected_serial=None, device_id=None):
        self.expected_serial = expected_serial
        self.device_id = device_id
        self.http = httpx.AsyncClient(
            base_url="http://prime-player",
            transport=transport or httpx.AsyncHTTPTransport(uds=str(socket_path), retries=0),
            trust_env=False,
            follow_redirects=False,
        )

    async def close(self):
        await self.http.aclose()

    async def rpc(self, method, *, budget=60, **params):
        if method in {"search", "broadcasts", "linear_catalog", "resolve", "play", "discover", "pages"}:
            context = (params.get("ownership") or {}).get("network_context_id")
            if context:
                params["network_context_id"] = context
        call_id = uuid.uuid4().hex
        started = time.monotonic()
        log = logging.getLogger("controller.prime_rpc")
        evidence = {
            **({"device_id": self.device_id} if self.device_id else {}),
            **rpc_context.get(),
            "call_id": call_id,
            "request": request_body(method, params),
            "budget_seconds": budget,
        }
        if method != "diagnostics":
            log.info("Prime RPC started", extra={"diagnostic_rpc": {**evidence, "phase": "request"}})
        data = bytearray()
        try:
            async with asyncio.timeout(budget):
                async with self.http.stream(
                    "POST",
                    "/rpc",
                    json={"method": method, "params": params},
                    timeout=budget,
                    headers={"X-Dillflix-Call-Id": call_id},
                ) as response:
                    evidence["http_status"] = response.status_code
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > 8 * 1024 * 1024:
                            raise ValueError("oversized response")
                evidence["http_status"] = response.status_code
                evidence["response"] = data.decode("utf-8", errors="replace")
                body = json.loads(data)
                evidence["response"] = body
                if not isinstance(body, dict):
                    raise ValueError("invalid response")
                if "error" in body:
                    kind = body["error"].get("type")
                    code = {
                        "BusyError": "prime_busy",
                        "StaleResultError": "prime_stale_result",
                        "CompatibilityError": "prime_incompatible",
                    }.get(kind, "prime_operation_unknown")
                    if kind == "NetworkError":
                        code = "prime_network_operation_failed"
                    if (method == "search" and kind == "UnavailableError" and
                            body["error"].get("message") ==
                            "catalogue search timed out; request may still be settling"):
                        raise ExecutorError("prime_search_timeout",
                                            "Prime catalogue search timed out; entitlement is still unknown")
                    if (method == 'linear_catalog' and kind == 'UnavailableError' and
                            body['error'].get('message') in {
                                'linear catalog request timed out; request may still be settling',
                                'linear catalog request failed: timeout',
                                'linear catalog readiness deadline exceeded',
                            }):
                        raise ExecutorError('prime_linear_catalog_timeout',
                                            'Prime sports catalogue timed out; available programming is still unknown')
                    # Server messages can contain arbitrary application content.
                    raise ExecutorError(code, f"Prime Player {method} returned {kind}")
                if response.status_code != 200 or not isinstance(body.get("result"), dict):
                    raise ValueError("invalid response")
                return body["result"]
        except ExecutorError as exc:
            evidence["error"] = {"type": type(exc).__name__, "message": str(exc)}
            raise
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError, AttributeError) as exc:
            evidence["error"] = {"type": type(exc).__name__, "message": str(exc)}
            raise ExecutorError(
                "prime_transport_unknown",
                f"Prime Player {method} outcome is unknown; inspect the retained attempt before replay",
            ) from exc
        except asyncio.CancelledError:
            evidence["error"] = {
                "type": "CancelledError",
                "message": "Client wait cancelled; server outcome unknown",
            }
            raise
        finally:
            if method != "diagnostics":
                if data and "response" not in evidence:
                    evidence["partial_response"] = data[: 256 * 1024].decode("utf-8", errors="replace")
                    evidence["response_incomplete"] = True
                log.info(
                    "Prime RPC finished",
                    extra={
                        "diagnostic_rpc": {
                            **evidence,
                            "phase": "finished",
                            "duration_seconds": round(time.monotonic() - started, 3),
                        }
                    },
                )

    async def control_health(self):
        """Read service identity even when playback/runtime health has failed."""
        value = await self.rpc("health", budget=5)
        if self.expected_serial is not None and value.get("serial") != self.expected_serial:
            raise ExecutorError("prime_device_mismatch", "Prime Player serial differs from the configured device",
                                retryable=False)
        if not isinstance(value.get("session_id"), str) or not value["session_id"]:
            raise ExecutorError("prime_unavailable", "Prime Player service identity is unavailable")
        return value

    async def health(self):
        value = await self.control_health()
        if (
            not isinstance(value.get("session_id"), str)
            or not value["session_id"]
            or value.get("failure")
            or value.get("closed") is not False
        ):
            raise ExecutorError("prime_unavailable", "Prime Player has no healthy service session")
        return value

    @staticmethod
    def require(health, *capabilities):
        if health.get("api_version", 0) < 4:
            raise ExecutorError("prime_api_incompatible", "Prime Player API 4 or newer is required", retryable=False)
        network = health.get("network", {})
        if network.get("enabled") and network.get("state") != "ready" and any(n in {"search", "broadcasts", "linear_catalog", "play", "resolve", "playback_status"} for n in capabilities):
            require_runtime_compatible(health)
            raise ExecutorError("prime_network_recovering", COMPATIBILITY_MESSAGES["prime_network_recovering"])
        implemented = health.get("capabilities", [])
        compatibility = health.get("compatibility", {})
        available = compatibility.get("capabilities", {})
        if health.get("device_power", {}).get("state") == "asleep":
            raise ExecutorError("prime_runtime_recovering", "Fire TV is asleep; waiting for confirmed device wake")
        if health.get("runtime_failure") == "backend_unavailable" or any(
            "backend_recovering" in available.get(name, {}).get("reasons", []) for name in capabilities
        ):
            raise ExecutorError("prime_runtime_recovering", "Prime device runtime disconnected; waiting for recovery")
        for name in capabilities:
            if name == "linear_catalog" and (name not in implemented or available.get(name, {}).get("available") is not True):
                # Optional guide support must not suspend unrelated event checks.
                raise ExecutorError("prime_linear_catalog_unavailable", "Prime Live TV guide capability is unavailable")
            if name not in implemented:
                raise ExecutorError(
                    "prime_api_incompatible", f"Prime Player service does not implement: {name}", retryable=False
                )
            if (
                name in {"search", "broadcasts", "linear_catalog", "play", "playback_status", "stop"}
                and available.get("javascript_navigation" if name == "stop" else name, {}).get("available")
                is not True
            ):
                adaptation = adaptation_status(health)
                if adaptation and adaptation["state"] in RECOVERING_ADAPTATION_STATES:
                    raise ExecutorError(
                        "prime_runtime_recovering", recovery_message(adaptation)
                    )
                quarantine = compatibility.get("quarantine", {})
                if (
                    (adaptation and adaptation["state"] in BLOCKED_ADAPTATION_STATES)
                    or quarantine.get("javascript") is True
                    or any(value is True for value in quarantine.get("behavior", {}).values())
                ):
                    raise ExecutorError(
                        "prime_runtime_unsupported", blocked_runtime_message(adaptation or {}),
                        retryable=False,
                    )
                raise ExecutorError("prime_incompatible", f"Prime Player capability unavailable: {name}")

    @staticmethod
    def ownership(health, *, automatic=False):
        receipt = health.get("ownership", {})
        if (
            receipt.get("acknowledged") is not True
            or receipt.get("session_id") != health.get("session_id")
            or receipt.get("mode") not in ({"automatic"} if automatic else {"automatic", "manual"})
            or type(receipt.get("epoch")) is not int
        ):
            raise ExecutorError("prime_ownership_unavailable", "Prime input ownership is not acknowledged")
        return receipt

    @staticmethod
    def control_ownership(health):
        receipt = health.get("ownership", {})
        if (
            receipt.get("session_id") != health.get("session_id")
            or type(receipt.get("epoch")) is not int
            or receipt.get("mode") not in {"automatic", "manual", "blocked", "transitioning"}
        ):
            raise ExecutorError("prime_ownership_unavailable", "Prime control receipt is invalid")
        return receipt

    async def search(self, query, timeout, ownership):
        return await self.rpc("search", query=query, timeout=timeout, ownership=ownership, budget=timeout + 5)

    async def broadcasts(self, content_id, ownership):
        return await self.rpc("broadcasts", content_id=content_id, timeout=30, ownership=ownership, budget=35)

    async def resolve(self, content_id, ownership):
        return await self.rpc("resolve", content_id=content_id, timeout=30, ownership=ownership, budget=35)

    async def play(self, content_id, attempt_id, ownership):
        return await self.rpc("play", content_id=content_id, mode="live", attempt_id=attempt_id, ownership=ownership)

    async def attempt(self, attempt_id):
        return await self.rpc("attempt", attempt_id=attempt_id, budget=60)

    async def status(self, attempt_id, timeout):
        return await self.rpc("playback_status", attempt_id=attempt_id, timeout=timeout, budget=timeout + 5)

    async def cancel_work(self, session_id, attempt_id, ownership):
        return await self.rpc(
            "cancel", session_id=session_id, attempt_id=attempt_id, ownership=ownership, budget=45
        )

    async def stop_attempt(self, session_id, attempt_id, ownership):
        return await self.rpc(
            "stop", session_id=session_id, attempt_id=attempt_id, ownership=ownership, budget=60
        )

    async def vpn_locations(self):
        return await self.rpc("vpn_locations", budget=5)

    async def vpn_status(self, operation_id=None):
        return await self.rpc("vpn_status", operation_id=operation_id, budget=5)

    async def vpn_connect(self, operation, ownership):
        return await self.rpc("vpn_connect", **operation, ownership=ownership, budget=10)

    async def vpn_cancel(self, operation_id, ownership):
        return await self.rpc("vpn_cancel", operation_id=operation_id, ownership=ownership, budget=10)
