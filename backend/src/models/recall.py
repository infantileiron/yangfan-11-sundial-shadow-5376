from datetime import datetime

from sqlalchemy import JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from src.models.base import Base, new_id, utcnow


class Recall(Base):
    """按测次（夹具趟次）撤回读数的登记记录。

    同一测次号仅允许登记一次，重复撤回直接返回既有记录，保证中断重试不重复登记。
    """

    __tablename__ = "recalls"
    __table_args__ = (UniqueConstraint("trial_no", name="one_recall_per_trial"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    trial_no: Mapped[str] = mapped_column(String(120), index=True)
    reason: Mapped[str] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(String(160))
    affected_runs: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(default=utcnow)
