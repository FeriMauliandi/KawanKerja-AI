import sys
import time
from pathlib import Path
from typing import List, Optional

ROOT_DIR = Path(__file__).resolve().parent.parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.append(str(ROOT_DIR))

import psycopg
from langchain_core.documents import Document
from langchain_postgres import PGVector
from src.config import DATABASE_URL, PGVECTOR_COLLECTION_NAME


def _normalize_psycopg_url(connection: str) -> str:
    """Ubah URL SQLAlchemy (postgresql+psycopg://) menjadi URL psycopg langsung."""
    return connection.replace("postgresql+psycopg://", "postgresql://")


def get_vector_store(
    chunks=None,
    embedding_model=None,
    connection: Optional[str] = None,
    collection_name: str = PGVECTOR_COLLECTION_NAME,
    reset: bool = False,
    batch_size: int = 25,
) -> PGVector:
    """
    Menyimpan chunks ke dalam PostgreSQL (pgvector) atau terhubung ke koleksi yang sudah ada.
    Mendukung opsi reset bersih dan batching otomatis dengan penanganan kuota
    rate-limit (Google AI Studio Free Tier).
    """
    if embedding_model is None:
        raise ValueError("Model embedding harus disertakan!")

    conn_str = connection or DATABASE_URL
    if not conn_str:
        raise ValueError(
            "DATABASE_URL belum disetel di file .env! "
            "Contoh: DATABASE_URL=postgresql+psycopg://postgres:postgrespassword@localhost:5432/kawankerja_rag"
        )

    should_reset = bool(chunks) and reset
    if should_reset:
        print(f"Membersihkan koleksi '{collection_name}' di PostgreSQL untuk re-indexing bersih...")

    vector_store = PGVector(
        embeddings=embedding_model,
        collection_name=collection_name,
        connection=conn_str,
        use_jsonb=True,
        pre_delete_collection=should_reset,
    )

    if not chunks:
        return vector_store

    total_chunks = len(chunks)
    print(f"Menyimpan {total_chunks} chunks ke PostgreSQL/pgvector (batch size: {batch_size})...")

    for start_idx in range(0, total_chunks, batch_size):
        end_idx = min(start_idx + batch_size, total_chunks)
        batch = chunks[start_idx:end_idx]
        batch_num = (start_idx // batch_size) + 1
        total_batches = (total_chunks + batch_size - 1) // batch_size

        print(f"  -> Mengindeks batch [{batch_num}/{total_batches}] (chunk {start_idx + 1}-{end_idx})...")

        max_retries = 5
        for attempt in range(max_retries):
            try:
                vector_store.add_documents(batch)
                break
            except Exception as e:
                err_msg = str(e).lower()
                if ("429" in err_msg or "resource_exhausted" in err_msg or "quota" in err_msg) and attempt < max_retries - 1:
                    wait_sec = 12 + (attempt * 3)
                    print(f"     [INFO] Batas kuota rate-limit Google AI Studio tercapai. Menunggu {wait_sec} detik sebelum mencoba kembali...")
                    time.sleep(wait_sec)
                else:
                    raise e

        if end_idx < total_chunks:
            time.sleep(1.0)

    print("Semua data regulasi berhasil diindeks ke PostgreSQL/pgvector!")
    return vector_store


def load_all_documents(
    connection: Optional[str] = None,
    collection_name: str = PGVECTOR_COLLECTION_NAME,
) -> List[Document]:
    """Muat semua chunk dari koleksi pgvector (pengganti vector_store.get() milik Chroma).

    Dibutuhkan oleh BM25Retriever dan exact-pasal resolver.
    """
    conn_str = connection or DATABASE_URL
    if not conn_str:
        raise ValueError("DATABASE_URL belum disetel di file .env!")

    with psycopg.connect(_normalize_psycopg_url(conn_str)) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT e.document, e.cmetadata
                FROM langchain_pg_embedding e
                JOIN langchain_pg_collection c ON e.collection_id = c.uuid
                WHERE c.name = %s
                """,
                (collection_name,),
            )
            rows = cur.fetchall()

    return [
        Document(page_content=text, metadata=dict(meta or {}))
        for text, meta in rows
    ]


def postgres_fts_search(
    tokens: List[str],
    k: int = 25,
    connection: Optional[str] = None,
    collection_name: str = PGVECTOR_COLLECTION_NAME,
) -> List[Document]:
    """Pencarian keyword menggunakan PostgreSQL Full-Text Search (tsvector + GIN)."""
    if not tokens:
        return []
    conn_str = connection or DATABASE_URL
    if not conn_str:
        raise ValueError("DATABASE_URL belum disetel di file .env!")

    # Gabungkan token dengan OR ('|') agar recall tinggi seperti BM25.
    tsquery_str = " | ".join(tokens)

    with psycopg.connect(_normalize_psycopg_url(conn_str)) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT e.document, e.cmetadata,
                       ts_rank_cd(
                           to_tsvector('simple', coalesce(e.document, '')),
                           to_tsquery('simple', %s)
                       ) AS rank
                FROM langchain_pg_embedding e
                JOIN langchain_pg_collection c ON e.collection_id = c.uuid
                WHERE c.name = %s
                  AND to_tsvector('simple', coalesce(e.document, ''))
                      @@ to_tsquery('simple', %s)
                ORDER BY rank DESC
                LIMIT %s
                """,
                (tsquery_str, collection_name, tsquery_str, k),
            )
            rows = cur.fetchall()

    results: List[Document] = []
    for text, meta, rank in rows:
        metadata = dict(meta or {})
        metadata["fts_score"] = round(float(rank), 6)
        results.append(Document(page_content=text, metadata=metadata))
    return results


