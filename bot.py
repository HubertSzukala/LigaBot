import urllib.parse
import aiohttp
import discord
from discord.ext import tasks

# Replace with your own credentials before running
DISCORD_TOKEN = "YOUR_DISCORD_BOT_TOKEN"
RIOT_API_KEY = "YOUR_RIOT_API_KEY"
CHANNEL_ID = 123456789012345678

ACCOUNT_REGION = "europe"
PLATFORM_REGION = "eun1"  # e.g. eun1, euw1

PLAYERS_TO_TRACK = [
    ("PlayerOne", "EUNE"),
    ("PlayerTwo", "EUNE"),
    ("PlayerThree", "EUNE"),
]

QUEUE_TYPES = {
    400: "Normal Draft",
    420: "Ranked Solo/Duo",
    430: "Normal Blind",
    440: "Ranked Flex",
    450: "ARAM",
    490: "Quickplay",
    1700: "Arena",
}

SOLO_DUO_QUEUE_ID = 420

TIER_VALUES = {
    "IRON": 0,
    "BRONZE": 400,
    "SILVER": 800,
    "GOLD": 1200,
    "PLATINUM": 1600,
    "EMERALD": 2000,
    "DIAMOND": 2400,
    "MASTER": 2800,
    "GRANDMASTER": 2800,
    "CHALLENGER": 2800,
}

RANK_VALUES = {
    "IV": 0,
    "III": 100,
    "II": 200,
    "I": 300,
}

# Embed colors
COLOR_START = 0x3498DB   # Blue
COLOR_WIN = 0x2ECC71     # Green
COLOR_LOSS = 0xE74C3C    # Red
COLOR_REMAKE = 0xF1C40F  # Yellow

intents = discord.Intents.default()
client = discord.Client(intents=intents)

puuid_cache = {}
champion_map = {}       # {championId: {"name": "Lee Sin", "id": "LeeSin"}}
ddragon_version = None
# Group active games by game_id so duo/flex stacks only trigger one message
active_matches = {}


def rank_to_total_lp(tier, rank, lp):
  if tier in ("MASTER", "GRANDMASTER", "CHALLENGER"):
    return TIER_VALUES[tier] + lp
  return TIER_VALUES.get(tier, 0) + RANK_VALUES.get(rank, 0) + lp


def format_lp_change(before, after):
  if not before or not after:
    return None

  before_total = rank_to_total_lp(before["tier"], before["rank"], before["lp"])
  after_total = rank_to_total_lp(after["tier"], after["rank"], after["lp"])
  diff = after_total - before_total

  sign = "+" if diff >= 0 else ""
  diff_str = f"{sign}{diff} LP"

  if before["tier"] != after["tier"] or before["rank"] != after["rank"]:
    after_label = (
        f"{after['tier'].title()} {after['rank']}"
        if after["tier"] not in ("MASTER", "GRANDMASTER", "CHALLENGER")
        else after["tier"].title()
    )
    return f"{diff_str} → **{after_label} {after['lp']} LP**"
  return diff_str


def get_champion_icon_url(champ_key):
  if not ddragon_version or not champ_key:
    return None
  return f"https://ddragon.leagueoflegends.com/cdn/{ddragon_version}/img/champion/{champ_key}.png"


async def load_champions(session):
  global ddragon_version
  versions_url = "https://ddragon.leagueoflegends.com/api/versions.json"
  async with session.get(versions_url) as resp:
    if resp.status != 200:
      return
    ddragon_version = (await resp.json())[0]

  champ_url = f"https://ddragon.leagueoflegends.com/cdn/{ddragon_version}/data/en_US/champion.json"
  async with session.get(champ_url) as resp:
    if resp.status != 200:
      return
    data = (await resp.json())["data"]
    for champ in data.values():
      champion_map[int(champ["key"])] = {
          "name": champ["name"],
          "id": champ["id"],  # Used for Data Dragon icon filenames (e.g. "MonkeyKing")
      }

  print(f"Loaded {len(champion_map)} champions (patch {ddragon_version})")


async def get_puuid(session, game_name, tag_line):
  name = urllib.parse.quote(game_name)
  tag = urllib.parse.quote(tag_line)
  url = f"https://{ACCOUNT_REGION}.api.riotgames.com/riot/account/v1/accounts/by-riot-id/{name}/{tag}"
  headers = {"X-Riot-Token": RIOT_API_KEY}

  async with session.get(url, headers=headers) as resp:
    if resp.status == 200:
      return (await resp.json()).get("puuid")
    if resp.status == 403:
      print("403: Riot API key is invalid or expired.")
    return None


