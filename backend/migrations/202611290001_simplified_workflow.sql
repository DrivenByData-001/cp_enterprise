-- Source versions are immutable; application identities/history survive replacement.
CREATE TABLE IF NOT EXISTS jobber.role_workflow_brief (
    role_instance_id UUID PRIMARY KEY REFERENCES jobber.role_instance(id) ON DELETE CASCADE,
    source_fingerprint TEXT NOT NULL,
    content JSONB NOT NULL,
    model TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS jobber.role_source_revision (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    role_instance_id UUID NOT NULL REFERENCES jobber.role_instance(id) ON DELETE CASCADE,
    document_id UUID REFERENCES jobber.document(id),
    snapshot JSONB NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('update', 'replace')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_role_source_revision_role ON jobber.role_source_revision(role_instance_id, created_at DESC);
