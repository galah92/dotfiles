---
name: tau-hpc
description: Connect to TAU HPC servers for experiments. Supports Power SLURM (slurmlogin.tau.ac.il), CS SLURM (slurm-client.cs.tau.ac.il) for research scratch and TML/APDL course jobs, and direct SSH (rack-mad-01.cs.tau.ac.il) for MASS. Use when user wants to run experiments, submit jobs, connect to TAU VPN, use cluster storage, or SSH to TAU servers.
---

# TAU HPC

Everything operational is wrapped in the **`tau` CLI** (`~/.local/bin/tau`; run `tau --help` or `tau <target> <subcmd> --help` for full subcommands: `vpn`, `dash`, `template`, `status`, `logs`, `wait`, `requeue`, `put`, `get`, and native remote passthrough). Never call bare `ssh`/`scp` on CS (`slurm-client.cs.tau.ac.il` rotates host keys across load-balanced nodes, so never rely on `tmux` there either—use Slurm `--dependency=afterok:<id>` or local VM `tmux`). Credentials default to `TAU_USERNAME`/`TAU_PASSWORD` (fallback: `~/.config/tau-hpc/env`); never print credentials or cookies.

## Compute routing (run `tau dash` first)

| Tier / Target | Host | Best for | Working directory |
|---|---|---|---|
| **Local L4** (24 GB) | *(this VM)* | `<15 min` debug, `--self_test`, quick probes (0 queue, 0 VPN) | `~/research/<topic>` |
| **`power`** | `slurmlogin.tau.ac.il` | **Monolithic `1–8h` non-preemptible jobs** (`gpu-tad-pool` A100/H100, persistent `/scratch300`, no Sunday wipes) + durable backup for CS checkpoints | `/scratch300/galaharoni` |
| **`cs`** | `slurm-client.cs.tau.ac.il` | **High-throughput parallel sweeps** (`killable` L40S/A6000/3090/A5000 with `--requeue` + checkpointing; 16 TB scratch) | `/specific/scratches/scratch/galaharoni` |
| `tml` / `apdl` | `slurm-client.cs.tau.ac.il` | Course storage (`tml-0368-4075` / `APDL2526a`) | course dir |
| `mass` | `rack-mad-01.cs.tau.ac.il` | Direct SSH (fail2ban locks ~30 min on bad password—never retry) | regular home |

- **Check live capacity & quota first:** `tau dash` shows Local GPU, VPN TTL, Power's `gpu-tad-wolf_v2` quota (`0.25_656c_40g` shared 10-GPU cap) + disjoint `gpu-tad-pool` vs. `gpu-general-pool` slots, CS free GPUs with free RAM/CPUs, running ETAs, and 24h failures. If Power's quota is `FULL`, route straight to CS.
- **Parallelize by default:** Shard multi-seed/multi-arm sweeps across free GPUs and save per-seed JSONs incrementally; leave queue headroom (<40–50 queued jobs per project).
- **Local VM guardrails:** At most 1 heavy GPU process on the Local L4 at a time, and never run `>16 GiB` CPU-RAM jobs on the 31 GiB VM (OOM reboots drop VPN and break NVIDIA kernel modules). Keep side-channel status checks (e.g. `/btw`) fast and synchronous (`tau dash`).

## End-to-end workflow & monitoring (zero polling tokens)

```bash
tau vpn status                          # connect with 'tau vpn <6-DIGIT-OTP>' if disconnected (ask user; never duplicate)
tau dash                                # pick cluster & check Power quota / free node RAM+CPUs
tau cs put proj/src proj/scripts rproj/ # multi-file rsync (auto-excludes .git/.venv/caches; no nested src/src)
JID=$(tau cs -C rproj sbatch --parsable scripts/cs_train.sbatch)  # generate new scripts via 'tau template <power|cs>'
tau cs wait "$JID" && tau cs get rproj/results/run.json rproj/results/run_eval.json proj/results/
```

