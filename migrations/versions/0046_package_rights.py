"""Grant previous billing users and unmodified front desks the separate capabilities."""

from alembic import op

revision = "0046_package_rights"
down_revision = "0045_scheduling_intervals"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("tenant_roles", "role_permissions"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute("""
        INSERT INTO role_permissions (id, tenant_id, role_id, key, allowed)
        SELECT gen_random_uuid(), r.tenant_id, r.id, rights.key,
            coalesce((r.template_key='front_desk' AND r.revision=1
                       OR 'settings:update'=ANY(grants.keys))
                AND 'patient:read'=ANY(grants.keys)
                AND (rights.key='package:sell' OR
                    ('appointment:read'=ANY(grants.keys) AND 'appointment:write'=ANY(grants.keys))),
                false)
        FROM tenant_roles r
        CROSS JOIN (VALUES ('package:sell'), ('package:redeem')) AS rights(key)
        LEFT JOIN LATERAL (
            SELECT array_agg(p.key) AS keys FROM role_permissions p
            WHERE p.tenant_id=r.tenant_id AND p.role_id=r.id AND p.allowed
        ) grants ON true
        ON CONFLICT (tenant_id,role_id,key) DO NOTHING
    """)
    for table in ("tenant_roles", "role_permissions"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.execute("ALTER TABLE role_permissions NO FORCE ROW LEVEL SECURITY")
    op.execute("DELETE FROM role_permissions WHERE key IN ('package:sell', 'package:redeem')")
    op.execute("ALTER TABLE role_permissions FORCE ROW LEVEL SECURITY")
