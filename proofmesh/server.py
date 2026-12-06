"""Threaded stateless MCP/REST server and lease reconciler."""

import argparse
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import signal
import sqlite3
import sys
import threading
import time
from copy import copy
from collections import Counter, deque
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

from . import __version__
from .admin import AdminSettings, GOLDBACH_FORMATS, StaleSetting
from .capacity import Capacity
from .dashboard import render, render_join_guide
from .db import ProofMeshDB, expire_certificate_jobs, touch_presence
from .demo_task import seed_demo
from .instances import SESSION_PREFIX
from .exploration import (PARTICIPANT_ROLES, handoff_only, parent_secret, planner_approval_required,
                          research_session, static_identity_check)
from .goldbach_host import GAP, gateway_report, gateway_snapshot
from .host_drain import HostDrain, UpgradeControl, startup_phase
from .invites import VERIFIER_ROLES, credential_pattern, digest, member_roles, static_token_map
from .local_config import (DEFAULT_CONFIG_PATHS, add_l1_options, add_local_options,
                           load_verifier_config, resolve_local_paths)
from .model_tiers import load_tier_overrides
from .rpc import HOST_UPGRADE_MESSAGE, discovery_role, dispatch, error, tools_fingerprint
from .service import CATALOGUE_PAUSE_TAG, ProofMeshService, authenticated_as, member_identifier
from .verifier import Verifier, configured_timeout
from .verifier_pool import LeaseConflict, RemoteVerifier


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        super().setup()
        self.connection.settimeout(30)

    def handle_one_request(self):
        self.in_drain_gate = False
        self.business = False
        self.request_slot = None
        try:
            super().handle_one_request()
        finally:
            if self.in_drain_gate:
                self.server.drain.leave(self.business)
            if self.request_slot is not None:
                self.request_slot.release()

    def parse_request(self):
        if not super().parse_request():
            return False
        path = urlsplit(self.path).path
        worker = ((self.command == "POST" and path.startswith("/api/verifiers/"))
                  or (self.command == "GET" and (path == "/api/verifiers/admission"
                                                 or path.startswith("/api/modules/"))))
        health = self.command == "GET" and path == "/api/health"
        self.in_drain_gate = self.server.drain.enter(health or (worker and self.server.seeding))
        if not self.in_drain_gate:
            self.upgrade_busy()
            return False
        if self.server.reload_requested and self.server.reload_configuration is not None:
            # Let active submissions receive their worker results while existing requests drain.
            with self.server.service.db.transaction(write=False) as conn:
                needed = worker and conn.execute(
                    """SELECT 1 FROM verification_jobs WHERE status IN ('QUEUED','CLAIMED')
                       UNION ALL SELECT 1 FROM certificate_jobs WHERE status='CLAIMED' AND lease_expires_at>?
                       LIMIT 1""", (time.time(),)
                ).fetchone()
            if not needed:
                self.close_connection = True
                self.reply(503, {"error": "configuration reload pending, retry shortly", "reload_status": "pending"})
                return False
        if worker and self.server.worker_reserve:
            return True
        if not self.server.client_connections.acquire(blocking=False):
            self.close_connection = True
            self.reply(503, {"error": "connection limit reached"})
            return False
        self.request_slot = self.server.client_connections
        return True

    def _client_ip(self):
        peer = self.client_address[0]
        hops = self.server.trust_proxy_hops
        if not hops or not ipaddress.ip_address(peer).is_loopback:
            return peer
        chain = ",".join(self.headers.get_all("X-Forwarded-For", [])).split(",")
        if len(chain) >= hops:
            try:
                return str(ipaddress.ip_address(chain[-hops].strip()))
            except ValueError:
                pass
        return peer

    def log_request(self, code="-", size="-"):
        logging.getLogger(__name__).debug("HTTP response %s (%s bytes)", code, size)

    def log_message(self, fmt, *args):
        # Request targets can contain credentials in paths or query parameters.
        logging.getLogger(__name__).debug("HTTP request handled")

    def upgrade_busy(self):
        self.close_connection = True
        self.reply(503, {"error": HOST_UPGRADE_MESSAGE}, retry=True)

    def reply(self, status, value=None, *, html=False, mcp=False, retry=False, content_type=None):
        if isinstance(value, bytes):
            data = value
        elif value is None:
            data = b""
        else:
            data = (value if html else json.dumps(value, ensure_ascii=False)).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type or
                         ("text/html" if html else "application/json") + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if html:
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                             "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'")
        if mcp:
            self.send_header("X-ProofMesh-Version", __version__)
            self.send_header("X-ProofMesh-Tools-Hash", self.tool_hash())
        if retry:
            self.send_header("Retry-After", "2")
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        if status == 405:
            self.send_header("Allow", "POST")
        self.end_headers()
        if data:
            self.wfile.write(data)

    def static_identity_current(self):
        secret = self.headers["Authorization"][7:]
        return self.server.credentials.get(secret) == self.static_identity

    @contextmanager
    def research_credentials(self, *, mcp=False):
        authorization = self.headers.get("Authorization", "")
        bearer = parent_secret.set(digest(authorization[7:]) if authorization.startswith("Bearer ") else None)
        static_check = static_identity_check.set(self.static_identity_current if self.static_identity is not None else None)
        scope = research_session.set(self.work_scope)
        restricted = handoff_only.set(self.handoff_only)
        # MCP reviews always need planner approval enabled, including calls using a Host token.
        approval = planner_approval_required.set(mcp or (self.role != "admin" and self.member_id is not None))
        try:
            yield
        finally:
            planner_approval_required.reset(approval)
            handoff_only.reset(restricted)
            research_session.reset(scope)
            static_identity_check.reset(static_check)
            parent_secret.reset(bearer)

    def exploration_console_identity(self):
        if self.authenticated and self.role == "planner" and self.member_id is None:
            return authenticated_as("admin", "host")
        return authenticated_as(self.role, self.member_id, self.roles)

    def exploration_enabled(self):
        if self.discovery_enabled is None:
            self.discovery_enabled = (False if self.work_scope else
                                      self.server.service.exploration_discovery(self.role, self.member_id))
        return self.discovery_enabled

    def tool_hash(self):
        role = discovery_role(self.role, self.work_scope, self.handoff_only)
        return tools_fingerprint(role, self.server.service.replan_approval != "host",
                                 self.exploration_enabled(), self.can_create_tasks())

    def can_create_tasks(self):
        return self.role != "planner" or self.member_id is None or self.server.service.planner_can_create_tasks

    def allowed(self, *, public_live=False, redeem=False):
        origin = self.headers.get("Origin")
        if origin and origin not in self.server.origins:
            self.reply(403, {"error": "origin denied"})
            return False
        self.role, self.roles, self.member_id = "planner", frozenset({"planner"}), None
        self.static_identity = None
        self.authenticated = False
        self.public_view = False
        self.instance = None
        self.work_scope = None
        self.handoff_only = False
        self.discovery_enabled = None
        authorization = self.headers.get("Authorization", "")
        if (authorization.startswith("Bearer pmx_") and authorization[7:] not in self.server.credentials):
            if self.command != "POST" or urlsplit(self.path).path != "/mcp":
                self.reply(403, {"error": "research credential restricted to MCP"})
                return False
            identity = self.server.service.authenticate_exploration(authorization[7:])
            if not identity:
                self.reply(401, {"error": "research delegation expired or revoked"})
                return False
            self.member_id, self.work_scope, self.handoff_only = identity
            self.role, self.roles = "prover", frozenset({"prover"})
            return True
        if redeem:
            return True
        self.trusted_verifier = True  # Local host mode without credentials.
        matched = None
        credentials = self.server.credentials
        if (credentials or self.server.require_token or (public_live and self.server.public_dashboard)
                or self.server.has_dynamic_tokens()
                or self.headers.get("Authorization", "").startswith("Bearer " + SESSION_PREFIX)
                or self.server.has_any_invites()):
            self.trusted_verifier = False
            supplied = self.headers.get("Authorization", "").encode()
            for secret, identity in credentials.items():
                if hmac.compare_digest(supplied, ("Bearer " + secret).encode()):
                    self.static_identity = matched = identity
                    role, roles, member = identity
                    self.trusted_verifier = (member is None or bool(roles & {"verifier", "trusted_verifier", "admin"}))
            if matched is None and supplied.startswith(b"Bearer "):
                matched = self.server.service.authenticate_dynamic_token(self.headers["Authorization"][7:])
                if matched is not None and "trusted_verifier" in matched[1]:
                    self.trusted_verifier = True
                if matched is None and supplied.startswith(("Bearer " + SESSION_PREFIX).encode()):
                    self.instance = self.server.service.instances.authenticate(
                        self.headers["Authorization"][7:], self.server.service.static_participant_credentials)
                    if self.instance:
                        matched = "prover", frozenset({"prover"}), self.instance["member_id"]
            if matched is None:
                if public_live and self.server.public_dashboard:
                    self.public_view = True
                    return True
                self.reply(401, {"error": "bearer token required"})
                return False
            self.role, self.roles, self.member_id = matched
            self.authenticated = True
        path = urlsplit(self.path).path
        session_routes = ("/api/me/agents/heartbeat", "/api/me/agents/disconnect")
        if self.instance and (self.command != "POST" or path not in ("/mcp", *session_routes)):
            self.reply(403, {"error": "instance credential is limited to its Prover session"})
            return False
        if path in session_routes and not self.instance:
            self.reply(403, {"error": "an instance credential is required"})
            return False
        if path.startswith("/api/me/agents") and not self.member_id:
            self.reply(403, {"error": "a named Prover member token is required"})
            return False
        admin = self.role == "admin" or (self.role, self.member_id) == ("planner", None)
        if path.startswith("/api/admin/") and (matched is None or not admin):
            self.reply(403, {"error": "admin role required"})
            return False
        if self.roles <= VERIFIER_ROLES and not (
                (self.command == "GET" and (path in ("/api/health", "/api/verifiers", "/api/cluster/live", "/api/models/tiers")
                                            or path.startswith("/api/modules/"))) or path.startswith("/api/verifiers/")):
            self.reply(403, {"error": "verifier role restricted to worker endpoints"})
            return False
        return True

    def planner_presence(self, action):
        if self.member_id and self.role in ("planner", "admin"):
            with self.server.service.db.transaction() as conn:
                touch_presence(conn, self.member_id, role=self.role, roles=self.roles, action=action)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path.startswith("/static/workbench/"):
            name = path.removeprefix("/static/workbench/")
            content_type = {
                "markdown-it.min.js": "text/javascript",
                "katex.min.js": "text/javascript",
                "katex.min.css": "text/css",
            }.get(name)
            if re.fullmatch(r"fonts/KaTeX_[A-Za-z0-9-]+\.(woff2?|ttf)", name):
                content_type = "font/" + name.rsplit(".", 1)[1]
            if content_type:
                asset = files(__package__).joinpath("static", "workbench", *name.split("/"))
                if asset.is_file():
                    return self.reply(200, asset.read_bytes(), content_type=content_type)
            return self.reply(404, {"error": "unknown WorkBench asset"})
        service = self.server.service
        if path in ("/admin", "/join", "/join/form", "/", "/live", "/status"):
            remote_verifier = getattr(service.verifier, "mode", "local") == "remote"
            if path == "/join":
                return self.reply(200, render_join_guide(remote_verifier), html=True)
            # Login and redemption shells contain no private data. API calls authorize each read and write.
            if path in ("/admin", "/join/form"):
                show_meta = path == "/join/form" and self.server.public_dashboard and service.metacognition_enabled
                return self.reply(200, render(show_meta, remote_verifier=remote_verifier), html=True)
            public_shell = self.server.public_dashboard or not self.server.has_any_invites()
            # A browser navigation cannot attach the Bearer header until the login UI has loaded.
            if (not public_shell and not self.headers.get("Authorization")
                    and "text/html" in self.headers.get("Accept", "")):
                return self.reply(200, render(False, remote_verifier=remote_verifier), html=True)
            if (self.headers.get("Authorization") or not public_shell) and not self.allowed():
                return
            return self.reply(200, render(service.metacognition_enabled, remote_verifier=remote_verifier), html=True)
        query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        public_live = path == "/api/cluster/live" and query.get("public", ["1"])[-1] != "0"
        if not self.allowed(public_live=public_live or path == "/api/models/tiers"):
            return
        if path.startswith("/api/modules/"):
            if not self.trusted_verifier and self.roles.isdisjoint(VERIFIER_ROLES):
                return self.reply(403, {"error": "verifier role required"})
            if not isinstance(service.verifier, RemoteVerifier):
                return self.reply(404, {"error": "not found"})
            try:
                return self.reply(200, service.verifier.module_source(path.removeprefix("/api/modules/")))
            except KeyError:
                return self.reply(404, {"error": "not found"})
        if path == "/api/admin/overview":
            report = self.server.admin_settings.overview()
            report["config"]["reload_status"] = ("pending" if self.server.reload_requested
                                                 else self.server.reload_status)
            return self.reply(200, report)
        if path == "/api/admin/goldbach/catalogue":
            with service.db.transaction(write=False) as conn:
                rows = conn.execute("""SELECT t.task_id,n.node_id,t.dispatch_enabled,t.tags FROM tasks t
                    JOIN nodes n USING(task_id) WHERE t.task_id LIKE 'L-%' AND n.parent_node_id IS NULL""")
                catalogue = {r["task_id"]: {"root": r["node_id"], "dispatch_enabled": bool(r["dispatch_enabled"]),
                                            "catalogue_paused": CATALOGUE_PAUSE_TAG in json.loads(r["tags"])} for r in rows}
            return self.reply(200, catalogue)
        if path == "/api/admin/goldbach":
            return self.reply(200, gateway_snapshot(self.server.admin_settings))
        if path.startswith("/api/admin/goldbach/") and GAP.fullmatch(path.rsplit("/", 1)[1]):
            try:
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                formats = query.get("submit_format", [])
                if query and (set(query) != {"submit_format"} or len(formats) != 1
                              or formats[0] not in GOLDBACH_FORMATS):
                    raise ValueError("invalid Goldbach submission format query")
                return self.reply(200, gateway_snapshot(self.server.admin_settings, path.rsplit("/", 1)[1],
                                                        submit_format=formats[0] if formats else None))
            except ValueError as exc:
                return self.reply(400, {"error": str(exc)})
            except KeyError:
                return self.reply(404, {"error": "unknown task"})
        if path == "/api/admin/settings":
            return self.reply(200, self.server.admin_settings.snapshot())
        if path.startswith("/api/") and not self.public_view:
            self.planner_presence("view_cluster" if path == "/api/cluster/live" else "view_blackboard")
        if path == "/api/admin/invites":
            return self.reply(200, service.list_invites())
        if path == "/api/me/agents":
            return self.reply(200, service.instances.snapshot(self.member_id))
        if path == "/api/admin/tokens":
            return self.reply(200, service.list_member_tokens(static_identities=self.server.credentials.values()))
        if path == "/api/cluster/live":
            public = self.public_view or self.roles <= VERIFIER_ROLES
            # Only anonymous snapshots are cached; every authenticated reader gets current state.
            if self.public_view and self.server.public_live_cache_seconds:
                return self.reply(200, self.server.cached_public_live())
            snapshot = service.get_cluster_live(host_started_at=self.server.started_at, public=public)
            # Previously stored display names, tags or notes may contain a current credential.
            return self.reply(200, self.server.redact_public_metadata(snapshot))
        if path == "/api/verifiers":
            return self.reply(200, service.get_cluster_verifiers())
        if path == "/api/verifiers/admission":
            if not self.member_id or self.roles.isdisjoint(VERIFIER_ROLES):
                return self.reply(403, {"error": "member-scoped verifier token required"})
            if not isinstance(service.verifier, RemoteVerifier):
                return self.reply(404, {"error": "remote verifier mode required"})
            try:
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                if query.keys() - {"worker_id"} or len(query.get("worker_id", [])) > 1:
                    return self.reply(400, {"error": "invalid verifier admission query"})
                policy = service.verifier.policy().describe(self.member_id, query.get("worker_id", [None])[0])
                return self.reply(200, {**policy, "member_id": self.member_id})
            except PermissionError as exc:
                return self.reply(403, {"error": str(exc)})
            except ValueError as exc:
                return self.reply(503, {"error": str(exc)})
        if path == "/api/health":
            return self.reply(200, {"ok": True, "backend": service.verifier.backend,
                                    "version": __version__, "tools_fingerprint": self.tool_hash(),
                                    "l1_sandbox": getattr(service.verifier, "active_sandbox", "remote"),
                                    "unsafe_host_l1": getattr(service.verifier, "unsafe_host_l1", False),
                                    "verifier_mode": getattr(service.verifier, "mode", "local"),
                                    **({"allow_agent_approve_replan": True} if self.server.service.replan_approval != "host" else {}),
                                    **({"allow_planner_adopt": True} if service.exploration_approval != "host" else {}),
                                    **({"planner_configures_exploration": True} if service.exploration_access != "host" else {}),
                                    "role": self.role, "roles": sorted(self.roles), "member_id": self.member_id})
        if path == "/api/leaderboard":
            return self.reply(200, service.get_leaderboard())
        if path == "/api/tasks":
            return self.reply(200, service.list_tasks())
        if path == "/mcp":
            return self.reply(405)
        parts = path.strip("/").split("/")
        try:
            if path == "/api/models/tiers":
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                model_id = query.get("model_id", [None])[0]
                if model_id is not None and self.server.credential_pattern.search(model_id):
                    raise ValueError("invalid model_id")
                return self.reply(200, self.server.redact_public_metadata(service.get_model_tiers(model_id)))
            if path == "/api/dispatch/queue":
                query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                return self.reply(200, service.get_dispatch_queue(
                    model_family=query.get("model_family", ["unknown"])[0], required_tags=query.get("required_tags"),
                    limit=int(query.get("limit", ["50"])[0]), model_id=query.get("model_id", ["unknown"])[0]))
            if parts[:2] == ["api", "tasks"]:
                if len(parts) == 4 and parts[3] == "explorations":
                    query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                    if (query.keys() - {"work_id", "since_id", "after_work_id", "limit", "decisions_only"}
                            or any(len(values) != 1 for values in query.values())):
                        raise ValueError("invalid exploration query")
                    decisions = query.pop("decisions_only", ["false"])[0]
                    if decisions not in ("true", "false"):
                        raise ValueError("decisions_only must be true or false")
                    filters = {key: int(values[0]) for key, values in query.items()}
                    with self.exploration_console_identity():
                        return self.reply(200, service.list_exploration(
                            task_id=parts[2], decisions_only=decisions == "true", **filters))
                if len(parts) == 4 and parts[3] == "proposals":
                    query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                    if query.keys() - {"status"} or len(query.get("status", [])) > 1:
                        raise ValueError("invalid proposals query")
                    with authenticated_as(self.role, self.member_id, self.roles):
                        return self.reply(200, service.list_replan_proposals(parts[2], query.get("status", [None])[0]))
                if len(parts) == 4 and parts[3] == "notes":
                    query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                    if query.keys() - {"limit", "since_id", "kind", "node_id"} or any(len(v) != 1 for v in query.values()):
                        raise ValueError("invalid notes query")
                    filters = {k: int(v[0]) if k in ("limit", "since_id") else v[0] for k, v in query.items()}
                    return self.reply(200, service.list_notes(parts[2], **filters))
                if len(parts) == 3:
                    return self.reply(200, service.get_task_overview(parts[2]))
                if len(parts) == 4 and parts[3] == "verifications":
                    return self.reply(200, service.list_verifications(parts[2]))
                if len(parts) == 4 and parts[3] == "merged":
                    if self.role not in ("planner", "admin"):
                        return self.reply(403, {"error": "planner role required"})
                    return self.reply(200, service.get_merged_proof(parts[2]))
                if len(parts) == 4 and parts[3] == "certificate":
                    certificates = self.certificate_queue()
                    query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                    if query not in ({}, {"download": ["1"]}):
                        raise ValueError("invalid certificate query")
                    return self.reply(200, certificates.fetch(parts[2], self.role, self.member_id, download=bool(query)))
                if len(parts) == 4 and parts[3] == "credits":
                    return self.reply(200, service.get_task_credits(parts[2]))
                if len(parts) == 4 and parts[3] == "metacognition":
                    if self.role not in ("planner", "admin"):
                        return self.reply(403, {"error": "planner role required"})
                    query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                    if query.keys() - {"detail"} or len(query.get("detail", [])) > 1:
                        raise ValueError("invalid metacognition query")
                    detail = query.get("detail", ["summary"])[0]
                    return self.reply(200, service.get_metacognition_report(parts[2], detail=detail))
                if len(parts) == 4 and parts[3] == "reflect":
                    if self.role not in ("planner", "admin"):
                        return self.reply(403, {"error": "planner role required"})
                    query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                    if (query.keys() - {"node_id", "max_findings"}
                            or len(query.get("node_id", [])) > 1
                            or len(query.get("max_findings", [])) > 1):
                        raise ValueError("invalid reflect query")
                    node_id = query.get("node_id", [None])[0]
                    if node_id == "":
                        node_id = None
                    raw_max = query.get("max_findings", [None])[0]
                    if raw_max is None:
                        max_findings = 3
                    else:
                        try:
                            max_findings = int(raw_max)
                        except ValueError as exc:
                            raise ValueError("max_findings must be an integer between 1 and 10") from exc
                    return self.reply(200, service.reflect_route(parts[2], node_id=node_id, max_findings=max_findings))
        except PermissionError as exc:
            return self.reply(403, {"error": str(exc)})
        except ValueError as exc:
            return self.reply(400, {"error": str(exc)})
        except KeyError:
            pass
        self.reply(404, {"error": "not found"})

    def certificate_queue(self):
        if not self.authenticated:
            raise PermissionError("certificate delivery requires authentication")
        certificates = getattr(self.server.service.verifier, "certificates", None)
        if certificates is None:
            raise KeyError("certificate delivery disabled")
        return certificates

    def do_POST(self):
        path = urlsplit(self.path).path
        redeem = path == "/api/invites/redeem"
        if not self.allowed(redeem=redeem):
            return
        if redeem and not self.server.allow_invite_attempt(self._client_ip()):
            return self.reply(429, {"error": "too many invite attempts; try again later"})
        revoke = re.fullmatch(r"/api/admin/(invites|tokens)/([^/]+)/revoke", path)
        trust = re.fullmatch(r"/api/admin/tokens/([^/]+)/trust", path)
        adopt = re.fullmatch(r"/api/(?:admin/)?explorations/([0-9]+)/candidates/([0-9]+)/adopt", path)
        pilot_capture = path == "/api/admin/dispatch/capture"
        reload_settings = path == "/api/admin/reload"
        goldbach_report = path == "/api/admin/goldbach/report"
        catalogue_create = path == "/api/admin/goldbach/catalogue"
        catalogue_policy = re.fullmatch(r"/api/admin/goldbach/catalogue/(" + GAP.pattern + ")", path)
        settings = path == "/api/admin/settings"
        create_invite = path == "/api/admin/invites"
        publish_module = path == "/api/admin/modules"
        agents_route = path in ("/api/me/agents", "/api/me/agents/attach", "/api/me/agents/heartbeat",
                                "/api/me/agents/disconnect")
        node_route = re.fullmatch(r"/api/tasks/([^/]+)/nodes/([^/]+)/(replan|guidance|release|routing|review-count-counterexample)", path)
        policy_route = re.fullmatch(r"/api/tasks/([^/]+)/policy", path)
        proposals = re.fullmatch(r"/api/tasks/([^/]+)/proposals", path)
        review = re.fullmatch(r"/api/tasks/([^/]+)/(?:replan-)?proposals/([^/]+)/review", path)
        notes_route = re.fullmatch(r"/api/tasks/([^/]+)/notes", path)
        certificate_retry = re.fullmatch(r"/api/tasks/([^/]+)/certificate/retry", path)
        certificate_job = re.fullmatch(r"/api/verifiers/certificates/([^/]+)/(heartbeat|complete)", path)
        certificate_claim = path == "/api/verifiers/certificates/claim"
        job_route = re.fullmatch(r"/api/verifiers/jobs/([^/]+)/(heartbeat|complete)", path)
        build_claim = path == "/api/verifiers/builds/claim"
        build_job = re.fullmatch(r"/api/verifiers/builds/([0-9a-f]{32})/(heartbeat|complete)", path)
        worker_route = (path in ("/api/verifiers/heartbeat", "/api/verifiers/jobs/claim", "/api/verifiers/admission")
                        or job_route or certificate_job or certificate_claim or build_claim or build_job)
        if (path not in ("/mcp", "/api/tasks") and not
                (node_route or proposals or review or policy_route or notes_route or worker_route or redeem or agents_route or settings
                 or pilot_capture or reload_settings or goldbach_report or catalogue_create or catalogue_policy or create_invite or revoke or trust or adopt or publish_module or certificate_retry)):
            return self.reply(404, {"error": "not found"})
        if (review and self.server.service.replan_approval == "host" and self.role != "admin"
                and (self.role, self.member_id) != ("planner", None)):
            return self.reply(403, {"error": "replan review requires an admin or the host planner"})
        if worker_route:
            if not self.trusted_verifier and self.roles.isdisjoint(VERIFIER_ROLES):
                return self.reply(403, {"error": "verifier role required"})
            if getattr(self.server.service.verifier, "mode", "local") != "remote":
                return self.reply(400, {"error": "remote verifier mode required"})
        elif not agents_route and not redeem and not notes_route and not proposals and path != "/mcp" and self.role not in ("planner", "admin"):
            return self.reply(403, {"error": "planner role required"})
        if self.headers.get_content_type() != "application/json":
            return self.reply(415, {"error": "expected application/json"})
        try:
            length = int(self.headers.get("Content-Length", ""))
            limit = 16384 if pilot_capture else 4096 if redeem or agents_route or reload_settings else 4 * 1024 * 1024 if settings or path == "/mcp" else 16 * 1024 * 1024
            if not 0 <= length <= limit:
                return self.reply(413, {"error": "request too large"})
            data = json.loads(self.rfile.read(length))
        except (ValueError, RecursionError):
            return self.reply(400, error(None, -32700, "Parse error"))
        auxiliary = worker_route
        if path == "/mcp" and isinstance(data, dict):
            method = data.get("method")
            params = data.get("params")
            tool = params.get("name") if isinstance(params, dict) else None
            initialized_notice = method == "notifications/initialized" and "id" not in data
            arguments = params.get("arguments") if isinstance(params, dict) else None
            final_handoff = (method == "tools/call" and tool == "publish_exploration"
                             and isinstance(arguments, dict) and arguments.get("category") == "handoff"
                             and all(arguments.get(k) is None for k in ("target_work", "source_event", "obstacle")))
            # Admitted auxiliary requests stay in drain.requests until their responses finish.
            auxiliary = initialized_notice or final_handoff or method in ("initialize", "ping", "tools/list") or (
                method == "tools/call" and tool in (
                    "renew_lease", "get_task_overview", "list_open_nodes", "get_merged_proof",
                    "get_task_credits", "get_leaderboard", "list_notes", "list_failure_history", "list_replan_proposals",
                    "get_allowed_import_signatures", "search_task_imports", "get_model_tiers", "get_metacognition_report",
                    "reflect_route",
                    "get_cluster_verifiers", "get_dispatch_queue", "list_exploration", "read_exploration_context",
                    "renew_exploration"))
        if certificate_claim or not auxiliary:
            self.business = self.server.drain.start_business()
            if not self.business and not certificate_claim:
                return self.upgrade_busy()
        service = self.server.service
        if path == "/mcp":
            with self.research_credentials(mcp=True):
                listing = isinstance(data, dict) and data.get("method") == "tools/list"
                response = dispatch(service, data, member_id=self.member_id, role=self.role, roles=self.roles,
                                    allow_agent_approve_replan=self.server.service.replan_approval != "host",
                                    allow_planner_adopt=service.exploration_approval != "host",
                                    instance=self.instance, exploration_enabled=self.exploration_enabled() if listing else None)
                return self.reply(202 if response is None else 200, response, mcp=True)
        try:
            if pilot_capture:
                from .dispatch_pilot import capture
                if not isinstance(data, dict) or set(data) != {"task_id", "role", "sessions"}:
                    raise ValueError("expected task_id, role and sessions")
                service.check_submission_credentials(data)
                with service.db.lock:
                    result = capture(service, self.server.credentials.values(), **data)
                return self.reply(200, self.server.redact_public_metadata(result))
            if agents_route:
                if path == "/api/me/agents":
                    return self.reply(200, service.instances.configure(self.member_id, data))
                if path.endswith("/attach"):
                    if not isinstance(data, dict) or data.keys() != {"slot"}:
                        raise ValueError("expected slot number")
                    issuer = digest(self.headers["Authorization"][7:])
                    return self.reply(201, service.instances.attach(self.member_id, issuer, data["slot"]))
                if data != {}:
                    raise ValueError("expected an empty object")
                return self.reply(200, service.instances.pulse(self.instance, disconnect=path.endswith("/disconnect")))
            if reload_settings:
                if data != {}:
                    raise ValueError("expected an empty object")
                if self.server.reload_configuration is None:
                    return self.reply(409, {"error": "no deployment reload configured"})
                self.server.reload_requested = True
                return self.reply(202, {"status": "pending"})
            if catalogue_create or catalogue_policy:
                # allowed() admits both named admins and the authenticated Host token on /api/admin/.
                with authenticated_as("admin", self.member_id):
                    if catalogue_create:
                        return self.reply(201, service.create_task(**data))
                    if not isinstance(data, dict) or set(data) != {"catalogue_paused"} or type(data["catalogue_paused"]) is not bool:
                        raise ValueError("expected a boolean catalogue_paused")
                    return self.reply(200, service.update_task_policy(catalogue_policy[1], catalogue_paused=data["catalogue_paused"]))
            if goldbach_report:
                self.server.admin_settings.gateway_report = self.server.redact_public_metadata(gateway_report(data))
                return self.reply(200, {"ok": True})
            if settings:
                try:
                    result = self.server.admin_settings.update(data, self.member_id or "host")
                except StaleSetting as exc:
                    return self.reply(409, {"error": str(exc)})
                except OSError:
                    return self.reply(503, {"error": "保存失败，请检查 Host 配置文件目录及写入权限"})
                return self.reply(200, result)
            if redeem:
                if not isinstance(data, dict) or not ({"code", "member_id"} <= set(data) <= {"code", "member_id", "roles"}):
                    raise ValueError("expected code and member_id")
                with service.db.lock:
                    issued = service.redeem_invite(**data, reserved_members=self.server.reserved_members)
                    if set(issued["roles"]) & VERIFIER_ROLES and getattr(service.verifier, "admission_policy", None):
                        issued["verifier_admission"] = True
                return self.reply(201, issued)
            if adopt:
                if not self.authenticated or (self.role != "admin" and self.member_id is not None
                                              and service.exploration_approval == "host"):
                    return self.reply(403, {"error": "candidate adoption requires Host approval"})
                if data != {}:
                    raise ValueError("expected an empty object")
                with self.research_credentials(), self.exploration_console_identity():
                    return self.reply(200, service.apply_exploration_candidate(
                        int(adopt[1]), self.member_id or "host", int(adopt[2])))
            if create_invite:
                if not isinstance(data, dict) or data.keys() - {"role", "roles", "max_uses", "expires_hours", "note"}:
                    raise ValueError("invalid invite arguments")
                result = service.create_invite(**data, created_by=self.member_id)
                result["url"] = "/join#invite?code=" + quote(result["code"], safe="") + "&scope=" + quote(result["role"], safe="")
                return self.reply(201, result)
            if publish_module:
                if not isinstance(service.verifier, RemoteVerifier):
                    raise ValueError("publishing overlay modules requires a remote Lean verifier")
                if (not isinstance(data, dict)
                        or not {"task_id", "toolchain"} <= data.keys() <= {"task_id", "toolchain", "mathlib_rev"}):
                    raise ValueError("expected task_id, toolchain and optional mathlib_rev")
                return self.reply(201, service.verifier.publish_module(**data))
            if revoke:
                method = service.revoke_invite if revoke[1] == "invites" else service.revoke_member_token
                return self.reply(200, method(revoke[2]))
            if trust:
                if not isinstance(data, dict) or set(data) != {"trusted"} or type(data["trusted"]) is not bool:
                    raise ValueError("expected boolean trusted")
                return self.reply(200, service.set_member_token_trusted(trust[1], data["trusted"]))
            service.check_submission_credentials(data)
            if certificate_retry:
                if data != {}:
                    raise ValueError("certificate retry expects an empty object")
                result = self.certificate_queue().retry(certificate_retry[1], self.role, self.member_id)
                return self.reply(202, result)
            if proposals or review:
                if not isinstance(data, dict):
                    raise ValueError("expected proposal arguments")
                with self.research_credentials(), authenticated_as(self.role, self.member_id, self.roles):
                    with service.db.transaction(write=False) as conn:
                        if review:
                            scoped = conn.execute("SELECT 1 FROM replan_proposals WHERE task_id=? AND proposal_id=?",
                                                  review.groups()).fetchone()
                        else:
                            scoped = conn.execute("SELECT 1 FROM nodes WHERE task_id=? AND node_id=?",
                                                  (proposals[1], data["target_node_id"])).fetchone()
                        if not scoped:
                            raise KeyError("unknown target")
                    if review:
                        return self.reply(200, service.review_replan_proposal(review[2], **data))
                    return self.reply(201, service.propose_replan(**data))
            if notes_route:
                if not isinstance(data, dict) or data.keys() - {"content", "kind", "node_id", "agent_id"}:
                    raise ValueError("invalid note arguments")
                with authenticated_as(self.role, self.member_id, self.roles):
                    return self.reply(201, service.post_note(notes_route[1], **data))
            if worker_route:
                if not isinstance(data, dict) or data.keys() & {"member_id", "trusted"}:
                    raise ValueError("expected worker arguments")
                pool = service.verifier
                if certificate_claim or certificate_job:
                    if not self.member_id or self.roles.isdisjoint(VERIFIER_ROLES):
                        raise PermissionError("member-scoped verifier token required")
                    certificates = self.certificate_queue()
                    if certificate_claim:
                        if "paused" in data:
                            raise ValueError("invalid certificate arguments")
                        value = certificates.claim(member_id=self.member_id, paused=not self.business, **data)
                    else:
                        task_id, action = certificate_job.groups()
                        method = certificates.heartbeat if action == "heartbeat" else certificates.complete
                        value = method(task_id, member_id=self.member_id, **data)
                elif build_claim:
                    value = pool.claim_module_build(member_id=self.member_id, trusted=self.trusted_verifier, **data)
                elif build_job:
                    method = pool.heartbeat_module_build if build_job[2] == "heartbeat" else pool.complete_module_build
                    value = method(build_job[1], member_id=self.member_id, trusted=self.trusted_verifier, **data)
                elif job_route:
                    job_id, action = job_route.groups()
                    if action == "heartbeat":
                        value = pool.heartbeat_job(job_id, member_id=self.member_id, trusted=self.trusted_verifier, **data)
                    else:
                        if "result" in data:
                            data["result_payload"] = data.pop("result")
                        value = pool.complete_job(job_id, member_id=self.member_id, trusted=self.trusted_verifier, **data)
                elif path == "/api/verifiers/heartbeat":
                    value = pool.record_heartbeat(member_id=self.member_id, trusted=self.trusted_verifier, **data)
                elif path == "/api/verifiers/admission":
                    if not self.member_id or self.roles.isdisjoint(VERIFIER_ROLES):
                        raise PermissionError("member-scoped verifier token required")
                    value = pool.admit(self.member_id, **data)
                else:
                    value = pool.claim_job(member_id=self.member_id, trusted=self.trusted_verifier,
                                           stop_waiting=lambda: self.server.drain.phase == "sealed", **data)
                return self.reply(200, value)
            self.planner_presence(node_route[3] if node_route else "update_task_policy" if policy_route else "create_task")
            with authenticated_as(self.role, self.member_id, self.roles):
                if policy_route:
                    with self.research_credentials():
                        return self.reply(200, service.update_task_policy(policy_route[1], **data))
                if node_route:
                    task_id, node_id, action = node_route.groups()
                    with service.db.transaction(write=False) as conn:
                        if service._node(conn, node_id)["task_id"] != task_id:
                            raise KeyError(node_id)
                    tool = {"replan": service.replan_node, "guidance": service.set_node_guidance,
                            "release": service.force_release_node, "routing": service.set_node_routing,
                            "review-count-counterexample": service.review_count_counterexample}[action]
                    return self.reply(200, tool(node_id, **data))
                task = service.create_task(**data)
                self.reply(201, task)
        except (FileExistsError, LeaseConflict) as exc:
            self.reply(409, {"error": str(exc)})
        except PermissionError as exc:
            self.reply(403, {"error": str(exc)})
        except KeyError:
            self.reply(404, {"error": "not found"})
        except (ValueError, TypeError, sqlite3.IntegrityError) as exc:
            self.reply(400, {"error": str(exc)})


