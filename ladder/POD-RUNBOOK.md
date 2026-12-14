# GPU pod bring-up runbook (cst-c7x, rewritten cst-e8p3)

Distilled from the 2026-08-14 run night (4090, volume path) and the
2026-12-03..06 cst-b1v6 run (A40 then A100, GraphQL path, no volume).
Goal: pod serving the rung model in ≤20 minutes, zero rediscovery of
the gotchas below. Rewritten 2026-12-14 because the REST API is gone.

## Standing facts

- **API**: RunPod **GraphQL** at `https://api.runpod.io/graphql`, bearer
  key from `~/.config/rupod-key.txt` (Conway's spelling, 2026-12-03).
  **`rest.runpod.io` is NXDOMAIN since 2026-12-03**; anything that calls
  `/v1/pods` is dead. Ledger memory `runpod-graphql-path-2026-12`.
- **ssh key**: `~/.ssh/runpod_ladder` (+ `.pub`). On the GraphQL path the
  account key is **not** injected; `pod-create.sh` passes it as env
  `PUBLIC_KEY`. Omit it and `/start.sh` never starts sshd (two pods
  burned 2026-12-03).
- **GPUs and prices (secure cloud, 2026-12)**: 4090 ~$0.74/hr; A40 48 GB
  $0.59/hr; **A100 80 GB PCIe $2.09/hr** (the $1.19 listing is community
  cloud, not ours). A100 runs Qwen 27B Q8_0 at ~40 tok/s vs A40 19 tok/s,
  which keeps the bell inside its 120 s think budget; prefer A100 for
  Q8 27B columns.
- **Region vs volume**: the network volume `scutl-ladder-models`
  (`jo8roirsw9`, 120 GB, EU-RO-1, $0.07/GB-mo, mounts `/workspace`) holds
  a prebuilt CUDA `llama-server` b10380 and cached GGUFs. **EU-RO-1 has
  had no 48 GB-class GPUs** (A40/A6000/L40S/6000Ada all SUPPLY_CONSTRAINT
  through 2026-12). An A40/A100 pod therefore lands in another DC
  **without the volume**: model downloads pod-local, server is built
  from source. 4090 rungs can still attach the volume.
- **llama.cpp b10380**: GitHub release binaries for that tag are deleted.
  Source build on the `runpod/pytorch` devel image needs
  `-DLLAMA_BUILD_UI=OFF -DLLAMA_USE_PREBUILT_UI=OFF` (the "latest" UI
  tarball no longer matches that tag's embed tool) and a pinned
  `-DCMAKE_CUDA_ARCHITECTURES` (80 A100, 86 A40, 89 4090). ~12 min on
  96 cores.
- **Downloads**: `aria2c -x8` against the HF resolve URL pulls ~190
  MB/s; unauthenticated `hf download` stalled to ~0 MB/s (2026-12-05).
- **Controller**: incus container `scutl-ladder` on dedi-2 (Hermes
  pinned; see `controller-setup.sh`). Reaches the pod over an ssh
  tunnel, never a public port.
- **Scoreboard publishes from this working tree.** `site/republish.sh`
  (10-min heartbeat on dedi-2) runs over `ladder/` as it sits on disk,
  committed or not. A column you are not ready to show on
  scutbench.scutl.org must be written **outside `ladder/`** (seat
  workshop, or `pod-column.sh`'s hold-dir argument). Learned after
  confounded A40 partial cells sat live ~18 h (cst-b1v6).

## Scripts (all in `ladder/`)

| Script | Runs on | Does |
|---|---|---|
| `pod-create.sh <gpuTypeId> [dc] [name]` | controller | GraphQL deploy with PUBLIC_KEY, 22/tcp, devel image; prints id + costPerHr |
| `pod-addr.sh <podId>` | controller | prints `<ip> <port>` of the public ssh mapping; exit 1 while booting |
| `pod-prep.sh` | pod | background source build (UI off) + aria2 model download, then `pod-up.sh`; writes PREP_DONE or `!!` |
| `pod-up.sh` | pod | volume-first bring-up; fallback build/download now UI-off + aria2; writes env.json, health-checks |
| `cap-guard.sh <podId> <threshold-file>` | controller | spend guard; threshold re-read each loop; stop by pid |
| `pod-column.sh <podId> <pod.addr> <tag> <env.json> [hold-dir]` | controller | wait for PREP_DONE, tunnel, run one column, salvage log, terminate |

## Bring-up (one shot)

```bash
S=/path/to/scratch   # per-run scratch, outside ladder/
# 0. the cap, in a FILE (the guard re-reads it; sed on a literal does not reach a running loop)
echo 50 > $S/cap-threshold
# 1. create (A100 example; add EU-RO-1 + VOLUME_ID=jo8roirsw9 for a 4090 volume run)
./ladder/pod-create.sh "NVIDIA A100 80GB PCIe" | tee $S/create.json      # note id, costPerHr
POD=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["data"]["podFindAndDeployOnDemand"]["id"])' $S/create.json)
# 2. guard FIRST, then wait for ssh
nohup ./ladder/cap-guard.sh $POD $S/cap-threshold > /dev/null 2>&1 &  echo "guard pid $!"
until ./ladder/pod-addr.sh $POD > $S/pod.addr; do sleep 20; done; read HOST PORT < $S/pod.addr
# 3. prep on the pod (build + download in parallel, then pod-up)
scp -i ~/.ssh/runpod_ladder -o BatchMode=yes -P $PORT ladder/pod-up.sh ladder/pod-prep.sh root@$HOST:/root/
ssh -i ~/.ssh/runpod_ladder -o BatchMode=yes -p $PORT root@$HOST \
  'MODEL_REPO=unsloth/Qwen3.8-27B-GGUF MODEL_FILE=Qwen3.8-27B-Q8_0.gguf CUDA_ARCH=80 \
   nohup bash /root/pod-prep.sh > /root/pod-prep.log 2>&1 &'
# 4. column: waits for PREP_DONE, tunnels on 18082, runs grid-column.sh, terminates the pod
scp -i ~/.ssh/runpod_ladder -o BatchMode=yes -P $PORT root@$HOST:/workspace/ladder/env.json $S/env.json  # after PREP_DONE; edit pod/effort fields
SUBJECT_EXTRA='{"chat_template_kwargs":{"reasoning_effort":"low"}}' \
  nohup ./ladder/pod-column.sh $POD $S/pod.addr qwen38-27b-q8-low $S/env.json $S/hold > $S/column.log 2>&1 &
```

`env.json` is a receipt input, not optional. For a model swap on a live
pod: kill the pid in `/workspace/ladder/llama-server.pid`, rerun
`pod-up.sh` with the new MODEL_REPO/MODEL_FILE, re-tunnel.

Sanity before spending anything on a column:

```bash
curl -s http://127.0.0.1:18082/v1/models | python3 -m json.tool
```

## Pod-create checklist (what `pod-create.sh` encodes)

1. **Image**: `runpod/pytorch:*-devel`. **Never `nvidia/cuda` images;
   they come up with no networking on RunPod.**
2. **No container start command**: overriding eats `/start.sh`, no sshd.
3. **Expose 22/tcp at create**; ports cannot be added later.
4. **env `PUBLIC_KEY`** = contents of `~/.ssh/runpod_ladder.pub`.
5. **Volume only for 4090/EU-RO-1 runs**; A40/A100 go without it,
   so container disk ≥ 90 GB (Q8 27B GGUF is ~29 GB, plus build tree).
6. Start the cap guard before anything else is spending.

## Gotchas index

| Gotcha | Consequence if forgotten |
|---|---|
| rest.runpod.io NXDOMAIN | every REST call fails; use GraphQL |
| PUBLIC_KEY env missing (GraphQL path) | pod boots, no sshd, $ burned until noticed |
| nvidia/cuda images: no networking | dead pod, re-create |
| ports fixed at create | dead pod, re-create |
| no dockerStartCmd override | silently ignored; bring up via ssh |
| EU-RO-1 has no 48 GB GPUs | deploy returns SUPPLY_CONSTRAINT; drop dataCenterId and the volume |
| b10380 release binaries deleted | source build, ~12 min |
| prebuilt UI tarball mismatch | cmake fails; UI off flags |
| CUDA arch unpinned | builds every arch, 3x slower |
| `hf download` unauthenticated | ~0 MB/s; aria2c |
| cap guard threshold as a literal | a raised cap never reaches the loop; pod killed at the old cap |
| `pkill -f <guard pattern>` | matches your own shell; self-kill (three diaries) |
| column log written into `ladder/` | published to scutbench within 10 min |
| nvcc off PATH in non-login shells | CUDA build fails mysteriously |
| hermes tool shells rebuild PATH from login profile | bind commands via `~/.local/bin` (see hermes-drive.sh) |
| controller repo venv is `.venv` but scripts say `$REPO/venv` | symlink `venv -> .venv` on a fresh controller |
| buyer wallet cap_daily = 3.50 (per-tx 0.10) | a third rung same day may trip CapExceeded by design |

## Teardown

- Archive rung evidence off the pod BEFORE terminate (`rung-*/`,
  `env.json`, `llama-server*.log`). `pod-column.sh` salvages the server
  log and terminates; verify with `{ myself { pods { id } } }` that the
  account shows zero pods, then let the guard exit on its own.
- On a volume run, copy anything worth caching to `/workspace` first.
- Kill the controller-side tunnel by pid
  (`pgrep -f 'L 18082:'`), not by `pkill -f`.

## Status

2026-08-15: `pod-up.sh` volume path ran clean on a live pod.
2026-12-05/06: cst-b1v6 A100 run, GraphQL path, source build, aria2:
two 13/13 columns (qwen-concept-27b-q8-low, qwen38-27b-q8-low). The
scripts here are those run scripts promoted and generalized
(cst-e8p3); `pod-create.sh`, `pod-addr.sh`, `cap-guard.sh`,
`pod-prep.sh`, `pod-column.sh` have not yet been exercised end to end
in this exact form. First real use should note any drift here.
