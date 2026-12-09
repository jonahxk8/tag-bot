# 🪄 — server icon rotator, network + welcome DMs

> The bot's Discord name is **🪄** (formerly rnk). Commands (`/icon`, `/network`, `/dmsetup`, …), the repo (`tag-bot`), and the env vars (`DISCORD_TOKEN`, `RNK_DATA_DIR`) are unchanged — only the display name/footers say 🪄 now.

A Discord bot that changes your server icon automatically, every X **minutes** — you pick the time. It can also link two servers into a network (post in both at once), DM each new member a custom welcome message, send **role-gated** welcome DMs (only when a member picks a role), and broadcast a DM to all members or one role.

**Library: discord.py** (`discord.py>=2.3` — see `requirements.txt`). Commands are **both slash and `,` prefix**: e.g. `/dmsetup` and `,dmsetup` do the same thing. `,` replies are private: the bot DMs the reply to you and deletes the trigger message from the channel (if your DMs are closed, you get a short channel reply that deletes itself after 10 seconds).

## Assumptions

- Bot name = **🪄**; library = **discord.py** (what the bot already uses).
- **Option A pending queue is implemented, Option B onboarding event is not** — Discord exposes no reliable onboarding-complete event, so 🪄 queues a joiner and DMs them when an eligible role appears.
- The existing `/welcome dm` message is the **default template** for the role-gated system.
- Network mode = existing `/network link`; each server keeps its own templates, plus an optional shared-role-list toggle (`/network sharedroles`).

## Embeds — invisible / seamless

