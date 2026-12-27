import asyncio
import logging
import math
import time
from datetime import timedelta, datetime, timezone

import voluptuous as vol
from homeassistant.components import persistent_notification
from homeassistant.components.climate import ClimateEntity, ClimateEntityFeature, HVACMode, HVACAction
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import Context, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_platform
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.helpers.storage import Store

from .energy import History, defer_switch, single_replacement
from .zones import Room, GROUPS, GROUP_NAMES, average, demands, outputs, HYSTERESIS_C

_LOG = logging.getLogger(__name__)
INVALID = {"unavailable", "unknown"}


async def async_setup_entry(hass, entry, async_add_entities):
    entity_platform.async_get_current_platform().async_register_entity_service(
        "cancel_pause", {}, "async_cancel_pause"
    )
    entity_platform.async_get_current_platform().async_register_entity_service(
        "set_schedule_skip", {vol.Required("event_key"): vol.All(str, vol.Length(max=80))},
        "async_set_schedule_skip"
    )
    entity_platform.async_get_current_platform().async_register_entity_service(
        "defer_schedule_step", {vol.Required("event_key"): vol.All(str, vol.Length(max=80))},
        "async_defer_schedule_step"
    )
    control = Controller(hass, entry.data, entry.entry_id)
    control.hysteresis = entry.options.get("hysteresis", HYSTERESIS_C)
    saved = await control.store.async_load() or {}
    control.schedule_skip = saved.get("schedule_skip", "")
    control.deferred_step = saved.get("deferred_step", "")
    control.targets.update(saved.get("targets", {}))
    control.restore_maintenance(saved)
    control.restore_pauses(saved)
    previous = saved.get("mapping")
    control.active = saved.get("active", False) and (
        previous == control.mapping or single_replacement(previous, control.mapping))
    await control.init_history(entry)
    if control.active:
        control.requests.update({k: k not in control.maintenance
                                 and saved.get("requests", {}).get(k) is True
                                 for k in control.rooms})
        if previous != control.mapping:
            control.save()
    entities = [Thermostat(control, key) for key in GROUPS]
    control.entities = entities
    async_add_entities(entities)
    watched = list(control.outputs(dict.fromkeys(control.rooms, False)))
    watched.extend(s for room in control.rooms.values() for s in room.sensors)
    entry.async_on_unload(async_track_state_change_event(hass, watched, control.changed))
    entry.async_on_unload(async_track_time_interval(hass, control.tick, timedelta(seconds=5)))
    entry.async_on_unload(control.stop)


