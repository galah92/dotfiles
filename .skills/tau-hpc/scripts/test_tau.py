#!/usr/bin/env python3
"""Offline unit tests for the TAU HPC CLI (remote + slurm_helper.py)."""

from __future__ import annotations

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock


SCRIPTS_DIR = Path(__file__).resolve().parent


def load_module(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


remote = load_module("tau_remote", SCRIPTS_DIR / "remote")
helper = load_module("tau_slurm_helper", SCRIPTS_DIR / "slurm_helper.py")


class TestParsingAndConfig(unittest.TestCase):
    def test_targetless_and_explicit_targets(self):
        self.assertEqual(remote.parse_args(["vpn", "status"]).target, "vpn")
        dash = remote.parse_args(["dash", "amt_"])
        self.assertEqual((dash.target, dash.command), ("all", ["dash", "amt_"]))
        for bad in (["status"], ["template", "cs"], ["mass", "ls"], ["tml", "ls"], ["apdl", "ls"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                remote.parse_args(bad)
            self.assertEqual(cm.exception.code, 2)

    def test_double_dash_passthrough_preserved(self):
        args = remote.parse_args(["cs", "--", "tail", "-n", "5", "foo.log"])
        self.assertTrue(args.passthrough)
        self.assertEqual(args.command, ["tail", "-n", "5", "foo.log"])
        self.assertFalse(remote.parse_args(["cs", "logs", "123"]).passthrough)

    def test_parse_selectors(self):
        ids, rgx = remote.parse_selectors(["cs"], ["101,102", "103_0", "amt_"])
        self.assertEqual((ids, rgx), ({"cs": ["101", "102", "103_0"]}, "(?:amt_)"))
        ids2, rgx2 = remote.parse_selectors(["cs", "power"], ["cs:11", "power:22"])
        self.assertEqual((ids2, rgx2), ({"cs": ["11"], "power": ["22"]}, None))
        with self.assertRaises(ValueError):
            remote.parse_selectors(["cs", "power"], ["12345"])

    def test_wrap_shell_adds_local_bin_to_path_on_cs(self):
        wrapped = remote.wrap_shell("cs", "alice", "uv --version")
        self.assertIn("base64 -d", wrapped)
        import base64
        b64 = wrapped.split("echo ", 1)[1].split(" |", 1)[0]
        decoded = base64.b64decode(b64).decode()
        self.assertIn('export PATH="$HOME/.local/bin:$PATH"', decoded)

    def test_submit_dry_run_cs_and_power_valid_bash(self):
        for target, argv, must_have, must_not in (
            (
                "cs",
                ["cs", "-C", "rproj", "submit", "--dry-run", "--name", "arm1", "--constraint", "l40s|a6000", "--mem", "48G", "--", "python", "-m", "src.train", "--seed", "1"],
                ["# cwd: /specific/scratches/scratch/alice/rproj", "--partition=killable", "--requeue", "'--constraint=l40s|a6000'", "UV_CACHE_DIR=\"${UV_CACHE_DIR:-/tmp/alice-uv-cache}\"", "OMP_NUM_THREADS=", "PYTORCH_CUDA_ALLOC_CONF=", "requeue_bad_node()", "python -m src.train --seed 1"],
                ["HF_HUB_OFFLINE", "VENV_TAR"],
            ),
            (
                "cs-cpu",
                ["cs", "submit", "--dry-run", "--gpus", "0", "--py", "/usr/bin/python3", "--", "python", "prep.py"],
                ["export PY=/usr/bin/python3", 'GPU="none"', "python prep.py"],
                ["--gres=", "uv venv", "torch-shm-preflight"],
            ),
            (
                "power",
                ["power", "submit", "-C", "rproj", "--dry-run", "--name", "p1", "--gpus", "H100:1", "--dep", "afterok:99", "-c", "python -m src.train"],
                ["# cwd: /scratch300/alice/rproj", "--account=acct_x", "--qos=qos_y", "--gres=gpu:H100:1", "--dependency=afterok:99", "export HOME=/scratch300/alice", "python -m src.train"],
                ["--requeue"],
            ),
            (
                "power-override",
                ["power", "submit", "-C", "rproj", "--dry-run", "--partition", "gpu-general-pool", "--qos", "public", "--cmd", "python -m src.train"],
                ["--partition=gpu-general-pool", "--qos=public", "python -m src.train"],
                ["--partition=gpu-tad-pool", "--qos=qos_y"],
            ),
        ):
            buf = io.StringIO()
            with mock.patch.dict(os.environ, {"TAU_USERNAME": "alice", "TAU_POWER_ACCOUNT": "acct_x", "TAU_POWER_QOS": "qos_y"}, clear=True):
                with contextlib.redirect_stdout(buf):
                    rc = remote.main(argv)
            self.assertEqual(rc, 0, target)
            out = buf.getvalue()
            for needle in must_have:
                self.assertIn(needle, out)
            for needle in must_not:
                self.assertNotIn(needle, out)
            script = "#!/bin/bash\n" + out.split("#!/bin/bash\n", 1)[1]
            self.assertEqual(subprocess.run(["bash", "-n"], input=script, text=True).returncode, 0)

    def test_cs_submit_venv_timeout_does_not_poison_ready_marker(self):
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"TAU_USERNAME": "alice"}, clear=True), contextlib.redirect_stdout(buf):
            self.assertEqual(remote.main(["cs", "submit", "--dry-run", "--gpus", "0", "--", "echo", "hi"]), 0)
        script = "#!/bin/bash\n" + buf.getvalue().split("#!/bin/bash\n", 1)[1]
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            (td_p / "requirements.txt").write_text("numpy\n", encoding="utf-8")
            fake_bin = td_p / "bin"
            fake_bin.mkdir()
            # Fake df reports plenty of /tmp space; fake uv creates venv dir; fake timeout returns 124
            (fake_bin / "df").write_text("#!/bin/sh\nprintf 'Avail\\n 100G\\n'\n", encoding="utf-8")
            (fake_bin / "uv").write_text("#!/bin/sh\nmkdir -p \"$2\"\n", encoding="utf-8")
            (fake_bin / "timeout").write_text("#!/bin/sh\nexit 124\n", encoding="utf-8")
            (fake_bin / "scontrol").write_text("#!/bin/sh\necho SCONTROL \"$@\"\n", encoding="utf-8")
            for name in ("df", "uv", "timeout", "scontrol"):
                (fake_bin / name).chmod(0o755)
            # Redirect /tmp/alice-venv-* inside td so we don't touch /tmp
            test_script = script.replace("/tmp/alice-venv-", f"{td}/alice-venv-").replace("/tmp/alice-", f"{td}/alice-")
            env = {**os.environ, "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}", "SLURM_SUBMIT_DIR": td, "SLURM_JOB_ID": "42", "SLURM_RESTART_COUNT": "0"}
            r = subprocess.run(["bash"], input=test_script, text=True, capture_output=True, env=env, check=False)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("[HW_PREFLIGHT_FAIL] reason=venv-setup-timeout", r.stdout)
            self.assertIn("SCONTROL requeuehold 42", r.stdout)
            self.assertEqual(list(td_p.glob("alice-venv-*/.ready")), [])

    def test_run_exec_sh_guardrails(self):
        for argv in (["cs", "run", "ls"], ["cs", "exec", "ls"], ["cs", "sh", "ls -la && pwd"]):
            err = io.StringIO()
            with mock.patch.dict(os.environ, {"TAU_USERNAME": "alice", "TAU_PASSWORD": "pw"}, clear=True), contextlib.redirect_stderr(err):
                rc = remote.main(argv)
            self.assertEqual(rc, 2)
            self.assertIn("-c CMD", err.getvalue())


class TestSshAndTransfer(unittest.TestCase):
    def test_mux_retry_on_timeout_and_rc255(self):
        ok = subprocess.CompletedProcess(["ssh"], 0, "ok\n", "")
        mux_err = subprocess.CompletedProcess(["ssh"], 255, "", "mux_client_request_session: read from master failed: Broken pipe")
        with mock.patch.object(subprocess, "run", side_effect=[mux_err, ok]) as m:
            res = remote.run_ssh_raw("cs", "alice", {}, "true")
        self.assertEqual((res.returncode, m.call_count), (0, 2))
        self.assertIn("ControlMaster=no", m.call_args_list[1].args[0])

        with mock.patch.object(subprocess, "run", side_effect=[subprocess.TimeoutExpired(["ssh"], 5), ok]) as m:
            res = remote.run_ssh_raw("cs", "alice", {}, "true", timeout=5)
        self.assertEqual((res.returncode, m.call_count), (0, 2))

        non_mux = subprocess.CompletedProcess(["ssh"], 1, "", "permission denied")
        with mock.patch.object(subprocess, "run", return_value=non_mux) as m:
            res = remote.run_ssh_raw("cs", "alice", {}, "false")
        self.assertEqual((res.returncode, m.call_count), (1, 1))

    def test_multi_file_get_mkdir_and_rsync_args(self):
        with tempfile.TemporaryDirectory() as td:
            dst = str(Path(td) / "nested" / "out") + "/"
            with mock.patch.object(remote, "run_passthrough", return_value=0) as mp:
                rc = remote.run_transfer("cs", "alice", {}, "get", ["proj/a.json", "proj/b.json", dst])
            self.assertEqual(rc, 0)
            self.assertTrue(Path(dst).is_dir())
            cmd = mp.call_args.args[0]
            self.assertIn(f"--skip-compress={remote.SKIP_COMPRESS_EXTS}", cmd)
            self.assertIn("--exclude=.git", cmd)
            self.assertEqual(cmd[-3], "alice@slurm-client.cs.tau.ac.il:/specific/scratches/scratch/alice/proj/a.json")
            self.assertEqual(cmd[-2], ":/specific/scratches/scratch/alice/proj/b.json")
            self.assertEqual(cmd[-1], dst)

    def test_put_normalizes_matching_dir_avoids_src_src(self):
        with tempfile.TemporaryDirectory() as td:
            src_dir = Path(td) / "src"
            src_dir.mkdir()
            with mock.patch.object(remote, "run_passthrough", return_value=0) as mp:
                rc = remote.run_transfer("cs", "alice", {}, "push", [str(src_dir), "proj/src"])
            self.assertEqual(rc, 0)
            cmd = mp.call_args.args[0]
            self.assertIn("--mkpath", cmd)
            self.assertEqual(cmd[-2], f"{src_dir}/")
            self.assertEqual(cmd[-1], "alice@slurm-client.cs.tau.ac.il:/specific/scratches/scratch/alice/proj/src/")


class TestWaitStateMachine(unittest.TestCase):
    def _poll_res(self, **kw) -> subprocess.CompletedProcess[str]:
        base = {"sacct_start": "2026-12-20T00:00:00", "active": [], "done": [], "bad": [], "cancelled": [], "log_hits": {}, "healed": []}
        base.update(kw)
        return subprocess.CompletedProcess(["ssh"], 0, json.dumps(base), "")

    def test_wait_complete_and_stream_separation(self):
        poll = self._poll_res(done=[["101", "job1", "COMPLETED", "0:0", "n-802", "00:10:00"]])
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(remote, "run_helper", return_value=poll), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = remote.run_wait(["cs"], "alice", {}, ["101"])
        self.assertEqual(rc, 0)
        self.assertIn("101 | job1 | COMPLETED", out.getvalue())
        self.assertNotIn("[tau wait", out.getvalue())
        self.assertIn("[tau wait", err.getvalue())

    def test_wait_missing_explicit_job_id_fails_rc1(self):
        empty = self._poll_res()
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(remote, "run_helper", return_value=empty) as mh, \
             mock.patch.object(remote.time, "sleep"), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = remote.run_wait(["cs"], "alice", {}, ["99999999"])
        self.assertEqual((rc, mh.call_count, out.getvalue()), (1, 3, ""))
        self.assertIn("not found", err.getvalue())

    def test_wait_absorbs_registration_lag(self):
        p1 = self._poll_res()
        p2 = self._poll_res(active=[["101", "j1", "PD", "0:00", "1:00:00", "", "Priority"]])
        p3 = self._poll_res(done=[["101", "j1", "COMPLETED", "0:0", "n-802", "00:05:00"]])
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(remote, "run_helper", side_effect=[p1, p2, p3]), \
             mock.patch.object(remote.time, "sleep"), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = remote.run_wait(["cs"], "alice", {}, ["101"])
        self.assertEqual(rc, 0)
        self.assertIn("101 | j1 | COMPLETED", out.getvalue())

    def test_wait_fail_fast_prints_tail_and_053_hint_even_with_existing_log(self):
        poll = self._poll_res(bad=[["101", "job1", "FAILED", "0:53", "n-301", "00:00:01"]])
        log_res = subprocess.CompletedProcess([], 0, "prior run output before preemption\n", "")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(remote, "run_helper", side_effect=[poll, log_res]), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = remote.run_wait(["cs"], "alice", {}, ["101"])
        self.assertEqual((rc, out.getvalue()), (1, ""))
        self.assertIn("prior run output", err.getvalue())
        self.assertIn("--exclude=n-301", err.getvalue())

    def test_wait_any_exits_on_first_completion(self):
        p1 = self._poll_res(active=[["1", "j1", "R", "1:00", "1:00:00", "n-1", "None"], ["2", "j2", "R", "1:00", "1:00:00", "n-2", "None"]])
        p2 = self._poll_res(
            active=[["2", "j2", "R", "2:00", "1:00:00", "n-2", "None"]],
            done=[["1", "j1", "COMPLETED", "0:0", "n-1", "00:02:00"]],
        )
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(remote, "run_helper", side_effect=[p1, p2]), \
             mock.patch.object(remote.time, "sleep"), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = remote.run_wait(["cs"], "alice", {}, ["--any", "1", "2"])
        self.assertEqual(rc, 0)
        self.assertIn("1 | j1 | COMPLETED", out.getvalue())
        self.assertIn("JOB COMPLETED (1 done, 1 still active)", err.getvalue())
        self.assertIn("2 | j2 | R", err.getvalue())

    def test_wait_any_regex_ignores_baseline_done(self):
        p1 = self._poll_res(
            active=[["2", "exp_b", "R", "1:00", "1:00:00", "n-2", "None"], ["3", "exp_c", "R", "1:00", "1:00:00", "n-3", "None"]],
            done=[["1", "exp_a", "COMPLETED", "0:0", "n-1", "00:02:00"]],
        )
        p2 = self._poll_res(
            active=[["3", "exp_c", "R", "2:00", "1:00:00", "n-3", "None"]],
            done=[["1", "exp_a", "COMPLETED", "0:0", "n-1", "00:02:00"], ["2", "exp_b", "COMPLETED", "0:0", "n-2", "00:02:00"]],
        )
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(remote, "run_helper", side_effect=[p1, p2]), \
             mock.patch.object(remote.time, "sleep"), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = remote.run_wait(["cs"], "alice", {}, ["--any", "exp_"])
        self.assertEqual(rc, 0)
        self.assertNotIn("exp_a", out.getvalue())
        self.assertIn("2 | exp_b | COMPLETED", out.getvalue())

    def test_wait_until_log_multi_id_waits_for_all(self):
        p1 = self._poll_res(active=[["1", "j1", "R", "1:00", "1:00:00", "n-1", "None"], ["2", "j2", "R", "1:00", "1:00:00", "n-2", "None"]],
                            log_hits={"1": "1|j1|READY"})
        p2 = self._poll_res(active=[["1", "j1", "R", "1:10", "1:00:00", "n-1", "None"], ["2", "j2", "R", "1:10", "1:00:00", "n-2", "None"]],
                            log_hits={"2": "2|j2|READY"})
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(remote, "run_helper", side_effect=[p1, p2]), \
             mock.patch.object(remote.time, "sleep"), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = remote.run_wait(["cs"], "alice", {}, ["--until-log", "READY", "1", "2"])
        self.assertEqual(rc, 0)
        self.assertIn("1|j1|READY", out.getvalue())
        self.assertIn("2|j2|READY", out.getvalue())

    def test_wait_warns_once_on_wedged_zero_byte_log(self):
        p1 = self._poll_res(
            active=[["101", "j1", "R", "6:10", "6:00:00", "n-802", "None"]],
            wedged=[{"id": "101", "node": "n-802", "elapsed": "6:10"}],
        )
        p2 = self._poll_res(
            active=[["101", "j1", "R", "7:10", "6:00:00", "n-802", "None"]],
            wedged=[{"id": "101", "node": "n-802", "elapsed": "7:10"}],
        )
        p3 = self._poll_res(done=[["101", "j1", "COMPLETED", "0:0", "n-802", "00:10:00"]])
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(remote, "run_helper", side_effect=[p1, p2, p3]), \
             mock.patch.object(remote.time, "sleep"), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = remote.run_wait(["cs"], "alice", {}, ["101"])
        self.assertEqual(rc, 0)
        self.assertEqual(err.getvalue().count("0-byte log"), 1)
        self.assertIn("tau cs requeue 101", err.getvalue())

    def test_wait_vpn_drop_exit_3(self):
        ssh_fail = subprocess.CompletedProcess(["ssh"], 255, "", "Connection timed out")
        err = io.StringIO()
        with mock.patch.object(remote, "run_helper", return_value=ssh_fail), \
             mock.patch.object(remote.time, "sleep"), \
             contextlib.redirect_stderr(err):
            rc = remote.run_wait(["cs"], "alice", {}, ["101"])
        self.assertEqual(rc, 3)


class TestSlurmHelper(unittest.TestCase):
    def test_power_nodes_deduplicates_tad_from_general_single_sinfo_per_pool(self):
        node_lines = "\n".join([
            "NodeName=compute-0-284 State=MIXED CfgTRES=gres/gpu=7 AllocTRES=gres/gpu=5 Gres=gpu:A100:7 RealMemory=204800 AllocMem=102400 CPUTot=64 CPUAlloc=14",
            "NodeName=compute-0-300 State=MIXED CfgTRES=gres/gpu=8 AllocTRES=gres/gpu=5 Gres=gpu:Tesla_V100:8 RealMemory=204800 AllocMem=102400 CPUTot=32 CPUAlloc=30",
        ])
        sinfo_calls = []
        def fake_out(cmd):
            if cmd[:2] == ["sacctmgr", "-n"]:
                return "cpu=164,gres/gpu=10\n"
            if cmd[:2] == ["squeue", "-A"]:
                return "R|0.25_656c_40g|gres/gpu:A100:10|None\n"
            if cmd[:2] == ["scontrol", "show"]:
                return node_lines
            if cmd[0] == "sinfo":
                sinfo_calls.append(cmd[2])
                return "compute-0-284\n" if cmd[2] == "gpu-tad-pool" else "compute-0-284\ncompute-0-300\n"
            return ""
        buf = io.StringIO()
        with mock.patch.object(helper, "out", side_effect=fake_out), contextlib.redirect_stdout(buf):
            helper._print_nodes({"is_power": True})
        text = buf.getvalue()
        self.assertEqual(sinfo_calls, ["gpu-tad-pool", "gpu-general-pool"])
        self.assertIn("10/10 GPUs [FULL", text)
        self.assertEqual(text.count("compute-0-284"), 1)
        self.assertIn("compute-0-300:3/8", text)

    def test_logs_single_raw_stdout_missing_rc1_and_24h_regex_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "job.out"
            log.write_text("line1\nline2\n", encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(helper, "out", side_effect=["", "1503235|hpy3_smooth|COMPLETED|0:0|n-805|00:43:58\n"]), \
                 mock.patch.object(helper, "resolve_log", return_value=str(log)), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = helper.cmd_logs({"targets": ["hpy3_smooth"], "lines": 5, "head": False, "err": False, "verbose": False, "base_dir": td})
            self.assertEqual((rc, out.getvalue(), err.getvalue()), (0, "line1\nline2\n", ""))

        out2, err2 = io.StringIO(), io.StringIO()
        with mock.patch.object(helper, "resolve_log", return_value=None), \
             mock.patch.object(helper, "out", return_value="999|j|FAILED|0:53|n-301|00:00:00\n"), \
             contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
            rc2 = helper.cmd_logs({"targets": ["999"], "lines": 5, "head": False, "err": False, "verbose": False, "base_dir": "/tmp"})
        self.assertEqual((rc2, out2.getvalue()), (1, ""))
        self.assertIn("file not found", err2.getvalue())
        self.assertIn("prolog/HW kill", err2.getvalue())
        self.assertIn("--exclude=n-301", err2.getvalue())

    def test_logs_grep_and_multi_requeue(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "job.out"
            log.write_text("noise\n[PROGRESS] step=1/10\nmore noise\n[PROGRESS] step=5/10\n", encoding="utf-8")
            out = io.StringIO()
            with mock.patch.object(helper, "resolve_log", return_value=str(log)), contextlib.redirect_stdout(out):
                rc = helper.cmd_logs({"targets": ["101"], "lines": 1, "grep": r"\[PROGRESS\]", "head": False, "err": False, "verbose": False, "base_dir": td})
            self.assertEqual((rc, out.getvalue()), (0, "[PROGRESS] step=5/10\n"))

        out_rq = io.StringIO()
        with mock.patch.object(helper, "exclude_and_release", side_effect=[(True, "ok 101"), (True, "ok 102")]) as mer, \
             contextlib.redirect_stdout(out_rq):
            rc = helper.cmd_requeue({"job_ids": ["101", "102"], "exclude": "n-301"})
        self.assertEqual(rc, 0)
        self.assertEqual([c.args for c in mer.call_args_list], [("101", ["n-301"]), ("102", ["n-301"])])

    def test_print_storage_cs_quota_warn_and_power_df(self):
        q_out = "\n".join([
            "Disk quotas for user alice (uid 1):",
            "     Filesystem   space   quota   limit   grace   files   quota   limit   grace",
            "home-fs:/vol/home_fs/hometree/cc/students/cs   5200M   6144M   6144M           41261    102k    102k",
            "home-fs:/vol/home_fs/hometree/cc/students/cs/.snapshot/daily   5200M   6144M   6144M           41261    102k    102k",
            "home-fs:/vol/scratches   7774M  16384G  16384G             219   4295m   4295m",
        ])
        buf = io.StringIO()
        with mock.patch.object(helper, "out", return_value=q_out), contextlib.redirect_stdout(buf):
            helper._print_storage(False)
        self.assertIn("$HOME 5200M/6144M (85%", buf.getvalue())
        self.assertIn("scratch 7774M/16384G", buf.getvalue())
        self.assertIn("WARN: CS $HOME >=80% full", buf.getvalue())

        df_out = "Filesystem Size Used Avail Use% Mounted on\nscratch300fs:/data 14T 8.8T 4.8T 66% /scratch300\n"
        buf2 = io.StringIO()
        with mock.patch.object(helper, "out", return_value=df_out), contextlib.redirect_stdout(buf2):
            helper._print_storage(True)
        self.assertIn("/scratch300 8.8T/14T (66%, 4.8T free)", buf2.getvalue())

    def test_poll_detects_wedged_zero_byte_job(self):
        with tempfile.TemporaryDirectory() as td:
            empty_log = Path(td) / "job.out"
            empty_log.write_text("", encoding="utf-8")
            out = io.StringIO()
            with mock.patch.object(helper, "out", side_effect=[
                "101|j1|R|06:30|6:00:00|n-802|None\n",
                "",
            ]), mock.patch.object(helper, "scontrol_fields", return_value={"StdOut": str(empty_log)}), \
                 contextlib.redirect_stdout(out):
                helper.cmd_poll({
                    "user": "alice", "job_ids": ["101"], "tracked": [], "regex": None,
                    "bad_states": ["FAILED"], "sacct_start": "2026-12-20T00:00:00",
                    "until_log": None, "auto_heal": True, "base_dir": td,
                })
            data = json.loads(out.getvalue())
            self.assertEqual(data["wedged"], [{"id": "101", "node": "n-802", "elapsed": "06:30"}])


if __name__ == "__main__":
    unittest.main()
