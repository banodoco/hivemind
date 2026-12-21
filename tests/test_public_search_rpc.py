"""Tests for the anon-granted public search RPC (schema/041, issue hivemind#3)
and its Python client (``executors/search/public_rpc.py``).

Three layers:

1. PURE / SHAPE (no DB, no network): the migration's trust-boundary and
   snippet-only properties are asserted over the SQL text, and the client's
   failure taxonomy is exercised against mocked transports.

2. CLIENT BEHAVIOUR (no DB): ``executors/search/run.py --engine rpc`` maps the
   client result onto the executor's hit contract and keeps ``surface_missing``,
   ``timeout`` and a genuine ``0``-hit distinct.

3. CLUSTER-gated (skipped unless PostgreSQL binaries are present): applies
   001/003-013 + 041 on a throwaway ``initdb --auth=trust`` cluster, seeds
   production-shaped data, and proves on a real server that anon can execute
   the RPC, that the result is snippet-only (never ``payload``), that the limit
   is clamped, and that ``42P01`` / ``57014`` / a real empty result are reported
   as three different things. No Docker, no network, no production mutation.
"""

from __future__ import annotations

import io
import json
import sys
import unittest
import unittest.mock
import urllib.error
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))

from executors.search import public_rpc  # noqa: E402
from executors.search import run as search  # noqa: E402

SCHEMA_041 = REPO / "schema" / "041_hivemind_public_search.sql"

RPC_SIGNATURE = "public.hivemind_public_search(text, int, text[], text[], timestamptz)"


def http_error(code: int, body: dict | str, reason: str = "Error") -> urllib.error.HTTPError:
    """An ``HTTPError`` whose body is readable exactly like PostgREST's."""
    raw = body if isinstance(body, str) else json.dumps(body)
    return urllib.error.HTTPError(
        "https://example.test/rest/v1/rpc/hivemind_public_search",
        code,
        reason,
        {},
        io.BytesIO(raw.encode("utf-8")),
    )


# ===========================================================================
# Layer 1 — migration shape (static, no DB)
# ===========================================================================
class MigrationShapeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        assert SCHEMA_041.exists(), f"missing migration: {SCHEMA_041}"
        cls.sql = SCHEMA_041.read_text(encoding="utf-8")
        cls.lower = cls.sql.lower()
        # The executable body only — header comments and the ``comment on
        # function`` documentation legitimately name the words that must never
        # appear in output (``payload``, ``unified_feed``).
        body = cls.sql.split("as $$", 1)[1].rsplit("$$;", 1)[0]
        cls.body = "\n".join(line.split("--", 1)[0] for line in body.splitlines()).lower()

    def test_defines_the_public_search_function(self) -> None:
        self.assertIn("create or replace function public.hivemind_public_search(", self.lower)
        self.assertIn("returns jsonb", self.lower)
        self.assertIn("language plpgsql", self.lower)

    def test_is_security_definer_with_a_trusted_search_path(self) -> None:
        self.assertIn("security definer", self.lower)
        self.assertIn("set search_path = public, pg_temp", self.lower)

    def test_inputs_are_bounded(self) -> None:
        self.assertIn("char_length(v_query) > 200", self.lower)
        self.assertIn("least(greatest(coalesce(p_limit, 10), 1), 20)", self.lower)
        self.assertIn("set local statement_timeout = '2000ms'", self.lower)

    def test_wraps_the_existing_candidate_engine(self) -> None:
        self.assertIn("public.hivemind_lexical_candidates(", self.lower)
        # Hydrate AFTER the limit: the CTE applies the row cap before the joins.
        self.assertIn("limit v_limit", self.lower)

    def test_output_is_snippet_only(self) -> None:
        # 280-char snippets per entity type, and never a raw payload column.
        self.assertIn("left(m.content, 280)", self.lower)
        self.assertIn("left(d.answer, 280)", self.lower)
        self.assertIn("left(r.body, 280)", self.lower)
        self.assertNotIn("payload", self.body)
        self.assertNotIn("unified_feed", self.body)

    def test_distinguishes_the_three_outcomes(self) -> None:
        # (1) missing schema, (2) timeout, (3) a plain empty success envelope.
        self.assertIn("'surface_missing'", self.lower)
        self.assertIn("'timeout'", self.lower)
        self.assertIn("when undefined_table or undefined_function or undefined_column or invalid_schema_name", self.lower)
        self.assertIn("when query_canceled", self.lower)
        # A success envelope always carries 'results' (even when empty) ...
        self.assertIn("'results', coalesce(jsonb_agg(", self.lower)
        # ... and the error envelopes additionally carry 'error'.
        self.assertIn("'error', jsonb_build_object(", self.lower)

    def test_grants_execute_to_anon_and_revokes_public(self) -> None:
        self.assertIn(f"revoke execute on function {RPC_SIGNATURE}\n  from public;", self.lower)
        self.assertIn(
            f"grant execute on function {RPC_SIGNATURE}\n  to anon, authenticated, service_role;",
            self.lower,
        )

    def test_grants_no_table_or_broader_privileges(self) -> None:
        for forbidden in (
            "grant select",
            "grant insert",
            "grant update",
            "grant delete",
            "grant all",
            "grant references",
            "grant trigger",
            "grant truncate",
        ):
            self.assertNotIn(forbidden, self.lower, f"041 must not {forbidden!r}")
        # The only GRANT in the file targets the new function.
        grants = [line for line in self.lower.splitlines() if line.startswith("grant ")]
        self.assertEqual(len(grants), 1, grants)
        self.assertIn("on function", grants[0])

    def test_is_the_next_free_migration_number(self) -> None:
        numbers = sorted(int(p.name[:3]) for p in (REPO / "schema").glob("0*.sql"))
        self.assertEqual(numbers[-1], 41)


