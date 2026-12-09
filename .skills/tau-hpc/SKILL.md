---
name: tau-hpc
description: Connect to TAU HPC servers for experiments. Supports Power SLURM (slurmlogin.tau.ac.il), CS SLURM (slurm-client.cs.tau.ac.il) for research scratch and TML/APDL course jobs, and direct SSH (rack-mad-01.cs.tau.ac.il) for MASS. Use when user wants to run experiments, submit jobs, connect to TAU VPN, use cluster storage, or SSH to TAU servers.
---

# TAU HPC

## Compute routing (check `tau dash` first!)

Route work across all three compute tiers instead of defaulting everything to CS:

| Tier / Target | Host | Best for | Working directory |
|---|---|---|---|
| **Local L4** (24 GB) | *(this VM)* | `<15 min` debug, `--self_test`, 3B single-arm probes (0 queue, 0 VPN) | `~/research/<topic>` |
| **`power`** (default) | `slurmlogin.tau.ac.il` | **Monolithic `1–8h` jobs** (7B/8B evals, long trainings, non-resumable runs; 4 non-preemptible A100/H100 cap, persistent `/scratch300`, no Sunday wipes) + durable backup for CS checkpoints | `/scratch300/galaharoni` |
| **`cs`** | `slurm-client.cs.tau.ac.il` | **High-throughput parallel arrays** (multi-seed/chunk sweeps with `--requeue` + checkpointing; 16 TB scratch) | `/specific/scratches/scratch/galaharoni` |
| `tml` / `apdl` | `slurm-client.cs.tau.ac.il` | Course storage (`tml-0368-4075` / `APDL2526a`) | course dir |
| `mass` | `rack-mad-01.cs.tau.ac.il` | Direct SSH | regular home |

Always run `tau dash` (or `tau nodes`) before choosing CS vs. Power—if Power's `gpu-tad-pool` has free A100/H100 slots, prefer Power for long single jobs instead of queuing behind congested CS L40S nodes.
- **Parallelize by default:** Shard multi-seed or multi-arm sweeps across free Power + CS GPUs and save per-seed JSONs incrementally; never run 3 seeds serially on 1 GPU when free slots exist.
- **Local VM guardrails:** Run at most 1 heavy GPU process on the Local L4 at a time (coordinate across `/swarm` workers), and never run >16 GiB CPU-RAM jobs (such as multi-layer Gram solves) on the 31 GiB local VM (prevents OOM reboots that drop VPN and break NVIDIA kernel modules).
- **Avoid `/btw` background tasks:** Inside `/btw` status checks, keep commands fast and synchronous (`WaitMsBeforeAsync=10000`, e.g. parallel `tau dash`); never let a `/btw` tool call spill into a background task.

Credentials default to `TAU_USERNAME` / `TAU_PASSWORD` (automatic fallback: `~/.config/tau-hpc/env`). Never print credentials or cached cookies.

## VPN (shared across all sessions on this VM)

Never disconnect or duplicate a healthy shared tunnel. Run `vpn-connect.py --help` for full usage:

```bash
VPN="$HOME/dotfiles/.skills/tau-hpc/scripts/vpn-connect.py"
python3 "$VPN" --status       # trust this summary (shows uptime / 24h cutoff); nonzero = disconnected
python3 "$VPN" <6-DIGIT-OTP>  # ask user for OTP when disconnected
```

TAU's GlobalProtect gateway drops tunnels after **24 hours** (and VM reboots or transient hourly `hipreportcheck.esp` timeouts in `openconnect` v9.12 also kill them) and disables reusable portal auth cookies, so every reconnect needs a fresh 6-digit OTP. Split tunnel routes `132.66.0.0/16` and `132.67.0.0/16` via `tun0` (add `TAU_EXTRA_VPN_HOSTS=<host>` if needed).

## Remote commands

Always use `tau` (or `~/.local/bin/tau` if not on `PATH`; see `tau --help`) — never call bare `ssh`/`scp` on CS because `slurm-client.cs.tau.ac.il` rotates host keys across load-balanced nodes (so never rely on `tmux` on `slurm-client` either; use SLURM `--dependency=afterok:<id>` for VPN-safe chaining, or local VM `tmux` running `watch -n 30 tau dash` for live visibility). `tau` reuses SSH connections (`ControlMaster`, 5m). Key subcommands:

