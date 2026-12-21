#!/usr/bin/env bash
# Run the backend test suite in a container (docker-compose.test.yml), against a
# disposable, RAM-backed Postgres. Needs only Docker; your dev stack and its data are
# never touched.
#
#   scripts/dev/test.sh                                  tests/backend/ and patient_access/tests/, as CI runs
#   scripts/dev/test.sh tests/backend/test_study_viewset.py -k scope
#   scripts/dev/test.sh --fresh                          recreate the test DB first
#
# Paths are relative to the repo root. Any arguments other than --fresh go straight to
# pytest; with no path among them, pytest runs tests/backend/ and patient_access/tests/.
#
# The test DB stays up between runs and pytest reuses the database, so warm runs skip
# migrations. It is recreated by itself when the migration files or uv.lock change (see
# scripts/dev/lib.sh); --fresh forces it.
set -euo pipefail
cd "$(dirname "$0")/../.."

fresh=0
args=()
for arg in "$@"; do
    case "$arg" in
        --fresh) fresh=1 ;;
        *) args+=("$arg") ;;
    esac
done

# shellcheck source=scripts/dev/lib.sh
source scripts/dev/lib.sh

if [ "$fresh" = 1 ]; then
    "${compose[@]}" down --remove-orphans >/dev/null 2>&1 || true
fi
ensure_test_image
"${compose[@]}" up -d --wait test-db >/dev/null

db_args=(--reuse-db)
[ "$fresh" = 1 ] && db_args+=(--create-db)

# The default suites (JHE's and the patient access engine's) are set here with -o rather than
# in pyproject.toml, so a bare `pytest` on the host is unchanged. pytest uses testpaths only
# when no path is given.
exec "${compose[@]}" run --rm ${tty[@]+"${tty[@]}"} test-runner \
    python -m pytest -o "testpaths=tests/backend patient_access/tests" "${db_args[@]}" ${args[@]+"${args[@]}"}
