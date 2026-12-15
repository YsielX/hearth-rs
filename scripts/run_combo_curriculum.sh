#!/usr/bin/env bash
# A separate CPU experiment. Never write the source checkpoint or the PPO run.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
run=${1:?usage: run_combo_curriculum.sh RUN_DIR [--resume]}
if [[ $# == 1 ]]; then
    args=(--initial "${START:-runs/combo-status-425-20261213-nJT4xO/step-000425-fixed-init.pt}")
elif [[ $# == 2 && $2 == --resume ]]; then
    args=(--resume)
else
    echo "Expected NEW_RUN_DIR or RUN_DIR --resume" >&2
    exit 2
fi
export PYTHONPATH=python OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
exec .venv/bin/python -u -m hearth_env.training.combo_study \
    --run-dir "$run" "${args[@]}" --seed 20261213 \
    --split "${SPLIT:-runs/study-v5-combo-20261212/splits/deck_split_manifest.json}" \
    --iterations "${ITERATIONS:-10000}" --minutes "${MINUTES:-720}" \
    --workers "${WORKERS:-24}" --threads 2 --games "${GAMES:-48}" --lab "${LAB:-24}" \
    --samples 3 --world-steps 24 --archive 384 --budget 110 --depth 9 \
    --eval-groups "${EVAL_GROUPS:-18}" --eval-every 20
