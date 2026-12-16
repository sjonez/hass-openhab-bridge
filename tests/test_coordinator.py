"""Write safety: loop prevention, echo handling and autoupdate=false items."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.openhab_bridge.api import OpenHabError, OpenHabNotFoundError
from custom_components.openhab_bridge.const import (
    DOMAIN,
    EVENT_COMMAND_UNCONFIRMED,
    EVENT_ITEM_EVENT,
    OSCILLATION_THRESHOLD,
    SIGNAL_LAST_EVENT,
)
from custom_components.openhab_bridge.coordinator import OpenHabCoordinator
from custom_components.openhab_bridge.websocket import OpenHabEvent


async def _coordinator(hass, config_entry, mock_client) -> OpenHabCoordinator:
    coordinator = OpenHabCoordinator(hass, config_entry)
    coordinator.client = mock_client
    await coordinator.async_resync()
    return coordinator


def _state_event(item: str, value: str) -> OpenHabEvent:
    """A plain state post. openHAB sends this for every update, changed or not."""
    return OpenHabEvent(
        type="ItemStateEvent",
        topic=f"openhab/items/{item}/state",
        payload={"type": "OnOff", "value": value},
    )


def _changed_event(item: str, value: str, old: str) -> OpenHabEvent:
    """Sent only when the value actually changed, and it carries the old one."""
    return OpenHabEvent(
        type="ItemStateChangedEvent",
        topic=f"openhab/items/{item}/statechanged",
        payload={"type": "OnOff", "value": value, "oldValue": old},
    )


def _command_event(item: str, value: str) -> OpenHabEvent:
    """A command, which never moves state by itself."""
    return OpenHabEvent(
        type="ItemCommandEvent",
        topic=f"openhab/items/{item}/command",
        payload={"type": "OnOff", "value": value},
    )


# Group aggregation events. Shapes copied from a real openHAB: they arrive on a
# topic one level deeper, naming the member that triggered the recalculation,
# and the group itself is at parts[2].
def _group_updated_event(group: str, member: str, value: str) -> OpenHabEvent:
    """A group's aggregate was recalculated -- the counterpart of ItemStateEvent."""
    return OpenHabEvent(
        type="GroupStateUpdatedEvent",
        topic=f"openhab/items/{group}/{member}/stateupdated",
        payload={
            "type": "Decimal",
            "value": value,
            "lastStateUpdate": "2026-08-21T23:15:27.485141706+01:00[Europe/London]",
        },
    )


def _group_changed_event(
    group: str, member: str, value: str, old: str
) -> OpenHabEvent:
    """A group's aggregate moved -- counterpart of ItemStateChangedEvent."""
    return OpenHabEvent(
        type="GroupItemStateChangedEvent",
        topic=f"openhab/items/{group}/{member}/statechanged",
        payload={
            "type": "Decimal",
            "value": value,
            "oldType": "Decimal",
            "oldValue": old,
            "lastStateUpdate": "2026-08-21T23:15:27.485141706+01:00[Europe/London]",
            "lastStateChange": "2026-08-21T23:15:27.485141706+01:00[Europe/London]",
        },
    )


async def test_initial_state_comes_from_openhab(hass, config_entry, mock_client):
    """openHAB always wins on startup."""
    coordinator = await _coordinator(hass, config_entry, mock_client)
    assert coordinator.states["Kitchen_Light"] == "OFF"
    assert coordinator.name_for("Kitchen_Light") == "Kitchen Light (openHAB)"


async def test_label_falls_back_to_item_name(hass, config_entry, mock_client):
    """An item without a label still gets a sensible friendly name."""
    hass.config_entries.async_update_entry(
        config_entry,
        options={**config_entry.options, "items": {"No_Label": {"platform": "sensor"}}},
    )
    coordinator = await _coordinator(hass, config_entry, mock_client)
    assert coordinator.name_for("No_Label") == "No_Label (openHAB)"


