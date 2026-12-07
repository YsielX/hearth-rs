#!/usr/bin/env bash
# Compare card encodings on next-state prediction (docs/training.md,
# "状态转移预测与新卡泛化"). Runs every variant for every seed, a few at a time.
#
#   scripts/run_transition_compare.sh DATASET OUTPUT
#
# Environment:
#   TRANSITIONS  training transitions per run            (default 3000000)
#   SEEDS        seeds, space separated                  (default "0 1")
#   PARALLEL     runs at the same time                   (default 2)
#   LOADERS      data loader processes per run           (default 6)
#   VARIANTS     subset of the names below               (default: all but card-vector)
#   VECTORS      file from pretrained_vectors, for card-vector
#   DEVICE       auto, cuda or cpu                       (default auto)
#   PYTHON       interpreter with hearth_env installed   (default .venv/bin/python)
#
# One run needs LOADERS + 1 CPU cores; keep PARALLEL * (LOADERS + 1) within
# the machine. Finished runs are skipped, so the script can be restarted.
set -euo pipefail

repo_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
cd "$repo_dir"

dataset=${1:?usage: run_transition_compare.sh DATASET OUTPUT}
output=${2:?usage: run_transition_compare.sh DATASET OUTPUT}
transitions=${TRANSITIONS:-3000000}
seeds=${SEEDS:-"0 1"}
parallel=${PARALLEL:-2}
loaders=${LOADERS:-6}
variants=${VARIANTS:-"v4-text v5-scripts v5-scripts-text v5-text v5-none"}
device=${DEVICE:-auto}
python=${PYTHON:-.venv/bin/python}

options() {
    case "$1" in
        v4-text) echo "--tensor-schema 4" ;;
        v5-scripts) echo "--tensor-schema 5" ;;
        v5-scripts-text) echo "--tensor-schema 5 --printed-text" ;;
        # The v5 state encoding with text in place of scripts: separates the
        # text/script question from the other differences between v4 and v5.
        v5-text) echo "--tensor-schema 5 --printed-text --effects none" ;;
        v5-none) echo "--tensor-schema 5 --effects none" ;;
        card-vector)
            echo "--tensor-schema 5 --card-vectors --vectors ${VECTORS:?card-vector needs VECTORS}" ;;
        *) echo "unknown variant: $1" >&2; return 1 ;;
    esac
}

for variant in $variants; do options "$variant" > /dev/null; done
mkdir -p "$output"
export OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 PYTHONUNBUFFERED=1

for seed in $seeds; do
    for variant in $variants; do
        run="$output/$variant-s$seed"
        if [[ -f "$run/result.json" ]]; then
            echo "done: $run"
            continue
        fi
        # A run that stopped half way has no result; it starts again.
        rm -rf "$run"
        while (( $(jobs -rp | wc -l) >= parallel )); do wait -n || true; done
        echo "start: $run"
        # shellcheck disable=SC2046
        "$python" -m hearth_env.training.transition_fit \
            --dataset "$dataset" --output "$run" $(options "$variant") \
            --train-transitions "$transitions" --batch-size 32 --attack-keep 0.2 \
            --eval-every 4000 --loader-workers "$loaders" --threads 1 \
            --device "$device" --seed "$seed" > "$run.log" 2>&1 &
    done
done
wait
echo "all runs finished: $output"