```bash
tau dash                                # 1-screen parallel Local GPU + VPN + CS & Power free GPUs + running ETAs + 24h issues
tau nodes                               # live free GPU inventory across Local GPU, CS, and Power
tau cs status 'amt_'                    # compact queue, pending start times, and 24h failures
tau all wait --interval 60 'amt_'       # zero-token multi-cluster block: 0=done, 1=fail, 124=timeout, 3=VPN drop
tau power wait --until-log 'Step 1' 123 # exit 0 immediately on log regex milestone (no schedule polling needed)
tau cs -C my-project -c 'tail -5 job.log'
tau -C my-project sbatch run.sbatch     # default target = power
```

For ETA visibility in `tau dash`, emit a flushed `[PROGRESS]` line in long loops (e.g. `print(f"[PROGRESS] step={i}/{n} eta={eta_m:.0f}m", flush=True)` — `tau dash` also auto-estimates remaining time from `ep X/Y` or `step X/Y`). For multi-job SLURM waves, offload submission, node retries, monitoring, and result syncing to a fresh **`flash`** background runner subagent per wave (`Model="flash"`) blocking on `tau all wait` / `tau cs wait` / `tau power wait` via a background `run_command` (`WaitMsBeforeAsync=500`, `NotificationTimeoutSeconds` >= `--timeout`) — **never** use repeating `schedule` polling timers or keep high-thinking (`inherit`/`/boost`) agents alive just to poll SLURM. Note that `tau wait` ignores `CANCELLED` by default (pass `--fail-on-cancel` if needed). Have the runner check running jobs once ~5 min after launch (or via `--until-log`) and cancel/requeue wedged nodes with `0`-byte logs and ~0s `AveCPU` (e.g. wedged `compute-0-284`). Send a brief milestone update to the parent when each wave/stage finishes.

## Power SLURM (`power`)

Default `$HOME` does not exist on Power—always start batch scripts with:

```bash
export HOME=/scratch300/galaharoni
export PATH=$HOME/.local/bin:$PATH
cd "$HOME"
```

Verified TAD A100 batch template (account cap is 4 GPUs via `MaxGRESPerAccount`; owner pool also has H100s; use `gpu-general-pool` + QOS `public` only intentionally; note `/powerapps/share/bin/python3` is broken—use `/usr/bin/python3` or your venv):

```bash
#SBATCH --account=gpu-tad-wolf_v2
#SBATCH --partition=gpu-tad-pool
#SBATCH --qos=0.25_656c_40g
#SBATCH --gres=gpu:A100:1
#SBATCH --cpus-per-task=8
#SBATCH --mem=48G
#SBATCH --time=06:00:00
export HOME=/scratch300/galaharoni
export PATH="$HOME/.local/bin:$PATH"
export HF_HOME="$HOME/cache/huggingface"
export HF_HUB_OFFLINE=1 HF_DATASETS_OFFLINE=1
```

Before consequential submissions, check live availability with `tau power nodes` / `sbatch --test-only`, and request realistic memory (e.g. `--mem=40G` for 3B jobs so they fit alongside active jobs on shared nodes).

## CS SLURM (`cs`) & MASS

- **Storage & scratch purges (important):** CS `$HOME` has a tiny **6 GB / 102k-inode quota**—never put datasets, venvs, or model caches there! Put project dirs under `/specific/scratches/scratch/galaharoni` (16 TB quota) and unpack a pre-packed `venv.tar` (plus `UV_CACHE_DIR` / `HF_HOME`) onto node-local `/tmp/galaharoni-*` inside batch jobs (avoids slow cold PyPI downloads and quota pressure). **CS scratch can be wiped periodically (observed Sunday ~02:00–04:30 UTC):** sync finished JSONs and small checkpoints off CS scratch (locally or to Power `/scratch300/`) immediately after each wave.
- **Partitions (verified via `sacctmgr`):**
  - `gpu-research` / `killable` (1d: L40S, A6000, RTX 3090/2080, A5000, V100) — always pass `#SBATCH --requeue` and write resumable checkpoints/done-markers.
  - `gpu-students` / `studentkillable` (1d: TITAN, RTX 2080).
  - *(No `cpu-killable` or `gpu-h100-killable` association currently exists; verify live with `sacctmgr -n -P show assoc where user=galaharoni format=Account,Partition` before assuming new ones.)*
