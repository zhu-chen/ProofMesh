"""Windows MCP JSON config writing and BOM diagnostics (issue #138)."""

import json

import pytest

from proofmesh import cli


def run(capsys, *argv):
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_connect_write_creates_utf8_json_without_bom(tmp_path, capsys):
    target = tmp_path / "config" / "mcp_config.json"
    code, out, err = run(capsys, "connect", "--client", "antigravity", "--write", str(target))
    assert code == 0, err
    raw = target.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    payload = json.loads(raw.decode("utf-8"))
    assert payload["mcpServers"]["proofmesh"]["command"] == "proofmesh-mcp-stdio"
    assert str(target) in out


def test_connect_write_refuses_to_clobber_without_force(tmp_path, capsys):
    target = tmp_path / "mcp_config.json"
    target.write_text('{"keep": true}\n', encoding="utf-8")
    code, _, err = run(capsys, "connect", "--client", "antigravity", "--write", str(target))
    assert code == 2 and "--force" in err
    assert json.loads(target.read_text(encoding="utf-8")) == {"keep": True}
    code, _, err = run(capsys, "connect", "--client", "antigravity", "--write", str(target), "--force")
    assert code == 0, err
    assert "mcpServers" in json.loads(target.read_text(encoding="utf-8"))


def test_connect_write_rejects_non_json_clients(tmp_path, capsys):
    code, _, err = run(capsys, "connect", "--client", "mistral-vibe", "--write", str(tmp_path / "config.toml"))
    assert code == 2 and "JSON" in err
    assert not (tmp_path / "config.toml").exists()


@pytest.mark.parametrize("body, ok", [
    (b'{"mcpServers": {}}\n', True),
    (b'\xef\xbb\xbf{"mcpServers": {}}\n', False),
    (b'{"mcpServers": ', False),
])
def test_mcp_config_health_detects_bom_and_invalid_json(tmp_path, body, ok):
    path = tmp_path / "mcp_config.json"
    path.write_bytes(body)
    healthy, detail = cli.mcp_config_health(path)
    assert healthy is ok
    assert ("BOM" in detail) if body.startswith(b"\xef\xbb\xbf") else detail


def test_doctor_mcp_config_fails_on_bom(tmp_path, capsys):
    path = tmp_path / "mcp_config.json"
    path.write_bytes(b'\xef\xbb\xbf{"mcpServers": {}}')
    code, out, _ = run(capsys, "doctor", "--json", "--mcp-config", str(path))
    assert code == 1
    report = json.loads(out)
    assert report["checks"]["mcp_config"]["ok"] is False
    assert "BOM" in report["checks"]["mcp_config"]["detail"]
