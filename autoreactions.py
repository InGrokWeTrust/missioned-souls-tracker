import os
import time
import json
import re
import requests
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from googleapiclient.discovery import build
from notification_history import (read_ids, save_ids, reserve_delivery,
                                  confirm_delivery, reject_delivery,
                                  read_reaction_queue, save_reaction_queue,
                                  validate_channel_scan_gaps)
from channel_exclusions import is_excluded_channel
from discovery_video_handoff import handoff_for_scan
from thumbnail_policy import select_thumbnail, valid_thumbnail, require_thumbnails
from video_release_policy import is_published_vod
from reaction_name_policy import title_mentions_band
from tracked_channel_registry import read_registry

# ================== READ CONFIG FROM ENVIRONMENT ==================
API_KEY = os.environ.get("YOUTUBE_API_KEY")
if not API_KEY:
    raise ValueError("Missing YOUTUBE_API_KEY environment variable")

CHANNEL_NAME = os.environ.get("CHANNEL_NAME", "Missioned Souls")
MAX_TO_SEND = int(os.environ.get("MAX_TO_SEND", "10"))
# 50 uploads cost the same one API unit as five; the legacy config
# cannot narrow the recovery window. An additional page is conditional.
MAX_VIDEOS_PER_CHANNEL = 50
MAX_UPLOAD_PAGES_PER_CHANNEL = 2
FORCE_SEND_ALL = os.environ.get("FORCE_SEND_ALL", "false").lower() == "true"
DRY_RUN = os.environ.get("DRY_RUN", "false").strip().lower() == "true"
LAST_RUN_FILE = os.environ.get("LAST_RUN_FILE", "last_run.json")
TRACKED_CHANNELS_FILE = os.environ.get("TRACKED_CHANNELS_FILE", "tracked_channels.json")
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL")
if not DISCORD_WEBHOOK_URL:
    raise ValueError("Missing DISCORD_WEBHOOK_URL environment variable")

# ===========================================

AUCKLAND_TZ = ZoneInfo("Pacific/Auckland")

youtube = build('youtube', 'v3', developerKey=API_KEY)


# Keep the legacy timestamp as a discovery cutoff. Exact video IDs persist
# across capped batches, failures and changes in a channel's newest uploads.
# This queue does not classify reactions or perform generic historical backfill.
MAX_HELD_VODS = 200
MAX_PENDING_VODS = 2000


