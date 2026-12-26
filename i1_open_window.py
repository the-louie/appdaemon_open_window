"""
AppDaemon script for Home Assistant that sends notifications based on temperature
and window/door sensor states.

Configuration example:
open_window_notification:
  module: i1_open_window
  class: TemperatureWindowNotification
  persons:
    - name: Lars
      notify: mobile_app_phone_a    # gated by irisone.presence_* (T-69); no tracker key
  temperature:
    sensor: sensor.bedroom_temperature
    below: 16
    above: 20
  window:
    sensor: binary_sensor.bedroom_window
    below: on
    above: off
  messages:
    below: "Close bedroom window"
    above: "Open bedroom window"
    title: "Bedroom temp"
    cooldown: 1800
  when:
    after: 15
    before: 22
  co2:                       # optional: CO2 reading(s) added to the "above" message
    sensors:
      - sensor.bedroom_co2
  nowcast: true              # rain check via MET.no nowcast API (H-35)
  # latitude/longitude: optional overrides; defaults to HA's configured home
  # nowcast_user_agent: identifying UA string per MET.no TOS
"""

import time
import urllib.request
from email.utils import parsedate_to_datetime
import traceback
from datetime import datetime, timedelta
from typing import Dict, Any

import appdaemon.plugins.hass.hassapi as hass

import json
import os

import ha_states
import irisone_bus
import message_gate
import notification_policy as policy


# T-66: published by appdaemon_nowcast_alarm's RainPublisher.
RAIN_ENTITY = f"{irisone_bus.DOMAIN}.weather_rain_expected"


