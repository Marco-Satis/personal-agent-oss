#!/bin/sh
# The hardened mail worker (README, "Hardened mail worker"): the worker runs as its own system user from a
# root-owned copy, with the mail config and the send code's secret under /etc. systemd starts it once per connection to
# its socket (/run/personal-agent-mail/worker.sock, only your user may connect), so neither serve nor the CLI
# needs sudo. Run it from the repository with sudo, from your own user (SUDO_USER is the user that may connect):
#
#   sudo scripts/install_mail_worker.sh install       system user, directories, root-owned copy, systemd units
#   sudo scripts/install_mail_worker.sh config FILE   check the mail config and copy it to /etc (FILE stays until you
#                                                     delete it, the version before is kept as pa_mail.json.old)
#   sudo scripts/install_mail_worker.sh set-code      set up the send code (TOTP) in your authenticator app
#   sudo scripts/install_mail_worker.sh unlock        allow sending again after too many wrong send codes (else after 24 h)
#   sudo scripts/install_mail_worker.sh check         show what is in place, change nothing
#   sudo scripts/install_mail_worker.sh remove        stop the service, remove units and copy (keeps config and user)
#   scripts/install_mail_worker.sh names              print every name and path this run would use (no root needed)
#
# A further instance on the same host (PA_INSTANCE=<name> for its serve) gets its own user, directories, socket
# and units: put `--instance NAME` before every command. Do not rely on a PA_INSTANCE of your shell: sudo drops it,
# and the command would act on the first instance. Every command prints the instance it acts on. Without --instance
# everything is as before. The names come from the instance name only (pa-mail-NAME, /etc/personal-agent-NAME, ...),
# this script never touches the units, files or user of another instance.
#
#   sudo scripts/install_mail_worker.sh --instance studio install
#
# Run `install` again after every update of the mail modules: the running worker is always the copy.
set -eu
umask 077
LC_ALL=C
export LC_ALL

WORKER_USER=pa-mail
OPT=/opt/personal-agent
PKG="$OPT/personal_agent"
ETC=/etc/personal-agent
STATE=/var/lib/personal-agent-mail
UNITS=/etc/systemd/system
SOCKET_UNIT=personal-agent-mail.socket
SERVICE_UNIT=personal-agent-mail@.service
SOCKET=/run/personal-agent-mail/worker.sock
OLD_SUDOERS=/etc/sudoers.d/personal-agent-mail
PY=/usr/bin/python3
MODULES="__init__.py mail_worker.py mailconfig.py mailparse.py textsafe.py"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$REPO/src/personal_agent"
CALLER="${SUDO_USER:-}"
LABEL=""

die() {
    echo "install_mail_worker: $*" >&2
    exit 1
}

INSTANCE="${PA_INSTANCE:-}"
if [ "${1:-}" = "--instance" ]; then
    [ $# -ge 2 ] || die "usage: --instance NAME COMMAND"
    INSTANCE="$2"
    shift 2
fi
# The same rule as mailconfig.INSTANCE_RE: 1-24 of a-z 0-9 -, starts with a letter, no trailing hyphen.
case "$INSTANCE" in
    "") ;;
    *[!a-z0-9-]*|[!a-z]*|*-) die "the instance name must be lowercase letters, digits and hyphens, start with a letter and not end with a hyphen" ;;
    *) [ "${#INSTANCE}" -le 24 ] || die "the instance name has at most 24 characters" ;;
esac
if [ -n "$INSTANCE" ]; then
    # Every name only appends -NAME to the fixed prefix (mailconfig.worker_paths derives the same).
    WORKER_USER="$WORKER_USER-$INSTANCE"
    OPT="$OPT-$INSTANCE"
    PKG="$OPT/personal_agent"
    ETC="$ETC-$INSTANCE"
    STATE="$STATE-$INSTANCE"
    SOCKET_UNIT="personal-agent-mail-$INSTANCE.socket"
    SERVICE_UNIT="personal-agent-mail-$INSTANCE@.service"
    SOCKET="/run/personal-agent-mail-$INSTANCE/worker.sock"
    OLD_SUDOERS=  # the sudo rule of the first version belongs to the first instance only
    LABEL=" ($INSTANCE)"
