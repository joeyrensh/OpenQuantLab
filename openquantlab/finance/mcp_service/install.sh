#!/bin/sh
set -eu
umask 077
cd "$(dirname "$0")"
source_dir=$(pwd -P)
if [ "$(id -u)" -ne 0 ] || [ "$source_dir" != /root/openquantlab/finance/mcp_service ]; then
    echo 'Run this script as root from /root/openquantlab/finance/mcp_service.' >&2
    exit 1
fi
if [ "$#" -gt 1 ]; then
    echo "Usage: $0 [PUBLIC_IPV4]" >&2
    exit 1
fi
python=${DASH_PYTHON:-/root/miniconda3/envs/dash_env/bin/python}
config=/etc/openquantlab-mcp
public_ip=${1:-}
if [ -z "$public_ip" ] && [ -f "$config/public.env" ]; then
    public_ip=$(sed -n 's/^OPENQUANT_MCP_PUBLIC_IP=//p' "$config/public.env")
fi
install -d -m 700 "$config" /var/lib/openquantlab-mcp
if [ ! -x "$source_dir/.venv/bin/python" ]; then
    "$python" -m venv --system-site-packages "$source_dir/.venv"
fi
"$source_dir/.venv/bin/python" -m pip install -r requirements-mcp.txt

if [ -n "$public_ip" ]; then
    "$python" -c 'import ipaddress, sys; sys.exit(not ipaddress.IPv4Address(sys.argv[1]).is_global)' "$public_ip"
    binary=/usr/local/libexec/openquantlab-mcp-caddy
    version=2.11.9
    if [ ! -x "$binary" ] || ! "$binary" version | grep -q "^v$version "; then
        case $(uname -m) in
            x86_64) arch=amd64 ;;
            aarch64) arch=arm64 ;;
            *) echo 'Caddy installer supports x86_64 and aarch64.' >&2; exit 1 ;;
        esac
        scratch=$(mktemp -d)
        trap 'rm -rf "$scratch"' EXIT
        release="https://github.com/caddyserver/caddy/releases/download/v$version"
        archive="caddy_${version}_linux_${arch}.tar.gz"
        sums="caddy_${version}_checksums.txt"
        curl -fsSL --retry 2 --max-time 120 "$release/$archive" -o "$scratch/$archive"
        curl -fsSL --retry 2 --max-time 30 "$release/$sums" -o "$scratch/$sums"
        (cd "$scratch" && awk -v name="$archive" '$2 == name { print }' "$sums" | sha256sum -c -)
        tar -xz -f "$scratch/$archive" -C "$scratch" caddy
        install -D -m 755 "$scratch/caddy" "$binary"
    fi
    OPENQUANT_MCP_PUBLIC_IP="$public_ip" "$binary" adapt --config Caddyfile --adapter caddyfile >/dev/null
    printf 'OPENQUANT_MCP_PUBLIC_IP=%s\nOPENQUANT_MCP_CLIENT_URL=https://%s\n' "$public_ip" "$public_ip" > "$config/public.env"
    install -m 644 openquantlab-mcp-https.service /etc/systemd/system/openquantlab-mcp-https.service
fi

# One account database, two processes: the per-account task ceiling only holds while
# Dash and MCP count against the same ledger, and a malformed tasks: section must fail
# the install rather than start a service that refuses to answer later.
PYTHONPATH=/root/openquantlab "$python" - <<'PY'
import sys
from finance.dashreport.accounts import database_path
from finance.utility.app_config import get_task_limits

path = database_path()
if not path.parent.is_dir():
    sys.exit(f"Missing account directory {path.parent}. Deploy and migrate Dash first.")
limits = get_task_limits()
print("account database:", path)
print("task ledger:     ", str(path.absolute()) + ".chat.sqlite3")
print("task limits:     ", ", ".join(f"{key}={value}" for key, value in sorted(limits.items())))
PY

"$source_dir/.venv/bin/python" provision.py
install -m 644 openquantlab-mcp.service /etc/systemd/system/openquantlab-mcp.service
systemd-analyze verify /etc/systemd/system/openquantlab-mcp.service
if [ -n "$public_ip" ]; then
    systemd-analyze verify /etc/systemd/system/openquantlab-mcp-https.service
fi
systemctl daemon-reload
systemctl enable openquantlab-mcp.service
systemctl restart openquantlab-mcp.service
attempt=0
until [ "$(curl --noproxy '*' -s -o /dev/null -w '%{http_code}' --max-time 2 http://127.0.0.1:8765/mcp)" = 401 ]; do
    attempt=$((attempt + 1))
    if [ "$attempt" -ge 20 ]; then
        echo 'MCP did not become ready. See journalctl -u openquantlab-mcp.' >&2
        exit 1
    fi
    sleep 1
done
if [ -n "$public_ip" ]; then
    systemctl enable openquantlab-mcp-https.service
    systemctl restart openquantlab-mcp-https.service
    systemctl is-active openquantlab-mcp-https.service
    printf 'MCP URL after certificate issuance: https://%s/mcp\n' "$public_ip"
fi
