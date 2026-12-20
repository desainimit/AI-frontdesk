"""Keep private visits exclusive and persist the next waitlist round."""

import sqlalchemy as sa
from alembic import op

revision = "0042_class_offers"
down_revision = "0041_session_purchases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("appointments", sa.Column("class_id", sa.Uuid()))
    op.execute("""
        ALTER TABLE appointments ADD CONSTRAINT ex_appointments_distinct_sessions
        EXCLUDE USING gist (tenant_id WITH =, provider_id WITH =,
            tstzrange(starts_at, ends_at, '[)') WITH &&, (coalesce(class_id, id)) WITH <>)
        WHERE (status = 'booked')
    """)
    op.drop_constraint("ex_appointments_provider_overlap", "appointments")
    op.create_table(
        "waitlist_openings",
        sa.Column("tenant_id", sa.Uuid(), primary_key=True),
        sa.Column("appointment_id", sa.Uuid(), primary_key=True),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "appointment_id"], ["appointments.tenant_id", "appointments.id"]
        ),
    )
    op.create_index("ix_waitlist_openings_due", "waitlist_openings", ["due_at"])
    op.execute("ALTER TABLE waitlist_openings ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE waitlist_openings FORCE ROW LEVEL SECURITY")
    scope = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid"
    op.execute(
        f"CREATE POLICY tenant_isolation ON waitlist_openings USING ({scope}) WITH CHECK ({scope})"
    )
    op.execute("""
        CREATE POLICY due_openings ON waitlist_openings FOR SELECT
        USING (current_setting('app.waitlist_backlog', true) = 'on' AND due_at <= now())
    """)


def downgrade() -> None:
    # Concurrent class seats must be resolved before the old exclusion can be restored.
    op.execute("""
        DO $$ BEGIN
            ALTER TABLE appointments ADD CONSTRAINT ex_appointments_provider_overlap
            EXCLUDE USING gist (tenant_id WITH =, provider_id WITH =,
                tstzrange(starts_at, ends_at, '[)') WITH &&) WHERE (status = 'booked');
        EXCEPTION WHEN exclusion_violation THEN
            RAISE EXCEPTION 'Resolve overlapping class seats before reverting 0042.';
        END $$;
    """)
    op.drop_constraint("ex_appointments_distinct_sessions", "appointments")
    op.drop_column("appointments", "class_id")
    op.drop_table("waitlist_openings")
