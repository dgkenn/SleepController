"""Apple Health's full export: stages from every source, and the biometrics around sleep only."""
import zipfile

import pytest

from app import apple_export

XML = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE HealthData [ <!ELEMENT HealthData ANY> ]>
<HealthData locale="en_US">
 <ExportDate value="2026-12-01 09:00:00 -0500"/>
 <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="Someone's Apple Watch" startDate="2026-11-20 23:30:00 -0500" endDate="2026-11-21 00:10:00 -0500" value="HKCategoryValueSleepAnalysisAsleepCore"/>
 <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="Someone's Apple Watch" startDate="2026-11-21 00:10:00 -0500" endDate="2026-11-21 00:50:00 -0500" value="HKCategoryValueSleepAnalysisAsleepDeep"/>
 <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="AutoSleep" startDate="2026-11-20 23:35:00 -0500" endDate="2026-11-21 00:45:00 -0500" value="HKCategoryValueSleepAnalysisAsleepUnspecified"/>
 <Record type="HKCategoryTypeIdentifierSleepAnalysis" sourceName="Someone's iPhone" startDate="2026-11-20 23:00:00 -0500" endDate="2026-11-21 07:00:00 -0500" value="HKCategoryValueSleepAnalysisInBed"/>
 <Record type="HKQuantityTypeIdentifierHeartRate" sourceName="Someone's Apple Watch" unit="count/min" startDate="2026-11-21 00:20:00 -0500" endDate="2026-11-21 00:20:00 -0500" value="58"/>
 <Record type="HKQuantityTypeIdentifierHeartRate" sourceName="Someone's Apple Watch" unit="count/min" startDate="2026-11-21 15:00:00 -0500" endDate="2026-11-21 15:00:00 -0500" value="95"/>
 <Record type="HKQuantityTypeIdentifierOxygenSaturation" sourceName="Someone's Apple Watch" unit="%" startDate="2026-11-21 00:30:00 -0500" endDate="2026-11-21 00:30:00 -0500" value="0.97"/>
 <Record type="HKQuantityTypeIdentifierRestingHeartRate" sourceName="Someone's Apple Watch" unit="count/min" startDate="2026-11-21 12:00:00 -0500" endDate="2026-11-21 12:00:00 -0500" value="55"/>
 <Record type="HKQuantityTypeIdentifierStepCount" sourceName="Someone's iPhone" unit="count" startDate="2026-11-21 00:20:00 -0500" endDate="2026-11-21 00:21:00 -0500" value="12"/>
 <Workout workoutActivityType="HKWorkoutActivityTypeRunning" duration="30"/>
</HealthData>
"""


@pytest.fixture()
def conn(tmp_path):
    from app import db as app_db
    c = app_db.connect(str(tmp_path / "ax.db"))
    yield c
    c.close()


def _zip(tmp_path):
    p = tmp_path / "export.zip"
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("apple_health_export/export.xml", XML)
        z.writestr("apple_health_export/export_cda.xml", "<x/>")
    return str(p)


def test_the_export_is_imported_with_every_stage_source_and_only_night_biometrics(conn, tmp_path):
    path = _zip(tmp_path)
    assert apple_export.is_apple_export(path)
    st = apple_export.import_export(conn, path, consensus=False)
    assert st["state"] == "done" and st["sleep_segments"] == 4 and st["nights"] == 1
    srcs = {r[0] for r in conn.execute("SELECT DISTINCT source FROM health_sleep")}
    assert srcs == {"Someone's Apple Watch", "AutoSleep", "Someone's iPhone"}
    stages = sorted(r[0] for r in conn.execute("SELECT stage FROM health_sleep"))
    assert stages == ["asleep", "core", "deep", "in_bed"]
    hr = [r[0] for r in conn.execute("SELECT value FROM apple_health WHERE metric='heart_rate'")]
    assert hr == [58.0]                                  # the afternoon reading is not sleep data
    spo2 = conn.execute("SELECT value FROM apple_health WHERE metric='blood_oxygen_saturation'").fetchone()[0]
    assert spo2 == 97.0
    assert conn.execute("SELECT COUNT(*) FROM apple_health WHERE metric='resting_heart_rate'").fetchone()[0] == 1
    assert "step_count" not in st["points"]
    # importing the same export again changes nothing
    apple_export.import_export(conn, path, consensus=False)
    assert conn.execute("SELECT COUNT(*) FROM health_sleep").fetchone()[0] == 4
    assert apple_export.status(conn)["state"] == "done"


def test_the_upload_endpoint_takes_the_zip_and_refuses_anything_else(auth_client, tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(apple_export, "import_in_background", lambda get_conn, p: started.append(p))
    data = open(_zip(tmp_path), "rb").read()
    r = auth_client.post("/apple/export", content=data, headers={"Content-Type": "application/zip"})
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "importing" and len(started) == 1
    # a second upload in the same second has its own file (they shared one, and one lost it)
    for _ in range(3):
        auth_client.post("/apple/export", content=data, headers={"Content-Type": "application/zip"})
    assert len(set(started)) == 4
    import os
    for p in started:
        os.remove(p)
    bad = auth_client.post("/apple/export", content=b"hello", headers={"Content-Type": "application/zip"})
    assert bad.status_code == 400


def test_wrist_temperature_is_stored_in_celsius_from_either_route(conn, tmp_path):
    import zipfile as _zf
    from app import apple_health
    xml = XML.replace("</HealthData>",
        ' <Record type="HKQuantityTypeIdentifierAppleSleepingWristTemperature" sourceName="W" '
        'unit="degF" startDate="2026-11-21 00:30:00 -0500" endDate="2026-11-21 06:30:00 -0500" '
        'value="95.9"/>\n</HealthData>')
    p = tmp_path / "e2.zip"
    with _zf.ZipFile(p, "w") as z:
        z.writestr("apple_health_export/export.xml", xml)
    apple_export.import_export(conn, str(p), consensus=False)
    v = conn.execute("SELECT value FROM apple_health WHERE metric='apple_sleeping_wrist_temperature'").fetchone()[0]
    assert abs(v - 35.5) < 0.05
    assert apple_health.celsius(35.4, "degC") == 35.4 and abs(apple_health.celsius(96.0, None) - 35.556) < 0.01