- **Default monitoring (single jobs & standard waves):** Run the chained `tau <t> wait && tau <t> get` in **one native non-blocking background command or event monitor** (notification timeout above expected ETA) and **yield your turn** immediately. Never poll SLURM in a loop or with repeating timers. `tau wait` exits `0`=done, `1`=fail/missing (prints failure log tails to `stderr`), `124`=timeout, `3`=VPN drop, `130`=SIGINT; ignores `CANCELLED` unless `--fail-on-cancel`; auto-heals `[HW_PREFLIGHT_FAIL]` `requeuehold` jobs; and supports `--until-log <REGEX>` (waits for all explicit IDs unless `--any`; `tau all wait` accepts `cs:<id>`/`power:<id>` or regexes).
- **Split fast JSONs from slow checkpoints:** Pull small result JSONs in the chained `wait && get` so metrics arrive in seconds; pull large checkpoints (`ckpt.pt`, 80+ MB over TAU VPN) in a separate background transfer or keep them on Power `/scratch300`.
- **When to use a lightweight/fast background subagent:** Only when you genuinely need autonomous mid-flight wave ops (submitting follow-ups, ~5 min wedged-node checks for `0`-byte logs / ~0s `AveCPU` like `compute-0-284`, or heavy off-context post-processing).
- **Progress visibility:** Emit flushed `[PROGRESS] step=X/Y eta=Zm` lines in long loops for `tau dash` ETAs (`ep X/Y` and `step X/Y` also auto-parse), and handle early stopping inside the training script.

## Cluster quirks & guardrails

- **VPN (shared across all VM sessions):** TAU's GlobalProtect gateway drops tunnels after **24 hours** (reboots or transient `hipreportcheck.esp` timeouts also kill them) and disables cookie reuse, so every reconnect needs a fresh 6-digit OTP. Split tunnel routes `132.66.0.0/16` and `132.67.0.0/16` via `tun0` (`TAU_EXTRA_VPN_HOSTS` for extras).
- **Power (`power`):** Default `$HOME` does not exist—start scripts from `tau template power` (`export HOME=/scratch300/galaharoni`). `/powerapps/share/bin/python3` is broken (use `/usr/bin/python3` or a venv). Account `gpu-tad-wolf_v2` on `gpu-tad-pool` (A100s + `compute-0-62` H100s) has a shared 10-GPU cap on QOS `0.25_656c_40g` (`MaxTRESPA=gres/gpu=10`; `owner` QOS is separate; use `gpu-general-pool` + `public` only intentionally). Check `sbatch --test-only` and request realistic `--mem` (e.g. `40G`).
- **CS (`cs`):**
  - **Quotas & Sunday maintenance:** CS `$HOME` has a tiny **6 GB / 102k-inode quota**—never put datasets, venvs, or caches there. Use `/specific/scratches/scratch/galaharoni` (16 TB) and unpack a shared `venv.tar` onto node-local `/tmp/galaharoni-*` (`tau template cs` unpacks under `flock` and fails fast if missing; after a purge, rebuild once with `uv` and atomically `tar -cf "$TAR.tmp.$$" ... && mv -n "$TAR.tmp.$$" "$TAR"`). **Sunday ~00:00–04:30 UTC maintenance can temporarily stall `slurmctld` and periodically wipes CS scratch**—sync finished results off CS scratch promptly.
  - **Partitions:** `gpu-research` / `killable` (1d: L40S, A6000, 3090/2080, A5000, V100; always `--requeue` + checkpoints) and `gpu-students` / `studentkillable`. Verify live associations with `sacctmgr -n -P show assoc where user=galaharoni format=Account,Partition`.
  - **Self-healing preflight (never hardcode static `--exclude=` graveyards):** CS has `HealthCheckInterval=0`. Use `tau template cs` (checks `/tmp`, `nvidia-smi`, `mp.Lock()` `/dev/shm`, and CUDA matmul+SVD, then calls `scontrol requeuehold`—never `scontrol update ExcNodeList` on a `RUNNING` job). If VPN drops during preflight, held jobs stay `PD (JobHeldUser)` until `tau cs requeue <id>` or `tau cs wait` runs.
  - **Misc:** Support `fp16 + GradScaler` alongside `bf16` (unlocks V100/2080 nodes); run large `float64` linear solves on CPU; `scontrol show node` needs comma-separated names (`n-601,n-501`); on CS login nodes `ls | wc -l` counts columns (use `find`).
- **Safety:** Avoid moving huge raw datasets over TAU VPN (download directly on cluster). Inspect remote jobs/files before modifying or deleting; never submit/cancel when only asked to inspect or advise.
