import argparse
import copy
import json
import time
import asyncio
import logging
import aiohttp
from .vendor.mandate import Cognito
from .vendor.mandate.client import CognitoError
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
from itertools import chain
from pathlib import Path
from typing import Callable, List

from homeassistant.exceptions import ConfigEntryAuthFailed

from homeassistant.const import (
    UnitOfTemperature,
)

from .structures import RemoteStatus, SystemDetails, Zone, UnitDetails
from .const import (
    SCAN_INTERVAL,
    MODE_COOLER,
    MODE_COOLER_FAN,
    MODE_HEATER,
    MODE_HEATER_FAN,
    CONTROL_MODE_FAN,
    CONTROL_MODE_TEMP,
    CONF,
    ZONE_TYPE_COMMON,
    ZONE_NONE,
    ZONE_COMMON,
    ZoneType,
)

AWS_REGION = "ap-southeast-2"
AWS_USER_POOL_ID = "ap-southeast-2_uw5VVNlib"
# cognito_userpool_client_id = "6e1lu9fchv82uefiarsp0290v9"
cognito_userpool_client_id = "afh7fftbb0fg2rnagdbgd9b7b"
ObsoleteApiUrl = "https://57uh36mbv1.execute-api.ap-southeast-2.amazonaws.com/api/"

# Sniffed from iOS app, used to replace older mqtt interface.
ApiUrl = "https://tgjgb3bcf3.execute-api.ap-southeast-2.amazonaws.com/prod" + "/v1/"

WebsocketUrl = "https://xs5z2412cf.execute-api.ap-southeast-2.amazonaws.com/prod?token="

_LOGGER = logging.getLogger("magiqtouch")


