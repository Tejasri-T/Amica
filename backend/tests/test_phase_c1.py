"""
Phase C1 Verification Tests
Tests task dependencies, DFS cycle rejection, blocked completion + force override,
idempotent completion, anchored local-TZ recurrence (including month-end clamping),
non-blocking structured overlap warnings, daily snapshot formatting, and idempotent migrations.
"""

from __future__ import annotations

import json
import os
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

SERVER_DIR = Path(__file__).resolve().parents[1] / "server"
sys.path.insert(0, str(SERVER_DIR))

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

import database  # noqa: E402
import task_tools  # noqa: E402


def _extract_json(tool_output: str) -> dict:
    """Parse the JSON payload following the header line in task tool outputs."""
    return json.loads(tool_output.split("\n", 1)[1])


class PhaseC1TestBase(unittest.TestCase):
    """Set up a fresh in-memory SQLite engine for each test case."""

    def setUp(self) -> None:
        self.test_engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        self.TestSession = sessionmaker(
            bind=self.test_engine,
            autocommit=False,
            autoflush=False,
        )
        self.orig_engine = database.engine
        self.orig_session_local = database.SessionLocal
        database.engine = self.test_engine
        database.SessionLocal = self.TestSession
        database.Base.metadata.create_all(bind=self.test_engine)

    def tearDown(self) -> None:
        database.Base.metadata.drop_all(bind=self.test_engine)
        self.test_engine.dispose()
        database.engine = self.orig_engine
        database.SessionLocal = self.orig_session_local


class TestDependenciesAndCycleDetection(PhaseC1TestBase):
    def test_multi_parent_diamond_dag_and_dfs_cycle_rejection(self) -> None:
        root, _ = database.create_task_record(title="Root Spec")
        p1, _ = database.create_task_record(
            title="Backend API", depends_on_ids=[root["id"]]
        )
        p2, _ = database.create_task_record(
            title="Frontend UI", depends_on_ids=[root["id"]]
        )
        # Multi-parent diamond DAG (Child -> [p1, p2], both -> Root) must succeed
        res_child = task_tools.add_task.invoke(
            {
                "title": "Integration Launch",
                "depends_on_ids": [p1["id"], p2["id"]],
            }
        )
        self.assertIn("Task added successfully", res_child)
        child_payload = _extract_json(res_child)
        self.assertEqual(
            set(child_payload["task"]["depends_on_ids"]),
            {p1["id"], p2["id"]},
        )

        # Direct 2-node cycle: Root -> p1 while p1 -> Root (A -> B -> A) must be rejected
        res_cycle_2 = task_tools.update_task.invoke(
            {
                "task_id": root["id"],
                "depends_on_ids": [p1["id"]],
            }
        )
        self.assertIn("Circular dependency detected", res_cycle_2)

        # 3-node cycle: Root -> Child -> p1 -> Root (A -> B -> C -> A) must be rejected
        res_cycle_3 = task_tools.update_task.invoke(
            {
                "task_id": root["id"],
                "depends_on_ids": [child_payload["task"]["id"]],
            }
        )
        self.assertIn("Circular dependency detected", res_cycle_3)

        # Self-dependency must be rejected both by DFS and DB CheckConstraint
        res_self = task_tools.update_task.invoke(
            {
                "task_id": root["id"],
                "depends_on_ids": [root["id"]],
            }
        )
        self.assertIn("Circular dependency detected", res_self)

        # Verify Root still has no dependencies persisted after rejected updates
        tasks_by_id = {t["id"]: t for t in database.list_task_records()}
        self.assertEqual(tasks_by_id[root["id"]]["depends_on_ids"], [])

    def test_db_check_constraint_prevents_self_dependency(self) -> None:
        task, _ = database.create_task_record(title="Solo")
        tid = database.parse_uuid(task["id"])
        with self.assertRaises(IntegrityError):
            with database.get_db_session() as session:
                session.add(
                    database.TaskDependency(task_id=tid, depends_on_task_id=tid)
                )


