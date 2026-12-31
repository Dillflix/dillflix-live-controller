from dataclasses import replace

import pytest
from playback_fixtures import payload
from test_prime_network import network_rig
from test_prime_workflow import cleanup, row

from controller.executor.models import ExecutorError
from controller.models import VPNPolicy
from controller.network_policy import NetworkPolicy
from controller.vpn_servers import ranked_targets

QC = dict(country="CA", province="QC", city="Montréal")
ON = dict(country="CA", province="ON", city="Toronto")


def profile(target, server, region=QC, **settings):
    return {**region, "id": target, "server": server, "profile_uuid": target + "-uuid",
            "routing_confirmed": True, "connectable": True, **settings}


def policy(order):
    return {"enabled": True, "locations": [
        {"target_id": "montreal", "team_cities": ["Montreal"], "region": QC, "server_order": order},
        {"target_id": "toronto", "team_cities": ["Ottawa"], "region": ON, "server_order": ["d.net"]},
    ]}


@pytest.fixture(autouse=True)
def immediate_network_poll(monkeypatch):
    from types import SimpleNamespace
    async def no_wait(_):
        pass
    monkeypatch.setattr("controller.prime_player.network.asyncio", SimpleNamespace(sleep=no_wait))


def test_groups_are_device_local_and_location_order_wins():
    inputs = policy(["B.NET.", "a.net"])
    request = payload()
    event = request["content_snapshot"]["event"]
    event["home_team_details"]["city"] = "Ottawa"
    event["away_team_details"]["city"] = "Montreal"
    def rule():
        return NetworkPolicy(inputs).rule(request["allowed_viewing_options"], request["content_snapshot"])
    matches = rule()["matched_policies"]
    profiles = [profile("one", "a.net"), profile("two", "b.net"), profile("toronto", "c.net", ON),
                profile("toronto-west", "d.net", ON), profile("duplicate", "a.net"),
                profile("wrong-province", "extra.net", {**QC, "province": "NY"}),
                profile("wrong-country", "z.net", {**QC, "country": "US"}),
                profile("unconfirmed", "unsafe.net", routing_confirmed=False)]
    options, missing, skipped = ranked_targets(matches, {"locations": profiles}, [])
    assert [i["server"] for i in options] == ["b.net", "a.net", "d.net", "c.net", None]
    assert not missing and skipped[0]["target_id"] == "unconfirmed"
    options, _, _ = ranked_targets(matches, {"locations": profiles}, ["one", "direct"])
    assert [i["target_id"] for i in options] == ["two", "toronto-west", "toronto"]
    # Same shared rule, different UUIDs/target IDs, missing first-ranked server.
    choices, missing, skipped = ranked_targets(matches, {"locations": [profile("other-tv", "a.net")]}, [])
    assert [i["target_id"] for i in choices] == ["other-tv", "direct"]
    assert missing == ["toronto"]
    assert skipped[0]["server"] == "b.net"


def test_legacy_location_scopes_siblings_and_skips_uuid_aliases():
    profiles = [profile("montreal", "a.net"), profile("other", "b.net"),
                profile("repeat", "c.net", profile_uuid="montreal-uuid"),
                profile("toronto", "d.net", ON)]
    matches = [{"target_id": "montreal"}]
    choices, _, _ = ranked_targets(matches, {"locations": profiles}, ["direct", "montreal"])
    assert [i["target_id"] for i in choices] == ["other"]
    assert ranked_targets(matches, {"locations": profiles, "enabled": False}, ["direct"])[0] == []


@pytest.mark.parametrize("order", [["A.net", "a.net."], [""], ["direct"], ["http://bad"], ["a b"]])
def test_invalid_order(order):
    with pytest.raises(ValueError):
        VPNPolicy.model_validate(policy(order))


async def setup_ranked(w, order):
    w.config = replace(w.config, prime_network_policy=policy(order))
    async def locations():
        return {"revision": "v1", "locations": [profile("montreal", "a.net"), profile("alt", "b.net")]}
    w.player.vpn_locations = locations
    request = payload()
    request["content_snapshot"]["event"]["home_team_details"]["city"] = "Montreal"
    report, _ = w.store.submit(request)
    return report["token"], request


