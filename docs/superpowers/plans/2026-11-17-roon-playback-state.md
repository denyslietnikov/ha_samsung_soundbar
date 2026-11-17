# Native Roon Playback State

## Design

Implement the requested next roadmap step: display playing/paused for native
Roon only, using the verified exact OCF PLAYING/PAUSED enums. RPC power remains
on/off for every device control; only the media player presentation is refined.
AirPlay STOPPED is ambiguous, so AirPlay/Cast/TV and unsupported statuses retain
RPC on/off. No playback commands, new entities/features, timeline or artwork.

Reuse the owned 5s media sweep and existing 15s TTL/source-generation guard.
Read /sec/networkaudio/playback only in a fresh validated Q800F Roon context.
Publish text and playback together; resource-local failures clear only their
fields unless the transport/context is lost. Release/reacquire the shared queue
between GETs so pending commands do not wait for two reads, and recheck context
before each read. Diagnostics never populate runtime media.
Source/off/outage/forget/cancellation and delayed responses revoke playback with
text. No second polling task, credential storage or device writes.

## Implementation

- [x] Add failing pure parser, state/coordinator and real HA presentation tests.
- [x] Add the exact enum projector and OCF-owned ephemeral playback field.
- [x] Read playback in the existing Roon media sweep and present it only while
  RPC power is on and its source context is fresh. Keep device.state unchanged.
- [x] Verify invalid/missing/error responses, TTL, provider round trips, off,
  cancellation, slow GET, diagnostics isolation and unchanged supported features.
- [x] Run unit and HA suites, HA network blocked, lint/format and update roadmap.
  Verified 379 unit tests and 351 HA tests. Installed HA field-test remains open.

## Hardware Evidence

2026-11-17: Roon playing/resume -> PLAYING/play; pause -> PAUSED/pause.
Pause at 4:00/4:46 produces OCF position0/duration0. After seek/resume OCF
position573 then420 despite forward playback, so no timeline is exposed.
Installed HA field-test of the new display remains separate from offline tests.
