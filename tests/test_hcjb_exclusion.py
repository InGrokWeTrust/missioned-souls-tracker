"""Offline tests for exact channel exclusions without changing broad matching."""

import contextlib
import io
import json
import os
import runpy
import tempfile
import unittest
from _mock_delivery import patch_sender_delivery
from pathlib import Path
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

os.environ.setdefault("YOUTUBE_API_KEY", "offline-test-key")
os.environ.setdefault("DISCORD_WEBHOOK_URL", "https://example.invalid/unused")
os.environ.setdefault("HISTORY_ENABLED", "true")

import autoreactions as reactions
import check_live_streams as live
import discover_channels as discovery
from channel_exclusions import EXCLUDED_CHANNEL_IDS, is_excluded_channel


HCJB = "UCtEs-cB4K1XFnXgLrIWW1Zg"
TOPIC = "UCcP_2YD7lJBLXvG0BiccK_A"
MS_TOPIC = "UCfJrJQQDXUtN15Hl8giHA0A"
ALLEX = "UC_3F20laOQoBGwjTPUjcreQ"
TRISTAN = "UCucnXR4qmpfnEsPUMSnE_Gw"
OTHER_TOPIC = "UCAnotherGeneratedTopic"
GOOD = "UCExampleNormalReactor"


def search_item(channel_id, channel_title="HCJB Music Reaction", title="Missioned Souls - Black Velvet reviews"):
    return {
        "id": {"videoId": "test-video"},
        "snippet": {
            "channelId": channel_id,
            "channelTitle": channel_title,
            "title": title,
            "publishedAt": "2026-10-23T08:00:00Z",
            "liveBroadcastContent": "live",
            "thumbnails": {"medium": {"url": "https://example.invalid/test.jpg"}},
        }
    }


