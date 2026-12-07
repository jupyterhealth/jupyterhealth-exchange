#!/usr/bin/env bash
# Run the main checks in containers (docker-compose.test.yml), without changing any
# files. Needs only Docker and git. Exits non-zero if any check fails.
#
#   scripts/dev/check.sh           lint, format, types and layering of patient_access/, migrations,
#                                  backend tests, frontend tests
#   scripts/dev/check.sh --quick   skip the test suites
#
# Not run here: pre-commit's trailing-whitespace, end-of-file and zizmor hooks. To run
# those, or to auto-fix lint and formatting, run the pre-commit hooks.
set -uo pipefail
cd "$(dirname "$0")/../.."

quick=0
[ "${1:-}" = "--quick" ] && quick=1

# shellcheck source=scripts/dev/lib.sh
source scripts/dev/lib.sh

in_runner() { "${compose[@]}" run --rm ${tty[@]+"${tty[@]}"} test-runner "$@"; }
in_frontend() { "${compose[@]}" run --rm ${tty[@]+"${tty[@]}"} test-frontend "$@"; }

failed=()
run() {
    local name="$1"
    shift
    echo
    echo "==> $name"
    if "$@"; then
        echo "--- $name: ok"
    else
        echo "--- $name: FAILED"
        failed+=("$name")
    fi
}

if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    echo "check.sh: run this from a git checkout; the lint checks cover the files git tracks." >&2
    exit 1
fi

ensure_test_image || exit 1
"${compose[@]}" up -d --wait test-db >/dev/null || exit 1

# The ruff version pinned for pre-commit, so local checks match pre-commit.ci.
ruff_version=$(awk '/ruff-pre-commit/ {getline; if (match($0, /v[0-9]+\.[0-9]+\.[0-9]+/)) print substr($0, RSTART + 1, RLENGTH - 1)}' .pre-commit-config.yaml)
: "${ruff_version:?could not read the ruff version from .pre-commit-config.yaml}"

# The files the pre-commit ruff hooks see: tracked Python and notebook files only (a bare
# `ruff format .` also formats code blocks in Markdown, which pre-commit doesn't). Excludes
# come from pyproject.toml, applied to the explicit list by --force-exclude. They cover the
# same tracked files as the hooks' own excludes today, but they are not the same patterns.
#
# git runs here on the host and the list is piped in: inside the container git cannot read
# a worktree checkout, and an empty list would make ruff check every file under /code
# instead. A tracked file that is deleted but not yet `git rm`-ed is still listed, so
# missing paths are dropped.
tracked_python_files() {
    git ls-files -z -- "*.py" "*.ipynb" ":!:data/schema/**" |
        while IFS= read -r -d '' file; do
            if [ -e "$file" ]; then printf '%s\0' "$file"; fi
        done
}
ruff_on_python_files() {
    tracked_python_files |
        "${compose[@]}" run --rm -T test-runner xargs -0 -r uvx "ruff@$ruff_version" "$@" --force-exclude
}
run "ruff check" ruff_on_python_files check
run "ruff format" ruff_on_python_files format --check
run "missing migrations" in_runner python manage.py makemigrations --check --dry-run
# The patient access engine (patient_access/) is typed strictly and layered; see [tool.mypy] and
# [tool.importlinter] in pyproject.toml. JHE itself is not checked by either.
run "patient_access types" in_runner python -m mypy
run "patient_access layering" in_runner lint-imports

if [ "$quick" = 0 ]; then
    run "backend tests" scripts/dev/test.sh
    run "frontend tests" in_frontend sh -c "npm ci --silent --no-audit --no-fund && npm test --silent"
fi

echo
if [ ${#failed[@]} -gt 0 ]; then
    echo "FAILED: ${failed[*]}"
    exit 1
fi
echo "All of these checks passed."
