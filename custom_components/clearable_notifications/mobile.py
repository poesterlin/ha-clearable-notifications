"""Mirror notifications to phones with the Home Assistant Companion app.

Active notifications are pushed through the `notify.mobile_app_<device>`
actions, tagged per notification so updates replace the phone notification and
clearing or acknowledging removes it again. The other direction works through
the app's events: its "Mark as read" and "Dismiss" buttons acknowledge or clear
the notification, and swiping it away (Android) acknowledges it.

With "only phones at home", phones whose Companion app location tracker is
away are skipped when a notification is sent, and get the notifications that
are still active once they come home. Removals always go to every phone.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from homeassistant.const import STATE_HOME, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import slugify

from .const import (
    CONF_MOBILE_DEVICES,
    CONF_MOBILE_HOME_ONLY,
    CONF_MOBILE_MIN_SEVERITY,
    DOMAIN,
    EVENT_NOTIFICATION,
    SEVERITY_CRITICAL,
    SEVERITY_INFO,
    SEVERITY_RANK,
    SEVERITY_WARNING,
)

if TYPE_CHECKING:
    from . import NotificationsConfigEntry
    from .binary_sensor import ClearableNotificationEntity

_LOGGER = logging.getLogger(__name__)

MOBILE_APP_DOMAIN = "mobile_app"
EVENT_MOBILE_ACTION = "mobile_app_notification_action"
EVENT_MOBILE_CLEARED = "mobile_app_notification_cleared"

TAG_PREFIX = f"{DOMAIN}_"
ACTION_ACKNOWLEDGE = "CLEARABLE_NOTIFICATIONS_ACK_"
ACTION_CLEAR = "CLEARABLE_NOTIFICATIONS_CLEAR_"

# Android creates a channel the first time it is used and keeps its sound and
# importance from then on, so the names must stay stable.
CHANNELS = {
    SEVERITY_INFO: "Clearable notifications: info",
    SEVERITY_WARNING: "Clearable notifications: warning",
    SEVERITY_CRITICAL: "Clearable notifications: critical",
}
COLORS = {
    SEVERITY_INFO: "#039be5",
    SEVERITY_WARNING: "#ffa600",
    SEVERITY_CRITICAL: "#db4437",
}
BUTTONS = {
    "en": {"read": "Mark as read", "dismiss": "Dismiss"},
    "de": {"read": "Gelesen", "dismiss": "Entfernen"},
}


def mobile_tag(notification_id: str) -> str:
    """Tag of the phone notification that mirrors a notification."""
    return f"{TAG_PREFIX}{notification_id}"


class MobileSync:
    """Push one hub's notifications to the configured phones and sync back."""

    def __init__(self, hass: HomeAssistant, entry: NotificationsConfigEntry) -> None:
        """Initialize from the hub options."""
        self.hass = hass
        self._entry = entry
        self._devices: list[str] = list(entry.options.get(CONF_MOBILE_DEVICES, []))
        self._home_only: bool = entry.options.get(CONF_MOBILE_HOME_ONLY, False)
        self._trackers: dict[str, str] = {}  # tracker entity ID -> device ID
        self._min_rank = SEVERITY_RANK.get(
            entry.options.get(CONF_MOBILE_MIN_SEVERITY, SEVERITY_INFO), 1
        )
        # What was last pushed per notification (severity, title, message):
        # unchanged re-activations (heartbeats) are not sent again, which keeps
        # within the Companion app's push limit, and an escalation alerts again
        # while other updates replace the notification quietly.
        self._pushed: dict[str, tuple[str, str | None, str | None]] = {}
        self._lock = asyncio.Lock()

    @callback
    def async_start(self) -> None:
        """Listen to notification changes and to the Companion app."""
        entry = self._entry
        entry.async_on_unload(
            self.hass.bus.async_listen(EVENT_NOTIFICATION, self._async_changed)
        )
        entry.async_on_unload(
            self.hass.bus.async_listen(EVENT_MOBILE_ACTION, self._async_action)
        )
        entry.async_on_unload(
            self.hass.bus.async_listen(EVENT_MOBILE_CLEARED, self._async_swiped)
        )
        if self._home_only:
            self._trackers = {
                tracker: device_id
                for device_id in self._devices
                if (tracker := self._tracker(device_id)) is not None
            }
            if self._trackers:
                entry.async_on_unload(
                    async_track_state_change_event(
                        self.hass, list(self._trackers), self._async_moved
                    )
                )

    # ------------------------------------------------------------ HA -> phone

    def _wanted(self, entity: ClearableNotificationEntity, severity: str) -> bool:
        return entity.notify_mobile and SEVERITY_RANK.get(severity, 0) >= self._min_rank

    @callback
    def _async_changed(self, event: Event) -> None:
        entity = self._entity(entity_id=event.data.get("entity_id"))
        if entity is None or not entity.notify_mobile:
            return
        change = event.data.get("type")
        severity = event.data.get("severity", SEVERITY_INFO)
        notification_id = entity.notification_id

        if change in ("activated", "updated"):
            if entity.acknowledged:
                # Seen already: an update must not bring it back to the phone.
                return
            previous = self._pushed.get(notification_id)
            if not self._wanted(entity, severity):
                if previous is not None:  # lowered below the threshold
                    self.async_remove(notification_id)
                return
            content = (severity, event.data.get("title"), event.data.get("message"))
            if change == "updated" and content == previous:
                return
            quiet = change == "updated" and previous is not None and (
                SEVERITY_RANK[severity] <= SEVERITY_RANK.get(previous[0], 0)
            )
            self._pushed[notification_id] = content
            self._send(
                self._notification(entity, severity, quiet), home_only=self._home_only
            )
        elif change in ("cleared", "acknowledged"):
            # Also after a restart, when nothing is recorded in _pushed: the
            # phone may still show it from before.
            if notification_id in self._pushed or self._wanted(entity, severity):
                self.async_remove(notification_id)

    @callback
    def async_remove(self, notification_id: str) -> None:
        """Remove the phone notification of a notification."""
        self._pushed.pop(notification_id, None)
        self._send(
            {"message": "clear_notification", "data": {"tag": mobile_tag(notification_id)}}
        )

    def _notification(
        self, entity: ClearableNotificationEntity, severity: str, quiet: bool
    ) -> dict[str, Any]:
        notification_id = entity.notification_id
        labels = BUTTONS["de" if self.hass.config.language.startswith("de") else "en"]
        urgent = severity != SEVERITY_INFO
        data: dict[str, Any] = {
            "tag": mobile_tag(notification_id),
            "group": DOMAIN,
            "channel": CHANNELS[severity],
            "importance": "high" if urgent else "default",
            "color": COLORS[severity],
            "notification_icon": entity.icon,
            "alert_once": quiet,
            "actions": [
                {"action": f"{ACTION_ACKNOWLEDGE}{notification_id}", "title": labels["read"]},
                {"action": f"{ACTION_CLEAR}{notification_id}", "title": labels["dismiss"]},
            ],
        }
        if urgent:
            # Deliver right away instead of waiting for the phone to wake up.
            data["priority"] = "high"
            data["ttl"] = 0
        if severity == SEVERITY_CRITICAL:
            data["push"] = {"interruption-level": "time-sensitive"}  # iOS
        return {
            "title": entity.title or entity.name,
            "message": entity.message or "",
            "data": data,
        }

    def _send(
        self,
        payload: dict[str, Any],
        *,
        home_only: bool = False,
        device_id: str | None = None,
    ) -> None:
        if self._devices:
            self.hass.async_create_task(
                self._async_send(payload, home_only, device_id),
                f"{DOMAIN} mobile notification",
            )

    async def _async_send(
        self, payload: dict[str, Any], home_only: bool, device_id: str | None
    ) -> None:
        # One at a time, so a clear never overtakes the notification it removes.
        async with self._lock:
            for phone, service in self._services():
                if device_id is not None and phone != device_id:
                    continue
                if home_only and self._away(phone):
                    continue
                try:
                    await self.hass.services.async_call(
                        "notify", service, payload, blocking=True
                    )
                except (HomeAssistantError, vol.Invalid) as err:
                    _LOGGER.warning(
                        "Could not send the notification to notify.%s: %s", service, err
                    )

    def _services(self) -> list[tuple[str, str]]:
        """Resolve the selected devices to (device ID, notify action) pairs."""
        device_registry = dr.async_get(self.hass)
        services: list[tuple[str, str]] = []
        for device_id in self._devices:
            device = device_registry.async_get(device_id)
            service = None
            if device is not None:
                for config_entry_id in device.config_entries:
                    config_entry = self.hass.config_entries.async_get_entry(
                        config_entry_id
                    )
                    if (
                        config_entry is not None
                        and config_entry.domain == MOBILE_APP_DOMAIN
                        and (name := config_entry.data.get("device_name"))
                    ):
                        service = slugify(f"{MOBILE_APP_DOMAIN}_{name}")
                        break
            if service is None or not self.hass.services.has_service("notify", service):
                _LOGGER.warning(
                    "Phone %s has no notify action; is the Companion app still set up?",
                    device.name if device else device_id,
                )
                continue
            if all(service != known for _, known in services):
                services.append((device_id, service))
        return services

    def _tracker(self, device_id: str) -> str | None:
        """The Companion app's location tracker of a phone."""
        return next(
            (
                entry.entity_id
                for entry in er.async_entries_for_device(
                    er.async_get(self.hass), device_id
                )
                if entry.domain == "device_tracker"
            ),
            None,
        )

    def _away(self, device_id: str) -> bool:
        """Whether a phone is known to be away; without a location it is not."""
        tracker = self._tracker(device_id)
        state = self.hass.states.get(tracker) if tracker else None
        return state is not None and state.state not in (
            STATE_HOME,
            STATE_UNKNOWN,
            STATE_UNAVAILABLE,
        )

    @callback
    def _async_moved(self, event: Event[EventStateChangedData]) -> None:
        """Send what is still active to a phone that came home."""
        old, new = event.data["old_state"], event.data["new_state"]
        if old is None or new is None or old.state == STATE_HOME or new.state != STATE_HOME:
            return
        device_id = self._trackers[event.data["entity_id"]]
        for entity in self._entry.runtime_data.notifications.values():
            if (
                entity.is_on
                and not entity.acknowledged
                and self._wanted(entity, entity.severity)
            ):
                # alert_once: no second alert if the phone still shows it.
                self._send(
                    self._notification(entity, entity.severity, quiet=True),
                    device_id=device_id,
                )

    # ------------------------------------------------------------ phone -> HA

    @callback
    def _async_action(self, event: Event) -> None:
        action = event.data.get("action")
        if not isinstance(action, str):
            return
        for prefix, method in (
            (ACTION_ACKNOWLEDGE, "async_acknowledge"),
            (ACTION_CLEAR, "async_clear"),
        ):
            if action.startswith(prefix):
                if entity := self._entity(notification_id=action.removeprefix(prefix)):
                    self.hass.async_create_task(getattr(entity, method)())
                return

    @callback
    def _async_swiped(self, event: Event) -> None:
        tag = event.data.get("tag")
        if not isinstance(tag, str) or not tag.startswith(TAG_PREFIX):
            return
        entity = self._entity(notification_id=tag.removeprefix(TAG_PREFIX))
        if entity is not None and entity.is_on and not entity.acknowledged:
            self.hass.async_create_task(entity.async_acknowledge())

    # ---------------------------------------------------------------- helpers

    def _entity(
        self, *, entity_id: str | None = None, notification_id: str | None = None
    ) -> ClearableNotificationEntity | None:
        notifications = self._entry.runtime_data.notifications
        if entity_id is not None:
            return notifications.get(entity_id)
        return next(
            (e for e in notifications.values() if e.notification_id == notification_id),
            None,
        )
