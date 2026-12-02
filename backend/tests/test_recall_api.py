from fastapi.testclient import TestClient

from src.business.profile import PROFILE
from src.main import app
from src.models.run import Run
from src.services.executor import claim, execute
from src.utils.csv_data import render_csv
from tests.factories import dataset_rows, fixed_dataset_rows

PASSWORD = "pw-2026-demo"


def _client(db_env):
    return TestClient(app)


def _token(client, role):
    resp = client.post("/api/auth/login", json={"email": f"{role}@demo.local", "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return resp.json()["token"]


def _auth(role):
    def header(client):
        return {"Authorization": f"Bearer {_token(client, role)}"}
    return header


def _drain():
    while True:
        job = claim()
        if job is None:
            return
        execute(job)


def test_api_full_recall_flow_resets_run_and_is_idempotent(db_env):
    client = _client(db_env)
    headers = _auth("analyst")(client)
    csv_text = render_csv(fixed_dataset_rows(), [c["key"] for c in PROFILE["columns"]])
    imported = client.post("/api/datasets", json={"name": "含复测批", "csv": csv_text}, headers=headers)
    assert imported.status_code == 200, imported.text
    dataset_id = imported.json()["id"]

    queued = client.post("/api/runs", json={
        "dataset_id": dataset_id, "label": "校订单", "parameter": 2.5,
    }, headers=headers)
    assert queued.status_code == 202
    run_id = queued.json()["id"]
    _drain()
    detail = client.get(f"/api/runs/{run_id}", headers=headers).json()
    assert detail["status"] == "succeeded"

    recall = client.post("/api/recalls", json={
        "trial_no": "T-WRONG", "reason": "用错夹具，整趟读数作废",
    }, headers=headers)
    assert recall.status_code == 201, recall.text
    body = recall.json()
    assert body["created"] is True and body["trial_no"] == "T-WRONG"
    assert run_id in body["affected_runs"]

    detail = client.get(f"/api/runs/{run_id}", headers=headers).json()
    assert detail["status"] == "queued" and detail["withdrawn_trials"] == ["T-WRONG"]

    # 中断后重试同一撤回：不重复登记
    retry = client.post("/api/recalls", json={
        "trial_no": "T-WRONG", "reason": "重试",
    }, headers=headers)
    assert retry.status_code == 200 and retry.json()["created"] is False
    assert retry.json()["id"] == body["id"]

    listing = client.get("/api/recalls", headers=headers).json()
    assert len(listing) == 1 and listing[0]["trial_no"] == "T-WRONG"

    # 复测数据支撑覆盖，重新拟合成功
    _drain()
    detail = client.get(f"/api/runs/{run_id}", headers=headers).json()
    assert detail["status"] == "succeeded" and detail["result"]["rows"]

    audit = client.get("/api/audit", headers=headers).json()
    actions = {event["action"] for event in audit}
    assert "recall_registered" in actions and "run_recalled" in actions


def test_api_legacy_csv_without_trial_columns_still_supported(db_env):
    client = _client(db_env)
    headers = _auth("analyst")(client)
    legacy_keys = ["sample_id", "split", "minute", "azimuth_deg", "pitch_deg", "reference_deg"]
    csv_text = render_csv(dataset_rows(), legacy_keys)
    resp = client.post("/api/datasets", json={"name": "历史无测次号批", "csv": csv_text}, headers=headers)
    assert resp.status_code == 200, resp.text
    dataset_id = resp.json()["id"]
    run_id = client.post("/api/runs", json={
        "dataset_id": dataset_id, "label": "旧口径单", "parameter": 2.5,
    }, headers=headers).json()["id"]
    _drain()
    assert client.get(f"/api/runs/{run_id}", headers=headers).json()["status"] == "succeeded"

    # 历史数据没有测次号，撤回一个不存在的趟次要明确拒绝
    missing = client.post("/api/recalls", json={"trial_no": "T-GHOST", "reason": "查无此趟"}, headers=headers)
    assert missing.status_code == 404


def test_api_recall_requires_analyst_role(db_env):
    client = _client(db_env)
    viewer_headers = _auth("viewer")(client)
    resp = client.post("/api/recalls", json={"trial_no": "T-WRONG", "reason": "无权限尝试"},
                       headers=viewer_headers)
    assert resp.status_code == 403
    assert client.post("/api/recalls", json={"trial_no": "T-WRONG", "reason": "未登录"}).status_code == 401


def test_api_withdrawn_only_trial_fails_with_hold_message(db_env):
    client = _client(db_env)
    headers = _auth("analyst")(client)
    csv_text = render_csv(dataset_rows(trial_no="T-WRONG"), [c["key"] for c in PROFILE["columns"]])
    dataset_id = client.post("/api/datasets", json={"name": "单趟批", "csv": csv_text},
                             headers=headers).json()["id"]
    run_id = client.post("/api/runs", json={
        "dataset_id": dataset_id, "label": "单趟单", "parameter": 2.5,
    }, headers=headers).json()["id"]
    _drain()
    client.post("/api/recalls", json={"trial_no": "T-WRONG", "reason": "夹具错误"}, headers=headers)
    _drain()
    detail = client.get(f"/api/runs/{run_id}", headers=headers).json()
    assert detail["status"] == "failed"
    assert "暂缓放样" in detail["error"]
