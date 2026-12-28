from __future__ import annotations

from datetime import datetime, timedelta, timezone

from screenpulse.db import Database


def test_schedule_crud_and_next_run(tmp_path):
    db = Database(tmp_path / "test.db")
    sched = db.create_schedule(
        name="gpu-watch",
        trigger_type="interval",
        trigger_value="300",
        target_type="window",
        target_value="Ghostty",
        hd_mode=True,
        only_if_changed=True,
        stall_after_ticks=3,
    )
    assert sched.name == "gpu-watch"
    assert sched.hd_mode is True
    assert sched.compute_next_run_at() is not None

    fetched = db.get_schedule("gpu-watch")
    assert fetched is not None
    assert fetched.id == sched.id

    updated = db.update_schedule(sched.id, enabled=False, unchanged_streak=2)
    assert updated is not None
    assert updated.enabled is False
    assert updated.unchanged_streak == 2
    assert updated.compute_next_run_at() is None

    assert db.delete_schedule("gpu-watch") is True
    assert db.get_schedule(sched.id) is None


def test_capture_pruning_removes_old_files(tmp_path):
    db = Database(tmp_path / "test.db")
    files = []
    for i in range(5):
        img_file = tmp_path / f"cap_{i}.png"
        img_file.write_bytes(b"png-bytes")
        files.append(img_file)
        db.create_capture(
            source="cli",
            target_type="display",
            target_value="1",
            file_path=str(img_file),
            width=100,
            height=100,
            file_size_bytes=9,
            delivery_status="sent",
        )

    assert db.count_captures() == 5
    removed = db.prune_captures(max_captures=2, max_days=30)
    assert removed == 3
    assert db.count_captures() == 2

    remaining_files = [f for f in files if f.exists()]
    assert len(remaining_files) == 2

    # Also test expired schedule next_run_at returns None
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    exp_sched = db.create_schedule(
        name="expired-job",
        trigger_type="interval",
        trigger_value="60",
        expires_at=past,
    )
    assert exp_sched.compute_next_run_at() is None
