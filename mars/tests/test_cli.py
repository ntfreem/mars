"""The test CLI: its `log` command and the mars-cli entry point.

`log` read entry["status_code"], but API call log entries store the status as "status", so the
command crashed the CLI with a KeyError as soon as any API call had been made. The console-script
entry point named the async main(), which only creates a coroutine and never runs it."""
import asyncio
import inspect
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from mars import cli as cli_module  # noqa: E402
from mars.agent import MarsAgent  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")


def test_log_command_shows_api_calls(monkeypatch, capsys):
    async def no_spec(self):
        self._initialized = True

    async def no_close(self):
        pass

    monkeypatch.setattr(MarsAgent, "initialize", no_spec)
    monkeypatch.setattr(MarsAgent, "close", no_close)
    monkeypatch.setattr(MarsAgent, "api_call_log", property(lambda self: [{
        "tool": "block_latest", "endpoint": "GET /api/blocks/latest", "status": 200,
        "duration_ms": 42, "success": True, "timestamp": 0,
    }]))
    commands = iter(["log", "quit"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(commands))
    monkeypatch.setattr(sys, "argv", ["mars-cli", "--anthropic-key", "sk-ant-test"])

    asyncio.run(cli_module.main())

    out = capsys.readouterr().out
    assert "GET /api/blocks/latest" in out
    assert "200 (42ms)" in out


def test_console_script_entry_point_is_sync():
    assert not inspect.iscoroutinefunction(cli_module.cli)
    with open(os.path.join(ROOT, "setup.py")) as f:
        assert '"mars-cli=mars.cli:cli"' in f.read()
