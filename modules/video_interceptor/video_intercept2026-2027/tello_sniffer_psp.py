#!/usr/bin/env python3
"""
DJI Tello EDU Passive Video Capture Script (Linux Monitor Mode)
Run with: sudo python3 tello_sniffer_psp.py
"""

import csv
import glob
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import threading

REQUIRED_TOOLS = ["airmon-ng", "airodump-ng", "iw", "ip", "tshark", "ffmpeg"]
SCAN_PREFIX = "/tmp/tello_scan"
ARTIFACT_DIR = "/tmp/tello_capture"
os.makedirs(ARTIFACT_DIR, mode=0o777, exist_ok=True)
OUTPUT_PCAP = os.path.join(ARTIFACT_DIR, "tello_stream.pcapng")
RAW_H264 = os.path.join(ARTIFACT_DIR, "raw_stream.h264")
OUTPUT_MP4 = os.path.join(ARTIFACT_DIR, "drone_flight_output.mp4")
LIVE_FRAME = os.path.join(ARTIFACT_DIR, "live_frame.jpg")
STATUS_FILE = os.path.join(ARTIFACT_DIR, "status.txt")
TELLO_IP = "192.168.10.1"
TELLO_COMMAND_PORT = 8889
VIDEO_PORT = 11111
# tshark field holding the undissected UDP payload. If you get no payloads,
# try "udp.payload" (newer tshark versions).
TSHARK_PAYLOAD_FIELDS = ("udp.payload", "data")


def run(cmd, check=False):
    """Run a command silently (equivalent of `cmd > /dev/null 2>&1`)."""
    return subprocess.run(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=check
    )


def die(msg, code=1):
    print(msg)
    sys.exit(code)


def check_environment():
    if os.geteuid() != 0:
        die("[-] Please run this script with sudo.")

    for tool in REQUIRED_TOOLS:
        if shutil.which(tool) is None:
            die(
                f"[-] Error: Required tool '{tool}' is not installed.\n"
                "    Please install aircrack-ng, wireshark (tshark) and ffmpeg."
            )


def detect_interface():
    """Find a wireless interface (preferring the interface selected by INDRA)."""
    selected = os.environ.get("INDRA_INTERFACE", "").strip()
    if selected:
        for name in sorted(os.listdir("/sys/class/net")):
            if name == selected:
                return name
        die(f"[-] Selected interface '{selected}' was not found.")

    for name in sorted(os.listdir("/sys/class/net")):
        if os.path.isdir(f"/sys/class/net/{name}/wireless"):
            return name

    die("[-] No wireless interface found. Select an interface in INDRA.")


def enable_monitor_mode(iface):
    print("[+] Disabling conflicting network managers...")
    run(["airmon-ng", "check", "kill"])
    time.sleep(1)

    print(f"[+] Putting {iface} into Monitor Mode...")
    run(["ip", "link", "set", iface, "down"])
    run(["iw", iface, "set", "monitor", "control"])
    run(["ip", "link", "set", iface, "up"])


def is_monitor(iface):
    out = subprocess.run(
        ["iw", "dev", iface, "info"], capture_output=True, text=True
    ).stdout
    return "type monitor" in out


def restore_managed_mode(iface):
    print(f"\n[+] Restoring managed mode on {iface}...")
    run(["ip", "link", "set", iface, "down"])
    run(["iw", iface, "set", "type", "managed"])
    run(["ip", "link", "set", iface, "up"])
    run(["systemctl", "restart", "NetworkManager"])


