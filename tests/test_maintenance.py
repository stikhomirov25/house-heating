"""Run production demand, actuator selection and preset code in the HA test shell."""
import sys
import unittest
from unittest.mock import patch, Mock, AsyncMock
from types import SimpleNamespace as NS
from test_cancel_pause import Controller, Thermostat, NAMESPACE, SOURCE

sys.path.insert(0, str(SOURCE.parent))
import zones


class Maintenance(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        env = patch.dict(NAMESPACE, Room=zones.Room, HYSTERESIS_C=zones.HYSTERESIS_C, GROUPS=zones.GROUPS,
                         GROUP_NAMES=zones.GROUP_NAMES, demands=zones.demands,
                         average=zones.average, outputs=zones.outputs,
                         ClimateEntityFeature=NS(TARGET_TEMPERATURE=1, PRESET_MODE=16),
                         Store=Mock(), persistent_notification=Mock(),
                         ATTR_TEMPERATURE="temperature")
        env.start()
        self.addCleanup(env.stop)
        self.config = dict(rooms={k:dict(name=k, floor=n, sensors=[k],
                                          radiators=["climate." + k],
                                          floor_climate="climate.mat" if k=="room_5" else "")
                                  for k,n in zones.SLOTS.items()},
                           boiler="switch.boiler",floor="switch.floor")
        self.temp = dict.fromkeys(zones.SLOTS, 26)
        self.temp["room_5"] = 20
        self.hass = NS(states=NS(get=lambda k:NS(state=str(self.temp.get(k, "off")),attributes={})))
        self.c = Controller(self.hass, self.config, "test")
        self.c.active = True
        self.c.targets = dict.fromkeys(zones.SLOTS, 26)
        self.c.refresh_history = Mock()
        self.c.schedule = Mock()
        self.room = Thermostat(self.c,"room_5")
        self.home = Thermostat(self.c,"home")
        self.home.min_temp, self.home.max_temp = 5,30

    async def freeze(self):
        await self.room.async_set_preset_mode("Ремонт")

    async def test_only_cold_room_does_not_start_boiler(self):
        c = self.c
        c.update_requests()
        self.assertTrue(c.outputs(c.heat())[c.boiler])
        c.idle_checks["climate.room_5"] = (0,1)
        await self.freeze()
        self.assertFalse(c.idle_checks)
        self.assertFalse(c.requests["room_5"])
        self.assertFalse(self.room.extra_state_attributes["control_active"])
        self.assertEqual(self.room.preset_mode, "Ремонт")
        self.assertFalse(c.outputs(c.heat())[c.boiler])
        self.assertEqual(self.room.current_temperature, 20)
        self.assertEqual(self.home.current_temperature, 25.4)
        self.assertEqual(Thermostat(c,"floor2").current_temperature, 25.0)
        c.apply = AsyncMock()
        await c.run()
        self.assertTrue(all(call.args[0] not in ("climate.room_5","climate.mat")
                            for call in c.apply.await_args_list))

    async def test_other_room_and_restart(self):
        await self.freeze()
        self.temp["room_2"] = 19
        c = Controller(self.hass, self.config, "test")
        c.targets.update(self.c.targets)
        c.restore_maintenance(self.c.snapshot())
        plan = c.outputs(c.heat())
        self.assertTrue(plan[c.boiler] and plan[c.floor])
        self.assertNotIn("climate.mat", plan)
        self.assertNotIn("climate.room_5", plan)
        self.assertTrue(plan["climate.room_2"])
        self.assertFalse(c.heat()["room_5"])

    async def test_schedule_and_resume(self):
        await self.freeze()
        await self.home.async_set_temperature(temperature=22)
        self.assertEqual(self.home.target_temperature, 22)
        self.assertEqual(self.room.target_temperature, 26)
        await self.room.async_set_preset_mode("none")
        self.assertTrue(self.c.requests["room_5"])
        self.assertTrue(self.c.outputs(self.c.heat())["climate.mat"])

    async def test_frozen_floor_cannot_pause_house(self):
        await self.freeze()
        self.c.changed(NS(data=dict(old_state=NS(state="heat"),
                                    new_state=NS(entity_id="climate.mat", state="off", attributes={}))))
        self.assertFalse(self.c.paused)

    async def test_no_demand_even_if_all_frozen(self):
        for k in zones.SLOTS:
            self.temp[k] = 15
            self.c.set_maintenance(k,True)
        self.assertEqual(self.c.outputs(self.c.heat()), {"switch.boiler":False,"switch.floor":False})
        self.assertEqual(self.home.current_temperature,15)
        self.assertFalse(any(self.c.requests.values()))
