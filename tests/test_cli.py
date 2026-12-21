"""统一命令行入口与环境自检的离线测试。"""
from __future__ import annotations

import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from inv import __version__
from inv import cli
from inv import doctor
from inv import paths

REPO_ROOT = Path(__file__).resolve().parents[1]


class DefaultHistoryDirTest(unittest.TestCase):
    def test_env_override_takes_priority(self):
        with patch.dict(os.environ, {paths.HISTORY_ENV_VAR: r'D:\custom-history'}):
            self.assertEqual(paths.default_history_dir(), r'D:\custom-history')

    def test_fallback_is_legacy_path_string(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / 'inv-quant-trader'
            project.mkdir()
            with patch.dict(os.environ, {paths.HISTORY_ENV_VAR: ''}), \
                    patch.object(paths, 'project_root', return_value=project):
                self.assertEqual(paths.default_history_dir(), r'E:\Project\inv-trend-trading\data')

    def test_whitespace_env_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / 'inv-quant-trader'
            project.mkdir()
            with patch.dict(os.environ, {paths.HISTORY_ENV_VAR: '   '}), \
                    patch.object(paths, 'project_root', return_value=project):
                self.assertEqual(paths.default_history_dir(), r'E:\Project\inv-trend-trading\data')

    def test_new_sibling_repo_name_is_preferred(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / 'inv-quant-trader'
            project.mkdir()
            new_data = root / 'inv-trend-platform' / 'data'
            old_data = root / 'inv-trend-trading' / 'data'
            new_data.mkdir(parents=True)
            old_data.mkdir(parents=True)
            with patch.dict(os.environ, {paths.HISTORY_ENV_VAR: ''}), \
                    patch.object(paths, 'project_root', return_value=project):
                self.assertEqual(paths.default_history_dir(), str(new_data))

    def test_legacy_sibling_repo_name_still_supported(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / 'inv-quant-trader'
            project.mkdir()
            old_data = root / 'inv-trend-trading' / 'data'
            old_data.mkdir(parents=True)
            with patch.dict(os.environ, {paths.HISTORY_ENV_VAR: ''}), \
                    patch.object(paths, 'project_root', return_value=project):
                self.assertEqual(paths.default_history_dir(), str(old_data))


class CliDispatchTest(unittest.TestCase):
    def test_version_subcommand(self):
        stream = io.StringIO()
        with patch('sys.stdout', new=stream):
            code = cli.main(['version'])
        self.assertEqual(code, 0)
        self.assertIn('inv-quant-trader', stream.getvalue())
        self.assertIn(__version__, stream.getvalue())

    def test_no_command_prints_help_and_returns_2(self):
        stream = io.StringIO()
        with patch('sys.stdout', new=stream):
            code = cli.main([])
        self.assertEqual(code, 2)
        self.assertIn('trade', stream.getvalue())
        self.assertIn('doctor', stream.getvalue())

    def test_trade_forwards_arguments(self):
        received = []
        fake = SimpleNamespace(main=lambda argv: received.append(list(argv)) or 0)
        with patch.object(cli, '_load_root_script', return_value=fake) as loader:
            code = cli.main(['trade', '--mode', 'backtest', '--symbol', 'ETH'])
        self.assertEqual(code, 0)
        loader.assert_called_once_with('交易运行')
        self.assertEqual(received, [['--mode', 'backtest', '--symbol', 'ETH']])

    def test_research_restores_argv_and_calls_main(self):
        seen = []
        fake = SimpleNamespace(main=lambda: seen.append(list(sys.argv)))
        original = list(sys.argv)
        with patch.object(cli, '_load_root_script', return_value=fake) as loader:
            code = cli.main(['research', '--phase', 'development'])
        self.assertEqual(code, 0)
        loader.assert_called_once_with('策略研究')
        self.assertEqual(seen[0][1:], ['--phase', 'development'])
        self.assertEqual(sys.argv, original)

    def test_legacy_forwards_arguments(self):
        received = []
        fake = SimpleNamespace(legacy_main=lambda argv: received.append(list(argv)) or 1)
        with patch.object(cli, '_load_root_script', return_value=fake) as loader:
            code = cli.main(['legacy', '--cycles', '1'])
        self.assertEqual(code, 1)
        loader.assert_called_once_with('run')
        self.assertEqual(received, [['--cycles', '1']])

    def test_doctor_rejects_extra_arguments(self):
        stream = io.StringIO()
        with patch('sys.stderr', new=stream):
            code = cli.main(['doctor', '--verbose'])
        self.assertEqual(code, 2)
        self.assertIn('doctor', stream.getvalue())

    def test_missing_root_script_gives_actionable_message(self):
        with patch.object(cli, '_repo_root', return_value=Path(r'Z:\definitely-missing-root')):
            with self.assertRaises(SystemExit) as ctx:
                cli.main(['trade'])
        self.assertIn('pip install -e .', str(ctx.exception))

    def test_python_dash_m_entry_help(self):
        env = {**os.environ, 'PYTHONUTF8': '1', 'PYTHONIOENCODING': 'utf-8'}
        completed = subprocess.run(
            [sys.executable, '-m', 'inv', '--help'],
            cwd=REPO_ROOT, capture_output=True, text=True, encoding='utf-8',
            env=env, timeout=60,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn('trade', completed.stdout)
        self.assertIn('research', completed.stdout)


class DoctorTest(unittest.TestCase):
    def test_checks_cover_core_sections(self):
        checks = doctor.run_checks()
        names = {item for _, item, _ in checks}
        self.assertIn('Python 版本', names)
        self.assertIn('运行配置', names)
        self.assertIn('历史行情目录', names)
        self.assertIn('依赖 numpy', names)
        for level, _, _ in checks:
            self.assertIn(level, {'PASS', 'WARN', 'FAIL'})

    def test_main_reports_summary(self):
        stream = io.StringIO()
        with patch.object(doctor, 'run_checks', return_value=[('PASS', 'Python 版本', 'ok')]), \
                patch('sys.stdout', new=stream):
            code = doctor.main()
        self.assertEqual(code, 0)
        self.assertIn('FAIL 0', stream.getvalue())

    def test_main_returns_nonzero_on_failure(self):
        stream = io.StringIO()
        with patch.object(doctor, 'run_checks', return_value=[('FAIL', '依赖 numpy', '未安装')]), \
                patch('sys.stdout', new=stream):
            code = doctor.main()
        self.assertEqual(code, 1)


if __name__ == '__main__':
    unittest.main()