#!/bin/bash
# IIAB deploy first-boot installer.
#
# This runs from iiab-deploy-firstboot.service after cloud-init and installs
# IIAB from the requested PR, then runs the PR's changed roles.
set -uo pipefail

CONF=/var/lib/iiab-deploy/config.env
STATE_DIR=/var/lib/iiab-deploy
LOG_DIR=/var/log/iiab-deploy
mkdir -p "$STATE_DIR" "$LOG_DIR"
# Claim the pending marker first.  Its absence is what allows getty to start
# on later boots, and the rename happens before this install writes anything,
# so a failed attempt never leaves getty disabled.
if [ -f "$STATE_DIR/pending" ]; then
    mv -f "$STATE_DIR/pending" "$STATE_DIR/attempted"
else
    : > "$STATE_DIR/attempted"
fi
LOG="$LOG_DIR/firstboot.log"
touch "$LOG"

# The firmware role touches /tmp/.fw_modified even when nothing changed, so
# compare the actual firmware links instead of trusting that marker.
FIRMWARE_LINKS_BEFORE="$STATE_DIR/firmware.links.before"
FIRMWARE_LINKS_AFTER="$STATE_DIR/firmware.links.after"
snapshot_firmware_links() {
    find /lib/firmware/cypress -maxdepth 1 -type l -printf '%f -> %l\n' \
        2>/dev/null | sort > "$1" || true
}
snapshot_firmware_links "$FIRMWARE_LINKS_BEFORE"

# Show the install on a dedicated VT instead of tty1.  The payload pins
# /dev/console to tty1, so systemd keeps printing its boot/job status there
# while this script owns tty3.  The next VT runs a pager over the log for
# scrollback.  A serial console still receives both streams (they are one
# character device); use tty1/tty3 on a local display to keep them apart.
INSTALL_VT="${IIAB_DEPLOY_VT:-3}"
INSTALL_TTY="/dev/tty$INSTALL_VT"
PAGER_VT=$((INSTALL_VT + 1))
PAGER_TTY="/dev/tty$PAGER_VT"
CONSOLES=()
HAS_INSTALL_VT=0
HAS_PAGER=0
LOGIN_RESTORED=0

if [ -c "$INSTALL_TTY" ]; then
    CONSOLES+=("$INSTALL_TTY")
    HAS_INSTALL_VT=1
elif [ -c /dev/tty1 ]; then
    # No spare VT: fall back to tty1 and skip the pager.
    INSTALL_VT=1
    INSTALL_TTY=/dev/tty1
    PAGER_TTY=""
    CONSOLES+=(/dev/tty1)
    HAS_INSTALL_VT=1
fi
for tty in $(cat /sys/class/tty/console/active 2>/dev/null || true); do
    case "$tty" in
        tty[0-9]*) continue ;;
    esac
    if [ -c "/dev/$tty" ]; then
        CONSOLES+=("/dev/$tty")
    fi
done

console_unit() {
    case "$1" in
        /dev/tty[0-9]*) echo "getty@${1#/dev/}.service" ;;
        *) echo "serial-getty@${1#/dev/}.service" ;;
    esac
}

for dev in "${CONSOLES[@]}"; do
    systemctl stop "$(console_unit "$dev")" 2>/dev/null || true
    printf '\033[2J\033[H' > "$dev" 2>/dev/null || true
done

# Called on a successful install when no reboot is needed, so the console
# does not stay on the install log forever.  The second of delay lets the
# final log lines drain through tee before getty takes the screen.
restore_console_logins() {
    if [ "${#CONSOLES[@]}" -eq 0 ]; then
        return
    fi
    for dev in "${CONSOLES[@]}"; do
        ( sleep 1; systemctl start "$(console_unit "$dev")" ) \
            >/dev/null 2>&1 &
    done
    LOGIN_RESTORED=1
}

# The install stopped these timers for this boot (a freshly written image
# replays them all at once).  Start them again when no reboot will do it.
restore_periodic_timers() {
    systemctl start \
        apt-daily.timer apt-daily-upgrade.timer \
        man-db.timer plocate-updatedb.timer fstrim.timer e2scrub_all.timer \
        2>/dev/null || true
}

