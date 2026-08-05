#!/usr/bin/env bash
#
# Simulated demo: the full doctor -> dry-run -> launch -> re-run flow, driven by
# a fake OCI gateway.
#
# No OCI credentials. No network traffic. Nothing is created in any tenancy.
# The scenario says AD-1 and AD-2 are out of Ampere capacity and AD-3 has room,
# which is the situation the tool exists to handle.
#
# Usage:  ./scripts/demo.sh   (or:  make demo)

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

if [[ -x .venv/bin/oci-capacity-provisioner ]]; then
    CLI=(.venv/bin/oci-capacity-provisioner)
elif command -v oci-capacity-provisioner >/dev/null 2>&1; then
    CLI=(oci-capacity-provisioner)
else
    echo "oci-capacity-provisioner is not installed. Run 'make install' first." >&2
    exit 1
fi

WORKDIR="$(mktemp -d)"
trap 'rm -rf "$WORKDIR"' EXIT

# --- A throwaway SSH public key, generated for the demo only ----------------
ssh-keygen -t ed25519 -N '' -C 'demo@example' -f "$WORKDIR/demo_key" >/dev/null

# --- The simulated tenancy ---------------------------------------------------
cat > "$WORKDIR/scenario.json" <<'JSON'
{
  "region": "us-ashburn-1",
  "tenancy_name": "demo-tenancy",
  "tenancy_id": "ocid1.tenancy.oc1..aaaaaaaademoplaceholder",
  "home_region": "us-ashburn-1",
  "compartment_id": "ocid1.compartment.oc1..aaaaaaaademoplaceholder",
  "subnet_id": "ocid1.subnet.oc1.iad.aaaaaaaademoplaceholder",
  "vcn_id": "ocid1.vcn.oc1.iad.aaaaaaaademoplaceholder",
  "image_id": "ocid1.image.oc1.iad.aaaaaaaademoplaceholder",
  "image_display_name": "Canonical-Ubuntu-24.04-aarch64-2025.01.20-0",
  "availability_domains": [
    "Uocm:US-ASHBURN-AD-1",
    "Uocm:US-ASHBURN-AD-2",
    "Uocm:US-ASHBURN-AD-3"
  ],
  "subnet_prohibits_public_ip": false,
  "has_internet_route": true,
  "capacity_report_supported": true,
  "capacity_available_in": ["Uocm:US-ASHBURN-AD-3"],
  "attempts": [
    {"availability_domain": "Uocm:US-ASHBURN-AD-3", "result": "success"}
  ],
  "instances": [],
  "volumes": []
}
JSON

cat > "$WORKDIR/config.toml" <<EOF
[oci]
profile = "DEFAULT"
region = "us-ashburn-1"
compartment_id = "ocid1.compartment.oc1..aaaaaaaademoplaceholder"
subnet_id = "ocid1.subnet.oc1.iad.aaaaaaaademoplaceholder"

[image]
image_id = ""
operating_system = "Canonical Ubuntu"
operating_system_version = "24.04"
architecture = "aarch64"
prefer_latest = true

[instance]
display_name = "demo-a1-instance"
shape = "VM.Standard.A1.Flex"
ocpus = 2
memory_gb = 12
boot_volume_gb = 50
assign_public_ip = true
ssh_public_key_path = "$WORKDIR/demo_key.pub"

[retry]
interval_seconds = 300
max_runtime_hours = 1
jitter_seconds = 0
availability_domains = []

[logging]
level = "INFO"
json_log_path = "$WORKDIR/provisioner.jsonl"

[notification]
enabled = false
EOF

export OCI_CAPACITY_FAKE_SCENARIO="$WORKDIR/scenario.json"
export OCI_CAPACITY_STATE_DIR="$WORKDIR/state"

run() {
    printf '\n\033[1;36m==> %s\033[0m\n' "$*"
    "${CLI[@]}" "$@" --config "$WORKDIR/config.toml" || true
}

printf '\033[1mSimulated demo — no OCI credentials, no network, nothing created.\033[0m\n'

run doctor
run launch --dry-run
run launch --once
run status

printf '\n\033[1;36m==> launch --once (again: the instance already exists)\033[0m\n'
"${CLI[@]}" launch --once --config "$WORKDIR/config.toml" || true

printf '\n\033[1;36m==> JSON audit trail\033[0m\n'
if [[ -f "$WORKDIR/provisioner.jsonl" ]]; then
    tail -n 6 "$WORKDIR/provisioner.jsonl"
fi

printf '\n\033[1;32mDemo complete.\033[0m Nothing was created in any tenancy.\n'
