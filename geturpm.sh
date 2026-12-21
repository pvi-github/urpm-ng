#!/bin/bash
# geturpm.sh - install urpm-ng on a Mageia that has none.
#
# Options:
#   -y, --yes                skip confirmation prompts, take the default set
#   --set=desktop|all|base   what to install (default: desktop)
#   -h, --help               show this header and exit
#
# Declares the mgabiz media, then installs the chosen set from it.
# Through urpmi and not urpm: on a machine that has no urpm-ng there is
# no urpm either, and urpmi reads the very same media.  Nothing is
# downloaded by hand here, the resolver picks the current version from
# the media's synthesis.
#
# The medium is declared *before* the install on purpose: urpm-ng-core's
# %post imports what it finds in urpmi.cfg on a first install, so
# urpm-ng ends up configured without this script saying anything (see
# rpmbuild/SPECS/urpm-ng.spec, %post core).
#
# A machine that already has urpm-ng is told so and left alone: once
# installed, upgrading is urpm-ng's own job and doing it from here means
# guessing which medium holds what.
#
# Non-privileged work (probing, fetching the key) stays user-side.
# One privileged call, so the root password is asked at most once, and
# not at all when the script is already running as root.

set -euo pipefail

# ── Colours ───────────────────────────────────────────────────────────
# Only wire ANSI escapes when stdout is a real terminal; piping to a
# file, less, or a CI log stays plain-text.
if [[ -t 1 ]]; then
  _blue=$'\033[0;34m'; _green=$'\033[0;32m'
  _yellow=$'\033[0;33m'; _red=$'\033[0;31m'
  _bold=$'\033[1m';    _reset=$'\033[0m'
else
  _blue='' _green='' _yellow='' _red='' _bold='' _reset=''
fi

log()  { printf '%s==>%s %s\n' "$_blue"   "$_reset" "$*"; }
ok()   { printf '%s==>%s %s\n' "$_green"  "$_reset" "$*"; }
warn() { printf '%s==>%s %s\n' "$_yellow" "$_reset" "$*" >&2; }
die()  { printf '%sxx%s %s\n'  "$_red"    "$_reset" "$*" >&2; exit 1; }

# ── Args ──────────────────────────────────────────────────────────────
YES=0
SET=""
for arg; do
  case "$arg" in
    -y|--yes)       YES=1 ;;
    --set=*)        SET="${arg#*=}" ;;
    -h|--help)      sed -n '2,/^set -eu/p' "$0" | sed 's/^# \{0,1\}//;/^set -eu/d'; exit 0 ;;
    *)              die "unknown option: $arg" ;;
  esac
done

# Piped from curl: our own stdin IS the pipe.  ``su -c'' would then
# read the root password from an empty pipe (auth error), and any
# ``read -p'' would either block or eat a stray byte.  Fix by reading
# every prompt from /dev/tty explicitly, and by redirecting su's
# stdin to /dev/tty at the call site.  Fd 0 is left untouched so
# ``bash -s'' can keep streaming the script from the curl pipe.
#
# Tested by opening it rather than with ``-r'': the test alone is true
# in a session that has no controlling terminal (a CI runner, a
# detached shell), where the open then fails with ENXIO and bash
# reports it in its own words instead of ours.
if { exec 3</dev/tty; } 2>/dev/null; then
  TTY_OK=1
  exec 3<&-
else
  TTY_OK=0
fi

# ── Which set ─────────────────────────────────────────────────────────
# Asked only when ``--set'' was not given, a terminal is there, and
# ``-y'' was not passed: unattended means the default, not a question
# nobody can answer.
if [[ -z "$SET" && $TTY_OK -eq 1 && $YES -eq 0 ]]; then
  cat >&2 <<'EOF'
What do you want to install?
  1) urpm-ng-desktop  CLI, daemon, and integration with the software
                      centres (recommended)
  2) urpm-ng-all      everything, build and media generation tools
                      included
  3) urpm-ng          CLI and daemon only
EOF
  read -r -p "Choice [1]: " reply </dev/tty
  case "${reply:-1}" in
    1|desktop) SET=desktop ;;
    2|all)     SET=all ;;
    3|base)    SET=base ;;
    *) die "unknown choice: $reply" ;;
  esac
fi

# rpmdrake-ng rides with the two sets that mean "a desktop user", and
# not with the bare one: it is the graphical front end, so it belongs
# exactly where the software centre integration belongs.  It is not a
# dependency of any of the three meta-packages, so naming it here is
# the only way it gets installed.
case "${SET:-desktop}" in
  desktop) PACKAGES="urpm-ng-desktop rpmdrake-ng" ;;
  all)     PACKAGES="urpm-ng-all rpmdrake-ng" ;;
  base)    PACKAGES="urpm-ng" ;;
  *)       die "--set must be desktop, all or base (got: $SET)" ;;
esac

# ── Detection ─────────────────────────────────────────────────────────
MGAVER=$(sed -n 's/^Mageia release \([0-9]*\).*/\1/p' /etc/mageia-release 2>/dev/null)
[[ -n "$MGAVER" ]] || die "not on Mageia (no /etc/mageia-release)"
ARCH=$(uname -m)
# ``rpm -q'' returns non-zero if the package is absent — locale-safe,
# unlike parsing the "not installed" message which is translated.
INSTALLED=""
if rpm -q urpm-ng-core >/dev/null 2>&1; then
  INSTALLED=$(rpm -q --qf '%{version}-%{release}' urpm-ng-core)