def _read_bookmark():
    try:
        with open(LAST_RUN_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError("Invalid last-run bookmark (expected object)")
    value = data.get('last_published_at')
    if value is not None and (not isinstance(value, str) or not value):
        raise ValueError("Invalid last_published_at in bookmark")
    return data


def _queue_snapshot(data):
    """Only queue identities and coverage timestamps enter permanent history.

    Local Discord attempt markers remain separate and never count as delivery.
    """
    snapshot = {
        "version": 1,
        "pending_videos": data.get("pending_videos", []),
        "held_videos": data.get("held_videos", []),
        "last_published_at": data.get("last_published_at"),
        "last_complete_scan_at": data.get("last_complete_scan_at"),
    }
    gaps = validate_channel_scan_gaps(data.get("channel_scan_gaps", {}),
                                      snapshot["last_complete_scan_at"])
    if gaps:
        snapshot["version"] = 2
        snapshot["channel_scan_gaps"] = gaps
    return snapshot


def _save_queue_and_bookmark(data):
    """Commit remote queue BEFORE local artifact, timestamp, or Discord POST."""
    if DRY_RUN:
        return
    save_reaction_queue(_queue_snapshot(data))
    _save_bookmark(data)


def restore_durable_queue():
    """Recover the saved pending/held IDs even if the Actions artifact is gone.

    First upgraded run must migrate a valid existing artifact. Once seeded,
    the remote queue is authoritative and never reset from a missing/stale
    artifact. Delivery history is read independently before this function.
    """
    remote = read_reaction_queue()
    if remote is None:
        # A missing artifact during migration is not a fresh installation.
        # It could contain pending/unpublished video IDs: fail closed.
        local = _read_bookmark()
        if not local.get("last_published_at"):
            raise RuntimeError(
                "Durable reaction queue not initialized and original bookmark "
                "unavailable; restore a validated artifact before retrying"
            )
        if not DRY_RUN:
            save_reaction_queue(_queue_snapshot(local))
            print("💾 Seeded durable reaction queue from existing bookmark")
        return
    if DRY_RUN:
        # Never preview from a missing/stale artifact when the authoritative
        # queue differs. A preview must not silently omit pending videos, and
        # DRY_RUN must not create/restore local files.
        try:
            local = _read_bookmark()
        except (ValueError, json.JSONDecodeError, UnicodeError) as exc:
            raise RuntimeError(
                "DRY RUN: invalid local bookmark; restore artifact before preview"
            ) from exc
        if _queue_snapshot(local) != remote:
            raise RuntimeError(
                "DRY RUN: local artifact differs from durable queue; "
                "restore the artifact before preview"
            )
        print("🧪 DRY RUN: durable reaction queue verified; bookmark unchanged")
        return
    # With remote state present, it is safe to rebuild a missing or corrupt
    # local artifact. Remote unresolved delivery markers were checked first.
    try:
        local = _read_bookmark()
    except (ValueError, json.JSONDecodeError, UnicodeError):
        local = {}
    merged = dict(local)
    for key in ("pending_videos", "held_videos",
                "last_published_at", "last_complete_scan_at", "channel_scan_gaps"):
        if remote.get(key) is None:
            merged.pop(key, None)
        else:
            merged[key] = remote[key]
    if merged != local:
        _save_bookmark(merged)
        print("📬 Recovered pending/held VODs and cutoffs from permanent GitHub history")


def load_last_run():
    return _read_bookmark().get('last_published_at')


def _parse_utc_timestamp(value):
    if not isinstance(value, str) or not value:
        raise ValueError("Invalid UTC timestamp")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError("Invalid UTC timestamp") from exc
    if dt.tzinfo is None:
        raise ValueError("UTC timestamp lacks timezone")
    return dt.astimezone(timezone.utc)


def load_complete_scan():
    value = _read_bookmark().get("last_complete_scan_at")
    return _parse_utc_timestamp(value) if value is not None else None


def load_channel_scan_gaps():
    data = _read_bookmark()
    return validate_channel_scan_gaps(data.get("channel_scan_gaps", {}),
                                      data.get("last_complete_scan_at"))


def save_complete_scan(run_start, *, scan_gaps=None):
    """Advance healthy coverage only with unresolved anchors retained."""
    if DRY_RUN:
        return
    data = _read_bookmark()
    current = run_start.astimezone(timezone.utc)
    previous = load_complete_scan()
    if previous is not None and current < previous:
        raise RuntimeError("Complete-scan time moved backwards; refusing checkpoint")
    data["last_complete_scan_at"] = current.isoformat()
    if scan_gaps is not None:
        if scan_gaps:
            data["channel_scan_gaps"] = scan_gaps
        else:
            data.pop("channel_scan_gaps", None)
    _save_queue_and_bookmark(data)
    if data.get("channel_scan_gaps"):
        print(f"💾 Healthy uploads scan checkpoint saved; {len(data['channel_scan_gaps'])} unresolved channel gap(s) retained")
    else:
        print("💾 Complete YouTube uploads scan checkpoint saved")


def load_held_videos():
    """Read only explicitly deferred uploads, never inferred old reactions."""
    values = _read_bookmark().get('held_videos', [])
    if not isinstance(values, list) or len(values) > MAX_HELD_VODS:
        raise ValueError("Invalid held-video bookmark")
    out = []
    seen = set()
    for entry in values:
        if not isinstance(entry, dict):
            raise ValueError("Invalid held-video record")
        cid, vid, stamp = (entry.get('channel_id'), entry.get('video_id'),
                           entry.get('published_at'))
        if not all(isinstance(v, str) and v for v in (cid, vid, stamp)):
            raise ValueError("Invalid held-video identity")
        if vid not in seen:
            out.append({'channel_id': cid, 'video_id': vid,
                        'published_at': stamp})
            seen.add(vid)
    return out


def load_pending_videos():
    """Restore already-discovered, unsent VOD IDs for recheck after each run."""
    values = _read_bookmark().get('pending_videos', [])
    if not isinstance(values, list) or len(values) > MAX_PENDING_VODS:
        raise ValueError("Invalid pending-video bookmark")
    result, seen = [], set()
    for entry in values:
        if not isinstance(entry, dict):
            raise ValueError("Invalid pending-video record")
        cid, vid, stamp = (entry.get('channel_id'), entry.get('video_id'),
                           entry.get('published_at'))
        if not all(isinstance(v, str) and v for v in (cid, vid, stamp)):
            raise ValueError("Invalid pending-video identity")
        if vid in seen:
            raise ValueError("Duplicate pending-video identity")
        seen.add(vid)
        result.append({'channel_id': cid, 'video_id': vid,
                       'published_at': stamp})
    return result


def _save_bookmark(data):
    """Atomic bookmark update; preserve both pending and held IDs."""
    if DRY_RUN:
        print("🧪 DRY RUN: bookmark write suppressed")
        return
    temporary = LAST_RUN_FILE + ".tmp"
    try:
        with open(temporary, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, LAST_RUN_FILE)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)



# Saved in the same bookmark artifact as pending/held videos. This marker
# is written BEFORE attempting Discord, since HTTP timeouts and GitHub 5xx
# can leave delivery status ambiguous.
UNCERTAIN_DELIVERY_KEY = "unconfirmed_discord_video_id"


def _unconfirmed_discord_video_id():
    value = _read_bookmark().get(UNCERTAIN_DELIVERY_KEY)
    if value is not None and (not isinstance(value, str)
                              or not value or len(value) > 128):
        raise ValueError("Invalid unconfirmed Discord delivery marker")
    return value


def mark_discord_attempt(video_id):
    """Persist a single in-flight ID before the irreversible webhook POST."""
    if DRY_RUN:
        raise RuntimeError("DRY RUN: Discord delivery attempt is disabled")
    if not isinstance(video_id, str) or not video_id or len(video_id) > 128:
        raise ValueError("Invalid Discord delivery attempt ID")
    data = _read_bookmark()
    if data.get(UNCERTAIN_DELIVERY_KEY) is not None:
        raise RuntimeError("Unreconciled Discord delivery attempt; refusing another POST")
    data[UNCERTAIN_DELIVERY_KEY] = video_id
    _save_bookmark(data)


