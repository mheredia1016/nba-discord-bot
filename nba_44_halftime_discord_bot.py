import asyncio
import io
import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Dict, List, Optional, Set

import aiohttp
import discord
from discord.ext import commands, tasks

TEAM_COLORS = {
    "ATL": 0xE03A3E, "BOS": 0x007A33, "BKN": 0x000000, "CHA": 0x1D1160,
    "CHI": 0xCE1141, "CLE": 0x860038, "DAL": 0x00538C, "DEN": 0x0E2240,
    "DET": 0xC8102E, "GSW": 0x1D428A, "HOU": 0xCE1141, "IND": 0x002D62,
    "LAC": 0xC8102E, "LAL": 0x552583, "MEM": 0x5D76A9, "MIA": 0x98002E,
    "MIL": 0x00471B, "MIN": 0x0C2340, "NOP": 0x0C2340, "NYK": 0x006BB6,
    "OKC": 0x007AC1, "ORL": 0x0077C0, "PHI": 0x006BB6, "PHX": 0x1D1160,
    "POR": 0xE03A3E, "SAC": 0x5A2D81, "SAS": 0xC4CED4, "TOR": 0xCE1141,
    "UTA": 0x002B5C, "WAS": 0x002B5C,
}

TEAM_NAMES = {
    "ATL": "Atlanta Hawks", "BOS": "Boston Celtics", "BKN": "Brooklyn Nets",
    "CHA": "Charlotte Hornets", "CHI": "Chicago Bulls", "CLE": "Cleveland Cavaliers",
    "DAL": "Dallas Mavericks", "DEN": "Denver Nuggets", "DET": "Detroit Pistons",
    "GSW": "Golden State Warriors", "HOU": "Houston Rockets", "IND": "Indiana Pacers",
    "LAC": "Los Angeles Clippers", "LAL": "Los Angeles Lakers", "MEM": "Memphis Grizzlies",
    "MIA": "Miami Heat", "MIL": "Milwaukee Bucks", "MIN": "Minnesota Timberwolves",
    "NOP": "New Orleans Pelicans", "NYK": "New York Knicks", "OKC": "Oklahoma City Thunder",
    "ORL": "Orlando Magic", "PHI": "Philadelphia 76ers", "PHX": "Phoenix Suns",
    "POR": "Portland Trail Blazers", "SAC": "Sacramento Kings", "SAS": "San Antonio Spurs",
    "TOR": "Toronto Raptors", "UTA": "Utah Jazz", "WAS": "Washington Wizards",
}


def get_team_color(team_abbr: str) -> int:
    return TEAM_COLORS.get(team_abbr.upper(), 0x2F3136)


def get_team_logo_url(team_abbr: str) -> str:
    return f"https://a.espncdn.com/combiner/i?img=/i/teamlogos/nba/500/{team_abbr.lower()}.png"


def get_player_photo_url(player_id: str) -> str:
    return f"https://cdn.nba.com/headshots/nba/latest/260x190/{player_id}.png"


DISCORD_TOKEN = os.getenv("DISCORD_BOT_TOKEN", "")
DISCORD_CHANNEL_ID = int(os.getenv("DISCORD_CHANNEL_ID", "0"))
POLL_SECONDS = int(os.getenv("POLL_SECONDS", "15"))
DEBUG_STATS = os.getenv("DEBUG_STATS", "false").lower() == "true"

HIGHLIGHTLY_API_KEY = os.getenv("HIGHLIGHTLY_API_KEY", "").strip()
HIGHLIGHTLY_PRODUCT = os.getenv("HIGHLIGHTLY_PRODUCT", "all").lower()
HIGHLIGHTLY_DAILY_LIMIT = max(0, int(os.getenv("HIGHLIGHTLY_DAILY_LIMIT", "0")))
HIGHLIGHTLY_BASES = {"all": "https://sports.highlightly.net/nba", "nba": "https://nba.highlightly.net"}

ODDS_API_KEY = os.getenv("ODDS_API_KEY", "")
ODDS_API_BASE = "https://api.the-odds-api.com/v4/sports/basketball_nba"

DATA_HEADERS = {
    "Accept": "application/json,text/plain,*/*",
    "User-Agent": "NBAAlertsBot/1.0",
}
TEAM_ALIASES = {"NY": "NYK", "SA": "SAS", "GS": "GSW", "NO": "NOP", "UTAH": "UTA", "WSH": "WAS", "BKN": "BKN", "BRK": "BKN"}

def normalize_team(value):
    value = str(value or "").upper()
    return TEAM_ALIASES.get(value, value)