def scan_for_tello(iface, seconds=10):
    print(f"[+] Scanning for DJI Tello EDU drones... Please wait {seconds} seconds.")
    print("[*] Ensure your drone is turned ON.")

    # Remove stale scan files so we never read an old one
    for old in glob.glob(f"{SCAN_PREFIX}*.csv"):
        os.remove(old)

    proc = subprocess.Popen(
        ["airodump-ng", "--output-format", "csv", "-w", SCAN_PREFIX, iface],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(seconds)
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()

    scan_files = glob.glob(f"{SCAN_PREFIX}*.csv")
    if not scan_files:
        die("[-] Scan failed or no networks detected.")
    scan_file = max(scan_files, key=os.path.getmtime)

    # airodump CSV: AP section first, blank line, then the Station section.
    # AP columns: 0=BSSID, 3=channel, 13=ESSID
    with open(scan_file, newline="", errors="replace") as f:
        for row in csv.reader(f, skipinitialspace=True):
            if not row:
                continue
            if row[0].startswith("Station MAC"):
                break  # reached the client section
            if len(row) < 14:
                continue
            essid = row[13].strip()
            if essid.upper().startswith(("TELLO-", "RMTT-")):
                return {
                    "bssid": row[0].strip(),
                    "channel": int(row[3].strip()),
                    "essid": essid,
                }
    return None


def extract_live_payload():
    """Extract UDP 11111 payloads into a raw H264 file and generate a preview frame."""
    if not os.path.isfile(OUTPUT_PCAP) or os.path.getsize(OUTPUT_PCAP) < 24:
        return

    lines = None
    for field in TSHARK_PAYLOAD_FIELDS:
        result = subprocess.run(
            [
                "tshark", "-r", OUTPUT_PCAP,
                "-Y", f"udp.port == {VIDEO_PORT}",
                "-T", "fields", "-e", field,
            ],
            capture_output=True,
            text=True,
        )
        candidate = [ln for ln in result.stdout.splitlines() if ln.strip()]
        if candidate:
            lines = candidate
            break

    if not lines:
        return

    buffer = bytearray()
    for line in lines:
        try:
            raw = bytes.fromhex(line.strip().replace(":", ""))
        except ValueError:
            continue
        if len(raw) > 2:
            buffer.extend(raw[2:])

    if not buffer:
        return

    with open(RAW_H264, "wb") as raw_file:
        raw_file.write(buffer)

    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", RAW_H264,
         "-frames:v", "1", "-q:v", "3", LIVE_FRAME],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=8,
    )


def live_extractor(stop_event):
    while not stop_event.is_set():
        try:
            extract_live_payload()
        except Exception as error:
            print(f"[-] Live extraction warning: {error}")
        stop_event.wait(2)


TARGET_BSSID = None