def clear_discord_attempt(video_id):
    """Remove the marker only after durable acknowledgement or explicit rejection."""
    data = _read_bookmark()
    if data.get(UNCERTAIN_DELIVERY_KEY) != video_id:
        raise RuntimeError("Discord delivery marker mismatch; refusing to clear")
    del data[UNCERTAIN_DELIVERY_KEY]
    _save_bookmark(data)


def check_unconfirmed_discord_attempt(confirmed_ids):
    """Fail closed unless the remote ledger proves the prior attempt was recorded.

    A pre-POST marker is not proof that Discord accepted the message.
    Never append it to the delivered ledger without independent evidence.
    """
    video_id = _unconfirmed_discord_video_id()
    if video_id is None:
        return
    if video_id in confirmed_ids:
        clear_discord_attempt(video_id)
        print("✅ Previously uncertain Discord attempt confirmed by durable history")
        return
    raise RuntimeError(
        "Unreconciled Discord delivery attempt: verify the Discord post and "
        "confirmed-ID history before resuming automated notifications"
    )


def save_last_run(published_at):
    """Save original timestamp while retaining deferred releases."""
    data = _read_bookmark()
    data['last_published_at'] = published_at
    _save_queue_and_bookmark(data)
    print(f"💾 Updated {LAST_RUN_FILE} → {published_at[:10]}")


def save_held_videos(held):
    """Hold only unpublished or missing-thumbnail videos for retry."""
    if len(held) > MAX_HELD_VODS:
        raise RuntimeError("Held-video limit reached; refusing to lose an upload")
    data = _read_bookmark()
    data['held_videos'] = list(held.values())
    _save_queue_and_bookmark(data)
    print(f"💾 Retained {len(held)} waiting VODs for publication/thumbnail retry")


def save_notification_queue(held, pending):
    """Atomically persist both kinds of unsent IDs before the first webhook.

    A queue-capacity failure must happen before any Discord notifications,
    never after a bookmark advances past another unsent video.
    """
    if len(held) > MAX_HELD_VODS or len(pending) > MAX_PENDING_VODS:
        raise RuntimeError("Notification queue capacity reached; retaining saved state")
    if set(held) & set(pending):
        raise RuntimeError("A video cannot be both held and ready in the pending queue")
    data = _read_bookmark()
    data['held_videos'] = list(held.values())
    data['pending_videos'] = list(pending.values())
    _save_queue_and_bookmark(data)
    print(f"💾 Unsent queue saved: {len(pending)} ready, {len(held)} waiting")


def load_tracked_channels():
    """Never treat corrupt or absent established channel data as zero channels."""
    channels = read_registry(TRACKED_CHANNELS_FILE)["channels"]
    # Filter exact IDs and conventional Topic names without mutating the registry.
    return {cid: info for cid, info in channels.items()
            if not is_excluded_channel(cid, info.get("title") if isinstance(info, dict) else info)}

def parse_duration(duration_str):
    if not duration_str:
        return 0
    pattern = r'PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?'
    match = re.match(pattern, duration_str)
    if not match:
        return 0
    hours = int(match.group(1) or 0)
    minutes = int(match.group(2) or 0)
    seconds = int(match.group(3) or 0)
    return hours * 3600 + minutes * 60 + seconds


def is_missioned_souls_reaction(title):
    """Match singular or plural Missioned Soul(s) as whole words."""
    return title_mentions_band(title, channel_name=CHANNEL_NAME)


def is_archived_livestream(video):
    """Return True if the video has livestream details (active, upcoming, or archived)."""
    return video.get('live_streaming_details') is not None


def is_short_or_too_short(video):
    title_lower = video.get('title', '').lower()

    # 1. Prefer explicit Shorts labels; generic words in unrelated titles should not match.
    if re.search(r"#shorts?\b|\bshorts\b", title_lower):
        return True

    # 2. Keep ALL livestreams — active, upcoming, or archived
    if is_archived_livestream(video):
        return False

    # 3. Keep live/upcoming detected via snippet liveBroadcastContent
    if video.get('live_broadcast_content') in ('live', 'upcoming'):
        return False

    duration = video.get('duration_sec', 0)

    # 4. Keep videos with unknown duration (safer than dropping them)
    if duration == 0:
        return False

    # 5. Filter confirmed short videos
    return duration < 120


def classify_filter_reason(video):
    """Return a short reason string for why a video was filtered."""
    title_lower = video.get('title', '').lower()

    if re.search(r"#shorts?\b|\bshorts\b", title_lower):
        return "marked as Short"

    duration = video.get('duration_sec', 0)
    if duration > 0 and duration < 120:
        return f"too short ({duration}s)"

    return "unknown"


def humanize_ago(published_at_iso, now=None):
    if now is None:
        now = datetime.now(timezone.utc)

    try:
        ts = published_at_iso.replace('Z', '+00:00')
        published = datetime.fromisoformat(ts)
    except Exception:
        return "unknown"

    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)

    delta = now - published
    seconds = int(delta.total_seconds())

    if seconds < 0:
        return "just now"
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        h = seconds // 3600
        m = (seconds % 3600) // 60
        return f"{h}h {m}m ago" if m else f"{h}h ago"
    d = seconds // 86400
    h = (seconds % 86400) // 3600
    return f"{d}d {h}h ago" if h else f"{d}d ago"


