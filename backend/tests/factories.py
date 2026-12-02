"""构造满足覆盖要求（4 时段 × 4 象限）的测试读数。"""
from src.business.demo import sample as _sample


def _grid(prefix, split, trial_no, role, per_cell=3, reference_offset=1.2):
    rows = []
    idx = 1
    for time_band in range(4):  # 每段 6 小时
        for quadrant in range(4):
            for _ in range(per_cell):
                minute = time_band * 360 + quadrant * 17 + (idx % 5) * 7
                azimuth = quadrant * 90 + (idx * 13) % 80 + 1
                pitch = ((idx % 5) - 2) * 2
                reference = None if split == "待放样" else round((azimuth + reference_offset) % 360, 3)
                rows.append(_sample(
                    f"YC-{prefix}{idx:03}", split, minute, round(azimuth, 2), pitch, reference,
                    trial_no=trial_no, record_role=role,
                ))
                idx += 1
    return rows


def dataset_rows(trial_no="T-WRONG", role="原测", per_cell=3, include_pending=True):
    """单个测次的完整数据集：标定 48 + 留出 16（默认），可选待放样点。"""
    rows = _grid("C", "标定", trial_no, role, per_cell=per_cell)
    rows += _grid("H", "留出", trial_no, role, per_cell=max(1, per_cell - 2))
    if include_pending:
        for i, (minute, azimuth, pitch) in enumerate(
            [(1439, 359.8, 0), (1, 359.8, 0), (720, 180.0, -4), (360, 85.0, 2)], start=1
        ):
            rows.append(_sample(f"YC-P{i:02}", "待放样", minute, azimuth, pitch, None,
                                trial_no=trial_no, record_role=role))
    return rows


def remeasure_rows(original_sample_ids, split, trial_no, reference_offset=1.1):
    """复测版本：复用同测点号，记录类别为复测。"""
    out = []
    for i, sid in enumerate(original_sample_ids, start=1):
        time_band = (i - 1) % 4
        quadrant = (i - 1) % 4
        minute = time_band * 360 + 30 + (i % 4) * 10
        azimuth = quadrant * 90 + 20 + (i * 7) % 50
        pitch = ((i % 3) - 1) * 2
        out.append(_sample(
            sid, split, minute, round(azimuth, 2), pitch,
            round((azimuth + reference_offset) % 360, 3),
            trial_no=trial_no, record_role="复测",
        ))
    return out


def pending_rows(trial_no, role="原测"):
    return [
        _sample(f"YC-P{i:02}", "待放样", minute, azimuth, pitch, None,
                trial_no=trial_no, record_role=role)
        for i, (minute, azimuth, pitch) in enumerate(
            [(1439, 359.8, 0), (1, 359.8, 0), (720, 180.0, -4), (360, 85.0, 2)], start=1
        )
    ]


def fixed_dataset_rows(wrong_trial="T-WRONG", fixed_trial="T-FIX"):
    """错趟原测 + 同点复测（新趟次）+ 新趟次待放样点：撤回错趟后仍满足覆盖。"""
    rows = dataset_rows(trial_no=wrong_trial, role="原测", include_pending=False)
    cal_ids = [r["sample_id"] for r in rows if r["split"] == "标定"]
    hold_ids = [r["sample_id"] for r in rows if r["split"] == "留出"]
    rows += remeasure_rows(cal_ids, "标定", fixed_trial)
    rows += remeasure_rows(hold_ids, "留出", fixed_trial)
    rows += pending_rows(fixed_trial, role="复测")
    return rows