# ===========================================================================
# Layer 2 — client failure taxonomy (mocked transport)
# ===========================================================================
class ClientTaxonomyTests(unittest.TestCase):
    def _search(self, *, side_effect=None, return_value=None) -> public_rpc.PublicSearchResult:
        with unittest.mock.patch.object(
            public_rpc, "postgrest_rpc", side_effect=side_effect, return_value=return_value
        ):
            return public_rpc.public_search("wan animate workflow", limit=10)

    def test_success_with_results_is_ok(self) -> None:
        envelope = {
            "results": [{"evidence_id": "hivemind:message_feed:1", "kind": "message", "snippet": "wan"}],
            "count": 1,
            "meta": {"limit": 10, "timeout_ms": 2000},
        }
        result = self._search(return_value=envelope)
        self.assertTrue(result.ok)
        self.assertEqual(result.status, public_rpc.STATUS_OK)
        self.assertEqual(result.count, 1)
        self.assertIsNone(result.error)

    def test_genuine_zero_hits_is_ok_and_never_an_error(self) -> None:
        result = self._search(return_value={"results": [], "count": 0, "meta": {"limit": 10}})
        self.assertTrue(result.ok)
        self.assertEqual(result.results, [])
        self.assertEqual(result.count, 0)
        self.assertIsNone(result.error)
        self.assertNotIn("error", result.to_envelope())

    def test_missing_relation_is_surface_missing(self) -> None:
        exc = http_error(404, {"code": "42P01", "message": 'relation "public.message_feed" does not exist'})
        result = self._search(side_effect=exc)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, public_rpc.STATUS_SURFACE_MISSING)
        self.assertEqual(result.error["sqlstate"], "42P01")
        self.assertEqual(result.error["kind"], "surface_missing")

    def test_missing_function_pgrst202_is_surface_missing(self) -> None:
        exc = http_error(404, {"code": "PGRST202", "message": "Could not find the function public.hivemind_public_search"})
        result = self._search(side_effect=exc)
        self.assertEqual(result.status, public_rpc.STATUS_SURFACE_MISSING)

    def test_statement_timeout_is_timeout(self) -> None:
        exc = http_error(500, {"code": "57014", "message": "canceling statement due to statement timeout"})
        result = self._search(side_effect=exc)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, public_rpc.STATUS_TIMEOUT)
        self.assertEqual(result.error["sqlstate"], "57014")

    def test_http_504_is_timeout(self) -> None:
        result = self._search(side_effect=http_error(504, {"message": "upstream timeout"}, reason="Gateway Timeout"))
        self.assertEqual(result.status, public_rpc.STATUS_TIMEOUT)

    def test_read_timeout_is_timeout(self) -> None:
        result = self._search(side_effect=TimeoutError("read timed out"))
        self.assertEqual(result.status, public_rpc.STATUS_TIMEOUT)

    def test_url_error_with_socket_timeout_is_timeout(self) -> None:
        result = self._search(side_effect=urllib.error.URLError(TimeoutError("timed out")))
        self.assertEqual(result.status, public_rpc.STATUS_TIMEOUT)

    def test_unrelated_http_error_is_error_not_timeout(self) -> None:
        result = self._search(side_effect=http_error(500, {"code": "XX000", "message": "internal"}))
        self.assertEqual(result.status, public_rpc.STATUS_ERROR)
        self.assertNotEqual(result.status, public_rpc.STATUS_TIMEOUT)

    def test_url_error_is_error(self) -> None:
        result = self._search(side_effect=urllib.error.URLError("offline"))
        self.assertEqual(result.status, public_rpc.STATUS_ERROR)

    def test_server_reported_timeout_envelope(self) -> None:
        result = self._search(return_value={"results": [], "count": None,
                                            "error": {"kind": "timeout", "sqlstate": "57014", "message": "canceling statement"}})
        self.assertFalse(result.ok)
        self.assertEqual(result.status, public_rpc.STATUS_TIMEOUT)

    def test_server_reported_surface_missing_envelope(self) -> None:
        result = self._search(return_value={"results": [], "count": None,
                                            "error": {"kind": "surface_missing", "sqlstate": "42P01", "message": "missing"}})
        self.assertEqual(result.status, public_rpc.STATUS_SURFACE_MISSING)

    def test_malformed_body_is_error(self) -> None:
        self.assertEqual(self._search(return_value=["not", "an", "object"]).status, public_rpc.STATUS_ERROR)
        self.assertEqual(self._search(return_value={"count": 1}).status, public_rpc.STATUS_ERROR)

    def test_only_named_args_are_sent(self) -> None:
        payload = public_rpc.build_payload("q", limit=7, kinds=["message"], channels=["wan_chatter"], since="2026-01-01")
        self.assertEqual(
            payload,
            {"p_query": "q", "p_limit": 7, "p_kinds": ["message"], "p_channels": ["wan_chatter"], "p_since": "2026-01-01"},
        )
        self.assertEqual(public_rpc.build_payload("q"), {"p_query": "q", "p_limit": 10})

    def test_every_failure_status_is_distinct_from_ok(self) -> None:
        failures = {
            public_rpc.STATUS_SURFACE_MISSING: http_error(404, {"code": "42P01"}),
            public_rpc.STATUS_TIMEOUT: http_error(500, {"code": "57014"}),
            public_rpc.STATUS_ERROR: http_error(400, {"code": "PGRST100"}),
        }
        for expected, exc in failures.items():
            result = self._search(side_effect=exc)
            self.assertEqual(result.status, expected)
            self.assertFalse(result.ok)
            self.assertEqual(result.results, [])
            self.assertIsNotNone(result.error)


