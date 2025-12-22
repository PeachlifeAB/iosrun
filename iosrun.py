#!/usr/bin/env python3

import argparse
import json
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import NoReturn

PROG = "iosrun"

# ANSI colors
C_RESET = "\033[0m"
C_DIM = "\033[2m"
C_RED = "\033[31m"
C_GREEN = "\033[32m"
C_YELLOW = "\033[33m"
C_CYAN = "\033[36m"


def eprint(*args: object) -> None:
    print(*args, file=sys.stderr)


def die(message: str, code: int = 1) -> NoReturn:
    eprint(f"{PROG}: {message}")
    raise SystemExit(code)


def require_cmd(cmd: str) -> None:
    if shutil.which(cmd) is None:
        die(f"required command not found: {cmd}", 127)


def format_cmd(cmd: object) -> str:
    if isinstance(cmd, (list, tuple)):
        return " ".join(shlex.quote(str(x)) for x in cmd)
    return str(cmd)


def run_checked(
    args: list[str], *, capture_stdout: bool = False
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        check=True,
        text=True,
        stdout=subprocess.PIPE if capture_stdout else None,
    )


class DeviceType(Enum):
    PHYSICAL = "physical"
    SIMULATOR = "simulator"


@dataclass(frozen=True)
class Device:
    udid: str
    name: str
    label: str
    device_type: DeviceType
    hostnames: list[str] | None = None  # Only used for physical devices


