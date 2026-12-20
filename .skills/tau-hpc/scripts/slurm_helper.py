#!/usr/bin/env python3
"""Remote Slurm helper executed on TAU Power/CS login nodes via `/usr/bin/python3 - <mode> <b64_json>`."""

import base64
import collections
import glob
import json
import os
import re
import signal
import subprocess
import sys
import time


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
    keys = ("JobState", "JobName", "NodeList", "ExcNodeList", "Reason", "StdOut", "StdErr", "Restarts")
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


def exclude_and_release(jid, add_nodes, wait_pending=True):
    info = scontrol_fields(jid)
    if not info:
        return False, f"job {jid} not found in scontrol"
    if not add_nodes and info["NodeList"] not in ("", "(null)", "None"):
        add_nodes = [info["NodeList"]]
    existing = [] if info["ExcNodeList"] in ("", "(null)", "None") else [
        n.strip() for n in info["ExcNodeList"].split(",") if n.strip()
    ]
    merged = list(dict.fromkeys(existing + [n.strip() for n in add_nodes if n.strip()]))

    if info["JobState"] != "PENDING":
        r = run(["scontrol", "requeuehold", jid])
        if r.returncode != 0:
            return False, f"scontrol requeuehold failed: {(r.stderr or r.stdout).strip()}"
        if wait_pending:
            for _ in range(30):
                time.sleep(0.5)
                cur = scontrol_fields(jid)
                if cur.get("JobState") == "PENDING":
                    info = cur
                    break

    if merged:
        r = run(["scontrol", "update", f"JobId={jid}", f"ExcNodeList={','.join(merged)}"])
        if r.returncode != 0:
            return False, f"scontrol update ExcNodeList failed: {(r.stderr or r.stdout).strip()}"
    r = run(["scontrol", "release", jid])
    if r.returncode != 0:
        return False, f"scontrol release failed: {(r.stderr or r.stdout).strip()}"
    after = scontrol_fields(jid) or info
    return True, f"Requeued job {jid}: state={after['JobState']} ExcNodeList={after['ExcNodeList']} Reason={after['Reason']}"


