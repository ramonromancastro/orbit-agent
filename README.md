# Orbit Enterprise Agent
**Orbit Enterpise Agent** (`orbit-agent`) is a lightweight, low-footprint Linux client agent engineered to communicate with **Orbit Enterprise Server**. It runs locally on managed endpoints to collect hardware/OS telemetry, inspect security updates and errata (RPM/DEB), schedule unattended patching tasks, and monitor pending system reboots without requiring inbound network ports or persistent SSH keys.

## 📋 Table of Contents

- [Key Features](#-key-features)
- [System Requirements](#-system-requirements)
- [Architecture & FHS Standards](#-architecture--fhs-standards)
- [Installation Procedure](#-installation-procedure)
  - [Option A: Quick Bootstrap Installer (Recommended)](#option-a-quick-bootstrap-installer-recommended)
  - [Option B: Manual Git Clone](#option-b-manual-git-clone)
- [Configuration Reference](#-configuration-reference)
  - [Environment Variables (`/etc/sysconfig/orbit-agent`)](#environment-variables-etcsysconfigorbit-agent)
- [Service Management](#-service-management)
- [Security Model](#-security-model)
- [License](#-license)
- [Acknowledgments & Development Note](#-acknowledgments--development-note)

## ✨ Key Features

* **Zero Inbound Ports (Outbound Only):** Polling-based architecture querying Orbit Enterprise Server via HTTPS/REST. Firewalls on target nodes do not require open ingress ports.
* **Multi-Distribution Package Manager Support:** Native integration with `dnf`, `yum`, and `apt-get` for security errata classification, changelog tracking, and dry-run testing.
* **Pending Reboot Detection:** Uses `needs-restarting -r` or `dnf needs-restarting -r` on RPM systems and checks the latest installed kernel against the running kernel. Debian/Ubuntu uses `/var/run/reboot-required`. When RPM checks cannot determine the result, the agent reports an unknown state.
* **Minimal Resource Footprint:** Pure standard library or minimal dependency Python daemon running within an isolated sandbox.
* **Automated Failure Recovery:** Handles intermittent network partitions gracefully with configurable retry backoffs and execution result caching.
* **Supervised Updates:** Tracks package-manager progress without killing an update at the alert threshold. Verifies package state and uses recorded transaction evidence for recovery when possible.
* **Conditional Reboots:** Rechecks the installed target versions and package consistency before scheduling a requested reboot.

## 💻 System Requirements

### Recommended Hardware
| Component | Managed Host Requirements |
| :--- | :--- |
| **CPU** | Minimal (< 1% CPU utilization during routine polling) |
| **RAM** | ~35 MB - 60 MB resident memory (RSS) |
| **Storage** | < 100 MB free space in `/opt` and `/var/lib` |

### Supported Operating Systems
* **RHEL / Derivatives:** RHEL, Rocky Linux, AlmaLinux and CentOS with a supported package manager. DNF is required for RPM transaction verification and automatic recovery.
* **Debian / Ubuntu:** Debian 10/11/12, Ubuntu 18.04/20.04/22.04/24.04 LTS.
* **Runtime:** Python 3.6 or newer, with the standard library. The systemd service uses `/usr/bin/python3`; both installers check this interpreter before provisioning. Python 3.6 is end-of-life upstream, so use a distribution-supported Python where possible.
* **Init System:** `systemd`.

## 📁 Architecture & FHS Standards

Orbit Agent follows the standard Linux **Filesystem Hierarchy Standard (FHS)** layout:

* `/opt/orbit-agent`: Source files, runtime binaries. Owned by `root:orbit-agent`.
* `/var/lib/orbit-agent`: Ephemeral state, task cache buffers, and execution history.
* `/etc/sysconfig/orbit-agent` (or `/etc/default/orbit-agent`): Service-level runtime overrides.
* `/etc/sudoers.d/orbit-agent` : Least-privilege sudoers permissions for package managers.

## 🚀 Installation Procedure

### Option A: Quick Bootstrap Installer (Recommended)

Bootstrap and register the agent directly against your central server instance:

```bash
curl -sSL https://raw.githubusercontent.com/ramonromancastro/orbit-agent/main/get_orbit_agent.sh | sudo bash -s -- \
  --server https://orbit.company.local \
  --token YOUR_ORBIT_API_TOKEN
```

For an existing installation, run the bootstrap in update mode. It downloads the selected release and updates the managed agent files and systemd configuration:

```bash
curl -sSL https://raw.githubusercontent.com/ramonromancastro/orbit-agent/main/get_orbit_agent.sh | sudo bash -s -- --mode update
```

### Option B: Manual Git Clone

To audit the code and deploy manually on a host:

```bash
# 1. Clone repository into the FHS directory
sudo git clone https://github.com/ramonromancastro/orbit-agent.git /opt/orbit-agent

# 2. Enter workspace
cd /opt/orbit-agent

# 3. Execute provisioner passing server URL and API token
sudo chmod +x install.sh
sudo ./install.sh --server https://orbit.company.local --token YOUR_ORBIT_API_TOKEN
```

Run `sudo ./install.sh --mode update` after placing a new release in `/opt/orbit-agent` to update an existing installation. The installer refuses to run install mode over an existing installation, or update mode on a fresh host.

The `install.sh` provisioner executes the following actions:

1. Creates the unprivileged system user/group `orbit-agent`.
2. Creates `/opt/orbit-agent` and `/var/lib/orbit-agent`.
3. Configures the service environment and validates the sudoers rules.
4. Deploys and enables the `orbit-agent.service` and `orbit-agent.timer` systemd units.

Update mode preserves the service configuration file, node state, existing service account, and ownership and permissions of the application and state directories. It replaces `/etc/sudoers.d/orbit-agent`, the systemd service and timer units, and their `.conf` drop-ins with the release defaults. It does not enable a disabled timer or start the agent service. If the timer was active, it is restarted so the updated schedule takes effect.

## ⚙️ Configuration Reference

### Environment Variables (`/etc/sysconfig/orbit-agent` or `/etc/default/orbit-agent`)

The agent daemon reads low-level network, authentication, and TLS parameters directly from `/etc/sysconfig/orbit-agent` (or `/etc/default/orbit-agent` on Debian/Ubuntu derivatives). Recommended file permissions: `0600`.

| Variable | Type / Example | Default | Description |
| :--- | :--- | :--- | :--- |
| `ORBIT_SERVER_URL` | String (`URL`) | *(Required)* | Fully qualified domain name or IP address of the central Orbit Enterprise Server (e.g., `https://orbit.company.internal`). Include the subpath context prefix if applicable (e.g., `https://services.company.internal/orbit-server`). |
| `ORBIT_API_TOKEN` | String (`Secret`) | *(Required)* | Master authentication Bearer token configured on the server (`ORBIT_API_TOKEN`) to validate client-to-server communications. |
| `ORBIT_TAGS` | Comma-separated list | *(None)* | Group and environment identifiers assigned to the node (e.g., `production,http,database`) used for task filtering, batch targeting, and dashboard categorization. |
| `ORBIT_SSL_CERT` | Filesystem Path | *(None)* | Absolute path to a custom Certificate Authority (CA) root bundle or public server certificate (e.g., `/opt/orbit/orbit.crt`). Required when connecting to an internal orchestrator secured with a private/self-signed enterprise CA. |
| `ORBIT_IGNORE_SSL_ERRORS` | Boolean (`true`/`false`) | `false` | Explicitly disables TLS certificate verification. **Warning:** Use only in staging or testing labs; never enable in production environments as it exposes communications to Man-in-the-Middle (MITM) risks. |
| `ORBIT_HTTP_TIMEOUT` | Seconds | `20` | Maximum duration of an HTTP request to the Orbit server. |
| `ORBIT_IP_PROBE_TIMEOUT` | Seconds | `2` | Maximum duration of the outbound socket probe used to detect the node's IP address. |
| `ORBIT_PACKAGE_SCAN_TIMEOUT` | Seconds | `120` | Maximum duration of package scan operations across distributions, including update discovery and repository refresh. |
| `ORBIT_REBOOT_CHECK_TIMEOUT` | Seconds | `15` | Maximum duration of the `needs-restarting` reboot check. |
| `ORBIT_REBOOT_COMMAND_TIMEOUT` | Seconds | `10` | Maximum duration of the shutdown command used to schedule a reboot. |
| `ORBIT_PACKAGE_UPDATE_TIMEOUT` | Seconds | `900` | Soft threshold for reporting a slow update. |
| `ORBIT_UPDATE_POLL_INTERVAL` | Seconds | `30` | Update progress reporting interval. |
| `ORBIT_UPDATE_ALERT_AFTER` | Seconds | `3600` | Alert threshold for duration or prolonged silence. |
| `ORBIT_TIMER_ON_BOOT` | systemd time span | `2min` | Delay after boot before the first timer activation. |
| `ORBIT_TIMER_ON_UNIT_ACTIVE` | systemd time span | `10min` | Delay after each service activation before the next timer activation. |
| `ORBIT_TIMER_RANDOMIZED_DELAY` | systemd time span | `30s` | Random delay added to timer activations to spread load. Set to `0` to disable. |

Timer values may be plain integer seconds or one integer with a unit: `120` means 120 seconds, equivalent to `120s` or `2min`; `1h` is also valid. The installer reads these values from the configuration file and writes them into `orbit-agent.timer`. `ORBIT_TIMER_RANDOMIZED_DELAY` may additionally be set to `0` to disable the random delay. After changing these values, run `sudo /opt/orbit-agent/install.sh --mode update`; this reloads systemd and restarts the timer only if it was active. Timer directives cannot expand variables from `EnvironmentFile` directly, so the installer renders the configured values into the unit file. Systemd accepts more complex combined time spans too, but this installer intentionally validates a single integer value and optional unit.

Timeout values must be positive finite numbers, expressed in seconds; decimal values are supported. For a one-time override, pass the matching option directly to the agent executable. CLI values take precedence over service environment variables, which take precedence over the built-in defaults.

```bash
sudo /usr/bin/python3 /opt/orbit-agent/orbit_agent.py --http-timeout 30 --package-update-timeout 1800
```

The corresponding CLI options are `--http-timeout`, `--ip-probe-timeout`, `--package-scan-timeout`, `--reboot-check-timeout`, `--reboot-command-timeout`, `--package-update-timeout`, `--update-poll-interval`, and `--update-alert-after`. Invalid environment values fall back to defaults.

## 🛠️ Service Management

The agent daemon is registered as a native systemd unit:

```bash
# Inspect agent status
sudo systemctl status orbit-agent.timer
sudo systemctl status orbit-agent.service
sudo systemctl list-timers orbit-agent.timer

# Inspect runtime activity logs
sudo journalctl -u orbit-agent.service -f
```

## Task confirmation and recovery

The server retains due tasks until it saves their results. The agent records each task in `/var/lib/orbit-agent/task_journal.json` before execution and retries an unacknowledged result on its next run. A local lock prevents overlapping agent runs on the same host.

If the agent stops during execution, the outcome may be unknown. On restart it attempts update recovery using the update guard and transaction evidence. When the outcome cannot be established, it reports failure and avoids re-execution. Inspect the host before scheduling a replacement. This mechanism assumes a persistent local journal and a unique node identity.

Update both the server and agents before resuming task scheduling. Older agents lack the local journal and cannot provide the same duplicate protection.

## Update timeout protection

Before starting an update, the agent creates `/var/lib/orbit-agent/update_block.json`. The update runs without a termination deadline, with output in `/var/lib/orbit-agent/update_output.log`. Progress is sent to the server periodically. The guard blocks subsequent tasks, including reboots, until the command exits successfully and package consistency checks pass. An alert does not terminate the process.

If the agent restarts while the recorded process is still alive, it waits for that process. When the original exit status is unavailable, the agent attempts recovery using the pre-update plan, a unique transaction marker, package history, installed versions and consistency checks. Only matching evidence permits automatic unblocking.

APT and DNF plans are captured before execution when their output can be parsed unambiguously. Missing plans, unsupported history formats, inaccessible logs, unexpected changes and verification failures leave the guard in place for manual review. YUM without DNF does not support automatic recovery. Recovery never repairs packages automatically.

The server displays `recovering`, `recovered` or `recovery_required` while recovery is reported. HTTP failures do not interrupt the update. Stopping the systemd service or shutting down the host can still interrupt it.

The server can optionally schedule a reboot after a verified update. The option is off by default. With agent 1.0.1 or later, after processing the current batch and receiving acknowledgement for successful updates, the agent immediately checks for their dependent reboots in the same run. It rechecks package consistency and recorded target versions before scheduling a reboot for one minute later. For example, if task 2 of 5 has a dependent reboot, the agent finishes the current batch before checking for that reboot. Failed or unverified updates skip the dependent reboot. Canceling the update in the queue also cancels its dependent reboot. Both server and agent must support this feature. If communication fails, the agent stops and retries result delivery on a later run.

An administrator must inspect active package-manager processes and verify the package database and installation state before removing the block file as root. Complete any necessary recovery first. Review or cancel queued tasks, especially reboots, before unblocking the agent. The next agent run can execute those tasks immediately.

## 🔒 Security Model

* **Systemd Execution:** The unit runs as `orbit-agent` with `ProtectHome=true`, `PrivateTmp=true` and a read-only application directory. `ProtectSystem=false` allows authorized package updates through sudo.
* **Controlled Privilege Escalation:** When invoking package managers (`dnf`, `apt`), the daemon switches execution contexts only for authorized binary wrappers via `sudoers` drop-in rules (`/etc/sudoers.d/orbit-agent`).
* **Encrypted Communication:** Configure an HTTPS server URL and a trusted CA. The agent also accepts HTTP URLs; use HTTPS in production.

## 📄 License

Orbit Agent is released under the **Apache License, Version 2.0**. See [LICENSE](LICENSE).

## 🤖 Acknowledgments & Development Note

This project was developed with the assistance of Artificial Intelligence (AI) tools, which provided support in code scaffolding, architectural design, documentation, and operational hardening. All source code, security configurations, and deployment logic have been reviewed, tested, and validated for production environments.
