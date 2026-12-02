import pytest
from sqlalchemy import select

from src.constants.workflow import Decision, Stage
from src.models.recall import Recall
from src.models.review import Review
from src.models.run import Run
from src.services import recalls, reviews, runs
from src.services.datasets import save_in
from src.services.executor import claim, execute
from tests.factories import dataset_rows, fixed_dataset_rows, remeasure_rows

ANALYST = "analyst@demo.local"
REVIEWER = "reviewer@demo.local"


def _dataset(db_env, rows, name):
    Session, _ = db_env
    with Session.begin() as db:
        item, _ = save_in(db, name, rows, ANALYST, audit=False)
        return item.id


def _run_id(db_env, dataset_id, label="校订单"):
    class Body:
        parameter = 2.5
    Body.dataset_id = dataset_id
    Body.label = label
    return runs.submit(Body, ANALYST)["id"]


def _drain(db_env):
    """把队列里的任务全部跑到终态。"""
    while True:
        job = claim()
        if job is None:
            return
        execute(job)


def _succeeded_run(db_env, dataset_id):
    run_id = _run_id(db_env, dataset_id)
    _drain(db_env)
    Session, _ = db_env
    with Session() as db:
        run = db.get(Run, run_id)
        assert run.status == Stage.SUCCEEDED.value, run.error
    return run_id


def test_active_rows_excludes_withdrawn_original_keeps_remeasure(db_env):
    rows = dataset_rows(trial_no="T-WRONG", role="原测")
    cal_ids = [r["sample_id"] for r in rows if r["split"] == "标定"]
    # 新数据版本：同测点号的复测照收，晚到的原测（同测次）仍剔除
    new_version = remeasure_rows(cal_ids[:12], "标定", "T-FIX") + [
        dict(r) for r in rows if r["split"] != "标定"
    ]
    late_original = dict(rows[0])  # 仍是 T-WRONG / 原测，撤回后才导入
    new_version.append(late_original)

    filtered = recalls.active_rows(new_version, ["T-WRONG"])
    assert all(not (r.get("trial_no") == "T-WRONG" and r.get("record_role") == "原测") for r in filtered)
    assert any(r["record_role"] == "复测" and r["sample_id"] == cal_ids[0] for r in filtered)
    assert late_original not in filtered


def test_withdraw_requeues_affected_runs_and_skips_unrelated(db_env):
    bad_id = _dataset(db_env, dataset_rows(trial_no="T-WRONG"), "错夹具批")
    ok_id = _dataset(db_env, dataset_rows(trial_no="T-OK"), "正常批")
    bad_run = _succeeded_run(db_env, bad_id)
    ok_run = _succeeded_run(db_env, ok_id)

    view, created = recalls.withdraw("T-WRONG", "用错夹具，整趟作废", ANALYST)
    assert created is True
    Session, _ = db_env
    with Session() as db:
        assert db.get(Run, bad_run).status == Stage.QUEUED.value
        assert db.get(Run, bad_run).withdrawn_trials == ["T-WRONG"]
        assert db.get(Run, ok_run).status == Stage.SUCCEEDED.value  # 无关单照常


def test_withdraw_idempotent_retry_does_not_duplicate(db_env):
    dataset_id = _dataset(db_env, dataset_rows(trial_no="T-WRONG"), "批")
    _succeeded_run(db_env, dataset_id)

    first, created1 = recalls.withdraw("T-WRONG", "原因", ANALYST)
    second, created2 = recalls.withdraw("T-WRONG", "中断后重试", ANALYST)
    Session, _ = db_env
    with Session() as db:
        assert db.scalar(select(Recall).where(Recall.trial_no == "T-WRONG")).id == first["id"]
        assert created1 is True and created2 is False
        assert first["id"] == second["id"]
        assert db.scalar(select(Recall).where(Recall.trial_no == "T-WRONG")) is not None


def test_unknown_trial_is_rejected(db_env):
    _dataset(db_env, dataset_rows(trial_no="T-WRONG"), "批")
    with pytest.raises(Exception) as exc:
        recalls.withdraw("T-GHOST", "不存在的测次", ANALYST)
    assert getattr(exc.value, "status_code", None) == 404


