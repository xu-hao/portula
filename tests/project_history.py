"""A long project history as the previous release recorded it, with invented projects.

About 240 org rows under one portfolio baton: 40 ``project-coordinator`` sessions of 9 projects
(sessions that handed over, their successors, and short childless helpers with the same label),
each main session above an epic with workers and reviewers. That release recorded no project, so
only the labels tell the projects apart until :func:`correct` tags them through the CLI.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import uuid

from portula.store import BatonStore

START = datetime(2026, 11, 1, 9, tzinfo=timezone.utc)
HISTORY_NOW = "2026-12-20T15:00:00Z"
# Name, goal, number of coordinator sessions, and how the project ended.
PROJECTS: tuple[tuple[str, str, int, str], ...] = (
    ("usage-billing", "ship usage-based invoices", 6, "completed"),
    ("retry-headers", "keep Retry-After on 429 retries", 5, "completed"),
    ("trace-export", "export request traces", 4, "stopped"),
    ("cursor-pagination", "cursor pagination for list calls", 3, "paused"),
    ("invoice-pdf", "render invoices as PDF", 5, "failed"),
    ("audit-log", "append-only audit log", 4, "handed-over"),
    ("search-index", "rebuild the search index online", 3, "running"),
    ("rate-limits", "per-tenant rate limits", 7, "restarted"),
    ("theme-tokens", "one source for theme tokens", 3, "unrecorded"),
)
HOSTS = ("claude", "codex", "agy")


def stamp(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def session_id(project: str, index: int) -> str:
    """The node ID of one coordinator session, as the session-start hook builds it."""
    return f"{HOSTS[index % 3]}:{uuid.uuid5(uuid.NAMESPACE_URL, f'{project}/{index}')}"


def is_helper(index: int, sessions: int) -> bool:
    return index % 3 == 1 and index != sessions - 1


def write_history(store: BatonStore, start_dir: Path) -> None:
    """Fill *store* with the history, without a project and without an outcome on any row."""
    store.start_baton(
        name="portfolio", host="claude", start_dir=start_dir, session_id="portfolio-1",
        status="active", now=stamp(START - timedelta(hours=1)),
    )
    rows: list[tuple[object, ...]] = []

    def add(
        node_id: str, parent: str, role: str, label: str, status: str,
        created: datetime, finished: datetime,
    ) -> None:
        done = status not in ("active", "waiting")
        rows.append((
            node_id, parent, "portfolio", role, node_id.split(":")[0], label, status, "hook",
            stamp(created), stamp(finished if done else created), stamp(finished) if done else None,
        ))

    for number, (project, goal, sessions, ending) in enumerate(PROJECTS):
        opened = START + timedelta(days=3 * number)
        for index in range(sessions):
            node = session_id(project, index)
            label = f"{project}: {goal}"
            begin = opened + timedelta(hours=8 * index)
            if is_helper(index, sessions):
                begin -= timedelta(hours=1)
                add(node, "baton:portfolio", "project-coordinator", label, "done", begin,
                    begin + timedelta(minutes=10))
                continue
            last = index == sessions - 1
            running = last and ending == "running"
            failed = last and ending == "failed"
            end = begin + timedelta(hours=7, minutes=30)
            add(node, "baton:portfolio", "project-coordinator", label,
                "active" if running else "failed" if failed else "done", begin, end)
            epic = f"{node}:epic"
            add(epic, node, "epic-coordinator", f"{project} epic {index}",
                "active" if running else "done", begin + timedelta(minutes=5), end)
            for child in range(6):
                role = "leaf-worker" if child < 4 else "reviewer"
                add(f"{node}:{role}-{child}", epic, role, f"{project} task {index}.{child}",
                    "waiting" if running and child == 5 else "done",
                    begin + timedelta(minutes=10 + child), begin + timedelta(hours=1 + child))
    for index in range(2):  # reviews that belong to no project
        add(f"codex:stray-review-{index}", "baton:portfolio", "reviewer", "one-off review", "done",
            START + timedelta(days=40, hours=index), START + timedelta(days=40, hours=index + 1))

    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.executemany(
            "INSERT INTO org_nodes (node_id, parent_node_id, baton, role, host, label, status, "
            "source, created_at, updated_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        # The previous release has no such table.
        conn.execute("DROP TABLE IF EXISTS org_outcomes")
        conn.commit()


def correct(org: Callable[[Sequence[str]], object]) -> None:
    """Tag every coordinator session with its project and say how it ended.

    *org* runs one ``portula org`` command. Each worker row keeps its missing project.
    """
    for project, _goal, sessions, ending in PROJECTS:
        for index in range(sessions):
            argv = ["update", session_id(project, index), "--project", project]
            if index == sessions - 1:
                outcome = ending if ending in ("completed", "stopped", "paused", "handed-over") else None
            elif is_helper(index, sessions) or ending == "unrecorded":
                outcome = None
            else:
                outcome = "completed" if (ending, index) == ("restarted", 3) else "handed-over"
            org([*argv, "--outcome", outcome] if outcome else argv)
