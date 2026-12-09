"""Standalone SQLite legacy-schema inspection and repair."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from ai_coding_harness.db import standalone_schema
from ai_coding_harness.db.standalone_schema import (
    inspect_standalone_schema,
    repair_standalone_schema,
)


def _legacy_database(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE model_providers (
                provider VARCHAR(32) PRIMARY KEY NOT NULL,
                display_name TEXT NOT NULL,
                default_base_url TEXT,
                ui_group TEXT,
                sort_order INTEGER NOT NULL DEFAULT 0,
                status INTEGER NOT NULL DEFAULT 1,
                is_dynamic_model_list BOOLEAN NOT NULL DEFAULT 1,
                models_path TEXT,
                auth_header TEXT,
                auth_prefix TEXT,
                default_models JSON,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE model_endpoints (
                user_id BIGINT NOT NULL,
                agent VARCHAR(32) NOT NULL,
                base_url TEXT,
                model_name TEXT,
                api_key TEXT,
                context_window INTEGER NOT NULL DEFAULT 0,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, agent)
            );
            """
        )
        connection.commit()
    finally:
        connection.close()


def _columns(path: Path, table: str) -> set[str]:
    connection = sqlite3.connect(path)
    try:
        return {
            str(row[1])
            for row in connection.execute(f'PRAGMA table_info("{table}")')
        }
    finally:
        connection.close()


def test_repair_adds_provider_protocol_and_headers_columns(tmp_path: Path) -> None:
    path = tmp_path / "harness.sqlite3"
    _legacy_database(path)

    plan = inspect_standalone_schema(path)
    assert {fix.table for fix in plan.column_fixes} >= {
        "model_endpoints",
        "model_providers",
    }

    report = repair_standalone_schema(path, backup_dir=tmp_path / "backups")

    assert report.plan.healthy
    assert report.backup_path is None
    assert not (tmp_path / "backups").exists()
    assert "provider" in _columns(path, "model_endpoints")
    assert {"protocol", "extra_headers"} <= _columns(path, "model_providers")

    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "SELECT user_id, agent, base_url, provider, model_name FROM model_endpoints"
        ).fetchall()
        version = connection.execute(
            "SELECT name FROM harness_schema_migrations WHERE version = 1"
        ).fetchone()
    finally:
        connection.close()
    assert version is not None


def test_repair_is_idempotent_and_does_not_create_more_backups(
    tmp_path: Path,
) -> None:
    path = tmp_path / "harness.sqlite3"
    backup_dir = tmp_path / "backups"
    _legacy_database(path)

    first = repair_standalone_schema(path, backup_dir=backup_dir)
    second = repair_standalone_schema(path, backup_dir=backup_dir)

    assert first.created_tables and first.added_columns
    assert not second.created_tables and not second.added_columns
    assert first.backup_path is second.backup_path is None
    assert not backup_dir.exists()


def test_failed_additive_migration_rolls_back_schema_and_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "harness.sqlite3"
    _legacy_database(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "INSERT INTO model_endpoints (user_id, agent, model_name) VALUES (1, 'coder', 'old')"
        )

    before = inspect_standalone_schema(path)
    record_version = standalone_schema._record_version

    def fail_after_version(connection: sqlite3.Connection) -> None:
        record_version(connection)
        raise sqlite3.OperationalError("simulated failure before commit")

    monkeypatch.setattr(standalone_schema, "_record_version", fail_after_version)
    with pytest.raises(sqlite3.OperationalError, match="simulated failure"):
        repair_standalone_schema(path)

    assert inspect_standalone_schema(path) == before
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT model_name FROM model_endpoints").fetchall() == [("old",)]
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'harness_schema_migrations'"
        ).fetchone() is None
    assert not (tmp_path / "backups").exists()


def test_dry_run_does_not_modify_the_database(tmp_path: Path) -> None:
    path = tmp_path / "harness.sqlite3"
    _legacy_database(path)

    report = repair_standalone_schema(path, dry_run=True)

    assert not report.plan.healthy
    assert "provider" not in _columns(path, "model_endpoints")