Every reply 🪄 sends is an embed — no plain-text replies, no emoji spam. All embeds use colour **`#2B2D31`** (Discord's dark embed/channel background), so the left colour bar blends into dark mode and is effectively **invisible**. There is no bright bronze/green/red/amber bar anywhere. Success, error and warning are signalled **only in the title text** (e.g. "Saved" / "Error" / "Paused") and description, never in colour. The luxury look comes from clean titles, fields, thumbnails, footers and UTC timestamps.

Every embed goes through one shared helper in `bot.py` — `rnk_embed()` (plus `rnk_success` / `rnk_error` / `rnk_warning` / `rnk_info` / `rnk_status`, and `build_announce_embed` / `build_welcome_dm_embed`). All of them return colour `0x2B2D31`. Network announcements are embeds titled with the network name, footer `🪄 network • from {server}`. Join DMs are embeds titled `Welcome to {server}`, with the server icon as thumbnail.

## Project structure + dependencies

```
rnk-discord-bot/
  bot.py            # everything: icon rotation, network, welcome DMs,
                    # role-gated DMs, setup flow, mass-DM broadcasts
                    # (single file, ~2,900 lines, split into sections)
  requirements.txt  # discord.py>=2.3, Pillow>=10.0, python-dotenv>=1.0
  Procfile          # worker: python bot.py
  railway.json      # startCommand: python bot.py
  .env.example      # DISCORD_TOKEN, optional RNK_DATA_DIR
  tests/test_rnk.py # 396 offline tests, no token/network needed
  data/             # created at runtime: per-guild JSON + saved icons
```

`bot.py` sections: pure logic (testable offline) → storage → embeds → `/icon` → `/network` → `/welcome dm` → role-gated DM engine (queue, events) → DM admin commands + setup flow → mass-DM broadcasts → rotation loop → `main()`.

## Setup — phone only, no computer needed

### 1. Create the bot (5 min, in your phone browser)

1. Go to [Discord Developer Portal](https://discord.com/developers/applications) → **New Application** → name it `🪄` → Create.
2. Left menu → **Bot** → **Reset Token** → copy the token. **Never share it.**
3. Same page, scroll to **Privileged Gateway Intents** — turn **Server Members Intent ON** and **Message Content Intent ON**. (Members: welcome DMs need it. Message Content: the `,` prefix commands need it.)
4. Left menu → **OAuth2 → URL Generator**:
   - Scopes: tick `bot` and `applications.commands`
   - Bot Permissions: tick `Manage Server` and `Create Instant Invite` (invite permission is for the partner-server link in welcome DMs)
   - Copy the URL at the bottom, open it, pick your server, authorize.

### 2. Host it on Railway (free tier works)

1. Put this folder on GitHub (upload it from your phone via the GitHub app / site).
2. In [Railway](https://railway.app) → **New Project** → **Deploy from GitHub repo** → pick the tag-bot repo.
3. Go to **Variables** → add `DISCORD_TOKEN` = the token from step 1.
4. Railway auto-detects the Python app and runs `python bot.py` (see `railway.json` / `Procfile`). Wait for it to say "Logged in as 🪄".

> ⚠️ Railway's disk is ephemeral: if you redeploy, saved icons/settings in `data/` can be lost. Re-add your icons after a redeploy, or attach a Railway Volume mounted at `/app/data` to keep them.

## Intents / permissions

| Needed | Why |
|---|---|
| Server Members intent (portal + code) | `on_member_join` / role updates never fire without it |
| Message Content intent (portal + code) | `,` prefix commands in guilds |
| Manage Server (bot permission) | Change the server icon |
| Create Instant Invite | Partner-server invite link in legacy welcome DMs |
| Send Messages + Read Message History in log channel | Log / announce posts |

## Who can use 🪄

**Only two people can use any 🪄 command** (slash or `,` prefix): the bot owner, user ID `763299524789141525`, and the owner of the server the bot is in. Nobody else — not Manage Server holders, not staff, not the `/dmadminrole` role. Anyone else who tries a command is totally ignored — no reply at all, in a server or in a DM with the bot: no ephemeral "Not allowed", no DM, no channel message, no log entry naming them, and their message is NOT deleted (only Elijah's / the server owner's trigger message is ever deleted). This covers known commands, bad arguments, slash commands, and setup buttons/modals (including approval buttons — only the intended approver gets a reply). Unknown `,xxx` commands are a complete no-op for EVERYONE, including Elijah: no DM, no channel reply, no log entry, and the message is NOT deleted. Authorized users keep all other replies as before. The welcome-DM engine itself (join/role events, icon rotation) keeps running in the background — this lock is only about who can run commands.

**Slash commands are also hidden from everyone else.** On startup (after sync), on guild join, and when a guild's owner changes, 🪄 applies guild application-command permissions per server: @everyone denied, only Elijah + that server's owner allowed. Every slash command also has `default_member_permissions` set to Administrator, so regular members don't see them in autocomplete (the server owner is always an admin, and Elijah owns the servers 🪄 runs in). Two honest caveats: since Discord's Permissions v2, the guild-permissions endpoint only accepts an OAuth2 user token — a bot token gets a 403, so 🪄 logs a warning and carries on instead of crashing. If the commands still show up for others after a redeploy, set it once by hand in Server Settings > Integrations > 🪄 — turn each command off for @everyone and on for Elijah + the server owner. The `is_authorized()` runtime check above stays the real enforcement either way: even if someone somehow sees a command, using it gets silently ignored. Prefix `,` commands are untouched by visibility — they have no autocomplete visibility to hide — and are silently ignored for unauthorized users too.

**Manage Roles is NOT needed** — 🪄 never assigns roles; it only reads them to decide who gets a DM.

## Log webhook — automatic, like Bleed

**No URL to paste.** Just set a log channel and 🪄 makes its own webhook in that channel:

```
/icon logchannel #icon-log
```

or in `/dmsetup` → **3) Settings** → pick a log channel. The first time 🪄 logs something there, it creates a webhook named `🪄` (with the bot's avatar) in that channel and sends every log through it. One webhook per log channel — the icon log channel and the DM log channel each get their own.

**What gets logged** — everything, through one helper, and every log message is sent silent (no notification, webhook or plain message alike): icon added/removed/changed, rotation started/stopped, interval/mode changes, rotation errors and 429 backoffs, servers linked/unlinked, network name/channel changes, announcements posted/failed, welcome DMs enabled/disabled/set/tested/wait on/off, members queued for a welcome DM, waiting welcome DMs sent on a role gain or expired, required-roles gate met/not met, welcome DMs sent / DMs closed / failed / rate-limited / skipped (already sent), pending DMs expired, eligible roles deleted, template/role/priority/footer/timeout changes, DM system paused/resumed, users forgotten, broadcasts created/started/batch progress/done/cancelled/resumed, two-person approval requests/approvals/denials/expiries, and command errors. Unauthorized command attempts are NOT logged at all — no "Command denied" line naming anyone. Every entry says who did it (name + user ID), what happened, which server, and when — never DM contents, and never a webhook URL or token.

**If the webhook disappears** (deleted in Discord), 🪄 recreates it on the next log. **If 🪄 can't create one** (it needs the **Manage Webhooks** permission in the log channel), logs keep posting as normal channel messages and 🪄 tells you once in the log channel that it needs Manage Webhooks. Give it the permission and the next log switches to the webhook automatically.

**Commands** (bot owner + server owner only, slash or `,` prefix):

| Command | What it does |
|---|---|
| `/logwebhook status` | Whether webhook logging is active in the log channel (never shows a URL or token) |
| `/logwebhook test` | Sends one test log through the webhook (or as a plain message if the webhook isn't available) |
| `/logwebhook refresh` | Deletes 🪄's log webhook and makes a fresh one |

Changing the log channel deletes the old channel's webhook. `/dmconfig` shows the webhook status too.

## Use it — icons

```
/icon add image:<attach a pic> name:fugazi-1
/icon add image:<attach a pic> name:fugazi-2
/icon start 30
```

That's it — the icon now changes every 30 minutes. Interval range **5–10,080 minutes** (5 min minimum — Discord rate-limits server edits, so 1 minute would get blocked).

**Transparency is kept as-is:** a transparent PNG or GIF stays transparent — the bot never fills in a background. Non-square images are padded to square with transparent pixels (nothing is cropped off), images are never upscaled, and an image that is already square and 1024px or smaller is stored exactly as uploaded. Animated GIFs keep their frame count, frame timings and loop count.

## Network (Fugazi + /room)

Link two servers so they act as one network: post an announcement in both at once, and new members get told about the partner server. Example setup is **Fugazi** (main community) + **/room** (giveaway hub) — no server IDs or invite links are hardcoded, you link whatever two servers you want.

### Setup order

1. **Invite 🪄 to this server** with the URL from step 1 above. You don't have to invite it to the partner server first — see "Linking a server 🪄 isn't in yet" below.
2. **Make an invite link to the other server** (in /room: tap the server name → **Invite** — or just copy any `discord.gg/...` invite link for it). A server ID works too as a fallback (Developer Mode ON: Discord Settings → Advanced → Developer Mode. Then Server Settings → tap the server name → **Copy Server ID**).
3. **In Fugazi**, run `/network link https://discord.gg/room` (paste the invite link — `discord.gg/room`, `discord.com/invite/room`, or just the code `room` all work). That's it — the link works both ways.
4. **In each server**, run `/network channel #announcements` to pick where network posts land. If you skip this, partner posts go to that server's system channel, or the first channel the bot can send in.
5. Set the network name: `/network name Fugazi × /room` — or use the **"Network name" button in `/dmsetup` step 3** (same setting, wherever you find it first). `/network name clear` resets to the default (`Fugazi × /room` — the two server names joined). The custom name is used everywhere: the `/network status` title, the announce embed title/footer, and the join-DM footer when linked (e.g. `🪄 • Fugazi × /room`).
6. Check it with `/network status` in either server. For the simple version of all of this, run **`/network setup`** — one panel with 3 buttons: partner invite on/off, set message, link/unlink.

### Partner invite + network message

- **`/network invite on|off`** (default on) — when off, welcome DMs don't include the partner invite line, and the footer falls back to just the network / server name. Same toggle is the first button in `/network setup`.
- **`/network message <text>`** — the line under the welcome DM that mentions the partner. Placeholders: `{partner}` `{server}` `{user}` `{invite}`. Default: `Join our partner server {partner} here: {invite}`. `/network message clear` resets to the default. Same field is the "Set message" button in `/network setup`.

### Use it

```
/network announce message:the $500 giveaway ends tonight — get your entries in!
```

| Command | What it does | Who can use it |
|---|---|---|
| `/network link <invite link or server ID>` | Link this server to a partner server — paste an invite link (e.g. `https://discord.gg/room`) or a server ID (🪄 does NOT have to be in the other server yet) | Bot owner + server owner |
| `/network unlink` | Remove the link | Bot owner + server owner |
| `/network status` | Title = network name; partner, announce channel, partner invite, network message | Bot owner + server owner |
| `/network name <name>` | Custom network name — or `clear` to reset | Bot owner + server owner |
| `/network invite on\|off` | Partner invite in welcome DMs (default on; off = no invite line, footer falls back to just the network / server name) | Bot owner + server owner |
| `/network message <text>` | Custom network message — `{partner}` `{server}` `{user}` `{invite}`; `clear` resets to the default | Bot owner + server owner |
| `/network setup` | One panel: invite toggle, set message, link/unlink | Bot owner + server owner |
| `/network channel [#channel]` | Set/clear the announce channel | Bot owner + server owner |
| `/network announce <message> [#channel]` | Post in this server + the partner server | Bot owner + server owner |
| `/network sharedroles on\|off` | Share the DM-eligible role list across linked servers, matched by role NAME (default off; templates stay per-server) | Bot owner + server owner |

### Linking a server 🪄 isn't in yet

You can link a server before 🪄 has joined it — just `/network link` with an invite link to it. The link saves right away, and the partner's name (taken from the invite) is stored with it.

- **Works before 🪄 joins:** `/network status` shows the partner as linked but "not in that server yet"; welcome DMs (legacy and role-gated) already mention the partner by name, and the network name shows as e.g. `Fugazi × /room`. Shared roles just skip a partner 🪄 can't see, without crashing.
- **Doesn't work yet:** `/network announce` posts in *this* server and plainly reports that it couldn't post in the partner because 🪄 isn't there yet — it never crashes. (If you link by bare server ID instead of an invite, 🪄 doesn't know the partner's name until it joins, so status/DMs show the server ID until then.)
- **When 🪄 later joins the partner server**, the link just starts working fully — announces post in both servers, no re-link needed. Invalid/expired invites and linking a server to itself are still rejected, and only the bot owner + server owner can link.

## Join DMs (legacy)

When someone joins, 🪄 can DM them a custom welcome message. **It's OFF by default.**

```
/welcome dm set message:yo {user} welcome to {server} — you're member #{members}. we run giveaways in {partner} too, tap in
/welcome dm preview
/welcome dm test
/welcome dm enable
```

Placeholders: `{user}` (mention), `{name}` (username), `{server}`, `{members}` (plain number), `{partner}` (blank if unlinked). Max **1500 characters**. If a new member joins a linked server, the DM also adds a fresh 7-day invite link to the partner server — only when the bot can make one. If someone's DMs are closed, the bot logs it and moves on.

**Wait for roles — `/welcome dm wait on` (or `,welcome dm wait on`):** the welcome DM does NOT send on join. Instead the member is queued, and the DM sends once they pick their first role in onboarding (any non-`@everyone` role). If they never pick one, the queued DM expires after **72h** and is dropped/logged. Default is **off** — the DM sends right on join, as before. Turn it off again with `/welcome dm wait off`. The wait status shows in `/welcome dm show` and `/dmconfig`. This is separate from the role-gated DM system (`/dmsetup`): the two are independent and may both send for the same role gain, but the welcome DM itself never sends twice to the same person (sent-once record, cleared by `/dmdata forget @user`). Pending waits survive a restart — on startup, expired ones are dropped and members who already picked a role get the DM. Bots are skipped.

## Autoping

When someone joins, 🪄 pings them in a channel. **It's OFF by default.** This is separate from welcome DMs — those go to the member's DMs, autoping posts in a channel — and both can be on at once. Bots are skipped.

```
/autoping set #welcome
/autoping set #welcome message:yo {user} welcome to {server} — you're member #{members}!
/autoping panel
/autoping simulate @NK
/autoping status
/autoping disable
```

- `/autoping set #channel [message]` — **adds** that channel (up to **2** channels) and turns autoping on. Running it again with a second channel adds it — it never replaces the first. No message = the default: `{user} welcome to {server}!`
- `/autoping channels list|add|remove [#channel]` — manage the channels: `list` shows both, `add` adds one (errors if you already have 2), `remove` drops one — removing the last channel turns autoping off.
- `/autoping enable` / `/autoping disable` — turn it on/off (channels and message are kept when disabled; `enable` needs a channel set first).
- `/autoping status` — shows whether it's on, both channels, and the message. It also shows in `/dmsetup` (one "Autoping:" line) and `/dmconfig`.
- `/autoping panel [#channel]` — posts a live setup panel in that channel (current channel if empty) with dropdowns: Set channel (picking a channel **adds** it, up to 2), Remove channel (pick one to drop — removing the last one turns autoping off), plus Set message, Enable, Disable, Test buttons. Every press refreshes the panel so it always shows the current status. Buttons work for the bot owner + server owner only. The panel stays live until the bot restarts.
- `/autoping simulate [@user]` — test ping exactly as if that member had just joined (yourself if empty). It posts the ping in **both** autoping channels using the current message — and nothing else: no welcome DM, no queueing, no sent-once record. It works as a preview even when autoping is off (it says so in the reply); if no channel is set it says so instead of posting.
- Placeholders: `{user}` (mention — this is what actually pings them), `{name}`, `{server}`, `{members}` / `{memberCount}`. Max **1500 characters**.
- The ping is a **plain text message only — no embed, no thumbnail, no footer** — just the message text, and it **auto-deletes after 10 seconds**. The mention is in the content (so it really pings); if your custom message leaves out `{user}`, the mention is prepended so the ping still lands. This applies to real joins, `/autoping simulate`, and the panel Test button alike. A failed delete (already gone, no permission) is ignored, never logged as an error.
- If a channel was deleted or 🪄 can't send there, nothing crashes — it logs "Autoping failed" via the log channel/webhook and still pings the other channel, so you can pick a new one.
- All commands work with the `,` prefix too (`,autoping set #welcome`, `,autoping channels list`), bot owner + server owner only.

## AutoMod (Discord AutoMod rules)

🪄 creates **four** Discord AutoMod custom-keyword rules plus **one** member-profile rule, all action **Block Message** except Profiles (**Block Member Interactions**) — Discord does the blocking, 🪄 only manages the rules. Needs **Manage Server** on the bot (setup says so plainly if it's missing). Run `/automod setup` once per server. If a server still has the old single "🪄 Filter" rule from before, setup deletes it — the 4+1 rules replace it.

- `/automod setup` — creates the 5 rules, or updates them in place if they already exist (never a duplicate).
- `/automod status` — each rule on/off with its keyword count, languages on, allowed words.
- `/automod disable` — deletes all 5 rules (languages + allowlist are kept, so setup brings them straight back).
- `/automod languages` — which of the 12 languages are on.
- `/automod language add|remove <language>` — toggle one language; the Slurs, Profanity, Evasion and Profiles rules update themselves if they're already set up (the Instant Term rule doesn't depend on languages, so it's left alone).
- The rules: **🪄 Slurs** (173 keywords — slurs / hate terms across all 12 languages), **🪄 Profanity & Disgusting Slang** (591 — profanity, sexual / disgusting slang, insults, per-language offensive slang), **🪄 Instant Term** (172 — everything that gets a server instantly terminated: child safety, terror / extremism, credible violent threats, doxxing, scam / phishing; always on, whatever languages are enabled), **🪄 Evasion** (395 keywords + 10 regex patterns — leetspeak, spaced-out letters, repeated characters, common misspellings, `*` wildcard forms and Cyrillic homoglyphs of the highest-risk terms, plus regex for spaced / punctuated forms), **🪄 Profiles** (934 — the same instant + slur + profanity words in member profiles, via Discord's single member-profile rule; fires when a member edits their profile, and blocks their interactions — a profile that was already bad before the rule existed is only caught when the member next edits it). Discord allows up to 1000 keywords per rule and 60 characters per keyword, so every rule is under the cap.
- Languages: English, Arabic, Spanish, Portuguese, French, German, Turkish, Russian, Hindi, Indonesian, Japanese, Korean — **all 12 on by default**, researched slur/profanity/harassment terms per language (Arabic gets the deepest coverage, including Egyptian, Levantine, Tunisian, Gulf and Moroccan dialect slang, plus transliterated forms as actually typed in chat). Ambiguous or ordinary words were left out of the lists. Wildcards use only `*` — Discord has no `?` wildcard.
- `/filter allow <word>` — let a word past the filter (goes in every rule's allowed keywords, Discord allows up to 100 per rule). `/filter allow remove <word>` takes it off, `/filter allow list` shows them. Changes update the rules right away if they're set up. One word is allowed by default in every server, so it never triggers the filter.
- All commands work with the `,` prefix too (`,automod setup`, `,filter allow <word>`), bot owner + server owner only.

## Role guard (`,roleguard`)

Watches role permissions and role grants. A snapshot of every role's permissions is kept per server; when a role gains a dangerous permission (administrator, manage server, manage roles, ban members) from someone not whitelisted, 🪄 reverts the role to its previous permissions and logs it — unless the role sits above the bot's top role, in which case it logs a warning instead (move the bot's role higher). One actor granting/removing roles for many members in a short window (default 5 changes in 60s) is logged as a mass role change. Whitelisted users/roles are exempt from both.

- `,roleguard status` — snapshot size, whitelist, mass-change threshold.
- `,roleguard snapshot` — take a fresh snapshot now.
- `,roleguard whitelist role @role` / `whitelist user @user` — exempt a role/user; `whitelist remove role @role` / `whitelist remove user @user` to undo; `whitelist list` to see them.

## In-bot filter (`,filterbot`)

Separate from Discord AutoMod above: 🪄 itself checks every guild message (before commands run) against word packs built from the same 12 language lists — slurs and profanity per language, plus an always-on instant-term pack (child safety, threats, doxxing, scams). Before matching, text is normalized: lookalikes and fullwidth mapped to ASCII, leetspeak decoded, separators inside words and spaces between single letters removed, repeated letters collapsed. Matching is word-boundary, multi-word phrase, or fuzzy (edit distance 1–2, entries longer than 4 characters only). Allowlisted words never match, and neither do words removed with unfilter. On a match the message is deleted and logged — nothing else: no strike, no DM, no timeout, kick, or ban, not even for instant-term matches. Applies to everyone except the bot itself — no staff exemption. Prefix commands are skipped so `,filterbot test` can contain a filtered word.

- `,filterbot config` — one clean view: on/off, dry run, languages on, word-pack counts, allowlist count, unfiltered count. `,filterbot status` shows the same view.
- `,filterbot on|off` — turn the in-bot filter on/off. Off = nothing is deleted or logged, and turning it back on keeps your languages, allowlist, and unfilters. On/off changes are logged. `,filterbot dryrun on|off` — log-only mode (nothing deleted).
- `,filterbot languages` / `,filterbot language add|remove <language>` — toggle one language pack (instant pack is always on).
- `,filterbot test <text>` — reports which pack/category matched (entry length + match kind only — the matched word itself is never echoed), no action taken.
- `,filterbot unfilter <word>` — shows a preview of the entries it would remove, then `,filterbot unfilter confirm` within 10 minutes applies it (the word itself + every entry containing it as a token). `,filterbot refilter <word>` restores exactly those entries.

## Inactivity staff cleanup (`,stripstaff`)

Staff roles are tracked for activity (any message, or joining a voice channel). A staff member quiet for `inactive_days` (default 30) gets a DM warning; quiet for `inactive_days + grace_days` (default 7 more) loses their staff roles, which are saved so they can be restored. A daily loop does the warning/stripping and logs every action. Members never tracked yet are never actioned, and whitelisted roles/users are exempt.

- `,stripstaff status` — thresholds, staff roles, whitelists, tracked/warned/saved counts.
- `,stripstaff setstaff @role` / `removestaff @role` — mark/unmark a staff-tier role.
- `,stripstaff whitelist role @role` / `whitelist user @user` (+ `remove …`, `list`) — same shape as `,roleguard whitelist`.
- `,stripstaff strip @user` — remove their staff roles now (saved). `,stripstaff restore @user` — give back exactly the saved roles.
- `,stripstaff activity [@user]` — last tracked activity and warn/strip status.

## Role-gated welcome DMs — 3-minute admin guide

**The idea:** a new member only gets a welcome DM when they pick (gain) one of your chosen roles. Until then they sit in a pending queue (default **72 hours**, then the entry expires).

**Setup in 2 minutes — run `/dmsetup` (or `,dmsetup`):** a short status (roles, message, timeout, sent/pending) plus 3 steps and confirm — every old option is still there, just grouped:
1. **Roles** — one screen: pick the DM-eligible roles (multi-select, up to 25) **and** the required roles (second multi-select, up to 5 — a member must have **ALL** of these before the DM sends; leave it empty and any eligible role triggers, as before; leave the required-roles dropdown empty to clear the gate). To **remove** eligible roles, tick them in the **"Remove roles"** dropdown (it lists only the roles that are currently eligible) or tap **"Clear all eligible"** to drop them all — removing a role also drops it from the required roles and deletes its per-role template, so nothing stale is left behind, and removing the last eligible role turns the DM system off cleanly (nobody gets a DM). **"Priority order"** is on this screen too — first in the list = highest priority, so if a member has several eligible roles they get the highest-priority one's template.
2. **Message** — one screen: write/edit a template per role, plus the default (your existing `/welcome dm` message *is* the default template), and the DM footer.
3. **Settings** — one screen: pending timeout (default 72h), log channel (where "DMs closed" / role-deleted / expiry notes go), and network name. The current values are already filled in, so skip this step if they look right.
4. **Preview & confirm** — see the DM rendered for you, tap **Confirm — go live**.

**Required roles — example:** set required roles to `@Verified` and `@Day Ones`. A member who only has `@Verified` stays pending — no DM. Once they also get `@Day Ones`, the DM sends. If they have both required roles but no eligible role, the required roles themselves trigger the DM (with the default template). If they also have an eligible role, that role's template wins by priority. You can also manage required roles without the setup flow: `/dmrequired add @Verified` and `/dmrequired add @Day Ones` (or `,dmrequired add @Verified`).

**Per-template required roles — example:** the `@female` template can require `@female` + `@18+`, so it only applies to members who have BOTH. Set it with `/dmtemplaterequired add @female @18+` (slash: pick the template role first, then the required roles — `/dmtemplaterequired add` takes the template role and up to two required roles at once; leave the template role empty for the default template, or use `,dmtemplaterequired add @female @18+`). Or in `/dmsetup` → step 2) Message → **Template**: the "Required roles" field in the template popup sets them (comma-separated, `'none'` clears, empty keeps what was there). How it picks: a template is only eligible if the member has ALL of its required roles. If the highest-priority template's required roles aren't met, it falls through to the next template by priority, then to the default template — and the default template itself only applies if its own required roles (if any) are met, otherwise the built-in welcome message is used. The global required-roles gate (`/dmrequired`) still runs first and is unchanged — per-template requirements are an extra filter on which message they get, not a replacement for the gate. A DM is never sent with a template whose required roles the member lacks. Check with `/dmtemplaterequired list @female` (or `,dmtemplaterequired list @female`), remove one with `/dmtemplaterequired remove`, clear them all with `/dmtemplaterequired clear`.

**How it works:** join → pending queue (bots skipped), and network settings (/network invite on|off with the partner invite line + footer fallback in welcome DMs, /network message <text> or clear with {partner} {server} {user} {invite} placeholders, /network setup panel with invite toggle + set-message modal + link/unlink, and the link/unlink shared helpers) → eligible role appears → DM sent (at least 1 second apart, 429s respected). If required roles are set, the DM waits until the member has **ALL** of them — a member with only some stays pending until they get the rest or the timeout expires. **Sent once, ever:** a member who already got a DM never gets a second one, even if they leave/rejoin or gain another role. If the bot restarts mid-queue, it resumes on startup: expired entries are dropped, members who already have an eligible role get queued again. If an eligible role is deleted, it's removed from config and the admin is told in the log channel. If the bot loses permissions or config is invalid, sending pauses and a warning goes to the log channel instead of failing silently. DMs closed/blocked (403) are logged as "DMs closed" and never retried. Members who left before sending are never DM'd (checked first). `@everyone`/`@here` in a template become plain text, with a warning to the admin. Templates never auto-add links.

**Placeholders:** `{user}` `{name}` `{server}` `{members}` `{memberCount}` `{role}` `{joinedAt}` `{partner}` — plus the old `{name}`/`{members}`/`{partner}` still work.

**DM footer:** `🪄 • {server}` (or `🪄 • {server} × {partner}` when linked, or `🪄 • {network name}` if one is set) — or your custom footer via `/dmfooter <text>`. There is no "you're receiving this because..." line.

**Quick commands** (slash + `,` prefix — all of them need the bot owner or the server owner):

| Command | What it does |
|---|---|
| `/dmsetup` | Interactive setup flow (above) |
| `/dmroles add @role` / `remove` / `list` | Quick role edits (slash subcommands, or `,dmroles add @role`) |
| `/dmrequired add @role` / `remove` / `list` | Required roles — member must have ALL of them before the DM sends (max 5, or `,dmrequired add @role`) |
| `/dmtemplate [@role] <message>` | Set a template directly (no role = default) |
| `/dmtemplaterequired add @role @req1 [@req2]` / `remove` / `list` / `clear` | Required roles for ONE template — member needs ALL of them for that template to apply (max 5; leave the role out for the default template) |
| `/dmpriority [Role A, Role B]` | Show/set priority order |
| `/dmtest @user` | Send a test DM using the template they'd get; reports delivered/failed |
| `/dmstats` | Sent / failed / pending / expired, last 7 days |
| `/dmpause` / `/dmresume` | Turn the whole DM system off/on, config kept |
| `/dmdata forget @user` | Delete that user's sent + pending records in this server (they can get a DM again) |
| `/dmconfig` | Config summary: roles + priority, timeout, log channel, paused, default template |
| `/dmadminrole [@role]` | Set the DM admin role — note: it no longer grants command access on its own (empty = clear) |
| `/dmfooter [text]` | Custom DM footer (empty = default) |

## Mass DM / broadcast (`/dmall`, `/dmrole`)

> ⚠️ **Warning: mass DMs are the fastest way to get a bot flagged by Discord.** Use sparingly, only to members who expect it, and keep batches slow — that's why the defaults are slow.

```
/dmall message:the $500 giveaway ends tonight! [role:@Day Ones] [batch_size:10] [delay_seconds:60]
```

**DM one role directly — `/dmrole @role <message>`** (same engine as `/dmall`, no separate system):

```
/dmrole @female the $500 giveaway ends tonight — get your entries in!
```

It DMs every non-bot member with that role, and goes through the exact same steps as `/dmall`: confirm embed showing the role and exact member count, then two-person approval (the other owner approves it in DM — Elijah bypasses it), then batches of 10, 60s apart. The same `/dmallstatus` / `/dmallcancel` / `/dmallresume` controls work for it. Prefix: `,dmrole @female <message>`.

- **Confirm first:** nothing sends until you tap **Confirm** on an ephemeral embed showing exactly how many members will be targeted (after filtering), how many batches, estimated time, and the flagging warning. **Cancel** discards it.
- **Two-person approval:** after you confirm, the bot DMs the *other* owner with the full details and **Approve** / **Deny** buttons — unless **Elijah** started it: his user ID bypasses the two-person rule, so his broadcasts run straight after the confirm step (the bypass is logged). Nothing sends until the approver taps **Approve**. Deny, no answer in 10 minutes, or undeliverable DM = cancelled, nothing sent. If Elijah *is* the server owner, there's no second person, so the confirm step alone is enough. See "Two-person approval" below.
- **Targeting:** all non-bot members by default; optional `[role]` limits it to that role. Bots are skipped. Members with closed DMs are skipped and counted as failed.
- **Limits:** cap **500 members** per broadcast (split by role if more). Defaults: batch **10**, delay **60s** between batches, ~**2s** between sends inside a batch. `batch_size` 1–25, `delay_seconds` 30–300. On 429, the queue respects `retry_after` and pauses.
- **Progress:** live summary per batch in the log channel (sent / failed / remaining, batch X of Y), plus a final summary — not one message per user.
- **Controls:** `/dmallstatus` (progress), `/dmallcancel` (cancels it; sent records kept), `/dmallresume` (resumes the same broadcast from where it stopped — already-sent members are never re-DM'd, via stored broadcast ID + sent user IDs).
- **Who:** bot owner **or** server owner only — same as every other 🪄 command. Prefix: `,dmall <message>`, `,dmall status`, `,dmall cancel`, `,dmall resume`.

## Two-person approval (dangerous actions)

Dangerous actions need **both** authorized people to agree — Elijah (the bot owner) **and** the server owner — **unless Elijah starts it**: his user ID (`763299524789141525`) bypasses the two-person rule, so his actions run straight after the normal confirm step with no approval DM and no waiting (the bypass is logged as "two-person approval bypassed (bot owner)"). When the **server owner** starts one, the bot DMs Elijah, and nothing runs until he taps **Approve**.

**What's gated:**
- **`/dmall` (mass DM)** — every broadcast, after the normal confirm step. The approval DM shows who started it, which server, the exact message, how many members it reaches, batches and estimated time.
- **`/dmrole` (DM one role)** — same as `/dmall`: every role DM, after the normal confirm step. The approval DM shows the role, the exact message, how many members it reaches, batches and estimated time.
- **`/network announce` — only when the message mentions `@everyone` or `@here`.** A plain announcement posts as before, no approval needed. A pinging announcement waits for the other owner's approval first, then posts in both servers.

**How it works:**
1. You run the command and confirm as usual. Nothing sends yet.
2. The bot DMs the other approver with the full details and **Approve** / **Deny** buttons. Only that person can tap them — not you, not anyone else.
3. **Approve** → it runs (broadcast starts in batches / announcement posts in both servers). **Deny** → cancelled, nothing sent, and you're told it was denied.
4. **Expiry:** no answer in **10 minutes** → the request expires, nothing sends, and you're told. The approval DM can also just time out on its own.
5. **DMs closed:** if the other approver's DMs are closed (or the approval DM can't be delivered at all), the action is cancelled and you're told plainly that the approval DM couldn't be delivered.
6. **Same person:** if Elijah *is* the server owner, there's no second person — the normal confirm step alone is enough, no DM.
7. **Elijah's bypass:** when Elijah starts a dangerous action, the two-person rule doesn't apply at all — no approval DM is sent to the server owner, and the action runs after the confirm step. The log entry notes "two-person approval bypassed (bot owner)". The server owner starting the same action still needs Elijah's approval (steps 1–5 above).
8. **Restarts:** pending approvals are stored per server and expire — a bot restart marks any still-pending approval expired, so a stale approval can never run later on its own.
9. **Logging:** the request, approval, denial, expiry, and failed delivery are all logged to the log channel, and the initiator gets a DM with the outcome.

**Not gated:** icon rotation, `/dmsetup`, templates, status commands, and one-person welcome DMs — only the two dangerous actions above. `/dmallresume` resumes a broadcast that was already approved, so it doesn't ask again.

## JSON file format (`data/<guild_id>.json`)

One file per guild — everything is scoped per guild, never leaks across servers. Migration-safe: old files load with new keys filled from defaults.

```json
{
  "icons": [{"name": "fugazi-1", "file": "fugazi-1.png"}],
  "current_index": 0, "running": true, "interval_minutes": 30, "mode": "order",
  "next_change": "2026-12-05T12:00:00+00:00", "log_channel_id": 123,
  "log_webhooks": {"123": {"id": 111, "token": "..."}}, "log_webhook_warned": {},
  "partner_id": 456, "partner_name": "/room", "network_name": "Fugazi × /room", "announce_channel_id": 789,
  "welcome_dm_enabled": false, "welcome_dm_message": "Welcome to {server}, {user}...",
  "welcome_dm_wait_for_roles": false,
  "welcome_dm_pending": {"444": {"at": "2026-12-05T11:00:00+00:00", "joined_at": "2026-12-05T11:00:00+00:00"}},
  "welcome_dm_sent": {"333": {"at": "2026-12-05T12:00:00+00:00"}},
  "autoping": {"enabled": false, "channel_ids": [123], "message": null},
  "dm": {
    "paused": false,
    "eligible_roles": [111, 222],
    "templates": {"111": "Welcome {user}, you picked {role}!", "default": "Welcome to {server}, {user}!"},
    "pending_timeout_hours": 72,
    "log_channel_id": 123,
    "admin_role_id": null,
    "custom_footer": null,
    "shared_roles": false,
    "sent": {"333": {"at": "2026-12-05T12:00:00+00:00", "role_id": 111}},
    "pending": {"444": {"at": "2026-12-05T11:00:00+00:00", "joined_at": "2026-12-05T11:00:00+00:00"}},
    "events": [{"type": "sent", "at": "2026-12-05T12:00:00+00:00", "user_id": 333}],
    "broadcasts": {"bc1": {"message": "...", "role_id": null, "batch_size": 10, "delay_seconds": 60,
                            "targets": [1, 2], "sent": [1], "failed": {}, "status": "done",
                            "created_at": "...", "created_by": 555}},
    "broadcast_counter": 1,
    "pending_approvals": {"ap1": {"kind": "dmall", "status": "pending", "initiator_id": 555,
                                  "approver_id": 666, "payload": {"message": "...", "targets": [1, 2]},
                                  "created_at": "...", "expires_at": "...", "decided_at": null}},
    "approval_counter": 1
  }
}
```

Only IDs, role IDs and timestamps are stored — never DM message content beyond templates/config. `sent` is the sent-once record; `pending` is the queue; `events` (capped at 1000) feeds `/dmstats`; `broadcasts` stores the message + target/sent lists so a resume never re-DMs anyone; `pending_approvals` stores two-person approval requests (status pending/approved/denied/expired/cancelled) — an action only ever runs from an `approved` record.

## Command cheat-sheet

| Command | What it does | Who can use it |
|---|---|---|
| `/icon add` / `list` / `remove` / `set` / `start` / `interval` / `mode` / `stop` / `status` / `logchannel` / `help` | Icon rotation (see above) | Bot owner + server owner |
| `/network link` / `unlink` / `status` / `name` / `channel` / `announce` / `sharedroles` / `invite` / `message` / `setup` | Two-server network (`announce` needs the other owner's approval if it mentions @everyone/@here) | Bot owner + server owner |
| `/welcome dm set` / `show` / `preview` / `enable` / `disable` / `test` / `clear` / `wait` | Legacy welcome DMs (`wait on` = hold the DM until they pick a role; also `,welcome dm wait on/off`) | Bot owner + server owner |
| `/autoping set #channel [message]` / `enable` / `disable` / `status` / `channels list\|add\|remove` / `panel` / `simulate` | Ping new members in up to 2 channels when they join (off by default; plain text, auto-deletes after 10s); `panel` = live setup panel, `simulate` = test ping as if a member joined | Bot owner + server owner |
| `/dmsetup` | Role-gated DM setup flow — 3 steps + confirm (1 Roles, 2 Message, 3 Settings) | Bot owner + server owner |
| `/dmroles add` / `remove` / `list` | Eligible roles | Bot owner + server owner |
| `/dmrequired add` / `remove` / `list` | Required roles (member needs ALL of them) | Bot owner + server owner |
| `/dmtemplate [@role] <message>` | Set a template | Bot owner + server owner |
| `/dmtemplaterequired add` / `remove` / `list` / `clear` | Required roles for one template (member needs ALL of them for that template) | Bot owner + server owner |
| `/dmpriority [order]` | Priority order | Bot owner + server owner |
| `/dmtest @user` | Test DM | Bot owner + server owner |
| `/dmstats` | Last-7-days counts | Bot owner + server owner |
| `/dmpause` / `/dmresume` | Pause / resume DMs | Bot owner + server owner |
| `/dmdata forget @user` | Delete sent + pending records | Bot owner + server owner |
| `/dmconfig` | Config summary | Bot owner + server owner |
| `/dmadminrole [@role]` | DM admin role (no longer grants access on its own) | Bot owner + server owner |
| `/dmfooter [text]` | Custom DM footer | Bot owner + server owner |
| `/dmall <message> [role] [batch_size] [delay_seconds]` | Mass-DM broadcast (confirm first, then the other owner approves it in DM) | Bot owner + server owner |
| `/dmrole @role <message> [batch_size] [delay_seconds]` | DM everyone with one role (same confirm + approval as `/dmall`) | Bot owner + server owner |
| `/dmallstatus` / `/dmallcancel` / `/dmallresume` | Broadcast controls (work for `/dmrole` too) | Bot owner + server owner |
| `/automod setup` / `status` / `disable` / `languages` / `language add\|remove <language>` | Discord AutoMod — 4 filter rules + profile rule, 12 languages, block message / block interactions | Bot owner + server owner |
| `/filter allow <word>` / `allow remove <word>` / `allow list` | Allow certain words past the AutoMod filter | Bot owner + server owner |
| `,roleguard status` / `snapshot` / `whitelist role\|user @x` / `whitelist remove role\|user @x` / `whitelist list` | Role guard — reverts dangerous permission grants, logs mass role changes (prefix-only) | Bot owner + server owner |
| `,filterbot config` / `status` / `on` / `off` / `dryrun on\|off` / `languages` / `language add\|remove <language>` / `test <text>` / `unfilter <word>` / `unfilter confirm` / `refilter <word>` | In-bot filter — delete + log only, config view, on/off switch, dry-run mode, per-language packs, unfilter/refilter (prefix-only) | Bot owner + server owner |
| `,stripstaff status` / `setstaff @role` / `removestaff @role` / `whitelist role\|user @x` / `whitelist remove role\|user @x` / `whitelist list` / `strip @user` / `restore @user` / `activity [@user]` | Inactivity staff cleanup — warn after 30 quiet days, strip staff roles after 7 more (saved for restore) (prefix-only) | Bot owner + server owner |
| `/logwebhook status` / `test` / `refresh` | Webhook logging — 🪄 makes its own webhook in the log channel, like Bleed (no URL to paste) | Bot owner + server owner |

Every command above also works with the `,` prefix (`,dmsetup`, `,dmroles add @role`, `,dmall <message>`, `,dmall status`, …). `,` replies are private — DM'd to you, trigger message deleted; slash replies are ephemeral. The help embed (`/icon help` / `,help`) is now 6 short fields: Icons, Network, Welcome DMs, Mass DMs, Logs, AutoMod.

## Notes

- **Animated GIF icons** need your server to have the animated-icon perk — Boost Level 1 or higher. Without it, a GIF will show as a still image. The bot warns you when you add one.
- **Max 50 icons** per server.
- Rotation is checked every 60 seconds, so a change lands within a minute of its due time.
- If the bot loses Manage Server, rotation pauses itself instead of erroring forever — give it the permission back and run `/icon start` again.

## Test plan

Manual (live, needs a test server + the bot invited):

1. **Join with eligible role** — member joins already holding an eligible role → DM arrives with that role's template.
2. **Join without one** — member joins with no eligible role → no DM, pending entry appears in `/dmstats`.
3. **Role added later** — give the pending member an eligible role → DM arrives, once.
4. **Multiple eligible roles with priority** — member has two eligible roles → highest-priority template wins.
4b. **Required roles** — set required roles `@Verified` + `@Day Ones`: member with only `@Verified` → no DM, stays pending; give them `@Day Ones` → DM arrives. Member with both required roles but no eligible role → DM arrives with the default template. Pending member who never gets the second role → entry expires after the timeout.
5. **DMs closed** — member with DMs closed → no DM, "DMs closed" in the log channel, counted as failed.
6. **Bot restart mid-queue** — restart with pending members → expired entries dropped, members with an eligible role still get their DM, nobody gets a second one.
7. **Timeout expiry** — pending entry older than the timeout (set a short one to test) → expires, counted in `/dmstats`.
8. **Two servers, different configs** — different roles/templates per server → each server's members get only their own server's DM.
9. **Mass DM** — `/dmall` to a small role → confirm embed shows the count/batches/ETA → Confirm → members get it in batches; `/dmallstatus` shows progress; `/dmallcancel` then `/dmallresume` sends only the remainder.
10. **Network name** — `/network name My Net` (or the `/dmsetup` button) → `/network status` title, announce embeds, and the join-DM footer all show `My Net`; `clear` goes back to `Server A × Server B`.
11. **Embeds** — every embed (success, error, warning, announce, DM) shows the invisible `#2B2D31` bar on dark mode.
12. **Two-person approval** — server owner starts it: `/dmall` → confirm → Elijah gets a DM → Approve → members get it; Deny (or no answer in 10 min) → nothing sends. Same test for `/network announce` with `@everyone` in it. Elijah starting it bypasses approval entirely — confirm alone sends it, and the log notes the bypass. If Elijah owns the server, the confirm step alone sends it. Close the other approver's DMs → the action is cancelled with a clear message.
13. **Log webhook** — set a log channel with `/icon logchannel #icon-log` → run any command (e.g. `/icon status` won't log, but `/icon start` will) → the log lands in the channel via a webhook named `🪄` (check the message's webhook author, not a plain bot message). Delete that webhook in Discord → run another logging command → 🪄 recreates it on the next log. Remove 🪄's Manage Webhooks permission in the channel → logs keep posting as plain messages, plus one "needs Manage Webhooks" warning. `/logwebhook status` shows active / not active, `/logwebhook test` sends one test log, `/logwebhook refresh` makes a fresh webhook. No webhook URL or token appears in any reply or log.
15. **AutoMod** — `/automod setup` → 5 rules appear in Server Settings > Safety > AutoMod (🪄 Slurs 173, 🪄 Profanity & Disgusting Slang 591, 🪄 Instant Term 172, 🪄 Evasion 395 + 10 regex, 🪄 Profiles 934; content rules Block Message, Profiles blocks interactions on profile edits) → post a listed word → message is blocked. `/filter allow <word>` → that word posts fine. `/automod language remove French` → the language rules update without a duplicate (Instant Term untouched). `/automod disable` → all 5 rules are gone.
14. **Autoping** — `/autoping set #welcome` → a new member joins → they get pinged in #welcome with a plain text "{user} welcome to {server}!" (no embed), which auto-deletes after 10 seconds. `/autoping set #gws` adds a second channel (max 2) — `set` never replaces the first. Turn it off with `/autoping disable` → joins stop pinging. Delete the #welcome channel → the other channel still gets pinged, and "Autoping failed" shows in the log channel. `/autoping status` shows on/off, both channels, and message; a bot joining is never pinged. `/autoping panel` posts the setup panel (channel dropdown adds a channel, remove dropdown drops one — removing the last turns autoping off, message, on/off, Test — only the bot owner + server owner can press it) → Test pings you in both autoping channels (plain text, deletes after 10s). `/autoping simulate @user` pings that member exactly as if they'd just joined, without queueing a welcome DM; it works as a preview even when autoping is off.

## Run the tests

```bash
pip install -r requirements.txt pytest
python -m pytest tests/ -v
```

No token or network needed — 396 offline tests cover interval validation, rotation order/random, image processing, state save/load, welcome-DM rendering/validation, network link validation (invite-link parsing + resolution, plain server ID fallback, linking a server 🪄 isn't in yet: stored partner name, announce posts locally and reports the partner miss, full activation when 🪄 joins later), old-state migration, invisible embeds (`0x2B2D31` everywhere), role-gated DM logic (pending add/expire at 72h default + custom timeout, priority template selection + default fallback, sent-once dedup, `{role}`/`{memberCount}`/`{joinedAt}` rendering, `@everyone`/`@here` stripping, two-guild isolation, role-deleted cleanup, required-roles AND gate: one-of-two gets no DM and stays pending, both get the DM, both + eligible role gets the priority template, timeout still drops them; members with no eligible role get the default template once on their first role gain, never a second DM), broadcast logic (batch chunking, target filtering, resume dedup, 500 cap, broadcast settings validation), owner-only access, slash-command visibility (guild permissions payload: @everyone denied, Elijah + owner allowed, owner deduped when it is Elijah, admin-only default permissions on every slash command, per-command API apply with a refused command counted not crashing, owner-change detection), two-person approval, per-template required roles, and log webhooks (auto-creation on first log, reuse over plain channel messages, recreation after deletion, fallback + warn-once when creation fails, no webhook token ever printed, denial rate-limiting, DM-sent logging, every log sent silent — webhook, plain channel fallback, and the warn-once message alike), private `,` replies (DM instead of channel, trigger deleted for authorized users only, closed-DM auto-delete fallback, total silence for unauthorized users: no DM/channel reply, no log entry, and their message is NOT deleted, for known commands or check failures, in servers and in DMs, and silent slash/button/modal denials too; unknown `,xxx` commands are a no-op for everyone, including Elijah), the shorter help embed / fewer setup buttons (template required roles merged into the Template popup, redundant "Clear required roles" button removed), and autoping (off by default, default + custom message rendering, bots skipped, deleted/unreachable channel fails without crashing, fires on member join, panel with channel dropdown + message + on/off + Test buttons restricted to owner/server owner, simulate posting the ping with no welcome-DM side effects, preview even when disabled, plain-text ping only — no embed — auto-deleting after 10 seconds, mention prepended when the custom message leaves out `{user}`, up to 2 channels: old single-channel saves migrate, add caps at 2, remove-last turns it off, join/simulate ping both channels, one bad channel doesn't block the other, panel dropdown adds instead of replacing, panel remove dropdown drops a channel), and welcome-DM wait-for-roles (off by default, join queues without sending, first role gain sends once, second role gain never re-sends, 72h expiry on role gain and on restart resume, wait-off keeps instant behaviour, bots skipped), and AutoMod (4 content rules + 1 member-profile rule: slurs, profanity/disgusting slang, instant-termination categories always on, evasion variants + regex, profiles via MEMBER_PROFILE + block interactions; 12 languages with researched slur/profanity coverage, the one default-allowlisted word never filtered in any rule, allowlist capped at Discord's 100 and shared by all rules, language add/remove with last-language guard and instant-rule skip, rule create vs update-instead-of-duplicate, legacy single-rule deletion, Manage Server gate, disable deletes all rules and keeps settings), and role guard / in-bot filter / inactivity staff cleanup (permission snapshots + dangerous-grant revert, mass-change alerts at threshold and window expiry, whitelist bypass for users and roles; normalizer — zero-width, lookalikes, leetspeak, separators, repeated letters, case; word-boundary / phrase / fuzzy matching, default-allowlisted word never matching, dry-run flag readable via state, unfilter preview/apply/refilter round-trip; block + log only — no strikes, no DM, no timeout/kick/ban, even for instant-pack matches; config view (`,filterbot config`) with on/off switch that fully disables delete+log and logs the change, settings preserved on re-enable; warn/strip due logic, warned-once flag, staff-role save/restore round-trip, old-state migration for all three keys)
