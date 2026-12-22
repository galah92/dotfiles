#!/usr/bin/env python3
"""Remote Slurm helper executed on TAU Power/CS login nodes via `/usr/bin/python3 - <mode> <b64_json>`."""

import base64
import collections
import datetime
import glob
import json
import os
import re
import signal
import subprocess
import sys
import time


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


def _sinfo_nodes(part_spec):
    return set(out(["sinfo", "-p", part_spec, "-N", "-h", "-o", "%N"]).split())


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
                tad_used += ng if cols[1] == qos else 0
                owner_used += ng if cols[1] == "owner" else 0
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

    def show_pool(label, pnodes, only_free=False):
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
        tad_nodes = _sinfo_nodes("gpu-tad-pool")
        show_pool("gpu-tad-pool", tad_nodes)
        show_pool("gpu-general-pool (other nodes, free only)", _sinfo_nodes("gpu-general-pool") - tad_nodes, only_free=True)
    else:
        show_pool("", _sinfo_nodes("killable,studentkillable"))


def _elapsed_seconds(elap):
    try:
        days, rest = (int(elap.split("-", 1)[0]), elap.split("-", 1)[1]) if "-" in elap else (0, elap)
        p = [int(x) for x in rest.split(":")]
        return days * 86400 + (p[0] * 3600 + p[1] * 60 + p[2] if len(p) == 3 else p[0] * 60 + p[1] if len(p) == 2 else 0)
    except (ValueError, IndexError):
        return 0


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
            esec = _elapsed_seconds(elap)
            done, tot = int(m.group(1)), int(m.group(2))
            if 0 < done < tot and esec >= 30:
                rem = esec * (tot - done) / done
                mins = int(round(rem / 60))
                eta = f"~{int(rem)}s" if rem < 60 else (f"~{mins}m" if mins < 60 else f"~{mins // 60}h{mins % 60:02d}m")
                chosen = f"{eta} left | {chosen}"
    return chosen[:95]