login_hint() {
    echo
    if [ "$HAS_INSTALL_VT" = "1" ]; then
        echo "Install log: tty$INSTALL_VT; login: Ctrl+Alt+F2 (tty2)."
        echo "systemd boot/job status stays on tty1 (Ctrl+Alt+F1)."
        if [ "$HAS_PAGER" = "1" ]; then
            echo "Scrollback: Ctrl+Alt+F$PAGER_VT (less +F on the log)."
        fi
    fi
    if [ "$LOGIN_RESTORED" = "1" ]; then
        echo "A login prompt is active on tty$INSTALL_VT."
    else
        echo "A login prompt returns on this console after the next boot."
    fi
}
trap login_hint EXIT

# tee adds a log file that can be followed over SSH, and mirrors the install
# to the local consoles.  tee's own stdout still goes to the journal.
if [ "${#CONSOLES[@]}" -gt 0 ]; then
    if command -v stdbuf >/dev/null 2>&1; then
        exec > >(stdbuf -oL -eL tee -a "$LOG" "${CONSOLES[@]}") 2>&1
    else
        exec > >(tee -a "$LOG" "${CONSOLES[@]}") 2>&1
    fi
elif command -v stdbuf >/dev/null 2>&1; then
    exec > >(stdbuf -oL -eL tee -a "$LOG") 2>&1
else
    exec > >(tee -a "$LOG") 2>&1
fi

# Paging the live install through a pipe would let a quit in less tear down
# the install with SIGPIPE.  Follow the log file from a separate VT instead:
# the install keeps running even if the pager exits, and less keeps scrollback.
if [ "$HAS_INSTALL_VT" = "1" ] && [ -n "$PAGER_TTY" ] && [ -c "$PAGER_TTY" ] &&
    command -v less >/dev/null 2>&1 && command -v setsid >/dev/null 2>&1; then
    systemctl stop "$(console_unit "$PAGER_TTY")" 2>/dev/null || true
    printf '\033[2J\033[H' > "$PAGER_TTY" 2>/dev/null || true
    setsid sh -c 'exec less +F "$1" <"$2" >"$2" 2>&1' _ "$LOG" "$PAGER_TTY" &
    HAS_PAGER=1
fi
if [ "$HAS_INSTALL_VT" = "1" ] && command -v chvt >/dev/null 2>&1; then
    chvt "$INSTALL_VT" 2>/dev/null || true
fi

if [ ! -f "$CONF" ]; then
    echo "FATAL: missing $CONF"
    exit 1
fi
# shellcheck disable=SC1090
. "$CONF"

START=$(date -Is)
export START
INSTALL_RC=""
ADMIN_CONSOLE_RC=""
ROLES_RC=""
MODULE_RC=""
RESULT="$STATE_DIR/result.json"
STATE_FILE=""
FAILED=0
REBOOTING=0
REBOOT_STATUS=""
REBOOT_REASON=""

section() { echo; echo "===== IIAB_DEPLOY: $* ====="; }

fail() {
    FAILED=1
    echo "ERROR: $*"
}

write_result() {
    STATUS="$1"
    FINISHED=$(date -Is)
    export START STATUS FINISHED PR_REPO PR_NUMBER PR_NUMBERS PR_TITLE PR_URL PR_URLS
    export PR_REF PR_REFS PR_HEAD_SHA PR_HEAD_SHAS
    export PROFILE HOSTNAME ROLES ROLES_AUTO ROLES_OVERRIDE ADMIN_CONSOLE
    export ADMIN_CONSOLE_REF ADMIN_CONSOLE_REFS INSTALL_RC
    export ADMIN_CONSOLE_RC
    export ROLES_RC MODULE_RC LOG FAILED STATE_FILE
    export REBOOT_STATUS REBOOT_REASON
    python3 - "$RESULT" <<'PY' || true
import json, os, sys

def as_int(name):
    value = os.environ.get(name, "").strip()
    try:
        return int(value)
    except ValueError:
        return None

def as_json(name, default):
    try:
        return json.loads(os.environ.get(name, ""))
    except (TypeError, json.JSONDecodeError):
        return default

data = {
    "status": os.environ.get("STATUS"),
    "started": os.environ.get("START", ""),
    "finished": os.environ.get("FINISHED", ""),
    "pr_repo": os.environ.get("PR_REPO"),
    "pr_number": os.environ.get("PR_NUMBER"),
    "pr_numbers": as_json("PR_NUMBERS", []),
    "pr_title": os.environ.get("PR_TITLE"),
    "pr_url": os.environ.get("PR_URL"),
    "pr_urls": as_json("PR_URLS", []),
    "pr_ref": os.environ.get("PR_REF"),
    "pr_sha": os.environ.get("PR_HEAD_SHA"),
    "profile": os.environ.get("PROFILE"),
    "hostname": os.environ.get("HOSTNAME"),
    "roles": os.environ.get("ROLES", "").split(),
    "roles_auto": os.environ.get("ROLES_AUTO", "").split(),
    "roles_override": os.environ.get("ROLES_OVERRIDE") == "1",
    "admin_console": os.environ.get("ADMIN_CONSOLE", "1") == "1",
    "admin_console_ref": os.environ.get("ADMIN_CONSOLE_REF", ""),
    "admin_console_refs": os.environ.get("ADMIN_CONSOLE_REFS", "").split(),
    "install_rc": as_int("INSTALL_RC"),
    "admin_console_rc": as_int("ADMIN_CONSOLE_RC"),
    "roles_rc": as_int("ROLES_RC"),
    "module_tests_rc": as_int("MODULE_RC"),
    "log": os.environ.get("LOG"),
    "state_file": os.environ.get("STATE_FILE", ""),
    "reboot": os.environ.get("REBOOT_STATUS", ""),
    "reboot_reason": os.environ.get("REBOOT_REASON", ""),
}
with open(sys.argv[1], "w") as fh:
    json.dump(data, fh, indent=2, sort_keys=True)
PY
    sync
}

