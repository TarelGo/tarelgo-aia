#!/usr/bin/env bash
# TarelGo AIA plugins — standalone security-wave test runner.
# Every suite loads the plugins directly (no kernel needed) and must
# print ALL GREEN. Non-zero exit on the first failing suite.
set -uo pipefail
cd "$(dirname "$0")/.."   # repo root

SUITES=(
  tests/test_email_link_code.py
  tests/test_webhook_hub_hmac.py
  tests/test_audit_rotation.py
  tests/test_fail_closed_scan.py
  tests/test_null1_directory.py
  tests/test_null1_reputation.py
  tests/test_null1_security_wave.py
  tests/test_tarelgo_logs_v13.py
  tests/test_null1_core.py
  tests/test_nest_logging.py
  tests/test_issuer_service.py
  tests/test_nest_service.py
  tests/test_nest_port_mode.py
  tests/test_sso_gate.py
  tests/test_temple_remote_issuer.py
  tests/test_plugins_deck.py
)

FAILED=0
for suite in "${SUITES[@]}"; do
  echo "── running ${suite}"
  if ! python3 "${suite}"; then
    FAILED=1
    echo "── ${suite} FAILED"
  fi
  echo
done

# temple's own offline suite (pytest) — needs the KERNEL package `aia` on
# the path (it imports aia.plugins.spec); run inside the core workspace.
echo "── running pytest plugins/temple/tests (if the kernel is importable)"
if python3 -c "import aia.plugins.spec" 2>/dev/null; then
  if ! python3 -m pytest -q plugins/temple/tests; then
    FAILED=1
    echo "── pytest temple FAILED"
  fi
else
  echo "── pytest temple SKIPPED (kernel 'aia' not on PYTHONPATH — "
  echo "   run with PYTHONPATH=<tarelgo-aia checkout> for the full 71-check suite)"
fi
echo

if [ "${FAILED}" -ne 0 ]; then
  echo "RESULT: FAILED (see above)"
  exit 1
fi
echo "RESULT: ALL SUITES GREEN"