def record_pcap(iface, bssid=None):
    global TARGET_BSSID
    TARGET_BSSID = bssid

    os.makedirs(ARTIFACT_DIR, mode=0o777, exist_ok=True)
    os.chmod(ARTIFACT_DIR, 0o777)
    for artifact in (OUTPUT_PCAP, RAW_H264, OUTPUT_MP4, LIVE_FRAME, STATUS_FILE):
        if os.path.isfile(artifact):
            os.remove(artifact)

    print(f"[+] Recording all monitor traffic to {OUTPUT_PCAP}...")
    print(f"[*] UDP video packets use port {VIDEO_PORT}; post-processing will filter them.")
    print("[*] Capture will stop automatically after 60 seconds.")

    stop_event = threading.Event()
    extractor = threading.Thread(target=live_extractor, args=(stop_event,), daemon=True)
    extractor.start()

    tshark = subprocess.Popen(
        ["tshark", "-i", iface, "-w", OUTPUT_PCAP, "-q"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    set_status("Capturing live Tello stream")

    capture_error = ""
    start_time = time.monotonic()
    capture_seconds = 60
    try:
        while tshark.poll() is None:
            elapsed = time.monotonic() - start_time
            remaining = max(0, int(capture_seconds - elapsed))
            set_status(f"Capturing Tello stream — {remaining}s")
            if elapsed >= capture_seconds:
                break
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass

    if tshark.poll() is None:
        tshark.send_signal(signal.SIGINT)
    try:
        tshark.wait(timeout=10)
    except subprocess.TimeoutExpired:
        tshark.kill()

    send_tello_command("streamoff")
    set_status("Capture complete — processing video")

    stop_event.set()
    extractor.join(timeout=3)

    _, capture_error = tshark.communicate(timeout=2)
    if tshark.returncode not in (0, None) and capture_error:
        print(f"[-] tshark capture error: {capture_error.strip()}")

    if not os.path.isfile(OUTPUT_PCAP) or os.path.getsize(OUTPUT_PCAP) < 24:
        die("[-] Capture file is empty. Verify monitor mode and that the Tello stream is started.")

    packet_count = subprocess.run(
        ["tshark", "-r", OUTPUT_PCAP, "-Y", f"udp.port == {VIDEO_PORT}", "-T", "fields", "-e", "frame.number"],
        capture_output=True,
        text=True,
    ).stdout
    udp_count = len([line for line in packet_count.splitlines() if line.strip()])
    print(f"[+] Captured {udp_count} UDP port {VIDEO_PORT} video packets.")
    set_status(f"Captured {udp_count} Tello video packets")

    if udp_count == 0:
        print("[-] No Tello video packets were found. Keep the Tello app/stream active and verify Channel/BSSID.")
        set_status("No UDP port 11111 packets captured")


def extract_h264():
    print("\n[+] Processing PCAP to extract raw H.264 video bytes...")
    print(f"[*] Carving UDP payloads from port {VIDEO_PORT}...")

    lines = None
    for field in TSHARK_PAYLOAD_FIELDS:
        result = subprocess.run(
            [
                "tshark", "-r", OUTPUT_PCAP,
                "-Y", f"udp.port == {VIDEO_PORT}",
                "-T", "fields", "-e", field,
            ],
            capture_output=True,
            text=True,
        )
        candidate = [ln for ln in result.stdout.splitlines() if ln.strip()]
        if candidate:
            lines = candidate
            break

    if not lines:
        die(f"[-] No UDP payloads found on port {VIDEO_PORT}.")

    print(f"[+] Parsing {len(lines)} UDP payloads...")

    buffer = bytearray()
    packet_count = 0
    for line in lines:
        hexdata = line.strip().replace(":", "")
        try:
            raw = bytes.fromhex(hexdata)
        except ValueError:
            continue

        # Tello video payload: 2-byte header (seq + subseq), then H.264 data.
        if len(raw) <= 2:
            continue

        buffer.extend(raw[2:])
        packet_count += 1

    with open(RAW_H264, "wb") as out:
        out.write(buffer)

    print(f"[+] Stripped 2-byte headers from {packet_count} packets.")
    print(f"[+] Wrote {len(buffer)} bytes to {RAW_H264}")

    if not buffer:
        print("[-] No video data assembled. Ensure capture started before 'streamon'.")
        die("[-] Failed to assemble H.264 data.")


def remux_to_mp4():
    print("[+] Remuxing to MP4 container using FFmpeg...")
    # Raw H.264 has no timestamps, so specify the ~30 fps input rate.
    result = subprocess.run(
        ["ffmpeg", "-y", "-framerate", "30", "-i", RAW_H264, "-c:v", "copy", OUTPUT_MP4],
        capture_output=True,
        text=True,
    )
    print("\n".join(result.stderr.strip().splitlines()[-3:]))  # like `| tail -3`

    if os.path.isfile(OUTPUT_MP4) and os.path.getsize(OUTPUT_MP4) > 0:
        print("\n[======== SUCCESS ========]")
        print(f"[+] Final video saved as: {OUTPUT_MP4}")
        set_status("MP4 video processing complete")
    else:
        print(f"[-] FFmpeg remuxing failed. You can inspect '{RAW_H264}' directly.")


def set_status(message):
    try:
        with open(STATUS_FILE, "w", encoding="utf-8") as status:
            status.write(message)
    except OSError:
        pass


def send_tello_command(command):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(1)
    try:
        sock.sendto(command.encode("ascii"), (TELLO_IP, TELLO_COMMAND_PORT))
    finally:
        sock.close()


def main():
    check_environment()

    iface = detect_interface()
    print(f"[+] Using wireless interface: {iface}")

    monitor_enabled = False
    try:
        enable_monitor_mode(iface)
        monitor_enabled = True  # set before the check so cleanup still restores

        if not is_monitor(iface):
            die(f"[-] Failed to set {iface} to Monitor Mode.")
        print("[+] Monitor Mode successfully enabled.")

        tello = scan_for_tello(iface)
        if tello is None:
            die("[-] No DJI Tello drone found in the airspace.")

        print("[+] Found Tello Drone!")
        print(f"    - SSID:    {tello['essid']}")
        print(f"    - BSSID:   {tello['bssid']}")
        print(f"    - Channel: {tello['channel']}")

        print(f"[+] Locking interface {iface} onto Channel {tello['channel']}...")
        run(["iw", "dev", iface, "set", "channel", str(tello["channel"])])

        print("[+] Restoring managed mode to start the Tello video stream...")
        restore_managed_mode(iface)
        time.sleep(3)
        send_tello_command("command")
        time.sleep(0.5)
        send_tello_command("streamon")
        time.sleep(2)

        print("[+] Re-enabling monitor mode for packet capture...")
        enable_monitor_mode(iface)
        if not is_monitor(iface):
            die("[-] Failed to restore monitor mode before capture.")
        run(["iw", "dev", iface, "set", "channel", str(tello["channel"])])

        print()
        print("[+] Starting automatic capture and requesting Tello video stream...")
        set_status("Starting Tello capture")
        record_pcap(iface, tello["bssid"])
        extract_h264()
        remux_to_mp4()

    finally:
        # Equivalent of `trap cleanup EXIT`
        if monitor_enabled:
            restore_managed_mode(iface)


if __name__ == "__main__":
    main()