class HCJBExclusionTests(unittest.TestCase):
    def setUp(self):
        patch_sender_delivery(self, reactions, live)

    def test_exact_id_only_not_broad_title_keyword_ban(self):
        self.assertEqual(EXCLUDED_CHANNEL_IDS, frozenset({HCJB, TOPIC, MS_TOPIC, ALLEX, TRISTAN}))
        self.assertTrue(is_excluded_channel(ALLEX, "Renamed Reactor"))
        self.assertTrue(is_excluded_channel(TRISTAN, "Renamed Reactor"))
        self.assertFalse(is_excluded_channel(GOOD, "Tristan Reacts"))
        self.assertFalse(is_excluded_channel(GOOD, "Allex Rodrigues"))
        self.assertTrue(is_excluded_channel(HCJB))
        self.assertFalse(is_excluded_channel(GOOD))
        self.assertFalse(is_excluded_channel("HCJB Music Reaction"))
        self.assertTrue(reactions.is_missioned_souls_reaction(
            "Black Velvet - Alannah Myles, Missioned Souls - NeVre reviews"))
        self.assertTrue(reactions.is_missioned_souls_reaction(
            "MISSIONED SOULS Alannah Myles | BLACK VELVET COVER"))

    def test_old_tracked_registry_hcjb_filtered_at_load(self):
        with tempfile.TemporaryDirectory() as folder:
            registry = Path(folder) / "tracked.json"
            registry.write_text(json.dumps({"channels": {
                HCJB: {"title": "HCJB Music Reaction"},
                ALLEX: {"title": "Allex Rodrigues"},
                TRISTAN: {"title": "Tristan Reacts"},
                GOOD: {"title": "My Reactor"},
            }}), encoding="utf-8")
            with patch.object(reactions, "TRACKED_CHANNELS_FILE", str(registry)):
                found = reactions.load_tracked_channels()
            self.assertEqual(set(found), {GOOD})

    def test_discovery_drops_hcjb_but_keeps_other_video_hits(self):
        fake = MagicMock()
        fake.search.return_value.list.return_value.execute.return_value = {
            "items": [search_item(HCJB), search_item(ALLEX, "Allex Rodrigues"),
                      search_item(TRISTAN, "Tristan Reacts"),
                      search_item(GOOD, "NeVre Music Reviews")]
        }
        with patch.object(discovery, "youtube", fake):
            found = discovery.discover_channels()
        self.assertEqual(found, {GOOD: "NeVre Music Reviews"})
        self.assertEqual(fake.search.return_value.list.call_args_list[0].kwargs["q"],
                         '"Missioned Souls"')
        self.assertEqual(fake.search.return_value.list.call_args_list[1].kwargs["q"],
                         '"Missioned Soul"')

    def test_discovery_prunes_hcjb_from_existing_registry(self):
        with tempfile.TemporaryDirectory() as folder:
            registry = Path(folder) / "tracked.json"
            registry.write_text(json.dumps({"channels": {
                HCJB: {"title": "HCJB Music Reaction", "last_seen_at": "2026-10-23T08:00:00Z"},
                GOOD: {"title": "My Reactor", "last_seen_at": "2026-10-23T08:00:00Z"},
            }}), encoding="utf-8")
            mock_youtube = MagicMock()
            mock_youtube.search.return_value.list.return_value.execute.return_value = {"items": []}
            with patch.dict(os.environ, {"TRACKED_CHANNELS_FILE": str(registry)}), patch(
                "googleapiclient.discovery.build", return_value=mock_youtube
            ), contextlib.redirect_stdout(io.StringIO()):
                runpy.run_path(discovery.__file__, run_name="__main__")
            saved = json.loads(registry.read_text(encoding="utf-8"))["channels"]
            self.assertEqual(set(saved), {GOOD})

    def test_removed_channels_block_live_search_and_direct_senders(self):
        for cid in (ALLEX, TRISTAN):
            with self.subTest(channel=cid):
                fake = MagicMock()
                fake.search.return_value.list.return_value.execute.return_value = {
                    "items": [search_item(cid, "Renamed Reactor")]
                }
                with patch.object(live, "youtube", fake):
                    self.assertEqual(live.find_active_live_streams(), [])
                fake.videos.assert_not_called()
                for sender in (reactions, live):
                    with self.subTest(sender=sender.__name__), patch.object(sender.requests, "post") as post:
                        self.assertEqual(sender.send_to_discord([{"channel_id": cid, "video_id": "excluded-video"}]), [])
                        post.assert_not_called()

    def test_reaction_final_delivery_guard_blocks_hcjb(self):
        # The final safety check must block even if a test/direct caller
        # bypasses the registry and calls the sender with an HCJB video.
        with patch.object(reactions.requests, "post") as post, patch.object(
            reactions, "save_ids") as history:
            result = reactions.send_to_discord([{"channel_id": HCJB, "video_id": "x"}])
        self.assertEqual(result, [])
        post.assert_not_called()
        history.assert_not_called()

    def test_reaction_run_defends_against_bypassed_channel_scan(self):
        video = {
            "channel_id": HCJB, "video_id": "hcbj-test",
            "published_at": "2026-10-23T08:00:00Z", "title": "Missioned Souls reviews",
        }
        with patch.object(reactions, "read_ids", return_value=set()), patch.object(
            reactions, "load_last_run", return_value="2026-10-23T07:00:00Z"
        ), patch.object(reactions, "get_reactions_with_stats",
            return_value=([video], datetime.now(timezone.utc))
        ), patch.object(reactions.requests, "post") as post:
            result = reactions.run()
        self.assertEqual(result, [])
        post.assert_not_called()

    def test_live_search_ignores_hcjb_by_uploader_id(self):
        fake = MagicMock()
        fake.search.return_value.list.return_value.execute.return_value = {
            "items": [search_item(HCJB),
                      search_item(GOOD, "Other Reactor", "Missioned Souls live reaction")]
        }
        # Search results must now be reconfirmed against live metadata.
        fake.videos.return_value.list.return_value.execute.return_value = {
            "items": [{
                "id": "test-video",
                "snippet": {
                    "channelId": GOOD,
                    "channelTitle": "Other Reactor",
                    "title": "Missioned Souls live reaction",
                    "liveBroadcastContent": "live",
                    "thumbnails": {"medium": {
                        "url": "https://i.ytimg.com/vi/test-video/hqdefault.jpg"}},
                },
                "liveStreamingDetails": {
                    "actualStartTime": "2026-10-23T08:00:00Z",
                },
            }]
        }
        with patch.object(live, "youtube", fake):
            found = live.find_active_live_streams()
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["channel_id"], GOOD)

    def test_live_final_delivery_guard_blocks_hcjb(self):
        with patch.object(live.requests, "post") as post, patch.object(
            live, "save_ids") as history:
            result = live.send_to_discord([{"channel_id": HCJB, "video_id": "x"}])
        self.assertEqual(result, [])
        post.assert_not_called()
        history.assert_not_called()

    def test_live_run_defends_against_bypassed_search(self):
        stream = {
            "channel_id": HCJB, "video_id": "hcjb-live-test",
            "published_at": "2026-10-23T08:00:00Z", "title": "Missioned Souls live",
        }
        with patch.object(live, "read_ids", return_value=set()), patch.object(
            live, "load_state", return_value=([], None)
        ), patch.object(live, "find_active_live_streams", return_value=[stream]
        ), patch.object(live.requests, "post") as post, patch.object(
            live, "save_state") as save:
            result = live.run()
        self.assertEqual(result, [])
        post.assert_not_called()
        save.assert_called_once()


