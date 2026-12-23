-- Index HNSW untuk mempercepat pencarian cosine distance (<=>) pada embedding 768-dim.
-- Index GIN Full-Text Search (tsvector) untuk pencarian keyword Bahasa Indonesia ('simple').
-- Jalankan setelah `python scripts/ingest.py` membuat tabel `langchain_pg_embedding`.
--
-- Catatan: langchain_postgres sudah otomatis membuat GIN index `ix_cmetadata_gin`
-- pada kolom `cmetadata` saat `use_jsonb=True` diaktifkan.

CREATE INDEX IF NOT EXISTS ix_embedding_hnsw_cosine
    ON langchain_pg_embedding
    USING hnsw ((embedding::vector(768)) vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

CREATE INDEX IF NOT EXISTS ix_embedding_fts_gin
    ON langchain_pg_embedding
    USING gin (to_tsvector('simple', coalesce(document, '')));
