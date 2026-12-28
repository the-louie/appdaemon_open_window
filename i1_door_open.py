"""
Warn when a door has been left open too long, scaled by outside temperature (T-65).

A separate app from TemperatureWindowNotification, in the same repo so it shares
the byte-identical notification_policy / irisone_bus / ha_states copies. The
rules live in door_rules.py (pure, tested without AppDaemon).

Owner answers 2026-12-02: one band set for all doors, repeat every 15 min while
the door stays open, no motion hold-off.

Configuration example:
door_open_too_long:
  module: i1_door_open
  class: DoorOpenTooLong
  persons:
    - name: anna
      notify: mobile_app_phone_a
    - name: bo
      notify: mobile_app_phone_b
      reporting_entity: sensor.phone_b_battery_level   # optional, see below
    - name: child
      notify: mobile_app_phone_c
      only_when_away: [anna, bo]         # told only when home and all of these are away;
                                         # the names in irisone.presence_<name>
  silent_after_s: 172800               # a phone whose reporting_entity has not updated
                                       # this long gets no warnings until it reports again
  temperature:
    sensor: sensor.ute_temperatur        # required, must exist
    fallback: weather.forecast_home      # optional; its `temperature` attribute
    max_age_s: 3600                      # last good primary value is used this long
  bands:                                 # optional, defaults below
    - {below: 0, minutes: 2}
    - {below: 10, minutes: 3}
    - {below: 20, minutes: 10}
    - {below: null, minutes: 10, only_when_empty: true}   # >= 20 C: only when nobody is home
  unknown_temp_minutes: 3
  repeat_after_s: 900
  mute_s: 43200                        # 'Tysta' on a warning mutes all door warnings this long
  urgent_when_house_empty: true
  doors:
    - entity: binary_sensor.patio_door
      name: Altandörren
  state_file: /conf/door_open_door_open_too_long.json
  notification_channel: temperature_alerts
"""

import json
import os
import time
import traceback

import appdaemon.plugins.hass.hassapi as hass

import door_rules as rules
import ha_states
import irisone_bus
import message_gate
import notification_policy as policy

ANYONE_HOME = f"{irisone_bus.DOMAIN}.presence_anyone_home"
ACTION_PREFIX = "DOOR_MUTE"
DEFAULT_MUTE_S = 12 * 3600
DEFAULT_SILENT_AFTER_S = 48 * 3600
KNOWN_KEYS = {
    "module", "class", "persons", "temperature", "bands", "unknown_temp_minutes",
    "repeat_after_s", "urgent_when_house_empty", "urgent_when_unsure_s", "doors", "state_file",
    "notification_channel", "notification_priority", "quiet_hours", "quiet_start",
    "quiet_end", "mute_s", "silent_after_s", "priority", "log", "dependencies", "global_dependencies", "plugin",
    "name", "config_path",  # AppDaemon 4.5 injects these into args
}


def home_alone(domain, target, adults, now):
    """Is the person behind `target` home, and every one of `adults` surely away?

    `adults` are the names in irisone.presence_<name>. Anything unknown is a no: the
    adults get the warning whatever this says, so a child is only told when it is certain.
    """
    if irisone_bus.in_home_for_target(domain, target, now) is not True:
        return False
    return all(irisone_bus.read_fact(domain.get(f"{irisone_bus.DOMAIN}.presence_{a}"), now) == "away"
               for a in adults)


def adults_of(person):
    """`only_when_away` of one receiver: a list of names, or None when it isn't set."""
    names = person.get("only_when_away")
    if names is None and "only_when_away" not in person:
        return None
    if not isinstance(names, list) or not names or not all(isinstance(n, str) and n.strip() for n in names):
        raise ValueError("only_when_away must be a list of names from irisone.presence_<name>")
    return names


def missing_adults(domain, persons):
    """Names in `only_when_away` that have no irisone.presence_<name>: that receiver would never be told."""
    names = {n for p in persons for n in adults_of(p) or []}
    return sorted(n for n in names if f"{irisone_bus.DOMAIN}.presence_{n}" not in (domain or {}))