finish() {
    status="$1"
    write_result "$status"
    if [ "$status" = "success" ]; then
        : > "$STATE_DIR/done"
    else
        : > "$STATE_DIR/failed"
    fi
    sync
    echo "IIAB_DEPLOY_DONE status=$status"
}

on_exit() {
    rc=$?
    if [ ! -f "$STATE_DIR/done" ] && [ ! -f "$STATE_DIR/failed" ]; then
        finish failed
    fi
    # A reboot starts the periodic timers again; without one, do it here.
    # On failure the log stays on tty3, and Ctrl+Alt+F2 gives a login prompt.
    if [ "$REBOOTING" != "1" ]; then
        restore_periodic_timers
        if [ -f "$STATE_DIR/failed" ]; then
            echo
            echo "IIAB deploy failed. Log: $LOG"
            echo "Retry: rm -f $STATE_DIR/attempted $STATE_DIR/failed && systemctl start iiab-deploy-firstboot"
        fi
        login_hint
    fi
    # Report failure to systemd too: with RemainAfterExit=yes a failed deploy
    # must not leave the unit looking active/successful.
    if [ -f "$STATE_DIR/failed" ]; then
        exit 1
    fi
    exit "$rc"
}
trap on_exit EXIT

section "Starting IIAB deploy"
echo "PR:          $PR_URL"
if [ -n "${PR_NUMBERS:-}" ] && [[ "$PR_NUMBERS" == *,* ]]; then
    echo "PRs:         $PR_NUMBERS"
fi
echo "Ref:         $PR_REF"
echo "Profile:     $PROFILE"
echo "Hostname:    $HOSTNAME"
echo "Roles:       ${ROLES:-<none>}"
echo "Auto roles:  ${ROLES_AUTO:-<none>}"
echo "Override:    $ROLES_OVERRIDE"
echo "Admin Console: $([ "${ADMIN_CONSOLE:-1}" = "1" ] && echo enabled || echo disabled)"
echo "Admin Console ref: ${ADMIN_CONSOLE_REF:-default branch}"
echo "Started:     $START"

export DEBIAN_FRONTEND=noninteractive
# apt-listchanges has no reader in a headless install.  Its pager frontend
# also makes it read changelogs and, on first boot, populate its database in
# the background (20s of CPU on a Pi 500).
export APT_LISTCHANGES_FRONTEND=none
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export HOME=/root

# systemd can hand over a locale that was never generated (Raspberry Pi OS
# puts en_GB.UTF-8 in the manager environment while only generating en_US).
# Python then fails in setlocale() and every Ansible command aborts with
# "could not initialize the preferred locale".  Fall back to a UTF-8 locale
# that exists.
current_locale="${LC_ALL:-${LC_CTYPE:-${LANG:-C}}}"
current_locale_norm=$(
    printf '%s' "$current_locale" | tr '[:upper:]' '[:lower:]' | tr -d '_-'
)
if ! locale -a 2>/dev/null | tr '[:upper:]' '[:lower:]' | tr -d '_-' |
    grep -qxF "$current_locale_norm"; then
    echo "WARNING: locale $current_locale is not generated; using C.UTF-8"
    export LANG=C.UTF-8
    export LC_ALL=C.UTF-8
fi