class ReleaseTopicExclusionTests(unittest.TestCase):
    def setUp(self):
        patch_sender_delivery(self, reactions, live)

    def test_exact_topic_id_only(self):
        self.assertTrue(is_excluded_channel(TOPIC))
        self.assertFalse(is_excluded_channel(GOOD))
        self.assertFalse(is_excluded_channel("Release - Topic"))

    def test_reaction_loader_skips_topic_preserves_other_channel(self):
        with tempfile.TemporaryDirectory() as folder:
            registry = Path(folder) / "tracked.json"
            registry.write_text(json.dumps({"channels": {
                TOPIC: {"title": "Release - Topic"},
                GOOD: {"title": "Release - Topic Reviews"},
                HCJB: {"title": "HCJB Music Reaction"},
            }}), encoding="utf-8")
            with patch.object(reactions, "TRACKED_CHANNELS_FILE", str(registry)):
                found = reactions.load_tracked_channels()
            self.assertEqual(set(found), {GOOD})

    def test_discovery_drops_topic_and_its_handoff(self):
        fake = MagicMock()
        fake.search.return_value.list.return_value.execute.return_value = {
            "items": [search_item(TOPIC, "Release - Topic"),
                      search_item(GOOD, "Release - Topic Reviews")]
        }
        with patch.object(discovery, "youtube", fake):
            found, handoff = discovery.discover_channels(include_videos=True)
        self.assertEqual(found, {GOOD: "Release - Topic Reviews"})
        self.assertNotIn(TOPIC, handoff)
        self.assertIn(GOOD, handoff)

    def test_discovery_prunes_topic_preserves_existing_reactor(self):
        with tempfile.TemporaryDirectory() as folder:
            registry = Path(folder) / "tracked.json"
            registry.write_text(json.dumps({"channels": {
                TOPIC: {"title": "Release - Topic", "last_seen_at": "2026-11-27T08:00:00Z"},
                GOOD: {"title": "My Reactor", "last_seen_at": "2026-11-27T08:00:00Z"},
            }}), encoding="utf-8")
            mock_youtube = MagicMock()
            mock_youtube.search.return_value.list.return_value.execute.return_value = {"items": []}
            with patch.dict(os.environ, {"TRACKED_CHANNELS_FILE": str(registry)}), patch(
                "googleapiclient.discovery.build", return_value=mock_youtube
            ), contextlib.redirect_stdout(io.StringIO()):
                runpy.run_path(discovery.__file__, run_name="__main__")
            saved = json.loads(registry.read_text(encoding="utf-8"))["channels"]
            self.assertEqual(set(saved), {GOOD})

    def test_reaction_and_live_final_guards_block_topic(self):
        for sender in (reactions, live):
            with self.subTest(sender=sender.__name__), patch.object(
                sender.requests, "post") as post, patch.object(sender, "save_ids") as saved:
                self.assertEqual(sender.send_to_discord([
                    {"channel_id": TOPIC, "video_id": "topic-video"}
                ]), [])
                post.assert_not_called()
                saved.assert_not_called()

    def test_live_search_drops_topic(self):
        fake = MagicMock()
        fake.search.return_value.list.return_value.execute.return_value = {
            "items": [search_item(TOPIC, "Release - Topic")]
        }
        with patch.object(live, "youtube", fake):
            self.assertEqual(live.find_active_live_streams(), [])
        fake.videos.assert_not_called()


