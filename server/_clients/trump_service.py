"""Service for tracking Trump's Truth Social posts.

Primary source is Truth Social's public Mastodon-compatible API, which includes
`media_attachments` (images, videos, gifv). The trumpstruth.org RSS feed is
kept as a fallback. Its items carry media as MRSS <media:content> tags
(also inside quoted posts), with a <media:thumbnail> preview.
"""

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html import unescape
import re
import time
from typing import Any, Dict, List, Optional

import requests

try:
    import defusedxml.ElementTree as ET
except ModuleNotFoundError:
    import xml.etree.ElementTree as ET


TRUTH_ACCOUNT = "realDonaldTrump"
TRUTH_ACCOUNT_ID = "107780257626128497"
TRUTH_API_BASE = "https://truthsocial.com/api/v1"
RSS_FEED_URL = "https://www.trumpstruth.org/feed"  # the bare host now answers with a redirect page
MRSS_CONTENT_TAG = "{http://search.yahoo.com/mrss/}content"
MRSS_THUMBNAIL_TAG = "{http://search.yahoo.com/mrss/}thumbnail"
# Text the archive puts in place of a picture or video, and its generated titles.
RSS_MEDIA_PLACEHOLDER = re.compile(r"\bView (?:video|image)\b")
# Archive markers on reposts and quotes: "RT: <url>", "RT @user", "Quoted <name>", "Reposted <name>".
RSS_REPOST_PREFIX = re.compile(r"^RT:?\s+(?:https?://\S+|@\w+)\s*")
RSS_REPOST_SUFFIX = re.compile(r"\s*\b(?:Quoted|Reposted)\s+(?:[A-Z][\w.'-]*\s?){1,5}$")
RSS_MEDIA_TITLE = re.compile(r"^(?:Video|Image|Photo|Quote|Repost)s? post from ", re.I)
# The archive appends this note when a post is deleted on Truth Social.
RSS_REMOVAL_NOTE = re.compile(r"\s*Removed from Truth Social\.(?:\s*Removal detected \S+?\.)?(?=\s|$)")
TRUTH_ORIGINAL_URL_TAG = "{https://truthsocial.com/ns}originalUrl"
TRUTH_ORIGINAL_ID_TAG = "{https://truthsocial.com/ns}originalId"


