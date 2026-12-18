"""Offline channel-specific 404 recovery; never guess an empty uploads playlist."""
import os
import unittest
from unittest.mock import MagicMock, patch
from types import SimpleNamespace
os.environ.setdefault("YOUTUBE_API_KEY", "offline-test-key")
os.environ.setdefault("DISCORD_WEBHOOK_URL", "https://example.invalid/no-webhook")
os.environ.setdefault("HISTORY_ENABLED", "true")
import autoreactions as tracker
from report_failure import classify_error
from test_catchup_pagination import upload, OLD, RECENT, SCAN_START

CID = "UCFixtureTopicChannel"
EXPECTED = "UU" + CID[2:]
ACTUAL = "UUofficialAlternative"

def http(status):
    err = RuntimeError("secret-url?key=never-print")
    err.resp = SimpleNamespace(status=status)
    return err

def channel_response(cid=CID, playlist=ACTUAL):
    return {"items": [{"id": cid, "contentDetails":
                      {"relatedPlaylists": {"uploads": playlist}}}]}

class Upload404Tests(unittest.TestCase):
    def api(self, pages, metadata):
        api = MagicMock()
        api.playlistItems.return_value.list.return_value.execute.side_effect = pages
        api.channels.return_value.list.return_value.execute.return_value = metadata
        return api

    def fetch(self, api):
        with patch.object(tracker, "youtube", api), patch.object(
                tracker, "load_complete_scan", return_value=tracker._parse_utc_timestamp(SCAN_START)):
            return tracker.fetch_channel_videos(CID, "Fixture Topic")

    def test_recover_official_playlist_and_paginate(self):
        api = self.api([http(404), {"items": [upload("recent001", RECENT)],
                                   "nextPageToken": "next"},
                        {"items": [upload("old000001", OLD)]}], channel_response())
        self.assertEqual([v["video_id"] for v in self.fetch(api)],
                         ["recent001", "old000001"])
        api.channels.return_value.list.assert_called_once_with(part="contentDetails", id=CID)
        calls = api.playlistItems.return_value.list.call_args_list
        self.assertEqual([c.kwargs["playlistId"] for c in calls], [EXPECTED, ACTUAL, ACTUAL])
        self.assertNotIn("pageToken", calls[1].kwargs)
        self.assertEqual(calls[2].kwargs["pageToken"], "next")
        api.search.assert_not_called()

    def test_same_official_playlist_can_recover_transient_404(self):
        api = self.api([http(404), {"items": []}], channel_response(playlist=EXPECTED))
        self.assertEqual(self.fetch(api), [])
        self.assertEqual(api.playlistItems.return_value.list.call_count, 2)

    def test_persistent_404_fails_closed(self):
        api = self.api([http(404), http(404)], channel_response(playlist=EXPECTED))
        with self.assertRaisesRegex(tracker.UploadsPlaylistUnavailable, "Incomplete YouTube channel scan.*HTTP 404.*cutoff withheld") as exc:
            self.fetch(api)
        self.assertNotIn("never-print", str(exc.exception))
        self.assertEqual(api.playlistItems.return_value.list.call_count, 2)

    def test_missing_channel_metadata_not_empty_uploads(self):
        api = self.api([http(404)], {"items": []})
        with self.assertRaisesRegex(tracker.UploadsPlaylistUnavailable, "Incomplete YouTube channel scan.*HTTP 404"):
            self.fetch(api)
        self.assertEqual(api.playlistItems.return_value.list.call_count, 1)

    def test_mismatched_channel_metadata_not_used(self):
        api = self.api([http(404)], channel_response(cid="UCWrong"))
        with self.assertRaisesRegex(RuntimeError, "Incomplete YouTube channel scan") as exc:
            self.fetch(api)
        self.assertNotIsInstance(exc.exception, tracker.UploadsPlaylistUnavailable)
        self.assertEqual(api.playlistItems.return_value.list.call_count, 1)

    def test_metadata_lookup_404_is_channel_specific(self):
        api = self.api([http(404)], channel_response())
        api.channels.return_value.list.return_value.execute.side_effect = http(404)
        with self.assertRaisesRegex(tracker.UploadsPlaylistUnavailable, "HTTP 404") as exc:
            self.fetch(api)
        self.assertNotIn("never-print", str(exc.exception))
        self.assertEqual(api.playlistItems.return_value.list.call_count, 1)
        api.channels.return_value.list.assert_called_once_with(part="contentDetails", id=CID)
        api.search.assert_not_called()

    def test_matching_channel_without_uploads_is_channel_specific(self):
        for metadata in ({"items": [{"id": CID}]},
                         {"items": [{"id": CID, "contentDetails": {}}]},
                         channel_response(playlist=None), channel_response(playlist="")):
            with self.subTest(metadata=metadata):
                api = self.api([http(404)], metadata)
                with self.assertRaisesRegex(tracker.UploadsPlaylistUnavailable, "HTTP 404"):
                    self.fetch(api)
                self.assertEqual(api.playlistItems.return_value.list.call_count, 1)
                api.search.assert_not_called()

    def test_malformed_metadata_is_not_isolated(self):
        for metadata in ({}, {"items": [{}]}, {"items": [{"id": CID, "contentDetails": []}]},
                         channel_response(playlist=[]), channel_response(playlist="invalid id")):
            with self.subTest(metadata=metadata):
                api = self.api([http(404)], metadata)
                with self.assertRaisesRegex(RuntimeError, "HTTP 404") as exc:
                    self.fetch(api)
                self.assertNotIsInstance(exc.exception, tracker.UploadsPlaylistUnavailable)

    def test_no_fallback_for_quota_or_permissions(self):
        api = self.api([http(403)], channel_response())
        with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
            self.fetch(api)
        api.channels.assert_not_called()

    def test_second_page_404_does_not_switch_playlist(self):
        api = self.api([{"items": [upload("recent001", RECENT)], "nextPageToken": "next"},
                        http(404)], channel_response())
        with self.assertRaisesRegex(tracker.UploadsPlaylistUnavailable, "HTTP 404"):
            self.fetch(api)
        api.channels.assert_not_called()

    def test_metadata_request_failure_is_sanitized(self):
        api = self.api([http(404)], channel_response())
        api.channels.return_value.list.return_value.execute.side_effect = http(403)
        with self.assertRaisesRegex(RuntimeError, "HTTP 403") as exc:
            self.fetch(api)
        self.assertNotIn("never-print", str(exc.exception))
        self.assertNotIsInstance(exc.exception, tracker.UploadsPlaylistUnavailable)

    def test_specific_health_alert_for_incomplete_404_scan(self):
        result = classify_error("Traceback (most recent call last):\nRuntimeError: "
                                "Incomplete YouTube channel scan for " + CID +
                                " (HttpError, HTTP 404); cutoff withheld")
        self.assertIsNotNone(result)
        self.assertEqual(result[0], "YouTube uploads playlist unavailable")
        self.assertNotIn(CID, str(result))
        self.assertNotIn("https://", str(result))