async def test_inbound_event_never_writes_back(hass, config_entry, mock_client):
    """The invariant that stops HA -> openHAB -> HA from looping."""
    coordinator = await _coordinator(hass, config_entry, mock_client)
    mock_client.reset_mock()

    coordinator._handle_event(_state_event("Kitchen_Light", "ON"))
    await hass.async_block_till_done()

    assert coordinator.states["Kitchen_Light"] == "ON"
    assert mock_client.async_send_command.call_count == 0
    assert mock_client.async_post_update.call_count == 0


async def test_command_matching_current_state_is_still_sent(
    hass, config_entry, mock_client
):
    """A command is never suppressed for matching the cached state.

    Real devices drift out of sync with what openHAB last reported, so a
    user re-sending a value the item already reads must still reach
    openHAB -- for every item, not just ones with autoupdate disabled. Loop
    safety against a genuine runaway rests entirely on the oscillation
    detector, not on dropping commands a user asked for.
    """
    coordinator = await _coordinator(hass, config_entry, mock_client)
    assert coordinator.states["Kitchen_Light"] == "OFF"

    await coordinator.async_send_command("Kitchen_Light", "OFF")
    assert mock_client.commands == [("Kitchen_Light", "OFF")]


async def test_rapid_toggle_reaches_openhab_in_order(hass, config_entry, mock_client):
    """A quick ON-then-OFF is just two ordinary commands.

    State is never updated optimistically. Neither command is compared
    against the other or against the cache, and both reach openHAB in the
    order they were sent.
    """
    coordinator = await _coordinator(hass, config_entry, mock_client)
    assert coordinator.states["Kitchen_Light"] == "OFF"

    await coordinator.async_send_command("Kitchen_Light", "ON")
    await coordinator.async_send_command("Kitchen_Light", "OFF")

    assert mock_client.commands == [
        ("Kitchen_Light", "ON"),
        ("Kitchen_Light", "OFF"),
    ]


async def test_duplicate_of_inflight_command_is_still_sent(
    hass, config_entry, mock_client
):
    """Re-sending the same command already in flight also reaches openHAB.

    A user may need to force a retry precisely because the first command
    didn't take effect, so this must not be treated as redundant either.
    """
    coordinator = await _coordinator(hass, config_entry, mock_client)

    await coordinator.async_send_command("Kitchen_Light", "ON")
    await coordinator.async_send_command("Kitchen_Light", "ON")

    assert mock_client.commands == [
        ("Kitchen_Light", "ON"),
        ("Kitchen_Light", "ON"),
    ]


async def test_stale_echo_is_dropped(hass, config_entry, mock_client):
    """A superseded command's echo must not flip the UI backwards."""
    coordinator = await _coordinator(hass, config_entry, mock_client)

    await coordinator.async_send_command("Kitchen_Light", "ON")
    await coordinator.async_send_command("Kitchen_Light", "OFF")

    # The echo of the first command arrives after the second was sent.
    coordinator._handle_event(_state_event("Kitchen_Light", "ON"))
    assert coordinator.states["Kitchen_Light"] == "OFF"

    # The echo of the second command is applied normally.
    coordinator._handle_event(_state_event("Kitchen_Light", "OFF"))
    assert coordinator.states["Kitchen_Light"] == "OFF"


async def test_oscillation_detector_trips_and_releases(
    hass, config_entry, mock_client, freezer
):
    """A loop outside the integration must not be amplified by it."""
    coordinator = await _coordinator(hass, config_entry, mock_client)

    for index in range(OSCILLATION_THRESHOLD):
        await coordinator.async_send_command(
            "Garage_Gate", "ON" if index % 2 else "OFF"
        )

    assert "Garage_Gate" in coordinator.looping_items
    with pytest.raises(HomeAssistantError, match="feedback loop"):
        await coordinator.async_send_command("Garage_Gate", "ON")

    # Inbound state keeps working while outbound is paused.
    coordinator._handle_event(_state_event("Garage_Gate", "ON"))
    assert coordinator.states["Garage_Gate"] == "ON"

    freezer.tick(timedelta(seconds=61))
    await coordinator.async_send_command("Garage_Gate", "OFF")
    assert mock_client.commands[-1] == ("Garage_Gate", "OFF")


