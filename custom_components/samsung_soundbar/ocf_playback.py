"""Confirmed native Roon playback observations, not device power or commands."""

PLAYBACK_HREF = "/sec/networkaudio/playback"
PLAYBACK_FIELD = "media_playback_state"
MEDIA_PLAYBACK_FIELDS = frozenset({PLAYBACK_FIELD})


def project_playback_state(payload: dict) -> dict[str, str]:
    """Reject ambiguous STOPPED and anything outside the verified wire enums."""
    if type(payload) is not dict:
        return {}
    status = payload.get("x.com.samsung.networkaudio.status")
    if type(status) is not str:
        return {}
    value = {"PLAYING": "playing", "PAUSED": "paused"}.get(status)
    return {PLAYBACK_FIELD: value} if value is not None else {}