section "Waiting for the network"
for _ in $(seq 1 60); do
    getent hosts github.com >/dev/null 2>&1 && break
    sleep 5
done
if ! getent hosts github.com >/dev/null 2>&1; then
    echo "WARNING: github.com is not resolvable; the install may fail"
fi

# A fresh boot can start before NTP corrects a stale saved clock.  apt then
# rejects repository signatures that are "not live yet", so wait a few seconds
# for the clock to catch up before touching apt.  The payload timestamp is a
# lower bound taken from the clock at deploy time, when it was still correct.
clock_is_plausible() {
    now=$(date +%s)
    payload_ts=$(stat -c %Y "$0" 2>/dev/null || echo 0)
    if [ "$payload_ts" -gt 0 ] && [ "$now" -ge $((payload_ts - 300)) ]; then
        return 0
    fi
    [ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" = yes ]
}

section "Waiting for the clock"
for _ in $(seq 1 30); do
    clock_is_plausible && break
    sleep 1
done
if clock_is_plausible; then
    echo "Clock: $(date -Is)"
else
    echo "WARNING: clock is still behind; apt may reject repository signatures"
fi

# Timers whose last run is older than their schedule fire during boot.  A
# newly written image always has that problem, and their work (apt downloads,
# man-db, plocate, fstrim, e2scrub) competes with the install for CPU and the
# apt lock.  Stop the timers for this boot; they stay enabled for later boots.
section "Quieting periodic maintenance"
systemctl stop \
    apt-daily.timer apt-daily-upgrade.timer apt-listchanges.timer \
    man-db.timer plocate-updatedb.timer fstrim.timer e2scrub_all.timer \
    2>/dev/null || true
systemctl stop apt-listchanges.service 2>/dev/null || true

# dpkg's man-db trigger rebuilds the whole index whenever a package is
# installed.  The appliance does not use man pages, so make the trigger a
# no-op before anything installs a package.
if [ -e /var/lib/man-db/auto-update ]; then
    echo "Disabling man-db index rebuilds"
    rm -f /var/lib/man-db/auto-update
fi

if command -v cloud-init >/dev/null 2>&1; then
    timeout 300 cloud-init status --wait >/dev/null 2>&1 || true
fi

apt_get_update() {
    apt-get update -y && return 0
    echo "WARNING: apt-get update failed; retrying in 5s"
    sleep 5
    apt-get update -y
}

# The image already contains everything in this list.  Asking apt to reinstall
# it costs a full index update and a man-db rebuild (47s on a Pi 500), so only
# pass apt the packages that are actually missing.
BASE_PACKAGES="git curl ca-certificates python3 python3-pip tmux e2fsprogs cloud-guest-utils"
MISSING_PACKAGES=()
for pkg in $BASE_PACKAGES; do
    if ! dpkg-query -W -f='${Status}' "$pkg" 2>/dev/null |
        grep -q 'install ok installed'; then
        MISSING_PACKAGES+=("$pkg")
    fi
done

if [ "${#MISSING_PACKAGES[@]}" -eq 0 ]; then
    section "Base packages already installed"
else
    section "Installing base packages: ${MISSING_PACKAGES[*]}"
    apt_get_update || fail "apt-get update failed"
    apt-get install -y --no-install-recommends "${MISSING_PACKAGES[@]}" || \
        fail "some base packages could not be installed"
fi

# IIAB's RPi image build forces rpi-swap's Mechanism=swapfile, which puts all
# swap traffic on the SD card.  RasPiOS 13 defaults to zram+file, so restore
# the compressed-RAM half at a higher priority and leave the swapfile as
# overflow.  The size follows rpi-swap's Zram defaults (RamMultiplier=1,
# MaxSizeMiB=2048).  Skipped when zram is already active, so a stock RasPiOS 13
# image keeps rpi-swap's own sizing.
section "Enabling compressed-RAM swap (zram)"
ZRAM_DROPIN=/etc/systemd/zram-generator.conf.d/50-iiab-zram.conf
zram_swap_active() {
    swapon --show=NAME --noheadings 2>/dev/null | grep -qx '/dev/zram0'
}
if [ -f /etc/rpi/swap.conf ] && [ -f /usr/lib/systemd/zram-generator.conf ] &&
    ! zram_swap_active; then
    if [ ! -f "$ZRAM_DROPIN" ]; then
        echo "Adding zram0 at priority 200 in front of the IIAB swapfile"
        mkdir -p "$(dirname "$ZRAM_DROPIN")"
        cat <<'EOF' > "$ZRAM_DROPIN"
[zram0]
host-memory-limit=none
fs-type=swap
zram-size=min(ram, 2048)
compression-algorithm=zstd
swap-priority=200
EOF
    fi
    # Generators only rerun at boot.  Reload and start the swap unit so this
    # install gets zram too, without waiting for the post-install reboot.
    systemctl daemon-reload
    systemctl start dev-zram0.swap ||
        echo "WARNING: could not start zram0 now; it will start on the next boot"
fi

# An attachable read-only viewer over SSH, after tmux is installed.  The
# install itself stays in the systemd unit, so losing SSH never interrupts it.
if command -v tmux >/dev/null 2>&1; then
    tmux kill-session -t iiab-deploy 2>/dev/null || true
    tmux new-session -d -s iiab-deploy "tail -n +1 -F '$LOG'" 2>/dev/null || true
elif command -v screen >/dev/null 2>&1; then
    screen -dmS iiab-deploy tail -n +1 -F "$LOG" 2>/dev/null || true
elif command -v abduco >/dev/null 2>&1; then
    abduco -n iiab-deploy tail -n +1 -F "$LOG" 2>/dev/null || true
fi

section "Growing the root filesystem"
ROOT_SRC=$(findmnt -no SOURCE / 2>/dev/null || true)
if [ -n "$ROOT_SRC" ]; then
    DISK_NAME=$(lsblk -no PKNAME "$ROOT_SRC" 2>/dev/null | head -1 || true)
    PARTNUM=$(cat "/sys/class/block/$(basename "$ROOT_SRC")/partition" 2>/dev/null || true)
    if [ -n "$DISK_NAME" ] && [ -n "$PARTNUM" ]; then
        growpart "/dev/$DISK_NAME" "$PARTNUM" 2>/dev/null || true
        resize2fs "$ROOT_SRC" 2>/dev/null || true
    fi
fi
df -h / /var 2>/dev/null || true

if [ "$PROFILE" = "rpi" ] && [ "${RPI_UPGRADE:-0}" = "1" ]; then
    section "Raspberry Pi OS preparation"
    apt-get -y full-upgrade || fail "apt-get full-upgrade failed"
    apt-get -y remove 'libcamera*' || true
    apt-get -y autoremove || true
fi

section "Cloning $PR_REPO"
# A freshly imaged system has no Git identity, but merging more than one PR
# needs a committer for the merge commits.  Set one up front so both the IIAB
# and Admin Console merges below work.
git config --global user.name "iiab-deploy"
git config --global user.email "iiab-deploy@localhost"
rm -rf /opt/iiab/iiab
mkdir -p /opt/iiab
if ! git clone --progress "https://github.com/$PR_REPO.git" /opt/iiab/iiab; then
    fail "git clone failed"
    finish failed
    exit 1
fi
cd /opt/iiab/iiab || {
    fail "cannot cd to /opt/iiab/iiab"
    finish failed
    exit 1
}

read -r -a PR_REFS_LIST <<< "${PR_REFS:-$PR_REF}"
read -r -a PR_REF_HEADS_LIST <<< "${PR_REF_HEADS:-$PR_REF_HEAD}"
read -r -a PR_HEAD_SHAS_LIST <<< "${PR_HEAD_SHAS:-$PR_HEAD_SHA}"
if [ "${#PR_REFS_LIST[@]}" -eq 0 ]; then
    fail "no IIAB PR refs were supplied"
    finish failed
    exit 1
fi
for i in "${!PR_REFS_LIST[@]}"; do
    FETCHED=0
    for ref in "${PR_REFS_LIST[$i]}" \
        "${PR_REF_HEADS_LIST[$i]:-}" "${PR_HEAD_SHAS_LIST[$i]:-}"; do
        [ -n "$ref" ] || continue
        if git fetch --progress origin "$ref"; then
            FETCHED=1
            break
        fi
    done
    if [ "$FETCHED" != "1" ]; then
        fail "could not fetch any ref for IIAB PR ${PR_NUMBERS:-$PR_NUMBER}"
        finish failed
        exit 1
    fi
    if [ "$i" -eq 0 ]; then
        if ! git checkout --detach FETCH_HEAD; then
            fail "git checkout failed"
            finish failed
            exit 1
        fi
    elif ! git merge --no-edit --no-ff FETCH_HEAD; then
        fail "could not merge IIAB PR ${PR_NUMBERS:-$PR_NUMBER}"
        finish failed
        exit 1
    fi
done
git log -1 --oneline

section "Configuring local_vars.yml (tiny profile)"
mkdir -p /etc/iiab
cp vars/local_vars_tiny.yml /etc/iiab/local_vars.yml
sed -i "s|^iiab_hostname:.*|iiab_hostname: $HOSTNAME|" /etc/iiab/local_vars.yml
set_iiab_var() {
    key="$1"
    value="$2"
    if grep -qE "^${key}:" /etc/iiab/local_vars.yml; then
        sed -i -E "s|^${key}:.*|${key}: ${value}|" /etc/iiab/local_vars.yml
    else
        echo "${key}: ${value}" >> /etc/iiab/local_vars.yml
    fi
}
if [ "${ADMIN_CONSOLE:-1}" = "1" ]; then
    set_iiab_var admin_console_install True
    set_iiab_var admin_console_enabled True
else
    set_iiab_var admin_console_install False
    set_iiab_var admin_console_enabled False
fi
if [ "$PROFILE" = "rpi" ]; then
    if grep -qE '^rpi_image:' /etc/iiab/local_vars.yml; then
        sed -i -E 's|^rpi_image:.*|rpi_image: True|' /etc/iiab/local_vars.yml
    else
        echo 'rpi_image: True' >> /etc/iiab/local_vars.yml
    fi
fi
if [ -n "${PIN_IP:-}" ]; then
    sed -i "s|^wan_ip:.*|wan_ip: $PIN_IP|" /etc/iiab/local_vars.yml
    [ -n "${PIN_NETMASK:-}" ] && sed -i "s|^wan_netmask:.*|wan_netmask: $PIN_NETMASK|" /etc/iiab/local_vars.yml
    [ -n "${PIN_GATEWAY:-}" ] && sed -i "s|^wan_gateway:.*|wan_gateway: $PIN_GATEWAY|" /etc/iiab/local_vars.yml
    [ -n "${PIN_DNS:-}" ] && sed -i "s|^wan_nameserver:.*|wan_nameserver: $PIN_DNS|" /etc/iiab/local_vars.yml
    echo "Pinned IIAB WAN address: $PIN_IP $PIN_NETMASK via ${PIN_GATEWAY:-?}"
fi
grep -E '^(iiab_hostname|admin_console_install|admin_console_enabled|wan_ip|wan_netmask|wan_gateway):' /etc/iiab/local_vars.yml || true

ansible_version_ready() {
    required=$(
        sed -n 's/^GOOD_VER=\([^[:space:]]*\).*/\1/p' scripts/ansible 2>/dev/null |
            head -1
    )
    [ -n "$required" ] || return 1
    current=$(ansible --version 2>/dev/null |
        sed -n '1s/.*\[core \([0-9][0-9.]*\)\].*/\1/p')
    [ -n "$current" ] || return 1
    [ "$(printf '%s\n%s\n' "$required" "$current" | sort -V | head -1)" = "$required" ]
}

ansible_collections_ready() {
    [ -f collections.yml ] || return 1
    installed=$(ansible-galaxy collection list 2>/dev/null) || return 1
    while IFS= read -r name; do
        [ -n "$name" ] || continue
        printf '%s\n' "$installed" | grep -qF "$name" || return 1
    done < <(
        sed -n 's/^[[:space:]]*-[[:space:]]*name:[[:space:]]*\([^[:space:]#]*\).*/\1/p' \
            collections.yml
    )
}

# The IIAB images already ship a suitable Ansible and the collections it
# needs.  scripts/ansible still runs apt, rewrites the venv, and downloads all
# collections again with --force-with-deps, which took 90s here.  Skip it when
# the installed version and every collection in collections.yml are present.
if command -v ansible-playbook >/dev/null 2>&1 &&
    ansible_version_ready && ansible_collections_ready; then
    section "Ansible and required collections already installed"
else
    section "Installing Ansible"
    if ! scripts/ansible; then
        if command -v ansible-playbook >/dev/null 2>&1; then
            echo "WARNING: scripts/ansible failed but ansible-playbook exists; continuing"
        else
            fail "scripts/ansible failed"
            finish failed
            exit 1
        fi
    fi
fi

section "Running iiab-install $IIAB_INSTALL_ARGS"
# shellcheck disable=SC2086  # IIAB_INSTALL_ARGS is a deliberate argument list
./iiab-install $IIAB_INSTALL_ARGS
INSTALL_RC=$?
echo "iiab-install exit code: $INSTALL_RC"
if [ "$INSTALL_RC" -ne 0 ]; then
    fail "iiab-install failed"
fi

if [ -n "$(printf '%s' "${ROLES:-}" | tr -d '[:space:]')" ]; then
    section "Running changed roles: $ROLES"
    for role in $ROLES; do
        case "$role" in
            [0-9]-*) continue ;;
        esac
        case "$role" in
            iiab-admin) var=iiab_admin ;;
            calibre-web) var=calibreweb ;;
            osm-vector-maps) var=osm_vector_maps ;;
            *) var=$(printf '%s' "$role" | tr '-' '_') ;;
        esac
        for suffix in install enabled; do
            key="${var}_${suffix}"
            if grep -qE "^${key}:" /etc/iiab/local_vars.yml; then
                sed -i -E "s|^${key}:.*|${key}: True|" /etc/iiab/local_vars.yml
            else
                echo "${key}: True" >> /etc/iiab/local_vars.yml
            fi
        done
    done

    export ANSIBLE_LOG_PATH="$LOG_DIR/ansible-roles.log"
    # runrole-base.yml already starts with 0-init, so do not append it again.
    RUN_ROLES=()
    for role in $ROLES; do
        [ "$role" = "0-init" ] && continue
        RUN_ROLES+=("$role")
    done
    # Current IIAB provides ./runrole (which accepts several roles, applies
    # local_vars.yml, and tracks state).  Images from before "simplify
    # runroles" only ship runroles-base.yml, so keep that as a fallback.
    # --add is needed for stage roles (7-edu-apps, 9-local-addons, ...) and any
    # role whose install prefix is not in local_vars.yml. Newer runrole persists
    # <prefix>_install by default; older runrole applies it for this run only.
    # The loop above already writes both <prefix>_install and <prefix>_enabled,
    # so either behavior keeps the desired state and starts the service.
    if [ "${#RUN_ROLES[@]}" -eq 0 ] && [ -f runrole-base.yml ]; then
        ansible-playbook -i ansible_hosts runrole-base.yml --connection=local
        ROLES_RC=$?
    elif [ -x ./runrole ] && [ -f runrole-base.yml ]; then
        ./runrole --yes --add "${RUN_ROLES[@]}"
        ROLES_RC=$?
    elif [ -f runroles-base.yml ]; then
        TMP_PLAY=/opt/iiab/iiab/iiab-deploy-runroles.yml
        cp runroles-base.yml "$TMP_PLAY" || \
            fail "could not copy runroles-base.yml"
        for role in "${RUN_ROLES[@]}"; do
            printf '    - { role: %s }\n' "$role" >> "$TMP_PLAY"
        done
        ansible-playbook -i ansible_hosts "$TMP_PLAY" --connection=local
        ROLES_RC=$?
        rm -f "$TMP_PLAY"
    else
        ROLES_RC=1
        fail "neither ./runrole nor runroles-base.yml exists"
    fi
    echo "changed-role exit code: $ROLES_RC"
    [ "$ROLES_RC" -eq 0 ] || fail "changed roles failed"
