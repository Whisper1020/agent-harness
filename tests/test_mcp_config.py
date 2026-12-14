import sys
from pathlib import Path

import pytest

from agent_harness.config import load_config
from agent_harness.mcp import MCPError, MCPManager, ServerConfig

HERE = Path(__file__).resolve().parents[1] / "examples/mcp_demo"
STD = dict(transport="stdio", command="python")
WEB = dict(transport="streamable_http", url="https://example.com/mcp")


def test_config_and_filters(tmp_path):
    cfg = load_config(HERE / "config.example.toml").mcp_servers
    assert cfg["calculator"].includes("add")
    assert not cfg["calculator"].includes("failure")
    assert not cfg["web"].enabled
    assert ServerConfig(**STD).includes("arbitrary")
    assert not ServerConfig(**STD, enabled_tools=[]).includes("add")
    assert not ServerConfig(**STD, disabled_tools=["add"]).includes("add")
    for suffix in [
        "[mcp_servers.web]",
        '[mcp_servers."bad.name"]\ntransport="stdio"\ncommand="python"',
        'typo="private-value"',
    ]:
        path = tmp_path / "test.toml"
        path.write_text(
            (HERE / "config.example.toml").read_text(encoding="utf8") + "\n" + suffix,
            encoding="utf8",
        )
        with pytest.raises(ValueError) as caught:
            load_config(path)
        assert "private-value" not in str(caught.value)


@pytest.mark.parametrize(
    "fields",
    [
        STD | {"transport": "sse"},
        STD | {"url": "https://example.com"},
        WEB | {"args": []},
        WEB | {"env": {}},
        STD | {"required": True},
        STD | {"enabled": 1},
        STD | {"startup_timeout_sec": 0},
        STD | {"tool_timeout_sec": float("inf")},
        STD | {"tool_timeout_sec": float("nan")},
        STD | {"tool_timeout_sec": True},
        STD | {"command": " "},
        STD | {"enabeld": True},
        STD | {"env": {"A-B": "t"}},
        STD | {"inherit_env": ["1"]},
        STD | {"enabled_tools": ["a", "a"]},
        STD | {"disabled_tools": [""]},
        WEB | {"bearer_token_env_var": "A B"},
        *[
            WEB | {"url": url}
            for url in [
                "http://example.org",
                "http://localhost@evil.test",
                "http://127.0.0.1:99999",
                "file://localhost",
                "https://",
                "https://x?token=value",
                "https://x\\foo",
            ]
        ],
    ],
)
def test_config_errors(fields):
    with pytest.raises(ValueError):
        ServerConfig(**fields)


@pytest.mark.asyncio
async def test_disabled_and_missing_dependency(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "mcp.client", None)
    configs = dict(off=STD, opt=WEB | {"enabled": True})
    async with MCPManager(configs, base_dir=tmp_path) as manager:
        assert "Disabled" in manager.describe("off")
        assert "pip install" in manager.describe("opt")
        assert not manager.get_tools()
    with pytest.raises(MCPError, match="pip install"):
        await MCPManager(
            {"req": WEB | {"enabled": True, "required": True}}, base_dir=tmp_path
        ).start()


def test_command_resolution(monkeypatch, tmp_path):
    pytest.importorskip("mcp")
    trusted = tmp_path / "trusted"
    trusted.mkdir()
    monkeypatch.chdir(tmp_path)
    (tmp_path / "python.exe").touch()
    (tmp_path / "ambiguous.exe").touch()
    monkeypatch.setenv("PATH", ".")
    cfg = ServerConfig(**STD, args=["program.py"])
    params = cfg.stdio_parameters(trusted)
    assert Path(params.command) == Path(sys.executable)
    assert Path(params.cwd) == trusted and params.args == ["program.py"]
    with pytest.raises(MCPError):
        ServerConfig(transport="stdio", command="ambiguous.exe").stdio_parameters(
            trusted
        )
