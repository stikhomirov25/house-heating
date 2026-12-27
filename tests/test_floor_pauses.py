"""Simulate local and global pauses using the production controller."""
import sys
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch, Mock, AsyncMock

from test_cancel_pause import Controller, Thermostat, NAMESPACE, SOURCE

sys.path.insert(0, str(SOURCE.parent))
import zones


class FloorPauses(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 1800000000
        env = patch.dict(NAMESPACE, Room=zones.Room, HYSTERESIS_C=1, GROUPS=zones.GROUPS,
                         GROUP_NAMES=zones.GROUP_NAMES, demands=zones.demands,
                         average=zones.average, outputs=zones.outputs,
                         ClimateEntityFeature=NS(TARGET_TEMPERATURE=1, PRESET_MODE=16),
                         Store=Mock(), persistent_notification=Mock(),
                         time=NS(time=lambda: self.now, monotonic=lambda: self.now))
        env.start()
        self.addCleanup(env.stop)
        self.config = dict(rooms={k:dict(name=k, floor=n, sensors=[k])
                                  for k,n in zones.SLOTS.items()},
                           boiler="switch.boiler",floor="switch.floor")
        self.config["rooms"]["room_7"]["floor_climate"] = "climate.mat"
        self.config["rooms"]["room_8"]["floor_climate"] = "climate.second"
        self.config["rooms"]["room_1"]["radiators"] = ["climate.first"]
        self.config["rooms"]["room_9"]["radiators"] = ["climate.valve"]
        self.values = dict.fromkeys(zones.SLOTS, 26)
        self.values.update(room_7=18, room_9=25.7)
        self.hass = NS(states=NS(get=lambda k:NS(state=str(self.values.get(k,"off")),attributes={})))
        self.c = Controller(self.hass, self.config, "test")
        self.c.active = True
        self.c.targets = dict.fromkeys(zones.SLOTS, 25)
        self.c.refresh_history = Mock()
        self.c.schedule = Mock()
        self.c.apply = AsyncMock()
        self.c.hold = lambda *a: False
        self.home = Thermostat(self.c,"home")
        self.mat = Thermostat(self.c,"room_7")

    def report(self, key="climate.mat", value="off", user=None, old="heat"):
        self.values[key] = value
        self.c.changed(NS(data=dict(old_state=NS(state=old,attributes={}),
                                    new_state=NS(entity_id=key, state=value, attributes={},
                                                 context=NS(user_id=user,id="external")))))

    def advance(self, seconds):
        self.now += seconds
        self.c.tick(None)

    async def test_short_off_then_heat(self):
        self.report()
        self.assertTrue(self.mat.extra_state_attributes["floor_control_blocked"])
        self.assertFalse(self.c.paused)
        self.assertFalse(self.home.extra_state_attributes["floor_pauses"])
        self.values["room_8"] = 17
        await self.c.run()
        self.c.apply.assert_any_await("climate.valve",False)
        self.c.apply.assert_any_await("climate.second",True)
        self.assertNotIn("climate.mat", [a.args[0] for a in self.c.apply.await_args_list])
        self.advance(18)
        self.report(value="heat", old="off")
        self.advance(20)
        self.assertFalse(self.mat.extra_state_attributes["floor_control_blocked"])
        self.assertTrue(self.c.outputs(self.c.heat())["climate.mat"])
        self.assertFalse(self.c.paused)

    async def test_confirm_expire_restore(self):
        self.report()
        self.advance(29)
        self.assertFalse(self.c.floor_pauses)
        self.advance(1)
        self.assertIn("room_7",self.home.extra_state_attributes["floor_pauses"])
        self.assertFalse(self.c.outputs(self.c.heat())[self.c.boiler])
        self.assertNotIn("climate.mat", self.c.outputs(self.c.heat()))
        saved = self.c.snapshot()
        fresh = Controller(self.hass,self.config,"test")
        fresh.restore_pauses(saved)
        self.assertEqual(fresh.floor_pauses, self.c.floor_pauses)
        self.advance(1770)
        fresh.restore_pauses(saved)
        self.assertFalse(fresh.floor_pauses)
        self.assertTrue(self.c.outputs(self.c.heat())[self.c.boiler])
        self.assertFalse(self.c.floor_pauses)

    async def test_independent_pauses(self):
        self.report(user="manual")
        self.report("climate.second",user="manual")
        self.report(self.c.boiler,user="manual",old="on")
        self.assertTrue(self.c.paused)
        await self.c.run()
        self.c.apply.assert_not_awaited()
        await self.home.async_cancel_pause()
        self.assertFalse(self.c.paused)
        self.assertEqual(len(self.c.floor_pauses),2)
        await self.mat.async_cancel_pause()
        self.assertEqual(list(self.c.floor_pauses), ["climate.second"])
        self.assertTrue(self.c.outputs(self.c.heat())["climate.mat"])

    async def test_shared_floor_does_not_block_radiator(self):
        self.values.update(room_1=18,room_2=17,room_7=26)
        self.report(self.c.floor,user="manual",old="on")
        plan=self.c.outputs(self.c.heat())
        self.assertNotIn(self.c.floor,plan)
        self.assertTrue(plan["climate.first"] and plan[self.c.boiler])
        self.assertFalse(self.c.heat()["room_2"])
        await Thermostat(self.c,"floor1").async_cancel_pause()
        self.assertTrue(self.c.outputs(self.c.heat())[self.c.floor])

    async def test_missing_or_own_report(self):
        self.c.expected_off["climate.mat"]=("own",self.now+30)
        self.report()
        self.assertFalse(self.c.pending_off)
        self.report()
        self.report(value="unavailable",old="off")
        self.report(old="unavailable")
        self.advance(31)
        self.assertFalse(self.c.floor_pauses or self.c.pending_off or self.c.paused)

    async def test_physical_boiler_off(self):
        self.report(self.c.boiler,old="on")
        await self.c.run()
        self.c.apply.assert_not_awaited()
        self.advance(31)
        self.assertTrue(self.c.paused)
        self.advance(1769)
        self.assertFalse(self.c.paused)