fi

if [ "${RUN_MODULE_TESTS:-0}" = "1" ] && [ -f modules/tests/get_curl.yml ]; then
    section "Running changed module tests"
    ANSIBLE_LIBRARY=modules ansible-playbook -i localhost, modules/tests/get_curl.yml
    MODULE_RC=$?
    echo "module test exit code: $MODULE_RC"
    [ "$MODULE_RC" -eq 0 ] || fail "module tests failed"
fi

if [ "${ADMIN_CONSOLE:-1}" = "1" ]; then
    section "Installing IIAB Admin Console"
    rm -rf /opt/iiab/iiab-admin-console
    if git clone --progress \
        "https://github.com/iiab/iiab-admin-console.git" \
        /opt/iiab/iiab-admin-console; then
        ADMIN_CONSOLE_RC=0
        read -r -a ADMIN_CONSOLE_REFS_LIST <<< \
            "${ADMIN_CONSOLE_REFS:-${ADMIN_CONSOLE_REF:-}}"
        ADMIN_CONSOLE_FETCH_ARGS=()
        if [ "${#ADMIN_CONSOLE_REFS_LIST[@]}" -eq 1 ]; then
            ADMIN_CONSOLE_FETCH_ARGS=(--depth=1)
        fi
        for i in "${!ADMIN_CONSOLE_REFS_LIST[@]}"; do
            if ! git -C /opt/iiab/iiab-admin-console fetch \
                "${ADMIN_CONSOLE_FETCH_ARGS[@]}" origin \
                "${ADMIN_CONSOLE_REFS_LIST[$i]}"; then
                ADMIN_CONSOLE_RC=1
                fail "could not fetch Admin Console ref ${ADMIN_CONSOLE_REFS_LIST[$i]}"
                break
            fi
            if [ "$i" -eq 0 ]; then
                if ! git -C /opt/iiab/iiab-admin-console checkout --detach \
                    FETCH_HEAD; then
                    ADMIN_CONSOLE_RC=1
                    fail "could not checkout Admin Console PR"
                    break
                fi
            elif ! git -C /opt/iiab/iiab-admin-console merge \
                --no-edit --no-ff FETCH_HEAD; then
                ADMIN_CONSOLE_RC=1
                fail "could not merge Admin Console PRs"
                break
            fi
        done
        if [ "$ADMIN_CONSOLE_RC" -eq 0 ]; then
            if cd /opt/iiab/iiab-admin-console && ./install; then
                :
            else
                ADMIN_CONSOLE_RC=$?
                fail "iiab-admin-console install failed"
            fi
        fi
    else
        ADMIN_CONSOLE_RC=$?
        fail "git clone of iiab-admin-console failed"
    fi
    cd /opt/iiab/iiab || {
        fail "cannot return to /opt/iiab/iiab"
        finish failed
        exit 1
    }
