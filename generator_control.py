#!/usr/bin/env python3
import json
import os
import socket
import struct
import fcntl
import subprocess
import sys
import threading
from copy import deepcopy

from os.path import join, dirname, exists
from pprint import pprint, pformat
from time import time, sleep, monotonic

from plugin_dbus import create_input, update_input, create_service, start_dbus

import dbus
from dbus.mainloop.glib import DBusGMainLoop

# our own packages
sys.path.insert(1, os.path.join(os.path.dirname(__file__), 'velib_python'))

from vedbus import VeDbusItemImport
from ve_utils import unwrap_dbus_value

INV_SWITCH_OFF = 4
INV_SWITCH_ON = 3
INV_SWITCH_INVERT_ONLY = 2
INV_SWITCH_CHARGE_ONLY = 1

REVERSE_POWER_THRESHOLD = -500  # Watts

DEFAULT_MODE = "Off"

TIMESTEP = 1
REVERSE_POWER_COUNTER_THRESHOLD = 10 / TIMESTEP  # 10s
AC_SAFTEY_LOOP_COUNTER_THRESHOLD = 30 / TIMESTEP # Time for which the Quattro must show disco LEDs before triggering an EStop Shutdown.
INVERTER_ON_DELAY = 60 / TIMESTEP # Delay for which the Battery contactors must be closed before the alarms which can shut down ths system start counting

MIN_LOG_INTERVAL = 10
# Caused a crash on newer generators?
PROFILEMEMORY = False

# CAN Bus Logging
CCS_A_FRAME_ID = 0x112
BATTERY_CAN_INTERFACE = "vecan0"
CCS_A_FRAME_TIMEOUT = 2000 # ms

if PROFILEMEMORY:
    import tracemalloc

