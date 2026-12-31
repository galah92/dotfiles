---
name: israel1
description: Connect to and run workloads on the NVIDIA Israel-1 DGX H100 SuperPOD cluster (TAU VPC `tlv01-ib-4`) via Teleport (`tsh`) and Slurm + Enroot/Pyxis. Use when asked to authenticate to Israel-1, check H100 node availability, submit or monitor Slurm jobs, transfer files, or manage containers on `tlv01-ib-4-login`.
---

# NVIDIA Israel-1 (`tlv01-ib-4`)

Dedicated TAU VPC: **19× DGX H100 nodes = 152× H100 80GB HBM3** (`defq`, 8 GPUs / 224 threads / ~1.85 TB RAM / 8× 400 Gb/s IB NDR per node; no preemption, unlimited `--time`, direct outbound HTTPS egress from GPU nodes, no TAU VPN needed). Everything operational is wrapped in **`israel1`** (on `PATH` at `/usr/local/bin/israel1`; run `israel1 --help` or `israel1 <subcmd> --help` for `auth`, `dash`, `submit`, `status`, `logs`, `wait`, `put`, `get`, and direct remote passthrough).

## Authentication (~4h Teleport cert TTL)

Never automate or bypass human MFA. Always check `israel1 auth status` first:
- **Autonomous TAU SMS OTP flow (default):** Run `israel1 auth start` — it uses `TAU_USERNAME`/`TAU_PASSWORD` (env or `~/.config/tau-hpc/env`) to walk `login.nvidia.com` (`galaharoni@tau.ac.il`) + `mfa.tau.ac.il` and trigger a TAU SMS OTP to the user's phone (valid **~3 min**). Ask the user for the SMS code, then **immediately** run `israel1 auth complete <CODE>` (or `israel1 auth otp <CODE>`). Never print credentials or cookies.
- **Browser fallback:** Pass `israel1 auth start --browser` (or automatic fallback if credentials aren't set) → send the `login.nvidia.com` URL (user must sign in as **`galaharoni@tau.ac.il`**, never `@mail.tau.ac.il`) → run `israel1 auth complete '<http://127.0.0.1:...>'` promptly once they paste the callback URL. Use `--force` to refresh before expiry without logging out.
- Running Slurm jobs outlive the 4h cert. For multi-hour runs, chain stages with `--dependency=afterok:<id>` and log metrics externally (e.g. W&B — compute nodes have direct HTTPS egress).

## End-to-end workflow (zero polling tokens)

```bash
israel1 auth status                                          # refresh via 'israel1 auth start' if expired
israel1 dash                                                 # cert TTL, idle 8-GPU nodes + free H100s, storage, running ETAs
israel1 put proj/src proj/pyproject.toml rproj/              # multi-file rsync (--mkpath) under /mnt/lustre/TAU/galaharoni/rproj/
JID=$(israel1 submit -C rproj --name run1 --gpus 1 --time 04:00:00 -- uv run python -m src.train --out results/run1.json)
israel1 wait "$JID" && israel1 get rproj/results/run1.json proj/results/
```

- **Submitting jobs:** Prefer `israel1 submit` over writing throwaway `.sbatch` files — it auto-creates `logs/`, sources `/mnt/lustre/TAU/galaharoni/.env`, prepends `.venv/bin` to `PATH` when present, sets `PYTHONUNBUFFERED=1`, logs to `logs/%x-%j.out`, supports `--gpus`, `--nodes`, `--cpus`, `--mem`, `--time`, `--dep afterok:<id>`, `--exclude <nodes>`, `--sbatch=--flag=val`, `-c '<shell pipeline>'`, and prints raw `JOBID` to `stdout`. (Existing checked-in `.sbatch` scripts still work via `israel1 -C rproj sbatch --parsable ...`.)

- **Monitoring & logs:** Run `israel1 wait "$JID" && israel1 get ...` in **one native non-blocking background command** and yield your turn (never poll in a loop or with repeating timers). Use `israel1 wait --any <ids...>` to wake as soon as **any** job completes (prints completed + still-active IDs so you can pull/inspect incrementally and re-wait on the rest), or separate background `wait && get` tasks for 2–5 independent experiments. Exit codes: `0`=done (or `--any` / `--until-log REGEX` matched), `1`=fail/missing (prints last 15 lines of failure logs + prolog hints to `stderr`), `3`=Teleport cert expired (jobs keep running on Slurm — re-auth and resume `wait`), `124`=timeout (default 8h), `130`=SIGINT. Inspect logs across jobs in one call with `israel1 logs -n 20 -g 'PROGRESS|STAGE' <ID...>`; use `israel1 -c '<shell>'` for remote shell snippets (never `run`/`exec`/`ssh`).
- **Progress ETAs:** Emit flushed `[PROGRESS] step=X/Y eta=Zm` lines (`ep X/Y` and `step X/Y` also auto-parse) for live ETAs in `israel1 dash`.

## Cluster quirks & guardrails

- **Python environments (`uv` preferred):** `uv` is pre-installed on Lustre (`/mnt/lustre/TAU/galaharoni/.local/bin/uv`) with `PATH`, `UV_CACHE_DIR`, `UV_PYTHON_INSTALL_DIR`, `UV_TOOL_DIR`, and `HF_HOME` configured in **`/mnt/lustre/TAU/galaharoni/.env`** (auto-sourced by `~/.profile` and `israel1`; run `source /mnt/lustre/TAU/galaharoni/.env` in `sbatch` scripts). Because Lustre is mounted `rw,flock` over InfiniBand, per-repo `uv` venvs directly under `/mnt/lustre/TAU/galaharoni/<proj>/.venv` hardlink from `UV_CACHE_DIR` in milliseconds and work across all nodes with zero `/home` usage.
  - **Containers (Pyxis + Enroot, optional):** Use when you specifically want an NGC stack. `ENROOT_MOUNT_HOME=no` and `ENROOT_ROOTFS_WRITABLE=no`, so always pass explicit `--container-mounts="/mnt/lustre/TAU/galaharoni:/mnt/lustre/TAU/galaharoni"` (writes outside mounts vanish on exit). Never run `enroot import` on `tlv01-ib-4-login` (`/scratch/enroot` doesn't exist on `lnode`) — import `.sqsh` images inside a short GPU `srun`.
- **Storage:**
  - **`/home/galaharoni` (894 GB shared across ALL TAU users, ~82% full!):** Never store datasets, venvs, caches, `.sqsh` images, or checkpoints here — filling `/home` breaks Slurm for everyone.
  - **`/mnt/lustre/TAU/galaharoni` (374 TB Lustre, ~362 TB free):** Primary workspace (default base for `israel1 -C`, `put`, `get`) for code, venvs, caches, datasets, and checkpoints. Because Israel-1 runs in **~8–10 week cycles** (best-effort, no SLA), sync important final results/checkpoints off-cluster when experiments finish.
  - **`/tmp` on GPU nodes (1.8 TB local NVMe, 1.7 TB free):** User-writable node-local fast scratch (non-durable; copy outputs to Lustre before exit). Note: `/scratch` (28 TB) is `root:root` (`0755`, reserved for `/scratch/enroot`) and not directly user-writable.
- **Slurm (`defq` only; `PrivateData=jobs,users`):** Default time is **1h** (always pass `--time`). Default allocation per GPU is **24 CPUs + ~195 GB RAM** (`DefCpuPerGPU=24, DefMemPerGPU=200000`). `squeue` hides other users' jobs—use `israel1 dash` for cluster H100 availability instead of `squeue -a`. Compute nodes have direct HTTPS egress — download HF models/datasets directly on-cluster rather than pushing over Teleport. Never run training or heavy builds on `tlv01-ib-4-login`.
  - **Excluded nodes:** `israel1 submit` defaults `--exclude` to **`cnode006`** (overheating GPU, excluded until further notice; pass `--exclude ""` to override). When running raw `sbatch`/`srun`, pass `--exclude=cnode006` explicitly.
- **Contacts:** NVIDIA POC Eitan Ganeles (`eganeles@nvidia.com`, `Israel-1-dgxc-cluster-admins@nvidia.com`, Sun–Thu 09:00–17:00 IST); TAU IT (`cs_TAU_NVIDIA_Israel1_Users`) Lev Arie Krapivner (`levk@tauex.tau.ac.il`).
