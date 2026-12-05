#!/usr/bin/env bash
set -euo pipefail

image=${1:-}
if [[ ! "$image" =~ ^ghcr\.io/[a-z0-9._-]+/[a-z0-9._-]+@sha256:[0-9a-f]{64}$ ]]; then
  echo "Pass a fully qualified GHCR image digest" >&2
  exit 2
fi

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."
# Keep manual and SSM deployments serialized even if the workflow is interrupted.
exec 9> /run/lock/nvda-app-deploy.lock
if ! flock -w 30 9; then
  echo "Another NVDA app deployment is in progress" >&2
  exit 1
fi

compose=(docker compose -f compose.yaml -f deploy/compose.image.yaml)
previous_container=$(APP_IMAGE="$image" "${compose[@]}" ps --all --quiet app)
previous_image=
if [[ -n "$previous_container" ]]; then
  previous_image=$(docker inspect --format '{{.Config.Image}}' "$previous_container")
fi

update_app() {
  APP_IMAGE="$1" timeout 60 "${compose[@]}" up -d --no-deps --no-build --pull never app &&
    curl --fail --silent --show-error --output /dev/null --retry 20 --retry-delay 2 \
      --retry-connrefused --max-time 3 --retry-max-time 45 http://127.0.0.1:8000/ready
}

timeout 240 docker pull "$image"
if update_app "$image"; then
  printf 'NVDA is ready on %s\n' "$image"
  exit 0
fi

echo "The new NVDA application did not become ready" >&2
if [[ -n "$previous_image" ]]; then
  if update_app "$previous_image"; then
    printf 'Restored %s\n' "$previous_image" >&2
  else
    echo "The previous NVDA application did not become ready after rollback" >&2
  fi
fi
exit 1
