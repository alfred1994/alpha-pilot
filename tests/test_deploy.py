"""部署契约：入口强制纸面模式；安装脚本替换全部占位符、启用新单元并清掉旧交易线的单元。"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
UNITS = sorted((ROOT / "deploy" / "systemd").iterdir())


def bash():
    if os.name != "nt":
        return shutil.which("bash")
    path = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe"     # PATH 上的 bash 可能是 WSL
    return str(path) if path.exists() else None


@unittest.skipUnless(bash(), "需要 bash")
class DeployTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)

    def run_bash(self, script, *args, cwd=ROOT):
        env = {**os.environ, "HOME": self.home.as_posix(), "HERMES_ENV_FILE": (self.home / "env").as_posix()}
        env.pop("XDG_CONFIG_HOME", None)
        result = subprocess.run([bash(), "-c", script, "test", *args], cwd=cwd, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_entrypoint_always_runs_paper_mode_with_private_env(self):
        python = self.home / "project/.venv/bin/python"
        python.parent.mkdir(parents=True)
        (self.home / "project/deploy").mkdir()
        shutil.copy(ROOT / "deploy/run.sh", self.home / "project/deploy/run.sh")
        python.write_text('#!/usr/bin/env bash\necho "$BROKER_MODE $SECRET $*"\n', encoding="utf-8", newline="\n")
        python.chmod(0o755)
        (self.home / "env").write_text("export BROKER_MODE=real\nSECRET=s1\n", encoding="utf-8", newline="\n")
        self.assertEqual(self.run_bash('bash "$1/deploy/run.sh" main.py --ai-agent', (self.home / "project").as_posix()).strip(), "paper s1 main.py --ai-agent")

    def test_install_replaces_placeholders_and_retires_the_old_line(self):
        unit_dir = self.home / ".config/systemd/user"
        unit_dir.mkdir(parents=True)
        for name in ("alpha-pilot-auto.service", "alpha-pilot-doctor.timer", "other.service"):
            (unit_dir / name).write_text("[Unit]\n", encoding="utf-8")
        source = (ROOT / "scripts/deploy_hermes.sh").read_text(encoding="utf-8")
        functions = source[:source.index("\nensure_swap\nprepare_git_repository\n")]
        log = self.run_bash(functions + '\nsystemctl() { echo "systemctl $*"; }\nretire_old_units; install_units; restart_services',
                            "/srv/alpha-pilot", "main", "python3", "", "", "127.0.0.1", "8123")
        self.assertEqual({p.name for p in unit_dir.iterdir()}, {u.name for u in UNITS} | {"other.service"})
        installed = "\n".join(p.read_text(encoding="utf-8") for p in unit_dir.iterdir())
        self.assertNotIn("@", installed)
        self.assertIn("/srv/alpha-pilot/deploy/run.sh main.py --web --host 127.0.0.1 --port 8123", installed)
        self.assertIn("disable --now alpha-pilot-doctor.timer", log)
        for unit in UNITS:
            if unit.suffix == ".timer":
                self.assertIn(f"enable --now {unit.name}", log)
        self.assertIn("restart alpha-pilot-agent.service", log)

    def test_every_unit_uses_the_safe_entrypoint_and_a_real_command(self):
        sys.path.insert(0, str(ROOT))
        from main import build_parser
        for unit in UNITS:
            text = unit.read_text(encoding="utf-8")
            if unit.suffix == ".timer":
                self.assertTrue(unit.with_suffix(".service").exists(), unit.name)
                continue
            command = re.search(r"^ExecStart=/usr/bin/env bash @PROJECT_DIR@/deploy/run\.sh (.+)$", text, re.M).group(1)
            if command.startswith("main.py"):
                build_parser().parse_args(command.replace("@WEB_HOST@", "127.0.0.1").replace("@WEB_PORT@", "1").split()[1:])
            else:
                self.assertTrue((ROOT / (command.split()[1].replace(".", "/") + ".py")).exists(), command)


if __name__ == "__main__":
    unittest.main()