class GeneratorController():
    def __init__(self):
        DBusGMainLoop(set_as_default=True)
        self.dbusConn = dbus.SessionBus() if 'DBUS_SESSION_BUS_ADDRESS' in os.environ else dbus.SystemBus()
        self.Mode = ""
        self.tick_time = time()
        self.mode_entry_time = time()
        self._Toggle_State = False
        self._inverter_switch_mode_update_time = 0
        self.Off_Button_Pressed_Counter = 0
        self.BMS_Disable = False
        self.DSE_Panel_Lock_Mode_Request = True
        self.Battery_SOC = 0
        self.Battery_Charge_Limit = 0
        self.Battery_Discharge_Limit = 0
        self.Battery_Contactors_Closed = False
        self.Battery_Contactors_Closed_Time = 0
        self.AC_Output_Power = None
        self.AC_InputCurrentLimit = None
        self.Inverter_Switch_Mode = 0
        self.Reverse_Power_Counter = 0
        self.disco_led_counter = 0
        self.Reverse_Power_Alarm = False
        self.Reverse_Power_Shutdown = False
        self.ac_safety_loop_shutdown = False
        self.Inverter_Connected = False
        self.BMS_Connected = False
        self.input_values = {}
        self.prev_input_values = {}
        self.relay_targets = {}
        self.relay_states = {}
        self.quattro_leds = {}
        self.inverter_delay = 0

        self._last_log = {}
        self.duplicate_log_counter = {}

        self.can_monitor = CAN_Monitor(BATTERY_CAN_INTERFACE, [CCS_A_FRAME_ID])

        self.can_ccs_a_frame = None
        self.can_current = None
        self.can_fault_line_voltage = None
        self.can_ignition_voltage = None
        self.can_flags_BMainContactor = None
        self.can_flags_BPreChgOn = None
        self.can_flags_BFault = None
        self.can_flags_BDriveReq = None
        self.can_flags_BDIgnition = None
        self.can_flags_BBMSPower = None
        self.can_flags_BIgnition = None

        start_dbus()
        self.service = create_service()

        self.dbusinput_plugin_state = create_input(
            service=self.service,
            index="generator_control_state",
            name="Genset Control State",
            value=0,
            labels=["N/A", "Off", "On", "ChargeOnly"],
            group="Plugins"
        )

        self.dbusinput_plugin_state_timer = create_input(
            service=self.service,
            index="generator_control_state_timer",
            name="Genset Control State Timer",
            value=0,
            group="Plugins"
        )

        self.dbusinput_bms_state = create_input(
            service=self.service,
            index="bms_ccs_state",
            name="BMS State",
            value=0,
            labels=["Off",
                    "Run",
                    "Charge",
                    "PreCharge",
                    "Shutdown",
                    "Init",
                    "eStop",
                    "Error"],
            group="BMS"
        )

        self.dbusinput_bms_flags = create_input(
            service=self.service,
            index="bms_ccs_flags",
            name="BMS Status Flags",
            value=0,
            group="BMS"
        )

        self.dbusinput_bms_can_age = create_input(
            service=self.service,
            index="bms_ccs_a_frame_age",
            name="BMS CAN Frame Age",
            value=0,
            group="BMS"
        )

        # Register after all paths and initial values have been added.
        self.service.register()

        if PROFILEMEMORY:
            self._initial_snapshot = None
            self._current_snapshot = None

        self.dbus_items_spec = {
            "battery_soc": {"service": "com.victronenergy.system", "path": "/Dc/Battery/Soc"},
            "battery_charge_limit": {"service": "com.victronenergy.battery.socketcan_vecan0",
                                     "path": "/Info/MaxChargeCurrent"},
            "battery_discharge_limit": {"service": "com.victronenergy.battery.socketcan_vecan0",
                                        "path": "/Info/MaxDischargeCurrent"},
            "ac_output_power":    {"service": "com.victronenergy.vebus.ttyS2", "path": "/Ac/Out/L1/P"},
            "ac_input_current_limit":    {"service": "com.victronenergy.vebus.ttyS2",
                                          "path": "/Ac/In/1/CurrentLimit"},
            "inverter_switch_mode": {"service": "com.victronenergy.vebus.ttyS2", "path": "/Mode"},
            "relay_0": {"service": "com.victronenergy.system", "path": "/Relay/0/State"},
            "relay_1": {"service": "com.victronenergy.system", "path": "/Relay/1/State"},
            "relay_2": {
                "service": "com.victronenergy.switch.genset_io",
                "path": "/SwitchableOutput/off_button_led/State"
            },
            "relay_3": {
                "service": "com.victronenergy.switch.genset_io",
                "path": "/SwitchableOutput/on_button_led/State"
            },
            "relay_4": {
                "service": "com.victronenergy.switch.genset_io",
                "path": "/SwitchableOutput/charge_button_led/State"
            },
            "relay_5": {
                "service": "com.victronenergy.switch.genset_io",
                "path": "/SwitchableOutput/bms_wake/State"
            },
            "relay_6": {
                "service": "com.victronenergy.switch.genset_io",
                "path": "/SwitchableOutput/dse_remote_start/State"
            },
            "relay_7": {
                "service": "com.victronenergy.switch.genset_io",
                "path": "/SwitchableOutput/dse_lock_keypad_mode/State"
            },
            "relay_8": {
                "service": "com.victronenergy.switch.genset_io",
                "path": "/SwitchableOutput/earth_leakage_reset/State"
            },
            "relay_9": {
                "service": "com.victronenergy.switch.genset_io",
                "path": "/SwitchableOutput/reverse_power_detection/State"
            },
            "quattro_inverter_led": {"service": "com.victronenergy.vebus.ttyS2", "path": "/Leds/Inverter"},
            "quattro_mains_led": {"service": "com.victronenergy.vebus.ttyS2", "path": "/Leds/Mains"},
            "input_off_button": {
                "service": "com.victronenergy.switch.genset_io",
                "path": "/GenericInput/off_button/Value"
            },
            "input_on_button": {
                "service": "com.victronenergy.switch.genset_io",
                "path": "/GenericInput/on_button/Value"
            },
            "input_charge_button": {
                "service": "com.victronenergy.switch.genset_io",
                "path": "/GenericInput/charge_button/Value"
            },
            "input_off_button_led_state": {
                "service": "com.victronenergy.switch.genset_io",
                "path": "/GenericInput/off_button_led_state/Value"
            },
            "input_on_button_led_state": {
                "service": "com.victronenergy.switch.genset_io",
                "path": "/GenericInput/on_button_led_state/Value"
            },
            "input_charge_button_led_state": {
                "service": "com.victronenergy.switch.genset_io",
                "path": "/GenericInput/charge_button_led_state/Value"
            },
            "input_bms_wake_state": {
                "service": "com.victronenergy.switch.genset_io",
                "path": "/GenericInput/bms_wake_state/Value"
            },
        }

        self.dbus_items = {}

        self.check_and_create_connections()

    def __del__(self):
        if self.can_monitor:
            self.can_monitor.stop()

    @property
    def Fault_Pending(self):
        if (self.Reverse_Power_Detected):
            print("Reverse Power Fault", flush=True)
            return True
        if (self.disco_led_counter > 0):
            print("EStop/AC Safety Loop Fault", flush=True)
            return True
        return False

    @property
    def Fault_Detected(self):
        if self.Mode not in ["Off", "On", "ChargeOnly"]:
            print("Mode Fault", flush=True)
            return True
        if self.BMS_Connected == False:
            print("BMS Fault", flush=True)
            return True
        if (self.Mode != "Off") and (self.Inverter_Connected == False):
            print("Inverter Fault", flush=True)
            return True
        if (self.Reverse_Power_Shutdown == True) or (self.Reverse_Power_Alarm == True):
            print("Reverse Power Fault", flush=True)
            return True
        if (self.ac_safety_loop_shutdown == True):
            print("EStop/AC Safety Loop Fault", flush=True)
            return True
        return False

    # if self.Relays_Connected == False:
    #     return True

    def update_inputs(self):
        # Debounce queue for each input. Can change the amount of debounce required by changing the length of the queue
        if self.prev_input_values == {}:
            print("Initialise Prev values for debounce")
            self.prev_input_values = {
                "Off_Button": [0, 0],
                "On_Button": [0, 0],
                "Charge_Button": [0, 0],
                "Off_LED": [0],
                "On_LED": [0],
                "Charge_LED": [0],
                "BMS_Wake": [0, 0],
            }
            pprint(self.prev_input_values)

        new_input_values = {
            "Off_Button": self.get_dbus_value("input_off_button"),
            "On_Button": self.get_dbus_value("input_on_button"),
            "Charge_Button": self.get_dbus_value("input_charge_button"),
            "Off_LED": self.get_dbus_value("input_off_button_led_state"),
            "On_LED": self.get_dbus_value("input_on_button_led_state"),
            "Charge_LED": self.get_dbus_value("input_charge_button_led_state"),
            "BMS_Wake": self.get_dbus_value("input_bms_wake_state"),
        }

        # Only change the input_values field if the full set of previous values are the same.
        for key in new_input_values:
            self.prev_input_values[key].append(new_input_values[key])
            del self.prev_input_values[key][0]
            if all(self.prev_input_values[key]):
                self.input_values[key] = 1
            elif not any(self.prev_input_values[key]):
                self.input_values[key] = 0
            else:
                # Leave input unchanged
                pass

    @property
    def Off_Button_Pressed(self):
        return self.input_values.get("Off_Button")

    @property
    def On_Button_Pressed(self):
        return self.input_values.get("On_Button")

    @property
    def Charge_Button_Pressed(self):
        return self.input_values.get("Charge_Button")

    @property
    def Off_LED_Feedback(self):
        return self.input_values.get("Off_LED")

    @property
    def On_LED_Feedback(self):
        return self.input_values.get("On_LED")

    @property
    def Charge_LED_Feedback(self):
        return self.input_values.get("Charge_LED")

    @property
    def BMS_Wake_Feedback(self):
        return self.input_values.get("BMS_Wake")

    @property
    def Off_LED(self):
        return self.Mode == "Off" and not self.BMS_Disable

    @property
    def On_LED(self):
        return self.Mode == "On"

    @property
    def Charge_LED(self):
        return self.Mode == "ChargeOnly"

    @property
    def BMS_Wake(self):
        # BMS Wake set in all modes except off with low SOC
        return not ((self.Mode == "Off") and ((self.Battery_SOC < 50) or (self.BMS_Disable)))

    @property
    def DSE_Remote_Start(self):
        # Remote Start only set in "On" mode
        return ((self.Mode == "On") and (self.can_flags_BMainContactor == True))

    @property
    def RCD_Reset_Switch(self):
        # If (on and off) or (charge and off) buttons held down then trigger RCD reset relay
        return (
                ((self.Off_Button_Pressed) and (self.On_Button_Pressed) and not (self.Charge_Button_Pressed))
        )

    @property
    def Service_Restart_Requested(self):
        # If all 3 buttons held down then trigger script reset
        return ((self.Off_Button_Pressed) and (self.On_Button_Pressed) and (self.Charge_Button_Pressed))

    @property
    def Inverter_Switch_Mode_Target(self):
        modes = {"Off": INV_SWITCH_OFF, "On": INV_SWITCH_ON, "InvertOnly": INV_SWITCH_INVERT_ONLY,
                 "ChargeOnly": INV_SWITCH_CHARGE_ONLY}
        return modes.get(self.Mode)

    @property
    def Reverse_Power_Detected(self):
        if self.Quattro_Alarms_Valid and (self.AC_Output_Power is not None):
            return self.AC_Output_Power < REVERSE_POWER_THRESHOLD
        else:
            return False

    def Check_Battery_Contactors_Closed(self):
        if (self.Battery_Charge_Limit) and (self.Battery_Discharge_Limit): # Non-zero current limits means that 48V system is online
            self.Battery_Contactors_Closed = True
            self.Battery_Contactors_Closed_Time += 1
        else:
            self.Battery_Contactors_Closed = False
            self.Battery_Contactors_Closed_Time = 0
            self.inverter_delay = 10

    @property
    def Quattro_Alarms_Valid(self):
        return (self.Battery_Contactors_Closed_Time > INVERTER_ON_DELAY)

    @property
    def Generator_Start_Requested(self):
        return self.relay_states[0]

    @property
    def generator_mode_time(self):
        return round(self.tick_time - self.mode_entry_time, 1)

    def update_mode(self):
        _last_mode = self.Mode
        # Update the input whenever its state changes

        if self.Mode == "":
            self.Mode = DEFAULT_MODE

        if self.Off_Button_Pressed:
            self.Off_Button_Pressed_Counter += 1
        else:
            self.Off_Button_Pressed_Counter = 0

        if self.Off_Button_Pressed_Counter >= 5:
            self.BMS_Disable = True



        if ((self.Off_Button_Pressed) and (self.Charge_Button_Pressed) and not (self.On_Button_Pressed)):
            self.DSE_Panel_Lock_Mode_Request = False

        if self.Off_Button_Pressed and not (self.On_Button_Pressed or self.Charge_Button_Pressed):
            self.Mode = "Off"
        elif self.Reverse_Power_Alarm:
            self.Reverse_Power_Shutdown = True
            self.Mode = "Off"
        elif self.ac_safety_loop_shutdown == True:
            # NOTE :This will prevent the system from being turned back on until the isolator has been cycled.
            self.Mode = "Off"
        elif self.On_Button_Pressed and not (self.Off_Button_Pressed or self.Charge_Button_Pressed):
            self.Mode = "On"
            self.BMS_Disable = False
            self.Reverse_Power_Shutdown = False
            self.ac_safety_loop_shutdown = False
            self.DSE_Panel_Lock_Mode_Request = True
        elif self.Charge_Button_Pressed and not (self.On_Button_Pressed or self.Off_Button_Pressed):
            self.Mode = "ChargeOnly"
            self.BMS_Disable = False
            self.Reverse_Power_Shutdown = False
            self.ac_safety_loop_shutdown = False
            self.DSE_Panel_Lock_Mode_Request = True
        else:
            pass  # Leave mode unchanged
        #
        # if (_last_mode != "Off") and (self.Mode != "Off"):
        #     print(self, flush=True)
        if _last_mode != self.Mode:
            self.mode_entry_time = time()
            self.store_state()

        update_input(self.dbusinput_plugin_state, {"Off": 1, "On": 2, "ChargeOnly": 3}.get(self.Mode, 0))
        update_input(self.dbusinput_plugin_state_timer, self.generator_mode_time)

    def get_dbus_value(self, dbus_item_name: str):
        if (dbus_item := self.dbus_items.get(dbus_item_name)) is not None:
            # print(f"Get DBus Value () : {dbus_item.serviceName} - {dbus_item.path}", flush=True)
            t0 = time()
            try:
                return unwrap_dbus_value(dbus_item._proxy.GetValue())
            except dbus.exceptions.DBusException as e:
                print(f"Could not get DBUS Item : {dbus_item.serviceName} - {dbus_item.path}", flush=True)
                print(e, flush=True)
                self.clear_dbus_item(dbus_item_name)
                duration = time() - t0
                timeout = 10
                if duration > timeout:
                    print(f"Call took more than {timeout}s, potentially unrecoverable situation! raising exception!")
                    raise

    def set_dbus_value(self, dbus_item_name: str, value):
        if (dbus_item := self.dbus_items.get(dbus_item_name)) is not None:
            # print(f"Set DBus Value () : {dbus_item.serviceName} - {dbus_item.path} : {Value}", flush=True))
            t0 = time()
            try:
                dbus_item.set_value(value)
                return True
            except dbus.exceptions.DBusException as e:
                print(f"Could not set DBUS Item : {dbus_item.serviceName} - {dbus_item.path} : {value}", flush=True)
                print(e, flush=True)
                self.clear_dbus_item(dbus_item_name)
                duration = time() - t0
                timeout = 10
                if duration > timeout:
                    print(f"Call took more than {timeout}s, potentially unrecoverable situation! raising exception!")
                    raise
                return False
        print(f"Dbus Item has been cleared so cannot be set until it is reconnected : {dbus_item_name} ")
        return False

    def clear_dbus_item(self, dbus_item_name):
        print(f"Removing dbus item : {dbus_item_name}", flush=True)
        try: # Try to remove the offending dbus item
            dbus_item = self.dbus_items.pop(dbus_item_name)
            del dbus_item
        except KeyError:
            print("Could not find dbus item to remove", flush=True)

    def update_battery_soc(self):
        val = self.get_dbus_value("battery_soc")
        if val is not None:
            self.BMS_Connected = True
            self.Battery_SOC = val
        else:
            self.BMS_Connected = False
            print("Did not receive data from battery about SOC", flush=True)
            self.Battery_SOC = 0

    def update_battery_limits(self):
        charge_lim = self.get_dbus_value("battery_charge_limit")
        discharge_lim = self.get_dbus_value("battery_discharge_limit")
        if (charge_lim is not None) and (discharge_lim is not None):
            self.BMS_Connected = True
            self.Battery_Charge_Limit = round(charge_lim,1)
            self.Battery_Discharge_Limit = round(discharge_lim,1)
        else:
            self.BMS_Connected = False
            print("Did not receive data from battery about current limits", flush=True)

    def update_ac_output_power(self):
        val = self.get_dbus_value("ac_output_power")
        if val is not None:
            self.Inverter_Connected = True
            self.AC_Output_Power = round(val, 1)
        else:
            self.Inverter_Connected = False
            print("Did not receive data from inverter", flush=True)
            self.AC_Output_Power = None
            self.clear_dbus_item("ac_output_power")

    def update_inverter_switch_mode(self):
        val = self.get_dbus_value("inverter_switch_mode")
        if val is not None:
            self.Inverter_Connected = True
            self.Inverter_Switch_Mode = val
        else:
            self.Inverter_Connected = False
            print("Did not receive switch mode from inverter", flush=True)
            self.Inverter_Switch_Mode = 0

    def update_relay_states(self):
        self.relay_states = {}
        self.relay_states[2] = self.Off_LED_Feedback
        self.relay_states[3] = self.On_LED_Feedback
        self.relay_states[4] = self.Charge_LED_Feedback
        self.relay_states[5] = self.BMS_Wake_Feedback
        for relay_no in range(6, 10):
            self.relay_states[relay_no] = self.get_dbus_value(f"relay_{relay_no}")

    def update_qauttro_led_states(self):
        self.quattro_leds["inverter"] = self.get_dbus_value(f"quattro_inverter_led")
        self.quattro_leds["mains"] = self.get_dbus_value(f"quattro_mains_led")

    def update_bms_can_data(self):
        self.process_ccs_a_frame()


    def set_off_led(self):
        if self.Off_LED and self.Fault_Detected:
            r = self.set_relay(2, self._Toggle_State)
            return r
        else:
            return self.set_relay(2, self.Off_LED)

    def set_on_led(self):
        if self.On_LED and ((not self.Quattro_Alarms_Valid) or self.Fault_Pending or self.Fault_Detected) :
            r = self.set_relay(3, self._Toggle_State)
            return r
        else:
            return self.set_relay(3, self.On_LED)

    def set_charge_led(self):
        if self.Charge_LED and ((not self.Quattro_Alarms_Valid) or  self.Fault_Detected) :
            r = self.set_relay(4, self._Toggle_State)
            return r
        else:
            return self.set_relay(4, self.Charge_LED)

    def set_outputs(self):
        self._Toggle_State = not self._Toggle_State
        all_ok = True
        all_ok &= self.set_off_led()
        all_ok &= self.set_on_led()
        all_ok &= self.set_charge_led()

        all_ok &= self.set_relay(5, self.BMS_Wake)
        all_ok &= self.set_relay(6, self.DSE_Remote_Start)
        all_ok &= self.set_relay(7, not self.DSE_Panel_Lock_Mode_Request) # This is wired to the NC contact so the logic is reversed.
        all_ok &= self.set_relay(8, self.RCD_Reset_Switch)
        all_ok &= self.set_relay(9, self.Reverse_Power_Alarm)

        if all_ok:
            #print("All Relays Set OK")
            pass
        else:
            print("All Relays not Set OK")
            raise RuntimeError("Could not control Relays!!!")

    # def set_led_override(self, off_led, on_led, charge_led):
    #     self.set_relay(2, off_led)
    #     self.set_relay(3, on_led)
    #     self.set_relay(4, charge_led)

    def set_inverter_switch_mode(self):
        if self.Inverter_Switch_Mode_Target != self.Inverter_Switch_Mode:  # Only Update the switch mode when it changes.
            if (self.Battery_Contactors_Closed): # Only attempt to control the inverter if the 48V system has become live already
                if self.inverter_delay == 0:
                    if (time() - self._inverter_switch_mode_update_time) > 5:
                        self._inverter_switch_mode_update_time = time()
                        print(f"Updating switch mode from {self.Inverter_Switch_Mode} to {self.Inverter_Switch_Mode_Target}.", flush=True)
                        self.set_dbus_value("inverter_switch_mode", self.Inverter_Switch_Mode_Target)
                    else:
                        print("Not updating the switch mode until 5s have elapsed.", flush=True)
                else:
                    print(f"Waiting {self.inverter_delay}s before activating the inverter")
                    self.inverter_delay -= 1
                    self.inverter_delay = max(0, self.inverter_delay)

    def set_relay(self, relay_no, target_value):
        """
        Set the state of a relay output. Use the feedback signal for the relay state to avoid spamming the same relay
        command to the dbus repeatedly.
        When switching to the GX IO Extender module the dbus state can be used instead of a feedback measurement.
        This may not be necessary as the dbus code may already be checking for changes to values...
        """
        if isinstance(target_value, bool):
            target_value = int(target_value)
        self.relay_targets[relay_no] = target_value
        if target_value != self.relay_states.get(relay_no):
            print(f"Setting Relay {relay_no} to {target_value}", flush=True) # Flush the log so that we can see this line in case anything causes a 12v brownouut
            return self.set_dbus_value(f"relay_{relay_no}", target_value)
        else:
            return True


    def check_reverse_power(self):
        if self.Mode == "Off":
            self.Reverse_Power_Counter -= 1
            self.Reverse_Power_Counter = max(0, self.Reverse_Power_Counter)
        elif self.Reverse_Power_Detected:
            self.Reverse_Power_Counter += 1
            max(REVERSE_POWER_COUNTER_THRESHOLD, self.Reverse_Power_Counter)
        else:
            self.Reverse_Power_Counter -= 1
            self.Reverse_Power_Counter = max(0, self.Reverse_Power_Counter)

        if (self.Reverse_Power_Counter >= REVERSE_POWER_COUNTER_THRESHOLD):
            self.Reverse_Power_Alarm = True
        elif (self.Reverse_Power_Counter == 0):  # Only reset if it has counted back down to 0
            self.Reverse_Power_Alarm = False

    def check_ac_saftey_loop_alarm(self):
        if self.Quattro_Alarms_Valid and (self.Mode != "Off") and ((self.quattro_leds["mains"] == 3) and (self.quattro_leds["inverter"] == 2)):
            self.disco_led_counter += 1
        else:
            self.disco_led_counter = 0

        if self.disco_led_counter >= AC_SAFTEY_LOOP_COUNTER_THRESHOLD:
            print("The 'disco' lights are stuck on on the quattro, AC safety loop may have tripped (EStop, RCD etc.)")
            self.ac_safety_loop_shutdown = True

    def run(self):
        self.check_stored_state()
        self.can_monitor.start()
        self.snapshot_memory()

        counter = 0
        while True:
            print("\n**** Cycle Start ****\n")
            self.tick_time = time()
            self.check_and_create_connections()
            self.update_inputs()
            self.update_qauttro_led_states()
            self.update_mode()
            self.update_battery_soc()
            self.update_battery_limits()
            self.update_bms_can_data()
            if self.Mode == "On" or self.Mode == "ChargeOnly":
                self.update_ac_output_power()
            self.Check_Battery_Contactors_Closed()
            self.check_reverse_power()
            self.check_ac_saftey_loop_alarm()
            self.update_relay_states()
            self.set_outputs()
            self.update_inverter_switch_mode()
            self.set_inverter_switch_mode()

            if (self.Service_Restart_Requested):
                print("Service Restart Requested, Going Down in 5s!", flush=True)
                self.can_monitor.stop(timeout=5)
                self.store_state()
                sleep(5)
                exit()
            # print(f"{datetime.isoformat(datetime.now())} : {self}", flush=True))
            self.log_state()

            counter+=1
            if counter % 60 == 0:
                self.snapshot_memory()
            if counter % 30 == 0:
                self.store_state()

            sleep(max(0.0, TIMESTEP - (time() - self.tick_time)))

    def log_state(self):
        log = {"Inputs": self.input_values, "Prev Inputs": self.prev_input_values, "Relay Targets ": self.relay_targets, "Relay Feedback": self.relay_states, "Quattro LEDs": self.quattro_leds, "State": str(self)}

        log["CCS_A"] = self.print_ccs_a_frame()


        for log_type in log.keys():
            changed = log[log_type] != self._last_log.get(log_type)

            if changed:
                self.duplicate_log_counter[log_type] = 0
            else:
                self.duplicate_log_counter[log_type] = self.duplicate_log_counter.get(log_type, 0) + 1

            if changed or (self.duplicate_log_counter[log_type] % MIN_LOG_INTERVAL == 0):
                if isinstance(log[log_type], dict):
                    print(f"{log_type}: {pformat(log[log_type], width=200)}")
                else:
                    print(f"{log_type}: {log[log_type]}".expandtabs(4))
            else:
                print(f"{log_type}: No Change")

            self._last_log[log_type] = deepcopy(log[log_type])

        sys.stdout.flush()

    def snapshot_memory(self):
        if PROFILEMEMORY:
            self._current_snapshot = tracemalloc.take_snapshot()
            if self._initial_snapshot == None:
                self._initial_snapshot = self._current_snapshot
            top_stats = self._current_snapshot.compare_to(self._initial_snapshot, 'lineno')

            print("\n*************** Memory Snapshot Top 20 ***************\n")
            count = 0
            for stat in top_stats:
                if "tracemalloc.py" not in str(stat.traceback[0]):
                    count += 1
                    print(stat)
                if count >= 20:
                    break

            print("\n******************************************************\n")

    def __repr__(self):
        return ',\t'.join([
            f"Mode {self.Mode}",
            f"SOC {self.Battery_SOC}%",
            f"Lims {self.Battery_Charge_Limit}A/{self.Battery_Discharge_Limit}A",
            f"AC Out {self.AC_Output_Power}W",
            f"Inv Mode {self.Inverter_Switch_Mode_Target}/{self.Inverter_Switch_Mode}",
            f"Rev Pwr {self.Reverse_Power_Detected} - {self.Reverse_Power_Counter * TIMESTEP}s",
            f"AC Safety {self.ac_safety_loop_shutdown} - {self.disco_led_counter}/{AC_SAFTEY_LOOP_COUNTER_THRESHOLD}",
            # f"Off LED {self.Off_LED}",
            # f"On LED {self.On_LED}",
            # f"Charge LED {self.Charge_LED}",
            # f"BMS Wake {self.BMS_Wake}",
            # f"DSE Start {self.DSE_Remote_Start}",
            # f"DSE Mode {self.DSE_Mode_Request}",
            f"Inv Del {self.inverter_delay}s",
            f"Fault Det {self.Fault_Detected}",
            f"Fault Pen {self.Fault_Pending}",
            f"Off Cnt {self.Off_Button_Pressed_Counter}",
            f"Q Alarms Valid {self.Quattro_Alarms_Valid}",
            f"Q Alarms Valid {self.Quattro_Alarms_Valid}({self.Battery_Contactors_Closed_Time}/{INVERTER_ON_DELAY})",
        ]
        )

    def check_and_create_connections(self):
        for k, v in self.dbus_items_spec.items():
            if self.dbus_items.get(k) is None:
                try:
                    print(f"Creating DBUS Item - {v['service']} : {v['path']}")
                    self.dbus_items[k] = VeDbusItemImport(self.dbusConn, v['service'], v['path'])
                except Exception as e:
                    self.dbus_items[k] = None
                    print(f"Could not find DBUS Item - {v['service']} : {v['path']}")
                    print(e, flush=True)

    def system_uptime(self):
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])

    def store_state(self):
        state = {"Mode": self.Mode, "Time": time()}
        print("Storing State now ", flush=True)
        print(state)
        with open("state_dump.json", 'w') as f:
            json.dump(state, f)

    def check_stored_state(self):
        print("Checking stored state")
        if exists("state_dump.json"):
            with open("state_dump.json") as f:
                state = json.load(f)
                print("Stored state : ", flush=True)
                pprint(state)

            age = (time() - state.get("Time", 0))
            if age < 120:
                print(f"Found a stored state dump which is less than 120s old ({age}s)", flush=True)
                if self.system_uptime() > state.get("Time", 0):
                    print("System reboot detected more recently than stored state, ignoring stored state.", flush=True)
                else:
                    mode = state.get("Mode", "Err")
                    if mode not in ["Off", "On", "ChargeOnly"]:
                        print(f"Unknown Mode detected : {mode}", flush=True)
                    else:
                        print(f"Restoring Mode : {mode}", flush=True)
                        self.Mode = mode
        else:
            print("No state_dump.json file detected", flush=True)

    def process_ccs_a_frame(self):
        self.can_ccs_a_frame = self.can_monitor.get_latest(CCS_A_FRAME_ID)

        valid = True

        if self.can_ccs_a_frame is None:
            print("No CCS A frame received")
            valid = False
        elif not isinstance(self.can_ccs_a_frame.get("data"), bytes):
            print("Invalid payload data")
            valid = False
        elif len(self.can_ccs_a_frame["data"]) != 8:
            print("Invalid payload length")
            valid = False
        elif self.can_ccs_a_frame.get("age_ms") is None:
            print("Invalid CAN RX age")
            valid = False
        elif self.can_ccs_a_frame["age_ms"] >= CCS_A_FRAME_TIMEOUT:
            print("CCS A frame timed out")
            valid = False

        if valid:
            data = self.can_ccs_a_frame["data"]

            self.can_current = int.from_bytes(data[0:2], 'little', signed=True)
            self.can_fault_line_voltage = int.from_bytes(data[2:4], 'little')
            self.can_ignition_voltage = int.from_bytes(data[4:6], 'little')

            self.can_flags_BMainContactor = bool(data[6] & (1 << 6))
            self.can_flags_BPreChgOn = bool(data[6] & (1 << 5))
            self.can_flags_BFault = bool(data[6] & (1 << 4))
            self.can_flags_BDriveReq = bool(data[6] & (1 << 3))
            self.can_flags_BDIgnition = bool(data[6] & (1 << 2))
            self.can_flags_BBMSPower = bool(data[6] & (1 << 1))
            self.can_flags_BIgnition = bool(data[6] & (1 << 0))

        else:
            self.can_current = None
            self.can_fault_line_voltage = None
            self.can_ignition_voltage = None
            self.can_flags_BMainContactor = None
            self.can_flags_BPreChgOn = None
            self.can_flags_BFault = None
            self.can_flags_BDriveReq = None
            self.can_flags_BDIgnition = None
            self.can_flags_BBMSPower = None
            self.can_flags_BIgnition = None




    def print_ccs_a_frame(self):
        a_frame = self.can_ccs_a_frame
        if a_frame is not None:
            if type(a_frame.get("data")) != bytes:
                return "Invalid Payload data"
            if len(a_frame.get("data")) != 8:
                return "Invalid payload length"
            if a_frame.get("age_ms") is None:
                return "Invalid can rx age"

            payload = a_frame["data"]

            # Three 16-bit values
            current = int.from_bytes(payload[0:2], 'little', signed=True)
            fault_line = int.from_bytes(payload[2:4], 'little', signed=False)
            ignition = int.from_bytes(payload[4:6], 'little', signed=False)

            # Flag array
            flags = payload[6]

            # State enum
            state = payload[7]

            flag_bits = f"{flags:08b}".replace("", " ").strip()

            PackStatus = {0: "Off",
                          1: "Run",
                          2: "Charge",
                          3: "PreCharge",
                          4: "Shutdown",
                          5: "Init",
                          6: "eStop",
                          7: "Error"}

            update_input(self.dbusinput_bms_state, state)
            update_input(self.dbusinput_bms_flags, flags)
            update_input(self.dbusinput_bms_can_age, a_frame.get("age_ms"))

            return (
                f"Age={a_frame.get("age_ms"):5.1f}ms, "
                f"Current={current / 10:6.1f}A, "
                f"FaultLine={fault_line / 100:4.1f}V, "
                f"Ignition={ignition / 100:4.1f}V, "
                f"Flags=0x{flags:02X} ({flag_bits}), "
                f"State={state} - {PackStatus.get(state)}"
            )
        else:
            return "Not Received"