def _print_nodes(cfg):
    is_power = bool(cfg.get("is_power"))
    acct, qos = cfg.get("power_account", "gpu-tad-wolf_v2"), cfg.get("power_qos", "0.25_656c_40g")
    if is_power:
        mc = re.search(r"gres/gpu=(\d+)", out(["sacctmgr", "-n", "-P", "show", "qos", qos, "format=MaxTRESPA"]))
        cap = int(mc.group(1)) if mc else 10
        tad_used = owner_used = pd_cap = 0
        for ln in out(["squeue", "-A", acct, "-h", "-o", "%t|%q|%b|%r"]).splitlines():
            cols = ln.split("|")
            if len(cols) < 4:
                continue
            mg = re.search(r"gres/gpu(?::[^:]+)*:(\d+)", cols[2])
            ng = int(mg.group(1)) if mg else 0
            if cols[0] == "R":
                if cols[1] == qos:
                    tad_used += ng
                elif cols[1] == "owner":
                    owner_used += ng
            elif cols[0] == "PD" and "MaxGRESPerAccount" in cols[3]:
                pd_cap += 1
        left = max(0, cap - tad_used)
        flag = " [FULL — prefer CS]" if left == 0 else f" ({left} slots open)"
        extra = (f" | {pd_cap} PD MaxGRESPerAccount" if pd_cap else "") + (f" | owner: {owner_used} running" if owner_used else "")
        print(f"  Quota {acct} ({qos}): {tad_used}/{cap} GPUs{flag}{extra}")

    nodes = {}
    for line in out(["scontrol", "show", "node", "-o"]).splitlines():
        mn, mc = re.search(r"NodeName=(\S+)", line), re.search(r"CfgTRES=(\S+)", line)
        if not (mn and mc) or not (mg := re.search(r"gres/gpu=(\d+)", mc.group(1))):
            continue
        tot = int(mg.group(1))
        ma = re.search(r"AllocTRES=(\S+)", line)
        used = int(m.group(1)) if (ma and (m := re.search(r"gres/gpu=(\d+)", ma.group(1)))) else 0
        ms, mf, mgres = re.search(r"State=(\S+)", line), re.search(r"AvailableFeatures=(\S+)", line), re.search(r"Gres=(\S+)", line)
        rm, am = re.search(r"RealMemory=(\d+)", line), re.search(r"AllocMem=(\d+)", line)
        ct, ca = re.search(r"CPUTot=(\d+)", line), re.search(r"CPUAlloc=(\d+)", line)
        fgb = max(0, (int(rm.group(1)) - int(am.group(1))) // 1024) if (rm and am) else None
        fcpu = max(0, int(ct.group(1)) - int(ca.group(1))) if (ct and ca) else None
        gpu = ""
        if mgres and (mgt := re.search(r"gpu:([^:(,]+)", mgres.group(1))) and not mgt.group(1).isdigit():
            gpu = mgt.group(1)
        if not gpu and mf and mf.group(1) != "(null)":
            gpu = mf.group(1).split(",")[0]
        nodes[mn.group(1)] = (gpu or "gpu", max(0, tot - used), tot, ms.group(1) if ms else "?", fgb, fcpu)

    def show_pool(label, part_spec, only_free=False, exclude_nodes=None):
        pnodes = set(out(["sinfo", "-p", part_spec, "-N", "-h", "-o", "%N"]).split())
        if exclude_nodes:
            pnodes -= exclude_nodes
        by_gpu, down = collections.defaultdict(lambda: [0, 0, []]), collections.defaultdict(int)
        for name, (gpu, free, tot, st, fgb, fcpu) in nodes.items():
            if name not in pnodes:
                continue
            if any(b in st for b in ("DOWN", "DRAIN", "FAIL", "NOT_RESPONDING")):
                down[gpu] += tot
                continue
            by_gpu[gpu][0] += free
            by_gpu[gpu][1] += tot
            if free > 0:
                tag = f"({fgb}G,{fcpu}c)" if (fgb is not None and fcpu is not None) else ""
                by_gpu[gpu][2].append(f"{name}:{free}/{tot}{tag}")
        indent = "    " if label else "  "
        if label:
            print(f"  [{label}]")
        shown = 0
        for gpu in sorted(by_gpu, key=lambda g: (-by_gpu[g][0], g)):
            f, t, nlist = by_gpu[gpu]
            if only_free and f == 0:
                continue
            dn = f" (+{down[gpu]} down)" if down[gpu] else ""
            nstr = ", ".join(nlist[:8]) + (f", +{len(nlist) - 8} more" if len(nlist) > 8 else "")
            print(f"{indent}{gpu:20s} free={f:2d}/{t:<3d}{dn:13s} {nstr}")
            shown += 1
        if not shown:
            print(f"{indent}{'(none free)' if only_free else '(no up GPU nodes found)'}")

    if is_power:
        tad_nodes = set(out(["sinfo", "-p", "gpu-tad-pool", "-N", "-h", "-o", "%N"]).split())
        show_pool("gpu-tad-pool", "gpu-tad-pool")
        show_pool("gpu-general-pool (other nodes, free only)", "gpu-general-pool", only_free=True, exclude_nodes=tad_nodes)
    else:
        show_pool("", "killable,studentkillable")


def _parse_elapsed(elap):
    days, elap = (int(elap.split("-", 1)[0]), elap.split("-", 1)[1]) if "-" in elap else (0, elap)
    p = [int(x) for x in elap.split(":")]
    return days * 86400 + (p[0] * 3600 + p[1] * 60 + p[2] if len(p) == 3 else p[0] * 60 + p[1] if len(p) == 2 else 0)


def _fmt_eta(sec):
    if sec < 60:
        return f"~{int(sec)}s"
    mins = int(round(sec / 60))
    return f"~{mins}m" if mins < 60 else f"~{mins // 60}h{mins % 60:02d}m"


def _log_progress(path, elap):
    text = read_tail(path, 8192)
    if text is None:
        return "(no log)"
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if not lines:
        return "(empty log)"
    chosen = next((l[l.find("[PROGRESS]"):] for l in reversed(lines[-40:]) if "[PROGRESS]" in l), None)
    if chosen is None:
        chosen = next((l for l in reversed(lines[-25:]) if re.search(r"\b(eta|ep|epoch|step|class|done|%|/\d+)\b", l, re.I)), lines[-1])
    if "eta" not in chosen.lower():
        m = re.search(r"\b(?:ep(?:och)?|step|iter|class|done|task)?\s*=?\s*(\d+)\s*/\s*(\d+)\b", chosen, re.I)
        if m:
            done, tot, esec = int(m.group(1)), int(m.group(2)), _parse_elapsed(elap)
            if 0 < done < tot and esec >= 30:
                chosen = f"{_fmt_eta(esec * (tot - done) / done)} left | {chosen}"
    return chosen[:95]


def cmd_dash(cfg):
    _print_nodes(cfg)
    pat = re.compile(cfg["pattern"]) if cfg.get("pattern") else None
    user = os.environ.get("USER") or cfg.get("user", "galaharoni")
    running, pending = [], []
    for ln in out(["squeue", "-u", user, "-h", "-o", "%i|%j|%t|%M|%l|%N|%r|%b"]).splitlines():
        cols = ln.split("|")
        if len(cols) >= 8 and (not pat or pat.search(cols[1]) or pat.search(cols[0])):
            (running if cols[2] == "R" else pending).append(cols)

    print(f"Running ({len(running)}):")
    for c in running:
        prog = _log_progress(scontrol_fields(c[0]).get("StdOut", ""), c[3]) if len(running) <= 20 else ""
        print(f"  {c[0]:10s} {c[1]:22s} {c[5]:12s} {c[3]:>8s}/{c[4]:<8s} | {prog}")
    if not running:
        print("  (none)")

    if pending:
        st_map = dict(ln.split("|", 1) for ln in out(["squeue", "-u", user, "-t", "PD", "--start", "-h", "-o", "%i|%S"]).splitlines() if "|" in ln)
        print(f"Pending ({len(pending)}):")
        for c in pending:
            hint = f" [hint: tau {'power' if cfg.get('is_power') else 'cs'} requeue {c[0]}]" if "JobHeldUser" in c[6] else ""
            print(f"  {c[0]:10s} {c[1]:22s} start={st_map.get(c[0], 'N/A'):19s} lim={c[4]:<8s} {c[7]} {c[6]}{hint}")

    issues = []
    for ln in out(["sacct", "-u", user, "-S", "now-24hours", "-n", "-P", "-X", "-o", "JobID,JobName,State,ExitCode,NodeList,Elapsed"]).splitlines():
        cols = ln.split("|")
        if len(cols) >= 6 and (not pat or pat.search(cols[1]) or pat.search(cols[0])):
            if any(cols[2].startswith(k) for k in ("FAILED", "TIMEOUT", "NODE_FAIL", "OUT_OF_MEMORY")):
                tag = "TO" if cols[2].startswith("TIMEOUT") else ("HW?" if cols[5].startswith("00:00:") else "FAIL")
                issues.append(f"  [{tag:4s}] {cols[0]:10s} {cols[1]:22s} {cols[4]:12s} {cols[5]:>8s} {cols[2]} ({cols[3]})")
    if issues:
        print(f"24h Issues ({len(issues)}, showing last 8):")
        print("\n".join(issues[-8:]))


def cmd_status(cfg):
    user = os.environ.get("USER") or cfg.get("user", "galaharoni")
    id_set = set(cfg.get("job_ids") or [])
    pat = re.compile(cfg["regex"]) if cfg.get("regex") else None
    q_rows, pd_ids = [], set()
    for ln in out(["squeue", "-u", user, "-h", "-o", "%i|%P|%j|%t|%M|%l|%R"]).splitlines():
        cols = ln.split("|")
        if len(cols) >= 7 and matches(cols[0], cols[2], id_set, pat):
            q_rows.append(cols)
            if cols[3] == "PD":
                pd_ids.add(cols[0])
    print("=== QUEUE ===")
    if q_rows:
        print(f"{'JOBID':>12s} {'PARTITION':>14s} {'NAME':>24s} {'ST':>4s} {'TIME':>10s} {'LIMIT':>10s}  NODELIST(REASON)")
        for c in q_rows:
            print(f"{c[0]:>12s} {c[1]:>14s} {c[2][:24]:>24s} {c[3]:>4s} {c[4]:>10s} {c[5]:>10s}  {c[6]}")
    else:
        print("  (none)")
    if pd_ids:
        print("=== PENDING START ===")
        for ln in out(["squeue", "-u", user, "-t", "PD", "--start", "-h", "-o", "%i|%j|%S|%R"]).splitlines():
            cols = ln.split("|")
            if len(cols) >= 4 and cols[0] in pd_ids:
                print(f"{cols[0]:>12s} {cols[1][:24]:>24s} {cols[2]:>20s}  {cols[3]}")
    if id_set and not pat:
        print("=== SACCT ===")
        rows = [ln.split("|") for ln in out(["sacct", "-j", ",".join(sorted(id_set)), "-n", "-P", "-X", "-o", "JobID,JobName,State,ExitCode,NodeList,Elapsed"]).splitlines() if "|" in ln]
    else:
        print("=== RECENT ISSUES (24h) ===")
        rows = [
            c for ln in out(["sacct", "-u", user, "-S", "now-24hours", "-n", "-P", "-X", "-o", "JobID,JobName,State,ExitCode,NodeList,Elapsed"]).splitlines()
            if len(c := ln.split("|")) >= 6 and matches(c[0], c[1], id_set, pat)
            and any(c[2].startswith(k) for k in ("FAILED", "PREEMPTED", "TIMEOUT", "OUT_OF_MEMORY", "NODE_FAIL", "CANCELLED"))
        ][-20:]
    for c in rows:
        print(f"{c[0]:>12s} {c[1][:24]:>24s} {c[2]:>14s} {c[3]:>8s} {c[4]:>12s} {c[5]:>10s}")
    if not rows:
        print("  (none)")


def cmd_logs(cfg):
    n_lines, head_mode, use_err, verbose = cfg["lines"], cfg["head"], cfg["err"], bool(cfg.get("verbose"))
    base_dir = os.path.expandvars(cfg["base_dir"])
    user = os.environ.get("USER") or cfg.get("user", "galaharoni")
    resolved, rc = [], 0

    for t in cfg["targets"]:
        parts = [p.strip() for p in t.split(",") if p.strip()]
        if parts and all(re.fullmatch(r"\d+(_\d+)?", p) for p in parts):
            for jid in parts:
                resolved.append((f"job {jid}", resolve_log(jid, use_err, base_dir)))
            continue
        pat, found = re.compile(t), False
        for ln in out(["squeue", "-u", user, "-h", "-o", "%i|%j"]).splitlines():
            if "|" in ln:
                jid, jname = ln.split("|", 1)
                if pat.search(jname) or pat.search(jid):
                    found = True
                    resolved.append((f"job {jid} ({jname})", resolve_log(jid, use_err, base_dir)))
        if not found:
            print(f"tau logs: {t}: no matching active job (for raw files, use 'tau <target> tail ...')", file=sys.stderr)
            rc = 1

    show_headers = verbose or len(resolved) > 1
    for label, path in resolved:
        if not path or not os.path.isfile(path):
            print(f"tau logs: {label} ({path or 'not found'}): file not found", file=sys.stderr)
            rc = 1
            continue
        sz = os.path.getsize(path)
        text = read_tail(path, sz if head_mode else 262144)
        chunk = (text.splitlines()[:n_lines] if head_mode else text.splitlines()[-n_lines:]) if text else []
        if show_headers:
            print(f"=== {label} ({path}, {sz} bytes) ===")
        if chunk:
            print("\n".join(chunk))
    return rc


def cmd_requeue(cfg):
    add_nodes = [n.strip() for n in cfg["exclude"].split(",") if n.strip()] if cfg.get("exclude") else []
    ok, msg = exclude_and_release(cfg["job_id"], add_nodes)
    print(msg, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def cmd_poll(cfg):
    user = os.environ.get("USER") or cfg.get("user", "galaharoni")
    id_set = set(cfg.get("job_ids") or [])
    tracked = set(cfg.get("tracked") or [])
    pat = re.compile(cfg["regex"]) if cfg.get("regex") else None
    bad_states = tuple(cfg["bad_states"])
    until_pat = re.compile(cfg["until_log"]) if cfg.get("until_log") else None
    base_dir = os.path.expandvars(cfg.get("base_dir") or "")

    active, active_ids, healed = [], set(), []
    for ln in out(["squeue", "-u", user, "-h", "-o", "%i|%j|%t|%M|%l|%N|%r"]).splitlines():
        cols = ln.split("|")
        if len(cols) >= 7 and matches(cols[0], cols[1], id_set, pat):
            active.append(cols)
            active_ids.add(cols[0])
            if cfg.get("auto_heal") and cols[2] == "PD" and "JobHeldUser" in cols[6]:
                info = scontrol_fields(cols[0])
                if not (info.get("Restarts", "").isdigit() and int(info["Restarts"]) >= 5):
                    tail = read_tail(info.get("StdOut", ""), 16384) or ""
                    bad_nodes = re.findall(r"\[HW_PREFLIGHT_FAIL\][^\n]*\bnode=(\S+)", tail)
                    if bad_nodes:
                        ok, msg = exclude_and_release(cols[0], bad_nodes, wait_pending=False)
                        if ok:
                            healed.append({"id": cols[0], "node": bad_nodes[-1], "msg": msg})

    sa_cmd = (
        ["sacct", "-j", ",".join(sorted(id_set)), "-n", "-P", "-X", "-o", "JobID,JobName,State,ExitCode,NodeList,Elapsed"]
        if (id_set and not pat)
        else ["sacct", "-u", user, "-S", cfg["sacct_start"], "-n", "-P", "-X", "-o", "JobID,JobName,State,ExitCode,NodeList,Elapsed"]
    )
    done, bad, cancelled = [], [], []
    for ln in out(sa_cmd).splitlines():
        cols = ln.split("|")
        if len(cols) < 6 or cols[0] in active_ids:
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

    print(json.dumps({"active": active, "done": done, "bad": bad, "cancelled": cancelled, "log_hits": log_hits, "healed": healed}))


MODES = {"dash": cmd_dash, "status": cmd_status, "logs": cmd_logs, "requeue": cmd_requeue, "poll": cmd_poll}


def main():
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    mode = sys.argv[1]
    cfg = json.loads(base64.b64decode(sys.argv[2]).decode("utf-8"))
    raise SystemExit(MODES[mode](cfg) or 0)


if __name__ == "__main__":
    main()
