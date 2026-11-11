CREATE TABLE memories (
  id text primary key, created_at text not null, updated_at text not null,
  namespace text not null, project_scopes text not null default '[]', topics text not null default '[]',
  type text not null, agent text not null default '', source_session text not null default '',
  repository text not null default '', commit_sha text not null default '',
  title text not null, content text not null, confidence real not null default 0.8,
  status text not null default 'active', sensitivity text not null default 'internal',
  supersedes text, expires_at text, deleted_at text, enrichment text not null default '',
  revision integer not null default 1
);
CREATE TABLE receipts (
  op_id text primary key, at text not null, client text not null, operation text not null,
  digest text not null, result text not null, expired_at text
);
CREATE INDEX memories_ns on memories(namespace, status);
CREATE TABLE audit (
  seq integer primary key autoincrement, at text not null, client text not null, action text not null,
  namespace text not null default '', record_id text not null default '', detail text not null default ''
);
CREATE TABLE jobs (
  id text primary key, created_at text not null, kind text not null, namespace text not null,
  payload text not null, status text not null default 'queued', attempts integer not null default 0,
  last_error text not null default '', done_at text, model text not null default ''
);
CREATE INDEX jobs_status on jobs(status, created_at);
CREATE TABLE evidence (
  id text primary key, record_id text not null, at text not null,
  stance text not null default 'corroborates', quote text not null,
  agent text not null default '', source_session text not null default '', anchor text
);
CREATE INDEX evidence_record on evidence(record_id, stance);
CREATE TABLE queries (
  id text primary key, at text not null, namespace text not null, client text not null,
  kind text not null default 'search', query text not null, norm text not null,
  hits integer not null default 0, top_rank real not null default 0.0
);
CREATE INDEX queries_ns on queries(namespace, norm);
CREATE TABLE anchors (
  record_id text not null, anchor text not null, last_state text not null default '',
  last_checked text, unavailable_since text, primary key (record_id, anchor)
);
CREATE TABLE questions (
  id text primary key, created_at text not null, updated_at text not null,
  namespace text not null, question text not null, norm text not null,
  answer text not null default '', answered_at text, model text not null default '',
  source_ids text not null default '[]', basis text not null default '',
  status text not null default 'active', asked integer not null default 0
);
CREATE UNIQUE INDEX questions_key on questions(namespace, norm);
CREATE TABLE embeddings (
  record_id text primary key, digest text not null, model text not null, vector blob not null
);
CREATE TABLE usage (
  record_id text primary key, returned integer not null default 0, fetched integer not null default 0,
  last_returned_at text, last_fetched_at text
);
CREATE VIRTUAL TABLE memories_fts using fts5(title, content, content='memories', content_rowid='rowid', tokenize='porter unicode61 remove_diacritics 2');
CREATE TRIGGER memories_ai after insert on memories begin
  insert into memories_fts(rowid, title, content) values (new.rowid, new.title, new.content);
end;
CREATE TRIGGER memories_ad after delete on memories begin
  insert into memories_fts(memories_fts, rowid, title, content) values ('delete', old.rowid, old.title, old.content);
end;
CREATE TRIGGER memories_au after update on memories begin
  insert into memories_fts(memories_fts, rowid, title, content) values ('delete', old.rowid, old.title, old.content);
  insert into memories_fts(rowid, title, content) values (new.rowid, new.title, new.content);
end;
