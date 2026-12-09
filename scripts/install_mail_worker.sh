#!/bin/sh
# The hardened mail worker (README, "Hardened mail worker"): the worker runs as its own system user, started
# through sudo from a root-owned copy, with the mail config and the send PIN under /etc. Run it from the
# repository with sudo, from your own user (SUDO_USER is the user that may start the worker):
#
#   sudo scripts/install_mail_worker.sh install       system user, directories, root-owned copy, sudo rule
#   sudo scripts/install_mail_worker.sh config FILE   copy the mail config to /etc (FILE stays until you delete it)
#   sudo scripts/install_mail_worker.sh set-pin       set or change the send PIN (asked twice, never shown)
#   sudo scripts/install_mail_worker.sh unlock        allow sending again after five wrong send PINs
#   sudo scripts/install_mail_worker.sh check         show what is in place, change nothing
#   sudo scripts/install_mail_worker.sh remove        remove the sudo rule and the copy (keeps config and user)
#
# Run `install` again after every update of the mail modules: the running worker is always the copy.
set -eu
umask 077

WORKER_USER=pa-mail
OPT=/opt/personal-agent
PKG="$OPT/personal_agent"
ETC=/etc/personal-agent
STATE=/var/lib/personal-agent-mail
SUDOERS=/etc/sudoers.d/personal-agent-mail
PY=/usr/bin/python3
MODULES="__init__.py mail_worker.py mailconfig.py mailparse.py textsafe.py"
REPO="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$REPO/src/personal_agent"
CALLER="${SUDO_USER:-}"

die() {
    echo "install_mail_worker: $*" >&2
    exit 1
}

need_root() {
    [ "$(id -u)" -eq 0 ] || die "run it with sudo"
}

need_user() {
    id -u "$WORKER_USER" >/dev/null 2>&1 || die "the user $WORKER_USER does not exist: run install first"
}

source_is_committed() {
    # The copy runs as root's trust anchor: only committed module files are installed.
    [ -n "$CALLER" ] && [ "$CALLER" != root ] || die "run it with sudo from your own user, not as root"
    for m in $MODULES; do
        [ -f "$SRC/$m" ] && [ ! -L "$SRC/$m" ] || die "missing $SRC/$m"
    done
    changed="$(cd "$REPO" && sudo -u "$CALLER" git status --porcelain -- $(for m in $MODULES; do printf 'src/personal_agent/%s ' "$m"; done))" \
        || die "git status failed in $REPO"
    [ -z "$changed" ] || die "uncommitted changes in the mail modules: commit them first ($changed)"
    commit="$(cd "$REPO" && sudo -u "$CALLER" git rev-parse --short HEAD)"
}

cmd_install() {
    need_root
    source_is_committed
    command -v visudo >/dev/null 2>&1 || die "visudo is missing"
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
    # sudo ignores files in sudoers.d whose name contains a dot: the .new file is never active
    {
        echo "# personal-agent: $CALLER may start the mail worker as $WORKER_USER (exactly this command, no arguments)"
        echo "$CALLER ALL=($WORKER_USER) NOPASSWD: $PY -I -S $PKG/mail_worker.py"
    } >"$SUDOERS.new"
    chmod 0440 "$SUDOERS.new"
    if ! visudo -cf "$SUDOERS.new" >/dev/null; then
        rm -f "$SUDOERS.new"
        die "the sudo rule did not pass visudo -c; nothing changed in sudoers.d"
    fi
    mv "$SUDOERS.new" "$SUDOERS"
    echo "installed the mail worker from commit $commit to $PKG; sudo rule in $SUDOERS"
}

cmd_config() {
    need_root
    need_user
    file="${1:-}"
    [ -n "$file" ] || die "usage: config FILE"
    [ -f "$file" ] && [ ! -L "$file" ] || die "$file is not a regular file"
    install -d -o root -g root -m 0755 "$ETC"
    install -o "$WORKER_USER" -g "$WORKER_USER" -m 0600 "$file" "$ETC/pa_mail.json.new"
    mv "$ETC/pa_mail.json.new" "$ETC/pa_mail.json"
    echo "copied to $ETC/pa_mail.json (owner $WORKER_USER, 0600); delete $file yourself once mail works"
}

cmd_set_pin() {
    need_root
    need_user
    [ -f "$PKG/mail_worker.py" ] || die "run install first"
    # root runs only the root-owned copy, never a file from the repository
    record="$("$PY" -I -S "$PKG/mail_worker.py" hash-pin)" || die "no PIN was set"
    printf '%s\n' "$record" >"$ETC/send-pin.new"
    chown "$WORKER_USER:$WORKER_USER" "$ETC/send-pin.new"
    chmod 0600 "$ETC/send-pin.new"
    mv "$ETC/send-pin.new" "$ETC/send-pin"
    rm -f "$STATE/send-pin-fails"
    echo "send PIN set; the count of wrong PINs is reset"
}

cmd_unlock() {
    need_root
    rm -f "$STATE/send-pin-fails"
    echo "sending is unlocked (the count of wrong PINs is reset)"
}

cmd_check() {
    need_root
    status=0
    if id -u "$WORKER_USER" >/dev/null 2>&1; then echo "ok    user $WORKER_USER"; else echo "MISS  user $WORKER_USER"; status=1; fi
    for path in "$PKG/mail_worker.py" "$ETC/pa_mail.json" "$ETC/send-pin" "$SUDOERS"; do
        if [ -f "$path" ]; then echo "ok    $(ls -l "$path" | awk '{print $1, $3, $4}') $path"; else echo "MISS  $path"; status=1; fi
    done
    [ -d "$STATE" ] && echo "ok    $(ls -ld "$STATE" | awk '{print $1, $3, $4}') $STATE" || { echo "MISS  $STATE"; status=1; }
    if [ -f "$STATE/send-pin-fails" ]; then echo "info  wrong send PINs in a row: $(cat "$STATE/send-pin-fails")"; fi
    for m in $MODULES; do
        if [ -f "$PKG/$m" ] && ! cmp -s "$SRC/$m" "$PKG/$m"; then echo "OLD   $PKG/$m differs from the repository: run install"; status=1; fi
    done
    if [ -f "$SUDOERS" ]; then visudo -cf "$SUDOERS" >/dev/null && echo "ok    sudo rule passes visudo -c" || { echo "BAD   sudo rule"; status=1; }; fi
    if [ "$status" -eq 0 ]; then
        # one describe as the worker's user: account names and switches, no password
        printf '{"protocol": 1, "command": "describe", "deadline_s": 10}' \
            | sudo -n -u "$WORKER_USER" "$PY" -I -S "$PKG/mail_worker.py" && echo
    fi
    return "$status"
}

cmd_remove() {
    need_root
    rm -f "$SUDOERS" "$SUDOERS.new"
    rm -rf "$PKG" "$OPT/.personal_agent.new" "$OPT/.personal_agent.old"
    echo "removed the sudo rule and $PKG; kept $ETC, $STATE and the user $WORKER_USER"
}

case "${1:-}" in
    install) cmd_install ;;
    config) shift; cmd_config "$@" ;;
    set-pin) cmd_set_pin ;;
    unlock) cmd_unlock ;;
    check) cmd_check ;;
    remove) cmd_remove ;;
    *) die "usage: sudo $0 install|config FILE|set-pin|unlock|check|remove" ;;
esac