class TestBlockedCompletionAndForceOverride(PhaseC1TestBase):
    def test_blocked_completion_and_force_override(self) -> None:
        parent_a, _ = database.create_task_record(title="Buy Ingredients")
        parent_b, _ = database.create_task_record(title="Preheat Oven")
        child, _ = database.create_task_record(
            title="Bake Cake",
            depends_on_ids=[parent_a["id"], parent_b["id"]],
        )

        # Complete only one parent -> child must still be blocked
        task_tools.complete_task.invoke({"task_id": parent_a["id"]})
        blocked_res = task_tools.complete_task.invoke({"task_id": child["id"]})
        self.assertIn("cannot be completed", blocked_res)
        self.assertIn("Preheat Oven", blocked_res)
        self.assertIn("force=True", blocked_res)

        tasks_by_id = {t["id"]: t for t in database.list_task_records()}
        self.assertEqual(tasks_by_id[child["id"]]["status"], "pending")

        # Override with force=True succeeds
        forced_res = task_tools.complete_task.invoke(
            {"task_id": child["id"], "force": True}
        )
        self.assertIn("marked as completed", forced_res)
        tasks_by_id = {t["id"]: t for t in database.list_task_records()}
        self.assertEqual(tasks_by_id[child["id"]]["status"], "completed")


class TestIdempotentAnchoredRecurrence(PhaseC1TestBase):
    def test_complete_task_idempotent_no_duplicate_spawn(self) -> None:
        t, _ = database.create_task_record(
            title="Daily Standup",
            due_date="2026-12-04",
            due_time="09:30",
            recurrence="daily",
        )
        fixed_now = datetime(2026, 12, 4, 4, 30, tzinfo=timezone.utc)  # 10:00 IST

        with patch("database.datetime") as mock_dt:
            mock_dt.now.return_value = fixed_now
            mock_dt.combine.side_effect = datetime.combine
            mock_dt.strptime.side_effect = datetime.strptime

            first = task_tools.complete_task.invoke({"task_id": t["id"]})
            second = task_tools.complete_task.invoke({"task_id": t["id"]})

        self.assertIn("Next recurring occurrence scheduled", first)
        self.assertIn("already completed", second)

        all_tasks = database.list_task_records()
        self.assertEqual(len(all_tasks), 2)
        spawned = [item for item in all_tasks if item["id"] != t["id"]][0]
        self.assertEqual(spawned["spawned_from_task_id"], t["id"])
        self.assertEqual(spawned["due_date"], "2026-12-05")
        self.assertEqual(spawned["due_time"], "09:30:00")
        self.assertEqual(spawned["status"], "pending")

    def test_anchored_weekly_overdue_stays_on_original_weekday_and_time(self) -> None:
        # Original schedule: Monday 2026-11-23 at 07:00 IST
        t, _ = database.create_task_record(
            title="Monday 7AM Run",
            due_date="2026-11-23",
            due_time="07:00",
            recurrence="weekly",
        )
        # Completed late on Wednesday 2026-12-02 at 10:00 IST (04:30 UTC)
        wed_ist_in_utc = datetime(2026, 12, 2, 4, 30, tzinfo=timezone.utc)

        result, code = database.complete_task_record(
            t["id"], tz_name="Asia/Kolkata", now_utc=wed_ist_in_utc
        )
        self.assertEqual(code, "ok")
        spawned = result["spawned_task"]
        # Must skip 2026-11-30 (past) and anchor to Monday 2026-12-07 at 07:00
        self.assertEqual(spawned["due_date"], "2026-12-07")
        self.assertEqual(spawned["due_time"], "07:00:00")
        self.assertEqual(spawned["spawned_from_task_id"], t["id"])

    def test_monthly_month_end_clamping_jan31_feb28_mar28(self) -> None:
        t1, _ = database.create_task_record(
            title="Month-End Report",
            due_date="2026-01-31",
            due_time="18:00",
            recurrence="monthly",
        )
        jan31_utc = datetime(2026, 1, 31, 13, 0, tzinfo=timezone.utc)  # 18:30 IST
        res1, code1 = database.complete_task_record(
            t1["id"], tz_name="Asia/Kolkata", now_utc=jan31_utc
        )
        self.assertEqual(code1, "ok")
        t2 = res1["spawned_task"]
        self.assertEqual(t2["due_date"], "2026-02-28")
        self.assertEqual(t2["due_time"], "18:00:00")
        self.assertEqual(t2["spawned_from_task_id"], t1["id"])

        feb28_utc = datetime(2026, 2, 28, 13, 0, tzinfo=timezone.utc)  # 18:30 IST
        res2, code2 = database.complete_task_record(
            t2["id"], tz_name="Asia/Kolkata", now_utc=feb28_utc
        )
        self.assertEqual(code2, "ok")
        t3 = res2["spawned_task"]
        self.assertEqual(t3["due_date"], "2026-03-28")
        self.assertEqual(t3["due_time"], "18:00:00")
        self.assertEqual(t3["spawned_from_task_id"], t2["id"])