def postgres_hybrid_rrf_search(
    query_embedding: List[float],
    tokens: List[str],
    fetch_k: int = 25,
    final_k: int = 5,
    rrf_k: int = 60,
    dense_weight: float = 0.55,
    fts_weight: float = 0.45,
    connection: Optional[str] = None,
    collection_name: str = PGVECTOR_COLLECTION_NAME,
) -> List[Document]:
    """Hybrid search (pgvector HNSW + Full-Text Search GIN) dengan RRF langsung di SQL."""
    conn_str = connection or DATABASE_URL
    if not conn_str:
        raise ValueError("DATABASE_URL belum disetel di file .env!")

    vector_literal = "[" + ",".join(f"{v:.8f}" for v in query_embedding) + "]"
    tsquery_str = " | ".join(tokens) if tokens else ""

    sql = """
    WITH dense_ranked AS (
        SELECT e.id,
               ROW_NUMBER() OVER (
                   ORDER BY (e.embedding::vector(768)) <=> %s::vector(768)
               ) AS rank
        FROM langchain_pg_embedding e
        JOIN langchain_pg_collection c ON e.collection_id = c.uuid
        WHERE c.name = %s
        ORDER BY (e.embedding::vector(768)) <=> %s::vector(768)
        LIMIT %s
    ),
    fts_ranked AS (
        SELECT e.id,
               ROW_NUMBER() OVER (
                   ORDER BY ts_rank_cd(
                       to_tsvector('simple', coalesce(e.document, '')),
                       to_tsquery('simple', %s)
                   ) DESC
               ) AS rank
        FROM langchain_pg_embedding e
        JOIN langchain_pg_collection c ON e.collection_id = c.uuid
        WHERE c.name = %s
          AND %s <> ''
          AND to_tsvector('simple', coalesce(e.document, ''))
              @@ to_tsquery('simple', %s)
        LIMIT %s
    ),
    fused AS (
        SELECT COALESCE(d.id, f.id) AS id,
               COALESCE(%s / (%s + d.rank), 0.0)
               + COALESCE(%s / (%s + f.rank), 0.0) AS rrf_score
        FROM dense_ranked d
        FULL OUTER JOIN fts_ranked f ON d.id = f.id
    )
    SELECT e.document, e.cmetadata, fused.rrf_score
    FROM fused
    JOIN langchain_pg_embedding e ON e.id = fused.id
    ORDER BY fused.rrf_score DESC
    LIMIT %s
    """

    with psycopg.connect(_normalize_psycopg_url(conn_str)) as conn:
        with conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    vector_literal, collection_name, vector_literal, fetch_k,
                    tsquery_str, collection_name, tsquery_str, tsquery_str, fetch_k,
                    dense_weight, rrf_k, fts_weight, rrf_k,
                    final_k,
                ),
            )
            rows = cur.fetchall()

    results: List[Document] = []
    for text, meta, score in rows:
        metadata = dict(meta or {})
        metadata["rrf_sql_score"] = round(float(score), 6)
        results.append(Document(page_content=text, metadata=metadata))
    return results


# ==========================================
# Blok testing
# ==========================================
if __name__ == "__main__":
    from src.ingestion.embedder import get_embedding_model

    embedder = get_embedding_model()

    test_chunks = [
        Document(page_content="LangChain adalah framework untuk membangun aplikasi LLM.", metadata={"source": "test"}),
        Document(page_content="pgvector adalah ekstensi vektor open-source untuk PostgreSQL.", metadata={"source": "test"}),
    ]

    test_collection = "kawankerja_test"
    vs = get_vector_store(
        chunks=test_chunks,
        embedding_model=embedder,
        collection_name=test_collection,
        reset=True,
    )
    loaded = load_all_documents(collection_name=test_collection)
    print(f"\n[BERHASIL] Test Vector Store siap digunakan ({len(loaded)} dokumen dimuat).")
    vs.delete_collection()
