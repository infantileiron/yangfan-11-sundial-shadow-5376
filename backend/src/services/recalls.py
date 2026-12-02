import logging

from fastapi import HTTPException
from redis.exceptions import RedisError
from sqlalchemy import select

from src.config.settings import Session, redis
from src.constants.workflow import Stage
from src.models.dataset import Dataset
from src.models.recall import Recall
from src.models.review import Review
from src.models.run import Run
from src.schemas.resources import recall_view
from src.services.audit import record
from src.services.runs import WAKE_KEY

logger = logging.getLogger(__name__)

REMEASURE = "复测"


def withdrawn_trial_nos(db):
    """当前已撤回的全部测次号，拟合前据此剔除读数。"""
    return list(db.scalars(select(Recall.trial_no).order_by(Recall.created_at, Recall.id)))


def active_rows(rows, withdrawn_trials):
    """剔除撤回测次中的原测记录。

    - 撤回测次的「原测」读数一律不参与拟合，即使是撤回登记之后才晚到导入的版本；
    - 同测点号的「复测」记录不受影响，照常参与；
    - 没有测次号的历史读数无法归属到任何趟次，保持原样。
    """
    withdrawn = set(withdrawn_trials)
    if not withdrawn:
        return list(rows)
    return [
        row for row in rows
        if not (row.get("trial_no") in withdrawn and row.get("record_role") != REMEASURE)
    ]


def list_recalls():
    with Session() as db:
        items = db.scalars(select(Recall).order_by(Recall.created_at.desc(), Recall.id.desc()))
        return [recall_view(item) for item in items]


def _reset_for_refit(run, trial_no):
    run.withdrawn_trials = sorted({*(run.withdrawn_trials or []), trial_no})
    run.status = Stage.QUEUED.value
    run.result = None
    run.error = None
    run.artifact = None
    run.lease = None
    run.attempts = 0
    run.started_at = None
    run.finished_at = None


def withdraw(trial_no, reason, actor):
    """按测次撤回读数并驱动受影响计算单重新拟合。幂等：重复撤回返回首次登记。"""
    with Session.begin() as db:
        existing = db.scalar(select(Recall).where(Recall.trial_no == trial_no).with_for_update())
        if existing is not None:
            return recall_view(existing), False

        datasets = db.scalars(select(Dataset)).all()
        touched_datasets = [
            dataset for dataset in datasets
            if any(row.get("trial_no") == trial_no for row in dataset.rows)
        ]
        if not touched_datasets:
            raise HTTPException(404, "没有找到使用该测次号的读数，无法撤回。")

        requeued_runs = []
        for dataset in touched_datasets:
            runs = db.scalars(select(Run).where(Run.dataset_id == dataset.id).with_for_update()).all()
            for run in runs:
                has_decision = db.scalar(select(Review.id).where(Review.run_id == run.id)) is not None
                if has_decision:
                    # 已签发/暂缓的计算单与放样清单保留原样，不再重新拟合。
                    continue
                _reset_for_refit(run, trial_no)
                requeued_runs.append(run.id)
                record(db, actor, "run_recalled", run.id)

        entry = Recall(trial_no=trial_no, reason=reason, actor=actor, affected_runs=requeued_runs)
        db.add(entry)
        db.flush()
        record(db, actor, "recall_registered", entry.id)
        response = recall_view(entry)

    for run_id in requeued_runs:
        try:
            with redis.pipeline() as commands:
                commands.lpush(WAKE_KEY, run_id)
                commands.ltrim(WAKE_KEY, 0, 99)
                commands.execute()
        except RedisError:
            logger.warning("Redis wake signal failed for recalled run %s. Worker will poll the database.", run_id)
    return response, True