@pytest.mark.parametrize("order,expected", [(["b.net", "a.net"], ["alt"]), (["a.net", "b.net"], ["montreal", "alt"])])
async def test_actual_unavailable_trial_rotates_within_city_after_resume(tmp_path, order, expected):
    c, w = network_rig(tmp_path)
    try:
        token, request = await setup_ranked(w, order)
        search, outcome = w.player.search, w.player.outcome
        async def catalogue(*args):
            result = await search(*args)
            if w.player.target == "montreal":
                for item in result["containers"][0]["items"]:
                    item["availability_status"] = "UNAVAILABLE"
            return result
        def resolve():
            result = outcome()
            if w.player.target == "montreal":
                result.update(state="failed", resolved_id=None, evidence={"launch": {"disposition": "not_invoked"}})
            return result
        w.player.search, w.player.outcome = catalogue, resolve
        assert await w.select_and_launch(token, request)
        assert await w.verify_launch(token)
        w.recover()
        await w.navigate(row(w, token))
        report = w.store.report(token)
        assert report["operation"]["state"] == "playing_verified", report["operation"]
        a = report["prime_player"]["network_acquisition"]
        assert a["tried"] == ["direct"] + expected[:-1]
        assert [v["target_id"] for v in w.player.transitions] == expected
        assert a["server_history"][-1]["server"] == "b.net"
        assert len({v["deadline_at"] for v in w.player.transitions}) == 1
    finally:
        await cleanup(c)


@pytest.mark.parametrize("reason,dispatch,rotate", [
    ("network_profile_missing", "settled", True),
    ("network_connection_failed", "settled", True),
    ("network_connection_failed", "uncertain", False),
    ("network_auth_failed", "settled", False),
    ("network_permission_required", "settled", False),
])
async def test_only_settled_profile_failures_rotate(tmp_path, reason, dispatch, rotate):
    c, w = network_rig(tmp_path)
    try:
        token, _ = await setup_ranked(w, ["a.net", "b.net"])
        connect = w.player.vpn_connect
        async def transition(op, ownership):
            if op["target_id"] == "montreal":
                w.player.transitions.append(op)
                w.player.operations[op["operation_id"]] = dict(
                    state="failed", error=reason, failed_phase="reconciling_network", dispatch=dispatch)
                return w.player.operations[op["operation_id"]]
            return await connect(op, ownership)
        w.player.vpn_connect = transition
        await w.navigate(row(w, token))
        assert [v["target_id"] for v in w.player.transitions] == (["montreal", "alt"] if rotate else ["montreal"])
        assert w.store.report(token)["operation"]["state"] == ("playing_verified" if rotate else "failed")
    finally:
        await cleanup(c)


def test_profile_capacity_is_independent_of_transition_budget():
    rows = [dict(target_id=f"city{i}", team_cities=[f"Team {i}"]) for i in range(32)]
    saved = VPNPolicy(locations=rows)
    assert len(saved.locations) == 32 and saved.max_transitions == 4
    with pytest.raises(ValueError):
        VPNPolicy(locations=rows + [dict(target_id="extra")])


def test_conflicting_target_ids_cannot_direct_a_switch():
    with pytest.raises(ExecutorError) as failure:
        ranked_targets([{"target_id": "montreal"}], {
            "locations": [profile("montreal", "a.net"), profile("montreal", "b.net", ON)]}, [])
    assert failure.value.code == "prime_network_inventory"


@pytest.mark.parametrize("mode,reason", [
    ("reconfigured", "prime_network_inventory"),
    ("budget", "prime_network_exhausted"),
])
async def test_stop_before_another_server_if_plan_no_longer_valid(tmp_path, monkeypatch, mode, reason):
    c, w = network_rig(tmp_path)
    try:
        token, request = await setup_ranked(w, ["a.net", "b.net"])
        if mode == "budget":
            w.config = replace(w.config, prime_network_policy=dict(w.config.prime_network_policy, max_transitions=1))
        previous = w.player.vpn_locations
        async def inventory():
            result = await previous()
            if w.player.transitions and mode == "reconfigured":
                result["revision"] = "v2"
            return result
        w.player.vpn_locations = inventory
        async def choose(request, timezone, matcher, search, fetch, progress):
            return await search("Jets Lions"), {"readiness": "feeds_locked"}, {}
        monkeypatch.setattr("controller.prime_player.network.choose_search", choose)
        with pytest.raises(ExecutorError) as failure:
            await w.acquire_network_catalogue(token, request)
        assert failure.value.code == reason
        assert [v["target_id"] for v in w.player.transitions] == ["montreal"]
    finally:
        await cleanup(c)
