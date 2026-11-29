#!/usr/bin/env bash
# Run explicitly from the repository root after the operator has checked the GPU.
set -euo pipefail

if [[ $# -lt 2 || $# -gt 3 || ! "$2" =~ ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,49}$ ]]; then
  printf 'Usage: bash scripts/run-a3.sh EXPERIMENT RUN_TAG [REPEATS]\n' >&2
  exit 2
fi

python_cmd=${PYTHON:-python}
root="results/serving/a3/$2"
weights="models/a1-qwen2.5-0.5b-instruct/model.safetensors"
export MSYS_NO_PATHCONV=1 PYTHONDONTWRITEBYTECODE=1
unset A3_DTYPE A3_KV_DTYPE A3_PREFIX_FLAG A3_GPU_UTILIZATION A3_MAX_NUM_SEQS A3_BATCH_TOKENS A2_MAX_NUM_SEQS

docker_cli=(docker)
if [[ -n "${DOCKER_CONTEXT_A3:-}" ]]; then
  docker_cli+=(--context "$DOCKER_CONTEXT_A3")
fi
common=("${docker_cli[@]}" compose --env-file docs/v2/.env.example)
files=(-f docker-compose.yml -f docker-compose.serving.yml -f docker-compose.benchmark.yml)
if [[ "$1" == kv-fp8 ]]; then
  files+=(-f docker-compose.kv-fp8.yml)
fi
files+=(--profile serving --profile benchmark)
compose=("${common[@]}" "${files[@]}")
case "${A3_QUALITY:-0}" in
  0) ;;
  1) "${docker_cli[@]}" image inspect document-ai-inspector:stage6 >/dev/null ;;
  *) printf 'A3_QUALITY must be 0 or 1\n' >&2; exit 2 ;;
esac
if [[ -n "$("${compose[@]}" ps --status running -q vllm)" ]]; then
  printf 'Stop the existing vLLM instance before A3.\n' >&2
  exit 2
fi

"$python_cmd" -m evaluation.serving_tuning prepare --experiment "$1" --run-dir "$root" \
  --repeats "${3:-3}" --git-sha "$(git rev-parse HEAD)"
IFS=$'\t' read -r git_sha digest model revision weights_hash engine < "$root/provenance.tsv"
if ! printf '%s  %s\n' "$weights_hash" "$weights" | sha256sum -c - > "$root/weights-check.log" 2>&1; then
  printf 'Local model missing or SHA-256 differs. See weights-check.log.\n' >&2
  exit 2
fi

slot_compose=()
cleanup() {
  if (("${#slot_compose[@]}")); then
    "${slot_compose[@]}" stop vllm || true
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

while IFS=$'\t' read -r slot seqs arm repeat <&3; do
  directory="$root/$slot"
  evidence="/evidence/a3/$2/$slot"
  # The second env file overrides the public, secret-free template.
  slot_compose=("${common[@]}" --env-file "$directory/server.env" "${files[@]}")
  if command -v nvidia-smi >/dev/null; then
    nvidia-smi --query-gpu=name,driver_version,memory.total,memory.free --format=csv \
      > "$directory/gpu-before.csv" 2>&1 || true
  fi
  start=$SECONDS
  if ! "${slot_compose[@]}" up -d --wait --wait-timeout 180 --force-recreate --no-deps --no-build --pull never vllm \
      > "$directory/startup.log" 2>&1; then
    printf '%s\n' "$((SECONDS-start))" > "$directory/startup.seconds"
    "${slot_compose[@]}" logs --no-color vllm > "$directory/runtime.log" 2>&1 || true
    id=$("${slot_compose[@]}" ps -a -q vllm || true)
    if [[ -n "$id" ]]; then
      "${docker_cli[@]}" inspect --format '{{json .State}}' "$id" > "$directory/runtime-state.json" 2>/dev/null || true
    fi
    if grep -Eqi 'out of memory|no available memory for the cache blocks|less than desired gpu memory utilization' \
        "$directory/runtime.log" || grep -q '"OOMKilled":true' "$directory/runtime-state.json" 2>/dev/null; then
      printf 'startup_memory_error\n' > "$directory/failure.kind"
    else
      printf 'startup_failed\n' > "$directory/failure.kind"
    fi
    break
  fi
  printf '%s\n' "$((SECONDS-start))" > "$directory/startup.seconds"
  id=$("${slot_compose[@]}" ps -q vllm)
  "${docker_cli[@]}" inspect --format '{"Image":{{json .Config.Image}},"Cmd":{{json .Config.Cmd}}}' "$id" \
    > "$directory/runtime.json"
  if [[ "$engine" == v0 ]]; then
    "${docker_cli[@]}" inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$id" \
      | awk '/^(VLLM_USE_V1|VLLM_ATTENTION_BACKEND)=/' > "$directory/runtime-engine.env"
    "${slot_compose[@]}" logs --no-color vllm > "$directory/runtime.log" 2>&1
    if ! "$python_cmd" -m evaluation.serving_tuning verify-runtime --run-dir "$root" --slot "$slot" \
        > "$directory/runtime-check.log" 2>&1; then
      break
    fi
  fi
  if ! "${slot_compose[@]}" run --rm -T --no-deps benchmark --profile paired-a3 \
      --config "$evidence/workload.json" --output "$evidence/performance" --cold \
      --git-sha "$git_sha" --model "$model" --image-digest "$digest" --model-revision "$revision" \
      --server-max-seqs "$seqs" </dev/null > "$directory/benchmark.log" 2>&1; then
    "${slot_compose[@]}" logs --no-color vllm > "$directory/runtime.log" 2>&1 || true
    printf 'benchmark_failed\n' > "$directory/failure.kind"
    break
  fi
  if [[ "${A3_QUALITY:-0}" == 1 && "$repeat" == 1 ]]; then
    mkdir -p "$directory/quality"
    if ! "${slot_compose[@]}" run --rm -T --no-deps --entrypoint python3 benchmark \
      -m evaluation.tuning_quality --output "$evidence/quality/extraction.json" \
      </dev/null > "$directory/quality-extraction.log" 2>&1; then
      "${slot_compose[@]}" logs --no-color vllm > "$directory/runtime.log" 2>&1 || true
      printf 'quality_extraction_failed\n' > "$directory/failure.kind"
      break
    fi
    # Use the pre-built application image to reuse the original DOCX benchmark/scorer.
    rc=0
    "${slot_compose[@]}" run --rm -T --no-deps --pull never \
      -e LLM_MAX_TOKENS=512 -e MLFLOW_DISABLE_TELEMETRY=true \
      -v "$(pwd -W)/$directory/quality:/a3-quality" api \
      python -m evaluation.benchmark --provider vllm --no-mlflow --output /a3-quality/contradictions \
      </dev/null > "$directory/quality-contradictions.log" 2>&1 || rc=$?
    if ((rc > 1)); then
      "${slot_compose[@]}" logs --no-color vllm > "$directory/runtime.log" 2>&1 || true
      printf 'quality_contradictions_failed\n' > "$directory/failure.kind"
      break
    fi
  fi
  "${slot_compose[@]}" logs --no-color vllm > "$directory/runtime.log" 2>&1
  printf 'Completed %s (%s)\n' "$slot" "$arm"
done 3< "$root/slots.tsv"

"$python_cmd" -m evaluation.serving_tuning compare --run-dir "$root"
