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
        self.assertEqual(remote.parse_args(["template", "cs"]).target, "template")
        dash = remote.parse_args(["dash", "amt_"])
        self.assertEqual((dash.target, dash.command), ("all", ["dash", "amt_"]))
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            remote.parse_args(["status"])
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

    def test_template_env_substitution(self):
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"TAU_USERNAME": "alice", "TAU_POWER_ACCOUNT": "acct_x", "TAU_POWER_QOS": "qos_y"}):
            with contextlib.redirect_stdout(buf):
                rc = remote.main(["template", "power"])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn("/scratch300/alice", out)
        self.assertIn("--account=acct_x", out)
        self.assertIn("--qos=qos_y", out)

    def test_mass_rejects_all_slurm_subcommands(self):
        for sub in ("dash", "wait", "status", "logs", "requeue"):
            err = io.StringIO()
            with mock.patch.dict(os.environ, {"TAU_PASSWORD": "x", "TAU_USERNAME": "alice"}), contextlib.redirect_stderr(err):
                rc = remote.main(["mass", sub])
            self.assertEqual(rc, 2)
            self.assertIn("not supported on mass", err.getvalue())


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
                rc = remote.run_transfer("cs", "alice", {}, "put", [str(src_dir), "proj/src"])
            self.assertEqual(rc, 0)
            cmd = mp.call_args.args[0]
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

    def test_wait_fail_fast_prints_tail_to_stderr(self):
        poll = self._poll_res(bad=[["101", "job1", "FAILED", "1:0", "n-801", "00:00:05"]])
        log_res = subprocess.CompletedProcess([], 0, "Traceback: boom\n", "")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(remote, "run_helper", side_effect=[poll, log_res]), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = remote.run_wait(["cs"], "alice", {}, ["101"])
        self.assertEqual((rc, out.getvalue()), (1, ""))
        self.assertIn("Traceback: boom", err.getvalue())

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
             contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
            rc2 = helper.cmd_logs({"targets": ["999"], "lines": 5, "head": False, "err": False, "verbose": False, "base_dir": "/tmp"})
        self.assertEqual((rc2, out2.getvalue()), (1, ""))
        self.assertIn("file not found", err2.getvalue())


if __name__ == "__main__":
    unittest.main()