async def test_unconfirmed_command_fires_event(hass, config_entry, mock_client):
    """An autoupdate=false command that goes nowhere must be visible."""
    coordinator = await _coordinator(hass, config_entry, mock_client)
    events = async_capture_events(hass, EVENT_COMMAND_UNCONFIRMED)

    await coordinator.async_send_command("Garage_Gate", "ON")
    assert coordinator.async_pending_command("Garage_Gate") == "ON"

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["item"] == "Garage_Gate"
    assert events[0].data["command"] == "ON"
    assert coordinator.unconfirmed_commands == 1
    # openHAB still wins: we re-read rather than assume.
    assert mock_client.async_get_state.await_count >= 1


async def test_confirmed_command_clears_pending(hass, config_entry, mock_client):
    """A matching echo confirms the command and cancels the timeout."""
    coordinator = await _coordinator(hass, config_entry, mock_client)
    events = async_capture_events(hass, EVENT_COMMAND_UNCONFIRMED)

    await coordinator.async_send_command("Garage_Gate", "ON")
    coordinator._handle_event(_state_event("Garage_Gate", "ON"))
    assert coordinator.async_pending_command("Garage_Gate") is None

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert events == []


@pytest.mark.parametrize("method", ["async_send_command", "async_post_update"])
async def test_echo_arriving_before_the_response_confirms(
    hass, config_entry, mock_client, method
):
    """The WebSocket can deliver the echo before REST has answered.

    Registering the write only once the request returned meant a fast echo
    found nothing to confirm, and the write then expired as "unconfirmed"
    although openHAB had acted on it.
    """
    coordinator = await _coordinator(hass, config_entry, mock_client)
    unconfirmed = async_capture_events(hass, EVENT_COMMAND_UNCONFIRMED)

    async def _echo_first(name, value):
        coordinator._handle_event(_state_event(name, value))

    getattr(mock_client, method).side_effect = _echo_first
    await getattr(coordinator, method)("Kitchen_Light", "ON")

    assert coordinator.states["Kitchen_Light"] == "ON"
    assert coordinator.async_pending_command("Kitchen_Light") is None

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert unconfirmed == []
    assert coordinator.unconfirmed_commands == 0


async def test_early_echo_is_still_labelled_as_ours(hass, config_entry, mock_client):
    """Origin must not depend on whether REST or the WebSocket wins the race."""
    coordinator = await _coordinator(hass, config_entry, mock_client)
    events = async_capture_events(hass, EVENT_ITEM_EVENT)

    async def _echo_first(name, value):
        coordinator._handle_event(_command_event(name, value))

    mock_client.async_send_command.side_effect = _echo_first
    await coordinator.async_send_command("Kitchen_Light", "ON")
    await hass.async_block_till_done()

    assert [event.data["origin"] for event in events] == ["home_assistant"]


async def test_failed_write_is_not_left_pending(hass, config_entry, mock_client):
    """A request that errors was already reported; it must not expire as well."""
    coordinator = await _coordinator(hass, config_entry, mock_client)
    unconfirmed = async_capture_events(hass, EVENT_COMMAND_UNCONFIRMED)
    mock_client.async_send_command.side_effect = OpenHabError("boom")

    with pytest.raises(HomeAssistantError, match="boom"):
        await coordinator.async_send_command("Kitchen_Light", "ON")

    assert coordinator.async_pending_command("Kitchen_Light") is None
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
    await hass.async_block_till_done()
    assert unconfirmed == []


