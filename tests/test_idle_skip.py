"""Simulate individual radiator feedback and saved schedule selections."""
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from test_cancel_pause import Controller, Thermostat, NAMESPACE


class FeedbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        c = self.c = Controller.__new__(Controller)
        self.states = {
            "climate.a": self.state("idle"),
            "climate.b": self.state("heating"),
            "climate.floor": self.state("idle"),
        }
        self.call = AsyncMock()
        self.notify = Mock()
        self.clock = 0
        c.hass = NS(states=NS(get=self.states.get), services=NS(async_call=self.call))
        c.protected = {"climate.floor"}
        c.last_command, c.expected_off, c.idle_checks = {}, {}, {}
        mocks = patch.dict(NAMESPACE, Context=lambda: NS(id="ctx"),
                           persistent_notification=NS(async_create=self.notify),
                           time=NS(monotonic=lambda: self.clock))
        mocks.start()
        self.addCleanup(mocks.stop)

    def state(self, action):
        return NS(state="heat", attributes=dict(hvac_action=action, temperature=35,
                  max_temp=35, hvac_modes=["heat","off"]))

    async def test_only_idle_radiator_retries_and_notifies_once(self):
        for second, count in [(0,0),(299,0),(300,1),(305,1),(600,2),(900,3),
                              (1199,3),(1200,3),(2400,3)]:
            self.clock = second
            for key in self.states:
                await self.c.apply(key, True)
            self.assertEqual(self.call.await_count, count)
            self.assertEqual(self.notify.call_count, int(second >= 1200))
        for call in self.call.await_args_list:
            self.assertEqual(call.args, ("climate","set_temperature",
                                         {"entity_id":"climate.a","temperature":35}))

    async def test_recovery_missing_feedback_and_end_of_demand(self):
        for action in ["heating",None,"idle"]:
            self.states["climate.a"] = self.state("idle")
            await self.c.apply("climate.a", True)
            self.clock += 310
            self.states["climate.a"] = self.state(action)
            await self.c.apply("climate.a", action != "idle")
            self.assertFalse(self.c.idle_checks)
        self.assertEqual(self.call.await_count, 1)
        self.assertEqual(self.call.await_args.args[2]["hvac_mode"], "off")
        self.notify.assert_not_called()

    async def test_skip_and_deferral_do_not_change_heating(self):
        c = self.c
        c.maintenance = set()
        c.floor_pauses = {}
        c.rooms, c.mapping, c.requests = {}, {}, {}
        c.active, c.pause_until, c.targets = True, 0, {"room_1":25}
        c.schedule_skip = c.deferred_step = ""
        c.save = Mock()
        home = Thermostat(c, "home")
        home.async_write_ha_state = Mock()
        key = "2026-12-17/home_preheat"
        await home.async_set_schedule_skip(key)
        await home.async_defer_schedule_step(key)
        self.assertEqual(c.snapshot()["schedule_skip"],key)
        self.assertEqual(c.snapshot()["deferred_step"],key)
        await home.async_set_schedule_skip("")
        self.assertEqual(c.snapshot()["schedule_skip"],"")
        self.assertEqual(c.snapshot()["deferred_step"],key)
        self.assertEqual(c.targets, {"room_1":25})
        self.call.assert_not_awaited()