def format_published_time(published_at_iso):
    """Return the absolute publish time in Pacific/Auckland timezone (e.g. '6:18 PM')."""
    try:
        ts = published_at_iso.replace('Z', '+00:00')
        dt = datetime.fromisoformat(ts)

        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)

        # Convert to Pacific/Auckland
        local_dt = dt.astimezone(AUCKLAND_TZ)
        return local_dt.strftime('%I:%M %p %Z').lstrip('0')
    except Exception:
        return ""


class UploadsPlaylistUnavailable(RuntimeError):
    """A channel-specific uploads 404 with coverage retained for retry."""


class ChannelCatchupCapacityExceeded(RuntimeError):
    """The bounded upload pages do not reach this channel's recovery anchor."""


def fetch_channel_videos(channel_id, channel_title):
    """Fetch 50 uploads for one quota unit; paginate only a recent burst."""
    uploads_playlist_id = "UU" + channel_id[2:]
    complete_scan = load_complete_scan()
    gap = load_channel_scan_gaps().get(channel_id)
    if gap is not None:
        complete_scan = _parse_utc_timestamp(gap)
    videos = []
    seen_ids = set()
    next_token = None
    tokens_seen = set()

    for page in range(MAX_UPLOAD_PAGES_PER_CHANNEL):
        args = {"part": "snippet,contentDetails",
                "playlistId": uploads_playlist_id,
                "maxResults": MAX_VIDEOS_PER_CHANNEL}
        if next_token is not None:
            args["pageToken"] = next_token
        isolatable_404 = False
        try:
            try:
                response = youtube.playlistItems().list(**args).execute()
            except Exception as initial:
                status = getattr(getattr(initial, "resp", None), "status", None)
                if status != 404:
                    raise
                # A later-page 404 is also channel-specific. Do not reuse a
                # pagination token for another playlist or report partial
                # coverage as complete; retry from the saved channel anchor.
                if page != 0:
                    isolatable_404 = True
                    raise
                # The channel metadata lookup itself can return 404 when the
                # channel is unavailable. Other HTTP errors remain fatal.
                isolatable_404 = True
                metadata = youtube.channels().list(
                    part="contentDetails", id=channel_id
                ).execute()
                # Malformed or mismatched successful metadata is not evidence
                # of a channel-specific outage. Fail closed in those cases.
                isolatable_404 = False
                items = metadata.get("items") if isinstance(metadata, dict) else None
                if isinstance(items, list) and not items:
                    isolatable_404 = True
                    raise
                if not isinstance(items, list) or len(items) != 1:
                    raise
                channel = items[0]
                if not isinstance(channel, dict) or channel.get("id") != channel_id:
                    raise
                details = channel.get("contentDetails")
                if details is not None and not isinstance(details, dict):
                    raise
                related = details.get("relatedPlaylists") if details is not None else None
                if related is not None and not isinstance(related, dict):
                    raise
                official = related.get("uploads") if related is not None else None
                # A verified channel may have no exposed uploads playlist.
                # The original 404 still represents incomplete coverage,
                # not an empty playlist. Preserve this channel for retry.
                if official is None or official == "":
                    isolatable_404 = True
                    raise
                if (not isinstance(official, str)
                        or len(official) > 128 or any(c.isspace() for c in official)):
                    raise
                uploads_playlist_id = official
                args["playlistId"] = official
                print(f"⚠️ Uploads playlist returned HTTP 404; retrying official playlist for {channel_id}")
                # One bounded retry, including when the official ID is the
                # same. A second failure is still an incomplete scan.
                isolatable_404 = True
                response = youtube.playlistItems().list(**args).execute()
        except Exception as exc:
            # Never include raw exceptions: their API URLs may contain keys.
            status = getattr(getattr(exc, "resp", None), "status", None)
            code = str(status) if isinstance(status, int) else "unknown"
            error_type = UploadsPlaylistUnavailable if isolatable_404 and status == 404 else RuntimeError
            raise error_type(
                f"Incomplete YouTube channel scan for {channel_id} "
                f"({type(exc).__name__}, HTTP {code}); cutoff withheld"
            ) from None
        if not isinstance(response, dict) or not isinstance(response.get("items"), list):
            raise RuntimeError(
                f"Incomplete YouTube channel scan for {channel_id} "
                "(invalid uploads response); cutoff withheld"
            )

        items = response["items"]
        token = response.get("nextPageToken")
        if token is not None and (not isinstance(token, str) or not token):
            raise RuntimeError(
                f"Incomplete YouTube channel scan for {channel_id} "
                "(invalid page token); cutoff withheld"
            )
        reached_anchor = False
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get("snippet"), dict):
                raise RuntimeError(
                    f"Incomplete YouTube channel scan for {channel_id} "
                    "(invalid playlist item); cutoff withheld"
                )
            snippet = item["snippet"]
            content = item.get("contentDetails") or {}
            published = content.get("videoPublishedAt") or snippet.get("publishedAt")
            if complete_scan is not None:
                try:
                    if _parse_utc_timestamp(published) <= complete_scan:
                        reached_anchor = True
                except ValueError:
                    raise RuntimeError(
                        f"Incomplete YouTube channel scan for {channel_id} "
                        "(invalid publication timestamp); cutoff withheld"
                    ) from None
            video_id = content.get("videoId") or snippet.get("resourceId", {}).get("videoId")
            if not video_id or video_id in seen_ids:
                continue
            seen_ids.add(video_id)
            videos.append({
                'title': snippet['title'],
                'video_id': video_id,
                'channel': channel_title,
                'channel_id': channel_id,
                'published_at': published,
                'url': f"https://youtu.be/{video_id}",
                'thumbnail': snippet.get('thumbnails', {}).get('medium', {}).get('url'),
                'live_broadcast_content': snippet.get('liveBroadcastContent', 'none'),
                'live_streaming_details': None
            })

        # A legacy bookmark establishes the new coverage anchor only after
        # this first full scan. Do not trigger speculative historical backfill.
        if complete_scan is None or reached_anchor or not token:
            break
        if page + 1 >= MAX_UPLOAD_PAGES_PER_CHANNEL:
            raise ChannelCatchupCapacityExceeded(
                f"Catch-up capacity exceeded for {channel_id}: over "
                f"{MAX_VIDEOS_PER_CHANNEL * MAX_UPLOAD_PAGES_PER_CHANNEL} "
                "uploads since the last complete scan; cutoff withheld"
            )
        if token in tokens_seen:
            raise RuntimeError(
                f"Incomplete YouTube channel scan for {channel_id} "
                "(repeated page token); cutoff withheld"
            )
        tokens_seen.add(token)
        next_token = token
        print(f"📦 Bounded uploads catch-up: extra page for {channel_id}")

    return videos