def ensure_devicectl_available() -> None:
    subprocess.run(
        ["xcrun", "devicectl", "--help"],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def devicectl_list_devices_json() -> dict:
    with tempfile.NamedTemporaryFile(
        prefix="iosrun-devices-", suffix=".json", delete=False
    ) as f:
        tmp_path = f.name

    try:
        subprocess.run(
            ["xcrun", "devicectl", "list", "devices", "-j", tmp_path],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )

        with open(tmp_path, "r", encoding="utf-8") as jf:
            return json.load(jf)
    finally:
        try:
            os.unlink(tmp_path)
        except FileNotFoundError:
            pass


def get_paired_devices() -> list[Device]:
    data = devicectl_list_devices_json()
    return extract_paired_devices(data)


def extract_paired_devices(data: dict) -> list[Device]:
    devices: list[Device] = []

    for d in data.get("result", {}).get("devices", []):
        pairing = d.get("connectionProperties", {}).get("pairingState")
        if pairing != "paired":
            continue

        udid = d.get("hardwareProperties", {}).get("udid")
        if not udid:
            continue

        name = d.get("deviceProperties", {}).get("name") or "(unnamed)"
        marketing = d.get("hardwareProperties", {}).get("marketingName") or ""
        product = d.get("hardwareProperties", {}).get("productType") or ""
        transport = d.get("connectionProperties", {}).get("transportType") or ""
        hostnames = d.get("connectionProperties", {}).get("potentialHostnames") or []

        label = name
        if marketing:
            label += f" ({marketing}"
            if product:
                label += f" {product}"
            label += ")"
        elif product:
            label += f" ({product})"

        if transport == "localNetwork":
            label += " [WiFi]"

        devices.append(
            Device(
                udid=udid,
                name=name,
                label=label,
                device_type=DeviceType.PHYSICAL,
                hostnames=hostnames,
            )
        )

    return devices


def simctl_list_devices_json() -> dict:
    cp = subprocess.run(
        ["xcrun", "simctl", "list", "devices", "available", "--json"],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    return json.loads(cp.stdout)


def get_available_simulators() -> list[Device]:
    data = simctl_list_devices_json()
    return extract_simulators(data)


def extract_simulators(data: dict) -> list[Device]:
    simulators: list[Device] = []

    for runtime_name, devices_list in data.get("devices", {}).items():
        for d in devices_list:
            if not d.get("isAvailable", False):
                continue

            udid = d.get("udid")
            if not udid:
                continue

            name = d.get("name") or "(unnamed)"
            state = d.get("state") or ""

            # Extract iOS version from runtime name (e.g., "com.apple.CoreSimulator.SimRuntime.iOS-26-2" -> "iOS 26.2")
            runtime_label = ""
            if "iOS" in runtime_name:
                parts = runtime_name.split(".")[-1]  # Get "iOS-26-2"
                parts = parts.replace("iOS-", "").replace("-", ".")  # Convert to "26.2"
                runtime_label = f"iOS {parts}"

            label = f"{name} ({runtime_label})"
            if state == "Booted":
                label += " [Booted]"
            label += " [Simulator]"

            simulators.append(
                Device(
                    udid=udid, name=name, label=label, device_type=DeviceType.SIMULATOR
                )
            )

    return simulators


def resolve_device(devices: list[Device], query: str) -> Device | None:
    for d in devices:
        if query == d.udid or query == d.name:
            return d
        # Only check hostnames for physical devices
        if (
            d.device_type == DeviceType.PHYSICAL
            and d.hostnames
            and (query in d.hostnames)
        ):
            return d
    return None


def prompt_select_device(devices: list[Device]) -> Device:
    if not devices:
        die("no devices or simulators available")

    if len(devices) == 1:
        return devices[0]

    if not sys.stdin.isatty():
        die(
            "multiple devices available; pass --device or --deviceId (stdin is not interactive)"
        )

    eprint("Select device:")
    for i, d in enumerate(devices, start=1):
        eprint(f"  {i}) {d.label}")

    while True:
        choice = input(f"Device [1-{len(devices)}]: ").strip()
        try:
            n = int(choice)
        except ValueError:
            eprint("Invalid selection")
            continue

        if 1 <= n <= len(devices):
            return devices[n - 1]

        eprint("Invalid selection")


def detect_project_or_workspace(cwd: Path) -> tuple[str, str]:
    """Pick the most likely Xcode container under cwd.

    Policy (smallest viable version):
    1) Find the minimum depth (closest-to-root) among BOTH *.xcworkspace and *.xcodeproj.
    2) At that same depth, prefer *.xcworkspace over *.xcodeproj.
    3) Avoid CocoaPods containers when possible.

    This allows running iosrun from a repo root (where the Xcode files may live in a
    subdirectory like `ios/` or `Acubiz/`).
    """

    def rel_depth(p: Path) -> int:
        return len(p.relative_to(cwd).parts)

    def is_pods_container(p: Path) -> bool:
        rel_lower = str(p.relative_to(cwd)).lower()
        return ("/pods/" in rel_lower) or p.name.lower().startswith("pods")

    workspaces = [
        p
        for p in cwd.rglob("*.xcworkspace")
        if not is_pods_container(p) and p.name != "project.xcworkspace"
    ]
    projects = [p for p in cwd.rglob("*.xcodeproj") if not is_pods_container(p)]

    if not workspaces and not projects:
        die("no .xcworkspace or .xcodeproj found under current directory")

    min_depth = min([rel_depth(p) for p in workspaces + projects])

    workspaces_at_depth = sorted(
        [p for p in workspaces if rel_depth(p) == min_depth],
        key=lambda p: str(p.relative_to(cwd)),
    )
    if workspaces_at_depth:
        ws = workspaces_at_depth[0]
        return ("-workspace", str(ws.resolve()))

    projects_at_depth = sorted(
        [p for p in projects if rel_depth(p) == min_depth],
        key=lambda p: (is_pods_container(p), str(p.relative_to(cwd))),
    )
    if projects_at_depth:
        prj = projects_at_depth[0]
        return ("-project", str(prj.resolve()))

    # Should be unreachable (min_depth computed from union), but keep explicit error.
    die("no .xcworkspace or .xcodeproj found under current directory")


def maybe_pod_install(project_dir: Path) -> None:
    if not (project_dir / "Podfile").exists():
        return

    if shutil.which("pod") is None:
        die("Podfile found but CocoaPods not installed (missing `pod`)", 127)

    eprint("==> CocoaPods (pod install)")
    subprocess.run(["pod", "install"], cwd=project_dir, check=True)


def xcodebuild_common_args(
    *,
    scheme: str,
    device: Device,
    derived_data_path: str | None,
    project_flag: str,
    project_value: str,
) -> list[str]:
    sdk = (
        "iphonesimulator" if device.device_type == DeviceType.SIMULATOR else "iphoneos"
    )

    args = [
        "xcodebuild",
        project_flag,
        project_value,
        "-scheme",
        scheme,
        "-sdk",
        sdk,
        "-destination",
        f"id={device.udid}",
        "-configuration",
        "Debug",
    ]

    # Only add provisioning updates for physical devices
    if device.device_type == DeviceType.PHYSICAL:
        args.append("-allowProvisioningUpdates")

    if derived_data_path:
        args += ["-derivedDataPath", derived_data_path]

    return args


def xcodebuild_list_schemes(*, project_flag: str, project_value: str) -> list[str]:
    cp = run_checked(
        ["xcodebuild", project_flag, project_value, "-list"],
        capture_stdout=True,
    )

    schemes: list[str] = []
    in_schemes_section = False

    for raw_line in cp.stdout.splitlines():
        line = raw_line.rstrip("\n")
        stripped = line.strip()

        if not in_schemes_section:
            if stripped == "Schemes:":
                in_schemes_section = True
            continue

        if not stripped:
            if schemes:
                break
            continue

        if raw_line.startswith((" ", "\t")):
            schemes.append(stripped)
            continue

        if schemes:
            break

    return schemes


def ensure_scheme_exists(*, scheme: str, project_flag: str, project_value: str) -> None:
    schemes = xcodebuild_list_schemes(
        project_flag=project_flag,
        project_value=project_value,
    )

    if scheme in schemes:
        return

    case_match = next((s for s in schemes if s.lower() == scheme.lower()), None)
    available = ", ".join(schemes) if schemes else "(none)"

    if case_match:
        die(
            f'scheme "{scheme}" not found. Did you mean "{case_match}"? '
            f"Available schemes: {available}"
        )

    die(f'scheme "{scheme}" not found. Available schemes: {available}')


def xcodebuild_build(*, raw: bool, quiet: bool, clean: bool, args: list[str]) -> None:
    use_xcbeautify = not raw and shutil.which("xcbeautify") is not None

    actions = ["clean", "build"] if clean else ["build"]

    if not use_xcbeautify:
        if not raw and shutil.which("xcbeautify") is None:
            eprint(f"{PROG}: xcbeautify not found; using raw xcodebuild output")

        # If no xcbeautify, pass the -quiet flag directly to xcodebuild
        build_args = args + (["-quiet"] if quiet else []) + actions
        subprocess.run(build_args, check=True)
        return

    # If xcbeautify is used, DO NOT pass -quiet to xcodebuild, as xcbeautify needs
    # the full raw text to format it correctly. Pass --quiet to xcbeautify instead.
    build_args = args + actions
    p1 = subprocess.Popen(
        build_args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    assert p1.stdout is not None

    xcbeautify_cmd = ["xcbeautify"]
    if quiet:
        xcbeautify_cmd.append("--quiet")

    p2 = subprocess.Popen(xcbeautify_cmd, stdin=p1.stdout, text=True)
    p1.stdout.close()

    rc1 = p1.wait()
    rc2 = p2.wait()

    if rc1 != 0:
        raise subprocess.CalledProcessError(rc1, build_args)
    if rc2 != 0:
        raise subprocess.CalledProcessError(rc2, xcbeautify_cmd)


def xcodebuild_app_path(*, args: list[str]) -> Path:
    cp = run_checked(args + ["-showBuildSettings"], capture_stdout=True)
    target_dir: str | None = None
    product_name: str | None = None

    for line in cp.stdout.splitlines():
        line = line.strip("\n")
        if line.strip().startswith("TARGET_BUILD_DIR") and "=" in line:
            target_dir = line.split("=", 1)[1].strip()
        elif line.strip().startswith("FULL_PRODUCT_NAME") and "=" in line:
            product_name = line.split("=", 1)[1].strip()

    if not target_dir or not product_name:
        die("failed to locate built .app via xcodebuild -showBuildSettings")

    p = Path(target_dir) / product_name
    if p.suffix != ".app" or not p.is_dir():
        die(f"expected a built .app bundle, got: {p}")

    return p


def read_bundle_id(app_path: Path) -> str:
    info_plist = app_path / "Info.plist"
    if not info_plist.exists():
        die(f"missing Info.plist at: {info_plist}")

    cp = subprocess.run(
        ["/usr/libexec/PlistBuddy", "-c", "Print :CFBundleIdentifier", str(info_plist)],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if cp.returncode != 0:
        die(f"failed to read bundle id from: {info_plist}")

    return cp.stdout.strip()


def devicectl_install(*, device_udid: str, app_path: Path) -> None:
    subprocess.run(
        [
            "xcrun",
            "devicectl",
            "device",
            "install",
            "app",
            "--device",
            device_udid,
            str(app_path),
        ],
        check=True,
    )


def devicectl_uninstall_app(*, device_udid: str, bundle_id: str) -> None:
    # devicectl exits non-zero if the app is not installed. Treat that case as non-fatal.
    cp = subprocess.run(
        [
            "xcrun",
            "devicectl",
            "device",
            "uninstall",
            "app",
            "--device",
            device_udid,
            bundle_id,
        ],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )

    if cp.returncode == 0:
        return

    out = (cp.stdout or "").lower()
    tolerated_substrings = [
        "not installed",
        "no such",
        "could not find",
        "couldn't find",
        "does not exist",
    ]
    if any(s in out for s in tolerated_substrings):
        return

    raise subprocess.CalledProcessError(cp.returncode, cp.args, output=cp.stdout)


# Regex for colorizing console output
RE_TIMESTAMP = re.compile(r"^(\d{2}:\d{2}:\d{2})\s+(.*)$")
RE_NSLOG = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d+)\s+(\S+\[\d+:\d+\])\s+(.*)$"
)
RE_ERROR = re.compile(r"(?i)(error|fail|exception|crash)", re.IGNORECASE)
RE_WARN = re.compile(r"(?i)(warn|warning)", re.IGNORECASE)


def colorize_line(line: str) -> str:
    # NSLog format: 2025-12-22 22:32:13.002 TestApp[4160:1347887] message
    m = RE_NSLOG.match(line)
    if m:
        ts, proc, msg = m.groups()
        if RE_ERROR.search(msg):
            return f"{C_DIM}{ts} {proc}{C_RESET} {C_RED}{msg}{C_RESET}"
        if RE_WARN.search(msg):
            return f"{C_DIM}{ts} {proc}{C_RESET} {C_YELLOW}{msg}{C_RESET}"
        return f"{C_DIM}{ts} {proc}{C_RESET} {msg}"

    # devicectl status: 22:32:10  Acquired tunnel connection...
    m = RE_TIMESTAMP.match(line)
    if m:
        ts, msg = m.groups()
        return f"{C_DIM}{ts}{C_RESET}  {C_CYAN}{msg}{C_RESET}"

    # Error/warning anywhere
    if RE_ERROR.search(line):
        return f"{C_RED}{line}{C_RESET}"
    if RE_WARN.search(line):
        return f"{C_YELLOW}{line}{C_RESET}"

    return line


def devicectl_launch_with_color(*, device_udid: str, bundle_id: str) -> NoReturn:
    import pty

    args = [
        "xcrun",
        "devicectl",
        "device",
        "process",
        "launch",
        "--device",
        device_udid,
        "--terminate-existing",
        "--console",
        bundle_id,
    ]

    buf = ""

    def read(fd: int) -> bytes:
        nonlocal buf

        try:
            data = os.read(fd, 1024)
        except OSError:
            data = b""

        if not data:
            if buf:
                out = colorize_line(buf).encode("utf-8", errors="replace")
                buf = ""
                return out
            return b""

        buf += data.decode("utf-8", errors="replace")
        out_parts: list[str] = []

        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            if line.endswith("\r"):
                line = line[:-1]
            out_parts.append(colorize_line(line) + "\n")

        return "".join(out_parts).encode("utf-8", errors="replace")

    rc = pty.spawn(args, read)
    raise SystemExit(rc)


def simctl_boot(*, device_udid: str) -> None:
    """Boot a simulator if it's not already booted."""
    # Check if already booted
    data = simctl_list_devices_json()
    already_booted = False
    for runtime_name, devices_list in data.get("devices", {}).items():
        for d in devices_list:
            if d.get("udid") == device_udid:
                if d.get("state") == "Booted":
                    already_booted = True
                break

    if not already_booted:
        # Boot the simulator
        subprocess.run(
            ["xcrun", "simctl", "boot", device_udid],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    open_simulator_app()


def open_simulator_app() -> None:
    candidates: list[Path] = []

    cp = subprocess.run(
        ["xcode-select", "-p"],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if cp.returncode == 0:
        developer_dir = cp.stdout.strip()
        if developer_dir:
            candidates.append(Path(developer_dir) / "Applications" / "Simulator.app")

    candidates.append(
        Path("/Applications/Xcode.app/Contents/Developer/Applications/Simulator.app")
    )

    tried: list[str] = []
    for app_path in candidates:
        if not app_path.is_dir():
            continue

        tried.append(str(app_path))
        launch_cp = subprocess.run(["open", str(app_path)], check=False)
        if launch_cp.returncode == 0:
            return

    tried.append("open -a Simulator")
    launch_cp = subprocess.run(["open", "-a", "Simulator"], check=False)
    if launch_cp.returncode == 0:
        return

    die(
        "failed to open Simulator app; tried "
        + ", ".join(tried)
        + ". Check `xcode-select -p` and ensure Simulator.app exists."
    )


def simctl_install(*, device_udid: str, app_path: Path) -> None:
    subprocess.run(
        ["xcrun", "simctl", "install", device_udid, str(app_path)],
        check=True,
    )


def simctl_uninstall_app(*, device_udid: str, bundle_id: str) -> None:
    # simctl exits non-zero if the app is not installed. Treat that case as non-fatal.
    cp = subprocess.run(
        ["xcrun", "simctl", "uninstall", device_udid, bundle_id],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )

    if cp.returncode == 0:
        return

    # Tolerate "not installed" errors
    out = (cp.stdout or "").lower()
    tolerated_substrings = [
        "not installed",
        "no such",
        "could not find",
        "couldn't find",
        "does not exist",
    ]
    if any(s in out for s in tolerated_substrings):
        return

    raise subprocess.CalledProcessError(cp.returncode, cp.args, output=cp.stdout)


def simctl_launch(
    *,
    device_udid: str,
    bundle_id: str,
    console: bool,
    console_kill_after_seconds: int | None,
) -> NoReturn:
    args = [
        "xcrun",
        "simctl",
        "launch",
        "--terminate-running-process",
    ]
    if console:
        args.append("--console-pty")
    args.extend([device_udid, bundle_id])

    if console_kill_after_seconds is not None:
        # Timer mode: stream output and terminate after the deadline
        cp = subprocess.Popen(
            args,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        assert cp.stdout is not None

        def terminate_with_escalation() -> None:
            cp.terminate()
            try:
                cp.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cp.kill()

        try:
            deadline = time.time() + console_kill_after_seconds
            stdout_fd = cp.stdout.fileno()

            while True:
                if time.time() >= deadline:
                    terminate_with_escalation()
                    raise SystemExit(0)

                if cp.poll() is not None:
                    for line in cp.stdout:
                        sys.stdout.write(line)
                        sys.stdout.flush()
                    rc = cp.wait()
                    raise SystemExit(rc)

                timeout = min(0.5, max(0.0, deadline - time.time()))
                ready, _, _ = select.select([stdout_fd], [], [], timeout)
                if not ready:
                    continue

                line = cp.stdout.readline()
                if line == "":
                    if cp.poll() is not None:
                        rc = cp.wait()
                        raise SystemExit(rc)
                    continue

                sys.stdout.write(line)
                sys.stdout.flush()
        except KeyboardInterrupt:
            terminate_with_escalation()
            raise
    else:
        # Normal mode: stream output until process exits (consistent with devicectl)
        cp = subprocess.Popen(
            args,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        assert cp.stdout is not None

        def terminate_with_escalation() -> None:
            cp.terminate()
            try:
                cp.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cp.kill()

        try:
            for line in cp.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()

            rc = cp.wait()
            raise SystemExit(rc)
        except KeyboardInterrupt:
            terminate_with_escalation()
            raise


def devicectl_launch(
    *,
    device_udid: str,
    bundle_id: str,
    console: bool,
    color: bool,
    console_kill_after_seconds: int | None,
) -> NoReturn:
    if console and color:
        if console_kill_after_seconds is not None:
            die("--console-kill-after-seconds is not supported with --color")

        devicectl_launch_with_color(device_udid=device_udid, bundle_id=bundle_id)

    args = [
        "xcrun",
        "devicectl",
        "device",
        "process",
        "launch",
        "--device",
        device_udid,
        "--terminate-existing",
    ]
    if console:
        args.append("--console")
    args.append(bundle_id)

    # Use a single execution model (subprocess) for all non-PTY launch modes.
    # This avoids having wildly different runtime behavior paths (exec vs parent/child).

    cp = subprocess.Popen(
        args,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    assert cp.stdout is not None

    def terminate_with_escalation() -> None:
        cp.terminate()
        try:
            cp.wait(timeout=5)
        except subprocess.TimeoutExpired:
            cp.kill()

    try:
        if console_kill_after_seconds is not None:
            deadline: float | None = None
            saw_any_output = False
            # Timer mode: stream output and terminate after the deadline.
            # The deadline starts 30s after the tunnel connection line appears.
            # Fallback behavior: if devicectl never prints the tunnel-connection line,
            # still enforce a deadline after the first output line.
            fallback_deadline = time.time() + 30 + console_kill_after_seconds

            for line in cp.stdout:
                saw_any_output = True
                sys.stdout.write(line)
                sys.stdout.flush()

                if deadline is None and "Acquired tunnel connection" in line:
                    deadline = time.time() + 30 + console_kill_after_seconds

                effective_deadline = deadline
                if effective_deadline is None and saw_any_output:
                    effective_deadline = fallback_deadline

                if effective_deadline is not None and time.time() >= effective_deadline:
                    terminate_with_escalation()
                    raise SystemExit(0)
        else:
            # Non-timer mode: forward output until process exits.
            for line in cp.stdout:
                sys.stdout.write(line)
                sys.stdout.flush()

        rc = cp.wait()
        raise SystemExit(rc)
    except KeyboardInterrupt:
        terminate_with_escalation()
        raise


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog=PROG,
        add_help=True,
        description="Build, install, and run iOS apps on physical devices using CoreDevice/devicectl.",
    )

    parser.add_argument("scheme", nargs="?", default=None, help="Xcode scheme")
    parser.add_argument(
        "derivedDataPath", nargs="?", default=None, help="Optional derivedDataPath"
    )
    parser.add_argument(
        "--source-code-parent-path",
        dest="source_code_parent_path",
        default=None,
        help="Change to this directory before detecting project/workspace",
    )

    parser.add_argument(
        "--list-devices",
        action="store_true",
        help="List paired devices and simulators and exit",
    )
    parser.add_argument(
        "--device", dest="device", default=None, help="Device/simulator name or UDID"
    )
    parser.add_argument(
        "--deviceId",
        dest="device_id",
        default=None,
        help="Device/simulator UDID (bypass device lookup)",
    )
    parser.add_argument(
        "--simulator",
        action="store_true",
        help="Only show/use simulators (ignore physical devices)",
    )
    parser.add_argument("--raw", action="store_true", help="Show raw xcodebuild output")
    parser.add_argument(
        "--no-console", action="store_true", help="Launch without console streaming"
    )
    parser.add_argument(
        "--install-only", action="store_true", help="Install only; do not launch"
    )
    parser.add_argument(
        "--clean-install",
        action="store_true",
        help="Clean compile and uninstall app from device before installing",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Show only warning and errors when building",
    )
    parser.add_argument("--color", action="store_true", help="Colorize console output")
    parser.add_argument(
        "--console-kill-after-seconds",
        type=int,
        default=None,
        help=(
            "If set, terminate the console streaming session after N seconds "
            "(timer starts 30s after tunnel connection; not supported with --color)"
        ),
    )

    args = parser.parse_args(argv)

    if (
        args.console_kill_after_seconds is not None
        and args.console_kill_after_seconds <= 0
    ):
        die("--console-kill-after-seconds must be > 0")

    # CD to source directory if specified
    if args.source_code_parent_path:
        source_path = Path(args.source_code_parent_path).expanduser().resolve()
        if not source_path.is_dir():
            die(f"--source-code-parent-path is not a directory: {source_path}")
        try:
            os.chdir(source_path)
        except OSError as e:
            die(f"Failed to chdir to {source_path}: {e}")

    require_cmd("xcrun")

    # Get devices and/or simulators based on --simulator flag
    devices: list[Device] = []
    if args.simulator:
        # Only get simulators
        devices = get_available_simulators()
    else:
        # Get both physical devices and simulators
        try:
            ensure_devicectl_available()
            devices.extend(get_paired_devices())
        except subprocess.CalledProcessError:
            # devicectl not available, skip physical devices
            pass
        devices.extend(get_available_simulators())

    if args.list_devices:
        for d in devices:
            print(f"{d.udid}\t{d.label}")
        return 0

    if not args.scheme:
        die("missing required argument: scheme")

    require_cmd("xcodebuild")

    if not Path("/usr/libexec/PlistBuddy").exists():
        die("/usr/libexec/PlistBuddy not found", 127)

    eprint("==> Selecting device")

    if args.device_id:
        device = resolve_device(devices, args.device_id)
        if not device:
            die(f"device not found: {args.device_id}")
    elif args.device:
        device = resolve_device(devices, args.device)
        if not device:
            die(f"device not found: {args.device}")
    else:
        device = prompt_select_device(devices)

    eprint(f"Device: {device.label}")

    cwd = Path.cwd()
    project_flag, project_value = detect_project_or_workspace(cwd)

    project_dir = Path(project_value).parent
    maybe_pod_install(project_dir)

    ensure_scheme_exists(
        scheme=args.scheme,
        project_flag=project_flag,
        project_value=project_value,
    )

    eprint("==> Building")

    xb_args = xcodebuild_common_args(
        scheme=args.scheme,
        device=device,
        derived_data_path=args.derivedDataPath,
        project_flag=project_flag,
        project_value=project_value,
    )

    xcodebuild_build(
        raw=args.raw, quiet=args.quiet, clean=args.clean_install, args=xb_args
    )

    app_path = xcodebuild_app_path(args=xb_args)
    bundle_id = read_bundle_id(app_path)

    eprint(f"App: {app_path}")
    eprint(f"Bundle ID: {bundle_id}")

    if device.device_type == DeviceType.SIMULATOR:
        # Simulator flow
        eprint("==> Booting simulator")
        simctl_boot(device_udid=device.udid)

        if args.clean_install:
            eprint("==> Cleaning (uninstall)")
            simctl_uninstall_app(device_udid=device.udid, bundle_id=bundle_id)

        eprint("==> Installing")
        simctl_install(device_udid=device.udid, app_path=app_path)

        if args.install_only:
            return 0

        eprint("==> Launching")
        if args.color:
            eprint(f"{PROG}: --color is not supported for simulators")
        simctl_launch(
            device_udid=device.udid,
            bundle_id=bundle_id,
            console=(not args.no_console),
            console_kill_after_seconds=args.console_kill_after_seconds,
        )
    else:
        # Physical device flow
        if args.clean_install:
            eprint("==> Cleaning (uninstall)")
            devicectl_uninstall_app(device_udid=device.udid, bundle_id=bundle_id)

        eprint("==> Installing")
        devicectl_install(device_udid=device.udid, app_path=app_path)

        if args.install_only:
            return 0

        eprint("==> Launching")
        devicectl_launch(
            device_udid=device.udid,
            bundle_id=bundle_id,
            console=(not args.no_console),
            color=args.color,
            console_kill_after_seconds=args.console_kill_after_seconds,
        )


def entrypoint(argv: list[str]) -> int:
    try:
        return main(argv)
    except subprocess.CalledProcessError as e:
        cmd = format_cmd(e.cmd)
        code = int(e.returncode) if e.returncode else 1
        eprint(f"{PROG}: command failed (exit {code}): {cmd}")
        return code if code > 0 else 1
    except KeyboardInterrupt:
        eprint(f"{PROG}: interrupted")
        return 130


if __name__ == "__main__":
    raise SystemExit(entrypoint(sys.argv[1:]))