fi

need_root() {
    [ "$(id -u)" -eq 0 ] || die "run it with sudo"
}

need_user() {
    id -u "$WORKER_USER" >/dev/null 2>&1 || die "the user $WORKER_USER does not exist: run install first"
}

need_caller() {
    [ -n "$CALLER" ] && [ "$CALLER" != root ] || die "run it with sudo from your own user, not as root"
}

source_is_committed() {
    # The copy runs as root's trust anchor: only committed module files are installed.
    need_caller
    for m in $MODULES; do
        [ -f "$SRC/$m" ] && [ ! -L "$SRC/$m" ] || die "missing $SRC/$m"
    done
    changed="$(cd "$REPO" && sudo -u "$CALLER" git status --porcelain -- $(for m in $MODULES; do printf 'src/personal_agent/%s ' "$m"; done))" \
        || die "git status failed in $REPO"
    [ -z "$changed" ] || die "uncommitted changes in the mail modules: commit them first ($changed)"
    commit="$(cd "$REPO" && sudo -u "$CALLER" git rev-parse --short HEAD)"
}

write_units() {
    # $1: the uid of the one user that may connect (socket owner and the worker's SO_PEERCRED check)
    cat >"$UNITS/$SOCKET_UNIT.new" <<EOF
# personal-agent: one mail worker per connection, only $CALLER may connect (written by install_mail_worker.sh)
[Unit]
Description=personal-agent mail worker socket$LABEL

[Socket]
ListenStream=$SOCKET
Accept=yes
SocketUser=$CALLER
SocketMode=0600
DirectoryMode=0755
MaxConnections=8

[Install]
WantedBy=sockets.target
EOF
    cat >"$UNITS/$SERVICE_UNIT.new" <<EOF
# personal-agent: the mail worker for one request, as $WORKER_USER (written by install_mail_worker.sh)
[Unit]
Description=personal-agent mail worker (one request)$LABEL
CollectMode=inactive-or-failed

[Service]
Type=simple
User=$WORKER_USER
Group=$WORKER_USER
ExecStart=$PY -I -S $PKG/mail_worker.py
StandardInput=socket
StandardOutput=socket
StandardError=null
Environment=PA_MAIL_PEER_UID=$1
RuntimeMaxSec=210
LogLevelMax=warning
UMask=0077
LimitCORE=0
TasksMax=16
MemoryMax=512M
NoNewPrivileges=yes
CapabilityBoundingSet=
AmbientCapabilities=
ProtectSystem=strict
ReadWritePaths=$STATE
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
ProtectProc=invisible
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK
RestrictNamespaces=yes
RestrictRealtime=yes
RestrictSUIDSGID=yes
LockPersonality=yes
RemoveIPC=yes
SystemCallArchitectures=native
SystemCallFilter=@system-service
SystemCallErrorNumber=EPERM
EOF
    if [ -n "$INSTANCE" ]; then  # the worker picks its own user, config and state from this (mail_worker.INSTANCE_ENV)
        echo "Environment=PA_INSTANCE=$INSTANCE" >>"$UNITS/$SERVICE_UNIT.new"
    fi
    chmod 0644 "$UNITS/$SOCKET_UNIT.new" "$UNITS/$SERVICE_UNIT.new"
    mv "$UNITS/$SOCKET_UNIT.new" "$UNITS/$SOCKET_UNIT"
    mv "$UNITS/$SERVICE_UNIT.new" "$UNITS/$SERVICE_UNIT"
}

