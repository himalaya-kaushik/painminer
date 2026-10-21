-- painminer — batched post-judge writes. Additive migration; run after cluster.sql.
--
-- Embed, cluster and rank used to write one row per HTTP round trip to
-- Supabase: ~0.3s each, so a night with 353 findings and 5,293 clusters spent
-- ~35 minutes on network latency (rank alone: 25 min) for microseconds of
-- actual work. These functions take the whole batch in one call and do the
-- per-row work inside Postgres.

-- Embed: persist one batch of embeddings (text -> halfvec). p_ids[i] gets
-- p_vecs[i]; the arrays must be the same length.
create or replace function set_embeddings(p_ids bigint[], p_vecs text[])
returns void
language sql
as $$
    update findings f
       set embedding = v.vec::halfvec
      from unnest(p_ids, p_vecs) as v(id, vec)
     where f.id = v.id;
$$;

-- Cluster: apply a whole night's clustering decisions in one transaction.
-- Each element of p_rows is one finding, in decision order:
--   {"finding_id": 7, "source": "hn", "cluster_id": 42}  -> join an existing cluster
--   {"finding_id": 7, "source": "hn", "anchor": 7}       -> found a new cluster, anchored on itself
--   {"finding_id": 9, "source": "gh", "anchor": 7}       -> join the cluster finding 7 founded tonight
-- A new cluster's kind, statement and centroid come from its anchor finding's
-- row, so no vectors travel over the wire. Mentions go through
-- record_mention(), so (cluster, source, day) dedupe is unchanged.
-- Returns the number of new mentions.
create or replace function apply_clustering(p_rows jsonb, p_seen_on date)
returns integer
language plpgsql
as $$
declare
    r        jsonb;
    cid      bigint;
    founded  jsonb := '{}';    -- anchor finding id -> new cluster id
    n_new    integer := 0;
begin
    for r in select value from jsonb_array_elements(p_rows) loop
        if r ? 'cluster_id' then
            cid := (r->>'cluster_id')::bigint;
        elsif r->>'anchor' = r->>'finding_id' then
            insert into clusters (kind, canonical_statement, centroid, first_seen, last_seen)
            select kind, statement, embedding, now(), now()
              from findings where id = (r->>'finding_id')::bigint
            returning id into cid;
            founded := founded || jsonb_build_object(r->>'anchor', cid);
        else
            cid := (founded->>(r->>'anchor'))::bigint;
        end if;

        if cid is null then
            raise exception 'apply_clustering: no cluster for row %', r;
        end if;

        update findings set cluster_id = cid where id = (r->>'finding_id')::bigint;
        if record_mention(cid, r->>'source', p_seen_on) then
            n_new := n_new + 1;
        end if;
    end loop;
    return n_new;
end;
$$;

-- Rank (§9): rescore every cluster in one statement. Mirrors
-- painminer.pipeline.rank.recurrence_score — change both together:
--   2*|sources_seen| + 1.5*|days_seen| + log2(1 + mention_count)
--   + 2 if last_seen within 7 days
-- Every cluster is rescored, not just tonight's, because the recency bonus
-- expires with time. Returns the number of clusters scored.
create or replace function rank_clusters(p_version text)
returns integer
language plpgsql
as $$
declare n integer;
begin
    update clusters
       set score = 2.0 * coalesce(cardinality(sources_seen), 0)
                 + 1.5 * coalesce(cardinality(days_seen), 0)
                 + ln(1 + mention_count) / ln(2)
                 + case when last_seen >= now() - interval '7 days' then 2.0 else 0.0 end,
           score_version = p_version
     where true;    -- every row on purpose: Supabase's pg-safeupdate rejects a bare UPDATE
    get diagnostics n = row_count;
    return n;
end;
$$;

-- Only the pipeline (service role) may call these. Functions are executable
-- by PUBLIC by default, which would let the anon key call them over PostgREST.
revoke execute on function set_embeddings(bigint[], text[]) from public, anon, authenticated;
revoke execute on function apply_clustering(jsonb, date) from public, anon, authenticated;
revoke execute on function rank_clusters(text) from public, anon, authenticated;
grant execute on function set_embeddings(bigint[], text[]) to service_role;
grant execute on function apply_clustering(jsonb, date) to service_role;
grant execute on function rank_clusters(text) to service_role;
