"""Config flow: one hub entry, one subentry per notification."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import callback
from homeassistant.exceptions import TemplateError
from homeassistant.helpers.selector import (
    BooleanSelector,
    DeviceSelector,
    DeviceSelectorConfig,
    DurationSelector,
    DurationSelectorConfig,
    IconSelector,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
)
from homeassistant.helpers.template import Template

from .const import (
    CONF_AUTO_CLEAR_AFTER,
    CONF_AUTO_CLEAR_DEFAULTS,
    CONF_ICON,
    CONF_MESSAGE,
    CONF_MOBILE_DEVICES,
    CONF_MOBILE_HOME_ONLY,
    CONF_MOBILE_MIN_SEVERITY,
    CONF_NOTIFY_MOBILE,
    CONF_PERSISTENT_NOTIFICATION,
    CONF_SEVERITY,
    CONF_TITLE,
    DEFAULT_HUB_OPTIONS,
    DOMAIN,
    SEVERITIES,
    SEVERITY_INFO,
    SUBENTRY_NOTIFICATION,
)

NOTIFICATION_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_NAME): TextSelector(),
        vol.Required(CONF_SEVERITY, default=SEVERITY_INFO): SelectSelector(
            SelectSelectorConfig(
                options=SEVERITIES,
                mode=SelectSelectorMode.LIST,
                translation_key="severity",
            )
        ),
        vol.Optional(CONF_TITLE): TextSelector(),
        vol.Required(CONF_MESSAGE): TextSelector(TextSelectorConfig(multiline=True)),
        vol.Optional(CONF_ICON): IconSelector(),
        vol.Optional(CONF_AUTO_CLEAR_AFTER): DurationSelector(
            DurationSelectorConfig(enable_day=True)
        ),
        vol.Required(CONF_PERSISTENT_NOTIFICATION, default=False): BooleanSelector(),
        vol.Required(CONF_NOTIFY_MOBILE, default=True): BooleanSelector(),
    }
)

HUB_SCHEMA = vol.Schema(
    {
        **{
            vol.Optional(key): DurationSelector(DurationSelectorConfig(enable_day=True))
            for key in CONF_AUTO_CLEAR_DEFAULTS.values()
        },
        vol.Optional(CONF_MOBILE_DEVICES): DeviceSelector(
            DeviceSelectorConfig(integration="mobile_app", multiple=True)
        ),
        vol.Optional(CONF_MOBILE_MIN_SEVERITY, default=SEVERITY_INFO): SelectSelector(
            SelectSelectorConfig(
                options=SEVERITIES,
                mode=SelectSelectorMode.DROPDOWN,
                translation_key="severity",
            )
        ),
        vol.Optional(CONF_MOBILE_HOME_ONLY, default=False): BooleanSelector(),
    }
)


def _hub_options(user_input: dict[str, Any]) -> dict[str, Any]:
    """Keep only non-zero durations (a missing key means "never") and phones."""
    options: dict[str, Any] = {
        key: value
        for key, value in user_input.items()
        if key in CONF_AUTO_CLEAR_DEFAULTS.values()
        and isinstance(value, dict)
        and any(value.values())
    }
    if devices := user_input.get(CONF_MOBILE_DEVICES):
        options[CONF_MOBILE_DEVICES] = list(devices)
        options[CONF_MOBILE_MIN_SEVERITY] = user_input.get(
            CONF_MOBILE_MIN_SEVERITY, SEVERITY_INFO
        )
        if user_input.get(CONF_MOBILE_HOME_ONLY):
            options[CONF_MOBILE_HOME_ONLY] = True
    return options


def _notification_entry(user_input: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Extract trimmed title and cleaned subentry data from form input."""
    data = dict(user_input)
    name = data.pop(CONF_NAME).strip()
    for key in (CONF_TITLE, CONF_ICON):
        if key in data and not (data[key] or "").strip():
            data.pop(key)
    return name, data


class ClearableNotificationsConfigFlow(ConfigFlow, domain=DOMAIN):
    """Create the single notifications hub."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Create the hub and pick per-severity auto-clear defaults."""
        if user_input is not None:
            return self.async_create_entry(
                title="Notifications", data={}, options=_hub_options(user_input)
            )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                HUB_SCHEMA, DEFAULT_HUB_OPTIONS
            ),
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Hub options: auto-clear defaults per severity."""
        return HubOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Notifications are managed as subentries of the hub."""
        return {SUBENTRY_NOTIFICATION: NotificationSubentryFlow}


class HubOptionsFlow(OptionsFlow):
    """Change the per-severity auto-clear defaults."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show and store the defaults."""
        if user_input is not None:
            return self.async_create_entry(data=_hub_options(user_input))
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                HUB_SCHEMA, self.config_entry.options
            ),
        )


class NotificationSubentryFlow(ConfigSubentryFlow):
    """Add or edit a notification."""

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Add a new notification."""
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = self._validate(user_input)
            if not errors:
                title, data = _notification_entry(user_input)
                return self.async_create_entry(title=title, data=data)
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                NOTIFICATION_SCHEMA, user_input if user_input is not None else {}
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Edit an existing notification."""
        subentry = self._get_reconfigure_subentry()
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = self._validate(user_input)
            if not errors:
                title, data = _notification_entry(user_input)
                return self.async_update_and_abort(
                    self._get_entry(), subentry, title=title, data=data
                )
        suggested = (
            user_input
            if user_input is not None
            else {CONF_NAME: subentry.title, **subentry.data}
        )
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(NOTIFICATION_SCHEMA, suggested),
            errors=errors,
            description_placeholders={"name": subentry.title},
        )

    def _validate(self, user_input: dict[str, Any]) -> dict[str, str]:
        errors: dict[str, str] = {}
        if not user_input.get(CONF_NAME, "").strip():
            errors[CONF_NAME] = "name_required"
        for key in (CONF_TITLE, CONF_MESSAGE):
            if not (value := user_input.get(key)):
                continue
            try:
                Template(value, self.hass).ensure_valid()
            except TemplateError:
                errors[key] = "invalid_template"
        return errors
