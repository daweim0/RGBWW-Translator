"""RGBWW-Translator: expose a WLED CCT strip as a color-temp light with an extended (red) range."""
from __future__ import annotations

import asyncio
import base64
import logging
from typing import Any

import aiohttp
import voluptuous as vol

import homeassistant.helpers.config_validation as cv
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    PLATFORM_SCHEMA,
    ColorMode,
    LightEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType

_LOGGER = logging.getLogger("RGBWW-Translator")

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=3)
RETRY_DELAYS = (0.25, 0.5, 1.0)  # backoff between attempts -> 4 attempts total
MAX_FAILED_POLLS = 3

PLATFORM_SCHEMA = PLATFORM_SCHEMA.extend({
    vol.Required("name"): cv.string,
    vol.Required("wled_endpoint"): cv.string,
    vol.Required("min_displayed_temp"): cv.positive_int,
    vol.Required("light_min_temp"): cv.positive_int,
    vol.Required("light_max_temp"): cv.positive_int,
})


async def async_setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    async_add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    async_add_entities(
        [
            FakeProxyLight(
                hass,
                config["name"],
                config["wled_endpoint"],
                config["min_displayed_temp"],
                config["light_min_temp"],
                config["light_max_temp"],
            )
        ],
        update_before_add=True,
    )


def _state_url(endpoint: str) -> str:
    """Normalize the configured endpoint (.../json, .../json/state or host) to .../json/state."""
    url = endpoint.rstrip("/")
    if url.endswith("/json/state"):
        return url
    if url.endswith("/json"):
        return url + "/state"
    return url + "/json/state"


class FakeProxyLight(LightEntity):
    _attr_should_poll = True
    _attr_supported_color_modes = {ColorMode.COLOR_TEMP}
    _attr_color_mode = ColorMode.COLOR_TEMP

    def __init__(self, hass, name, wled_endpoint, min_displayed_temp, light_min_temp, light_max_temp):
        self.hass = hass
        self._attr_name = name
        self._url = _state_url(wled_endpoint)
        self._min_displayed_temp = min_displayed_temp
        self._light_min_temp = light_min_temp
        self._light_max_temp = light_max_temp
        self._attr_min_color_temp_kelvin = min_displayed_temp
        self._attr_max_color_temp_kelvin = light_max_temp
        self._attr_unique_id = "rgbww_translator_" + base64.urlsafe_b64encode(
            wled_endpoint.encode()).decode()
        self._attr_is_on = False
        self._attr_brightness = 255
        self._attr_color_temp_kelvin = 3000
        self._failed_polls = 0
        self._lock = asyncio.Lock()
        self._pending: dict | None = None

    # ---------------- HTTP ----------------

    async def _request(self, method: str, payload: dict | None = None) -> dict:
        """HTTP request to WLED with a hard timeout and retries."""
        session = async_get_clientsession(self.hass)
        last_err: Exception | None = None
        for attempt, delay in enumerate((0.0, *RETRY_DELAYS)):
            if delay:
                await asyncio.sleep(delay)
            try:
                async with session.request(method, self._url, json=payload,
                                           timeout=REQUEST_TIMEOUT) as resp:
                    resp.raise_for_status()
                    return await resp.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                last_err = err
                _LOGGER.debug("%s %s attempt %d failed: %r", method, self._url, attempt + 1, err)
        raise HomeAssistantError(f"{self.name}: WLED unreachable at {self._url}: {last_err!r}")

    async def _send(self, payload: dict) -> dict | None:
        """POST payload. While a request is in flight only the newest queued payload is sent.

        Returns WLED's new state, or None if this payload was superseded by a newer one.
        """
        self._pending = payload
        async with self._lock:
            if self._pending is not payload:
                return None
            self._pending = None
            return await self._request("POST", {**payload, "v": True})

    # ---------------- state ----------------

    def _apply_wled_state(self, data: dict | None) -> None:
        if not data:
            return
        seg = (data.get("seg") or [{}])[0]
        self._attr_is_on = bool(data.get("on", False)) and bool(seg.get("on", True))

    async def async_update(self) -> None:
        try:
            data = await self._request("GET")
        except HomeAssistantError as err:
            self._failed_polls += 1
            if self._failed_polls >= MAX_FAILED_POLLS and self._attr_available:
                _LOGGER.warning("%s", err)
                self._attr_available = False
            return
        self._failed_polls = 0
        self._attr_available = True
        self._apply_wled_state(data)

    # ---------------- commands ----------------

    def _build_payload(self, brightness: int, color_temp: int) -> dict:
        if self._light_min_temp <= color_temp <= self._light_max_temp:
            payload = {"seg": [{"col": [[0, 0, 0, int(brightness)]],
                                "cct": int(map_value(color_temp, self._light_min_temp,
                                                     self._light_max_temp, 0, 255))}]}
        elif self._min_displayed_temp <= color_temp:
            alpha = map_value(color_temp, self._min_displayed_temp, self._light_min_temp, 0, 1)
            payload = {"seg": [{"col": [[int((1 - alpha) * brightness), 0, 0, int(alpha * brightness)]],
                                "cct": 0}]}
        else:
            payload = {"seg": [{"col": [[0, 0, 0, int(brightness)]], "cct": 255}]}
        payload["seg"][0]["on"] = True
        payload["on"] = True
        return payload

    async def async_turn_on(self, **kwargs: Any) -> None:
        brightness = kwargs.get(ATTR_BRIGHTNESS, self._attr_brightness) or 255
        color_temp = kwargs.get(ATTR_COLOR_TEMP_KELVIN, self._attr_color_temp_kelvin)
        # Remember the request even if superseded, so the newest command carries it forward.
        self._attr_brightness = brightness
        self._attr_color_temp_kelvin = color_temp
        data = await self._send(self._build_payload(brightness, color_temp))
        if data is None:
            return
        self._attr_is_on = True
        self._attr_available = True
        self._apply_wled_state(data)

    async def async_turn_off(self, **kwargs: Any) -> None:
        data = await self._send({"seg": [{"on": False, "col": [[0, 0, 0, 0]], "cct": 128}]})
        if data is None:
            return
        self._attr_is_on = False
        self._attr_available = True
        self._apply_wled_state(data)


def map_value(x, in_min, in_max, out_min, out_max):
    return (x - in_min) * (out_max - out_min) / (in_max - in_min) + out_min