fi

MEDIA="https://www.mageia.biz/repo/Mageia/mgabiz/$MGAVER/$ARCH/media"

# ── Already equipped: this script is for a first install ──────────────
# Upgrading is urpm-ng's own job.  Doing it here means guessing which
# medium holds what, and the guess was wrong: once urpm-ng landed in the
# official repositories, "a medium offers it" stopped meaning "mgabiz is
# declared", and a tester asked for a mgabiz build got the official one.
if [[ -n "$INSTALLED" ]]; then
  ok "urpm-ng $INSTALLED is already installed, nothing to do."
  # Named so the command below is the one to run, not a template.
  HAVE="urpm-ng"
  for _m in urpm-ng-all urpm-ng-desktop; do
    if rpm -q "$_m" >/dev/null 2>&1; then HAVE="$_m"; break; fi
  done
  # urpm-ng keeps its media in its database and not in a file a script
  # can read, so the question goes to urpm itself, which is here by
  # definition in this branch.  Not through a pipe: ``grep -q'' leaving
  # early would SIGPIPE urpm, and ``pipefail'' would call that a failure.
  if [[ "$(urpm media list 2>/dev/null || true)" == *mageia.biz* ]]; then
    cat <<DECLARED

  mageia.biz is already declared.  To pick up its latest test build:

      urpm m u
      urpm u $HAVE

DECLARED
  # Only when the tree exists: pointing at a missing one would be worse
  # than saying nothing.  Not fatal here, the machine is fine as it is.
  elif curl -fsS -o /dev/null "$MEDIA/media_info/media.cfg" 2>/dev/null; then
    cat <<MGABIZ

  To test the mageia.biz builds instead, run as root:

      urpm media add --custom --import-key $MEDIA/urpm/release
      urpm m u
      urpm u $HAVE

MGABIZ
  fi
  exit 0
fi

log "Mageia $MGAVER, $ARCH, installing: $PACKAGES"

# Checked before anything else, and by name: not every release has a
# tree for every architecture, and a missing one has to read as a
# missing tree rather than as an obscure urpmi.addmedia failure.
curl -fsS -o /dev/null "$MEDIA/media_info/media.cfg" 2>/dev/null \
  || die "no mgabiz media for Mageia $MGAVER $ARCH ($MEDIA)"

# ── Confirmation helper ───────────────────────────────────────────────
confirm() {
  [[ $YES -eq 1 ]] && return 0
  [[ $TTY_OK -eq 1 ]] || die "no TTY; re-run with -y to skip prompts"
  local r; read -r -p "Proceed? [Y/n] " r </dev/tty
  case "$r" in ''|y|Y|yes|Yes|o|O|oui|Oui) return 0 ;; *) exit 1 ;; esac
}

# Root has no password to give, and a session without a controlling
# terminal has no /dev/tty to read one from.  Both are the same case in
# practice, a provisioning run such as ``curl ... | bash -s -- -y''
# from a root shell, and su would fail there for no reason.
as_root() {
  if [[ $EUID -eq 0 ]]; then
    bash -c "$1"
  else
    [[ $TTY_OK -eq 1 ]] || die "not root, and no TTY to ask the password on"
    su -c "$1" </dev/tty
  fi
}

hint() {
  cat <<HINT

==================================================
  Next time, this is all you need:

      urpm u -y $PACKAGES

==================================================
HINT
}

# ── Declare the media, then install from it ───────────────────────────
PUBKEY=$(mktemp -t urpm-ng-pubkey.XXXX)
trap 'rm -f "$PUBKEY"' EXIT
log "Fetching the media's public key..."
curl -fsSL -o "$PUBKEY" "$MEDIA/media_info/pubkey"

# The tree also holds a ``noauto'' cluster medium and two source media,
# which nobody needs to install urpm-ng, so one medium is added rather
# than the whole distribution.
#
# Added only when urpmi does not have it already: a second
# urpmi.addmedia on the same URL fails, and under ``set -e'' that
# failure would take the install down with it.
ADD=""
if ! grep -q "mgabiz/$MGAVER/$ARCH" /etc/urpmi/urpmi.cfg 2>/dev/null; then
  ADD="urpmi.addmedia mgabiz-urpm-ng '$MEDIA/urpm/release'"
fi

ROOT_SCRIPT="set -e
rpm --import '$PUBKEY'
${ADD:+$ADD
}urpmi --auto $PACKAGES"

log "About to run as root (single password prompt):"
# Printed from the very string that runs, so what is shown cannot
# drift from what is done.  The ``set -e'' line and the blank one a
# missing section leaves behind are dropped.
printf '%s\n' "$ROOT_SCRIPT" | sed '1d;/^[[:space:]]*$/d;s/^/    /' >&2
confirm
as_root "$ROOT_SCRIPT"

ok "urpm-ng $(rpm -q --qf '%{version}-%{release}' urpm-ng-core) is installed."
hint
