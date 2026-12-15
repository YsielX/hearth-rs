#!/usr/bin/env bash
# Launch a separate study from frozen snapshots. Set ROOTS=0 for a paired
# full-pool PPO control in a different directory. Use the same seed for both.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
run=${1:?usage: run_combo_study.sh NEW_RUN_DIR [--resume]}
previous=${PREVIOUS:-runs/study-v5-newdecks-20261212}
earlier=${EARLIER:-runs/study-v5-selfplay-20261211}
start=${START:-$previous/snapshots/step-000031.pt}
args=(--initial-checkpoint "$start" --league-seed
    "$earlier/snapshots/step-000250.pt" "$earlier/snapshots/step-000499.pt" "$start")
if [[ ${2:-} == --resume ]]; then
    args=(--resume)
elif [[ $# != 1 ]]; then
    echo "Expected NEW_RUN_DIR or RUN_DIR --resume" >&2
    exit 2
fi
export PYTHONPATH=python OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 MKL_NUM_THREADS=1
exec .venv/bin/python -u -m hearth_env.training.study \
    --run-dir "$run" "${args[@]}" --seed 20261212 --full-pool --combo-eval \
    --prior-split "$earlier/splits/deck_split_manifest.json" "$previous/splits/deck_split_manifest.json" \
    --reference-checkpoint "$start" --iterations 100000 --max-minutes "${MINUTES:-1440}" \
    --episodes 1024 --workers "${WORKERS:-64}" --threads 8 --batch-size 2048 --device cpu \
    --pool-training --keep-rollouts 32 --max-failures 2000 --deck-sampling archetype \
    --ppo-epochs 1 --learning-rate 1e-4 --tensor-schema 5 --transition-coefficient 0.05 \
    --hidden-coefficient 0.25 --teacher-budget 0 --bc-coefficient 0 --bc-updates 0 \
    --self-play 0.5 --league 0.3 --league-every 25 --league-opponents 3 \
    --sequence-roots "${ROOTS:-64}" --sequence-width 6 --sequence-depth 6 \
    --sequence-budget 256 --sequence-samples 2 --eval-groups 72 --eval-every 25