@pytest.mark.parametrize("first_fails", [False, True])
async def test_overlapping_writes_keep_the_latest_pending(
    hass, config_entry, mock_client, first_fails
):
    """A slow first request must not displace the write that replaced it."""
    coordinator = await _coordinator(hass, config_entry, mock_client)
    release = asyncio.Event()

    async def _slow_on(name, value):
        if value == "ON":
            await release.wait()
            if first_fails:
                raise OpenHabError("boom")

    mock_client.async_send_command.side_effect = _slow_on
    first = hass.async_create_task(
        coordinator.async_send_command("Kitchen_Light", "ON")
    )
    await asyncio.sleep(0)
    await coordinator.async_send_command("Kitchen_Light", "OFF")
    release.set()
    await asyncio.gather(first, return_exceptions=True)

    assert coordinator.async_pending_command("Kitchen_Light") == "OFF"

    # An ON that did go out is a stale echo. One that never reached openHAB has
    # no echo, so an ON arriving now is somebody else's change and must land.
    coordinator._handle_event(_state_event("Kitchen_Light", "ON"))
    assert coordinator.states["Kitchen_Light"] == ("ON" if first_fails else "OFF")


async def test_missing_item_raises_one_issue_and_clears(
    hass, config_entry, mock_client, items
):
    """Repairs are keyed per item, raised once, and cleared automatically."""
    coordinator = await _coordinator(hass, config_entry, mock_client)
    registry = ir.async_get(hass)

    mock_client.async_get_items.return_value = [
        item for item in items if item.name != "Kitchen_Light"
    ]
    # Genuinely gone, so asking for it directly 404s too.
    mock_client.async_get_item.side_effect = OpenHabNotFoundError("gone")
    await coordinator.async_resync()
    await coordinator.async_resync()

    issues = [
        issue
        for issue in registry.issues.values()
        if issue.domain == DOMAIN and "item_missing" in issue.issue_id
    ]
    assert len(issues) == 1
    assert "Kitchen_Light" in issues[0].issue_id

    mock_client.async_get_items.return_value = items
    mock_client.async_get_item.side_effect = None
    await coordinator.async_resync()
    assert not [
        issue
        for issue in registry.issues.values()
        if issue.domain == DOMAIN and "item_missing" in issue.issue_id
    ]


async def test_empty_item_list_is_not_a_mass_removal(
    hass, config_entry, mock_client, items
):
    """A restarting openHAB serves REST before its item registry has loaded.

    It answers 200 with an empty list, which previously marked every
    configured item as removed and raised a repair for each. That happened in
    the field: 13 repairs in one second, for items that all still existed.
    """
    coordinator = await _coordinator(hass, config_entry, mock_client)
    registry = ir.async_get(hass)

    mock_client.async_get_items.return_value = []
    await coordinator.async_resync()

    assert not [
        issue
        for issue in registry.issues.values()
        if issue.domain == DOMAIN and "item_missing" in issue.issue_id
    ]
    # The last known states survive rather than being wiped.
    assert coordinator.states["Kitchen_Light"] == "OFF"


async def test_item_absent_from_a_partial_list_is_confirmed_first(
    hass, config_entry, mock_client, items
):
    """A partial list is not proof: the item itself is asked before claiming.

    openHAB can answer with a non-empty but incomplete registry while still
    loading, which an emptiness check alone would not catch.
    """
    coordinator = await _coordinator(hass, config_entry, mock_client)
    registry = ir.async_get(hass)

    kitchen = next(item for item in items if item.name == "Kitchen_Light")
    mock_client.async_get_items.return_value = [
        item for item in items if item.name != "Kitchen_Light"
    ]
    # Still fetchable directly, so it was never gone.
    mock_client.async_get_item.return_value = kitchen
    await coordinator.async_resync()

    assert not [
        issue
        for issue in registry.issues.values()
        if issue.domain == DOMAIN and "item_missing" in issue.issue_id
    ]
    mock_client.async_get_item.assert_awaited_with("Kitchen_Light")


