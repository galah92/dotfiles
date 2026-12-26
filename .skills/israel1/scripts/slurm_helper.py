#!/usr/bin/env python3
"""Remote Slurm helper executed on Israel-1 login node via `python3 - <mode> <b64_json>`."""

import base64
import datetime
import glob
import json
import os
import re
import signal
import subprocess
import sys


BAD_24H = ("FAILED", "TIMEOUT", "NODE_FAIL", "OUT_OF_MEMORY")
STATUS_24H = BAD_24H + ("PREEMPTED", "CANCELLED")


def run(cmd, timeout=15):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, 124, "", f"timeout after {timeout}s: {cmd[0]}")


def out(cmd):
    return run(cmd).stdout


def scontrol_fields(jid):
    text = out(["scontrol", "show", "job", jid])
    if not text.strip():
        return {}
    keys = ("JobState", "JobName", "NodeList", "Reason", "StdOut", "StdErr", "Restarts")
    return {k: (m.group(1) if (m := re.search(rf"\b{k}=(\S+)", text)) else "") for k in keys}


def read_tail(path, max_bytes=32768):
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - max_bytes))
            return f.read().decode("utf-8", "replace")
    except OSError:
        return None


def resolve_log(jid, use_err=False, base_dir=""):
    fields = scontrol_fields(jid)
    cand = fields.get("StdErr" if use_err else "StdOut") or (fields.get("StdOut") if use_err else "")
    if cand and cand not in ("(null)", "/dev/null"):
        return cand
    sa = out(["sacct", "-j", jid, "-X", "-n", "-P", "-o", "WorkDir"]).strip()
    dirs = [d for d in dict.fromkeys([*sa.splitlines(), base_dir]) if d and os.path.isdir(d)]
    exts = ("err", "out") if use_err else ("out", "log", "err")
    for d in dirs:
        for ext in exts:
            for pat in (f"{d}/logs/*{jid}*.{ext}", f"{d}/*{jid}*.{ext}", f"{d}/*/logs/*{jid}*.{ext}"):
                hits = sorted(glob.glob(pat))
                if hits:
                    return hits[-1]
    return None


def matches(jid, jname, id_set, pat):
    base = jid.split("_", 1)[0].split(".", 1)[0]
    if id_set and (jid in id_set or base in id_set):
        return True
    if pat and (pat.search(jname) or pat.search(jid)):
        return True
    return not id_set and pat is None


