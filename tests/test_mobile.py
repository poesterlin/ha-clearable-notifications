"""Tests for sending notifications to phones with the Companion app."""

from __future__ import annotations

from typing import Any

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_mock_service,
)

from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import slugify

from custom_components.clearable_notifications.const import DOMAIN

from .conftest import FREEZER, FREEZER_ID, LAUNDRY_ID, make_subentry

FREEZER_E = "binary_sensor.freezer_too_warm"
LAUNDRY_E = "binary_sensor.laundry"
TAG = f"clearable_notifications_{FREEZER_ID}"


def add_phone(hass: HomeAssistant, name: str, location: str | None = None) -> str:
    """Register a Companion app device; return its device ID.

    With a location, the phone also gets a device tracker in that state.
    """
    entry = MockConfigEntry(domain="mobile_app", data={"device_name": name}, title=name)
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("mobile_app", name)}, name=name
    )
    if location is not None:
        tracker = er.async_get(hass).async_get_or_create(
            "device_tracker",
            "mobile_app",
            f"{name}_tracker",
            config_entry=entry,
            device_id=device.id,
            suggested_object_id=slugify(name),
        )
        hass.states.async_set(tracker.entity_id, location)
    return device.id


@pytest.fixture
def phone_calls(hass: HomeAssistant) -> list[ServiceCall]:
    return async_mock_service(hass, "notify", "mobile_app_pixel_8")


@pytest.fixture
async def phone_hub(hass: HomeAssistant, setup_hub, phone_calls) -> MockConfigEntry:
    return await setup_hub(options={"mobile_devices": [add_phone(hass, "Pixel 8")]})


async def call(hass: HomeAssistant, service: str, entity_id: str, **data: Any) -> None:
    await hass.services.async_call(
        DOMAIN, service, {"entity_id": entity_id, **data}, blocking=True
    )
    await hass.async_block_till_done()


def pushed(calls: list[ServiceCall]) -> list[dict[str, Any]]:
    return [dict(c.data) for c in calls]


async def test_activate_sends_tagged_notification(
    hass: HomeAssistant, phone_hub, phone_calls
) -> None:
    await call(hass, "activate", FREEZER_E, variables={"temp": -9, "room": "garage"})
    (sent,) = pushed(phone_calls)
    assert sent["title"] == "Freezer garage"
    assert sent["message"] == "Freezer at -9 C"
    data = sent["data"]
    assert data["tag"] == TAG
    assert data["channel"] == "Clearable notifications: warning"
    assert data["importance"] == "high"
    assert data["priority"] == "high"
    assert data["ttl"] == 0
    assert data["notification_icon"] == "mdi:alert"
    assert data["alert_once"] is False
    assert [a["action"] for a in data["actions"]] == [
        f"CLEARABLE_NOTIFICATIONS_ACK_{FREEZER_ID}",
        f"CLEARABLE_NOTIFICATIONS_CLEAR_{FREEZER_ID}",
    ]
    assert [a["title"] for a in data["actions"]] == ["Mark as read", "Dismiss"]


async def test_info_without_title_uses_name_and_normal_priority(
    hass: HomeAssistant, phone_hub, phone_calls
) -> None:
    await call(hass, "activate", LAUNDRY_E)
    (sent,) = pushed(phone_calls)
    assert sent["title"] == "Laundry"
    assert sent["data"]["importance"] == "default"
    assert "priority" not in sent["data"]
    assert "ttl" not in sent["data"]


async def test_update_is_quiet_escalation_alerts(
    hass: HomeAssistant, phone_hub, phone_calls
) -> None:
    await call(hass, "activate", FREEZER_E, variables={"temp": -9, "room": "a"})
    await call(hass, "activate", FREEZER_E, variables={"temp": -8, "room": "a"})
    await call(hass, "activate", FREEZER_E, severity="critical", message="Hot")
    _, update, escalation = pushed(phone_calls)
    assert update["message"] == "Freezer at -8 C"
    assert update["data"]["tag"] == TAG
    assert update["data"]["alert_once"] is True
    assert escalation["data"]["alert_once"] is False
    assert escalation["data"]["channel"] == "Clearable notifications: critical"
    assert escalation["data"]["push"] == {"interruption-level": "time-sensitive"}


async def test_unchanged_reactivation_not_sent_again(
    hass: HomeAssistant, phone_hub, phone_calls
) -> None:
    # A heartbeat re-activates every minute; only the first one is pushed.
    for _ in range(3):
        await call(hass, "activate", LAUNDRY_E)
    assert len(phone_calls) == 1
    await call(hass, "activate", LAUNDRY_E, message="Second load done.")
    assert len(phone_calls) == 2
    assert phone_calls[-1].data["data"]["alert_once"] is True


@pytest.mark.parametrize("service", ["clear", "acknowledge"])
async def test_clear_and_acknowledge_remove_from_phone(
    hass: HomeAssistant, phone_hub, phone_calls, service: str
) -> None:
    await call(hass, "activate", LAUNDRY_E)
    await call(hass, service, LAUNDRY_E)
    assert pushed(phone_calls)[-1] == {
        "message": "clear_notification",
        "data": {"tag": f"clearable_notifications_{LAUNDRY_ID}"},
    }


