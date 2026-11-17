"""One polling and command owner for RPC and optional local OCF."""

import asyncio
import logging
from datetime import timedelta
from functools import wraps
from time import monotonic

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import Event
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .local_ocf import OcfError
from .local_rpc import LocalRpcError
from .ocf_credentials import async_complete
from .ocf_media import MEDIA_HREFS, project_media_diagnostic
from .ocf_playback import PLAYBACK_FIELD, PLAYBACK_HREF, project_playback_state
from .ocf_profiles import Q800F_WOOFER
from .ocf_state import (
    DIAGNOSTIC_HREFS,
    OCF_FIELDS,
    POLL_HREFS,
    RESOURCE_FIELDS,
    project_ocf,
)
from .ocf_track import (
    MEDIA_POLL_INTERVAL,
    MEDIA_TEXT_FIELDS,
    TRACK_HREF,
    project_track_text,
)
from .state import MEDIA_CONTEXT, STREAM_MEDIA_FIELDS, SoundbarState, StateSnapshot

LOGGER = logging.getLogger(__name__)
LOCAL_INTERVAL = timedelta(seconds=2)
FULL_LOCAL_INTERVAL = 60.0
OCF_INTERVAL = 30.0


class _OcfFieldsUnavailable(OcfError):
    """A successful GET omitted required observations, not the whole resource."""


def coordinated_command(expected=None, *, read_fields=()):
    """Route existing device commands through the entry's transaction queue."""

    def decorate(method):
        @wraps(method)
        async def wrapped(device, *args, **kwargs):
            coordinator = device.coordinator
            if coordinator is None or coordinator.in_command:
                return await method(device, *args, **kwargs)
            values = expected(device, *args, **kwargs) if expected else {}
            return await coordinator.async_write(
                lambda: method(device, *args, **kwargs),
                values,
                read_fields=read_fields,
            )

        return wrapped

    return decorate


