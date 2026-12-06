"""Build device metadata from verified local properties only."""

from __future__ import annotations

from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.typing import Undefined

from .api_extension.SoundbarDevice import SoundbarDevice
from .const import DOMAIN


def build_device_info(device: SoundbarDevice) -> DeviceInfo:
    """Omit unknown metadata so existing registry values survive partial reads."""
    return DeviceInfo(
        identifiers={(DOMAIN, device.device_id)},
        name=device.device_name,
        configuration_url=None,
        manufacturer=_clean(device.manufacturer) or Undefined,
        model=_normalize_model(device.model) or Undefined,
        sw_version=_clean(device.firmware_version) or Undefined,
        suggested_area=_clean(device.suggested_area) or Undefined,
    )


def _clean(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or cleaned.upper() in {"NONE", "NULL", "UNKNOWN"}:
        return None
    return cleaned


def _normalize_model(value: Any) -> str | None:
    model = _clean(value)
    return _clean(model.split("|", maxsplit=1)[0]) if model else None
