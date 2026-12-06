import json
import os
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from proofmesh.db import ProofMeshDB
from proofmesh.rpc import dispatch, tool_definition
from proofmesh.service import ProofMeshService
from proofmesh.signatures import PAGE_BYTES, SignatureIndex
from proofmesh.verifier import Verifier


EXT = "ResearchSupport.Fixture"
TARGET = "Conjectures.Demo.Target"
TOOL = "get_allowed_import_signatures"


def call(service, role="prover", **args):
    return dispatch(service, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": TOOL, "arguments": {"task_id": "task", **args}}},
                    role=role)


def test_existing_tasks_and_role_scope(tmp_path):
    index = tmp_path / "signatures.json"
    decl = {"name": "Support.identity", "type": "∀ (n : Nat), n = n"}
    allowed = [EXT, TARGET, "Mathlib", "ResearchSupport.Unindexed"]
    modules = {EXT: [decl], TARGET: [decl], "Other.Project": [decl]}
    index.write_text(json.dumps({"revision": "v1", "modules": modules}), encoding="utf-8")
    with closing(ProofMeshDB(":memory:")) as db:
        old = ProofMeshService(db, Verifier("mock"))
        old.create_task(TARGET, "True", task_id="task", allowed_imports=allowed)
        old.create_task("Conjectures.Demo.Other", "True", task_id="other", allowed_imports=["Other.Project"])
        assert old.get_allowed_import_signatures("task") == dict(revision=None, signatures=[], next_offset=None)
        svc = ProofMeshService(db, Verifier("mock"), import_signature_index=index)
        index.write_text("removed after startup", encoding="utf-8")
        expected = dict(revision="v1", signatures=[dict(module=EXT, **decl)], next_offset=None)
        for role in ("prover", "planner", "admin"):
            for args in ({}, {"module_name": EXT}):
                result = call(svc, role, **args)["result"]
                assert not result["isError"] and json.loads(result["content"][0]["text"]) == expected
        assert call(svc, task_id="other", module_name=EXT)["error"]["code"] == -32003
        assert call(svc, "draft_verifier")["error"]["code"] == -32003
        for name in (TARGET, "Other.Project", "Mathlib", "../outside", str(tmp_path), ""):
            error = call(svc, module_name=name)["error"]
            assert error["code"] == -32003 and str(tmp_path) not in error["message"]
        fallback = call(svc, module_name="ResearchSupport.Unindexed")["result"]
        assert not fallback["isError"]
        payload = json.loads(fallback["content"][0]["text"])
        assert payload["revision"] == "v1" and payload["signatures"] == [] and payload["next_offset"] is None
        assert "export_signatures.lean" in payload["hint"]
        assert call(svc, task_id="missing")["result"]["isError"]
        for offset in (True, -1, 2**63):
            assert call(svc, offset=offset)["result"]["isError"]
        assert tool_definition(TOOL)["inputSchema"]["required"] == ["task_id"]


def test_unindexed_allowed_module_returns_hint_not_error(tmp_path):
    with closing(ProofMeshDB(":memory:")) as db:
        svc = ProofMeshService(db, Verifier("mock"))
        svc.create_task(TARGET, "True", task_id="task", allowed_imports=[EXT])
        result = call(svc, module_name=EXT)["result"]
        assert not result["isError"]
        payload = json.loads(result["content"][0]["text"])
        assert payload["revision"] is None and payload["signatures"] == []
        assert "hint" in payload