class TestOverlapWarningsAndDailySnapshot(PhaseC1TestBase):
    def test_structured_overlap_warning_does_not_block_creation(self) -> None:
        res_clear = task_tools.add_task.invoke(
            {
                "title": "Study Session",
                "due_date": "2026-12-06",
                "due_time": "10:00",
                "duration_minutes": 90,
            }
        )
        clear_payload = _extract_json(res_clear)
        self.assertEqual(
            clear_payload["overlap_warning"],
            {"has_conflict": False, "conflicts": [], "severity": "none"},
        )

        # Intentional overlap: Laundry during Study Session
        res_overlap = task_tools.add_task.invoke(
            {
                "title": "Laundry",
                "due_date": "2026-12-06",
                "due_time": "10:30",
                "duration_minutes": 45,
            }
        )
        overlap_payload = _extract_json(res_overlap)
        self.assertEqual(overlap_payload["task"]["title"], "Laundry")
        self.assertTrue(overlap_payload["overlap_warning"]["has_conflict"])
        self.assertEqual(overlap_payload["overlap_warning"]["severity"], "warning")
        self.assertEqual(
            overlap_payload["overlap_warning"]["conflicts"][0]["title"],
            "Study Session",
        )
        self.assertEqual(len(database.list_task_records()), 2)

    def test_get_daily_snapshot_formatting_and_tz_boundary(self) -> None:
        # 2026-12-04 19:00 UTC == 2026-12-05 00:30 in Asia/Kolkata
        now_utc = datetime(2026, 12, 4, 19, 0, tzinfo=timezone.utc)

        overdue, _ = database.create_task_record(
            title="Submit Tax Form",
            due_date="2026-12-03",
            due_time="15:00",
            duration_minutes=30,
            priority="high",
        )
        today_parent, _ = database.create_task_record(
            title="Review Draft",
            due_date="2026-12-05",
            due_time="09:00",
            duration_minutes=45,
            priority="high",
        )
        database.create_task_record(
            title="Publish Article",
            due_date="2026-12-05",
            due_time="11:00",
            duration_minutes=60,
            priority="medium",
            depends_on_ids=[today_parent["id"]],
        )
        # Completed task today must NOT count toward open tasks or scheduled minutes
        done_today, _ = database.create_task_record(
            title="Early Walk",
            due_date="2026-12-05",
            due_time="06:00",
            duration_minutes=30,
        )
        database.complete_task_record(done_today["id"], now_utc=now_utc)

        snapshot = task_tools.get_daily_snapshot(
            "default_user", tz_name="Asia/Kolkata", now_utc=now_utc
        )
        self.assertIn("Daily Snapshot (2026-12-05, Asia/Kolkata):", snapshot)
        self.assertIn("Today (2 task(s), 105 min scheduled):", snapshot)
        self.assertIn("09:00 Review Draft (45m, high)", snapshot)
        self.assertIn("11:00 Publish Article (60m, medium) [blocked by: Review Draft (pending)]", snapshot)
        self.assertIn("Overdue (1):", snapshot)
        self.assertIn("2026-12-03 15:00 Submit Tax Form (30m)", snapshot)
        self.assertIn("Blocked Dependencies (1):", snapshot)
        self.assertIn("Publish Article <- waiting on: Review Draft (pending)", snapshot)
        self.assertNotIn("Early Walk", snapshot)


class TestIdempotentInitDbMigration(unittest.TestCase):
    def test_init_db_adds_missing_columns_and_task_dependencies_idempotently(self) -> None:
        legacy_engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        orig_engine = database.engine
        try:
            with legacy_engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        CREATE TABLE tasks (
                            id CHAR(32) PRIMARY KEY,
                            title VARCHAR(255) NOT NULL,
                            description TEXT,
                            due_date DATE,
                            due_time TIME,
                            duration_minutes INTEGER DEFAULT 60,
                            priority VARCHAR(10) NOT NULL DEFAULT 'medium',
                            status VARCHAR(20) NOT NULL DEFAULT 'pending',
                            created_at DATETIME,
                            updated_at DATETIME
                        )
                        """
                    )
                )

            database.engine = legacy_engine
            database.init_db()
            # Calling twice must remain idempotent
            database.init_db()

            inspector = inspect(legacy_engine)
            task_cols = {c["name"] for c in inspector.get_columns("tasks")}
            self.assertIn("recurrence", task_cols)
            self.assertIn("spawned_from_task_id", task_cols)
            self.assertIn("task_dependencies", inspector.get_table_names())
        finally:
            database.engine = orig_engine
            legacy_engine.dispose()


if __name__ == "__main__":
    unittest.main()