class TemperatureWindowNotification(hass.Hass):
    """AppDaemon app that monitors temperature and window/door sensors and sends notifications when conditions are met."""

    # What was last logged, so a lasting condition is logged once (see _log_situation).
    _situation: str | None = None
    _bus_rain_logged: bool = False

    def initialize(self):
        """Initialize the app and set up event listeners."""
        self.log("Loading TemperatureWindowNotification")
        try:
            # Load and validate configuration
            self.temperature_config = self.args.get("temperature", {})
            self.window_config = self.args.get("window", {})
            self.messages_config = self.args.get("messages", {})
            self.time_config = self.args.get("when", {})
            self.persons = self.args.get("persons", [])
            # H-35: the rain check calls MET.no's nowcast API directly.
            # The old nowcast_sensor read the weather entity's `forecast`
            # attribute, which HA removed in 2024 -- dead ever since.
            if self.args.get("nowcast_sensor"):
                self.log("nowcast_sensor is deprecated (H-35): the rain "
                         "check now calls MET.no nowcast directly; remove "
                         "the key from the config", level="WARNING")
            self.nowcast_enabled = bool(self.args.get("nowcast", True))
            self.nowcast_lat = self.args.get("latitude")
            self.nowcast_lon = self.args.get("longitude")
            # MET.no TOS: an identifying User-Agent or requests get
            # throttled/banned. Overridable for a different contact string.
            self.nowcast_user_agent = self.args.get(
                "nowcast_user_agent",
                "appdaemon-open-window/1.0 (+https://louie.se)")

            # Android companion-app delivery settings. The default HA notification channel
            # can be disabled on the phone, which silently discards every notification sent
            # to it - HA reports success and nothing arrives. Sending on a dedicated channel
            # keeps these alerts independent of that setting and lets them be muted on
            # their own without affecting other apps. See backlog T-52.
            self.notification_channel = self.args.get("notification_channel", "temperature_alerts")
            self.notification_priority = self.args.get("notification_priority", "high")

            # Validate required sections and keys.
            #
            # `window` is optional. A room with no window sensor still gets the
            # "too warm, open up" notification, sent on temperature alone: the app
            # cannot see that the window is already open, so it repeats on the
            # cooldown until the room cools or the person taps "Ignore today".
            # Without a sensor there is no "too cold, close it" case -- nothing
            # says the window is open -- so `below` is only required with one.
            self.has_window = bool(self.window_config)
            temp_keys = ["sensor", "below", "above"] if self.has_window else ["sensor", "above"]
            message_keys = ["below", "above", "title", "cooldown"] if self.has_window else ["above", "title", "cooldown"]

            if not self.temperature_config:
                raise ValueError("Missing required configuration: temperature")
            for key in temp_keys:
                if key not in self.temperature_config:
                    raise ValueError(f"Missing required key '{key}' in temperature configuration")

            if self.has_window:
                for key in ["sensor", "below", "above"]:
                    if key not in self.window_config:
                        raise ValueError(f"Missing required key '{key}' in window configuration")

            if not self.messages_config:
                raise ValueError("Missing required configuration: messages")
            for key in message_keys:
                if key not in self.messages_config:
                    raise ValueError(f"Missing required key '{key}' in messages configuration")

            if not self.time_config:
                raise ValueError("Missing required configuration: when")
            for key in ["after", "before"]:
                if key not in self.time_config:
                    raise ValueError(f"Missing required key '{key}' in when configuration")

            # Validate types and values
            for key in ("latitude", "longitude"):
                v = self.args.get(key)
                if v is not None and not isinstance(v, (int, float)):
                    raise ValueError(f"{key} must be a number if provided")
            if not isinstance(self.temperature_config["sensor"], str):
                raise ValueError("temperature.sensor must be a string")
            try:
                above = float(self.temperature_config["above"])
                below = float(self.temperature_config["below"]) if "below" in self.temperature_config else None
                self.temperature_config["above"] = above
                if below is not None:
                    self.temperature_config["below"] = below
            except (ValueError, TypeError):
                raise ValueError("temperature.below and temperature.above must be numbers")
            if below is not None and below >= above:
                raise ValueError("temperature.below must be less than temperature.above")
            if self.has_window:
                if not isinstance(self.window_config["sensor"], str):
                    raise ValueError("window.sensor must be a string")
                if self.window_config["below"] not in ["on", "off"] or self.window_config["above"] not in ["on", "off"]:
                    raise ValueError("window.below and window.above must be 'on' or 'off'")
            for field in [k for k in message_keys if k != "cooldown"]:
                if not isinstance(self.messages_config[field], str) or not self.messages_config[field].strip():
                    raise ValueError(f"messages.{field} must be a non-empty string")
            try:
                cooldown = int(self.messages_config["cooldown"])
                if cooldown <= 0:
                    raise ValueError("messages.cooldown must be a positive integer")
                self.messages_config["cooldown"] = cooldown
            except (ValueError, TypeError):
                raise ValueError("messages.cooldown must be a positive integer")
            try:
                after, before = int(self.time_config["after"]), int(self.time_config["before"])
                if not (0 <= after <= 23) or not (0 <= before <= 23):
                    raise ValueError("when.after and when.before must be between 0 and 23")
                if after == before:
                    raise ValueError("when.after and when.before cannot be the same")
                self.time_config["after"], self.time_config["before"] = after, before
            except (ValueError, TypeError):
                raise ValueError("when.after and when.before must be integers")
            if not isinstance(self.persons, list) or not self.persons:
                raise ValueError("persons must be a non-empty list")
            for i, person in enumerate(self.persons):
                if not isinstance(person, dict) or "notify" not in person:
                    raise ValueError(f"person {i} must be a dictionary with 'notify' field")
                if not isinstance(person["notify"], str) or not person["notify"].strip():
                    raise ValueError(f"person {i}.notify must be a non-empty string")
                if "name" in person and not isinstance(person["name"], str):
                    raise ValueError(f"person {i}.name must be a string")
                if "tracker" in person:
                    # T-69 / IQ-15: the per-app tracker gate dropped every message,
                    # urgent or not, silently, on any state but exactly "home".
                    # Presence now comes from irisone.presence_*. Fail loud (D1) so a
                    # stale config cannot look like it still gates.
                    raise ValueError(f"person {i}.tracker was removed (T-69): presence comes "
                                     f"from irisone.presence_*; delete the key")

            # Optional CO2 sensors. Their readings are appended to the "too warm"
            # notification -- stuffy air is a second reason to open up. They never
            # trigger or suppress a notification on their own. A configured sensor
            # that does not exist is a config error (D1); one that is merely
            # unavailable at send time is left out of the message.
            self.co2_sensors = self._parse_co2_sensors(self.args.get("co2"))

            # Initialize state
            # Policy D2. Two halves were missing:
            #
            #   Quiet hours -- there were none. The 30-minute cooldown means a
            #   window left open on a cold night re-notified every half hour
            #   until dawn.
            #
            #   Persistence -- this dict died with the process. Every AppDaemon
            #   restart cleared every cooldown, and with it every "Ignore
            #   today": the action promises silence until tomorrow and quietly
            #   delivered silence until the next restart.
            #
            # `decide()` rather than `apply()`, deliberately. apply() drops keys
            # absent from the active set, which would erase the ignore of anyone
            # who happened to be away when the check ran. decide() does not
            # mutate, so entries survive a pass that skipped their owner.
            self.quiet_hours = self.args.get("quiet_hours", True)
            self.quiet_start = self.args.get("quiet_start", policy.DEFAULT_QUIET_START)
            self.quiet_end = self.args.get("quiet_end", policy.DEFAULT_QUIET_END)
            self.state_file = self.args.get(
                "state_file", f"/conf/open_window_{self.name}.json"
            )
            self._message_cooldowns: Dict[str, float] = self._load_state()
            # (kind, target) -> presence `since` of the last logged drop (O3).
            self._drop_logged: Dict[tuple, Any] = {}
            # A-71.5: AppDaemon puts every app dir on one import path; an older
            # copy of a shared module elsewhere can win. Fail at start-up, where
            # the watchdog sees it, not with AttributeError at the first send.
            if not hasattr(policy, "should_notify") or not hasattr(irisone_bus, "presence_for_target"):
                raise RuntimeError(f"stale shared module on the import path: "
                                   f"{policy.__file__}, {irisone_bus.__file__}")
            # valid_until honours MET.no's Expires header with a 300s floor
            # (nowcast updates every 5 minutes; hammering is a ban risk).
            self._precipitation_cache = {"result": False, "valid_until": 0.0}

            # Set up event listeners and scheduling
            self.listen_event(self._handle_notification_action, "mobile_app_notification_action")

            # Schedule checks
            current_hour = self.get_now().hour
            after_hour, before_hour = self.time_config["after"], self.time_config["before"]
            if after_hour <= current_hour < before_hour:
                self.run_every(self._check_conditions, "now", 60)
                self.log("Started periodic checks (within active time window)")
            else:
                now = self.get_now()
                after_hour = self.time_config["after"]
                if now.hour < after_hour:
                    next_check = now.replace(hour=after_hour, minute=0, second=0, microsecond=0)
                else:
                    next_check = (now + timedelta(days=1)).replace(hour=after_hour, minute=0, second=0, microsecond=0)
                self.run_at(self._start_checks, next_check)

            after_hour = self.time_config["after"]
            self.run_daily(self._start_checks, f"{after_hour:02d}:00:00")

            self.log("TemperatureWindowNotification initialized successfully")
        except ValueError as e:
            self.log(f"Configuration error: {e}", level="ERROR")
            raise

    def _parse_co2_sensors(self, co2_config) -> list:
        """Validate the optional `co2` section. Returns a list of entity ids."""
        if co2_config is None:
            return []
        if not isinstance(co2_config, dict):
            raise ValueError("co2 must be a mapping with 'sensor' or 'sensors'")
        sensors = co2_config.get("sensors", co2_config.get("sensor"))
        if isinstance(sensors, str):
            sensors = [sensors]
        if (not isinstance(sensors, list) or not sensors
                or not all(isinstance(e, str) and e.strip() for e in sensors)):
            raise ValueError("co2.sensors must be a non-empty list of entity ids")
        for entity in sensors:
            if not self.entity_exists(entity):
                raise ValueError(f"co2 sensor {entity!r} does not exist")
        return sensors

    def _co2_text(self) -> str:
        """', CO₂ 895 ppm' for the reporting CO2 sensors, or '' if none report."""
        readings = []
        for entity in self.co2_sensors:
            state = self.get_state(entity)
            if ha_states.not_reporting(state):
                continue
            try:
                readings.append(str(round(float(state))))
            except (ValueError, TypeError):
                continue
        return f", CO₂ {'/'.join(readings)} ppm" if readings else ""

    def _start_checks(self, kwargs):
        """Start periodic condition checking."""
        self.run_every(self._check_conditions, "now", 60)

    def _log_situation(self, situation: str | None, text: str = "") -> None:
        """Log when the situation changes, not on every 60 s check.

        One warm room wrote 19,000 lines in 8.5 days (2026-12), about two thirds of the
        AppDaemon log, and pushed everything else out of the kept files.
        """
        if situation == self._situation:
            return
        self._situation = situation
        if text:
            self.log(text)

    def _check_conditions(self, kwargs):
        """Check temperature and window conditions and send notifications if needed."""
        # Get temperature
        temp_state = self.get_state(self.temperature_config["sensor"])
        if ha_states.not_reporting(temp_state):
            return
        try:
            temperature = float(temp_state)
        except (ValueError, TypeError):
            return

        if not self.has_window:
            # Temperature alone: no sensor says the window is already open.
            if temperature >= self.temperature_config["above"]:
                if self._precipitation_expected():
                    self._log_situation("rain", "Skipping open window notification due to precipitation forecast")
                    return
                message = self.messages_config["above"]
                co2_text = self._co2_text()
                self._log_situation("above", f"ALERT: {message}{co2_text}")
                self._send_notification("above", message, temperature, co2_text)
                return
            self._log_situation(None)
            return

        # Get window state
        window_state = self.get_state(self.window_config["sensor"])
        window_open = window_state == "on"

        # Evaluate conditions and send notifications
        temp_above, temp_below = self.temperature_config["above"], self.temperature_config["below"]
        window_above, window_below = self.window_config["above"] == "on", self.window_config["below"] == "on"

        # Check if temperature is too high and window should be open but isn't
        if temperature >= temp_above and window_open != window_above:
            if window_above and self._precipitation_expected():
                self._log_situation("rain", "Skipping open window notification due to precipitation forecast")
                return
            message = self.messages_config["above"]
            co2_text = self._co2_text()
            self._log_situation("above", f"ALERT: {message}{co2_text}")
            self._send_notification("above", message, temperature, co2_text)
            return

        # Check if temperature is too low and window should be closed but isn't
        if temperature < temp_below and window_open != window_below:
            message = self.messages_config["below"]
            self._log_situation("below", f"ALERT: {message}")
            self._send_notification("below", message, temperature)
            return
        self._log_situation(None)



    def _resolve_coords(self):
        """House coordinates: explicit args win, else HA's own config via
        the plugin (so no coordinates need to live in any tracked file)."""
        if self.nowcast_lat is not None and self.nowcast_lon is not None:
            return float(self.nowcast_lat), float(self.nowcast_lon)
        try:
            cfg = self.get_plugin_config() or {}
            return float(cfg["latitude"]), float(cfg["longitude"])
        except Exception as e:
            self.log(f"Could not resolve coordinates for nowcast: {e}",
                     level="WARNING")
            return None, None

    @staticmethod
    def _parse_nowcast(data, now_aware, horizon_seconds=1800):
        """True/False/None from a nowcast payload: rain in the horizon,
        no rain, or unknown (area not radar-covered / shape unexpected).

        Pure so the response shape is pinned by tests (H-35 DoD).
        """
        try:
            timeseries = data["properties"]["timeseries"]
        except (KeyError, TypeError):
            return None
        saw_rate = False
        for entry in timeseries:
            try:
                t = datetime.fromisoformat(
                    entry["time"].replace("Z", "+00:00"))
            except (KeyError, ValueError, TypeError, AttributeError):
                continue
            delta = (t - now_aware).total_seconds()
            if not (-300 <= delta <= horizon_seconds):
                continue
            details = (entry.get("data", {}).get("instant", {})
                       .get("details", {}))
            rate = details.get("precipitation_rate")
            if rate is None:
                # precipitation_rate absent = area outside radar coverage
                continue
            saw_rate = True
            if float(rate) > 0:
                return True
        return False if saw_rate else None

    def _fetch_nowcast(self, lat, lon):
        """One nowcast GET. Returns (payload|None, expires_epoch|None)."""
        url = (f"https://api.met.no/weatherapi/nowcast/2.0/complete"
               f"?lat={lat:.4f}&lon={lon:.4f}")
        req = urllib.request.Request(
            url, headers={"User-Agent": self.nowcast_user_agent})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status == 203:
                    self.log("MET.no nowcast returned 203: the endpoint "
                             "version is deprecated -- check for 2.x "
                             "successor", level="WARNING")
                expires_epoch = None
                expires = resp.headers.get("Expires")
                if expires:
                    try:
                        expires_epoch = parsedate_to_datetime(
                            expires).timestamp()
                    except (TypeError, ValueError):
                        pass
                return json.load(resp), expires_epoch
        except Exception as e:
            self.log(f"MET.no nowcast fetch failed: {e}", level="WARNING")
            return None, None

    def _bus_rain(self) -> bool | None:
        """irisone.weather_rain_expected: True/False, or None if it can't be trusted."""
        try:
            state = self.get_state(RAIN_ENTITY, attribute="all")
        except Exception as err:  # the bus is a hint; never let it stop a check
            self.log(f"Could not read {RAIN_ENTITY}: {err}", level="WARNING")
            return None
        fact = irisone_bus.read_fact(state, time.time())
        if fact == "on":
            if not self._bus_rain_logged:
                self._bus_rain_logged = True
                first = irisone_bus.read_attr(state, "first_rain", time.time())
                self.log(f"Rain expected (shared forecast, first rain {first})", level="INFO")
            return True
        if fact == "off":
            self._bus_rain_logged = False
            return False
        return None

    def _precipitation_expected(self) -> bool:
        """True if the MET.no nowcast shows rain within 30 minutes.

        Unknown (fetch failed, area uncovered, shape change) fails toward
        the old behaviour: no rain claim, window notification proceeds.
        Results cache until MET.no's Expires or 300s, whichever is later
        -- failures cache too, so an outage cannot turn into hammering.
        """
        if not self.nowcast_enabled:
            return False
        # T-66: the shared answer first (rain now or within 90 min). Only when it
        # says nothing -- missing, unknown or stale -- fall back to asking MET.no
        # directly with the 30-min horizon (H-35), which fails open itself.
        bus = self._bus_rain()
        if bus is not None:
            return bus
        now = time.time()
        if now < self._precipitation_cache["valid_until"]:
            return self._precipitation_cache["result"]

        lat, lon = self._resolve_coords()
        result = None
        expires_epoch = None
        if lat is not None:
            data, expires_epoch = self._fetch_nowcast(lat, lon)
            if data is not None:
                result = self._parse_nowcast(data, self.get_now())
                if result is None:
                    self.log("Nowcast gave no precipitation_rate for the "
                             "window -- treating as unknown, no rain claim",
                             level="WARNING")
                else:
                    self.log(f"Nowcast precipitation within 30 min: "
                             f"{result}", level="INFO")
        valid_until = max(now + 300, expires_epoch or 0)
        self._precipitation_cache = {"result": bool(result),
                                     "valid_until": valid_until}
        return bool(result)

    def _notification_data(self) -> dict:
        """Build the companion-app data block for a notification.

        Returns the Android delivery hints every notify call in this app must carry:
        a dedicated channel, plus priority/ttl so the message is not deferred by Doze.
        Returns an empty dict if no channel is configured, so the caller can pass it
        unconditionally.
        """
        if not self.notification_channel:
            return {}
        data = {"channel": self.notification_channel}
        if self.notification_priority:
            data["priority"] = self.notification_priority
            data["ttl"] = 0
        return data

    def _send_notification(self, kind: str, message: str, temperature: float, co2_text: str = ""):
        """Send to every person, minus non-urgent drops for anyone away.

        Both messages this app sends are NON_URGENT (owner, IQ-21 2026-10-29:
        "open, it's warm" and "close the balcony door, it's cold" alike). The
        presence gate runs before D2 and a drop never touches the cooldown, so
        a condition still true when the person comes home goes out at the next
        60 s check (IQ-13).
        """
        title = self.messages_config["title"]
        full_message = f"{message} ({temperature}°C{co2_text})"
        cooldown_seconds = self.messages_config["cooldown"]
        domain = self.get_state(irisone_bus.DOMAIN)
        now_epoch = time.time()

        for person in self.persons:
            notify_service = person.get("notify")
            if not notify_service:
                continue

            in_home, since = irisone_bus.presence_for_target(domain, notify_service, now_epoch)
            gate_send, gate_reason = policy.should_notify(policy.NON_URGENT, in_home)
            if not gate_send:
                self._report_gate(kind, notify_service, gate_send, gate_reason)
                if policy.drop_log_due(kind, notify_service, since, self._drop_logged):
                    self.log(f"[presence] dropped {self.name}/{kind} to {notify_service}: {gate_reason}")
                continue

            send, reason = policy.decide(
                notify_service, time.time(), self.get_now().hour,
                self._message_cooldowns,
                quiet_start=self.quiet_start, quiet_end=self.quiet_end,
                repeat_after=cooldown_seconds,
            )
            if not send:
                self.log(f"Holding notification to {notify_service}: {reason}",
                         level="DEBUG")
                continue

            try:
                action_data = {
                    "actions": [{
                        "action": f"{self.name}.ignore.{notify_service}",
                        "title": "Ignore today"
                    }]
                }
                # Channel keys spread LAST so a future edit to action_data cannot
                # silently override them and reintroduce the dropped-notification bug.
                outcome, _ = message_gate.deliver(
                    self, message_gate.NOW, self.name, kind, notify_service, full_message,
                    lambda t=notify_service, a=action_data: self.call_service(
                        f"notify/{t}", message=full_message, data={**a, **self._notification_data()}))
                if outcome == message_gate.OUT_FAILED:
                    self.log(f"Home Assistant did not take the message to {notify_service}", level="WARNING")
                    continue  # not marked: the next look tries again
                self._message_cooldowns[notify_service] = time.time()
                self._save_state()
                if outcome == message_gate.OUT_KEPT:
                    continue
                self._report_gate(kind, notify_service, gate_send, gate_reason)
                self.log(f"Notification sent to {notify_service} ({gate_reason})")
            except Exception as e:
                line_num = traceback.extract_tb(e.__traceback__)[-1].lineno
                self.log(f"Failed to send notification to {notify_service}: {e} (line {line_num})", level="ERROR")

    def _report_gate(self, kind: str, target: str, send: bool, reason: str) -> None:
        """Count the decision in irisone.notify_gate_stats (IQ-28). Never blocks a send."""
        try:
            self.fire_event(irisone_bus.GATE_EVENT, **irisone_bus.gate_event(
                self.name, kind, target, policy.NON_URGENT, send, reason))
        except Exception as e:  # the counter is evidence, not a dependency
            self.log(f"[presence] could not report gate decision: {e}", level="WARNING")

    def _load_state(self):
        """Read persisted cooldowns. Missing or corrupt starts empty."""
        try:
            with open(self.state_file, encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                return {}
            return {k: v for k, v in data.items() if isinstance(v, (int, float))}
        except FileNotFoundError:
            return {}
        except (ValueError, OSError) as e:
            self.log(f"Cooldown state unreadable, starting fresh: {e}", level="WARNING")
            return {}

    def _save_state(self):
        """Persist atomically. Failure must not stop the alert going out."""
        tmp = f"{self.state_file}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self._message_cooldowns, fh)
            os.replace(tmp, self.state_file)
        except OSError as e:
            self.log(
                f"Could not persist cooldown state: {e} -- cooldowns and any "
                f"'Ignore today' will be lost at the next restart", level="WARNING")

    def _handle_notification_action(self, event_name: str, data: Dict[str, Any], kwargs):
        """Handle notification action responses from mobile app."""
        action = data.get("action", "")
        if not action or "." not in action:
            return

        action_parts = action.split(".")
        if len(action_parts) != 3 or action_parts[0] != self.name:
            return

        action_type, notify_service = action_parts[1], action_parts[2]
        if action_type == "ignore":
            try:
                now = self.get_now()
                tomorrow_start = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                self._message_cooldowns[notify_service] = tomorrow_start.timestamp()
                self._save_state()
                self.log(f"Ignore set for {notify_service} until tomorrow")
            except Exception as e:
                line_num = traceback.extract_tb(e.__traceback__)[-1].lineno
                self.log(f"Failed to set ignore until tomorrow for {notify_service}: {e} (line {line_num})", level="ERROR")
