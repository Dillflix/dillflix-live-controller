from dataclasses import replace

import pytest
from playback_fixtures import payload
from test_prime_network import network_rig
from test_prime_workflow import cleanup, row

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