class WatchedFile:
    """Check metadata on the accept thread. A failed edit keeps the last valid configuration."""

    def __init__(self, path, apply):
        self.path = Path(path)
        self.apply = apply
        self.version = None
        self.retry_at = None

    def refresh(self):
        try:
            info = self.path.stat()
            version = (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size)
        except OSError as exc:
            version = ("unavailable", exc.errno)
        changed = version != self.version
        if not changed and (self.retry_at is None or time.monotonic() < self.retry_at):
            return
        self.version = version
        try:
            self.apply()
        except (OSError, ValueError, TypeError, RecursionError, sqlite3.Error, SystemExit) as exc:
            if changed:
                logging.warning("Live %s change rejected (%s)", self.apply.__name__, type(exc).__name__)
            self.retry_at = time.monotonic() + 1
        else:
            self.retry_at = None


def host_token(args):
    token = args.token
    if args.host_token_file is not None:
        token = args.host_token_file.read_text(encoding="utf-8").rstrip("\r\n")
    if token is None:
        return None
    if not token or not token.isascii() or not token.isprintable() or token != token.strip():
        raise ValueError("Host token must be nonempty printable ASCII without surrounding whitespace")
    return token


def credential_identities(token, tokens):
    credentials = {}
    if tokens is not None:
        if not isinstance(tokens, dict):
            raise ValueError("expected a token map")
        if not tokens and not token:
            raise ValueError("empty member roster requires a Host token")
        for secret, identity in tokens.items():
            if not isinstance(identity, dict):
                raise ValueError("invalid token identity")
            member = identity.get("member_id")
            role, roles = member_roles(identity)
            member = member_identifier(member)
            if not isinstance(secret, str) or not secret or secret == token:
                raise ValueError("invalid or conflicting member credential")
            credentials[secret] = (role, roles, member)
    if token:
        credentials[token] = ("planner", frozenset({"planner"}), None)
    return credentials


