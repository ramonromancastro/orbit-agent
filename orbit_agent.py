#!/usr/bin/env python3
"""
Orbit Enterprise Linux Agent (One-Shot Execution)
Orchestration agent for Linux fleet patch management.
Requires Python 3.6 or newer. Uses only the standard library.
"""

import sys

MIN_PYTHON = (3, 6)
if sys.version_info < MIN_PYTHON:
    sys.exit("Orbit Agent requires Python 3.6 or newer")

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

# --- AGENT VERSION ---
VERSION_FILE = Path(__file__).resolve().parent / "VERSION"
APP_VERSION = VERSION_FILE.read_text().strip() if VERSION_FILE.exists() else "1.0.0"

# --- PATH CONFIGURATION ---
VAR_DIR = Path("/var/lib/orbit-agent")
UUID_FILE = VAR_DIR / "node_uuid"
STATE_FILE = VAR_DIR / "state.json"
JOURNAL_FILE = VAR_DIR / "task_journal.json"
UPDATE_BLOCK_FILE = VAR_DIR / "update_block.json"
UPDATE_LOG_FILE = VAR_DIR / "update_output.log"

# --- TIMEOUT CONFIGURATION ---
# Each timeout can be overridden with its CLI option or service environment variable.
# Precedence is CLI > environment > these defaults.
TIMEOUT_SETTINGS: Dict[str, Tuple[str, str, float]] = {
    "http_request": ("--http-timeout", "ORBIT_HTTP_TIMEOUT", 20),
    "ip_probe": ("--ip-probe-timeout", "ORBIT_IP_PROBE_TIMEOUT", 2),
    "package_scan": ("--package-scan-timeout", "ORBIT_PACKAGE_SCAN_TIMEOUT", 120),
    "reboot_check": ("--reboot-check-timeout", "ORBIT_REBOOT_CHECK_TIMEOUT", 15),
    "reboot_command": ("--reboot-command-timeout", "ORBIT_REBOOT_COMMAND_TIMEOUT", 10),
    "package_update": ("--package-update-timeout", "ORBIT_PACKAGE_UPDATE_TIMEOUT", 900),
    "update_poll": ("--update-poll-interval", "ORBIT_UPDATE_POLL_INTERVAL", 30),
    "update_alert": ("--update-alert-after", "ORBIT_UPDATE_ALERT_AFTER", 3600),
}


def positive_timeout(value: str) -> float:
    """Parse a positive, finite timeout expressed in seconds."""
    try:
        timeout = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("timeout must be a positive number of seconds")
    if not math.isfinite(timeout) or timeout <= 0:
        raise argparse.ArgumentTypeError("timeout must be a positive number of seconds")
    return timeout


# --- CLI ARGUMENT PARSING ---
def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Orbit Enterprise Linux Agent")
    parser.add_argument("-u", "--url", help="Orbit Server URL (e.g., https://10.0.0.5:8080)")
    parser.add_argument("-t", "--token", help="API Authentication Token")
    parser.add_argument("-c", "--ssl-cert", help="Path to custom SSL public certificate (.crt)")
    parser.add_argument("-k", "--insecure", action="store_true", help="Ignore SSL certificate validation errors")
    parser.add_argument("--tags", help="Comma-separated group tags")
    for name, (option, env_name, default) in TIMEOUT_SETTINGS.items():
        parser.add_argument(
            option,
            dest=name,
            type=positive_timeout,
            metavar="SECONDS",
            help=f"Seconds (environment: {env_name}; default: {default:g})",
        )
    return parser.parse_args(None if __name__ == "__main__" else [])


args = parse_arguments()


def resolve_timeouts(parsed_args: argparse.Namespace) -> Dict[str, float]:
    """Resolve each timeout using CLI, environment, then its built-in default."""
    timeouts: Dict[str, float] = {}
    for name, (_, env_name, default) in TIMEOUT_SETTINGS.items():
        cli_value = getattr(parsed_args, name)
        env_value = os.getenv(env_name)
        if cli_value is not None:
            timeouts[name] = cli_value
        elif env_value:
            try:
                timeouts[name] = positive_timeout(env_value)
            except argparse.ArgumentTypeError:
                print(
                    f"[WARN] Invalid {env_name}={env_value!r}; using default {default:g} seconds.",
                    file=sys.stderr,
                )
                timeouts[name] = default
        else:
            timeouts[name] = default
    return timeouts


TIMEOUTS: Dict[str, float] = resolve_timeouts(args)

# --- ENVIRONMENT CONFIGURATION (Precedence: CLI > ENV > Default) ---
ORBIT_SERVER_URL: str = (args.url or os.getenv("ORBIT_SERVER_URL", "http://127.0.0.1:8000")).rstrip("/")
API_TOKEN: str = args.token or os.getenv("ORBIT_API_TOKEN", "")
SSL_CERT_PATH: str = args.ssl_cert or os.getenv("ORBIT_SSL_CERT", "")
IGNORE_SSL_ERRORS: bool = args.insecure or (os.getenv("ORBIT_IGNORE_SSL_ERRORS", "false").lower() in ("true", "1", "yes"))
RAW_TAGS: str = args.tags or os.getenv("ORBIT_TAGS", "")
NODE_TAGS: List[str] = [t.strip() for t in RAW_TAGS.split(",") if t.strip()]


# --- SECURE FILE HELPERS ---
def secure_write_text(filepath: Path, content: str) -> None:
    """Escribe un archivo de texto garantizando permisos 0600."""
    filepath.write_text(content, encoding="utf-8")
    try:
        os.chmod(filepath, 0o600)
    except OSError:
        pass


# --- STATE PERSISTENCE ---
def get_last_state() -> Dict[str, str]:
    """Retrieves the execution state of the last task from previous runs."""
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"status": "none", "message": ""}