def get_reactions_with_stats(*, held=None, scan_gaps=None, gap_handoff=None):
    run_start = datetime.now(timezone.utc)
    print(f"🔍 Checking {CHANNEL_NAME} reactions from tracked channels...")
    print(f"⏰ Run started at: {run_start.strftime('%Y-%m-%d %H:%M:%S UTC')}\n")

    tracked = load_tracked_channels()
    if not tracked:
        raise RuntimeError("No tracked channels available; complete scan cannot be verified")

    print(f"📋 Tracking {len(tracked)} channels\n")

    # Stage 1: fetch all candidate videos
    candidates = []
    no_ms_count = 0
    silent_channels = []

    successful_channels = 0
    unavailable_channels = set()
    prior_anchor = load_complete_scan()
    for channel_id, info in tracked.items():
        channel_title = info.get('title', channel_id) if isinstance(info, dict) else str(info)

        try:
            videos = fetch_channel_videos(channel_id, channel_title)
        except UploadsPlaylistUnavailable:
            # Never seed an unknown coverage position; legacy state must
            # first complete a scan. Retain the ORIGINAL anchor on repeats.
            if scan_gaps is None or prior_anchor is None:
                raise
            scan_gaps.setdefault(channel_id, prior_anchor.isoformat())
            unavailable_channels.add(channel_id)
            print(f"::warning::Uploads unavailable for {channel_id}; channel coverage retained for retry")
            continue
        except ChannelCatchupCapacityExceeded:
            # A long-running unresolved gap must not freeze healthy channels
            # again, nor be cleared when the bounded recovery window is too small.
            if scan_gaps is None or channel_id not in scan_gaps:
                raise
            unavailable_channels.add(channel_id)
            print(f"::warning::Recovery capacity exceeded for {channel_id}; original channel coverage retained; operator review needed")
            continue
        successful_channels += 1
        if scan_gaps is not None and channel_id in scan_gaps:
            del scan_gaps[channel_id]
            print(f"✅ Recovered uploads coverage for {channel_id}")
        reaction_videos = [v for v in videos if is_missioned_souls_reaction(v['title'])]
        no_ms_count += len(videos) - len(reaction_videos)

        for v in reaction_videos:
            candidates.append(v)

        if not reaction_videos:
            silent_channels.append(channel_title)

    if not successful_channels and unavailable_channels:
        raise RuntimeError("No healthy tracked channels completed; scan cutoff withheld")

    # Preserve the original 5-upload scan. Discovery and deferred releases
    # contribute exact IDs that can have fallen outside that window.
    normal_matches = len(candidates)
    scanned_count = normal_matches + no_ms_count
    by_id = {v['video_id']: v for v in candidates}
    source_ids = set()
    for cid, vid, published in handoff_for_scan(tracked, now=run_start):
        if cid not in tracked or is_excluded_channel(cid):
            continue
        source_ids.add(vid)
        # Preserve exact discovery IDs if a channel's playlist remains
        # unavailable, even when the discovery hint later expires.
        if gap_handoff is not None and cid in unavailable_channels:
            gap_handoff.append({"channel_id": cid, "video_id": vid, "published_at": published})
        if vid in by_id:
            by_id[vid]['discovery_handoff'] = True
            continue
        info = tracked[cid]
        entry = {
            'video_id': vid, 'channel_id': cid,
            'channel': info.get('title', cid) if isinstance(info, dict) else str(info),
            'title': '', 'published_at': published,
            'url': f"https://youtu.be/{vid}", 'thumbnail': None,
            'live_broadcast_content': 'none', 'live_streaming_details': None,
            'discovery_handoff': True,
        }
        candidates.append(entry)
        by_id[vid] = entry

    for entry in held or []:
        cid, vid = entry['channel_id'], entry['video_id']
        if cid not in tracked or is_excluded_channel(cid):
            continue
        if vid in by_id:
            by_id[vid]['deferred'] = True
            continue
        info = tracked[cid]
        record = {
            'video_id': vid, 'channel_id': cid,
            'channel': info.get('title', cid) if isinstance(info, dict) else str(info),
            'title': '', 'published_at': entry['published_at'],
            'url': f"https://youtu.be/{vid}", 'thumbnail': None,
            'live_broadcast_content': 'none', 'live_streaming_details': None,
            'deferred': True,
        }
        candidates.append(record)
        by_id[vid] = record
    if source_ids:
        print(f"🔗 Discovery video handoff: {len(source_ids)} source IDs to verify")
    if held:
        print(f"📦 Deferred VOD rechecks: {len(held)} held IDs")

    if silent_channels:
        print(f"⏭️  Channels with no MS reactions in last {MAX_VIDEOS_PER_CHANNEL}:")
        for ch in silent_channels:
            print(f"     • {ch}")
        print()

    print(f"📊 Stage 1 — Channel scan:")
    print(f"   Channels checked         : {successful_channels}")
    if unavailable_channels:
        print(f"   Unavailable channels     : {len(unavailable_channels)} (recovery anchors retained)")
    print(f"   Videos scanned           : {scanned_count}")
    print(f"   MS keyword matches       : {normal_matches}")
    print(f"   No MS mention (skipped)  : {no_ms_count}\n")

    if not candidates:
        print("⚠️ No Missioned Souls reactions found in tracked channels.")
        return [], run_start

    # Stage 2: batch fetch stats + duration + liveStreamingDetails
    video_ids = [v['video_id'] for v in candidates]
    stats_dict = {}
    duration_dict = {}
    live_details_dict = {}
    details_dict = {}

    for i in range(0, len(video_ids), 50):
        chunk = video_ids[i:i+50]
        stats_response = youtube.videos().list(
            part="snippet,statistics,contentDetails,liveStreamingDetails,status",
            id=",".join(chunk)
        ).execute()

        for item in stats_response.get('items', []):
            vid_id = item['id']
            details_dict[vid_id] = item
            stats = item.get('statistics', {})
            stats_dict[vid_id] = {
                'view_count': int(stats.get('viewCount', 0)),
                'like_count': int(stats.get('likeCount', 0)),
                'comment_count': int(stats.get('commentCount', 0))
            }
            content_details = item.get('contentDetails', {})
            duration_str = content_details.get('duration', 'PT0S')
            duration_dict[vid_id] = parse_duration(duration_str)

            if item.get('liveStreamingDetails'):
                live_details_dict[vid_id] = item['liveStreamingDetails']

    # Stage 3: apply filters, log per-video outcome
    all_videos = []
    filtered_log = []

    for video in candidates:
        vid_id = video['video_id']
        detail = details_dict.get(vid_id, {})
        snippet = detail.get('snippet') or {}
        privacy = (detail.get('status') or {}).get('privacyStatus')
        confirmed = (snippet.get('channelId') == video['channel_id']
                     and privacy == 'public'
                     and isinstance(snippet.get('title'), str)
                     and bool(snippet.get('publishedAt')))
        # Independent confirmation of the specific source uploader is mandatory
        # for Discovery IDs and older held videos. Never trust placeholders.
        if not confirmed and (video.get('discovery_handoff') or video.get('deferred')):
            print(f"⏭️ Exact-ID candidate {vid_id} not publicly verified; retry later")
            continue
        if confirmed:
            video['title'] = snippet['title']
            video['published_at'] = snippet['publishedAt']
            video['channel'] = snippet.get('channelTitle') or video['channel']
            video['live_broadcast_content'] = snippet.get(
                'liveBroadcastContent', video.get('live_broadcast_content', 'none'))
            video['thumbnail'] = select_thumbnail(
                snippet.get('thumbnails'), vid_id, fallback=video.get('thumbnail'))
        else:
            video['thumbnail'] = select_thumbnail(
                None, vid_id, fallback=video.get('thumbnail'))
        video['metadata_confirmed'] = confirmed
        if is_excluded_channel(video['channel_id'], video.get('channel')):
            continue
        # The original title-only criterion applies to every ID, including
        # newly discovered and deferred records. No strict classifier.
        if not is_missioned_souls_reaction(video.get('title', '')):
            continue
        vid_stats = stats_dict.get(vid_id, {})
        video['view_count'] = vid_stats.get('view_count', 0)
        video['like_count'] = vid_stats.get('like_count', 0)
        video['comment_count'] = vid_stats.get('comment_count', 0)
        video['duration_sec'] = duration_dict.get(vid_id, 0)
        video['live_streaming_details'] = live_details_dict.get(vid_id)
        video['age_at_run'] = humanize_ago(video['published_at'], run_start)

        if is_short_or_too_short(video):
            reason = classify_filter_reason(video)
            filtered_log.append((video, reason))
        else:
            all_videos.append(video)

    if filtered_log:
        print(f"🚫 Stage 2 — Filtered out ({len(filtered_log)} videos):")
        for v, reason in filtered_log:
            ch = v['channel'][:24]
            print(f"   ⏭️  [{reason}] {ch:24} | {v['title'][:55]}")
        print()

    all_videos.sort(key=lambda x: x['published_at'], reverse=False)

    print(f"📊 Stage 3 — Final:")
    print(f"   Candidates               : {len(candidates)}")
    print(f"   Filtered (shorts/other)  : {len(filtered_log)}")
    print(f"   ✅ Kept for posting      : {len(all_videos)}\n")

    return all_videos, run_start


