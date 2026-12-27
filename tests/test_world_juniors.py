"""Bell Media team identities through controller discovery and Prime matching."""

import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from test_prime_matching import GTI, Model, results, tile
from test_prime_search import scan

from controller.config import Settings
from controller.database import Database
from controller.executor.config import ExecutorConfig
from controller.leagues import DEFAULT_LEAGUES
from controller.models import Rule, UndoCommand
from controller.prime_player.entitlement import choose_entitlement
from controller.prime_player.matching import EventMatcher
from controller.service import Controller
from controller.teamarr import TeamarrClient


@pytest.fixture
def game():
    # Reduced output of the Teamarr controller feed from its TSN tournament fixture.
    return json.loads((Path(__file__).parent / "fixtures/world_juniors.json").read_text())


async def test_country_priority_and_live_job_use_original_provider_identities(tmp_path, game):
    service = Controller(Settings(database=str(tmp_path / "wjc.db"), mode="teamarr", teamarr_url="http://feed"))
    game.update(status="live", window_state="in_window")
    game["event"].update(status="live", away_score=0, home_score=2)

    def respond(request):
        leagues = request.url.params.get_list("league")
        return httpx.Response(200, json={"schema_version": 1, "items": [game] if "iihf_juniors" in leagues else []})

    try:
        service.client = TeamarrClient("http://feed", transport=httpx.MockTransport(respond))
        canada = "bellmedia:iihf_juniors:28296"
        with service.db.transaction() as db:
            device = service.db.device(db)
            device["rules"] = [
                Rule(id="nhl", league="nhl", name="NHL").model_dump(),
                Rule(id="can", league="iihf_juniors", team_id=canada, name="Canada U20").model_dump(),
            ]
            service.db.save_device(db, device)
        await service.refresh_catalog()
        view = service.overview()
        [card] = view["events"]
        assert card["priority"] == 1 and card["phase"] == "unknown"
        assert card["scores"] == [0, 2]
        assert {team["key"] for team in view["teams"]} == {canada, "bellmedia:iihf_juniors:28298"}
        service.tick()
        with service.db.snapshot() as db:
            job = json.loads(db.execute("SELECT payload FROM jobs").fetchone()[0])
        assert job["content_snapshot"] == game
        assert job["content_id"] == game["id"]
        assert job["allowed_viewing_options"] == game["viewing_options"]
    finally:
        await service.stop()


async def test_prime_search_uses_u20_then_country_names_and_preserves_eligibility(game):
    request = {"content_snapshot": game, "allowed_viewing_options": game["viewing_options"]}
    event = tile("Canada U20 vs. Switzerland U20", synopsis="IIHF World Junior Championship: preliminary round.")
    matcher = EventMatcher(ExecutorConfig())
    upcoming = results({**event, "event_state": "UPCOMING"})
    subscription, _ = await choose_entitlement(matcher, request, upcoming, "America/Toronto")
    assert subscription["entitlement_status"] == "ENTITLED"
    choice, _ = await matcher.choose(request, upcoming, "America/Toronto")
    assert choice["readiness"] == "waiting_for_feed"
    assert {"field": "synopsis", "quote": event["synopsis"]} in choice["evidence"]
    (_, selected, _), calls, _ = await scan([
        results(tile("IIHF World Junior Pregame"), tile("World Juniors in 30", cid=GTI + "-recap")),
        results(tile("Switzerland at Canada", cid=GTI + "-other"), event),
    ], request)
    assert calls == ["Canada U20 Switzerland U20", "Switzerland Canada"]
    assert selected["content_id"] == GTI and selected["readiness"] == "ready"
    assert selected["viewing_option_id"] == game["preferred_option_id"]


async def test_standalone_juniors_shows_are_excluded_before_model(game):
    model = Model({})
    request = {"content_snapshot": game, "allowed_viewing_options": game["viewing_options"]}
    shows = results(tile("IIHF World Junior Pregame"), tile("World Juniors in 30", cid=GTI + "-recap"))
    selected, audit = await EventMatcher(ExecutorConfig(), model=model).choose(request, shows, "UTC")
    assert selected is None and not model.calls
    assert [row["reason"] for row in audit["rejected"]] == ["non_live_variant"] * 2


@pytest.mark.parametrize(("title", "synopsis"), [
    ("Switzerland at Canada", "International football friendly"),
    ("Canada U20 vs. Switzerland U20", "Under-20 field hockey tournament"),
    ("Canada U20 vs. Switzerland U20", "IIHF World Juniors exhibition"),
    ("Canada U20 vs. Switzerland U20", "Highlights from the IIHF World Junior Championship"),
    ("Canada U20 vs. Switzerland U20", None),
])
async def test_shared_country_names_cannot_skip_competition_check(game, title, synopsis):
    model = Model({"content_id": None, "viewing_option_id": None, "reason": "Ambiguous", "evidence": []})
    request = {"content_snapshot": game, "allowed_viewing_options": game["viewing_options"]}
    selected, _ = await EventMatcher(ExecutorConfig(), model=model).choose(
        request, results(tile(title, synopsis=synopsis)), "UTC"
    )
    assert selected is None
    assert model.calls[0]["target"]["event"]["league_name"] == "IIHF World Junior Championship"


async def test_upgrade_keeps_undo_and_respects_later_opt_out(tmp_path):
    settings = Settings(database=str(tmp_path / "upgrade.db"))
    old = [code for code in DEFAULT_LEAGUES if code != "iihf_juniors"]
    service = Controller(settings)
    with service.db.transaction() as db:
        device = service.db.device(db)
        device["preferences"]["discovery_leagues"] = old
        service.db.save_device(db, device)
    service.mutate("living-room", "timezone", device["revision"], {},
                   lambda db, value: value["preferences"].update(timezone="Europe/London"),
                   history=(service.CONFIG_FIELDS, "Timezone"))
    with service.db.transaction() as db:
        db.execute("PRAGMA user_version=26")
    await service.stop()
    service = Controller(settings)
    try:
        view = service.overview()
        assert view["device"]["preferences"]["discovery_leagues"] == old + ["iihf_juniors"]
        service.undo_command("living-room", UndoCommand(command_id=str(uuid4()), history_id=view["undo"]["id"],
                                                       expected_revision=view["device"]["revision"]))
        with service.db.transaction() as db:
            restored = service.db.device(db)
            assert restored["preferences"]["timezone"] == device["preferences"]["timezone"]
            assert restored["preferences"]["discovery_leagues"] == old + ["iihf_juniors"]
            restored["preferences"]["discovery_leagues"] = old
            service.db.save_device(db, restored)
    finally:
        await service.stop()
    reopened = Database(settings.database)
    with reopened.snapshot() as db:
        assert reopened.device(db)["preferences"]["discovery_leagues"] == old
