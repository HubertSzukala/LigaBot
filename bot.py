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

intents = discord.Intents.default()
client = discord.Client(intents=intents)

puuid_cache = {}
champion_map = {}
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


async def load_champions(session):
  versions_url = "https://ddragon.leagueoflegends.com/api/versions.json"
  async with session.get(versions_url) as resp:
    if resp.status != 200:
      return
    latest_version = (await resp.json())[0]

  champ_url = f"https://ddragon.leagueoflegends.com/cdn/{latest_version}/data/en_US/champion.json"
  async with session.get(champ_url) as resp:
    if resp.status != 200:
      return
    data = (await resp.json())["data"]
    for champ in data.values():
      champion_map[int(champ["key"])] = champ["name"]

  print(f"Loaded {len(champion_map)} champions (patch {latest_version})")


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
    results = {}
    for p in data.get("info", {}).get("participants", []):
      puuid = p.get("puuid")
      if puuid in target_puuids:
        results[puuid] = {
            "win": p.get("win", False),
            "kills": p.get("kills", 0),
            "deaths": p.get("deaths", 0),
            "assists": p.get("assists", 0),
            "champion": p.get("championName", "Unknown"),
        }
    return results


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
      for participant in game_data.get("participants", []):
        if participant.get("puuid") == puuid:
          champ_id = participant.get("championId")
          champ_name = champion_map.get(champ_id, f"Champion #{champ_id}")
          break

      current_games[game_id]["players"][puuid] = {
          "name": game_name,
          "champion": champ_name,
          "rank_before": None,
      }

    # Notify about newly started matches
    for game_id, info in current_games.items():
      if game_id in active_matches:
        continue

      # Snapshot Solo/Duo rank right when the match starts
      if info["queue_id"] == SOLO_DUO_QUEUE_ID:
        for puuid, p_data in info["players"].items():
          p_data["rank_before"] = await get_solo_duo_rank(session, puuid)

      active_matches[game_id] = info
      players = info["players"]
      mode = info["mode"]

      if len(players) == 1:
        p = next(iter(players.values()))
        await channel.send(
            f"🎮 **{p['name']}** just started a game!\n"
            f"• **Mode:** {mode}\n"
            f"• **Champion:** {p['champion']}"
        )
      else:
        names = ", ".join(f"**{p['name']}**" for p in players.values())
        champ_lines = "\n".join(
            f"  • **{p['name']}** — {p['champion']}" for p in players.values()
        )
        await channel.send(
            f"🎮 {names} just started a game together (**{len(players)}** players)!\n"
            f"• **Mode:** {mode}\n"
            f"{champ_lines}"
        )

    # Check matches that disappeared from spectator API
    finished_ids = [gid for gid in active_matches if gid not in current_games]

    for game_id in finished_ids:
      match_info = active_matches[game_id]
      players = match_info["players"]
      target_puuids = set(players.keys())

      results = await get_match_results(session, game_id, target_puuids)
      if not results:
        continue  # Riot API sometimes takes a moment to index finished games

      mode = match_info["mode"]
      is_solo_duo = match_info["queue_id"] == SOLO_DUO_QUEUE_ID

      # Fetch updated LP only for Ranked Solo/Duo
      lp_changes = {}
      if is_solo_duo:
        for puuid, p_info in players.items():
          rank_after = await get_solo_duo_rank(session, puuid)
          lp_text = format_lp_change(p_info.get("rank_before"), rank_after)
          if lp_text:
            lp_changes[puuid] = lp_text

      if len(players) == 1:
        puuid = next(iter(target_puuids))
        p_info = players[puuid]
        res = results.get(puuid)
        if res:
          outcome = "🏆 **VICTORY!**" if res["win"] else "💀 **DEFEAT!**"
          kda = f"{res['kills']}/{res['deaths']}/{res['assists']}"
          lp_line = f"\n• **LP:** {lp_changes[puuid]}" if puuid in lp_changes else ""
          await channel.send(
              f"{outcome} **{p_info['name']}** finished the match.\n"
              f"• **Mode:** {mode}\n"
              f"• **Champion:** {p_info['champion']}\n"
              f"• **KDA:** {kda}{lp_line}"
          )
      else:
        first_res = next(iter(results.values()))
        outcome = "🏆 **VICTORY!**" if first_res["win"] else "💀 **DEFEAT!**"
        names = ", ".join(f"**{p['name']}**" for p in players.values())

        stats = []
        for puuid, p_info in players.items():
          res = results.get(puuid)
          if res:
            kda = f"{res['kills']}/{res['deaths']}/{res['assists']}"
            lp_suffix = f" | **{lp_changes[puuid]}**" if puuid in lp_changes else ""
            stats.append(
                f"  • **{p_info['name']}** ({p_info['champion']}): **{kda}**{lp_suffix}"
            )

        await channel.send(
            f"{outcome} Match finished ({names}).\n"
            f"• **Mode:** {mode}\n"
            + "\n".join(stats)
        )

      del active_matches[game_id]


@client.event
async def on_ready():
  print(f"Logged in as {client.user}")
  if not check_lol_matches.is_running():
    check_lol_matches.start()


client.run(DISCORD_TOKEN)