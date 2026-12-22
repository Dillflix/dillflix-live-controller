"""A failed guide read is not authorization to stop existing video."""
import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from controller.executor.models import ExecutorError
from test_idle_recovery_discovery import playing_idle
from test_idle_sports_renewal import expire_source
from test_prime_workflow import cleanup, rig, row


@pytest.mark.parametrize('native_result', ['playing', 'unknown', 'timeout'])
@pytest.mark.parametrize('nomination', ['retained', 'cleared'])
async def test_expired_idle_guide_cannot_stop_video_or_block_discovery(tmp_path, native_result, nomination):
    controller, workflow = rig(tmp_path)
    try:
        value, job, token = await playing_idle(controller, workflow, 'linear_program')
        context = controller.idle_context(read_device=False)
        old = expire_source(controller, value['candidate_id'])
        controller.expire_idle_rows()
        failure = ExecutorError('prime_linear_catalog_timeout', 'Guide timed out')
        controller.idle_failure(context, failure)
        saved = workflow.store.report(token)['prime_player']
        saved['selected']['linear_airing']['observed_at'] = old
        workflow.save_workflow(token, selected=saved['selected'])
        status = workflow.player.status
        checks = []

        async def failed_guide(*args, **kwargs):
            raise failure

        async def native_status(*args):
            checks.append(native_result)
            if native_result == 'timeout':
                raise ExecutorError('prime_status_unknown', 'Native check timed out')
            workflow.player.state = native_result
            return await status(*args)

        workflow.player.rpc, workflow.player.status = failed_guide, native_status
        for _ in range(3):
            await workflow.monitor(row(workflow, token))
            controller.refresh_playback_observation()
            with controller.db.transaction() as db:
                device = controller.db.device(db)
                assert not device['observed']['verified']  # No fabricated programme proof.
                device['recovery']['retry_after'] = (datetime.now(UTC) - timedelta(seconds=2)).isoformat()
                if nomination == 'cleared':
                    device['idle_sports'] = {'state': 'unavailable'}
                device['idle_sports']['next_check_at'] = 0
                controller.db.save_device(db, device)
            controller.stage_playback()
            await asyncio.to_thread(controller.cancel_obsolete)
            with controller.db.snapshot() as db:
                device = controller.db.device(db)
                assert device['desired'] == value['candidate_id']
                assert device['observed']['request_id'] == job['id']
                assert db.execute('SELECT state FROM jobs WHERE id=?', (job['id'],)).fetchone()[0] != 'cancelled'
            assert not row(workflow, token)['cancel_requested']
            assert controller.idle_context(read_device=False) is not None
        assert len(checks) == 3  # Guide failure must not skip native monitoring.
        assert not any(c[0] == 'stop' for c in workflow.player.calls)
        assert len([c for c in workflow.player.calls if c[0] == 'play']) == 1
    finally:
        await cleanup(controller)


@pytest.mark.parametrize('native_result', ['not_current', 'stopped', 'buffering'])
async def test_confirmed_native_failure_still_retires_idle_after_grace(tmp_path, native_result):
    controller, workflow = rig(tmp_path)
    try:
        value, job, token = await playing_idle(controller, workflow, 'linear_program')
        old = expire_source(controller, value['candidate_id'])
        controller.expire_idle_rows()
        saved = workflow.store.report(token)['prime_player']
        saved['selected']['linear_airing']['observed_at'] = old
        workflow.save_workflow(token, selected=saved['selected'])

        async def failed_guide(*args, **kwargs):
            raise ExecutorError('prime_linear_catalog_timeout', 'Guide timed out')

        workflow.player.rpc = failed_guide
        workflow.player.state = native_result
        await workflow.monitor(row(workflow, token))
        controller.refresh_playback_observation()
        with controller.db.transaction() as db:
            device = controller.db.device(db)
            device['recovery']['retry_after'] = (datetime.now(UTC) - timedelta(seconds=2)).isoformat()
            controller.db.save_device(db, device)
        controller.stage_playback()
        await asyncio.to_thread(controller.cancel_obsolete)
        assert row(workflow, token)['cancel_requested'] == 1
        await workflow.cancel_one(token)
        assert len([c for c in workflow.player.calls if c[0] == 'stop']) == 1
    finally:
        await cleanup(controller)


async def test_replaced_session_retires_old_idle_attempt_without_stopping_new_session(tmp_path):
    controller, workflow = rig(tmp_path)
    try:
        value, job, token = await playing_idle(controller, workflow, 'linear_program')
        expire_source(controller, value['candidate_id'])
        controller.expire_idle_rows()
        workflow.player.session = 'replacement-session'
        await workflow.monitor(row(workflow, token))
        controller.refresh_playback_observation()
        with controller.db.transaction() as db:
            device = controller.db.device(db)
            device['recovery']['retry_after'] = (datetime.now(UTC) - timedelta(seconds=2)).isoformat()
            controller.db.save_device(db, device)
        controller.stage_playback()
        await asyncio.to_thread(controller.cancel_obsolete)
        assert row(workflow, token)['cancel_requested'] == 1
        await workflow.cancel_one(token)
        assert row(workflow, token)['cancel_requested'] == 2
        assert not any(c[0] == 'stop' for c in workflow.player.calls)
    finally:
        await cleanup(controller)
