---
name: tau-hpc
description: Connect to TAU HPC Slurm clusters for experiments — Power (slurmlogin.tau.ac.il) and CS (slurm-client.cs.tau.ac.il) — plus TAU GlobalProtect VPN. Use when asked to run experiments, submit/monitor Slurm jobs, check GPU capacity or quotas, transfer files, or connect to TAU VPN.
---

# TAU HPC

Everything operational is wrapped in the **`tau` CLI** (`~/.local/bin/tau`; run `tau --help` or `tau <target> <subcmd> --help` for `vpn`, `dash`, `submit`, `status`, `logs`, `wait`, `requeue`, `put`/`push`, `get`/`pull`, and native remote passthrough). Never call bare `ssh`/`scp` on CS (`slurm-client.cs.tau.ac.il` rotates host keys across load-balanced nodes, so never rely on `tmux` there—use Slurm `--dep afterok:<id>` or local VM `tmux`). Credentials default to `TAU_USERNAME`/`TAU_PASSWORD` (fallback: `~/.config/tau-hpc/env`); never print credentials or cookies.

## Compute routing (run `tau dash` first)

| Target | Host | Best for | Working directory |
|---|---|---|---|
| **`power`** | `slurmlogin.tau.ac.il` | **Monolithic `1–8h` non-preemptible runs** (`gpu-tad-pool` A100/H100, persistent `/scratch300`, no wipes) + durable backup | `/scratch300/galaharoni` |
| **`cs`** | `slurm-client.cs.tau.ac.il` | **Parallel sweeps** (`killable` L40S/A6000/3090/A5000 with `--requeue` + checkpointing; 16 TB scratch) | `/specific/scratches/scratch/galaharoni` |

- `tau dash` shows Local GPU, VPN TTL, Power's shared 10-GPU `gpu-tad-pool` quota, CS free GPUs/RAM/CPUs, `$HOME`/`/scratch300` storage, running ETAs, and 24h issues. If Power's quota is `FULL`, route straight to CS. Shard sweeps across free GPUs (<40–50 queued jobs/project) and save per-seed JSONs incrementally.

## End-to-end workflow (zero polling tokens)

```bash
tau vpn status                                          # connect via 'tau vpn <6-DIGIT-OTP>' if disconnected (ask user; never duplicate)
tau dash                                                # VPN TTL, Power quota, free CS GPUs/RAM/CPUs, storage, ETAs ('tau cs dash' for fast single-cluster)
tau cs put proj/src proj/requirements.txt rproj/        # multi-file rsync (--mkpath; auto-excludes .git/.venv/caches; no nested src/src)
JID=$(tau cs submit -C rproj --name run1 --gpus 1 --constraint "l40s|a6000|geforce_rtx_3090" -- python -m src.train --out results/run1.json)
tau cs wait "$JID" && tau cs get rproj/results/run1.json proj/results/
```

- **Submitting jobs:** Prefer `tau <cs|power> submit` over writing `.sbatch` files—it auto-creates `logs/`, injects the canonical CS preflight + node-local `/tmp` `uv` venv (from `requirements.txt` if present, or `--py ...`) or Power `HOME=/scratch300/...` + `.venv`, sets `PYTHONUNBUFFERED=1`/`OMP_NUM_THREADS`/`PYTORCH_CUDA_ALLOC_CONF`, supports `--gpus` (`1`, `0`, `H100:1`), `--constraint`, `--partition`, `--qos`, `--cpus`, `--mem`, `--time`, `--dep`, `--exclude`, `--sbatch=--flag=val`, `--dry-run`, `-c`, and prints raw `JOBID` to `stdout`.
- **Monitoring & logs:** Chain `tau <t> wait && tau <t> get <small_results>` in **one native non-blocking background command** and yield immediately (never poll in loops or timers; pull large checkpoints separately). Use `wait --any <ids...>` to wake as soon as **any** job completes (prints completed + still-active IDs so you can inspect/pull incrementally and re-wait on the rest), or separate background `wait && get` tasks for 2–5 independent experiments; pass `--no-fail-fast` on large CS `killable` sweeps. Exit codes: `0`=done (or `--any` / `--until-log REGEX` matched), `1`=fail/missing (prints failure tails + `0:53`/prolog hints to `stderr`), `3`=VPN drop, `124`=timeout (default 8h), `130`=SIGINT. `tau wait` auto-heals `[HW_PREFLIGHT_FAIL]` `requeuehold` jobs, warns once on `0`-byte logs after ≥6m, and accepts `cs:<id>`/`power:<id>` with `tau all wait`. Inspect logs across jobs in one call with `tau <t> logs -n 20 -g 'PROGRESS|STAGE' <ID...>`; use `tau <t> -c '<shell>'` for remote shell snippets (never `run`/`exec`/`ssh`).
- **Progress ETAs:** Emit flushed `[PROGRESS] step=X/Y eta=Zm` lines (`ep X/Y` and `step X/Y` also auto-parse) for live `tau dash` ETAs.

## Cluster quirks & guardrails

- **VPN (shared across VM sessions):** Drops after **24h** with no cookie reuse—every reconnect needs a fresh 6-digit OTP (`TAU_EXTRA_VPN_HOSTS` for extra split-tunnel hosts).
- **Power (`power`):** Default `$HOME` does not exist (`tau power submit` sets `HOME=/scratch300/galaharoni`) and `/powerapps/share/bin/python3` is broken (use `.venv` or `/usr/bin/python3`). Pass `--partition gpu-general-pool --qos public` only intentionally.
- **CS (`cs`):**
  - **Storage & Python envs:** CS `$HOME` has a **6 GB / 102k-inode quota**—keep datasets, venvs, and caches off `$HOME` (only `~/.local/bin/uv` belongs there). Keep `UV_CACHE_DIR` and `HF_HOME` on node-local `/tmp` (default in `tau cs submit`)—never point either at CS scratch NFS during parallel sweeps. Put `--extra-index-url` + all deps in a **single** `requirements.txt` (never two `uv pip install` calls, which clobbers CUDA PyTorch with default PyPI). **Sunday ~00:00–04:30 UTC maintenance can stall `slurmctld` and periodically wipes CS scratch**—sync finished results off promptly.
  - **Bad nodes (`HealthCheckInterval=0`):** Never hardcode static `--exclude=` graveyards—let `tau cs submit` + `tau cs wait` auto-exclude failed nodes (or recover held/wedged jobs in bulk with `tau cs requeue <id...>`).
- **Safety:** Download large datasets/models directly on-cluster rather than pushing over TAU VPN. Inspect remote jobs/files before modifying or deleting; never submit/cancel when only asked to inspect or advise.
