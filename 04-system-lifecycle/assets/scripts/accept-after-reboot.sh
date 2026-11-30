#!/bin/bash
set -euo pipefail
test "$(id -u)" -eq 0
if test ! -d /var/lib/lifecycle-lab/etalon; then
    /opt/lifecycle-lab/verify-lifecycle.sh --etalon
fi
/opt/lifecycle-lab/verify-lifecycle.sh --check
