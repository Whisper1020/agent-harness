import os
from pathlib import Path

import httpx
import pytest

from agent_harness.cli import main as cli
from agent_harness.session import SessionManager
from tests.test_model_config import TOML


@pytest.fixture
def home(tmp_path, monkeypatch):
    for key in ("HARNESS_CONFIG", "HARNESS_MODEL", "HARNESS_TEST_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    directory = tmp_path / ".agent-harness"
    directory.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    (work / "config.toml").write_text("invalid local config")
    (work / ".env").write_text("HARNESS_TEST_KEY=untrusted")
    monkeypatch.chdir(work)
    return directory


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [False, True])
async def test_home_defaults_and_overrides(home, monkeypatch, override):
    path = home / "config.toml"
    path.write_text(
        TOML.replace(
            'model="alias"',
            """model="alias"
max_turns=4
[defaults.request_options]
temperature=0.4
max_tokens=80
timeout=30""",
        ),
        encoding="utf-8-sig",
    )
    (home / ".env").write_text("HARNESS_TEST_KEY=test")
    captured = {}

    def build(config, client, executor, tools, context, *, credentials):
        assert credentials == {"test"}
        captured.update(
            config=config, env=client.env_file, tools=tools, cwd=context.cwd
        )
        return object()

    async def run(agent, prompt, *, stream):
        return 0

    monkeypatch.setattr(cli, "Agent", build)
    monkeypatch.setattr(cli, "run_once", run)
    argv = ["run", "--no-session", "hello"]
    if override:
        monkeypatch.setenv("HARNESS_MODEL", "alias")
        argv += [
            "--model",
            "second",
            "--max-turns",
            "7",
            "--max-tokens",
            "15",
            "--timeout",
            "5",
        ]
    assert await cli.launch(cli.parse_args(argv)) == 0
    cfg = captured["config"]
    assert captured["env"] == home / ".env" and captured["cwd"] == Path.cwd()
    assert {"read", "write", "edit"} <= set(captured["tools"].list_names())
    assert cfg.model.id == ("another-model" if override else "real-model")
    assert cfg.max_turns == (7 if override else 4)
    assert cfg.request_options.max_tokens == (15 if override else 80)
    assert cfg.request_options.timeout == (5 if override else 30)
    assert (
        cfg.request_options.temperature == 0.4 and cfg.request_options.max_retries == 0
    )


@pytest.mark.asyncio
async def test_home_errors_do_not_fall_back(home, capsys, monkeypatch):
    opts = cli.parse_args(["run", "hello"])
    path = home / "config.toml"
    for content, expected in [
        (None, str(path)),
        ('model = "private-marker', "invalid TOML syntax"),
        (TOML.replace("[defaults]", "[defaults]\nmax_turns=0"), "max_turns"),
        (TOML, "HARNESS_TEST_KEY"),
    ]:
        if content is not None:
            path.write_text(content)
        assert await cli.launch(opts) == 2
        err = capsys.readouterr().err
        assert expected in err and "private-marker" not in err
    monkeypatch.setenv("HARNESS_CONFIG", "config.toml")
    assert await cli.launch(opts) == 2
    assert "absolute path" in capsys.readouterr().err
    explicit = cli.parse_args(["run", "--config", "config.toml", "hello"])
    assert await cli.launch(explicit) == 2
    assert str(Path.cwd() / "config.toml") in capsys.readouterr().err


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_provider_auth_diagnostic(home, monkeypatch, status, capsys):
    (home / "config.toml").write_text(TOML)
    (home / ".env").write_text("HARNESS_TEST_KEY=placeholder")

    def reject(request):
        assert request.headers["Authorization"] == "Bearer placeholder"
        return httpx.Response(
            status, json={"error": {"message": "sensitive-provider-body"}}
        )

    transport = httpx.MockTransport(reject)
    monkeypatch.setattr(
        httpx.AsyncClient, "_transport_for_url", lambda self, url: transport
    )
    assert await cli.launch(cli.parse_args(["run", "hello"])) == 1
    err = capsys.readouterr().err
    assert "Provider rejected authentication or access" in err
    assert "sensitive-provider-body" not in err and "placeholder" not in err


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("problem", "reason"),
    [
        ("corrupt", "Incomplete final line"),
        ("locked", "locked by another writer"),
        ("fork", "Incomplete fork"),
    ],
)
async def test_continue_reports_latest_failure(home, capsys, problem, reason):
    (home / "config.toml").write_text(TOML)
    (home / ".env").write_text("HARNESS_TEST_KEY=test")
    older = SessionManager(home, Path.cwd())
    older.close()
    before = older.log.path.read_bytes()
    os.utime(older.log.path, (100, 100))
    latest = SessionManager(
        home, Path.cwd(), source=(older.id, None) if problem == "fork" else None
    )
    try:
        if problem != "locked":
            latest.close()
        if problem == "corrupt":
            with latest.log.path.open("ab") as log:
                log.write(b"{")
        raw = latest.log.path.read_bytes()
        assert (
            await cli.launch(
                cli.parse_args(["run", "--no-tools", "--continue", "hello"])
            )
            == 1
        )
        err = capsys.readouterr().err
        assert latest.id in err and reason in err and "--session ID" in err
        assert (
            latest.log.path.read_bytes() == raw
            and older.log.path.read_bytes() == before
        )
    finally:
        latest.close()