class Controller:
    def __init__(self, hass, config, entry_id):
        self.mapping = dict(config)
        self.rooms = {key: Room(**room) for key, room in config["rooms"].items()}
        self.floor = config["floor"]
        self.boiler = config["boiler"]
        self.protected = {self.boiler, self.floor, *(r.floor_climate for r in self.rooms.values() if r.floor_climate)}
        self.hass = hass
        self.store = Store(hass, 1, f"house_heating.targets.{entry_id}")
        self.targets = dict.fromkeys(self.rooms, 19.0)
        self.hysteresis = HYSTERESIS_C
        self.requests = dict.fromkeys(self.rooms, False)
        self.entities = []
        self.active = False
        self.pause_until = 0
        self.floor_pauses = {}
        self.pending_off = {}
        self.floor_keys = {"floor1": self.floor, **{
            k: r.floor_climate for k, r in self.rooms.items() if r.floor_climate}}
        self.schedule_skip = ""
        self.deferred_step = ""
        self.idle_checks = {}
        self.expected_off = {}
        self.last_command = {}
        self.task = None
        self.revision = 0
        self.closed = False
        self.radiators = {r: k for k, room in self.rooms.items() for r in room.radiators}
        self.explicit_until = {}
        self.last_summary = 0
        self.shutdown_at = None
        self.maintenance = set()
        self.room_outputs = {k: tuple(r.radiators) + ((r.floor_climate,) if r.floor_climate else ())
                             for k, r in self.rooms.items()}

    def restore_maintenance(self, saved):
        self.maintenance = set(saved.get("maintenance", ())).intersection(self.rooms)

    def restore_pauses(self, saved):
        self.pause_until = saved.get("pause_until", 0)
        now = time.time()
        self.floor_pauses = {key: until for key, until in saved.get("floor_pauses", {}).items()
                             if key in self.floor_keys.values() and until > now
                             and not self.excluded(key)}

    def begin_pause(self, key, since):
        self.pending_off.pop(key, None)
        if key == self.boiler:
            self.idle_checks.clear()
            self.pause_until = since + 1800
        else:
            self.floor_pauses[key] = since + 1800
        self.save()

    def check_pauses(self):
        now = time.time()
        for key, since in list(self.pending_off.items()):
            state = self.hass.states.get(key)
            if not state or state.state != "off" or self.excluded(key):
                self.pending_off.pop(key)
            elif now - since >= 30:
                self.begin_pause(key, since)
        for key, until in list(self.floor_pauses.items()):
            if now >= until:
                del self.floor_pauses[key]
                self.save()

    def blocked_floor(self, key):
        return key in self.pending_off or key in self.floor_pauses

    def excluded(self, key):
        return any(key in self.room_outputs[k] for k in self.maintenance)

    def set_maintenance(self, key, enabled):
        if enabled == (key in self.maintenance):
            return
        if enabled:
            self.maintenance.add(key)
        else:
            self.maintenance.remove(key)
        self.requests[key] = False
        self.explicit_until[key] = time.monotonic() + 30
        for entity in self.room_outputs[key]:
            self.pending_off.pop(entity, None)
            self.floor_pauses.pop(entity, None)
            self.idle_checks.pop(entity, None)
            self.last_command.pop(entity, None)
            self.expected_off.pop(entity, None)
            if enabled and entity in self.radiators:
                for prefix in ("house_heating_idle_", "radiator_drain_"):
                    persistent_notification.async_dismiss(
                        self.hass, prefix + entity.replace(".", "_"))
        self.last_summary = 0
        self.save()
        self.update()

    async def init_history(self, entry):
        self.history_store = Store(self.hass, 1, f"house_heating.radiators.{entry.entry_id}")
        self.history = History(self.radiators, await self.history_store.async_load() or {}, time.time())
        self.stats = {}
        self.refresh_history()
        entry.async_on_unload(self.hass.bus.async_listen(
            "house_heating_recovery", self.recovery))

    @callback
    def recovery(self, event):
        key = event.data.get("entity_id")
        if key in self.radiators and not self.excluded(key):
            self.record(key, "repairs")
            self.explicit_until[self.radiators[key]] = time.monotonic() + 90

    def record(self, key, kind):
        self.history.event(key, kind, time.time())
        self.history_store.async_delay_save(lambda: self.history.rows, 2)
        self.last_summary = 0

    def refresh_history(self):
        now = time.time()
        if 0 <= now - self.last_summary < 60:
            return
        self.last_summary = now
        for key in self.radiators:
            if self.excluded(key):
                continue
            # Standard Zigbee2MQTT entity naming. Never treat missing data as zero.
            battery = self.hass.states.get("sensor." + key.split(".", 1)[1] + "_battery")
            row = self.history.rows[key]
            try:
                value = float(battery.state) if battery else None
            except (TypeError, ValueError):
                value = None
            changed = self.history.sample(key, value, now)
            info = self.history.summary(key, now)
            self.stats[key] = info
            loss = info["drop_week"]
            if loss is not None and loss >= 10 and now - row.get("alert", 0) >= 7 * 86400:
                state = self.hass.states.get(key)
                name = state.name if state else key
                persistent_notification.async_create(
                    self.hass, f"{name}: за неделю потеряно {loss:g} п. п. заряда. "
                    "Проверьте батарейки и частоту срабатываний.",
                    title="Климат дома · Быстрый разряд",
                    notification_id="radiator_drain_" + key.replace(".", "_"))
                row["alert"] = now
                changed = True
            if changed:
                self.history_store.async_delay_save(lambda: self.history.rows, 2)

    def outputs(self, heat):
        # A disconnected actuator must receive neither an open nor a close command.
        effective = {k: v and k not in self.maintenance for k, v in heat.items()}
        wanted = outputs(effective, self.rooms, self.floor, self.boiler)
        return {key: on for key, on in wanted.items()
                if not self.excluded(key) and not self.blocked_floor(key)}

    def snapshot(self):
        return {"maintenance": sorted(self.maintenance), "schedule_skip": self.schedule_skip,
                "deferred_step": self.deferred_step, "mapping": self.mapping,
                "requests": dict(self.requests), "targets": dict(self.targets),
                "pause_until": self.pause_until, "floor_pauses": dict(self.floor_pauses),
                "active": self.active}

    def save(self):
        self.store.async_delay_save(self.snapshot, 0)

    def reading(self, key):
        values = []
        for sensor in self.rooms[key].sensors:
            state = self.hass.states.get(sensor)
            if state:
                try:
                    value = float(state.state)
                except ValueError:
                    continue
                if state.attributes.get("unit_of_measurement") == "°F":
                    value = (value - 32) * 5 / 9
                if math.isfinite(value):
                    values.append(value)
        return average(values)

    def heat(self):
        readings = {k: None if k in self.maintenance else self.reading(k) for k in self.rooms}
        heat = demands(self.targets, readings, self.requests, self.hysteresis)
        # A paused floor cannot call for boiler heat by itself. A separate
        # radiator in the same room must still be able to request heat.
        for k, room in self.rooms.items():
            paths = [room.floor_climate] if room.floor_climate else []
            if k in GROUPS["floor1"]:
                paths.append(self.floor)
            if not room.radiators and paths and all(self.blocked_floor(p) for p in paths):
                heat[k] = False
        return heat

    def update_requests(self):
        if not self.active:
            return
        readings = {k: self.reading(k) for k in self.rooms}
        next_requests = demands(self.targets, readings, self.requests, self.hysteresis)
        # Missing sensors suppress output. Keep the last latch through startup
        # so a sensor returning inside the band resumes its previous cycle.
        for key, temperature in readings.items():
            if key in self.maintenance:
                next_requests[key] = False
            elif temperature is None:
                next_requests[key] = self.requests[key]
        if self.requests != next_requests:
            self.requests = next_requests
            self.save()

    @property
    def paused(self):
        return time.time() < self.pause_until

    @callback
    def changed(self, event):
        old, new = (event.data.get(k) for k in ("old_state", "new_state"))
        if not new:
            if old:
                self.idle_checks.pop(old.entity_id, None)
                self.pending_off.pop(old.entity_id, None)
            return
        if new.attributes.get("hvac_action") != "idle" or new.state != "heat":
            self.idle_checks.pop(new.entity_id, None)
        key = new.entity_id
        if new.state != "off":
            self.pending_off.pop(key, None)
        if self.excluded(key):
            return
        if (key in self.radiators and old and old.state != new.state
                and old.state not in INVALID and new.state not in INVALID
                and (old.state == "off" or new.state == "off")):
            self.record(key, "modes")
        if old and (old.state != new.state or old.attributes.get("temperature") != new.attributes.get("temperature")):
            self.last_command.pop(key, None)
        if (self.active and key in self.protected and new.state == "off"
                and old and old.state not in INVALID | {"off"}):
            expected = self.expected_off.pop(key, None)
            own = expected and (new.context.id == expected[0] or
                                (not new.context.user_id and time.monotonic() < expected[1]))
            if not own:
                if new.context.user_id:
                    self.begin_pause(key, time.time())
                elif key not in self.floor_pauses and not (key == self.boiler and self.paused):
                    # Do not undo a physical switch-off during confirmation.
                    # A transient off report followed by heat/on cancels it.
                    self.pending_off[key] = time.time()
        self.update()

    @callback
    def tick(self, now):
        if self.pending_off or self.floor_pauses:
            self.check_pauses()
            self.update()
            return
        self.refresh()
        self.schedule()

    def refresh(self):
        self.refresh_history()
        self.update_requests()
        for entity in self.entities:
            if entity.hass is not None and entity.entity_id and entity.ready:
                entity.async_write_ha_state()

    def update(self):
        self.revision += 1
        self.refresh()
        self.schedule()

    def schedule(self):
        if not self.closed and (self.task is None or self.task.done()):
            self.task = self.hass.async_create_task(self.run())

    def stop(self):
        self.closed = True
        if self.task:
            self.task.cancel()

    def path_on(self, key):
        state = self.hass.states.get(key)
        return bool(state and state.state in ("on", "heat", "heat_cool"))

    def hold(self, key, desired):
        # Do not freeze any valve unless the boiler relay is confirmed off.
        boiler = self.hass.states.get(self.boiler)
        if not boiler or boiler.state not in ("on", "off"):
            return False
        if boiler.state == "off":
            return not desired[self.boiler]
        if not desired[self.boiler]:
            # Allow for delayed relay reports, then fall back to normal control.
            return self.shutdown_at is not None and time.monotonic() - self.shutdown_at < 15
        state = self.hass.states.get(key)
        if not state or state.state not in ("heat", "off"):
            return False
        if (state.state == "heat") == desired[key]:
            return False
        room = self.radiators[key]
        modes = self.history.rows[key]["modes"]
        if not modes:
            return False
        other = any(on and k not in (key, self.boiler) and self.path_on(k)
                    for k, on in desired.items())
        return defer_switch(time.time() - modes[-1], self.targets[room],
                            self.reading(room), desired[key],
                            self.explicit_until.get(room, 0) > time.monotonic(), other)

    async def run(self):
        while (self.active and not self.paused and not self.closed
               and self.boiler not in self.pending_off):
            revision = self.revision
            desired = self.outputs(self.heat())
            # Stop the boiler before closing paths; open paths before starting it.
            paths = [k for k in desired if k != self.boiler]
            if desired[self.boiler]:
                self.shutdown_at = None
                order = sorted(paths, key=lambda k: not desired[k]) + [self.boiler]
            else:
                if self.radiators and self.shutdown_at is None:
                    self.shutdown_at = time.monotonic()
                order = [self.boiler, *paths]
            for key in order:
                if self.paused or self.closed or self.boiler in self.pending_off:
                    return
                if revision != self.revision:
                    # Device acknowledgements can arrive during a blocking call.
                    # Restart only if the required outputs actually changed.
                    if desired != self.outputs(self.heat()):
                        break
                    revision = self.revision
                try:
                    if key in self.radiators and self.hold(key, desired):
                        self.idle_checks.pop(key, None)
                        continue
                    if (key == self.boiler and desired[key] and self.radiators
                            and not self.path_on(key)
                            and not any(desired[k] and self.path_on(k) for k in paths)):
                        # Await at least one requested path's mode acknowledgement.
                        continue
                    await self.apply(key, desired[key])
                except (HomeAssistantError, ValueError, TypeError) as err:
                    _LOG.warning("Ошибка управления %s: %s", key, err)
            if revision == self.revision:
                return
            await asyncio.sleep(0)

    def retry_idle(self, key, state):
        """One retry per five minutes, independently for each radiator."""
        now = time.monotonic()
        since, attempts = self.idle_checks.setdefault(key, (now, 0))
        if now - since < 300 or attempts > 3:
            return False
        self.idle_checks[key] = (now, attempts + 1)
        if attempts < 3:
            if hasattr(self, "history"):
                self.record(key, "repairs")
            _LOG.info("Повтор команды нагрева %s (%d/3)", key, attempts + 1)
            return True
        name = state.attributes.get("friendly_name") or key
        persistent_notification.async_create(
            self.hass,
            f"{name} ({key}) сообщает об ожидании 20 минут при запросе тепла. "
            "После трёх повторов нагрев не подтверждён. Проверьте связь и клапан.",
            title="Климат дома · Проверьте радиатор",
            notification_id=f"house_heating_idle_{key.replace('.', '_')}",
        )
        return False

    async def apply(self, key, on):
        state = self.hass.states.get(key)
        if not (on and key not in self.protected and state and state.state == "heat"
                and state.attributes.get("hvac_action") == "idle"
                and state.attributes.get("temperature") == state.attributes.get("max_temp")):
            self.idle_checks.pop(key, None)
        if not state or state.state in INVALID:
            return
        domain = key.split(".")[0]
        data = {"entity_id": key}
        if domain == "climate":
            modes = state.attributes.get("hvac_modes", ())
            radiator = key not in self.protected
            mode = "heat" if on or (radiator and "off" not in modes) else "off"
            if on and not radiator and "heat" not in modes and "heat_cool" in modes:
                mode = "heat_cool"
            if mode not in modes:
                raise ValueError(f"Устройство не поддерживает режим {mode}")
            # Floor thermostats retain the target selected in HA or on the device.
            # The room controller only switches their HVAC mode.
            if state.state != mode:
                service = "set_hvac_mode"
                data["hvac_mode"] = mode
            elif radiator and mode == "heat":
                target = state.attributes.get("max_temp" if on else "min_temp")
                if target is None:
                    raise ValueError("Границы уставки термоголовки недоступны")
                if state.attributes.get("temperature") == target:
                    if not (on and state.attributes.get("hvac_action") == "idle"
                            and self.retry_idle(key, state)):
                        return
                service = "set_temperature"
                data["temperature"] = target
            else:
                return
        else:
            mode = "on" if on else "off"
            if state.state == mode:
                return
            service = "turn_" + mode
        signature = (service, tuple(data.items()))
        now = time.monotonic()
        previous = self.last_command.get(key)
        if previous and previous[0] == signature and now - previous[1] < 5:
            return
        self.last_command[key] = (signature, now)
        context = Context()
        if key in self.protected:
            if not on:
                self.expected_off[key] = (context.id, now + 30)
            else:
                self.expected_off.pop(key, None)
        try:
            await self.hass.services.async_call(domain, service, data, blocking=True, context=context)
        except Exception:
            self.expected_off.pop(key, None)
            raise