fi

# Record the final state for inspection.  Expected-state comparison belongs to
# CI's image builds: they start from a known profile, while a deploy layers the
# tiny profile on top of whatever image the target booted, so the base image's
# already-installed apps (which IIAB cannot uninstall) would look like a diff.
section "Recording IIAB state"
if [ -f /etc/iiab/iiab_state.yml ]; then
    cp /etc/iiab/iiab_state.yml "$LOG_DIR/state.yml"
    STATE_FILE="$LOG_DIR/state.yml"
    echo "State file: $STATE_FILE"
fi

section "IIAB summary"
if command -v iiab-summary >/dev/null 2>&1; then
    iiab-summary || true
fi

if [ "$FAILED" -ne 0 ]; then
    finish failed
else
    # Let the firmware check settle its top-level links before comparing, so a
    # link it changes asynchronously is still attributed to this install.
    systemctl start iiab-check-firmware.service 2>/dev/null || true
    snapshot_firmware_links "$FIRMWARE_LINKS_AFTER"
    reboot_reason() {
        if [ -f /run/reboot-required ] || [ -f /var/run/reboot-required ]; then
            echo "/run/reboot-required"
            return 0
        fi
        if ! cmp -s "$FIRMWARE_LINKS_BEFORE" "$FIRMWARE_LINKS_AFTER"; then
            echo "Wi-Fi firmware links changed"
            return 0
        fi
        if grep -q '^HOSTAPD_ENABLED=True' /etc/iiab/iiab.env 2>/dev/null &&
            ! systemctl is-active --quiet hostapd; then
            echo "hostapd (Wi-Fi hotspot) is not active"
            return 0
        fi
        return 1
    }

    case "${INSTALL_REBOOT:-auto}" in
        always)
            REBOOT_STATUS="rebooting"
            REBOOT_REASON="--reboot=always"
            ;;
        never)
            if reason=$(reboot_reason); then
                REBOOT_STATUS="skipped"
                REBOOT_REASON="$reason"
                echo "Reboot recommended ($reason), but --reboot=never was requested"
            else
                REBOOT_STATUS="not-needed"
            fi
            ;;
        *)
            if reason=$(reboot_reason); then
                REBOOT_STATUS="rebooting"
                REBOOT_REASON="$reason"
            else
                REBOOT_STATUS="not-needed"
            fi
            ;;
    esac

    finish success
    if [ "$REBOOT_STATUS" = "rebooting" ]; then
        echo "Rebooting to activate changes: $REBOOT_REASON"
        if command -v systemctl >/dev/null 2>&1; then
            if systemctl reboot; then
                REBOOTING=1
            else
                echo "WARNING: automatic reboot failed; reboot the target manually"
                REBOOT_STATUS="failed"
            fi
        elif reboot; then
            REBOOTING=1
        else
            echo "WARNING: automatic reboot failed; reboot the target manually"
            REBOOT_STATUS="failed"
        fi
    else
        echo "No reboot required; leaving the installed services running."
        restore_console_logins
    fi
fi