cmd_install() {
    need_root
    source_is_committed
    command -v systemctl >/dev/null 2>&1 || die "systemctl is missing: the worker service needs systemd"
    caller_uid="$(id -u "$CALLER")" || die "unknown user $CALLER"
    if ! id -u "$WORKER_USER" >/dev/null 2>&1; then
        useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$WORKER_USER"
        echo "created the system user $WORKER_USER"
    fi
    install -d -o root -g root -m 0755 "$OPT" "$ETC"
    install -d -o "$WORKER_USER" -g "$WORKER_USER" -m 0700 "$STATE"
    tmp="$OPT/.personal_agent.new"
    rm -rf "$tmp" "$OPT/.personal_agent.old"
    install -d -o root -g root -m 0755 "$tmp"
    for m in $MODULES; do
        install -o root -g root -m 0644 "$SRC/$m" "$tmp/$m"
    done
    (umask 022 && "$PY" -I -S -m compileall -q "$tmp" >/dev/null)
    if [ -d "$PKG" ]; then
        mv "$PKG" "$OPT/.personal_agent.old"
    fi
    mv "$tmp" "$PKG"
    rm -rf "$OPT/.personal_agent.old"
    write_units "$caller_uid"
    rm -f "$OLD_SUDOERS"  # the sudo rule of the first hardened version is no longer used
    systemctl daemon-reload
    systemctl enable "$SOCKET_UNIT" >/dev/null 2>&1
    systemctl restart "$SOCKET_UNIT"
    echo "installed the mail worker from commit $commit to $PKG; $SOCKET_UNIT listens on $SOCKET for $CALLER"
}

check_config() {
    # Judged by the parser of the installed, root-owned copy: what it refuses, the worker would refuse on every
    # call. Its messages name keys, never values.
    "$PY" -I -S -B -c '
import sys
sys.path.append(sys.argv[1])
from personal_agent.mailconfig import MailConfigError, parse_connector_config
try:
    with open(sys.argv[2], "rb") as handle:
        parse_connector_config(handle.read())
except (MailConfigError, OSError) as exc:
    sys.exit(f"install_mail_worker: {exc}")
' "$OPT" "$1"
}

cmd_config() {
    need_root
    need_user
    file="${1:-}"
    [ -n "$file" ] || die "usage: config FILE"
    [ -f "$file" ] && [ ! -L "$file" ] || die "$file is not a regular file"
    [ -f "$PKG/mailconfig.py" ] || die "run install first"
    install -d -o root -g root -m 0755 "$ETC"
    install -o "$WORKER_USER" -g "$WORKER_USER" -m 0600 "$file" "$ETC/pa_mail.json.new"
    if ! check_config "$ETC/pa_mail.json.new"; then  # the copy is checked, so nothing can change in between
        rm -f "$ETC/pa_mail.json.new"
        die "$file was not copied, the mail config in use is unchanged"
    fi
    if [ -f "$ETC/pa_mail.json" ]; then
        install -o "$WORKER_USER" -g "$WORKER_USER" -m 0600 "$ETC/pa_mail.json" "$ETC/pa_mail.json.old"
        echo "kept the version before as $ETC/pa_mail.json.old; it holds passwords too, delete it once mail works"
    fi
    mv "$ETC/pa_mail.json.new" "$ETC/pa_mail.json"
    echo "copied to $ETC/pa_mail.json (owner $WORKER_USER, 0600); delete $file yourself once mail works"
}

cmd_set_code() {
    need_root
    need_user
    [ -f "$PKG/mail_worker.py" ] || die "run install first"
    # root runs only the root-owned copy, never a file from the repository; the key goes to the terminal,
    # the record (with the secret) only into the file
    record="$("$PY" -I -S "$PKG/mail_worker.py" new-code)" || die "no send code was set up"
    printf '%s\n' "$record" >"$ETC/send-code.new"
    chown "$WORKER_USER:$WORKER_USER" "$ETC/send-code.new"
    chmod 0600 "$ETC/send-code.new"
    mv "$ETC/send-code.new" "$ETC/send-code"
    rm -f "$STATE/send-code-state" "$ETC/send-pin" "$STATE/send-pin-fails"
    echo "send code set up; the count of wrong codes is reset"
}

cmd_unlock() {
    need_root
    rm -f "$STATE/send-code-state"
    echo "sending is unlocked (the count of wrong send codes is reset)"
}