class GeneratedTopicPolicyTests(unittest.TestCase):
    def setUp(self):
        patch_sender_delivery(self, reactions, live)

    def test_exact_new_blocker_excluded_even_after_rename(self):
        self.assertTrue(is_excluded_channel(MS_TOPIC, "Renamed channel"))

    def test_conventional_suffix_only_case_insensitive(self):
        for title in ("Artist - Topic", "Artist - TOPIC  ", "Missioned souls - Topic"):
            with self.subTest(title=title):
                self.assertTrue(is_excluded_channel(OTHER_TOPIC, title))
        for title in ("Topic Reactions", "Artist Topic", "Artist - Topic Reviews",
                      "Topic", " - Topic", "", None):
            with self.subTest(title=title):
                self.assertFalse(is_excluded_channel(GOOD, title))
        self.assertFalse(is_excluded_channel(GOOD))

    def test_discovery_rejects_new_topic_before_handoff(self):
        fake = MagicMock()
        fake.search.return_value.list.return_value.execute.return_value = {
            "items": [search_item(OTHER_TOPIC, "Artist - Topic"),
                      search_item(MS_TOPIC, "Renamed"),
                      search_item(GOOD, "Topic Reaction Reviews")]}
        with patch.object(discovery, "youtube", fake):
            found, handoff = discovery.discover_channels(include_videos=True)
        self.assertEqual(found, {GOOD: "Topic Reaction Reviews"})
        self.assertEqual(set(handoff), {GOOD})

    def test_registry_loader_filters_modern_and_legacy_topic_names(self):
        with tempfile.TemporaryDirectory() as folder:
            registry = Path(folder) / "tracked.json"
            registry.write_text(json.dumps({"channels": {
                MS_TOPIC: {"title": "Renamed"},
                OTHER_TOPIC: {"title": "Artist - Topic"},
                "UCAnotherLegacy": "Legacy Artist - TOPIC ",
                GOOD: "Topic Reaction Reviews",
            }}), encoding="utf-8")
            with patch.object(reactions, "TRACKED_CHANNELS_FILE", str(registry)):
                self.assertEqual(reactions.load_tracked_channels(), {GOOD: "Topic Reaction Reviews"})

    def test_discovery_prunes_legacy_and_modern_topic_preserves_reactor(self):
        original = {OTHER_TOPIC: {"title": "Artist - Topic"},
                    "UCAnotherLegacy": "Legacy - Topic",
                    MS_TOPIC: {"title": "Renamed"},
                    GOOD: {"title": "Topic Reaction Reviews", "custom": {"keep": True}}}
        with patch.object(discovery, "load_tracked_channels", return_value=(original, None)), patch.object(
            discovery, "discover_channels", return_value=({}, {})
        ), patch.object(discovery, "save_tracked_channels") as save:
            discovery.run_discovery()
        self.assertEqual(save.call_args.args[0],
                         {GOOD: {"title": "Topic Reaction Reviews", "custom": {"keep": True}}})

    def test_live_search_skips_topic_without_details_request(self):
        fake = MagicMock()
        fake.search.return_value.list.return_value.execute.return_value = {
            "items": [search_item(OTHER_TOPIC, "Artist - Topic")]}
        with patch.object(live, "youtube", fake):
            self.assertEqual(live.find_active_live_streams(), [])
        fake.videos.assert_not_called()

    def test_direct_senders_never_post_topic_channel(self):
        for sender in (reactions, live):
            with self.subTest(sender=sender.__name__), patch.object(
                sender.requests, "post") as post:
                self.assertEqual(sender.send_to_discord([
                    {"channel_id": OTHER_TOPIC, "channel": "Artist - Topic", "video_id": "topic-video"}
                ]), [])
                post.assert_not_called()

    def test_live_metadata_renamed_topic_blocked(self):
        fake = MagicMock()
        fake.search.return_value.list.return_value.execute.return_value = {
            "items": [search_item(OTHER_TOPIC, "Artist")]}
        fake.videos.return_value.list.return_value.execute.return_value = {
            "items": [{"id": "test-video", "snippet": {
                "channelId": OTHER_TOPIC, "channelTitle": "Artist - Topic",
                "title": "Missioned Souls live reaction", "liveBroadcastContent": "live",
                "thumbnails": {"medium": {"url": "https://i.ytimg.com/vi/test-video/hqdefault.jpg"}}},
                "liveStreamingDetails": {"actualStartTime": "2026-12-05T00:00:00Z"}}]}
        with patch.object(live, "youtube", fake):
            self.assertEqual(live.find_active_live_streams(), [])


if __name__ == "__main__":
    unittest.main()
