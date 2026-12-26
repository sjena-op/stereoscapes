#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

usage() {
  cat <<'EOF'
Usage: ./deploy.sh [OPTIONS]

Sync application files to the remote Stereoscapes server via rsync and verify health.
Reads defaults from .env.deploy (if present) or environment variables:
  DEPLOY_HOST     SSH destination (e.g. user@host) [required]
  DEPLOY_DIR      Remote repo directory (default: stereoscapes, relative to remote $HOME)
  DEPLOY_SSH_KEY  Optional SSH private key path (e.g. ~/.ssh/id_ed25519)
  DEPLOY_PORT     Remote Uvicorn port for health verification (default: 10000)

Options:
  -n, --dry-run    Preview rsync changes without modifying the remote server
  --no-verify      Skip remote /api/health verification after sync
  -h, --help       Show this help message
EOF
}

DRY_RUN=0
VERIFY=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    -n|--dry-run)
      DRY_RUN=1
      shift
      ;;
    --no-verify)
      VERIFY=0
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [[ -f "$SCRIPT_DIR/.env.deploy" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$SCRIPT_DIR/.env.deploy"
  set +a
fi

if [[ -z "${DEPLOY_HOST:-}" ]]; then
  echo "Error: DEPLOY_HOST is not set. Create .env.deploy or export DEPLOY_HOST=user@host." >&2
  exit 1
fi

DEPLOY_DIR="${DEPLOY_DIR:-stereoscapes}"
DEPLOY_PORT="${DEPLOY_PORT:-10000}"

SSH_CMD_ARGS=(ssh -o BatchMode=yes -o ConnectTimeout=6)
if [[ -n "${DEPLOY_SSH_KEY:-}" ]]; then
  DEPLOY_SSH_KEY="${DEPLOY_SSH_KEY/#\~/$HOME}"
  SSH_CMD_ARGS+=(-i "$DEPLOY_SSH_KEY")
fi

RSYNC_OPTS=(-avz --itemize-changes)
if [[ "$DRY_RUN" -eq 1 ]]; then
  RSYNC_OPTS+=(--dry-run)
fi

printf -v SSH_TRANSPORT '%q ' "${SSH_CMD_ARGS[@]}"

rsync "${RSYNC_OPTS[@]}" \
  -e "$SSH_TRANSPORT" \
  --exclude='.git/' \
  --exclude='.venv/' \
  --exclude='data/' \
  --exclude='logs/' \
  --exclude='imagedump/' \
  --exclude='__pycache__/' \
  --exclude='*.pyc' \
  --exclude='.pytest_cache/' \
  --exclude='.env' \
  --exclude='.env.*' \
  ./ "${DEPLOY_HOST}:${DEPLOY_DIR}/"

if [[ "$DRY_RUN" -eq 0 && "$VERIFY" -eq 1 ]]; then
  echo "Verifying remote service on ${DEPLOY_HOST} (port ${DEPLOY_PORT})..."
  "${SSH_CMD_ARGS[@]}" "$DEPLOY_HOST" "curl -sf http://127.0.0.1:${DEPLOY_PORT}/api/health && echo"
fi