cmd_check() {
    need_root
    status=0
    if id -u "$WORKER_USER" >/dev/null 2>&1; then echo "ok    user $WORKER_USER"; else echo "MISS  user $WORKER_USER"; status=1; fi
    for path in "$PKG/mail_worker.py" "$ETC/pa_mail.json" "$ETC/send-code" "$UNITS/$SOCKET_UNIT" "$UNITS/$SERVICE_UNIT"; do
        if [ -f "$path" ]; then echo "ok    $(ls -l "$path" | awk '{print $1, $3, $4}') $path"; else echo "MISS  $path"; status=1; fi
    done
    [ -d "$STATE" ] && echo "ok    $(ls -ld "$STATE" | awk '{print $1, $3, $4}') $STATE" || { echo "MISS  $STATE"; status=1; }
    if [ -f "$STATE/send-code-state" ]; then echo "info  wrong send codes counted at the last attempt: $(cut -d' ' -f1 "$STATE/send-code-state")"; fi
    for m in $MODULES; do
        if [ -f "$PKG/$m" ] && ! cmp -s "$SRC/$m" "$PKG/$m"; then echo "OLD   $PKG/$m differs from the repository: run install"; status=1; fi
    done
    if systemctl is-active --quiet "$SOCKET_UNIT"; then echo "ok    $SOCKET_UNIT is active"; else echo "MISS  $SOCKET_UNIT is not active"; status=1; fi
    if [ -S "$SOCKET" ]; then echo "ok    $(ls -l "$SOCKET" | awk '{print $1, $3, $4}') $SOCKET"; else echo "MISS  $SOCKET"; status=1; fi
    if [ -e "$OLD_SUDOERS" ]; then echo "OLD   $OLD_SUDOERS is left from the sudo version: run install"; status=1; fi
    if [ "$status" -eq 0 ] && [ -n "$CALLER" ] && [ "$CALLER" != root ]; then
        # one describe over the socket, as the user that may connect: account names and switches, no password.
        # An answer without "ok": true (a broken mail config, for example) is a failed check.
        sudo -u "$CALLER" "$PY" -I -S -c '
import json, socket, sys
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(30)
s.connect(sys.argv[1])
s.sendall(b"{\"protocol\": 1, \"command\": \"describe\", \"deadline_s\": 10}")
s.shutdown(socket.SHUT_WR)
out = b""
while True:
    chunk = s.recv(65536)
    if not chunk:
        break
    out += chunk
print(out.decode("ascii", "replace") or "no answer from the worker")
try:
    answer = json.loads(out)
except ValueError:
    answer = None
sys.exit(0 if isinstance(answer, dict) and answer.get("ok") is True else 1)
' "$SOCKET" || { echo "FAIL  the worker did not answer with ok"; status=1; }
    fi
    return "$status"
}

cmd_remove() {
    need_root
    systemctl disable --now "$SOCKET_UNIT" >/dev/null 2>&1 || true
    rm -f "$UNITS/$SOCKET_UNIT" "$UNITS/$SERVICE_UNIT" "$UNITS/$SOCKET_UNIT.new" "$UNITS/$SERVICE_UNIT.new" "$OLD_SUDOERS"
    systemctl daemon-reload
    rm -rf "$PKG" "$OPT/.personal_agent.new" "$OPT/.personal_agent.old"
    echo "removed the worker service and $PKG; kept $ETC, $STATE and the user $WORKER_USER"
}

cmd_names() {
    for name in INSTANCE WORKER_USER OPT PKG ETC STATE SOCKET SOCKET_UNIT SERVICE_UNIT; do
        eval "printf '%s=%s\\n' $name \"\$$name\""
    done
}

case "${1:-}" in
    install|config|set-code|unlock|check|remove)
        echo "instance: ${INSTANCE:-the first one (no --instance given)}, user $WORKER_USER, config in $ETC" ;;
esac
case "${1:-}" in
    names) cmd_names ;;
    install) cmd_install ;;
    config) shift; cmd_config "$@" ;;
    set-code) cmd_set_code ;;
    unlock) cmd_unlock ;;
    check) cmd_check ;;
    remove) cmd_remove ;;
    *) die "usage: sudo $0 [--instance NAME] install|config FILE|set-code|unlock|check|remove|names" ;;
esac