def house_empty(domain, receivers, children, now):
    """Is everybody known to be away? `children` are the receivers with `only_when_away`.

    A child counts only when known to be home: a phone that has stopped reporting must not
    take the warning from the adults. An adult who is unknown may be home, so then it's a no.
    """
    if not all(irisone_bus.in_home_for_target(domain, t, now) is False for t in receivers if t not in children):
        return False  # also when the presence app hasn't said anything about one of them yet
    for entity, state in (domain or {}).items():
        if not entity.startswith(f"{irisone_bus.DOMAIN}.presence_") or entity == ANYONE_HOME:
            continue
        fact = irisone_bus.read_fact(state, now)
        targets = (state.get("attributes") or {}).get("notify_targets") or []
        if {irisone_bus.normalise_target(t) for t in targets} & {irisone_bus.normalise_target(c) for c in children}:
            if fact == "home":
                return False
        elif fact != "away":
            return False
    return True


def validate(args, name):
    """Parse and check the config (D1: fail loud). Returns a dict. No HA access."""
    unknown = set(args) - KNOWN_KEYS
    if unknown:
        raise ValueError(f"unknown config key(s): {', '.join(sorted(unknown))}")
    persons = args.get("persons")
    if not isinstance(persons, list) or not persons:
        raise ValueError("persons must be a non-empty list")
    for i, p in enumerate(persons):
        if not isinstance(p, dict) or not isinstance(p.get("notify"), str) or not p["notify"].strip():
            raise ValueError(f"persons[{i}] needs a non-empty 'notify'")
        if set(p) - {"name", "notify", "reporting_entity", "only_when_away", "tracker"}:
            raise ValueError(f"persons[{i}] takes only name, notify, reporting_entity, only_when_away")
        if "tracker" in p:
            raise ValueError(f"persons[{i}].tracker was removed (T-69): presence comes "
                             f"from irisone.presence_*; delete the key")
        if "reporting_entity" in p and (not isinstance(p["reporting_entity"], str)
                                        or not p["reporting_entity"].strip()):
            raise ValueError(f"persons[{i}].reporting_entity must be an entity id")
        try:
            adults_of(p)
        except ValueError as e:
            raise ValueError(f"persons[{i}].{e}") from None
    if all(adults_of(p) for p in persons):
        raise ValueError("persons needs somebody without only_when_away")
    temp = args.get("temperature")
    if not isinstance(temp, dict) or not isinstance(temp.get("sensor"), str):
        raise ValueError("temperature.sensor is required")
    if set(temp) - {"sensor", "fallback", "max_age_s"}:
        raise ValueError("temperature takes only sensor, fallback, max_age_s")
    max_age = temp.get("max_age_s", rules.DEFAULT_TEMP_MAX_AGE_S)
    bands = rules.validate_bands(args.get("bands", rules.DEFAULT_BANDS))
    unknown_minutes = args.get("unknown_temp_minutes", rules.DEFAULT_UNKNOWN_TEMP_MINUTES)
    repeat = args.get("repeat_after_s", rules.DEFAULT_REPEAT_AFTER_S)
    mute = args.get("mute_s", DEFAULT_MUTE_S)
    silent_after = args.get("silent_after_s", DEFAULT_SILENT_AFTER_S)
    for key, value in (("temperature.max_age_s", max_age), ("unknown_temp_minutes", unknown_minutes),
                       ("repeat_after_s", repeat), ("mute_s", mute), ("silent_after_s", silent_after)):
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"{key} must be a positive integer")
    unsure = args.get("urgent_when_unsure_s", 0)
    if isinstance(unsure, bool) or not isinstance(unsure, int) or unsure < 0:
        raise ValueError("urgent_when_unsure_s must be 0 (off) or a number of seconds")
    doors = args.get("doors")
    if not isinstance(doors, list) or not doors:
        raise ValueError("doors must be a non-empty list")
    parsed, seen = [], set()
    for i, d in enumerate(doors):
        if not isinstance(d, dict) or not isinstance(d.get("entity"), str) or not isinstance(d.get("name"), str):
            raise ValueError(f"doors[{i}] needs 'entity' and 'name'")
        if set(d) - {"entity", "name", "bands"}:
            raise ValueError(f"doors[{i}] takes only entity, name, bands")
        if d["entity"] in seen:
            raise ValueError(f"doors[{i}]: {d['entity']} is listed twice")
        seen.add(d["entity"])
        door_bands = rules.validate_bands(d["bands"]) if "bands" in d else bands
        parsed.append({"entity": d["entity"], "name": d["name"], "bands": door_bands})
    quiet = args.get("quiet_hours", True)
    return {
        "persons": [p["notify"] for p in persons],
        "reporting": {p["notify"]: p["reporting_entity"] for p in persons if "reporting_entity" in p},
        "adults": {p["notify"]: adults_of(p) for p in persons if adults_of(p)},
        "silent_after_s": silent_after,
        "sensor": temp["sensor"], "fallback": temp.get("fallback"), "max_age_s": max_age,
        "unknown_minutes": unknown_minutes, "repeat_after_s": repeat, "mute_s": mute,
        "urgent_when_empty": bool(args.get("urgent_when_house_empty", True)),
        "unsure_s": unsure,
        "doors": parsed,
        "state_file": args.get("state_file", f"/conf/door_open_{name}.json"),
        "channel": args.get("notification_channel", "temperature_alerts"),
        "priority": args.get("notification_priority", "high"),
        "quiet_start": args.get("quiet_start", policy.DEFAULT_QUIET_START) if quiet else 0,
        "quiet_end": args.get("quiet_end", policy.DEFAULT_QUIET_END) if quiet else 0,
    }


