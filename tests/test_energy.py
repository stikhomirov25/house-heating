import sys
import time
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from test_cancel_pause import Controller, NAMESPACE, SOURCE

sys.path.insert(0, str(SOURCE.parent))
from energy import History, single_replacement, defer_switch, DAY
NAMESPACE["defer_switch"] = defer_switch


class Savings(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        c = self.c = Controller.__new__(Controller)
        self.states = {"a": NS(state="heat"), "b": NS(state="off"), "relay": NS(state="on")}
        c.hass = NS(states=NS(get=self.states.get))
        c.radiators = {"a": "x", "b": "y"}
        c.history = History(c.radiators, {}, time.time())
        c.idle_checks, c.explicit_until, c.shutdown_at = {}, {}, None
        c.targets = {"x": 21, "y": 21}
        c.reading = lambda room: 21.1 if room == "x" else 19.8
        c.active, c.closed, c.pause_until, c.revision = True, False, 0, 0
        c.boiler = "relay"
        c.pending_off = {}
        c.heat = lambda: self.desired
        c.outputs = lambda x: x
        c.apply = AsyncMock()

    async def test_shutdown_and_long_rest(self):
        self.desired = dict(a=False, b=False, relay=False)
        await self.c.run()
        self.c.apply.assert_awaited_once_with("relay", False)
        self.states["relay"].state = "off"
        self.c.shutdown_at -= 100
        self.c.apply.reset_mock()
        await self.c.run()
        self.c.apply.assert_awaited_once_with("relay", False)

    async def test_relay_does_not_confirm(self):
        self.desired = dict(a=False, b=False, relay=False)
        self.c.shutdown_at = time.monotonic() - 20
        await self.c.run()
        self.c.apply.assert_any_await("a", False)

    async def test_restart_reconciles_then_waits_for_path(self):
        self.desired = dict(a=False, b=True, relay=True)
        self.states["relay"].state = "off"
        self.c.history.event("a", "modes", time.time())
        await self.c.run()
        self.assertEqual([x.args for x in self.c.apply.await_args_list],
                         [("b", True), ("a", False)])
        self.states["b"].state = "heat"
        await self.c.run()
        self.c.apply.assert_awaited_with("relay", True)

    def test_guardrails(self):
        for on, temp in [(True, 19.8), (False, 21.1)]:
            self.assertTrue(defer_switch(899, 21, temp, on, False, True))
            self.assertFalse(defer_switch(900, 21, temp, on, False, True))
            self.assertFalse(defer_switch(10, 21, temp, on, True, True))
            self.assertFalse(defer_switch(10, 21, temp, on, False, False))
            self.assertFalse(defer_switch(10, 21, None, on, False, True))
        self.assertFalse(defer_switch(10, 21, 21.5, False, False, True))
        self.assertFalse(defer_switch(10, 21, 19, True, False, True))

    def test_same_room_swap_only(self):
        a = dict(rooms={"x": dict(radiators=["a"]), "y": dict(radiators=["b"])})
        b = dict(rooms={"x": dict(radiators=["z"]), "y": dict(radiators=["b"])})
        self.assertTrue(single_replacement(a, b))
        self.assertFalse(single_replacement(a, dict(b, floor="changed")))
        b["rooms"]["x"]["radiators"] = ["b"]
        self.assertFalse(single_replacement(a, b))

    def test_rolling_counters(self):
        h = History(["a"], {}, 0)
        h.event("a", "modes", 1)
        h.event("a", "repairs", DAY * 6 + 1)
        h = History(["a"], h.rows, DAY * 7)
        data = h.summary("a", 7 * DAY)
        self.assertEqual((data["switches_day"], data["switches_week"],
                          data["recoveries_day"]), (0, 1, 1))
        self.assertEqual(h.summary("a", 8 * DAY)["switches_week"], 0)

    def test_battery(self):
        h = History(["a"], {}, 0)
        self.assertFalse(h.sample("a", None, 0))
        for t in range(32 * 24):
            h.sample("a", 90 - t // 24, t * 3600)
        s = h.summary("a", 32 * DAY)
        self.assertEqual((s["drop_week"], s["drop_month"], s["estimated_days"]), (7, 30, 59))
        h.sample("a", 100, 32 * DAY)
        self.assertIsNone(h.summary("a", 32 * DAY)["estimated_days"])

    async def test_short_reversal_and_priority(self):
        self.c.history.event("a", "modes", time.time())
        self.states["b"].state = "heat"
        self.desired = dict(a=False, b=True, relay=True)
        await self.c.run()
        self.c.apply.assert_any_await("b", True)
        self.assertNotIn(("a", False), [a.args for a in self.c.apply.await_args_list])
        self.c.explicit_until["x"] = time.monotonic() + 10
        await self.c.run()
        self.c.apply.assert_any_await("a", False)

    async def test_unknown_relay_falls_back_to_room_control(self):
        self.states["relay"].state = "unavailable"
        self.desired = dict(a=False, b=False, relay=False)
        await self.c.run()
        self.c.apply.assert_any_await("a", False)
