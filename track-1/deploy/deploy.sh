#!/usr/bin/env bash
# One-command deploy of this app to YOUR cloud account (DigitalOcean or AWS).
#
# Provisions a single VM with Terraform (docker preinstalled via cloud-init), syncs this
# repo to it, and runs `docker compose up -d --build` — app + MongoDB + Caddy (automatic
# HTTPS once a domain points at the VM). The same script powers Meridian's one-click
# deploy, so running it yourself is a full eject with zero behavior change.
#
# Setup (once):
#   1. cp deploy/deploy.env.example deploy/deploy.env    # then fill it in
#   2. cp deploy/terraform/<provider>/terraform.tfvars.example \
#         deploy/terraform/<provider>/terraform.tfvars   # optional: region/size
# Run:
#   ./deploy/deploy.sh            # provision (first run) + deploy
#   ./deploy/deploy.sh destroy    # tear everything down again
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
APP_ROOT="$(cd "$HERE/.." && pwd)"
ENV_FILE="${ENV_FILE:-$HERE/deploy.env}"
ACTION="${1:-deploy}"

log()  { printf '\n\033[1;36m── %s\033[0m\n' "$*"; }
fail() { printf '\033[1;31m✗ %s\033[0m\n' "$*" >&2; exit 1; }

# ── Load config ──────────────────────────────────────────────────────────────
# Config comes from deploy/deploy.env locally, or entirely from the environment when
# Meridian's one-click runner executes this script (it exports PROVIDER etc. directly).
if [[ -f "$ENV_FILE" ]]; then
  set -a; # shellcheck disable=SC1090
  source "$ENV_FILE"; set +a
elif [[ -z "${PROVIDER:-}" ]]; then
  fail "Missing $ENV_FILE — copy deploy/deploy.env.example and fill it in."
fi

PROVIDER="${PROVIDER:-do}"
APP_SLUG="${APP_SLUG:-cloudlaunch-studio}"
TF_DIR="$HERE/terraform/$PROVIDER"
[[ -d "$TF_DIR" ]] || fail "Unknown PROVIDER '$PROVIDER' (expected do|aws)."

# ── Preflight ────────────────────────────────────────────────────────────────
log "Preflight"
for bin in terraform ssh rsync docker curl; do
  command -v "$bin" >/dev/null || fail "Missing dependency: $bin"
done
for pair in "PROVIDER:$PROVIDER" "APP_SLUG:$APP_SLUG"; do
  v="${pair#*:}"
  [[ "$v" == *"replace-me"* || "$v" == *"changeme"* || -z "$v" ]] \
    && fail "Placeholder value for ${pair%%:*} in deploy.env"
done
if [[ "$PROVIDER" == "do" ]]; then
  [[ -n "${DIGITALOCEAN_TOKEN:-}" ]] || fail "DIGITALOCEAN_TOKEN missing in deploy.env"
  export DIGITALOCEAN_TOKEN
else
  [[ -n "${AWS_ACCESS_KEY_ID:-}" && -n "${AWS_SECRET_ACCESS_KEY:-}" ]] \
    || fail "AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY missing in deploy.env"
  export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_REGION="${AWS_REGION:-us-east-1}"
fi
APP_SECRET_KEY="${APP_SECRET_KEY:-}"
[[ -n "$APP_SECRET_KEY" ]] || fail "APP_SECRET_KEY missing in deploy.env (openssl rand -hex 32)"

# ── Terraform ────────────────────────────────────────────────────────────────
# State is local by default. Meridian's one-click runner exports TF_STATE_BUCKET (+ key,
# region, endpoint, credentials) and gets remote S3-compatible state via an override file;
# override files are gitignored, so a later local run cleanly falls back to local state.
if [[ -n "${TF_STATE_BUCKET:-}" ]]; then
  cat > "$TF_DIR/backend_override.tf" <<EOF
