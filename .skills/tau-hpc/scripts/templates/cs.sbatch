#!/bin/bash
# TAU CS killable job with self-healing GPU+/dev/shm+/tmp preflight & local /tmp venv unpack.
# Pair with 'tau cs wait' (auto-excludes [HW_PREFLIGHT_FAIL] nodes and releases requeuehold jobs)
# or recover held jobs manually with 'tau cs requeue <job_id>'.
#SBATCH --account=gpu-research
#SBATCH --partition=killable
#SBATCH --gres=gpu:1
#SBATCH --constraint="l40s|a6000"
#SBATCH --cpus-per-task=8
#SBATCH --mem=32G
#SBATCH --time=08:00:00
#SBATCH --requeue
#SBATCH --open-mode=append
#SBATCH --output=logs/%x-%j.out
set -euo pipefail
cd "${SLURM_SUBMIT_DIR:-/specific/scratches/scratch/galaharoni}" && mkdir -p logs
export PATH="$HOME/.local/bin:$PATH" PYTHONUNBUFFERED=1
export HF_HOME="${HF_HOME:-/tmp/galaharoni-hf}" HF_HUB_OFFLINE=1 HF_DATASETS_OFFLINE=1

VENV_TAR="${VENV_TAR:-/specific/scratches/scratch/galaharoni/cache/venv_llm_cu121.tar}"
NODE_VENV="/tmp/galaharoni-venv"

requeue_bad_node() {
  echo "[HW_PREFLIGHT_FAIL] reason=$1 node=$(hostname) restart=${SLURM_RESTART_COUNT:-0}"
  [ "${SLURM_RESTART_COUNT:-0}" -lt 5 ] && scontrol requeuehold "$SLURM_JOB_ID" && exit 0
  exit 99
}

TMP_GB=$(df -BG --output=avail /tmp | tail -1 | tr -dc '0-9')
[ "${TMP_GB:-0}" -ge 15 ] || requeue_bad_node "low-tmp-${TMP_GB:-0}G"
GPU=$(timeout 15 nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -1 || true)
[ -n "$GPU" ] || requeue_bad_node "nvidia-smi-failed"
echo "== $(date -Is) host=$(hostname) job=$SLURM_JOB_ID restart=${SLURM_RESTART_COUNT:-0} gpu=${GPU} =="

if [ -f "$VENV_TAR" ]; then
  (
    flock -x 201
    if [ ! -f "$NODE_VENV/.ready" ]; then
      rm -rf "$NODE_VENV" && mkdir -p "$NODE_VENV"
      timeout 300 tar -xf "$VENV_TAR" -C "$NODE_VENV" && touch "$NODE_VENV/.ready"
    fi
  ) 201>"/tmp/galaharoni-venv.lock" || requeue_bad_node "venv-unpack-failed"
fi
PY="${PY:-$NODE_VENV/bin/python}"
if [ ! -x "$PY" ]; then
  echo "[SETUP_ERROR] Python not found at $PY (VENV_TAR=$VENV_TAR missing — rebuild on scratch with uv + atomic tar)" >&2
  exit 1
fi
timeout 60 "$PY" -c "import multiprocessing as mp, torch; mp.Lock(); assert torch.cuda.is_available(); x=torch.randn(512,512,device='cuda'); (x@x).sum().item(); torch.linalg.svd(x[:64,:64]); print('CUDA+SHM OK')" 2>/dev/null || requeue_bad_node "torch-shm-preflight"
"$PY" -m src.train "$@"
