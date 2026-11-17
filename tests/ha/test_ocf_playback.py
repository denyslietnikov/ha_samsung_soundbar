"""Native Roon playback display never changes core power or writable features."""

import asyncio

import pytest

from custom_components.samsung_soundbar.local_ocf import OcfError

from . import test_ocf_track as fixtures
from .test_ocf_track import (
    PLAYBACK,
    PREFIX,
    PRIVATE,
    TRACK,
    assert_text,
    dump,
    player,
    refresh,
    setup,
)

ocf = fixtures.ocf
track = fixtures.track


def roon(track, status="PLAYING"):
    track.status["input_source"] = "CD"
    track.rpc.input_source.return_value = "CD"
    current = {"status": status}

    async def read(href):
        if href == PLAYBACK:
            value = current["status"]
            if isinstance(value, Exception):
                raise value
            return {PREFIX + "status": value}
        return await track.read(href)

    track.client.async_read.side_effect = read
    return current


async def test_roon_display_play_pause_resume_keeps_rpc_power_and_features(
    hass, entry, track
):
    current = roon(track)
    coordinator = await setup(hass, entry)
    features = player(hass, entry).attributes["supported_features"]
    for wire, expected in (
        ("PLAYING", "playing"),
        ("PAUSED", "paused"),
        ("PLAYING", "playing"),
    ):
        current["status"] = wire
        await refresh(hass, entry)
        state = player(hass, entry)
        assert state.state == expected
        assert entry.runtime_data.device.state == "on"
        assert coordinator.state.value("power") == "on"
        assert state.attributes["supported_features"] == features
        assert state.attributes.get("media_position") is None
        assert state.attributes.get("media_duration") is None
        assert_text(hass, entry, PRIVATE)
    assert PLAYBACK in [c.args[0] for c in track.client.async_read.await_args_list]
    track.client.async_write.assert_not_awaited()
    track.rpc.power_on.assert_not_called()
    track.rpc.power_off.assert_not_called()


@pytest.mark.parametrize(
    "invalid", [None, "STOPPED", "playing", False, "BUFFERING", OcfError("permission")]
)
async def test_bad_playback_revokes_old_state_without_clearing_text_or_power(
    hass, entry, track, invalid
):
    current = roon(track)
    await setup(hass, entry)
    assert player(hass, entry).state == "playing"
    current["status"] = invalid
    await refresh(hass, entry)
    assert player(hass, entry).state == "on"
    assert_text(hass, entry, PRIVATE)


@pytest.mark.parametrize("source", ["WIFI_AIRPLAY", "WIFI_GOOGLE", "E_ARC"])
async def test_other_providers_never_poll_or_present_roon_playback(
    hass, entry, track, source
):
    roon(track)
    track.status["input_source"] = source
    track.rpc.input_source.return_value = source
    await setup(hass, entry)
    assert player(hass, entry).state == "on"
    assert PLAYBACK not in [c.args[0] for c in track.client.async_read.await_args_list]


async def test_playback_expires_and_diagnostics_do_not_refresh_it(hass, entry, track):
    roon(track)
    coordinator = await setup(hass, entry)
    assert player(hass, entry).state == "playing"
    record = coordinator.state.resolve("media_playback_state")
    assert record.ttl == 15.0
    track.now[0] += 16
    await dump(hass, data={"hrefs": [PLAYBACK]})
    coordinator.state.merge(
        "rpc", {"power": "on", "input_source": "WIFI", "sound_from_detail_name": "Roon"}
    )
    coordinator.publish()
    assert player(hass, entry).state == "on"
    assert coordinator.state.value("media_playback_state") is None


async def test_late_playback_after_provider_roundtrip_cannot_restore_state(
    hass, entry, track
):
    roon(track)
    coordinator = await setup(hass, entry)
    started, release = asyncio.Event(), asyncio.Event()
    original = track.client.async_read.side_effect

    async def delayed(href):
        if href == PLAYBACK:
            started.set()
            await release.wait()
        return await original(href)

    track.client.async_read.side_effect = delayed
    task = asyncio.create_task(refresh(hass, entry))
    try:
        await asyncio.wait_for(started.wait(), 2)
        coordinator.receive("rpc", {"sound_from_detail_name": "AirPlay"})
        assert player(hass, entry).state == "on"
        coordinator.receive("rpc", {"sound_from_detail_name": "Roon"})
        release.set()
        await task
        assert player(hass, entry).state == "on"
        assert coordinator.state.value("media_playback_state") is None
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_off_and_transport_loss_drop_playback_immediately(hass, entry, track):
    roon(track)
    coordinator = await setup(hass, entry)
    assert player(hass, entry).state == "playing"
    coordinator.transport_changed("ocf", False)
    assert player(hass, entry).state == "on"
    coordinator.transport_changed("ocf", True)
    assert player(hass, entry).state == "on"
    await refresh(hass, entry)
    assert player(hass, entry).state == "playing"
    coordinator.receive("rpc", {"power": "off"})
    assert player(hass, entry).state == "off"
    assert coordinator.state.value("media_playback_state") is None