async def test_acknowledged_update_not_sent_again(
    hass: HomeAssistant, phone_hub, phone_calls
) -> None:
    await call(hass, "activate", LAUNDRY_E)
    await call(hass, "acknowledge", LAUNDRY_E)
    phone_calls.clear()
    await call(hass, "activate", LAUNDRY_E)
    assert phone_calls == []


async def test_phone_buttons(hass: HomeAssistant, phone_hub, phone_calls) -> None:
    await call(hass, "activate", FREEZER_E, variables={"temp": 1, "room": "a"})
    hass.bus.async_fire(
        "mobile_app_notification_action",
        {"action": f"CLEARABLE_NOTIFICATIONS_ACK_{FREEZER_ID}"},
    )
    await hass.async_block_till_done()
    state = hass.states.get(FREEZER_E)
    assert state.state == "on"
    assert state.attributes["acknowledged"] is True

    hass.bus.async_fire(
        "mobile_app_notification_action",
        {"action": f"CLEARABLE_NOTIFICATIONS_CLEAR_{FREEZER_ID}"},
    )
    await hass.async_block_till_done()
    assert hass.states.get(FREEZER_E).state == "off"


async def test_unrelated_phone_events_ignored(
    hass: HomeAssistant, phone_hub, phone_calls
) -> None:
    await call(hass, "activate", FREEZER_E, variables={"temp": 1, "room": "a"})
    for event, data in (
        ("mobile_app_notification_action", {"action": "SOMETHING_ELSE"}),
        ("mobile_app_notification_action", {"action": "CLEARABLE_NOTIFICATIONS_ACK_x"}),
        ("mobile_app_notification_action", {}),
        ("mobile_app_notification_cleared", {"tag": "other"}),
        ("mobile_app_notification_cleared", {"message": "no tag"}),
    ):
        hass.bus.async_fire(event, data)
    await hass.async_block_till_done()
    assert hass.states.get(FREEZER_E).attributes["acknowledged"] is False


async def test_swipe_acknowledges(hass: HomeAssistant, phone_hub, phone_calls) -> None:
    await call(hass, "activate", FREEZER_E, variables={"temp": 1, "room": "a"})
    hass.bus.async_fire(
        "mobile_app_notification_cleared", {"tag": TAG, "message": "Freezer at 1 C"}
    )
    await hass.async_block_till_done()
    state = hass.states.get(FREEZER_E)
    assert state.state == "on"
    assert state.attributes["acknowledged"] is True


async def test_min_severity(hass: HomeAssistant, setup_hub, phone_calls) -> None:
    await setup_hub(
        options={
            "mobile_devices": [add_phone(hass, "Pixel 8")],
            "mobile_min_severity": "warning",
        }
    )
    await call(hass, "activate", LAUNDRY_E)
    await call(hass, "activate", LAUNDRY_E, message="again")
    await call(hass, "clear", LAUNDRY_E)
    assert phone_calls == []

    # Lowering an active notification below the threshold removes it.
    await call(hass, "activate", FREEZER_E, variables={"temp": 1, "room": "a"})
    await call(hass, "activate", FREEZER_E, severity="info", message="ok")
    assert pushed(phone_calls)[-1]["message"] == "clear_notification"


async def test_notification_opt_out(hass: HomeAssistant, setup_hub, phone_calls) -> None:
    await setup_hub(
        [make_subentry(FREEZER_ID, "Freezer too warm", {**FREEZER, "notify_mobile": False})],
        options={"mobile_devices": [add_phone(hass, "Pixel 8")]},
    )
    await call(hass, "activate", FREEZER_E, variables={"temp": 1, "room": "a"})
    await call(hass, "clear", FREEZER_E)
    assert phone_calls == []


async def test_no_phones_configured(hass: HomeAssistant, hub, phone_calls) -> None:
    await call(hass, "activate", LAUNDRY_E)
    assert phone_calls == []


async def test_several_phones_and_missing_one(
    hass: HomeAssistant, setup_hub, phone_calls, caplog
) -> None:
    other = async_mock_service(hass, "notify", "mobile_app_tablet")
    await setup_hub(
        options={
            "mobile_devices": [
                add_phone(hass, "Pixel 8"),
                add_phone(hass, "Tablet"),
                add_phone(hass, "Old phone"),  # no notify action registered
                "unknown_device_id",
            ]
        }
    )
    await call(hass, "activate", LAUNDRY_E)
    assert len(phone_calls) == 1
    assert len(other) == 1
    assert "Old phone has no notify action" in caplog.text
    assert "unknown_device_id has no notify action" in caplog.text


async def test_send_failure_does_not_fail_activation(
    hass: HomeAssistant, setup_hub, caplog
) -> None:
    async def _fail(call: ServiceCall) -> None:
        raise HomeAssistantError("not connected")

    hass.services.async_register("notify", "mobile_app_pixel_8", _fail)
    await setup_hub(options={"mobile_devices": [add_phone(hass, "Pixel 8")]})
    await call(hass, "activate", LAUNDRY_E)
    assert hass.states.get(LAUNDRY_E).state == "on"
    assert "Could not send the notification to notify.mobile_app_pixel_8" in caplog.text


