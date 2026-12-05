"""Two-layer idempotent deduplication (SQLite local store + remote Kaban check)."""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from amy_inlets.kaban_client import KabanClient, KabanError, KabanUnreachableError
from amy_inlets.models import InletItem, InletRunStats, sanitize_body, sanitize_single_line

logger = logging.getLogger(__name__)

VALID_TRACKED_CARD_STATUSES: frozenset[str] = frozenset({"open", "completed", "discarded"})


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class SeenRecord:
    external_ref: str
    board: str
    card_id: str | None
    inlet: str
    title: str
    created_at: str


@dataclass(frozen=True)
class TrackedCard:
    """Persisted link between an #amy Slack drop message and its Kaban card."""

    dedup_key: str
    channel_id: str
    message_ts: str
    board: str
    card_id: str
    status: str
    created_at: str
    updated_at: str


class DedupStore:
    """SQLite-backed deduplication and inlet run telemetry store."""

    def __init__(self, db_path: Path, *, read_only: bool = False) -> None:
        self.db_path = db_path
        self.read_only = read_only
        self._conn: sqlite3.Connection | None = None
        if read_only:
            if db_path.is_file():
                self._conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
                self._conn.row_factory = sqlite3.Row
        else:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(db_path), timeout=5.0)
            self._conn.row_factory = sqlite3.Row
            self._init_schema()

    def _init_schema(self) -> None:
        assert self._conn is not None
        with self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS seen_refs (
                    external_ref TEXT PRIMARY KEY,
                    board TEXT NOT NULL,
                    card_id TEXT,
                    inlet TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS inlet_runs (
                    inlet TEXT PRIMARY KEY,
                    last_run_at TEXT NOT NULL,
                    last_status TEXT NOT NULL,
                    last_error TEXT,
                    items_seen INTEGER NOT NULL DEFAULT 0,
                    cards_created INTEGER NOT NULL DEFAULT 0,
                    cards_skipped INTEGER NOT NULL DEFAULT 0,
                    errors INTEGER NOT NULL DEFAULT 0,
                    total_created INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(inlet_runs)").fetchall()
            }
            if "errors" not in cols:
                self._conn.execute(
                    "ALTER TABLE inlet_runs ADD COLUMN errors INTEGER NOT NULL DEFAULT 0"
                )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS tracked_cards (
                    dedup_key TEXT PRIMARY KEY,
                    channel_id TEXT NOT NULL,
                    message_ts TEXT NOT NULL,
                    board TEXT NOT NULL,
                    card_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'open',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> DedupStore:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def has(self, external_ref: str) -> bool:
        if self._conn is None:
            return False
        row = self._conn.execute(
            "SELECT 1 FROM seen_refs WHERE external_ref = ?", (external_ref,)
        ).fetchone()
        return row is not None

    def get(self, external_ref: str) -> SeenRecord | None:
        if self._conn is None:
            return None
        row = self._conn.execute(
            """
            SELECT external_ref, board, card_id, inlet, title, created_at
            FROM seen_refs WHERE external_ref = ?
            """,
            (external_ref,),
        ).fetchone()
        if row is None:
            return None
        return SeenRecord(
            external_ref=row["external_ref"],
            board=row["board"],
            card_id=row["card_id"],
            inlet=row["inlet"],
            title=row["title"],
            created_at=row["created_at"],
        )

    def record(
        self,
        external_ref: str,
        board: str,
        card_id: str | None,
        inlet: str,
        title: str = "",
        created_at: str | None = None,
    ) -> None:
        if self.read_only or self._conn is None:
            raise RuntimeError("cannot write to read-only DedupStore")
        ts = created_at or _utc_now_iso()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO seen_refs (external_ref, board, card_id, inlet, title, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(external_ref) DO UPDATE SET
                    board = excluded.board,
                    card_id = COALESCE(excluded.card_id, seen_refs.card_id),
                    inlet = excluded.inlet,
                    title = CASE
                        WHEN excluded.title != '' THEN excluded.title
                        ELSE seen_refs.title
                    END
                """,
                (external_ref, board, card_id, inlet, title, ts),
            )

    def record_inlet_run(self, stats: InletRunStats, *, ran_at: str | None = None) -> None:
        if self.read_only or self._conn is None:
            raise RuntimeError("cannot write to read-only DedupStore")
        ts = ran_at or _utc_now_iso()
        status = "ok" if stats.ok else "error"
        skipped = stats.cards_skipped_local + stats.cards_skipped_remote
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO inlet_runs (
                    inlet, last_run_at, last_status, last_error,
                    items_seen, cards_created, cards_skipped, errors, total_created
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(inlet) DO UPDATE SET
                    last_run_at = excluded.last_run_at,
                    last_status = excluded.last_status,
                    last_error = excluded.last_error,
                    items_seen = excluded.items_seen,
                    cards_created = excluded.cards_created,
                    cards_skipped = excluded.cards_skipped,
                    errors = excluded.errors,
                    total_created = inlet_runs.total_created + excluded.cards_created
                """,
                (
                    stats.inlet,
                    ts,
                    status,
                    stats.error,
                    stats.items_seen,
                    stats.cards_created,
                    skipped,
                    stats.errors,
                    stats.cards_created,
                ),
            )

    def get_status(self) -> dict[str, Any]:
        if self._conn is None:
            return {
                "db_exists": False,
                "db_path": str(self.db_path),
                "total_seen": 0,
                "by_inlet": {},
                "by_board": {},
                "inlet_runs": [],
            }
        total_row = self._conn.execute("SELECT COUNT(*) AS cnt FROM seen_refs").fetchone()
        total_seen = int(total_row["cnt"]) if total_row is not None else 0

        by_inlet = {
            row["inlet"]: int(row["cnt"])
            for row in self._conn.execute(
                "SELECT inlet, COUNT(*) AS cnt FROM seen_refs GROUP BY inlet ORDER BY inlet"
            )
        }
        by_board = {
            row["board"]: int(row["cnt"])
            for row in self._conn.execute(
                "SELECT board, COUNT(*) AS cnt FROM seen_refs GROUP BY board ORDER BY board"
            )
        }
        runs = [
            {
                "inlet": row["inlet"],
                "last_run_at": row["last_run_at"],
                "last_status": row["last_status"],
                "last_error": row["last_error"],
                "items_seen": row["items_seen"],
                "cards_created": row["cards_created"],
                "cards_skipped": row["cards_skipped"],
                "errors": row["errors"],
                "total_created": row["total_created"],
            }
            for row in self._conn.execute("SELECT * FROM inlet_runs ORDER BY inlet")
        ]
        return {
            "db_exists": True,
            "db_path": str(self.db_path),
            "total_seen": total_seen,
            "by_inlet": by_inlet,
            "by_board": by_board,
            "inlet_runs": runs,
        }

    def track_card(
        self,
        dedup_key: str,
        channel_id: str,
        message_ts: str,
        board: str,
        card_id: str,
        status: str = "open",
        *,
        created_at: str | None = None,
        updated_at: str | None = None,
    ) -> None:
        """Persist or update a Slack message <-> Kaban card tracking record."""
        if self.read_only or self._conn is None:
            raise RuntimeError("cannot write to read-only DedupStore")
        if status not in VALID_TRACKED_CARD_STATUSES:
            raise ValueError(
                f"invalid tracked card status {status!r}; "
                f"expected one of {sorted(VALID_TRACKED_CARD_STATUSES)}"
            )
        now_ts = _utc_now_iso()
        c_ts = created_at or now_ts
        u_ts = updated_at or now_ts
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO tracked_cards (
                    dedup_key, channel_id, message_ts, board, card_id,
                    status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(dedup_key) DO UPDATE SET
                    channel_id = excluded.channel_id,
                    message_ts = excluded.message_ts,
                    board = excluded.board,
                    card_id = excluded.card_id,
                    status = excluded.status,
                    updated_at = excluded.updated_at
                """,
                (dedup_key, channel_id, message_ts, board, card_id, status, c_ts, u_ts),
            )

    def get_tracked_card(self, dedup_key: str) -> TrackedCard | None:
        """Fetch a single tracked card record by dedup_key."""
        if self._conn is None:
            return None
        try:
            row = self._conn.execute(
                """
                SELECT dedup_key, channel_id, message_ts, board, card_id,
                       status, created_at, updated_at
                FROM tracked_cards WHERE dedup_key = ?
                """,
                (dedup_key,),
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        if row is None:
            return None
        return TrackedCard(
            dedup_key=row["dedup_key"],
            channel_id=row["channel_id"],
            message_ts=row["message_ts"],
            board=row["board"],
            card_id=row["card_id"],
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def list_tracked_cards(self, status: str | None = "open") -> list[TrackedCard]:
        """List tracked cards filtered by status (or all when status=None)."""
        if self._conn is None:
            return []
        if status is not None and status not in VALID_TRACKED_CARD_STATUSES:
            raise ValueError(
                f"invalid tracked card status {status!r}; "
                f"expected one of {sorted(VALID_TRACKED_CARD_STATUSES)}"
            )
        try:
            if status is None:
                rows = self._conn.execute(
                    """
                    SELECT dedup_key, channel_id, message_ts, board, card_id,
                           status, created_at, updated_at
                    FROM tracked_cards
                    ORDER BY created_at ASC, dedup_key ASC
                    """
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT dedup_key, channel_id, message_ts, board, card_id,
                           status, created_at, updated_at
                    FROM tracked_cards
                    WHERE status = ?
                    ORDER BY created_at ASC, dedup_key ASC
                    """,
                    (status,),
                ).fetchall()
        except sqlite3.OperationalError:
            return []
        return [
            TrackedCard(
                dedup_key=row["dedup_key"],
                channel_id=row["channel_id"],
                message_ts=row["message_ts"],
                board=row["board"],
                card_id=row["card_id"],
                status=row["status"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            for row in rows
        ]

    def update_tracked_card_status(
        self,
        dedup_key: str,
        status: str,
        *,
        updated_at: str | None = None,
    ) -> None:
        """Update lifecycle status for an existing tracked card."""
        if self.read_only or self._conn is None:
            raise RuntimeError("cannot write to read-only DedupStore")
        if status not in VALID_TRACKED_CARD_STATUSES:
            raise ValueError(
                f"invalid tracked card status {status!r}; "
                f"expected one of {sorted(VALID_TRACKED_CARD_STATUSES)}"
            )
        ts = updated_at or _utc_now_iso()
        with self._conn:
            self._conn.execute(
                """
                UPDATE tracked_cards
                SET status = ?, updated_at = ?
                WHERE dedup_key = ?
                """,
                (status, ts, dedup_key),
            )


class CardPublisher:
    """Publishes InletItems idempotently using local SQLite + remote board dedup."""

    def __init__(
        self,
        client: KabanClient,
        store: DedupStore,
        *,
        dry_run: bool = False,
    ) -> None:
        self.client = client
        self.store = store
        self.dry_run = dry_run
        self._board_ref_cache: dict[str, dict[str, dict[str, Any]]] = {}

    def reset_cache(self) -> None:
        self._board_ref_cache.clear()

    def _remote_refs_for_board(self, board: str) -> dict[str, dict[str, Any]]:
        if board not in self._board_ref_cache:
            try:
                cards = self.client.list_cards(board)
            except KabanUnreachableError as exc:
                if self.dry_run:
                    logger.warning(
                        "Kaban unreachable during --dry-run (%s); "
                        "skipping remote dedup check for board=%s",
                        exc,
                        board,
                    )
                    self._board_ref_cache[board] = {}
                    return self._board_ref_cache[board]
                raise
            refs: dict[str, dict[str, Any]] = {}
            for card in cards:
                ref = card.get("external_ref")
                if isinstance(ref, str) and ref:
                    refs[ref] = card
            self._board_ref_cache[board] = refs
        return self._board_ref_cache[board]

    def publish_batch(self, inlet_name: str, items: list[InletItem]) -> InletRunStats:
        created = 0
        skipped_local = 0
        skipped_remote = 0
        would_create = 0
        errors = 0
        error_messages: list[str] = []

        for item in items:
            if not item.external_ref:
                logger.warning(
                    "Skipping item from %s without external_ref: %s", inlet_name, item.title
                )
                continue

            if self.store.has(item.external_ref):
                skipped_local += 1
                logger.debug("Local dedup skip: %s", item.external_ref)
                continue

            try:
                remote_refs = self._remote_refs_for_board(item.board)
                existing = remote_refs.get(item.external_ref)
                if existing is not None:
                    skipped_remote += 1
                    logger.info(
                        "Remote dedup skip (%s): %s already exists as %s on board %s",
                        inlet_name,
                        item.external_ref,
                        existing.get("id"),
                        item.board,
                    )
                    if not self.dry_run:
                        self.store.record(
                            item.external_ref,
                            item.board,
                            str(existing["id"]) if existing.get("id") else None,
                            inlet_name,
                            sanitize_single_line(item.title),
                        )
                    continue

                title = sanitize_single_line(item.title)
                body = sanitize_body(item.body)
                source = (
                    sanitize_single_line(item.source, max_len=2048, fallback="")
                    if item.source
                    else None
                )
                if source == "":
                    source = None

                if self.dry_run:
                    would_create += 1
                    logger.info(
                        "[DRY-RUN] Would create card board=%s lane=%s type=%s "
                        "external_ref=%s due_date=%s title=%r",
                        item.board,
                        item.lane or "<start>",
                        item.type or "<default>",
                        item.external_ref,
                        item.due_date or "-",
                        title,
                    )
                    # Keep remote cache updated in memory so duplicates within the same dry-run
                    # batch are also caught cleanly.
                    remote_refs[item.external_ref] = {
                        "id": "dry-run",
                        "external_ref": item.external_ref,
                    }
                    continue

                card = self.client.create_card(
                    item.board,
                    title,
                    body=body,
                    lane=item.lane,
                    type=item.type,
                    goal=item.goal,
                    impact=item.impact,
                    urgency=item.urgency,
                    source=source,
                    repo=item.repo,
                    change=item.change,
                    external_ref=item.external_ref,
                    start_date=item.start_date,
                    due_date=item.due_date,
                    parent_id=item.parent_id,
                )
            except (KabanError, TimeoutError, OSError) as exc:
                errors += 1
                error_messages.append(f"{item.external_ref}: {exc}")
                logger.warning(
                    "Failed to publish card for %s (board=%s lane=%s external_ref=%s): %s",
                    inlet_name,
                    item.board,
                    item.lane or "<start>",
                    item.external_ref,
                    exc,
                )
                continue

            remote_refs[item.external_ref] = card
            self.store.record(
                item.external_ref,
                item.board,
                str(card["id"]) if card.get("id") else None,
                inlet_name,
                title,
            )
            created += 1
            logger.info(
                "Created card %s on board=%s lane=%s external_ref=%s",
                card.get("id"),
                item.board,
                card.get("lane"),
                item.external_ref,
            )

        summary_error: str | None = None
        if errors > 0:
            preview = "; ".join(error_messages[:3])
            if len(error_messages) > 3:
                preview += f" (+{len(error_messages) - 3} more)"
            summary_error = f"{errors} card(s) failed: {preview}"

        return InletRunStats(
            inlet=inlet_name,
            items_seen=len(items),
            cards_created=created,
            cards_skipped_local=skipped_local,
            cards_skipped_remote=skipped_remote,
            dry_run_would_create=would_create,
            errors=errors,
            error=summary_error,
        )
