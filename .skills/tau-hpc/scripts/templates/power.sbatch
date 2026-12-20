#!/bin/bash
# Non-preemptible TAU Power job (check 'tau dash' for gpu-tad-wolf_v2 quota first).
# Note: /powerapps/share/bin/python3 is broken — use /usr/bin/python3 or your venv.
#SBATCH --account=gpu-tad-wolf_v2
#SBATCH --partition=gpu-tad-pool
#SBATCH --qos=0.25_656c_40g
#SBATCH --gres=gpu:A100:1
#SBATCH --cpus-per-task=8
#SBATCH --mem=40G
#SBATCH --time=06:00:00
#SBATCH --open-mode=append
#SBATCH --output=logs/%x-%j.out
set -euo pipefail
export HOME=/scratch300/galaharoni PATH="$HOME/.local/bin:$PATH"
export HF_HOME="$HOME/cache/huggingface" HF_HUB_OFFLINE=1 HF_DATASETS_OFFLINE=1 PYTHONUNBUFFERED=1
cd "${SLURM_SUBMIT_DIR:-$HOME}" && mkdir -p logs

PY="${PY:-$HOME/cache/venv/bin/python}"
echo "== $(date -Is) host=$(hostname) job=$SLURM_JOB_ID gpu=$(nvidia-smi --query-gpu=name --format=csv,noheader | head -1) =="
"$PY" -c "import torch; assert torch.cuda.is_available(); print('CUDA OK:', torch.cuda.get_device_name(0))"
"$PY" -m src.train "$@"