class HttpErrorBodyTests(unittest.TestCase):
    def test_body_is_readable_more_than_once(self) -> None:
        from executors import _common

        exc = http_error(500, {"code": "57014", "message": "canceling statement due to statement timeout"})
        self.assertEqual(_common.sqlstate_from_http_error(exc), "57014")
        # A second classification must not see b"" (the stream is consumed).
        self.assertEqual(_common.sqlstate_from_http_error(exc), "57014")
        self.assertIn("57014", _common.http_error_body(exc))

    def test_non_json_body_has_no_sqlstate(self) -> None:
        from executors import _common

        self.assertIsNone(_common.sqlstate_from_http_error(http_error(502, "<html>bad gateway</html>")))


# ===========================================================================
# Layer 2b — run.py --engine rpc dispatch
# ===========================================================================
class RunEngineRpcTests(unittest.TestCase):
    def _main(self, argv, *, return_value=None, side_effect=None) -> tuple[int, dict]:
        out = io.StringIO()
        with unittest.mock.patch.object(
            public_rpc, "postgrest_rpc", return_value=return_value, side_effect=side_effect
        ), unittest.mock.patch("sys.stdout", out):
            rc = search.main(argv)
        return rc, json.loads(out.getvalue())

    def test_default_engine_is_raw(self) -> None:
        self.assertEqual(search.build_parser().parse_args(["--query", "x"]).engine, "raw")

    def test_ok_results_are_shaped_onto_the_hit_contract(self) -> None:
        envelope = {
            "results": [
                {"evidence_id": "hivemind:external_resources:20", "kind": "workflow",
                 "title": "Wan guide", "snippet": "WanVideoSampler", "matched_snippet": None,
                 "score": 0.93, "created_at": "2026-07-01T00:00:00Z"},
                {"evidence_id": "hivemind:message_feed:5", "kind": "message", "title": None,
                 "snippet": "hello wan", "matched_snippet": None, "score": 0.9,
                 "created_at": "2026-07-02T00:00:00Z"},
            ],
            "count": 2,
            "meta": {"limit": 20, "timeout_ms": 2000},
        }
        rc, payload = self._main(["--query", "wan", "--engine", "rpc"], return_value=envelope)
        self.assertEqual(rc, 0)
        self.assertEqual(payload["engine"], "rpc")
        self.assertEqual([hit["item_id"] for hit in payload["results"]], ["20", "5"])
        self.assertEqual(payload["results"][0]["body"], "WanVideoSampler")
        self.assertEqual(payload["results"][0]["source"], "rpc")
        self.assertEqual(len(payload["results"]), payload["count"])

    def test_timeout_is_not_reported_as_an_empty_success(self) -> None:
        exc = http_error(500, {"code": "57014", "message": "canceling statement due to statement timeout"})
        rc, payload = self._main(["--query", "wan", "--engine", "rpc"], side_effect=exc)
        self.assertEqual(rc, 2)
        self.assertEqual(payload["status"], public_rpc.STATUS_TIMEOUT)
        self.assertEqual(payload["error"]["kind"], "timeout")
        self.assertEqual(payload["results"], [])

    def test_surface_missing_is_reported_distinctly(self) -> None:
        exc = http_error(404, {"code": "PGRST202", "message": "Could not find the function"})
        rc, payload = self._main(["--query", "wan", "--engine", "rpc"], side_effect=exc)
        self.assertEqual(rc, 2)
        self.assertEqual(payload["status"], public_rpc.STATUS_SURFACE_MISSING)
        self.assertEqual(payload["error"]["kind"], "surface_missing")

    def test_unsupported_flags_are_refused_not_silently_ignored(self) -> None:
        for flag, value in (("--author", "Kijai"), ("--thread", "1"), ("--until", "2026-01-01"), ("--sources", "web")):
            rc, payload = self._main(["--query", "wan", "--engine", "rpc", flag, value])
            self.assertEqual(rc, 2, flag)
            self.assertIn(flag, payload["error"])

    def test_concrete_kinds_are_gated_client_side(self) -> None:
        envelope = {
            "results": [
                {"evidence_id": "hivemind:external_resources:20", "kind": "workflow", "snippet": "a"},
                {"evidence_id": "hivemind:external_resources:900", "kind": "article", "snippet": "b"},
                {"evidence_id": "hivemind:message_feed:5", "kind": "message", "snippet": "c"},
            ],
            "count": 3,
        }
        rc, payload = self._main(["--query", "wan", "--engine", "rpc", "--kinds", "workflow"], return_value=envelope)
        self.assertEqual(rc, 0)
        self.assertEqual([hit["kind"] for hit in payload["results"]], ["workflow"])
        self.assertEqual(payload["total"], 1)

    def test_rpc_kinds_exclude_the_removed_distillation_surface(self) -> None:
        self.assertEqual(search._rpc_kinds(None), ["message", "resource"])
        self.assertEqual(search._rpc_kinds(["message"]), ["message"])
        self.assertEqual(search._rpc_kinds(["resource"]), ["resource"])
        self.assertEqual(search._rpc_kinds(["workflow", "article"]), ["resource"])

    def test_zero_hits_exit_zero(self) -> None:
        rc, payload = self._main(["--query", "wan", "--engine", "rpc"], return_value={"results": [], "count": 0})
        self.assertEqual(rc, 0)
        self.assertEqual(payload["results"], [])
        self.assertNotIn("error", payload)