def test_refit_after_withdraw_uses_clean_data_and_succeeds(db_env):
    # 数据集里同一测点含错趟原测 + 新趟复测；撤回后复测支撑覆盖，可重新拟合成功
    dataset_id = _dataset(db_env, fixed_dataset_rows(), "含复测的批")
    run_id = _succeeded_run(db_env, dataset_id)

    recalls.withdraw("T-WRONG", "夹具错误", ANALYST)
    _drain(db_env)
    Session, _ = db_env
    with Session() as db:
        run = db.get(Run, run_id)
        assert run.status == Stage.SUCCEEDED.value
        assert run.withdrawn_trials == ["T-WRONG"]
        assert run.result and run.result["rows"]


def test_insufficient_coverage_after_withdraw_holds_layout(db_env):
    # 唯一测次撤回后标定点不足，重新拟合失败并提示暂缓放样，且不能签发
    dataset_id = _dataset(db_env, dataset_rows(trial_no="T-WRONG"), "单趟批")
    run_id = _succeeded_run(db_env, dataset_id)
    recalls.withdraw("T-WRONG", "夹具错误", ANALYST)
    _drain(db_env)
    Session, _ = db_env
    with Session() as db:
        run = db.get(Run, run_id)
        assert run.status == Stage.FAILED.value
        assert "暂缓放样" in (run.error or "")
        assert run.result is None and run.artifact is None

    class ReviewBody:
        decision = Decision.APPROVE
        samples = ["YC-P01"]
        note = "尝试签发应被拒绝"
    with pytest.raises(Exception) as exc:
        reviews.sign(run_id, ReviewBody, REVIEWER)
    assert getattr(exc.value, "status_code", None) == 409


def test_approved_run_and_handoff_remain_untouched(db_env):
    dataset_id = _dataset(db_env, dataset_rows(trial_no="T-WRONG"), "批")
    run_id = _succeeded_run(db_env, dataset_id)
    Session, _ = db_env
    with Session() as db:
        sample_ids = [r["sample_id"] for r in db.get(Run, run_id).result["rows"]]

    class Approve:
        decision = Decision.APPROVE
        samples = sample_ids
        note = "同意签发放样清单"
    reviews.sign(run_id, Approve, REVIEWER)

    recalls.withdraw("T-WRONG", "事后发现夹具错误", ANALYST)
    with Session() as db:
        run = db.get(Run, run_id)
        review = db.scalar(select(Review).where(Review.run_id == run_id))
        assert run.status == Stage.SUCCEEDED.value  # 已签发单保留原样
        assert review is not None and review.decision == Decision.APPROVE.value
        assert run.result and run.artifact  # 交接产物仍在
        assert run.withdrawn_trials == []


def test_queued_and_running_runs_are_reset_for_refit(db_env):
    dataset_id = _dataset(db_env, fixed_dataset_rows(), "批")
    queued_run = _run_id(db_env, dataset_id, "排队中")
    running_run = _run_id(db_env, dataset_id, "运行中")
    job = claim()  # 领取一个，置为 running（不执行完成）
    assert job is not None
    claimed_id = job[0]

    recalls.withdraw("T-WRONG", "夹具错误", ANALYST)
    Session, _ = db_env
    with Session() as db:
        for rid in (queued_run, running_run, claimed_id):
            run = db.get(Run, rid)
            assert run.status == Stage.QUEUED.value
            assert run.lease is None and run.attempts == 0 and run.result is None
    _drain(db_env)  # 两个单都能重新跑完
    with Session() as db:
        assert db.get(Run, queued_run).status == Stage.SUCCEEDED.value
        assert db.get(Run, running_run).status == Stage.SUCCEEDED.value


def test_late_original_never_enters_fit_even_in_new_dataset(db_env):
    # 先撤回，再导入包含该测次原测的新版本：拟合时自动剔除
    dataset_id = _dataset(db_env, dataset_rows(trial_no="T-WRONG"), "旧批")
    _succeeded_run(db_env, dataset_id)
    recalls.withdraw("T-WRONG", "夹具错误", ANALYST)

    late_rows = dataset_rows(trial_no="T-WRONG", role="原测")  # 撤回后晚到的同趟原测
    new_id = _dataset(db_env, late_rows, "晚到版本")
    run_id = _run_id(db_env, new_id, "晚到单")
    _drain(db_env)
    Session, _ = db_env
    with Session() as db:
        run = db.get(Run, run_id)
        assert run.status == Stage.FAILED.value  # 原测全剔除 → 无标定数据
        assert "暂缓放样" in (run.error or "")