async def get_solo_duo_rank(session, puuid):
  url = f"https://{PLATFORM_REGION}.api.riotgames.com/lol/league/v4/entries/by-puuid/{puuid}"
  headers = {"X-Riot-Token": RIOT_API_KEY}

  async with session.get(url, headers=headers) as resp:
    if resp.status != 200:
      return None

    entries = await resp.json()
    for entry in entries:
      if entry.get("queueType") == "RANKED_SOLO_5x5":
        return {
            "tier": entry.get("tier"),
            "rank": entry.get("rank"),
            "lp": entry.get("leaguePoints", 0),
        }
    return None


async def get_active_game(session, puuid):
  url = f"https://{PLATFORM_REGION}.api.riotgames.com/lol/spectator/v5/active-games/by-summoner/{puuid}"
  headers = {"X-Riot-Token": RIOT_API_KEY}

  async with session.get(url, headers=headers) as resp:
    if resp.status == 200:
      return await resp.json()
    return None


async def get_match_results(session, match_id, target_puuids):
  full_match_id = f"{PLATFORM_REGION.upper()}_{match_id}"
  url = f"https://{ACCOUNT_REGION}.api.riotgames.com/lol/match/v5/matches/{full_match_id}"
  headers = {"X-Riot-Token": RIOT_API_KEY}

  async with session.get(url, headers=headers) as resp:
    if resp.status != 200:
      return None

    data = await resp.json()
    info = data.get("info", {})
    game_duration = info.get("gameDuration", 0)
    participants = info.get("participants", [])

    is_remake = game_duration < 300 or any(
        p.get("gameEndedInEarlySurrender", False) for p in participants
    )

    player_results = {}
    for p in participants:
      puuid = p.get("puuid")
      if puuid in target_puuids:
        player_results[puuid] = {
            "win": p.get("win", False),
            "kills": p.get("kills", 0),
            "deaths": p.get("deaths", 0),
            "assists": p.get("assists", 0),
            "champion": p.get("championName", "Unknown"),
        }

    return {
        "duration": game_duration,
        "is_remake": is_remake,
        "players": player_results,
    }


