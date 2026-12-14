#!/usr/bin/env bash
# Create a ladder pod via RunPod GraphQL (cst-e8p3). The REST endpoint
# rest.runpod.io is NXDOMAIN since 2026-12-03; this is the only path.
#
#   ./ladder/pod-create.sh <gpuTypeId> [dataCenterId] [name]
#   ./ladder/pod-create.sh "NVIDIA A100 80GB PCIe"
#   ./ladder/pod-create.sh "NVIDIA GeForce RTX 4090" EU-RO-1 scutl-ladder
#
# Env: RUNPOD_KEY_FILE (default ~/.config/rupod-key.txt), RUNPOD_PUBKEY
# (default ~/.ssh/runpod_ladder.pub), VOLUME_ID (default empty = no network
# volume; jo8roirsw9 is scutl-ladder-models in EU-RO-1), DISK_GB (default 90).
#
# Checklist encoded (each item bit us once):
#   - env PUBLIC_KEY is REQUIRED: GraphQL does not inject the account ssh key;
#     without it /start.sh never starts sshd (two pods burned 2026-12-03)
#   - runpod/pytorch *-devel image (nvidia/cuda images boot with no net)
#   - no dockerStartCmd/dockerEntrypoint (overriding eats /start.sh -> no ssh)
#   - 22/tcp exposed at create (ports cannot be added later)
#   - EU-RO-1 (the volume DC) has had NO 48GB-class GPUs; A40/A100 land
#     elsewhere without the volume, so the model downloads pod-local
# Prints the create response JSON: id, machineId, costPerHr.
set -euo pipefail

KEY_FILE="${RUNPOD_KEY_FILE:-$HOME/.config/rupod-key.txt}"
PUBKEY_FILE="${RUNPOD_PUBKEY:-$HOME/.ssh/runpod_ladder.pub}"
GPU="${1:?gpuTypeId, e.g. 'NVIDIA A100 80GB PCIe'}"
DC="${2:-}"
NAME="${3:-scutl-ladder}"
VOLUME_ID="${VOLUME_ID:-}"
DISK_GB="${DISK_GB:-90}"
K=$(tr -d '[:space:]' < "$KEY_FILE")
PUB=$(cat "$PUBKEY_FILE")

BODY=$(python3 - "$GPU" "$DC" "$NAME" "$VOLUME_ID" "$DISK_GB" "$PUB" <<'PY'
import json, sys
gpu, dc, name, vol, disk, pub = sys.argv[1:7]
inp = {"cloudType": "SECURE", "gpuTypeId": gpu, "gpuCount": 1, "name": name,
       "imageName": "runpod/pytorch:2.4.0-py3.11-cuda12.4.1-devel-ubuntu22.04",
       "containerDiskInGb": int(disk), "volumeInGb": 0, "volumeMountPath": "/workspace",
       "minVcpuCount": 4, "minMemoryInGb": 32, "ports": "22/tcp",
       "env": [{"key": "PUBLIC_KEY", "value": pub}]}
if dc: inp["dataCenterId"] = dc
if vol: inp["networkVolumeId"] = vol
q = ("mutation Deploy($input: PodFindAndDeployOnDemandInput) {"
     " podFindAndDeployOnDemand(input: $input) { id machineId desiredStatus costPerHr } }")
print(json.dumps({"query": q, "variables": {"input": inp}}))
PY
)
curl -fsS -X POST https://api.runpod.io/graphql \
  -H "Authorization: Bearer $K" -H 'Content-Type: application/json' \
  -d "$BODY"
echo
