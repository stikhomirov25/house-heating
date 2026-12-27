"""Exercise pause cancellation against the controller with a minimal HA shell.

Run with: python3 -m unittest discover -s tests -v
"""
import ast
import asyncio
from datetime import datetime, timezone
import logging
import math
from pathlib import Path
import time
from types import SimpleNamespace as NS
import unittest
from unittest.mock import Mock


SOURCE = Path(__file__).parents[1] / "custom_components/house_heating/climate.py"
# Only HA's base entity and constants need replacing; run the production classes.
NAMESPACE = dict(
    asyncio=asyncio, math=math, time=time, datetime=datetime, timezone=timezone,
    callback=lambda f: f, ClimateEntity=type("ClimateEntity", (), {}),
    ClimateEntityFeature=NS(TARGET_TEMPERATURE=1), HVACMode=NS(HEAT="heat"),
    HVACAction=NS(IDLE="idle", HEATING="heating"),
    UnitOfTemperature=NS(CELSIUS="°C", FAHRENHEIT="°F"),
    HomeAssistantError=RuntimeError, GROUPS={"home": ("room_1",)},
    GROUP_NAMES={"home": "Весь дом"}, INVALID={"unknown", "unavailable"},
    _LOG=logging.getLogger(__name__),
)
TREE = ast.parse(SOURCE.read_text())
exec(compile(ast.Module(body=[n for n in TREE.body if isinstance(n, ast.ClassDef)],
                        type_ignores=[]), str(SOURCE), "exec"), NAMESPACE)
Controller, Thermostat = NAMESPACE["Controller"], NAMESPACE["Thermostat"]


class CancelPauseTests(unittest.IsolatedAsyncioTestCase):
    def controller(self, active=True):
        control = Controller.__new__(Controller)
        control.idle_checks = {}
        control.pending_off, control.floor_pauses, control.floor_keys = {}, {}, {}
        control.schedule_skip = ""
        control.deferred_step = ""
        control.active = active
        control.pause_until = time.time() + 1800
        control.closed = False
        control.revision = 0
        control.task = None
        control.targets = {"room_1": 23.0}
        control.requests = {"room_1": False}
        control.mapping = {}
        control.maintenance = set()
        control.rooms = {}
        control.radiators = {}
        control.refresh_history = Mock()
        control.boiler = "light.boiler"
        control.entities = []
        control.hysteresis = 1.0
        self.saved, self.commands = [], []
        self.temperature = 18.0
        control.store = NS(async_delay_save=Mock(
            side_effect=lambda snapshot, delay: self.saved.append(snapshot())))

        def update_requests():
            if control.active:
                control.requests["room_1"] = self.temperature < control.targets["room_1"]

        control.update_requests = update_requests
        control.heat = lambda: dict(control.requests)
        control.outputs = lambda heat: {
            "switch.floor": heat["room_1"], "light.boiler": heat["room_1"]}

        async def apply(key, on):
            self.commands.append((key, on))

        control.apply = apply
        control.hass = NS(async_create_task=asyncio.create_task)
        return control, Thermostat(control, "home")

    async def test_cancel_resumes_and_preserves_targets(self):
        control, entity = self.controller()
        control.update()
        await control.task
        self.assertEqual(self.commands, [])
        await entity.async_cancel_pause()
        await control.task
        self.assertEqual(control.targets, {"room_1": 23.0})
        self.assertTrue(control.active)
        self.assertEqual(self.commands, [("switch.floor", True), ("light.boiler", True)])
        self.assertEqual(self.saved[-1]["pause_until"], 0)
        self.assertIsNone(entity.extra_state_attributes["pause_until"])

    async def test_fresh_readings_can_stop_heat_and_boiler_stops_first(self):
        control, entity = self.controller()
        self.temperature = 25.0
        control.requests["room_1"] = True
        await entity.async_cancel_pause()
        await control.task
        self.assertEqual(self.commands, [("light.boiler", False), ("switch.floor", False)])

    async def test_inactive_control_stays_inactive_and_repeat_is_safe(self):
        control, entity = self.controller(active=False)
        await entity.async_cancel_pause()
        await control.task
        await entity.async_cancel_pause()
        await control.task
        self.assertFalse(control.active)
        self.assertEqual(self.commands, [])
        self.assertEqual(control.targets, {"room_1": 23.0})
        self.assertEqual(control.pause_until, 0)


if __name__ == "__main__":
    unittest.main()