def parse_nodes_text(text):
    """Parse `scontrol show node -o` output into per-node H100 availability records."""
    records = []
    for line in text.splitlines():
        mn = re.search(r"\bNodeName=(\S+)", line)
        mc = re.search(r"\bCfgTRES=(\S+)", line)
        if not (mn and mc):
            continue
        mg = re.search(r"gres/gpu=(\d+)", mc.group(1))
        if not mg:
            continue
        tot = int(mg.group(1))
        ma = re.search(r"\bAllocTRES=(\S+)", line)
        used = int(m.group(1)) if (ma and (m := re.search(r"gres/gpu=(\d+)", ma.group(1)))) else 0
        ms = re.search(r"\bState=(\S+)", line)
        mgres = re.search(r"\bGres=(\S+)", line)
        ct = re.search(r"\bCPUTot=(\d+)", line)
        ca = re.search(r"\bCPUAlloc=(\d+)", line)
        fm = re.search(r"\bFreeMem=(\d+)", line)
        rm = re.search(r"\bRealMemory=(\d+)", line)
        gpu = "H100"
        if mgres and (mgt := re.search(r"gpu:([^:(,]+)", mgres.group(1))) and not mgt.group(1).isdigit():
            gpu = mgt.group(1)
        state = ms.group(1) if ms else "?"
        down = any(b in state for b in ("DOWN", "DRAIN", "FAIL", "NOT_RESPONDING"))
        free_gpus = 0 if down else max(0, tot - used)
        free_cpus = max(0, int(ct.group(1)) - int(ca.group(1))) if (ct and ca) else None
        mem_mb = int(fm.group(1)) if fm else (int(rm.group(1)) if rm else None)
        free_gb = (mem_mb // 1024) if mem_mb is not None else None
        records.append({
            "name": mn.group(1),
            "gpu": gpu,
            "free": free_gpus,
            "tot": tot,
            "state": state,
            "down": down,
            "free_cpus": free_cpus,
            "free_gb": free_gb,
        })
    return records


def _print_nodes():
    recs = parse_nodes_text(out(["scontrol", "show", "node", "-o"]))
    up = [r for r in recs if not r["down"]]
    down = [r for r in recs if r["down"]]
    whole_idle = [r for r in up if r["free"] == r["tot"]]
    partial = [r for r in up if 0 < r["free"] < r["tot"]]
    busy = [r for r in up if r["free"] == 0]
    free_gpus = sum(r["free"] for r in up)
    tot_gpus = sum(r["tot"] for r in up)
    down_gpus = sum(r["tot"] for r in down)
    gpu_model = up[0]["gpu"] if up else "H100"

    dn_s = f" (+{len(down)} drained/{down_gpus} GPUs: {','.join(r['name'] for r in down)})" if down else ""
    print(
        f"  {gpu_model}: free={free_gpus}/{tot_gpus} GPUs | "
        f"whole idle nodes={len(whole_idle)}/{len(up)} | "
        f"partial={len(partial)} | full={len(busy)}{dn_s}"
    )
    if whole_idle:
        names = [r["name"] for r in whole_idle]
        preview = ", ".join(names[:10]) + (f", +{len(names) - 10} more" if len(names) > 10 else "")
        print(f"  Whole 8-GPU idle: {preview}")
    if partial:
        parts = []
        for r in partial:
            tag = f"({r['free_gb']}G,{r['free_cpus']}c)" if (r["free_gb"] is not None and r["free_cpus"] is not None) else ""
            parts.append(f"{r['name']}:{r['free']}/{r['tot']}{tag}")
        print(f"  Partial free:     {', '.join(parts)}")


def _print_storage():
    lines = out(["df", "-h", "/home", "/mnt/lustre/TAU"]).splitlines()
    for ln in lines[1:]:
        cols = ln.split()
        if len(cols) < 6:
            continue
        size, used, avail, pct, mnt = cols[1], cols[2], cols[3], cols[4], cols[5]
        warn = ""
        if mnt == "/home":
            try:
                if int(pct.rstrip("%")) >= 80:
                    warn = "  <-- WARN: shared /home nearly full! Use /mnt/lustre/TAU"
            except ValueError:
                pass
        print(f"  {mnt:18s} {used:>6s}/{size:<6s} ({pct:>4s}, {avail} free){warn}")


def _elapsed_seconds(elap):
    try:
        days, rest = (int(elap.split("-", 1)[0]), elap.split("-", 1)[1]) if "-" in elap else (0, elap)
        p = [int(x) for x in rest.split(":")]
        return days * 86400 + (p[0] * 3600 + p[1] * 60 + p[2] if len(p) == 3 else p[0] * 60 + p[1] if len(p) == 2 else 0)
    except (ValueError, IndexError):
        return 0


def parse_progress(text, elap):
    if text is None:
        return "(no log)"
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if not lines:
        return "(empty log)"
    chosen = next((l[l.find("[PROGRESS]"):] for l in reversed(lines[-40:]) if "[PROGRESS]" in l), None)
    if chosen is None:
        chosen = next(
            (l for l in reversed(lines[-25:]) if re.search(r"\b(eta|ep|epoch|step|iter|done|%|/\d+)\b", l, re.I)),
            lines[-1],
        )
    if "eta" not in chosen.lower():
        m = re.search(r"\b(?:ep(?:och)?|step|iter|done|task)?\s*=?\s*(\d+)\s*/\s*(\d+)\b", chosen, re.I)
        if m:
            esec = _elapsed_seconds(elap)
            done, tot = int(m.group(1)), int(m.group(2))
            if 0 < done < tot and esec >= 30:
                rem = esec * (tot - done) / done
                mins = int(round(rem / 60))
                eta = f"~{int(rem)}s" if rem < 60 else (f"~{mins}m" if mins < 60 else f"~{mins // 60}h{mins % 60:02d}m")
                chosen = f"{eta} left | {chosen}"
    return chosen[:95]


def _query_jobs(user, id_set, pat):
    q = [
        c for ln in out(["squeue", "-u", user, "-h", "-o", "%i|%P|%j|%t|%M|%l|%N|%r|%b"]).splitlines()
        if len(c := ln.split("|")) >= 9 and matches(c[0], c[2], id_set, pat)
    ]
    st_map = (
        dict(
            ln.split("|", 1)
            for ln in out(["squeue", "-u", user, "-t", "PD", "--start", "-h", "-o", "%i|%S"]).splitlines()
            if "|" in ln
        )
        if any(c[3] != "R" for c in q) else {}
    )
    return q, st_map


def _sacct_rows(user, id_set, pat, since="now-24hours", states=None):
    cmd = (
        ["sacct", "-j", ",".join(sorted(id_set)), "-n", "-P", "-X", "-o", "JobID,JobName,State,ExitCode,NodeList,Elapsed"]
        if (id_set and not pat)
        else ["sacct", "-u", user, "-S", since, "-n", "-P", "-X", "-o", "JobID,JobName,State,ExitCode,NodeList,Elapsed"]
    )
    rows = []
    for ln in out(cmd).splitlines():
        cols = ln.split("|")
        if len(cols) >= 6 and matches(cols[0], cols[1], id_set, pat):
            if states is None or any(cols[2].startswith(s) for s in states):
                rows.append(cols)
    return rows


def cmd_dash(cfg):
    _print_nodes()
    _print_storage()
    pat = re.compile(cfg["pattern"]) if cfg.get("pattern") else None
    user = os.environ.get("USER") or cfg.get("user", "galaharoni")
    q, st_map = _query_jobs(user, set(), pat)
    running = [c for c in q if c[3] == "R"]
    pending = [c for c in q if c[3] != "R"]

    print(f"Running ({len(running)}):")
    for c in running:
        prog = parse_progress(read_tail(scontrol_fields(c[0]).get("StdOut", ""), 8192), c[4]) if len(running) <= 20 else ""
        print(f"  {c[0]:10s} {c[2]:22s} {c[6]:12s} {c[4]:>8s}/{c[5]:<8s} | {prog}")
    if not running:
        print("  (none)")
    if pending:
        print(f"Pending ({len(pending)}):")
        for c in pending:
            print(f"  {c[0]:10s} {c[2]:22s} start={st_map.get(c[0], 'N/A'):19s} lim={c[5]:<8s} {c[8]} {c[7]}")
    issues = _sacct_rows(user, set(), pat, states=BAD_24H)
    if issues:
        print(f"24h Issues ({len(issues)}, showing last 8):")
        for c in issues[-8:]:
            tag = "TO" if c[2].startswith("TIMEOUT") else ("OOM" if "OUT_OF_MEMORY" in c[2] else "FAIL")
            print(f"  [{tag:4s}] {c[0]:10s} {c[1]:22s} {c[4]:12s} {c[5]:>8s} {c[2]} ({c[3]})")


def cmd_status(cfg):
    user = os.environ.get("USER") or cfg.get("user", "galaharoni")
    id_set = set(cfg.get("job_ids") or [])
    pat = re.compile(cfg["regex"]) if cfg.get("regex") else None
    q, st_map = _query_jobs(user, id_set, pat)

    print("=== QUEUE ===")
    if q:
        print(f"{'JOBID':>10s} {'PART':>6s} {'NAME':>24s} {'ST':>4s} {'TIME':>10s} {'LIMIT':>10s}  NODELIST(REASON)")
        for c in q:
            loc = c[6] if c[3] == "R" else f"({c[7]})"
            print(f"{c[0]:>10s} {c[1]:>6s} {c[2][:24]:>24s} {c[3]:>4s} {c[4]:>10s} {c[5]:>10s}  {loc}")
    else:
        print("  (none)")
    pending = [c for c in q if c[3] != "R"]
    if pending:
        print("=== PENDING START ===")
        for c in pending:
            print(f"{c[0]:>10s} {c[2][:24]:>24s} {st_map.get(c[0], 'N/A'):>20s}  {c[7]}")
    by_ids = bool(id_set and not pat)
    rows = _sacct_rows(user, id_set, pat, states=None if by_ids else STATUS_24H)[-20:]
    print(f"=== {'SACCT' if by_ids else 'RECENT ISSUES (24h)'} ===")
    for c in rows:
        print(f"{c[0]:>10s} {c[1][:24]:>24s} {c[2]:>14s} {c[3]:>8s} {c[4]:>12s} {c[5]:>10s}")
    if not rows:
        print("  (none)")


def cmd_logs(cfg):
    n_lines, head_mode, use_err, verbose = cfg["lines"], cfg["head"], cfg["err"], bool(cfg.get("verbose"))
    grep_pat = re.compile(cfg["grep"]) if cfg.get("grep") else None
    base_dir = os.path.expandvars(cfg["base_dir"])
    user = os.environ.get("USER") or cfg.get("user", "galaharoni")
    resolved, rc = [], 0

    for t in cfg["targets"]:
        parts = [p.strip() for p in t.split(",") if p.strip()]
        if parts and all(re.fullmatch(r"\d+(_\d+)?", p) for p in parts):
            for jid in parts:
                resolved.append((f"job {jid}", resolve_log(jid, use_err, base_dir)))
            continue
        pat = re.compile(t)
        active_hits = [
            (f"job {c[0]} ({c[1]})", resolve_log(c[0], use_err, base_dir))
            for ln in out(["squeue", "-u", user, "-h", "-o", "%i|%j"]).splitlines()
            if "|" in ln and (c := ln.split("|", 1)) and (pat.search(c[1]) or pat.search(c[0]))
        ]
        if active_hits:
            resolved.extend(active_hits)
            continue
        recent = _sacct_rows(user, set(), pat)
        if recent:
            last = recent[-1]
            resolved.append((f"job {last[0]} ({last[1]})", resolve_log(last[0], use_err, base_dir)))
        else:
            print(f"israel1 logs: {t}: no matching active or 24h job", file=sys.stderr)
            rc = 1

    show_headers = verbose or len(resolved) > 1
    for label, path in resolved:
        if not path or not os.path.isfile(path):
            hint = ""
            if m_id := re.match(r"job (\d+(?:_\d+)?)\b", label):
                srows = _sacct_rows(user, {m_id.group(1)}, None)
                if srows:
                    st, ec, node, elap = srows[-1][2], srows[-1][3], srows[-1][4], srows[-1][5]
                    if ec == "0:53" or st.startswith("NODE_FAIL") or (ec.startswith("0:") and ec != "0:0") or (st.startswith("FAILED") and _elapsed_seconds(elap) <= 5 and not ec.startswith(("1:", "2:", "126:", "127:"))):
                        ex = f"; resubmit with --sbatch=--exclude={node}" if node and node not in ("None", "(null)") else ""
                        hint = f" — {st} ({ec}) on {node} in {elap} (likely broken node prolog/HW kill{ex})"
            print(f"israel1 logs: {label} ({path or 'not found'}): file not found{hint}", file=sys.stderr)
            rc = 1
            continue
        sz = os.path.getsize(path)
        text = read_tail(path, sz if head_mode else (1048576 if grep_pat else 262144))
        lines = text.splitlines() if text else []
        if grep_pat:
            lines = [ln for ln in lines if grep_pat.search(ln)]
        chunk = lines[:n_lines] if head_mode else lines[-n_lines:]
        if show_headers:
            print(f"=== {label} ({path}, {sz} bytes) ===")
        if chunk:
            print("\n".join(chunk))
    return rc


def cmd_poll(cfg):
    user = os.environ.get("USER") or cfg.get("user", "galaharoni")
    id_set = set(cfg.get("job_ids") or [])
    tracked = set(cfg.get("tracked") or [])
    pat = re.compile(cfg["regex"]) if cfg.get("regex") else None
    bad_states = tuple(cfg["bad_states"])
    until_pat = re.compile(cfg["until_log"]) if cfg.get("until_log") else None
    base_dir = os.path.expandvars(cfg.get("base_dir") or "")
    sacct_start = cfg.get("sacct_start") or (
        datetime.datetime.now() - datetime.timedelta(minutes=2)
    ).strftime("%Y-%m-%dT%H:%M:%S")

    active, active_ids, wedged = [], set(), []
    for ln in out(["squeue", "-u", user, "-h", "-o", "%i|%j|%t|%M|%l|%N|%r"]).splitlines():
        cols = ln.split("|")
        if len(cols) >= 7 and matches(cols[0], cols[1], id_set, pat):
            active.append(cols)
            active_ids.add(cols[0])
            if cols[2] == "R" and _elapsed_seconds(cols[3]) >= 360:
                log_p = scontrol_fields(cols[0]).get("StdOut", "")
                if log_p and log_p not in ("(null)", "/dev/null") and (not os.path.isfile(log_p) or os.path.getsize(log_p) == 0):
                    wedged.append({"id": cols[0], "node": cols[5], "elapsed": cols[3]})

    done, bad, cancelled = [], [], []
    for cols in _sacct_rows(user, id_set, pat, since=sacct_start):
        if cols[0] in active_ids:
            continue
        if not (cols[0] in tracked or matches(cols[0], cols[1], id_set, pat)):
            continue
        st = cols[2].split()[0]
        if any(st.startswith(b) for b in bad_states):
            bad.append(cols)
        elif st == "COMPLETED":
            done.append(cols)
        elif st.startswith("CANCELLED"):
            cancelled.append(cols)

    log_hits = {}
    if until_pat:
        cand = {c[0]: c[1] for c in active if c[2] in ("R", "CG")}
        for jid in id_set | {c[0] for c in done}:
            cand.setdefault(jid, jid)
        for jid, jname in cand.items():
            tail = read_tail(resolve_log(jid, False, base_dir), 32768)
            if not tail:
                continue
            for line in reversed(tail.splitlines()):
                if until_pat.search(line):
                    log_hits[jid] = f"{jid}|{jname}|{line[:200]}"
                    break

    print(json.dumps({
        "sacct_start": sacct_start, "active": active, "done": done,
        "bad": bad, "cancelled": cancelled, "log_hits": log_hits, "wedged": wedged,
    }))


MODES = {"dash": cmd_dash, "status": cmd_status, "logs": cmd_logs, "poll": cmd_poll}


def main():
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    mode = sys.argv[1]
    cfg = json.loads(base64.b64decode(sys.argv[2]).decode("utf-8"))
    raise SystemExit(MODES[mode](cfg) or 0)


if __name__ == "__main__":
    main()
