#!/usr/bin/env bash
# Run ON the pod: source-build llama-server (UI off) in the background while
# the model downloads with aria2, then hand off to pod-up.sh (cst-e8p3, from
# cst-b1v6 prep5.sh). Copy in with pod-up.sh, run under nohup, poll the log
# for PREP_DONE or a line starting with "!!".
#
#   MODEL_REPO=unsloth/Qwen3.8-27B-GGUF MODEL_FILE=Qwen3.8-27B-Q8_0.gguf \
#   CUDA_ARCH=80 nohup bash /root/pod-prep.sh > /root/pod-prep.log 2>&1 &
#
# CUDA_ARCH: 80 = A100, 86 = A40, 89 = 4090. Build is ~12 min on 96 cores.
set -uo pipefail
export PATH="/usr/local/cuda/bin:$PATH"
MODEL_REPO="${MODEL_REPO:?}"; MODEL_FILE="${MODEL_FILE:?}"
CUDA_ARCH="${CUDA_ARCH:-80}"; LLAMA_CPP_TAG="${LLAMA_CPP_TAG:-b10380}"; CTX="${CTX:-65536}"
WORK=/workspace/ladder; mkdir -p "$WORK"; cd "$WORK"
command -v cmake  >/dev/null || { apt-get update -qq && apt-get install -y -qq cmake build-essential aria2 >/dev/null 2>&1; }
command -v aria2c >/dev/null || apt-get install -y -qq aria2 >/dev/null 2>&1
[ -d llama.cpp ] || git clone -q --depth 1 --branch "$LLAMA_CPP_TAG" https://github.com/ggml-org/llama.cpp
if [ ! -x llama.cpp/build/bin/llama-server ]; then
  ( cmake -S llama.cpp -B llama.cpp/build -DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES="$CUDA_ARCH" \
      -DLLAMA_BUILD_UI=OFF -DLLAMA_USE_PREBUILT_UI=OFF > build.log 2>&1 \
    && cmake --build llama.cpp/build -j"$(nproc)" --target llama-server >> build.log 2>&1 \
    && echo BUILD_OK >> build.log ) &
else
  echo BUILD_OK > build.log
fi
if [ ! -f "/root/$MODEL_FILE" ] && [ ! -f "$WORK/$MODEL_FILE" ]; then
  echo "== $(date -u +%FT%TZ) download start $MODEL_REPO/$MODEL_FILE"
  aria2c -x8 -s8 -c --summary-interval=60 --file-allocation=none -d /root -o "$MODEL_FILE" \
    "https://huggingface.co/$MODEL_REPO/resolve/main/$MODEL_FILE" > /root/dl.log 2>&1
  echo "== $(date -u +%FT%TZ) download rc=$?"; ls -l "/root/$MODEL_FILE" || { echo "!! download failed"; exit 1; }
fi
while ! grep -q BUILD_OK build.log 2>/dev/null; do
  grep -q "Error" build.log 2>/dev/null && { echo "!! build failed"; grep -n Error build.log | head; exit 1; }
  sleep 15
done
echo "== $(date -u +%FT%TZ) build ok"
MODEL_REPO="$MODEL_REPO" MODEL_FILE="$MODEL_FILE" CTX="$CTX" LLAMA_CPP_TAG="$LLAMA_CPP_TAG" \
  bash /root/pod-up.sh && echo PREP_DONE || echo "!! pod-up failed"