def save_last_state(status: str, message: str) -> None:
    """Saves the result of the current task for the next status report."""
    try:
        VAR_DIR.mkdir(parents=True, exist_ok=True)
        secure_write_text(STATE_FILE, json.dumps({"status": status, "message": message}))
    except Exception as e:
        print(f"[WARN] Failed to save local state: {e}", file=sys.stderr)


# --- DETERMINISTIC NODE IDENTIFICATION ---
def get_or_create_uuid() -> str:
    """Generates an immutable, persistent UUID based on hardware machine-id (FIPS-safe)."""
    VAR_DIR.mkdir(parents=True, exist_ok=True)

    for mid_file in [Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id")]:
        if mid_file.exists():
            try:
                mid = mid_file.read_text(encoding="utf-8").strip()
                if mid:
                    # Uso de SHA-256 (compatible FIPS) tomando los primeros 16 bytes (32 hex)
                    sha_digest = hashlib.sha256(mid.encode("utf-8")).hexdigest()[:32]
                    return str(uuid.UUID(sha_digest))
            except Exception:
                pass

    if UUID_FILE.exists():
        try:
            content = UUID_FILE.read_text(encoding="utf-8").strip()
            if content:
                return content
        except Exception:
            pass

    new_uuid = str(uuid.uuid4())
    try:
        secure_write_text(UUID_FILE, new_uuid)
    except Exception as e:
        print(f"[WARN] Failed to persist node_uuid: {e}", file=sys.stderr)

    return new_uuid


NODE_UUID: str = ""


# --- ROBUST HTTP/HTTPS COMMUNICATION ---
def get_ssl_context() -> Optional[ssl.SSLContext]:
    if not ORBIT_SERVER_URL.startswith("https"):
        return None

    if SSL_CERT_PATH and os.path.exists(SSL_CERT_PATH):
        return ssl.create_default_context(cafile=SSL_CERT_PATH)
    elif IGNORE_SSL_ERRORS:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    return ssl.create_default_context()


def api_request(endpoint: str, method: str = "GET", payload: Optional[Dict[str, Any]] = None) -> Optional[Any]:
    url = f"{ORBIT_SERVER_URL}{endpoint}"
    headers = {
        "Authorization": f"Bearer {API_TOKEN}",
        "Content-Type": "application/json",
        "User-Agent": f"Orbit-Agent/{APP_VERSION} ({NODE_UUID})"
    }

    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)

    try:
        ctx = get_ssl_context()
        urlopen_kwargs = {"context": ctx} if ctx else {}
        with urllib.request.urlopen(req, timeout=TIMEOUTS["http_request"], **urlopen_kwargs) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        print(f"[ERROR] HTTP {e.code} on {endpoint}: {e.reason}", file=sys.stderr)
    except Exception as e:
        print(f"[ERROR] Connection failure on {endpoint}: {e}", file=sys.stderr)
    return None


# --- SYSTEM TELEMETRY ---
def get_ip_address() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(TIMEOUTS["ip_probe"])
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"


def get_true_hostname() -> str:
    host_file = Path("/etc/hostname")
    if host_file.exists():
        try:
            name = host_file.read_text(encoding="utf-8").strip()
            if name:
                return name
        except Exception:
            pass
    return socket.gethostname()


def get_os_info() -> str:
    os_release = Path("/etc/os-release")
    if os_release.exists():
        try:
            for line in os_release.read_text(encoding="utf-8").splitlines():
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
        except Exception:
            pass
    return "Unknown Linux"


def get_uptime() -> float:
    proc_uptime = Path("/proc/uptime")
    if proc_uptime.exists():
        try:
            return float(proc_uptime.read_text(encoding="utf-8").split()[0])
        except Exception:
            pass
    return 0.0


def get_ram_mb() -> int:
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        try:
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemTotal:"):
                    return int(int(line.split()[1]) / 1024)
        except Exception:
            pass
    return 0


# --- ENVIRONMENT HELPER ---
def get_clean_env() -> Dict[str, str]:
    """Garantiza salidas en inglés estándar y neutraliza traducciones locales."""
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    env["LANGUAGE"] = "en_US:en"
    env["DEBIAN_FRONTEND"] = "noninteractive"
    return env


def normalize_security_level(raw_level: str) -> str:
    lvl = raw_level.lower().split('/')[0].strip()
    if any(k in lvl for k in ["crit"]):
        return "CRITICAL"
    if any(k in lvl for k in ["import"]):
        return "IMPORTANT"
    if any(k in lvl for k in ["mod"]):
        return "MODERATE"
    if any(k in lvl for k in ["low"]):
        return "LOW"
    return "NONE"


# --- PACKAGE AND UPDATE SCANNING ---
def _extract_rpm_name_from_nevra(nevra_str: str) -> str:
    no_arch = nevra_str.rsplit('.', 1)[0] if '.' in nevra_str else nevra_str
    parts = no_arch.rsplit('-', 2)
    if len(parts) == 3:
        return parts[0]
    return no_arch


