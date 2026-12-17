"""The charger's controls are unavailable while Emporia's status can't be read."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.emporia_vue.number import EmporiaChargerCurrentNumber
from custom_components.emporia_vue.switch import EmporiaChargerSwitch


@pytest.mark.parametrize("control", [EmporiaChargerSwitch, EmporiaChargerCurrentNumber])
def test_charger_controls_follow_the_status_request(control) -> None:
    charger = SimpleNamespace(
        device_gid=1, status="Charging", charger_status="CHARGING", message="",
        max_charging_rate=48, evse_control=None,
    )
    device = MagicMock(device_gid=1)
    device.evse.max_charging_rate = 48
    coordinator = MagicMock(data={"1": charger}, last_update_success=True)
    entity = control(coordinator, MagicMock(), device)
    assert entity.available
    # The last answer, "online", is still held when the request has failed too often.
    coordinator.last_update_success = False
    assert not entity.available
    coordinator.last_update_success = True
    assert entity.available
