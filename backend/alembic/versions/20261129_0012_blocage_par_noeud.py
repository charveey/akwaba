"""V2b : mode de blocage par Exit Node et historique append-only des listes de blocage servies

- exit_nodes.blocking_mode : 'simulate' (défaut, tous les noeuds existants) ou 'enforce'.
  Un noeud ne bloque réellement que si ENFORCER_ENABLED=true ET blocking_mode='enforce'.
- exit_nodes.blocklist_* : dernier état rapporté par l'agent (version appliquée, erreur) et liste retenue
  par le plafond (blocklist_hold_since).
- blocklist_versions : chaque liste servie, retenue ou libérée, jamais modifiée ni supprimée.

enforcement_decisions n'est pas modifiée : elle reste le journal des DÉCISIONS (toujours dry_run) ;
ce qui est réellement appliqué se lit dans blocklist_versions et dans l'état rapporté par l'agent.

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-29
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012"
down_revision: Union[str, None] = "0011"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TS = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.add_column("exit_nodes", sa.Column("blocking_mode", sa.String(10), server_default=sa.text("'simulate'"),
                                          nullable=False))
    op.create_check_constraint("blocking_mode_valid", "exit_nodes", "blocking_mode IN ('simulate', 'enforce')")
    op.add_column("exit_nodes", sa.Column("blocklist_applied_version", sa.String(64), nullable=True))
    op.add_column("exit_nodes", sa.Column("blocklist_applied_mode", sa.String(10), nullable=True))
    op.add_column("exit_nodes", sa.Column("blocklist_applied_count", sa.Integer(), nullable=True))
    op.add_column("exit_nodes", sa.Column("blocklist_reported_at", TS, nullable=True))
    op.add_column("exit_nodes", sa.Column("blocklist_error", sa.String(200), nullable=True))
    op.add_column("exit_nodes", sa.Column("blocklist_hold_since", TS, nullable=True))

    op.create_table(
        "blocklist_versions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), primary_key=True),
        sa.Column("exit_node_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.String(64), nullable=False),
        sa.Column("mode", sa.String(10), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("entries", postgresql.JSONB(), nullable=False),
        sa.Column("added", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("removed", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("created_by", sa.String(40), nullable=False),
        sa.Column("created_at", TS, server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["exit_node_id"], ["exit_nodes.id"], ondelete="RESTRICT"),
        sa.CheckConstraint("mode IN ('simulate', 'enforce')", name="mode_valid"),
        sa.CheckConstraint("status IN ('served', 'held', 'released')", name="status_valid"),
        sa.CheckConstraint("version ~ '^[0-9a-f]{64}$'", name="version_hex"),
        sa.CheckConstraint("added >= 0 AND removed >= 0", name="counts_non_negative"),
    )
    op.create_index("ix_blocklist_versions_node_id", "blocklist_versions", ["exit_node_id", "id"])
    # append_only_guard() existe depuis 0004 (enforcement_decisions).
    op.execute("""
        CREATE TRIGGER blocklist_versions_no_update_delete
        BEFORE UPDATE OR DELETE ON blocklist_versions
        FOR EACH ROW EXECUTE FUNCTION append_only_guard()
    """)
    op.execute("""
        CREATE TRIGGER blocklist_versions_no_truncate
        BEFORE TRUNCATE ON blocklist_versions
        FOR EACH STATEMENT EXECUTE FUNCTION append_only_guard()
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS blocklist_versions_no_truncate ON blocklist_versions")
    op.execute("DROP TRIGGER IF EXISTS blocklist_versions_no_update_delete ON blocklist_versions")
    op.drop_index("ix_blocklist_versions_node_id", table_name="blocklist_versions")
    op.drop_table("blocklist_versions")
    for col in ("blocklist_hold_since", "blocklist_error", "blocklist_reported_at", "blocklist_applied_count",
                "blocklist_applied_mode", "blocklist_applied_version"):
        op.drop_column("exit_nodes", col)
    op.drop_constraint("blocking_mode_valid", "exit_nodes", type_="check")
    op.drop_column("exit_nodes", "blocking_mode")
