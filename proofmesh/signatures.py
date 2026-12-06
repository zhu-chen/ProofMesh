"""Read the operator's offline signature index without opening files on member requests."""

import json
import re
from itertools import chain, islice
from pathlib import Path

from .guard import is_base_import


PAGE_BYTES = 8192
MAX_OFFSET = 2**63 - 1
MAX_QUERY_BYTES = 256
MAX_RESULTS = 5
MODULE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*")


def extension_module(name):
    return (isinstance(name, str) and len(name) <= 256 and MODULE_NAME.fullmatch(name)
            and not is_base_import(name) and name.split(".")[0] not in {"Init", "Lean", "Std", "Lake"})


def json_bytes(value):
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _match_rank(row, needle, tokens):
    """Rank one declaration against a lowercase query; None means no match."""
    name = row["name"].lower()
    if name == needle or name.endswith("." + needle):
        return 0
    if needle in name:
        return 1
    typ = " ".join(row["type"].lower().split())
    if needle in typ:
        return 2
    haystack = name + " " + typ
    if tokens and all(token in haystack for token in tokens):
        return 3
    return None


class SignatureIndex:
    def __init__(self, path=None):
        self.revision = None
        self.modules = {}
        if path is None:
            return
        catalog = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(catalog, dict) or catalog.keys() != {"revision", "modules"}:
            raise ValueError("expected revision and modules in signature index")
        revision = catalog["revision"]
        if not isinstance(revision, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", revision):
            raise ValueError("invalid signature index revision")
        self.revision = revision
        if not isinstance(catalog["modules"], dict):
            raise ValueError("expected signature index modules")
        for module, declarations in catalog["modules"].items():
            if not extension_module(module) or not isinstance(declarations, list):
                raise ValueError("invalid signature index module")
            rows = []
            for decl in declarations:
                if not isinstance(decl, dict) or decl.keys() != {"name", "type"}:
                    raise ValueError("expected a declaration name and type")
                name, typ = decl["name"], decl["type"]
                if (not isinstance(name, str) or not 0 < len(name.encode()) <= 1024
                        or not isinstance(typ, str) or not typ.strip()):
                    raise ValueError("invalid declaration in signature index")
                row = dict(module=module, name=name, type=typ)
                rows.append((row, json_bytes(row)))
            self.modules[module] = sorted(rows, key=lambda item: item[0]["name"])

    def page(self, allowed, target, module_name, offset):
        if type(offset) is not int or not 0 <= offset <= MAX_OFFSET:
            raise ValueError("offset must be a nonnegative 63-bit integer")
        if module_name is not None:
            if not extension_module(module_name) or module_name == target or module_name not in allowed:
                raise PermissionError("module is outside the task signature scope")
            if module_name not in self.modules:
                # An allowed dependency without a registered index is a Host catalogue gap,
                # not a member error: keep the retrieval path usable and explain the remedy.
                return dict(revision=self.revision, signatures=[], next_offset=None,
                            hint=("No signature index is registered for this module yet. Ask the Host operator "
                                  "to export it with proofmesh/export_signatures.lean and restart the Host with "
                                  "--import-signature-index (see docs/ARCHITECTURE.md). Until then use "
                                  "search_task_imports or the module's public Lean sources for names."))
            modules = [module_name]
        else:
            modules = sorted((set(allowed) & self.modules.keys()) - {target})
        page = dict(revision=self.revision, signatures=[], next_offset=None)
        total = sum(len(self.modules[module]) for module in modules)
        if offset >= total:
            return page
        rows = chain.from_iterable(self.modules[module] for module in modules)
        empty_bytes = json_bytes(page)  # Includes [] and the four bytes for null.
        rows_bytes = 0
        for index, (row, size) in enumerate(islice(rows, offset, None), start=offset):
            cursor = index + 1 if index + 1 < total else None
            header_bytes = empty_bytes - len("null") + json_bytes(cursor)
            if header_bytes + size > PAGE_BYTES:
                row = dict(row, type=None, type_omitted="byte_limit")
                size = json_bytes(row)
            added = size + (2 if page["signatures"] else 0)
            if header_bytes + rows_bytes + added > PAGE_BYTES:
                break  # The previous row already set the cursor for this page.
            page["signatures"].append(row.copy())
            page["next_offset"] = cursor
            rows_bytes += added
        return page

    def search(self, allowed, target, query, limit=MAX_RESULTS):
        """Match declaration names or types across every allowed module, not just one page."""
        if not isinstance(query, str) or not query.strip() or len(query.encode("utf-8")) > MAX_QUERY_BYTES:
            raise ValueError(f"query must be 1 to {MAX_QUERY_BYTES} UTF-8 bytes")
        if type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
            raise ValueError(f"limit must be an integer from 1 to {MAX_RESULTS}")
        needle = " ".join(query.lower().split())
        tokens = re.findall(r"\w+|[^\w\s]+", needle)
        matches = []
        for module in sorted((set(allowed) & self.modules.keys()) - {target}):
            for row, _ in self.modules[module]:
                rank = _match_rank(row, needle, tokens)
                if rank is not None:
                    matches.append((rank, module, row))
        matches.sort(key=lambda item: (item[0], item[1], item[2]["name"]))
        return dict(revision=self.revision, signatures=[item[2].copy() for item in matches[:limit]])