def test_local_stdio_uses_host_index(tmp_path):
    index = tmp_path / "registered.json"
    database = tmp_path / "board.sqlite"
    decl = dict(name="Support.goal", type="True")
    index.write_text(json.dumps(dict(revision="v2", modules={EXT: [decl]})), encoding="utf-8")
    with closing(ProofMeshDB(database)) as db:
        ProofMeshService(db, Verifier("mock")).create_task(TARGET, "True", task_id="task", allowed_imports=[EXT])
    args = dict(task_id="task", module_name=EXT)
    request = dict(jsonrpc="2.0", id=1, method="tools/call", params=dict(name=TOOL, arguments=args))
    result = subprocess.run([sys.executable, "-m", "proofmesh.mcp_stdio", "--db", database, "--verifier-backend", "mock"],
                            input=json.dumps(request) + "\n", text=True, capture_output=True, check=True, timeout=15,
                            env={**os.environ, "PROOFMESH_IMPORT_SIGNATURE_INDEX": str(index)})
    text = json.loads(result.stdout)["result"]["content"][0]["text"]
    assert json.loads(text) == dict(revision="v2", signatures=[dict(module=EXT, **decl)], next_offset=None)


@pytest.mark.parametrize("has_next", [True, False])
def test_exact_page_size_preserves_the_complete_type(tmp_path, has_next):
    decl = dict(name="A", type="")
    expected = dict(revision="v1", signatures=[dict(module=EXT, **decl)], next_offset=1 if has_next else None)
    available = PAGE_BYTES - len(json.dumps(expected, ensure_ascii=False).encode())
    decl["type"] = "x" * available
    expected["signatures"][0]["type"] = decl["type"]
    assert len(json.dumps(expected, ensure_ascii=False).encode()) == PAGE_BYTES
    modules = {EXT: [decl, dict(name="B", type="Nat")] if has_next else [decl]}
    path = tmp_path / "exact.json"
    path.write_text(json.dumps(dict(revision="v1", modules=modules)), encoding="utf-8")
    assert SignatureIndex(path).page([EXT], TARGET, None, 0) == expected


def test_utf8_page_budget_and_large_signature(tmp_path):
    decls = [{"name": f"S.d{i:03}", "type": "∀ (次数 : Nat), " * 64 + "True"} for i in range(40)]
    decls.append({"name": "S.long", "type": "Nat → " * 1600 + "Nat"})
    index = tmp_path / "catalog.json"
    index.write_text(json.dumps({"modules": {EXT: list(reversed(decls))}, "revision": "test"}), encoding="utf-8")
    cache = SignatureIndex(index)
    rows = []
    while True:
        page = cache.page([EXT], TARGET, None, len(rows))
        assert len(json.dumps(page, ensure_ascii=False).encode()) <= PAGE_BYTES
        rows.extend(page["signatures"])
        if page["next_offset"] is None:
            break
        assert page["signatures"] and page["next_offset"] == len(rows)
    assert [row["name"] for row in rows] == [d["name"] for d in decls]
    assert rows[-1]["type"] is None and rows[-1]["type_omitted"] == "byte_limit"
    assert cache.page([EXT], TARGET, None, 2**63 - 1)["signatures"] == []


