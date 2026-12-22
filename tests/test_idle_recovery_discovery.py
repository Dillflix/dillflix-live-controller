"""A stale idle nomination cannot block the discovery needed to replace it."""
import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from controller.executor.models import ExecutorError
from controller.idle_sports import candidate_id
from controller.prime_player.catalogue import key
from test_idle_sports_integration import candidate, seed, EventPlayer
from test_idle_sports_renewal import expire_source, player
from test_prime_workflow import cleanup, rig, row


async def playing_idle(controller, workflow, kind='event'):
    # Setup explicitly runs the prepared catalogue probe below. Publishing the
    # worker loop first also schedules that probe in the background, racing the
    # test's next discovery-context check with an unintended second task.
    value = candidate(kind)
    request = seed(controller, value)
    player(workflow, request, value)
    controller.stage_playback()
    with controller.db.snapshot() as db:
        probe = controller.db.meta(db, key(controller.device_id))
    await workflow.observe_catalogue(probe)
    controller.stage_playback()
    with controller.db.snapshot() as db:
        job = dict(db.execute("SELECT * FROM jobs WHERE state='pending'").fetchone())
        body = json.loads(job['payload'])
        body['deadline_at'] = datetime.fromtimestamp(job['deadline_at'], UTC).isoformat()
    report, _ = workflow.store.submit(body)
    token = report['token']
    await workflow.navigate(row(workflow, token))
    assert controller.receive_playback_report(job['id'], controller.playback.project(workflow.store.report(token)))
    workflow.loop = asyncio.get_running_loop()
    return value, job, token


@pytest.mark.parametrize('catalogue_result', ['replacement', 'same_event', 'empty', 'timeout'])
async def test_wrong_current_title_retires_stale_idle_attempt_then_resumes_paced_discovery(
        tmp_path, monkeypatch, catalogue_result):
    controller, workflow = rig(tmp_path)
    try:
        value, job, token = await playing_idle(controller, workflow)
        context = controller.idle_context(read_device=False)
        expire_source(controller, value['candidate_id'])
        controller.expire_idle_rows()
        controller.idle_failure(context, ExecutorError('prime_linear_catalog_timeout', 'Catalogue timeout'))
        workflow.player.state = 'not_current'
        await workflow.monitor(row(workflow, token))
        controller.refresh_playback_observation()
        with controller.db.transaction() as db:
            device = controller.db.device(db)
            assert device['playback_state'] == 'unverified'
            device['recovery']['retry_after'] = (datetime.now(UTC) - timedelta(minutes=70)).isoformat()
            device['idle_sports']['next_check_at'] = 0
            controller.db.save_device(db, device)
        assert controller.idle_context() is not None  # Discovery need not destroy the old attempt first.

        controller.stage_playback()
        with controller.db.snapshot() as db:
            device = controller.db.device(db)
            assert device['desired'] is None and device['observed'] is None
            assert device['recovery'] is None and device['playback_state'] == 'waiting'
            assert db.execute('SELECT state FROM jobs WHERE id=?', (job['id'],)).fetchone()[0] == 'cancelled'
            assert not db.execute("SELECT 1 FROM jobs WHERE state='pending'").fetchone()
        await asyncio.to_thread(controller.cancel_obsolete)
        assert controller.idle_context() is None  # Cancellation must settle first.
        workflow.player.cancel_ack = False
        with pytest.raises(ExecutorError, match='not confirmed'):
            await workflow.cancel_one(token)
        assert controller.idle_context() is None
        workflow.player.cancel_ack = True
        await workflow.cancel_one(token)
        assert controller.idle_context() is not None

        fresh = candidate('event')
        if catalogue_result == 'replacement':
            fresh['content_id'] = 'amzn1.dv.gti.11111111-2222-3333-4444-555555555555'
            fresh['candidate_id'] = candidate_id(fresh)
        workflow.player.value = fresh
        rpc = workflow.player.rpc

        async def catalogue(method, **params):
            if catalogue_result == 'timeout':
                workflow.player.calls.append((method,))
                raise ExecutorError('prime_linear_catalog_timeout', 'Still unavailable')
            result = await rpc(method, **params)
            if catalogue_result == 'empty':
                result['events'] = []
            return result

        async def choose(candidates, **kwargs):
            return (candidates[0], {'match_status': 'matched'}) if candidates else (
                None, {'match_status': 'no_match'})

        workflow.player.rpc = catalogue
        monkeypatch.setattr('controller.idle_sports.choose', choose)
        assert await controller.refresh_idle_sports() is (catalogue_result != 'timeout')
        with controller.db.snapshot() as db:
            nomination = controller.db.device(db)['idle_sports']
            if catalogue_result in {'replacement', 'same_event'}:
                assert nomination['state'] == 'ready'
                assert nomination['content_id'] == fresh['candidate_id']
            else:
                assert nomination['state'] == 'unavailable'
                if catalogue_result == 'empty':
                    assert nomination.get('content_id') is None
                device = controller.db.device(db)
                assert device['desired'] is None and device['observed'] is None
            assert not db.execute("SELECT 1 FROM jobs WHERE state='pending'").fetchone()
        before = list(workflow.player.calls)
        assert not await controller.refresh_idle_sports()  # Persisted retry pacing.
        assert workflow.player.calls == before
        assert len([c for c in before if c[0] == 'play']) == 1
        assert workflow.store.report(token)['content_status']['effective_state'] != 'ended'
    finally:
        await cleanup(controller)
