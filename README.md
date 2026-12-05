# Discord Tag Rotator

Cycles your Discord server tag through the guilds in `guilds.txt`.

## Local run

```bash
cp .env.example .env        # then fill in DISCORD_TOKEN
set -a; source .env; set +a
./tag_rotator.sh
```

Ctrl+C stops it.

## Options

| Variable        | Default      | Purpose                                      |
|-----------------|--------------|----------------------------------------------|
| `DISCORD_TOKEN` | (required)   | Account token. Set in Railway, never commit. |
| `DELAY`         | `10`         | Seconds between guild switches.              |
| `GUILD_IDS`     | unset        | Comma-separated IDs; overrides `guilds.txt`. |
| `GUILDS_FILE`   | `guilds.txt` | Path to a different guild list.              |

## Deploy to Railway

1. Push this folder to a GitHub repo (the `.gitignore` keeps `.env` out).
2. In Railway: **New Project → Deploy from GitHub repo** and pick the repo.
3. Open the service's **Variables** tab and add `DISCORD_TOKEN`. Optionally add `DELAY`.
4. Railway builds the Dockerfile and starts the script. No public port or domain is needed, so don't generate one.
5. Watch **Deployments → Logs** to confirm it's switching tags.

## Updating the tag list

Edit `guilds.txt`, commit, and push. Railway redeploys automatically.
Changing `DELAY` or `GUILD_IDS` in Variables restarts the service without a redeploy.