def send_to_discord(videos, max_to_send=5, run_start=None, seen_ids=None,
                    before_post=None, after_confirmed=None, after_rejected=None):
    """Send and durably record each accepted webhook, before the next send."""
    if DRY_RUN:
        print(f"🧪 DRY RUN: Discord webhook suppressed; {min(max_to_send, len(videos))} would be sent")
        return []
    # Final protection even if callers bypass the normal channel scan.
    videos = [v for v in videos if not is_excluded_channel(v.get('channel_id'), v.get('channel'))]
    if not videos:
        print("⚠️ No new videos to send.")
        return []
    # Final safety net for direct callers: no premature broadcast alerts
    # and never construct a Discord card with a missing/invalid image.
    for video in videos[:max_to_send]:
        if not is_published_vod(video) or is_short_or_too_short(video):
            raise RuntimeError("Unpublished/live/Short video cannot be delivered as a VOD")
    require_thumbnails(videos[:max_to_send])
    if seen_ids is None:
        seen_ids = set()
    delivered = []

    print(f"\n📨 Sending {min(max_to_send, len(videos))} new reactions to Discord...\n")

    for video in videos[:max_to_send]:
        vid = video['video_id']
        if vid in seen_ids:
            print(f"⏭️ Already delivered: {vid}")
            continue
        title = video['title']
        if video.get('live_broadcast_content') == 'live':
            title = f"🔴 LIVE: {title}"
        elif video.get('live_broadcast_content') == 'upcoming':
            title = f"🕒 UPCOMING: {title}"

        age = video.get('age_at_run', humanize_ago(video['published_at'], run_start))
        published_str = format_published_time(video['published_at'])
        posted_value = f"{published_str} ({age})" if published_str else age

        embed = {
            "title": title,
            "url": video['url'],
            "color": 0xe53935 if video.get('live_broadcast_content') == 'live' else 0x1e88e5,
            "image": {"url": video['thumbnail']},
            "fields": [
                {"name": "Channel", "value": video['channel'], "inline": True},
                {"name": "Views", "value": f"{video.get('view_count', 0):,}", "inline": True},
                {"name": "Posted", "value": posted_value, "inline": True},
                {"name": "Likes", "value": f"{video.get('like_count', 0):,}", "inline": True},
                {"name": "Comment", "value": f"{video.get('comment_count', 0):,}", "inline": True},
            ],
            "timestamp": video['published_at']
        }

        data = {
            "username": "Missioned Souls Reactions",
            "embeds": [embed]
        }

        # Remote marker is committed and verified BEFORE the irreversible
        # webhook. A killed runner or missing artifact cannot erase it.
        # Local bookmark protection remains an additional recovery layer.
        reserve_delivery("reactions", vid)
        if before_post is not None:
            before_post(vid)
        try:
            response = requests.post(DISCORD_WEBHOOK_URL, json=data, timeout=10)
        except Exception as e:
            # Outcome unknown: keep the attempt marker for manual review.
            raise RuntimeError(f"Discord delivery outcome uncertain for {vid}") from e
        if response.status_code != 204:
            # An explicit non-204 was rejected, so this attempt did not
            # receive successful acknowledgement from Discord.
            reject_delivery("reactions", vid)
            if after_rejected is not None:
                after_rejected(vid)
            raise RuntimeError(f"Discord HTTP {response.status_code} for {vid}; bookmark unchanged")
        # Confirm the ID and clear the remote marker in ONE CAS-protected
        # GitHub history write. GitHub retries never replay Discord POST.
        confirm_delivery("reactions", vid)
        if after_confirmed is not None:
            after_confirmed(vid)
        seen_ids.add(vid)
        delivered.append(video)
        print(f"✅ Sent: [{posted_value}] {title[:60]}...")
        time.sleep(1.3)
    return delivered