class SoundbarCoordinator(DataUpdateCoordinator[StateSnapshot]):
    def __init__(self, hass, entry, device, *, clock=monotonic):
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=f"Soundbar {device.device_name}",
            update_interval=LOCAL_INTERVAL,
            always_update=False,
        )
        self.device = device
        self.state = SoundbarState(local=device.local_rpc_enabled, clock=clock)
        self._clock = clock
        self._poll_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._command_task = None
        self._next_full_local = 0.0
        self._batching = False
        self._last_cycle_finished = float("-inf")
        self._force_refresh = False
        self.ocf = None
        self._ocf_task = None
        self._ocf_starting = False
        self._ocf_detach_task = None
        self._ocf_detaching = False
        self._next_ocf = 0.0
        self._next_media = 0.0
        self._ocf_resources = {}
        self._shutdown_task = None
        self._unsub_stop = None
        device.coordinator = self

    @property
    def in_command(self):
        return self._command_task is asyncio.current_task()

    def publish(self, *, force=False):
        if (
            any(key in self.state.records["ocf"] for key in STREAM_MEDIA_FIELDS)
            and not self._media_text_allowed()
        ):
            self.state.clear_media()
        if (force or not self._batching) and not self._shutdown_requested:
            snapshot = self.state.snapshot()
            if snapshot != self.data or not self.last_update_success:
                self.async_set_updated_data(snapshot)

    def receive(self, source, values, *, observed_at=None):
        context = self.state.media_context()
        self.state.merge(source, values, observed_at=observed_at)
        if context != self.state.media_context():
            self._next_media = 0.0
            if self.state.media_context() is not None:
                self._schedule_ocf()
        self.publish()

    def transport_changed(self, source, available):
        source = "rpc" if source == "local" else source
        if source not in self.state.transport_available:
            raise ValueError("Unknown local transport")
        self.state.transport_available[source] = available
        if not available:
            self.state.clear_media()
            self._next_media = 0.0
        self.publish()

    async def _async_update_data(self):
        requested_at = monotonic()
        async with self._poll_lock:
            if requested_at <= self._last_cycle_finished and not self._force_refresh:
                return self.state.snapshot()
            self._batching = True
            try:
                if self._force_refresh:
                    self._next_full_local = self._next_ocf = self._next_media = 0.0
                    self._force_refresh = False
                now = self._clock()
                self._schedule_ocf()
                if self.device.local_rpc_enabled:
                    if now >= self._next_full_local:
                        await self.device.update_local_status(min_age=None)
                        if self.device.local_last_error is None:
                            self._next_full_local = self._clock() + FULL_LOCAL_INTERVAL
                    else:
                        await self.device.update_local_input_source(min_age=None)
                return self.state.snapshot()
            finally:
                self._batching = False
                self._last_cycle_finished = monotonic()

    async def async_refresh_all(self):
        """Refresh configured tiers and await the shared OCF diagnostic sweep."""
        self._force_refresh = True
        await self.async_refresh()
        await self._async_wait_ocf_poll()
        # A text-only task may have been running when the full refresh was requested.
        if self._clock() >= self._next_ocf:
            self._schedule_ocf()
            await self._async_wait_ocf_poll()

    async def _async_wait_ocf_poll(self):
        task = self._ocf_task
        if task is not None:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if not task.cancelled() or asyncio.current_task().cancelling():
                    raise

    def configure_ocf(self, client):
        """Attach the optional transport to this coordinator, never per entity."""
        if (
            self._ocf_detaching
            or self._shutdown_requested
            or self.ocf is not None
            and client is not self.ocf
        ):
            raise RuntimeError("Await async_detach_ocf() before replacing the client")
        self._ocf_detach_task = None
        self.ocf = client
        if client is not None and self._unsub_stop is None:
            self._unsub_stop = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STOP, self._async_handle_stop
            )
            self.config_entry.async_on_unload(self._remove_stop_listener)
        self.state.use_ocf = client is not None and self.device.ocf_enabled
        self._next_ocf = 0.0
        self._next_media = 0.0
        self._schedule_ocf()

    async def async_detach_ocf(self):
        """Drain OCF transactions and close once, despite caller cancellation."""
        if self._ocf_detach_task is None:
            self._ocf_detaching = True
            self._ocf_detach_task = self.hass.async_create_task(
                self._async_detach_ocf(), "soundbar_ocf_detach"
            )
        _, cancelled = await async_complete(self._ocf_detach_task)
        if cancelled:
            raise asyncio.CancelledError

    async def _async_detach_ocf(self):
        try:
            # Polling can own the write lock, so cancel and drain it before locking.
            if self._ocf_task is not None:
                if not self._ocf_task.done():
                    self._ocf_task.cancel()
                try:
                    await self._ocf_task
                except asyncio.CancelledError:
                    pass
            async with self._write_lock, self._poll_lock:
                client = self.ocf
                self.ocf = None
                self.state.use_ocf = False
                self.state.transport_available["ocf"] = False
                self.state.invalidate("ocf", OCF_FIELDS)
                self.state.ocf_unavailable_fields.clear()
                self._ocf_resources.clear()
            # No transaction retains the client; closing must not block RPC.
            if client is not None:
                await client.async_close()
        finally:
            self._ocf_detaching = False
            self.publish()

    def _schedule_ocf(self):
        if (
            not self.state.use_ocf
            or self._ocf_starting
            or self._ocf_detaching
            or self._shutdown_requested
            or self._clock() < self._next_ocf
            and not (self._clock() >= self._next_media and self._media_text_allowed())
            or self._ocf_task is not None
            and not self._ocf_task.done()
        ):
            return
        # The owned task avoids making optional DTLS timeouts block the 2s RPC tier.
        # HA starts tasks eagerly: receive() may reenter before assignment finishes.
        self._ocf_starting = True
        try:
            self._ocf_task = self.hass.async_create_task(self._poll_ocf())
        finally:
            self._ocf_starting = False

    async def _poll_ocf(self):
        audio_due = self._clock() >= self._next_ocf
        try:
            for href in POLL_HREFS if audio_due else ():
                async with self._write_lock:
                    if self._shutdown_requested or self._ocf_detaching:
                        return
                    kind = await self._read_ocf(href)
                if kind in {"auth", "identity", "transport", "backoff", "closed"}:
                    return
            if self._clock() >= self._next_media and self._media_text_allowed():
                await self._read_track_text()
        except asyncio.CancelledError:
            self.state.clear_media()
            self.publish(force=True)
            raise
        finally:
            if audio_due:
                self._next_ocf = self._clock() + OCF_INTERVAL
            self.publish()

    def _media_text_allowed(self):
        return bool(
            not self._shutdown_requested
            and not self._ocf_detaching
            and self.device.ocf_enabled
            and self.state.media_context() is not None
            and self.ocf is not None
            and self.ocf.available is True
            and self.ocf.validated is True
            and (
                self.device.model == Q800F_WOOFER.model
                or self.device.local_identifier == Q800F_WOOFER.rpc_identifier
            )
        )

    def media_text_value(self, field):
        """Only normal HA media attributes may consume these private text fields."""
        if field not in MEDIA_TEXT_FIELDS or not self._media_text_allowed():
            return None
        return self.state.value(field)

    @property
    def media_playback_state(self) -> str | None:
        """Refine HA presentation only; RPC still owns device.state/power."""
        if not self._media_text_allowed():
            return None
        return self.state.value(PLAYBACK_FIELD)

    async def _read_track_text(self):
        client = self.ocf
        context = self.state.media_context()
        observed_at = self._clock()
        self._next_media = observed_at + MEDIA_POLL_INTERVAL
        values = {}
        reads = [(TRACK_HREF, project_track_text)]
        if self.state.value("sound_from_detail_name") == "Roon":
            reads.append((PLAYBACK_HREF, project_playback_state))
        try:
            for href, project in reads:
                # Let queued commands run between independent GETs, then recheck
                # the context before issuing any more reads for this stream.
                async with self._write_lock:
                    if (
                        client is not self.ocf
                        or context != self.state.media_context()
                        or not self._media_text_allowed()
                    ):
                        self.state.clear_media()
                        return
                    try:
                        payload = await client.async_read(href)
                        values.update(project(payload))
                    except (OcfError, ValueError):
                        # Resource-local failure must not hide another valid
                        # media field; transport loss revokes the whole context.
                        self.transport_changed("ocf", client.available is True)
        except asyncio.CancelledError:
            self.state.clear_media()
            raise
        if (
            client is not self.ocf
            or context != self.state.media_context()
            or not self._media_text_allowed()
        ):
            self.state.clear_media()
            return
        # Publish one stream snapshot; failed/omitted fields cannot linger or flicker.
        self.state.clear_media()
        self.receive("ocf", values, observed_at=observed_at)

    async def _read_ocf(self, href):
        observed_at = self._clock()
        try:
            payload = await self.ocf.async_read(href)
            if not isinstance(payload, dict):
                raise OcfError("malformed")
            projection = project_ocf(href, payload)
        except OcfError as error:
            self._ocf_failed(href, error.kind)
            return error.kind
        if projection.supported is False:
            self.state.invalidate("ocf", RESOURCE_FIELDS[href])
            self.state.ocf_unavailable_fields.update(RESOURCE_FIELDS[href])
        else:
            self.state.ocf_unavailable_fields.difference_update(RESOURCE_FIELDS[href])
        self.state.invalidate("ocf", projection.invalidated)
        self.state.ocf_unavailable_fields.update(projection.invalidated)
        self._ocf_resources[href] = {
            "last_error": None,
            "supported": projection.supported,
        }
        self.state.transport_available["ocf"] = bool(self.ocf.available)
        self.receive("ocf", projection.values, observed_at=observed_at)
        return None

    def _ocf_failed(self, href, kind):
        self._ocf_resources[href] = {"last_error": kind, "supported": None}
        self.state.ocf_unavailable_fields.update(RESOURCE_FIELDS[href])
        self.transport_changed("ocf", self.ocf is not None and bool(self.ocf.available))

    async def async_ocf_snapshot(self, hrefs=POLL_HREFS):
        """Opt-in fixed GETs; media recon never enters shared state or polling."""
        hrefs = tuple(hrefs)
        if len(hrefs) > len(DIAGNOSTIC_HREFS) or any(
            href not in DIAGNOSTIC_HREFS for href in hrefs
        ):
            raise OcfError("unverified")
        media = {
            href: {"last_error": "not_read", "fields": {}}
            for href in dict.fromkeys(hrefs)
            if href in MEDIA_HREFS
        }
        blocker = self._media_read_blocker()
        if blocker is not None:
            for status in media.values():
                status["last_error"] = blocker
        if (
            hrefs
            and self.ocf is not None
            and self.state.use_ocf
            and not self._ocf_detaching
        ):
            # Join the current sweep, then serialize explicitly requested reads.
            if self._ocf_task is not None and not self._ocf_task.done():
                await self._async_wait_ocf_poll()
            for href in dict.fromkeys(hrefs):
                # Release between resources so queued commands/forget can proceed.
                async with self._write_lock:
                    if (
                        self._shutdown_requested
                        or self._ocf_detaching
                        or self.ocf is None
                        or not self.state.use_ocf
                    ):
                        for status in media.values():
                            if status["last_error"] == "not_read":
                                status["last_error"] = (
                                    self._media_read_blocker() or "closed"
                                )
                        break
                    if href in media:
                        status = await self._read_media_diagnostic(href)
                        media[href] = status
                        kind = status["last_error"]
                    else:
                        kind = await self._read_ocf(href)
                    if kind in {"auth", "identity", "transport", "backoff", "closed"}:
                        break
        result = self.ocf_diagnostics()
        if media:
            result["media"] = {
                "read_only": True,
                "controls_verified": False,
                "units_verified": False,
                "resources": media,
            }
        return result

    def _media_read_blocker(self):
        if self._shutdown_requested or self._ocf_detaching:
            return "closed"
        if not self.device.ocf_enabled:
            return "disabled"
        if self.ocf is None:
            return "not_configured"
        if not self.state.use_ocf:
            return "disabled"
        return None

    async def _read_media_diagnostic(self, href):
        try:
            payload = await self.ocf.async_read(href)
            projection = project_media_diagnostic(href, payload)
        except (OcfError, ValueError) as error:
            self.transport_changed(
                "ocf", self.ocf is not None and bool(self.ocf.available)
            )
            return {
                "last_error": error.kind
                if isinstance(error, OcfError)
                else "malformed",
                "fields": {},
            }
        self.transport_changed("ocf", self.ocf is not None and bool(self.ocf.available))
        return {
            "last_error": None,
            "observed_at": dt_util.utcnow().isoformat(),
            **projection,
        }

    def ocf_diagnostics(self):
        now = self._clock()
        records = self.state.records["ocf"]
        return {
            "configured": self.ocf is not None,
            "transport": self.ocf.diagnostics() if self.ocf is not None else {},
            "resources": {
                href: {
                    **status,
                    "available": any(
                        self.ocf_field_available(key) for key in RESOURCE_FIELDS[href]
                    ),
                }
                for href, status in self._ocf_resources.items()
            },
            "values": {
                key: record.value
                for key, record in records.items()
                if key in OCF_FIELDS - MEDIA_TEXT_FIELDS and record.fresh(now)
            },
            "fields": {
                key: value
                for key, value in self.state.diagnostics().items()
                if key in OCF_FIELDS
            },
        }

    def ocf_field_available(self, key):
        if self.ocf is None or not self.state.use_ocf or not self.ocf.available:
            return False
        href = next(
            (href for href, fields in RESOURCE_FIELDS.items() if key in fields), None
        )
        status = self._ocf_resources.get(href, {})
        record = self.state.records["ocf"].get(key)
        return (
            status.get("last_error") is None
            and status.get("supported") is not False
            and record is not None
            and record.fresh(self._clock())
        )

    async def _read_required_ocf_fields(self, href, fields):
        before = {key: self.state.records["ocf"].get(key) for key in fields}
        error = await self._read_ocf(href)
        if error is not None:
            raise OcfError(error)
        missing = tuple(
            key
            for key in fields
            if self.state.records["ocf"].get(key) is None
            or self.state.records["ocf"].get(key) is before[key]
        )
        if missing:
            self.state.invalidate("ocf", missing)
            self.state.ocf_unavailable_fields.update(missing)
            raise _OcfFieldsUnavailable("malformed")

    async def async_write_ocf(
        self,
        href,
        payload,
        *,
        woofer_profile=None,
        switch_profile=None,
        tone_profile=None,
        eq_profile=None,
        setting_profile=None,
        guard=None,
        required_fields=(),
        context_fields=(),
        rpc_fields=(),
    ):
        """Internal verified-route command; never an arbitrary public POST action."""
        if self._ocf_detaching or self._shutdown_requested:
            raise OcfError("closed")
        if self.ocf is None or not self.state.use_ocf or href not in RESOURCE_FIELDS:
            raise OcfError("unverified")
        if not set(rpc_fields) <= {"power", "sound_mode"}:
            raise OcfError("unverified")
        if len(context_fields) > len(RESOURCE_FIELDS) or any(
            resource not in RESOURCE_FIELDS
            or not set(fields) <= RESOURCE_FIELDS[resource]
            for resource, fields in context_fields
        ):
            raise OcfError("unverified")
        async with self._write_lock, self._poll_lock:
            if (
                self._shutdown_requested
                or self._ocf_detaching
                or self.ocf is None
                or not self.state.use_ocf
            ):
                raise OcfError("closed")
            try:
                if guard is not None:
                    for resource, fields in context_fields:
                        await self._read_required_ocf_fields(resource, fields)
                    await self._read_required_ocf_fields(href, required_fields)
                    if rpc_fields:
                        before = {
                            key: self.state.records["rpc"].get(key)
                            for key in rpc_fields
                        }
                        try:
                            await self.device.read_local_fields(set(rpc_fields))
                        except LocalRpcError:
                            raise OcfError("transport") from None
                        if any(
                            self.state.records["rpc"].get(key) is None
                            or self.state.records["rpc"].get(key) is before[key]
                            for key in rpc_fields
                        ):
                            raise OcfError("malformed")
                    guard()
                if setting_profile is not None:
                    from .ocf_level_profiles import valid_level_payload

                    if not valid_level_payload(setting_profile, href, payload) or any(
                        item is not None
                        for item in (
                            woofer_profile,
                            switch_profile,
                            tone_profile,
                            eq_profile,
                        )
                    ):
                        raise OcfError("unverified")
                    value = payload[setting_profile.property]
                    if setting_profile.wire_name is not None:
                        value = value[0]["value"]
                    # A minimal channel patch has no support/schema observations.
                    self.state.begin_write({setting_profile.field: value}, source="ocf")
                elif isinstance(payload, dict):
                    self.state.begin_write(
                        project_ocf(href, payload).values, source="ocf"
                    )
                if setting_profile is not None:
                    result = await self.ocf.async_write(
                        href, payload, setting_profile=setting_profile
                    )
                elif eq_profile is not None:
                    result = await self.ocf.async_write(
                        href, payload, eq_profile=eq_profile
                    )
                elif tone_profile is not None:
                    result = await self.ocf.async_write(
                        href, payload, tone_profile=tone_profile
                    )
                elif switch_profile is not None:
                    result = await self.ocf.async_write(
                        href, payload, switch_profile=switch_profile
                    )
                elif woofer_profile is None:
                    result = await self.ocf.async_write(href, payload)
                else:
                    result = await self.ocf.async_write(
                        href, payload, woofer_profile=woofer_profile
                    )
                # No optimistic success and no other-transport replay, even on timeout.
                if required_fields:
                    await self._read_required_ocf_fields(href, required_fields)
                else:
                    await self._read_ocf(href)
                return result
            except asyncio.CancelledError:
                self._ocf_failed(href, "transport")
                raise
            except _OcfFieldsUnavailable:
                raise
            except OcfError as error:
                self._ocf_failed(href, error.kind)
                raise
            finally:
                self.publish()

    async def async_shutdown(self):
        """Share one cancellation-safe cleanup across stop and entry unload."""
        if self._shutdown_task is None:
            self._shutdown_requested = True
            self._shutdown_task = self.hass.async_create_task(
                self._async_shutdown(), "soundbar_shutdown"
            )
        _, cancelled = await async_complete(self._shutdown_task)
        if cancelled:
            raise asyncio.CancelledError

    async def _async_handle_stop(self, _event: Event) -> None:
        # The one-shot bus listener has already removed itself.
        self._unsub_stop = None
        await self.async_shutdown()

    def _remove_stop_listener(self):
        if self._unsub_stop is not None:
            self._unsub_stop()
            self._unsub_stop = None

    async def _async_shutdown(self):
        await super().async_shutdown()
        self._remove_stop_listener()
        await self.async_detach_ocf()

    async def async_write(self, action, expected, *, read_fields=()):
        fields = set(expected) | set(read_fields)
        if not self.device.local_rpc_enabled or fields & OCF_FIELDS:
            raise LocalRpcError("RPC command requires locally owned fields")
        if "input_source" in fields:
            fields |= {"power", "sound_from_detail_name"}
        async with self._write_lock, self._poll_lock:
            if self._shutdown_requested:
                raise LocalRpcError("RPC coordinator is closed")
            self._command_task = asyncio.current_task()
            self._batching = True
            try:
                self.state.begin_write(fields, source="rpc")
                if fields & MEDIA_CONTEXT.keys():
                    # Clear published text before a context command can block on I/O.
                    self.publish(force=True)
                result = await action()
                self.state.expect(expected, source="rpc")
                if fields:
                    await self._read_after_write(fields)
                return result
            except asyncio.CancelledError:
                self.state.invalidate("rpc", fields)
                raise
            finally:
                self._command_task = None
                self._batching = False
                self.publish()

    async def _read_after_write(self, fields):
        if "input_source" in fields:
            fields |= {"power", "sound_from_detail_name"}
        try:
            await self.device.read_local_fields(fields)
        except LocalRpcError as err:
            self.transport_changed("local", False)
            LOGGER.debug("Local post-write readback failed: %s", err)

    def diagnostics(self):
        return {
            "fields": self.state.diagnostics(),
            "transports": dict(self.state.transport_available),
            "ocf": self.ocf_diagnostics(),
        }
