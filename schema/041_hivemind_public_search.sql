-- ============================================================
-- 041_hivemind_public_search.sql
-- Hivemind public search — the anon-granted, snippet-only RPC
-- requested by banodoco/hivemind#3.
--
-- WHY THIS EXISTS
-- ---------------
-- The public search path is broken for real, multi-word queries. The pack /
-- CLI used to send PostgREST ``ilike`` predicates against the ``unified_feed``
-- view with the anon key. That path is unusable:
--
--   * a single multi-word phrase (``title.ilike.*<query>*``) matches nothing —
--     the literal substring never occurs in the corpus (verified: "Minimax
--     distillation LoRA" -> 0 rows); and
--   * a per-token OR over ``unified_feed`` (union + ``jsonb_build_object`` +
--     lateral joins) blows the anon role's 3s ``statement_timeout``
--     (HTTP 500 / SQLSTATE ``57014``) — a LIMIT cannot help because the
--     1.28M-row derived-view scan exceeds the budget.
--
-- ``unified_feed`` is deliberately NOT a text-search surface (DESIGN.md:24-25,
-- AGENTS.md:12-16). The repo already owns a fast, index-backed engine —
-- ``hivemind_lexical_candidates`` (schema/008, finalised by 010/012/013) —
-- but it is ``SECURITY DEFINER`` with ``EXECUTE`` revoked from anon
-- (schema/011), so the publishable key cannot reach it.
--
-- This migration adds ONE function that bridges that gap without widening the
-- trust boundary:
--
--   * snippet-only output — ``left(body|content|answer, 280)``; NEVER
--     ``payload``, never a full row, never ``unified_feed``;
--   * hydrate AFTER the row limit — identities are fetched first, then only
--     the <= 20 surviving ids are joined to their source tables;
--   * 2s statement backstop (``SET LOCAL statement_timeout``) so the call
--     always returns inside the anon 3s budget;
--   * ``limit <= 20`` and bounded filter arrays, enforced server-side;
--   * ``EXECUTE`` granted to ``anon`` / ``authenticated`` / ``service_role``
--     and revoked from ``public`` — this is the ONLY new anon surface, and it
--     does NOT grant any table access.
--
-- DISTINCT-ERROR TAXONOMY (issue #3 amendment ``P2``)
-- ---------------------------------------------------
-- Three outcomes must stay distinguishable and must never be collapsed:
--
--   1. missing schema (``42P01`` / ``42883`` / ``42703`` / ``3F000``) —
--      reported as ``error.kind = 'surface_missing'``: the deployment's schema
--      is unapplied, so the search surface does not exist;
--   2. timeout (``57014``) — reported as ``error.kind = 'timeout'``: the
--      query exceeded the backend statement budget;
--   3. a legitimate 0-hit — a plain ``{"results": []}`` with NO ``error``
--      key. This is success, not an error.
--
-- Invalid input (empty / >200-char query, over-wide filters) still raises, so
-- PostgREST surfaces it as a normal 4xx.
--
-- DEPLOYMENT NOTE
-- ---------------
-- Merging this file to ``main`` does NOT apply it to the live Supabase
-- database. Supabase migrations are applied by the maintainers' deploy step
-- (``psql -f schema/041_hivemind_public_search.sql`` against the project, then
-- ``notify pgrst, 'reload schema'``). Until that runs,
-- ``POST /rest/v1/rpc/hivemind_public_search`` returns ``PGRST202`` (function
-- not found) — which clients MUST report as ``surface_missing``, not as an
-- empty result.
--
-- ADDITIVE + IDEMPOTENT. ``CREATE OR REPLACE FUNCTION`` re-runs as a no-op.
-- REVERSE: ``drop function public.hivemind_public_search(text,int,text[],text[],timestamptz);``
-- No source row is read or mutated.
-- ============================================================

create or replace function public.hivemind_public_search(
  p_query    text,
  p_limit    int     default 10,
  p_kinds    text[]  default '{}',     -- message | workflow | distillation | resource
  p_channels text[]  default '{}',
  p_since    timestamptz default null
)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
  v_query text := btrim(coalesce(p_query, ''));
  v_limit int := 10;
  v_cand  int;
  v_kinds text[] := coalesce(p_kinds, '{}'::text[]);
  v_out   jsonb;
begin
  -- Hard backstop: the anon role has a 3s statement_timeout; stay well under
  -- it so a pathological token fails fast and *reports* rather than hangs.
  set local statement_timeout = '2000ms';

  if v_query = '' or char_length(v_query) > 200 then
    raise exception 'query must be 1..200 chars';
  end if;
  v_limit := least(greatest(coalesce(p_limit, 10), 1), 20);
  v_cand  := least(5 * v_limit, 80);
  if coalesce(array_length(v_kinds, 1), 0) > 8
     or coalesce(array_length(p_channels, 1), 0) > 16 then
    raise exception 'filter too wide';
  end if;

  with cand as (
    select entity_type, item_id, representation_type, matched_snippet,
           lexical_rank, lexical_source, created_at
      from public.hivemind_lexical_candidates(
             p_query := v_query,
             p_candidate_limit := v_cand,
             p_kinds := v_kinds,
             p_sources := '{}'::text[],
             p_item_ids := '{}'::text[],
             p_since := p_since,
             p_channels := coalesce(p_channels, '{}'::text[]),
             p_authors := '{}'::text[]
           )
     limit v_limit
  ),
  hydrated as (
    -- snippet only: left(body/content/answer, 280). no payload. no unified_feed.
    select c.entity_type,
           c.item_id,
           c.lexical_rank,
           c.created_at,
           c.matched_snippet,
           case c.entity_type
             when 'message' then left(m.content, 280)
             when 'distillation' then left(d.answer, 280)
             else left(r.body, 280)
           end as snippet,
           case c.entity_type
             when 'message' then null
             when 'distillation' then d.question
             else r.title
           end as title,
           case c.entity_type
             when 'message' then 'message'
             when 'distillation' then 'distillation'
             else r.kind
           end as kind
      from cand c
      left join public.message_feed m
        on c.entity_type = 'message' and m.message_id::text = c.item_id
      left join public.distillations d
        on c.entity_type = 'distillation' and d.id::text = c.item_id
       and d.status in ('pending', 'approved')
      left join public.external_resources r
        on c.entity_type not in ('message', 'distillation')
       and r.id::text = c.item_id
  )
  select jsonb_build_object(
           'results', coalesce(jsonb_agg(
              jsonb_build_object(
                'evidence_id', 'hivemind:' ||
                  case entity_type
                    when 'message' then 'message_feed:'
                    when 'distillation' then 'distillations:'
                    else 'external_resources:'
                  end || item_id,
                'kind', kind,
                'title', title,
                'snippet', snippet,
                'matched_snippet', matched_snippet,
                'score', lexical_rank,
                'created_at', created_at
              ) order by lexical_rank desc nulls last, created_at desc, item_id
           ), '[]'::jsonb),
           'count', (select count(*) from hydrated),
           'meta', jsonb_build_object('limit', v_limit, 'timeout_ms', 2000)
         )
    into v_out
    from hydrated;

  return v_out;

exception
  -- (1) The search surface does not exist in this deployment (schema unapplied).
  --     42P01 undefined_table | 42883 undefined_function | 42703 undefined_column
  --     | 3F000 invalid_schema_name.
  when undefined_table or undefined_function or undefined_column or invalid_schema_name then
    return jsonb_build_object(
      'results', '[]'::jsonb,
      'count', null,
      'error', jsonb_build_object(
        'kind', 'surface_missing',
        'sqlstate', sqlstate,
        'message', sqlerrm
      ),
      'meta', jsonb_build_object('limit', v_limit, 'timeout_ms', 2000)
    );
  -- (2) The query exceeded the statement budget. Still NOT an empty result.
  when query_canceled then
    return jsonb_build_object(
      'results', '[]'::jsonb,
      'count', null,
      'error', jsonb_build_object(
        'kind', 'timeout',
        'sqlstate', sqlstate,
        'message', sqlerrm
      ),
      'meta', jsonb_build_object('limit', v_limit, 'timeout_ms', 2000)
    );
end;
$$;

-- ------------------------------------------------------------
-- Trust boundary: this is the ONLY new anon-reachable surface. It exposes no
-- table and no raw payload — only the bounded, snippet-only envelope above.
-- ------------------------------------------------------------
revoke execute on function public.hivemind_public_search(text, int, text[], text[], timestamptz)
  from public;
grant execute on function public.hivemind_public_search(text, int, text[], text[], timestamptz)
  to anon, authenticated, service_role;

comment on function public.hivemind_public_search(text, int, text[], text[], timestamptz) is
  'issue #3: the anon-granted public search surface. Snippet-only (left(body,280), '
  'never payload), limit<=20, 2s statement backstop, hydrate-after-limit, wrapping '
  'public.hivemind_lexical_candidates (schema/008-013). Reports error.kind = '
  '''surface_missing'' (42P01, schema unapplied) and ''timeout'' (57014) distinctly; '
  'a 0-hit is a plain success with results=[]. No table privileges are granted.';