# Permanent queue and channel-specific coverage recovery use a simulated
# GitHub Contents ledger; no real Discord or YouTube calls.
import json
import tempfile
from datetime import datetime, timezone
from pathlib import Path
import notification_history as history
from test_durable_remote_delivery_gate import FakeGitHubContents
from test_incomplete_channel_scan import item, details

HEALTHY = "UCHealthyChannel"
BROKEN = "UCBrokenChannel"
VID_A = "healthvid01"
VID_B = "recovervid1"
START = "2026-11-05T00:00:00+00:00"
BASE_PUB = "2026-11-04T23:00:00Z"
FIRST = "2026-11-05T03:00:00Z"
OLDER = "2026-11-05T01:00:00Z"

class DurableChannelGapTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "last_run.json"
        self.path.write_text(json.dumps({
            "last_published_at": BASE_PUB, "last_complete_scan_at": START,
            "pending_videos": [], "held_videos": [],
        }), encoding="utf-8")
        self.fake = FakeGitHubContents()
        self.api = MagicMock()
        self.registry = {HEALTHY: {"title": "Healthy Reactor"},
                         BROKEN: {"title": "Unavailable Reactor"}}
        self.api.channels.return_value.list.return_value.execute.return_value = channel_response(
            cid=BROKEN, playlist="UU" + BROKEN[2:])
        for p in (
            patch.object(history, "_api_request", side_effect=self.fake.request),
            patch.object(history, "HISTORY_ENABLED", True),
            patch.object(tracker, "LAST_RUN_FILE", str(self.path)),
            patch.object(tracker, "DRY_RUN", False),
            patch.object(tracker, "FORCE_SEND_ALL", False),
            patch.object(tracker, "load_tracked_channels", return_value=self.registry),
            patch.object(tracker, "youtube", self.api),
            patch.object(tracker.time, "sleep"),
        ):
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(tracker.requests, "post", return_value=SimpleNamespace(status_code=204))
        self.post = p.start()
        self.addCleanup(p.stop)

    def mock_details(self, *videos):
        self.api.videos.return_value.list.return_value.execute.return_value = {
            "items": [details(v) for v in videos]}

    def page(self, video_id, stamp):
        return {"items": [upload(video_id, stamp, reaction=True)]}

    def broken_first_run(self):
        self.mock_details(item(HEALTHY, VID_A, FIRST))
        self.api.playlistItems.return_value.list.return_value.execute.side_effect = [
            self.page(VID_A, FIRST), http(404), http(404)]
        self.assertEqual([x["video_id"] for x in tracker.run()], [VID_A])
        queue = history.read_reaction_queue()
        self.assertEqual(queue["version"], 2)
        self.assertEqual(queue["channel_scan_gaps"], {BROKEN: START})
        self.assertEqual(self.fake.files["reactions"]["sent_video_ids"], [VID_A])
        self.assertEqual(self.post.call_count, 1)
        return queue

    def test_healthy_channel_continues_and_old_gap_recovers_after_artifact_loss(self):
        first = self.broken_first_run()
        self.path.unlink()
        self.mock_details(item(HEALTHY, VID_A, FIRST), item(BROKEN, VID_B, OLDER))
        self.api.playlistItems.return_value.list.return_value.execute.side_effect = [
            self.page(VID_A, FIRST),
            {"items": [upload("newerother1", FIRST)], "nextPageToken": "older"},
            self.page(VID_B, OLDER)]
        self.assertEqual([x["video_id"] for x in tracker.run()], [VID_B])
        queue = history.read_reaction_queue()
        self.assertEqual(queue["version"], 1)
        self.assertNotIn("channel_scan_gaps", queue)
        self.assertEqual(queue["last_published_at"], FIRST)
        self.assertEqual(self.fake.files["reactions"]["sent_video_ids"], [VID_A, VID_B])
        self.assertEqual(self.post.call_count, 2)

    def test_metadata_404_allows_healthy_delivery_and_later_recovery(self):
        self.mock_details(item(HEALTHY, VID_A, FIRST))
        self.api.channels.return_value.list.return_value.execute.side_effect = http(404)
        self.api.playlistItems.return_value.list.return_value.execute.side_effect = [
            self.page(VID_A, FIRST), http(404)]
        self.assertEqual([x["video_id"] for x in tracker.run()], [VID_A])
        self.assertEqual(history.read_reaction_queue()["channel_scan_gaps"], {BROKEN: START})
        self.assertEqual(self.post.call_count, 1)
        self.path.unlink()
        self.api.channels.return_value.list.return_value.execute.side_effect = None
        self.mock_details(item(HEALTHY, VID_A, FIRST), item(BROKEN, VID_B, OLDER))
        self.api.playlistItems.return_value.list.return_value.execute.side_effect = [
            self.page(VID_A, FIRST), self.page(VID_B, OLDER)]
        self.assertEqual([x["video_id"] for x in tracker.run()], [VID_B])
        self.assertNotIn("channel_scan_gaps", history.read_reaction_queue())
        self.assertEqual(self.fake.files["reactions"]["sent_video_ids"], [VID_A, VID_B])
        self.assertEqual(self.post.call_count, 2)

    def test_later_page_404_keeps_original_channel_anchor(self):
        self.mock_details(item(HEALTHY, VID_A, FIRST))
        self.api.playlistItems.return_value.list.return_value.execute.side_effect = [
            self.page(VID_A, FIRST),
            {"items": [upload(VID_B, OLDER, reaction=True)], "nextPageToken": "two"},
            http(404)]
        self.assertEqual([x["video_id"] for x in tracker.run()], [VID_A])
        self.assertEqual(history.read_reaction_queue()["channel_scan_gaps"], {BROKEN: START})
        self.assertEqual(self.post.call_count, 1)
        self.api.channels.assert_not_called()

    def test_all_channels_unavailable_does_not_advance_or_post(self):
        self.api.channels.return_value.list.return_value.execute.side_effect = http(404)
        self.api.playlistItems.return_value.list.return_value.execute.side_effect = [
            http(404), http(404)]
        tracker.restore_durable_queue()
        before = history.read_reaction_queue()
        with self.assertRaisesRegex(RuntimeError, "No healthy tracked channels"):
            tracker.run()
        self.assertEqual(history.read_reaction_queue(), before)
        self.post.assert_not_called()

    def test_persistent_404_never_advances_affected_anchor(self):
        self.broken_first_run()
        self.api.playlistItems.return_value.list.return_value.execute.side_effect = [
            self.page(VID_A, FIRST), http(404), http(404)]
        self.assertEqual(tracker.run(), [])
        self.assertEqual(history.read_reaction_queue()["channel_scan_gaps"], {BROKEN: START})
        self.assertEqual(self.post.call_count, 1)

    def test_non_404_error_still_blocks_global_checkpoint(self):
        self.broken_first_run()
        prior = history.read_reaction_queue()
        self.api.playlistItems.return_value.list.return_value.execute.side_effect = [
            self.page(VID_A, FIRST), http(403)]
        with self.assertRaisesRegex(RuntimeError, "HTTP 403"):
            tracker.run()
        self.assertEqual(history.read_reaction_queue(), prior)
        self.assertEqual(self.post.call_count, 1)

    def test_legacy_no_scan_anchor_cannot_isolate(self):
        local = json.loads(self.path.read_text())
        local.pop("last_complete_scan_at")
        self.path.write_text(json.dumps(local))
        self.api.playlistItems.return_value.list.return_value.execute.side_effect = [
            self.page(VID_A, FIRST), http(404), http(404)]
        with self.assertRaisesRegex(RuntimeError, "HTTP 404"):
            tracker.run()
        self.post.assert_not_called()

    def test_gap_over_bounded_capacity_stays_unresolved(self):
        self.broken_first_run()
        self.api.playlistItems.return_value.list.return_value.execute.side_effect = [
            self.page(VID_A, FIRST),
            {"items": [upload("recent00001", FIRST)], "nextPageToken": "two"},
            {"items": [upload("recent00002", FIRST)], "nextPageToken": "three"}]
        self.assertEqual(tracker.run(), [])
        self.assertEqual(history.read_reaction_queue()["channel_scan_gaps"], {BROKEN: START})
        self.assertEqual(self.post.call_count, 1)

    def test_dry_run_does_not_commit_gap(self):
        tracker.restore_durable_queue()
        before = self.path.read_bytes()
        prior = history.read_reaction_queue()
        self.mock_details(item(HEALTHY, VID_A, FIRST))
        self.api.playlistItems.return_value.list.return_value.execute.side_effect = [
            self.page(VID_A, FIRST), http(404), http(404)]
        with patch.object(tracker, "DRY_RUN", True):
            self.assertEqual(tracker.run(), [])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(history.read_reaction_queue(), prior)
        self.post.assert_not_called()

    def test_malformed_gap_is_rejected(self):
        base = {"version": 2, "pending_videos": [], "held_videos": [],
                "last_published_at": BASE_PUB, "last_complete_scan_at": START}
        for gaps in ({}, {BROKEN: "bad timestamp"}, {BROKEN: FIRST}, []):
            with self.subTest(gaps=gaps), self.assertRaises(ValueError):
                history._validate_reaction_queue({**base, "channel_scan_gaps": gaps})


if __name__ == "__main__":
    unittest.main()
