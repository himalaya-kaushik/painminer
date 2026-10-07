-- painminer — digest memory for the cross-night repeat filter. Additive migration.
--
-- One row per item that went out in a digest. Synthesis reads the last week
-- of rows to stop re-reporting a story it already covered: tonight's findings
-- that match a finding an earlier digest cited are left out of the prompt,
-- and a written item that matches an earlier item is dropped.
--
-- `embedding` is the item's headline+body embedding (same model as
-- findings.embedding). Similarity is computed in Python over a week of rows
-- (~150), so a plain real[] is enough: no pgvector cast, no index.
--
-- A rerun for the same digest_date replaces that day's rows.

create table if not exists digest_items (
    id           bigint generated always as identity primary key,
    digest_date  date   not null,
    section      text   not null,
    headline     text   not null,
    body         text,
    finding_ids  bigint[] not null default '{}',
    embedding    real[],
    created_at   timestamptz not null default now()
);

create index if not exists digest_items_date_idx on digest_items (digest_date);

alter table digest_items enable row level security;