# ===========================================================================
# Layer 3 — real PostgreSQL cluster (skipped when binaries are absent)
# ===========================================================================
from lexical_pg import find_pgbins  # noqa: E402

MIGRATIONS_BEFORE_041 = (
    "010_lexical_latency_fix.sql",
    "011_lexical_security_hardening.sql",
    "012_lexical_latency_phase2.sql",
    "013_lexical_latency_phase3.sql",
)


@unittest.skipUnless(find_pgbins(), "PostgreSQL binaries (initdb/pg_ctl/psql) not found")
class PublicSearchRpcClusterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        import lexical_pg as LP
        import rehearse_lexical_012 as R12
        import rehearse_lexical_candidate as R

        cls.R = R
        cls.R12 = R12
        cls.LP = LP
        cls.cluster = LP.LocalCluster.start()
        try:
            R.bootstrap(cls.cluster)  # roles, base DDL, then 001 + 003..009
            for name in MIGRATIONS_BEFORE_041:
                R12.apply_migration(cls.cluster, name)
            cls.cluster.psql("grant usage on schema public to anon, authenticated, service_role;")
            R.seed(cls.cluster, n_messages=3000)
            R12.refresh_mv(cls.cluster)
            R12.apply_migration(cls.cluster, "041_hivemind_public_search.sql")
        except Exception:
            cls.cluster.tear_down()
            raise

    @classmethod
    def tearDownClass(cls) -> None:
        cls.cluster.tear_down()

    def call(self, query: str, *, limit: int = 10, kinds=None, channels=None, role: str = "anon") -> dict:
        from lexical_pg import q, q_array

        def arr(values):
            return q_array(values) if values else "'{}'"

        sql = (
            "select public.hivemind_public_search("
            f"{q(query)},{limit},{arr(kinds)},{arr(channels)},null)::text;"
        )
        if role:
            sql = f"set role {role}; " + sql
        rc, out = self.cluster.psql(sql)
        if rc != 0:
            raise RuntimeError(f"psql failed: {out}")
        return self.R._extract_json(out)

    def test_migration_reapplies_idempotently(self) -> None:
        self.R12.apply_migration(self.cluster, "041_hivemind_public_search.sql")

    def test_anon_may_execute_and_public_may_not(self) -> None:
        rc, out = self.cluster.psql(
            "select has_function_privilege('anon', "
            f"'{RPC_SIGNATURE}', 'EXECUTE'), "
            "has_function_privilege('authenticated', "
            f"'{RPC_SIGNATURE}', 'EXECUTE'), "
            "has_function_privilege('service_role', "
            f"'{RPC_SIGNATURE}', 'EXECUTE');"
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "t|t|t", out)

    def test_migration_grants_no_table_privileges_to_anon(self) -> None:
        # 041 is a function grant ONLY: the hydration sources stay unreachable
        # by anon (they are read through the SECURITY DEFINER owner, not by the
        # caller's privileges).
        rc, out = self.cluster.psql(
            "select has_table_privilege('anon', 'public.external_resources', 'SELECT'), "
            "has_table_privilege('anon', 'public.distillations', 'SELECT'), "
            "has_table_privilege('anon', 'public.lexical_documents', 'SELECT');"
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "f|f|f", out)

    def test_multiword_query_returns_hits(self) -> None:
        result = self.call("wan video sampler", limit=10)
        self.assertIsNone(result.get("error"))
        self.assertGreaterEqual(result["count"], 1, result)
        self.assertGreaterEqual(len(result["results"]), 1)
        kinds = {item["kind"] for item in result["results"]}
        self.assertTrue(kinds, result)

    def test_result_is_snippet_only_never_a_payload(self) -> None:
        result = self.call("WanVideoSampler", limit=10)
        self.assertGreaterEqual(result["count"], 1)
        for item in result["results"]:
            self.assertEqual(
                set(item),
                {"evidence_id", "kind", "title", "snippet", "matched_snippet", "score", "created_at"},
                item,
            )
            if item["snippet"] is not None:
                self.assertLessEqual(len(item["snippet"]), 280)

    def test_limit_is_clamped_to_twenty(self) -> None:
        result = self.call("sampler", limit=999)
        self.assertLessEqual(len(result["results"]), 20)
        self.assertEqual(result["meta"]["limit"], 20)

    def test_genuine_zero_hits_is_a_plain_success(self) -> None:
        result = self.call("zzzznotarealtokenxyz")
        self.assertNotIn("error", result)
        self.assertEqual(result["results"], [])
        self.assertEqual(result["count"], 0)

    def test_invalid_query_raises(self) -> None:
        rc, _out = self.cluster.psql("set role anon; select public.hivemind_public_search('', 5);")
        self.assertNotEqual(rc, 0)

    def test_missing_relation_is_reported_as_surface_missing(self) -> None:
        self.cluster.psql("alter view public.message_feed rename to message_feed_hidden;")
        try:
            result = self.call("WanVideoSampler")
        finally:
            self.cluster.psql("alter view public.message_feed_hidden rename to message_feed;")
        self.assertEqual(result["error"]["kind"], "surface_missing")
        self.assertEqual(result["error"]["sqlstate"], "42P01")
        self.assertEqual(result["results"], [])

    def test_statement_timeout_is_reported_as_timeout(self) -> None:
        # The anon role's Supabase-style statement budget, plus a candidate
        # engine that sleeps past it: the RPC must REPORT the timeout, not
        # return an empty success.
        self.cluster.psql("alter role anon login; alter role anon set statement_timeout = '300ms';")
        self.cluster.psql(
            """
            create or replace function public.hivemind_lexical_candidates(
              p_query text, p_candidate_limit int default 100,
              p_kinds text[] default '{}', p_sources text[] default '{}',
              p_item_ids text[] default '{}', p_since timestamptz default null,
              p_channels text[] default '{}', p_authors text[] default '{}',
              p_author_optout boolean default false, p_bots_excluded boolean default false)
            returns table (entity_type text, item_id text, representation_type text,
                           matched_snippet text, lexical_rank real, lexical_source text,
                           created_at timestamptz)
            language plpgsql stable set search_path = public, pg_temp as $fn$
            begin perform pg_sleep(5); return; end; $fn$;
            """
        )
        try:
            import subprocess

            env = self.cluster._env()
            env["PGUSER"] = "anon"
            proc = subprocess.run(
                [str(self.cluster.bindir / "psql"), "-v", "ON_ERROR_STOP=1", "-X", "-q", "-A", "-t", "-c",
                 "select public.hivemind_public_search('WanVideoSampler', 5)::text;"],
                env=env, text=True, capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            result = self.R._extract_json(proc.stdout)
        finally:
            self.R12.apply_migration(self.cluster, "013_lexical_latency_phase3.sql")
            self.cluster.psql("alter role anon set statement_timeout = 0;")
        self.assertEqual(result["error"]["kind"], "timeout")
        self.assertEqual(result["error"]["sqlstate"], "57014")
        self.assertEqual(result["results"], [])
        # ... and the real engine still answers once restored.
        self.assertIsNone(self.call("zzzznotarealtokenxyz").get("error"))


if __name__ == "__main__":
    unittest.main()
