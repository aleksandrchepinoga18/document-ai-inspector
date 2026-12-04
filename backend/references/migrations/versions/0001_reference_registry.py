"""Create the reference registry, lifecycle guards and approval audit."""

from alembic import op

revision = "0001_reference_registry"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE reference_documents (
            id uuid PRIMARY KEY,
            title varchar(250) NOT NULL,
            document_type varchar(100) NOT NULL,
            external_id varchar(150),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        CREATE TABLE reference_versions (
            id uuid PRIMARY KEY,
            document_id uuid NOT NULL REFERENCES reference_documents(id) ON DELETE RESTRICT,
            version_number varchar(80) NOT NULL,
            sha256 varchar(64) NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
            storage_key varchar(80) NOT NULL,
            original_filename varchar(255) NOT NULL,
            size_bytes integer NOT NULL CHECK (size_bytes > 0),
            status varchar(8) NOT NULL DEFAULT 'draft',
            uploaded_at timestamptz NOT NULL DEFAULT now(),
            approved_at timestamptz, approved_by varchar(250),
            archived_at timestamptz, archived_by varchar(250),
            UNIQUE (document_id, version_number),
            CHECK (
                (status = 'draft' AND approved_at IS NULL AND approved_by IS NULL
                    AND archived_at IS NULL AND archived_by IS NULL)
                OR (status = 'approved' AND approved_at IS NOT NULL AND nullif(btrim(approved_by), '') IS NOT NULL
                    AND archived_at IS NULL AND archived_by IS NULL)
                OR (status = 'archived' AND approved_at IS NOT NULL AND nullif(btrim(approved_by), '') IS NOT NULL
                    AND archived_at IS NOT NULL AND nullif(btrim(archived_by), '') IS NOT NULL)
            )
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_reference_current ON reference_versions (document_id)
        WHERE status = 'approved'
    """)
    op.execute("""
        CREATE TABLE reference_extractions (
            id uuid PRIMARY KEY,
            version_id uuid NOT NULL REFERENCES reference_versions(id) ON DELETE RESTRICT,
            request_id uuid NOT NULL,
            status varchar(9) NOT NULL CHECK (status IN ('completed','partial','failed')),
            usable boolean NOT NULL CHECK (NOT usable OR status IN ('completed','partial')),
            provider varchar(16) NOT NULL, model text,
            prompt_version varchar(80) NOT NULL, extractor_version varchar(80) NOT NULL,
            schema_version varchar(40) NOT NULL,
            configuration jsonb NOT NULL, issues jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (version_id, request_id), UNIQUE (id, version_id)
        )
    """)
    op.execute("""
        CREATE INDEX ix_reference_usable ON reference_extractions (version_id, created_at DESC)
        WHERE usable
    """)
    op.execute("""
        CREATE TABLE reference_parameters (
            id uuid PRIMARY KEY,
            extraction_id uuid NOT NULL, version_id uuid NOT NULL,
            position integer NOT NULL CHECK (position >= 0),
            name varchar(250) NOT NULL, raw_value text NOT NULL,
            normalized_value jsonb NOT NULL,
            unit varchar(20), limit_kind varchar(11) NOT NULL
                CHECK (limit_kind IN ('minimum','maximum','exact','range','unspecified')),
            verification_status varchar(8) NOT NULL CHECK (verification_status = 'verified'),
            ambiguous boolean NOT NULL,
            UNIQUE (extraction_id, position),
            FOREIGN KEY (extraction_id, version_id) REFERENCES reference_extractions(id, version_id)
        )
    """)
    op.execute("""
        CREATE TABLE reference_evidence (
            id uuid PRIMARY KEY,
            parameter_id uuid NOT NULL UNIQUE REFERENCES reference_parameters(id),
            source_id text NOT NULL, source_ref varchar(12), label_source_id text,
            quote text NOT NULL CHECK (length(quote) > 0),
            quote_start integer NOT NULL CHECK (quote_start >= 0),
            quote_end integer NOT NULL CHECK (quote_end - quote_start = length(quote)),
            grounding_status varchar(8) NOT NULL CHECK (grounding_status = 'verified'),
            quote_origin varchar(19) NOT NULL CHECK (quote_origin IN ('model','source_ref_verified')),
            CHECK (quote_origin <> 'source_ref_verified' OR source_ref IS NOT NULL)
        )
    """)
    op.execute("""
        CREATE TABLE reference_lifecycle_events (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            version_id uuid NOT NULL REFERENCES reference_versions(id),
            status varchar(8) NOT NULL, subject varchar(250) NOT NULL,
            occurred_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    op.execute("""
        CREATE FUNCTION reference_version_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.status <> 'draft' THEN
                    RAISE EXCEPTION 'new reference version must be draft' USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END IF;
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'reference versions are retained' USING ERRCODE = '23514';
            END IF;
            IF ROW(OLD.id, OLD.document_id, OLD.version_number, OLD.sha256, OLD.storage_key,
                   OLD.original_filename, OLD.size_bytes, OLD.uploaded_at)
               IS DISTINCT FROM
               ROW(NEW.id, NEW.document_id, NEW.version_number, NEW.sha256, NEW.storage_key,
                   NEW.original_filename, NEW.size_bytes, NEW.uploaded_at) THEN
                RAISE EXCEPTION 'reference original metadata is immutable' USING ERRCODE = '23514';
            END IF;
            IF OLD.status = 'draft' AND NEW.status = 'approved' THEN
                INSERT INTO reference_lifecycle_events(version_id, status, subject, occurred_at)
                VALUES(OLD.id, 'approved', NEW.approved_by, NEW.approved_at);
            ELSIF OLD.status = 'approved' AND NEW.status = 'archived'
                AND ROW(OLD.approved_at, OLD.approved_by) IS NOT DISTINCT FROM ROW(NEW.approved_at, NEW.approved_by) THEN
                INSERT INTO reference_lifecycle_events(version_id, status, subject, occurred_at)
                VALUES(OLD.id, 'archived', NEW.archived_by, NEW.archived_at);
            ELSE
                RAISE EXCEPTION 'invalid reference lifecycle transition' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER reference_version_guard BEFORE INSERT OR UPDATE OR DELETE
        ON reference_versions FOR EACH ROW EXECUTE FUNCTION reference_version_guard()
    """)
    op.execute("""
        CREATE FUNCTION reference_snapshot_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            target_version uuid;
            version_status text;
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                RAISE EXCEPTION 'reference history is append-only' USING ERRCODE = '23514';
            END IF;
            IF TG_TABLE_NAME = 'reference_evidence' THEN
                SELECT version_id INTO target_version FROM reference_parameters WHERE id = NEW.parameter_id;
            ELSE
                target_version := NEW.version_id;
            END IF;
            SELECT status INTO version_status FROM reference_versions WHERE id = target_version FOR UPDATE;
            IF version_status IS DISTINCT FROM 'draft' THEN
                RAISE EXCEPTION 'reference version is frozen' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    for table in ("reference_extractions", "reference_parameters", "reference_evidence"):
        op.execute(f"""
            CREATE TRIGGER reference_snapshot_guard BEFORE INSERT OR UPDATE OR DELETE
            ON {table} FOR EACH ROW EXECUTE FUNCTION reference_snapshot_guard()
        """)
    op.execute("""
        CREATE TRIGGER reference_audit_guard BEFORE UPDATE OR DELETE
        ON reference_lifecycle_events FOR EACH ROW EXECUTE FUNCTION reference_snapshot_guard()
    """)


def downgrade():
    for table in ("reference_evidence", "reference_parameters", "reference_extractions",
                  "reference_lifecycle_events", "reference_versions", "reference_documents"):
        op.drop_table(table)
    op.execute("DROP FUNCTION reference_snapshot_guard()")
    op.execute("DROP FUNCTION reference_version_guard()")