- **Node health & self-healing preflight (DO NOT hardcode permanent `--exclude=` graveyards!):**
  - CS has `HealthCheckInterval=0`, so broken nodes stay in the pool until manually drained, while repaired nodes silently become healthy again. **Do not copy stale static `--exclude=` lists across `.sbatch` files** (they starve jobs out of dozens of free GPUs). Instead, put this self-healing GPU + `/tmp` preflight at the top of your single generic `cs_run.sbatch` (before user code; always build/unpack `.venv` onto node-local `/tmp`, never NFS, and set `HF_HUB_OFFLINE=1 HF_DATASETS_OFFLINE=1` once cached):
    ```bash
    TMP_AVAIL_GB=$(df -BG --output=avail /tmp | tail -1 | tr -dc '0-9')
    if [ "${TMP_AVAIL_GB:-0}" -lt 15 ] || ! timeout 15 nvidia-smi -L >/dev/null 2>&1 || ! timeout 60 "$PY" -c "import torch; assert torch.cuda.is_available(); x=torch.randn(512,512,device='cuda'); (x@x).sum().item(); torch.linalg.svd(x[:64,:64])" 2>/dev/null; then
      echo "[HW_PREFLIGHT_FAIL] node=$(hostname) tmp_gb=${TMP_AVAIL_GB:-?} restart=${SLURM_RESTART_COUNT:-0}"
      if [ "${SLURM_RESTART_COUNT:-0}" -lt 5 ]; then
        CUR=$(scontrol show job "$SLURM_JOB_ID" | sed -n 's/.*ExcNodeList=\([^ ]*\).*/\1/p' | head -1)
        EXC=$([ -z "$CUR" ] || [ "$CUR" = "(null)" ] && hostname || echo "$CUR,$(hostname)")
        scontrol update JobId="$SLURM_JOB_ID" ExcNodeList="$EXC" 2>/dev/null || true
        scontrol requeue "$SLURM_JOB_ID" && exit 0
      fi
      exit 99
    fi
    ```
  - Use a **self-populating shared `venv.tar`** on CS scratch (e.g., `/specific/scratches/scratch/galaharoni/cache/venv_llm_cu121.tar`): if present, `tar -xf` onto `/tmp/galaharoni-*` (~5s); if missing (cold start or after Sunday purge), build once with `uv` under `flock` and atomically `tar -cf "$TAR.tmp.$$" ... && mv -n "$TAR.tmp.$$" "$TAR"`.
  - Support `fp16 + GradScaler` fallback alongside `bf16` (unlocks V100/RTX 8000/2080 nodes), and run large `float64` linear solves on CPU Cholesky (Ada/Ampere GPUs throttle FP64 to `1/64`).
  - Leave queue headroom when other workstreams are active (avoid hogging >40–50 queued jobs from one project).
  - On CS login nodes, `ls | wc -l` counts columns—use `find` to count files.
- **MASS** (`rack-mad-01.cs.tau.ac.il`): fail2ban locks out ~30 min on wrong passwords—never retry a bad password.

## Safety & transfers

- Use `tau [target] put <local> <remote>` / `tau [target] get <remote> <local>` (aliases `push` / `pull` also work; uses `rsync -az --partial` excluding `.venv`/`__pycache__`, with `scp -r -C` fallback; relative remote paths resolve under the target's default dir). Avoid transferring huge raw data over TAU VPN—download public datasets directly on the cluster. (`nova.cs.tau.ac.il` is also reachable as an alternate CS SFTP/SSH gateway.)
- Inspect remote jobs/files before modifying or deleting; never submit/cancel jobs when only asked to inspect or advise.