@tasks.loop(seconds=60)
async def check_lol_matches():
  channel = client.get_channel(CHANNEL_ID)
  if not channel:
    return

  async with aiohttp.ClientSession() as session:
    if not champion_map:
      await load_champions(session)

    current_games = {}

    for game_name, tag_line in PLAYERS_TO_TRACK:
      player_key = f"{game_name}#{tag_line}"

      if player_key not in puuid_cache:
        puuid = await get_puuid(session, game_name, tag_line)
        if not puuid:
          continue
        puuid_cache[player_key] = puuid

      puuid = puuid_cache[player_key]
      game_data = await get_active_game(session, puuid)
      if not game_data:
        continue

      game_id = game_data.get("gameId")
      queue_id = game_data.get("gameQueueConfigId")
      mode_name = QUEUE_TYPES.get(queue_id, f"Queue {queue_id}")

      if game_id not in current_games:
        current_games[game_id] = {
            "queue_id": queue_id,
            "mode": mode_name,
            "players": {},
        }

      champ_name = "Unknown"
      champ_key = None
      for participant in game_data.get("participants", []):
        if participant.get("puuid") == puuid:
          champ_id = participant.get("championId")
          champ_entry = champion_map.get(champ_id)
          if champ_entry:
            champ_name = champ_entry["name"]
            champ_key = champ_entry["id"]
          else:
            champ_name = f"Champion #{champ_id}"
          break

      current_games[game_id]["players"][puuid] = {
          "name": game_name,
          "champion": champ_name,
          "champion_key": champ_key,
          "rank_before": None,
      }

    # --- 1. START MATCH EMBEDS ---
    for game_id, info in current_games.items():
      if game_id in active_matches:
        continue

      if info["queue_id"] == SOLO_DUO_QUEUE_ID:
        for puuid, p_data in info["players"].items():
          p_data["rank_before"] = await get_solo_duo_rank(session, puuid)

      active_matches[game_id] = info
      players = info["players"]
      mode = info["mode"]

      if len(players) == 1:
        p = next(iter(players.values()))
        embed = discord.Embed(
            title=f"🎮 {p['name']} just started a match",
            description=f"**Mode:** {mode}",
            color=COLOR_START,
        )
        embed.add_field(name="Champion", value=p["champion"], inline=True)
        icon_url = get_champion_icon_url(p.get("champion_key"))
        if icon_url:
          embed.set_thumbnail(url=icon_url)
        await channel.send(embed=embed)
      else:
        embeds = []
        names = ", ".join(p["name"] for p in players.values())
        for idx, p in enumerate(players.values()):
          embed = discord.Embed(
              title=(
                  f"🎮 {names} started a match together" if idx == 0 else None
              ),
              description=(
                  f"**Mode:** {mode} ({len(players)} players)"
                  if idx == 0
                  else None
              ),
              color=COLOR_START,
          )
          embed.add_field(name=p["name"], value=p["champion"], inline=True)
          icon_url = get_champion_icon_url(p.get("champion_key"))
          if icon_url:
            embed.set_thumbnail(url=icon_url)
          embeds.append(embed)

        await channel.send(embeds=embeds)

    # --- 2. END MATCH EMBEDS ---
    finished_ids = [gid for gid in active_matches if gid not in current_games]

    for game_id in finished_ids:
      match_info = active_matches[game_id]
      players = match_info["players"]
      target_puuids = set(players.keys())

      match_data = await get_match_results(session, game_id, target_puuids)
      if not match_data or not match_data["players"]:
        continue  # Riot API sometimes takes a moment to index finished games

      mode = match_info["mode"]
      is_remake = match_data["is_remake"]
      results = match_data["players"]
      is_solo_duo = match_info["queue_id"] == SOLO_DUO_QUEUE_ID

      lp_changes = {}
      if is_solo_duo and not is_remake:
        for puuid, p_info in players.items():
          rank_after = await get_solo_duo_rank(session, puuid)
          lp_text = format_lp_change(p_info.get("rank_before"), rank_after)
          if lp_text:
            lp_changes[puuid] = lp_text

      duration_min = match_data["duration"] // 60
      duration_sec = match_data["duration"] % 60
      duration_str = f"{duration_min}:{duration_sec:02d}"

      if is_remake:
        color = COLOR_REMAKE
        title_prefix = "🔄 REMAKE"
      else:
        first_res = next(iter(results.values()))
        color = COLOR_WIN if first_res["win"] else COLOR_LOSS
        title_prefix = "🏆 VICTORY" if first_res["win"] else "💀 DEFEAT"

      if len(players) == 1:
        puuid = next(iter(target_puuids))
        p_info = players[puuid]
        res = results.get(puuid)
        if res:
          kda = f"{res['kills']}/{res['deaths']}/{res['assists']}"
          embed = discord.Embed(
              title=f"{title_prefix} — {p_info['name']}",
              description=f"**Mode:** {mode} • **Duration:** {duration_str}",
              color=color,
          )
          embed.add_field(name="Champion", value=p_info["champion"], inline=True)
          embed.add_field(name="KDA", value=kda, inline=True)
          if puuid in lp_changes:
            embed.add_field(name="LP Change", value=lp_changes[puuid], inline=True)
          icon_url = get_champion_icon_url(p_info.get("champion_key"))
          if icon_url:
            embed.set_thumbnail(url=icon_url)
          await channel.send(embed=embed)
      else:
        embeds = []
        names = ", ".join(p["name"] for p in players.values())
        for idx, (puuid, p_info) in enumerate(players.items()):
          res = results.get(puuid)
          if not res:
            continue
          kda = f"{res['kills']}/{res['deaths']}/{res['assists']}"
          value_lines = [
              f"**Champion:** {p_info['champion']}",
              f"**KDA:** {kda}",
          ]
          if puuid in lp_changes:
            value_lines.append(f"**LP:** {lp_changes[puuid]}")

          embed = discord.Embed(
              title=f"{title_prefix} — {names}" if idx == 0 else None,
              description=(
                  f"**Mode:** {mode} • **Duration:** {duration_str}"
                  if idx == 0
                  else None
              ),
              color=color,
          )
          embed.add_field(
              name=p_info["name"],
              value="\n".join(value_lines),
              inline=True,
          )
          icon_url = get_champion_icon_url(p_info.get("champion_key"))
          if icon_url:
            embed.set_thumbnail(url=icon_url)
          embeds.append(embed)

        if embeds:
          await channel.send(embeds=embeds)

      del active_matches[game_id]


@client.event
async def on_ready():
  print(f"Logged in as {client.user}")
  if not check_lol_matches.is_running():
    check_lol_matches.start()


client.run(DISCORD_TOKEN)
