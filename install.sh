#!/usr/bin/env bash
# ==============================================================================
# Orbit Enterprise Agent - Automated Production Provisioner
# ==============================================================================

set -euo pipefail

###################################
# CONSTANTS & DIRECTORIES
###################################
APP_DIR="/opt/orbit-agent"
VAR_DIR="/var/lib/orbit-agent"
SERVICE_FILE="/etc/systemd/system/orbit-agent.service"
TIMER_FILE="/etc/systemd/system/orbit-agent.timer"
SUDOERS_FILE="/etc/sudoers.d/orbit-agent"

# Use an existing configuration file when present; otherwise select the OS-family default.
if [ -f "/etc/sysconfig/orbit-agent" ]; then
    SYSCONFIG_FILE="/etc/sysconfig/orbit-agent"
elif [ -f "/etc/default/orbit-agent" ]; then
    SYSCONFIG_FILE="/etc/default/orbit-agent"
elif [ -d "/etc/sysconfig" ]; then
    SYSCONFIG_FILE="/etc/sysconfig/orbit-agent"
else
    SYSCONFIG_FILE="/etc/default/orbit-agent"
fi

# ANSI Terminal Colors
COLOR_RESET="\033[0m"
COLOR_INFO="\033[38;5;39m"
COLOR_SUCCESS="\033[38;5;48m"
COLOR_WARN="\033[38;5;214m"
COLOR_ERROR="\033[38;5;196m"

log_info() {
    printf "${COLOR_INFO}[INFO]${COLOR_RESET} %s\n" "$1"
}

log_success() {
    printf "${COLOR_SUCCESS}[OK]${COLOR_RESET} %s\n" "$1"
}

log_warn() {
    printf "${COLOR_WARN}[WARN]${COLOR_RESET} %s\n" "$1"
}

log_error() {
    printf "${COLOR_ERROR}[ERROR]${COLOR_RESET} %s\n" "$1" >&2
}

###################################
# CLI ARGUMENTS PARSING
###################################
SERVER_URL=""
API_TOKEN=""
TAGS=""
SSL_CERT=""
IGNORE_SSL="false"
MODE="install"

usage() {
    cat << EOF
Usage:
  $0 --mode install --server <URL> --token <TOKEN> [OPTIONS]
  $0 --mode update [OPTIONS]

Install mode (default):
  -s, --server <URL>        Orbit Server base URL (e.g. https://orbit.company.internal)
  -t, --token <TOKEN>       Orbit Master API Token

Optional Arguments:
  --mode <MODE>             install (fresh setup) or update (existing installation)
  --tags <TAG1,TAG2>        Host group tags (e.g. production,db)
  --ssl-cert <PATH>         Path to custom SSL/TLS Certificate Authority (CA) bundle
  --ignore-ssl              Ignore TLS certificate verification errors (Staging only)
  -h, --help                Show this help message
EOF
    exit "${1:-1}"
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --mode)
            if [[ -z "${2:-}" || "${2:-}" == -* ]]; then
                log_error "Missing value for argument: $1"
                usage
            fi
            MODE="$2"
            shift 2
            ;;
        --update)
            MODE="update"
            shift
            ;;
        --install)
            MODE="install"
            shift
            ;;
        -s|--server)
            if [[ -z "${2:-}" || "${2:-}" == -* ]]; then
                log_error "Missing value for argument: $1"
                usage
            fi
            SERVER_URL="$2"
            shift 2
            ;;
        -t|--token)
            if [[ -z "${2:-}" || "${2:-}" == -* ]]; then
                log_error "Missing value for argument: $1"
                usage
            fi
            API_TOKEN="$2"
            shift 2
            ;;
        --tags)
            if [[ -z "${2:-}" || "${2:-}" == -* ]]; then
                log_error "Missing value for argument: $1"
                usage
            fi
            TAGS="$2"
            shift 2
            ;;
        --ssl-cert)
            if [[ -z "${2:-}" || "${2:-}" == -* ]]; then
                log_error "Missing value for argument: $1"
                usage
            fi
            SSL_CERT="$2"
            shift 2
            ;;
        --ignore-ssl)
            IGNORE_SSL="true"
            shift
            ;;
        -h|--help)
            usage 0
            ;;
        *)
            log_error "Unknown parameter: $1"
            usage
            ;;
    esac
done

if [[ "${MODE}" != "install" && "${MODE}" != "update" ]]; then
    log_error "Invalid mode '${MODE}'. Use 'install' or 'update'."
    usage