async def test_slow_playback_keeps_rpc_fast_and_cancel_revokes_media(
    hass, entry, track
):
    roon(track)
    coordinator = await setup(hass, entry)
    started = asyncio.Event()
    original = track.client.async_read.side_effect

    async def delayed(href):
        if href == PLAYBACK:
            started.set()
            await asyncio.Event().wait()
        return await original(href)

    track.client.async_read.side_effect = delayed
    coordinator._next_media = 0
    coordinator._schedule_ocf()
    await asyncio.wait_for(started.wait(), 2)
    track.now[0] += 2
    track.rpc.volume.return_value = 9
    await asyncio.wait_for(coordinator.async_refresh(), 2)
    assert entry.runtime_data.device.volume_level == 0.09
    await coordinator.async_detach_ocf()
    assert player(hass, entry).state == "on"
    assert coordinator.state.value("media_playback_state") is None


async def test_successful_media_sweep_does_not_flicker_through_on(hass, entry, track):
    current = roon(track)
    coordinator = await setup(hass, entry)
    observed = []
    remove = coordinator.async_add_listener(
        lambda: observed.append(player(hass, entry).state)
    )
    try:
        for status in ("PLAYING", "PAUSED", "PAUSED", "PLAYING"):
            current["status"] = status
            await refresh(hass, entry)
        assert observed
        assert "on" not in observed
    finally:
        remove()


async def test_roon_uses_existing_media_cadence_without_postponing_audio(
    hass, entry, track
):
    roon(track)
    coordinator = await setup(hass, entry)
    audio_due = coordinator._next_ocf
    track.client.async_read.reset_mock()
    track.now[0] += 2
    await coordinator.async_refresh()
    await coordinator._async_wait_ocf_poll()
    track.client.async_read.assert_not_awaited()
    track.now[0] += 4
    await coordinator.async_refresh()
    await coordinator._async_wait_ocf_poll()
    assert [c.args[0] for c in track.client.async_read.await_args_list] == [
        TRACK,
        PLAYBACK,
    ]
    assert coordinator._next_ocf == audio_due


async def test_rpc_loss_and_pending_source_command_revoke_playback(hass, entry, track):
    roon(track)
    coordinator = await setup(hass, entry)
    assert player(hass, entry).state == "playing"
    coordinator.transport_changed("rpc", False)
    assert coordinator.media_playback_state is None
    coordinator.transport_changed("rpc", True)
    assert coordinator.media_playback_state is None
    await refresh(hass, entry)
    assert player(hass, entry).state == "playing"
    coordinator.state.begin_write({"input_source"}, source="rpc")
    coordinator.publish(force=True)
    assert player(hass, entry).state == "on"
    assert coordinator.media_playback_state is None


async def test_resource_local_text_failure_does_not_suppress_valid_playback(
    hass, entry, track
):
    current = roon(track)
    await setup(hass, entry)
    original = track.client.async_read.side_effect

    async def read(href):
        if href == TRACK:
            raise OcfError("permission")
        return await original(href)

    current["status"] = "PAUSED"
    track.client.async_read.side_effect = read
    await refresh(hass, entry)
    assert player(hass, entry).state == "paused"
    assert_text(hass, entry, (None, None, None))


async def test_queued_command_runs_between_text_and_playback_reads(hass, entry, track):
    roon(track)
    coordinator = await setup(hass, entry)
    started, release = asyncio.Event(), asyncio.Event()
    order = []
    original = track.client.async_read.side_effect

    async def read(href):
        if href == TRACK:
            started.set()
            await release.wait()
        if href == PLAYBACK:
            order.append("playback")
        return await original(href)

    async def command():
        async with coordinator._write_lock:
            order.append("command")

    track.client.async_read.side_effect = read
    coordinator._next_media = 0
    coordinator._schedule_ocf()
    queued = None
    try:
        await asyncio.wait_for(started.wait(), 2)
        queued = asyncio.create_task(command())
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(queued, 2)
        await coordinator._async_wait_ocf_poll()
        assert order == ["command", "playback"]
    finally:
        release.set()
        if queued is not None:
            if not queued.done():
                queued.cancel()
            await asyncio.gather(queued, return_exceptions=True)
