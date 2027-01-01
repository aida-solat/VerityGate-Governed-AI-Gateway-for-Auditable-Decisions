"""Persistent evidence with lexical and vector indexes. PostgreSQL only.

The vector size belongs to the pinned embedding model in app/rag/models.json.
Another model with other dimensions needs a new migration and re-embedding.
"""
from alembic import op

from app.migrations import rls

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if not rls.is_postgres():
        return
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("""
        CREATE TABLE evidence_corpora (
            tenant_id varchar(64) PRIMARY KEY REFERENCES tenants,
            version   bigint NOT NULL
        )""")
    op.execute("""
        CREATE TABLE evidence_documents (
            tenant_id       varchar(64) NOT NULL REFERENCES tenants,
            doc_id          varchar(100) NOT NULL,
            title           text NOT NULL,
            source          text NOT NULL,
            domain          text NOT NULL,
            classification  integer NOT NULL CHECK (classification BETWEEN 0 AND 2),
            groups          text[] NOT NULL,
            last_revision   integer NOT NULL,
            active          boolean NOT NULL,
            updated_at      timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, doc_id)
        )""")
    op.execute("""
        CREATE TABLE evidence_revisions (
            tenant_id       varchar(64) NOT NULL,
            doc_id          varchar(100) NOT NULL,
            revision        integer NOT NULL,
            content_hash    varchar(64) NOT NULL,
            document_hash   varchar(64) NOT NULL,
            embedding_model text NOT NULL,
            chunks          integer NOT NULL,
            created_at      timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (tenant_id, doc_id, revision),
            FOREIGN KEY (tenant_id, doc_id) REFERENCES evidence_documents
        )""")
    # Access attributes repeat the document's, so one table answers a search
    # and the access filter is applied where the text is stored.
    op.execute("""
        CREATE TABLE evidence_chunks (
            tenant_id       varchar(64) NOT NULL,
            doc_id          varchar(100) NOT NULL,
            revision        integer NOT NULL,
            chunk           integer NOT NULL,
            heading         text NOT NULL,
            text            text NOT NULL,
            content_hash    varchar(64) NOT NULL,
            source          text NOT NULL,
            domain          text NOT NULL,
            classification  integer NOT NULL,
            groups          text[] NOT NULL,
            active          boolean NOT NULL,
            embedding_model text NOT NULL,
            embedding       vector(384) NOT NULL,
            lexemes         tsvector GENERATED ALWAYS AS
                (to_tsvector('english', heading || ' ' || text)) STORED,
            PRIMARY KEY (tenant_id, doc_id, revision, chunk),
            FOREIGN KEY (tenant_id, doc_id, revision) REFERENCES evidence_revisions
        )""")
    op.execute("CREATE INDEX ix_evidence_chunks_scope ON evidence_chunks "
               "(tenant_id, domain) WHERE active")
    # No GIN index on `lexemes`: the full-text match operator is not leakproof,
    # so PostgreSQL will not use one underneath row-level security. Lexical
    # search reads the tenant's chunks of one domain through the index above.
    op.execute("CREATE INDEX ix_evidence_chunks_embedding ON evidence_chunks "
               "USING hnsw (embedding vector_cosine_ops) WHERE active")
    rls.protect("evidence_corpora", "SELECT, INSERT, UPDATE")
    rls.protect("evidence_documents", "SELECT, INSERT, UPDATE")
    rls.protect("evidence_revisions", "SELECT, INSERT")
    # Published text and vectors cannot be edited, only switched off.
    rls.protect("evidence_chunks", "SELECT, INSERT, UPDATE (active)")


def downgrade() -> None:
    raise NotImplementedError("restore a backup instead")