fi

###################################
# PRIVILEGE & ARGUMENT VALIDATION
###################################
if [ "$(id -u)" -ne 0 ]; then
    log_error "This script must be executed with root privileges (e.g., via sudo)."
    exit 1
fi

# The systemd unit uses /usr/bin/python3.
if [[ ! -x /usr/bin/python3 ]] || ! /usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 6))'; then
    log_error "Orbit Agent requires /usr/bin/python3 version 3.6 or newer."
    exit 1
fi

# Existing service config means credentials need not be repeated on the command line.
if [[ ! -f "/etc/default/orbit-agent" && ! -f "/etc/sysconfig/orbit-agent" ]]; then
    if [ -z "${SERVER_URL}" ] || [ -z "${API_TOKEN}" ]; then
        log_error "Missing required parameters: --server and --token are required for new installations."
        usage
    fi
fi

installation_exists() {
    [[ -e "${SERVICE_FILE}" || -e "${TIMER_FILE}" || \
       -d "${SERVICE_FILE}.d" || -d "${TIMER_FILE}.d" || \
       -e "${VAR_DIR}/node_uuid" || -e "${VAR_DIR}/state.json" ]]
}

if [[ "${MODE}" == "install" ]] && installation_exists; then
    log_error "An Orbit Agent installation already exists. Use --mode update to update it."
    exit 1
fi

if [[ "${MODE}" == "update" ]] && ! installation_exists; then
    log_error "No existing Orbit Agent installation was found. Use --mode install for a fresh setup."
    exit 1
fi

printf "\n"
printf "  =======================================================\n"
printf "   Orbit Enterprise Agent - System Provisioning          \n"
printf "  =======================================================\n\n"

###################################
# SYSTEM USER PROVISIONING
###################################
if [[ "${MODE}" == "install" ]]; then
    log_info "Ensuring system group and dedicated service user exist..."
    if ! getent group orbit-agent >/dev/null 2>&1; then
        groupadd -r orbit-agent
        log_success "Created system group: orbit-agent"
    fi

    if ! getent passwd orbit-agent >/dev/null 2>&1; then
        useradd -r -g orbit-agent -s /sbin/nologin -d "${VAR_DIR}" -c "Orbit Enterprise Agent Service" orbit-agent
        log_success "Created system user: orbit-agent"
    fi
else
    if ! getent group orbit-agent >/dev/null 2>&1 || ! getent passwd orbit-agent >/dev/null 2>&1; then
        log_error "The existing orbit-agent service account or group is missing; update stopped without recreating it."
        exit 1
    fi
    log_info "Keeping the existing orbit-agent service account and group."
fi

###################################
# FILESYSTEM HIERARCHY INITIALIZATION
###################################
log_info "Creating required directory hierarchy..."
mkdir -p "${APP_DIR}"
if [[ ! -d "${VAR_DIR}" ]]; then
    install -d -o orbit-agent -g orbit-agent -m 0700 "${VAR_DIR}"
fi

###################################
# RUNTIME ENVIRONMENT FILE
###################################
if [ ! -f "${SYSCONFIG_FILE}" ]; then
    log_info "Generating environment configuration: ${SYSCONFIG_FILE}..."

    cat << EOF > "${SYSCONFIG_FILE}"
# (Required) Fully qualified domain name or IP address of the central Orbit Enterprise Server (e.g., https://orbit.company.internal). Include the subpath context prefix if applicable (e.g., https://services.company.internal/orbit-server).
# Format: String (URL)
ORBIT_SERVER_URL=${SERVER_URL}

# (Required) Master authentication Bearer token configured on the server (ORBIT_API_TOKEN) to validate client-to-server communications.
# Format: String (Secret)
ORBIT_API_TOKEN=${API_TOKEN}

# Group and environment identifiers assigned to the node (e.g., production,http,database) used for task filtering, batch targeting, and dashboard categorization.
# Format: Comma-separated list
ORBIT_TAGS=${TAGS}

# Absolute path to a custom Certificate Authority (CA) root bundle or public server certificate (e.g., /opt/orbit/orbit.crt). Required when connecting to an internal orchestrator secured with a private/self-signed enterprise CA.
# Format: Filesystem Path
ORBIT_SSL_CERT=${SSL_CERT}

