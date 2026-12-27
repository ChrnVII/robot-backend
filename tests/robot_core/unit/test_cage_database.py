"""Use the isolated pytest PostgreSQL instance, never production data."""
import json
import os

import numpy as np
from sqlalchemy import create_engine

from app.robot_core.inspection.cage_evidence import CageEvidenceWriter, recover_registrations
from app.robot_core.inspection.group_evidence import GroupSaveSettings
from app.robot_core.storage import PlatformStore
from app.robot_core.storage.seed import seed_prototype
from app.services import inspection_report


def test_cage_registration_replay_and_revision(tmp_path, monkeypatch):
    url = os.environ["ROBOT_TEST_DATABASE_URL"]
    with PlatformStore(url) as store:
        seed_prototype(store)
        with store.connect() as db:
            cages = db.execute("""SELECT * FROM cages WHERE row_no=1 AND layer_no=1
                                  ORDER BY coop_id,column_no LIMIT 2""").fetchall()
        cam = "cam01"
        task = tmp_path / "test"
        task.mkdir()
        view = dict(verified=True, coop_id=cages[0]["coop_id"], row_no=1, columns={"128": 1, "129": 2})
        manifest = dict(taskRunId="run-db", profile=dict(calibrationId="v1", calibration={cam: view}))
        (task / "task.json").write_text(json.dumps(manifest))
        writer = CageEvidenceWriter(task, [cam, "cam05"], GroupSaveSettings(min_free_mb=0),
            group_rules={cam: [cam, "cam05"]}, task_run_id="run-db",
            persist=store.persist_inference_result)
        for key in (cam, "cam05"):
            writer.observe(key, np.zeros((64, 96, 3), np.uint8), {}, 11)
        writer.record_hit(cam, [dict(label="dead-bottom", confidence=.91, bbox_xyxy=[30, 20, 66, 55])],
            dict(number=128, passageId=1, calibrationId="v1",
                 locationQuery=dict(coop_id=view["coop_id"], row_no=1, column_no=1)))
        event_id, = writer.flush_all()
        assert writer.stats["imagesRegisterErrors"] == 0
        assert recover_registrations(tmp_path, store.persist_inference_result) == 0
        engine = create_engine(url)
        monkeypatch.setattr(inspection_report, "get_location_engine", lambda: engine)
        try:
            result = inspection_report.build_report(task)
            assert result["events"][0]["cageId"] == cages[0]["cage_id"]
            saved = inspection_report.correct_and_report(task, event_id, "129", 0)
            assert saved["event"]["cageId"] == cages[1]["cage_id"]
            with store.connect() as db:
                assert db.execute("SELECT count(*) AS n FROM media_assets WHERE cage_id=? AND task_run_id=?",
                                  (cages[1]["cage_id"], "run-db")).fetchone()["n"] == 3
                assert db.execute("SELECT count(*) AS n FROM v_inference_run_results WHERE task_run_id=?",
                                  ("run-db",)).fetchone()["n"] == 1
            assert not inspection_report.correct_and_report(task, event_id, "", 1)["event"]["cageId"]
        finally:
            engine.dispose()