@pytest.mark.parametrize("legacy", [False, True])
def test_real_lean_export_has_only_public_signatures(lean_project, tmp_path, legacy):
    project, lake = lean_project
    env = {**os.environ, "PATH": str(lake.parent) + os.pathsep + os.environ["PATH"]}
    source = tmp_path / "SignatureFixture.lean"
    fixture = (
        'module\npublic import Init.Data.Nat.Basic\nnamespace Support\n'
        'public theorem identity (n : Nat) : n = n := rfl\n'
        'private def hiddenImplementation := 74812\n'
        'public def counter : Nat := hiddenImplementation\n'
        'public abbrev Counter := Nat\n'
        'public abbrev «two words» := Nat\n'
        'public def quotedType : «two words» := (0 : Nat)\n'
        'public abbrev «/home/private/decl» := Nat\n'
        'public def revealsName : «/home/private/decl» := (0 : Nat)\n'
        'public theorem sensitive : "/home/private/input" = "/home/private/input" := rfl\n'
        'end Support\n')
    if legacy:
        fixture = fixture.replace("module\n", "").replace("public ", "").replace(
            "end Support", "private def SecretType := Nat\ndef internalType : SecretType := (0 : Nat)\nend Support")
    source.write_text(fixture, encoding="utf-8")
    lean = lake.with_name("lean" + lake.suffix)
    env["LEAN_PATH"] = os.pathsep.join((str(tmp_path), str(project / ".lake/build/lib/lean")))
    subprocess.run([lean, "-o", "SignatureFixture.olean", source.name], cwd=tmp_path,
                   env=env, check=True, timeout=120)
    script = Path(__file__).resolve().parents[1] / "proofmesh/export_signatures.lean"
    output = subprocess.check_output([lean, "--run", script, "v1", "SignatureFixture"], cwd=tmp_path,
                                     env=env, encoding="utf-8", timeout=120)
    index = tmp_path / "index.json"
    index.write_text(output, encoding="utf-8")
    cache = SignatureIndex(index)
    rows = cache.page(["SignatureFixture"], TARGET, "SignatureFixture", 0)["signatures"]
    names = {row["name"] for row in rows}
    assert names == {"Support.Counter", "Support.counter", "Support.identity", "Support.«two words»", "Support.quotedType"}
    assert "«two words»" in next(row["type"] for row in rows if row["name"] == "Support.quotedType")
    assert "∀ (n : Nat)" in next(row["type"] for row in rows if row["name"] == "Support.identity")
    for secret in ("hiddenImplementation", "SecretType", "74812", "rfl", "/home/private", str(tmp_path)):
        assert secret not in output


def test_real_lean_rejects_overlong_export_name(lean_project, tmp_path):
    _, lake = lean_project
    lean = lake.with_name("lean" + lake.suffix)
    name = "α" * 513
    (tmp_path / "LongName.lean").write_text(f"def {name} : Nat := 0\n", encoding="utf-8")
    subprocess.run([lean, "-o", "LongName.olean", "LongName.lean"], cwd=tmp_path, check=True, timeout=120)
    script = Path(__file__).resolve().parents[1] / "proofmesh/export_signatures.lean"
    env = {**os.environ, "LEAN_PATH": str(tmp_path), "PATH": str(lake.parent) + os.pathsep + os.environ["PATH"]}
    result = subprocess.run([lean, "--run", script, "v1", "LongName"], cwd=tmp_path, env=env,
                            capture_output=True, encoding="utf-8", timeout=120)
    assert result.returncode != 0 and not result.stdout.strip()
    assert "1024 UTF-8 bytes" in result.stderr and name in result.stderr


SEARCH = "search_task_imports"


def search_call(service, role="prover", **args):
    return dispatch(service, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                              "params": {"name": SEARCH, "arguments": {"task_id": "task", **args}}},
                    role=role)


def search_payload(response):
    result = response["result"]
    assert not result["isError"]
    return json.loads(result["content"][0]["text"])


def test_search_never_leaves_the_allowed_modules(tmp_path):
    index = tmp_path / "signatures.json"
    row = dict(name="Support.add_comm", type="∀ (n m : Nat), n + m = m + n")
    modules = {EXT: [row], TARGET: [row], "Other.Project": [row]}
    index.write_text(json.dumps({"revision": "v1", "modules": modules}), encoding="utf-8")
    with closing(ProofMeshDB(":memory:")) as db:
        old = ProofMeshService(db, Verifier("mock"))
        old.create_task(TARGET, "True", task_id="task", allowed_imports=[EXT])
        old.create_task("Conjectures.Demo.Other", "True", task_id="other", allowed_imports=["Other.Project"])
        svc = ProofMeshService(db, Verifier("mock"), import_signature_index=index)

        assert search_payload(search_call(svc, query="add_comm"))["signatures"] == [dict(module=EXT, **row)]
        assert search_payload(search_call(svc, query="n + m = m + n"))["signatures"] == [dict(module=EXT, **row)]
        assert search_payload(search_call(svc, query="nat"))["signatures"] == [dict(module=EXT, **row)]

        assert search_call(svc, query="add_comm", limit=0)["result"]["isError"]
        assert search_call(svc, query="add_comm", limit=6)["result"]["isError"]
        assert search_call(svc, query="")["result"]["isError"]
        assert search_call(svc, query="add_comm")["result"]["isError"] is False
        assert search_call(svc, role="draft_verifier", query="add_comm")["error"]["code"] == -32003
        assert search_call(svc, task_id="missing", query="add_comm")["result"]["isError"]


