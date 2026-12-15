"""Add weekly study plans, lesson length, active lesson time, study materials and chats.

Additive only: no existing progress, session, quiz or evidence row is changed.
"""
import sqlalchemy as sa
from alembic import op

revision = "0015_learning_schedule"
down_revision = "0014_lesson_assignments"
branch_labels = depends_on = None


def upgrade():
    op.add_column("children", sa.Column("lesson_minutes", sa.Integer(), nullable=False, server_default="30"))
    op.add_column("children", sa.Column("start_week", sa.Integer(), nullable=True))
    op.add_column("lesson_sessions", sa.Column("active_seconds", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("lesson_sessions", sa.Column("last_heartbeat_at", sa.DateTime(), nullable=True))
    op.create_table(
        "study_schedule",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("child_id", sa.Integer(), sa.ForeignKey("children.id", ondelete="CASCADE"), nullable=False),
        sa.Column("subject_id", sa.Integer(), sa.ForeignKey("subjects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("weekday", sa.Integer(), nullable=False),
        sa.UniqueConstraint("child_id", "weekday", "subject_id", name="uq_study_schedule_slot"),
        sa.CheckConstraint("weekday >= 0 AND weekday <= 6", name="ck_study_schedule_weekday"),
    )
    op.create_index("ix_study_schedule_child_id", "study_schedule", ["child_id"])
    op.create_table(
        "lesson_materials",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("lesson_id", sa.Integer(), sa.ForeignKey("lessons.id", ondelete="CASCADE"), nullable=False),
        sa.Column("day_number", sa.Integer(), nullable=False),
        sa.Column("content", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("lesson_id", "day_number", name="uq_lesson_materials_day"),
    )
    op.create_table(
        "study_chats",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("child_id", sa.Integer(), sa.ForeignKey("children.id", ondelete="CASCADE"), nullable=False),
        sa.Column("lesson_id", sa.Integer(), sa.ForeignKey("lessons.id", ondelete="CASCADE"), nullable=False),
        sa.Column("day_number", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("messages", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("child_id", "lesson_id", "day_number", "kind", name="uq_study_chat"),
    )


def downgrade():
    bind = op.get_bind()
    for table in ("study_schedule", "study_chats"):
        if bind.execute(sa.text(f"SELECT COUNT(*) FROM {table}")).scalar_one():
            raise RuntimeError(f"Refusing downgrade: {table} holds family data that would be lost")
    op.drop_table("study_chats")
    op.drop_table("lesson_materials")
    op.drop_table("study_schedule")
    for column in ("last_heartbeat_at", "active_seconds"):
        with op.batch_alter_table("lesson_sessions") as batch:
            batch.drop_column(column)
    for column in ("start_week", "lesson_minutes"):
        with op.batch_alter_table("children") as batch:
            batch.drop_column(column)
