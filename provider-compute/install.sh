#!/usr/bin/env bash
# Abakos Compute Provider - one-command HEADLESS installer (no desktop/UI needed).
#
# Run on a dedicated Ubuntu 22.04/24.04 host or VM (NOT the chain-node/website box).
# It installs k3s + Akash operators, builds provider-services for abakos, registers the
# provider on-chain, and installs a systemd service so the provider runs on boot.
#
#   curl -fsSL https://raw.githubusercontent.com/Abakos-ABA/abakos/main/provider-compute/install.sh | sudo bash
#   (or) sudo bash provider-compute/install.sh
#
# Env:
#   ABA_NETWORK=sandbox|mainnet   (default sandbox)
#   DOMAIN=provider.abakos.ai     tenant-reachable ingress base domain
#   HOST_URI=https://x.x.x.x:8443 on-chain provider host (auto-detected if unset)
#   PUBLIC_IP=...                 override auto-detect for HOST_URI
#   ALLOW_ON_NODE=1               override safety guard (NOT recommended)
set -euo pipefail

# ---- bootstrap: when piped from curl there is no checkout next to us -> fetch it, re-run from there ----
SELF_DIR=""
case "${BASH_SOURCE[0]:-}" in ""|bash|/dev/*|/proc/*) ;; *) SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd || true)";; esac
if [ -z "$SELF_DIR" ] || [ ! -f "$SELF_DIR/config/network.sh" ]; then
  [ "$(id -u)" -eq 0 ] || { echo "!! Run as root:  curl -fsSL <url> | sudo bash"; exit 1; }
  REPO_URL="${ABA_REPO_URL:-https://github.com/Abakos-ABA/abakos.git}"
  REPO_REF="${ABA_REPO_REF:-main}"
  CHECKOUT="${ABA_CHECKOUT:-/opt/abakos}"
  echo "== fetching $REPO_URL ($REPO_REF) -> $CHECKOUT =="
  command -v git >/dev/null 2>&1 || { apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq git curl ca-certificates; }
  if [ -d "$CHECKOUT/.git" ]; then
    git -C "$CHECKOUT" fetch --depth 1 origin "$REPO_REF" && git -C "$CHECKOUT" checkout -q FETCH_HEAD
  else
    git clone --depth 1 --branch "$REPO_REF" "$REPO_URL" "$CHECKOUT"
  fi
  exec bash "$CHECKOUT/provider-compute/install.sh" "$@"
fi
HERE="$SELF_DIR"
# shellcheck source=/dev/null
source "$HERE/config/network.sh"

echo "== Abakos Compute Provider - headless install =="

# ---- safety guard: never turn the live chain-node / website box into a k8s host ----
if [ "${ALLOW_ON_NODE:-0}" != "1" ]; then
  is_node=0
  systemctl is-active --quiet abakosd 2>/dev/null && is_node=1
  caddy_443=0
  ss -ltn 2>/dev/null | grep -qE ':443 ' && caddy_443=1
  if [ "$is_node" = "1" ] || [ "$caddy_443" = "1" ]; then
    echo "!! This host looks like the chain-node / website server (abakosd active and/or :443 in use)."
    echo "!! Installing k3s here can disrupt the validator and the website (ingress vs Caddy on 80/443)."
    echo "!! Run this on a separate Ubuntu VM/box instead. To override anyway: ALLOW_ON_NODE=1"
    exit 1
  fi
fi

# ---- abakosd must be present: PATH -> release asset -> build from source ----
if ! command -v abakosd >/dev/null 2>&1; then
  ARCH="$(uname -m)"; case "$ARCH" in x86_64) ARCH=amd64;; aarch64|arm64) ARCH=arm64;; esac
  ASSET_URL="${ABAKOSD_URL:-https://github.com/Abakos-ABA/abakos/releases/latest/download/abakosd-linux-$ARCH}"
  echo "== abakosd not on PATH: trying $ASSET_URL =="
  if curl -fsSL "$ASSET_URL" -o /tmp/abakosd && file /tmp/abakosd | grep -q ELF; then
    install -m 0755 /tmp/abakosd /usr/local/bin/abakosd; rm -f /tmp/abakosd
  else
    rm -f /tmp/abakosd
    REPO_ROOT="$(cd "$HERE/.." && pwd)"
    if [ -d "$REPO_ROOT/chain" ] && [ -d "$REPO_ROOT/chain-sdk" ]; then
      echo "== no release binary: building abakosd from $REPO_ROOT/chain (takes a while) =="
      export DEBIAN_FRONTEND=noninteractive
      apt-get update -qq; apt-get install -y -qq build-essential git curl jq ca-certificates
      if ! command -v go >/dev/null 2>&1; then
        curl -fsSL "https://go.dev/dl/go1.23.4.linux-$ARCH.tar.gz" | tar -C /usr/local -xz
      fi
      export PATH=/usr/local/go/bin:$PATH GOTOOLCHAIN=auto
      (cd "$REPO_ROOT/chain" && CGO_ENABLED=1 go build -mod=mod -o /usr/local/bin/abakosd ./cmd/akash)
    fi
  fi
  command -v abakosd >/dev/null 2>&1 || {
    echo "!! abakosd could not be obtained (no release asset, no source build)."
    echo "   Provide it manually (same-arch Linux binary) at /usr/local/bin/abakosd, or set ABAKOSD_URL=<url>. Then re-run."
    exit 1; }
fi

echo "== [1/4] k3s + operators =="; bash "$HERE/scripts/00-install-k3s.sh"
echo "== [2/4] build provider-services (abakos) =="; bash "$HERE/scripts/10-build-provider.sh"
echo "== [3/4] register provider on-chain =="; bash "$HERE/scripts/20-register-provider.sh"

echo "== [4/4] install systemd service =="
DOMAIN="$ABA_PROVIDER_DOMAIN"
PS_BIN="$(command -v provider-services)"
sed -e "s|__PS_BIN__|$PS_BIN|g" \
    -e "s|__DOMAIN__|$DOMAIN|g" \
    -e "s|__HERE__|$HERE|g" \
    -e "s|__USER__|${SUDO_USER:-$USER}|g" \
    -e "s|__ABA_NETWORK__|$ABA_NETWORK|g" \
    -e "s|__ABA_CHAIN_ID__|$ABA_CHAIN_ID|g" \
    -e "s|__ABA_RPC__|$ABA_RPC|g" \
    -e "s|__ABA_KEYRING__|$ABA_KEYRING_BACKEND|g" \
    -e "s|__ABA_BID_DEPOSIT__|$ABA_BID_DEPOSIT|g" \
  "$HERE/systemd/provider-services.service" > /etc/systemd/system/abakos-provider.service
systemctl daemon-reload
systemctl enable abakos-provider
systemctl restart abakos-provider
sleep 3
systemctl status abakos-provider --no-pager | head -12 || true

cat <<EOF

== Provider is installed and running as a service (abakos-provider). ==
Logs:    journalctl -u abakos-provider -f
Test:    bash $HERE/scripts/30-test-deploy.sh   (from a tenant key)
EOF
