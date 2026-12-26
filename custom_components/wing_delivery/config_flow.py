"""Config and options flow for Wing Delivery."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import (
    CONF_HOST,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .const import (
    ALL_LABEL,
    CONF_EMAIL_INTERVAL,
    CONF_FOLDER,
    CONF_LIVE_INTERVAL,
    CONF_MATCH_DISTANCE,
    CONF_SCAN_INTERVAL,
    CONF_SENDER,
    CONF_ZONES,
    DEFAULT_EMAIL_INTERVAL,
    DEFAULT_FOLDER,
    DEFAULT_LIVE_INTERVAL,
    DEFAULT_MATCH_DISTANCE,
    DEFAULT_PORT,
    DEFAULT_SENDER,
    DOMAIN,
    ZONES_ALL,
)
from .providers.email_provider import EmailProvider, InvalidAuth
from .zones import list_zones, zone_labels


def _zone_selector(hass: HomeAssistant) -> SelectSelector:
    """Tick list of All addresses plus every zone that exists right now."""
    labels = zone_labels(list_zones(hass), (ALL_LABEL,))
    return SelectSelector(
        SelectSelectorConfig(
            options=[
                SelectOptionDict(value=ZONES_ALL, label=ALL_LABEL),
                *(
                    SelectOptionDict(value=zone_id, label=label)
                    for zone_id, label in labels.items()
                ),
            ],
            multiple=True,
            mode=SelectSelectorMode.LIST,
        )
    )


def _clean_zones(chosen: list[str]) -> list[str]:
    """All addresses wins over any zones ticked with it."""
    return [ZONES_ALL] if ZONES_ALL in chosen else chosen


def _user_schema(hass: HomeAssistant) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_HOST): str,
            vol.Required(CONF_PORT, default=DEFAULT_PORT): int,
            vol.Required(CONF_USERNAME): str,
            vol.Required(CONF_PASSWORD): str,
            vol.Required(CONF_FOLDER, default=DEFAULT_FOLDER): str,
            vol.Required(CONF_SENDER, default=DEFAULT_SENDER): str,
            vol.Required(
                CONF_EMAIL_INTERVAL, default=DEFAULT_EMAIL_INTERVAL
            ): int,
            vol.Required(
                CONF_LIVE_INTERVAL, default=DEFAULT_LIVE_INTERVAL
            ): int,
            vol.Required(CONF_ZONES, default=[ZONES_ALL]): _zone_selector(hass),
        }
    )


async def _async_validate(
    hass: HomeAssistant, data: Mapping[str, Any]
) -> dict[str, str]:
    """Try a real login with these settings; return form errors (empty = ok)."""
    provider = EmailProvider(
        host=data[CONF_HOST],
        port=data[CONF_PORT],
        username=data[CONF_USERNAME],
        password=data[CONF_PASSWORD],
        folder=data[CONF_FOLDER],
        sender=data[CONF_SENDER],
    )
    try:
        await hass.async_add_executor_job(provider.verify_login)
    except InvalidAuth:
        return {"base": "invalid_auth"}
    except Exception:  # noqa: BLE001 - any other IMAP/TLS failure
        return {"base": "cannot_connect"}
    return {}


class WingDeliveryConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the UI setup flow."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_USERNAME].lower())
            self._abort_if_unique_id_configured()
            data = dict(user_input)
            zones = _clean_zones(data.pop(CONF_ZONES))
            if zones:
                errors = await _async_validate(self.hass, data)
            else:
                errors = {CONF_ZONES: "no_zone"}
            if not errors:
                return self.async_create_entry(
                    title=data[CONF_USERNAME], data=data, options={CONF_ZONES: zones}
                )
        schema = _user_schema(self.hass)
        if user_input is not None:
            # Keep what was typed, except the password.
            schema = self.add_suggested_values_to_schema(
                schema,
                {k: v for k, v in user_input.items() if k != CONF_PASSWORD},
            )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start reauth after the mailbox rejected the stored password."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for a new password and check it before saving."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**entry.data, CONF_PASSWORD: user_input[CONF_PASSWORD]}
            errors = await _async_validate(self.hass, data)
            if not errors:
                return self.async_update_reload_and_abort(entry, data=data)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            description_placeholders={"username": entry.data[CONF_USERNAME]},
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ConfigEntry,
    ) -> "WingDeliveryOptionsFlow":
        return WingDeliveryOptionsFlow(config_entry)


class WingDeliveryOptionsFlow(OptionsFlow):
    """Change which addresses are tracked and how often to poll."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        self._entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            zones = _clean_zones(user_input[CONF_ZONES])
            if zones:
                return self.async_create_entry(
                    title="", data={**user_input, CONF_ZONES: zones}
                )
            errors[CONF_ZONES] = "no_zone"
        data = self._entry.data
        opts = self._entry.options
        email_default = opts.get(
            CONF_EMAIL_INTERVAL,
            data.get(
                CONF_EMAIL_INTERVAL,
                data.get(CONF_SCAN_INTERVAL, DEFAULT_EMAIL_INTERVAL),
            ),
        )
        live_default = opts.get(
            CONF_LIVE_INTERVAL, data.get(CONF_LIVE_INTERVAL, DEFAULT_LIVE_INTERVAL)
        )
        # A chosen zone that has since been removed can't be offered again.
        existing = {zone.entity_id for zone in list_zones(self.hass)} | {ZONES_ALL}
        zones_default = [
            zone for zone in opts.get(CONF_ZONES) or [ZONES_ALL] if zone in existing
        ]
        return self.async_show_form(
            step_id="init",
            errors=errors,
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_ZONES, default=zones_default
                    ): _zone_selector(self.hass),
                    vol.Required(
                        CONF_MATCH_DISTANCE,
                        default=opts.get(CONF_MATCH_DISTANCE, DEFAULT_MATCH_DISTANCE),
                    ): vol.All(int, vol.Range(min=10, max=5000)),
                    vol.Required(
                        CONF_EMAIL_INTERVAL, default=email_default
                    ): int,
                    vol.Required(
                        CONF_LIVE_INTERVAL, default=live_default
                    ): int,
                }
            ),
        )