async def test_repeat_update_is_not_an_event(hass, config_entry, mock_client):
    """Re-sending the value an item already holds means nothing changed.

    openHAB emits an ItemStateEvent for it, but there is no news in it, so it
    must not reach the bus. Only a real change or a command is reportable.
    """
    coordinator = await _coordinator(hass, config_entry, mock_client)
    events = async_capture_events(hass, EVENT_ITEM_EVENT)
    assert coordinator.states["Kitchen_Light"] == "OFF"

    coordinator._handle_event(_state_event("Kitchen_Light", "OFF"))
    await hass.async_block_till_done()

    assert events == []
    assert coordinator.states["Kitchen_Light"] == "OFF"


async def test_every_event_pushes_last_event_signal(hass, config_entry, mock_client):
    """The "Last event" diagnostic pushes rather than polls.

    It must fire for every event -- including a same-value update, which is
    not itself reportable on the item bus -- since its whole job is to prove
    the socket isn't silently dead, for any item, exposed or not.
    """
    coordinator = await _coordinator(hass, config_entry, mock_client)
    signals = []
    async_dispatcher_connect(
        hass,
        SIGNAL_LAST_EVENT.format(config_entry.entry_id),
        lambda: signals.append(True),
    )

    coordinator._handle_event(_state_event("Kitchen_Light", "OFF"))
    await hass.async_block_till_done()

    assert len(signals) == 1


async def test_group_member_change_updates_the_group_entity(
    hass, config_entry, mock_client
):
    """Regression: a group entity froze at whatever the startup resync read.

    A Group whose aggregate moves because a MEMBER changed emits only
    GroupStateUpdatedEvent and GroupItemStateChangedEvent -- never
    ItemStateEvent or ItemStateChangedEvent. Those were not subscribed, so
    group entities never updated at all unless something posted directly to
    the group itself.
    """
    coordinator = await _coordinator(hass, config_entry, mock_client)
    events = async_capture_events(hass, EVENT_ITEM_EVENT)

    coordinator._handle_event(
        _group_updated_event("Kitchen_Light", "Kitchen_Light_Left", "ON")
    )
    coordinator._handle_event(
        _group_changed_event("Kitchen_Light", "Kitchen_Light_Left", "ON", "OFF")
    )
    await hass.async_block_till_done()

    # The group is at parts[2], so the state lands on the group, not the member.
    assert coordinator.states["Kitchen_Light"] == "ON"
    # Reported exactly once, keyed off the changed event, with the old value.
    assert len(events) == 1
    assert events[0].data["item"] == "Kitchen_Light"
    assert events[0].data["type"] == "changed"
    assert events[0].data["value"] == "ON"
    assert events[0].data["old_value"] == "OFF"


async def test_group_update_without_a_change_is_not_an_event(
    hass, config_entry, mock_client
):
    """A recalculation that lands on the same value is not news.

    openHAB emits GroupStateUpdatedEvent alone when a member moves but the
    aggregate does not -- the group counterpart of a same-value update, which
    must not reach the bus.
    """
    coordinator = await _coordinator(hass, config_entry, mock_client)
    events = async_capture_events(hass, EVENT_ITEM_EVENT)
    assert coordinator.states["Kitchen_Light"] == "OFF"

    coordinator._handle_event(
        _group_updated_event("Kitchen_Light", "Kitchen_Light_Left", "OFF")
    )
    await hass.async_block_till_done()

    assert events == []
    assert coordinator.states["Kitchen_Light"] == "OFF"


async def test_group_event_types_are_subscribed(hass, config_entry, mock_client):
    """The subscription is what openHAB filters on, so it must include them."""
    from custom_components.openhab_bridge.const import SUBSCRIBED_EVENT_TYPES

    assert "GroupItemStateChangedEvent" in SUBSCRIBED_EVENT_TYPES
    assert "GroupStateUpdatedEvent" in SUBSCRIBED_EVENT_TYPES