class TrumpService:
    """Fetches Trump posts with media from Truth Social, RSS as fallback."""

    def __init__(
        self,
        feed_url: str = RSS_FEED_URL,
        account: str = TRUTH_ACCOUNT,
        account_id: str = TRUTH_ACCOUNT_ID,
    ):
        self.feed_url = feed_url
        self.account = account
        self.account_id = account_id
        self.posts: List[Dict[str, Any]] = []
        self.post_ids: set = set()
        self.last_update: Optional[datetime] = None
        self.source: Optional[str] = None
        self._cache_ttl_seconds = 300
        self.headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/121.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, application/rss+xml, application/xml, text/xml, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": "https://truthsocial.com",
            "Referer": "https://truthsocial.com/",
        }

    def fetch_posts(self) -> List[Dict[str, Any]]:
        """Fetch posts and return any newly-seen items.

        Tries Truth Social first (has media). Falls back to trumpstruth.org RSS
        when the API is unavailable.
        """
        if self.posts and self.last_update:
            time_since_update = (datetime.now(timezone.utc) - self.last_update).total_seconds()
            if time_since_update < self._cache_ttl_seconds:
                print("[TrumpService] Returning cached posts to avoid long load.")
                return []

        incoming: List[Dict[str, Any]] = []
        used_truthsocial = False
        try:
            print("[TrumpService] Fetching Truth Social statuses...")
            ts_posts = self._fetch_truthsocial_posts()
            if ts_posts:
                incoming.extend(ts_posts)
                used_truthsocial = True
                self.source = "truthsocial"
                print(f"[TrumpService] Parsed {len(ts_posts)} Truth Social posts.")
        except Exception as e:
            print(f"[TrumpService] Truth Social fetch failed: {e}")

        try:
            print(f"[TrumpService] Fetching RSS supplement from {self.feed_url}...")
            rss_posts = self._fetch_rss_posts()
            if rss_posts:
                incoming.extend(rss_posts)
                if not used_truthsocial:
                    self.source = "rss"
                print(f"[TrumpService] Parsed {len(rss_posts)} RSS posts.")
        except Exception as e:
            print(f"[TrumpService] RSS fetch failed: {e}")

        if incoming:
            self._merge_posts(incoming)

        has_media = any(p.get("media") for p in self.posts)
        self._cache_ttl_seconds = 300 if has_media else 45
        self.last_update = datetime.now(timezone.utc)
        return incoming

    def _merge_posts(self, incoming: List[Dict[str, Any]]) -> None:
        merged = {p["id"]: p for p in self.posts}
        for post in incoming:
            existing = merged.get(post["id"])
            if (
                existing
                and existing.get("source") == "truthsocial"
                and post.get("source") == "rss"
            ):
                if not existing.get("text") and post.get("text"):
                    existing = dict(existing)
                    existing["text"] = post["text"]
                    if not existing.get("title"):
                        existing["title"] = post.get("title") or ""
                    merged[post["id"]] = existing
                continue
            incoming_media = post.get("media") or []
            existing_media = (existing or {}).get("media") or []
            if existing and existing_media and not incoming_media:
                if not existing.get("text") and post.get("text"):
                    existing = dict(existing)
                    existing["text"] = post["text"]
                    if not existing.get("title"):
                        existing["title"] = post.get("title") or ""
                    merged[post["id"]] = existing
                continue
            merged[post["id"]] = post
        self.posts = sorted(merged.values(), key=lambda x: x["timestamp"], reverse=True)[:1000]
        self.post_ids = {p["id"] for p in self.posts}

    def _fetch_truthsocial_posts(self, max_posts: int = 20) -> List[Dict[str, Any]]:
        account_id = self._resolve_account_id()
        collected: List[Dict[str, Any]] = []
        max_id: Optional[str] = None

        while len(collected) < max_posts:
            params: Dict[str, Any] = {
                "exclude_replies": "true",
                "limit": 40,
            }
            if max_id:
                params["max_id"] = max_id

            url = f"{TRUTH_API_BASE}/accounts/{account_id}/statuses"
            try:
                batch = self._get_json(url, params=params)
            except requests.HTTPError as e:
                if collected and getattr(e.response, "status_code", None) == 429:
                    print("[TrumpService] Rate limited on later page; using posts already fetched.")
                    break
                raise
            if not isinstance(batch, list) or not batch:
                break

            collected.extend(batch)
            max_id = batch[-1].get("id")
            if not max_id or len(batch) < 10:
                break
            if len(collected) < max_posts:
                time.sleep(0.6)

        new_posts: List[Dict[str, Any]] = []
        for status in collected[:max_posts]:
            post = self._status_to_post(status)
            if not post:
                continue
            new_posts.append(post)
        return new_posts

    def _get_json(self, url: str, params: Optional[Dict[str, Any]] = None) -> Any:
        last_error: Optional[Exception] = None
        for attempt in range(2):
            resp = requests.get(url, headers=self.headers, params=params, timeout=12)
            print(f"[TrumpService] GET {url} status={resp.status_code} attempt={attempt + 1}")
            if resp.status_code == 429:
                last_error = requests.HTTPError(
                    f"429 Too Many Requests for {url}", response=resp
                )
                retry_after = resp.headers.get("Retry-After")
                try:
                    wait = min(float(retry_after), 5.0) if retry_after else 2.0
                except (TypeError, ValueError):
                    wait = 2.0
                if attempt == 0:
                    print(f"[TrumpService] Rate limited; retrying in {wait}s")
                    time.sleep(wait)
                    continue
                raise last_error
            resp.raise_for_status()
            return resp.json()
        if last_error:
            raise last_error
        raise RuntimeError(f"Failed to fetch {url}")

    def _resolve_account_id(self) -> str:
        if self.account_id:
            return self.account_id
        resp = requests.get(
            f"{TRUTH_API_BASE}/accounts/lookup",
            headers=self.headers,
            params={"acct": self.account},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        account_id = str(data.get("id") or "")
        if not account_id:
            raise RuntimeError("Truth Social account lookup returned no id")
        self.account_id = account_id
        return account_id

    def _fetch_rss_posts(self) -> List[Dict[str, Any]]:
        resp = requests.get(self.feed_url, headers=self.headers, timeout=10)
        print(f"[TrumpService] RSS status={resp.status_code}")
        resp.raise_for_status()
        xml = resp.text
        if not xml or len(xml) < 100:
            return []
        return self._parse_rss(xml)

    def _status_to_post(self, status: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(status, dict):
            return None

        reblog = status.get("reblog") if isinstance(status.get("reblog"), dict) else None
        quote = status.get("quote") if isinstance(status.get("quote"), dict) else None
        source = reblog or status

        status_id = str(status.get("id") or source.get("id") or "").strip()
        url = (
            status.get("url")
            or source.get("url")
            or (f"https://truthsocial.com/@{self.account}/{status_id}" if status_id else "")
        )
        html = source.get("content") or status.get("content") or ""
        text = self._strip_html(html)
        if reblog and text:
            reblog_user = ((reblog.get("account") or {}).get("acct") or "").strip()
            if reblog_user and not text.lower().startswith("rt "):
                text = f"RT @{reblog_user} {text}"

        media = self._extract_media(source)
        if quote:
            quoted_media = self._extract_media(quote)
            existing = {item["url"] for item in media}
            media.extend(item for item in quoted_media if item["url"] not in existing)

        card = self._extract_card(status.get("card") or (source.get("card") if source else None))
        timestamp_iso = self._parse_iso_datetime(status.get("created_at") or source.get("created_at"))
        title = (status.get("title") or source.get("title") or "").strip()
        if not title or title.startswith("[No Title]"):
            title = text[:140] if text else ""

        if not status_id:
            status_id = url or f"{timestamp_iso}|{text[:80]}"

        return {
            "id": status_id,
            "title": unescape(title),
            "text": text,
            "html": html,
            "url": url,
            "timestamp": timestamp_iso,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "media": media,
            "card": card,
            "avatar": (status.get("account") or {}).get("avatar_static")
            or (status.get("account") or {}).get("avatar"),
            "source": "truthsocial",
        }

    @staticmethod
    def _extract_media(status: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if not status:
            return []
        attachments = status.get("media_attachments") or []
        media: List[Dict[str, Any]] = []
        for att in attachments:
            if not isinstance(att, dict):
                continue
            url = att.get("url") or att.get("remote_url")
            if not url:
                continue
            media_type = (att.get("type") or "unknown").lower()
            if media_type not in {"image", "video", "gifv", "audio"}:
                if re.search(r"\.(mp4|m3u8|mov)(\?|$)", url, re.I):
                    media_type = "video"
                elif re.search(r"\.(jpe?g|png|gif|webp)(\?|$)", url, re.I):
                    media_type = "image"
            media.append({
                "id": str(att.get("id") or url),
                "type": media_type,
                "url": url,
                "preview_url": att.get("preview_url") or att.get("preview_remote_url"),
                "description": att.get("description"),
            })
        return media

    @staticmethod
    def _extract_card(card: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(card, dict):
            return None
        url = card.get("url")
        if not url:
            return None
        image = card.get("image")
        if isinstance(image, dict):
            image = image.get("url") or image.get("preview_url")
        return {
            "url": url,
            "title": card.get("title") or "",
            "description": card.get("description") or "",
            "image": image,
        }

    def _parse_rss(self, xml_text: str) -> List[Dict[str, Any]]:
        """Parse RSS XML and return a list of new post dicts."""
        root = ET.fromstring(xml_text)
        channel = root.find("channel")
        if channel is None:
            return []

        items = channel.findall("item")
        new_posts: List[Dict[str, Any]] = []

        for item in items:
            original_url = (item.findtext(TRUTH_ORIGINAL_URL_TAG) or "").strip()
            original_id = (item.findtext(TRUTH_ORIGINAL_ID_TAG) or "").strip()
            guid = (item.findtext("guid") or item.findtext("link") or original_url or "").strip()
            link = original_url or (item.findtext("link") or "").strip()
            title = (item.findtext("title") or "").strip()
            description_html = (item.findtext("description") or "").strip()

            text = self._strip_html(description_html)
            media = self._extract_rss_media(item)
            # Order matters: drop the placeholder and the removal note first, so the
            # repost suffix sits at the end of the text where its pattern expects it.
            if media:
                text = RSS_MEDIA_PLACEHOLDER.sub("", text)
            text = re.sub(r"\s+", " ", RSS_REMOVAL_NOTE.sub("", text)).strip()
            text = RSS_REPOST_SUFFIX.sub("", RSS_REPOST_PREFIX.sub("", text)).strip()
            if RSS_MEDIA_TITLE.match(title):
                title = ""
            title = RSS_REPOST_PREFIX.sub("", title).strip()  # a bare "RT @user" title is a marker too
            if not text and title and not title.startswith("[No Title]"):
                text = unescape(title)
            if title.startswith("[No Title]"):
                title = text[:140] if text else ""

            pub_date_text = item.findtext("pubDate")
            timestamp_iso = self._parse_pubdate(pub_date_text)

            if not guid:
                guid = original_id or link or (title[:200] + "|" + (pub_date_text or ""))

            if guid in self.post_ids:
                continue

            post = {
                "id": original_id or guid,
                "title": unescape(title),
                "text": text,
                "html": description_html,
                "url": link,
                "timestamp": timestamp_iso,
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "media": media,
                "card": None,
                "source": "rss",
            }

            new_posts.append(post)
            self.post_ids.add(guid)
            if original_id:
                self.post_ids.add(original_id)

        return new_posts

    @staticmethod
    def _parse_iso_datetime(value: Optional[str]) -> str:
        if not value:
            return datetime.now(timezone.utc).isoformat()
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat()
        except Exception:
            return TrumpService._parse_pubdate(value)

    @staticmethod
    def _parse_pubdate(pubdate: Optional[str]) -> str:
        if not pubdate:
            return datetime.now(timezone.utc).isoformat()
        try:
            dt = parsedate_to_datetime(pubdate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat()
        except Exception:
            return datetime.now(timezone.utc).isoformat()

    @staticmethod
    def _extract_rss_media(item: Any) -> List[Dict[str, Any]]:
        """Media of an RSS item, including the media of a quoted post."""
        media: List[Dict[str, Any]] = []
        seen: set = set()
        for content in item.iter(MRSS_CONTENT_TAG):
            url = (content.get("url") or "").strip()
            if not url or url in seen:
                continue
            seen.add(url)
            medium = (content.get("medium") or "").lower()
            if medium not in {"image", "video"}:
                medium = "video" if re.search(r"\.(mp4|mov|m4v|webm)(\?|$)", url, re.I) else "image"
            thumb = content.find(MRSS_THUMBNAIL_TAG)
            preview = (thumb.get("url") if thumb is not None else None) or None
            # truthsocial.com assets refuse cross-origin loads in browsers; the archive copy works.
            if preview and "truthsocial.com" in preview:
                preview = None
            media.append({
                "id": url,
                "type": medium,
                "url": url,
                "preview_url": preview,
                "description": None,
            })
        return media

    @staticmethod
    def _strip_html(html_text: str) -> str:
        """Very small helper to strip tags and unescape entities."""
        if not html_text:
            return ""
        html_text = re.sub(r"^<!\[CDATA\[(.*)\]\]>$", r"\1", html_text, flags=re.S)
        # Links are split into <span> parts ("https://", shown part, hidden rest); join them without spaces.
        html_text = re.sub(r"</?span[^>]*>", "", html_text)
        text = re.sub(r"<[^>]+>", " ", html_text)
        text = unescape(text)
        text = re.sub(r"\s+", " ", text).strip()
        return text


if __name__ == "__main__":
    svc = TrumpService()
    try:
        posts = svc.fetch_posts()
        print(f"Fetched {len(posts)} new post(s)")
        for p in posts[:5]:
            print("-", p["id"], p["timestamp"], "media", len(p.get("media") or []))
            print("  ", (p["text"][:200] + "...") if len(p["text"]) > 200 else p["text"] or "[media]")
            for m in (p.get("media") or [])[:2]:
                print("   ", m.get("type"), m.get("url"))
    except Exception as e:
        print("Error while fetching/parsing feed:", e)