class Thermostat(ClimateEntity):
    _attr_should_poll = False
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_supported_features = ClimateEntityFeature.TARGET_TEMPERATURE
    _attr_hvac_modes = [HVACMode.HEAT]
    _attr_hvac_mode = HVACMode.HEAT
    _attr_target_temperature_step = 1.0
    _attr_precision = 0.1
    _attr_min_temp = 5
    _attr_max_temp = 30

    def __init__(self, control, key):
        self.control = control
        self.key = key
        self.members = GROUPS[key]
        if key in control.rooms:
            self._attr_supported_features |= ClimateEntityFeature.PRESET_MODE
            self._attr_preset_modes = ["none", "Ремонт"]
        self.entity_id = f"climate.house_heating_{key}"
        self._attr_unique_id = f"house_heating_{key}"
        self._attr_name = control.rooms[key].name if key in control.rooms else GROUP_NAMES[key]
        self.ready = False

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.ready = True

    @property
    def current_temperature(self):
        return average(self.control.reading(k) for k in self.members)

    @property
    def preset_mode(self):
        if self.key in self.control.rooms:
            return "Ремонт" if self.key in self.control.maintenance else "none"
        return None

    async def async_set_preset_mode(self, preset_mode):
        if self.key not in self.control.rooms or preset_mode not in ("none", "Ремонт"):
            raise HomeAssistantError("Выберите отдельную комнату и режим")
        self.control.set_maintenance(self.key, preset_mode == "Ремонт")

    @property
    def target_temperature(self):
        active = [k for k in self.members if k not in self.control.maintenance]
        return average(self.control.targets[k] for k in (active or self.members))

    @property
    def hvac_action(self):
        if not self.control.active or self.control.paused:
            return HVACAction.IDLE
        heat = self.control.heat()
        return HVACAction.HEATING if any(heat[k] for k in self.members) else HVACAction.IDLE

    @property
    def extra_state_attributes(self):
        until = self.control.pause_until
        disabled = self.key in self.control.maintenance
        diagnostics = {"maintenance": disabled}
        if self.key == "home":
            diagnostics["maintenance_rooms"] = sorted(self.control.maintenance)
            diagnostics["floor_pauses"] = {
                zone: datetime.fromtimestamp(self.control.floor_pauses[key], timezone.utc).isoformat()
                for zone, key in self.control.floor_keys.items() if key in self.control.floor_pauses}
        floor = self.control.floor_keys.get(self.key)
        if floor:
            local = self.control.floor_pauses.get(floor)
            diagnostics["floor_pause_until"] = (
                datetime.fromtimestamp(local, timezone.utc).isoformat() if local else None)
            diagnostics["floor_control_blocked"] = self.control.blocked_floor(floor)
        if self.key == "home" and hasattr(self.control, "stats"):
            diagnostics["radiator_stats"] = dict(self.control.stats)
        return {**diagnostics, **({"schedule_skip": self.control.schedule_skip, "deferred_step": self.control.deferred_step} if self.key == "home" else {}),
                "pause_until": datetime.fromtimestamp(until, timezone.utc).isoformat() if self.control.paused else None,
                "control_active": self.control.active and not disabled, "hysteresis": self.control.hysteresis}

    async def async_set_hvac_mode(self, hvac_mode):
        if hvac_mode != HVACMode.HEAT:
            raise HomeAssistantError("Поддерживается только отопление")

    async def async_set_schedule_skip(self, event_key):
        if self.key != "home":
            raise HomeAssistantError("Выберите термостат всего дома")
        self.control.schedule_skip = event_key
        self.control.save()
        self.async_write_ha_state()

    async def async_defer_schedule_step(self, event_key):
        if self.key != "home":
            raise HomeAssistantError("Выберите термостат всего дома")
        self.control.deferred_step = event_key
        self.control.save()
        self.async_write_ha_state()

    async def async_cancel_pause(self):
        """Resume automatic control without changing targets or activation."""
        if self.key == "home":
            self.control.pause_until = 0
            self.control.pending_off.pop(self.control.boiler, None)
        elif self.key in self.control.floor_keys:
            floor = self.control.floor_keys[self.key]
            self.control.floor_pauses.pop(floor, None)
            self.control.pending_off.pop(floor, None)
        else:
            raise HomeAssistantError("Выберите весь дом, первый этаж или комнату с тёплым полом")
        self.control.save()
        self.control.update()

    async def async_set_temperature(self, **kwargs):
        target = float(kwargs[ATTR_TEMPERATURE])
        if not self.min_temp <= target <= self.max_temp:
            raise HomeAssistantError("Допустимый диапазон 5–30 °C")
        if not self.control.active and self.key != "home":
            raise HomeAssistantError("Для первого запуска задайте температуру всего дома")
        for key in self.members:
            if key in self.control.maintenance:
                continue
            self.control.targets[key] = target
            self.control.explicit_until[key] = time.monotonic() + 30
        self.control.active = True
        self.control.save()
        self.control.update()