# Explicitly disables TLS certificate verification. Warning: Use only in staging or testing labs; never enable in production environments as it exposes communications to Man-in-the-Middle (MITM) risks.
# Format: Boolean (true|false)
ORBIT_IGNORE_SSL_ERRORS=${IGNORE_SSL}

# Timeout values in seconds. These defaults can be changed here or overridden per run with CLI options.
ORBIT_HTTP_TIMEOUT=20
ORBIT_IP_PROBE_TIMEOUT=2
ORBIT_PACKAGE_SCAN_TIMEOUT=120
ORBIT_REBOOT_CHECK_TIMEOUT=15
ORBIT_REBOOT_COMMAND_TIMEOUT=10
ORBIT_PACKAGE_UPDATE_TIMEOUT=900
ORBIT_UPDATE_POLL_INTERVAL=30
ORBIT_UPDATE_ALERT_AFTER=3600

# systemd timer schedule (systemd time-span values).
ORBIT_TIMER_ON_BOOT=2min
ORBIT_TIMER_ON_UNIT_ACTIVE=10min
ORBIT_TIMER_RANDOMIZED_DELAY=30s
EOF
    chmod 0600 "${SYSCONFIG_FILE}"
    log_success "Generated new system configuration."
else
    log_info "Existing ${SYSCONFIG_FILE} detected. Keeping current secrets and settings."
fi

