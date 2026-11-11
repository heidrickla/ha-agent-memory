CREATE TABLE memories (
  id text primary key, created_at text not null, updated_at text not null,
  namespace text not null, project_scopes text not null default '[]', topics text not null default '[]',
  type text not null, agent text not null default '', source_session text not null default '',
  repository text not null default '', commit_sha text not null default '',
  title text not null, content text not null, confidence real not null default 0.8,
  status text not null default 'active', sensitivity text not null default 'internal',
  supersedes text, expires_at text, deleted_at text, enrichment text not null default ''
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
CREATE VIRTUAL TABLE memories_fts using fts5(title, content, content='memories', content_rowid='rowid');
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
