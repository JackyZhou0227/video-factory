"""Allow disabled as a user account status."""

from typing import Sequence, Union

from alembic import op


revision: str = "0008"
down_revision: Union[str, Sequence[str], None] = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("users_status_check", "users", type_="check")
    op.create_check_constraint(
        "users_status_check",
        "users",
        "status IN ('active', 'pending', 'disabled')",
    )
    op.execute(
        "COMMENT ON COLUMN users.status IS "
        "'账号状态（active 正常 / pending 待审批 / disabled 已禁用）'"
    )


def downgrade() -> None:
    op.execute("UPDATE users SET status = 'active' WHERE status = 'disabled'")
    op.drop_constraint("users_status_check", "users", type_="check")
    op.create_check_constraint(
        "users_status_check",
        "users",
        "status IN ('active', 'pending')",
    )
    op.execute(
        "COMMENT ON COLUMN users.status IS '账号状态（active 正常 / pending 待审批）'"
    )
