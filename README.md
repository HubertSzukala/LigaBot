# LoL Match Tracker Bot

A lightweight Discord bot written in Python that monitors a list of League of Legends players using the Riot Games API. It posts a notification when someone starts a match, groups friends playing together into a single message, and follows up with the final score and Solo/Duo LP changes once the game wraps up.

## How it works

The bot runs a background task (`discord.ext.tasks`) every 60 seconds and coordinates a few different Riot API endpoints plus Data Dragon:

1. **Champion mapping (Data Dragon)**  
   On startup, the bot fetches the latest League of Legends patch version and champion list from Riot's Data Dragon CDN. This lets it translate numeric `championId` values returned by the spectator endpoint into readable champion names.

2. **Player lookup (`ACCOUNT-V1`)**  
   Each tracked player in `PLAYERS_TO_TRACK` is defined by their Riot ID (`GameName`, `TagLine`). The bot converts this to a unique `puuid` once and caches it in memory so it doesn't waste API requests on every cycle.

3. **Active match detection & grouping (`SPECTATOR-V5`)**  
   Every minute, the bot checks whether each tracked `puuid` is currently in an active game. Active games are grouped by their `gameId`:
   - If a player is solo, the bot sends a single-player start message with the queue type and champion.
   - If multiple tracked players share the same `gameId` (duo, trio, or 5-stack flex), they are grouped into one notification listing everyone's name and champion.

4. **Solo/Duo LP snapshot (`LEAGUE-V4`)**  
   When a new match is detected specifically in Ranked Solo/Duo (`queueId == 420`), the bot queries `LEAGUE-V4` and stores each player's current tier, division, and LP as a baseline.

5. **Post-game summary (`MATCH-V5`)**  
   Once a tracked `gameId` disappears from the spectator endpoint, the bot assumes the match has ended and queries `MATCH-V5` for the final outcome (win/loss) and KDA. If the API hasn't indexed the finished match yet, it retries on the next 60-second cycle. For Ranked Solo/Duo games, it also fetches the updated rank from `LEAGUE-V4` and calculates the exact LP difference—handling promotions and demotions across tiers/divisions automatically.

## Setup

### 1. Install dependencies
Make sure you have Python 3.8+ installed, then run:
```bash
pip install discord.py aiohttp
