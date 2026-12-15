#!/usr/bin/env bash
# New study from the unmodified, pack-migrated v5 step 425 actor.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
run=${1:?usage: run_exit_study.sh NEW_RUN_DIR [--resume]}
if [[ $# == 1 ]]; then
    args=(--initial "${START:-runs/combo-curriculum-20261213/initial.pt}")
elif [[ $# == 2 && $2 == --resume ]]; then
    args=(--resume)
else
    echo 'Expected NEW_RUN_DIR or RUN_DIR --resume' >&2
    exit 2
fi
export PYTHONPATH=python OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
exec .venv/bin/python -u -m hearth_env.training.exit_study \
    --run-dir "$run" "${args[@]}" --prior "${PRIOR:-runs/study-v5-combo-20261212}" \
    --minutes "${MINUTES:-720}" --iterations "${ITERATIONS:-10000}" \
    --workers "${WORKERS:-32}" --threads 4 --games "${GAMES:-48}" \
    --eval-every "${EVAL_EVERY:-25}" --eval-groups "${EVAL_GROUPS:-72}"