def _query_jobs(user, id_set, pat):
    # Returns (queue_rows, pending_start_map)
    q = [
        c for ln in out(["squeue", "-u", user, "-h", "-o", "%i|%P|%j|%t|%M|%l|%N|%r|%b"]).splitlines()
        if len(c := ln.split("|")) >= 9 and matches(c[0], c[2], id_set, pat)
    ]
    st_map = (
        dict(ln.split("|", 1) for ln in out(["squeue", "-u", user, "-t", "PD", "--start", "-h", "-o", "%i|%S"]).splitlines() if "|" in ln)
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


def _parse_scaled(val):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([KMGTPkm]?)\*?", val.strip())
    if not m:
        return None
    mult = {"": 1.0, "k": 1e3, "m": 1e6, "K": 1024.0, "M": 1024.0 ** 2, "G": 1024.0 ** 3, "T": 1024.0 ** 4, "P": 1024.0 ** 5}
    return float(m.group(1)) * mult[m.group(2)]


def _print_storage(is_power):
    if is_power:
        lines = out(["df", "-h", "/scratch300"]).splitlines()
        if len(lines) >= 2 and len(cols := lines[-1].split()) >= 6:
            size, used, avail, pct = cols[1], cols[2], cols[3], cols[4]
            warn = "  <-- WARN: /scratch300 >=90% full!" if (pct.rstrip("%").isdigit() and int(pct.rstrip("%")) >= 90) else ""
            print(f"  Storage: /scratch300 {used}/{size} ({pct}, {avail} free){warn}")
        return
    home_s = scratch_s = warn = ""
    pat = re.compile(r"^(\S+)\s+(\d+(?:\.\d+)?[KMGTP]?\*?)\s+(\d+(?:\.\d+)?[KMGTP]?)\s+(\d+(?:\.\d+)?[KMGTP]?)\s+(?:\S+\s+)?(\d+[km]?\*?)\s+(\d+[km]?)\s+(\d+[km]?)")
    for ln in out(["quota", "-w", "-s"]).splitlines():
        m = pat.match(ln.strip())
        if not m or "/.snapshot/" in m.group(1):
            continue
        fs, sp_u, sp_q, _, fi_u, fi_q, _ = m.groups()
        if "home_fs" in fs and not home_s:
            su, sq, fu, fq = _parse_scaled(sp_u), _parse_scaled(sp_q), _parse_scaled(fi_u), _parse_scaled(fi_q)
            sp_pct = int(round(100 * su / sq)) if (su is not None and sq) else 0
            fi_pct = int(round(100 * fu / fq)) if (fu is not None and fq) else 0
            home_s = f"$HOME {sp_u.rstrip('*')}/{sp_q} ({sp_pct}%, {fi_u.rstrip('*')}/{fi_q} files)"
            if max(sp_pct, fi_pct) >= 80:
                warn = "  <-- WARN: CS $HOME >=80% full!"
        elif "scratches" in fs and not scratch_s:
            scratch_s = f"scratch {sp_u.rstrip('*')}/{sp_q}"
    parts = [p for p in (home_s, scratch_s) if p]
    if parts:
        print(f"  Storage: {' | '.join(parts)}{warn}")


def cmd_dash(cfg):
    _print_nodes(cfg)
    _print_storage(bool(cfg.get("is_power")))
    pat = re.compile(cfg["pattern"]) if cfg.get("pattern") else None
    user = os.environ.get("USER") or cfg.get("user", "galaharoni")
    q, st_map = _query_jobs(user, set(), pat)
    running = [c for c in q if c[3] == "R"]
    pending = [c for c in q if c[3] != "R"]
    cluster = "power" if cfg.get("is_power") else "cs"

    print(f"Running ({len(running)}):")
    for c in running:
        prog = _log_progress(scontrol_fields(c[0]).get("StdOut", ""), c[4]) if len(running) <= 20 else ""
        print(f"  {c[0]:10s} {c[2]:22s} {c[6]:12s} {c[4]:>8s}/{c[5]:<8s} | {prog}")
    if not running:
        print("  (none)")
    if pending:
        print(f"Pending ({len(pending)}):")
        for c in pending:
            hint = f" [hint: tau {cluster} requeue {c[0]}]" if "JobHeldUser" in c[7] else ""
            print(f"  {c[0]:10s} {c[2]:22s} start={st_map.get(c[0], 'N/A'):19s} lim={c[5]:<8s} {c[8]} {c[7]}{hint}")
    issues = _sacct_rows(user, set(), pat, states=BAD_24H)
    if issues:
        print(f"24h Issues ({len(issues)}, showing last 8):")
        for c in issues[-8:]:
            tag = "TO" if c[2].startswith("TIMEOUT") else ("HW?" if (c[3] == "0:53" or c[5].startswith("00:00:")) else "FAIL")
            print(f"  [{tag:4s}] {c[0]:10s} {c[1]:22s} {c[4]:12s} {c[5]:>8s} {c[2]} ({c[3]})")


def cmd_status(cfg):
    user = os.environ.get("USER") or cfg.get("user", "galaharoni")
    id_set = set(cfg.get("job_ids") or [])
    pat = re.compile(cfg["regex"]) if cfg.get("regex") else None
    q, st_map = _query_jobs(user, id_set, pat)

    print("=== QUEUE ===")
    if q:
        print(f"{'JOBID':>12s} {'PARTITION':>14s} {'NAME':>24s} {'ST':>4s} {'TIME':>10s} {'LIMIT':>10s}  NODELIST(REASON)")
        for c in q:
            loc = c[6] if c[3] == "R" else f"({c[7]})"
            print(f"{c[0]:>12s} {c[1]:>14s} {c[2][:24]:>24s} {c[3]:>4s} {c[4]:>10s} {c[5]:>10s}  {loc}")
    else:
        print("  (none)")
    pending = [c for c in q if c[3] != "R"]
    if pending:
        print("=== PENDING START ===")
        for c in pending:
            print(f"{c[0]:>12s} {c[2][:24]:>24s} {st_map.get(c[0], 'N/A'):>20s}  {c[7]}")
    by_ids = bool(id_set and not pat)
    rows = _sacct_rows(user, id_set, pat, states=None if by_ids else STATUS_24H)[-20:]
    print(f"=== {'SACCT' if by_ids else 'RECENT ISSUES (24h)'} ===")
    for c in rows:
        print(f"{c[0]:>12s} {c[1][:24]:>24s} {c[2]:>14s} {c[3]:>8s} {c[4]:>12s} {c[5]:>10s}")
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
            print(f"tau logs: {t}: no matching active or 24h job (for raw files, use 'tau <target> tail ...')", file=sys.stderr)
            rc = 1

    show_headers = verbose or len(resolved) > 1
    for label, path in resolved:
        if not path or not os.path.isfile(path):
            hint = ""
            if m_id := re.match(r"job (\d+(?:_\d+)?)\b", label):
                srows = _sacct_rows(user, {m_id.group(1)}, None)
                if srows:
                    st, ec, node, elap = srows[-1][2], srows[-1][3], srows[-1][4], srows[-1][5]
                    if ec == "0:53" or st.startswith("NODE_FAIL") or (st.startswith("FAILED") and _elapsed_seconds(elap) <= 5):
                        ex = f"; resubmit with --exclude={node}" if node and node not in ("None", "(null)") else ""
                        hint = f" — {st} ({ec}) on {node} in {elap} (likely broken node prolog/HW kill{ex})"
            print(f"tau logs: {label} ({path or 'not found'}): file not found{hint}", file=sys.stderr)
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


def cmd_requeue(cfg):
    add_nodes = [n.strip() for n in cfg["exclude"].split(",") if n.strip()] if cfg.get("exclude") else []
    jids = cfg.get("job_ids") or ([cfg["job_id"]] if cfg.get("job_id") else [])
    rc = 0
    for jid in jids:
        ok, msg = exclude_and_release(jid, add_nodes)
        print(msg, file=sys.stdout if ok else sys.stderr)
        if not ok:
            rc = 1
    return rc


def cmd_poll(cfg):
    user = os.environ.get("USER") or cfg.get("user", "galaharoni")
    id_set = set(cfg.get("job_ids") or [])
    tracked = set(cfg.get("tracked") or [])
    pat = re.compile(cfg["regex"]) if cfg.get("regex") else None
    bad_states = tuple(cfg["bad_states"])
    until_pat = re.compile(cfg["until_log"]) if cfg.get("until_log") else None
    base_dir = os.path.expandvars(cfg.get("base_dir") or "")
    sacct_start = cfg.get("sacct_start") or (datetime.datetime.now() - datetime.timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M:%S")

    active, active_ids, healed, wedged = [], set(), [], []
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
            elif cols[2] == "R" and _elapsed_seconds(cols[3]) >= 360:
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
        "bad": bad, "cancelled": cancelled, "log_hits": log_hits, "healed": healed, "wedged": wedged,
    }))


MODES = {"dash": cmd_dash, "status": cmd_status, "logs": cmd_logs, "requeue": cmd_requeue, "poll": cmd_poll}


def main():
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    mode = sys.argv[1]
    cfg = json.loads(base64.b64decode(sys.argv[2]).decode("utf-8"))
    raise SystemExit(MODES[mode](cfg) or 0)


if __name__ == "__main__":
    main()