def test_repair_migrates_work_task_ownership_and_keeps_submissions(tmp_path: Path) -> None:
    path = tmp_path / "harness.sqlite3"
    repair_standalone_schema(path)

    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(
            """
            DROP TABLE work_tasks;
            CREATE TABLE work_tasks (
                id INTEGER PRIMARY KEY,
                session_id BIGINT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
                owner TEXT NOT NULL,
                repo TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                requirement_summary TEXT NOT NULL,
                current_summary TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                branch TEXT NOT NULL DEFAULT '',
                base_ref TEXT NOT NULL DEFAULT '',
                latest_commit_sha TEXT NOT NULL DEFAULT '',
                latest_head_sha TEXT NOT NULL DEFAULT '',
                pull_request_id BIGINT REFERENCES pull_requests(id) ON DELETE SET NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                finished_at DATETIME
            );
            CREATE INDEX work_tasks_session_status_idx ON work_tasks(session_id, status);
            INSERT INTO users (id, username) VALUES (7, 'owner');
            INSERT INTO sessions (id, public_id, user_id, git_platform)
                VALUES (10, 'old-session', 7, 'github'),
                       (11, 'unowned-session', NULL, 'gitee');
            INSERT INTO work_tasks (id, session_id, owner, repo, requirement_summary, branch)
                VALUES (20, 10, 'owner', 'repo', 'build feature', 'feature'),
                       (21, 11, 'owner', 'repo', 'legacy task', '');
            INSERT INTO task_submissions (task_id, commit_sha, head_sha, branch, summary)
                VALUES (20, 'sha', 'sha', 'feature', 'done');
            """
        )

    assert repair_standalone_schema(path, dry_run=True).plan.upgrade_work_tasks
    report = repair_standalone_schema(path)
    assert report.plan.healthy
    assert report.backup_path is not None
    assert "session_id" in _columns(report.backup_path, "work_tasks")
    with closing(sqlite3.connect(report.backup_path)) as connection:
        assert connection.execute("SELECT id FROM sessions ORDER BY id").fetchall() == [(10,), (11,)]
        assert connection.execute("SELECT task_id FROM task_submissions").fetchall() == [(20,)]

    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("DELETE FROM sessions WHERE id = 10")
        assert connection.execute(
            """
            SELECT id, user_id, git_platform, status, branch
            FROM work_tasks ORDER BY id
            """
        ).fetchall() == [(20, 7, "github", "active", "feature"), (21, None, "gitee", "active", "")]
        assert connection.execute(
            "SELECT task_id, commit_sha FROM task_submissions"
        ).fetchall() == [(20, "sha")]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    assert "session_id" not in _columns(path, "work_tasks")
    assert repair_standalone_schema(path).backup_path is None


def test_repair_migrates_legacy_audit_links(tmp_path: Path) -> None:
    path = tmp_path / "audit.sqlite3"
    repair_standalone_schema(path)

    with sqlite3.connect(path) as connection:
        connection.execute("ALTER TABLE execution_events DROP COLUMN parent_call_id")
        connection.execute("ALTER TABLE execution_events ADD COLUMN delegation_id VARCHAR(255)")
        connection.execute(
            "ALTER TABLE execution_events ADD COLUMN parent_delegation_id VARCHAR(255)"
        )
        connection.executemany(
            """
            INSERT INTO execution_events (
                id, run_id, occurred_at, actor, kind, name, status, detail,
                call_id, delegation_id, parent_delegation_id
            ) VALUES (?, 'run', '2026-12-09', 'coder', ?, ?, 'success', '{}', ?, ?, ?)
            """,
            [
                (1, "tool", "task", "task-1", "task-1", None),
                (2, "tool", "readPlanStep", "read-1", "task-1", None),
                (3, "model", "gpt", None, "task-1", None),
                (4, "tool", "task", "task-2", "task-2", "task-1"),
                (5, "tool", "execute", "exec-1", "task-2", None),
                (6, "tool", "task", None, "legacy-generated", None),
                (7, "tool", "execute", "exec-2", "legacy-generated", None),
            ],
        )

    assert repair_standalone_schema(path).plan.healthy
    assert repair_standalone_schema(path).plan.healthy
    columns = _columns(path, "execution_events")
    assert {"call_id", "parent_call_id"} <= columns
    assert not {"delegation_id", "parent_delegation_id"} & columns
    with sqlite3.connect(path) as connection:
        assert connection.execute(
            "SELECT call_id, parent_call_id FROM execution_events ORDER BY id"
        ).fetchall() == [
            ("task-1", None),
            ("read-1", "task-1"),
            (None, "task-1"),
            ("task-2", "task-1"),
            ("exec-1", "task-2"),
            ("legacy-generated", None),
            ("exec-2", "legacy-generated"),
        ]
