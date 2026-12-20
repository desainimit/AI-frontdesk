"""Keep legacy reservations intact and distinguish successive freed times."""

import sqlalchemy as sa
from alembic import op

revision = "0045_scheduling_intervals"
down_revision = "0044_waitlist_priority"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("appointments", sa.Column("service_ends_at", sa.DateTime(timezone=True)))
    op.create_check_constraint(
        "service_duration",
        "appointments",
        "service_ends_at > starts_at AND service_ends_at <= ends_at",
    )
    op.drop_constraint("ex_appointments_patient_overlap", "appointments")
    op.execute("""
        ALTER TABLE appointments ADD CONSTRAINT ex_appointments_patient_overlap
        EXCLUDE USING gist (tenant_id WITH =, patient_id WITH =,
            tstzrange(starts_at, coalesce(service_ends_at, ends_at), '[)') WITH &&)
        WHERE (status = 'booked')
    """)
    op.add_column("waitlist_entries", sa.Column("offered_service_id", sa.Uuid()))
    op.add_column("waitlist_entries", sa.Column("offered_ends_at", sa.DateTime(timezone=True)))
    op.add_column(
        "waitlist_entries",
        sa.Column("offered_version", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "waitlist_openings", sa.Column("version", sa.Integer(), nullable=False, server_default="0")
    )
    op.add_column("waitlist_openings", sa.Column("starts_at", sa.DateTime(timezone=True)))
    op.drop_constraint("pk_waitlist_openings", "waitlist_openings")
    op.create_primary_key(
        "pk_waitlist_openings", "waitlist_openings", ["tenant_id", "appointment_id", "version"]
    )


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            ALTER TABLE appointments ADD CONSTRAINT ex_patient_legacy
            EXCLUDE USING gist (tenant_id WITH =, patient_id WITH =,
                tstzrange(starts_at, ends_at, '[)') WITH &&) WHERE (status = 'booked');
            ALTER TABLE waitlist_openings
                ADD CONSTRAINT uq_legacy_opening UNIQUE(tenant_id, appointment_id);
        EXCEPTION WHEN exclusion_violation OR unique_violation THEN
            RAISE EXCEPTION 'Resolve waitlist or cleanup overlaps before reverting 0045.';
        END $$;
    """)
    op.drop_constraint("ex_appointments_patient_overlap", "appointments")
    op.execute(
        "ALTER TABLE appointments RENAME CONSTRAINT ex_patient_legacy "
        "TO ex_appointments_patient_overlap"
    )
    op.drop_column("appointments", "service_ends_at")
    op.drop_constraint("pk_waitlist_openings", "waitlist_openings")
    op.create_primary_key(
        "pk_waitlist_openings", "waitlist_openings", ["tenant_id", "appointment_id"]
    )
    op.drop_constraint("uq_legacy_opening", "waitlist_openings")
    for name in ("offered_service_id", "offered_ends_at", "offered_version"):
        op.drop_column("waitlist_entries", name)
    op.drop_column("waitlist_openings", "version")
    op.drop_column("waitlist_openings", "starts_at")
