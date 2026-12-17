"""Verify that floor mode control preserves user-selected device targets."""
from types import SimpleNamespace as NS
import unittest
from unittest.mock import AsyncMock, patch

from test_cancel_pause import Controller, NAMESPACE


class FloorTargetTests(unittest.IsolatedAsyncioTestCase):
    def controller(self, states):
        control = Controller.__new__(Controller)
        control.idle_checks = {}
        control.schedule_skip = ""
        control.deferred_step = ""
        control.protected = {"climate.bath", "climate.child_bath"}
        control.last_command = {}
        control.expected_off = {}
        control.hass = NS(
            states=NS(get=states.get),
            services=NS(async_call=AsyncMock()),
        )
        return control

    def state(self, mode, target, modes=("off", "heat_cool")):
        return NS(state=mode, attributes={
            "temperature": target, "hvac_modes": modes,
            "min_temp": 5, "max_temp": 45,
        })

    async def test_user_changes_on_both_floors_are_kept_on_each_check(self):
        states = {
            "climate.bath": self.state("heat_cool", 34),
            "climate.child_bath": self.state("heat", 35, ("off", "heat")),
        }
        control = self.controller(states)
        for target in (34, 35, 29):
            for key, state in states.items():
                state.attributes["temperature"] = target
                await control.apply(key, True)
                await control.apply(key, True)
        control.hass.services.async_call.assert_not_awaited()

    async def test_off_on_and_new_controller_preserve_device_target(self):
        states = {"climate.bath": self.state("heat_cool", 35)}
        control = self.controller(states)
        with patch.dict(NAMESPACE, Context=lambda: NS(id="test-context")):
            await control.apply("climate.bath", False)
            self.assertEqual(control.hass.services.async_call.await_args.args,
                             ("climate", "set_hvac_mode",
                              {"entity_id": "climate.bath", "hvac_mode": "off"}))
            states["climate.bath"].state = "off"
            # A local user changes the target while HA is stopped.
            states["climate.bath"].attributes["temperature"] = 34
            restarted = self.controller(states)
            await restarted.apply("climate.bath", True)
            self.assertEqual(restarted.hass.services.async_call.await_args.args,
                             ("climate", "set_hvac_mode",
                              {"entity_id": "climate.bath", "hvac_mode": "heat_cool"}))
            states["climate.bath"].state = "heat_cool"
            await restarted.apply("climate.bath", True)
            self.assertEqual(restarted.hass.services.async_call.await_count, 1)
            self.assertEqual(states["climate.bath"].attributes["temperature"], 34)

    async def test_radiator_still_uses_maximum_target(self):
        states = {"climate.radiator": self.state("heat", 23, ("off", "heat"))}
        control = self.controller(states)
        with patch.dict(NAMESPACE, Context=lambda: NS(id="test-context")):
            await control.apply("climate.radiator", True)
        self.assertEqual(control.hass.services.async_call.await_args.args,
                         ("climate", "set_temperature",
                          {"entity_id": "climate.radiator", "temperature": 45}))
