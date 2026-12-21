#!/usr/bin/env bash
# CI entry point for the commissioning simulator (issue #204, Tier 1a).
# Never skips. Missing tools, no netns, or a failed scenario exits non-zero.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"

error() {
  echo "::error::$1" >&2
  echo "ERROR: $1" >&2
  exit 1
}

if [[ "${EUID}" -ne 0 ]]; then
  error "Commissioning simulator must run as root so it can create network namespaces."
fi

if [[ -z "${PYTHON:-}" || ! -x "${PYTHON}" ]]; then
  PYTHON="$(command -v python3)" || PYTHON=""
fi
[[ -n "$PYTHON" && -x "$PYTHON" ]] || error "python3 is not on PATH."
export PATH="$(dirname "$PYTHON"):/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

# AppArmor's dnsmasq profile only allows /etc and /var/run paths. The sim
# writes conf and leases under /run/wqm1-sim. Unload the profile when it is
# loaded. If unload is a no-op, Python preflight still has to prove dnsmasq
# starts — a confined binary must fail the job, not skip it.
relax_dnsmasq_apparmor() {
  local profile="/etc/apparmor.d/usr.sbin.dnsmasq"
  if [[ ! -e "$profile" ]]; then
    return 0
  fi
  mkdir -p /etc/apparmor.d/disable
  ln -sfn "$profile" /etc/apparmor.d/disable/usr.sbin.dnsmasq
  if command -v apparmor_parser >/dev/null 2>&1; then
    apparmor_parser -R "$profile" || true
  fi
}

relax_dnsmasq_apparmor

# The portal runs as wqm1sim. GitHub-hosted checkouts are 0700, which
# makes tools/sim/unit.py unreadable and the portal exits immediately.
chmod -R a+rX "$ROOT"
PYPREFIX="$(cd "$(dirname "$PYTHON")/.." && pwd)"
chmod -R a+rX "$PYPREFIX"

mkdir -p "$ROOT/commission-sim-out"
chmod 755 "$ROOT/commission-sim-out"
echo "started $(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$ROOT/commission-sim-out/started.txt"

export PYTHONUNBUFFERED=1
export WQM1_SIM_CI=1
exec "$PYTHON" "$ROOT/tools/sim/commission.py" --ci "$@"