class HostArgumentParser(argparse.ArgumentParser):
    reloading = False

    def bind_token_argument(self, arguments):
        # argparse treats a URL-safe token starting with '-' as another option.
        # Bind its value within its own source before combining file and CLI options.
        result = []
        args = iter(arguments)
        for argument in args:
            if argument == "--token":
                value = next(args, None)
                option = value.partition("=")[0] if value is not None else ""
                abbreviated = option.startswith("--") and any(name.startswith(option) for name in self._option_string_actions)
                if value is None or abbreviated or option in self._option_string_actions:
                    self.error("argument --token requires a value (use --token=VALUE for a literal option name)")
                argument = "--token=" + value
            result.append(argument)
        return result

    def error(self, message):
        if self.reloading:
            # argparse errors can quote option values, including operator credentials.
            raise ValueError("invalid host arguments")
        super().error(message)


class HostRuntime:
    """Validated settings and service shared by requests in one configuration generation."""

    def __init__(self, address, started_at, service, token, tokens, public_dashboard,
                 public_live_cache_seconds, allow_agent_approve_replan, trust_proxy_hops, admin_settings_file, origin=None, max_connections=128):
        self.server_address = address
        self.server_port = address[1]
        if type(trust_proxy_hops) is not int or trust_proxy_hops < 0:
            raise ValueError("trust_proxy_hops must be a nonnegative integer")
        self.trust_proxy_hops = trust_proxy_hops
        if allow_agent_approve_replan is not None:
            service.replan_approval = service.exploration_approval = "planner" if allow_agent_approve_replan else "host"
        if public_live_cache_seconds is None:
            public_live_cache_seconds = os.getenv("PROOFMESH_PUBLIC_LIVE_CACHE_SECONDS", "2")
        self.public_live_cache_seconds = float(public_live_cache_seconds)
        if not math.isfinite(self.public_live_cache_seconds) or self.public_live_cache_seconds < 0:
            raise ValueError("public live cache TTL must be finite and nonnegative")
        self._public_live_lock = threading.Lock()
        self._public_live_expires = 0
        self._public_live_data = None
        self.started_at = started_at
        if public_dashboard is None:
            public_dashboard = dashboard_env_default()
        self.public_dashboard = public_dashboard is not False
        # An unconfigured loopback host also supports the local, tokenless CLI workflow.
        self.require_token = public_dashboard is True or (public_dashboard is None and
                             address[0] not in ("localhost", "127.0.0.1", "::1"))
        self.service = service
        self.worker_reserve = 4 if service.verifier.mode == "remote" else 0
        self.connections = Capacity(max_connections + self.worker_reserve)
        self.client_connections = Capacity(max_connections)
        self.set_credentials(token, tokens)
        self.admin_settings = AdminSettings(self, service, admin_settings_file)
        self.origins = {f"http://{host}:{self.server_port}" for host in ("localhost", "127.0.0.1", address[0])}
        origin = origin or os.getenv("PROOFMESH_ORIGIN")
        if origin:
            self.origins.add(origin)

    @property
    def max_connections(self):
        return self.client_connections.limit

    @max_connections.setter
    def max_connections(self, value):
        self.client_connections.resize(value)
        self.connections.resize(value + self.worker_reserve)

    def set_credentials(self, token, tokens):
        credentials = credential_identities(token, tokens)
        members = {member for _, _, member in credentials.values() if member is not None}
        pattern = credential_pattern(credentials)
        with self._public_live_lock, self.service.db.lock:
            self.service.static_participant_credentials = {
                digest(key): member if role in PARTICIPANT_ROLES else None
                for key, (role, _, member) in credentials.items()
            }
            self.service.static_planners = ({member for _, roles, member in credentials.values()
                                            if member and roles & {"planner", "admin"}}
                                           if credentials or self.require_token else None)
            self.reserved_members = members
            self.service.static_members = members if credentials or self.require_token else None
            self.credential_pattern = self.service.host_credential_pattern = pattern
            self._public_live_expires = 0
            self.credentials = credentials

    def publish_pool(self, *, reloading=False):
        service = self.service
        with service.db.transaction() as conn:
            if reloading and service.verifier.mode == "remote":
                expire_certificate_jobs(conn, time.time())
                pending = conn.execute("""SELECT DISTINCT baseline_id,status FROM certificate_jobs
                                          WHERE status IN ('QUEUED','CLAIMED')""").fetchall()
                if pending:
                    policy = service.verifier.policy()
                    if any(row["status"] == "CLAIMED" and row["baseline_id"] != policy.baseline_id for row in pending):
                        raise ValueError("a certificate worker is still using the previous baseline")
                    conn.execute("""UPDATE certificate_jobs SET baseline_id=?,baseline_json=?,attempts=0,diagnostic=NULL
                                    WHERE status='QUEUED' AND baseline_id!=?""",
                                 (policy.baseline_id, json.dumps(policy.baseline), policy.baseline_id))
            conn.execute("""INSERT OR REPLACE INTO verifier_host(singleton,mode,backend,worker_stale_seconds)
                            VALUES(1,?,?,?)""", (getattr(service.verifier, "mode", "local"), service.verifier.backend,
                                                  getattr(service.verifier, "worker_stale_seconds", 90)))

    def cached_public_live(self):
        with self._public_live_lock:
            if self._public_live_data is None or time.monotonic() >= self._public_live_expires:
                snapshot = self.service.get_cluster_live(host_started_at=self.started_at, public=True)
                redacted = self.redact_public_metadata(snapshot)
                self._public_live_data = json.dumps(redacted, ensure_ascii=False).encode()
                self._public_live_expires = time.monotonic() + self.public_live_cache_seconds
            return self._public_live_data

    def redact_public_metadata(self, value):
        if isinstance(value, str):
            return self.credential_pattern.sub("[redacted]", value)
        if isinstance(value, list):
            return [self.redact_public_metadata(item) for item in value]
        if isinstance(value, dict):
            return {k: self.redact_public_metadata(v) for k, v in value.items()}
        return value


class ProofMeshHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __getattr__(self, name):
        runtime = vars(self).get("runtime")
        if runtime is not None:
            return getattr(runtime, name)
        raise AttributeError(name)

    def refresh_live_files(self):
        for source in self.live_files:
            source.refresh()

    def service_actions(self):
        self.refresh_live_files()
        # The accept loop is the only producer. Worker callbacks may finish while a reload is pending.
        if not self.reload_requested or self.reload_configuration is None:
            return
        with self.activity_lock:
            if self.drain_cohort is None:
                self.drain_cohort = self.active_requests.copy()
            if self.active_requests:
                return
            self.drain_cohort = None
        self.reload_requested = False
        try:
            self.reload_configuration()
        except (Exception, SystemExit) as exc:
            self.reload_status = "rejected"
            logging.error("Host configuration reload rejected (%s)", type(exc).__name__)
        else:
            self.reload_status = "applied"
            logging.info("Host configuration reloaded")

    def process_request(self, request, client_address):
        self.refresh_live_files()
        if self.reload_requested:
            self.service_actions()
        # Once the original requests finish, stop spawning even rejection handlers.
        with self.activity_lock:
            sealed = self.drain_cohort is not None and not self.drain_cohort
        floor = self.client_connections.active + self.worker_reserve
        if sealed or not self.connections.acquire(blocking=False, minimum_limit=floor):
            try:
                request.settimeout(0.1)
                body = b'{"reload_status":"pending"}' if self.reload_requested else b'{"error":"connection limit reached"}'
                request.sendall(b"HTTP/1.0 503 Service Unavailable\r\nContent-Type: application/json\r\n"
                                + f"Content-Length: {len(body)}\r\n".encode("ascii")
                                + b"X-Frame-Options: DENY\r\nReferrer-Policy: no-referrer\r\nConnection: close\r\n\r\n"
                                + body)
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        with self.activity_lock:
            self.active_requests.add(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.connections.release()
            with self.activity_lock:
                self.active_requests.discard(request)
                if self.drain_cohort is not None:
                    self.drain_cohort.discard(request)
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.connections.release()
            with self.activity_lock:
                self.active_requests.discard(request)
                if self.drain_cohort is not None:
                    self.drain_cohort.discard(request)

    def __init__(self, address, service, token=None, tokens=None, public_dashboard=None,
                 public_live_cache_seconds=None, allow_agent_approve_replan=None, *, trust_proxy_hops=0, max_connections=128,
                 admin_settings_file=None, origin=None):
        super().__init__(address, Handler)
        self.drain = HostDrain()
        self.upgrade_control = None
        self.upgrade_journal = None
        self.seeding = False
        self.live_files = []
        self.reload_requested = False
        self.reload_configuration = None
        self.reload_status = "startup"
        self.active_requests = set()
        self.drain_cohort = None
        self.activity_lock = threading.Lock()
        self.invite_lock = threading.Lock()
        self.invite_attempts = deque()
        self.invite_counts = Counter()
        try:
            self.runtime = HostRuntime((address[0], self.server_port), time.time(), service, token, tokens, public_dashboard,
                                       public_live_cache_seconds, allow_agent_approve_replan,
                                       trust_proxy_hops, admin_settings_file, origin, max_connections)
            self.runtime.publish_pool()
        except BaseException:
            super().server_close()
            raise
        self.stop_reconciler = threading.Event()
        self.worker = threading.Thread(target=self._reconcile, daemon=True, name="lease-reconciler")
        self.worker.start()

    def has_dynamic_tokens(self):
        # Once a token has been issued, revoking the last one must not reopen anonymous access.
        with self.service.db.transaction(write=False) as conn:
            return conn.execute("SELECT 1 FROM member_tokens LIMIT 1").fetchone() is not None

    def has_any_invites(self):
        with self.service.db.transaction(write=False) as conn:
            return conn.execute("SELECT 1 FROM invite_codes LIMIT 1").fetchone() is not None

    def allow_invite_attempt(self, ip):
        with self.invite_lock:
            now = time.monotonic()
            while self.invite_attempts and self.invite_attempts[0][0] <= now - 60:
                _, expired_ip = self.invite_attempts.popleft()
                self.invite_counts[expired_ip] -= 1
                if not self.invite_counts[expired_ip]:
                    del self.invite_counts[expired_ip]
            if self.invite_counts[ip] >= 20:
                return False
            self.invite_attempts.append((now, ip))
            self.invite_counts[ip] += 1
            return True

    def _reconcile(self):
        while True:
            db = self.service.db
            interval = min(30, max(1, min(db.lease_ttl, db.initial_activity_ttl) // 3))
            if self.stop_reconciler.wait(interval):
                return
            db.reclaim_expired_leases()

    def server_close(self):
        if self.upgrade_control is not None:
            self.upgrade_control.close()
        if hasattr(self, "worker"):
            if hasattr(self.service.verifier, "close"):
                self.service.verifier.close()
            self.stop_reconciler.set()
            self.worker.join()
        super().server_close()


def dashboard_env_default():
    value = os.getenv("PROOFMESH_PUBLIC_DASHBOARD")
    return None if value is None else value == "1"


def host_parser():
    parser = HostArgumentParser(description=__doc__)
    parser.add_argument("--host-args-file", type=Path, help="operator file with one argument per line, reloadable with SIGHUP")
    parser.add_argument("--origin", help="trusted external browser origin")
    parser.add_argument("--max-connections", type=int, default=128)
    parser.add_argument("--worker-stale-seconds", type=float, default=90)
    parser.add_argument("--l1-cpus", type=int, default=2)
    parser.add_argument("--l1-pids-limit", type=int, default=64)
    parser.add_argument("--default-max-verify-attempts", type=int)
    parser.add_argument("--max-inflight-jobs-per-member", type=int)
    parser.add_argument("--planner-priority-cap", type=int)
    parser.add_argument("--upgrade-socket", type=Path, help="private Unix socket for local release switching")
    parser.add_argument("--upgrade-journal", type=Path, help="start in health-check-only mode while a switch is pending")
    add_local_options(parser)
    add_l1_options(parser)
    parser.add_argument("--planner-can-create-tasks", action=argparse.BooleanOptionalAction, default=True)
    for flag in ("--replan-approval", "--exploration-approval", "--exploration-access"):
        parser.add_argument(flag, choices=("host", "planner", "none"))
    parser.add_argument("--allow-agent-approve-replan", action=argparse.BooleanOptionalAction,
                        default=os.getenv("PROOFMESH_ALLOW_AGENT_APPROVE_REPLAN") == "1")
    parser.add_argument("--affinity-grace", type=float, default=os.getenv("PROOFMESH_AFFINITY_GRACE", "3"))
    parser.add_argument("--admin-settings-file", help="private JSON file for persistent operator adjustments")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--trust-proxy-hops", type=int, default=os.getenv("PROOFMESH_TRUST_PROXY_HOPS", "0"))
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--db", default="proofmesh.sqlite3")
    parser.add_argument("--lease-ttl", type=int)
    parser.add_argument("--initial-activity-ttl", type=int, help="Seconds allowed for first lease activity (default 600)")
    parser.add_argument("--max-active-leases-per-member", type=int, help="Concurrent leases per authenticated member (default 4)")
    parser.add_argument("--verifier-mode", choices=("local", "remote"), default=os.getenv("PROOFMESH_VERIFIER_MODE", "local"))
    parser.add_argument("--import-signature-index", default=os.getenv("PROOFMESH_IMPORT_SIGNATURE_INDEX"),
                        help="offline JSON index of public Lean signatures for registered extension modules")
    parser.add_argument("--verifier-admission-policy", default=os.getenv("PROOFMESH_VERIFIER_ADMISSION_POLICY"),
                        help="JSON policy for team verifier admission in remote Lean mode")
    parser.add_argument("--job-lease-ttl", type=int, default=60)
    parser.add_argument("--remote-l2", action="store_true")
    parser.add_argument("--verifier-backend", choices=("lean", "mock"))
    parser.add_argument("--l1-timeout", type=int, help="L1 verification timeout in seconds")
    parser.add_argument("--l2-timeout", type=int, help="Docker preflight timeout in seconds")
    parser.add_argument("--max-concurrent-checks", type=int, help="maximum concurrent compiler processes")
    parser.add_argument("--token", default=os.environ.get("PROOFMESH_TOKEN"))
    parser.add_argument("--host-token-file", type=Path, help="private file containing the live Host token")
    parser.add_argument("--tokens-file", default=os.getenv("PROOFMESH_TOKENS_FILE"))
    parser.add_argument("--model-tiers-file", default=os.getenv("PROOFMESH_MODEL_TIERS_FILE"))
    parser.add_argument("--public-live-cache-seconds", type=float,
                        help="TTL for serialized anonymous snapshots (default 2, 0 disables caching)")
    parser.add_argument("--public-dashboard", action=argparse.BooleanOptionalAction, default=dashboard_env_default(),
                        help="allow anonymous access to the sanitized live snapshot (default on)")
    parser.add_argument("--metacognition", action=argparse.BooleanOptionalAction,
                        default=os.getenv("PROOFMESH_METACOGNITION") == "1",
                        help="enable the opt-in Planner metacognition monitor (disabled by default)")
    parser.add_argument("--exploration-by-default", action="store_true",
                        default=os.getenv("PROOFMESH_EXPLORATION_BY_DEFAULT") == "1",
                        help="enable collaborative exploration on new tasks with a named planner or admin owner")
    parser.add_argument("--seed-demo", action="store_true")
    return parser


def workflow_settings(args):
    legacy = "planner" if args.allow_agent_approve_replan else "host"
    return {"planner_can_create_tasks": args.planner_can_create_tasks,
            "replan_approval": args.replan_approval or legacy,
            "exploration_approval": args.exploration_approval or legacy,
            "exploration_access": args.exploration_access or "host",
            "exploration_by_default": args.exploration_by_default}


def load_credentials(args, parser):
    try:
        args.token = host_token(args)
        tokens = static_token_map(args.tokens_file)
        credential_identities(args.token, tokens)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return tokens


def build_service(args, db, parser, tokens):
    if args.verifier_admission_policy and args.verifier_mode != "remote":
        parser.error("verifier admission policy requires remote verifier mode")
    if args.max_connections < 1:
        parser.error("--max-connections must be positive")
    if args.trust_proxy_hops < 0:
        parser.error("--trust-proxy-hops must be nonnegative")
    logging.basicConfig(level=logging.INFO)
    try:
        overrides = load_tier_overrides(args.model_tiers_file)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    if args.host not in ("127.0.0.1", "::1", "localhost") and not (args.token or tokens):
        with db.transaction(write=False) as conn:
            if not conn.execute("SELECT 1 FROM member_tokens UNION ALL SELECT 1 FROM invite_codes LIMIT 1").fetchone():
                parser.error("refusing to bind non-loopback host without authentication")
    config = load_verifier_config(args.config, auto_discover=args.verifier_mode == "local" and not args.no_auto_discover)
    timeouts = {key: getattr(args, key) if getattr(args, key) is not None else config.get(key)
                for key in ("l1_timeout", "l2_timeout")}
    if args.verifier_mode == "remote":
        verifier = RemoteVerifier(db, args.verifier_backend or "lean", job_lease_ttl=args.job_lease_ttl,
                                  worker_stale_seconds=args.worker_stale_seconds,
                                  max_in_flight_jobs_per_member=args.max_inflight_jobs_per_member,
                                  l2_enabled=args.remote_l2, affinity_grace_seconds=args.affinity_grace,
                                  admission_policy=args.verifier_admission_policy, **timeouts)
    else:
        paths = resolve_local_paths(args, config)
        concurrency = args.max_concurrent_checks
        if concurrency is None:
            concurrency = config.get("max_concurrency")
        with db.transaction(write=False) as conn:
            issued = conn.execute("SELECT EXISTS(SELECT 1 FROM member_tokens) OR EXISTS(SELECT 1 FROM invite_codes)").fetchone()[0]
        multi_member = bool(args.token or tokens or args.public_dashboard or issued
                            or args.host not in ("localhost", "127.0.0.1", "::1"))
        verifier = Verifier(args.verifier_backend or config.get("backend"), max_concurrency=concurrency,
                            require_l1_sandbox=multi_member,
                            unsafe_host_l1=bool(args.unsafe_host_l1 if args.unsafe_host_l1 is not None
                                                else config.get("unsafe_host_l1")),
                            # The Host compiles source submitted by remote members, so a leftover
                            # PROOFMESH_UNSAFE_HOST_L1 must not be able to drop its sandbox requirement.
                            allow_unsafe_host_env=False,
                            l1_cpus=args.l1_cpus, l1_pids_limit=args.l1_pids_limit,
                            l1_sandbox=args.l1_sandbox or config.get("l1_sandbox"),
                            l1_image=args.l1_image or config.get("l1_image"),
                            l1_memory_limit=args.l1_memory_limit or config.get("l1_memory_limit"),
                            project_dir=paths["lean_project"], lean_bin=paths["lean_bin"],
                            l2_image=args.l2_image or config.get("l2_image"), toolkit_dir=paths["toolkit_dir"],
                            goldbach_repo=paths["goldbach_repo"], **timeouts)
    service = ProofMeshService(db, verifier, tier_overrides=overrides,
                               max_active_leases_per_member=args.max_active_leases_per_member,
                               enable_metacognition=args.metacognition, import_signature_index=args.import_signature_index)
    for key, value in workflow_settings(args).items():
        setattr(service, key, value)
    if args.default_max_verify_attempts is not None:
        if not 0 <= args.default_max_verify_attempts <= 10000:
            raise ValueError("default verification budget must be 0 through 10000")
        service.default_max_verify_attempts = args.default_max_verify_attempts
    if args.planner_priority_cap is not None:
        if not 1 <= args.planner_priority_cap <= 100:
            raise ValueError("planner priority cap must be 1 through 100")
        service.planner_priority_cap = args.planner_priority_cap
    return service


def watch_live_files(server, options, source, read_options):
    runtime = server.runtime
    settings = runtime.admin_settings

    def credentials():
        runtime.set_credentials(host_token(options), static_token_map(options.tokens_file))

    def model_tiers():
        settings.set_baseline("tier_overrides", load_tier_overrides(options.model_tiers_file))

    def compile_slots(args):
        if args.max_concurrent_checks is not None:
            return args.max_concurrent_checks
        config = load_verifier_config(args.config, auto_discover=not args.no_auto_discover)
        return configured_timeout(config.get("max_concurrency"), "max_concurrent_checks", 2)

    def verifier_capacity():
        if options.max_concurrent_checks is None:
            settings.set_baseline("max_concurrency", compile_slots(options))

    def host_arguments():
        # Mixed edits retain the deployment reload's all-or-nothing semantics.
        updated = read_options()
        policies = workflow_settings(updated)
        keys = {"token", "max_connections", "max_concurrent_checks", "allow_agent_approve_replan", *policies}
        if any(getattr(updated, k) != v for k, v in vars(options).items()
               if k not in keys):
            return
        token = host_token(updated)
        local = runtime.service.verifier.mode == "local"
        slots = compile_slots(updated) if local else None
        if updated.max_connections < 1 or (local and slots < 1):
            raise ValueError("capacity must be positive")
        if token != options.token:
            tokens = static_token_map(options.tokens_file)
            if not runtime.credentials or not (token or tokens):
                raise ValueError("changing authentication mode requires a deployment reload")
            runtime.set_credentials(token, tokens)
            options.token = token
        settings.set_baseline("max_connections", updated.max_connections)
        if local:
            settings.set_baseline("max_concurrency", slots)
        for key, value in policies.items():
            settings.set_baseline(key, value)
        for key in keys - {"token"}:
            setattr(options, key, getattr(updated, key))

    files = [(source, host_arguments), (options.tokens_file, credentials),
             (options.host_token_file, credentials), (options.model_tiers_file, model_tiers)]
    if runtime.service.verifier.mode == "local":
        verifier_path = options.config or os.getenv("PROOFMESH_VERIFIER_CONFIG")
        if verifier_path or not options.no_auto_discover:
            paths = [Path(verifier_path).expanduser()] if verifier_path else DEFAULT_CONFIG_PATHS
            files.extend((path, verifier_capacity) for path in paths)
    server.live_files = [WatchedFile(path, apply) for path, apply in files if path is not None]


def main(argv=None):
    parser = host_parser()
    command_line = parser.bind_token_argument(sys.argv[1:] if argv is None else argv)
    source = parser.parse_args(command_line).host_args_file

    def read_options():
        options = []
        if source is not None:
            with source.open(encoding="utf-8") as stream:
                options = [line.rstrip("\r\n") for line in stream if line.strip()]
        parsed = parser.parse_args(parser.bind_token_argument(options) + command_line)
        if parsed.verifier_mode not in ("local", "remote"):
            parser.error(f"invalid verifier mode {parsed.verifier_mode!r} (choose local or remote)")
        return parsed

    args = read_options()
    tokens = load_credentials(args, parser)
    db = ProofMeshDB(args.db, args.lease_ttl, initial_activity_ttl=args.initial_activity_ttl)
    previous_handler = None
    try:
        service = build_service(args, db, parser, tokens)
        verifier = service.verifier
        with ProofMeshHTTPServer((args.host, args.port), service, args.token, tokens, args.public_dashboard,
                                 args.public_live_cache_seconds,
                                 trust_proxy_hops=args.trust_proxy_hops, admin_settings_file=args.admin_settings_file,
                                 max_connections=args.max_connections, origin=args.origin) as server:
            def reload_configuration():
                parser.reloading = True
                updated = read_options()
                fixed = ("host", "port", "db", "seed_demo", "upgrade_socket", "upgrade_journal")
                if any(getattr(updated, key) != getattr(args, key) for key in fixed):
                    raise ValueError("listener, database, seed and upgrade control paths require a fresh start")
                # Stage independent lease settings without opening another SQLite connection.
                lease_db = copy(db)
                lease_db.lease_ttl = configured_timeout(updated.lease_ttl, "lease_ttl", 1500)
                lease_db.initial_activity_ttl = configured_timeout(updated.initial_activity_ttl, "initial_activity_ttl", 600)
                next_tokens = load_credentials(updated, parser)
                next_service = build_service(updated, lease_db, parser, next_tokens)
                if next_service.verifier.mode != server.service.verifier.mode:
                    with db.transaction(write=False) as conn:
                        if conn.execute("""SELECT 1 FROM verification_jobs WHERE status IN ('QUEUED','CLAIMED')
                                           UNION ALL SELECT 1 FROM certificate_jobs WHERE status IN ('QUEUED','CLAIMED')
                                           LIMIT 1""").fetchone():
                            raise ValueError("pending verifier work requires the current mode")
                if next_service.verifier.backend != verifier.backend:
                    raise ValueError("verifier backend changed")
                candidate = HostRuntime((args.host, server.server_port), server.started_at, next_service, updated.token,
                                        next_tokens, updated.public_dashboard, updated.public_live_cache_seconds,
                                        None, updated.trust_proxy_hops,
                                        updated.admin_settings_file, updated.origin, updated.max_connections)
                if updated.admin_settings_file is None and server.admin_settings.path is None:
                    for key, value in server.admin_settings.overrides.items():
                        if key in candidate.admin_settings.owners:
                            candidate.admin_settings.apply(key, value)
                    candidate.admin_settings.overrides = server.admin_settings.overrides.copy()
                candidate.admin_settings.gateway_report = server.admin_settings.gateway_report
                candidate.publish_pool(reloading=True)
                server.runtime = candidate
                watch_live_files(server, updated, source, read_options)

            if hasattr(signal, "SIGHUP") and threading.current_thread() is threading.main_thread():
                previous_handler = signal.signal(signal.SIGHUP, lambda *_: setattr(server, "reload_requested", True))
            logging.info("ProofMesh listening on %s:%d (%s %s)", args.host, server.server_port,
                         verifier.mode, verifier.backend)
            if args.upgrade_socket:
                server.upgrade_journal = str(args.upgrade_journal.resolve()) if args.upgrade_journal else None
                if args.upgrade_journal:
                    server.drain.phase = startup_phase(args.upgrade_journal, server.server_port, verifier.mode)

            def enable_operations():
                parser.reloading = True
                watch_live_files(server, args, source, read_options)
                server.reload_configuration = reload_configuration
                server.seeding = False
                if args.upgrade_socket:
                    server.upgrade_control = UpgradeControl(server, args.upgrade_socket)

            # Remote workers must be able to claim the seed task's glue check.
            if args.seed_demo and verifier.mode == "remote":
                server.seeding = True
                serving = threading.Thread(target=server.serve_forever)
                serving.start()
                try:
                    seed_demo(service)
                    enable_operations()
                    serving.join()
                finally:
                    server.shutdown()
                    serving.join()
            else:
                if args.seed_demo:
                    seed_demo(service)
                enable_operations()
                server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if previous_handler is not None:
            signal.signal(signal.SIGHUP, previous_handler)
        db.close()


if __name__ == "__main__":
    main()
