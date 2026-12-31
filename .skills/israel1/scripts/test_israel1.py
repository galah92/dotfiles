#!/usr/bin/env python3
"""Unit tests for israel1 CLI and slurm_helper."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock


SCRIPT_DIR = Path(__file__).resolve().parent


def _load(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


i1 = _load("israel1_cli", SCRIPT_DIR / "israel1")
sh = _load("israel1_slurm_helper", SCRIPT_DIR / "slurm_helper.py")


class ParseAndPathsTest(unittest.TestCase):
    def test_parse_selectors(self):
        jids, rgx = i1.parse_selectors(["123,456_0", "selfplay_.*"])
        self.assertEqual(jids, ["123", "456_0"])
        self.assertEqual(rgx, "(?:selfplay_.*)")

    def test_working_dir(self):
        self.assertEqual(i1.working_dir(None), i1.DEFAULT_BASE)
        self.assertEqual(i1.working_dir("selfplay"), f"{i1.DEFAULT_BASE}/selfplay")
        self.assertEqual(i1.working_dir("/tmp/x"), "/tmp/x")
        self.assertEqual(i1.working_dir("~/foo"), "~/foo")

    def test_put_avoids_nested_src_src(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            src.mkdir()
            captured = []

            def fake_run(cmd, check=False):
                captured.append(cmd)
                return subprocess.CompletedProcess(cmd, 0)

            with (
                mock.patch.object(i1, "require_auth", return_value={"valid": True}),
                mock.patch.object(i1, "ssh_opts", return_value=("-o", "Port=3022")),
                mock.patch.object(i1.shutil, "which", return_value="/usr/bin/rsync"),
                mock.patch.object(i1.subprocess, "run", side_effect=fake_run),
            ):
                rc = i1.run_transfer("put", [str(src), "proj/src"])
            self.assertEqual(rc, 0)
            self.assertIn("--mkpath", captured[0])
            self.assertEqual(captured[0][-2], f"{src}/")
            self.assertEqual(captured[0][-1], f"{i1.REMOTE_USER}@{i1.LOGIN_FQDN}:{i1.DEFAULT_BASE}/proj/src/")

    def test_get_creates_parent_and_supports_multi_source(self):
        with tempfile.TemporaryDirectory() as td:
            dst = Path(td) / "out_dir"
            captured = []

            def fake_run(cmd, check=False):
                captured.append(cmd)
                return subprocess.CompletedProcess(cmd, 0)

            with (
                mock.patch.object(i1, "require_auth", return_value={"valid": True}),
                mock.patch.object(i1, "ssh_opts", return_value=("-o", "Port=3022")),
                mock.patch.object(i1.shutil, "which", return_value="/usr/bin/rsync"),
                mock.patch.object(i1.subprocess, "run", side_effect=fake_run),
            ):
                rc = i1.run_transfer("get", ["r/a.json", "r/b.json", str(dst)])
            self.assertEqual(rc, 0)
            self.assertTrue(dst.is_dir())
            self.assertEqual(captured[0][-3], f"{i1.REMOTE_USER}@{i1.LOGIN_FQDN}:{i1.DEFAULT_BASE}/r/a.json")
            self.assertEqual(captured[0][-2], f":{i1.DEFAULT_BASE}/r/b.json")
            self.assertEqual(captured[0][-1], str(dst))

    def test_cancel_ssh_run_exec_sh_guardrails(self):
        for argv, needle in (
            (["cancel", "123"], "scancel"),
            (["ssh", "foo"], "tsh ssh"),
            (["run", "ls"], "-c CMD"),
            (["exec", "ls"], "-c CMD"),
            (["sh", "ls -la && pwd"], "-c CMD"),
            (["gpu"], "israel1 dash"),
            (["gpus"], "israel1 dash"),
            (["nodes"], "israel1 dash"),
        ):
            buf = io.StringIO()
            with mock.patch("sys.stderr", buf):
                self.assertEqual(i1.main(argv), 2)
                self.assertIn(needle, buf.getvalue())

    def test_ls_passes_through_to_remote(self):
        captured = []

        def fake_run(cmd, check=False):
            captured.append(cmd)
            return subprocess.CompletedProcess(cmd, 0)

        with (
            mock.patch.object(i1, "require_auth", return_value={"valid": True}),
            mock.patch.object(i1, "ssh_opts", return_value=("-o", "Port=3022")),
            mock.patch.object(i1.subprocess, "run", side_effect=fake_run),
        ):
            rc = i1.main(["ls", "-la"])
        self.assertEqual(rc, 0)
        self.assertEqual(captured[0][0], "ssh")
        self.assertIn("exec ls -la", captured[0][-1])

    def test_submit_dry_run_and_flags(self):
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = i1.main([
                "submit", "-C", "self-play", "--name", "sp_6m", "--gpus", "2",
                "--time", "06:00:00", "--dep", "afterok:5257", "--dry-run",
                "--", "uv", "run", "python", "-m", "src.train", "--lr", "1e-4",
            ])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn(f"# cwd: {i1.DEFAULT_BASE}/self-play", out)
        self.assertIn("--gres=gpu:2", out)
        self.assertIn("--time=06:00:00", out)
        self.assertIn("--dependency=afterok:5257", out)
        self.assertIn("source /mnt/lustre/TAU/galaharoni/.env", out)
        self.assertIn('[ -d .venv/bin ] && export PATH="$PWD/.venv/bin:$PATH"', out)
        self.assertIn("PYTORCH_CUDA_ALLOC_CONF", out)
        self.assertIn("host=$(hostname) job=$SLURM_JOB_ID", out)
        self.assertIn("uv run python -m src.train --lr 1e-4", out)
        script = "#!/bin/bash\n" + out.split("#!/bin/bash\n", 1)[1]
        self.assertEqual(subprocess.run(["bash", "-n"], input=script, text=True).returncode, 0)

    def test_submit_cpu_only_and_cmd_alias(self):
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = i1.main([
                "submit", "--gpus", "0", "--cpus", "8", "--dry-run",
                "--cmd", "uv sync && echo done",
            ])
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertNotIn("--gres=gpu", out)
        self.assertIn("--cpus-per-task=8", out)
        self.assertIn("uv sync && echo done", out)

    def test_leading_C_works_with_subcommands(self):
        buf = io.StringIO()
        with mock.patch("sys.stdout", buf):
            rc = i1.main(["-C", "self-play", "submit", "--dry-run", "--", "uv", "run", "pytest"])
        self.assertEqual(rc, 0)
        self.assertIn(f"# cwd: {i1.DEFAULT_BASE}/self-play", buf.getvalue())

    def test_submit_exclude_default_clear_merge_and_literal_passthrough(self):
        with mock.patch.object(i1, "DEFAULT_EXCLUDE", "cnode006"):
            buf1 = io.StringIO()
            with mock.patch("sys.stdout", buf1):
                rc1 = i1.main(["submit", "--dry-run", "--", "echo", "hi"])
            self.assertEqual(rc1, 0)
            self.assertIn("--exclude=cnode006", buf1.getvalue())

            buf2 = io.StringIO()
            with mock.patch("sys.stdout", buf2):
                rc2 = i1.main(["submit", "--exclude", "", "--dry-run", "--", "echo", "hi"])
            self.assertEqual(rc2, 0)
            self.assertNotIn("--exclude=", buf2.getvalue())

            buf3 = io.StringIO()
            with mock.patch("sys.stdout", buf3):
                rc3 = i1.main(["submit", "--dry-run", "--sbatch=--exclude=cnode014", "--", "echo", "hi"])
            self.assertEqual(rc3, 0)
            self.assertIn("--exclude=cnode014,cnode006", buf3.getvalue())
            self.assertEqual(buf3.getvalue().count("--exclude="), 1)

            buf4 = io.StringIO()
            with mock.patch("sys.stdout", buf4):
                rc4 = i1.main(["submit", "--exclude", "cnode014", "--dry-run", "--", "echo", "hi"])
            self.assertEqual(rc4, 0)
            self.assertIn("--exclude=cnode014", buf4.getvalue())
            self.assertNotIn("cnode006", buf4.getvalue())

            captured = []

            def fake_run(cmd, check=False):
                captured.append(cmd)
                return subprocess.CompletedProcess(cmd, 0)

            with (
                mock.patch.object(i1, "require_auth", return_value={"valid": True}),
                mock.patch.object(i1, "ssh_opts", return_value=("-o", "Port=3022")),
                mock.patch.object(i1.subprocess, "run", side_effect=fake_run),
            ):
                rc5 = i1.main(["sbatch", "--parsable", "run.sbatch"])
            self.assertEqual(rc5, 0)
            self.assertIn("exec sbatch --parsable run.sbatch", captured[0][-1])


class WaitTest(unittest.TestCase):
    def _auth_ok(self):
        return {"valid": True, "remaining_sec": 7200.0, "username": "galaharoni", "cluster": i1.PROXY, "valid_until": "2026-12-20T15:00:00Z"}

    def test_wait_exits_3_immediately_on_cert_expiry(self):
        expired = {"valid": False, "remaining_sec": -10.0, "username": "galaharoni", "reason": "expired 10s ago"}
        buf = io.StringIO()
        with mock.patch.object(i1, "get_auth_status", return_value=expired), mock.patch("sys.stderr", buf):
            rc = i1.run_wait(["5257"])
        self.assertEqual(rc, 3)
        self.assertIn("Slurm jobs keep running", buf.getvalue())

    def test_wait_missing_id_guard(self):
        empty = subprocess.CompletedProcess([], 0, json.dumps({
            "sacct_start": "2026-12-20T10:00:00", "active": [], "done": [], "bad": [], "cancelled": [], "log_hits": {},
        }), "")
        with (
            mock.patch.object(i1, "get_auth_status", return_value=self._auth_ok()),
            mock.patch.object(i1, "run_helper", return_value=empty) as rh,
            mock.patch.object(i1.time, "sleep"),
            mock.patch("sys.stderr", io.StringIO()),
        ):
            rc = i1.run_wait(["999999"])
        self.assertEqual(rc, 1)
        self.assertEqual(rh.call_count, 3)

    def test_wait_until_log_and_fail_tails(self):
        hit = subprocess.CompletedProcess([], 0, json.dumps({
            "sacct_start": "2026-12-20T10:00:00",
            "active": [["101", "sp", "R", "00:02:00", "04:00:00", "cnode001", "None"]],
            "done": [], "bad": [], "cancelled": [],
            "log_hits": {"101": "101|sp|[PROGRESS] step=10/100"},
        }), "")
        out = io.StringIO()
        with (
            mock.patch.object(i1, "get_auth_status", return_value=self._auth_ok()),
            mock.patch.object(i1, "run_helper", return_value=hit),
            mock.patch("sys.stdout", out),
            mock.patch("sys.stderr", io.StringIO()),
        ):
            rc = i1.run_wait(["--until-log", "step=10", "101"])
        self.assertEqual(rc, 0)
        self.assertIn("step=10/100", out.getvalue())

        fail = subprocess.CompletedProcess([], 0, json.dumps({
            "sacct_start": "2026-12-20T10:00:00", "active": [], "done": [],
            "bad": [["102", "sp", "FAILED", "1:0", "cnode001", "00:01:00"]], "cancelled": [], "log_hits": {},
        }), "")
        log_tail = subprocess.CompletedProcess([], 0, "RuntimeError: CUDA OOM\n", "")
        err = io.StringIO()
        with (
            mock.patch.object(i1, "get_auth_status", return_value=self._auth_ok()),
            mock.patch.object(i1, "run_helper", side_effect=[fail, log_tail]),
            mock.patch("sys.stderr", err),
        ):
            rc = i1.run_wait(["102"])
        self.assertEqual(rc, 1)
        self.assertIn("RuntimeError: CUDA OOM", err.getvalue())
        self.assertNotIn("likely broken node prolog/HW kill", err.getvalue())

    def test_fast_user_exit_does_not_trigger_hw_kill_hint(self):
        fail = subprocess.CompletedProcess([], 0, json.dumps({
            "sacct_start": "2026-12-20T10:00:00", "active": [], "done": [],
            "bad": [["103", "sp", "FAILED", "127:0", "cnode006", "00:00:01"]], "cancelled": [], "log_hits": {},
        }), "")
        log_tail = subprocess.CompletedProcess([], 0, "bash: python: command not found\n", "")
        err = io.StringIO()
        with (
            mock.patch.object(i1, "get_auth_status", return_value=self._auth_ok()),
            mock.patch.object(i1, "run_helper", side_effect=[fail, log_tail]),
            mock.patch("sys.stderr", err),
        ):
            rc = i1.run_wait(["103"])
        self.assertEqual(rc, 1)
        self.assertNotIn("likely broken node prolog/HW kill", err.getvalue())
        self.assertTrue(i1.is_likely_node_hw_fail("FAILED", "0:53"))
        self.assertTrue(i1.is_likely_node_hw_fail("NODE_FAIL", "0:0"))
        self.assertTrue(i1.is_likely_node_hw_fail("FAILED", "0:9"))
        self.assertFalse(i1.is_likely_node_hw_fail("FAILED", "1:0"))
        self.assertFalse(i1.is_likely_node_hw_fail("FAILED", "127:0"))

    def test_wait_surfaces_stderr_and_warns_wedged_once(self):
        wedged_poll = subprocess.CompletedProcess([], 0, json.dumps({
            "sacct_start": "2026-12-20T10:00:00",
            "active": [["201", "sp", "R", "00:07:00", "04:00:00", "cnode005", "None"]],
            "done": [], "bad": [], "cancelled": [], "log_hits": {},
            "wedged": [{"id": "201", "node": "cnode005", "elapsed": "00:07:00"}],
        }), "")
        fail_poll = subprocess.CompletedProcess([], 0, json.dumps({
            "sacct_start": "2026-12-20T10:00:00", "active": [], "done": [],
            "bad": [["201", "sp", "NODE_FAIL", "0:53", "cnode005", "00:00:00"]],
            "cancelled": [], "log_hits": {}, "wedged": [],
        }), "")
        log_err = subprocess.CompletedProcess([], 1, "", "israel1 logs: job 201: file not found — NODE_FAIL (0:53) on cnode005\n")
        err = io.StringIO()
        with (
            mock.patch.object(i1, "get_auth_status", return_value=self._auth_ok()),
            mock.patch.object(i1, "run_helper", side_effect=[wedged_poll, wedged_poll, fail_poll, log_err]),
            mock.patch.object(i1.time, "sleep"),
            mock.patch("sys.stderr", err),
        ):
            rc = i1.run_wait(["--interval", "1", "201"])
        self.assertEqual(rc, 1)
        txt = err.getvalue()
        self.assertEqual(txt.count("0-byte log after 00:07:00"), 1)
        self.assertIn("NODE_FAIL (0:53) on cnode005", txt)
        self.assertIn("--sbatch=--exclude=cnode005", txt)

    def test_wait_any_and_short_cert_warning(self):
        short_auth = {**self._auth_ok(), "remaining_sec": 1200.0}
        p1 = subprocess.CompletedProcess([], 0, json.dumps({
            "sacct_start": "2026-12-20T10:00:00",
            "active": [["1", "j1", "R", "01:00", "04:00:00", "cnode001", "None"], ["2", "j2", "R", "01:00", "04:00:00", "cnode002", "None"]],
            "done": [], "bad": [], "cancelled": [], "log_hits": {}, "wedged": [],
        }), "")
        p2 = subprocess.CompletedProcess([], 0, json.dumps({
            "sacct_start": "2026-12-20T10:00:00",
            "active": [["2", "j2", "R", "02:00", "04:00:00", "cnode002", "None"]],
            "done": [["1", "j1", "COMPLETED", "0:0", "cnode001", "00:02:00"]],
            "bad": [], "cancelled": [], "log_hits": {}, "wedged": [],
        }), "")
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(i1, "get_auth_status", return_value=short_auth),
            mock.patch.object(i1, "run_helper", side_effect=[p1, p2]),
            mock.patch.object(i1.time, "sleep"),
            mock.patch("sys.stdout", out),
            mock.patch("sys.stderr", err),
        ):
            rc = i1.run_wait(["--any", "1", "2"])
        self.assertEqual(rc, 0)
        self.assertIn("1 | j1 | COMPLETED", out.getvalue())
        self.assertIn("JOB COMPLETED (1 done, 1 still active)", err.getvalue())
        self.assertEqual(err.getvalue().count("WARN: Teleport cert expires"), 1)


class HelperTest(unittest.TestCase):
    def test_parse_nodes_text(self):
        sample = (
            "NodeName=cnode001 CPUTot=224 CPUAlloc=0 FreeMem=1900000 RealMemory=1857529 "
            "State=IDLE Gres=gpu:H100:8(S:0-1) CfgTRES=cpu=224,mem=1857529M,gres/gpu=8\n"
            "NodeName=cnode013 CPUTot=224 CPUAlloc=104 FreeMem=1500000 RealMemory=1857529 "
            "State=MIXED Gres=gpu:H100:8(S:0-1) CfgTRES=cpu=224,mem=1857529M,gres/gpu=8 AllocTRES=cpu=104,gres/gpu=4\n"
            "NodeName=cnode014 CPUTot=224 CPUAlloc=0 FreeMem=1900000 RealMemory=1857529 "
            "State=IDLE+DRAIN Gres=gpu:H100:8(S:0-1) CfgTRES=cpu=224,mem=1857529M,gres/gpu=8\n"
        )
        recs = sh.parse_nodes_text(sample)
        self.assertEqual(len(recs), 3)
        self.assertEqual(recs[0]["free"], 8)
        self.assertEqual(recs[1]["free"], 4)
        self.assertEqual(recs[1]["free_cpus"], 120)
        self.assertTrue(recs[2]["down"])
        self.assertEqual(recs[2]["free"], 0)

    def test_parse_progress_eta(self):
        line = sh.parse_progress("foo\n[PROGRESS] step=25/100 loss=0.4\n", "00:10:00")
        self.assertIn("~30m left", line)
        self.assertIn("[PROGRESS] step=25/100", line)

    def test_cmd_logs_prolog_hint(self):
        err = io.StringIO()
        with (
            mock.patch.object(sh, "resolve_log", return_value="/nonexistent/logs/j-301.out"),
            mock.patch.object(sh, "_sacct_rows", return_value=[["301", "sp", "FAILED", "0:53", "cnode014", "00:00:00"]]),
            mock.patch("sys.stderr", err),
        ):
            rc = sh.cmd_logs({"targets": ["301"], "lines": 15, "head": False, "err": False, "verbose": True, "base_dir": "/tmp"})
        self.assertEqual(rc, 1)
        self.assertIn("likely broken node prolog/HW kill", err.getvalue())
        self.assertIn("--sbatch=--exclude=cnode014", err.getvalue())

    def test_cmd_logs_grep(self):
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "j-302.out"
            log.write_text("init\n[PROGRESS] step=10/100\ndebug\n[PROGRESS] step=50/100\n", encoding="utf-8")
            out = io.StringIO()
            with mock.patch.object(sh, "resolve_log", return_value=str(log)), mock.patch("sys.stdout", out):
                rc = sh.cmd_logs({"targets": ["302"], "lines": 1, "grep": r"\[PROGRESS\]", "head": False, "err": False, "verbose": False, "base_dir": td})
            self.assertEqual((rc, out.getvalue()), (0, "[PROGRESS] step=50/100\n"))

    def test_callback_err_preferred_username_hint(self):
        err = io.StringIO()
        with mock.patch("sys.stderr", err), mock.patch.object(i1, "kill_stale_auth"):
            rc = i1.complete_callback(
                "http://127.0.0.1:43210/callback?err=The+configured+username_claim+of+%22preferred_username%22+was+not+received"
            )
        self.assertEqual(rc, 1)
        self.assertIn("galaharoni@tau.ac.il", err.getvalue())

    def test_passthrough_and_transfer_retry_on_mux_255(self):
        calls = []

        def fake_run(cmd, check=False):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 255 if len(calls) == 1 else 0)

        with (
            mock.patch.object(i1, "require_auth", return_value={"valid": True}),
            mock.patch.object(i1, "ssh_opts", side_effect=lambda use_mux=True: ("-o", f"Mux={use_mux}")),
            mock.patch.object(i1.subprocess, "run", side_effect=fake_run),
        ):
            rc = i1.main(["ls", "-la"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 2)
        self.assertIn("Mux=True", calls[0])
        self.assertIn("Mux=False", calls[1])

    def test_spawn_tsh_login_passes_force(self):
        captured_cmd = []

        class DummyProc:
            pid = 424242

            def poll(self):
                return None

            def terminate(self):
                pass

        def fake_popen(cmd, stdout=None, **kwargs):
            captured_cmd.extend(cmd)
            stdout.write(b"Use the following URL:\nhttp://127.0.0.1:43210/abc\n")
            stdout.flush()
            return DummyProc()

        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "state.json"
            with (
                mock.patch.object(i1, "STATE_FILE", sf),
                mock.patch.object(i1, "find_tsh", return_value="/usr/local/bin/tsh"),
                mock.patch.object(i1, "kill_stale_auth"),
                mock.patch.object(i1, "pick_port", return_value=43210),
                mock.patch.object(i1.subprocess, "Popen", side_effect=fake_popen),
                mock.patch.object(
                    i1, "http_get_no_redirect",
                    return_value=(302, {"location": "https://login.nvidia.com/authorize?state=s1"}, ""),
                ),
            ):
                proc, state = i1.spawn_tsh_login(43210, detached=True)
            self.assertIsNone(proc)
            self.assertIn("--force", captured_cmd)
            self.assertEqual(state["port"], 43210)

    def test_tau_sms_auth_start_and_complete_otp(self):
        import base64 as _b64

        nfst_sms = _b64.b64encode(json.dumps({
            "ls": {"current_method": "SMS_OTP:1", "msg": "SMS sent", "recipient": "05*-***-1234"},
        }).encode()).decode()
        user_html = '<form method="POST" action="/osp/sso"><input type="hidden" name="cexid" value="1"><input type="text" name="Ecom_User_ID"></form>'
        pw_html = '<form method="POST" action="/osp/pw"><input type="hidden" name="option" value="credential"><input type="password" name="nffc"></form>'
        sms_html = f'<form method="POST" action="/osp/sms"><input type="hidden" name="nfst" value="{nfst_sms}"><input type="text" name="nffc"></form>'
        saml_html = '<form method="POST" action="https://login.nvidia.com/saml"><input type="hidden" name="SAMLResponse" value="TOK"></form>'

        posted = []

        def fake_fetch(opener, redir, url, data=None, timeout=25.0):
            posted.append((url, data))
            if "login.nvidia.com/authorize" in url:
                return ("https://static-login.nvidia.com/service/default/index.html?redirect_uri=https%3A%2F%2Flogin.nvidia.com%2Fcallback%2Femail&state=st1", "<html></html>", None)
            if "login.nvidia.com/callback/email" in url:
                return ("https://mfa.tau.ac.il/osp/a/TOP/auth/saml2/sso", user_html, None)
            if url.endswith("/osp/sso"):
                return ("https://mfa.tau.ac.il/osp/a/TOP/auth/saml2/sso?sid=0", pw_html, None)
            if url.endswith("/osp/pw"):
                return ("https://mfa.tau.ac.il/osp/a/TOP/auth/app/contractcontinue", sms_html, None)
            if url.endswith("/osp/sms"):
                return ("https://mfa.tau.ac.il/osp/a/TOP/auth/app/contractcontinue", saml_html, None)
            if "login.nvidia.com/saml" in url:
                return (
                    "https://ext-nv-prd-dgxc.teleport.sh/v1/webapi/oidc/callback?state=s&code=c",
                    '<html><head><meta http-equiv="refresh" content="0;URL=\'http://127.0.0.1:43210/callback?response=ok\'" /></head></html>',
                    None,
                )
            raise AssertionError(f"unexpected url: {url}")

        with tempfile.TemporaryDirectory() as td:
            sf = Path(td) / "state.json"
            with (
                mock.patch.object(i1, "STATE_FILE", sf),
                mock.patch.object(i1, "_sso_fetch", side_effect=fake_fetch),
                mock.patch.object(i1, "get_tau_creds", return_value=("alice", "secret")),
                mock.patch.object(i1, "get_auth_status", return_value={"valid": False, "remaining_sec": -1.0, "reason": "expired"}),
                mock.patch.object(i1, "spawn_tsh_login", return_value=(None, {"pid": 0, "port": 43210, "sso_url": "https://login.nvidia.com/authorize?x=1"})),
                mock.patch("sys.stdout", io.StringIO()) as out1,
            ):
                rc1 = i1.run_auth(["start"])
            self.assertEqual(rc1, 0)
            self.assertIn("SMS OTP sent via TAU IdP to 05*-***-1234", out1.getvalue())
            saved = json.loads(sf.read_text(encoding="utf-8"))
            self.assertEqual(saved["mode"], "sms")
            self.assertEqual(saved["otp_field"], "nffc")

            cb_seen = []
            with (
                mock.patch.object(i1, "STATE_FILE", sf),
                mock.patch.object(i1, "_sso_fetch", side_effect=fake_fetch),
                mock.patch.object(i1, "complete_callback", side_effect=lambda u, proc=None: (cb_seen.append(u), 0)[1]),
            ):
                rc2 = i1.run_auth(["complete", "123456"])
            self.assertEqual(rc2, 0)
            self.assertEqual(cb_seen, ["http://127.0.0.1:43210/callback?response=ok"])
            self.assertEqual(posted[-2][1]["nffc"], "123456")


if __name__ == "__main__":
    unittest.main()