def test_search_returns_at_most_five_matches(tmp_path):
    index = tmp_path / "signatures.json"
    rows = [dict(name=f"Support.lemma_{index:02d}", type="True") for index in range(9)]
    index.write_text(json.dumps({"revision": "v1", "modules": {EXT: rows}}), encoding="utf-8")
    with closing(ProofMeshDB(":memory:")) as db:
        ProofMeshService(db, Verifier("mock")).create_task(TARGET, "True", task_id="task", allowed_imports=[EXT])
        svc = ProofMeshService(db, Verifier("mock"), import_signature_index=index)
        assert len(search_payload(search_call(svc, query="lemma"))["signatures"]) == 5
        assert len(search_payload(search_call(svc, query="lemma", limit=3))["signatures"]) == 3
        assert len(search_payload(search_call(svc, query="lemma_08"))["signatures"]) == 1


@pytest.mark.parametrize(("query", "limit", "target_type"), [
    ("α Nat", 5, "∀ α : Type, α → Nat"),
    ("Nat ≤", 1, "∀ (n : Nat), n ≤ n"),
])
def test_search_keeps_unicode_query_terms_before_limiting(tmp_path, query, limit, target_type):
    rows = [dict(name=f"Support.a{i}", type="Nat → Nat") for i in range(6)]
    target = dict(name="Support.zzz", type=target_type)
    path = tmp_path / "signatures.json"
    path.write_text(json.dumps({"revision": "v1", "modules": {EXT: rows + [target]}}), encoding="utf-8")
    with closing(ProofMeshDB(":memory:")) as db:
        svc = ProofMeshService(db, Verifier("mock"), import_signature_index=path)
        svc.create_task(TARGET, "True", task_id="task", allowed_imports=[EXT])
        result = search_payload(search_call(svc, query=query, limit=limit))
        assert result["signatures"] == [dict(module=EXT, **target)]


def test_search_reaches_declarations_beyond_the_first_page(tmp_path):
    index = tmp_path / "signatures.json"
    filler = [dict(name=f"Support.a{number:04d}", type="x" * 40) for number in range(300)]
    unique = dict(name="Support.zzz_unique_marker", type="∀ (n : Nat), n = n")
    index.write_text(json.dumps({"revision": "v1", "modules": {EXT: filler + [unique]}}), encoding="utf-8")
    with closing(ProofMeshDB(":memory:")) as db:
        ProofMeshService(db, Verifier("mock")).create_task(TARGET, "True", task_id="task", allowed_imports=[EXT])
        svc = ProofMeshService(db, Verifier("mock"), import_signature_index=index)
        first_page = svc.import_signatures.page([EXT], TARGET, None, 0)
        assert first_page["next_offset"] is not None
        assert unique["name"] not in {row["name"] for row in first_page["signatures"]}
        assert search_payload(search_call(svc, query="zzz_unique_marker"))["signatures"] == [dict(module=EXT, **unique)]


def test_search_tool_definition():
    schema = tool_definition(SEARCH)["inputSchema"]
    assert schema["required"] == ["task_id", "query"]
    assert schema["properties"]["limit"]["maximum"] == 5
    assert schema["properties"]["query"]["maxLength"] == 256
    assert "256 UTF-8 bytes" in schema["properties"]["query"]["description"]
