#!/usr/bin/env python3

import json
import os
import subprocess
import sys

_MODULE_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.abspath(os.path.join(_MODULE_DIR, "..", ".."))
_TELLO_SNIFFER = os.path.join(
    _MODULE_DIR, "video_intercept2026-2027", "tello_sniffer_psp.py"
)
_MODULE_INPUT = os.path.join(_PROJECT_ROOT, "data", "module_input_data.json")


def _selected_interface():
    try:
        with open(_MODULE_INPUT, "r", encoding="utf-8") as input_file:
            data = json.load(input_file)
        interface = data.get("options", {}).get("interface")
        return interface.strip() if interface else None
    except (OSError, json.JSONDecodeError):
        return None


if not os.path.isfile(_TELLO_SNIFFER):
    print("Error: Tello sniffer script not found:", _TELLO_SNIFFER)
    sys.exit(1)

env = os.environ.copy()
interface = _selected_interface()
if interface:
    env["INDRA_INTERFACE"] = interface

command = (
    [sys.executable, "-u", _TELLO_SNIFFER]
    if os.geteuid() == 0
    else ["sudo", sys.executable, "-u", _TELLO_SNIFFER]
)
print("Launching Tello passive video sniffer:", _TELLO_SNIFFER)
try:
    sys.exit(subprocess.call(command, cwd=os.path.dirname(_TELLO_SNIFFER), env=env))
except FileNotFoundError as error:
    print("Error: Unable to launch Tello sniffer:", error)
    sys.exit(1)