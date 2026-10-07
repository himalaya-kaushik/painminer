-- painminer — retention: prune old items nothing depends on. Additive migration.
--
-- Nothing was ever deleted, so the database only grew (~2.5 MB/night, mostly
-- Hacker News items triage threw away). The nightly calls prune_old_items()
-- after the digest is written. It deletes items older than p_days that are:
--   * finished (done / duplicate / failed) AND produced no finding, or
--   * still 'ready' but from a disabled source, so nothing will ever claim them.
--
-- Never deleted: any item with a finding (findings.item_id cascades, and
-- findings feed clusters and ranking), and anything ready or processing from
-- an enabled source. Clusters and mentions are not touched.
--
-- The cost: a deleted item's (source, source_id) is forgotten, so a source
-- re-listing a two-month-old item would see it as new. The adapters fetch by
-- time window, so in practice only an old GitHub issue that gets updated
-- again comes back, and re-judging that is fine.
--
-- p_dry_run (the default) only counts. p_limit bounds one night's delete so a
-- first run over a large backlog stays a short statement.
-- Also prunes digest_items older than p_days (the repeat filter reads a week).

create or replace function prune_old_items(
    p_days    integer,
    p_dry_run boolean default true,
    p_limit   integer default 20000
)
returns integer
language plpgsql
as $$
declare
    n integer;
begin
    if p_days is null or p_days < 14 then
        raise exception 'prune_old_items: p_days must be >= 14 (got %)', p_days;
    end if;

    if p_dry_run then
        select count(*) into n from (
            select i.id
            from items i
            where i.fetched_at < now() - make_interval(days => p_days)
              and (
                    i.state in ('done', 'duplicate', 'failed')
                 or (i.state = 'ready'
                     and i.source in (select name from sources where not enabled))
              )
              and not exists (select 1 from findings f where f.item_id = i.id)
            limit p_limit
        ) d;
        return n;
    end if;

    delete from items
    where id in (
        select i.id
        from items i
        where i.fetched_at < now() - make_interval(days => p_days)
          and (
                i.state in ('done', 'duplicate', 'failed')
             or (i.state = 'ready'
                 and i.source in (select name from sources where not enabled))
          )
          and not exists (select 1 from findings f where f.item_id = i.id)
        order by i.id
        limit p_limit
    );
    get diagnostics n = row_count;

    delete from digest_items
    where digest_date < current_date - p_days;

    return n;
end;
$$;

-- Only the pipeline (service role) may prune. Functions are executable by
-- PUBLIC by default, which would let the anon key call this over PostgREST.
revoke execute on function prune_old_items(integer, boolean, integer) from public, anon, authenticated;
grant execute on function prune_old_items(integer, boolean, integer) to service_role;
