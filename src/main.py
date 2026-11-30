import asyncio
import html
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
import httpx
from apify import Actor

SEARCH_API_URL = "https://itunes.apple.com/search"
LOOKUP_API_URL = "https://itunes.apple.com/lookup"

IGNORED_EMAIL_DOMAINS = (
    "example.com",
    "apple.com",
    "w3.org",
    "schema.org",
    "sentry.io",
)


def extract_podcast_id(raw_value: str) -> str:
    text = raw_value.strip()
    if not text:
        return ""
    if re.fullmatch(r"\d{5,15}", text):
        return text
    match = re.search(r"/id(\d{5,15})", text)
    if match:
        return match.group(1)
    fallback = re.search(r"\bid(\d{5,15})\b", text)
    return fallback.group(1) if fallback else ""


def to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip().replace(",", "")))
        except ValueError:
            return default
    return default


def strip_cdata_and_tags(raw_text: str) -> str:
    if not raw_text:
        return ""
    text = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", raw_text, flags=re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def extract_tag_value(xml_text: str, tag_name: str) -> str:
    pattern = rf"<{re.escape(tag_name)}(?:\s[^>]*)?>(.*?)</{re.escape(tag_name)}>"
    m = re.search(pattern, xml_text, flags=re.IGNORECASE | re.DOTALL)
    if not m:
        return ""
    return strip_cdata_and_tags(m.group(1))