async def test_change_is_reported_once_with_the_old_value(
    hass, config_entry, mock_client
):
    """openHAB sends two events per change; we must report exactly one.

    A real change produces ItemStateEvent *and* ItemStateChangedEvent. Firing
    on both would double-trigger every automation listening for changes.
    """
    coordinator = await _coordinator(hass, config_entry, mock_client)
    events = async_capture_events(hass, EVENT_ITEM_EVENT)

    coordinator._handle_event(_state_event("Kitchen_Light", "ON"))
    coordinator._handle_event(_changed_event("Kitchen_Light", "ON", "OFF"))
    await hass.async_block_till_done()

    assert coordinator.states["Kitchen_Light"] == "ON"
    assert len(events) == 1
    assert events[0].data["type"] == "changed"
    assert events[0].data["value"] == "ON"
    assert events[0].data["old_value"] == "OFF"


async def test_command_and_change_are_distinguishable(hass, config_entry, mock_client):
    """The whole point: an automation can tell the two apart."""
    coordinator = await _coordinator(hass, config_entry, mock_client)
    events = async_capture_events(hass, EVENT_ITEM_EVENT)

    coordinator._handle_event(_command_event("Kitchen_Light", "ON"))
    coordinator._handle_event(_changed_event("Kitchen_Light", "ON", "OFF"))
    await hass.async_block_till_done()

    assert [e.data["type"] for e in events] == ["command", "changed"]
    # Only a change has a "before"; a command does not.
    assert "old_value" not in events[0].data
    assert events[1].data["old_value"] == "OFF"


async def test_command_event_is_surfaced(hass, config_entry, mock_client):
    """A command is reportable whatever value it carries.

    Commanding an item to the value it already holds emits only a command
    event -- for an autoupdate=false item openHAB sends no state event at
    all -- so without this the press of a scene switch is invisible.
    """
    coordinator = await _coordinator(hass, config_entry, mock_client)
    events = async_capture_events(hass, EVENT_ITEM_EVENT)

    coordinator._handle_event(_command_event("Garage_Gate", "OFF"))
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["value"] == "OFF"
    # State is untouched: commands do not move it.
    assert coordinator.states["Garage_Gate"] == "OFF"


async def test_own_command_echo_is_labelled(hass, config_entry, mock_client):
    """Our own command must be distinguishable, or automations can loop."""
    coordinator = await _coordinator(hass, config_entry, mock_client)
    events = async_capture_events(hass, EVENT_ITEM_EVENT)

    await coordinator.async_send_command("Garage_Gate", "ON")
    coordinator._handle_event(_command_event("Garage_Gate", "ON"))
    await hass.async_block_till_done()

    assert len(events) == 1
    assert events[0].data["origin"] == "home_assistant"


async def test_last_command_attribute_tracks_commands(hass, config_entry, mock_client):
    """A command must leave a mark, since it changes no state.

    Home Assistant's last_changed only moves on a real state change, so
    without this an item commanded to the value it already holds shows no
    evidence of the command anywhere.
    """
    coordinator = await _coordinator(hass, config_entry, mock_client)
    assert coordinator.last_command("Garage_Gate") is None

    coordinator._handle_event(_command_event("Garage_Gate", "ON"))
    await hass.async_block_till_done()
    first = coordinator.last_command("Garage_Gate")
    assert first is not None

    coordinator._handle_event(_command_event("Garage_Gate", "ON"))
    await hass.async_block_till_done()
    assert coordinator.last_command("Garage_Gate") >= first
    # A command to one item must not touch another.
    assert coordinator.last_command("Kitchen_Light") is None


async def test_state_change_does_not_set_last_command(hass, config_entry, mock_client):
    """last_command means commands only; changes are covered by last_changed."""
    coordinator = await _coordinator(hass, config_entry, mock_client)

    coordinator._handle_event(_changed_event("Kitchen_Light", "ON", "OFF"))
    await hass.async_block_till_done()

    assert coordinator.states["Kitchen_Light"] == "ON"
    assert coordinator.last_command("Kitchen_Light") is None