async def test_deleting_active_notification_removes_it(
    hass: HomeAssistant, phone_hub: MockConfigEntry, phone_calls
) -> None:
    await call(hass, "activate", LAUNDRY_E)
    hass.config_entries.async_remove_subentry(phone_hub, LAUNDRY_ID)
    await hass.async_block_till_done()
    assert pushed(phone_calls)[-1] == {
        "message": "clear_notification",
        "data": {"tag": f"clearable_notifications_{LAUNDRY_ID}"},
    }


async def test_german_button_labels(hass: HomeAssistant, phone_hub, phone_calls) -> None:
    hass.config.language = "de"
    await call(hass, "activate", LAUNDRY_E)
    labels = [a["title"] for a in pushed(phone_calls)[0]["data"]["actions"]]
    assert labels == ["Gelesen", "Entfernen"]


async def test_options_flow_selects_phones(
    hass: HomeAssistant, setup_hub, phone_calls
) -> None:
    entry = await setup_hub()
    device_id = add_phone(hass, "Pixel 8")
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"mobile_devices": [device_id], "mobile_min_severity": "warning"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        "mobile_devices": [device_id],
        "mobile_min_severity": "warning",
    }
    await hass.async_block_till_done()

    # The reloaded hub sends from now on.
    await call(hass, "activate", FREEZER_E, variables={"temp": 1, "room": "a"})
    assert len(phone_calls) == 1


async def test_hub_without_phones_drops_severity(
    hass: HomeAssistant,
) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"mobile_devices": [], "mobile_min_severity": "critical"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"] == {}


# ------------------------------------------------------------ home only


@pytest.fixture
async def home_only_hub(hass: HomeAssistant, setup_hub, phone_calls):
    """Pixel 8 is away, the tablet is at home, the old phone has no tracker."""
    tablet = async_mock_service(hass, "notify", "mobile_app_tablet")
    legacy = async_mock_service(hass, "notify", "mobile_app_old_phone")
    await setup_hub(
        options={
            "mobile_devices": [
                add_phone(hass, "Pixel 8", "not_home"),
                add_phone(hass, "Tablet", "home"),
                add_phone(hass, "Old phone"),
            ],
            "mobile_home_only": True,
        }
    )
    return tablet, legacy


async def test_home_only_skips_phones_away(
    hass: HomeAssistant, home_only_hub, phone_calls
) -> None:
    tablet, legacy = home_only_hub
    await call(hass, "activate", LAUNDRY_E)
    assert phone_calls == []
    assert len(tablet) == 1
    # Without a location the phone is not known to be away.
    assert len(legacy) == 1


@pytest.mark.parametrize("location", ["not_home", "Work"])
async def test_home_only_coming_home_gets_active(
    hass: HomeAssistant, home_only_hub, phone_calls, location: str
) -> None:
    tablet, _ = home_only_hub
    hass.states.async_set("device_tracker.pixel_8", location)
    await call(hass, "activate", LAUNDRY_E)
    await call(hass, "activate", FREEZER_E, variables={"temp": 1, "room": "a"})
    await call(hass, "acknowledge", FREEZER_E)
    await call(hass, "activate", FREEZER_E, severity="info", message="read, skip")
    assert phone_calls[-1].data["message"] == "clear_notification"
    phone_calls.clear()
    tablet.clear()

    hass.states.async_set("device_tracker.pixel_8", "home")
    await hass.async_block_till_done()
    # Only the active, unread laundry notification, quietly, only to this phone.
    (sent,) = pushed(phone_calls)
    assert sent["data"]["tag"] == f"clearable_notifications_{LAUNDRY_ID}"
    assert sent["data"]["alert_once"] is True
    assert tablet == []

    # Staying home (an attribute update) sends nothing again.
    hass.states.async_set("device_tracker.pixel_8", "home", {"gps_accuracy": 5})
    await hass.async_block_till_done()
    assert len(phone_calls) == 1


async def test_home_only_removal_reaches_phones_away(
    hass: HomeAssistant, home_only_hub, phone_calls
) -> None:
    tablet, _ = home_only_hub
    await call(hass, "activate", LAUNDRY_E)
    await call(hass, "clear", LAUNDRY_E)
    assert [c.data["message"] for c in phone_calls] == ["clear_notification"]
    assert len(tablet) == 2


async def test_without_home_only_phones_away_get_everything(
    hass: HomeAssistant, setup_hub, phone_calls
) -> None:
    await setup_hub(options={"mobile_devices": [add_phone(hass, "Pixel 8", "not_home")]})
    await call(hass, "activate", LAUNDRY_E)
    assert len(phone_calls) == 1


async def test_options_flow_home_only(hass: HomeAssistant, setup_hub) -> None:
    entry = await setup_hub()
    device_id = add_phone(hass, "Pixel 8")
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"mobile_devices": [device_id], "mobile_home_only": True}
    )
    assert result["data"] == {
        "mobile_devices": [device_id],
        "mobile_min_severity": "info",
        "mobile_home_only": True,
    }