def _check_updates_rhel(pkg_mgr: str) -> List[Dict[str, Any]]:
    updates: List[Dict[str, Any]] = []
    sec_map: Dict[str, str] = {}
    clean_env = get_clean_env()
    SEV_WEIGHT = {"NONE": 0, "LOW": 1, "MODERATE": 2, "IMPORTANT": 3, "CRITICAL": 4}

    try:
        sec_res = subprocess.run(
            ["sudo", "-n", pkg_mgr, "updateinfo", "list", "--security", "-q"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            env=clean_env,
            timeout=TIMEOUTS["package_scan"]
        )
        if sec_res.returncode in (0, 100):
            for line in sec_res.stdout.splitlines():
                parts = line.strip().split()
                if len(parts) >= 3:
                    raw_level = parts[1]
                    raw_pkg = parts[-1]
                    pkg_name = _extract_rpm_name_from_nevra(raw_pkg)
                    if pkg_name:
                        level = normalize_security_level(raw_level)
                        current_level = sec_map.get(pkg_name, "NONE")
                        if SEV_WEIGHT.get(level, 0) > SEV_WEIGHT.get(current_level, 0):
                            sec_map[pkg_name] = level
    except subprocess.TimeoutExpired:
        print(f"[WARN] Timeout fetching security updateinfo from {pkg_mgr}", file=sys.stderr)

    try:
        gen_res = subprocess.run(
            ["sudo", "-n", pkg_mgr, "check-update", "-q"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            env=clean_env,
            timeout=TIMEOUTS["package_scan"]
        )
        if gen_res.returncode in (0, 100):
            for raw_line in gen_res.stdout.splitlines():
                if raw_line.startswith((" ", "\t")):
                    continue
                line = raw_line.strip()
                if not line or any(term in line.lower() for term in ["obsoleting"]):
                    continue

                parts = line.split()
                if len(parts) >= 3 and "." in parts[0]:
                    full_name, pkg_ver_rel = parts[0], parts[1]
                    name_only, arch = full_name.rsplit(".", 1)

                    if len(arch) > 10 or "/" in arch:
                        continue

                    version, release = (pkg_ver_rel.rsplit("-", 1) if "-" in pkg_ver_rel else (pkg_ver_rel, "0"))
                    sec_level = sec_map.get(name_only, "NONE")

                    updates.append({
                        "name": name_only,
                        "version": version,
                        "release": release,
                        "arch": arch,
                        "is_security": (sec_level != "NONE"),
                        "security_level": sec_level
                    })
    except subprocess.TimeoutExpired:
        print(f"[WARN] Timeout during check-update from {pkg_mgr}", file=sys.stderr)

    return updates


def _check_updates_debian() -> List[Dict[str, Any]]:
    updates: List[Dict[str, Any]] = []
    clean_env = get_clean_env()

    # Detección real de arquitectura en el host Debian/Ubuntu
    arch = "amd64"
    try:
        dpkg_arch = subprocess.run(
            ["sudo", "-n", "/usr/bin/dpkg", "--print-architecture"],
            stdout=subprocess.PIPE,
            universal_newlines=True,
            timeout=TIMEOUTS["package_scan"]
        )
        if dpkg_arch.returncode == 0:
            arch = dpkg_arch.stdout.strip()
    except Exception:
        arch = os.uname().machine

    # Refresco con timeout
    try:
        subprocess.run(["sudo", "-n", "/usr/bin/apt-get", "update", "-qq"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=clean_env, timeout=TIMEOUTS["package_scan"])
    except subprocess.TimeoutExpired:
        print("[WARN] Timeout updating apt repositories", file=sys.stderr)

    try:
        res = subprocess.run(
            ["sudo", "-n", "/usr/bin/apt-get", "-s", "upgrade"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            env=clean_env,
            timeout=TIMEOUTS["package_scan"]
        )
        for line in res.stdout.splitlines():
            if line.startswith("Inst "):
                parts = line.split()
                if len(parts) >= 3:
                    pkg_name = parts[1]
                    new_ver = parts[2].strip("[]()")
                    is_sec = "-security" in line.lower() or "debian-security" in line.lower()

                    updates.append({
                        "name": pkg_name,
                        "version": new_ver,
                        "release": "0",
                        "arch": arch,
                        "is_security": is_sec,
                        "security_level": "IMPORTANT" if is_sec else "NONE"
                    })
    except subprocess.TimeoutExpired:
        print("[WARN] Timeout simulating apt upgrade", file=sys.stderr)

    return updates


def check_updates() -> List[Dict[str, Any]]:
    """Detects available updates with package deduplication."""
    raw_updates: List[Dict[str, Any]] = []
    dnf_path = shutil.which("dnf") or shutil.which("yum")
    apt_path = shutil.which("apt-get")

    try:
        if dnf_path:
            raw_updates = _check_updates_rhel(dnf_path)
        elif apt_path:
            raw_updates = _check_updates_debian()
    except Exception as e:
        print(f"[WARN] Error scanning for updates: {e}", file=sys.stderr)

    deduped: List[Dict[str, Any]] = []
    seen_names: Set[str] = set()
    for pkg in raw_updates:
        if pkg["name"] not in seen_names:
            seen_names.add(pkg["name"])
            deduped.append(pkg)

    return deduped


def check_needs_reboot() -> Optional[bool]:
    """Return None when reboot requirements cannot be determined."""
    if Path("/var/run/reboot-required").exists():
        return True

    nr_path = shutil.which("needs-restarting")
    commands = []
    if nr_path:
        commands.append(["sudo", "-n", nr_path, "-r"])
    dnf_path = shutil.which("dnf")
    if dnf_path:
        commands.append(["sudo", "-n", dnf_path, "needs-restarting", "-r"])
    tool_says_no = False
    for command in commands:
        try:
            res = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 universal_newlines=True, env=get_clean_env(),
                                 timeout=TIMEOUTS["reboot_check"])
            output = (res.stdout + "\n" + res.stderr).lower()
            if res.returncode == 0:
                tool_says_no = True
                break
            if res.returncode == 1 and "reboot" in output and any(
                    word in output for word in ("required", "necessary", "needed", "should")):
                return True
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"[WARN] Reboot check failed: {exc}", file=sys.stderr)

    rpm_path = shutil.which("rpm")
    if rpm_path:
        try:
            result = subprocess.run([rpm_path, "-q", "--last", "kernel-core"],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    universal_newlines=True, env=get_clean_env(),
                                    timeout=TIMEOUTS["reboot_check"])
            if result.returncode == 0 and result.stdout.strip():
                latest = result.stdout.splitlines()[0].split()[0]
                if latest.startswith("kernel-core-") and latest[len("kernel-core-"):] != os.uname().release:
                    return True
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"[WARN] Kernel reboot check failed: {exc}", file=sys.stderr)
        if tool_says_no:
            return False
        print("[WARN] Reboot requirement unknown; install needs-restarting or the DNF plugin.", file=sys.stderr)
        return None
    if tool_says_no:
        return False
    if shutil.which("apt-get"):
        return False
    return None


# --- TASK EXECUTION ENGINE (INJECTION-SAFE) ---
def execute_task(task: Dict[str, Any]) -> Tuple[str, str, str]:
    """
    Ejecuta una tarea asignada de forma segura.
    Retorna la acción, el estado y la salida sin enviar el resultado.
    """
    task_id = task.get("task_id")
    action = task.get("action", "")
    packages = task.get("packages", [])
    clean_env = get_clean_env()

    print(f"[*] Executing task {task_id}: {action} targeting {packages}")
    status, log_output = "failed", ""

    if action == "reboot":
        try:
            res = subprocess.run(
                ["sudo", "-n", "/usr/sbin/shutdown", "-r", "+1", "Orbit Enterprise: Reboot requested by administrator"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                universal_newlines=True,
                env=clean_env,
                timeout=TIMEOUTS["reboot_command"]
            )
            log_output = res.stdout or "Reboot scheduled successfully for +1 minute."
            status = "success" if res.returncode == 0 else "failed"
        except subprocess.TimeoutExpired:
            log_output = "Timeout executing shutdown command."
        except Exception as e:
            log_output = f"Exception executing reboot: {e}"

    elif action == "update" and packages:
        # Prevenir inyección de flags: no permitir paquetes que comiencen con '-'
        safe_pkgs = [
            p for p in packages
            if p and not p.startswith("-") and all(c.isalnum() or c in "-._:+" for c in p)
        ]

        cmd: List[str] = []
        if shutil.which("dnf"):
            cmd = ["sudo", "-n", "/usr/bin/dnf", "update", "-y"] + safe_pkgs
        elif shutil.which("yum"):
            cmd = ["sudo", "-n", "/usr/bin/yum", "update", "-y"] + safe_pkgs
        elif shutil.which("apt-get"):
            cmd = ["sudo", "-n", "/usr/bin/apt-get", "install", "--only-upgrade", "-y"] + safe_pkgs

        if cmd and safe_pkgs:
            status, log_output = supervise_update(task_id, cmd, clean_env, safe_pkgs)
        else:
            log_output = "No valid packages or supported package manager found."
    else:
        log_output = f"Action '{action}' is invalid or missing valid package targets."

    final_message = log_output[-200:].replace('\n', ' ') if log_output else "No output produced."

    print(f"[*] Task {task_id} completed with status: {status}")
    save_last_state(status, final_message)
    return action, status, log_output


def process_identity(pid: int) -> Optional[Dict[str, Any]]:
    """Identify a Linux process across PID reuse and system reboots."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        fields = stat.rsplit(")", 1)[1].split()
        if fields[0] == "Z":
            return None
        return {"pid": pid, "start_ticks": fields[19],
                "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip()}
    except (OSError, IndexError, ValueError):
        return None


def package_processes_active() -> bool:
    names = {"apt", "apt-get", "dpkg", "dpkg-deb", "dnf", "dnf5", "yum", "rpm", "rpmq"}
    try:
        for item in Path("/proc").iterdir():
            if item.name.isdigit():
                try:
                    if (item / "comm").read_text().strip() in names:
                        return True
                except FileNotFoundError:
                    continue
                except PermissionError:
                    return True
    except OSError:
        return True
    return False


def kernel_lock_present(path: str) -> bool:
    """Check kernel POSIX locks when a package lock file is root-readable only."""
    try:
        info = os.stat(path)
        target = (os.major(info.st_dev), os.minor(info.st_dev), info.st_ino)
        for line in Path("/proc/locks").read_text().splitlines():
            for field in line.split():
                parts = field.split(":")
                if len(parts) == 3:
                    try:
                        key = (int(parts[0], 16), int(parts[1], 16), int(parts[2], 10))
                    except ValueError:
                        continue
                    if key == target:
                        return True
        return False
    except OSError:
        return True


def verify_package_state(manager: str) -> Tuple[bool, str]:
    """Perform read-only checks after the update process has exited."""
    if package_processes_active():
        return False, "Package manager processes are still active."
    if manager == "apt-get":
        for name in ("/var/lib/dpkg/lock-frontend", "/var/lib/dpkg/lock"):
            try:
                with open(name, "rb") as lock:
                    fcntl.lockf(lock.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                    fcntl.lockf(lock.fileno(), fcntl.LOCK_UN)
            except FileNotFoundError:
                continue
            except PermissionError:
                if kernel_lock_present(name):
                    return False, f"Package lock is active or cannot be checked: {name}"
            except OSError as exc:
                return False, f"Cannot verify package lock {name}: {exc}"
    commands = ([["/usr/bin/dpkg", "--audit"], ["/usr/bin/apt-get", "-s", "check"]]
                if manager == "apt-get" else [["sudo", "-n", f"/usr/bin/{manager}", "check", "-q"]])
    for command in commands:
        try:
            result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    universal_newlines=True, env=get_clean_env(),
                                    timeout=TIMEOUTS["package_scan"])
            if result.returncode != 0 or (command[-1] == "--audit" and result.stdout.strip()):
                return False, f"{command[-1]} check reported a problem: {result.stdout[-2000:]}"
        except Exception as exc:
            return False, f"Package verification failed: {exc}"
    if package_processes_active():
        return False, "A package manager became active during verification."
    return True, "Package consistency checks passed."


def evidence_command(command: List[str]) -> str:
    result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            universal_newlines=True, env=get_clean_env(),
                            timeout=TIMEOUTS["package_scan"])
    if result.returncode:
        raise ValueError(f"{command[0]} returned {result.returncode}: {result.stderr[-500:]}")
    return result.stdout


def package_snapshot(manager: str) -> Dict[str, List[str]]:
    if manager == "apt-get":
        fmt = "${Package}\t${Architecture}\t${Version}\t${db:Status-Status}\n"
        output = evidence_command(["/usr/bin/dpkg-query", "-W", "-f=" + fmt])
    else:
        fmt = "%{NAME}\t%{ARCH}\t%{EPOCH}:%{VERSION}-%{RELEASE}\n"
        output = evidence_command(["/usr/bin/rpm", "-qa", "--qf", fmt])
    packages: Dict[str, List[str]] = {}
    for line in output.splitlines():
        fields = line.split("\t")
        if manager == "apt-get":
            if len(fields) != 4:
                raise ValueError("Invalid dpkg inventory")
            name, arch, version, status = fields
            if status != "installed":
                continue
            key = name + ":" + arch
        else:
            if len(fields) != 3:
                raise ValueError("Invalid RPM inventory")
            name, arch, version = fields
            key = name + "." + arch
            version = version.replace("(none):", "0:")
        packages.setdefault(key, []).append(version)
    if not packages:
        raise ValueError("Empty package inventory")
    return {key: sorted(set(versions)) for key, versions in packages.items()}


def dnf_transaction_plan(packages: List[str]) -> Optional[Dict[str, str]]:
    # --assumeno resolves the transaction and declines it. DNF normally exits
    # nonzero after the refusal; require a complete, internally consistent table.
    result = subprocess.run(["sudo", "-n", "/usr/bin/dnf", "--assumeno", "update"] + packages,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
                            env=get_clean_env(), timeout=TIMEOUTS["package_scan"])
    if result.returncode not in (0, 1) or "Transaction Summary" not in result.stdout:
        return None
    table, summary = result.stdout.split("Transaction Summary", 1)
    targets, section = {}, None
    for line in table.splitlines():
        stripped = line.strip()
        if stripped.endswith(":"):
            section = stripped[:-1]
            if section not in ("Upgrading", "Installing", "Installing dependencies", "Installing weak dependencies"):
                return None
            continue
        if not section or not stripped or set(stripped) == {"="}:
            continue
        fields = stripped.split()
        if len(fields) < 5:
            return None
        name, arch, version = fields[:3]
        if not re.match(r"^[A-Za-z0-9_+.-]+$", name) or not re.match(r"^[A-Za-z0-9_]+$", arch):
            return None
        key = name + "." + arch
        if key in targets:
            return None
        targets[key] = version if ":" in version else "0:" + version
    counts = re.findall(r"^\s*(Install|Upgrade)\s+(\d+)\s+Packages?\s*$", summary, re.MULTILINE)
    if not counts or sum(int(count) for _, count in counts) != len(targets):
        return None
    if re.search(r"^\s*(Remove|Downgrade|Reinstall|Obsolete)\s+\d+\s+Packages?", summary, re.MULTILINE):
        return None
    return targets


def prepare_recovery_plan(manager: str, packages: List[str]) -> Optional[Dict[str, Any]]:
    """Capture a conservative plan. Unsupported or ambiguous plans cannot auto-recover."""
    try:
        if manager not in ("apt-get", "dnf"):
            return None
        before = package_snapshot(manager)
        targets: Dict[str, str] = {}
        if manager == "apt-get":
            output = evidence_command(["sudo", "-n", "/usr/bin/apt-get", "-s", "install",
                                       "--only-upgrade", "-y"] + packages)
            for line in output.splitlines():
                if line.startswith(("Remv ", "Purg ")):
                    return None
                if line.startswith("Inst "):
                    match = re.match(r"^Inst (\S+)(?: \[([^\]]+)\])? \((\S+).*\[([\w-]+)\]\)$", line)
                    if not match:
                        return None
                    name, old, version, arch = match.groups()
                    key = name if ":" in name else name + ":" + arch
                    if (before.get(key, []) != ([old] if old else []) or key in targets):
                        return None
                    targets[key] = version
            requested = {p.split(":", 1)[0] for p in packages}
            found = {key.split(":", 1)[0] for key in targets}
        else:
            targets = dnf_transaction_plan(packages)
            if not targets:
                return None
            requested = set(packages)
            found = {key.rsplit(".", 1)[0] for key in targets}
        if not targets or not requested.issubset(found):
            return None
        plan = {"targets": targets, "before": {key: before.get(key, []) for key in targets}}
        if manager == "dnf":
            # RPM history also needs to account for dependency changes.
            plan["inventory_before"] = before
        return plan
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"[WARN] Automatic recovery plan unavailable: {exc}", file=sys.stderr)
        return None


def apt_history_changes(marker: str) -> Optional[Dict[str, str]]:
    history = Path("/var/log/apt/history.log").read_text(encoding="utf-8")
    matches = []
    for entry in re.split(r"\n\s*\n", history):
        fields = {}
        for line in entry.splitlines():
            if ": " in line:
                key, value = line.split(": ", 1)
                fields[key] = value
        if "Commandline" not in fields:
            continue
        args = shlex.split(fields["Commandline"])
        if "Orbit::Task-ID=" + marker not in args:
            continue
        if not fields.get("End-Date") or any(key in fields for key in ("Error", "Remove", "Purge", "Downgrade", "Reinstall")):
            return None
        changes = {}
        for action in ("Upgrade", "Install"):
            if action not in fields:
                continue
            matches_in_line = list(re.finditer(r"([^\s,]+) \(([^)]*)\)", fields[action]))
            if not matches_in_line:
                return None
            for match in matches_in_line:
                name, versions = match.groups()
                parts = versions.split(", ")
                if name in changes or (action == "Upgrade" and len(parts) != 2):
                    return None
                changes[name] = parts[1] if action == "Upgrade" else parts[0]
        matches.append(changes)
    return matches[0] if len(matches) == 1 else None


def rpm_nevra(key: str, version: str) -> str:
    name, arch = key.rsplit(".", 1)
    return name + "-" + version.split(":", 1)[-1] + "." + arch


def dnf_history_changes(marker: str) -> Optional[Tuple[Set[str], Set[str]]]:
    listing = evidence_command(["sudo", "-n", "/usr/bin/dnf", "history", "list"])
    ids = re.findall(r"^\s*(\d+)\s*\|", listing, re.MULTILINE)[:20]
    matches = []
    for transaction_id in ids:
        info = evidence_command(["sudo", "-n", "/usr/bin/dnf", "history", "info", transaction_id])
        if not re.search(r"^\s*Comment\s*:\s*" + re.escape(marker) + r"\s*$", info, re.MULTILINE):
            continue
        if not re.search(r"^\s*Return-Code\s*:\s*Success\s*$", info, re.MULTILINE):
            return None
        section = re.search(r"Packages Altered:\s*\n((?:[ \t]+[^\n]+\n?)+)", info)
        if not section:
            return None
        added, removed = set(), set()
        for line in section.group(1).splitlines():
            fields = line.split()
            if len(fields) < 2:
                return None
            action, package = fields[:2]
            # DNF may include an epoch in the displayed NEVRA.
            package = re.sub(r"-(\d+):", "-", package, count=1)
            if action in ("Upgrade", "Install"):
                added.add(package)
            elif action == "Upgraded":
                removed.add(package)
            else:
                return None
        matches.append((added, removed))
    return matches[0] if len(matches) == 1 else None


def verify_recovered_update(guard: Dict[str, Any]) -> Tuple[bool, str]:
    """Require a tagged successful transaction, matching versions and a clean package state."""
    plan, marker, manager = guard.get("plan"), guard.get("marker"), guard.get("manager")
    if not plan or not marker or manager not in ("apt-get", "dnf"):
        return False, "No supported pre-update evidence was recorded."
    try:
        ok, detail = verify_package_state(manager)
        if not ok:
            return False, detail
        current = package_snapshot(manager)
        targets = plan["targets"]
        if any(version not in current.get(key, []) for key, version in targets.items()):
            return False, "Some target versions are missing."
        if manager == "apt-get":
            changes = apt_history_changes(marker)
            if changes != targets:
                return False, "APT history does not exactly match the recorded plan."
        else:
            changes = dnf_history_changes(marker)
            if changes is None:
                return False, "No successful matching DNF transaction."
            added, removed = changes
            before = plan["inventory_before"]
            actual_added, actual_removed = set(), set()
            for key in set(before) | set(current):
                old, new = set(before.get(key, [])), set(current.get(key, []))
                actual_added.update(rpm_nevra(key, v) for v in new - old)
                actual_removed.update(rpm_nevra(key, v) for v in old - new)
            expected_added = {rpm_nevra(key, version) for key, version in targets.items()}
            if (not actual_added or actual_added != added or actual_removed != removed
                    or not expected_added.issubset(added)):
                return False, "RPM inventory changes do not match the transaction."
        if package_processes_active():
            return False, "A package manager became active during recovery."
        return True, "Recovered using matching transaction history, installed versions and consistency checks."
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        return False, f"Recovery evidence unavailable: {exc}"


def update_log_tail() -> str:
    try:
        with open(str(UPDATE_LOG_FILE), "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - 65536))
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def report_update_progress(task_id: str, started: float, last_output: float, elapsed_seconds: Optional[float] = None) -> None:
    elapsed = max(0, int(time.time() - started if elapsed_seconds is None else elapsed_seconds))
    silent = max(0, int(time.time() - last_output))
    state = ("stalled" if silent >= TIMEOUTS["update_alert"] else
             "slow" if elapsed >= TIMEOUTS["package_update"] else "running")
    api_request(f"/api/v1/agent/{NODE_UUID}/progress", method="POST", payload={
        "task_id": task_id, "status": state, "elapsed_seconds": elapsed,
        "last_output_seconds_ago": silent, "alert": elapsed >= TIMEOUTS["update_alert"]
    })


def supervise_update(task_id: str, cmd: List[str], env: Dict[str, str],
                     packages: Optional[List[str]] = None) -> Tuple[str, str]:
    """Observe the update without imposing a termination deadline."""
    manager = Path(cmd[2]).name
    started = time.time()
    monotonic_start = time.monotonic()
    guard = {"task_id": task_id, "phase": "starting", "started": started, "manager": manager}
    plan = prepare_recovery_plan(manager, packages) if packages else None
    if plan:
        marker = "orbit-" + uuid.uuid4().hex
        guard.update({"plan": plan, "marker": marker})
        option = ["-o", "Orbit::Task-ID=" + marker] if manager == "apt-get" else ["--comment=" + marker]
        cmd = cmd[:3] + option + cmd[3:]
    write_journal(guard, UPDATE_BLOCK_FILE)
    with open(str(UPDATE_LOG_FILE), "wb") as output:
        os.chmod(str(UPDATE_LOG_FILE), 0o600)
        proc = subprocess.Popen(cmd, stdout=output, stderr=subprocess.STDOUT, env=env, start_new_session=True)
        identity = process_identity(proc.pid)
        guard.update({"phase": "running", "identity": identity})
        write_journal(guard, UPDATE_BLOCK_FILE)
        while proc.poll() is None:
            try:
                last_output = UPDATE_LOG_FILE.stat().st_mtime
            except OSError:
                last_output = started
            report_update_progress(task_id, started, last_output, time.monotonic() - monotonic_start)
            time.sleep(TIMEOUTS["update_poll"])
        code = proc.returncode
    log = update_log_tail()
    ok, detail = verify_package_state(manager) if code == 0 else (False, f"Update exited with code {code}.")
    if ok and plan:
        try:
            inventory = package_snapshot(manager)
            if any(version not in inventory.get(key, []) for key, version in plan["targets"].items()):
                ok, detail = False, "Installed versions do not match the recorded update plan."
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            ok, detail = False, f"Cannot verify target versions: {exc}"
    status = "success" if ok else "failed"
    log = (log + "\n" + detail).strip()
    guard.update({"phase": "verified" if ok else "failed", "status": status, "log": log})
    write_journal(guard, UPDATE_BLOCK_FILE)
    return status, log


def recover_update_guard() -> None:
    """Recover a verified result, or wait for a known live process and keep the guard."""
    if not UPDATE_BLOCK_FILE.exists():
        return
    guard = json.loads(UPDATE_BLOCK_FILE.read_text(encoding="utf-8"))
    identity = guard.get("identity")
    if guard.get("phase") == "running" and identity:
        while process_identity(identity["pid"]) == identity:
            try:
                last_output = UPDATE_LOG_FILE.stat().st_mtime
            except OSError:
                last_output = guard["started"]
            report_update_progress(guard["task_id"], guard["started"], last_output)
            time.sleep(TIMEOUTS["update_poll"])
        guard["phase"] = "unknown"
        write_journal(guard, UPDATE_BLOCK_FILE)
    if guard.get("phase") in ("starting", "running", "unknown") and JOURNAL_FILE.exists():
        journal = json.loads(JOURNAL_FILE.read_text(encoding="utf-8"))
        if journal.get("phase") == "running" and journal.get("task_id") == guard.get("task_id"):
            report_recovery_status(guard, "recovering")
            ok, detail = verify_recovered_update(guard)
            guard.update({"phase": "verified" if ok else "recovery_required",
                          "status": "success" if ok else "failed", "log": detail})
            write_journal(guard, UPDATE_BLOCK_FILE)
            report_recovery_status(guard, "recovered" if ok else "recovery_required")
        else:
            guard["phase"] = "unknown"
            write_journal(guard, UPDATE_BLOCK_FILE)
    if guard.get("phase") in ("verified", "failed", "recovery_required") and JOURNAL_FILE.exists():
        journal = json.loads(JOURNAL_FILE.read_text(encoding="utf-8"))
        if journal.get("phase") == "running" and journal.get("task_id") == guard.get("task_id"):
            result = {"task_id": guard["task_id"], "status": guard["status"], "log": guard["log"]}
            result.update(update_verification_fields(guard))
            write_journal({"phase": "completed", "result": result})
            journal = json.loads(JOURNAL_FILE.read_text(encoding="utf-8"))
        if guard["phase"] == "verified" and journal.get("phase") == "completed" and journal.get("result", {}).get("task_id") == guard.get("task_id"):
            UPDATE_BLOCK_FILE.unlink()
            sync_journal_directory()


def report_recovery_status(guard: Dict[str, Any], status: str) -> None:
    api_request(f"/api/v1/agent/{NODE_UUID}/progress", method="POST", payload={
        "task_id": guard["task_id"], "status": status,
        "elapsed_seconds": max(0, int(time.time() - guard.get("started", time.time()))),
        "last_output_seconds_ago": 0, "alert": status == "recovery_required"
    })


def write_journal(entry: Dict[str, Any], path: Optional[Path] = None) -> None:
    """Persist a task transition before executing or acknowledging it."""
    destination = path or JOURNAL_FILE
    temporary = destination.with_suffix(".tmp")
    with open(str(temporary), "w", encoding="utf-8") as handle:
        os.chmod(str(temporary), 0o600)
        json.dump(entry, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(str(temporary), str(destination))
    sync_journal_directory()


def sync_journal_directory() -> None:
    descriptor = os.open(str(JOURNAL_FILE.parent), os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def update_is_blocked() -> bool:
    if UPDATE_BLOCK_FILE.exists():
        print(f"[ERROR] Tasks blocked by {UPDATE_BLOCK_FILE}; review package manager state before clearing it.", file=sys.stderr)
        return True
    return False


def deliver_journal() -> bool:
    """Retry delivery without repeating a task whose outcome is uncertain."""
    if not JOURNAL_FILE.exists():
        return True
    entry = json.loads(JOURNAL_FILE.read_text(encoding="utf-8"))
    if entry["phase"] == "running":
        entry = {"phase": "completed", "result": {
            "task_id": entry["task_id"], "status": "failed",
            "log": "Agent interrupted during execution. Outcome unknown; manual review required."
        }}
        write_journal(entry)
    if entry["phase"] != "completed":
        raise ValueError("Invalid task journal phase")
    response = api_request(f"/api/v1/agent/{NODE_UUID}/results", method="POST", payload=entry["result"])
    if not isinstance(response, dict) or response.get("status") != "acknowledged":
        return False
    JOURNAL_FILE.unlink()
    sync_journal_directory()
    return True


def process_task(task: Dict[str, Any]) -> Tuple[str, str, bool]:
    task_id = task.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("Task ID is missing")
    write_journal({"phase": "running", "task_id": task_id})
    action, status, log = execute_task(task)
    result = {"task_id": task_id, "status": status, "log": log}
    if action == "update" and status == "success" and UPDATE_BLOCK_FILE.exists():
        guard = json.loads(UPDATE_BLOCK_FILE.read_text(encoding="utf-8"))
        if guard.get("task_id") == task_id:
            result.update(update_verification_fields(guard))
    write_journal({"phase": "completed", "result": result})
    recover_update_guard()
    return action, status, deliver_journal()


def update_verification_fields(guard: Dict[str, Any]) -> Dict[str, Any]:
    plan = guard.get("plan") or {}
    if guard.get("phase") != "verified" or not plan.get("targets"):
        return {}
    return {"verified_update": True, "package_manager": guard["manager"],
            "verified_targets": plan["targets"]}


def can_reboot_after_update(task: Dict[str, Any]) -> bool:
    manager, targets = task.get("package_manager"), task.get("verified_targets")
    if manager not in ("apt-get", "dnf", "yum") or not isinstance(targets, dict) or not targets:
        return False
    if update_is_blocked():
        return False
    try:
        ok, detail = verify_package_state(manager)
        if not ok:
            print(f"[ERROR] Reboot deferred: {detail}", file=sys.stderr)
            return False
        inventory = package_snapshot(manager)
        return all(version in inventory.get(key, []) for key, version in targets.items())
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"[ERROR] Reboot verification failed: {exc}", file=sys.stderr)
        return False


# --- POST-ACTION TELEMETRY AND REPORTING ---
def send_node_report(reboot_in_progress: bool = False) -> bool:
    """Inspects and reports current node state post-execution."""
    state = get_last_state()

    # Si acabamos de programar un reinicio exitoso, needs_reboot debe ser False
    needs_reboot = False if reboot_in_progress else check_needs_reboot()

    report = {
        "agent_version": APP_VERSION,
        "fqdn": get_true_hostname(),
        "ip_address": get_ip_address(),
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "os_version": get_os_info(),
        "kernel_version": os.uname().release,
        "uptime_seconds": get_uptime(),
        "cpu_cores": os.cpu_count() or 1,
        "ram_total_mb": get_ram_mb(),
        "installed_packages": [],
        "available_updates": check_updates(),
        "needs_reboot": needs_reboot,
        "last_action_status": state.get("status", "none"),
        "last_action_message": state.get("message", ""),
        "tags": NODE_TAGS
    }

    print("[*] Sending consolidated telemetry and state report to server...")
    return api_request(f"/api/v1/agent/{NODE_UUID}/report", method="POST", payload=report) is not None


# --- ENTRYPOINT ---
def run_agent() -> int:
    print(f"[+] Starting Orbit Agent v{APP_VERSION} (UUID: {NODE_UUID})")
    reboot_scheduled = False

    try:
        recover_update_guard()
        if not deliver_journal():
            print("[ERROR] Pending result was not acknowledged; stopping.", file=sys.stderr)
            return 1
        if update_is_blocked():
            return 1
        # 1. Obtener y procesar tareas
        response = api_request(f"/api/v1/agent/{NODE_UUID}/tasks", method="GET")
        if not isinstance(response, dict) or not isinstance(response.get("tasks"), list):
            print("[ERROR] Task retrieval failed or response is invalid; stopping execution.", file=sys.stderr)
            return 1
        tasks = response["tasks"]
        completed_updates = set()
        processed_ids = set()
        followup = False
        while tasks:
            for task in tasks:
                task_id = task.get("task_id")
                if task_id in processed_ids:
                    continue
                if task.get("requires_success_of") and not can_reboot_after_update(task):
                    print("[ERROR] Conditional reboot deferred until verification passes.", file=sys.stderr)
                    return 1
                action, status, delivered = process_task(task)
                if action == "reboot" and status == "success":
                    reboot_scheduled = True
                if not delivered:
                    print("[ERROR] Result delivery failed; stopping remaining tasks.", file=sys.stderr)
                    return 1
                processed_ids.add(task_id)
                if action == "update" and status == "success":
                    completed_updates.add(task_id)
                if update_is_blocked():
                    return 1
                if task.get("requires_success_of") and action == "reboot" and status == "success":
                    print("[*] Conditional reboot scheduled; deferring remaining tasks.")
                    return 0
            if followup or not completed_updates:
                break
            # The server releases dependent reboots only after storing the update
            # result. Fetch them now, without waiting for the next timer tick.
            response = api_request(f"/api/v1/agent/{NODE_UUID}/tasks", method="GET")
            if not isinstance(response, dict) or not isinstance(response.get("tasks"), list):
                print("[ERROR] Follow-up task retrieval failed; stopping.", file=sys.stderr)
                return 1
            tasks = [task for task in response["tasks"]
                     if task.get("action") == "reboot" and task.get("requires_success_of") in completed_updates
                     and task.get("task_id") not in processed_ids]
            followup = True
        if not response["tasks"] and not processed_ids:
            print("[*] No pending tasks assigned to this node.")

        # 2. Enviar reporte consolidado pasando el estado del reinicio
        if not send_node_report(reboot_in_progress=reboot_scheduled):
            return 1

    except Exception as e:
        print(f"[ERROR] Unhandled exception in main execution loop: {e}", file=sys.stderr)
        return 1

    print("[+] Execution finished successfully.")
    return 0


def main() -> int:
    # Prevent overlapping one-shot invocations from executing the same task.
    global NODE_UUID
    NODE_UUID = get_or_create_uuid()
    with open(str(VAR_DIR / "agent.lock"), "a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("[ERROR] Another agent instance is active.", file=sys.stderr)
            return 1
        return run_agent()


if __name__ == "__main__":
    sys.exit(main())