def extract_valid_emails(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for email in re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", text):
        lower = email.lower()
        if any(lower.endswith(d) or f".{d}" in lower for d in IGNORED_EMAIL_DOMAINS):
            continue
        if lower not in seen:
            seen.add(lower)
            found.append(email)
    return found


def parse_date_to_dt(date_str: str) -> datetime | None:
    text = date_str.strip()
    if not text:
        return None
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    try:
        iso_clean = text.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def parse_rss_header(raw_xml: str) -> dict[str, Any]:
    item_split = re.split(r"<item(?:\s|>)", raw_xml, maxsplit=1, flags=re.IGNORECASE)
    channel_head = item_split[0]
    first_item = item_split[1] if len(item_split) > 1 else ""
    if first_item:
        first_item = re.split(r"</item>", first_item, maxsplit=1, flags=re.IGNORECASE)[0]

    itunes_email = extract_tag_value(channel_head, "itunes:email")
    managing_editor = extract_tag_value(channel_head, "managingEditor")
    webmaster = extract_tag_value(channel_head, "webMaster")

    emails = extract_valid_emails(" ".join([itunes_email, managing_editor, webmaster]))
    if not emails:
        emails = extract_valid_emails(channel_head)

    owner_name = (
        extract_tag_value(channel_head, "itunes:name")
        or extract_tag_value(channel_head, "itunes:author")
    )
    language = extract_tag_value(channel_head, "language")
    description = (
        extract_tag_value(channel_head, "itunes:summary")
        or extract_tag_value(channel_head, "description")
    )

    website_url = ""
    for m in re.finditer(r"<link>(.*?)</link>", channel_head, flags=re.IGNORECASE | re.DOTALL):
        candidate = strip_cdata_and_tags(m.group(1))
        if candidate.startswith(("http://", "https://")):
            website_url = candidate
            break

    latest_ep_title = extract_tag_value(first_item, "title") if first_item else ""
    latest_ep_pub = extract_tag_value(first_item, "pubDate") if first_item else ""
    latest_dt = parse_date_to_dt(latest_ep_pub)
    latest_iso = latest_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if latest_dt else ""

    return {
        "rssHostName": owner_name[:200],
        "hostEmail": emails[0] if emails else "",
        "allEmails": emails[:5],
        "websiteUrl": website_url[:500],
        "language": language[:30],
        "description": description[:2000],
        "latestEpisodeTitle": latest_ep_title[:300],
        "latestEpisodeDate": latest_iso,
    }


def transform_itunes_podcast(item: dict[str, Any], country: str, matched_keyword: str) -> dict[str, Any]:
    raw_genres = item.get("genres")
    genres = [
        str(g).strip()
        for g in raw_genres
        if str(g).strip() and str(g).strip().lower() != "podcasts"
    ] if isinstance(raw_genres, list) else []

    itunes_release = str(item.get("releaseDate") or "").strip()
    release_dt = parse_date_to_dt(itunes_release)
    normalized_release = release_dt.strftime("%Y-%m-%dT%H:%M:%SZ") if release_dt else itunes_release

    return {
        "podcastId": str(item.get("collectionId") or item.get("trackId") or "").strip(),
        "podcastName": str(item.get("collectionName") or item.get("trackName") or "").strip(),
        "hostName": str(item.get("artistName") or "").strip(),
        "hostEmail": "",
        "allEmails": [],
        "websiteUrl": "",
        "matchedKeyword": matched_keyword,
        "country": country,
        "primaryGenre": str(item.get("primaryGenreName") or "").strip(),
        "genres": genres,
        "episodeCount": to_int(item.get("trackCount"), 0),
        "latestEpisodeDate": normalized_release,
        "latestEpisodeTitle": "",
        "language": "",
        "contentAdvisoryRating": str(item.get("contentAdvisoryRating") or "").strip(),
        "feedUrl": str(item.get("feedUrl") or "").strip(),
        "artworkUrl": str(item.get("artworkUrl600") or item.get("artworkUrl100") or "").strip(),
        "applePodcastsUrl": str(item.get("collectionViewUrl") or item.get("trackViewUrl") or "").strip(),
        "description": "",
        "rssEnriched": False,
    }


async def fetch_keyword_podcasts(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    keyword: str,
    country: str,
    limit: int,
) -> tuple[str, list[dict[str, Any]]]:
    params = {
        "term": keyword,
        "media": "podcast",
        "entity": "podcast",
        "country": country,
        "limit": max(1, min(limit, 200)),
        "lang": "en_us",
    }
    async with semaphore:
        try:
            resp = await client.get(SEARCH_API_URL, params=params)
            resp.raise_for_status()
            payload = resp.json()
            results = payload.get("results") if isinstance(payload, dict) else []
            if not isinstance(results, list):
                return keyword, []
            Actor.log.info(f"Keyword '{keyword}' returned {len(results)} podcasts in storefront '{country}'")
            return keyword, results
        except Exception as exc:
            Actor.log.warning(f"Failed to search podcasts for '{keyword}': {exc}")
            return keyword, []


async def fetch_lookup_podcasts(
    client: httpx.AsyncClient,
    podcast_ids: list[str],
    country: str,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    batch_size = 100
    for i in range(0, len(podcast_ids), batch_size):
        chunk = podcast_ids[i : i + batch_size]
        try:
            resp = await client.get(
                LOOKUP_API_URL,
                params={"id": ",".join(chunk), "entity": "podcast", "country": country},
            )
            resp.raise_for_status()
            payload = resp.json()
            results = payload.get("results") if isinstance(payload, dict) else []
            if isinstance(results, list):
                collected.extend(results)
        except Exception as exc:
            Actor.log.warning(f"Failed podcast lookup batch starting at {i}: {exc}")
    Actor.log.info(f"Direct lookup returned {len(collected)} podcasts")
    return collected


async def enrich_record_from_rss(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    record: dict[str, Any],
) -> None:
    feed_url = record.get("feedUrl") or ""
    if not feed_url:
        return
    async with semaphore:
        try:
            chunks: list[bytes] = []
            total_bytes = 0
            max_bytes = 120000
            async with client.stream("GET", feed_url, timeout=10.0) as resp:
                if resp.status_code != 200:
                    return
                async for chunk in resp.aiter_bytes(chunk_size=16384):
                    chunks.append(chunk)
                    total_bytes += len(chunk)
                    if total_bytes >= max_bytes:
                        break
            raw_xml = b"".join(chunks).decode("utf-8", errors="ignore")
            if not raw_xml:
                return
            meta = parse_rss_header(raw_xml)
            record["rssEnriched"] = True
            if meta["hostEmail"]:
                record["hostEmail"] = meta["hostEmail"]
                record["allEmails"] = meta["allEmails"]
            if meta["rssHostName"] and not record["hostName"]:
                record["hostName"] = meta["rssHostName"]
            if meta["websiteUrl"]:
                record["websiteUrl"] = meta["websiteUrl"]
            if meta["language"]:
                record["language"] = meta["language"]
            if meta["description"]:
                record["description"] = meta["description"]
            if meta["latestEpisodeTitle"]:
                record["latestEpisodeTitle"] = meta["latestEpisodeTitle"]
            if meta["latestEpisodeDate"]:
                record["latestEpisodeDate"] = meta["latestEpisodeDate"]
        except Exception:
            pass


async def main() -> None:
    async with Actor:
        actor_input = await Actor.get_input() or {}

        raw_keywords = actor_input.get("searchKeywords")
        raw_direct = actor_input.get("podcastIdsOrUrls")

        keywords = [str(k).strip() for k in raw_keywords if str(k).strip()] if isinstance(raw_keywords, list) else []
        direct_entries = [str(x).strip() for x in raw_direct if str(x).strip()] if isinstance(raw_direct, list) else []

        if not keywords and not direct_entries:
            keywords = ["saas", "b2b marketing", "ai startups"]

        country = str(actor_input.get("country") or "us").strip().lower() or "us"
        min_episodes = max(0, to_int(actor_input.get("minEpisodes"), 0))
        active_within_days = max(0, min(to_int(actor_input.get("activeWithinDays"), 0), 3650))
        enrich_from_rss = bool(actor_input.get("enrichFromRss", True))
        only_with_email = bool(actor_input.get("onlyWithEmail", False))
        if only_with_email:
            enrich_from_rss = True
        max_items = max(1, min(to_int(actor_input.get("maxItems"), 50), 1000))

        direct_ids: list[str] = []
        seen_direct: set[str] = set()
        for entry in direct_entries:
            pid = extract_podcast_id(entry)
            if pid and pid not in seen_direct:
                seen_direct.add(pid)
                direct_ids.append(pid)

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "application/json, application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
        }

        per_keyword_limit = 200 if (min_episodes > 0 or active_within_days > 0 or only_with_email) else min(200, max(50, max_items))

        candidates: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True, headers=headers) as client:
            if direct_ids:
                direct_items = await fetch_lookup_podcasts(client, direct_ids, country)
                for item in direct_items:
                    if not isinstance(item, dict):
                        continue
                    rec = transform_itunes_podcast(item, country, "direct")
                    if rec["podcastId"] and rec["podcastId"] not in seen_ids:
                        seen_ids.add(rec["podcastId"])
                        candidates.append(rec)

            if keywords:
                search_sem = asyncio.Semaphore(3)
                tasks = [
                    fetch_keyword_podcasts(client, search_sem, kw, country, per_keyword_limit)
                    for kw in keywords
                ]
                search_results = await asyncio.gather(*tasks)
                for kw, items in search_results:
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        rec = transform_itunes_podcast(item, country, kw)
                        if rec["podcastId"] and rec["podcastId"] not in seen_ids:
                            seen_ids.add(rec["podcastId"])
                            candidates.append(rec)

            pre_filtered = [
                r for r in candidates
                if min_episodes <= 0 or r["episodeCount"] >= min_episodes
            ]
            pre_filtered.sort(key=lambda r: r.get("episodeCount") or 0, reverse=True)

            if enrich_from_rss and pre_filtered:
                needs_post_filter = bool(only_with_email or active_within_days > 0)
                enrich_pool_size = min(len(pre_filtered), max_items * 3 if needs_post_filter else max_items)
                to_enrich = pre_filtered[:enrich_pool_size]
                rss_sem = asyncio.Semaphore(10)
                await asyncio.gather(*(enrich_record_from_rss(client, rss_sem, rec) for rec in to_enrich))
                working_list = to_enrich
            else:
                working_list = pre_filtered

        cutoff_dt = datetime.now(timezone.utc) - timedelta(days=active_within_days) if active_within_days > 0 else None
        final_filtered: list[dict[str, Any]] = []

        for rec in working_list:
            if only_with_email and not rec["hostEmail"]:
                continue
            if cutoff_dt is not None:
                ep_dt = parse_date_to_dt(rec.get("latestEpisodeDate") or "")
                if ep_dt is None or ep_dt < cutoff_dt:
                    continue
            final_filtered.append(rec)

        final_records = final_filtered[:max_items]

        chunk_size = 200
        for i in range(0, len(final_records), chunk_size):
            await Actor.push_data(final_records[i : i + chunk_size])

        emails_found = sum(1 for r in final_records if r.get("hostEmail"))
        Actor.log.info(
            f"Extraction complete: discovered {len(candidates)} podcasts, exported {len(final_records)} records ({emails_found} with host emails)."
        )
