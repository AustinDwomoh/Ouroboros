# ============================================================================ #
# MODULE: MovieManager.py

# ============================================================================ #
from dataclasses import replace
import aiohttp
from difflib import SequenceMatcher
import discord
from settings import MOVIE_BASE_URL, MOVIE_API_KEY
from rimiru import Rimiru
from models import Series, Movie,UserMedia
from constants import FetchType, MediaType
import asyncio
from datetime import datetime, timedelta, timezone
from typing import List
from asyncio import Semaphore
from handle import handler
from discord.ext import  tasks
from settings import BOT_MODE
import task_schedule
from dbmanager import NotificationManager
import json

# ============================================================================ #
#                                SERIES STATUS                                 #
# ============================================================================ #
# A series is 'watched' once the user's progress has reached the last aired episode of a show
# that won't get more (TMDB status Ended/Canceled, or Released on a few odd entries). Caught up
# on a show that's still airing, or partway through any show, is 'watching'. Watchlist rows and
# rows without progress are left alone. $1 = media id, $2 = user id; NULL means all.
SERIES_STATUS_SQL = """
UPDATE user_media um
SET status = calc.new_status
FROM (
    SELECT um2.user_id, um2.media_id,
        CASE WHEN lower(m.status) IN ('ended', 'canceled', 'released')
              AND (
                  (um2.progress->>'season')::int > (s.last_episode_to_air->>'season_number')::int
                  OR ((um2.progress->>'season')::int = (s.last_episode_to_air->>'season_number')::int
                      AND (um2.progress->>'episode')::int >= (s.last_episode_to_air->>'episode_number')::int)
              )
            THEN 'watched' ELSE 'watching' END AS new_status
    FROM user_media um2
    JOIN media m ON m.id = um2.media_id
    JOIN series s ON s.id = m.id
    WHERE trim(um2.status) IN ('watching', 'watched')
      AND um2.progress IS NOT NULL
      AND s.last_episode_to_air IS NOT NULL
      AND ($1::int IS NULL OR um2.media_id = $1)
      AND ($2::int IS NULL OR um2.user_id = $2)
) calc
WHERE um.user_id = calc.user_id
  AND um.media_id = calc.media_id
  AND trim(um.status) IS DISTINCT FROM calc.new_status
"""
# ============================================================================ #
#                                   DB CALLS                                   #
# ============================================================================ #
class MovieManager:
    def __init__(self):

        self.running = False
        

    async def add_or_update_user_movie(self, user_id: int, title: str, tmdb_id:int|None=None,watchlist: bool=False):
        """Insert or update a movie watch record for a user."""
    
        conn = await Rimiru.shion()
        try:
            # 1. Look up or insert movie into movies table
            media_data = await self.get_cached_media(MediaType.MOVIE.value, title)

            if media_data is None:
                media_data = await self.cache_media(MediaType.MOVIE.value, tmdb_id) 
            if media_data is None:
                raise ValueError("Failed to fetch or cache movie data.")
            # 2. Insert or update user_media record
            row = await conn.upsert("user_media", data={
                "user_id": user_id,
                "media_id": media_data.id,
                "status": "watchlist" if watchlist else "watched"
                }, conflict_column="user_id, media_id")
            if row:
                #the idea is if it actually inserted or updated we return the media data
                #so we can give feedback to the user with the title/poster etc
                return media_data
        except Exception as e:
            handler.error_handle(e, context=f"add_or_update_user_movie({title})")

    async def add_or_update_user_series(self, user_id: int, title: str, season=None, episode=None, tmdb_id:int=0, watchlist: bool=False ):
        """Record a series on the user's list.

        watchlist=True: put it on the watchlist, unless they've already started it (then nothing
        changes). Otherwise log (season, episode) as the last episode watched. The status follows
        from that progress (see SERIES_STATUS_SQL): 'watched' once they've seen the last episode of
        a show that has finished, else 'watching'. Missing season/episode keeps the saved progress.
        """
        conn = await Rimiru.shion()
        try:
            media_data = await self.get_cached_media(MediaType.SERIES.value, title)
            if media_data is None:
                media_data = await self.cache_media(MediaType.SERIES.value, tmdb_id)
            if media_data is None:
                raise ValueError("Failed to fetch or cache movie data.")

            async with conn.pool.acquire() as connection:
                if watchlist:
                    await connection.execute(
                        """
                        INSERT INTO user_media (user_id, media_id, status) VALUES ($1, $2, 'watchlist')
                        ON CONFLICT (user_id, media_id) DO NOTHING
                        """,
                        user_id, media_data.id,
                    )
                    return media_data

                progress = self.normalize_progress(media_data, season, episode)
                await connection.execute(
                    """
                    INSERT INTO user_media (user_id, media_id, status, progress)
                    VALUES ($1, $2, 'watching', $3::jsonb)
                    ON CONFLICT (user_id, media_id) DO UPDATE SET
                        status = 'watching',
                        progress = COALESCE(EXCLUDED.progress, user_media.progress)
                    """,
                    user_id, media_data.id, json.dumps(progress) if progress else None,
                )
            await self.refresh_series_statuses(media_id=media_data.id, user_id=user_id)
            return media_data
        except Exception as e:
            handler.error_handle(e, context=f"add_or_update_series({title})")
            return None

    @staticmethod
    def normalize_progress(series, season, episode) -> dict | None:
        """{season, episode} to save as the last episode watched, or None when not given.

        Episode numbers past the end of a season roll over to the next one, so "log next episode"
        after S1 E10 of a 10-episode season saves S2 E1. Past the final season it stops at the
        last episode. Season 0 (specials) is never rolled into.
        """
        if not season or not episode:
            return None
        season, episode = int(season), int(episode)
        seasons = getattr(series, "seasons", None)
        if isinstance(seasons, str):
            seasons = json.loads(seasons)
        counts = {
            s["season_number"]: s.get("episode_count") or 0
            for s in seasons or []
            if s.get("season_number")
        }
        count = counts.get(season)
        if count and episode > count:
            if counts.get(season + 1):
                season, episode = season + 1, 1
            else:
                episode = count
        return {"season": season, "episode": episode}

    async def refresh_series_statuses(self, media_id: int | None = None, user_id: int | None = None) -> int:
        """Recompute watching/watched for in-progress series rows. Returns how many changed.

        No arguments: every row, to repair statuses in bulk. Called after an
        episode is logged and after the updater refreshes a series from TMDB, so a show that ends,
        or comes back with new episodes, moves its viewers to the right status.
        """
        conn = await Rimiru.shion()
        async with conn.pool.acquire() as connection:
            result = await connection.execute(SERIES_STATUS_SQL, media_id, user_id)
        return int(result.split()[-1])  # "UPDATE <n>"
    
    async def add_to_watchlist(self, user_id: int, title: str, media_type:str,tmdb_id:int|None=None):
        """Add a media entry to a user's watchlist."""
        conn = await Rimiru.shion()
        try:
            # 1. Look up or insert movie into movies table
            media_type_obj = MediaType.find_media_type(media_type)
            if not media_type_obj:
                raise ValueError("Invalid media type.")
            media_data = await self.get_cached_media(media_type_obj.value, title)
            if media_data is None:
                media_data = await self.cache_media(media_type_obj.value, tmdb_id) 
            if media_data is None:
                raise ValueError("Failed to fetch or cache movie data.")
            # Already on the list (watching or watched)? Leave it: watchlisting it again must not
            # throw away where they are. "Move back to watchlist" for movies goes through
            # add_or_update_user_movie instead.
            async with conn.pool.acquire() as connection:
                await connection.execute(
                    """
                    INSERT INTO user_media (user_id, media_id, status) VALUES ($1, $2, 'watchlist')
                    ON CONFLICT (user_id, media_id) DO NOTHING
                    """,
                    user_id, media_data.id,
                )
            return media_data
        except Exception as e:
            handler.error_handle(e, context=f"add_to_watchlist({user_id}, {title})")
            return None

    async def fetch_media_names(self):
        """Fetch all distinct media titles a user has interacted with."""
        conn = await Rimiru.shion()
        try:  
            rows = await conn.select("media", columns=["title","id","tmdb_id"], order_by="title ASC")
            return {r['title']: {"id": r["id"], "tmdb_id": r["tmdb_id"]} for r in rows}
        except Exception as e:
            handler.error_handle(e, context="fetch_media_names")
            return {}

    async def fetch_recent_media(self, limit: int = 10) -> list[dict]:
        """Titles with the most recent user activity, newest first. No user info: this backs a public endpoint."""
        conn = await Rimiru.shion()
        try:
            async with conn.pool.acquire() as connection:
                rows = await connection.fetch(
                    """
                    SELECT m.id, m.title, m.media_type, m.poster_path
                    FROM user_media um
                    JOIN media m ON m.id = um.media_id
                    WHERE m.poster_path IS NOT NULL
                    GROUP BY m.id
                    ORDER BY MAX(um.last_updated) DESC NULLS LAST
                    LIMIT $1
                    """,
                    limit,
                )
            return [
                {
                    "id": r["id"],
                    "title": r["title"],
                    "media_type": r["media_type"],
                    "poster_url": f"https://image.tmdb.org/t/p/w780{r['poster_path']}",
                }
                for r in rows
            ]
        except Exception as e:
            handler.error_handle(e, context="fetch_recent_media")
            return []

    async def get_watchlist(self, user_id: int,):
        """Fetch a user's watchlist entries.
        returns list of dicts with media details.
        """
        conn = await Rimiru.shion()
        try:

            rows = await conn.call_function(
                fn="get_user_watchlist", params=[user_id], fetch_type=FetchType.FETCH)
            return [dict(row) for row in rows]
        except Exception as e:
            handler.error_handle(e, context=f"get_watchlist({user_id})")
            return []

    async def delete_user_media(self, user_id: int, media_id: int):
        """Delete a specific media entry from a user's records."""
        conn = await Rimiru.shion()
        try:
            await conn.delete("user_media", filters={"user_id": user_id, "media_id": media_id})
            return True
        except Exception as e:
            handler.error_handle(e, context=f"delete_user_media({user_id}, {media_id})")
            return False

    # ============================================================================ #

    async def fetch_user_media(self, user_id:int, media_dict:dict[str, int]|None) -> UserMedia | None:
        """Fetch a specific media entry for a user by title and type."""
        conn = await Rimiru.shion()
        try:
            if not media_dict:
                return None
            media_id = media_dict.get("id")
            if not media_id:
                return None
            rows = await conn.call_function(fn="get_user_media_by_id", params=[user_id, media_id], fetch_type=FetchType.FETCH)

            if rows:
                return UserMedia.from_db(dict(rows[0]))
            return None
        except Exception as e:
            handler.error_handle(e, context=f"fetch_user_media({user_id}, {media_id})")
            return None

    async def check_user_completion(self, user_id: int):
        """Check if a user has completed all media in their watchlist."""
        conn = await Rimiru.shion()
        try:
            rows = await conn.call_function(
                fn="get_user_incomplete_media", params=[user_id], fetch_type=FetchType.FETCH)
            return [UserMedia.from_db(dict(r)) for r in rows]

        except Exception as e:
            handler.error_handle(e, context=f"check_user_completion({user_id})")
            return None
        
    async def get_user_watch_history(self, user_id: int):
        """Fetch a user's watch history with media details."""
        conn = await Rimiru.shion()
        try:
            rows = await conn.call_function(
                fn="get_user_watch_history", params=[user_id], fetch_type=FetchType.FETCH)
            return [UserMedia.from_db(dict(r)) for r in rows]
        except Exception as e:
            handler.error_handle(e, context=f"get_user_watch_history({user_id})")
            return None

    # ============================================================================ #
    #                                   API CALLS                                  #
    # ============================================================================ #
    def is_similar(self, a: str, b: str, threshold=0.7) -> bool:
        return SequenceMatcher(None, a.lower(), b.lower()).ratio() >= threshold


    # ============================================================
    # LOCAL ID CACHE - Check DB first before API
    # ============================================================
    async def get_cached_media(self, media_type: str, title: str) -> Movie | Series | None:
        """
        Check if we already have this media stored locally.
        Returns (tmdb_id, local_db_id) if found, else None.
        """
        conn = await Rimiru.shion()
        try:
            table = MediaType.find_media_type(media_type).table_name #type: ignore
            #print(f"Looking for cached media: {media_type} - {title}, table: {table}")
            if not table:
                return None
            if table == "movies":
                fn = "get_movie_by_title"
            else:
                fn = "get_series_by_title"
            row = await conn.call_function(fn=fn, params=[title], fetch_type=FetchType.FETCHROW)
           
            if not row:
                return None
           
            return Series.from_db(row) if media_type == "tv" else Movie.from_db(row)
        except Exception as e:
            handler.error_handle(e, context="get_cached_media")
            return None


    async def cache_media(self, media_type: str,tmdb_id: int|None=None)->Movie | Series | None:
        """
        When this is called it means this is a new entry we don't have cached yet.
        Fetch from TMDB and store in local DB.
        Since this is called after a search the multi, we assume the tmdb_id is valid.
        ALso returns the media data fetched.
        The multi-search function should ensure the ID is valid before calling this.
        Args:
            media_type: 'movie' or 'tv'
            tmdb_id: TMDB ID to fetch and cache
        """
        conn = await Rimiru.shion()
        try:
            media_type_obj = MediaType.find_media_type(media_type)
            if not media_type_obj:
                return None
            table = media_type_obj.table_name

            if not tmdb_id:
                return None
            media_data = await self.get_media_details(media_type_obj.value, tmdb_id)
            if not media_data:
                return None
            row = await conn.upsert("media", data=media_data.to_media_dict(), conflict_column="tmdb_id") 
            #print(row)
            if not row:
                return None
            insert_data = media_data.to_db_dict()
            insert_data["id"] = row.get("id")
            #print("Insert data for specific table:", insert_data)
            await conn.upsert(f"{table}", data=insert_data, conflict_column="id")

            media_data = replace(media_data, id=row.get("id"))
            return media_data
        except Exception as e:
            handler.error_handle(e, context="cache_media")
            return None

    async def search_media_multiple(self, media_type: str, name: str):
        """
        Search TMDB and return multiple results for user to choose from.

        Returns:
            List of dicts: [{id, title, year, poster_url, overview, similarity_score}, ...]
        """
        try:
            url = f"{MOVIE_BASE_URL}/search/{media_type}?query={name.replace(' ', '+')}&api_key={MOVIE_API_KEY}"
            #print(url)

            async with aiohttp.ClientSession() as session:
                async with session.get(url) as r:
                    data = await r.json()

            results = []
            for result in data.get("results", []):
                title = result.get("name") or result.get("title", "Unknown")
                year = None

                if media_type == "movie" and result.get("release_date"):
                    year = result["release_date"][:4]
                elif media_type == "tv" and result.get("first_air_date"):
                    year = result["first_air_date"][:4]

                poster_path = result.get("poster_path")
                poster_url = f"https://image.tmdb.org/t/p/w500{poster_path}" if poster_path else None

                # Calculate similarity for sorting
                similarity = self.is_similar(title, name, threshold=0.0)

                results.append({
                    "id": result["id"],
                    "title": title,
                    "year": year,
                    "poster_url": poster_url,
                    "overview": result.get("overview", "No description available."),
                    "similarity_score": similarity
                })

            # Sort by similarity score (highest first)
            results.sort(key=lambda x: x["similarity_score"], reverse=True)

            return results
        except Exception as e:
            handler.error_handle(e, context=f"search_media_multiple({media_type}, {name})")
            return []


    async def get_media_details(self, media_type: str, media_id: int | None = None)->Movie | Series | None:
        """
        Fetch media metadata from TMDB.

        Args:
            media_type: 'movie' or 'tv'
            media_id: Direct TMDB ID to fetch (skips search)

        Returns:
            Dict with media details or empty dict if not found
        """
        try:
            if not media_id:
                return None

            async with aiohttp.ClientSession() as session:
                url = f"{MOVIE_BASE_URL}/{media_type}/{media_id}?api_key={MOVIE_API_KEY}&append_to_response=watch/providers"
                #print(url)
                async with session.get(url) as resp:
                    data = await resp.json()

            if data.get("status_code") == 34:
                return None

            if not data.get("title") and not data.get("name"):
                return None

            return Series.from_api(data) if media_type == "tv" else Movie.from_api(data)
        except Exception as e:
            handler.error_handle(e, context=f"get_media_details({media_type}, {media_id})")
            return None


    async def get_media_page(self, media_type: str, tmdb_id: int) -> tuple[Movie | Series, dict] | None:
        """
        Everything the app's detail page shows, in one TMDB request: the usual Movie/Series plus
        genres, runtime, rating, cast, trailer and recommendations (see _page_extras).
        Separate from get_media_details, which the bot's add flows rely on and which stays lean.
        """
        try:
            appended = "credits,videos,recommendations"
            url = f"{MOVIE_BASE_URL}/{media_type}/{tmdb_id}?api_key={MOVIE_API_KEY}&append_to_response={appended}"
            async with aiohttp.ClientSession() as session:
                async with session.get(url) as resp:
                    data = await resp.json()

            if data.get("status_code") == 34 or not (data.get("title") or data.get("name")):
                return None

            media = Series.from_api(data) if media_type == "tv" else Movie.from_api(data)
            return media, self._page_extras(media_type, data)
        except Exception as e:
            handler.error_handle(e, context=f"get_media_page({media_type}, {tmdb_id})")
            return None

    @staticmethod
    def _page_extras(media_type: str, data: dict) -> dict:
        """The detail-page fields TMDB returns that Movie/Series don't keep."""
        image = "https://image.tmdb.org/t/p"

        # Series report a list of typical episode lengths; the first is the usual one.
        runtime = data.get("runtime")
        if media_type == "tv":
            runtimes = data.get("episode_run_time") or []
            # Often empty on TMDB; the latest episode's own length is the next best guess.
            runtime = runtimes[0] if runtimes else (data.get("last_episode_to_air") or {}).get("runtime")

        cast = [
            {
                "id": c.get("id"),
                "name": c.get("name"),
                "character": c.get("character") or None,
                "profile_url": f"{image}/w185{c['profile_path']}" if c.get("profile_path") else None,
            }
            for c in (data.get("credits") or {}).get("cast", [])[:15]
        ]

        # Movies credit a director; series credit their creators.
        if media_type == "tv":
            creators = [c.get("name") for c in data.get("created_by") or [] if c.get("name")]
        else:
            creators = [
                c.get("name") for c in (data.get("credits") or {}).get("crew", [])
                if c.get("job") == "Director" and c.get("name")
            ]

        # Prefer an official YouTube trailer, then any trailer, then a teaser.
        videos = [v for v in (data.get("videos") or {}).get("results", []) if v.get("site") == "YouTube" and v.get("key")]
        def video_rank(v: dict) -> tuple:
            return (v.get("type") != "Trailer", not v.get("official"), v.get("type") != "Teaser")
        trailer = min(videos, key=video_rank) if videos else None
        if trailer and trailer.get("type") not in ("Trailer", "Teaser"):
            trailer = None

        recommendations = [
            {
                "tmdb_id": r.get("id"),
                "media_type": "tv" if media_type == "tv" else "movie",
                "title": r.get("title") or r.get("name"),
                "poster_url": f"{image}/w342{r['poster_path']}" if r.get("poster_path") else None,
                "year": (r.get("release_date") or r.get("first_air_date") or "")[:4] or None,
            }
            for r in (data.get("recommendations") or {}).get("results", [])[:12]
            if r.get("id") and (r.get("title") or r.get("name"))
        ]

        vote_average = data.get("vote_average")
        return {
            "genres": [g.get("name") for g in data.get("genres") or [] if g.get("name")],
            "runtime": runtime,
            "tagline": data.get("tagline") or None,
            "original_language": data.get("original_language"),
            "vote_average": round(vote_average, 1) if vote_average else None,
            "vote_count": data.get("vote_count"),
            "creators": creators,
            "cast": cast,
            "trailer": {"key": trailer["key"], "name": trailer.get("name")} if trailer else None,
            "recommendations": recommendations,
        }



    # ============================================================================ #
    #                               BACKGROUND TASKS                               #
    # ============================================================================ #

    
    async def _active_media_users(self, include_app_only: bool = False) -> list[dict]:
        """users.id + discord_id of users with active media. Google-only users can't be DMed, so
        they're skipped unless include_app_only (their discord_id is None)."""
        conn = await Rimiru.shion()
        return await conn.select(
            table="user_media um JOIN users u ON u.id = um.user_id",
            columns=["DISTINCT um.user_id", "u.discord_id"],
            raw_where="um.status IN ('watchlist','watching')"
            + ("" if include_app_only else " AND u.discord_id IS NOT NULL"),
        )

    async def send_reminder_to_user(self, client, user_id: int, reminders: List[Series], semaphore: Semaphore):
        """Send episode reminders to a single user with rate limiting. user_id is the Discord ID."""
        async with semaphore:  # Limit concurrent sends
            try:
                user = await client.fetch_user(user_id)
                if not user:
                
                    return

                # Send header embed
                header_embed = discord.Embed(
                    title="📺 Upcoming Episodes This Week",
                    description=f"You have **{len(reminders)}** show(s) with new episodes coming up!",
                    color=discord.Color.blue(),
                    timestamp=datetime.now(timezone.utc)
                )
                await user.send(embed=header_embed)
                await asyncio.sleep(0.5)

                # Send individual show embeds
                for user_show in reminders:
                    embed_data = discord.Embed(
                        title=user_show.title,
                        description=user_show.next_release_info,  # FIXED
                        color=discord.Color.purple()
                    )
                    if user_show.poster_url:
                        embed_data.set_thumbnail(url=user_show.poster_url)

                    await user.send(embed=embed_data)
                    await asyncio.sleep(0.5)  # Rate limit between messages

            except discord.Forbidden:
                handler.log_task(context="Discord.Forbidden reminder media", message=f"[REMINDERS] Cannot send DM to user {user_id} (DMs disabled)", level="warning")
            except discord.HTTPException as e:
                handler.log_task(context="Discord.HTTPException reminder media", message=f"[REMINDERS] Discord API error for user {user_id}: {e}", level="warning")
            except Exception as e:
                handler.error_handle(e, context=f"send_reminder_to_{user_id}")

    async def send_incomplete_reminder_to_user(self, client, user_id: int, incomplete: list[UserMedia], semaphore: Semaphore):
        """Send incomplete media reminders to a single user. user_id is the Discord ID."""
        async with semaphore:
            try:
                user = await client.fetch_user(user_id)
                if not user:
                    return

                # Send header message
                header_embed = discord.Embed(
                    title="📚 Your Incomplete Media",
                    description=f"You have **{len(incomplete)}** item(s) to catch up on",
                    color=discord.Color.orange(),
                    timestamp=datetime.now(timezone.utc)
                )
                await user.send(embed=header_embed)
                await asyncio.sleep(0.5)

                # Send individual embed for each media
                for media in incomplete:
                    embed_data = media.to_embed_dict() 
                    embed = discord.Embed(
                        title=embed_data["title"],          
                        description=embed_data["description"],
                        color=embed_data["color"]             
                    )
                    
                    if embed_data.get("thumbnail"):
                        embed.set_thumbnail(url=embed_data["thumbnail"])

                    for field in embed_data["fields"]:
                        embed.add_field(
                            name=field["name"],
                            value=field["value"],
                            inline=field.get("inline", False)
                        )

                    await user.send(embed=embed)  
                    await asyncio.sleep(0.5)

                # Send footer message
                footer_embed = discord.Embed(
                    description="✅ All incomplete media listed above!",
                    color=discord.Color.green()
                )
                await user.send(embed=footer_embed)

            except discord.Forbidden:
                handler.log_task(context="Discord.Forbidden reminder media", message=f"[REMINDERS] Cannot send DM to user {user_id} (DMs disabled)", level="warning")
            except discord.HTTPException as e:
                handler.log_task(context="Discord.HTTPException reminder media", message=f"[REMINDERS] Discord API error for user {user_id}: {e}", level="warning")
            except Exception as e:
                handler.error_handle(e, context=f"send_incomplete_reminder_{user_id}")

    async def send_upcoming_episode_reminders(self, client):
        """Send reminders to users about upcoming episodes - PARALLEL VERSION"""
        conn = await Rimiru.shion()
        try:
            # Get all users with active media. App-only users get the Cyan notification, not the DM.
            rows = await self._active_media_users(include_app_only=True)

            if not rows:
                handler.log_task(context="REMINDERS", message="No users to check", level="Skip")
                return

            # Fetch reminders for all users (keyed by Discord ID for sending)
            user_reminders = []
            for row in rows:
                user_id = row["user_id"]
                try:
                    reminders = await conn.call_function(
                        fn="get_user_upcoming_episodes",
                        params=[user_id, 7],
                        fetch_type=FetchType.FETCH
                    )

                    reminders = [Series.from_db(dict(r)) for r in reminders]

                    if reminders:
                        if row["discord_id"] is not None:
                            user_reminders.append((row["discord_id"], reminders))
                        titles = [r.title for r in reminders]
                        more = f" and {len(titles) - 3} more" if len(titles) > 3 else ""
                        await NotificationManager.notify(
                            [user_id], "episodes",
                            "New episodes this week" if len(titles) > 1 else f"New episode of {titles[0]} this week",
                            ", ".join(titles[:3]) + more if len(titles) > 1 else "",
                            "/home",
                        )
                except Exception as e:
                    handler.error_handle(e, context=f"fetch_reminders_{user_id}")
                    continue  
                
            if not user_reminders:
                handler.log_task(context="REMINDERS", message="No upcoming episodes to notify about", level="Skip")
                return

            handler.log_task(context="REMINDERS", message=f"Sending notifications to {len(user_reminders)} users", level="Info")

            # Create semaphore to limit concurrent sends (avoid rate limits)
            semaphore = Semaphore(3)  # Max 3 users being notified simultaneously

            # Send reminders in parallel
            tasks = [
                self.send_reminder_to_user(client, user_id, reminders, semaphore)
                for user_id, reminders in user_reminders
            ]

            await asyncio.gather(*tasks, return_exceptions=True)
            handler.log_task(context="REMINDERS", message=f"[REMINDERS] Finished sending episode reminders", level="Info")

        except Exception as e:
            handler.error_handle(e, context="send_upcoming_episode_reminders")

    async def upcoming_reminders(self, user_id: int) -> list[UserMedia]|None:
        """Get reminders to users about upcoming episodes - for user requested reminder check"""
        conn = await Rimiru.shion()
        try:
            reminders = await conn.call_function(
                    fn="get_user_upcoming_episodes_with_progress",
                    params=[user_id, 7],
                    fetch_type=FetchType.FETCH
                )
            return [UserMedia.from_db(dict(r)) for r in reminders]
        except Exception as e:
            handler.error_handle(e, context="send_upcoming_episode_reminders")
            return None

    async def send_incomplete_media_reminders(self, client):
        """Send reminders about incomplete media - PARALLEL VERSION"""
        try:
            # Get all users who have incomplete media
            rows = await self._active_media_users()

            if not rows:
                print("[REMINDERS] No users to check for incomplete media")
                return

            # Fetch incomplete media for all users (keyed by Discord ID for sending)
            user_incomplete = []
            for row in rows:
                user_id = row["user_id"]
                try:
                    incomplete = await self.check_user_completion(user_id)
                    if incomplete:
                        user_incomplete.append((row["discord_id"], incomplete))
                except Exception as e:
                    handler.error_handle(e, context=f"check_completion_{user_id}")
                    continue
                
            if not user_incomplete:
                handler.log_task(context="REMINDERS", message="[REMINDERS] No incomplete media to notify about", level="Skip")
                return

            handler.log_task(context="REMINDERS", message=f"[REMINDERS] Sending incomplete media notifications to {len(user_incomplete)} users", level="Info")

            # Create semaphore to limit concurrent sends
            semaphore = Semaphore(3)  # Max 3 users simultaneously

            # Send reminders in parallel
            tasks = [
                self.send_incomplete_reminder_to_user(client, user_id, incomplete, semaphore)
                for user_id, incomplete in user_incomplete
            ]

            await asyncio.gather(*tasks, return_exceptions=True)
            handler.log_task(context="REMINDERS", message=f"[REMINDERS] Finished sending incomplete media reminders", level="Info")

        except Exception as e:
            handler.error_handle(e, context="send_incomplete_media_reminders")


    async def update_series_details(self, series_id: int, tmdb_id: int):
        """Update a single series with latest data from TMDB."""
        conn = await Rimiru.shion()
        try:
            # Fetch latest data from TMDB
            media_data = await self.get_media_details(MediaType.SERIES.value, tmdb_id)
            if not media_data:
                return False

            # Update media table
            insert_data = media_data.to_media_dict()
            await conn.upsert("media", 
                             data=insert_data, 
                             conflict_column="tmdb_id")

            # Update series_details table
            update_data = media_data.to_db_dict()
            update_data["id"] = series_id
            await conn.upsert("series",
                             data=update_data,
                             conflict_column="id")

            # The show may have ended (caught-up viewers are now done) or got new episodes.
            await self.refresh_series_statuses(media_id=series_id)
            return True
        except Exception as e:
            handler.error_handle(e, context=f"update_series_details({series_id})")
            return False

    async def update_movie_details(self, movie_id: int, tmdb_id: int):
        """Update a single movie with latest data from TMDB."""
        conn = await Rimiru.shion()
        try:
            # Fetch latest data from TMDB
            media_data = await self.get_media_details(MediaType.MOVIE.value, tmdb_id)
            if not media_data:
                return False

            # Update media table
            await conn.upsert("media", 
                             data=media_data.to_media_dict(), 
                             conflict_column="tmdb_id")

            # Update movies_details table
            update_data = media_data.to_db_dict()
            update_data["id"] = movie_id
            await conn.upsert("movies", 
                             data=update_data, 
                             conflict_column="id")

            return True
        except Exception as e:
            handler.error_handle(e, context=f"update_movie_details({movie_id})")
            return False

    async def get_series_needing_update(self):
        """Get series that need updating based on their status and last update."""
        conn = await Rimiru.shion()
        try:
            rows = await conn.call_function(
                fn="get_series_needing_update", 
                fetch_type=FetchType.FETCH
            )
            return [{"id": r["id"], "tmdb_id": r["tmdb_id"]} for r in rows]
        except Exception as e:
            handler.error_handle(e, context="get_series_needing_update")
            return []

    async def get_movies_needing_update(self):
        """Get movies that need updating (much less frequent than series)."""
        conn = await Rimiru.shion()
        try:
            rows = await conn.call_function(
                fn="get_movies_needing_update",  
                fetch_type=FetchType.FETCH
            )
            return [{"id": r["id"], "tmdb_id": r["tmdb_id"]} for r in rows]
        except Exception as e:
            handler.error_handle(e, context="get_movies_needing_update")
            return []

    async def series_background_updater(self):
        """Background task to periodically update series data."""
        handler.log_task(context="UPDATER", message="[UPDATER] Series background updater started", level="Info")
        try:
            # Get series that need updating
            series_list = await self.get_series_needing_update()

            if series_list:
                handler.log_task(context="UPDATER", message=f"[UPDATER] Updating {len(series_list)} series...", level="Info")

                updated_count = 0
                failed_count = 0

                for series in series_list:
                    success = await self.update_series_details(series["id"], series["tmdb_id"])
                    if success:
                        updated_count += 1
                    else:
                        failed_count += 1
                    await asyncio.sleep(0.5)  # Rate limit

                handler.log_task(context="UPDATER", message=f"[UPDATER] Series update complete: {updated_count} updated, {failed_count} failed", level="Info")
            else:
                handler.log_task(context="UPDATER", message="[UPDATER] No series need updating at this time", level="Info")

        except Exception as e:
            handler.error_handle(e, context="series_background_updater")

    async def movie_background_updater(self):
        """Background task to periodically update movie data (less frequent than series)."""
        handler.log_task(context="UPDATER", message="[UPDATER] Movie background updater started", level="Info")
        try:
            movies_list = await self.get_movies_needing_update()
            if movies_list:
                handler.log_task(context="UPDATER", message=f"[UPDATER] Updating {len(movies_list)} movies...", level="Info")
                updated_count = 0
                failed_count = 0
                for movie in movies_list:
                    success = await self.update_movie_details(movie["id"], movie["tmdb_id"])
                    if success:
                        updated_count += 1
                    else:
                        failed_count += 1
                    # Rate limiting
                    await asyncio.sleep(0.5)  
                handler.log_task(context="UPDATER", message=f"[UPDATER] Movie update complete: {updated_count} updated, {failed_count} failed", level="Info")
            else:
                handler.log_task(context="UPDATER", message="[UPDATER] No movies need updating at this time", level="Info")
           
        except Exception as e:
            handler.error_handle(e, context="movie_background_updater")
    
    # The reminder loops remember when they last ran (task_schedule), so restarting the bot,
    # e.g. on every deploy, doesn't send everyone their reminders again.
    UPCOMING_EVERY = timedelta(hours=168 if BOT_MODE == "production" else 0.02)  # weekly
    INCOMPLETE_EVERY = timedelta(hours=672 if BOT_MODE == "production" else 0.02)  # 4 weeks

    @tasks.loop(hours=UPCOMING_EVERY.total_seconds() / 3600)
    async def send_upcoming_episode_reminders_loop(self, client):
        await client.wait_until_ready()
        try:
            await self.send_upcoming_episode_reminders(client)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            handler.error_handle(e, context="upcoming_episode_loop")
        await task_schedule.mark_ran("upcoming_episode_reminders")

    @send_upcoming_episode_reminders_loop.before_loop
    async def before_upcoming_episode_reminders(self):
        await task_schedule.wait_until_due("upcoming_episode_reminders", self.UPCOMING_EVERY)

    @tasks.loop(hours=INCOMPLETE_EVERY.total_seconds() / 3600)
    async def send_incomplete_media_reminders_loop(self, client):
        await client.wait_until_ready()
        try:
            await self.send_incomplete_media_reminders(client)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            handler.error_handle(e, context="incomplete_media_loop")
        await task_schedule.mark_ran("incomplete_media_reminders")

    @send_incomplete_media_reminders_loop.before_loop
    async def before_incomplete_media_reminders(self):
        await task_schedule.wait_until_due("incomplete_media_reminders", self.INCOMPLETE_EVERY)


    

        
   
    