# ===================== MAIN =====================
def run():
    print("🚀 Missioned Souls Reaction Tracker Started\n")
    # An unavailable delivered-ID ledger must fail before any YouTube/Discord call.
    reaction_ids = read_ids("reactions")
    live_ids = read_ids("live")
    already_delivered = reaction_ids | live_ids
    # Permanent history must restore the queue BEFORE scanning. An unresolved
    # GitHub pre-POST marker is already rejected by read_ids().
    restore_durable_queue()
    # If the remote ledger confirms an old local marker, clear it; otherwise
    # fail closed and never guess whether a Discord POST succeeded.
    check_unconfirmed_discord_attempt(already_delivered)
    print(f"📋 Durable delivered history: {len(reaction_ids)} reactions, "
          f"{len(live_ids)} live IDs")

    last_published = load_last_run()
    prior_complete_scan = load_complete_scan()
    prior_gaps = load_channel_scan_gaps()
    scan_gaps = dict(prior_gaps)
    gap_handoff = []
    original_held = load_held_videos()
    original_pending = load_pending_videos()

    # Previously delivered, excluded or invalidly retained IDs cannot be
    # announced again even if saved in an older bookmark artifact.
    def allowed(record):
        return (not is_excluded_channel(record['channel_id'])
                and record['video_id'] not in already_delivered)
    held = {v['video_id']: v for v in original_held if allowed(v)}
    pending = {v['video_id']: v for v in original_pending if allowed(v)
               and v['video_id'] not in held}

    print(f"📅 Last run timestamp: "
          f"{last_published[:10] if last_published else 'No bookmark — will be set this run'}")
    print(f"📬 Restored unsent queue: {len(pending)} ready, {len(held)} waiting")
    if DRY_RUN:
        print("🧪 DRY RUN: YouTube scanning enabled; Discord and all state writes disabled")
    # Reconfirm exact pending IDs alongside waiting and discovery source IDs
    # even if a newer burst of uploads pushes those IDs beyond the last five.
    retry_ids = list(held.values()) + list(pending.values())
    videos, run_start = get_reactions_with_stats(
        held=retry_ids, scan_gaps=scan_gaps, gap_handoff=gap_handoff)
    for record in gap_handoff:
        vid = record["video_id"]
        if allowed(record) and vid not in pending and vid not in held:
            held[vid] = record
    videos = [v for v in videos if not is_excluded_channel(v.get('channel_id'), v.get('channel'))]

    if not last_published:
        if DRY_RUN:
            print("🧪 DRY RUN: initial bookmark would be seeded without Discord delivery")
            print("🧪 DRY RUN: no bookmark or durable history writes")
            return []
        # Preserve original first-run bootstrap: seed a cutoff but never
        # replay an unknown set of existing historical uploads.
        if videos:
            newest = max(v['published_at'] for v in videos)
            save_last_run(newest)
            print(f"📌 Initial bookmark set without Discord delivery: {newest}")
        if len(held) != len(original_held) or len(pending) != len(original_pending):
            save_notification_queue(held, pending)
        save_complete_scan(run_start, scan_gaps=scan_gaps)
        print("\n🎉 All done!")
        return []

    ready = {}
    seen_this_scan = set()
    for video in videos:
        vid = video['video_id']
        if vid in already_delivered or vid in seen_this_scan:
            continue
        seen_this_scan.add(vid)
        # Original title matching remains unchanged inside the scan.
        # The IDs already queued or discovered are not discarded merely
        # because their published timestamp precedes the advancing cutoff.
        channel_anchor = (_parse_utc_timestamp(prior_gaps[video["channel_id"]])
                          if video["channel_id"] in prior_gaps else prior_complete_scan)
        allowed_candidate = (FORCE_SEND_ALL or video['published_at'] > last_published
                             or (channel_anchor is not None
                                 and _parse_utc_timestamp(video['published_at'])
                                 > channel_anchor)
                             or video.get('discovery_handoff')
                             or vid in held or vid in pending)
        if not allowed_candidate:
            continue

        record = {'channel_id': video['channel_id'], 'video_id': vid,
                  'published_at': video['published_at']}
        if not is_published_vod(video):
            held[vid] = record
            pending.pop(vid, None)
            print(f"⏳ Waiting for publication/end of stream: {vid}")
            continue
        if not valid_thumbnail(video.get('thumbnail'), vid):
            held[vid] = record
            pending.pop(vid, None)
            print(f"🖼️ Waiting for an official video thumbnail: {vid}")
            continue

        held.pop(vid, None)
        pending[vid] = record
        ready[vid] = video

    # Persist the ENTIRE ready queue before the first Discord webhook. This
    # also preserves unsent batch overflow when MAX_TO_SEND is reached.
    if (list(held.values()) != original_held
            or list(pending.values()) != original_pending) and not DRY_RUN:
        save_notification_queue(held, pending)

    # The entire ready/held queue is already staged. Atomically persist the
    # healthy scan anchor AND all unresolved channel anchors before posting.
    # Delivery failures preserve unsent IDs through the pending queue.
    save_complete_scan(run_start, scan_gaps=scan_gaps)

    chosen = sorted(ready.values(), key=lambda v: (
        v['published_at'], v['video_id']))[:MAX_TO_SEND]
    print(f"🆕 {len(ready)} ready unpublished-to-Discord VODs; "
          f"{len(pending)} total queued, {len(held)} held")
    if DRY_RUN:
        for video in chosen:
            print(f"🧪 WOULD SEND: {video['video_id']} | {video['title'][:80]}")
        print(f"🧪 DRY RUN: {len(chosen)} would send, "
              f"{max(0, len(ready) - len(chosen))} ready beyond batch cap; "
              f"{len(held)} held; no Discord messages or state writes")
        return []
    if not chosen:
        print("ℹ️ No ready VODs to notify — unsent queue retained")
        return []

    # Durable remote IDs are appended after each confirmed HTTP 204. If a
    # webhook or history write fails halfway through, the saved queue remains.
    delivered = send_to_discord(
        chosen, max_to_send=MAX_TO_SEND, run_start=run_start,
        seen_ids=already_delivered, before_post=mark_discord_attempt,
        after_confirmed=clear_discord_attempt,
        after_rejected=clear_discord_attempt)
    for video in delivered:
        pending.pop(video['video_id'], None)
        held.pop(video['video_id'], None)
        # Record queue progress as well as confirmed remote history.
        save_notification_queue(held, pending)

    if delivered:
        newest = max(v['published_at'] for v in delivered)
        if newest > last_published:
            save_last_run(newest)
        print(f"📌 {len(delivered)} newly sent IDs saved durably")
    print("\n🎉 All done!")
    return delivered

if __name__ == "__main__":
    run()