class DoorOpenTooLong(hass.Hass):
    """One instance watches every configured door against one outdoor temperature."""

    def initialize(self):
        try:
            self.cfg = validate(self.args, self.name)
        except ValueError as e:
            self.log(f"[DOOR001] Configuration error: {e}", level="ERROR")
            raise
        missing = [e for e in [self.cfg["sensor"]] + [d["entity"] for d in self.cfg["doors"]]
                   + sorted(self.cfg["reporting"].values()) if not self.entity_exists(e)]
        if self.cfg["fallback"] and not self.entity_exists(self.cfg["fallback"]):
            missing.append(self.cfg["fallback"])
        if missing:
            self.log(f"[DOOR001] Configuration error: not in HA: {', '.join(missing)}", level="ERROR")
            raise ValueError(f"entities not in HA: {', '.join(missing)}")
        # A-71.5: a stale shared module elsewhere on the import path must fail here.
        if not hasattr(policy, "should_notify") or not hasattr(irisone_bus, "presence_for_target"):
            raise RuntimeError(f"stale shared module on the import path: "
                               f"{policy.__file__}, {irisone_bus.__file__}")
        if not hasattr(policy, "URGENT") or not hasattr(policy, "NON_URGENT"):
            raise RuntimeError(f"stale notification_policy: {policy.__file__}")
        self._drop_logged = {}
        self.run_in(self._check_adults, 120)  # presence may be published after this app has started
        self._frozen = set()
        self._temp_warned = False
        self._last_good = None
        self.doors, self.d2, self.muted_until, self.silenced = self._load_state()
        now = time.time()
        for d in self.cfg["doors"]:
            e = d["entity"]
            live = self.get_state(e)
            rec = rules.reconcile(self.doors.get(e), live, self._last_changed(e), now)
            if rec is None:
                self.doors.pop(e, None)
                self.d2 = rules.forget_door(self.d2, e)
            else:
                self.doors[e] = rec
                if ha_states.not_reporting(live):
                    self._frozen.add(e)
            self.listen_state(self._on_door, e)
        self._save_state()
        self.listen_event(self._on_action, "mobile_app_notification_action")
        self.run_every(self._tick, "now+60", 60)
        self.log("[DOOR002] watching {} door(s), temperature {}{}, repeat {} s, open now: {}".format(
            len(self.cfg["doors"]), self.cfg["sensor"],
            f" (fallback {self.cfg['fallback']})" if self.cfg["fallback"] else "",
            self.cfg["repeat_after_s"], ", ".join(sorted(self.doors)) or "none"))

    # --- inputs -------------------------------------------------------------

    def _last_changed(self, entity):
        return self._timestamp(entity, "last_changed")

    def _timestamp(self, entity, attribute):
        try:
            value = self.get_state(entity, attribute=attribute)
            return self.convert_utc(value).timestamp() if value else None
        except Exception:  # an odd timestamp only makes the timer start now
            return None

    def _on_door(self, entity, attribute, old, new, kwargs):
        now = time.time()
        if new == rules.OPEN:
            if entity in self._frozen:
                self._frozen.discard(entity)
                self.log(f"[DOOR003] {entity} reporting again, still open")
            if entity not in self.doors:
                self.doors[entity] = {"open_since": now, "warned": False}
        elif new == rules.CLOSED:
            if entity in self._frozen:
                self._frozen.discard(entity)
                self.log(f"[DOOR003] {entity} reporting again, closed")
            if self.doors.pop(entity, None) and any(k.startswith(f"door:{entity}|") for k in self.d2):
                self.log(f"[DOOR004] {entity} closed")
            self.d2 = rules.forget_door(self.d2, entity)
        else:
            if entity in self.doors and entity not in self._frozen:
                self._frozen.add(entity)
                self.log(f"[DOOR003] {entity} is {new} while open: timer frozen")
            return
        self._save_state()

    def _temperature(self, now):
        primary = self.get_state(self.cfg["sensor"])
        fallback = None
        if self.cfg["fallback"]:
            fallback = self.get_state(self.cfg["fallback"], attribute="temperature")
        temp, source, self._last_good = rules.pick_temperature(
            primary, self._last_good, fallback, now, self.cfg["max_age_s"])
        if source == "unknown" and not self._temp_warned:
            self._temp_warned = True
            self.log(f"[DOOR005] outdoor temperature unknown ({self.cfg['sensor']}={primary}): "
                     f"using {self.cfg['unknown_minutes']} min", level="WARNING")
        elif source != "unknown":
            self._temp_warned = False
        return temp, source

    # --- the check ----------------------------------------------------------

    def _tick(self, kwargs):
        now = time.time()
        if not self.doors or now < self.muted_until:
            return
        temp, source = self._temperature(now)
        empty = house_empty(self.get_state(irisone_bus.DOMAIN), self.cfg["persons"], self.cfg["adults"], now)
        for d in self.cfg["doors"]:
            e = d["entity"]
            rec = self.doors.get(e)
            if rec is None or e in self._frozen:
                continue
            minutes = rules.threshold_minutes(d["bands"], temp, self.cfg["unknown_minutes"], empty)
            if not rules.is_due(rec, now, minutes):
                continue
            if minutes is None and rules.threshold_minutes(d["bands"], temp, self.cfg["unknown_minutes"], True):
                continue  # warned while the house was empty, and somebody has come home to a warm day
            message = rules.format_message(d["name"], now - rec["open_since"], temp, source)
            unsure = self.cfg["unsure_s"] and now - rec["open_since"] >= self.cfg["unsure_s"]
            if self._send(e, message, now, empty, unsure):
                rec["warned"] = True
                self._save_state()

    def _check_adults(self, kwargs):
        for name in missing_adults(self.get_state(irisone_bus.DOMAIN), self.args["persons"]):
            self.log(f"[DOOR011] only_when_away: there is no irisone.presence_{name}, so that receiver is never told",
                     level="ERROR")

    def _send(self, entity, message, now, empty, unsure=False):
        """Send to every person; returns True if at least one send went out.

        `unsure`: open so long that not knowing whether somebody is home is a reason to tell
        those who are away. A phone that has stopped reporting would otherwise silence it.
        """
        domain = self.get_state(irisone_bus.DOMAIN)
        # A child at home doesn't make it less urgent for the adults who are away.
        alone = {t for t, adults in self.cfg["adults"].items() if home_alone(domain, t, adults, now)}
        urgent = self.cfg["urgent_when_empty"] and (empty or bool(alone))
        if unsure and self.cfg["urgent_when_empty"]:
            urgent = urgent or not any(irisone_bus.in_home_for_target(domain, t, now)
                                       for t in self.cfg["persons"] if t not in self.cfg["adults"])
        hour = self.get_now().hour
        sent = False
        for target in self.cfg["persons"]:
            if self._phone_silent(target, now):
                continue
            child = target in self.cfg["adults"]
            if child and (target not in alone
                          or policy.in_quiet_hours(hour, self.cfg["quiet_start"], self.cfg["quiet_end"])):
                continue  # a child isn't woken, the adults are told as always
            in_home, since = irisone_bus.presence_for_target(domain, target, now)
            if urgent:
                gate_send, gate_reason = policy.should_notify(policy.URGENT, in_home)
            else:
                gate_send, gate_reason = policy.should_notify(policy.NON_URGENT, in_home)
            urgency = policy.URGENT if urgent else policy.NON_URGENT
            if not gate_send:
                self._report_gate(entity, target, urgency, False, gate_reason)
                if policy.drop_log_due(entity, target, since, self._drop_logged):
                    self.log(f"[presence] dropped {self.name}/{entity} to {target}: {gate_reason}")
                continue
            key = rules.d2_key(entity, target)
            send, _reason = policy.decide(key, now, hour, self.d2,
                                          quiet_start=self.cfg["quiet_start"],
                                          quiet_end=self.cfg["quiet_end"],
                                          repeat_after=self.cfg["repeat_after_s"])
            if not send:
                continue
            try:
                # The button silences every door for everybody, so a child doesn't get it.
                data = {} if child else {"actions": [{"action": f"{ACTION_PREFIX}|{self.name}",
                                                      "title": "Tysta"}]}
                outcome, _ = message_gate.deliver(
                    self, message_gate.NOW, entity, "open", target, message,
                    lambda t=target, d=data: self.call_service(
                        f"notify/{t}", title="Dörr öppen", message=message, data={**d, **self._notification_data()}))
                if outcome == message_gate.OUT_FAILED:
                    self.log(f"[DOOR006] Home Assistant did not take the message to {target}", level="WARNING")
                if outcome in (message_gate.OUT_KEPT, message_gate.OUT_FAILED):
                    continue  # d2 is not marked: an open door is asked about again at the next look
            except Exception as e:
                line = traceback.extract_tb(e.__traceback__)[-1].lineno
                self.log(f"[DOOR006] send to {target} failed: {e} (line {line})", level="ERROR")
                continue
            self.d2[key] = now
            sent = True
            self._report_gate(entity, target, urgency, True, gate_reason)
            self.log(f"[DOOR007] {message} -> {target} ({urgency}, {gate_reason})")
        return sent

    def _phone_silent(self, target, now):
        """H-96: skip a phone whose app has stopped reporting; take it back by itself.

        Paused when its reporting_entity has not updated for silent_after_s. Resumed
        only when that entity's value differs from the value it had when paused: an
        HA restart resets last_updated on every entity but restores the same value,
        so a restart alone does not wake a dead phone back up.
        """
        entity = self.cfg["reporting"].get(target)
        if entity is None:
            return False
        value = self.get_state(entity)
        if target in self.silenced:
            if ha_states.not_reporting(value) or value == self.silenced[target]:
                return True
            del self.silenced[target]
            self._save_state()
            self.log(f"[DOOR010] {target} reports again ({entity} = {value}): door warnings resumed")
            return False
        updated = self._timestamp(entity, "last_updated")
        if updated is None or now - updated <= self.cfg["silent_after_s"]:
            return False
        self.silenced[target] = value
        self._save_state()
        self.log("[DOOR010] {} silent: {} not updated since {}; door warnings paused until "
                 "it reports again".format(target, entity, time.strftime(
                     "%Y-%m-%d %H:%M", time.localtime(updated))))
        return True

    def _notification_data(self):
        if not self.cfg["channel"]:
            return {}
        data = {"channel": self.cfg["channel"]}
        if self.cfg["priority"]:
            data.update(priority=self.cfg["priority"], ttl=0)
        return data

    def _report_gate(self, entity, target, urgency, send, reason):
        """Count the decision in irisone.notify_gate_stats (IQ-28). Never blocks a send."""
        try:
            self.fire_event(irisone_bus.GATE_EVENT, **irisone_bus.gate_event(
                self.name, entity, target, urgency, send, reason))
        except Exception as e:
            self.log(f"[presence] could not report gate decision: {e}", level="WARNING")

    def _on_action(self, event_name, data, kwargs):
        """'Tysta' (owner 2026-12-03): mute every door warning, for everyone, for mute_s (12 h)."""
        if str(data.get("action", "")) != f"{ACTION_PREFIX}|{self.name}":
            return
        self.muted_until = time.time() + self.cfg["mute_s"]
        self._save_state()
        self.log("[DOOR008] muted for everyone until {}".format(
            time.strftime("%Y-%m-%d %H:%M", time.localtime(self.muted_until))))

    # --- persistence --------------------------------------------------------

    def _load_state(self):
        try:
            with open(self.cfg["state_file"], encoding="utf-8") as fh:
                data = json.load(fh)
            doors = {e: r for e, r in (data.get("doors") or {}).items()
                     if isinstance(r, dict) and isinstance(r.get("open_since"), (int, float))}
            d2 = {k: v for k, v in (data.get("d2") or {}).items() if isinstance(v, (int, float))}
            muted = data.get("muted_until", 0)
            silenced = {k: v for k, v in (data.get("silenced") or {}).items()
                        if k in self.cfg["reporting"]}
            return doors, d2, muted if isinstance(muted, (int, float)) else 0, silenced
        except FileNotFoundError:
            return {}, {}, 0, {}
        except (ValueError, OSError, AttributeError) as e:
            self.log(f"[DOOR009] state file unreadable, starting empty: {e}", level="WARNING")
            return {}, {}, 0, {}

    def _save_state(self):
        tmp = f"{self.cfg['state_file']}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"doors": self.doors, "d2": self.d2, "muted_until": self.muted_until,
                           "silenced": self.silenced}, fh)
            os.replace(tmp, self.cfg["state_file"])
        except OSError as e:
            self.log(f"[DOOR009] could not save state: {e}", level="WARNING")
