-- すべてのノード（コーディネータ・ワーカ）で初回起動時に実行される。
-- Citus は拡張（extension）なので、PostgreSQL に CREATE EXTENSION で載せる。
-- 「Citus を使うことはすなわち Postgres を使うこと」という言い方の実体がこれだ。
CREATE EXTENSION IF NOT EXISTS citus;