###################################
# TIMER CONFIGURATION
###################################
read_config_value() {
    local key="$1" fallback="$2" result="$2"
    local config_file line assignment value first last

    # Match the EnvironmentFile order used by systemd: sysconfig overrides default.
    for config_file in /etc/default/orbit-agent /etc/sysconfig/orbit-agent; do
        [[ -f "${config_file}" ]] || continue
        while IFS= read -r line || [[ -n "${line}" ]]; do
            line="${line#"${line%%[![:space:]]*}"}"
            [[ -z "${line}" || "${line}" == \#* || "${line}" == \;* ]] && continue
            [[ "${line}" == *=* ]] || continue

            assignment="${line%%=*}"
            assignment="${assignment%"${assignment##*[![:space:]]}"}"
            [[ "${assignment}" == "${key}" ]] || continue

            value="${line#*=}"
            value="${value#"${value%%[![:space:]]*}"}"
            value="${value%"${value##*[![:space:]]}"}"
            if (( ${#value} >= 2 )); then
                first="${value:0:1}"
                last="${value: -1}"
                if [[ ( "${first}" == '"' && "${last}" == '"' ) || ( "${first}" == "'" && "${last}" == "'" ) ]]; then
                    value="${value:1:${#value}-2}"
                fi
            fi
            result="${value}"
        done < "${config_file}"
    done

    printf '%s' "${result}"
}

validate_timer_span() {
    local key="$1" value="$2" allow_zero="${3:-false}" numeric
    if [[ ! "${value}" =~ ^[0-9]+(us|ms|s|min|h|d|w)?$ ]]; then
        log_error "Invalid ${key}='${value}'. Use integer seconds (e.g. 120) or a time span such as 30s, 2min, or 1h."
        exit 1
    fi

    numeric="${value%%[!0-9]*}"
    if [[ "${allow_zero}" != "true" && "${numeric}" =~ ^0+$ ]]; then
        log_error "${key} must be greater than zero."
        exit 1
    fi
}

TIMER_ON_BOOT="$(read_config_value ORBIT_TIMER_ON_BOOT 2min)"
TIMER_ON_UNIT_ACTIVE="$(read_config_value ORBIT_TIMER_ON_UNIT_ACTIVE 10min)"
TIMER_RANDOMIZED_DELAY="$(read_config_value ORBIT_TIMER_RANDOMIZED_DELAY 30s)"
validate_timer_span ORBIT_TIMER_ON_BOOT "${TIMER_ON_BOOT}"
validate_timer_span ORBIT_TIMER_ON_UNIT_ACTIVE "${TIMER_ON_UNIT_ACTIVE}"
validate_timer_span ORBIT_TIMER_RANDOMIZED_DELAY "${TIMER_RANDOMIZED_DELAY}" true

###################################
# CONTROLLED PRIVILEGE ESCALATION (SUDOERS)
###################################
log_info "Configuring least-privilege sudoers permissions for package managers..."
SUDOERS_TMP="$(mktemp /etc/sudoers.d/.orbit-agent.XXXXXX)"
cat << 'EOF' > "${SUDOERS_TMP}"
# Orbit Enterprise Agent - Limited command permissions for system updates
Defaults:orbit-agent !requiretty
orbit-agent ALL=(ALL) NOPASSWD: /usr/bin/dnf, /usr/bin/yum, /usr/bin/apt, /usr/bin/apt-get, /usr/bin/needs-restarting, /usr/sbin/shutdown
EOF
chmod 0440 "${SUDOERS_TMP}"
if ! visudo -cf "${SUDOERS_TMP}" >/dev/null; then
    rm -f -- "${SUDOERS_TMP}"
    log_error "Generated sudoers configuration failed validation; the existing file was kept."
    exit 1
fi
mv -f -- "${SUDOERS_TMP}" "${SUDOERS_FILE}"
log_success "Sudoers drop-in validated and configured."

###################################
# SYSTEM SECURITY & PERMISSIONS
###################################
log_info "Preserving existing application and state directory permissions."

###################################
# SYSTEMD SERVICE DEPLOYMENT
###################################
TIMER_WAS_ACTIVE="false"
if [[ "${MODE}" == "update" ]] && systemctl is-active --quiet orbit-agent.timer; then
    TIMER_WAS_ACTIVE="true"
fi

if [[ "${MODE}" == "update" ]]; then
    for DROPIN_DIR in "${SERVICE_FILE}.d" "${TIMER_FILE}.d"; do
        if [[ -d "${DROPIN_DIR}" ]]; then
            log_warn "Replacing systemd drop-ins in ${DROPIN_DIR}."
            find "${DROPIN_DIR}" -maxdepth 1 -type f -name '*.conf' -delete
            find "${DROPIN_DIR}" -maxdepth 1 -type l -name '*.conf' -delete
        fi
    done
fi

log_info "Deploying systemd service unit..."
SERVICE_TMP="${SERVICE_FILE}.tmp.$$"
cat << EOF > "${SERVICE_TMP}"
[Unit]
Description=Orbit Enterprise Agent (One-Shot)
After=network.target

[Service]
Type=oneshot
TimeoutStartSec=infinity
User=orbit-agent
Group=orbit-agent
NoNewPrivileges=no

# Load environment variables (supports both Debian and RHEL paths)
EnvironmentFile=-/etc/default/orbit-agent
EnvironmentFile=-/etc/sysconfig/orbit-agent

ExecStart=/usr/bin/python3 /opt/orbit-agent/orbit_agent.py
SyslogIdentifier=orbit-agent

# Security Hardening Directives
ProtectSystem=false
ProtectHome=true
ReadOnlyPaths=${APP_DIR}
ReadWritePaths=${VAR_DIR}
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 "${SERVICE_TMP}"
mv -f -- "${SERVICE_TMP}" "${SERVICE_FILE}"

log_info "Deploying systemd timer unit..."
TIMER_TMP="${TIMER_FILE}.tmp.$$"
cat << EOF > "${TIMER_TMP}"
[Unit]
Description=Timer for Orbit Enterprise Agent

[Timer]
# Initial delay after system boot
OnBootSec=${TIMER_ON_BOOT}

# Delay after each service activation
OnUnitActiveSec=${TIMER_ON_UNIT_ACTIVE}

# Spread executions to distribute network load
RandomizedDelaySec=${TIMER_RANDOMIZED_DELAY}
Unit=orbit-agent.service

[Install]
WantedBy=timers.target
EOF
chmod 0644 "${TIMER_TMP}"
mv -f -- "${TIMER_TMP}" "${TIMER_FILE}"

systemctl daemon-reload
if [[ "${MODE}" == "install" ]]; then
    systemctl enable orbit-agent.service
    systemctl enable orbit-agent.timer
    log_success "Systemd units installed and enabled."
elif [[ "${TIMER_WAS_ACTIVE}" == "true" ]]; then
    systemctl restart orbit-agent.timer
    log_success "Systemd units updated; the active timer was restarted with the new schedule."
else
    log_success "Systemd units updated; the timer's enabled and active state was preserved."
fi

printf "\n"
printf "==========================================================================\n"
printf " ${COLOR_SUCCESS}[SUCCESS]${COLOR_RESET} Orbit Enterprise Agent has been successfully provisioned.\n"
printf " ------------------------------------------------------------------------\n"
printf " Start service:        systemctl start orbit-agent.timer\n"
printf " Check service health: systemctl status orbit-agent.timer\n"
printf "                       systemctl status orbit-agent.service\n"
printf " Configuration file:   ${SYSCONFIG_FILE}\n"
printf "==========================================================================\n\n"