class CAN_Monitor:

    CAN_RAW = 1
    SOL_CAN_RAW = 101
    CAN_RAW_FILTER = 1

    CAN_SFF_MASK = 0x7FF
    CAN_EFF_FLAG = 0x80000000
    CAN_RTR_FLAG = 0x40000000

    IFF_UP = 0x1
    SIOCGIFFLAGS = 0x8913

    def __init__(self, interface, can_ids, retry_interval=2):

        self.interface = interface
        self.can_ids = list(can_ids)
        self.retry_interval = retry_interval

        self.latest = {}
        self.lock = threading.Lock()
        self.stop_event = threading.Event()

        self.sock = None
        self.thread = None

        interfaces = [name for _, name in socket.if_nameindex()]

        print(f"CAN Monitor : using {interface}")
        print("CAN Monitor : Starting")
        print(f"CAN Monitor : Available interfaces : {interfaces}")

    def _interface_is_up(self):

        check_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        try:
            result = fcntl.ioctl(
                check_sock.fileno(),
                self.SIOCGIFFLAGS,
                struct.pack("256s", self.interface.encode()[:15])
            )

            flags = struct.unpack("=H", result[16:18])[0]

            return bool(flags & self.IFF_UP)

        except OSError:
            return False

        finally:
            check_sock.close()

    def _print_interface_specs(self):

        try:
            result = subprocess.run(
                ["ip", "-details", "link", "show", "dev", self.interface],
                capture_output=True,
                text=True,
                timeout=2
            )

            if result.returncode == 0:
                print("CAN Monitor : Interface specifications:")
                print(result.stdout.rstrip())
            else:
                print(
                    f"WARNING: Unable to retrieve CAN specifications "
                    f"for {self.interface}: {result.stderr.strip()}"
                )

        except (OSError, subprocess.TimeoutExpired) as e:
            print(f"WARNING: Unable to retrieve CAN specifications: {e}")

    def _connect(self):

        if not self._interface_is_up():
            print(f"WARNING: CAN interface {self.interface} is not UP")
            return False

        self._print_interface_specs()

        sock = None

        try:
            sock = socket.socket(
                socket.AF_CAN,
                socket.SOCK_RAW,
                self.CAN_RAW
            )

            # Create one filter for each standard CAN data ID
            filters = b""

            for can_id in self.can_ids:
                filters += struct.pack(
                    "=II",
                    can_id,
                    self.CAN_SFF_MASK |
                    self.CAN_EFF_FLAG |
                    self.CAN_RTR_FLAG
                )

            sock.setsockopt(
                self.SOL_CAN_RAW,
                self.CAN_RAW_FILTER,
                filters
            )

            sock.bind((self.interface,))
            sock.settimeout(0.1)

            self.sock = sock

            print(f"CAN Monitor : Connected to {self.interface}")

            return True

        except OSError as e:

            if sock is not None:
                sock.close()

            print(
                f"WARNING: Unable to connect to CAN interface "
                f"{self.interface}: {e}"
            )

            return False

    def start(self):

        if self.thread is not None and self.thread.is_alive():
            return

        self.stop_event.clear()

        self.thread = threading.Thread(
            target=self._receive_loop,
            daemon=True
        )

        self.thread.start()

    def _receive_loop(self):

        while not self.stop_event.is_set():

            # Connect or reconnect if necessary
            if self.sock is None:

                if not self._connect():
                    self.stop_event.wait(self.retry_interval)
                    continue

            try:
                frame = self.sock.recv(16)

            except socket.timeout:
                continue

            except OSError as e:

                print(
                    f"WARNING: CAN connection lost on "
                    f"{self.interface}: {e}"
                )

                self.sock.close()
                self.sock = None

                continue

            can_id, length = struct.unpack("=IB", frame[:5])

            # Ignore extended and remote frames
            if can_id & (self.CAN_EFF_FLAG | self.CAN_RTR_FLAG):
                continue

            can_id &= self.CAN_SFF_MASK
            data = frame[8:8 + length]

            with self.lock:
                self.latest[can_id] = {
                    "data": data,
                    "timestamp": monotonic(),
                    "length": length
                }

        # Close socket when stopping
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    def get_latest(self, can_id):

        with self.lock:
            value = self.latest.get(can_id)

            if value is None:
                return None

            result = value.copy()

        result["age_ms"] = (
            monotonic() - result["timestamp"]
        ) * 1000

        return result

    def stop(self, timeout=1):

        print("Stopping CAN Monitor")

        self.stop_event.set()

        if self.thread is not None:
            print("Waiting for thread to stop")
            self.thread.join(timeout)

            if self.thread.is_alive():
                print("WARNING: CAN Monitor thread did not stop")
                return

        print("CAN Socket closed")


if __name__ == "__main__":
    if PROFILEMEMORY:
        tracemalloc.start()
    try:
        with open(join(dirname(__file__), "version")) as f_version:
            version = f_version.readline()
        print("\n\n****************************************\n")
        print(f"Running generator_control.py \t{version}", flush=True)
        print("\n****************************************\n\n")
        print("Waiting 5s for system to startup", flush=True)
        sleep(5)
        print("Running now!", flush=True)
        g = GeneratorController()
        print(g)
        g.run()  # global dbusObjects  #  # print(__file__ + " starting up")
    except Exception as e:
        print("Exception Raised", flush=True)
        print(e, flush=True)
        print("Restart Required, Going Down in 5s!", flush=True)
        g.store_state()
        sleep(5)
        raise
# # Have a mainloop, so we can send/receive asynchronous calls to and from dbus  # DBusGMainLoop(set_as_default=True)