terraform {
  backend "s3" {
    bucket                      = "$TF_STATE_BUCKET"
    key                         = "${TF_STATE_KEY:-$APP_SLUG/$PROVIDER.tfstate}"
    region                      = "${TF_STATE_REGION:-us-east-1}"
    $( [[ -n "${TF_STATE_ENDPOINT:-}" ]] && cat <<INNER
endpoints                   = { s3 = "$TF_STATE_ENDPOINT" }
    skip_credentials_validation = true
    skip_requesting_account_id  = true
    skip_metadata_api_check     = true
    skip_region_validation      = true
    use_path_style              = true
INNER
)
  }
}
EOF
fi

log "Terraform ($PROVIDER)"
terraform -chdir="$TF_DIR" init -input=false -reconfigure >/dev/null
TFVARS=()
[[ -f "$TF_DIR/terraform.tfvars" ]] && TFVARS=(-var-file=terraform.tfvars)
export TF_VAR_app_slug="$APP_SLUG"

if [[ "$ACTION" == "destroy" ]]; then
  terraform -chdir="$TF_DIR" destroy -auto-approve -input=false "${TFVARS[@]}"
  log "Destroyed. DNS records pointing at the old IP should be removed too."
  exit 0
fi
terraform -chdir="$TF_DIR" apply -auto-approve -input=false "${TFVARS[@]}"

VM_IP="$(terraform -chdir="$TF_DIR" output -raw vm_ip)"
KEY_FILE="$HERE/.ssh-$APP_SLUG"
terraform -chdir="$TF_DIR" output -raw ssh_private_key > "$KEY_FILE"
chmod 600 "$KEY_FILE"
SSH=(ssh -i "$KEY_FILE" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 "root@$VM_IP")
[[ "$PROVIDER" == "aws" ]] && SSH=(ssh -i "$KEY_FILE" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 "ubuntu@$VM_IP")

log "Waiting for the VM ($VM_IP) to accept SSH + finish cloud-init"
for i in $(seq 1 60); do
  if "${SSH[@]}" 'test -e /usr/bin/docker && docker compose version >/dev/null 2>&1' 2>/dev/null; then
    break
  fi
  [[ "$i" == 60 ]] && fail "VM never became ready over SSH."
  sleep 10
done

# ── Sync + run ───────────────────────────────────────────────────────────────
log "Syncing the app to the VM"
REMOTE_DIR="/opt/$APP_SLUG"
"${SSH[@]}" "mkdir -p $REMOTE_DIR"
rsync -az --delete \
  --exclude .git --exclude node_modules --exclude .venv --exclude venv \
  --exclude __pycache__ --exclude .claude --exclude "deploy/.ssh-*" \
  --exclude data.db --exclude data.json --exclude _server.log \
  -e "ssh -i $KEY_FILE -o StrictHostKeyChecking=accept-new" \
  "$APP_ROOT/" "${SSH[-1]}:$REMOTE_DIR/"

log "Writing runtime env + starting containers"
"${SSH[@]}" "cat > $REMOTE_DIR/.env" <<EOF
APP_SECRET_KEY=$APP_SECRET_KEY
DOMAINS=${DOMAINS:-}
EOF
"${SSH[@]}" "cd $REMOTE_DIR && docker compose -f deploy/docker-compose.yml up -d --build"

# ── Verify ───────────────────────────────────────────────────────────────────
log "Post-deploy checks"
CHECK_HOST="$VM_IP" CHECK_DOMAIN="${DOMAINS%% *}" bash "$HERE/post-deploy-checks.sh" || true

log "Deployed 🎉"
echo "  App (by IP):    http://$VM_IP/"
if [[ -n "${DOMAINS:-}" ]]; then
  echo "  App (domain):   https://${DOMAINS%% *}/   (once DNS points at $VM_IP — Caddy"
  echo "                  issues the HTTPS certificate automatically)"
fi
echo "  SSH:            ${SSH[*]}"
echo "  Tear down:      ./deploy/deploy.sh destroy"