class MagIQtouch_Driver:
    def __init__(self, user, password, hass=None, config_entry=None):
        self._password = password
        self._user = user
        self.hass = hass
        self.config_entry = config_entry

        self._httpsession = None
        self.httpsession_created = False

        self._AccessToken = None
        self._RefreshToken = None
        self._IdToken = None

        self._IdentityId = None

        self._AccessKeyId = None
        self._SecretKey = None
        self._SessionToken = None

        self.current_state: RemoteStatus = RemoteStatus()
        self.current_system_state: SystemDetails = SystemDetails()
        self.zone_list: List[ZoneType] = []
        self._zone_coolers = dict()
        self._zone_heaters = dict()

        self._update_listener = None
        self._update_listener_override = None

        self.logged_in = False
        self._state_confirmed = False
        self._config_update_required = False
        self.jobs: List[WebsocketJob] = []
        self.verbose = True

    async def shutdown(self):
        _LOGGER.info("shutdown")

        if self.jobs:
            _LOGGER.info("Closing Websockets: self.ws")
            for job in self.jobs:
                if job.ws:
                    await job.ws.close()

        if self._httpsession and self.httpsession_created:
            _LOGGER.info("Closing http session")
            await self._httpsession.close()
            self._httpsession = None
            self.httpsession_created = False

    def set_verbose(self, verbose, initial=False):
        _LOGGER.setLevel(logging.INFO)
        self.verbose = verbose
        if verbose and not initial:
            _LOGGER.warning(f"Current System State: {self.current_system_state}")
            _LOGGER.warning(f"Current State: {self.current_state}")

    @property
    def has_confirmed_state(self) -> bool:
        """Return whether state has been confirmed by the controller this session."""
        return self._state_confirmed

    @property
    def httpsession(self):
        if self.hass:
            from homeassistant.helpers import aiohttp_client

            return aiohttp_client.async_get_clientsession(self.hass)
        else:
            if not self._httpsession:
                self._httpsession = aiohttp.ClientSession(
                    trust_env=True,
                )
                self.httpsession_created = True
            return self._httpsession

    async def startup(self):
        if not self.logged_in and not await self.login():
            raise ConfigEntryAuthFailed("MagIQtouch authentication rejected")
        await self.get_system_details()

        # await self.full_refresh(initial=True)

    async def login(self):
        self.logged_in = False
        self._AccessToken = self._RefreshToken = self._IdToken = None
        _LOGGER.info("Logging in...")
        try:
            ## First, login to cognito with MagiqTouch user/pass
            self._cognito = Cognito(
                user_pool_id=AWS_USER_POOL_ID,
                client_id=cognito_userpool_client_id,
                user_pool_region=AWS_REGION,
                username=self._user,
                aiohttp_session=self.httpsession,
            )

            await self._cognito.authenticate(self._password)

        except CognitoError as ex:
            if ex.error_type in ("UserNotFoundException", "NotAuthorizedException"):
                _LOGGER.warning("MagIQtouch authentication rejected")
                return False
            raise

        self._AccessToken = self._cognito.access_token
        self._RefreshToken = self._cognito.refresh_token
        self._IdToken = self._cognito.id_token

        self.logged_in = True
        return True

    async def ws_send(self, message, checker, timeout=8):
        job = WebsocketJob(
            message=message,
            checker=checker,
            status=0,
            timeout=timeout,
        )

        _LOGGER.info(f"ws send: {message}")

        try:
            await self.ws_handler(job)
            if self.verbose:
                _LOGGER.info("ws sent and received: %s\n%s" % (message, self.current_state))
            return True
        except asyncio.TimeoutError:
            msg = ""
            if isinstance(job.status, str):
                msg = job.status
            elif job.status == 0:
                msg = "No response"
            else:
                msg = f"Unexpected state after {job.status} responses"
            _LOGGER.warning(f"set job timeout after {timeout}s: {msg}")
        return False

    async def ws_handler(self, job):
        token = await self._get_token()
        headers = {"user-agent": "Dart/3.2 (dart:io)", "sec-websocket-protocol": "wasp"}
        counter = 0
        received_states = 0
        background_job = job.checker is None
        receive_timeout = job.timeout or int(SCAN_INTERVAL.total_seconds() - 3)
        client_ws_timeout = getattr(aiohttp, "ClientWSTimeout", None)
        if client_ws_timeout:
            timeout_kwargs = {
                "timeout": client_ws_timeout(
                    ws_receive=receive_timeout,
                    ws_close=None,
                )
            }
        else:
            # aiohttp < 3.12 uses a separate receive_timeout parameter.
            timeout_kwargs = {
                "timeout": receive_timeout,
                "receive_timeout": receive_timeout,
            }
        ws = None
        try:
            async with self.httpsession.ws_connect(
                WebsocketUrl + token,
                headers=headers,
                autoping=False,
                autoclose=True,
                **timeout_kwargs,
            ) as ws:
                _LOGGER.info(f"websocket connected: {self.jobs}")

                job.ws = ws

                # Signal existing background websockets to close
                # This prevents a background refresh jobs from overriding new settings
                for _job in list(self.jobs):
                    if _job.ws and not _job.checker:
                        await _job.ws.close()
                        if _job in self.jobs:
                            self.jobs.remove(_job)

                self.jobs.append(job)

                await ws.send_str(job.message)

                connected_time = time.time()
                while msg := await ws.receive():
                    counter += 1
                    if msg.type in (
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSING,
                        aiohttp.WSMsgType.CLOSED,
                    ):
                        _LOGGER.info(
                            f"ws: received close request after "
                            f"{counter} {msg} {msg.type} {msg.data}"
                        )
                        break
                    elif msg.type == aiohttp.WSMsgType.TEXT:
                        data = json.loads(msg.data)
                        # _LOGGER.info(f"ws: {msg.data}")
                        status = RemoteStatus.from_dict(data)
                        _LOGGER.info(f"{ws} recv: {str(status)}")
                        if job and job.checker:
                            if job.checker(status):
                                _LOGGER.info("received expected resp")
                                job.status = "confirmed"
                                job.checker = None
                                self.process_new_state(status)
                                received_states += 1

                                # This was a set / control message, restart refresh websocket
                                if job.message != self._refresh_msg:
                                    await self.background_refresh()
                                await ws.close()
                                break
                            else:
                                _LOGGER.info(f"received but no match: {status}")
                                if isinstance(job.status, int):
                                    job.status += 1
                        else:
                            self.process_new_state(status)
                            received_states += 1
                            _LOGGER.info("state processed")

                    elif msg.type == aiohttp.WSMsgType.ERROR:
                        raise aiohttp.ClientConnectionError(str(msg))
                    else:
                        _LOGGER.warning(f"ws unexpected: {msg}")

                    if (time.time() - connected_time) > (45 * 60):
                        # cognito auth token lasts (default) 1 hour.
                        # re-start websocket before we get too close to this.
                        _LOGGER.info("cognito refresh")
                        break

            if job.checker is not None or (background_job and received_states == 0):
                raise asyncio.TimeoutError
        except aiohttp.ClientConnectionError:
            _LOGGER.exception("websocket connection failed")
            raise
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            if background_job and received_states:
                _LOGGER.debug(
                    "background websocket closed after %s seconds and %s states",
                    receive_timeout,
                    received_states,
                )
            else:
                _LOGGER.warning(
                    "websocket timeout after %s seconds and %s messages",
                    receive_timeout,
                    counter,
                )
                raise
        except Exception:
            _LOGGER.exception("websocket")
            raise
        finally:
            if job in self.jobs:
                self.jobs.remove(job)
            _LOGGER.info("websocket has closed")

    async def logout(self):
        # TODO does an actually logout help?
        await self.shutdown()

    async def get_system_details(self):
        ## Get system data & MACADDRESS
        redacted = content = None
        try:
            headers = await self._get_auth(self._IdToken)
            async with self.httpsession.get(
                ApiUrl + "devices/system",
                headers=headers,  # {"Authorization": self._cognito.id_token},
            ) as rsp:
                rsp.raise_for_status()
                system_data = (await rsp.json())[0]
                if not isinstance(system_data, dict):
                    content = await rsp.text()
                    raise ValueError(f"Error reading System State: {content}")
                redacted = copy.deepcopy(system_data)
                redacted["System"]["Address"] = "<redacted>"
                redacted["Wifi_Module"]["MacAddressId"] = "<redacted>"
                if self.verbose:
                    _LOGGER.warning(f"Current System State: {json.dumps(redacted)}")
                # parse the json into dataclass after its logged in case of errors
                new_system_state = SystemDetails.from_dict(system_data)
                if new_system_state != self.current_system_state:
                    self.set_system_state(new_system_state)
                    self._config_update_required = True
        except Exception:
            _LOGGER.exception("failed to query devices/system")
            if redacted:
                _LOGGER.error(f"Current System State: {json.dumps(redacted)}")
            raise

    def set_system_state(self, state):
        self.current_system_state = state
        self._mac_address = self.current_system_state.Wifi_Module.MacAddressId
        self._refresh_msg = json.dumps(
            {"action": "status", "params": {"device": self._mac_address}}
        )
        self.device_id = f"magiqtouch_{self._mac_address}"
        self.device_name = "MagIQtouch"
        if self.config_entry:
            self.device_name = self.config_entry.data.get(CONF.TITLE, self.device_name)

    async def _get_token(self):
        if not self.logged_in and not await self.login():
            raise ConfigEntryAuthFailed("MagIQtouch authentication rejected")
        try:
            await self._cognito.check_token(renew=True)
        except CognitoError as exc:
            if exc.error_type not in ("NotAuthorizedException", "UserNotFoundException"):
                raise
            if not await self.login():
                raise ConfigEntryAuthFailed("MagIQtouch authentication rejected") from exc
        return self._cognito.id_token

    async def _get_auth(self, token=None):
        token = token or await self._get_token()
        return {"Authorization": f"Bearer {token}"}

    def set_listener(self, listener):
        self._update_listener = listener

    def create_task(self, co):
        if self.hass:
            return self.hass.async_create_task(co)
        else:
            return asyncio.create_task(co)

    async def refresh_state(self):
        return await self.full_refresh()

    async def background_refresh(self):
        self.create_task(self._run_background_refresh())

    async def _run_background_refresh(self):
        try:
            await self.full_refresh()
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            _LOGGER.warning("Background refresh failed: %s", ex)

    async def full_refresh(self, initial=False):
        _LOGGER.info("refresh")
        if not self.logged_in:
            await self.startup()
            initial = True

        ts = 0 if initial else self.current_state.timestamp
        if initial:
            checker = lambda state: state.runningMode and (state.timestamp != ts)
            timeout = 12
        else:
            checker = None
            timeout = 8
        if not await self.ws_send(self._refresh_msg, checker, timeout):
            raise asyncio.TimeoutError("MagIQtouch state refresh was not confirmed")
        if initial or self._config_update_required:
            self.update_zone_list()
            if initial:
                self._config_update_required = False
                await self.save_config_data()
            else:
                self.create_task(self.save_config_data())

    async def save_config_data(self):
        if self.hass and self.config_entry:
            data = self.update_config_data({**self.config_entry.data})
            self.hass.config_entries.async_update_entry(self.config_entry, data=data)
            if self._config_update_required:
                _LOGGER.warning("system state change detected, current state saved")
                self._config_update_required = False
                await self.hass.config_entries.async_reload(self.config_entry.entry_id)

    def update_config_data(self, data):
        data[CONF.STATE] = self.current_state.to_dict()
        data[CONF.SYS_STATE] = self.current_system_state.to_dict()
        data[CONF.ZONES] = self.zone_list
        data[CONF.TITLE] = self.device_name
        return data

    def process_new_state(self, new_state):
        if self._update_listener_override:
            logger = _LOGGER.warning if self.verbose else _LOGGER.debug
            logger("State watching: %s" % new_state)
            return self._update_listener_override(new_state)

        verbose = self.verbose or self.current_state.runningMode == ""
        if verbose and new_state != self.current_state:
            _LOGGER.warning(f"Current State: {new_state}")

        self.current_state.update(new_state)
        self._zone_coolers.clear()
        self._zone_heaters.clear()
        self._state_confirmed = True

        if self._update_listener:
            _LOGGER.debug("State updated: %s" % new_state)
            self._update_listener()

    def new_remote_props(self, state=None):
        state = state or self.current_state
        timestamp = int(datetime.now(timezone.utc).timestamp() * 1000)
        state.timestamp = timestamp

        data = {
            "action": "command",
            "params": state.to_dict(),
        }
        return data

    @staticmethod
    def state_checker(state, units, zone, field, value):
        check = []
        if "c" in units:
            check.extend(state.cooler)
        if "h" in units:
            check.extend(state.heater)
        matching = [unit for unit in check if MagIQtouch_Driver.zone_match(unit, zone)]
        return bool(matching) and all(getattr(unit, field) == value for unit in matching)

    async def ensure_state_confirmed(self):
        if self._state_confirmed:
            return
        _LOGGER.info("refreshing state from device before first command")
        if not await self.ws_send(self._refresh_msg, lambda state: True, timeout=5):
            raise asyncio.TimeoutError("Could not confirm state before command")

    async def send_current_state(self, checker, data=None):
        await self.ensure_state_confirmed()

        ts = self.current_state.timestamp
        data = data or self.new_remote_props()
        jdata = json.dumps(data)
        if not checker:
            checker = (lambda state: state.timestamp != ts,)

        _LOGGER.info("sending new settings")
        if not await self.ws_send(jdata, checker):
            # Command wasn't confirmed; refresh to resync local state with device
            await self.background_refresh()

    def get_zone_name(self, zone):
        if not zone:
            return ""
        if isinstance(zone, ZoneType):
            return zone.name or zone.type
        if isinstance(zone, Zone):
            return zone.Name
        raise ValueError()
        return zone

    def update_zone_list(self) -> List[ZoneType]:
        if self.current_system_state.NoOfZoneControls == 0:
            zone_list = [ZONE_NONE]
        else:
            # Always create a common / master entity
            zones: set[ZoneType] = {ZONE_COMMON}  # Use set to provide de-duplication
            for d in self.current_state.cooler + self.current_state.heater:
                if d.zoneType != ZONE_TYPE_COMMON:
                    zones.add(ZoneType(d.zoneType, d.name))
            zone_list = list(zones)
        if zone_list != self.zone_list:
            self.zone_list = zone_list
            self._config_update_required = True
        return self.zone_list

    @staticmethod
    def zone_match(dev, zone):
        return (zone in (ZONE_NONE, ZONE_COMMON) and dev.zoneType == zone.type) or (
            ZoneType(dev.zoneType, dev.name) == zone
        )

    def available_coolers(self, zone):
        if zone not in self._zone_coolers:
            self._zone_coolers[zone] = [
                d for d in self.current_state.cooler if self.zone_match(d, zone)
            ]
            _LOGGER.debug(f"self._zone_coolers: {self._zone_coolers}")

        return self._zone_coolers[zone]

    def available_heaters(self, zone):
        if zone not in self._zone_heaters:
            self._zone_heaters[zone] = [
                d for d in self.current_state.heater if self.zone_match(d, zone)
            ]
            _LOGGER.debug(f"self._zone_heaters: {self._zone_heaters}")

        return self._zone_heaters[zone]

    def active_device(self, zone=ZONE_NONE, state=None) -> UnitDetails:
        # if a zone has both heater and cooler, return the one
        # that matches system state.
        # Otherwise just return the device that's in zone.
        # devices = self.available_coolers(zone) + self.available_heaters(zone)
        # if not devices:
        #    raise ValueError(f"invalid zone: {state}")
        state = state or self.current_state
        if state.runningMode in (MODE_COOLER, MODE_COOLER_FAN):
            devices = (
                self.available_coolers(zone)
                or self.available_heaters(zone)
                or self.current_state.cooler
                or self.current_state.heater
            )
        elif state.runningMode in (MODE_HEATER, MODE_HEATER_FAN):
            devices = (
                self.available_heaters(zone)
                or self.available_coolers(zone)
                or self.current_state.heater
                or self.current_state.cooler
            )
        elif state.runningMode == "":
            raise ValueError(f"state not yet read: {state.runningMode}")
        else:
            raise ValueError(f"active device unknown mode: {state}")
        if devices:
            return devices[0]
        else:
            raise ValueError(f"active device unknown for '{zone}': {state}")

    @property
    def native_unit_of_measurement(self):
        if self.active_device().temperature_units.lower() == "c":
            return UnitOfTemperature.CELSIUS
        else:
            return UnitOfTemperature.FAHRENHEIT

    async def set_off(self):
        await self.ensure_state_confirmed()
        self.current_state.systemOn = False
        checker = lambda state: not state.systemOn
        await self.send_current_state(checker)

    async def set_on(self):
        await self.ensure_state_confirmed()
        self.current_state.systemOn = True
        checker = lambda state: bool(state.systemOn)
        await self.send_current_state(checker)

    def get_zone_onoff(self, zone):
        """Returns specific zone on and off."""
        device = self.active_device(zone)
        return self.current_state.systemOn and device and device.zoneOn

    async def set_zone_onoff(self, zone, is_on):
        """Turns a specific zone on and off."""
        await self.ensure_state_confirmed()
        if zone and zone in (ZONE_COMMON, ZONE_NONE):
            on_state = None
            return
        on_state = bool(is_on)
        for device in chain(self.available_coolers(zone), self.available_heaters(zone)):
            device.zoneOn = on_state
        checker = partial(
            self.state_checker, units="hc", zone=zone, field="zoneOn", value=on_state
        )
        # if is_on:
        #     # if any zone is on, system needs to be on
        #     self.current_state.systemOn = True
        # else:
        #     # if all zones are off, turn off system
        #     all_dev = chain(self.current_state.cooler, self.current_state.heater)
        #     if not [d for d in all_dev if d.zoneOn]:
        #         _LOGGER.info("All zones off, turning system off")
        #         self.current_state.systemOn = False

        _LOGGER.info(f"set_zone_onoff {zone}={is_on} = {self.current_state}")
        await self.send_current_state(checker)

    async def set_fan_only(self, zone=ZONE_NONE):
        await self.ensure_state_confirmed()
        runningMode = self.current_state.runningMode
        if runningMode in (MODE_COOLER, MODE_COOLER_FAN):
            await self.set_fan_only_evap(zone)
        elif runningMode in (MODE_HEATER, MODE_HEATER_FAN):
            await self.set_fan_only_heater(zone)
        else:
            _LOGGER.error(f"Don't know how to turn on fan from runningMode: {runningMode}")

    def _reset_device_state(self, zone):
        for device in chain(self.available_coolers(zone), self.available_heaters(zone)):
            device.runningState = "NOT_REQUIRED"
            device.zoneRunningState = "NOT_REQUIRED"

    async def set_fan_only_evap(self, zone=ZONE_NONE):
        await self.ensure_state_confirmed()
        self.current_state.systemOn = True
        self.current_state.runningMode = MODE_COOLER_FAN
        self._reset_device_state(zone)
        checker = lambda state: state.systemOn and state.runningMode == MODE_COOLER_FAN
        await self.send_current_state(checker)

    async def set_fan_only_heater(self, zone=ZONE_NONE):
        await self.ensure_state_confirmed()
        self.current_state.systemOn = True
        self.current_state.runningMode = MODE_HEATER_FAN
        self._reset_device_state(zone)
        checker = lambda state: state.systemOn and state.runningMode == MODE_HEATER_FAN
        await self.send_current_state(checker)

    async def set_heating_by_temperature(self, zone=ZONE_NONE, temperature=None):
        await self.ensure_state_confirmed()
        expected = {"control_mode": CONTROL_MODE_TEMP}
        for heater in self.available_heaters(zone):
            heater.control_mode = CONTROL_MODE_TEMP
            if temperature is not None:
                heater.set_temp = round(float(temperature))
                expected["set_temp"] = heater.set_temp
        await self.set_heating(zone, expected)

    async def set_heating_by_speed(self, zone=ZONE_NONE, speed=None):
        await self.ensure_state_confirmed()
        expected = {"control_mode": CONTROL_MODE_FAN}
        for heater in self.available_heaters(zone):
            heater.control_mode = CONTROL_MODE_FAN
            if speed is not None:
                heater.fan_speed = int(speed)
                expected["fan_speed"] = heater.fan_speed
        if speed is not None:
            self.current_state.fan.heater_Fan_Speed = int(speed)
        await self.set_heating(zone, expected)

    async def set_heating(self, zone=ZONE_NONE, expected=None):
        await self.ensure_state_confirmed()
        self.current_state.systemOn = True
        self.current_state.runningMode = MODE_HEATER
        self._reset_device_state(zone)
        for heater in self.available_heaters(zone):
            heater.runningState = "REQUIRED_RUNNING"
            heater.zoneRunningState = "REQUIRED_RUNNING"

        def checker(state):
            expected_fan_speed = (expected or {}).get("fan_speed")
            return (
                state.systemOn
                and state.runningMode == MODE_HEATER
                and (
                    expected_fan_speed is None or state.fan.heater_Fan_Speed == expected_fan_speed
                )
                and all(
                    self.state_checker(
                        state,
                        units="h",
                        zone=zone,
                        field=field,
                        value=value,
                    )
                    for field, value in (expected or {}).items()
                )
            )

        await self.send_current_state(checker)

    async def set_cooling_by_temperature(self, zone=ZONE_NONE, temperature=None):
        await self.ensure_state_confirmed()
        expected = {"control_mode": CONTROL_MODE_TEMP}
        for cooler in self.available_coolers(zone):
            cooler.control_mode = CONTROL_MODE_TEMP
            if temperature is not None:
                cooler.set_temp = round(float(temperature))
                expected["set_temp"] = cooler.set_temp
        await self.set_cooling(zone, expected)

    async def set_cooling_by_speed(self, zone=ZONE_NONE, speed=None):
        await self.ensure_state_confirmed()
        expected = {"control_mode": CONTROL_MODE_FAN}
        for cooler in self.available_coolers(zone):
            cooler.control_mode = CONTROL_MODE_FAN
            if speed is not None:
                cooler.fan_speed = int(speed)
                expected["fan_speed"] = cooler.fan_speed
        if speed is not None:
            self.current_state.fan.cooler_Fan_Speed = int(speed)
        await self.set_cooling(zone, expected)

    async def set_cooling(self, zone=ZONE_NONE, expected=None):
        await self.ensure_state_confirmed()
        self.current_state.systemOn = True
        self.current_state.runningMode = MODE_COOLER
        self._reset_device_state(zone)
        for cooler in self.available_coolers(zone):
            cooler.runningState = "REQUIRED_RUNNING"
            cooler.zoneRunningState = "REQUIRED_RUNNING"

        def checker(state):
            expected_fan_speed = (expected or {}).get("fan_speed")
            return (
                state.systemOn
                and state.runningMode == MODE_COOLER
                and (
                    expected_fan_speed is None or state.fan.cooler_Fan_Speed == expected_fan_speed
                )
                and all(
                    self.state_checker(
                        state,
                        units="c",
                        zone=zone,
                        field=field,
                        value=value,
                    )
                    for field, value in (expected or {}).items()
                )
            )

        await self.send_current_state(checker)

    # async def set_aoc_by_temperature(self, zone=ZONE_NONE):
    #     for cooler in self.available_coolers(zone):
    #         cooler.control_mode = CONTROL_MODE_TEMP
    #     await self.set_add_on_cooler()

    # async def set_aoc_by_speed(self, zone=ZONE_NONE):
    #     for cooler in self.available_coolers(zone):
    #         cooler.control_mode = CONTROL_MODE_FAN
    #     await self.set_add_on_cooler()

    # async def set_add_on_cooler(self):
    #     # todo don't know if this works, just a guess so far
    #     self.current_state.systemOn = True
    #     # if sys_state.AOCFixed.InSystem or sys_state.AOCInverter.InSystem:
    #     self.current_state.runningMode = MODE_COOLER_AOC
    #     change = [
    #         ("systemOn", True),
    #         ("runningMode", MODE_COOLER_AOC),
    #     ]

    #     def checker(state):
    #         nonlocal change
    #         return all((getattr(state, f) == v for f, v in change))

    #     await self.send_current_state(checker)

    async def set_current_speed(self, speed, zone=ZONE_NONE):
        await self.ensure_state_confirmed()
        speed = int(speed)
        running_mode = self.current_state.runningMode
        if running_mode in (MODE_COOLER, MODE_COOLER_FAN):
            units = self.available_coolers(zone)
            unit_type = "c"
            fan_field = "cooler_Fan_Speed"
        elif running_mode in (MODE_HEATER, MODE_HEATER_FAN):
            units = self.available_heaters(zone)
            unit_type = "h"
            fan_field = "heater_Fan_Speed"
        else:
            raise ValueError(f"fan speed unavailable in mode: {running_mode}")
        for unit in units:
            unit.fan_speed = speed
        setattr(self.current_state.fan, fan_field, speed)

        def checker(state):
            return (
                self.state_checker(
                    state,
                    units=unit_type,
                    zone=zone,
                    field="fan_speed",
                    value=speed,
                )
                and getattr(state.fan, fan_field) == speed
            )

        await self.send_current_state(checker)

    async def set_temperature(self, new_temp, zone=ZONE_NONE):
        await self.ensure_state_confirmed()
        new_temp = round(new_temp)
        if device := self.active_device(zone):
            device.set_temp = new_temp
            # checker = lambda state: self.active_device(state, zone).set_temp == new_temp
            units = "h"
            if self.current_state.runningMode in (MODE_COOLER, MODE_COOLER_FAN):
                units = "c"
            checker = partial(
                self.state_checker, units=units, zone=zone, field="set_temp", value=new_temp
            )
            await self.send_current_state(checker)

    # def get_installed_device_config(self):
    #     # todo update attrs or delete function
    #     device = {}
    #     if self.current_system_state.HeaterInSystem:
    #         device = self.current_system_state.Heater
    #     elif self.current_system_state.AOCFixedInSystem:
    #         device = self.current_system_state.AOCFixed
    #     elif self.current_system_state.AOCInverterInSystem:
    #         device = self.current_system_state.AOCInverter
    #     elif self.current_system_state.NoOfEVAPInSystem > 0:
    #         device = self.current_system_state.EVAPCooler

    #     return device


@dataclass
class WebsocketJob:
    message: str
    checker: Callable | None
    status: int | str
    timeout: float
    ws: aiohttp.ClientWebSocketResponse | None = None


def main():
    logging.basicConfig(level=logging.INFO)
    # Read in command-line parameters
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "-e",
        "--email",
        required=True,
        help="Your Magiqtouch login email",
    )
    parser.add_argument(
        "-p",
        "--password",
        required=True,
        help="Your Magiqtouch login password",
    )

    import sys

    print(sys.argv)
    args = parser.parse_args()
    user = args.email
    password = args.password

    m = MagIQtouch_Driver(user=user, password=password)
    m.set_verbose(True, initial=True)

    loop = asyncio.get_event_loop()

    async def atest():
        try:
            await m.login()
            await m.get_system_details()
            await m.refresh_state()
            while not m.current_state.timestamp:
                await asyncio.sleep(1)
                print(".", end="")
        finally:
            await m.shutdown()

    loop.run_until_complete(atest())

    # loop.run_until_complete(m.refresh_state())
    # time.sleep(2)

    print("")
    print("Current State:")
    print(str(m.current_state))
    print("")


if __name__ == "__main__":
    main()
