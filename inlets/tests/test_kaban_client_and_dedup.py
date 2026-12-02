"""Tests for KabanClient and two-layer SQLite + remote deduplication."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from amy_inlets.dedup import CardPublisher, DedupStore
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


if __name__ == "__main__":
    unittest.main()