TEAM_FILTER = {
    normalize_team(team.strip())
    for team in os.getenv("TEAM_FILTER", "").split(",")
    if team.strip()
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("nba_alert_bot")


@dataclass
class PlayerHit:
    game_id: str
    player_id: str
    player_name: str
    team_abbr: str
    opponent_abbr: str
    assists: int
    rebounds: int
    points: int
    threes_made: int
    minutes: str
    game_status: str
    game_period: int
    game_clock: str
    matchup: str
    alert_type: str
    source: str = "ESPN"

    @property
    def dedupe_key(self) -> str:
        return f"{self.game_id}:{self.player_id}:{self.alert_type}"


@dataclass
class OddsPick:
    book: str
    market_key: str
    label: str
    side: str
    line: Optional[float]
    price: Optional[int]
    link: Optional[str] = None

    def display(self) -> str:
        line_txt = "" if self.line is None else f" {self.line:g}"
        price_txt = "" if self.price is None else f" ({self.price:+d})"
        book_txt = f"[{self.book}]({self.link})" if self.link else self.book
        return f"{book_txt} — {self.side}{line_txt} {self.label}{price_txt}"


def clean_time(val: str) -> str:
    if not val:
        return ""
    val = val.replace("PT", "").replace(".00S", "")
    if "M" in val:
        mins, rest = val.split("M", 1)
        secs = rest.replace("S", "") or "0"
        return f"{int(mins)}:{int(secs):02d}"
    return val.replace("S", "")


def build_alert_embed(hit: PlayerHit, odds_pick: Optional[OddsPick] = None) -> discord.Embed:
    pretty_clock = clean_time(hit.game_clock)
    pretty_minutes = clean_time(hit.minutes)

    if hit.alert_type == "early-watch":
        title = "📈 Q1 Stat Watch"
        stat_line = f"**{hit.assists} AST • {hit.rebounds} REB • {hit.points} PTS**"

        if hit.assists >= 3 and hit.rebounds >= 3:
            tag = "🔥 All-Around"
        elif hit.assists >= 3:
            tag = "🎯 Playmaker"
        elif hit.rebounds >= 3:
            tag = "🧱 Glass Cleaner"
        else:
            tag = ""

        if tag:
            stat_line += f"\n{tag}"

        subtitle = "Early activity"
    elif hit.alert_type == "q2-stat-watch":
        title = "⚡ Q2 Stat Watch"
        stat_line = f"**{hit.assists} AST • {hit.rebounds} REB • {hit.points} PTS**"

        if hit.assists >= 3 and hit.rebounds >= 3:
            tag = "🔥 All-Around"
        elif hit.assists >= 3:
            tag = "🎯 Playmaker"
        elif hit.rebounds >= 3:
            tag = "🧱 Glass Cleaner"
        else:
            tag = ""

        if tag:
            stat_line += f"\n{tag}"

        subtitle = "Mid-game activity"

    elif hit.alert_type == "triple-double-watch":
        title = "👀 Triple-Double Watch"
        stat_line = f"**{hit.points} PTS • {hit.rebounds} REB • {hit.assists} AST**"
        subtitle = "Halftime"
    elif hit.alert_type == "hes-on-fire":
        title = "🔥 He's On Fire"
        stat_line = f"**{hit.points} PTS • {hit.threes_made} 3PM**"
        subtitle = "Hot shooting start"
    else:
        title = "🚨 Double-Double Watch 🚨"
        stat_line = f"**{hit.assists} AST • {hit.rebounds} REB • {hit.points} PTS**"
        subtitle = "Halftime"

    embed = discord.Embed(
        title=title,
        description=f"**{hit.player_name}** ({hit.team_abbr})\n{stat_line}\n\n**{hit.matchup}**",
        color=get_team_color(hit.team_abbr),
    )

    embed.set_footer(text=hit.team_abbr, icon_url=get_team_logo_url(hit.team_abbr))
    embed.add_field(name="Game", value=f"{hit.game_status or 'Live'} • {subtitle}", inline=True)
    embed.add_field(name="Minutes", value=pretty_minutes or hit.minutes or "-", inline=True)

    if pretty_clock:
        embed.add_field(name="Clock", value=pretty_clock, inline=True)

    if odds_pick:
        embed.add_field(
            name="Best Related Odds",
            value=f"{odds_pick.display()}\n⚠️ Odds may be pregame/last available.",
            inline=False,
        )

    return embed


class NBAAlertBot(commands.Bot):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents)
        self.session: Optional[aiohttp.ClientSession] = None
        self.alerted: Set[str] = set()
        self.odds_events_cache: List[dict] = []
        self.odds_events_cache_cycle: int = 0
        self.poll_cycle: int = 0
        self.cdn_blocked_until = 0.0
        self.espn_blocked_until = 0.0
        self.source_failures = {}
        self.scoreboard_available = False
        self.boxscore_failures = 0
        self.next_scoreboard_poll = 0.0
        self.provider_status = {}
        self.highlightly_base = HIGHLIGHTLY_BASES.get(HIGHLIGHTLY_PRODUCT, HIGHLIGHTLY_BASES["all"])
        self.highlightly_product_checked = False
        self.highlightly_tier = "UNKNOWN"
        self.highlightly_blocked_until = 0.0
        self.highlightly_failures = 0
        self.highlightly_usage_day = ""
        self.highlightly_requests = 0
        self.highlightly_budget_warned = False
        self.highlightly_sample_checked = False
        self.highlightly_team_logos = {}
        self.highlightly_photo_cache = {}
        self.highlightly_game_teams = {}

    async def probe_bigballs(self) -> None:
        key = os.getenv("BIGBALLS_API_KEY", "")
        if not key:
            return
        assert self.session is not None
        async def probe(path, params=None):
            try:
                async with self.session.get(
                    "https://api.bigballsdata.com" + path,
                    params=params, headers={"Authorization": "Bearer " + key},
                    timeout=aiohttp.ClientTimeout(total=15), allow_redirects=False,
                ) as response:
                    log.info("BigBalls %s HTTP %s", path, response.status)
                    if response.status != 200:
                        return None
                    return await response.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                log.warning("BigBalls probe failed: %s", type(exc).__name__)
                return None
        account = await probe("/v1/user/me")
        if account is None:
            return
        matches = await probe("/v1/matches", {"sport": "basketball", "league": "nba", "status": "live", "limit": 10})
        log.info("BigBalls matches response keys=%s", sorted(matches) if isinstance(matches, dict) else type(matches).__name__)
        rows = matches.get("data", []) if isinstance(matches, dict) else []
        if not isinstance(rows, list):
            log.warning("BigBalls unexpected match response shape")
            return
        log.info("BigBalls live match candidates: %d", len(rows))
        for row in rows[:2]:
            if not isinstance(row, dict):
                continue
            log.info("BigBalls match fields=%s status=%s period=%s clock=%s", sorted(row), row.get("status"), row.get("period"), row.get("clock"))
            if str(row.get("status", "")).lower() not in ("live", "in_progress", "inprogress"):
                continue
            game_id = row.get("match_id") or row.get("id")
            if not game_id or not str(game_id).replace("-", "").isalnum():
                continue
            box = await probe("/v1/live-stats/basketball/" + str(game_id) + "/players")
            if isinstance(box, dict):
                data = box.get("data")
                log.info("BigBalls box keys=%s data type=%s data fields=%s", sorted(box), type(data).__name__, sorted(data) if isinstance(data, dict) else (sorted(data[0]) if isinstance(data, list) and data and isinstance(data[0], dict) else []))
                players = data.get("players", []) if isinstance(data, dict) else data
                if isinstance(players, list):
                    log.info("BigBalls live player count=%d", len(players))
                    for player in players[:3]:
                        if isinstance(player, dict):
                            stats = player.get("stats", [])
                            log.info("BigBalls live player sample: name=%s fields=%s stats=%s", player.get("name"), sorted(player), str(stats)[:1500])
                meta = box.get("meta")
                if isinstance(meta, dict):
                    log.info("BigBalls box timestamps: first=%s last=%s", meta.get("box_first_written_at"), meta.get("box_last_updated_at"))
        if not rows:
            log.info("BigBalls: no live matches returned; repeat during a game")

    async def setup_hook(self) -> None:
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        self.poll_live_games.start()
        if HIGHLIGHTLY_API_KEY:
            log.info("Highlightly enabled as NBA data provider (key configured)")
        else:
            await self.probe_bigballs()

    async def close(self) -> None:
        if self.session and not self.session.closed:
            await self.session.close()
        await super().close()

    async def on_ready(self) -> None:
        log.info("Logged in as %s (%s)", self.user, self.user.id if self.user else "?")

    async def fetch_player_photo_bytes(self, player_id: str, team_abbr: str, source: str) -> Optional[bytes]:
        """Try ESPN headshot, NBA headshot, then ESPN team logo."""
        assert self.session is not None
        urls = [f"https://a.espncdn.com/i/headshots/nba/players/full/{player_id}.png" if source == "ESPN" else get_player_photo_url(player_id), get_team_logo_url(team_abbr)]
        for url in urls:
            try:
                async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status != 200:
                        log.info("Image unavailable (%s): %s", resp.status, url)
                        continue
                    data = await resp.read()
                    content_type = resp.headers.get("Content-Type", "").lower()
                    if data.startswith(b"\x89PNG\r\n\x1a\n") or data.startswith(b"\xff\xd8\xff") or "image/" in content_type:
                        if len(data) > 100:
                            return data
                    log.warning("Image response was not an image: %s", url)
            except Exception as exc:
                log.warning("Image fetch failed for %s: %s", url, exc)
        return None

    @tasks.loop(seconds=POLL_SECONDS)
    async def poll_live_games(self) -> None:
        try:
            if time.monotonic() < self.next_scoreboard_poll:
                return
            self.poll_cycle += 1

            if not DISCORD_CHANNEL_ID:
                log.warning("DISCORD_CHANNEL_ID is not set. Skipping poll.")
                return

            if not HIGHLIGHTLY_API_KEY and time.monotonic() < min(self.espn_blocked_until, self.cdn_blocked_until):
                return
            log.info("Polling cycle started")
            self.scoreboard_available = False
            self.boxscore_failures = 0
            hits = await self.find_alert_hits()
            if not self.scoreboard_available:
                log.warning("Live scoreboard unavailable; alerts skipped (not zero qualifying players)")
                return
            if self.boxscore_failures:
                log.warning("Partial live data: %s box scores unavailable; %s qualifying hits from available games", self.boxscore_failures, len(hits))
            else:
                log.info("Found %s qualifying hits this cycle", len(hits))

            if not hits:
                return

            try:
                channel = await self.fetch_channel(DISCORD_CHANNEL_ID)
            except Exception:
                log.exception("Channel %s could not be fetched.", DISCORD_CHANNEL_ID)
                return

            for hit in hits:
                if hit.dedupe_key in self.alerted:
                    log.info("Skipping duplicate hit %s", hit.dedupe_key)
                    continue

                if await self.send_player_alert(channel, hit):
                    self.alerted.add(hit.dedupe_key)

        except Exception:
            log.exception("poll_live_games crashed this cycle")

    async def send_player_alert(self, channel, hit: PlayerHit) -> None:
        odds_pick = await self.get_best_related_odds(hit)
        embed = build_alert_embed(hit, odds_pick)

        try:
            if hit.source == "Highlightly":
                logo = self.highlightly_team_logos.get(hit.team_abbr) or get_team_logo_url(hit.team_abbr)
                photo = await self.highlightly_player_photo(hit.player_id)
                embed.set_footer(text=hit.team_abbr, icon_url=logo)
                embed.set_thumbnail(url=photo or logo)
                await channel.send(embed=embed)
                log.info("Sent alert for %s", hit.dedupe_key)
                return True
            photo_bytes = await self.fetch_player_photo_bytes(hit.player_id, hit.team_abbr, hit.source)

            if photo_bytes:
                file = discord.File(fp=io.BytesIO(photo_bytes), filename=f"player_{hit.player_id}.png")
                embed.set_thumbnail(url=f"attachment://player_{hit.player_id}.png")
                await channel.send(embed=embed, file=file)
            else:
                embed.set_thumbnail(url=get_team_logo_url(hit.team_abbr))
                await channel.send(embed=embed)

            log.info("Sent alert for %s", hit.dedupe_key)
            return True
        except Exception:
            log.exception("Failed to send alert for %s", hit.dedupe_key)
            return False

    @poll_live_games.before_loop
    async def before_poll(self) -> None:
        await self.wait_until_ready()

    async def request_json(self, url: str, source: str, params=None):
        assert self.session is not None
        until_attr = "espn_blocked_until" if source == "ESPN" else "cdn_blocked_until"
        if time.monotonic() < getattr(self, until_attr):
            return None
        try:
            async with self.session.get(url, params=params, headers=DATA_HEADERS, timeout=aiohttp.ClientTimeout(total=12)) as resp:
                raw = await resp.text(errors="replace")
                self.provider_status[source] = f"HTTP {resp.status}"
                if resp.status in (403, 429):
                    failures = self.source_failures.get(source, 0) + 1
                    self.source_failures[source] = failures
                    delay = min(3600, (300 if resp.status == 403 else 120) * 2 ** min(failures - 1, 5))
                    try:
                        delay = max(delay, float(resp.headers.get("Retry-After", "0")))
                    except ValueError:
                        pass
                    setattr(self, until_attr, time.monotonic() + delay)
                    log.warning("%s HTTP %s; pausing source for %.0fs", source, resp.status, delay)
                    log.warning("%s denial details: server=%r content-type=%r body=%r", source, resp.headers.get("Server"), resp.headers.get("Content-Type"), raw[:500])
                    return None
                if resp.status != 200:
                    log.warning("%s HTTP %s: %s", source, resp.status, raw[:120])
                    return None
                data = json.loads(raw)
                if not isinstance(data, dict):
                    return None
                self.source_failures[source] = 0
                return data
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            failures = self.source_failures.get(source, 0) + 1
            self.source_failures[source] = failures
            delay = min(3600, 300 * 2 ** min(failures - 1, 5))
            setattr(self, until_attr, time.monotonic() + delay)
            self.provider_status[source] = f"{type(exc).__name__}; cooldown {delay}s"
            log.warning("%s %s; pausing source for %ds", source, type(exc).__name__, delay)
            return None

    def highlightly_budget(self) -> int:
        # Default to a small trial budget until the API reports a paid tier.
        if HIGHLIGHTLY_DAILY_LIMIT:
            return HIGHLIGHTLY_DAILY_LIMIT
        return 5000 if self.highlightly_tier in {"PRO", "ULTRA", "MEGA"} else 85

    def highlightly_interval(self) -> int:
        return 60 if self.highlightly_budget() > 100 else 300

    async def highlightly_request(self, path: str, params=None, allow_product_check=False):
        assert self.session is not None
        day = datetime.now(timezone.utc).date().isoformat()
        if day != self.highlightly_usage_day:
            self.highlightly_usage_day = day
            self.highlightly_requests = 0
            self.highlightly_budget_warned = False
        if time.monotonic() < self.highlightly_blocked_until:
            return None
        if self.highlightly_requests >= self.highlightly_budget():
            if not self.highlightly_budget_warned:
                log.warning("Highlightly local daily request budget reached (%d); pausing until next UTC day", self.highlightly_budget())
                self.highlightly_budget_warned = True
            self.provider_status["Highlightly"] = "local daily budget reached"
            return None
        self.highlightly_requests += 1
        try:
            async with self.session.get(
                self.highlightly_base + path,
                params=params,
                headers={"x-rapidapi-key": HIGHLIGHTLY_API_KEY, "Accept": "application/json"},
                timeout=aiohttp.ClientTimeout(total=12),
                allow_redirects=False,
            ) as resp:
                status = resp.status
                self.provider_status["Highlightly"] = f"HTTP {status}"
                log.info("Highlightly %s HTTP %s (local requests %d/%d)", path, status, self.highlightly_requests, self.highlightly_budget())
                if status == 200:
                    payload = await resp.json(content_type=None)
                    self.highlightly_failures = 0
                    if path == "/matches":
                        self.highlightly_product_checked = True
                    return payload
                # The two official bases require different product entitlements.
                # Try the other documented product once, never to evade rate limits.
                if status in (401, 403, 404) and allow_product_check and not self.highlightly_product_checked:
                    self.highlightly_product_checked = True
                    self.highlightly_base = next(base for base in HIGHLIGHTLY_BASES.values() if base != self.highlightly_base)
                    log.info("Checking alternate official Highlightly product endpoint")
                elif status in (401, 403, 429) or status >= 500:
                    self.highlightly_failures += 1
                    delay = min(3600, 300 * 2 ** min(self.highlightly_failures - 1, 4))
                    try:
                        delay = max(delay, float(resp.headers.get("Retry-After", "0")))
                    except ValueError:
                        pass
                    self.highlightly_blocked_until = time.monotonic() + delay
                    log.warning("Highlightly HTTP %d; cooling down for %.0fs", status, delay)
                    return None
                else:
                    return None
            return await self.highlightly_request(path, params=params)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            self.highlightly_failures += 1
            delay = min(3600, 300 * 2 ** min(self.highlightly_failures - 1, 4))
            self.highlightly_blocked_until = time.monotonic() + delay
            self.provider_status["Highlightly"] = type(exc).__name__
            log.warning("Highlightly %s; cooling down for %ds", type(exc).__name__, delay)
            return None

    async def highlightly_matches(self, date: str):
        rows = []
        offset = 0
        while True:
            payload = await self.highlightly_request("/matches", {
                "league": "NBA", "date": date, "timezone": "America/Chicago",
                "limit": 100, "offset": offset,
            }, allow_product_check=True)
            if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                return None
            tier = str((payload.get("plan") or {}).get("tier", "")).upper()
            if tier:
                self.highlightly_tier = tier
            batch = payload["data"]
            rows.extend(row for row in batch if isinstance(row, dict) and row.get("league") == "NBA")
            total = (payload.get("pagination") or {}).get("totalCount", len(batch))
            offset += len(batch)
            if not batch or offset >= int(total or 0):
                break
        return rows

    @staticmethod
    def highlightly_clock(value) -> str:
        # The documented clock is numeric but its units are not specified.
        # Do not display a potentially incorrect minutes/seconds conversion.
        if isinstance(value, str) and ":" in value:
            return value
        return ""

    @staticmethod
    def normalize_highlightly_game(row: dict) -> dict:
        state = row.get("state") or {}
        status = str(state.get("description") or "")
        try:
            period = int(state.get("period") or 0)
        except (ValueError, TypeError):
            period = 0
        if status.casefold() == "half time":
            period = 2
        active = status.casefold() in {"in progress", "end period", "half time"} and period in (1, 2)
        return {
            "gameId": str(row.get("id") or ""),
            "homeTeam": {"teamTricode": (row.get("homeTeam") or {}).get("abbreviation", "")},
            "awayTeam": {"teamTricode": (row.get("awayTeam") or {}).get("abbreviation", "")},
            "period": period,
            "gameStatus": 2 if active else 0,
            "gameClock": NBAAlertBot.highlightly_clock(state.get("clock")),
            "gameStatusText": "Halftime" if status.casefold() == "half time" else f"Q{period} • {status}",
            "_source": "Highlightly",
        }

    @staticmethod
    def parse_highlightly_box(payload, team_ids=None) -> dict:
        if not isinstance(payload, list) or len(payload) != 2:
            return {}
        result = {"game": {"homeTeam": {"players": []}, "awayTeam": {"players": []}}}
        names = {
            "Total Assists": "assists",
            "Total Rebounds": "reboundsTotal",
            "Total Points Scored": "points",
            "Successful 3PT Field Goals": "threePointersMade",
            "Total Minutes Played": "minutes",
        }
        for index, group in enumerate(payload):
            if not isinstance(group, dict) or not isinstance(group.get("boxScores"), list):
                return {}
            key = ("homeTeam", "awayTeam")[index]
            group_id = str((group.get("team") or {}).get("id") or "")
            if team_ids and group_id:
                if group_id == team_ids[0]:
                    key = "homeTeam"
                elif group_id == team_ids[1]:
                    key = "awayTeam"
                else:
                    return {}
            for row in group["boxScores"]:
                if not isinstance(row, dict):
                    continue
                player = row.get("player") or {}
                if not player.get("id") or not player.get("name"):
                    continue
                stats = {}
                for item in row.get("statistics") or []:
                    if not isinstance(item, dict):
                        continue
                    name = names.get(item.get("name"))
                    if not name:
                        continue
                    try:
                        number = float(item.get("value"))
                        if number < 0:
                            continue
                        stats[name] = str(number).removesuffix(".0") if name == "minutes" else int(number)
                    except (ValueError, TypeError, OverflowError):
                        continue
                if not any(k in stats for k in ("assists", "reboundsTotal", "points", "threePointersMade")):
                    continue
                result["game"][key]["players"].append({
                    "personId": str(player["id"]),
                    "firstName": str(player["name"]),
                    "familyName": "",
                    "statistics": stats,
                })
        if not all(result["game"][side]["players"] for side in ("homeTeam", "awayTeam")):
            return {}
        return result

    async def highlightly_box(self, game_id: str) -> dict:
        if not game_id.isdigit():
            return {}
        payload = await self.highlightly_request("/box-score/" + game_id)
        result = self.parse_highlightly_box(payload, self.highlightly_game_teams.get(game_id))
        if not result:
            log.warning("Highlightly box score %s unavailable or unexpected schema", game_id)
            return {}
        players = [p for side in result["game"].values() for p in side["players"]]
        log.info("Highlightly box score %s: %d players; AST/REB/PTS/3PM fields present on %d players",
                 game_id, len(players), sum(all(k in p["statistics"] for k in ("assists", "reboundsTotal", "points", "threePointersMade")) for p in players))
        if not self.highlightly_sample_checked:
            self.highlightly_sample_checked = True
            sample = next((p for p in players if all(k in p["statistics"] for k in ("assists", "reboundsTotal", "points", "threePointersMade"))), players[0])
            log.info("Highlightly sample player: %s stats=%s", sample["firstName"], sample["statistics"])
        return result

    async def highlightly_player_photo(self, player_id: str) -> Optional[str]:
        # Highlightly ids are not NBA/ESPN ids. Use its documented profile logo.
        if player_id in self.highlightly_photo_cache:
            return self.highlightly_photo_cache[player_id]
        if not player_id.isdigit() or self.highlightly_budget() <= 100:
            return None
        if self.highlightly_requests >= self.highlightly_budget() - 50:
            return None
        payload = await self.highlightly_request("/players/" + player_id)
        if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
            return None
        url = payload[0].get("logo")
        url = url if isinstance(url, str) and url.startswith("https://") else None
        self.highlightly_photo_cache[player_id] = url
        return url

    async def fetch_highlightly_games(self) -> List[dict]:
        now = datetime.now(ZoneInfo("America/Chicago"))
        # Keep late West Coast games in the prior evening's schedule.
        date = (now.date() - timedelta(days=1) if now.hour < 4 else now.date()).isoformat()
        rows = await self.highlightly_matches(date)
        self.next_scoreboard_poll = time.monotonic() + self.highlightly_interval()
        if rows is None:
            self.next_scoreboard_poll = max(self.next_scoreboard_poll, self.highlightly_blocked_until)
            return []
        self.scoreboard_available = True
        games = []
        for row in rows:
            game = self.normalize_highlightly_game(row)
            if not game["gameId"]:
                continue
            ids = tuple(str((row.get(side) or {}).get("id") or "") for side in ("homeTeam", "awayTeam"))
            if all(ids):
                self.highlightly_game_teams[game["gameId"]] = ids
            for side in ("homeTeam", "awayTeam"):
                team = row.get(side) or {}
                logo = team.get("logo")
                if isinstance(logo, str) and logo.startswith("https://"):
                    self.highlightly_team_logos[normalize_team(team.get("abbreviation"))] = logo
            games.append(game)
        active = sum(g["gameStatus"] == 2 for g in games)
        log.info("Highlightly scoreboard: %d NBA games, %d in first-half window, plan=%s, next active poll=%ds",
                 len(games), active, self.highlightly_tier, self.highlightly_interval())
        if not active:
            delay = 300 if self.highlightly_budget() > 100 else 1800
            # Poll closer to the next listed tip-off rather than hammering all day.
            scheduled = []
            for row in rows:
                if (row.get("state") or {}).get("description") != "Scheduled":
                    continue
                try:
                    tip = datetime.fromisoformat(str(row["date"]).replace("Z", "+00:00"))
                    scheduled.append(max(60, (tip - now).total_seconds()))
                except (KeyError, ValueError, TypeError):
                    continue
            if scheduled:
                delay = max(self.highlightly_interval(), min(delay, min(scheduled)))
            self.next_scoreboard_poll = time.monotonic() + delay
            # One historical box score verifies access even when no game is live.
            # It is never fed into find_alert_hits or Discord.
            if not self.highlightly_sample_checked:
                self.highlightly_sample_checked = True
                finished = [row for row in rows if (row.get("state") or {}).get("description") == "Finished"]
                if not finished:
                    previous = (datetime.fromisoformat(date).date() - timedelta(days=1)).isoformat()
                    past = await self.highlightly_matches(previous)
                    finished = [row for row in past or [] if (row.get("state") or {}).get("description") == "Finished"]
                if finished:
                    log.info("Highlightly historical box score diagnostic (no Discord alerts)")
                    self.highlightly_sample_checked = False
                    await self.highlightly_box(str(finished[0].get("id") or ""))
                    self.highlightly_sample_checked = True
                else:
                    log.info("Highlightly diagnostic: no finished game available; will verify during next live first half")
                    self.highlightly_sample_checked = False
        return games

    async def fetch_live_scoreboard_games(self) -> List[dict]:
        if HIGHLIGHTLY_API_KEY:
            return await self.fetch_highlightly_games()
        # ESPN is primary; NBA CDN is only a fallback.
        data = await self.request_json(
            "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard", "ESPN"
        )
        if data is not None and isinstance(data.get("events"), list):
            self.scoreboard_available = True
            games = []
            for event in data.get("events", []):
                comp = (event.get("competitions") or [{}])[0]
                sides = {x.get("homeAway"): x.get("team", {}) for x in comp.get("competitors", [])}
                st = event.get("status", {})
                games.append({
                    "gameId": str(event.get("id", "")),
                    "homeTeam": {"teamTricode": sides.get("home", {}).get("abbreviation", "")},
                    "awayTeam": {"teamTricode": sides.get("away", {}).get("abbreviation", "")},
                    "period": st.get("period", 0),
                    "gameStatus": 2 if st.get("type", {}).get("state") == "in" else 0,
                    "gameClock": st.get("displayClock", ""),
                    "gameStatusText": st.get("type", {}).get("shortDetail", ""),
                    "_source": "ESPN",
                })
            log.info("ESPN scoreboard: %d games", len(games))
            return games
        data = await self.request_json(
            "https://cdn.nba.com/static/json/liveData/scoreboard/todaysScoreboard_00.json", "NBA CDN"
        )
        games = data.get("scoreboard", {}).get("games") if data else None
        if not isinstance(games, list):
            return []
        self.scoreboard_available = True
        log.info("NBA CDN fallback: %d games", len(games))
        return games

    async def fetch_live_box_score_json(self, game_id: str, source: str = "ESPN") -> dict:
        if source == "Highlightly":
            return await self.highlightly_box(game_id)
        if source != "ESPN":
            return await self.request_json(
                f"https://cdn.nba.com/static/json/liveData/boxscore/boxscore_{game_id}.json", "NBA CDN"
            ) or {}
        data = await self.request_json(
            "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary",
            "ESPN", params={"event": game_id},
        )
        if data is None:
            return {}
        result = {"game": {"homeTeam": {"players": []}, "awayTeam": {"players": []}}}
        for group in data.get("boxscore", {}).get("players", []):
            team = group.get("team", {})
            home = False
            # ESPN summary includes competitor homeAway in header.
            for c in data.get("header", {}).get("competitions", [{}])[0].get("competitors", []):
                if str(c.get("team", {}).get("id")) == str(team.get("id")):
                    home = c.get("homeAway") == "home"
                    break
            key = "homeTeam" if home else "awayTeam"
            for stat_group in group.get("statistics", []):
                labels = [str(v).upper() for v in (stat_group.get("labels") or stat_group.get("keys") or [])]
                for item in stat_group.get("athletes", []):
                    athlete = item.get("athlete", {})
                    values = dict(zip(labels, item.get("stats", [])))
                    def integer(*names):
                        for name in names:
                            val = values.get(name)
                            if val is not None:
                                try: return int(float(val))
                                except (ValueError, TypeError): pass
                        return 0
                    three = str(values.get("3PT", values.get("3PM-A", "0")))
                    threes = int(three.split("-")[0]) if three.split("-")[0].isdigit() else integer("3PM")
                    result["game"][key]["players"].append({
                        "personId": str(athlete.get("id", "")),
                        "firstName": athlete.get("firstName", ""),
                        "familyName": athlete.get("lastName", athlete.get("displayName", "")),
                        "statistics": {"assists": integer("AST"), "reboundsTotal": integer("REB"),
                                       "points": integer("PTS"), "threePointersMade": threes,
                                       "minutes": str(values.get("MIN", ""))},
                    })
        if not all(result["game"][side]["players"] for side in ("homeTeam", "awayTeam")):
            return {}
        return result

    async def find_alert_hits(self) -> List[PlayerHit]:
        try:
            games = await self.fetch_live_scoreboard_games()
        except Exception:
            log.exception("Could not fetch live scoreboard")
            return []

        hits: List[PlayerHit] = []
        if not HIGHLIGHTLY_API_KEY and self.scoreboard_available and not any(g.get("gameStatus") == 2 and int(g.get("period") or 0) <= 2 for g in games):
            self.next_scoreboard_poll = time.monotonic() + 60

        for game in games:
            game_id = str(game.get("gameId", ""))
            if not game_id:
                continue

            home_team = game.get("homeTeam", {}) or {}
            away_team = game.get("awayTeam", {}) or {}
            home_abbr = normalize_team(home_team.get("teamTricode") or "HOME")
            away_abbr = normalize_team(away_team.get("teamTricode") or "AWAY")

            if TEAM_FILTER and home_abbr not in TEAM_FILTER and away_abbr not in TEAM_FILTER:
                continue

            matchup = f"{away_abbr} @ {home_abbr}"
            status = str(game.get("gameStatusText", "") or "")
            period = int(game.get("period", 0) or 0)
            clock = str(game.get("gameClock", "") or "")

            if game.get("gameStatus") != 2 or period not in {1, 2}:
                continue

            try:
                box = await self.fetch_live_box_score_json(game_id, game.get("_source", "NBA CDN"))
            except Exception:
                log.exception("Could not fetch live box score for game %s", game_id)
                continue

            if not box or not box.get("game"):
                self.boxscore_failures += 1
                continue
            game_data = box.get("game", {}) or {}
            home = game_data.get("homeTeam", {}) or {}
            away = game_data.get("awayTeam", {}) or {}

            for side, team_abbr, opponent_abbr in (
                (home, home_abbr, away_abbr),
                (away, away_abbr, home_abbr),
            ):
                for player in side.get("players", []) or []:
                    stats = player.get("statistics", {}) or {}

                    ast = int(stats.get("assists", 0) or 0)
                    reb = int(stats.get("reboundsTotal", 0) or 0)
                    pts = int(stats.get("points", 0) or 0)
                    threes_made = int(stats.get("threePointersMade", 0) or 0)

                    first = str(player.get("firstName", "") or "").strip()
                    last = str(player.get("familyName", "") or "").strip()
                    player_name = f"{first} {last}".strip() or "Unknown Player"
                    player_id = str(player.get("personId", "unknown"))

                    if DEBUG_STATS:
                        log.info(
                            "%s | %s | Q%s | PTS=%s REB=%s AST=%s 3PM=%s",
                            matchup, player_name, period, pts, reb, ast, threes_made
                        )

                    early_watch = (
                        period == 1 and (
                            ast >= 3 or reb >= 3
                        )
                    )

                    q2_stat_watch = (
                        period == 2 and (
                            ast >= 3 or reb >= 3
                        )
                    )

                    double_double_watch = (period == 2 and ast >= 4 and reb >= 4)
                    triple_double_watch = (period == 2 and pts >= 5 and reb >= 4 and ast >= 4)
                    hes_on_fire = (
                        (period == 1 and threes_made >= 2 and pts >= 8) or
                        (period == 2 and threes_made >= 3 and pts >= 12)
                    )

                    if not early_watch and not q2_stat_watch and not double_double_watch and not triple_double_watch and not hes_on_fire:
                        continue

                    common_data = dict(
                        game_id=game_id,
                        player_id=player_id,
                        player_name=player_name,
                        team_abbr=team_abbr,
                        opponent_abbr=opponent_abbr,
                        assists=ast,
                        rebounds=reb,
                        points=pts,
                        threes_made=threes_made,
                        minutes=str(stats.get("minutes", "") or "0"),
                        game_status=status,
                        game_period=period,
                        game_clock=clock,
                        matchup=matchup,
                        source=game.get("_source", "NBA CDN"),
                    )

                    if early_watch:
                        hits.append(PlayerHit(**common_data, alert_type="early-watch"))

                    if q2_stat_watch:
                        hits.append(PlayerHit(**common_data, alert_type="q2-stat-watch"))

                    if double_double_watch:
                        hits.append(PlayerHit(**common_data, alert_type="double-double-watch"))

                    if triple_double_watch:
                        hits.append(PlayerHit(**common_data, alert_type="triple-double-watch"))

                    if hes_on_fire:
                        hits.append(PlayerHit(**common_data, alert_type="hes-on-fire"))

        return hits

    # -----------------------------
    # Odds API helpers
    # -----------------------------

    async def fetch_odds_events(self) -> List[dict]:
        assert self.session is not None

        if not ODDS_API_KEY:
            return []

        # Cache for ~10 polling cycles to reduce Odds API credits.
        if self.odds_events_cache and (self.poll_cycle - self.odds_events_cache_cycle) < 10:
            return self.odds_events_cache

        url = f"{ODDS_API_BASE}/odds"
        params = {
            "apiKey": ODDS_API_KEY,
            "regions": "us",
            "markets": "h2h",
            "oddsFormat": "american",
            "includeLinks": "true",
        }

        async with self.session.get(url, params=params) as resp:
            text = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"Odds API events error {resp.status}: {text[:300]}")
            events = await resp.json()
            self.odds_events_cache = events
            self.odds_events_cache_cycle = self.poll_cycle
            return events

    def find_matching_odds_event(self, events: List[dict], hit: PlayerHit) -> Optional[dict]:
        team_name = TEAM_NAMES.get(hit.team_abbr)
        opp_name = TEAM_NAMES.get(hit.opponent_abbr)

        if not team_name or not opp_name:
            return None

        expected = {team_name, opp_name}

        for event in events:
            if {event.get("home_team"), event.get("away_team")} == expected:
                return event

        return None

    def markets_for_alert(self, alert_type: str) -> List[str]:
        if alert_type == "double-double-watch":
            return [
                "player_double_double",
                "player_rebounds_assists",
                "player_rebounds",
                "player_assists",
            ]

        if alert_type == "triple-double-watch":
            return [
                "player_triple_double",
                "player_points_rebounds_assists",
                "player_double_double",
            ]

        if alert_type == "hes-on-fire":
            return [
                "player_threes",
                "player_points",
            ]

        if alert_type in {"early-watch", "q2-stat-watch"}:
            return [
                "player_rebounds_assists",
                "player_assists",
                "player_rebounds",
            ]

        return ["player_points", "player_rebounds", "player_assists"]

    async def fetch_event_props(self, event_id: str, markets: List[str]) -> dict:
        assert self.session is not None

        url = f"{ODDS_API_BASE}/events/{event_id}/odds"
        params = {
            "apiKey": ODDS_API_KEY,
            "regions": "us",
            "markets": ",".join(markets),
            "oddsFormat": "american",
            "includeLinks": "true",
        }

        async with self.session.get(url, params=params) as resp:
            text = await resp.text()
            if resp.status != 200:
                raise RuntimeError(f"Odds API props error {resp.status}: {text[:300]}")
            return await resp.json()

    def extract_link(self, bookmaker: dict, market: dict, outcome: dict) -> Optional[str]:
        for obj in (outcome, market, bookmaker):
            for key in ("link", "links", "url", "urls"):
                val = obj.get(key)

                if isinstance(val, str):
                    return val

                if isinstance(val, dict):
                    for nested in val.values():
                        if isinstance(nested, str):
                            return nested

        return None

    def market_label(self, market_key: str) -> str:
        labels = {
            "player_double_double": "Double-Double",
            "player_triple_double": "Triple-Double",
            "player_points_rebounds_assists": "PRA",
            "player_rebounds_assists": "REB+AST",
            "player_points_rebounds": "PTS+REB",
            "player_points_assists": "PTS+AST",
            "player_points": "PTS",
            "player_rebounds": "REB",
            "player_assists": "AST",
            "player_threes": "3PM",
        }
        return labels.get(market_key, market_key)

    def score_odds_pick(self, pick: OddsPick, preferred_markets: List[str]) -> float:
        market_priority = len(preferred_markets) - preferred_markets.index(pick.market_key) if pick.market_key in preferred_markets else 0
        price_score = float(pick.price or -999) / 100
        return market_priority * 100 + price_score

    async def get_best_related_odds(self, hit: PlayerHit) -> Optional[OddsPick]:
        if not ODDS_API_KEY:
            return None

        try:
            markets = self.markets_for_alert(hit.alert_type)
            events = await self.fetch_odds_events()
            event = self.find_matching_odds_event(events, hit)

            if not event:
                log.info("No matching odds event found for %s", hit.matchup)
                return None

            odds_data = await self.fetch_event_props(event["id"], markets)
            picks: List[OddsPick] = []

            for bookmaker in odds_data.get("bookmakers", []) or []:
                book = bookmaker.get("title") or bookmaker.get("key") or "Sportsbook"

                for market in bookmaker.get("markets", []) or []:
                    market_key = market.get("key", "")

                    if market_key not in markets:
                        continue

                    for outcome in market.get("outcomes", []) or []:
                        desc = str(outcome.get("description", "") or "").strip()

                        if desc.lower() != hit.player_name.lower():
                            continue

                        side = str(outcome.get("name", "") or "").strip()

                        # We only want actionable positive legs.
                        if side.lower() not in {"over", "yes"}:
                            continue

                        try:
                            price = int(outcome.get("price"))
                        except Exception:
                            price = None

                        try:
                            line = float(outcome.get("point")) if outcome.get("point") is not None else None
                        except Exception:
                            line = None

                        picks.append(
                            OddsPick(
                                book=book,
                                market_key=market_key,
                                label=self.market_label(market_key),
                                side=side,
                                line=line,
                                price=price,
                                link=self.extract_link(bookmaker, market, outcome),
                            )
                        )

            if not picks:
                log.info("No related odds found for %s / %s", hit.player_name, hit.alert_type)
                return None

            return sorted(picks, key=lambda p: self.score_odds_pick(p, markets), reverse=True)[0]

        except Exception:
            log.exception("Could not fetch best related odds for %s", hit.player_name)
            return None


bot = NBAAlertBot()


@bot.command()
async def ping(ctx: commands.Context) -> None:
    await ctx.send("pong")


@bot.command()
async def health(ctx: commands.Context) -> None:
    provider = f"Highlightly ({bot.highlightly_tier}); local usage {bot.highlightly_requests}/{bot.highlightly_budget()} today; active poll {bot.highlightly_interval()}s" if HIGHLIGHTLY_API_KEY else f"ESPN / NBA CDN; poll {POLL_SECONDS}s"
    await ctx.send(
        f"NBA data: {provider}. "
        f"Team filter: {', '.join(sorted(TEAM_FILTER)) or 'none'}. "
        f"Debug stats: {DEBUG_STATS}. "
        f"Odds API: {'set' if bool(ODDS_API_KEY) else 'missing'}. "
        f"Providers: {bot.provider_status or 'not checked yet'}."
    )


if __name__ == "__main__":
    missing = []

    if not DISCORD_TOKEN:
        missing.append("DISCORD_BOT_TOKEN")

    if not DISCORD_CHANNEL_ID:
        missing.append("DISCORD_CHANNEL_ID")

    if missing:
        raise SystemExit(f"Missing required environment variables: {', '.join(missing)}")

    bot.run(DISCORD_TOKEN)
