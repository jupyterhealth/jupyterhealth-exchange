# Shared helpers for scripts/dev/test.sh and check.sh. Source it after cd-ing to the repo
# root.

# The test stack's compose command. -p pins the project name: COMPOSE_PROJECT_NAME (from
# the shell or a root .env) would otherwise override the file's `name:` and point these
# commands, `down --remove-orphans` included, at another project's containers.
compose=(docker compose -p jhe-test -f docker-compose.test.yml)

# No TTY when output is piped (scripts, logs). Expand as ${tty[@]+"${tty[@]}"}.
if [ -t 0 ] && [ -t 1 ]; then tty=(); else tty=(-T); fi

_sha256() {
    if command -v sha256sum >/dev/null 2>&1; then sha256sum "$@"; else shasum -a 256 "$@"; fi
}

# A fingerprint of the database schema's inputs: the migration files, and uv.lock for the
# migrations that installed packages bring. docker-compose.test.yml puts it on test-db as
# a label, and compose recreates a container whose configuration changed. So when the
# migrations differ from the ones the kept database was built with (another branch or
# worktree, a migration edited in place), the next run starts from an empty database
# instead of reusing a stale schema.
JHE_TEST_MIGRATIONS=$(LC_ALL=C _sha256 ./*/migrations/*.py uv.lock | _sha256 | cut -c1-16)
export JHE_TEST_MIGRATIONS

# Build the test-runner image (docker-compose.test.yml) if it's missing or out of date.
#
# The image is the app image plus the dev dependency group. It only needs rebuilding when
# the Dockerfiles or dependencies change: tests run against the bind-mounted repo, so code
# edits don't matter. Plain `docker compose build` can't tell the difference (the app image
# bakes in the code, so every edit looks like a change), so we fingerprint the inputs that
# do matter and keep the fingerprint as a label on the image.
#
# The app image is built here under its own tag, jhe-test-base:local, not through the dev
# stack's `jhe` service: that would retag jhe-dev:local, and the dev stack's next
# `docker compose up` would recreate its containers on this checkout's dependencies.
ensure_test_image() {
    local fingerprint current
    fingerprint=$(cat Dockerfile compose/test.Dockerfile pyproject.toml uv.lock | _sha256 | cut -c1-16)
    current=$(docker image inspect -f '{{ index .Config.Labels "org.jupyterhealth.jhe.test-deps-fingerprint" }}' \
        jhe-test-runner:local 2>/dev/null || true)
    [ "$current" = "$fingerprint" ] && return 0

    echo "Building the test image (Dockerfiles or dependencies changed)..."
    docker build --quiet -t jhe-test-base:local . >/dev/null &&
        "${compose[@]}" build --quiet --build-arg "DEPS_FINGERPRINT=$fingerprint" test-runner
}
