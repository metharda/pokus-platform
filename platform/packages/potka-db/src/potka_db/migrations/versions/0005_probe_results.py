"""Probe results: a probe that could not measure, and the role that writes them.

``passed`` may be null: the probe was asked and what it asks was not
measured, which is neither a pass nor a failure.

The restricted operators insert probe results and nothing else. They read
none, their own neither: what is checked in a run that is not sealed is
told by these rows. Of ``runs`` they read the two columns that say whether
a run is sealed, since the check of an insert runs as the role that
inserts. The grant is the group role's, so each of its services has it,
whether it writes such rows or not.

Revision ID: 0005
Revises: 0004
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

STATEMENTS = (
    "ALTER TABLE public.probe_results ALTER COLUMN passed DROP NOT NULL",
    "GRANT INSERT ON public.probe_results TO potka_restricted_operator",
    "GRANT SELECT (id, sealed_at) ON public.runs TO potka_restricted_operator",
)


def upgrade() -> None:
    """Let a result be null, and grant what the writer of the results needs."""
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    """Migrations are forward-only."""
    raise NotImplementedError("migrations are forward-only")
