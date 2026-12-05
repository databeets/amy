"""Tests for KabanClient and two-layer SQLite + remote deduplication."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from amy_inlets.dedup import CardPublisher, DedupStore, PublishResult
from amy_inlets.kaban_client import KabanClient, KabanRefusedError
from amy_inlets.models import InletItem
from tests.fake_kaban import FakeKabanServer, FakeKabanState


class KabanClientAndDedupTests(unittest.TestCase):
    def test_client_crud_and_lane_move_and_auth(self) -> None:
        state = FakeKabanState(expected_token="kaban_secret_token")
        with FakeKabanServer(state) as srv:
            client = KabanClient(srv.base_url, actor="owner", token="kaban_secret_token")
            boards = client.list_boards()
            self.assertTrue(any(b["key"] == "amy" for b in boards))

            created = client.create_card(
                "amy",
                "Check review queue",
                body="Line 1\nLine 2",
                lane="triage",
                type="duty:morning",
                source="https://example.com/1",
                external_ref="recur:morning:2026-12-01",
                start_date="2026-12-01",
                due_date="2026-12-02",
                parent_id="task-0000",
            )
            self.assertEqual(created["lane"], "triage")
            self.assertEqual(created["external_ref"], "recur:morning:2026-12-01")
            self.assertEqual(created["due_date"], "2026-12-02")

            comment = client.add_comment("amy", created["id"], "Looks urgent", kind="question")
            self.assertEqual(comment["id"], "c1")

            overview = client.get_overview()
            self.assertIn("groups", overview)

            bad_client = KabanClient(srv.base_url, actor="owner", token="wrong")
            with self.assertRaises(KabanRefusedError) as ctx:
                bad_client.create_card("amy", "Should fail")
            self.assertEqual(ctx.exception.status, 401)

    def test_client_strict_v1_accepts_duty_pr_review_without_fallback(self) -> None:
        state = FakeKabanState(strict_v1=True)
        with FakeKabanServer(state) as srv:
            client = KabanClient(srv.base_url, actor="owner")
            card = client.create_card(
                "reviews",
                "PR #41",
                body="Diff summary",
                lane="brief",
                type="duty:pr-review",
                external_ref="gh-pr:org/repo#41:abc12345",
            )
            self.assertEqual(card["lane"], "brief")
            self.assertEqual(card["type"], "duty:pr-review")
            create_posts = [
                req for req in state.requests if req[0] == "POST" and req[1].endswith("/cards")
            ]
            self.assertEqual(len(create_posts), 1)

    def test_client_compat_fallback_for_strict_v1_server(self) -> None:
        state = FakeKabanState(strict_v1=True)
        with FakeKabanServer(state) as srv:
            client = KabanClient(srv.base_url, actor="owner")
            card = client.create_card(
                "reviews",
                "PR #42",
                body="Diff summary",
                lane="brief",
                type="pr-review",
                due_date="2026-12-03",
                external_ref="gh-pr:org/repo#42:deadbeef",
            )
            self.assertEqual(card["lane"], "brief")
            self.assertEqual(card["type"], "duty:pr-review")
            self.assertIn("**due_date**: `2026-12-03`", card["body"])

    def test_two_layer_dedup_and_dry_run_non_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeKabanServer() as srv:
            client = KabanClient(srv.base_url, actor="owner")
            item1 = InletItem(
                external_ref="slack:C1:1700.1",
                board="amy",
                lane="triage",
                title="First signal",
                body="Details",
                inlet="slack",
            )
            item2 = InletItem(
                external_ref="slack:C1:1700.2",
                board="amy",
                lane="triage",
                title="Second signal",
                body="Details",
                inlet="slack",
            )
            db_path = Path(tmp) / "dedup.db"

            # Dry-run before DB exists: must NOT create DB or mutate Kaban
            with DedupStore(db_path, read_only=True) as ro_store:
                dry_pub = CardPublisher(client, ro_store, dry_run=True)
                dry_stats = dry_pub.publish_batch("slack", [item1, item1])
                self.assertEqual(dry_stats.dry_run_would_create, 1)
                self.assertEqual(dry_stats.cards_skipped_remote, 1)
                self.assertFalse(db_path.exists())
                self.assertEqual(client.list_cards("amy"), [])

            # Real publish creates both cards and records local state
            with DedupStore(db_path) as store:
                pub = CardPublisher(client, store)
                s1 = pub.publish_batch("slack", [item1, item2])
                self.assertEqual(s1.cards_created, 2)
                self.assertTrue(store.has(item1.external_ref))

                # Re-running skips via local SQLite (Layer 1)
                pub.reset_cache()
                s2 = pub.publish_batch("slack", [item1, item2])
                self.assertEqual(s2.cards_created, 0)
                self.assertEqual(s2.cards_skipped_local, 2)

            # Wipe local DB -> Layer 2 remote check catches existing Kaban cards and backfills DB
            db_path.unlink()
            with DedupStore(db_path) as fresh_store:
                pub2 = CardPublisher(client, fresh_store)
                s3 = pub2.publish_batch("slack", [item1, item2])
                self.assertEqual(s3.cards_created, 0)
                self.assertEqual(s3.cards_skipped_remote, 2)
                self.assertTrue(fresh_store.has(item1.external_ref))
                self.assertTrue(fresh_store.has(item2.external_ref))
                self.assertEqual(len(client.list_cards("amy")), 2)

    def test_publish_batch_isolates_per_card_refusals_and_continues(self) -> None:
        state = FakeKabanState(
            refused_refs={
                "bad:400": (400, "invalid title or field"),
                "bad:409": (409, "conflict on external_ref"),
            }
        )
        with tempfile.TemporaryDirectory() as tmp, FakeKabanServer(state) as srv:
            client = KabanClient(srv.base_url, actor="agent:inlet")
            bad_400 = InletItem(
                external_ref="bad:400",
                board="amy",
                lane="inbox",
                title="Rejected 400 card",
                body="Details",
                inlet="slack",
            )
            good = InletItem(
                external_ref="good:1",
                board="amy",
                lane="inbox",
                title="Valid card",
                body="Details",
                inlet="slack",
            )
            bad_409 = InletItem(
                external_ref="bad:409",
                board="amy",
                lane="inbox",
                title="Rejected 409 card",
                body="Details",
                inlet="slack",
            )
            db_path = Path(tmp) / "dedup.db"
            with DedupStore(db_path) as store:
                pub = CardPublisher(client, store)

                # First batch: [bad_400, good]
                stats1 = pub.publish_batch("slack", [bad_400, good])
                self.assertEqual(stats1.items_seen, 2)
                self.assertEqual(stats1.cards_created, 1)
                self.assertEqual(stats1.errors, 1)
                self.assertFalse(stats1.ok)
                self.assertIn("bad:400", stats1.error or "")
                self.assertFalse(store.has("bad:400"))
                self.assertTrue(store.has("good:1"))
                self.assertEqual(len(client.list_cards("amy")), 1)

                # Second batch: [bad_409, good] -> 409 isolated, good skipped via local dedup
                stats2 = pub.publish_batch("slack", [bad_409, good])
                self.assertEqual(stats2.items_seen, 2)
                self.assertEqual(stats2.cards_created, 0)
                self.assertEqual(stats2.cards_skipped_local, 1)
                self.assertEqual(stats2.errors, 1)
                self.assertFalse(store.has("bad:409"))

                # Once server accepts bad:400 on a later poll, it publishes cleanly
                state.refused_refs.pop("bad:400")
                pub.reset_cache()
                stats3 = pub.publish_batch("slack", [bad_400, good])
                self.assertTrue(stats3.ok)
                self.assertEqual(stats3.errors, 0)
                self.assertEqual(stats3.cards_created, 1)
                self.assertEqual(stats3.cards_skipped_local, 1)
                self.assertTrue(store.has("bad:400"))
                self.assertEqual(len(client.list_cards("amy")), 2)

    def test_publish_batch_isolates_missing_board_and_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, FakeKabanServer() as srv:
            client = KabanClient(srv.base_url, actor="agent:inlet")
            bad_board = InletItem(
                external_ref="missing:1",
                board="nonexistent",
                lane="inbox",
                title="Missing board card",
                inlet="slack",
            )
            good = InletItem(
                external_ref="good:2",
                board="amy",
                lane="inbox",
                title="Healthy card",
                inlet="slack",
            )
            db_path = Path(tmp) / "dedup.db"
            with DedupStore(db_path) as store:
                pub = CardPublisher(client, store)
                stats = pub.publish_batch("slack", [bad_board, good])
                self.assertEqual(stats.errors, 1)
                self.assertEqual(stats.cards_created, 1)
                self.assertFalse(store.has("missing:1"))
                self.assertTrue(store.has("good:2"))

                # Simulate network timeout on a single create_card call
                orig_create = client.create_card

                def flaky_create(board: str, title: str, **kwargs: object) -> dict[str, object]:
                    if kwargs.get("external_ref") == "timeout:1":
                        raise TimeoutError("timed out")
                    return orig_create(board, title, **kwargs)  # type: ignore[arg-type]

                client.create_card = flaky_create  # type: ignore[method-assign]
                timeout_item = InletItem(
                    external_ref="timeout:1",
                    board="amy",
                    lane="inbox",
                    title="Timeout card",
                    inlet="slack",
                )
                good_after = InletItem(
                    external_ref="good:3",
                    board="amy",
                    lane="inbox",
                    title="Card after timeout",
                    inlet="slack",
                )
                stats2 = pub.publish_batch("slack", [timeout_item, good_after])
                self.assertEqual(stats2.errors, 1)
                self.assertEqual(stats2.cards_created, 1)
                self.assertFalse(store.has("timeout:1"))
                self.assertTrue(store.has("good:3"))

    def test_inlet_state_and_capture_acks_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "dedup.db"
            with DedupStore(db_path) as store:
                # inlet_state round-trip & update
                self.assertIsNone(store.get_state("amy_channel:watermark:C_AMY"))
                store.set_state(
                    "amy_channel:watermark:C_AMY",
                    "1700001000.000100",
                    updated_at="2026-12-05T10:00:00Z",
                )
                self.assertEqual(
                    store.get_state("amy_channel:watermark:C_AMY"),
                    "1700001000.000100",
                )
                store.set_state("amy_channel:watermark:C_AMY", "1700001020.000100")
                self.assertEqual(
                    store.get_state("amy_channel:watermark:C_AMY"),
                    "1700001020.000100",
                )

                # capture_acks: insert out of chronological order, verify pending order
                k2 = "slack-amy:C_AMY:1700001020.000100"
                k1 = "slack-amy:C_AMY:1700001010.000100"
                k_other = "slack-amy:C_OTHER:1700001005.000100"
                store.record_capture_ack(
                    k2, "C_AMY", "1700001020.000100", "amy", "task-0002", "inbox_tray"
                )
                store.record_capture_ack(
                    k1, "C_AMY", "1700001010.000100", "amy", "task-0001", "inbox_tray"
                )
                store.record_capture_ack(
                    k_other, "C_OTHER", "1700001005.000100", "amy", "task-0003", "inbox_tray"
                )

                self.assertFalse(store.is_capture_acked(k1))
                ack1 = store.get_capture_ack(k1)
                self.assertIsNotNone(ack1)
                assert ack1 is not None
                self.assertIsNone(ack1.acked_at)
                self.assertEqual(ack1.card_id, "task-0001")

                pending_amy = store.list_pending_capture_acks(channel_id="C_AMY")
                self.assertEqual([a.dedup_key for a in pending_amy], [k1, k2])
                pending_all = store.list_pending_capture_acks()
                self.assertEqual([a.dedup_key for a in pending_all], [k_other, k1, k2])

                # mark_capture_acked preserves original acked_at on repeat calls
                self.assertTrue(store.mark_capture_acked(k1, acked_at="2026-12-05T10:01:00Z"))
                self.assertFalse(store.mark_capture_acked("slack-amy:C_AMY:missing"))
                self.assertTrue(store.is_capture_acked(k1))
                self.assertFalse(store.is_capture_acked(k2))
                self.assertTrue(store.mark_capture_acked(k1, acked_at="2099-01-01T00:00:00Z"))
                ack1_after = store.get_capture_ack(k1)
                assert ack1_after is not None
                self.assertEqual(ack1_after.acked_at, "2026-12-05T10:01:00Z")

                # record_capture_ack preserves existing acked_at & non-empty card_id
                store.record_capture_ack(
                    k1, "C_AMY", "1700001010.000100", "amy", "", "inbox_tray"
                )
                ack1_preserved = store.get_capture_ack(k1)
                assert ack1_preserved is not None
                self.assertEqual(ack1_preserved.acked_at, "2026-12-05T10:01:00Z")
                self.assertEqual(ack1_preserved.card_id, "task-0001")
                self.assertEqual(
                    [a.dedup_key for a in store.list_pending_capture_acks(channel_id="C_AMY")],
                    [k2],
                )

            with DedupStore(db_path, read_only=True) as ro_store:
                self.assertEqual(
                    ro_store.get_state("amy_channel:watermark:C_AMY"),
                    "1700001020.000100",
                )
                self.assertTrue(ro_store.is_capture_acked(k1))
                with self.assertRaises(RuntimeError):
                    ro_store.set_state("k", "v")
                with self.assertRaises(RuntimeError):
                    ro_store.record_capture_ack(
                        k2, "C_AMY", "1700001020.000100", "amy", "task-0002", "inbox_tray"
                    )
                with self.assertRaises(RuntimeError):
                    ro_store.mark_capture_acked(k2)

    def test_pre_migration_read_only_db_graceful_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            legacy_db = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(str(legacy_db))
            try:
                with conn:
                    conn.execute(
                        """
                        CREATE TABLE seen_refs (
                            external_ref TEXT PRIMARY KEY,
                            board TEXT NOT NULL,
                            card_id TEXT,
                            inlet TEXT NOT NULL,
                            title TEXT NOT NULL DEFAULT '',
                            created_at TEXT NOT NULL
                        )
                        """
                    )
                    conn.execute(
                        """
                        INSERT INTO seen_refs (
                            external_ref, board, card_id, inlet, title, created_at
                        )
                        VALUES (
                            'legacy:1', 'amy', 'task-0001', 'amy_channel',
                            'Old', '2026-12-01T00:00:00Z'
                        )
                        """
                    )
            finally:
                conn.close()

            with DedupStore(legacy_db, read_only=True) as ro_store:
                self.assertTrue(ro_store.has("legacy:1"))
                self.assertIsNone(ro_store.get_state("amy_channel:watermark:C_AMY"))
                self.assertIsNone(ro_store.get_capture_ack("legacy:1"))
                self.assertFalse(ro_store.is_capture_acked("legacy:1"))
                self.assertEqual(ro_store.list_pending_capture_acks(channel_id="C_AMY"), [])
                self.assertIsNone(ro_store.get_tracked_card("legacy:1"))
                self.assertEqual(ro_store.list_tracked_cards(), [])

            missing_db = Path(tmp) / "missing.db"
            with DedupStore(missing_db, read_only=True) as missing_store:
                self.assertIsNone(missing_store.get_state("k"))
                self.assertIsNone(missing_store.get_capture_ack("k"))
                self.assertFalse(missing_store.is_capture_acked("k"))
                self.assertEqual(missing_store.list_pending_capture_acks(), [])

    def test_card_publisher_publish_outcomes(self) -> None:
        state = FakeKabanState(refused_refs={"bad:ref": (409, "conflict")})
        with tempfile.TemporaryDirectory() as tmp, FakeKabanServer(state) as srv:
            client = KabanClient(srv.base_url, actor="agent:inlet")
            db_path = Path(tmp) / "dedup.db"
            item = InletItem(
                external_ref="slack-amy:C_AMY:1700001000.000100",
                board="amy",
                lane="inbox",
                title="Capture test",
                body="Body",
                inlet="amy_channel",
            )
            missing_ref = InletItem(
                external_ref="",
                board="amy",
                lane="inbox",
                title="Missing ref",
                inlet="amy_channel",
            )
            bad_item = InletItem(
                external_ref="bad:ref",
                board="amy",
                lane="inbox",
                title="Refused",
                inlet="amy_channel",
            )

            with DedupStore(db_path, read_only=True) as ro_store:
                dry_pub = CardPublisher(client, ro_store, dry_run=True)
                dry_res = dry_pub.publish(item)
                self.assertEqual(dry_res, PublishResult(outcome="dry_run"))
                self.assertEqual(client.list_cards("amy"), [])

            with DedupStore(db_path) as store:
                pub = CardPublisher(client, store)
                err_missing = pub.publish(missing_ref)
                self.assertEqual(err_missing.outcome, "error")
                self.assertIn("missing external_ref", err_missing.error or "")

                err_refused = pub.publish(bad_item)
                self.assertEqual(err_refused.outcome, "error")
                self.assertIn("bad:ref", err_refused.error or "")

                created_res = pub.publish(item)
                self.assertEqual(created_res, PublishResult(outcome="created", card_id="task-0001"))

                skipped_local = pub.publish(item)
                self.assertEqual(
                    skipped_local,
                    PublishResult(outcome="skipped_local", card_id="task-0001"),
                )

            db_path.unlink()
            with DedupStore(db_path) as fresh_store:
                pub2 = CardPublisher(client, fresh_store)
                skipped_remote = pub2.publish(item)
                self.assertEqual(
                    skipped_remote,
                    PublishResult(outcome="skipped_remote", card_id="task-0001"),
                )
                self.assertTrue(fresh_store.has(item.external_ref))


if __name__ == "__main__":
    unittest.main()
