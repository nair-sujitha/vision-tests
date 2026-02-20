import os
import shutil
import subprocess
import json


def check_system_health(caps_path):
    print("🔍 Starting Pre-Flight Health Check...")
    errors = []

    # 1. Check Environment Variables
    # Note: We check os.environ directly because we'll copy it later
    if not os.environ.get("ANDROID_HOME"):
        errors.append("❌ ANDROID_HOME is not set. AI won't be able to find ADB.")

    # 2. Check if npx/node is installed
    if not shutil.which("npx"):
        errors.append("❌ 'npx' not found. Please install Node.js.")

    # 3. Check Capabilities File
    if not os.path.exists(caps_path):
        errors.append(f"❌ capabilities.json not found at: {caps_path}")
    else:
        try:
            with open(caps_path, 'r') as f:
                json.load(f)
            print("✅ capabilities.json is valid JSON.")
        except json.JSONDecodeError:
            errors.append("❌ capabilities.json is not valid JSON.")

    # 4. Check if Appium Server is actually running
    try:
        # Tries to connect to the default Appium port
        import socket
        with socket.create_connection(("127.0.0.1", 4723), timeout=2):
            print("✅ Appium Server detected on port 4723.")
    except OSError:
        errors.append("❌ Appium Server not detected. Did you run 'appium' in a terminal?")

    # 5. Check if Emulator is online
    try:
        adb_check = subprocess.run(["adb", "devices"], capture_output=True, text=True)
        if "emulator" not in adb_check.stdout and "device" not in adb_check.stdout.split('\n')[1]:
            errors.append("❌ No Android device/emulator detected via 'adb devices'.")
        else:
            print("✅ Android device/emulator is online.")
    except FileNotFoundError:
        errors.append("❌ 'adb' command failed. Check your ANDROID_HOME/platform-tools path.")

    if errors:
        print("\n" + "!" * 30)
        for err in errors: print(err)
        print("!" * 30 + "\n")
        return False

    print("🚀 All systems go! Launching AI Agent...\n")
    return True