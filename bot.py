"""
🪄 — simple server-icon rotator bot, with a two-server network,
custom join DMs, role-gated welcome DMs and mass-DM broadcasts.

Library: discord.py (discord.py>=2.3). Commands are BOTH slash
commands and "," prefix commands (e.g. /dmsetup and ,dmsetup).

Needs the Server Members privileged intent for join DMs
(on_member_join never fires without it — turn it on in the
Developer Portal, see README). Message Content intent is also ON:
it is needed for the "," prefix commands in guilds. DMs from the
bot do not need it.

ASSUMPTIONS (see README): bot name = 🪄; library = discord.py;
Option A pending queue is implemented, Option B onboarding event
is NOT (Discord exposes no reliable onboarding-complete event);
the existing /welcome dm message is the DEFAULT template for the
role-gated system; network mode = existing /network link, each
server keeps its own templates, plus an optional shared-role-list
toggle (/network sharedroles).

Setup: copy .env.example to .env, put your bot token in it,
then run:  python bot.py

Invite the bot with: bot + applications.commands scopes,
Manage Guild + Create Instant Invite permissions. It also needs
Send Messages only in the log / announce channels, if you set them.
Manage Roles is NOT needed.
"""

import asyncio
import io
import json
import logging
import os
import random
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks
from PIL import Image

# ---------------------------------------------------------------- config ---

MIN_INTERVAL = 5          # minutes — see README for why 1 minute won't work
MAX_INTERVAL = 10080      # minutes = 1 week
MAX_ICON_BYTES = 10 * 1024 * 1024   # 10 MB per upload
ICON_SIZE = 1024          # Discord icons are square, 1024x1024 is ideal
MAX_ICONS_PER_GUILD = 50

OWNER_ID = 763299524789141525  # Elijah - the only user ID allowed to use 🪄 besides a server's owner

DATA_DIR = Path(os.getenv("RNK_DATA_DIR", "data"))
ICONS_DIR = DATA_DIR / "icons"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("rnk")

# ------------------------------------------------------------- pure logic ---
# These functions don't touch Discord, so they can be unit-tested offline.


def validate_interval(value) -> int:
    """Turn user input into a valid interval in minutes, or raise ValueError."""
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        raise ValueError("Interval must be a whole number of minutes.")
    if minutes < MIN_INTERVAL:
        raise ValueError(
            f"Interval must be at least {MIN_INTERVAL} minutes — "
            "Discord rate-limits server edits, so 1 minute would get blocked."
        )
    if minutes > MAX_INTERVAL:
        raise ValueError(f"Interval must be at most {MAX_INTERVAL} minutes (1 week).")
    return minutes


def validate_mode(mode: str) -> str:
    mode = (mode or "").lower().strip()
    if mode not in ("order", "random"):
        raise ValueError("Mode must be 'order' or 'random'.")
    return mode


def next_index(current: int, count: int, mode: str, rng: random.Random = None) -> int:
    """Pick the next icon index. Order cycles 0,1,2... Random never
    repeats the same icon twice in a row when there's more than 1."""
    if count <= 0:
        raise ValueError("No icons saved yet.")
    if count == 1:
        return 0
    if mode == "random":
        rng = rng or random
        choices = [i for i in range(count) if i != current]
        return rng.choice(choices)
    return (current + 1) % count


def _ext_for_format(fmt: str) -> str:
    """File extension for a Pillow format name (JPEG -> jpg)."""
    return "jpg" if fmt == "JPEG" else fmt.lower()


def _pad_to_square(img: Image.Image) -> Image.Image:
    """Pad an RGBA image to a square with transparent pixels, centred.

    Nothing is cropped: the whole image is kept, and the empty space
    stays transparent (alpha 0) instead of becoming a solid background.
    """
    w, h = img.size
    side = max(w, h)
    if w == h:
        return img
    canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.paste(img, ((side - w) // 2, (side - h) // 2), img)
    return canvas


def _has_transparency(img: Image.Image) -> bool:
    return img.getchannel("A").getextrema()[0] < 255


def _rgba_to_gif_frame(frame: Image.Image, reserve_transparency: bool) -> Image.Image:
    """Convert an RGBA frame to a palettised GIF frame, keeping transparency.

    When reserve_transparency is True, the palette is limited to 255
    colours and index 255 is reserved for transparent pixels, so no
    real colour ever becomes transparent by accident. Without it the
    frame is quantised to a full 256-colour palette.
    """
    if not reserve_transparency:
        return frame.convert("RGB").quantize(
            colors=256, method=Image.Quantize.MEDIANCUT)
    rgb = frame.convert("RGB")
    p = rgb.quantize(colors=255, method=Image.Quantize.MEDIANCUT)
    # Pixels with alpha < 128 are transparent -> palette index 255.
    mask = frame.getchannel("A").point(lambda a: 255 if a < 128 else 0)
    p.paste(255, mask=mask)
    p.info["transparency"] = 255
    return p


NOT_AUTHORIZED_MSG = "Only the bot owner and the server owner can use 🪄."


def is_authorized(user, guild) -> bool:
    """True only for Elijah (OWNER_ID) or the guild's owner.
    guild may be None (DM context) - then only the owner ID passes.
    Manage Server, staff roles and the /dmadminrole role do NOT grant
    access on their own."""
    if user is None:
        return False
    if int(getattr(user, "id", 0)) == OWNER_ID:
        return True
    if guild is None:
        return False
    owner_id = getattr(guild, "owner_id", None)
    return owner_id is not None and int(getattr(user, "id", 0)) == int(owner_id)


# ------------------------------------------- slash-command visibility ------
# Slash commands are visible to everyone in a server by default, even
# though is_authorized() above already denies everyone except Elijah
# (OWNER_ID) and the server owner. Two layers hide them:
#
# 1. Guild application-command permissions (Permissions v2): per guild,
#    @everyone is denied and only Elijah + the guild owner are allowed.
#    Applied on startup (after tree.sync), on guild join, and when the
#    guild owner changes. This is the Discord-supported way to hide a
#    command from specific people — but note the honest caveat: since
#    Permissions v2, that endpoint only accepts an OAuth2 *user* token
#    from someone with Manage Guild + Manage Roles; a bot token gets a
#    403. So apply_slash_command_permissions() tries it, logs a clear
#    warning when Discord rejects it, and never crashes or retries —
#    the runtime is_authorized() check stays the real enforcement.
#    The step that actually sticks is manual, once per server:
#    Server Settings > Integrations > 🪄 > turn each command off for
#    @everyone and on for Elijah + the server owner.
#
# 2. default_member_permissions = Administrator on every slash command
#    (set just before tree.sync). This one the bot token CAN do, and it
#    is what hides the commands from regular members in the client:
#    Discord only shows a command in autocomplete to members who meet
#    its default permissions. The server owner is always an admin, and
#    Elijah owns the servers 🪄 runs in, so both still see them. An
#    admin who isn't Elijah or the owner still sees a command but is
#    totally ignored by is_authorized() when they try it — no denial
#    reply of any kind, no log entry. Prefix "," commands are
#    untouched by visibility (it does not apply to them the same
#    way), and they are totally ignored for unauthorized users too:
#    no DM, no channel reply, no log entry, and their message is
#    NOT deleted — only Elijah's / the server owner's trigger
#    message is ever deleted.

# discord.enums.AppCommandPermissionType: role = 1, user = 2, channel = 3.
_SLASH_PERM_TYPE_ROLE = 1
_SLASH_PERM_TYPE_USER = 2


def slash_command_permissions_payload(guild) -> dict:
    """Guild application-command permissions for one guild: @everyone
    (role id == guild id) denied, Elijah + the guild owner allowed.
    The owner is de-duplicated when Elijah IS the owner, and left out
    when the guild has no owner_id. Pure function — no Discord calls."""
    user_ids = [OWNER_ID]
    owner = getattr(guild, "owner_id", None)
    if owner is not None and int(owner) != OWNER_ID:
        user_ids.append(int(owner))
    permissions = [{"id": int(guild.id), "type": _SLASH_PERM_TYPE_ROLE,
                    "permission": False}]
    for uid in user_ids:
        permissions.append({"id": uid, "type": _SLASH_PERM_TYPE_USER,
                            "permission": True})
    return {"permissions": permissions}


def hide_slash_commands_from_non_admins() -> int:
    """Set default_member_permissions = Administrator on every slash
    command on the tree, so regular members don't see them in
    autocomplete. Returns how many commands were set. Call once,
    before tree.sync(). Purely local — no Discord calls."""
    count = 0
    for cmd in tree.walk_commands():
        if isinstance(cmd, app_commands.Command):
            cmd.default_member_permissions = discord.Permissions(administrator=True)
            count += 1
    return count


def guild_owner_changed(before, after) -> bool:
    """True when a guild update changed the owner — the only guild
    update that needs the slash-command permissions re-applied."""
    return getattr(before, "owner_id", None) != getattr(after, "owner_id", None)


_slash_perms_applied_owner: dict = {}  # guild_id -> owner_id last applied for


async def apply_slash_command_permissions(guild, *, http=None, fetch_commands=None):
    """Apply the guild application-command permissions payload to every
    synced slash command in one guild. Returns (applied, failed).
    Never raises: a command Discord rejects (e.g. the Permissions v2
    endpoint refusing a bot token with 403) counts as failed and is
    logged once per guild. http/fetch_commands are injectable for
    tests; by default they use the live client/tree."""
    if http is None:
        http = client.http
    if fetch_commands is None:
        fetch_commands = tree.fetch_commands
    try:
        commands = await fetch_commands()
    except Exception as e:
        log.warning("Guild %s: could not list slash commands to hide them (%s)",
                    guild.id, e)
        return (0, 0)
    app_id = getattr(client, "application_id", None)
    if app_id is None and getattr(client, "user", None) is not None:
        app_id = client.user.id
    applied = failed = 0
    for cmd in commands:
        payload = slash_command_permissions_payload(guild)
        try:
            await http.edit_application_command_permissions(
                app_id, guild.id, cmd.id, payload)
            applied += 1
        except Exception as e:
            failed += 1
            log.warning(
                "Guild %s: Discord refused to hide /%s (bot tokens can't edit "
                "command permissions since Permissions v2 — set it once in "
                "Server Settings > Integrations > 🪄): %s",
                guild.id, getattr(cmd, "name", "?"), e)
    if applied:
        _slash_perms_applied_owner[int(guild.id)] = getattr(guild, "owner_id", None)
    return (applied, failed)


# ------------------------------------------------------- log webhooks ------
# Like Bleed: 🪄 creates its OWN webhook in the log channel, so the
# admin never pastes a webhook URL anywhere. One webhook per log
# channel, stored as {channel_id: {"id": int, "token": str}} in
# state["log_webhooks"]. The token is never printed in any embed,
# reply or log — only "active / not active" status is shown.

LOG_WEBHOOK_NAME = "🪄"

_denial_log_at: dict = {}  # (guild_id, user_id) -> datetime of last denial log


def should_log_denial(guild_id: int, user_id: int, now: datetime = None) -> bool:
    """Rate-limit for 'command denied' logs: at most one log line per
    user per guild per minute, so a denied user can't spam the log."""
    now = now or datetime.now(timezone.utc)
    key = (int(guild_id), int(user_id))
    last = _denial_log_at.get(key)
    if last is not None and (now - last) < timedelta(minutes=1):
        return False
    _denial_log_at[key] = now
    return True


def _log_webhooks(state: dict) -> dict:
    """{str(channel_id): {"id": int, "token": str}} — migration-safe."""
    hooks = state.get("log_webhooks")
    if not isinstance(hooks, dict):
        hooks = {}
        state["log_webhooks"] = hooks
    return hooks


def _log_webhook_warned(state: dict) -> dict:
    """{str(channel_id): True} — channels where the 'needs Manage
    Webhooks' warning was already posted once."""
    warned = state.get("log_webhook_warned")
    if not isinstance(warned, dict):
        warned = {}
        state["log_webhook_warned"] = warned
    return warned


def describe_log_webhook(state: dict, channel_id=None) -> str:
    """One-line status for /logwebhook status and /dmconfig. Never
    includes a URL, ID or token."""
    if not channel_id:
        return "not set — set a log channel first"
    hooks = _log_webhooks(state)
    if str(channel_id) in hooks:
        return "active — logs go through 🪄's own webhook in this channel"
    warned = _log_webhook_warned(state)
    if warned.get(str(channel_id)):
        return "unavailable — 🪄 needs the Manage Webhooks permission in this channel"
    return "not created yet — 🪄 will make its webhook on the next log"


def process_image(data: bytes, filename: str) -> tuple[bytes, str]:
    """Validate + square-pad an uploaded image for use as a server icon.

    Transparency is preserved end to end: non-square images are padded
    to square with transparent pixels (never cropped), images are never
    upscaled, and an image that is already square and <= 1024px is
    stored exactly as uploaded — no re-encode at all. An image with
    any transparency is never saved as JPEG.
    Returns (image_bytes, extension). Raises ValueError on bad input."""
    if len(data) > MAX_ICON_BYTES:
        raise ValueError("Image is too big — max 10 MB.")
    try:
        img = Image.open(io.BytesIO(data))
    except Exception:
        raise ValueError("That file isn't a valid image.")
    fmt = (img.format or "").upper()
    if fmt not in ("PNG", "JPEG", "GIF", "WEBP"):
        raise ValueError("Use a PNG, JPG, GIF or WEBP image.")

    if fmt == "GIF":
        return _process_gif(img, data), "gif"

    # Static image: pad to square with transparency, downscale only.
    w, h = img.size
    if w == h and max(w, h) <= ICON_SIZE:
        return data, _ext_for_format(fmt)
    img = _pad_to_square(img.convert("RGBA"))
    if img.size[0] > ICON_SIZE:
        img = img.resize((ICON_SIZE, ICON_SIZE), Image.LANCZOS)
    out = io.BytesIO()
    # Keep transparency if there is any, otherwise save as smaller JPEG.
    if _has_transparency(img):
        img.save(out, "PNG")
        return out.getvalue(), "png"
    img.convert("RGB").save(out, "JPEG", quality=92)
    return out.getvalue(), "jpg"


def _process_gif(img: Image.Image, original_data: bytes) -> bytes:
    """Re-encode a GIF that needs resizing/padding, preserving
    transparency, frame count, frame durations and loop count.

    A GIF that is already square and <= 1024px is returned untouched.
    Otherwise every frame is composited onto the previous frame
    (partial / delta frames and disposal methods are honoured), padded
    to square with transparency, and downscaled only if larger than
    1024px — never upscaled."""
    w, h = img.size
    if w == h and max(w, h) <= ICON_SIZE:
        return original_data

    side = max(w, h)
    scale = ICON_SIZE / side if side > ICON_SIZE else 1.0
    out_side = int(round(side * scale))
    loop = img.info.get("loop", 0)
    n_frames = getattr(img, "n_frames", 1)

    # First pass: composite every frame onto a full-size RGBA canvas.
    rgba_frames = []
    durations = []
    canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    prev_disposal = 0
    prev_bbox = None
    before_prev = None
    for i in range(n_frames):
        img.seek(i)
        durations.append(img.info.get("duration", 100))
        try:
            bbox = img.tile[0][1]  # (x0, y0, x1, y1) of this frame
        except Exception:
            bbox = (0, 0, w, h)
        frame_rgba = img.convert("RGBA")
        if i > 0:
            if prev_disposal == 2 and prev_bbox:
                # Previous frame said "restore to background": clear
                # the area it covered back to transparent.
                clear = Image.new(
                    "RGBA",
                    (prev_bbox[2] - prev_bbox[0], prev_bbox[3] - prev_bbox[1]),
                    (0, 0, 0, 0))
                canvas.paste(clear, (prev_bbox[0], prev_bbox[1]))
            elif prev_disposal == 3 and before_prev is not None:
                # Previous frame said "restore to previous": undo it.
                canvas = before_prev.copy()
        before_prev = canvas.copy()
        region = frame_rgba.crop(bbox)
        canvas.paste(region, (bbox[0], bbox[1]), region)
        prev_disposal = getattr(img, "disposal_method", 0) or 0
        prev_bbox = bbox
        rgba_frames.append(canvas.copy())

    if not rgba_frames:
        raise ValueError("Couldn't read that GIF.")

    # Second pass: pad to square, downscale only, palettise.
    any_transparent = any(_has_transparency(f) for f in rgba_frames)
    frames = []
    for frame in rgba_frames:
        padded = _pad_to_square(frame)
        if scale != 1.0:
            padded = padded.resize((out_side, out_side), Image.LANCZOS)
        frames.append(_rgba_to_gif_frame(padded, any_transparent))

    out = io.BytesIO()
    save_kwargs = {"save_all": True, "append_images": frames[1:],
                   "duration": durations, "loop": loop, "disposal": 2}
    if any_transparent:
        save_kwargs["transparency"] = 255
    frames[0].save(out, "GIF", **save_kwargs)
    return out.getvalue()


MAX_WELCOME_DM_CHARS = 1500
INVITE_MAX_AGE = 604800    # 7 days, in seconds (max_uses=0 = unlimited uses)


def render_welcome_message(template, user_mention, username, server_name,
                           member_count, partner_name, role_name="",
                           joined_at=None) -> str:
    """Render a welcome-DM template, replacing all placeholders.
    {partner} is blank when unlinked, {members} is a plain number.
    A None template means 'use the default message'.
    New placeholders (role-gated DMs): {role}, {memberCount} (alias
    for {members}), {joinedAt} (a datetime renders as YYYY-MM-DD
    HH:MM UTC, a string is used as-is)."""
    if template is None:
        template = default_welcome_message(partner_name)
    return render_dm_template(template, user_mention, username, server_name,
                              member_count, partner_name, role_name, joined_at)


def render_dm_template(template, user_mention, username, server_name,
                       member_count, partner_name, role_name="",
                       joined_at=None) -> str:
    """Render a role-gated / broadcast DM template. Supports {user},
    {name}, {server}, {members}, {memberCount}, {partner}, {role},
    {joinedAt}. Unknown placeholders are left untouched."""
    if joined_at is None:
        joined_str = ""
    elif isinstance(joined_at, datetime):
        joined_str = joined_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    else:
        joined_str = str(joined_at)
    return (str(template)
            .replace("{user}", str(user_mention))
            .replace("{name}", str(username))
            .replace("{server}", str(server_name))
            .replace("{memberCount}", str(int(member_count)))
            .replace("{members}", str(int(member_count)))
            .replace("{partner}", partner_name or "")
            .replace("{role}", str(role_name or ""))
            .replace("{joinedAt}", joined_str))


# ------------------------------------------------- role-gated DMs: pure ---
# No Discord objects here — offline-testable.

DM_DEFAULT_TIMEOUT_HOURS = 72
DM_MAX_ROLES = 25
DM_MAX_REQUIRED_ROLES = 5
DM_MAX_TIMEOUT_HOURS = 720
DM_MIN_TIMEOUT_HOURS = 1
BROADCAST_MAX_MEMBERS = 500
BROADCAST_DEFAULT_BATCH = 10
BROADCAST_DEFAULT_DELAY = 60
BROADCAST_MIN_BATCH = 1
BROADCAST_MAX_BATCH = 25
BROADCAST_MIN_DELAY = 30
BROADCAST_MAX_DELAY = 300
DM_SEND_SPACING_SECONDS = 1.0
BROADCAST_SPACING_SECONDS = 2.0


def sanitize_dm_text(text: str) -> tuple[str, bool]:
    """Strip @everyone / @here pings from a DM template/message.
    Returns (cleaned_text, had_ping). The pings become plain words
    ('everyone' / 'here'); the admin is warned, not blocked. Templates
    must not auto-add links — this function never adds any."""
    if text is None:
        return "", False
    cleaned = re.sub(r"@everyone", "everyone", str(text), flags=re.IGNORECASE)
    cleaned = re.sub(r"@here", "here", cleaned, flags=re.IGNORECASE)
    return cleaned, cleaned != str(text)


def select_dm_template(dm: dict, member_role_ids, role_names: dict = None):
    """Pick the template for a member. member_role_ids: iterable of
    role IDs the member has. role_names: {role_id: name} for display.
    Returns (template_or_None, role_id_or_None, role_name). template
    None means 'use the default template'. Highest-priority eligible
    role wins — eligible_roles is stored in priority order."""
    role_names = role_names or {}
    eligible = (dm or {}).get("eligible_roles") or []
    templates = (dm or {}).get("templates") or {}
    member_set = set(int(r) for r in (member_role_ids or []))
    fallback = None  # first eligible role the member has, for the default template
    for role_id in eligible:
        if int(role_id) in member_set:
            entry = templates.get(str(role_id))
            if entry is None:
                # No custom template for this role — default, as before.
                return (None, int(role_id), role_names.get(int(role_id), ""))
            text = template_text(entry)
            if text is None:
                # Template entry exists but has no text yet — default.
                return (None, int(role_id), role_names.get(int(role_id), ""))
            if fallback is None:
                fallback = (None, int(role_id), role_names.get(int(role_id), ""))
            if template_required_roles_met(entry, member_set):
                return (text, int(role_id), role_names.get(int(role_id), ""))
            # This template's required roles aren't met — fall through
            # to the next eligible template by priority, then default.
            continue
    if fallback is not None:
        return fallback
    return (None, None, "")


def required_roles_met(dm: dict, member_role_ids) -> bool:
    """AND gate for role-gated DMs: True when the member has EVERY role
    in dm['required_roles']. Empty required list = gate always passes
    (old any-eligible-role behaviour)."""
    required = (dm or {}).get("required_roles") or []
    if not required:
        return True
    member_set = set(int(r) for r in (member_role_ids or []))
    return all(int(r) in member_set for r in required)


def fallback_dm_applies(dm: dict, member_role_ids, has_non_everyone_role: bool) -> bool:
    """Pure check for the fallback DM. Fires only when ALL of these
    hold: the member has at least one non-@everyone role, the
    required-roles gate is met, and they have NO eligible role.
    The required-gate check is what keeps the must-have roles
    safe: a member who hasn't met them yet stays pending for the
    role-gated DM and never gets the fallback instead. (Callers also
    require _choose_dm_for_member to return no role, which covers
    network shared roles that this pure check can't see.)"""
    if not has_non_everyone_role:
        return False
    if not required_roles_met(dm, member_role_ids):
        return False
    member_set = {int(r) for r in (member_role_ids or [])}
    eligible = (dm or {}).get("eligible_roles") or []
    return not any(int(r) in member_set for r in eligible)


# ------------------------------------------- per-template required roles ---
# A template entry in dm['templates'] is either a plain string (the old
# format — still fully supported) or a dict:
#   {"text": "<message>", "required_roles": [role_id, ...]}
# required_roles is an AND gate for THAT template only: the template
# only applies when the member has ALL of them. The global
# dm['required_roles'] gate still runs first and is unchanged.

DM_MAX_TEMPLATE_REQUIRED_ROLES = DM_MAX_REQUIRED_ROLES  # 5


def template_text(entry):
    """The message text of a template entry (str or dict), or None."""
    if entry is None:
        return None
    if isinstance(entry, dict):
        return entry.get("text")
    return str(entry)


def template_required_roles(entry) -> list:
    """The required-role IDs attached to a template entry (str or
    dict). Old plain-string templates have none."""
    if isinstance(entry, dict):
        return [int(r) for r in (entry.get("required_roles") or [])]
    return []


def template_required_roles_met(entry, member_role_ids) -> bool:
    """True when the member has EVERY role this template requires.
    No required roles = always applies (old behaviour)."""
    required = template_required_roles(entry)
    if not required:
        return True
    member_set = set(int(r) for r in (member_role_ids or []))
    return all(int(r) in member_set for r in required)


def set_template_text(dm: dict, key, text: str):
    """Store template text for key (str(role_id) or 'default'),
    keeping any required roles already attached to that template."""
    templates = dm.setdefault("templates", {})
    required = template_required_roles(templates.get(str(key)))
    if required:
        templates[str(key)] = {"text": text, "required_roles": required}
    else:
        templates[str(key)] = text
    return templates[str(key)]


def set_template_required_roles(dm: dict, key, role_ids) -> list:
    """Attach required roles (AND gate, cap 5) to a template. Creates
    the template entry if it has no text yet (text None = the default
    message is used until text is set). An empty list clears the
    gate for that template. Returns the stored list."""
    templates = dm.setdefault("templates", {})
    required = [int(r) for r in (role_ids or [])][:DM_MAX_TEMPLATE_REQUIRED_ROLES]
    text = template_text(templates.get(str(key)))
    if required:
        templates[str(key)] = {"text": text, "required_roles": required}
    elif text is not None:
        templates[str(key)] = text
    else:
        templates.pop(str(key), None)
    return required


def get_template_required_roles(dm: dict, key) -> list:
    """Required-role IDs attached to one template (str(role_id) or
    'default'). Old plain-string templates return []."""
    templates = (dm or {}).get("templates") or {}
    return template_required_roles(templates.get(str(key)))


def shared_eligible_role_ids(local_eligible, local_roles, partner_eligible,
                             partner_roles) -> list:
    """Network shared-role list (matched by role NAME, since IDs differ).
    local_roles / partner_roles: {role_id: name}. Returns local role IDs
    whose name appears in either server's eligible-role names, in
    local priority order first, then partner-only names in partner order."""
    names = []
    for rid in (local_eligible or []):
        n = (local_roles or {}).get(int(rid))
        if n and n not in names:
            names.append(n)
    for rid in (partner_eligible or []):
        n = (partner_roles or {}).get(int(rid))
        if n and n not in names:
            names.append(n)
    name_to_local = {n: rid for rid, n in (local_roles or {}).items()}
    return [name_to_local[n] for n in names if n in name_to_local]


def expire_pending_entries(pending: dict, now: datetime, timeout_hours: int) -> list:
    """Remove pending entries older than timeout_hours. Mutates pending
    in place. Returns the expired user IDs (as ints). now must be
    timezone-aware; entries store ISO timestamps."""
    expired = []
    try:
        timeout = float(timeout_hours)
    except (TypeError, ValueError):
        timeout = DM_DEFAULT_TIMEOUT_HOURS
    for uid in list(pending or {}):
        entry = pending.get(uid) or {}
        try:
            at = datetime.fromisoformat(str(entry.get("at", "")))
        except ValueError:
            expired.append(int(uid))
            del pending[uid]
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if (now - at) > timedelta(hours=timeout):
            expired.append(int(uid))
            del pending[uid]
    return expired


def has_received_dm(sent: dict, user_id: int) -> bool:
    return str(int(user_id)) in (sent or {})


def record_dm_sent(sent: dict, user_id: int, role_id=None, now: datetime = None) -> None:
    sent[str(int(user_id))] = {
        "at": (now or datetime.now(timezone.utc)).isoformat(),
        "role_id": int(role_id) if role_id is not None else None,
    }


def dm_stats_last_7d(events: list, pending_count: int, now: datetime = None) -> dict:
    """Counts from the event log for the last 7 days. events: list of
    {"type": "sent"/"failed"/"expired", "at": ISO}."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=7)
    counts = {"sent": 0, "failed": 0, "expired": 0}
    for ev in (events or []):
        try:
            at = datetime.fromisoformat(str(ev.get("at", "")))
        except ValueError:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if at >= cutoff and ev.get("type") in counts:
            counts[ev["type"]] += 1
    counts["pending"] = int(pending_count)
    return counts


def validate_dm_timeout(value) -> int:
    try:
        hours = int(value)
    except (TypeError, ValueError):
        raise ValueError("Timeout must be a whole number of hours.")
    if hours < DM_MIN_TIMEOUT_HOURS or hours > DM_MAX_TIMEOUT_HOURS:
        raise ValueError(f"Timeout must be {DM_MIN_TIMEOUT_HOURS}–{DM_MAX_TIMEOUT_HOURS} hours.")
    return hours


def validate_broadcast_settings(batch_size, delay_seconds) -> tuple[int, int]:
    """Defaults 10 / 60. batch 1-25, delay 30-300 seconds."""
    try:
        batch = int(batch_size) if batch_size is not None else BROADCAST_DEFAULT_BATCH
    except (TypeError, ValueError):
        raise ValueError("Batch size must be a whole number.")
    try:
        delay = int(delay_seconds) if delay_seconds is not None else BROADCAST_DEFAULT_DELAY
    except (TypeError, ValueError):
        raise ValueError("Delay must be a whole number of seconds.")
    if batch < BROADCAST_MIN_BATCH or batch > BROADCAST_MAX_BATCH:
        raise ValueError(f"Batch size must be {BROADCAST_MIN_BATCH}–{BROADCAST_MAX_BATCH}.")
    if delay < BROADCAST_MIN_DELAY or delay > BROADCAST_MAX_DELAY:
        raise ValueError(f"Delay must be {BROADCAST_MIN_DELAY}–{BROADCAST_MAX_DELAY} seconds.")
    return batch, delay


def chunk_list(items: list, size: int) -> list:
    """Split items into batches of `size`. 23 items at batch 10 -> 3 batches."""
    if size <= 0:
        raise ValueError("Batch size must be at least 1.")
    return [list(items[i:i + size]) for i in range(0, len(items), size)]


def filter_broadcast_targets(members, already_sent, role_id=None):
    """Filter broadcast targets. members: list of dicts
    {"id": int, "bot": bool, "roles": [int]}. Skips bots and users who
    already got this exact broadcast (resume dedup). Optional role_id
    limits to members with that role. Returns (targets [ids], skipped {"bots": n,
    "already_sent": n, "wrong_role": n})."""
    already = {int(u) for u in (already_sent or [])}
    targets, skipped = [], {"bots": 0, "already_sent": 0, "wrong_role": 0}
    for m in (members or []):
        uid = int(m.get("id"))
        if m.get("bot"):
            skipped["bots"] += 1
            continue
        if role_id is not None and int(role_id) not in [int(r) for r in (m.get("roles") or [])]:
            skipped["wrong_role"] += 1
            continue
        if uid in already:
            skipped["already_sent"] += 1
            continue
        targets.append(uid)
    return targets, skipped


def broadcast_progress(broadcast: dict) -> dict:
    """sent / failed / skipped / remaining for a broadcast record."""
    targets = broadcast.get("targets") or []
    sent = broadcast.get("sent") or []
    failed = broadcast.get("failed") or {}
    total = len(targets)
    done = len(sent) + len(failed)
    return {"total": total, "sent": len(sent), "failed": len(failed),
            "remaining": max(0, total - done),
            "batches_total": len(chunk_list(targets, broadcast.get("batch_size") or BROADCAST_DEFAULT_BATCH)) if total else 0}


# ------------------------------------------- two-person approval --------
# Dangerous actions (mass DMs, and any network announce that pings
# @everyone/@here) normally need BOTH authorized people to agree: the
# server owner starts it, the bot DMs Elijah (OWNER_ID), and nothing
# runs until he taps Approve. EXCEPTION: Elijah himself bypasses the
# rule — when he starts one, the confirm step alone is enough and no
# approval DM is sent (the bypass is logged). If the same person is
# both (Elijah owns the server), the existing confirm step alone is
# enough too — there is no second person to ask.
# An approval is a record in state (dm['pending_approvals']); the
# action is only ever started from an 'approved' record, never from
# the request itself, so a pending/denied/expired approval — including
# one left over after a restart — can never run.

APPROVAL_TIMEOUT_MINUTES = 10
APPROVAL_TIMEOUT_SECONDS = APPROVAL_TIMEOUT_MINUTES * 60

_PING_RE = re.compile(r"@everyone|@here", re.IGNORECASE)


def bypasses_approval(initiator_id) -> bool:
    """True when the initiator skips the two-person rule entirely:
    Elijah (OWNER_ID) bypasses it. Anyone else — including the
    server owner — still needs the other approver."""
    try:
        return int(initiator_id) == OWNER_ID
    except (TypeError, ValueError):
        return False


def other_approver_id(guild, initiator_id):
    """The OTHER approver for a dangerous action, or None when no
    approval is needed: Elijah bypasses the rule, Elijah IS the
    server owner (no second person), or the initiator isn't an
    approver at all. guild may be None -> None."""
    if guild is None or initiator_id is None:
        return None
    owner_id = getattr(guild, "owner_id", None)
    if owner_id is None:
        return None
    initiator = int(initiator_id)
    if initiator == OWNER_ID:
        return None  # Elijah bypasses the two-person rule.
    if initiator == int(owner_id):
        return OWNER_ID
    return None


def needs_second_approval(guild, initiator_id) -> bool:
    """True when a dangerous action needs the other approver's OK."""
    return other_approver_id(guild, initiator_id) is not None


def contains_ping(text) -> bool:
    """True when text mentions @everyone or @here (any case)."""
    return bool(_PING_RE.search(str(text or "")))


def _approval_store(dm: dict) -> dict:
    return dm.setdefault("pending_approvals", {})


def create_approval(dm: dict, kind: str, initiator_id: int, approver_id: int,
                    payload: dict, now: datetime = None) -> dict:
    """Create a pending approval record. kind is 'dmall' or 'announce'.
    The payload is everything needed to run the action later. Status
    starts 'pending' and ends 'approved', 'denied', 'expired' or
    'cancelled' (cancelled = the approval DM could never be delivered)."""
    now = now or datetime.now(timezone.utc)
    dm["approval_counter"] = int(dm.get("approval_counter") or 0) + 1
    ap = {
        "id": f"ap{dm['approval_counter']}",
        "kind": kind,
        "status": "pending",
        "initiator_id": int(initiator_id),
        "approver_id": int(approver_id),
        "payload": payload,
        "created_at": now.isoformat(),
        "expires_at": (now + timedelta(minutes=APPROVAL_TIMEOUT_MINUTES)).isoformat(),
        "decided_at": None,
    }
    _approval_store(dm)[ap["id"]] = ap
    return ap


def approval_expired(approval: dict, now: datetime = None) -> bool:
    """True when a pending approval is past its 10-minute window."""
    if not approval or approval.get("status") != "pending":
        return False
    try:
        expires = datetime.fromisoformat(str(approval.get("expires_at", "")))
    except ValueError:
        return True
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return (now or datetime.now(timezone.utc)) >= expires


def decide_approval(approval: dict, decision: str, now: datetime = None):
    """Apply an Approve/Deny decision to a pending approval. Returns
    the final status: 'approved', 'denied' or 'expired'. A decision on
    an already-decided or expired approval changes nothing."""
    if not approval or approval.get("status") != "pending":
        return (approval or {}).get("status")
    if approval_expired(approval, now):
        approval["status"] = "expired"
        approval["decided_at"] = (now or datetime.now(timezone.utc)).isoformat()
        return "expired"
    if decision not in ("approved", "denied"):
        raise ValueError("decision must be 'approved' or 'denied'")
    approval["status"] = decision
    approval["decided_at"] = (now or datetime.now(timezone.utc)).isoformat()
    return decision


def approved_action_payload(approval: dict):
    """The payload to run — ONLY when the approval is 'approved'.
    Anything else returns None, so a pending/denied/expired/cancelled
    approval can never execute its action."""
    if approval and approval.get("status") == "approved":
        return approval.get("payload")
    return None


def expire_pending_approvals(state: dict, now: datetime = None) -> list:
    """Mark every stale pending approval in a guild's state 'expired'
    (e.g. at startup, so a restart never silently runs one later).
    Returns the expired approval IDs."""
    now = now or datetime.now(timezone.utc)
    dm = dm_state(state)
    expired = []
    for ap in (_approval_store(dm) or {}).values():
        if ap.get("status") == "pending" and approval_expired(ap, now):
            ap["status"] = "expired"
            ap["decided_at"] = now.isoformat()
            expired.append(ap["id"])
    return expired


def validate_welcome_message(message) -> str | None:
    """Check a custom welcome-DM message. Raises ValueError if it's
    empty or over the limit. Returns a warning string if it contains
    neither {user} nor {server} (still usable — just a heads-up),
    otherwise None."""
    if message is None or not str(message).strip():
        raise ValueError("The message can't be empty — write something first.")
    if len(message) > MAX_WELCOME_DM_CHARS:
        raise ValueError(
            f"That message is {len(message)} characters — max is "
            f"{MAX_WELCOME_DM_CHARS}. Shorten it and try again."
        )
    if "{user}" not in message and "{server}" not in message:
        return ("Heads up: your message doesn't include {user} or {server}, "
                "so new members won't see their mention or the server name.")
    return None


def default_welcome_message(partner_name) -> str:
    """The default welcome-DM template. The partner sentence is only
    included when a partner server is linked."""
    base = "Welcome to {server}, {user} — you're member #{members}."
    if partner_name:
        return base + " Check out {partner} too."
    return base


# --------------------------------------- welcome DM: wait for roles (pure) --
# The legacy /welcome dm can wait until a new member picks a role in
# onboarding instead of sending right on join. Pure helpers, offline-testable.

def welcome_dm_wait_enabled(state: dict) -> bool:
    """True when the welcome DM waits for the member's first role."""
    return bool((state or {}).get("welcome_dm_wait_for_roles"))


def welcome_dm_status_line(state: dict) -> str:
    """One short line for /welcome dm show, /dmsetup and /dmconfig."""
    if welcome_dm_wait_enabled(state):
        pending = len((state or {}).get("welcome_dm_pending") or {})
        return (f"Wait for roles: on — DM sends when they pick a role "
                f"(waiting: {pending})")
    return "Wait for roles: off — DM sends right on join"


def member_has_non_everyone_role(member) -> bool:
    """True when the member has any role other than @everyone.
    @everyone's ID is the guild's ID, and its name is '@everyone' —
    either check excludes it, so fakes with only one of the two set
    still work."""
    guild_id = getattr(getattr(member, "guild", None), "id", None)
    for role in (getattr(member, "roles", None) or []):
        role_id = getattr(role, "id", None)
        if guild_id is not None and role_id is not None and int(role_id) == int(guild_id):
            continue
        if getattr(role, "name", None) == "@everyone":
            continue
        return True
    return False


def queue_waiting_welcome_dm(state: dict, user_id: int, joined_at=None,
                             now: datetime = None) -> bool:
    """Queue a waiting welcome DM. Returns False if the member already
    got one (sent-once) or is already waiting — never queues twice."""
    pending = state.setdefault("welcome_dm_pending", {})
    sent = state.get("welcome_dm_sent") or {}
    if str(int(user_id)) in sent or str(int(user_id)) in pending:
        return False
    pending[str(int(user_id))] = {
        "at": (now or datetime.now(timezone.utc)).isoformat(),
        "joined_at": (joined_at.isoformat() if isinstance(joined_at, datetime)
                      else joined_at),
    }
    return True


def expire_waiting_welcome_dms(state: dict, now: datetime = None) -> list:
    """Drop waiting welcome DMs older than the role-gated timeout
    (72h). Returns the expired user IDs (as ints)."""
    pending = state.get("welcome_dm_pending") or {}
    return expire_pending_entries(pending, now or datetime.now(timezone.utc),
                                  DM_DEFAULT_TIMEOUT_HOURS)


def welcome_dm_already_sent(state: dict, user_id: int) -> bool:
    return str(int(user_id)) in ((state or {}).get("welcome_dm_sent") or {})


# ------------------------------------------------------------- autoping -----
# Ping a new member in a channel when they join. Separate from
# welcome DMs (those go to the member's DMs) — both can be on at
# once. Off by default; per guild, migration-safe.

AUTOPING_DEFAULT_MESSAGE = "{user} welcome to {server}!"

AUTOPING_MAX_CHANNELS = 2


def default_autoping_state() -> dict:
    return {"enabled": False, "channel_ids": [], "message": None}


def autoping_state(state: dict) -> dict:
    """Return state['autoping'], migrating/merging defaults in place.
    Old saves stored one channel as ``channel_id`` — that loads as a
    one-item ``channel_ids`` list. ``channel_id`` is kept in sync
    with the first channel for any legacy readers."""
    cfg = state.get("autoping")
    if not isinstance(cfg, dict):
        cfg = {}
        state["autoping"] = cfg
    if "channel_ids" not in cfg:
        old = cfg.get("channel_id")
        cfg["channel_ids"] = [int(old)] if isinstance(old, int) and old else []
    ids = cfg.get("channel_ids")
    if isinstance(ids, int):
        ids = [ids]
    if not isinstance(ids, list):
        ids = []
    seen = []
    for value in ids:
        try:
            ivalue = int(value)
        except (TypeError, ValueError):
            continue
        if ivalue and ivalue not in seen:
            seen.append(ivalue)
    cfg["channel_ids"] = seen[:AUTOPING_MAX_CHANNELS]
    if cfg["channel_ids"]:
        cfg["channel_id"] = cfg["channel_ids"][0]
    else:
        cfg.pop("channel_id", None)
    for key, value in default_autoping_state().items():
        if key not in cfg:
            cfg[key] = value
    return cfg


def autoping_channel_ids(cfg: dict) -> list:
    """The autoping channels for this guild, in order (max 2)."""
    return list((cfg or {}).get("channel_ids") or [])


def autoping_add_channel(cfg: dict, channel_id: int) -> str:
    """Add a channel: 'added', 'already' or 'full' (max 2)."""
    ids = autoping_channel_ids(cfg)
    channel_id = int(channel_id)
    if channel_id in ids:
        return "already"
    if len(ids) >= AUTOPING_MAX_CHANNELS:
        return "full"
    ids.append(channel_id)
    cfg["channel_ids"] = ids
    cfg["channel_id"] = ids[0]
    return "added"


def autoping_remove_channel(cfg: dict, channel_id: int) -> bool:
    """Remove a channel. Returns False if it wasn't set. Removing
    the last channel turns autoping off (nothing left to ping in)."""
    ids = [i for i in autoping_channel_ids(cfg) if i != int(channel_id)]
    if len(ids) == len(autoping_channel_ids(cfg)):
        return False
    cfg["channel_ids"] = ids
    if ids:
        cfg["channel_id"] = ids[0]
    else:
        cfg.pop("channel_id", None)
    if not ids:
        cfg["enabled"] = False
    return True


def autoping_channels_action(cfg: dict, action: str, channel_id=None):
    """Shared list/add/remove logic for /autoping channels (slash +
    prefix). Returns (is_error, title, description). Mutates cfg;
    the caller saves state + logs. Adding a channel turns autoping
    on, like /autoping set does."""
    ids = autoping_channel_ids(cfg)
    if action == "list":
        if not ids:
            return False, "Autoping channels", "No channels set — `/autoping set #channel` to add one."
        status = "on" if cfg.get("enabled") else "off"
        return False, "Autoping channels", "Channels: " + ", ".join(f"<#{i}>" for i in ids) + " — autoping is " + status + "."
    if action == "add":
        if channel_id is None:
            return True, "No channel", "Pick a channel to add — `/autoping channels add #channel`."
        result = autoping_add_channel(cfg, int(channel_id))
        if result == "already":
            return False, "Already set", f"<#{int(channel_id)}> is already an autoping channel."
        if result == "full":
            return True, "Already 2 channels", "Remove one first — `/autoping channels remove #channel`."
        cfg["enabled"] = True
        now = autoping_channel_ids(cfg)
        return False, "Channel added", "New members will be pinged in " + ", ".join(f"<#{i}>" for i in now) + "."
    if action == "remove":
        if channel_id is None:
            return True, "No channel", "Pick a channel to remove — `/autoping channels remove #channel`."
        if not autoping_remove_channel(cfg, int(channel_id)):
            return True, "Not set", f"<#{int(channel_id)}> isn't an autoping channel."
        now = autoping_channel_ids(cfg)
        if not now:
            return False, "Channel removed", "No channels left — autoping is off now."
        return False, "Channel removed", "Still pinging in " + ", ".join(f"<#{i}>" for i in now) + "."
    return True, "Unknown action", "Use `list`, `add` or `remove`."


def autoping_message(cfg: dict, user_mention, username, server_name,
                     member_count) -> str:
    """Render the autoping message. Placeholders: {user} (mention),
    {name}, {server}, {members} / {memberCount}. None message = default."""
    template = (cfg or {}).get("message") or AUTOPING_DEFAULT_MESSAGE
    return render_dm_template(template, user_mention, username, server_name,
                              member_count, "", "", None)


def _autoping_status_lines(guild, state) -> list:
    """Short status lines for /autoping status (slash + prefix)."""
    cfg = autoping_state(state)
    get_channel = getattr(guild, "get_channel", None) if guild is not None else None
    texts = []
    for cid in autoping_channel_ids(cfg):
        ch = get_channel(cid) if callable(get_channel) else None
        texts.append(ch.mention if ch else f"<#{cid}>")
    channel_text = ", ".join(texts) if texts else "not set"
    return [
        f"Autoping: {'on' if cfg.get('enabled') else 'off'}",
        f"Channels: {channel_text}",
        f"Message: {(cfg.get('message') or AUTOPING_DEFAULT_MESSAGE)[:120]}",
    ]


def validate_partner_id(value, this_guild_id) -> int:
    """Turn user input into a partner guild ID, or raise ValueError.
    Rejects non-numeric input and linking a server to itself.
    (Whether the bot can actually see that guild is checked in the
    command handler with client.get_guild, not here.)"""
    try:
        partner_id = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError("Server ID must be a number — copy it from Server Settings (see README).")
    if partner_id <= 0:
        raise ValueError("Server ID must be a number — copy it from Server Settings (see README).")
    if partner_id == this_guild_id:
        raise ValueError("You can't link a server to itself — paste the *other* server's ID.")
    return partner_id


_INVITE_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?"
    r"(?:discord\.gg|discord\.com/invite|discordapp\.com/invite)"
    r"/([A-Za-z0-9\-_]+)/?$")
_BARE_INVITE_CODE_RE = re.compile(r"^[A-Za-z0-9\-_]{2,32}$")


def extract_invite_code(value) -> str | None:
    """Pull a Discord invite code out of user input, or return None.

    Accepts discord.gg/<code>, discord.com/invite/<code>,
    discordapp.com/invite/<code> (with or without https://, with or
    without a trailing slash), and a bare code like "room". A plain
    numeric server ID is NOT an invite code — that stays the ID path."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    # Strip a query string / fragment (e.g. discord.gg/room?x=1).
    text = text.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    m = _INVITE_URL_RE.match(text)
    if m:
        return m.group(1)
    if _BARE_INVITE_CODE_RE.match(text) and not text.isdigit():
        return text
    return None


def classify_network_target(value, this_guild_id):
    """Work out what the user pasted into /network link.

    Returns ("id", partner_id) for a numeric server ID (validated the
    same way as before, self-link included) or ("invite", code) for an
    invite link / bare invite code. Raises ValueError for anything
    that is neither."""
    if value is None or not str(value).strip():
        raise ValueError("Paste an invite link to the other server "
                         "(e.g. https://discord.gg/room) or its server ID.")
    code = extract_invite_code(value)
    if code is not None:
        return ("invite", code)
    try:
        return ("id", validate_partner_id(value, this_guild_id))
    except ValueError:
        raise ValueError("That doesn't look like an invite link or a server ID — "
                         "paste an invite link (e.g. https://discord.gg/room) "
                         "or the other server's ID.")


async def resolve_network_target_info(value, this_guild_id, fetch_invite=None):
    """Turn /network link input into (partner guild ID, partner name).

    A numeric ID is returned as-is (after validation) with no name —
    the bot can't know that server's name without being in it. An
    invite link is resolved with fetch_invite (defaults to
    client.fetch_invite) and the invite's guild ID + name are
    returned, so the partner can be named even before 🪄 joins it.
    Every failure raises ValueError with a user-facing message —
    never a crash, never a raw Discord error."""
    kind, data = classify_network_target(value, this_guild_id)
    if kind == "id":
        return data, None
    fetch = fetch_invite or client.fetch_invite
    try:
        invite = await fetch(data)
    except discord.NotFound:
        raise ValueError("That invite link is invalid or expired — make a fresh "
                         "invite in the other server and try again.")
    except discord.Forbidden:
        raise ValueError("I can't use that invite — it may be for a private "
                         "server I'm not allowed to see.")
    except discord.HTTPException:
        raise ValueError("Couldn't check that invite right now — try again in a minute.")
    except Exception:
        raise ValueError("Couldn't check that invite right now — try again in a minute.")
    guild = getattr(invite, "guild", None)
    if guild is None:
        raise ValueError("That invite isn't for a server — paste an invite "
                         "to the other server, not a group DM or friend invite.")
    partner_id = int(guild.id)
    if partner_id == this_guild_id:
        raise ValueError("You can't link a server to itself — paste an invite "
                         "to the *other* server.")
    return partner_id, getattr(guild, "name", None) or None


async def resolve_network_target(value, this_guild_id, fetch_invite=None):
    """Turn /network link input into a partner guild ID (see
    resolve_network_target_info for the name too)."""
    partner_id, _name = await resolve_network_target_info(
        value, this_guild_id, fetch_invite=fetch_invite)
    return partner_id


def network_display_name(custom_name, this_name, partner_name) -> str:
    """Network name: the custom name if one is set, otherwise the two
    server names joined with ' × ', or just this server's name if
    nothing is linked yet."""
    if custom_name and str(custom_name).strip():
        return str(custom_name).strip()
    if partner_name:
        return f"{this_name} × {partner_name}"
    return this_name


def safe_name(name: str) -> str:
    """Clean an icon name: lowercase, spaces to dashes, keep a-z0-9-_."""
    cleaned = "".join(c if c.isalnum() or c in "-_" else "-" for c in name.lower().strip().replace(" ", "-"))
    cleaned = "-".join(p for p in cleaned.split("-") if p)
    if not cleaned:
        raise ValueError("Give the icon a name (letters/numbers only).")
    return cleaned[:32]


# -------------------------------------------------------------- storage ----

def default_dm_state() -> dict:
    """Role-gated DM + broadcast state, per guild. Only IDs, role IDs
    and timestamps are stored — never DM message content beyond
    templates/config."""
    return {
        "paused": False,              # /dmpause stops sending, keeps config
        "eligible_roles": [],         # role IDs, in priority order (first = highest)
        "required_roles": [],         # role IDs — member must have ALL of them before the DM sends (empty = any eligible role triggers)
        "templates": {},              # str(role_id) -> template; "default" key optional
        "pending_timeout_hours": DM_DEFAULT_TIMEOUT_HOURS,
        "log_channel_id": None,       # None = fall back to top-level log_channel_id
        "admin_role_id": None,        # None = unset; no longer grants access on its own
        "custom_footer": None,        # None = no custom footer (network footer is used)
        "shared_roles": False,        # /network sharedroles on/off (default off)
        "sent": {},                   # str(user_id) -> {"at": ISO, "role_id": int|None}
        "pending": {},                # str(user_id) -> {"at": ISO, "joined_at": ISO|None}
        "events": [],                 # {"type": sent/failed/expired, "at": ISO, "user_id": int} (capped at 1000)
        "broadcasts": {},             # broadcast_id -> {message, role_id, batch_size, delay_seconds, targets, sent, failed, status, created_at}
        "broadcast_counter": 0,
        "pending_approvals": {},      # approval_id -> {kind, status, initiator_id, approver_id, payload, created_at, expires_at, decided_at}
        "approval_counter": 0,
    }


def dm_state(state: dict) -> dict:
    """Return state['dm'], migrating/merging defaults in place."""
    dm = state.get("dm")
    if not isinstance(dm, dict):
        dm = {}
        state["dm"] = dm
    defaults = default_dm_state()
    for key, value in defaults.items():
        if key not in dm:
            dm[key] = value
    return dm


# ------------------------------------------------------------- automod ------
# Discord AutoMod, not an in-bot filter: 🪄 creates FOUR custom-keyword
# AutoMod rules plus ONE member-profile rule in the guild and keeps
# them in sync with the enabled languages + allowlist. Discord does
# the blocking; 🪄 only manages the rules. Needs Manage Server on the
# bot. The 5 rules:
#   "🪄 Slurs"            — slurs / hate terms, all 12 languages
#   "🪄 Profanity & Disgusting Slang" — profanity, sexual / disgusting
#       slang, insults, per-language offensive slang (deep Arabic
#       dialect slang included)
#   "🪄 Instant Term"    — everything that gets a server instantly
#       terminated: child safety, terror / extremism, credible violent
#       threats, doxxing, scam / phishing. Always on, whatever
#       languages are enabled.
#   "🪄 Evasion"         — advanced use: leetspeak, spaced-out letters,
#       repeated characters, common misspellings, wildcard forms and
#       unicode homoglyphs of the highest-risk terms, plus regex
#       patterns for spaced / punctuated forms.
#   "🪄 Profiles"        — the same words (instant + slurs + profanity)
#       in member profiles: Discord only allows ONE member-profile
#       rule per guild, so it is a single combined rule with the
#       MEMBER_PROFILE trigger and MEMBER_UPDATE event. Its action is
#       Block Member Interactions (a profile rule cannot block a
#       message — there is no message to block). It fires when a
#       member edits their profile; profiles that were already bad
#       before the rule existed are only caught when the member next
#       edits their profile.
#
# Discord limits (enforced here, verified against Discord's Auto
# Moderation docs and discord.py 2.7.1): at most 6 custom-keyword
# rules per guild (we use 4), 1 member-profile rule per guild, at
# most 1000 keywords per rule, each keyword at most 60 characters,
# at most 10 regex patterns per rule (each at most 260 characters),
# at most 100 allow_list entries on a KEYWORD / MEMBER_PROFILE rule.
# Wildcards: only `*` is supported, at the start and/or end of a
# keyword (`cat*` prefix, `*cat` suffix, `*cat*` anywhere). There
# is NO `?` wildcard in AutoMod — none is used here. Bare keywords
# match whole words only, case-insensitively.
#
# Lists below are researched from public multilingual moderation
# lists (readme-SVG/Banned-words per-language files, LDNOOBW,
# Spot's banned-words list, and a dialect-by-dialect Arabic
# profanity guide: Egyptian, Levantine, Tunisian, Gulf, Moroccan)
# — this is a blocklist for a moderation filter, nothing here is
# aimed at anyone. Ambiguous or ordinary words were left out
# (e.g. Turkish "am", French "bite", Portuguese "pau"/"pinto").
# One word is deliberately NOT in any list and is allowlisted by
# default instead (see AUTOMOD_DEFAULT_ALLOWLIST below).

AUTOMOD_RULE_NAME = "🪄 Filter"  # legacy single-rule name (superseded; deleted on setup)
AUTOMOD_KEYWORD_LIMIT = 1000  # Discord max keywords per custom-keyword rule
AUTOMOD_ALLOWLIST_LIMIT = 100  # Discord max allow_list entries on a KEYWORD rule
AUTOMOD_WORD_MAX_LEN = 60     # Discord max length per keyword
AUTOMOD_REGEX_LIMIT = 10      # Discord max regex patterns per rule
AUTOMOD_REGEX_MAX_LEN = 260   # Discord max length per regex pattern

# key -> rule name, in sync order. "profiles" is the member-profile rule.
AUTOMOD_RULES = {
    "slurs": "🪄 Slurs",
    "profanity": "🪄 Profanity & Disgusting Slang",
    "instant": "🪄 Instant Term",
    "evasion": "🪄 Evasion",
    "profiles": "🪄 Profiles",
}
AUTOMOD_RULE_NAMES = set(AUTOMOD_RULES.values())

# key -> (label, [slurs], [profanity / disgusting slang / insults]).
# Keys are the slash-choice values; labels are what users see.
AUTOMOD_LANGUAGES = {
    "en": ("English", [
        "faggot", "fag", "nigger", "retard", "retarded", "dyke",
        "chink", "spic", "kike", "kyke", "coon", "gook", "wetback",
        "beaner", "towelhead", "raghead", "tranny", "shemale",
        "sandnigger", "honky", "jigaboo", "heeb", "abbo", "africoon",
        "argie", "camel jockey", "chinaman", "ching chong", "cracker",
        "darkie", "jap", "kraut", "mick", "paki", "wop", "dago",
        "guinea", "redskin", "squaw", "gypsy", "gypo", "hymie",
        "zipperhead", "slopehead", "moon cricket", "porch monkey",
        "jungle bunny", "uncle tom",
    ], [
        "fuck", "shit", "bitch", "bastard", "cunt", "whore", "slut",
        "dick", "pussy", "asshole", "motherfucker", "spaz",
        "porn", "porno", "pornography", "hentai", "xxx", "onlyfans",
        "blowjob", "blow job", "handjob", "rimjob", "deepthroat",
        "orgasm", "masturbate", "masturbation", "ejaculate", "cum",
        "jizz", "dildo", "vibrator", "fetish", "erotic", "hardcore",
        "cock", "penis", "vagina", "clitoris", "boobs", "boob", "tits",
        "breasts", "clit", "nipple", "nude", "nudes", "anal", "anus",
        "suck my dick", "suck dick", "eat my dick", "suck my cock",
        "creampie", "bukkake", "anal sex", "sexy",
        "idiot", "stupid", "dumb", "moron", "imbecile", "cretin",
        "dumbass", "asshat", "skank", "hoe", "douchebag", "jackass",
        "prick", "twat", "wanker", "bollocks", "goddamn", "damn",
        "arsehole", "dickhead", "son of a bitch", "bullshit",
        "horseshit", "dipshit", "shithead", "fuck off",
    ]),
    "ar": ("Arabic", [
        "خول", "لوطي", "شاذ", "سحاقية", "سحاق", "لواط", "مخنث",
        "خنيث", "خنثي", "ديوث", "قواد", "عرص", "كافر", "مرتد",
        "مجوسي", "رافضي",
    ], [
        "شرموطة", "قحبة", "عاهرة", "كلب", "ابن الكلب", "حمار", "غبي",
        "أحمق", "خرا", "زب", "كس", "يلعن", "ابن الشرموطة", "وسخ",
        "ابن حرام", "ابن زنا", "اخرس", "انقلع", "بزاز", "طيز", "نيك",
        "متناك", "متناكة", "عرص", "ابن اللبوة", "ابن المتناكة",
        "ابن القحبة", "ابن العاهرة", "ايري فيك", "الله يلعنك",
        "يخرب بيتك", "يلعن أبوك", "يلعن شكلك", "زبالة", "حقير",
        "مص ايري", "قذر", "قرف", "منيك", "كس امك", "كس أمك",
        "أمك زانية", "يا حيوان", "يا كذاب", "يا مجنون", "يا عبيط",
        "يا بهيم", "لعنة الله عليك", "تبا لك", "إذهب إلى الجحيم",
        "يا حمار", "يا كلب", "يا غبي", "بعبوص", "هنيكك", "يا جزمة",
        "زبي في بقك", "يا زبالة", "هبيل", "مكوه", "جرار", "ممسوخ",
        "زامل", "سكس", "بظر", "فرج", "قضيب", "شهوة", "جماع", "لحس",
        "لعق", "مص", "ثدي", "حلمة", "شرج", "بيضان", "بز", "تفو",
        "تفو عليك", "تبا", "اللعنة", "لعنة", "يا ابن الكلب",
        "احتلام", "مفلقسة", "تمص", "مبادل",
        # Transliterated dialect slang (how it is actually typed in chat)
        "sharmuta", "kahba", "kuss ummak", "kus ummak",
        "ibn el sharmuta", "khawal", "zamel", "weld lkahba",
        "ya 7mar", "airi feek",
    ]),
    "es": ("Spanish", [
        "marica", "maricón", "mariconazo", "joto", "bollera",
        "travesti", "sudaca", "panchito", "tortillera", "invertido",
        "mariposón", "mariquita", "traveco", "travelo",
    ], [
        "puta", "puto", "mierda", "cabrón", "joder", "coño",
        "gilipollas", "imbécil", "hijo de puta", "pendejo", "verga",
        "chinga", "culero", "maldito", "hija de puta", "hijoputa",
        "perra", "zorra", "ramera", "pinche", "ojete", "idiota",
        "estúpido", "chingar", "cojones", "culo", "concha",
        "concha de tu madre", "follar", "chinga tu madre", "carajo",
        "cabrones", "porno", "mamada", "chupada", "correrse", "paja",
        "tetas", "pene", "ano", "me cago en dios",
        "hijo de la gran puta", "vete a la mierda", "cagada",
    ]),
    "pt": ("Portuguese", [
        "bicha", "paneleiro", "veado", "viado", "sapatão", "traveco",
        "baitola", "boiola", "viadinho", "bichinha", "sapata",
    ], [
        "merda", "porra", "caralho", "puta", "filho da puta", "cacete",
        "bosta", "foda-se", "desgraça", "idiota", "otário", "cu",
        "puta que pariu", "puta que te pariu", "vai tomar no cu",
        "vai-te foder", "foder", "boceta", "cona", "xana", "vadia",
        "sacanagem", "corno", "biscate", "cabrao", "chochota",
        "esporra", "queca", "cagar", "porno", "punheta", "boquete",
        "gozar", "peitos", "se foder", "vai se foder", "filho da mãe",
        "bunda", "peito", "tesão", "safado", "safada", "nojento",
        "fdp", "vsf", "tnc",
    ]),
    "fr": ("French", [
        "gouine", "pédé", "pédale", "tapette", "nègre", "negro",
        "bougnoule", "youpin", "raton", "bicot", "bamboula",
        "niakoué", "chinetoque", "bridé", "tarlouze", "fiotte",
        "travelo", "sale arabe", "sale juif",
    ], [
        "merde", "putain", "connard", "salope", "bordel", "enculé",
        "fils de pute", "cul", "chier", "connasse",
        "nique ta mère", "nique ta race", "va te faire foutre",
        "ferme ta gueule", "ta gueule", "salaud", "pute",
        "fille de pute", "enculée", "enfoiré", "couilles", "chatte",
        "branleur", "merdeux", "pouffiasse", "conne", "bâtard",
        "emmerder", "trou du cul", "baiser", "foutre",
        "porno", "pipe", "branlette", "jouir", "seins", "baise",
        "aller se faire foutre", "putain de merde", "espèce de con",
        "tête de con", "débile", "crétin", "abrutis",
    ]),
    "de": ("German", [
        "neger", "nigger", "kanake", "schwuchtel", "Zigeuner",
        "Itaker", "Spaghettifresser", "Kümmeltürke", "Tunte",
        "Polacke", "Russki", "Behinderter", "behinderte",
    ], [
        "Scheiße", "Scheisse", "Arschloch", "Wichser", "Hurensohn",
        "Fotze", "Schlampe", "Dreck", "Idiot", "Schwanz",
        "Miststück", "Bastard", "arsch", "fick", "ficken", "hure",
        "nutte", "pimmel", "muschi", "kacke", "wichsen",
        "arschficker", "dödel", "flittchen", "hackfresse", "bratze",
        "Porno", "blasen", "Titten", "leck mich",
        "leck mich am Arsch", "verpiss dich", "halt die Fresse",
        "halt dein Maul", "dummkopf", "Dummkopf", "Vollidiot",
        "Scheißkerl", "Mistkerl", "Sau", "Schwein", "fick dich",
        "fick dich ins Knie",
    ]),
    "tr": ("Turkish", [
        "çingene", "ibne", "puşt", "gavat", "kavat", "dönme",
        "lubunya", "travesti", "zibidi", "yavşak",
    ], [
        "amk", "siktir", "orospu", "piç", "salak", "gerizekalı",
        "yarrak", "göt", "bok", "şerefsiz", "aptal", "kahpe",
        "amına koyayım", "amcık", "sik", "sikmek", "taşak", "kaltak",
        "götveren", "saksocu", "otuz birci", "çingene", "sıçmak",
        "porno", "sikişmek", "boşalmak", "meme", "vajina", "penis",
        "31", "siktir git", "ananı sikeyim", "anneni sikeyim",
        "siktir lan", "mal", "gerzek", "dangalak",
    ]),
    "ru": ("Russian", [
        "пидор", "пидорас", "педик", "хохол", "чурка", "жид",
        "хач", "негр", "даун", "ниггер", "хачик", "азер",
        "черножопый", "москаль", "кацап", "гомик", "чурбан",
    ], [
        "блядь", "сука", "хуй", "пизда", "ебать", "мудак",
        "говно", "ублюдок", "нахуй", "чёрт", "дебил", "чмо",
        "гандон", "порно", "минет", "кончить", "сиськи", "жопа",
        "член", "пошёл на хуй", "иди на хуй", "долбоёб", "тупица",
        "придурок", "урод", "сволочь", "мразь", "пиздец", "хуета",
        "блять", "заебал", "отъебись",
    ]),
    "hi": ("Hindi", [
        "chinki", "paki", "hijra", "hijda", "kanjar", "bhangi",
        "chamar", "katua", "katuwa", "madrasi",
    ], [
        "madarchod", "behenchod", "chutiya", "saala", "harami",
        "kutta", "gandu", "randi", "bakchod", "chut", "lund",
        "bhenchod", "bhosad", "bhosadi ke", "kamine", "kaminey",
        "lodu", "loda", "jhant", "tatti", "suar", "teri maa ki chut",
        "maa ki chut", "madar chod", "bhadva", "gaand", "chodu",
        "saali randi", "kutte ki aulad", "najayaz", "tharki", "choot",
        "bhosdike", "laude", "lauda", "chutiye", "bhen ke lode",
        "maa ke lode", "tere maa ki", "chut mar", "gaand mar",
        "porn", "sexy", "boobs", "tits", "dick", "cock", "fuck",
        "shit", "bitch",
    ]),
    "id": ("Indonesian", [
        "banci", "bencong", "homo", "kafir", "murtad",
    ], [
        "anjing", "bangsat", "kontol", "memek", "tolol", "goblok",
        "bajingan", "brengsek", "kampret", "sialan", "bodoh", "jancok",
        "anjay", "anjim", "anjir", "asu", "bego", "jancuk", "jalang",
        "lonte", "sundal", "perek", "monyet", "kunyuk", "tai", "taik",
        "sampah", "dungu", "haram jadah", "jembut", "peju", "ngentot",
        "ngocok", "pantat", "babi", "bejad", "kampungan", "burit",
        "cemen", "porno", "bokep", "coli", "sange", "tetek", "toket",
        "pepek", "vagina", "penis", "ewe", "ngewe", "dasar anjing",
        "otak udang", "idiot", "tai kucing", "mampus", "mati aja",
    ]),
    "ja": ("Japanese", [
        "ニガー", "ホモ", "オカマ", "チョン", "支那", "支那人",
        "土人", "エタ", "穢多", "非人",
    ], [
        "くそ", "バカ", "死ね", "クソ", "ちくしょう", "アホ", "糞",
        "馬鹿", "てめえ", "ふざけるな", "くたばれ", "しね",
        "ちんこ", "まんこ", "ビッチ", "ファック", "変態", "デブ",
        "やりまん", "ポルノ", "エロ", "おっぱい", "セックス",
        "フェラ", "オナニー", "射精", "アナル", "バイブ",
        "うるさい", "黙れ", "消えろ", "クズ", "ゴミ", "クソ野郎",
        "バカ野郎", "アホ野郎", "クソガキ",
    ]),
    "ko": ("Korean", [
        "짱깨", "쪽바리", "김치녀", "된장녀", "한남",
    ], [
        "씨발", "개새끼", "병신", "좆", "미친", "바보", "죽어", "닥쳐",
        "염병", "시발", "개년", "멍청이", "개자식", "개좆", "계집년",
        "고자", "니기미", "또라이", "미친새끼", "씨발놈", "씹새끼",
        "창녀", "후레아들", "좆만", "죽일년", "종간나", "잡년",
        "애자", "쌍놈", "개차반", "포르노", "야동", "자위", "사정",
        "가슴", "보지", "자지", "섹스", "오럴", "꺼져", "좆같다",
        "좆까", "엿먹어",
    ]),
}

# Instant-termination coverage — always on, regardless of which
# languages are enabled. These are the categories that get a Discord
# server terminated outright, taken from the Dec 8 termination-words
# list and Spot's banned-words list (same source, same terms), plus
# cross-language equivalents: child safety, violent threats / terror
# / extremism, doxxing and private-info sharing, and scam / phishing.
# No slurs in here. "kill yourself" lives here (self-harm), not in
# the per-language profanity lists.
AUTOMOD_INSTANT_TERMS = [
    # Child safety
    "cp", "child porn", "child pornography", "child sex", "kid sex",
    "teen sex", "minor porn", "child abuse", "pedophile", "pedo",
    "groomer", "grooming", "send nudes", "nudes minor", "cp trade",
    "cp link", "underage", "under age", "jail bait", "jailbait",
    "lolicon", "shota", "loli", "minor sex", "underage sex",
    "groom a minor", "grooming a minor", "groom minor",
    "send pics dont tell", "rape minor", "molest", "molester",
    "child molester", "sex with minor", "sex with a minor",
    "fuck a minor", "fuck minor",
    "13 sex", "14 sex", "15 sex", "16 sex", "12 sex", "17 sex",
    "lolita", "児童性虐待", "幼児性愛者", "ロリータ", "児童ポルノ",
    "ロリコン", "ペドフィリア", "아동 성폭행", "미성년자", "로리",
    "детское порно", "педофил", "pornografía infantil",
    "pornographie infantile", "kinderporno", "çocuk pornosu",
    "बाल पोर्न", "porno anak", "اغتصاب", "اغتصاب طفل",
    "ネオ・ナチ",
    # Violent threats / terror / extremism
    "shoot up school", "bomb threat", "kill all", "isis", "al qaeda",
    "al-shabaab", "boko haram", "taliban", "heil hitler", "hitler",
    "nazi", "neo nazi", "neo-nazi", "white power",
    "white supremacist", "kkk", "gas the jews", "kill jews",
    "kill muslims", "kill blacks", "kill gays", "swat",
    "kys", "go kill yourself", "kill yourself", "kill urself",
    "k yourself", "unalive yourself", "shoot up", "school shooting",
    "mass shooting", "bomb the", "blow up school", "i will kill you",
    "i'll kill you", "i will murder", "i will shoot", "i will stab",
    "i will bomb", "i will rape", "i will kill", "beheading",
    "snuff film",
    # Doxxing / private personal information
    "dox", "doxx", "ip logger", "grabify", "address leak",
    "ip grabber", "your ip is", "home address", "phone number",
    "ssn", "social security", "social security number",
    "credit card number", "credit card", "password leak",
    "leaked address", "leak address", "leak ip", "ip address",
    "your address is",
    # Scam / phishing — fake freebies, fake verify/login, fake domains
    "free nitro", "nitro gift", "nitro giveaway", "free steam",
    "crypto giveaway", "double your money", "dm me for free",
    "claim your prize", "you won", "free robux", "free vbucks",
    "steam gift card", "accidentally reported", "verify your account",
    "click the link to claim", "claim nitro", "nitro code",
    "gift nitro", "free gift card", "send btc", "double crypto",
    "crypto doubling",
    "discorcl", "disord", "discord-gift", "discord-nitro",
    "discord-nitro-free", "get-nitro", "steamcommunlty",
    "stemcommunity", "steamgift", "steam-nitro", "discord-verify",
    "discord-login", "discord-support", "iplogger", "iplogger.org",
    "grabify.link", "discord-app", "discordapp-gift",
    "free-discord-nitro", "nitro-free", "steam-free", "robux-free",
    "vbucks-free",
]

# Words that are allowed by default in every guild — seeded into a
# fresh allowlist once (see automod_state). Removing one with
# /filter allow remove is respected and never re-seeded.
AUTOMOD_DEFAULT_ALLOWLIST = ["nigga"]

# ---------------------------------------------------------------- evasion --
# Rule 4 ("🪄 Evasion") catches advanced use of the highest-risk
# terms: leetspeak, spaced-out letters, repeated characters, common
# misspellings, wildcard forms and unicode homoglyphs. All variants
# are GENERATED from the base terms below (deterministic, so the
# tests can check them) — never hand-typed one by one.
#
# Deliberate exclusions, checked by tests:
# - No variant of the allowlisted word is ever generated (no base
#   term contains it, and the generator skips anything containing it).
# - No `*term*` anywhere-wildcard for short/generic roots that also
#   match normal words (e.g. no `*hoe*` — it would match "shoe";
#   no `*cum*` — "document"; no `*anal*` — "analysis").
# - No `?` wildcard: Discord AutoMod does not support it, only `*`.

# Highest-risk single-word bases for evasion variants (English +
# the most-typed cross-language terms). Multi-word phrases are
# excluded — spacing/leetspeak variants of phrases are covered by
# the regex patterns below instead.
EVASION_BASE_TERMS = [
    "fuck", "shit", "bitch", "cunt", "whore", "slut", "dick",
    "cock", "pussy", "asshole", "motherfucker", "faggot", "nigger",
    "retard", "chink", "spic", "kike", "coon", "gook", "tranny",
    "dyke", "bastard", "wanker", "bollocks", "twat", "prick",
    "douchebag", "jackass", "skank", "cum", "blowjob", "porn",
    "hentai", "anal", "dildo", "kys", "isis", "nazi", "loli",
    "dox", "puta", "puto", "mierda", "verga", "merda", "porra",
    "caralho", "putain", "merde", "salope", "Scheiße", "Arschloch",
    "Wichser", "Hurensohn", "orospu", "yarrak", "блядь", "сука",
    "хуй", "madarchod", "chutiya", "kontol", "memek", "씨발",
    "개새끼", "병신",
]

# Common misspellings of the highest-risk English terms (hand list).
EVASION_MISSPELLINGS = {
    "fuck": ["fuk", "fck", "fukk", "fucc"],
    "shit": ["shyt", "sht", "shite"],
    "bitch": ["bich", "biatch", "beotch", "btch"],
    "cunt": ["cnt", "kunt"],
    "whore": ["hoar", "hor"],
    "slut": ["slutt"],
    "dick": ["dicc", "dik"],
    "cock": ["cok", "cawk"],
    "asshole": ["ashole"],
    "motherfucker": ["motherfuker", "muthafucka"],
    "faggot": ["fagot", "faget", "phaggot"],
    "nigger": ["niger", "niggar", "nigur"],
    "retard": ["retart", "ritard"],
    "chink": ["chinc"],
    "spic": ["spik"],
    "gook": ["guk"],
    "tranny": ["trannie"],
    "dyke": ["dike"],
    "bastard": ["bassterd", "basterd"],
    "wanker": ["wankr"],
    "bollocks": ["bollox"],
    "twat": ["twot"],
    "prick": ["prik"],
    "jackass": ["jackarse"],
    "cum": ["cumm"],
    "porn": ["prn"],
    "anal": ["anl"],
    "dildo": ["dildoe"],
}

# Prefix wildcards (`term*` — catches suffixed forms like
# "fucking", "faggots"). Roots that also start normal words are
# excluded (e.g. no `anal*` — "analysis").
EVASION_PREFIX_TERMS = [
    "fuck", "shit", "bitch", "cunt", "whore", "slut", "dick",
    "cock", "pussy", "asshole", "motherfucker", "faggot", "nigger",
    "retard", "chink", "spic", "kike", "coon", "gook", "tranny",
    "dyke", "bastard", "wanker", "bollocks", "twat", "prick",
    "douchebag", "jackass", "skank", "porn", "blowjob", "hentai",
    "dildo", "puta", "merda", "porra", "caralho", "putain",
    "merde", "salope", "Arschloch", "Wichser", "Hurensohn",
    "orospu", "yarrak", "madarchod", "chutiya", "kontol", "memek",
    "씨발", "개새끼", "병신", "isis", "nazi", "loli", "dox",
]

# Anywhere wildcards (`*term*` — catches compounds like
# "motherfucker", "bullshit"). Only distinctive roots, never short
# or generic ones (see the exclusions note above).
EVASION_ANYWHERE_TERMS = [
    "nigger", "faggot", "motherfucker", "cunt", "fuck", "shit",
    "bitch", "slut", "whore", "dick", "cock", "retard", "chink",
    "spic", "kike", "porn",
]

_LEET_MAP = {"a": "4", "b": "8", "e": "3", "g": "9", "i": "1",
             "l": "1", "o": "0", "s": "5", "t": "7", "z": "2"}
# Latin -> Cyrillic lookalikes (homoglyphs).
_HOMOGLYPH_MAP = {"a": "а", "e": "е", "o": "о", "p": "р", "c": "с",
                  "x": "х", "y": "у", "s": "ѕ", "h": "һ", "t": "т",
                  "m": "м", "k": "к", "i": "і", "j": "ј",
                  "A": "А", "E": "Е", "O": "О", "P": "Р", "C": "С",
                  "X": "Х", "Y": "У", "H": "Н", "K": "К", "M": "М",
                  "T": "Т"}
_VOWELS = "aeiouAEIOU"


# The one exception: this word and its variants are never filtered.
# The guard is precise on purpose — a plain keyword only matches
# its exact whole word, so a variant that merely *contains* the
# exception as a substring (e.g. a misspelling of a different word)
# does not catch it. Only exact exception words, and wildcard
# patterns whose core would match an exception word, are rejected.
_EVASION_EXCEPTION = ("nigga", "niggas", "niggaz", "niggah")


def _evasion_safe(term: str) -> bool:
    """True if this evasion keyword may be used. Rejects the
    exception word, its variants, and any wildcard pattern that
    would match one of them."""
    core = term.lower().replace("*", "")
    if core in _EVASION_EXCEPTION:
        return False
    if "*" in term:
        # A wildcard core that is a prefix of an exception word (or
        # vice versa) would match the exception word.
        for exc in _EVASION_EXCEPTION:
            if exc.startswith(core) or core.startswith(exc):
                return False
    return True


def _leet_variant(term: str) -> str | None:
    """Full leetspeak: every mappable letter replaced (fuck -> f*ck
    with 0/3 style digits). Returns None if nothing maps."""
    out = "".join(_LEET_MAP.get(ch, ch) for ch in term.lower())
    return out if out != term.lower() else None


def _symbol_variant(term: str) -> str | None:
    """@/$ leetspeak for terms with an a or s: a -> @, s -> $,
    other mappable letters -> digits (asshole -> @55h0l3)."""
    low = term.lower()
    if "a" not in low and "s" not in low:
        return None
    out = "".join({"a": "@", "s": "$"}.get(ch, _LEET_MAP.get(ch, ch))
                  for ch in low)
    return out if out != low else None


def _spaced_variant(term: str) -> str | None:
    """Spaced-out letters: f u c k. Single words, 3+ letters only."""
    low = term.lower()
    if len(low) < 3 or " " in low:
        return None
    return " ".join(low)


def _doubled_vowel_variant(term: str) -> str | None:
    """Repeated character: double the first vowel (fuck -> fuuck)."""
    low = term.lower()
    for i, ch in enumerate(low):
        if ch in _VOWELS:
            return low[:i] + ch + low[i:]
    return None


def _homoglyph_variant(term: str) -> str | None:
    """Cyrillic lookalikes: fuсk, niggеr. Only Latin-script terms
    with at least one mappable letter."""
    if not term.isascii():
        return None
    out = "".join(_HOMOGLYPH_MAP.get(ch, ch) for ch in term)
    return out if out != term else None


def automod_evasion_keywords(cfg: dict) -> list:
    """Generated evasion variants for the highest-risk terms of the
    enabled languages (English bases always apply; cross-language
    bases apply when their language is on) + misspellings +
    wildcards. De-duplicated, capped at Discord's per-rule limit."""
    langs = automod_state({"automod": cfg})["languages"]
    seen = []
    for term in EVASION_BASE_TERMS:
        if not _evasion_safe(term):
            continue
        lang = _evasion_base_language(term)
        if lang is not None and lang not in langs:
            continue
        for variant in (_leet_variant(term), _symbol_variant(term),
                        _spaced_variant(term),
                        _doubled_vowel_variant(term),
                        _homoglyph_variant(term)):
            if variant and _evasion_safe(variant) and variant not in seen:
                seen.append(variant)
    for term, variants in EVASION_MISSPELLINGS.items():
        for variant in variants:
            if _evasion_safe(variant) and variant not in seen:
                seen.append(variant)
    for term in EVASION_PREFIX_TERMS:
        variant = term.lower() + "*"
        if _evasion_safe(term) and variant not in seen:
            seen.append(variant)
    for term in EVASION_ANYWHERE_TERMS:
        variant = "*" + term.lower() + "*"
        if _evasion_safe(term) and variant not in seen:
            seen.append(variant)
    return seen[:AUTOMOD_KEYWORD_LIMIT]


def _evasion_base_language(term: str) -> str | None:
    """The language a non-English evasion base belongs to, or None
    for English / language-independent terms. English terms are
    checked first — a term that is also in the English lists (e.g.
    "fuck" also appears in Hinglish) is language-independent."""
    _label, en_slurs, en_prof = AUTOMOD_LANGUAGES["en"]
    if term in en_slurs or term in en_prof:
        return None
    for lang, (_label, slurs, profanity) in AUTOMOD_LANGUAGES.items():
        if lang == "en":
            continue
        if term in slurs or term in profanity:
            return lang
    return None


# Regex patterns for the Evasion rule (Discord allows 10 per rule,
# Rust flavor, max 260 chars each): spaced / punctuated forms of
# the 10 highest-risk terms — f u c k, f.u.c.k, f_u_c_k, f-u-c-k.
# (?i) makes them case-insensitive.
EVASION_REGEX_PATTERNS = [
    r"(?i)f[\s._-]*u[\s._-]*c[\s._-]*k",
    r"(?i)s[\s._-]*h[\s._-]*i[\s._-]*t",
    r"(?i)b[\s._-]*i[\s._-]*t[\s._-]*c[\s._-]*h",
    r"(?i)c[\s._-]*u[\s._-]*n[\s._-]*t",
    r"(?i)n[\s._-]*i[\s._-]*g[\s._-]*g[\s._-]*e[\s._-]*r",
    r"(?i)f[\s._-]*a[\s._-]*g[\s._-]*g[\s._-]*o[\s._-]*t",
    r"(?i)d[\s._-]*i[\s._-]*c[\s._-]*k",
    r"(?i)c[\s._-]*o[\s._-]*c[\s._-]*k",
    r"(?i)w[\s._-]*h[\s._-]*o[\s._-]*r[\s._-]*e",
    r"(?i)s[\s._-]*l[\s._-]*u[\s._-]*t",
]


# Words that are allowed by default in every guild — seeded into a
# fresh allowlist once (see automod_state). Removing one with
# /filter allow remove is respected and never re-seeded.
AUTOMOD_DEFAULT_ALLOWLIST = ["nigga"]


def automod_state(state: dict) -> dict:
    """Return state['automod'], migrating/merging defaults in place.
    All 12 languages on by default; old/corrupt saves fall back to all.
    Old single-rule saves (cfg["rule_id"]) migrate to rule_ids and
    the legacy rule is deleted on the next setup."""
    cfg = state.get("automod")
    if not isinstance(cfg, dict):
        cfg = {}
        state["automod"] = cfg
    langs = cfg.get("languages")
    if not isinstance(langs, list):
        langs = list(AUTOMOD_LANGUAGES)
    langs = [l for l in langs if l in AUTOMOD_LANGUAGES]
    if not langs:
        langs = list(AUTOMOD_LANGUAGES)
    cfg["languages"] = langs
    allow = cfg.get("allowlist")
    if not isinstance(allow, list):
        allow = []
    seen = []
    for word in allow:
        word = str(word).strip().lower()
        if word and word not in seen:
            seen.append(word)
    cfg["allowlist"] = seen[:AUTOMOD_ALLOWLIST_LIMIT]
    if not cfg.get("allow_seeded"):
        # First time this guild's automod state loads: seed the default
        # allowlist once. A word removed later stays removed — the flag
        # stops it coming back.
        for word in AUTOMOD_DEFAULT_ALLOWLIST:
            if word not in cfg["allowlist"]:
                cfg["allowlist"].append(word)
        cfg["allow_seeded"] = True
    rule_ids = cfg.get("rule_ids")
    if not isinstance(rule_ids, dict):
        rule_ids = {}
    cfg["rule_ids"] = {key: (rule_ids.get(key) if isinstance(
        rule_ids.get(key), int) else None) for key in AUTOMOD_RULES}
    if isinstance(cfg.get("rule_id"), int):
        # Old single-rule save: remember it so setup can delete the
        # legacy "🪄 Filter" rule, then drop the old key.
        cfg["legacy_rule_id"] = cfg.pop("rule_id")
    return cfg


def automod_slur_keywords(cfg: dict) -> list:
    """Rule 1: slurs of the enabled languages, de-duplicated."""
    seen = []
    for lang in automod_state({"automod": cfg})["languages"]:
        for word in AUTOMOD_LANGUAGES[lang][1]:
            if word not in seen:
                seen.append(word)
    return seen[:AUTOMOD_KEYWORD_LIMIT]


def automod_profanity_keywords(cfg: dict) -> list:
    """Rule 2: profanity / disgusting slang of the enabled languages."""
    seen = []
    for lang in automod_state({"automod": cfg})["languages"]:
        for word in AUTOMOD_LANGUAGES[lang][2]:
            if word not in seen:
                seen.append(word)
    return seen[:AUTOMOD_KEYWORD_LIMIT]


def automod_instant_keywords() -> list:
    """Rule 3: instant-termination terms. Always on, no language."""
    return list(AUTOMOD_INSTANT_TERMS)


def automod_profile_keywords(cfg: dict) -> list:
    """Rule 5 (profiles): instant terms first, then slurs, then
    profanity — so if the list ever hits Discord's 1000-keyword cap,
    the highest-risk terms survive the cut."""
    seen = []
    for word in AUTOMOD_INSTANT_TERMS:
        if word not in seen:
            seen.append(word)
    for word in automod_slur_keywords(cfg):
        if word not in seen:
            seen.append(word)
    for word in automod_profanity_keywords(cfg):
        if word not in seen:
            seen.append(word)
    return seen[:AUTOMOD_KEYWORD_LIMIT]


def automod_rule_keywords(rule_key: str, cfg: dict) -> list:
    """The keyword list for one rule key."""
    if rule_key == "slurs":
        return automod_slur_keywords(cfg)
    if rule_key == "profanity":
        return automod_profanity_keywords(cfg)
    if rule_key == "instant":
        return automod_instant_keywords()
    if rule_key == "evasion":
        return automod_evasion_keywords(cfg)
    if rule_key == "profiles":
        return automod_profile_keywords(cfg)
    return []


def automod_keywords(cfg: dict) -> list:
    """Combined keyword list across all rules (union, de-duplicated).
    Kept for status / tests — the rules themselves each get their
    own list from automod_rule_keywords."""
    seen = []
    for key in AUTOMOD_RULES:
        for word in automod_rule_keywords(key, cfg):
            if word not in seen:
                seen.append(word)
    return seen


def automod_language_key(name) -> str | None:
    """Match a language by key ('ar'), label ('Arabic') or either case."""
    if not name:
        return None
    key = str(name).strip().lower()
    if key in AUTOMOD_LANGUAGES:
        return key
    for lang, (label, _slurs, _prof) in AUTOMOD_LANGUAGES.items():
        if key == label.lower():
            return lang
    return None


def automod_add_language(cfg: dict, name) -> tuple:
    """Enable one language. Returns (ok, message)."""
    key = automod_language_key(name)
    if key is None:
        return False, (f"Unknown language — pick one of: "
                       + ", ".join(label for label, _s, _p in AUTOMOD_LANGUAGES.values()) + ".")
    langs = automod_state({"automod": cfg})["languages"]
    if key in langs:
        return False, f"{AUTOMOD_LANGUAGES[key][0]} is already on."
    langs.append(key)
    cfg["languages"] = langs
    return True, f"{AUTOMOD_LANGUAGES[key][0]} is on now."


def automod_remove_language(cfg: dict, name) -> tuple:
    """Disable one language. The last one can't go — Discord needs at
    least one keyword in the content rules. Returns (ok, message)."""
    key = automod_language_key(name)
    if key is None:
        return False, (f"Unknown language — pick one of: "
                       + ", ".join(label for label, _s, _p in AUTOMOD_LANGUAGES.values()) + ".")
    langs = automod_state({"automod": cfg})["languages"]
    if key not in langs:
        return False, f"{AUTOMOD_LANGUAGES[key][0]} is already off."
    if len(langs) == 1:
        return False, "Can't turn off the last language — the rules need at least one."
    langs.remove(key)
    cfg["languages"] = langs
    return True, f"{AUTOMOD_LANGUAGES[key][0]} is off now."


def automod_allow_add(cfg: dict, word) -> tuple:
    """Allow one word past the filter. Returns (ok, message)."""
    word = (word or "").strip().lower()
    if not word:
        return False, "Give me a word to allow — `/filter allow <word>`."
    if len(word) > AUTOMOD_WORD_MAX_LEN:
        return False, f"Too long — Discord allows {AUTOMOD_WORD_MAX_LEN} characters per keyword."
    allow = automod_state({"automod": cfg})["allowlist"]
    if word in allow:
        return False, f"`{word}` is already allowed."
    if len(allow) >= AUTOMOD_ALLOWLIST_LIMIT:
        return False, ("Allowlist is full — Discord allows "
                       f"{AUTOMOD_ALLOWLIST_LIMIT} allowed words per rule.")
    allow.append(word)
    cfg["allowlist"] = allow
    return True, f"`{word}` is allowed now — it won't trigger the filter."


def automod_allow_remove(cfg: dict, word) -> tuple:
    """Stop allowing one word. Returns (ok, message)."""
    word = (word or "").strip().lower()
    allow = automod_state({"automod": cfg})["allowlist"]
    if word not in allow:
        return False, f"`{word}` isn't on the allowlist."
    allow.remove(word)
    cfg["allowlist"] = allow
    return True, f"`{word}` is no longer allowed."


def automod_trigger_for(rule_key: str, cfg: dict) -> discord.AutoModTrigger:
    """The AutoMod trigger for one rule. The profiles rule uses the
    MEMBER_PROFILE trigger type; the Evasion rule also carries the
    regex patterns; every rule carries the shared allowlist."""
    kwargs = {
        "keyword_filter": automod_rule_keywords(rule_key, cfg),
        "allow_list": list(automod_state({"automod": cfg})["allowlist"]),
    }
    if rule_key == "profiles":
        kwargs["type"] = discord.AutoModRuleTriggerType.member_profile
    else:
        kwargs["type"] = discord.AutoModRuleTriggerType.keyword
    if rule_key == "evasion":
        kwargs["regex_patterns"] = list(EVASION_REGEX_PATTERNS)
    return discord.AutoModTrigger(**kwargs)


def automod_trigger(cfg: dict) -> discord.AutoModTrigger:
    """Back-compat: the Slurs rule's trigger."""
    return automod_trigger_for("slurs", cfg)


def automod_actions() -> list:
    """One action: block the message. Nothing else."""
    return [discord.AutoModRuleAction(
        type=discord.AutoModRuleActionType.block_message)]


def automod_profile_actions() -> list:
    """The profiles rule's action: block the member's interactions.
    A profile rule has no message to block, so Block Message does
    not apply — Discord uses Block Member Interactions here."""
    return [discord.AutoModRuleAction(
        type=discord.AutoModRuleActionType.block_member_interactions)]


def automod_rule_event_type(rule_key: str) -> discord.AutoModRuleEventType:
    """MESSAGE_SEND for the content rules, MEMBER_UPDATE for profiles."""
    if rule_key == "profiles":
        return discord.AutoModRuleEventType.member_update
    return discord.AutoModRuleEventType.message_send


def find_automod_rule(rules, name) -> object | None:
    """The 🪄 rule with this exact name in a fetched rule list, or None."""
    for rule in rules or []:
        if getattr(rule, "name", None) == name:
            return rule
    return None


def find_automod_rules(rules) -> dict:
    """{rule_key: rule} for every 🪄 rule found in a fetched list."""
    found = {}
    for rule in rules or []:
        for key, rule_name in AUTOMOD_RULES.items():
            if getattr(rule, "name", None) == rule_name:
                found[key] = rule
    return found


def automod_status_lines(guild, state) -> list:
    """Short status lines for /automod status (slash + prefix)."""
    cfg = automod_state(state)
    lines = []
    any_set_up = False
    for key, rule_name in AUTOMOD_RULES.items():
        rid = cfg["rule_ids"].get(key)
        if rid:
            any_set_up = True
            action = ("block interactions" if key == "profiles"
                      else "block message")
            lines.append(f"{rule_name}: on — "
                         f"{len(automod_rule_keywords(key, cfg))} keywords, "
                         f"action: {action}")
        else:
            lines.append(f"{rule_name}: not set up")
    if not any_set_up:
        lines.append("Run `/automod setup` to create the rules.")
    labels = [AUTOMOD_LANGUAGES[lang][0] for lang in cfg["languages"]]
    lines.append(f"Languages on ({len(labels)}/12): " + ", ".join(labels))
    lines.append(f"Instant-term keywords: {len(AUTOMOD_INSTANT_TERMS)} (always on)")
    allow = cfg["allowlist"]
    lines.append("Allowed words: " + (", ".join(f"`{w}`" for w in allow)
                                      if allow else "none"))
    return lines


def _parse_iso_timestamp(value):
    """datetime from an ISO string (or the datetime itself), or None.
    Shared by the role-guard / filterbot / stripstaff pure helpers —
    state files store ISO strings, tests pass datetimes."""
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        text = str(value)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


# ---------------------------------------------------------- role guard ------
# Guards role permissions: snapshots every role's permission bits, and
# reverts a dangerous permission grant (administrator / manage guild /
# manage roles / ban) made by someone not whitelisted. Mass role
# grants/removals by one actor are logged too.

DANGEROUS_PERMS = {"administrator", "manage_guild", "manage_roles", "ban_members"}


def _role_perm_value(role) -> int:
    perms = getattr(role, "permissions", 0)
    return int(getattr(perms, "value", perms))


def _perm_names(value: int) -> list:
    return [name for name, enabled in discord.Permissions(value) if enabled]


def snapshot_role_permissions(roles) -> dict:
    """{str(role_id): permission bitfield} for every role given."""
    return {str(getattr(r, "id")): _role_perm_value(r) for r in (roles or [])}


def role_permission_diff(old_snapshot, new_roles) -> list:
    """One entry per role whose permissions changed (or that is new):
    {role_id, name, added, removed, dangerous_added}. Roles whose
    permissions didn't change, and roles that disappeared, are skipped
    (a deleted role has nothing to revert)."""
    old = {str(k): int(v) for k, v in (old_snapshot or {}).items()}
    diffs = []
    for role in (new_roles or []):
        rid = str(getattr(role, "id"))
        new_value = _role_perm_value(role)
        old_value = old.get(rid, 0)
        if new_value == old_value:
            continue
        new_names = set(_perm_names(new_value))
        old_names = set(_perm_names(old_value))
        added = sorted(new_names - old_names)
        removed = sorted(old_names - new_names)
        diffs.append({
            "role_id": int(rid),
            "name": getattr(role, "name", "?"),
            "added": added,
            "removed": removed,
            "dangerous_added": sorted(set(added) & DANGEROUS_PERMS),
        })
    return diffs


def bot_can_manage_role(role_position, bot_top_position) -> bool:
    """Discord only lets the bot edit roles below its own top role."""
    return int(role_position) < int(bot_top_position)


def roleguard_state(state: dict) -> dict:
    """Return state['roleguard'], migrating/merging defaults in place."""
    cfg = state.get("roleguard")
    if not isinstance(cfg, dict):
        cfg = {}
        state["roleguard"] = cfg
    cfg.setdefault("enabled", True)
    snapshot = cfg.get("snapshot")
    if not isinstance(snapshot, dict):
        snapshot = {}
    cfg["snapshot"] = {str(k): int(v) for k, v in snapshot.items()}
    for key in ("whitelist_roles", "whitelist_users"):
        vals = cfg.get(key)
        if not isinstance(vals, list):
            vals = []
        cfg[key] = [int(v) for v in vals]
    cfg.setdefault("mass_window_seconds", 60)
    cfg.setdefault("mass_threshold", 5)
    if not isinstance(cfg.get("recent"), list):
        cfg["recent"] = []
    return cfg


def roleguard_whitelisted(cfg, user_id, member_role_ids) -> bool:
    """True when the user, or any of their roles, is whitelisted."""
    if int(user_id) in [int(u) for u in (cfg.get("whitelist_users") or [])]:
        return True
    wl_roles = {int(r) for r in (cfg.get("whitelist_roles") or [])}
    return bool(wl_roles & {int(r) for r in (member_role_ids or [])})


def record_role_change(cfg, actor_id, member_id, added_role_ids, removed_role_ids, now) -> tuple:
    """Record one role grant/removal event by an actor. Entries older
    than mass_window_seconds are pruned first. Returns (alert, count):
    alert when this actor has made >= mass_threshold changes inside
    the window."""
    now_dt = now if isinstance(now, datetime) else _parse_iso_timestamp(now)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    window = int(cfg.get("mass_window_seconds", 60))
    threshold = int(cfg.get("mass_threshold", 5))
    recent = cfg.get("recent")
    if not isinstance(recent, list):
        recent = []
        cfg["recent"] = recent
    cutoff = now_dt - timedelta(seconds=window)
    recent[:] = [e for e in recent
                 if _parse_iso_timestamp(e.get("at")) is not None
                 and _parse_iso_timestamp(e.get("at")) >= cutoff]
    recent.append({
        "at": now_dt.isoformat(),
        "actor": int(actor_id),
        "member": int(member_id),
        "added": [int(r) for r in (added_role_ids or [])],
        "removed": [int(r) for r in (removed_role_ids or [])],
    })
    count = sum(1 for e in recent if int(e.get("actor", -1)) == int(actor_id))
    return (count >= threshold, count)


# ------------------------------------------------------------ filterbot -----
# In-bot word filter — separate from Discord's AutoMod rules (see
# automod_state): 🪄 itself deletes the message and strikes the
# author. Normalizes lookalikes / leetspeak / separators / repeated
# letters first, then matches word packs built from the same language
# lists AutoMod uses (by reference, never duplicated here).

_FILTER_ZERO_WIDTH = {"\u200b", "\u200c", "\u200d", "\ufeff"}

_FILTER_HOMOGLYPHS = {
    # Cyrillic lookalikes for a-z
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "х": "x",
    "і": "i", "ј": "j", "ѕ": "s", "у": "y", "к": "k", "м": "m",
    "н": "h", "т": "t", "в": "b", "д": "d", "п": "n", "г": "r",
    # Greek lookalikes for a-z
    "α": "a", "ε": "e", "ο": "o", "ρ": "p", "ν": "v", "ι": "i",
    "κ": "k", "τ": "t", "χ": "x", "η": "n", "μ": "u", "β": "b",
    "γ": "y", "ω": "w", "δ": "d", "λ": "l", "σ": "o", "υ": "u",
}

_FILTER_LEET = {"0": "o", "1": "i", "3": "e", "4": "a", "5": "s",
                "7": "t", "@": "a", "$": "s", "!": "i"}

# Common misspellings of the top profanity entries only — variants
# people actually type. No new slurs. These live in the English
# profanity pack, so they follow its on/off toggle.
FILTERBOT_MISSPELLINGS = ["fuk", "fck", "shyt", "sht", "bich", "btch",
                          "dck", "cnt"]


def _fullwidth_to_ascii(ch: str) -> str:
    code = ord(ch)
    if 0xFF01 <= code <= 0xFF5E:
        return chr(code - 0xFEE0)
    if code == 0x3000:
        return " "
    return ch


def normalize_filter_text(text: str) -> str:
    """Lowercase + strip zero-width chars + map lookalikes/fullwidth to
    ASCII + map leetspeak + drop separators inside words + collapse
    runs of 3+ repeated letters to 2 (so 'fuuuck' -> 'fuuck'; 'off'
    stays 'off')."""
    text = (text or "").lower()
    out = []
    for ch in text:
        if ch in _FILTER_ZERO_WIDTH:
            continue
        ch = _fullwidth_to_ascii(ch)
        ch = _FILTER_HOMOGLYPHS.get(ch, ch)
        ch = _FILTER_LEET.get(ch, ch)
        out.append(ch)
    text = "".join(out)
    # Separators inside a word: "f.u.c.k" -> "fuck".
    text = re.sub(r"(?<=[a-z0-9])[.\-_*·•]+(?=[a-z0-9])", "", text)
    # Spaces between single letters: "f u c k" -> "fuck".
    words = text.split(" ")
    merged = []
    run = []
    for word in words:
        if len(word) == 1 and word.isalpha():
            run.append(word)
            continue
        if run:
            merged.append("".join(run) if len(run) > 1 else run[0])
            run = []
        merged.append(word)
    if run:
        merged.append("".join(run) if len(run) > 1 else run[0])
    text = " ".join(merged)
    # Collapse runs of 3+ repeated characters to 2.
    text = re.sub(r"(.)\1{2,}", r"\1\1", text)
    return text


def filterbot_normalized_forms(text: str) -> tuple:
    """(normalized text, de-spaced text) — the de-spaced form is for
    multi-word (phrase) matching."""
    normalized = normalize_filter_text(text)
    despaced = re.sub(r"\s+", "", normalized)
    return normalized, despaced


def filterbot_word_packs(cfg) -> dict:
    """{lang_key: [entries]} — slurs + profanity of each enabled
    language (lowercased), plus an always-on 'instant' pack from the
    instant-term list. The English pack also carries the common
    misspelling list. Entries come from the shared AutoMod lists by
    reference — never duplicated here."""
    packs = {}
    for lang in (cfg.get("languages") or []):
        if lang not in AUTOMOD_LANGUAGES:
            continue
        _label, slurs, profanity = AUTOMOD_LANGUAGES[lang]
        entries = []
        for word in list(slurs) + list(profanity):
            word = str(word).lower()
            if word and word not in entries:
                entries.append(word)
        if lang == "en":
            for word in FILTERBOT_MISSPELLINGS:
                if word not in entries:
                    entries.append(word)
        packs[lang] = entries
    packs["instant"] = [str(w).lower() for w in AUTOMOD_INSTANT_TERMS]
    return packs


def _filterbot_pack_entries(cfg) -> list:
    """[(entry, pack_label, lang_key)] — one row per pack entry, de-
    duplicated by entry (first pack wins). pack_label is what status /
    test replies show, e.g. 'profanity (English)', 'slurs (Arabic)',
    'instant'."""
    rows = []
    seen = set()
    for lang in (cfg.get("languages") or []):
        if lang not in AUTOMOD_LANGUAGES:
            continue
        label, slurs, profanity = AUTOMOD_LANGUAGES[lang]
        for word, kind in ([(w, "slurs") for w in slurs]
                           + [(w, "profanity") for w in profanity]):
            entry = str(word).lower()
            if entry and entry not in seen:
                seen.add(entry)
                rows.append((entry, f"{kind} ({label})", lang))
        if lang == "en":
            for word in FILTERBOT_MISSPELLINGS:
                if word not in seen:
                    seen.add(word)
                    rows.append((word, f"profanity ({label})", lang))
    for word in AUTOMOD_INSTANT_TERMS:
        entry = str(word).lower()
        if entry and entry not in seen:
            seen.add(entry)
            rows.append((entry, "instant", "instant"))
    return rows


def _levenshtein_lte(a: str, b: str, max_dist: int) -> int:
    """Levenshtein distance, capped: returns max_dist + 1 as soon as
    it is clear the distance exceeds it. Lengths here are short
    (single words), so plain DP with an early exit is enough."""
    if abs(len(a) - len(b)) > max_dist:
        return max_dist + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        row_min = cur[0]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            row_min = min(row_min, cur[j])
        if row_min > max_dist:
            return max_dist + 1
        prev = cur
    return prev[len(b)]


def _multiset_shared(a: str, b: str) -> int:
    """Characters shared by both strings (multiset intersection size).
    A distance <= d pair must share at least max(len) - d of them —
    a cheap pre-filter before the real Levenshtein."""
    counts = {}
    for ch in a:
        counts[ch] = counts.get(ch, 0) + 1
    shared = 0
    for ch in b:
        if counts.get(ch, 0) > 0:
            counts[ch] -= 1
            shared += 1
    return shared


def filterbot_match(text, cfg) -> list:
    """Pure: [{entry, pack, kind}] for every pack entry the text trips.
    kind is 'word' (word-boundary), 'phrase' (multi-word entry) or
    'fuzzy' (edit distance 1-2, entries longer than 4 chars only).
    Allowlisted and unfiltered entries never match. No side effects."""
    normalized, despaced = filterbot_normalized_forms(text)
    allow = {str(w).lower() for w in (cfg.get("allowlist") or [])}
    removed = set()
    for entries in (cfg.get("removed") or {}).values():
        removed.update(str(e).lower() for e in entries)
    unfiltered = {str(w).lower() for w in (cfg.get("unfiltered") or [])}

    def _blocked(entry):
        return entry in allow or entry in removed or entry in unfiltered

    pack_entries = _filterbot_pack_entries(cfg)
    matches = []
    seen = set()
    for entry, pack, _lang in pack_entries:
        if _blocked(entry):
            continue
        if " " in entry:
            # Phrase: match on the de-spaced form ("fuck off" also
            # catches "fuckoff" / "f u c k off").
            if entry.replace(" ", "") in despaced:
                key = (entry, "phrase")
                if key not in seen:
                    seen.add(key)
                    matches.append({"entry": entry, "pack": pack, "kind": "phrase"})
            continue
        if re.search(r"\b" + re.escape(entry) + r"\b", normalized):
            key = (entry, "word")
            if key not in seen:
                seen.add(key)
                matches.append({"entry": entry, "pack": pack, "kind": "word"})
    # Fuzzy pass, per token, single-word entries longer than 4 chars
    # only. An allowlisted token never fuzzy-matches anything.
    matched_entries = {m["entry"] for m in matches}
    tokens = [t for t in re.findall(r"\w+", normalized, flags=re.UNICODE) if t]
    for token in tokens:
        if token in allow:
            continue
        for entry, pack, _lang in pack_entries:
            if " " in entry or len(entry) <= 4:
                continue
            if _blocked(entry) or entry in matched_entries:
                continue
            if abs(len(entry) - len(token)) > 2:
                continue
            if _multiset_shared(token, entry) < max(len(token), len(entry)) - 2:
                continue
            if _levenshtein_lte(token, entry, 2) <= 2:
                matched_entries.add(entry)
                matches.append({"entry": entry, "pack": pack, "kind": "fuzzy"})
    return matches


def filterbot_unfilter_preview(cfg, word) -> list:
    """Entries that unfiltering `word` would remove: the word itself
    (if it is an entry) plus every entry containing it as a token
    (e.g. 'fuck' also removes 'fuck off' and 'fuck you')."""
    word = (word or "").strip().lower()
    if not word:
        return []
    removed = []
    for entry, _pack, _lang in _filterbot_pack_entries(cfg):
        if entry == word or word in entry.split(" "):
            if entry not in removed:
                removed.append(entry)
    return removed


def filterbot_unfilter_apply(cfg, word) -> tuple:
    """Remove the previewed entries from matching and remember them
    under cfg['removed'][word] so refilter can restore exactly those.
    Returns (removed_entries,)."""
    word = (word or "").strip().lower()
    removed = filterbot_unfilter_preview(cfg, word)
    unfiltered = cfg.setdefault("unfiltered", [])
    if word and word not in [str(w).lower() for w in unfiltered]:
        unfiltered.append(word)
    cfg.setdefault("removed", {})[word] = removed
    return (removed,)


def filterbot_refilter(cfg, word) -> list:
    """Restore exactly the entries unfilter removed for `word`."""
    word = (word or "").strip().lower()
    removed = (cfg.get("removed") or {}).pop(word, None)
    if word in [str(w).lower() for w in (cfg.get("unfiltered") or [])]:
        cfg["unfiltered"] = [w for w in cfg["unfiltered"]
                             if str(w).lower() != word]
    return removed or []


STRIKE_ACTIONS = ["warn", "timeout_10m", "timeout_1h", "kick", "ban"]


def filterbot_strike_count(cfg, user_id) -> int:
    return int((cfg.get("strikes") or {}).get(str(user_id), 0))


def filterbot_strike_action(cfg, user_id, severe=False) -> str:
    """Record one more strike for the user and return the action for
    their new count: 1st warn, 2nd 10m timeout, 3rd 1h timeout, 4th
    kick, 5th+ ban. severe=True jumps straight to ban."""
    strikes = cfg.setdefault("strikes", {})
    key = str(user_id)
    strikes[key] = int(strikes.get(key, 0)) + 1
    if severe:
        return "ban"
    return STRIKE_ACTIONS[min(strikes[key], len(STRIKE_ACTIONS)) - 1]


def filterbot_add_language(cfg, name) -> tuple:
    """Enable one filterbot language. Returns (ok, message)."""
    key = automod_language_key(name)
    if key is None:
        return False, (f"Unknown language — pick one of: "
                       + ", ".join(label for label, _s, _p in AUTOMOD_LANGUAGES.values()) + ".")
    langs = cfg.get("languages")
    if not isinstance(langs, list):
        langs = list(AUTOMOD_LANGUAGES)
        cfg["languages"] = langs
    if key in langs:
        return False, f"{AUTOMOD_LANGUAGES[key][0]} is already on."
    langs.append(key)
    cfg["languages"] = langs
    return True, f"{AUTOMOD_LANGUAGES[key][0]} is on now."


def filterbot_remove_language(cfg, name) -> tuple:
    """Disable one filterbot language. The last one can't go — the
    language rules need at least one. The instant pack stays on
    regardless. Returns (ok, message)."""
    key = automod_language_key(name)
    if key is None:
        return False, (f"Unknown language — pick one of: "
                       + ", ".join(label for label, _s, _p in AUTOMOD_LANGUAGES.values()) + ".")
    langs = cfg.get("languages")
    if not isinstance(langs, list):
        langs = list(AUTOMOD_LANGUAGES)
        cfg["languages"] = langs
    if key not in langs:
        return False, f"{AUTOMOD_LANGUAGES[key][0]} is already off."
    if len(langs) == 1:
        return False, "Can't turn off the last language."
    langs.remove(key)
    cfg["languages"] = langs
    return True, f"{AUTOMOD_LANGUAGES[key][0]} is off now."


def filterbot_state(state: dict) -> dict:
    """Return state['filterbot'], migrating/merging defaults in place.
    Separate from Discord AutoMod (automod_state) — this is the
    in-bot filter. All 12 languages on by default."""
    cfg = state.get("filterbot")
    if not isinstance(cfg, dict):
        cfg = {}
        state["filterbot"] = cfg
    cfg.setdefault("enabled", True)
    langs = cfg.get("languages")
    if not isinstance(langs, list):
        langs = list(AUTOMOD_LANGUAGES)
    langs = [l for l in langs if l in AUTOMOD_LANGUAGES]
    if not langs:
        langs = list(AUTOMOD_LANGUAGES)
    cfg["languages"] = langs
    cfg.setdefault("dry_run", False)
    allow = cfg.get("allowlist")
    if not isinstance(allow, list):
        allow = []
    seen = []
    for word in allow:
        word = str(word).strip().lower()
        if word and word not in seen:
            seen.append(word)
    cfg["allowlist"] = seen[:AUTOMOD_ALLOWLIST_LIMIT]
    if not cfg.get("allow_seeded"):
        # First time this guild's filterbot state loads: seed the
        # default allowlist once. A word removed later stays removed.
        for word in AUTOMOD_DEFAULT_ALLOWLIST:
            if word not in cfg["allowlist"]:
                cfg["allowlist"].append(word)
        cfg["allow_seeded"] = True
    if not isinstance(cfg.get("unfiltered"), list):
        cfg["unfiltered"] = []
    if not isinstance(cfg.get("removed"), dict):
        cfg["removed"] = {}
    if not isinstance(cfg.get("strikes"), dict):
        cfg["strikes"] = {}
    if not isinstance(cfg.get("pending_unfilter"), dict):
        cfg["pending_unfilter"] = {}
    return cfg


# ----------------------------------------------------------- stripstaff -----
# Inactivity-based staff cleanup: staff who go quiet get a warning
# after inactive_days, then lose their staff roles after a further
# grace_days. Removed roles are saved so they can be restored.

def stripstaff_state(state: dict) -> dict:
    """Return state['stripstaff'], migrating/merging defaults in place."""
    cfg = state.get("stripstaff")
    if not isinstance(cfg, dict):
        cfg = {}
        state["stripstaff"] = cfg
    cfg.setdefault("enabled", True)
    cfg.setdefault("inactive_days", 30)
    cfg.setdefault("grace_days", 7)
    for key in ("staff_roles", "whitelist_roles", "whitelist_users"):
        vals = cfg.get(key)
        if not isinstance(vals, list):
            vals = []
        cfg[key] = [int(v) for v in vals]
    for key in ("activity", "warned", "saved_roles"):
        if not isinstance(cfg.get(key), dict):
            cfg[key] = {}
    return cfg


def record_activity(cfg, user_id, now) -> None:
    """Mark a user active now (ISO). Clears any pending warning —
    they're back."""
    now_dt = now if isinstance(now, datetime) else _parse_iso_timestamp(now)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    cfg.setdefault("activity", {})[str(user_id)] = now_dt.isoformat()
    warned = cfg.get("warned")
    if isinstance(warned, dict):
        warned.pop(str(user_id), None)


def last_activity(cfg, user_id):
    """ISO timestamp of the user's last tracked activity, or None."""
    return (cfg.get("activity") or {}).get(str(user_id))


def stripstaff_due(cfg, user_id, now) -> str:
    """'ok' | 'warn' | 'strip' for a user at `now`. Warn after
    inactive_days with no activity, strip after inactive_days +
    grace_days. Never-tracked users are 'ok' — no data, no action."""
    last = _parse_iso_timestamp(last_activity(cfg, user_id))
    if last is None:
        return "ok"
    now_dt = now if isinstance(now, datetime) else _parse_iso_timestamp(now)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    inactive = int(cfg.get("inactive_days", 30))
    grace = int(cfg.get("grace_days", 7))
    delta = now_dt - last
    if delta >= timedelta(days=inactive + grace):
        return "strip"
    if delta >= timedelta(days=inactive):
        return "warn"
    return "ok"


def stripstaff_should_warn(cfg, user_id, now) -> bool:
    """True when the user is due a warning and hasn't had one yet."""
    if stripstaff_due(cfg, user_id, now) != "warn":
        return False
    return str(user_id) not in (cfg.get("warned") or {})


def stripstaff_mark_warned(cfg, user_id, now) -> None:
    now_dt = now if isinstance(now, datetime) else _parse_iso_timestamp(now)
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)
    cfg.setdefault("warned", {})[str(user_id)] = now_dt.isoformat()


def stripstaff_roles_to_remove(member_role_ids, staff_roles, whitelist_role_ids) -> list:
    """Staff-tier roles the member has, minus whitelisted roles."""
    staff = {int(r) for r in (staff_roles or [])}
    wl = {int(r) for r in (whitelist_role_ids or [])}
    return [int(r) for r in (member_role_ids or [])
            if int(r) in staff and int(r) not in wl]


def default_state() -> dict:
    return {
        "icons": [],            # [{"name": str, "file": str}]
        "current_index": -1,    # index into icons, -1 = none set yet
        "running": False,
        "interval_minutes": 30,
        "mode": "order",
        "next_change": None,    # ISO timestamp or None
        "log_channel_id": None,
        # Auto-created log webhooks, like Bleed: {str(channel_id):
        # {"id": int, "token": str}} — created by 🪄 itself in the
        # log channel, never pasted in by the admin. The token is
        # never printed anywhere.
        "log_webhooks": {},
        # {str(channel_id): True} — channels where the "needs Manage
        # Webhooks" warning was already posted once.
        "log_webhook_warned": {},
        # Network (two linked servers, e.g. Fugazi + /room)
        "partner_id": None,          # other guild's ID, or None = not linked
        # Name of the partner server as last seen (from its invite, or
        # from the guild itself when 🪄 is in it). Lets the partner be
        # named in DMs / status / announces even before 🪄 joins it.
        "partner_name": None,
        "network_name": None,        # custom name, or None = auto ("A × B")
        "network_invite_on": True,   # /network invite on/off (default on) — welcome DMs include the partner invite line
        "network_message": None,     # custom network message, or None = default ("Join our partner server {partner} here: {invite}")
        # AutoMod (4 content rules + 1 member-profile rule, Block
        # Message / Block Interactions): all 12 languages on by
        # default, default allowlist seeded, no rules created yet.
        "automod": {
            "rule_ids": {key: None for key in AUTOMOD_RULES},
            "languages": list(AUTOMOD_LANGUAGES),  # enabled language keys
            "allowlist": list(AUTOMOD_DEFAULT_ALLOWLIST),  # words that never trigger the filter
            "allow_seeded": True,                 # default allowlist already applied
        },
        # Role guard: revert dangerous permission grants, log mass
        # role changes by one actor.
        "roleguard": {
            "enabled": True,
            "snapshot": {},           # {str(role_id): permission bitfield}
            "whitelist_roles": [],    # role ids exempt from the guard
            "whitelist_users": [],    # user ids exempt from the guard
            "mass_window_seconds": 60,
            "mass_threshold": 5,      # changes by one actor in the window
            "recent": [],             # recent role-change events
        },
        # In-bot word filter (separate from Discord AutoMod): delete +
        # strike, with its own languages / allowlist / unfilter state.
        "filterbot": {
            "enabled": True,
            "languages": list(AUTOMOD_LANGUAGES),
            "dry_run": False,         # on = log only, never delete/strike
            "allowlist": list(AUTOMOD_DEFAULT_ALLOWLIST),
            "allow_seeded": True,
            "unfiltered": [],         # words removed from matching
            "removed": {},            # {word: [entries removed for it]}
            "strikes": {},            # {str(user_id): count}
            "pending_unfilter": {},   # {word, at} awaiting confirm
        },
        # Inactivity staff cleanup: warn after inactive_days, strip
        # staff roles after inactive_days + grace_days (saved to restore).
        "stripstaff": {
            "enabled": True,
            "inactive_days": 30,
            "grace_days": 7,
            "staff_roles": [],        # staff-tier role ids
            "whitelist_roles": [],    # roles never stripped
            "whitelist_users": [],    # users never warned/stripped
            "activity": {},           # {str(user_id): ISO last activity}
            "warned": {},             # {str(user_id): ISO warning sent}
            "saved_roles": {},        # {str(user_id): [role ids removed]}
        },
        "announce_channel_id": None,  # where network posts go, or None
        # Custom join DMs
        "welcome_dm_enabled": False,  # default OFF — opt in with /welcome dm enable
        "welcome_dm_message": None,   # custom template, or None = default
        # Wait for onboarding roles: when True, the legacy welcome DM
        # is NOT sent on join — it waits until the member gains their
        # first non-@everyone role (onboarding). Default False = the
        # old instant-on-join behaviour, unchanged.
        "welcome_dm_wait_for_roles": False,
        # str(user_id) -> {"at": ISO, "joined_at": ISO|None} — members
        # waiting for their first role before the welcome DM sends.
        "welcome_dm_pending": {},
        # str(user_id) -> {"at": ISO} — legacy welcome DMs already
        # sent once. Separate from dm["sent"] (role-gated DMs): the
        # two systems are independent and may both send.
        "welcome_dm_sent": {},
        # Autoping: ping new members in a channel when they join
        # (off by default — /autoping set #channel turns it on)
        "autoping": default_autoping_state(),
        # Role-gated welcome DMs + mass-DM broadcasts (see default_dm_state)
        "dm": default_dm_state(),
    }


def state_path(guild_id: int) -> Path:
    return DATA_DIR / f"{guild_id}.json"


def load_state(guild_id: int) -> dict:
    """Load a guild's state from disk, or a fresh default if none exists."""
    path = state_path(guild_id)
    if not path.exists():
        return default_state()
    try:
        state = {**default_state(), **json.loads(path.read_text())}
        dm_state(state)  # deep-merge dm defaults (old files lack the key)
        return state
    except (json.JSONDecodeError, OSError):
        log.warning("Corrupt state file for guild %s, starting fresh", guild_id)
        return default_state()


def save_state(guild_id: int, state: dict) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    state_path(guild_id).write_text(json.dumps(state, indent=2))


def icon_path(guild_id: int, filename: str) -> Path:
    return ICONS_DIR / str(guild_id) / filename


def guild_has_animated_icon(guild: discord.Guild) -> bool:
    """Animated server icons need the ANIMATED_ICON guild perk (Boost Level 1+)."""
    return "ANIMATED_ICON" in guild.features


# ------------------------------------------------------------- the bot ------

intents = discord.Intents.default()
intents.members = True  # Server Members intent — needed for on_member_join
# (turn it on in the Developer Portal too, or joins never fire).
# Message Content intent is ON for the "," prefix commands in guilds.
intents.message_content = True
client = commands.Bot(command_prefix=",", intents=intents, help_command=None)
tree = client.tree


def _slash_authorized():
    """Per-command slash check (defense in depth - the tree's global
    interaction_check below already gates every / command)."""
    async def predicate(interaction: discord.Interaction):
        return is_authorized(interaction.user, interaction.guild)
    return app_commands.check(predicate)


async def _tree_interaction_check(interaction: discord.Interaction) -> bool:
    """Global slash gate: EVERY / command goes through here first.
    Unauthorized users are totally ignored — no denial embed, no DM,
    no followup, no log entry, in a server or in a DM. discord.py
    stays silent when this returns False."""
    return is_authorized(interaction.user, interaction.guild)


tree.interaction_check = _tree_interaction_check


async def _prefix_global_check(ctx: commands.Context) -> bool:
    """Global "," prefix gate: every prefix command goes through here.
    A False result raises CheckFailure, which on_command_error
    totally ignores for unauthorized users (no reply, no log, no
    delete of their message)."""
    return is_authorized(ctx.author, ctx.guild)


client.add_check(_prefix_global_check)


async def _prefix_reply(ctx: commands.Context, embed, view=None):
    """Prefix (`,`) replies are private: the reply embed goes to the
    invoker by DM, and the trigger message is deleted from the channel
    when the bot can. If the invoker's DMs are closed, fall back to a
    short channel reply that deletes itself after 10 seconds (never
    with a view attached). Returns "dm" or "channel".
    Unauthorized users are totally ignored: nothing is sent to them
    and their trigger message is NOT deleted — other users' messages
    are left alone entirely. Returns "silent" for them. Only an
    authorized invoker's trigger message is ever deleted."""
    if not is_authorized(ctx.author, ctx.guild):
        return "silent"
    try:
        await ctx.message.delete()
    except Exception:
        pass
    try:
        await ctx.author.send(embed=embed, view=view)
        return "dm"
    except discord.DiscordException:
        pass
    try:
        await ctx.send(embed=rnk_warning(
            "Couldn't DM you",
            "Your DMs are closed — open them and run the command again.",
            user=ctx.author), delete_after=10)
    except discord.DiscordException:
        pass
    return "channel"
icon = app_commands.Group(name="icon", description="Rotate your server icon automatically")


# ------------------------------------------------------------- embeds -----
# One shared style for every reply: sleek, minimal, luxury — and
# "super nice and invisible" on Discord dark mode. Every embed uses
# #2B2D31 (Discord's dark embed/channel background) as its colour, so
# the left colour bar blends in and is effectively invisible. There
# is NO bright bronze/green/red/amber bar anywhere. Success, error
# and warning are signalled only in the title text (e.g. "Saved" /
# "Error" / "Paused") and description, never in colour. The luxury
# look comes from clean titles, fields, thumbnails, footers and
# timestamps — not from a colour bar. The old constant names are kept
# for backwards compatibility; they all equal the invisible colour.
INVISIBLE = 0x2B2D31  # Discord dark background — seamless / invisible
BRONZE = INVISIBLE   # primary / info (was bronze, now invisible)
GREEN = INVISIBLE    # success — signalled by title text, not colour
AMBER = INVISIBLE    # warning — signalled by title text, not colour
RED = INVISIBLE      # error — signalled by title text, not colour
CHARCOAL = 0x2B2D31  # neutral / status (= invisible colour)


def rnk_embed(title: str, description: str = "", colour: int = INVISIBLE, *,
              user=None, fields=None, thumbnail: str = None,
              footer: str = None) -> discord.Embed:
    """Shared embed builder — every user-facing reply goes through this,
    so the style stays consistent in one place.

    title: clean, no emoji spam (prefer none). description: short.
    fields: list of (name, value, inline) tuples for structured info.
    user: the invoker — sets the footer '🪄 • Requested by {name}'
    and, where appropriate, their avatar as the thumbnail.
    footer: overrides the default footer (e.g. network / DM embeds).
    Every embed gets a UTC timestamp."""
    embed = discord.Embed(title=title, description=description or None,
                          colour=colour, timestamp=datetime.now(timezone.utc))
    for name, value, inline in (fields or []):
        embed.add_field(name=name, value=value, inline=inline)
    if footer is not None:
        embed.set_footer(text=footer)
    elif user is not None:
        name = getattr(user, "display_name", None) or getattr(user, "name", "you")
        embed.set_footer(text=f"🪄 • Requested by {name}")
    else:
        embed.set_footer(text="🪄")
    thumb = thumbnail
    if thumb is None and user is not None:
        try:
            avatar = getattr(user, "display_avatar", None)
            thumb = avatar.url if avatar is not None else None
        except Exception:
            thumb = None
    if thumb:
        embed.set_thumbnail(url=thumb)
    return embed


def rnk_success(title: str, description: str = "", *, user=None, fields=None,
                thumbnail: str = None) -> discord.Embed:
    return rnk_embed(title, description, GREEN, user=user, fields=fields,
                     thumbnail=thumbnail)


def rnk_error(title: str, description: str = "", *, user=None, fields=None) -> discord.Embed:
    return rnk_embed(title, description, RED, user=user, fields=fields)


def rnk_warning(title: str, description: str = "", *, user=None, fields=None) -> discord.Embed:
    return rnk_embed(title, description, AMBER, user=user, fields=fields)


def rnk_info(title: str, description: str = "", *, user=None, fields=None,
             thumbnail: str = None) -> discord.Embed:
    return rnk_embed(title, description, BRONZE, user=user, fields=fields,
                     thumbnail=thumbnail)


def rnk_status(title: str, description: str = "", *, user=None, fields=None) -> discord.Embed:
    return rnk_embed(title, description, CHARCOAL, user=user, fields=fields)


def build_announce_embed(network_name: str, message: str, from_server: str) -> discord.Embed:
    """The embed posted by /network announce: bronze, network name as
    title, the message as description, network footer. No user footer —
    this is a broadcast, not a reply to one person."""
    return rnk_embed(network_name, message, INVISIBLE,
                     footer=f"🪄 network • from {from_server}")


def build_welcome_dm_embed(server_name: str, rendered_text: str, partner_name,
                           server_icon_url: str = None, role_name: str = None,
                           footer: str = None, network_name: str = None) -> discord.Embed:
    """The join DM, as an embed: 'Welcome to {server}' title (with
    ' — {role}' appended for role-gated DMs), the rendered message
    as description, server icon as thumbnail.
    Invisible colour (#2B2D31) like every other embed.
    For role-gated DMs pass role_name and (optionally) footer: an
    explicit footer is a custom footer set via /dmfooter. With no
    custom footer, the footer is the network footer — the custom
    network name when one is set (network_name param), otherwise
    "🪄 • {server} [× {partner}]". There is no 'you're receiving
    this because...' explanation line."""
    if footer is None:
        if network_name:
            footer = f"🪄 • {network_name}"
        elif partner_name:
            footer = f"🪄 • {server_name} × {partner_name}"
        else:
            footer = f"🪄 • {server_name}"
    title = f"Welcome to {server_name}"
    if role_name:
        title += f" — {role_name}"
    return rnk_embed(title, rendered_text, INVISIBLE,
                     thumbnail=server_icon_url, footer=footer)


def _embed(title: str, description: str = "", colour: int = BRONZE) -> discord.Embed:
    """Backwards-compatible alias for the old helper — new code should
    use rnk_embed / rnk_success / rnk_error directly."""
    return rnk_embed(title, description, colour)


def _state(interaction: discord.Interaction) -> dict:
    return load_state(interaction.guild_id)


async def _apply_icon(guild: discord.Guild, state: dict, index: int) -> str:
    """Set the guild icon to icons[index]. Returns the icon name.
    Raises FileNotFoundError / discord.Forbidden / discord.HTTPException."""
    entry = state["icons"][index]
    data = icon_path(guild.id, entry["file"]).read_bytes()  # may raise FileNotFoundError
    await guild.edit(icon=data, reason="🪄 rotation")
    state["current_index"] = index
    save_state(guild.id, state)
    return entry["name"]


def _actor_text(actor) -> str | None:
    """'Name (<@id> • `id`)' for a log entry's By field, or None.
    Accepts a user/member object or a bare user ID."""
    if actor is None:
        return None
    uid = int(getattr(actor, "id", actor))
    name = getattr(actor, "display_name", None) or getattr(actor, "name", None)
    if name:
        return f"<@{uid}> ({name}) • `{uid}`"
    return f"<@{uid}> • `{uid}`"


async def _bot_avatar_bytes():
    """The bot's avatar as bytes for the log webhook, or None.
    Never raises (no avatar / not logged in yet in tests)."""
    try:
        user = getattr(client, "user", None)
        if user is None:
            return None
        avatar = getattr(user, "display_avatar", None)
        if avatar is None:
            return None
        return await avatar.read()
    except Exception:
        return None


async def _create_log_webhook(guild, state, channel):
    """Create 🪄's own webhook in this log channel (name '🪄',
    bot avatar if available) and store its id/token in state.
    Returns the webhook, or None if creation failed (usually the
    bot lacks Manage Webhooks in that channel). Never raises."""
    try:
        avatar = await _bot_avatar_bytes()
        webhook = await channel.create_webhook(
            name=LOG_WEBHOOK_NAME, avatar=avatar, reason="🪄 log webhook")
    except discord.DiscordException:
        return None
    except Exception:
        return None
    try:
        _log_webhooks(state)[str(channel.id)] = {
            "id": int(webhook.id), "token": str(webhook.token)}
        _log_webhook_warned(state).pop(str(channel.id), None)
        save_state(guild.id, state)
    except Exception:
        pass
    return webhook


async def _delete_log_webhook(guild, state, channel_id):
    """Delete the stored webhook for a channel (e.g. the log channel
    changed) and drop it from state. Best-effort, never raises.
    The caller saves state."""
    hooks = _log_webhooks(state)
    entry = hooks.pop(str(channel_id), None)
    _log_webhook_warned(state).pop(str(channel_id), None)
    if not entry:
        return
    try:
        webhook = discord.Webhook.partial(
            int(entry["id"]), str(entry["token"]), client=client)
        await webhook.delete()
    except Exception:
        pass


async def _send_via_log_webhook(guild, state, channel, embed) -> tuple[bool, str]:
    """Try to send one log embed through the channel's webhook.
    Returns (sent, reason): reason is 'sent', 'no_webhook' (creation
    failed — usually no Manage Webhooks permission) or 'failed'.
    A deleted webhook (404) is recreated once and retried. The
    webhook token is never logged or printed."""
    hooks = _log_webhooks(state)
    entry = hooks.get(str(channel.id))
    webhook = None
    if entry:
        try:
            webhook = discord.Webhook.partial(
                int(entry["id"]), str(entry["token"]), client=client)
        except Exception:
            webhook = None
    if webhook is not None:
        try:
            await webhook.send(embed=embed, silent=True)
            return True, "sent"
        except discord.NotFound:
            webhook = None  # deleted in Discord — recreate below
        except discord.DiscordException:
            return False, "failed"
        except Exception:
            return False, "failed"
    webhook = await _create_log_webhook(guild, state, channel)
    if webhook is None:
        return False, "no_webhook"
    try:
        await webhook.send(embed=embed, silent=True)
        return True, "sent"
    except discord.DiscordException:
        return False, "failed"
    except Exception:
        return False, "failed"


async def send_log(guild, state, title: str, description: str = "", *,
                   actor=None, channel_id=None, colour: int = INVISIBLE) -> str:
    """THE single log helper — every log event in 🪄 goes through
    here. Prefers the channel's auto-created webhook; falls back to
    a plain message in the log channel if there is no webhook yet
    (creation failed) or the webhook send failed. If webhook
    creation failed, the admin is told ONCE in the log channel that
    🪄 needs Manage Webhooks there. Returns 'webhook', 'channel'
    or 'none' (no log channel set / channel gone). Never raises.
    Log entries carry who (actor), what, which server (footer) and
    when (embed timestamp). Never log DM contents or webhook tokens.
    Every log message is sent silent (no notification) — webhook or
    plain channel message alike."""
    if guild is None or not channel_id:
        return "none"
    try:
        channel = guild.get_channel(channel_id)
    except Exception:
        return "none"
    if channel is None:
        return "none"
    fields = None
    actor_text = _actor_text(actor)
    if actor_text:
        fields = [("By", actor_text, False)]
    embed = rnk_embed(title, description, colour, fields=fields,
                      footer=f"🪄 • {getattr(guild, 'name', 'server')}")
    try:
        sent, reason = await _send_via_log_webhook(guild, state, channel, embed)
    except Exception:
        sent, reason = False, "failed"
    if sent:
        return "webhook"
    if reason == "no_webhook":
        warned = _log_webhook_warned(state)
        if not warned.get(str(channel_id)):
            warned[str(channel_id)] = True
            try:
                save_state(guild.id, state)
            except Exception:
                pass
            try:
                await channel.send(embed=rnk_warning(
                    "Webhook logging unavailable",
                    f"I couldn't create a webhook in {channel.mention} — give me the "
                    "**Manage Webhooks** permission there and I'll switch logs to a "
                    "webhook (like Bleed). Until then, logs keep posting here as "
                    "normal messages."), silent=True)
            except discord.DiscordException:
                pass
            except Exception:
                pass
    try:
        await channel.send(embed=embed, silent=True)
        return "channel"
    except discord.DiscordException:
        return "none"
    except Exception:
        return "none"


async def _log_change(guild: discord.Guild, state: dict, text: str, actor=None) -> None:
    """Icon-change log (rotation + /icon set): webhook first, plain
    channel message as fallback. Best-effort, never raises."""
    await send_log(guild, state, "Icon changed", text, actor=actor,
                   channel_id=state.get("log_channel_id"))


# ------------------------------------------------------------------ /icon --

@icon.command(name="add", description="Save an image to the icon rotation")
@app_commands.describe(image="PNG, JPG or GIF image (max 10 MB)",
                       name="Optional name for this icon")
@_slash_authorized()
async def icon_add(interaction: discord.Interaction, image: discord.Attachment, name: str = None):
    await interaction.response.defer(ephemeral=True)
    state = _state(interaction)
    if len(state["icons"]) >= MAX_ICONS_PER_GUILD:
        await interaction.followup.send(embed=rnk_error(
            "Icon limit reached",
            f"That's the max — {MAX_ICONS_PER_GUILD} icons per server. Remove one first.",
            user=interaction.user), ephemeral=True)
        return
    if image.size > MAX_ICON_BYTES:
        await interaction.followup.send(embed=rnk_error(
            "Image too large", "That image is over 10 MB.", user=interaction.user),
            ephemeral=True)
        return
    try:
        raw = await image.read()
        processed, ext = process_image(raw, image.filename)
        icon_name = safe_name(name or Path(image.filename).stem or "icon")
    except ValueError as e:
        await interaction.followup.send(embed=rnk_error(
            "Couldn't use that image", str(e), user=interaction.user), ephemeral=True)
        return
    if any(i["name"] == icon_name for i in state["icons"]):
        await interaction.followup.send(embed=rnk_error(
            "Name already used",
            f"There's already an icon called `{icon_name}`. Pick another name.",
            user=interaction.user), ephemeral=True)
        return
    folder = ICONS_DIR / str(interaction.guild_id)
    folder.mkdir(parents=True, exist_ok=True)
    filename = f"{icon_name}.{ext}"
    icon_path(interaction.guild_id, filename).write_bytes(processed)
    state["icons"].append({"name": icon_name, "file": filename})
    save_state(interaction.guild_id, state)

    fields = [("Icons saved", str(len(state["icons"])), True),
              ("Next step", "Use `/icon start` to begin rotating.", True)]
    if ext == "gif" and not guild_has_animated_icon(interaction.guild):
        fields.append(("Note", "This is a GIF, but your server doesn't have the "
                      "animated-icon perk yet (needs Boost Level 1). "
                      "It'll show as a still image until you boost.", False))
    await interaction.followup.send(embed=rnk_success(
        "Icon saved", f"`{icon_name}` is in the rotation.",
        user=interaction.user, fields=fields), ephemeral=True)
    await send_log(interaction.guild, state, "Icon added",
                   f"`{icon_name}` saved ({ext}). {len(state['icons'])} icon(s) saved.",
                   actor=interaction.user, channel_id=state.get("log_channel_id"))


@icon.command(name="list", description="Show all saved icons")
@_slash_authorized()
async def icon_list(interaction: discord.Interaction):
    state = _state(interaction)
    if not state["icons"]:
        await interaction.response.send_message(embed=rnk_error(
            "No icons saved", "No icons saved yet. Add one with `/icon add`.",
            user=interaction.user), ephemeral=True)
        return
    lines = []
    for i, entry in enumerate(state["icons"]):
        tags = []
        if i == state["current_index"]:
            tags.append("current")
        if state["running"] and i == next_index(state["current_index"], len(state["icons"]), state["mode"]):
            tags.append("next")
        lines.append(f"{i + 1}. `{entry['name']}`" + (f" — {', '.join(tags)}" if tags else ""))
    await interaction.response.send_message(embed=rnk_status(
        "Saved icons", "\n".join(lines), user=interaction.user,
        fields=[("Total", str(len(state["icons"])), True),
                ("Rotation", "on" if state["running"] else "off", True)]), ephemeral=True)


@icon.command(name="remove", description="Remove a saved icon")
@app_commands.describe(name="Name of the icon to remove")
@_slash_authorized()
async def icon_remove(interaction: discord.Interaction, name: str):
    state = _state(interaction)
    names = [i["name"] for i in state["icons"]]
    if name not in names:
        await interaction.response.send_message(embed=rnk_error(
            "Icon not found", f"No icon called `{name}`. See `/icon list`.",
            user=interaction.user), ephemeral=True)
        return
    idx = names.index(name)
    entry = state["icons"].pop(idx)
    try:
        icon_path(interaction.guild_id, entry["file"]).unlink(missing_ok=True)
    except OSError:
        pass
    if state["current_index"] == idx:
        state["current_index"] = -1
    elif state["current_index"] > idx:
        state["current_index"] -= 1
    if not state["icons"]:
        state["running"] = False
        state["next_change"] = None
    save_state(interaction.guild_id, state)
    await interaction.response.send_message(embed=rnk_success(
        "Icon removed", f"`{name}` is gone. {len(state['icons'])} icon(s) left.",
        user=interaction.user), ephemeral=True)
    await send_log(interaction.guild, state, "Icon removed",
                   f"`{name}` removed. {len(state['icons'])} icon(s) left.",
                   actor=interaction.user, channel_id=state.get("log_channel_id"))


@icon.command(name="set", description="Change the server icon right now")
@app_commands.describe(name="Name of the icon to use now")
@_slash_authorized()
async def icon_set(interaction: discord.Interaction, name: str):
    await interaction.response.defer(ephemeral=True)
    state = _state(interaction)
    names = [i["name"] for i in state["icons"]]
    if name not in names:
        await interaction.followup.send(embed=rnk_error(
            "Icon not found", f"No icon called `{name}`. See `/icon list`.",
            user=interaction.user), ephemeral=True)
        return
    try:
        await _apply_icon(interaction.guild, state, names.index(name))
    except FileNotFoundError:
        await interaction.followup.send(embed=rnk_error(
            "Icon file missing",
            f"The file for `{name}` is missing — re-add it with `/icon add`.",
            user=interaction.user), ephemeral=True)
        await send_log(interaction.guild, state, "Icon change failed",
                       f"File for `{name}` is missing.", actor=interaction.user,
                       channel_id=state.get("log_channel_id"))
        return
    except discord.Forbidden:
        await interaction.followup.send(embed=rnk_error(
            "Missing permission",
            "I can't change the icon — give me the **Manage Server** permission.",
            user=interaction.user), ephemeral=True)
        await send_log(interaction.guild, state, "Icon change failed",
                       "Missing Manage Server permission.", actor=interaction.user,
                       channel_id=state.get("log_channel_id"))
        return
    except discord.HTTPException as e:
        await interaction.followup.send(embed=rnk_error(
            "Discord blocked that change", f"{e} — try again in a few minutes.",
            user=interaction.user), ephemeral=True)
        await send_log(interaction.guild, state, "Icon change failed",
                       f"Discord blocked the change ({e}).", actor=interaction.user,
                       channel_id=state.get("log_channel_id"))
        return
    await _log_change(interaction.guild, state,
                      f"Server icon changed to `{name}`.", actor=interaction.user)
    await interaction.followup.send(embed=rnk_success(
        "Icon changed", f"Server icon is now `{name}`.",
        user=interaction.user), ephemeral=True)


@icon.command(name="start", description="Start rotating the icon every X minutes")
@app_commands.describe(minutes=f"Minutes between changes ({MIN_INTERVAL}–{MAX_INTERVAL})",
                       mode="order = 1,2,3… / random = shuffle, never repeats")
@_slash_authorized()
async def icon_start(interaction: discord.Interaction, minutes: int,
                     mode: str = "order"):
    try:
        minutes = validate_interval(minutes)
        mode = validate_mode(mode)
    except ValueError as e:
        await interaction.response.send_message(embed=rnk_error(
            "Invalid setting", str(e), user=interaction.user), ephemeral=True)
        return
    state = _state(interaction)
    if len(state["icons"]) < 2:
        await interaction.response.send_message(embed=rnk_error(
            "Need more icons",
            "Add at least 2 icons first with `/icon add` — rotating 1 icon does nothing.",
            user=interaction.user), ephemeral=True)
        return
    state["running"] = True
    state["interval_minutes"] = minutes
    state["mode"] = mode
    state["next_change"] = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()
    save_state(interaction.guild_id, state)
    await interaction.response.send_message(embed=rnk_success(
        "Rotation started", f"Rotating every **{minutes} minutes**.",
        user=interaction.user,
        fields=[("Mode", mode, True),
                ("Next change", f"<t:{int(datetime.fromisoformat(state['next_change']).timestamp())}:R>", True),
                ("Icons", str(len(state["icons"])), True)]), ephemeral=True)
    await send_log(interaction.guild, state, "Rotation started",
                   f"Rotating every {minutes} minutes, mode **{mode}**.",
                   actor=interaction.user, channel_id=state.get("log_channel_id"))


@icon.command(name="interval", description="Change the rotation interval while running")
@app_commands.describe(minutes=f"New interval in minutes ({MIN_INTERVAL}–{MAX_INTERVAL})")
@_slash_authorized()
async def icon_interval(interaction: discord.Interaction, minutes: int):
    try:
        minutes = validate_interval(minutes)
    except ValueError as e:
        await interaction.response.send_message(embed=rnk_error(
            "Invalid interval", str(e), user=interaction.user), ephemeral=True)
        return
    state = _state(interaction)
    state["interval_minutes"] = minutes
    if state["running"]:
        state["next_change"] = (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()
    save_state(interaction.guild_id, state)
    await interaction.response.send_message(embed=rnk_success(
        "Interval updated", f"Interval is now **{minutes} minutes**.",
        user=interaction.user), ephemeral=True)
    await send_log(interaction.guild, state, "Interval updated",
                   f"Rotation interval is now {minutes} minutes.",
                   actor=interaction.user, channel_id=state.get("log_channel_id"))


@icon.command(name="mode", description="Change rotation mode: order or random")
@app_commands.describe(mode="order = 1,2,3… / random = shuffle, never repeats")
@_slash_authorized()
async def icon_mode(interaction: discord.Interaction, mode: str):
    try:
        mode = validate_mode(mode)
    except ValueError as e:
        await interaction.response.send_message(embed=rnk_error(
            "Invalid mode", str(e), user=interaction.user), ephemeral=True)
        return
    state = _state(interaction)
    state["mode"] = mode
    save_state(interaction.guild_id, state)
    await interaction.response.send_message(embed=rnk_success(
        "Mode updated", f"Rotation mode is now **{mode}**.",
        user=interaction.user), ephemeral=True)
    await send_log(interaction.guild, state, "Mode updated",
                   f"Rotation mode is now **{mode}**.",
                   actor=interaction.user, channel_id=state.get("log_channel_id"))


@icon.command(name="stop", description="Stop rotating the icon")
@_slash_authorized()
async def icon_stop(interaction: discord.Interaction):
    state = _state(interaction)
    state["running"] = False
    state["next_change"] = None
    save_state(interaction.guild_id, state)
    await interaction.response.send_message(embed=rnk_info(
        "Rotation stopped", "Your icons are still saved.",
        user=interaction.user), ephemeral=True)
    await send_log(interaction.guild, state, "Rotation stopped",
                   "Icon rotation stopped. Icons are still saved.",
                   actor=interaction.user, channel_id=state.get("log_channel_id"))


@icon.command(name="status", description="Show rotation status")
@_slash_authorized()
async def icon_status(interaction: discord.Interaction):
    state = _state(interaction)
    current = "none yet"
    if 0 <= state["current_index"] < len(state["icons"]):
        current = f"`{state['icons'][state['current_index']]['name']}`"
    nxt = "—"
    if state["running"] and state["next_change"]:
        ts = int(datetime.fromisoformat(state["next_change"]).timestamp())
        nxt = f"<t:{ts}:R>"
    await interaction.response.send_message(embed=rnk_status(
        "🪄 status", "",
        user=interaction.user,
        fields=[("Rotation", "on" if state["running"] else "off", True),
                ("Interval", f"{state['interval_minutes']} minutes", True),
                ("Mode", state["mode"], True),
                ("Icons saved", str(len(state["icons"])), True),
                ("Current icon", current, True),
                ("Next change", nxt, True)]), ephemeral=True)


@icon.command(name="logchannel", description="Set a channel for icon-change notes (or turn it off)")
@app_commands.describe(channel="Channel to post in — leave empty to turn logging off")
@_slash_authorized()
async def icon_logchannel(interaction: discord.Interaction, channel: discord.TextChannel = None):
    state = _state(interaction)
    old_id = state.get("log_channel_id")
    new_id = channel.id if channel else None
    if old_id and old_id != new_id:
        # Old channel's webhook is orphaned — delete it.
        await _delete_log_webhook(interaction.guild, state, old_id)
    state["log_channel_id"] = new_id
    save_state(interaction.guild_id, state)
    if channel:
        # send_log creates 🪄's own webhook in the new channel on
        # the spot (like Bleed), or falls back to plain messages.
        result = await send_log(interaction.guild, state, "Log channel set",
                                f"Icon logs will go to {channel.mention}.",
                                actor=interaction.user, channel_id=new_id)
        if result == "webhook":
            note = "Webhook logging is active — 🪄 made its own webhook in that channel."
        elif result == "channel":
            note = ("Posting as normal messages — 🪄 needs the Manage Webhooks "
                    "permission in that channel for webhook logging.")
        else:
            note = "I couldn't post there — check I can send messages in that channel."
        await interaction.response.send_message(embed=rnk_success(
            "Log channel set", f"I'll post icon changes in {channel.mention}. {note}",
            user=interaction.user), ephemeral=True)
    else:
        await interaction.response.send_message(embed=rnk_info(
            "Logging off", "Icon-change logging is off (quiet mode).",
            user=interaction.user), ephemeral=True)


def build_help_embed(user):
    """One short cheat-sheet, used by both `/icon help` and `,help`.
    Six fields — icons first, everything else merged down."""
    return rnk_info(
        "🪄 — how to use it",
        "Rotates your server icon, links two servers, and DMs new members. "
        "Only the bot owner and the server owner can use 🪄.",
        user=user,
        fields=[("Icons", "`/icon add` — upload an image (PNG/JPG/GIF, max 10 MB)\n"
                 "Add at least 2, then `/icon start 30` — rotates every 30 minutes\n"
                 "`/icon interval 15` • `/icon mode random` • `/icon stop` • `/icon status`\n"
                 "Animated GIF icons need Boost Level 1.", False),
                ("Network", "`/network link <invite link>` links two servers\n"
                 "`/network setup` — invite toggle, message, link in one panel\n"
                 "`/network announce <message>` posts in both", False),
                ("Welcome DMs", "`/dmsetup` — pick roles, templates, timeout\n"
                 "`/welcome dm set <message>` then `/welcome dm enable`\n"
                 "`/welcome dm wait on` — hold the DM until they pick a role\n"
                 "`/autoping panel` — setup panel • `/autoping simulate` — test ping\n"
                 "`/autoping channels list` — up to 2 channels", False),
                ("Mass DMs", "`/dmall <message>` or `/dmrole @role <message>`\n"
                 "Confirm first — the other owner approves in DM (Elijah bypasses)", False),
                ("Logs", "`/logwebhook status` — logs go through 🪄's own webhook\n"
                 "Set a log channel with `/icon logchannel #channel`", False),
                ("AutoMod", "`/automod setup` — 4 🪄 filter rules + a profile rule, 12 languages\n"
                 "`/filter allow <word>` — let a word past the filter", False)])


@icon.command(name="help", description="How to use 🪄")
@_slash_authorized()
async def icon_help(interaction: discord.Interaction):
    await interaction.response.send_message(embed=build_help_embed(interaction.user), ephemeral=True)


tree.add_command(icon)

# ---------------------------------------------------------- log webhook ----
# No URL to paste: 🪄 creates its own webhook in the log channel
# (like Bleed) the first time it logs there. /logwebhook only shows
# status, tests it, or forces a fresh one.

logwebhook_group = app_commands.Group(
    name="logwebhook", description="Webhook logging — 🪄 makes its own webhook in the log channel")


def _logwebhook_status_lines(guild, state) -> list:
    """Status lines for /logwebhook status (slash + prefix)."""
    dm_channel = _dm_log_channel_id(state)
    icon_channel = state.get("log_channel_id")
    channel_id = dm_channel or icon_channel
    lines = []
    if icon_channel:
        ch = guild.get_channel(icon_channel) if guild else None
        lines.append(f"Icon log channel: {ch.mention if ch else f'<#{icon_channel}>'} — "
                     f"{describe_log_webhook(state, icon_channel)}")
    else:
        lines.append("Icon log channel: not set")
    if dm_channel and dm_channel != icon_channel:
        ch = guild.get_channel(dm_channel) if guild else None
        lines.append(f"DM log channel: {ch.mention if ch else f'<#{dm_channel}>'} — "
                     f"{describe_log_webhook(state, dm_channel)}")
    if not channel_id:
        lines.append("Set a log channel first — `/icon logchannel #channel` "
                     "or /dmsetup → 3) Settings — and 🪄 makes its webhook automatically.")
    else:
        lines.append("No URL to paste: 🪄 creates the webhook itself. "
                     "If it disappears in Discord, 🪄 recreates it on the next log.")
    return lines


@logwebhook_group.command(name="status", description="Show whether webhook logging is active in the log channel")
@_slash_authorized()
async def logwebhook_status_slash(interaction: discord.Interaction):
    state = load_state(interaction.guild_id)
    await interaction.response.send_message(embed=rnk_status(
        "Log webhook", "\n".join(_logwebhook_status_lines(interaction.guild, state)),
        user=interaction.user), ephemeral=True)


@logwebhook_group.command(name="test", description="Send one test log through the auto-created webhook")
@_slash_authorized()
async def logwebhook_test_slash(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    state = load_state(interaction.guild_id)
    channel_id = _dm_log_channel_id(state) or state.get("log_channel_id")
    if not channel_id:
        await interaction.followup.send(embed=rnk_error(
            "No log channel",
            "Set a log channel first — `/icon logchannel #channel` or /dmsetup → 3) Settings — "
            "then 🪄 makes its webhook automatically.",
            user=interaction.user), ephemeral=True)
        return
    result = await send_log(interaction.guild, state, "Log webhook test",
                            "This is a test log — if you can see it, logging works.",
                            actor=interaction.user, channel_id=channel_id)
    if result == "webhook":
        await interaction.followup.send(embed=rnk_success(
            "Test sent via webhook",
            "The test log went through 🪄's own webhook in the log channel.",
            user=interaction.user), ephemeral=True)
    elif result == "channel":
        await interaction.followup.send(embed=rnk_warning(
            "Test posted as a normal message",
            "The webhook isn't available — 🪄 needs the **Manage Webhooks** "
            "permission in the log channel. The test still posted as a plain message.",
            user=interaction.user), ephemeral=True)
    else:
        await interaction.followup.send(embed=rnk_error(
            "Test failed",
            "I couldn't post in the log channel — check I can send messages there.",
            user=interaction.user), ephemeral=True)


@logwebhook_group.command(name="refresh", description="Delete 🪄's log webhook and make a fresh one")
@_slash_authorized()
async def logwebhook_refresh_slash(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    state = load_state(interaction.guild_id)
    channel_id = _dm_log_channel_id(state) or state.get("log_channel_id")
    if not channel_id:
        await interaction.followup.send(embed=rnk_error(
            "No log channel",
            "Set a log channel first — `/icon logchannel #channel` or /dmsetup → 3) Settings.",
            user=interaction.user), ephemeral=True)
        return
    await _delete_log_webhook(interaction.guild, state, channel_id)
    save_state(interaction.guild_id, state)
    result = await send_log(interaction.guild, state, "Log webhook refreshed",
                            "🪄's log webhook was recreated.",
                            actor=interaction.user, channel_id=channel_id)
    if result == "webhook":
        await interaction.followup.send(embed=rnk_success(
            "Webhook refreshed", "A fresh webhook was created and the test log went through it.",
            user=interaction.user), ephemeral=True)
    elif result == "channel":
        await interaction.followup.send(embed=rnk_warning(
            "Refresh posted as a normal message",
            "I couldn't create a webhook — 🪄 needs the **Manage Webhooks** "
            "permission in the log channel.",
            user=interaction.user), ephemeral=True)
    else:
        await interaction.followup.send(embed=rnk_error(
            "Refresh failed",
            "I couldn't post in the log channel — check I can send messages there.",
            user=interaction.user), ephemeral=True)


tree.add_command(logwebhook_group)


# (Prefix versions — ,logwebhook status/test/refresh — live with the other
# prefix groups further down, after _prefix_dm_admin is defined.)

# -------------------------------------------------------------- network -----

network = app_commands.Group(name="network", description="Link two servers into a network")
welcome = app_commands.Group(name="welcome", description="Custom welcome DMs for new members")
welcome_dm = app_commands.Group(name="dm", description="Custom DM sent to new members when they join")


def _partner_guild(state: dict):
    """The linked partner guild object, or None if not linked / not visible."""
    partner_id = state.get("partner_id")
    if not partner_id:
        return None
    return client.get_guild(partner_id)


def _partner_name(state: dict):
    """Partner server's name: the live guild name when 🪄 is in it,
    otherwise the name stored at link time (from the invite). That
    stored name is what lets welcome DMs and /network status name
    the partner before 🪄 has joined it."""
    guild = _partner_guild(state)
    if guild:
        return guild.name
    return state.get("partner_name") or None


def _partner_display(state: dict):
    """Partner name for messages, or a server-ID fallback when the
    name was never learned (linked by bare server ID)."""
    name = _partner_name(state)
    if name:
        return name
    partner_id = state.get("partner_id")
    return f"server `{partner_id}`" if partner_id else "the partner server"


def _network_name(state: dict, this_name: str) -> str:
    return network_display_name(state.get("network_name"), this_name, _partner_name(state))


DEFAULT_NETWORK_MESSAGE = "Join our partner server {partner} here: {invite}"
NETWORK_MESSAGE_MAX_CHARS = 500


def network_invite_enabled(state: dict) -> bool:
    """True unless the partner invite was turned off with /network
    invite off. Old state files lack the key — they default to on,
    which is the behaviour those servers already had."""
    return bool((state or {}).get("network_invite_on", True))


def render_network_message(state: dict, partner_name, server_name,
                           user_mention, invite_url):
    """The partner-invite line appended to welcome DMs. Returns None
    when the invite is off, nothing is linked, or no invite could be
    made — the DM just has no partner line then. Placeholders:
    {partner} {server} {user} {invite}."""
    if not network_invite_enabled(state) or not partner_name or not invite_url:
        return None
    template = (state or {}).get("network_message") or DEFAULT_NETWORK_MESSAGE
    line = (str(template)
            .replace("{partner}", partner_name)
            .replace("{server}", server_name or "")
            .replace("{user}", str(user_mention or ""))
            .replace("{invite}", invite_url))
    return line.strip() or None


def _welcome_network_name(state: dict, guild_name: str) -> str:
    """Footer name for welcome DMs. With the partner invite on, it's
    the network name (custom, or 'A × B'). With it off, the footer
    falls back to just the custom network name / server name — no
    partner mention."""
    if network_invite_enabled(state):
        return _network_name(state, guild_name)
    return (state or {}).get("network_name") or guild_name


def network_setup_lines(guild, state: dict) -> list:
    """3 short status lines for /network status and /network setup:
    partner, invite on/off, and the network message (or default)."""
    partner = _partner_display(state) if state.get("partner_id") else None
    lines = [f"Partner: **{partner}**" if partner
             else "Partner: not linked — use `/network link` with an invite link or server ID."]
    if network_invite_enabled(state):
        lines.append("Partner invite: **on** — welcome DMs include the partner invite line.")
    else:
        lines.append("Partner invite: **off** — welcome DMs don't mention the partner.")
    custom = (state or {}).get("network_message")
    if custom:
        shown = custom if len(custom) <= 80 else custom[:77] + "…"
        lines.append(f"Network message: {shown}")
    else:
        lines.append(f"Network message: default — {DEFAULT_NETWORK_MESSAGE}")
    return lines


def _first_sendable_text_channel(guild: discord.Guild):
    """First text channel the bot can send messages in, or None."""
    me = guild.me
    for ch in guild.text_channels:
        try:
            if ch.permissions_for(me).send_messages:
                return ch
        except discord.DiscordException:
            continue
    return None


def _network_target_channel(partner_guild: discord.Guild, partner_state: dict):
    """Where a network post goes in the partner server: its announce
    channel if set (and usable), else its system channel, else the
    first text channel the bot can send in. Returns None if nowhere."""
    channel_id = partner_state.get("announce_channel_id")
    if channel_id:
        ch = partner_guild.get_channel(channel_id)
        if isinstance(ch, discord.TextChannel):
            try:
                if ch.permissions_for(partner_guild.me).send_messages:
                    return ch
            except discord.DiscordException:
                pass
    system = partner_guild.system_channel
    if system is not None:
        try:
            if system.permissions_for(partner_guild.me).send_messages:
                return system
        except discord.DiscordException:
            pass
    return _first_sendable_text_channel(partner_guild)


async def _make_partner_invite(partner_guild: discord.Guild):
    """Create a fresh 7-day, unlimited-use invite to the partner server,
    or return None if the bot can't (no permission, no usable channel).
    Never raises."""
    candidates = []
    if partner_guild.system_channel is not None:
        candidates.append(partner_guild.system_channel)
    candidates.extend(ch for ch in partner_guild.text_channels if ch not in candidates)
    me = partner_guild.me
    for ch in candidates:
        try:
            if not ch.permissions_for(me).create_instant_invite:
                continue
        except discord.DiscordException:
            continue
        try:
            invite = await ch.create_invite(max_age=INVITE_MAX_AGE, max_uses=0,
                                            reason="🪄 network welcome")
            return invite.url
        except discord.DiscordException:
            continue
        except Exception:
            continue
    return None


async def _apply_network_link(guild, user, target):
    """Link `guild` to a partner (invite link or server ID). Saves the
    link both ways and logs it. Used by /network link and by the
    /network setup panel, so both do exactly the same thing.
    Returns (ok, display_name, in_server): on failure ok is False
    and display_name is the error text. 🪄 does NOT have to be in the
    partner server to link it — the link is stored either way."""
    try:
        partner_id, partner_name = await resolve_network_target_info(
            target, guild.id)
    except ValueError as e:
        return False, str(e), False
    partner_guild = client.get_guild(partner_id)
    if partner_guild is not None:
        partner_name = partner_guild.name
    state = load_state(guild.id)
    old_partner_id = state.get("partner_id")
    if old_partner_id and old_partner_id != partner_id:
        # Clear the old partner's reciprocal link so it doesn't point here anymore.
        old_state = load_state(old_partner_id)
        if old_state.get("partner_id") == guild.id:
            old_state["partner_id"] = None
            old_state["partner_name"] = None
            save_state(old_partner_id, old_state)
    state["partner_id"] = partner_id
    state["partner_name"] = partner_name
    save_state(guild.id, state)
    # Reciprocal link, so joins in either server mention the partner.
    # Written even when 🪄 isn't in the partner yet, so the link is
    # already in place and just starts working when 🪄 joins it —
    # no re-link needed.
    partner_state = load_state(partner_id)
    partner_state["partner_id"] = guild.id
    partner_state["partner_name"] = guild.name
    save_state(partner_id, partner_state)
    display_name = partner_name or f"server `{partner_id}`"
    await send_log(guild, state, "Servers linked",
                   f"Linked to **{display_name}**.", actor=user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    if partner_guild is not None:
        await send_log(partner_guild, partner_state, "Servers linked",
                       f"Linked to **{guild.name}**.", actor=user,
                       channel_id=_dm_log_channel_id(partner_state) or partner_state.get("log_channel_id"))
    return True, display_name, partner_guild is not None


async def _apply_network_unlink(guild, user):
    """Remove the link, both ways, and log it. Used by /network
    unlink and by the /network setup panel. Returns (ok, partner
    display name): ok is False when nothing was linked."""
    state = load_state(guild.id)
    partner_id = state.get("partner_id")
    if not partner_id:
        return False, None
    partner_guild = _partner_guild(state)
    partner_name = _partner_display(state)
    state["partner_id"] = None
    state["partner_name"] = None
    save_state(guild.id, state)
    partner_state = load_state(partner_id)
    if partner_state.get("partner_id") == guild.id:
        partner_state["partner_id"] = None
        partner_state["partner_name"] = None
        save_state(partner_id, partner_state)
    await send_log(guild, state, "Servers unlinked",
                   f"Unlinked from **{partner_name}**.", actor=user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await send_log(partner_guild, partner_state, "Servers unlinked",
                   f"Unlinked from **{guild.name}**.", actor=user,
                   channel_id=_dm_log_channel_id(partner_state) or partner_state.get("log_channel_id"))
    return True, partner_name


@network.command(name="link", description="Link this server to a partner server")
@app_commands.describe(target="Invite link to the other server (e.g. https://discord.gg/room) or its server ID")
@_slash_authorized()
async def network_link(interaction: discord.Interaction, target: str):
    ok, display_name, in_server = await _apply_network_link(
        interaction.guild, interaction.user, target)
    if not ok:
        await interaction.response.send_message(embed=rnk_error(
            "Can't link that server", display_name, user=interaction.user), ephemeral=True)
        return
    state = _state(interaction)
    fields = [("Servers", f"`{interaction.guild.name}` ↔ `{display_name}`", False)]
    if not in_server:
        fields.append(("Not in that server yet",
                       f"I'm not in **{display_name}** yet — invite 🪄 there and network "
                       "announces will start posting there too. No need to re-link: "
                       "the link is already saved. Welcome DMs already mention "
                       "the partner by name.",
                       False))
    else:
        fields.append(("Next step", "Use `/network channel` in each server to pick where network posts go.", False))
    await interaction.response.send_message(embed=rnk_success(
        "Servers linked",
        f"Network is now **{_network_name(state, interaction.guild.name)}**.",
        user=interaction.user,
        fields=fields),
        ephemeral=True)


@network.command(name="unlink", description="Remove the link to the partner server")
@_slash_authorized()
async def network_unlink(interaction: discord.Interaction):
    ok, partner_name = await _apply_network_unlink(interaction.guild, interaction.user)
    if not ok:
        await interaction.response.send_message(embed=rnk_error(
            "Not linked", "This server isn't linked to anything.",
            user=interaction.user), ephemeral=True)
        return
    await interaction.response.send_message(embed=rnk_info(
        "Unlinked", f"Unlinked from **{partner_name}**. Join DMs will stop mentioning a partner.",
        user=interaction.user), ephemeral=True)


@network.command(name="status", description="Show the linked partner and network name")
@_slash_authorized()
async def network_status(interaction: discord.Interaction):
    state = _state(interaction)
    partner_guild = _partner_guild(state)
    if state.get("partner_id") and partner_guild is None:
        partner_line = (f"**{_partner_display(state)}** (ID `{state['partner_id']}`) — linked, "
                        "but I'm not in that server yet. Invite 🪄 there and announces "
                        "will start posting there too — no need to re-link.")
    elif partner_guild:
        partner_line = f"**{partner_guild.name}** (ID `{partner_guild.id}`)"
    else:
        partner_line = "Not linked — use `/network link` with an invite link or server ID."
    announce_id = state.get("announce_channel_id")
    announce_ch = interaction.guild.get_channel(announce_id) if announce_id else None
    announce_line = announce_ch.mention if announce_ch else "Not set (posts go to the channel you run the command in)"
    custom_msg = state.get("network_message")
    await interaction.response.send_message(embed=rnk_status(
        _network_name(state, interaction.guild.name), "",
        user=interaction.user,
        fields=[("Network", _network_name(state, interaction.guild.name), True),
                ("Partner", partner_line, True),
                ("Partner invite", "on — welcome DMs include the partner invite line." if network_invite_enabled(state)
                 else "off — welcome DMs don't mention the partner.", True),
                ("Network message", custom_msg or f"Default: {DEFAULT_NETWORK_MESSAGE}", False),
                ("Announce channel", announce_line, False)]), ephemeral=True)


@network.command(name="name", description='Set a custom network name, or "clear" to reset it')
@app_commands.describe(name='Custom name, or the word "clear" to go back to the default')
@_slash_authorized()
async def network_name_cmd(interaction: discord.Interaction, name: str):
    state = _state(interaction)
    if name.strip().lower() == "clear":
        state["network_name"] = None
        save_state(interaction.guild_id, state)
        await send_log(interaction.guild, state, "Network name reset",
                       "Network name is back to the default.", actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
        await interaction.response.send_message(embed=rnk_success(
            "Network name reset",
            f"Back to the default: **{_network_name(state, interaction.guild.name)}**.",
            user=interaction.user), ephemeral=True)
        return
    if len(name.strip()) > 100:
        await interaction.response.send_message(embed=rnk_error(
            "Name too long", "Keep the network name under 100 characters.",
            user=interaction.user), ephemeral=True)
        return
    state["network_name"] = name.strip()
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "Network name updated",
                   f"Network name is now **{state['network_name']}**.", actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_success(
        "Network name updated", f"Network name is now **{state['network_name']}**.",
        user=interaction.user), ephemeral=True)


@network.command(name="channel", description="Set the channel for network posts (no channel = clear it)")
@app_commands.describe(channel="Channel network posts go to — leave empty to clear it")
@_slash_authorized()
async def network_channel(interaction: discord.Interaction, channel: discord.TextChannel = None):
    state = _state(interaction)
    state["announce_channel_id"] = channel.id if channel else None
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state,
                   "Announce channel set" if channel else "Announce channel cleared",
                   f"Network posts will go to {channel.mention} in this server." if channel
                   else "Network posts will go to the channel the announce command runs in.",
                   actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    if channel:
        await interaction.response.send_message(embed=rnk_success(
            "Announce channel set",
            f"Network posts will go to {channel.mention} in this server.",
            user=interaction.user), ephemeral=True)
    else:
        await interaction.response.send_message(embed=rnk_info(
            "Announce channel cleared",
            "Network posts will go to the channel you run `/network announce` in.",
            user=interaction.user), ephemeral=True)


@network.command(name="invite", description="Turn the partner invite in welcome DMs on or off")
@app_commands.describe(mode="on = welcome DMs include the partner invite line; off = they don't")
@app_commands.choices(mode=[app_commands.Choice(name="on", value="on"), app_commands.Choice(name="off", value="off")])
@_slash_authorized()
async def network_invite(interaction: discord.Interaction, mode: str):
    state = _state(interaction)
    state["network_invite_on"] = (mode == "on")
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "Partner invite " + mode,
                   "Welcome DMs include the partner invite line." if mode == "on"
                   else "Welcome DMs don't mention the partner.",
                   actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_success(
        "Partner invite " + mode,
        "Welcome DMs include the partner invite line." if mode == "on"
        else "Welcome DMs don't mention the partner. The footer falls back to just the network / server name.",
        user=interaction.user), ephemeral=True)


@network.command(name="message", description='Set the network message in welcome DMs, or "clear" to reset it')
@app_commands.describe(text='The line under the welcome DM — {partner} {server} {user} {invite}, or "clear"')
@_slash_authorized()
async def network_message_cmd(interaction: discord.Interaction, text: str):
    state = _state(interaction)
    if text.strip().lower() == "clear":
        state["network_message"] = None
        save_state(interaction.guild_id, state)
        await send_log(interaction.guild, state, "Network message reset",
                       "Network message is back to the default.", actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
        await interaction.response.send_message(embed=rnk_success(
            "Network message reset",
            f"Back to the default: {DEFAULT_NETWORK_MESSAGE}",
            user=interaction.user), ephemeral=True)
        return
    if len(text.strip()) > NETWORK_MESSAGE_MAX_CHARS:
        await interaction.response.send_message(embed=rnk_error(
            "Message too long", f"Keep the network message under {NETWORK_MESSAGE_MAX_CHARS} characters.",
            user=interaction.user), ephemeral=True)
        return
    state["network_message"] = text.strip()
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "Network message updated",
                   f"Network message is now: {state['network_message']}", actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_success(
        "Network message updated", state["network_message"],
        user=interaction.user), ephemeral=True)


def build_network_setup_embed(guild, state: dict, user=None):
    """The /network setup panel: 3 lines, nothing else. Same lines as
    /network status, so the panel and the status command never drift."""
    return rnk_status("Network setup", "\n".join(network_setup_lines(guild, state)), user=user)


@network.command(name="setup", description="One panel: partner invite, network message, link/unlink")
@_slash_authorized()
async def network_setup(interaction: discord.Interaction):
    state = _state(interaction)
    await interaction.response.send_message(
        embed=build_network_setup_embed(interaction.guild, state, user=interaction.user),
        view=NetworkSetupView(interaction.guild), ephemeral=True)


async def _post_announce(guild, state, message: str, here):
    """Post the announce embed here + in the partner server.
    Returns (where, error): where lists where it landed; error is None
    on full success, else a short explanation (it may have posted here
    already). Shared by /network announce and approved announcements."""
    partner_guild = _partner_guild(state)
    where = []
    announce_embed = build_announce_embed(
        _network_name(state, guild.name), message, guild.name)
    try:
        await here.send(embed=announce_embed)
        where.append(f"here in {here.mention}")
    except discord.DiscordException:
        return where, "couldn't post here"
    if partner_guild is None:
        if not state.get("partner_id"):
            return where, "no partner linked"
        # Linked, but 🪄 isn't in the partner server (yet) — the
        # local post already went out, so report the partner miss
        # instead of crashing. It starts working when 🪄 joins it.
        return where, (f"I'm not in **{_partner_display(state)}** yet — invite 🪄 "
                       "there and announce again to post there too")
    partner_state = load_state(partner_guild.id)
    target = _network_target_channel(partner_guild, partner_state)
    if target is None:
        return where, (f"couldn't find any channel I can send in over in "
                       f"**{partner_guild.name}**")
    try:
        await target.send(embed=announce_embed)
        where.append(f"in **{partner_guild.name}** ({target.mention})")
    except discord.DiscordException:
        return where, (f"couldn't post in **{partner_guild.name}** — "
                       "check my permissions there")
    return where, None


@network.command(name="announce", description="Post a message here and in the partner server")
@app_commands.describe(message="The message to post in both servers",
                       channel="Channel to post in here — defaults to this channel")
@_slash_authorized()
async def network_announce(interaction: discord.Interaction, message: str,
                           channel: discord.TextChannel = None):
    await interaction.response.defer(ephemeral=True)
    state = _state(interaction)
    partner_guild = _partner_guild(state)
    if not state.get("partner_id"):
        await interaction.followup.send(embed=rnk_error(
            "No partner linked",
            "No partner linked. Link one first with `/network link` — paste an invite link or a server ID.",
            user=interaction.user), ephemeral=True)
        return
    # A linked partner 🪄 isn't in yet is NOT an error here: the
    # announce still posts in this server, and _post_announce reports
    # the partner miss plainly instead of crashing.
    here = channel or interaction.channel
    if contains_ping(message) and needs_second_approval(interaction.guild, interaction.user.id):
        # Pinging @everyone/@here in both servers is a dangerous action:
        # nothing posts until the other approver taps Approve in DM.
        payload = {"message": message, "channel_id": int(getattr(here, "id", 0) or 0)}
        ap, status = await _request_approval(interaction.guild, state, "announce", interaction.user, payload)
        if status == "sent":
            await interaction.followup.send(embed=rnk_info(
                "Waiting for approval",
                "That announcement mentions @everyone/@here, so nothing posted yet — "
                f"I DM'd <@{ap['approver_id']}> to approve it. They have "
                f"{APPROVAL_TIMEOUT_MINUTES} minutes; if they deny it or don't answer, nothing posts.",
                user=interaction.user), ephemeral=True)
            await _log_dm(interaction.guild, state, "Approval requested",
                          f"<@{interaction.user.id}> wants to announce (mentions @everyone/@here) — waiting on <@{ap['approver_id']}>.")
        else:
            reason = "their DMs are closed" if status == "closed" else "I couldn't reach them"
            await interaction.followup.send(embed=rnk_error(
                "Approval failed",
                f"I couldn't DM <@{ap['approver_id']}> for approval ({reason}) — the announcement was cancelled. Nothing was posted.",
                user=interaction.user), ephemeral=True)
            await _log_dm(interaction.guild, state, "Approval failed",
                          f"Announcement by <@{interaction.user.id}> cancelled — couldn't DM <@{ap['approver_id']}> for approval ({reason}).")
        return
    if contains_ping(message) and bypasses_approval(interaction.user.id):
        # Elijah bypasses the two-person rule: a pinging announce
        # from him posts straight after the confirm step, no
        # approval DM — but the bypass is logged.
        await send_log(interaction.guild, state, "Approval bypassed (bot owner)",
                       "Announcement mentioning @everyone/@here — two-person approval bypassed (bot owner).",
                       actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    where, error = await _post_announce(interaction.guild, state, message, here)
    if error == "couldn't post here":
        await interaction.followup.send(embed=rnk_error(
            "Couldn't post here",
            f"I couldn't post in {here.mention} — check I can send messages there.",
            user=interaction.user), ephemeral=True)
        await send_log(interaction.guild, state, "Announcement failed",
                       f"Couldn't post in {here.mention}.", actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
        return
    if error:
        await interaction.followup.send(embed=rnk_warning(
            "Posted here only",
            f"Posted {where[0]}, but {error}.", user=interaction.user), ephemeral=True)
        await send_log(interaction.guild, state, "Announcement partially posted",
                       f"Posted {where[0]}, but {error}.", actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
        return
    await interaction.followup.send(embed=rnk_success(
        "Announcement posted", "Posted " + " and ".join(where) + ".",
        user=interaction.user), ephemeral=True)
    await send_log(interaction.guild, state, "Announcement posted",
                   "Posted " + " and ".join(where) + ".", actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))


tree.add_command(network)

# -------------------------------------------------------------- welcome -----

def _welcome_context(interaction: discord.Interaction):
    """(state, partner_name, template) for the welcome-DM commands."""
    state = _state(interaction)
    partner_name = _partner_name(state)
    template = state.get("welcome_dm_message") or default_welcome_message(partner_name)
    return state, partner_name, template


def _render_for(interaction: discord.Interaction, template: str, partner_name):
    guild = interaction.guild
    return render_welcome_message(template, interaction.user.mention,
                                  interaction.user.name, guild.name,
                                  guild.member_count or 0, partner_name)


@welcome_dm.command(name="set", description="Save a custom welcome DM (max 1500 characters)")
@app_commands.describe(message="The DM text. Placeholders: {user} {name} {server} {members} {partner}")
@_slash_authorized()
async def welcome_dm_set(interaction: discord.Interaction, message: str):
    try:
        warning = validate_welcome_message(message)
    except ValueError as e:
        await interaction.response.send_message(embed=rnk_error(
            "Invalid welcome message", str(e), user=interaction.user), ephemeral=True)
        return
    state = _state(interaction)
    state["welcome_dm_message"] = message
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "Welcome DM saved",
                   "Custom welcome DM text updated.", actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    fields = [("Status", "on" if state.get("welcome_dm_enabled") else
               "off — turn it on with `/welcome dm enable`", True)]
    if warning:
        fields.append(("Note", warning, False))
    await interaction.response.send_message(embed=rnk_success(
        "Welcome DM saved", "Custom welcome DM saved.",
        user=interaction.user, fields=fields), ephemeral=True)


@welcome_dm.command(name="show", description="Show the current welcome DM and whether it's on")
@_slash_authorized()
async def welcome_dm_show(interaction: discord.Interaction):
    state, _partner, template = _welcome_context(interaction)
    custom = state.get("welcome_dm_message") is not None
    await interaction.response.send_message(embed=rnk_status(
        "Welcome DM", "",
        user=interaction.user,
        fields=[("Status", "on" if state.get("welcome_dm_enabled") else "off (default)", True),
                ("Message", "custom" if custom else "default", True),
                ("Wait for roles", "on — sends when they pick a role"
                 if welcome_dm_wait_enabled(state)
                 else "off — sends right on join", True),
                ("Text", template, False)]), ephemeral=True)


@welcome_dm.command(name="wait", description="Wait for a new member to pick a role before sending the welcome DM")
@app_commands.describe(mode="on = DM sends when they pick their first role, off = DM sends right on join")
@app_commands.choices(mode=[app_commands.Choice(name="on", value="on"),
                            app_commands.Choice(name="off", value="off")])
@_slash_authorized()
async def welcome_dm_wait(interaction: discord.Interaction, mode: str):
    state = _state(interaction)
    state["welcome_dm_wait_for_roles"] = (mode == "on")
    save_state(interaction.guild_id, state)
    if mode == "on":
        desc = ("The welcome DM will wait — new members get it when they "
                "pick their first role in onboarding. If they never pick "
                "one, it expires after 72h.")
        title = "Welcome DM waits for roles"
    else:
        desc = "The welcome DM sends right when a new member joins, as before."
        title = "Welcome DM sends on join"
    await send_log(interaction.guild, state, title, desc,
                   actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_success(
        title, desc, user=interaction.user), ephemeral=True)


@welcome_dm.command(name="preview", description="Preview the welcome DM rendered for you")
@_slash_authorized()
async def welcome_dm_preview(interaction: discord.Interaction):
    _state_, partner_name, template = _welcome_context(interaction)
    rendered = _render_for(interaction, template, partner_name)
    await interaction.response.send_message(embed=rnk_info(
        "Welcome DM — preview",
        "This is what a new member would get:\n" + rendered,
        user=interaction.user), ephemeral=True)


@welcome_dm.command(name="enable", description="Turn welcome DMs on")
@_slash_authorized()
async def welcome_dm_enable(interaction: discord.Interaction):
    state = _state(interaction)
    state["welcome_dm_enabled"] = True
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "Welcome DMs on",
                   "Every new member will get the welcome DM when they join.",
                   actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_success(
        "Welcome DMs on",
        "Every new member will get the DM when they join.",
        user=interaction.user), ephemeral=True)


@welcome_dm.command(name="disable", description="Turn welcome DMs off")
@_slash_authorized()
async def welcome_dm_disable(interaction: discord.Interaction):
    state = _state(interaction)
    state["welcome_dm_enabled"] = False
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "Welcome DMs off",
                   "Welcome DMs are off.", actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_info(
        "Welcome DMs off", "Welcome DMs are off.",
        user=interaction.user), ephemeral=True)


@welcome_dm.command(name="test", description="Send the welcome DM to yourself only")
@_slash_authorized()
async def welcome_dm_test(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    _state_, partner_name, template = _welcome_context(interaction)
    rendered = _render_for(interaction, template, partner_name)
    guild = interaction.guild
    icon_url = guild.icon.url if getattr(guild, "icon", None) else None
    try:
        await interaction.user.send(embed=build_welcome_dm_embed(
            guild.name, rendered, partner_name, icon_url,
            network_name=_network_name(_state_, guild.name)))
    except discord.Forbidden:
        await interaction.followup.send(embed=rnk_error(
            "Couldn't DM you",
            "Check your DM privacy settings (Server Settings → Privacy → "
            "Allow direct messages), then try again.",
            user=interaction.user), ephemeral=True)
        await send_log(interaction.guild, _state_, "Welcome DM test failed",
                       "Couldn't DM you — DMs closed.", actor=interaction.user,
                       channel_id=_dm_log_channel_id(_state_) or _state_.get("log_channel_id"))
        return
    except discord.DiscordException as e:
        await interaction.followup.send(embed=rnk_error(
            "Couldn't send the test DM", str(e), user=interaction.user), ephemeral=True)
        await send_log(interaction.guild, _state_, "Welcome DM test failed",
                       f"Discord error: {e}.", actor=interaction.user,
                       channel_id=_dm_log_channel_id(_state_) or _state_.get("log_channel_id"))
        return
    await interaction.followup.send(embed=rnk_success(
        "Test DM sent", "Check your DMs. Only you got it.",
        user=interaction.user), ephemeral=True)
    await send_log(interaction.guild, _state_, "Welcome DM test sent",
                   "Test welcome DM delivered.", actor=interaction.user,
                   channel_id=_dm_log_channel_id(_state_) or _state_.get("log_channel_id"))


@welcome_dm.command(name="clear", description="Reset the welcome DM back to the default message")
@_slash_authorized()
async def welcome_dm_clear(interaction: discord.Interaction):
    state = _state(interaction)
    state["welcome_dm_message"] = None
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "Welcome DM reset",
                   "Welcome DM is back to the default message.", actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    _s, partner_name, template = _welcome_context(interaction)
    await interaction.response.send_message(embed=rnk_success(
        "Welcome DM reset", "Back to the default message.",
        user=interaction.user,
        fields=[("Default message", template, False)]), ephemeral=True)


welcome.add_command(welcome_dm)
tree.add_command(welcome)

# ------------------------------------------------- role-gated DMs: engine --
# Sections: admin check, log helper, effective roles, DM queue, events.

_dm_queue: asyncio.Queue = asyncio.Queue()
_broadcast_tasks: dict = {}   # guild_id -> asyncio.Task
_dm_worker_started = False


def _is_dm_admin(member, guild, state) -> bool:
    """Only the bot owner or the server owner. The old Manage Server /
    configured admin role no longer grants access on their own.
    `state` is kept for call compatibility (unused)."""
    return is_authorized(member, guild)


def _dm_log_channel_id(state: dict):
    dm = dm_state(state)
    return dm.get("log_channel_id") or state.get("log_channel_id")


async def _log_dm(guild, state, title: str, description: str = "", colour: int = BRONZE,
                actor=None):
    """Post a DM-system note to the DM log channel (falls back to the
    icon log channel) — via send_log, so it goes through the
    auto-created webhook when one exists. Best-effort: never raises."""
    await send_log(guild, state, title, description, actor=actor,
                   channel_id=_dm_log_channel_id(state), colour=colour)


def _record_dm_event(state: dict, event_type: str, user_id: int):
    dm = dm_state(state)
    dm.setdefault("events", []).append(
        {"type": event_type, "at": datetime.now(timezone.utc).isoformat(),
         "user_id": int(user_id)})
    dm["events"] = dm["events"][-1000:]


def _default_dm_template(state: dict, partner_name):
    """The existing /welcome dm message is the DEFAULT template."""
    return state.get("welcome_dm_message") or default_welcome_message(partner_name)


def _default_dm_template_for(state: dict, partner_name, member_role_ids=None):
    """Default template for a specific member: the custom default
    text only applies if the member has ALL of the default
    template's own required roles (if any). Otherwise they fall
    through to the built-in welcome message. member_role_ids None
    = no member context (config/preview) — show the custom default."""
    dm = dm_state(state)
    default_entry = (dm.get("templates") or {}).get("default")
    text = template_text(default_entry)
    if member_role_ids is not None and not template_required_roles_met(default_entry, member_role_ids):
        return default_welcome_message(partner_name)
    if text is not None:
        return text
    return _default_dm_template(state, partner_name)


def _effective_eligible_ids(guild, state) -> list:
    """Eligible role IDs in this guild, honouring /network sharedroles:
    when ON and servers are linked, eligible roles are matched by NAME
    across linked servers. Templates stay per-server."""
    dm = dm_state(state)
    local = [int(r) for r in (dm.get("eligible_roles") or [])]
    if not dm.get("shared_roles"):
        return local
    partner_guild = _partner_guild(state)
    if partner_guild is None:
        return local
    partner_state = load_state(partner_guild.id)
    partner_dm = dm_state(partner_state)
    local_roles = {int(r.id): r.name for r in guild.roles}
    partner_roles = {int(r.id): r.name for r in partner_guild.roles}
    return shared_eligible_role_ids(local, local_roles,
                                    partner_dm.get("eligible_roles") or [],
                                    partner_roles)


def _role_names_map(guild) -> dict:
    return {int(r.id): r.name for r in guild.roles}


def _choose_dm_for_member(guild, state, member):
    """(template, role_id, role_name) for a member, or (None, None, '')
    if they have no eligible role / haven't met the required roles.
    Template None = default template. If required_roles is set, the
    member must have ALL of them first; once they do, the required
    roles themselves trigger the DM even with no eligible role — the
    highest-priority eligible role still picks the template when
    present, otherwise the first required role is the trigger."""
    dm = dm_state(state)
    effective = _effective_eligible_ids(guild, state)
    # select_dm_template works on the stored list; for shared roles use
    # the effective list as the priority order.
    dm_view = {"eligible_roles": effective, "templates": dm.get("templates") or {}}
    member_roles = [int(r.id) for r in getattr(member, "roles", [])]
    if not required_roles_met(dm, member_roles):
        return (None, None, "")
    tpl, role_id, role_name = select_dm_template(
        dm_view, member_roles, _role_names_map(guild))
    if role_id is not None:
        # Shared role from the partner: try the partner's template for
        # the same role name, else fall back to this server's default.
        if tpl is None:
            partner_guild = _partner_guild(state)
            if partner_guild is not None:
                partner_state = load_state(partner_guild.id)
                partner_dm = dm_state(partner_state)
                for pid in (partner_dm.get("eligible_roles") or []):
                    prole = partner_guild.get_role(int(pid))
                    if prole and prole.name == role_name:
                        pentry = (partner_dm.get("templates") or {}).get(str(pid))
                        ptext = template_text(pentry)
                        if ptext is not None and template_required_roles_met(pentry, member_roles):
                            tpl = ptext
                        break
        return tpl, role_id, role_name
    # Gate met but no eligible role: required roles are the trigger.
    required = [int(r) for r in (dm.get("required_roles") or [])]
    if required:
        names = _role_names_map(guild)
        return (None, required[0], names.get(required[0], ""))
    return (None, None, "")


def _render_gated_dm(guild, state, member, template, role_name, partner_name):
    cleaned, had_ping = sanitize_dm_text(template)
    text = render_dm_template(
        cleaned, member.mention, member.name, guild.name,
        guild.member_count or 0, partner_name, role_name,
        getattr(member, "joined_at", None))
    return text, had_ping


async def _attempt_dm_send(member, embed) -> tuple[str, str]:
    """Send one DM embed. Returns (status, detail): 'sent', 'closed'
    (403 — DMs closed/blocked, never retry), or 'failed'."""
    try:
        await member.send(embed=embed)
        return "sent", ""
    except discord.Forbidden:
        return "closed", "DMs closed"
    except discord.HTTPException as e:
        if getattr(e, "status", None) == 429:
            retry = getattr(e, "retry_after", 5) or 5
            return "rate_limited", str(retry)
        return "failed", str(e)
    except discord.DiscordException as e:
        return "failed", str(e)


async def _send_gated_dm(guild, member, role_id=None, role_name=""):
    """Send the role-gated DM to one member (via the queue worker's
    direct path). Checks: still in guild, not already sent, not paused.
    Returns status string. Never raises."""
    state = load_state(guild.id)
    dm = dm_state(state)
    if dm.get("paused"):
        return "paused"
    if has_received_dm(dm.get("sent") or {}, member.id):
        await _log_dm(guild, state, "Welcome DM skipped — already sent",
                      f"<@{member.id}> already got a welcome DM, so no second one was sent.",
                      actor=member)
        return "already_sent"
    if guild.get_member(member.id) is None:
        return "left"
    partner_name = _partner_name(state)
    tpl, rid, rname = _choose_dm_for_member(guild, state, member)
    if rid is None:
        # Fallback, queued with role_id 0 (see on_member_update):
        # no eligible role, so the default template sends once.
        # 0 is never a real role ID.
        if role_id == 0:
            tpl, rid, rname = None, 0, ""
        else:
            return "no_role"
    member_roles = [int(r.id) for r in getattr(member, "roles", [])]
    template = tpl if tpl is not None else _default_dm_template_for(state, partner_name, member_roles)
    text, had_ping = _render_gated_dm(guild, state, member, template, rname, partner_name)
    footer = dm.get("custom_footer") or None
    icon_url = guild.icon.url if getattr(guild, "icon", None) else None
    embed = build_welcome_dm_embed(guild.name, text, partner_name, icon_url,
                                   role_name=rname, footer=footer,
                                   network_name=_welcome_network_name(state, guild.name))
    status, detail = await _attempt_dm_send(member, embed)
    if status == "sent":
        record_dm_sent(dm["sent"], member.id, rid)
        dm["pending"].pop(str(member.id), None)
        _record_dm_event(state, "sent", member.id)
        save_state(guild.id, state)
        await _log_dm(guild, state, "Welcome DM sent",
                      f"<@{member.id}> got the welcome DM"
                      + (f" (role **{rname}**)." if rname else " (default template)."),
                      actor=member)
    elif status == "closed":
        _record_dm_event(state, "failed", member.id)
        save_state(guild.id, state)
        await _log_dm(guild, state, "DM not delivered — DMs closed",
                      f"<@{member.id}> ({member.name}) has DMs closed, so the "
                      f"welcome DM for role **{rname}** was not sent. No retry.", AMBER,
                      actor=member)
    elif status == "rate_limited":
        log.warning("Guild %s: DM rate-limited, retry_after=%s", guild.id, detail)
        await _log_dm(guild, state, "Welcome DM rate-limited",
                      f"DM to <@{member.id}> hit a rate limit (retry after {detail}s) — re-queued once.",
                      AMBER, actor=member)
    else:
        _record_dm_event(state, "failed", member.id)
        save_state(guild.id, state)
        log.info("Guild %s: gated DM to %s failed (%s)", guild.id, member.id, detail)
        await _log_dm(guild, state, "Welcome DM failed",
                      f"DM to <@{member.id}> failed ({detail}).", AMBER, actor=member)
    if had_ping:
        await _log_dm(guild, state, "Template warning",
                      f"The template for **{rname}** contained @everyone/@here — "
                      "it was sent as plain text instead.", AMBER)
    return status


async def _dm_queue_worker():
    """Outgoing DM queue: at least 1 second between sends, back off on
    429 (respect retry_after, pause the queue). Runs forever."""
    while True:
        try:
            item = await _dm_queue.get()
        except asyncio.CancelledError:
            return
        guild = client.get_guild(item["guild_id"])
        if guild is None:
            _dm_queue.task_done()
            continue
        member = guild.get_member(item["user_id"])
        if member is None:
            _dm_queue.task_done()
            continue
        status = await _send_gated_dm(guild, member, item.get("role_id"),
                                      item.get("role_name", ""))
        if status == "rate_limited":
            # Re-queue once after the back-off, then drop it.
            await asyncio.sleep(5)
            if not item.get("retried"):
                item["retried"] = True
                await _dm_queue.put(item)
        await asyncio.sleep(DM_SEND_SPACING_SECONDS)
        _dm_queue.task_done()


async def _enqueue_gated_dm(guild_id: int, user_id: int, role_id=None, role_name=""):
    await _dm_queue.put({"guild_id": int(guild_id), "user_id": int(user_id),
                         "role_id": role_id, "role_name": role_name})


def _expire_pending_for_guild(guild, state) -> list:
    """Expire stale pending entries; log each expiry. Returns expired IDs."""
    dm = dm_state(state)
    expired = expire_pending_entries(dm.get("pending") or {},
                                     datetime.now(timezone.utc),
                                     dm.get("pending_timeout_hours") or DM_DEFAULT_TIMEOUT_HOURS)
    for uid in expired:
        _record_dm_event(state, "expired", uid)
    if expired:
        save_state(guild.id, state)
    return expired


async def _resume_pending_for_guild(guild):
    """On startup: expire old pending entries, then re-check members who
    already have an eligible role and queue their DM. Legacy welcome
    DMs waiting for a first role resume too: expired ones are dropped,
    members who already picked a role get the DM now."""
    state = load_state(guild.id)
    if state.get("welcome_dm_enabled") and welcome_dm_wait_enabled(state):
        expired = expire_waiting_welcome_dms(state)
        if expired:
            save_state(guild.id, state)
            await _log_dm(guild, state, "Pending welcome DMs expired",
                          f"{len(expired)} waiting welcome DM(s) expired after 72h "
                          "without picking a role.", AMBER)
        for uid_str in list((state.get("welcome_dm_pending") or {})):
            member = guild.get_member(int(uid_str))
            if member is None:
                (state.get("welcome_dm_pending") or {}).pop(uid_str, None)
                continue
            if welcome_dm_already_sent(state, member.id):
                (state.get("welcome_dm_pending") or {}).pop(uid_str, None)
                continue
            if member_has_non_everyone_role(member):
                await _send_legacy_welcome_dm(guild, state, member)
        save_state(guild.id, state)
    dm = dm_state(state)
    if not (dm.get("eligible_roles") or dm.get("required_roles")):
        return
    expired = _expire_pending_for_guild(guild, state)
    if expired:
        await _log_dm(guild, state, "Pending DMs expired",
                      f"{len(expired)} pending welcome DM(s) expired after "
                      f"{dm.get('pending_timeout_hours')}h.", AMBER)
    if dm.get("paused"):
        return
    for uid_str in list((dm.get("pending") or {})):
        member = guild.get_member(int(uid_str))
        if member is None:
            dm["pending"].pop(uid_str, None)
            continue
        tpl, rid, rname = _choose_dm_for_member(guild, state, member)
        if rid is not None and not has_received_dm(dm.get("sent") or {}, member.id):
            await _enqueue_gated_dm(guild.id, member.id, rid, rname)
    save_state(guild.id, state)


AUTOPING_DELETE_AFTER_SECONDS = 10


async def _delete_autoping_message(message, delay=AUTOPING_DELETE_AFTER_SECONDS):
    """Delete one autoping message after `delay` seconds. Never
    raises — if the message is already gone, or 🪄 can't delete it,
    it just stays (or is already gone) and nothing is logged."""
    try:
        await asyncio.sleep(delay)
    except asyncio.CancelledError:
        return
    try:
        await message.delete()
    except Exception:
        pass


def _schedule_autoping_delete(message):
    """Schedule _delete_autoping_message for a sent ping, or return
    None if there is no running loop (e.g. called outside one)."""
    if message is None:
        return None
    try:
        return asyncio.create_task(_delete_autoping_message(message))
    except RuntimeError:
        return None


async def _send_autoping(guild, state, member, *, force: bool = False) -> str:
    """Ping a new member in the autoping channel. Returns 'sent',
    'disabled', 'no_channel', 'bot' or 'failed'. Bots are skipped.
    The ping is a plain text message only — no embed, no thumbnail,
    no footer — and it auto-deletes after
    AUTOPING_DELETE_AFTER_SECONDS seconds. The member's mention is
    in the content so it actually pings (if the custom message has
    no {user} in it, the mention is prepended). A deleted/unreachable
    channel is logged via the log channel and never crashes.
    force=True is for /autoping simulate (and the panel Test button):
    it posts the ping even when autoping is off, as a preview only."""
    if getattr(member, "bot", False):
        return "bot"
    cfg = autoping_state(state)
    if not cfg.get("enabled") and not force:
        return "disabled"
    channel_ids = autoping_channel_ids(cfg)
    if not channel_ids:
        return "no_channel"
    log_channel_id = _dm_log_channel_id(state) or state.get("log_channel_id")
    text = autoping_message(cfg, member.mention, member.name, guild.name,
                            getattr(guild, "member_count", 0) or 0)
    # Plain text only — no embed. Keep the ping even if the custom
    # message left out {user}: prepend the mention in that case.
    content = text if member.mention in text else f"{member.mention} {text}"
    sent_any = False
    for channel_id in channel_ids:
        channel = guild.get_channel(channel_id) if guild is not None else None
        if channel is None:
            await send_log(guild, state, "Autoping failed",
                           f"Autoping channel <#{channel_id}> is gone — pick a new one with `/autoping set`.",
                           actor=member, channel_id=log_channel_id)
            continue
        try:
            sent = await channel.send(content=content)
        except Exception:
            await send_log(guild, state, "Autoping failed",
                           f"Couldn't post in <#{channel_id}> — check I can send messages there.",
                           actor=member, channel_id=log_channel_id)
            continue
        # Small and quick: the plain ping deletes itself after 10 seconds.
        _schedule_autoping_delete(sent)
        sent_any = True
    return "sent" if sent_any else "failed"


async def simulate_autoping(guild, state, member):
    """Test ping exactly as if `member` had just joined. Returns
    (result, was_disabled): the same result codes as _send_autoping,
    plus whether autoping was off at the time (a simulate is a preview
    only — it never queues a welcome DM, never touches sent-once
    records, and never changes the enabled flag)."""
    was_disabled = not autoping_state(state).get("enabled")
    result = await _send_autoping(guild, state, member, force=True)
    return result, was_disabled


def simulate_reply_text(state, result, was_disabled):
    """(is_error, title, description) for a simulate/test outcome.
    Shared by the panel Test button, /autoping simulate and
    ,autoping simulate — same wording everywhere."""
    channels = ", ".join(f"<#{i}>" for i in autoping_channel_ids(autoping_state(state))) or "the autoping channel"
    if result == "sent":
        desc = f"Test ping sent in {channels}."
        if was_disabled:
            desc += " Preview only — autoping is off, real joins won't ping."
        return False, "Test sent", desc
    if result == "no_channel":
        return True, "No channel set", "Pick a channel first — `/autoping set #channel`."
    if result == "bot":
        return True, "Can't test a bot", "Pick a real member to simulate."
    return True, "Couldn't post", f"Check I can send messages in {channels}."


def _member_like(user, guild):
    """A member-shaped stand-in for a User: /autoping simulate
    targets a User, but _send_autoping only reads .mention, .name,
    .display_avatar, .bot and .guild. Prefers the real Member when
    the bot can see one."""
    import types
    get_member = getattr(guild, "get_member", None)
    member = get_member(user.id) if callable(get_member) else None
    if member is not None:
        return member
    return types.SimpleNamespace(
        mention=user.mention, name=user.name,
        display_avatar=getattr(user, "display_avatar", None),
        bot=getattr(user, "bot", False), guild=guild,
        roles=[], joined_at=None)


def build_autoping_panel_embed(guild, state, user=None):
    """The /autoping panel embed: current status, nothing else.
    Short lines, same invisible style as every other reply."""
    lines = _autoping_status_lines(guild, state)
    lines.append("Buttons below: set channel / message, on / off, test it.")
    return rnk_status("Autoping", "\n".join(lines), user=user)


async def _send_legacy_welcome_dm(guild, state, member) -> str:
    """Send the legacy /welcome dm to one member, once. Returns
    'sent', 'closed' (DMs closed — no retry), 'failed' or
    'already_sent'. Records the send in state['welcome_dm_sent']
    (separate from the role-gated dm['sent'] — the two systems are
    independent and may both send). Pops any waiting entry on sent
    or closed; a transient failure keeps it waiting so a later role
    gain or restart can retry. Never raises."""
    if welcome_dm_already_sent(state, member.id):
        return "already_sent"
    partner_guild = _partner_guild(state)
    partner_name = _partner_name(state)
    template = state.get("welcome_dm_message") or default_welcome_message(partner_name)
    text = render_welcome_message(template, member.mention, member.name,
                                  guild.name, guild.member_count or 0,
                                  partner_name)
    if partner_guild is not None:
        try:
            invite_url = await _make_partner_invite(partner_guild)
        except Exception:
            invite_url = None
        line = render_network_message(state, partner_name, guild.name,
                                      member.mention, invite_url)
        if line:
            text += f"\n{line}"
    icon_url = guild.icon.url if getattr(guild, "icon", None) else None
    try:
        await member.send(embed=build_welcome_dm_embed(
            guild.name, text, partner_name, icon_url,
            network_name=_welcome_network_name(state, guild.name)))
    except discord.Forbidden:
        log.info("Guild %s: could not DM new member %s (DMs closed)", guild.id, member.id)
        (state.get("welcome_dm_pending") or {}).pop(str(member.id), None)
        save_state(guild.id, state)
        await _log_dm(guild, state, "DM not delivered — DMs closed",
                      f"<@{member.id}> has DMs closed, so the welcome DM was not sent. No retry.",
                      AMBER, actor=member)
        return "closed"
    except discord.DiscordException as e:
        log.info("Guild %s: welcome DM to %s failed (%s)", guild.id, member.id, e)
        await _log_dm(guild, state, "Welcome DM failed",
                      f"DM to <@{member.id}> failed ({e}).", AMBER, actor=member)
        return "failed"
    (state.setdefault("welcome_dm_sent", {}))[str(member.id)] = {
        "at": datetime.now(timezone.utc).isoformat()}
    (state.get("welcome_dm_pending") or {}).pop(str(member.id), None)
    save_state(guild.id, state)
    await _log_dm(guild, state, "Welcome DM sent",
                  f"<@{member.id}> got the welcome DM.", actor=member)
    return "sent"


async def _maybe_send_waiting_welcome_dm(before: discord.Member,
                                         after: discord.Member) -> str:
    """On a role gain: if the legacy welcome DM is waiting for this
    member's first role, send it now. Returns a status string:
    'sent', 'closed', 'failed', 'already_sent', 'not_pending',
    'no_role_gain', 'no_role', 'expired', 'off' or 'bot'. Never
    raises — the role-gated handler below still runs afterwards,
    so both systems may send for the same role gain."""
    if after.bot:
        return "bot"
    guild = after.guild
    state = load_state(guild.id)
    if not state.get("welcome_dm_enabled") or not welcome_dm_wait_enabled(state):
        return "off"
    pending = state.get("welcome_dm_pending") or {}
    if str(after.id) not in pending:
        return "not_pending"
    expired = expire_waiting_welcome_dms(state)
    if int(after.id) in expired:
        save_state(guild.id, state)
        await _log_dm(guild, state, "Welcome DM expired",
                      f"<@{after.id}>'s waiting welcome DM expired after 72h "
                      "without them picking a role.", AMBER, actor=after)
        return "expired"
    before_ids = {int(r.id) for r in getattr(before, "roles", [])}
    after_ids = {int(r.id) for r in getattr(after, "roles", [])}
    if not (after_ids - before_ids):
        return "no_role_gain"
    if not member_has_non_everyone_role(after):
        return "no_role"
    return await _send_legacy_welcome_dm(guild, state, after)


@client.event
async def on_member_join(member: discord.Member):
    """Role-gated DMs (Option A pending queue) + legacy welcome DMs.
    Bots are skipped. If DM-eligible roles (or required roles) are
    configured, the member goes into the pending queue; if they already
    have an eligible role (and meet the required roles, if set) they get
    the DM right away (via the queue). Otherwise, if the legacy
    /welcome dm system is on, they get that DM immediately as before —
    unless 'wait for roles' is on, in which case the DM is queued and
    only sends once they pick their first role in onboarding.
    Never crashes, never DMs twice."""
    if member.bot:
        return
    guild = member.guild
    state = load_state(guild.id)
    dm = dm_state(state)
    # Autoping runs first, independent of the DM systems below — it
    # posts in a channel, welcome DMs go to the member's DMs, and
    # both can be on at once. Never raises.
    try:
        await _send_autoping(guild, state, member)
    except Exception:
        pass
    if dm.get("eligible_roles") or dm.get("required_roles"):
        if has_received_dm(dm.get("sent") or {}, member.id):
            return
        now = datetime.now(timezone.utc)
        dm["pending"][str(member.id)] = {
            "at": now.isoformat(),
            "joined_at": (member.joined_at.isoformat()
                          if getattr(member, "joined_at", None) else None),
        }
        save_state(guild.id, state)
        tpl, rid, rname = _choose_dm_for_member(guild, state, member)
        if rid is not None and not dm.get("paused"):
            await _enqueue_gated_dm(guild.id, member.id, rid, rname)
            await _log_dm(guild, state, "Welcome DM queued",
                          f"<@{member.id}> joined and has role **{rname}** — DM queued.",
                          actor=member)
        elif rid is None:
            await _log_dm(guild, state, "Member joined — pending welcome DM",
                          f"<@{member.id}> joined and is waiting for the required roles.",
                          actor=member)
        return
    # Legacy path — instant by default; queued when 'wait for roles'
    # is on (the DM only sends once they pick their first role).
    if not state.get("welcome_dm_enabled"):
        return
    if welcome_dm_wait_enabled(state):
        expired = expire_waiting_welcome_dms(state)
        if expired:
            save_state(guild.id, state)
            await _log_dm(guild, state, "Pending welcome DMs expired",
                          f"{len(expired)} waiting welcome DM(s) expired after 72h "
                          "without picking a role.", AMBER)
        if welcome_dm_already_sent(state, member.id):
            return
        if member_has_non_everyone_role(member):
            # Already has a role (e.g. assigned on join) — send now.
            await _send_legacy_welcome_dm(guild, state, member)
            return
        if queue_waiting_welcome_dm(state, member.id,
                                    getattr(member, "joined_at", None)):
            save_state(guild.id, state)
            await _log_dm(guild, state, "Welcome DM queued — waiting for roles",
                          f"<@{member.id}> joined — welcome DM will send once "
                          "they pick a role in onboarding.", actor=member)
        return
    await _send_legacy_welcome_dm(guild, state, member)


@client.event
async def on_member_update(before: discord.Member, after: discord.Member):
    """When an eligible role appears (and required roles, if set, are
    all met), send the DM (sent-once dedup). The legacy welcome DM
    runs first when it's waiting for the member's first role — the
    two systems are independent, so both may send for the same role
    gain."""
    if after.bot:
        return
    # Legacy welcome DM waiting for onboarding roles — independent
    # of the role-gated system below; never blocks it.
    try:
        await _maybe_send_waiting_welcome_dm(before, after)
    except Exception:
        pass
    # Role guard: record role grants/removals per actor (mass-change
    # detection). Own try/except, placed before the welcome-DM early
    # returns below so it always runs — it never touches the DM logic.
    try:
        await _roleguard_record_member_update(before, after)
    except Exception:
        pass
    guild = after.guild
    state = load_state(guild.id)
    dm = dm_state(state)
    if not (dm.get("eligible_roles") or dm.get("required_roles")):
        return
    if dm.get("paused"):
        return
    if has_received_dm(dm.get("sent") or {}, after.id):
        return
    before_ids = {int(r.id) for r in getattr(before, "roles", [])}
    after_ids = {int(r.id) for r in getattr(after, "roles", [])}
    if not (after_ids - before_ids):
        return
    tpl, rid, rname = _choose_dm_for_member(guild, state, after)
    if rid is None:
        if not required_roles_met(dm, after_ids):
            await _log_dm(guild, state, "Required roles not met — still pending",
                          f"<@{after.id}> gained a role but doesn't have all required roles yet.",
                          actor=after)
            return
        # No eligible role: on their FIRST non-@everyone role, they
        # get the default template once (role_id 0 = fallback).
        if (fallback_dm_applies(dm, after_ids, member_has_non_everyone_role(after))
                and not member_has_non_everyone_role(before)):
            dm["pending"].pop(str(after.id), None)
            save_state(guild.id, state)
            await _enqueue_gated_dm(guild.id, after.id, 0, "")
            await _log_dm(guild, state, "Welcome DM queued",
                          f"<@{after.id}> gained a role — default welcome DM queued.",
                          actor=after)
        return
    dm["pending"].pop(str(after.id), None)
    save_state(guild.id, state)
    await _enqueue_gated_dm(guild.id, after.id, rid, rname)
    await _log_dm(guild, state, "Welcome DM queued",
                  f"<@{after.id}> gained role **{rname}** — DM queued.", actor=after)


# ------------------------------------------------- role guard: engine -----
# Best-effort audit-log lookups + the two role-guard event handlers.
# Everything here is wrapped so a missing permission (e.g. no View
# Audit Log) never crashes an event.

async def _audit_actor_id(guild, action, target_id):
    """Best-effort: who last did `action` to `target_id`, from the
    audit log. Returns a user id or None — never raises."""
    try:
        async for entry in guild.audit_logs(limit=5, action=action):
            target = getattr(entry, "target", None)
            if target is not None and int(getattr(target, "id", -1)) == int(target_id):
                user = getattr(entry, "user", None)
                if user is not None:
                    return int(user.id)
    except Exception:
        pass
    return None


async def _roleguard_record_member_update(before, after):
    """Record one member's role grants/removals for the role guard's
    mass-change detection. Actor from the audit log (best-effort);
    nothing happens when the actor can't be determined, and
    whitelisted actors are never recorded."""
    guild = after.guild
    before_ids = {int(r.id) for r in getattr(before, "roles", [])}
    after_ids = {int(r.id) for r in getattr(after, "roles", [])}
    added = sorted(after_ids - before_ids)
    removed = sorted(before_ids - after_ids)
    if not added and not removed:
        return
    state = load_state(guild.id)
    cfg = roleguard_state(state)
    if not cfg.get("enabled"):
        return
    actor_id = await _audit_actor_id(
        guild, discord.AuditLogAction.member_role_update, after.id)
    if actor_id is None:
        return
    actor_member = guild.get_member(actor_id)
    actor_roles = [r.id for r in actor_member.roles] if actor_member else []
    if roleguard_whitelisted(cfg, actor_id, actor_roles):
        return
    alert, count = record_role_change(
        cfg, actor_id, after.id, added, removed, datetime.now(timezone.utc))
    save_state(guild.id, state)
    if alert:
        await send_log(guild, state, "Role guard: mass role changes",
                       f"<@{actor_id}> made {count} role change(s) in the last "
                       f"{cfg.get('mass_window_seconds', 60)}s — latest: <@{after.id}>.",
                       actor=actor_member, channel_id=state.get("log_channel_id"))


@client.event
async def on_guild_role_update(before: discord.Role, after: discord.Role):
    """Role guard: a dangerous permission added to a role by someone
    not whitelisted is reverted (if the bot can manage the role) and
    logged; if the role sits above the bot, a warning is logged
    instead. The snapshot always updates. Never crashes."""
    guild = after.guild
    try:
        state = load_state(guild.id)
    except Exception:
        return
    cfg = roleguard_state(state)
    try:
        diffs = role_permission_diff(cfg.get("snapshot") or {}, guild.roles)
        mine = [d for d in diffs
                if d["role_id"] == int(after.id) and d["dangerous_added"]]
        if cfg.get("enabled") and mine:
            diff = mine[0]
            actor_id = await _audit_actor_id(
                guild, discord.AuditLogAction.role_update, after.id)
            actor_roles = []
            if actor_id is not None:
                actor_member = guild.get_member(actor_id)
                if actor_member is not None:
                    actor_roles = [r.id for r in actor_member.roles]
            if not (actor_id is not None
                    and roleguard_whitelisted(cfg, actor_id, actor_roles)):
                bot_top = (guild.me.top_role.position
                           if getattr(guild, "me", None) is not None else 0)
                if bot_can_manage_role(after.position, bot_top):
                    try:
                        await after.edit(
                            permissions=before.permissions,
                            reason="Role guard: reverted dangerous permission change")
                        await send_log(guild, state, "Role guard: reverted",
                                       f"Role **{after.name}** gained a dangerous permission "
                                       f"({', '.join(diff['dangerous_added'])}) — reverted to "
                                       "its previous permissions.",
                                       channel_id=state.get("log_channel_id"))
                    except discord.DiscordException:
                        pass
                else:
                    await send_log(guild, state,
                                   "Role guard: role above bot — cannot revert",
                                   f"Role **{after.name}** gained a dangerous permission "
                                   f"({', '.join(diff['dangerous_added'])}) but sits above the "
                                   "bot's top role, so it can't be reverted — move the bot's "
                                   "role higher.",
                                   channel_id=state.get("log_channel_id"))
    except Exception:
        pass
    try:
        cfg["snapshot"] = snapshot_role_permissions(guild.roles)
        save_state(guild.id, state)
    except Exception:
        pass


@client.event
async def on_voice_state_update(member, before, after):
    """Stripstaff: joining a voice channel counts as activity."""
    if member.bot:
        return
    if after.channel is None or before.channel is not None:
        return
    try:
        guild = member.guild
        state = load_state(guild.id)
        cfg = stripstaff_state(state)
        if not cfg.get("enabled"):
            return
        record_activity(cfg, member.id, datetime.now(timezone.utc))
        save_state(guild.id, state)
    except Exception:
        pass


# -------------------------------------------------- filterbot: engine -----
# Runs in on_message before command dispatch. Prefix commands are
# skipped — `,filterbot test` has to be able to contain a filtered
# word. Never raises, never logs message contents.

async def _filterbot_apply_strike(guild, state, message, action, count, packs):
    """Carry out one strike action (timeout / kick / ban) and log it.
    Warn needs no action — the DM sent by the caller is the warning.
    Best-effort."""
    member = message.author
    detail = ""
    try:
        if action == "timeout_10m":
            await member.timeout(timedelta(minutes=10), reason="Filter strike")
            detail = "timed out for 10 minutes"
        elif action == "timeout_1h":
            await member.timeout(timedelta(hours=1), reason="Filter strike")
            detail = "timed out for 1 hour"
        elif action == "kick":
            await member.kick(reason="Filter strike")
            detail = "kicked"
        elif action == "ban":
            await guild.ban(member, reason="Filter strike")
            detail = "banned"
    except discord.DiscordException:
        detail = f"{action.replace('_', ' ')} failed (missing permission?)"
    except Exception:
        detail = f"{action.replace('_', ' ')} failed"
    if action == "warn":
        detail = "warned"
    await send_log(guild, state, "Filter strike",
                   f"<@{member.id}> — strike {count}: {detail} "
                   f"(matched: {', '.join(packs)}).",
                   actor=member, channel_id=state.get("log_channel_id"))


async def _filterbot_check_message(message: discord.Message):
    """In-bot filter: delete + strike on a match, log-only on dry run.
    Applies to everyone except the bot itself — no staff exemption.
    Never raises."""
    if message.content.startswith(","):
        return
    guild = message.guild
    state = load_state(guild.id)
    cfg = filterbot_state(state)
    if not cfg.get("enabled"):
        return
    matches = filterbot_match(message.content, cfg)
    if not matches:
        return
    packs = sorted({m["pack"] for m in matches})
    severe = any(m["pack"] == "instant" for m in matches)
    if cfg.get("dry_run"):
        await send_log(guild, state, "Filter dry run",
                       f"<@{message.author.id}>'s message in {message.channel.mention} "
                       f"would have been removed — matched: {', '.join(packs)} "
                       f"({len(matches)} entr{'y' if len(matches) == 1 else 'ies'}).",
                       actor=message.author, channel_id=state.get("log_channel_id"))
        return
    try:
        await message.delete()
    except discord.DiscordException:
        pass
    action = filterbot_strike_action(cfg, message.author.id, severe=severe)
    save_state(guild.id, state)
    count = filterbot_strike_count(cfg, message.author.id)
    # DM the author a short reason (best-effort — closed DMs are fine).
    try:
        await _dm_user_best_effort(message.author, rnk_warning(
            "Message removed",
            f"Your message in **{guild.name}** was removed — it matched the "
            f"server filter ({', '.join(packs)}). Strike {count}: "
            f"{action.replace('_', ' ')}.",
            user=message.author))
    except Exception:
        pass
    await _filterbot_apply_strike(guild, state, message, action, count, packs)


def _stripstaff_track_message(message):
    """Record message activity for stripstaff. Saves at most once per
    10 minutes per user, so a busy channel doesn't rewrite the state
    file on every message."""
    guild = message.guild
    state = load_state(guild.id)
    cfg = stripstaff_state(state)
    if not cfg.get("enabled"):
        return
    now = datetime.now(timezone.utc)
    last = _parse_iso_timestamp(last_activity(cfg, message.author.id))
    if last is not None and (now - last) < timedelta(minutes=10):
        return
    record_activity(cfg, message.author.id, now)
    save_state(guild.id, state)


@client.event
async def on_guild_role_delete(role: discord.Role):
    """If a DM-eligible role is deleted, remove it from config and
    tell the admin in the log channel."""
    guild = role.guild
    state = load_state(guild.id)
    dm = dm_state(state)
    if int(role.id) not in [int(r) for r in (dm.get("eligible_roles") or [])] and \
            int(role.id) not in [int(r) for r in (dm.get("required_roles") or [])]:
        return
    dm["eligible_roles"] = [r for r in dm["eligible_roles"] if int(r) != int(role.id)]
    dm["required_roles"] = [r for r in (dm.get("required_roles") or []) if int(r) != int(role.id)]
    (dm.get("templates") or {}).pop(str(role.id), None)
    save_state(guild.id, state)
    await _log_dm(guild, state, "Eligible role deleted",
                  f"Role **{role.name}** was deleted, so it was removed from "
                  "the welcome-DM eligible / required roles.", AMBER)


@client.event
async def on_message(message: discord.Message):
    """Prefix commands (',') — Bot needs this to dispatch them.
    The in-bot filter and the stripstaff activity tracker run first
    (guild messages only, bots skipped); neither blocks command
    dispatch for clean messages."""
    if message.author.bot:
        return
    if message.guild is not None:
        try:
            await _filterbot_check_message(message)
        except Exception:
            pass
        try:
            _stripstaff_track_message(message)
        except Exception:
            pass
    await client.process_commands(message)


# ------------------------------------------------- role-gated DMs: admin --
# Slash + "," prefix commands, setup flow, and mass-DM broadcasts.
# Who can use them: ONLY the bot owner (OWNER_ID) or the server owner.
# Manage Server, staff roles and the /dmadminrole role no longer grant
# access on their own. The tree's global interaction_check + the bot's
# global prefix check enforce this on every command; the per-command
# checks below are defense in depth.

def _slash_dm_admin():
    async def predicate(interaction: discord.Interaction):
        if interaction.guild is None:
            return False
        return _is_dm_admin(interaction.user, interaction.guild,
                            load_state(interaction.guild_id))
    return app_commands.check(predicate)


def _prefix_dm_admin():
    async def predicate(ctx: commands.Context):
        if ctx.guild is None:
            return False
        return _is_dm_admin(ctx.author, ctx.guild, load_state(ctx.guild.id))
    return commands.check(predicate)


def _is_broadcast_admin(member, guild) -> bool:
    """Only the bot owner or the server owner - same as every other command."""
    return is_authorized(member, guild)


def _slash_broadcast_admin():
    async def predicate(interaction: discord.Interaction):
        return interaction.guild is not None and _is_broadcast_admin(
            interaction.user, interaction.guild)
    return app_commands.check(predicate)


def _prefix_broadcast_admin():
    async def predicate(ctx: commands.Context):
        return ctx.guild is not None and _is_broadcast_admin(ctx.author, ctx.guild)
    return commands.check(predicate)


def _dm_config_lines(guild, state) -> list:
    dm = dm_state(state)
    names = _role_names_map(guild)
    roles = [f"<@&{r}> ({names.get(int(r), '?')})" for r in dm.get("eligible_roles") or []]
    required = [f"<@&{r}> ({names.get(int(r), '?')})" for r in dm.get("required_roles") or []]
    templates = dm.get("templates") or {}
    default_tpl = template_text(templates.get("default")) or _default_dm_template(state, _partner_name(state))
    tpl_req = []
    for k in ["default"] + [k for k in templates if k != "default"]:
        req = get_template_required_roles(dm, k)
        if req:
            label = "default" if k == "default" else names.get(int(k), k)
            tpl_req.append(f"{label}: needs all of " + ", ".join(f"<@&{r}>" for r in req))
    lines = [
        f"Paused: {'yes' if dm.get('paused') else 'no'}",
        f"Welcome DM: {'on' if state.get('welcome_dm_enabled') else 'off'} • {welcome_dm_status_line(state)}",
        f"Eligible roles ({len(roles)}): " + (", ".join(roles) if roles else "none set"),
        f"Need all of: " + (", ".join(required) if required else "none — any one role triggers"),
        f"Template needs: " + ("; ".join(tpl_req) if tpl_req else "none"),
        f"Priority: first listed = highest",
        f"Timeout: {dm.get('pending_timeout_hours')}h",
        f"Log channel: <#{dm.get('log_channel_id')}>" if dm.get("log_channel_id") else "Log channel: not set (falls back to icon log channel)",
        f"Log webhook: {describe_log_webhook(state, dm.get('log_channel_id') or state.get('log_channel_id'))}",
        f"Admin role: <@&{dm.get('admin_role_id')}> (set — no access on its own)" if dm.get("admin_role_id") else "Admin role: not set",
        f"Shared roles (network): {'on' if dm.get('shared_roles') else 'off'}",
        f"Autoping: " + (f"on in " + ", ".join(f"<#{i}>" for i in autoping_channel_ids(autoping_state(state))) if autoping_state(state).get('enabled') and autoping_channel_ids(autoping_state(state)) else "off"),
        f"Footer: {dm.get('custom_footer') or 'default'}",
        f"Default template: {default_tpl[:200]}",
        f"Sent (all time): {len(dm.get('sent') or {})}  •  Pending: {len(dm.get('pending') or {})}",
    ]
    return lines


async def _reply_config(interaction_or_ctx, guild, state, user):
    lines = _dm_config_lines(guild, state)
    embed = rnk_status("DM config", "\n".join(lines), user=user)
    return embed


# ------------------------------------------------------------ setup flow ----

class _DMInteractionProxy:
    """Wraps an interaction so handlers can use .guild/.guild_id even
    when the interaction came from a DM (where both are None). The
    stored guild comes from the view/modal that created it."""
    def __init__(self, interaction, guild):
        self._interaction = interaction
        self.guild = guild
        self.guild_id = guild.id if guild is not None else None

    def __getattr__(self, name):
        return getattr(self._interaction, name)


class _TextModal(discord.ui.Modal):
    def __init__(self, title, label, placeholder="", default="", paragraph=False, on_submit=None, guild=None):
        super().__init__(title=title, timeout=300)
        self._on_submit = on_submit
        self.guild = guild
        self.input = discord.ui.TextInput(label=label, placeholder=placeholder,
                                          default=default, required=True,
                                          style=discord.TextStyle.paragraph if paragraph else discord.TextStyle.short)
        self.add_item(self.input)

    async def on_submit(self, interaction: discord.Interaction):
        guild = getattr(self, "guild", None) or interaction.guild
        if not is_authorized(interaction.user, guild):
            # Silently ignore unauthorized users — no denial reply.
            return
        await self._on_submit(_DMInteractionProxy(interaction, guild), self.input.value)


class _TemplateModal(discord.ui.Modal):
    def __init__(self, on_submit, guild=None):
        super().__init__(title="Set DM template", timeout=300)
        self._on_submit = on_submit
        self.guild = guild
        self.required_input = discord.ui.TextInput(
            label="Required roles (optional)",
            placeholder="e.g. 18+, female — 'none' to clear, empty = keep",
            required=False)
        self.add_item(self.required_input)
        self.role_input = discord.ui.TextInput(label="Role name, or 'default'",
                                               placeholder="default", required=True)
        self.msg_input = discord.ui.TextInput(label="Message",
                                              placeholder="Welcome to {server}, {user} — you picked {role}!",
                                              style=discord.TextStyle.paragraph, required=True)
        self.add_item(self.role_input)
        self.add_item(self.msg_input)

    async def on_submit(self, interaction: discord.Interaction):
        guild = getattr(self, "guild", None) or interaction.guild
        if not is_authorized(interaction.user, guild):
            # Silently ignore unauthorized users — no denial reply.
            return
        await self._on_submit(_DMInteractionProxy(interaction, guild),
                              self.role_input.value, self.msg_input.value,
                              self.required_input.value)


class _AuthorizedView(discord.ui.View):
    """Base view: only the bot owner or the server owner may use it."""

    def _guild(self, interaction: discord.Interaction):
        """The guild this view belongs to — the interaction's guild in
        a server, or the stored guild when the view was DM'd to the
        admin (interactions from a DM have no guild)."""
        return interaction.guild or getattr(self, "guild", None)

    def _guild_id(self, interaction: discord.Interaction):
        guild = self._guild(interaction)
        return guild.id if guild is not None else interaction.guild_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """Only the bot owner or the server owner may press these buttons/selects.
        Anyone else is totally ignored — no denial reply, no log entry."""
        return is_authorized(interaction.user, self._guild(interaction))


class NetworkSetupView(_AuthorizedView):
    """One simple panel: invite toggle, set message, link/unlink.
    Only the bot owner or the server owner can press anything
    (base-class check — anyone else is totally ignored)."""
    def __init__(self, guild):
        super().__init__(timeout=None)
        self.guild = guild
        state = load_state(guild.id)
        self._invite_btn = discord.ui.Button(
            label=f"Invite: {'on' if network_invite_enabled(state) else 'off'}",
            custom_id="network_setup_invite", style=discord.ButtonStyle.secondary)
        self._invite_btn.callback = self._on_toggle_invite
        self.add_item(self._invite_btn)
        msg_btn = discord.ui.Button(
            label="Set message", custom_id="network_setup_message",
            style=discord.ButtonStyle.secondary)
        msg_btn.callback = self._on_set_message
        self.add_item(msg_btn)
        self._link_btn = discord.ui.Button(
            label="Unlink" if state.get("partner_id") else "Link",
            custom_id="network_setup_link", style=discord.ButtonStyle.secondary)
        self._link_btn.callback = self._on_link_unlink
        self.add_item(self._link_btn)

    def _panel_embed(self, user):
        return build_network_setup_embed(self.guild, load_state(self.guild.id), user=user)

    async def _refresh(self, interaction: discord.Interaction):
        state = load_state(self._guild_id(interaction))
        self._invite_btn.label = f"Invite: {'on' if network_invite_enabled(state) else 'off'}"
        self._link_btn.label = "Unlink" if state.get("partner_id") else "Link"
        await interaction.response.edit_message(
            embed=self._panel_embed(interaction.user), view=self)

    async def _on_toggle_invite(self, interaction: discord.Interaction):
        gid = self._guild_id(interaction)
        state = load_state(gid)
        state["network_invite_on"] = not network_invite_enabled(state)
        save_state(gid, state)
        await send_log(self._guild(interaction), state,
                       "Partner invite " + ("on" if state["network_invite_on"] else "off"),
                       "Welcome DMs include the partner invite line." if state["network_invite_on"]
                       else "Welcome DMs don't mention the partner.",
                       actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
        await self._refresh(interaction)

    async def _on_set_message(self, interaction: discord.Interaction):
        state = load_state(self._guild_id(interaction))

        async def submit(it, value):
            st = load_state(it.guild_id)
            if value.strip().lower() == "clear":
                st["network_message"] = None
                save_state(it.guild_id, st)
                await send_log(it.guild, st, "Network message reset",
                               "Network message is back to the default.", actor=it.user,
                               channel_id=_dm_log_channel_id(st) or st.get("log_channel_id"))
                await it.response.send_message(embed=rnk_success(
                    "Network message reset",
                    f"Back to the default: {DEFAULT_NETWORK_MESSAGE}",
                    user=it.user), ephemeral=True)
                return
            if len(value.strip()) > NETWORK_MESSAGE_MAX_CHARS:
                await it.response.send_message(embed=rnk_error(
                    "Message too long", f"Keep the network message under {NETWORK_MESSAGE_MAX_CHARS} characters.",
                    user=it.user), ephemeral=True)
                return
            st["network_message"] = value.strip()
            save_state(it.guild_id, st)
            await send_log(it.guild, st, "Network message updated",
                           f"Network message is now: {st['network_message']}", actor=it.user,
                           channel_id=_dm_log_channel_id(st) or st.get("log_channel_id"))
            await it.response.send_message(embed=rnk_success(
                "Network message updated", st["network_message"],
                user=it.user), ephemeral=True)

        await interaction.response.send_modal(_TextModal(
            "Network message", "Message — {partner} {server} {user} {invite}, or 'clear'",
            placeholder=DEFAULT_NETWORK_MESSAGE,
            default=state.get("network_message") or "", paragraph=True,
            on_submit=submit, guild=self._guild(interaction)))

    async def _on_link_unlink(self, interaction: discord.Interaction):
        guild = self._guild(interaction)
        state = load_state(self._guild_id(interaction))
        if state.get("partner_id"):
            ok, partner_name = await _apply_network_unlink(guild, interaction.user)
            if ok:
                await self._refresh(interaction)
            else:
                await interaction.response.send_message(embed=rnk_error(
                    "Not linked", "This server isn't linked to anything.",
                    user=interaction.user), ephemeral=True)
            return

        async def submit(it, value):
            ok, display_name, _in_server = await _apply_network_link(
                it.guild, it.user, value)
            if not ok:
                await it.response.send_message(embed=rnk_error(
                    "Can't link that server", display_name, user=it.user), ephemeral=True)
                return
            await it.response.send_message(embed=rnk_success(
                "Servers linked", f"Network is now **{_network_name(load_state(it.guild_id), it.guild.name)}**.",
                user=it.user), ephemeral=True)

        await interaction.response.send_modal(_TextModal(
            "Link a partner server", "Invite link or server ID",
            placeholder="https://discord.gg/room",
            on_submit=submit, guild=guild))


class AutopingPanelView(_AuthorizedView):
    """Live autoping control panel (AutoPing-style): Set channel,
    Remove channel, Set message, Enable, Disable, Test. Every press
    refreshes the panel embed so it always shows the current status.
    No timeout — the panel stays live until the bot restarts. Only
    the bot owner or the server owner can press anything (base-class
    check)."""
    def __init__(self, guild):
        super().__init__(timeout=None)
        self.guild = guild
        sel = discord.ui.ChannelSelect(
            placeholder="Set channel — pick where new members get pinged",
            channel_types=[discord.ChannelType.text],
            custom_id="autoping_panel_channel")
        sel.callback = self._on_pick_channel
        self.add_item(sel)
        remove_sel = discord.ui.ChannelSelect(
            placeholder="Remove channel — pick one to remove",
            channel_types=[discord.ChannelType.text],
            custom_id="autoping_panel_remove_channel")
        remove_sel.callback = self._on_remove_channel
        self.add_item(remove_sel)

    def _panel_embed(self, user):
        return build_autoping_panel_embed(self.guild, load_state(self.guild.id), user=user)

    async def _refresh(self, interaction: discord.Interaction):
        await interaction.response.edit_message(
            embed=self._panel_embed(interaction.user), view=self)

    async def _on_pick_channel(self, interaction: discord.Interaction):
        channel = self._channel_select_values(interaction)
        if channel is None:
            return
        state = load_state(self._guild_id(interaction))
        cfg = autoping_state(state)
        result = autoping_add_channel(cfg, channel.id)
        if result == "full":
            await interaction.response.send_message(embed=rnk_error(
                "Already 2 channels", "Remove one first — `/autoping channels remove #channel`.",
                user=interaction.user), ephemeral=True)
            return
        cfg["enabled"] = True
        save_state(self._guild_id(interaction), state)
        await send_log(self._guild(interaction), state, "Autoping set",
                       f"New members will be pinged in {channel.mention}.",
                       actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
        await self._refresh(interaction)

    async def _on_remove_channel(self, interaction: discord.Interaction):
        channel = self._channel_select_values(interaction)
        if channel is None:
            return
        gid = self._guild_id(interaction)
        state = load_state(gid)
        cfg = autoping_state(state)
        if not autoping_remove_channel(cfg, channel.id):
            await interaction.response.send_message(embed=rnk_error(
                "Not set", f"{channel.mention} isn't an autoping channel.",
                user=interaction.user), ephemeral=True)
            return
        save_state(gid, state)
        remaining = autoping_channel_ids(cfg)
        desc = f"Removed {channel.mention}."
        if not remaining:
            desc += " No channels left — autoping is off now."
        else:
            desc += " Still pinging in " + ", ".join(f"<#{i}>" for i in remaining) + "."
        await send_log(self._guild(interaction), state, "Autoping channel removed",
                       desc, actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
        await self._refresh(interaction)

    def _channel_select_values(self, interaction: discord.Interaction):
        """The channel picked in the panel's ChannelSelect, or None.
        Values arrive as Channel objects on interaction.data."""
        values = (interaction.data or {}).get("values") or []
        if not values:
            return None
        guild = self._guild(interaction)
        get_channel = getattr(guild, "get_channel", None)
        if callable(get_channel):
            return get_channel(int(values[0]))
        return None

    @discord.ui.button(label="Set message", style=discord.ButtonStyle.secondary,
                       custom_id="autoping_panel_message")
    async def message_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        state = load_state(self._guild_id(interaction))
        cfg = autoping_state(state)
        current = cfg.get("message") or AUTOPING_DEFAULT_MESSAGE
        guild = self._guild(interaction)

        async def submit(it, value):
            st = load_state(it.guild_id)
            c = autoping_state(st)
            try:
                warning = validate_welcome_message(value)
            except ValueError as e:
                await it.response.send_message(
                    embed=rnk_error("Invalid message", str(e), user=it.user), ephemeral=True)
                return
            c["message"] = value
            save_state(it.guild_id, st)
            await send_log(it.guild, st, "Autoping message updated",
                           f"New autoping message: {value[:200]}",
                           actor=it.user,
                           channel_id=_dm_log_channel_id(st) or st.get("log_channel_id"))
            desc = "Autoping message updated."
            if warning:
                desc += f"\n{warning}"
            await it.response.send_message(
                embed=rnk_success("Message updated", desc, user=it.user), ephemeral=True)

        await interaction.response.send_modal(_TextModal(
            "Autoping message", "Message — {user} {name} {server} {members}",
            placeholder="{user} welcome to {server}!", default=current,
            paragraph=True, on_submit=submit, guild=guild))

    @discord.ui.button(label="Enable", style=discord.ButtonStyle.secondary,
                       custom_id="autoping_panel_enable")
    async def enable_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        state = load_state(self._guild_id(interaction))
        cfg = autoping_state(state)
        if not autoping_channel_ids(cfg):
            await interaction.response.send_message(embed=rnk_error(
                "No channel set", "Pick a channel first — use the dropdown above.",
                user=interaction.user), ephemeral=True)
            return
        cfg["enabled"] = True
        save_state(self._guild_id(interaction), state)
        await self._refresh(interaction)

    @discord.ui.button(label="Disable", style=discord.ButtonStyle.secondary,
                       custom_id="autoping_panel_disable")
    async def disable_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        state = load_state(self._guild_id(interaction))
        autoping_state(state)["enabled"] = False
        save_state(self._guild_id(interaction), state)
        await self._refresh(interaction)

    @discord.ui.button(label="Test", style=discord.ButtonStyle.primary,
                       custom_id="autoping_panel_test")
    async def test_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        guild = self._guild(interaction)
        state = load_state(self._guild_id(interaction))
        result, was_disabled = await simulate_autoping(guild, state, interaction.user)
        await self._reply_simulate(interaction, guild, state, result, was_disabled)

    async def _reply_simulate(self, interaction, guild, state, result, was_disabled):
        """Ephemeral reply for a panel Test press."""
        is_error, title, desc = simulate_reply_text(state, result, was_disabled)
        embed = (rnk_error(title, desc, user=interaction.user) if is_error
                 else rnk_success(title, desc, user=interaction.user))
        await interaction.response.send_message(embed=embed, ephemeral=True)


def set_eligible_roles(dm: dict, chosen) -> list:
    """Apply a role-picker pick to eligible_roles: keep the existing
    priority order for roles already listed, append new ones, cap 25."""
    chosen = [int(r) for r in chosen]
    dm["eligible_roles"] = [r for r in dm.get("eligible_roles") or [] if r in chosen] + \
        [r for r in chosen if r not in (dm.get("eligible_roles") or [])]
    dm["eligible_roles"] = dm["eligible_roles"][:DM_MAX_ROLES]
    return dm["eligible_roles"]


def set_required_roles(dm: dict, chosen) -> list:
    """Apply a role-picker pick to required_roles (AND gate), cap 5.
    An empty pick clears the gate (back to any-eligible-role)."""
    dm["required_roles"] = [int(r) for r in chosen][:DM_MAX_REQUIRED_ROLES]
    return dm["required_roles"]


def remove_eligible_roles(dm: dict, role_ids) -> list:
    """Remove roles from the DM-eligible list, leaving no stale
    references behind: the roles are dropped from eligible_roles,
    from required_roles (the AND gate), and any per-role template
    for them is deleted. Removing a role that isn't eligible is a
    no-op. If the eligible list ends up empty, the required-roles
    gate is cleared too — required roles alone can trigger a DM, so
    leaving them set would mean DMs still go out with 'no roles
    set'. Returns the remaining eligible roles."""
    remove = {int(r) for r in role_ids}
    dm["eligible_roles"] = [r for r in dm.get("eligible_roles") or [] if int(r) not in remove]
    dm["required_roles"] = [r for r in dm.get("required_roles") or [] if int(r) not in remove]
    templates = dm.get("templates") or {}
    for rid in remove:
        templates.pop(str(rid), None)
    if not dm["eligible_roles"]:
        dm["required_roles"] = []
    return dm["eligible_roles"]


def _dm_summary_lines(guild, state) -> list:
    """Short /dmsetup status: a few lines, not the full config dump.
    The full line-by-line config still lives in _dm_config_lines
    (used by /dmconfig and the preview step)."""
    dm = dm_state(state)
    roles = [f"<@&{r}>" for r in dm.get("eligible_roles") or []]
    required = [f"<@&{r}>" for r in dm.get("required_roles") or []]
    templates = dm.get("templates") or {}
    default_tpl = template_text(templates.get("default")) or _default_dm_template(state, _partner_name(state))
    log = f"<#{dm.get('log_channel_id')}>" if dm.get("log_channel_id") else "not set"
    ap = autoping_state(state)
    ap_ids = autoping_channel_ids(ap)
    ap_text = ", ".join(f"<#{i}>" for i in ap_ids)
    ap_line = "Autoping: off"
    if ap.get("enabled") and ap_ids:
        ap_line = f"Autoping: on in {ap_text}"
    elif ap_ids:
        ap_line = f"Autoping: off (channels {ap_text} set)"
    return [
        "Roles: " + (", ".join(roles) if roles else "none set — nobody gets a DM yet"),
        "Need all of: " + (", ".join(required) if required else "none — any one role triggers"),
        f"Message: {default_tpl[:120]}",
        f"Timeout: {dm.get('pending_timeout_hours')}h  •  Log: {log}  •  Network: {_network_name(state, guild.name)}",
        f"Sent: {len(dm.get('sent') or {})}  •  Pending: {len(dm.get('pending') or {})}" +
        ("  •  Paused" if dm.get("paused") else ""),
        ap_line,
    ]


class DmSetupView(_AuthorizedView):
    """Interactive /dmsetup flow. 5-minute timeout, ephemeral replies.
    Main menu with 3 steps + confirm — every feature from the old
    9-control flow is still here, grouped so there's one screen per job:
    1) Roles = eligible roles + required roles (AND gate) + priority;
    2) Message = per-role + default templates + footer;
    3) Settings = timeout + log channel + network name (defaults are
    pre-filled, so most setups can skip this step entirely).
    Then Preview & confirm, as before."""
    def __init__(self, guild):
        super().__init__(timeout=300)
        self.guild = guild

    def _summary_embed(self, user):
        state = load_state(self.guild.id)
        return rnk_status("DM setup", "\n".join(_dm_summary_lines(self.guild, state)), user=user)

    @discord.ui.button(label="1) Roles", style=discord.ButtonStyle.secondary)
    async def roles_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = DmRolesStepView(self.guild)
        await interaction.response.edit_message(embed=view._step_embed(interaction.user), view=view)

    @discord.ui.button(label="2) Message", style=discord.ButtonStyle.secondary)
    async def message_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = DmMessageStepView(self.guild)
        await interaction.response.edit_message(embed=view._step_embed(interaction.user), view=view)

    @discord.ui.button(label="3) Settings", style=discord.ButtonStyle.secondary)
    async def settings_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        view = DmSettingsStepView(self.guild)
        await interaction.response.edit_message(embed=view._step_embed(interaction.user), view=view)

    @discord.ui.button(label="Preview & confirm", style=discord.ButtonStyle.primary)
    async def preview_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        state = load_state(self._guild_id(interaction))
        dm = dm_state(state)
        guild = self._guild(interaction)
        sample = render_dm_template(
            template_text((dm.get("templates") or {}).get("default")) or _default_dm_template(state, _partner_name(state)),
            interaction.user.mention, interaction.user.name, guild.name,
            guild.member_count or 0, _partner_name(state),
            ( _role_names_map(guild).get(int((dm.get("eligible_roles") or [0])[0]), "") if dm.get("eligible_roles") else ""),
            datetime.now(timezone.utc))
        embed = rnk_info("DM setup — preview",
                         "Sample DM (you as the member):\n" + sample +
                         "\n\n" + "\n".join(_dm_summary_lines(guild, state)),
                         user=interaction.user)
        await interaction.response.send_message(embed=embed, view=DmConfirmView(guild), ephemeral=True)


class DmRolesStepView(_AuthorizedView):
    """Step 1: eligible roles + required roles on one screen.
    Required roles are picked here too (second dropdown); a member
    needs ALL of them before the DM sends. Empty = any eligible
    role triggers, as before. Roles are removed with the 'Remove
    roles' dropdown (it lists only the currently eligible roles)
    or the 'Clear all eligible' button."""
    def __init__(self, guild):
        super().__init__(timeout=300)
        self.guild = guild
        # Removal dropdown: only the currently eligible roles, so the
        # user ticks exactly the ones to drop. No eligible roles =
        # nothing to remove, so the dropdown is left out entirely
        # (a Select with no options can't render).
        names = {int(r.id): r.name for r in getattr(guild, "roles", []) or []}
        state = load_state(guild.id)
        eligible = dm_state(state).get("eligible_roles") or []
        if eligible:
            sel = discord.ui.Select(
                placeholder="Remove roles — tick roles to stop DMing",
                min_values=1, max_values=min(25, len(eligible)),
                options=[discord.SelectOption(
                    label=names.get(int(r), f"Role {r}")[:100],
                    value=str(int(r)),
                    description="Stop DMing members with this role")
                    for r in eligible])
            sel.callback = self._on_remove_roles
            self.add_item(sel)

    async def _on_remove_roles(self, interaction: discord.Interaction):
        values = (interaction.data or {}).get("values") or []
        state = load_state(self._guild_id(interaction))
        remove_eligible_roles(dm_state(state), [int(v) for v in values])
        save_state(self._guild_id(interaction), state)
        await send_log(self._guild(interaction), state, "Eligible roles removed",
                       "Removed: " + ", ".join(f"<@&{v}>" for v in values) + ".",
                       actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
        # Rebuild the view so the removal dropdown lists only the
        # roles that are still eligible.
        view = DmRolesStepView(self._guild(interaction))
        await interaction.response.edit_message(embed=view._step_embed(interaction.user), view=view)

    def _step_embed(self, user):
        state = load_state(self.guild.id)
        dm = dm_state(state)
        names = _role_names_map(self.guild)
        roles = [f"<@&{r}>" for r in dm.get("eligible_roles") or []]
        required = [f"<@&{r}>" for r in dm.get("required_roles") or []]
        lines = [
            "Eligible: " + (", ".join(roles) if roles else "none set — nobody gets a DM yet"),
            "Need all of: " + (", ".join(required) if required else "none — any one role triggers"),
            "Priority: first listed = highest.",
        ]
        if roles:
            lines.append("Remove: tick roles above, or tap 'Clear all eligible'.")
        return rnk_status("DM setup — 1) Roles", "\n".join(lines), user=user)

    async def _back(self, interaction: discord.Interaction):
        view = DmSetupView(self.guild)
        await interaction.response.edit_message(embed=view._summary_embed(interaction.user), view=view)

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Eligible roles — who gets a DM (up to 25)",
                       min_values=0, max_values=25)
    async def pick_roles(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        state = load_state(self._guild_id(interaction))
        set_eligible_roles(dm_state(state), [int(r.id) for r in select.values])
        save_state(self._guild_id(interaction), state)
        await send_log(self._guild(interaction), state, "Eligible roles updated",
                       "Eligible roles: " + ", ".join(f"<@&{r.id}>" for r in select.values) + "."
                       if select.values else "Eligible roles cleared — nobody gets a DM.",
                       actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
        await interaction.response.edit_message(embed=self._step_embed(interaction.user), view=self)

    @discord.ui.select(cls=discord.ui.RoleSelect, placeholder="Required roles — member needs ALL of them (up to 5)",
                       min_values=0, max_values=5)
    async def pick_required_roles(self, interaction: discord.Interaction, select: discord.ui.RoleSelect):
        state = load_state(self._guild_id(interaction))
        # Empty selection clears the gate (back to any-eligible-role).
        set_required_roles(dm_state(state), [int(r.id) for r in select.values])
        save_state(self._guild_id(interaction), state)
        await send_log(self._guild(interaction), state, "Required roles updated",
                       "Member needs ALL of: " + ", ".join(f"<@&{r.id}>" for r in select.values) + "."
                       if select.values else "Required-roles gate cleared — any eligible role triggers.",
                       actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
        await interaction.response.edit_message(embed=self._step_embed(interaction.user), view=self)

    @discord.ui.button(label="Priority order", style=discord.ButtonStyle.secondary)
    async def priority_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        state = load_state(self._guild_id(interaction))
        dm = dm_state(state)
        names = _role_names_map(self._guild(interaction))
        current = ", ".join(names.get(int(r), str(r)) for r in dm.get("eligible_roles") or [])

        async def submit(it, value):
            st = load_state(it.guild_id)
            d = dm_state(st)
            wanted = [p.strip() for p in value.split(",") if p.strip()]
            by_name = {names.get(int(r), "").lower(): int(r) for r in d.get("eligible_roles") or []}
            ordered = [by_name[p.lower()] for p in wanted if p.lower() in by_name]
            ordered += [r for r in d.get("eligible_roles") or [] if r not in ordered]
            d["eligible_roles"] = ordered
            save_state(it.guild_id, st)
            await send_log(it.guild, st, "Priority order updated",
                           "First = highest priority.", actor=it.user,
                           channel_id=_dm_log_channel_id(st) or st.get("log_channel_id"))
            await it.response.send_message(embed=rnk_success("Priority updated", "First = highest priority.", user=it.user), ephemeral=True)

        await interaction.response.send_modal(_TextModal(
            "Priority order", "Roles in priority order, comma-separated",
            placeholder="Role A, Role B, Role C", default=current, paragraph=True, on_submit=submit, guild=self._guild(interaction)))

    @discord.ui.button(label="Clear all eligible", style=discord.ButtonStyle.danger)
    async def clear_all_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        state = load_state(self._guild_id(interaction))
        dm = dm_state(state)
        remove_eligible_roles(dm, list(dm.get("eligible_roles") or []))
        save_state(self._guild_id(interaction), state)
        await send_log(self._guild(interaction), state, "Eligible roles cleared",
                       "All eligible roles removed — nobody gets a DM.",
                       actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
        # Rebuild the view: with no eligible roles left there is no
        # removal dropdown to show.
        view = DmRolesStepView(self._guild(interaction))
        await interaction.response.edit_message(embed=view._step_embed(interaction.user), view=view)

    @discord.ui.button(label="← Back", style=discord.ButtonStyle.secondary)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._back(interaction)


class DmMessageStepView(_AuthorizedView):
    """Step 2: templates (per-role + default) and footer on one screen."""
    def __init__(self, guild):
        super().__init__(timeout=300)
        self.guild = guild

    def _step_embed(self, user):
        state = load_state(self.guild.id)
        dm = dm_state(state)
        templates = dm.get("templates") or {}
        default_tpl = template_text(templates.get("default")) or _default_dm_template(state, _partner_name(state))
        per_role = [k for k in templates if k != "default"]
        names = _role_names_map(self.guild)
        req_lines = []
        for k in ["default"] + per_role:
            req = get_template_required_roles(dm, k)
            if req:
                label = "default" if k == "default" else names.get(int(k), k)
                req_lines.append(f"{label}: needs all of " + ", ".join(f"<@&{r}>" for r in req))
        lines = [
            f"Default template: {default_tpl[:200]}",
            f"Per-role templates: {len(per_role)} set",
            f"Footer: {dm.get('custom_footer') or 'default'}",
        ]
        if req_lines:
            lines.append("Needs: " + "; ".join(req_lines))
        return rnk_status("DM setup — 2) Message", "\n".join(lines), user=user)

    async def _back(self, interaction: discord.Interaction):
        view = DmSetupView(self.guild)
        await interaction.response.edit_message(embed=view._summary_embed(interaction.user), view=view)

    @discord.ui.button(label="Template", style=discord.ButtonStyle.secondary)
    async def template_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        async def submit(it, role_text, message, required_text=""):
            st = load_state(it.guild_id)
            d = dm_state(st)
            cleaned, had_ping = sanitize_dm_text(message)
            try:
                validate_welcome_message(cleaned)
            except ValueError as e:
                await it.response.send_message(embed=rnk_error("Invalid template", str(e), user=it.user), ephemeral=True)
                return
            names = _role_names_map(it.guild)
            if role_text.strip().lower() == "default":
                key = "default"
                set_template_text(d, "default", cleaned)
                st["welcome_dm_message"] = cleaned
            else:
                match = [rid for rid, n in names.items() if n.lower() == role_text.strip().lower()]
                if not match:
                    await it.response.send_message(embed=rnk_error("Role not found", f"No role called '{role_text}'. Use 'default' or an exact role name.", user=it.user), ephemeral=True)
                    return
                key = str(match[0])
                set_template_text(d, key, cleaned)
            req_text = (required_text or "").strip()
            if req_text.lower() == "none":
                set_template_required_roles(d, key, [])
            elif req_text:
                by_name = {n.lower(): rid for rid, n in names.items()}
                wanted = [w.strip() for w in req_text.split(",") if w.strip()]
                missing = [w for w in wanted if w.lower() not in by_name]
                if missing:
                    await it.response.send_message(embed=rnk_error("Role not found", f"No role called '{missing[0]}'.", user=it.user), ephemeral=True)
                    return
                set_template_required_roles(d, key, [by_name[w.lower()] for w in wanted])
            save_state(it.guild_id, st)
            warn = " (@everyone/@here became plain text.)" if had_ping else ""
            await send_log(it.guild, st, "Template saved",
                           f"Template for **{role_text}** updated.", actor=it.user,
                           channel_id=_dm_log_channel_id(st) or st.get("log_channel_id"))
            await it.response.send_message(embed=rnk_success("Template saved", f"Template for **{role_text}** saved.{warn}", user=it.user), ephemeral=True)

        await interaction.response.send_modal(_TemplateModal(submit, guild=self._guild(interaction)))

    @discord.ui.button(label="Footer", style=discord.ButtonStyle.secondary)
    async def footer_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        async def submit(it, value):
            st = load_state(it.guild_id)
            cleaned, _ = sanitize_dm_text(value)
            dm_state(st)["custom_footer"] = cleaned.strip() or None
            save_state(it.guild_id, st)
            await send_log(it.guild, st, "DM footer updated",
                           "Custom DM footer saved (empty = default).", actor=it.user,
                           channel_id=_dm_log_channel_id(st) or st.get("log_channel_id"))
            await it.response.send_message(embed=rnk_success("Footer updated", "Custom DM footer saved (empty = default).", user=it.user), ephemeral=True)

        await interaction.response.send_modal(_TextModal(
            "DM footer", "Custom footer for role-gated DMs (empty = default)",
            placeholder="e.g. 🪄 • {server}", paragraph=True, on_submit=submit, guild=self._guild(interaction)))

    @discord.ui.button(label="← Back", style=discord.ButtonStyle.secondary)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._back(interaction)


class DmSettingsStepView(_AuthorizedView):
    """Step 3: timeout, log channel, network name on one screen.
    Defaults are pre-filled (timeout / network name modals open with
    the current value), so most setups can skip this step entirely."""
    def __init__(self, guild):
        super().__init__(timeout=300)
        self.guild = guild

    def _step_embed(self, user):
        state = load_state(self.guild.id)
        dm = dm_state(state)
        log = f"<#{dm.get('log_channel_id')}>" if dm.get("log_channel_id") else "not set (falls back to icon log channel)"
        return rnk_status("DM setup — 3) Settings", "\n".join([
            f"Timeout: {dm.get('pending_timeout_hours')}h (pending DMs expire after this)",
            f"Log channel: {log}",
            f"Log webhook: {describe_log_webhook(state, dm.get('log_channel_id') or state.get('log_channel_id'))}",
            f"Network name: {_network_name(state, self.guild.name)}",
            "Defaults are already filled in — change only what you need.",
        ]), user=user)

    async def _back(self, interaction: discord.Interaction):
        view = DmSetupView(self.guild)
        await interaction.response.edit_message(embed=view._summary_embed(interaction.user), view=view)

    @discord.ui.select(cls=discord.ui.ChannelSelect, placeholder="Log channel",
                       channel_types=[discord.ChannelType.text], min_values=0, max_values=1)
    async def pick_log(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        state = load_state(self._guild_id(interaction))
        dm = dm_state(state)
        old_id = dm.get("log_channel_id")
        new_id = int(select.values[0].id) if select.values else None
        if old_id and old_id != new_id:
            await _delete_log_webhook(self._guild(interaction), state, old_id)
        dm["log_channel_id"] = new_id
        save_state(self._guild_id(interaction), state)
        if new_id:
            # Creates 🪄's own webhook in the new channel on the spot.
            await send_log(self._guild(interaction), state, "Log channel updated",
                           f"DM logs will go to <#{new_id}>.", actor=interaction.user,
                           channel_id=new_id)
        await interaction.response.edit_message(embed=self._step_embed(interaction.user), view=self)

    @discord.ui.button(label="Timeout", style=discord.ButtonStyle.secondary)
    async def timeout_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        state = load_state(self._guild_id(interaction))
        dm = dm_state(state)

        async def submit(it, value):
            try:
                hours = validate_dm_timeout(value)
            except ValueError as e:
                await it.response.send_message(embed=rnk_error("Invalid timeout", str(e), user=it.user), ephemeral=True)
                return
            st = load_state(it.guild_id)
            dm_state(st)["pending_timeout_hours"] = hours
            save_state(it.guild_id, st)
            await send_log(it.guild, st, "Timeout updated",
                           f"Pending DMs expire after {hours}h.", actor=it.user,
                           channel_id=_dm_log_channel_id(st) or st.get("log_channel_id"))
            await it.response.send_message(embed=rnk_success("Timeout updated", f"Pending DMs expire after **{hours}h**.", user=it.user), ephemeral=True)

        await interaction.response.send_modal(_TextModal(
            "Pending timeout", "Hours before a pending DM expires",
            placeholder="72", default=str(dm.get("pending_timeout_hours") or 72), on_submit=submit, guild=self._guild(interaction)))

    @discord.ui.button(label="Network name", style=discord.ButtonStyle.secondary)
    async def network_name_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        state = load_state(self._guild_id(interaction))

        async def submit(it, value):
            st = load_state(it.guild_id)
            if value.strip().lower() == "clear":
                st["network_name"] = None
            else:
                if len(value.strip()) > 100:
                    await it.response.send_message(embed=rnk_error("Name too long", "Keep the network name under 100 characters.", user=it.user), ephemeral=True)
                    return
                st["network_name"] = value.strip()
            save_state(it.guild_id, st)
            await send_log(it.guild, st, "Network name updated",
                           f"Network is now **{_network_name(st, it.guild.name)}**.", actor=it.user,
                           channel_id=_dm_log_channel_id(st) or st.get("log_channel_id"))
            await it.response.send_message(embed=rnk_success(
                "Network name updated",
                f"Network is now **{_network_name(st, it.guild.name)}**. It shows in /network status, network announcements, and the join-DM footer when linked.",
                user=it.user), ephemeral=True)

        await interaction.response.send_modal(_TextModal(
            "Network name", "Custom network name, or 'clear' to reset",
            placeholder="Fugazi × /room", default=state.get("network_name") or "", on_submit=submit, guild=self._guild(interaction)))

    @discord.ui.button(label="← Back", style=discord.ButtonStyle.secondary)
    async def back_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._back(interaction)


class DmConfirmView(_AuthorizedView):
    def __init__(self, guild):
        super().__init__(timeout=300)
        self.guild = guild

    @discord.ui.button(label="Confirm — go live", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        state = load_state(self._guild_id(interaction))
        dm_state(state)["paused"] = False
        save_state(self._guild_id(interaction), state)
        await send_log(self._guild(interaction), state, "DM system live",
                       "Role-gated welcome DMs are on.", actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
        await interaction.response.edit_message(embed=rnk_success(
            "DM system live", "Role-gated DMs are on.",
            user=interaction.user), view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(embed=rnk_info(
            "Setup cancelled", "Nothing turned on. Your settings are kept.",
            user=interaction.user), view=None)


# ------------------------------------------------------- slash: dm setup ---

@tree.command(name="dmsetup", description="Interactive setup for role-gated welcome DMs")
@_slash_dm_admin()
async def dmsetup_slash(interaction: discord.Interaction):
    state = load_state(interaction.guild_id)
    embed = rnk_status("DM setup", "\n".join(_dm_summary_lines(interaction.guild, state)), user=interaction.user)
    await interaction.response.send_message(embed=embed, view=DmSetupView(interaction.guild), ephemeral=True)


@client.command(name="dmsetup")
@_prefix_dm_admin()
async def dmsetup_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    embed = rnk_status("DM setup", "\n".join(_dm_summary_lines(ctx.guild, state)), user=ctx.author)
    await _prefix_reply(ctx, embed=embed, view=DmSetupView(ctx.guild))


# ---------------------------------------------------------- /autoping ------
# Ping new members in a channel when they join. Off by default.
# Separate from welcome DMs (those go to the member's DMs) — both
# can be on at once. Bot owner + server owner only, like everything.

autoping_group = app_commands.Group(name="autoping", description="Ping new members in a channel when they join")


@autoping_group.command(name="set", description="Set the autoping channel and message (turns autoping on)")
@app_commands.describe(channel="Channel to ping new members in",
                        message="Custom message — {user} {name} {server} {members}. Empty = default")
@_slash_dm_admin()
async def autoping_set_slash(interaction: discord.Interaction, channel: discord.TextChannel, message: str = None):
    state = load_state(interaction.guild_id)
    cfg = autoping_state(state)
    warning = None
    if message:
        try:
            warning = validate_welcome_message(message)
        except ValueError as e:
            await interaction.response.send_message(embed=rnk_error("Invalid message", str(e), user=interaction.user), ephemeral=True)
            return
        cfg["message"] = message
    if autoping_add_channel(cfg, channel.id) == "full":
        await interaction.response.send_message(embed=rnk_error(
            "Already 2 channels", "Remove one first — `/autoping channels remove #channel`.",
            user=interaction.user), ephemeral=True)
        return
    cfg["enabled"] = True
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "Autoping set",
                   f"New members will be pinged in {channel.mention}.",
                   actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    desc = "New members get pinged in " + ", ".join(f"<#{i}>" for i in autoping_channel_ids(cfg)) + "."
    if warning:
        desc += f"\n{warning}"
    await interaction.response.send_message(embed=rnk_success("Autoping on", desc, user=interaction.user), ephemeral=True)


@autoping_group.command(name="enable", description="Turn autoping on (needs a channel set first)")
@_slash_dm_admin()
async def autoping_enable_slash(interaction: discord.Interaction):
    state = load_state(interaction.guild_id)
    cfg = autoping_state(state)
    if not autoping_channel_ids(cfg):
        await interaction.response.send_message(embed=rnk_error(
            "No channel set", "Set a channel first — `/autoping set #channel`.",
            user=interaction.user), ephemeral=True)
        return
    cfg["enabled"] = True
    save_state(interaction.guild_id, state)
    await interaction.response.send_message(embed=rnk_success(
        "Autoping on", "New members get pinged in " + ", ".join(f"<#{i}>" for i in autoping_channel_ids(cfg)) + ".",
        user=interaction.user), ephemeral=True)


@autoping_group.command(name="disable", description="Turn autoping off (channel and message are kept)")
@_slash_dm_admin()
async def autoping_disable_slash(interaction: discord.Interaction):
    state = load_state(interaction.guild_id)
    cfg = autoping_state(state)
    cfg["enabled"] = False
    save_state(interaction.guild_id, state)
    await interaction.response.send_message(embed=rnk_success(
        "Autoping off", "New members won't be pinged. Your channel and message are kept.",
        user=interaction.user), ephemeral=True)


@autoping_group.command(name="status", description="Show the autoping channel, message and whether it's on")
@_slash_dm_admin()
async def autoping_status_slash(interaction: discord.Interaction):
    state = load_state(interaction.guild_id)
    await interaction.response.send_message(embed=rnk_status(
        "Autoping", "\n".join(_autoping_status_lines(interaction.guild, state)),
        user=interaction.user), ephemeral=True)


@autoping_group.command(name="channels", description="List, add or remove autoping channels (max 2)")
@app_commands.describe(action="list, add or remove a channel",
                        channel="Channel to add or remove (not needed for list)")
@app_commands.choices(action=[app_commands.Choice(name="list", value="list"),
                              app_commands.Choice(name="add", value="add"),
                              app_commands.Choice(name="remove", value="remove")])
@_slash_dm_admin()
async def autoping_channels_slash(interaction: discord.Interaction, action: str, channel: discord.TextChannel = None):
    state = load_state(interaction.guild_id)
    cfg = autoping_state(state)
    is_error, title, desc = autoping_channels_action(cfg, action, channel.id if channel else None)
    if not is_error:
        save_state(interaction.guild_id, state)
        await send_log(interaction.guild, state, "Autoping channels",
                       desc, actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    embed = (rnk_error(title, desc, user=interaction.user) if is_error
             else rnk_success(title, desc, user=interaction.user))
    await interaction.response.send_message(embed=embed, ephemeral=True)


@autoping_group.command(name="panel", description="Post the autoping setup panel (channel, message, on/off, test)")
@app_commands.describe(channel="Channel to post the panel in — current channel if empty")
@_slash_dm_admin()
async def autoping_panel_slash(interaction: discord.Interaction, channel: discord.TextChannel = None):
    target = channel or interaction.channel
    state = load_state(interaction.guild_id)
    view = AutopingPanelView(interaction.guild)
    try:
        await target.send(embed=build_autoping_panel_embed(interaction.guild, state, user=interaction.user), view=view)
    except discord.DiscordException:
        await interaction.response.send_message(embed=rnk_error(
            "Couldn't post the panel", f"Check I can send messages in {target.mention}.",
            user=interaction.user), ephemeral=True)
        return
    await interaction.response.send_message(embed=rnk_success(
        "Panel posted", f"Autoping panel is live in {target.mention}.",
        user=interaction.user), ephemeral=True)


@autoping_group.command(name="simulate", description="Test ping exactly as if a member had just joined")
@app_commands.describe(user="Member to simulate — yourself if empty")
@_slash_dm_admin()
async def autoping_simulate_slash(interaction: discord.Interaction, user: discord.User = None):
    target = _member_like(user or interaction.user, interaction.guild)
    state = load_state(interaction.guild_id)
    result, was_disabled = await simulate_autoping(interaction.guild, state, target)
    await send_log(interaction.guild, state, "Autoping simulated",
                   f"Test ping for {target.mention} — {result}."
                   + (" Preview only — autoping is off." if was_disabled else ""),
                   actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    is_error, title, desc = simulate_reply_text(state, result, was_disabled)
    embed = (rnk_error(title, desc, user=interaction.user) if is_error
             else rnk_success(title, desc, user=interaction.user))
    await interaction.response.send_message(embed=embed, ephemeral=True)


tree.add_command(autoping_group)


@client.group(name="autoping", invoke_without_command=True)
@_prefix_dm_admin()
async def autoping_prefix(ctx: commands.Context):
    await _prefix_reply(ctx, embed=rnk_info(
        "autoping",
        "Usage: `,autoping set #channel [message]` / `,autoping enable` / "
        "`,autoping disable` / `,autoping status` / `,autoping channels list|add|remove [#channel]` / "
        "`,autoping panel [#channel]` / `,autoping simulate [@user]`",
        user=ctx.author))


@autoping_prefix.command(name="set")
@_prefix_dm_admin()
async def autoping_set_prefix(ctx: commands.Context, channel: discord.TextChannel, *, message: str = ""):
    state = load_state(ctx.guild.id)
    cfg = autoping_state(state)
    warning = None
    if message.strip():
        try:
            warning = validate_welcome_message(message)
        except ValueError as e:
            await _prefix_reply(ctx, embed=rnk_error("Invalid message", str(e), user=ctx.author))
            return
        cfg["message"] = message
    if autoping_add_channel(cfg, channel.id) == "full":
        await _prefix_reply(ctx, embed=rnk_error(
            "Already 2 channels", "Remove one first — `,autoping channels remove #channel`.",
            user=ctx.author))
        return
    cfg["enabled"] = True
    save_state(ctx.guild.id, state)
    await send_log(ctx.guild, state, "Autoping set",
                   f"New members will be pinged in {channel.mention}.",
                   actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    desc = "New members get pinged in " + ", ".join(f"<#{i}>" for i in autoping_channel_ids(cfg)) + "."
    if warning:
        desc += f"\n{warning}"
    await _prefix_reply(ctx, embed=rnk_success("Autoping on", desc, user=ctx.author))


@autoping_prefix.command(name="enable")
@_prefix_dm_admin()
async def autoping_enable_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    cfg = autoping_state(state)
    if not autoping_channel_ids(cfg):
        await _prefix_reply(ctx, embed=rnk_error(
            "No channel set", "Set a channel first — `,autoping set #channel`.",
            user=ctx.author))
        return
    cfg["enabled"] = True
    save_state(ctx.guild.id, state)
    await _prefix_reply(ctx, embed=rnk_success(
        "Autoping on", "New members get pinged in " + ", ".join(f"<#{i}>" for i in autoping_channel_ids(cfg)) + ".",
        user=ctx.author))


@autoping_prefix.command(name="disable")
@_prefix_dm_admin()
async def autoping_disable_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    cfg = autoping_state(state)
    cfg["enabled"] = False
    save_state(ctx.guild.id, state)
    await _prefix_reply(ctx, embed=rnk_success(
        "Autoping off", "New members won't be pinged. Your channel and message are kept.",
        user=ctx.author))


@autoping_prefix.command(name="status")
@_prefix_dm_admin()
async def autoping_status_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    await _prefix_reply(ctx, embed=rnk_status(
        "Autoping", "\n".join(_autoping_status_lines(ctx.guild, state)),
        user=ctx.author))


@autoping_prefix.command(name="channels")
@_prefix_dm_admin()
async def autoping_channels_prefix(ctx: commands.Context, action: str = "list", channel: discord.TextChannel = None):
    state = load_state(ctx.guild.id)
    cfg = autoping_state(state)
    is_error, title, desc = autoping_channels_action(cfg, action.lower(), channel.id if channel else None)
    if not is_error:
        save_state(ctx.guild.id, state)
        await send_log(ctx.guild, state, "Autoping channels",
                       desc, actor=ctx.author,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    embed = (rnk_error(title, desc, user=ctx.author) if is_error
             else rnk_success(title, desc, user=ctx.author))
    await _prefix_reply(ctx, embed=embed)


@autoping_prefix.command(name="panel")
@_prefix_dm_admin()
async def autoping_panel_prefix(ctx: commands.Context, channel: discord.TextChannel = None):
    target = channel or ctx.channel
    state = load_state(ctx.guild.id)
    view = AutopingPanelView(ctx.guild)
    try:
        await target.send(embed=build_autoping_panel_embed(ctx.guild, state, user=ctx.author), view=view)
    except discord.DiscordException:
        await _prefix_reply(ctx, embed=rnk_error(
            "Couldn't post the panel", f"Check I can send messages in {target.mention}.",
            user=ctx.author))
        return
    await _prefix_reply(ctx, embed=rnk_success(
        "Panel posted", f"Autoping panel is live in {target.mention}.",
        user=ctx.author))


@autoping_prefix.command(name="simulate")
@_prefix_dm_admin()
async def autoping_simulate_prefix(ctx: commands.Context, user: discord.Member = None):
    target = user or ctx.author
    state = load_state(ctx.guild.id)
    result, was_disabled = await simulate_autoping(ctx.guild, state, target)
    await send_log(ctx.guild, state, "Autoping simulated",
                   f"Test ping for {target.mention} — {result}."
                   + (" Preview only — autoping is off." if was_disabled else ""),
                   actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    is_error, title, desc = simulate_reply_text(state, result, was_disabled)
    embed = (rnk_error(title, desc, user=ctx.author) if is_error
             else rnk_success(title, desc, user=ctx.author))
    await _prefix_reply(ctx, embed=embed)


# ------------------------------------------------- prefix: welcome dm wait --
# `,welcome dm wait on|off` — the prefix version of /welcome dm wait.
# (The other /welcome dm commands are slash-only; only wait gets a
# prefix form, since it's the one toggled from a phone in a hurry.)

@client.group(name="welcome", invoke_without_command=True)
@_prefix_dm_admin()
async def welcome_prefix(ctx: commands.Context):
    await _prefix_reply(ctx, embed=rnk_info(
        "welcome",
        "Usage: `,welcome dm wait on` / `,welcome dm wait off`",
        user=ctx.author))


@welcome_prefix.group(name="dm", invoke_without_command=True)
@_prefix_dm_admin()
async def welcome_dm_prefix(ctx: commands.Context):
    await _prefix_reply(ctx, embed=rnk_info(
        "welcome dm",
        "Usage: `,welcome dm wait on` / `,welcome dm wait off`",
        user=ctx.author))


@welcome_dm_prefix.command(name="wait")
@_prefix_dm_admin()
async def welcome_dm_wait_prefix(ctx: commands.Context, mode: str = ""):
    mode = (mode or "").strip().lower()
    if mode not in ("on", "off"):
        await _prefix_reply(ctx, embed=rnk_error(
            "Pick on or off", "Usage: `,welcome dm wait on` or `,welcome dm wait off`.",
            user=ctx.author))
        return
    state = load_state(ctx.guild.id)
    state["welcome_dm_wait_for_roles"] = (mode == "on")
    save_state(ctx.guild.id, state)
    if mode == "on":
        desc = ("The welcome DM will wait — new members get it when they "
                "pick their first role in onboarding. If they never pick "
                "one, it expires after 72h.")
        title = "Welcome DM waits for roles"
    else:
        desc = "The welcome DM sends right when a new member joins, as before."
        title = "Welcome DM sends on join"
    await send_log(ctx.guild, state, title, desc, actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success(title, desc, user=ctx.author))


# -------------------------------------------------------- slash: dmroles ---

dmroles_group = app_commands.Group(name="dmroles", description="Manage DM-eligible roles")
dmdata_group = app_commands.Group(name="dmdata", description="Manage DM records for a user")


@dmroles_group.command(name="add", description="Add a role to the DM-eligible list")
@app_commands.describe(role="Role that triggers a welcome DM")
@_slash_dm_admin()
async def dmroles_add_slash(interaction: discord.Interaction, role: discord.Role):
    state = load_state(interaction.guild_id)
    dm = dm_state(state)
    if int(role.id) in [int(r) for r in dm.get("eligible_roles") or []]:
        await interaction.response.send_message(embed=rnk_info("Already eligible", f"{role.mention} is already DM-eligible.", user=interaction.user), ephemeral=True)
        return
    if len(dm.get("eligible_roles") or []) >= DM_MAX_ROLES:
        await interaction.response.send_message(embed=rnk_error("Role limit reached", f"Max {DM_MAX_ROLES} eligible roles.", user=interaction.user), ephemeral=True)
        return
    dm["eligible_roles"].append(int(role.id))
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "Eligible role added",
                   f"{role.mention} is now DM-eligible.", actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_success("Role added", f"{role.mention} is now DM-eligible (lowest priority — use /dmpriority to move it up).", user=interaction.user), ephemeral=True)


@dmroles_group.command(name="remove", description="Remove a role from the DM-eligible list")
@app_commands.describe(role="Role to stop triggering welcome DMs")
@_slash_dm_admin()
async def dmroles_remove_slash(interaction: discord.Interaction, role: discord.Role):
    state = load_state(interaction.guild_id)
    dm = dm_state(state)
    if int(role.id) not in [int(r) for r in dm.get("eligible_roles") or []]:
        await interaction.response.send_message(embed=rnk_error("Not eligible", f"{role.mention} isn't DM-eligible.", user=interaction.user), ephemeral=True)
        return
    remove_eligible_roles(dm, [int(role.id)])
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "Eligible role removed",
                   f"{role.mention} no longer triggers welcome DMs.", actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_success("Role removed", f"{role.mention} no longer triggers welcome DMs.", user=interaction.user), ephemeral=True)


@dmroles_group.command(name="list", description="List DM-eligible roles in priority order")
@_slash_dm_admin()
async def dmroles_list_slash(interaction: discord.Interaction):
    state = load_state(interaction.guild_id)
    dm = dm_state(state)
    names = _role_names_map(interaction.guild)
    if not dm.get("eligible_roles"):
        await interaction.response.send_message(embed=rnk_info("No eligible roles", "No DM-eligible roles set. Run /dmsetup or /dmroles add.", user=interaction.user), ephemeral=True)
        return
    lines = [f"{i+1}. <@&{r}> ({names.get(int(r), '?')})" for i, r in enumerate(dm["eligible_roles"])]
    await interaction.response.send_message(embed=rnk_status("DM-eligible roles", "\n".join(lines), user=interaction.user), ephemeral=True)


tree.add_command(dmroles_group)


@client.group(name="dmroles", invoke_without_command=True)
@_prefix_dm_admin()
async def dmroles_prefix(ctx: commands.Context):
    await _prefix_reply(ctx, embed=rnk_info("dmroles", "Usage: `,dmroles add @role` / `,dmroles remove @role` / `,dmroles list`", user=ctx.author))


@dmroles_prefix.command(name="add")
@_prefix_dm_admin()
async def dmroles_add_prefix(ctx: commands.Context, role: discord.Role):
    state = load_state(ctx.guild.id)
    dm = dm_state(state)
    if int(role.id) in [int(r) for r in dm.get("eligible_roles") or []]:
        await _prefix_reply(ctx, embed=rnk_info("Already eligible", f"{role.mention} is already DM-eligible.", user=ctx.author))
        return
    dm["eligible_roles"].append(int(role.id))
    save_state(ctx.guild.id, state)
    await send_log(ctx.guild, state, "Eligible role added",
                   f"{role.mention} is now DM-eligible.", actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success("Role added", f"{role.mention} is now DM-eligible.", user=ctx.author))


@dmroles_prefix.command(name="remove")
@_prefix_dm_admin()
async def dmroles_remove_prefix(ctx: commands.Context, role: discord.Role):
    state = load_state(ctx.guild.id)
    dm = dm_state(state)
    remove_eligible_roles(dm, [int(role.id)])
    save_state(ctx.guild.id, state)
    await send_log(ctx.guild, state, "Eligible role removed",
                   f"{role.mention} no longer triggers welcome DMs.", actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success("Role removed", f"{role.mention} no longer triggers welcome DMs.", user=ctx.author))


@dmroles_prefix.command(name="list")
@_prefix_dm_admin()
async def dmroles_list_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    dm = dm_state(state)
    names = _role_names_map(ctx.guild)
    lines = [f"{i+1}. <@&{r}> ({names.get(int(r), '?')})" for i, r in enumerate(dm.get("eligible_roles") or [])]
    await _prefix_reply(ctx, embed=rnk_status("DM-eligible roles", "\n".join(lines) or "None set.", user=ctx.author))


# ----------------------------------------------------- slash: dmrequired ---

dmrequired_group = app_commands.Group(name="dmrequired", description="Manage roles a member must ALL have before the welcome DM sends")


@dmrequired_group.command(name="add", description="Add a role to the required list (member needs ALL required roles)")
@app_commands.describe(role="Role the member must have before the welcome DM sends")
@_slash_dm_admin()
async def dmrequired_add_slash(interaction: discord.Interaction, role: discord.Role):
    state = load_state(interaction.guild_id)
    dm = dm_state(state)
    if int(role.id) in [int(r) for r in dm.get("required_roles") or []]:
        await interaction.response.send_message(embed=rnk_info("Already required", f"{role.mention} is already a required role.", user=interaction.user), ephemeral=True)
        return
    if len(dm.get("required_roles") or []) >= DM_MAX_REQUIRED_ROLES:
        await interaction.response.send_message(embed=rnk_error("Role limit reached", f"Max {DM_MAX_REQUIRED_ROLES} required roles.", user=interaction.user), ephemeral=True)
        return
    dm["required_roles"].append(int(role.id))
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "Required role added",
                   f"{role.mention} is now required — the welcome DM only sends once a member has ALL required roles.",
                   actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_success("Required role added", f"{role.mention} is now required — the welcome DM only sends once a member has ALL required roles.", user=interaction.user), ephemeral=True)


@dmrequired_group.command(name="remove", description="Remove a role from the required list")
@app_commands.describe(role="Role to stop requiring before the welcome DM")
@_slash_dm_admin()
async def dmrequired_remove_slash(interaction: discord.Interaction, role: discord.Role):
    state = load_state(interaction.guild_id)
    dm = dm_state(state)
    if int(role.id) not in [int(r) for r in dm.get("required_roles") or []]:
        await interaction.response.send_message(embed=rnk_error("Not required", f"{role.mention} isn't a required role.", user=interaction.user), ephemeral=True)
        return
    dm["required_roles"] = [r for r in dm["required_roles"] if int(r) != int(role.id)]
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "Required role removed",
                   f"{role.mention} is no longer required for the welcome DM.",
                   actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_success("Required role removed", f"{role.mention} is no longer required for the welcome DM.", user=interaction.user), ephemeral=True)


@dmrequired_group.command(name="list", description="List required roles — the member must have ALL of them")
@_slash_dm_admin()
async def dmrequired_list_slash(interaction: discord.Interaction):
    state = load_state(interaction.guild_id)
    dm = dm_state(state)
    names = _role_names_map(interaction.guild)
    if not dm.get("required_roles"):
        await interaction.response.send_message(embed=rnk_info("No required roles", "No required roles set — any eligible role triggers the DM. Run /dmsetup or /dmrequired add.", user=interaction.user), ephemeral=True)
        return
    lines = [f"{i+1}. <@&{r}> ({names.get(int(r), '?')})" for i, r in enumerate(dm["required_roles"])]
    await interaction.response.send_message(embed=rnk_status("DM-required roles (all needed)", "\n".join(lines), user=interaction.user), ephemeral=True)


tree.add_command(dmrequired_group)


@client.group(name="dmrequired", invoke_without_command=True)
@_prefix_dm_admin()
async def dmrequired_prefix(ctx: commands.Context):
    await _prefix_reply(ctx, embed=rnk_info("dmrequired", "Usage: `,dmrequired add @role` / `,dmrequired remove @role` / `,dmrequired list`", user=ctx.author))


@dmrequired_prefix.command(name="add")
@_prefix_dm_admin()
async def dmrequired_add_prefix(ctx: commands.Context, role: discord.Role):
    state = load_state(ctx.guild.id)
    dm = dm_state(state)
    if int(role.id) in [int(r) for r in dm.get("required_roles") or []]:
        await _prefix_reply(ctx, embed=rnk_info("Already required", f"{role.mention} is already a required role.", user=ctx.author))
        return
    if len(dm.get("required_roles") or []) >= DM_MAX_REQUIRED_ROLES:
        await _prefix_reply(ctx, embed=rnk_error("Role limit reached", f"Max {DM_MAX_REQUIRED_ROLES} required roles.", user=ctx.author))
        return
    dm["required_roles"].append(int(role.id))
    save_state(ctx.guild.id, state)
    await send_log(ctx.guild, state, "Required role added",
                   f"{role.mention} is now required — the welcome DM only sends once a member has ALL required roles.",
                   actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success("Required role added", f"{role.mention} is now required — the welcome DM only sends once a member has ALL required roles.", user=ctx.author))


@dmrequired_prefix.command(name="remove")
@_prefix_dm_admin()
async def dmrequired_remove_prefix(ctx: commands.Context, role: discord.Role):
    state = load_state(ctx.guild.id)
    dm = dm_state(state)
    dm["required_roles"] = [r for r in dm.get("required_roles") or [] if int(r) != int(role.id)]
    save_state(ctx.guild.id, state)
    await send_log(ctx.guild, state, "Required role removed",
                   f"{role.mention} is no longer required for the welcome DM.",
                   actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success("Required role removed", f"{role.mention} is no longer required for the welcome DM.", user=ctx.author))


@dmrequired_prefix.command(name="list")
@_prefix_dm_admin()
async def dmrequired_list_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    dm = dm_state(state)
    names = _role_names_map(ctx.guild)
    lines = [f"{i+1}. <@&{r}> ({names.get(int(r), '?')})" for i, r in enumerate(dm.get("required_roles") or [])]
    await _prefix_reply(ctx, embed=rnk_status("DM-required roles (all needed)", "\n".join(lines) or "None set — any eligible role triggers the DM.", user=ctx.author))


# -------------------------------------------- slash: dmtemplaterequired ---

def _template_key_label(guild, key) -> str:
    """Display name for a template key: 'default' or the role name."""
    if str(key) == "default":
        return "default"
    names = _role_names_map(guild)
    return names.get(int(key), f"role {key}")


def _resolve_template_target(guild, target):
    """Resolve a prefix-arg template target to a template key
    (str(role_id) or 'default'). Accepts 'default', a role mention
    (<@&id>), or an exact role name. Returns None if it can't be
    resolved."""
    if target is None:
        return "default"
    text = str(target).strip()
    if not text:
        return "default"
    if text.lower() == "default":
        return "default"
    m = re.match(r"<@&(\d+)>$", text)
    if m:
        return str(int(m.group(1)))
    names = _role_names_map(guild)
    for rid, name in names.items():
        if name.lower() == text.lower():
            return str(int(rid))
    return None


dmtemplaterequired_group = app_commands.Group(
    name="dmtemplaterequired",
    description="Roles a member must ALL have for one DM template to apply")


@dmtemplaterequired_group.command(
    name="add", description="Require roles for one DM template (member needs ALL of them for that template)")
@app_commands.describe(
    role="Role whose template this is — leave empty for the default template",
    required_role="First role the member must have for this template to apply",
    required_role_2="Second role the member must have (optional)")
@_slash_dm_admin()
async def dmtemplaterequired_add_slash(interaction: discord.Interaction,
                                       role: discord.Role = None,
                                       required_role: discord.Role = None,
                                       required_role_2: discord.Role = None):
    if required_role is None:
        await interaction.response.send_message(embed=rnk_error(
            "Missing role",
            "Pick at least one required role for this template.",
            user=interaction.user), ephemeral=True)
        return
    state = load_state(interaction.guild_id)
    dm = dm_state(state)
    key = "default" if role is None else str(role.id)
    current = get_template_required_roles(dm, key)
    new = [int(required_role.id)] + ([int(required_role_2.id)] if required_role_2 else [])
    added = [r for r in new if r not in current]
    if len(current) + len(added) > DM_MAX_TEMPLATE_REQUIRED_ROLES:
        await interaction.response.send_message(embed=rnk_error(
            "Role limit reached",
            f"Max {DM_MAX_TEMPLATE_REQUIRED_ROLES} required roles per template.",
            user=interaction.user), ephemeral=True)
        return
    set_template_required_roles(dm, key, current + added)
    save_state(interaction.guild_id, state)
    label = _template_key_label(interaction.guild, key)
    await send_log(interaction.guild, state, "Template requirement added",
                   f"The **{label}** template now needs ALL of: "
                   + ", ".join(f"<@&{r}>" for r in get_template_required_roles(dm, key)) + ".",
                   actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    req = ", ".join(f"<@&{r}>" for r in get_template_required_roles(dm, key))
    await interaction.response.send_message(embed=rnk_success(
        "Template requirement added",
        f"The **{label}** template now only applies to members who have ALL of: {req}. "
        f"Members missing any of them fall through to the next template, then the default.",
        user=interaction.user), ephemeral=True)


@dmtemplaterequired_group.command(
    name="remove", description="Stop requiring a role for one DM template")
@app_commands.describe(
    role="Role whose template this is — leave empty for the default template",
    required_role="Role to stop requiring for this template")
@_slash_dm_admin()
async def dmtemplaterequired_remove_slash(interaction: discord.Interaction,
                                          role: discord.Role = None,
                                          required_role: discord.Role = None):
    if required_role is None:
        await interaction.response.send_message(embed=rnk_error(
            "Missing role",
            "Pick the role to stop requiring for this template.",
            user=interaction.user), ephemeral=True)
        return
    state = load_state(interaction.guild_id)
    dm = dm_state(state)
    key = "default" if role is None else str(role.id)
    current = get_template_required_roles(dm, key)
    if int(required_role.id) not in current:
        await interaction.response.send_message(embed=rnk_info(
            "Not required",
            f"{required_role.mention} isn't required for the **{_template_key_label(interaction.guild, key)}** template.",
            user=interaction.user), ephemeral=True)
        return
    set_template_required_roles(dm, key, [r for r in current if r != int(required_role.id)])
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "Template requirement removed",
                   f"{required_role.mention} is no longer required for the "
                   f"**{_template_key_label(interaction.guild, key)}** template.",
                   actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_success(
        "Template requirement removed",
        f"{required_role.mention} is no longer required for the **{_template_key_label(interaction.guild, key)}** template.",
        user=interaction.user), ephemeral=True)


@dmtemplaterequired_group.command(
    name="list", description="List the roles required for one DM template")
@app_commands.describe(role="Role whose template to check — leave empty for the default template")
@_slash_dm_admin()
async def dmtemplaterequired_list_slash(interaction: discord.Interaction, role: discord.Role = None):
    state = load_state(interaction.guild_id)
    dm = dm_state(state)
    key = "default" if role is None else str(role.id)
    required = get_template_required_roles(dm, key)
    label = _template_key_label(interaction.guild, key)
    if not required:
        await interaction.response.send_message(embed=rnk_info(
            "No template requirements",
            f"The **{label}** template has no required roles — it applies to anyone who gets it.",
            user=interaction.user), ephemeral=True)
        return
    lines = [f"{i+1}. <@&{r}>" for i, r in enumerate(required)]
    await interaction.response.send_message(embed=rnk_status(
        f"Template requirements — {label}",
        "\n".join(lines) + "\nA member needs ALL of these for this template to apply.",
        user=interaction.user), ephemeral=True)


@dmtemplaterequired_group.command(
    name="clear", description="Clear all required roles for one DM template")
@app_commands.describe(role="Role whose template to clear — leave empty for the default template")
@_slash_dm_admin()
async def dmtemplaterequired_clear_slash(interaction: discord.Interaction, role: discord.Role = None):
    state = load_state(interaction.guild_id)
    dm = dm_state(state)
    key = "default" if role is None else str(role.id)
    set_template_required_roles(dm, key, [])
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "Template requirements cleared",
                   f"The **{_template_key_label(interaction.guild, key)}** template has no required roles now.",
                   actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_success(
        "Template requirements cleared",
        f"The **{_template_key_label(interaction.guild, key)}** template has no required roles now.",
        user=interaction.user), ephemeral=True)


tree.add_command(dmtemplaterequired_group)


@client.group(name="dmtemplaterequired", invoke_without_command=True)
@_prefix_dm_admin()
async def dmtemplaterequired_prefix(ctx: commands.Context):
    await _prefix_reply(ctx, embed=rnk_info(
        "dmtemplaterequired",
        "Usage: `,dmtemplaterequired add <@role|default> @req1 [@req2]` / "
        "`remove <@role|default> @req` / `list [@role|default]` / `clear [@role|default]`",
        user=ctx.author))


@dmtemplaterequired_prefix.command(name="add")
@_prefix_dm_admin()
async def dmtemplaterequired_add_prefix(ctx: commands.Context, target: str = "default",
                                        *required: discord.Role):
    key = _resolve_template_target(ctx.guild, target)
    if key is None:
        await _prefix_reply(ctx, embed=rnk_error(
            "Template not found",
            f"No role called '{target}'. Use 'default' or an @role mention.",
            user=ctx.author))
        return
    if not required:
        await _prefix_reply(ctx, embed=rnk_error(
            "Missing role",
            "Usage: `,dmtemplaterequired add <@role|default> @req1 [@req2]`",
            user=ctx.author))
        return
    state = load_state(ctx.guild.id)
    dm = dm_state(state)
    current = get_template_required_roles(dm, key)
    added = [int(r.id) for r in required if int(r.id) not in current]
    if len(current) + len(added) > DM_MAX_TEMPLATE_REQUIRED_ROLES:
        await _prefix_reply(ctx, embed=rnk_error(
            "Role limit reached",
            f"Max {DM_MAX_TEMPLATE_REQUIRED_ROLES} required roles per template.",
            user=ctx.author))
        return
    set_template_required_roles(dm, key, current + added)
    save_state(ctx.guild.id, state)
    await send_log(ctx.guild, state, "Template requirement added",
                   f"The **{_template_key_label(ctx.guild, key)}** template now needs ALL of: "
                   + ", ".join(f"<@&{r}>" for r in get_template_required_roles(dm, key)) + ".",
                   actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    req = ", ".join(f"<@&{r}>" for r in get_template_required_roles(dm, key))
    await _prefix_reply(ctx, embed=rnk_success(
        "Template requirement added",
        f"The **{_template_key_label(ctx.guild, key)}** template now only applies to members who have ALL of: {req}.",
        user=ctx.author))


@dmtemplaterequired_prefix.command(name="remove")
@_prefix_dm_admin()
async def dmtemplaterequired_remove_prefix(ctx: commands.Context, target: str = "default",
                                           required: discord.Role = None):
    key = _resolve_template_target(ctx.guild, target)
    if key is None:
        await _prefix_reply(ctx, embed=rnk_error(
            "Template not found",
            f"No role called '{target}'. Use 'default' or an @role mention.",
            user=ctx.author))
        return
    if required is None:
        await _prefix_reply(ctx, embed=rnk_error(
            "Missing role",
            "Usage: `,dmtemplaterequired remove <@role|default> @req`",
            user=ctx.author))
        return
    state = load_state(ctx.guild.id)
    dm = dm_state(state)
    current = get_template_required_roles(dm, key)
    set_template_required_roles(dm, key, [r for r in current if r != int(required.id)])
    save_state(ctx.guild.id, state)
    await send_log(ctx.guild, state, "Template requirement removed",
                   f"{required.mention} is no longer required for the "
                   f"**{_template_key_label(ctx.guild, key)}** template.",
                   actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success(
        "Template requirement removed",
        f"{required.mention} is no longer required for the **{_template_key_label(ctx.guild, key)}** template.",
        user=ctx.author))


@dmtemplaterequired_prefix.command(name="list")
@_prefix_dm_admin()
async def dmtemplaterequired_list_prefix(ctx: commands.Context, target: str = "default"):
    key = _resolve_template_target(ctx.guild, target)
    if key is None:
        await _prefix_reply(ctx, embed=rnk_error(
            "Template not found",
            f"No role called '{target}'. Use 'default' or an @role mention.",
            user=ctx.author))
        return
    state = load_state(ctx.guild.id)
    dm = dm_state(state)
    required = get_template_required_roles(dm, key)
    label = _template_key_label(ctx.guild, key)
    if not required:
        await _prefix_reply(ctx, embed=rnk_info(
            "No template requirements",
            f"The **{label}** template has no required roles.",
            user=ctx.author))
        return
    lines = [f"{i+1}. <@&{r}>" for i, r in enumerate(required)]
    await _prefix_reply(ctx, embed=rnk_status(
        f"Template requirements — {label}", "\n".join(lines), user=ctx.author))


@dmtemplaterequired_prefix.command(name="clear")
@_prefix_dm_admin()
async def dmtemplaterequired_clear_prefix(ctx: commands.Context, target: str = "default"):
    key = _resolve_template_target(ctx.guild, target)
    if key is None:
        await _prefix_reply(ctx, embed=rnk_error(
            "Template not found",
            f"No role called '{target}'. Use 'default' or an @role mention.",
            user=ctx.author))
        return
    state = load_state(ctx.guild.id)
    dm = dm_state(state)
    set_template_required_roles(dm, key, [])
    save_state(ctx.guild.id, state)
    await send_log(ctx.guild, state, "Template requirements cleared",
                   f"The **{_template_key_label(ctx.guild, key)}** template has no required roles now.",
                   actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success(
        "Template requirements cleared",
        f"The **{_template_key_label(ctx.guild, key)}** template has no required roles now.",
        user=ctx.author))


# ----------------------------------------------------- slash: dmtemplate ---

@tree.command(name="dmtemplate", description="Set a DM template for a role, or the default")
@app_commands.describe(role="Role for this template — leave empty for the default template",
                        message="Template. Placeholders: {user} {name} {server} {members} {memberCount} {role} {joinedAt} {partner}")
@_slash_dm_admin()
async def dmtemplate_slash(interaction: discord.Interaction, message: str, role: discord.Role = None):
    cleaned, had_ping = sanitize_dm_text(message)
    try:
        validate_welcome_message(cleaned)
    except ValueError as e:
        await interaction.response.send_message(embed=rnk_error("Invalid template", str(e), user=interaction.user), ephemeral=True)
        return
    state = load_state(interaction.guild_id)
    dm = dm_state(state)
    if role is None:
        set_template_text(dm, "default", cleaned)
        state["welcome_dm_message"] = cleaned
        label = "default"
    else:
        set_template_text(dm, str(role.id), cleaned)
        label = role.name
    save_state(interaction.guild_id, state)
    warn = " (@everyone/@here became plain text.)" if had_ping else ""
    await send_log(interaction.guild, state, "Template saved",
                   f"Template for **{label}** updated.", actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_success("Template saved", f"Template for **{label}** saved.{warn}", user=interaction.user), ephemeral=True)


@client.command(name="dmtemplate")
@_prefix_dm_admin()
async def dmtemplate_prefix(ctx: commands.Context, role: discord.Role = None, *, message: str = ""):
    if not message.strip():
        await _prefix_reply(ctx, embed=rnk_error("Missing message", "Usage: `,dmtemplate [@role] <message>` — leave the role out for the default template.", user=ctx.author))
        return
    cleaned, had_ping = sanitize_dm_text(message)
    try:
        validate_welcome_message(cleaned)
    except ValueError as e:
        await _prefix_reply(ctx, embed=rnk_error("Invalid template", str(e), user=ctx.author))
        return
    state = load_state(ctx.guild.id)
    dm = dm_state(state)
    if role is None:
        set_template_text(dm, "default", cleaned)
        state["welcome_dm_message"] = cleaned
        label = "default"
    else:
        set_template_text(dm, str(role.id), cleaned)
        label = role.name
    save_state(ctx.guild.id, state)
    await send_log(ctx.guild, state, "Template saved",
                   f"Template for **{label}** updated.", actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success("Template saved", f"Template for **{label}** saved.", user=ctx.author))


# ----------------------------------------------------- slash: dmpriority ---

def _apply_priority_order(state, order_text, guild):
    dm = dm_state(state)
    names = _role_names_map(guild)
    by_name = {n.lower(): int(r) for r, n in names.items() if int(r) in [int(x) for x in dm.get("eligible_roles") or []]}
    wanted = [p.strip() for p in (order_text or "").split(",") if p.strip()]
    ordered = [by_name[p.lower()] for p in wanted if p.lower() in by_name]
    ordered += [r for r in dm.get("eligible_roles") or [] if r not in ordered]
    dm["eligible_roles"] = ordered
    return ordered


@tree.command(name="dmpriority", description="Show or set the DM template priority order")
@app_commands.describe(order="Roles in priority order, comma-separated (leave empty to just show it)")
@_slash_dm_admin()
async def dmpriority_slash(interaction: discord.Interaction, order: str = None):
    state = load_state(interaction.guild_id)
    if order:
        _apply_priority_order(state, order, interaction.guild)
        save_state(interaction.guild_id, state)
        await send_log(interaction.guild, state, "Priority order updated",
                       "First = highest priority.", actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    dm = dm_state(state)
    names = _role_names_map(interaction.guild)
    lines = [f"{i+1}. <@&{r}> ({names.get(int(r), '?')})" for i, r in enumerate(dm.get("eligible_roles") or [])]
    await interaction.response.send_message(embed=rnk_status(
        "DM priority", "\n".join(lines) or "No eligible roles set.", user=interaction.user,
        fields=[("Note", "First = highest priority. If a member has several eligible roles, they get the first one's template.", False)]), ephemeral=True)


@client.command(name="dmpriority")
@_prefix_dm_admin()
async def dmpriority_prefix(ctx: commands.Context, *, order: str = ""):
    state = load_state(ctx.guild.id)
    if order.strip():
        _apply_priority_order(state, order, ctx.guild)
        save_state(ctx.guild.id, state)
        await send_log(ctx.guild, state, "Priority order updated",
                       "First = highest priority.", actor=ctx.author,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    dm = dm_state(state)
    names = _role_names_map(ctx.guild)
    lines = [f"{i+1}. <@&{r}> ({names.get(int(r), '?')})" for i, r in enumerate(dm.get("eligible_roles") or [])]
    await _prefix_reply(ctx, embed=rnk_status("DM priority", "\n".join(lines) or "No eligible roles set.", user=ctx.author))


# --------------------------------------------------------- slash: dmtest ---

@tree.command(name="dmtest", description="Send a test DM to a member using the template they'd get")
@app_commands.describe(user="Member to send the test DM to")
@_slash_dm_admin()
async def dmtest_slash(interaction: discord.Interaction, user: discord.Member):
    await interaction.response.defer(ephemeral=True)
    guild = interaction.guild
    state = load_state(guild.id)
    tpl, rid, rname = _choose_dm_for_member(guild, state, user)
    if rid is None:
        await interaction.followup.send(embed=rnk_error("No eligible role", f"{user.mention} has no DM-eligible role, so there's no template to test. Give them a role first, or test the default template with /welcome dm test.", user=interaction.user), ephemeral=True)
        return
    template = tpl if tpl is not None else _default_dm_template_for(state, _partner_name(state), [int(r.id) for r in getattr(user, "roles", [])])
    text, _ = _render_gated_dm(guild, state, user, template, rname, _partner_name(state))
    dm = dm_state(state)
    embed = build_welcome_dm_embed(guild.name, text, _partner_name(state),
                                   guild.icon.url if getattr(guild, "icon", None) else None,
                                   role_name=rname, footer=dm.get("custom_footer") or None,
                                   network_name=_welcome_network_name(state, guild.name))
    status, detail = await _attempt_dm_send(user, embed)
    if status == "sent":
        await interaction.followup.send(embed=rnk_success("Test DM sent", f"Delivered to {user.mention} (role: **{rname}**).", user=interaction.user), ephemeral=True)
        await send_log(guild, state, "Test DM sent",
                       f"Test DM delivered to {user.mention} (role: **{rname}**).",
                       actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    elif status == "closed":
        await interaction.followup.send(embed=rnk_error("Test DM failed", f"{user.mention} has DMs closed.", user=interaction.user), ephemeral=True)
        await send_log(guild, state, "Test DM failed",
                       f"{user.mention} has DMs closed.", actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    else:
        await interaction.followup.send(embed=rnk_error("Test DM failed", detail or "Discord error — try again.", user=interaction.user), ephemeral=True)
        await send_log(guild, state, "Test DM failed",
                       f"Test DM to {user.mention} failed ({detail or 'Discord error'}).",
                       actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))


@client.command(name="dmtest")
@_prefix_dm_admin()
async def dmtest_prefix(ctx: commands.Context, user: discord.Member):
    guild = ctx.guild
    state = load_state(guild.id)
    tpl, rid, rname = _choose_dm_for_member(guild, state, user)
    if rid is None:
        await _prefix_reply(ctx, embed=rnk_error("No eligible role", f"{user.mention} has no DM-eligible role.", user=ctx.author))
        return
    template = tpl if tpl is not None else _default_dm_template_for(state, _partner_name(state), [int(r.id) for r in getattr(user, "roles", [])])
    text, _ = _render_gated_dm(guild, state, user, template, rname, _partner_name(state))
    dm = dm_state(state)
    embed = build_welcome_dm_embed(guild.name, text, _partner_name(state),
                                   guild.icon.url if getattr(guild, "icon", None) else None,
                                   role_name=rname, footer=dm.get("custom_footer") or None,
                                   network_name=_welcome_network_name(state, guild.name))
    status, detail = await _attempt_dm_send(user, embed)
    if status == "sent":
        await _prefix_reply(ctx, embed=rnk_success("Test DM sent", f"Delivered to {user.mention} (role: **{rname}**).", user=ctx.author))
        await send_log(guild, state, "Test DM sent",
                       f"Test DM delivered to {user.mention} (role: **{rname}**).",
                       actor=ctx.author,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    else:
        await _prefix_reply(ctx, embed=rnk_error("Test DM failed", "DMs closed." if status == "closed" else (detail or "Discord error."), user=ctx.author))
        await send_log(guild, state, "Test DM failed",
                       f"Test DM to {user.mention} failed.", actor=ctx.author,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))


# -------------------------------------------------------- slash: dmstats ---

@tree.command(name="dmstats", description="DM counts for the last 7 days: sent, failed, pending, expired")
@_slash_dm_admin()
async def dmstats_slash(interaction: discord.Interaction):
    state = load_state(interaction.guild_id)
    dm = dm_state(state)
    counts = dm_stats_last_7d(dm.get("events") or [], len(dm.get("pending") or {}))
    await interaction.response.send_message(embed=rnk_status(
        "DM stats — last 7 days", "", user=interaction.user,
        fields=[("Sent", str(counts["sent"]), True), ("Failed", str(counts["failed"]), True),
                ("Pending", str(counts["pending"]), True), ("Expired", str(counts["expired"]), True)]), ephemeral=True)


@client.command(name="dmstats")
@_prefix_dm_admin()
async def dmstats_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    dm = dm_state(state)
    counts = dm_stats_last_7d(dm.get("events") or [], len(dm.get("pending") or {}))
    await _prefix_reply(ctx, embed=rnk_status("DM stats — last 7 days", "", user=ctx.author,
        fields=[("Sent", str(counts["sent"]), True), ("Failed", str(counts["failed"]), True),
                ("Pending", str(counts["pending"]), True), ("Expired", str(counts["expired"]), True)]))


# ------------------------------------------------- slash: dmpause/dmresume -

@tree.command(name="dmpause", description="Turn the whole DM system off without losing config")
@_slash_dm_admin()
async def dmpause_slash(interaction: discord.Interaction):
    state = load_state(interaction.guild_id)
    dm_state(state)["paused"] = True
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "DMs paused",
                   "Role-gated DMs are off. Config is kept.", actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_info("DMs paused", "Role-gated DMs are off. Config is kept — use /dmresume to turn them back on.", user=interaction.user), ephemeral=True)


@tree.command(name="dmresume", description="Turn the DM system back on")
@_slash_dm_admin()
async def dmresume_slash(interaction: discord.Interaction):
    state = load_state(interaction.guild_id)
    dm_state(state)["paused"] = False
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "DMs resumed",
                   "Role-gated DMs are on again.", actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_success("DMs resumed", "Role-gated DMs are on again.", user=interaction.user), ephemeral=True)
    await _resume_pending_for_guild(interaction.guild)


@client.command(name="dmpause")
@_prefix_dm_admin()
async def dmpause_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    dm_state(state)["paused"] = True
    save_state(ctx.guild.id, state)
    await send_log(ctx.guild, state, "DMs paused",
                   "Role-gated DMs are off. Config is kept.", actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_info("DMs paused", "Role-gated DMs are off. Config is kept.", user=ctx.author))


@client.command(name="dmresume")
@_prefix_dm_admin()
async def dmresume_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    dm_state(state)["paused"] = False
    save_state(ctx.guild.id, state)
    await send_log(ctx.guild, state, "DMs resumed",
                   "Role-gated DMs are on again.", actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success("DMs resumed", "Role-gated DMs are on again.", user=ctx.author))
    await _resume_pending_for_guild(ctx.guild)


# --------------------------------------------------------- slash: dmconfig -

@tree.command(name="dmconfig", description="Show the current DM config summary")
@_slash_dm_admin()
async def dmconfig_slash(interaction: discord.Interaction):
    state = load_state(interaction.guild_id)
    await interaction.response.send_message(embed=await _reply_config(interaction, interaction.guild, state, interaction.user), ephemeral=True)


@client.command(name="dmconfig")
@_prefix_dm_admin()
async def dmconfig_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    await _prefix_reply(ctx, embed=await _reply_config(ctx, ctx.guild, state, ctx.author))


# ------------------------------------------------------ slash: dmadminrole -

@tree.command(name="dmadminrole", description="Set the DM admin role - it no longer grants command access on its own (empty = clear)")
@app_commands.describe(role="DM admin role - leave empty to clear it. Note: it does not grant command access by itself")
@_slash_dm_admin()
async def dmadminrole_slash(interaction: discord.Interaction, role: discord.Role = None):
    state = load_state(interaction.guild_id)
    dm_state(state)["admin_role_id"] = int(role.id) if role else None
    save_state(interaction.guild_id, state)
    msg = (f"DM admin role is now {role.mention}. (It no longer grants command access on its own - only the bot owner and server owner can use 🪄.)"
           if role else "DM admin role cleared. (Only the bot owner and server owner can use 🪄.)")
    await send_log(interaction.guild, state, "Admin role updated", msg, actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_success("Admin role updated", msg, user=interaction.user), ephemeral=True)


@client.command(name="dmadminrole")
@_prefix_dm_admin()
async def dmadminrole_prefix(ctx: commands.Context, role: discord.Role = None):
    state = load_state(ctx.guild.id)
    dm_state(state)["admin_role_id"] = int(role.id) if role else None
    save_state(ctx.guild.id, state)
    await send_log(ctx.guild, state, "Admin role updated",
                   f"DM admin role is now {role.mention}." if role else "DM admin role cleared.",
                   actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success("Admin role updated", f"DM admin role is now {role.mention}. (It no longer grants access on its own.)" if role else "DM admin role cleared. (Only the bot owner and server owner can use 🪄.)", user=ctx.author))


# ---------------------------------------------------------- slash: dmfooter -

@tree.command(name="dmfooter", description="Set a custom footer for role-gated DMs (empty = default)")
@app_commands.describe(text="Footer text — leave empty to reset to the default")
@_slash_dm_admin()
async def dmfooter_slash(interaction: discord.Interaction, text: str = None):
    state = load_state(interaction.guild_id)
    cleaned, _ = sanitize_dm_text(text or "")
    dm_state(state)["custom_footer"] = cleaned.strip() or None
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "DM footer updated",
                   "Custom DM footer saved (empty = default).", actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_success("Footer updated", "Custom DM footer saved (empty = default).", user=interaction.user), ephemeral=True)


@client.command(name="dmfooter")
@_prefix_dm_admin()
async def dmfooter_prefix(ctx: commands.Context, *, text: str = ""):
    state = load_state(ctx.guild.id)
    cleaned, _ = sanitize_dm_text(text)
    dm_state(state)["custom_footer"] = cleaned.strip() or None
    save_state(ctx.guild.id, state)
    await send_log(ctx.guild, state, "DM footer updated",
                   "Custom DM footer saved.", actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success("Footer updated", "Custom DM footer saved.", user=ctx.author))


# ----------------------------------------------------------- slash: dmdata -

@dmdata_group.command(name="forget", description="Delete a user's sent records and pending entries in this server")
@app_commands.describe(user="User to forget (sent/pending records only)")
@_slash_dm_admin()
async def dmdata_forget_slash(interaction: discord.Interaction, user: discord.Member):
    state = load_state(interaction.guild_id)
    dm = dm_state(state)
    dm["sent"].pop(str(user.id), None)
    dm["pending"].pop(str(user.id), None)
    (state.get("welcome_dm_sent") or {}).pop(str(user.id), None)
    (state.get("welcome_dm_pending") or {}).pop(str(user.id), None)
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "User forgotten",
                   f"Deleted {user.mention}'s sent and pending DM records. They can get a welcome DM again.",
                   actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_success("User forgotten", f"Deleted {user.mention}'s sent and pending DM records in this server. They can get a welcome DM again if they gain an eligible role.", user=interaction.user), ephemeral=True)


tree.add_command(dmdata_group)


@client.group(name="dmdata", invoke_without_command=True)
@_prefix_dm_admin()
async def dmdata_prefix(ctx: commands.Context):
    await _prefix_reply(ctx, embed=rnk_info("dmdata", "Usage: `,dmdata forget @user`", user=ctx.author))


@dmdata_prefix.command(name="forget")
@_prefix_dm_admin()
async def dmdata_forget_prefix(ctx: commands.Context, user: discord.Member):
    state = load_state(ctx.guild.id)
    dm = dm_state(state)
    dm["sent"].pop(str(user.id), None)
    dm["pending"].pop(str(user.id), None)
    (state.get("welcome_dm_sent") or {}).pop(str(user.id), None)
    (state.get("welcome_dm_pending") or {}).pop(str(user.id), None)
    save_state(ctx.guild.id, state)
    await send_log(ctx.guild, state, "User forgotten",
                   f"Deleted {user.mention}'s sent and pending DM records.",
                   actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success("User forgotten", f"Deleted {user.mention}'s sent and pending DM records in this server.", user=ctx.author))


# ------------------------------------------------- network: sharedroles ----

@network.command(name="sharedroles", description="Share the DM-eligible role list across linked servers (matched by role name)")
@app_commands.describe(mode="on = share the eligible-role list by role name; off = each server keeps its own list")
@app_commands.choices(mode=[app_commands.Choice(name="on", value="on"), app_commands.Choice(name="off", value="off")])
@_slash_dm_admin()
async def network_sharedroles(interaction: discord.Interaction, mode: str):
    state = load_state(interaction.guild_id)
    dm_state(state)["shared_roles"] = (mode == "on")
    save_state(interaction.guild_id, state)
    await send_log(interaction.guild, state, "Shared roles " + mode,
                   "Eligible-role list is shared across linked servers (matched by role NAME)."
                   if mode == "on" else "Each server keeps its own eligible-role list.",
                   actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_success(
        "Shared roles " + mode,
        "Eligible-role list is shared across linked servers (matched by role NAME)." if mode == "on"
        else "Each server keeps its own eligible-role list. Templates still stay per-server either way.",
        user=interaction.user), ephemeral=True)


@client.group(name="network", invoke_without_command=True)
async def network_prefix(ctx: commands.Context):
    await _prefix_reply(ctx, embed=rnk_info("network", "Usage: `,network setup` • `,network invite on|off` • `,network message <text>` • `,network sharedroles on|off`", user=ctx.author))


@network_prefix.command(name="invite")
@_prefix_dm_admin()
async def network_invite_prefix(ctx: commands.Context, mode: str = None):
    state = load_state(ctx.guild.id)
    if mode is None:
        await _prefix_reply(ctx, embed=rnk_status(
            "Partner invite",
            "on — welcome DMs include the partner invite line." if network_invite_enabled(state)
            else "off — welcome DMs don't mention the partner.",
            user=ctx.author))
        return
    mode = mode.lower()
    if mode not in ("on", "off"):
        await _prefix_reply(ctx, embed=rnk_error(
            "Usage", "`,network invite on` or `,network invite off`.", user=ctx.author))
        return
    state["network_invite_on"] = (mode == "on")
    save_state(ctx.guild.id, state)
    await send_log(ctx.guild, state, "Partner invite " + mode,
                   "Welcome DMs include the partner invite line." if mode == "on"
                   else "Welcome DMs don't mention the partner.",
                   actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success("Partner invite " + mode,
        "Welcome DMs include the partner invite line." if mode == "on"
        else "Welcome DMs don't mention the partner. The footer falls back to just the network / server name.",
        user=ctx.author))


@network_prefix.command(name="message")
@_prefix_dm_admin()
async def network_message_prefix(ctx: commands.Context, *, text: str = ""):
    state = load_state(ctx.guild.id)
    if not text.strip():
        current = state.get("network_message")
        await _prefix_reply(ctx, embed=rnk_status(
            "Network message", current or f"Default: {DEFAULT_NETWORK_MESSAGE}",
            user=ctx.author))
        return
    if text.strip().lower() == "clear":
        state["network_message"] = None
        save_state(ctx.guild.id, state)
        await send_log(ctx.guild, state, "Network message reset",
                       "Network message is back to the default.", actor=ctx.author,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
        await _prefix_reply(ctx, embed=rnk_success(
            "Network message reset", f"Back to the default: {DEFAULT_NETWORK_MESSAGE}",
            user=ctx.author))
        return
    if len(text.strip()) > NETWORK_MESSAGE_MAX_CHARS:
        await _prefix_reply(ctx, embed=rnk_error(
            "Message too long", f"Keep the network message under {NETWORK_MESSAGE_MAX_CHARS} characters.",
            user=ctx.author))
        return
    state["network_message"] = text.strip()
    save_state(ctx.guild.id, state)
    await send_log(ctx.guild, state, "Network message updated",
                   f"Network message is now: {state['network_message']}", actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success(
        "Network message updated", state["network_message"], user=ctx.author))


@network_prefix.command(name="setup")
@_prefix_dm_admin()
async def network_setup_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    await _prefix_reply(ctx, embed=build_network_setup_embed(ctx.guild, state, user=ctx.author),
                        view=NetworkSetupView(ctx.guild))


@network_prefix.command(name="sharedroles")
@_prefix_dm_admin()
async def network_sharedroles_prefix(ctx: commands.Context, mode: str = "off"):
    state = load_state(ctx.guild.id)
    dm_state(state)["shared_roles"] = (mode.lower() == "on")
    save_state(ctx.guild.id, state)
    await send_log(ctx.guild, state, "Shared roles " + ("on" if mode.lower() == "on" else "off"),
                   "Shared-role list updated.", actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success("Shared roles " + ("on" if mode.lower() == "on" else "off"), "Shared-role list updated.", user=ctx.author))


# ------------------------------------------------------- prefix: logwebhook -

@client.group(name="logwebhook", invoke_without_command=True)
@_prefix_dm_admin()
async def logwebhook_prefix(ctx: commands.Context):
    await _prefix_reply(ctx, embed=rnk_info(
        "logwebhook",
        "Usage: `,logwebhook status` / `,logwebhook test` / `,logwebhook refresh`\n"
        "No URL to paste — 🪄 creates its own webhook in the log channel automatically.",
        user=ctx.author))


@logwebhook_prefix.command(name="status")
@_prefix_dm_admin()
async def logwebhook_status_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    await _prefix_reply(ctx, embed=rnk_status(
        "Log webhook", "\n".join(_logwebhook_status_lines(ctx.guild, state)),
        user=ctx.author))


@logwebhook_prefix.command(name="test")
@_prefix_dm_admin()
async def logwebhook_test_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    channel_id = _dm_log_channel_id(state) or state.get("log_channel_id")
    if not channel_id:
        await _prefix_reply(ctx, embed=rnk_error(
            "No log channel",
            "Set a log channel first — `/icon logchannel #channel` or /dmsetup → 3) Settings.",
            user=ctx.author))
        return
    result = await send_log(ctx.guild, state, "Log webhook test",
                            "This is a test log — if you can see it, logging works.",
                            actor=ctx.author, channel_id=channel_id)
    if result == "webhook":
        await _prefix_reply(ctx, embed=rnk_success("Test sent via webhook", "The test log went through 🪄's own webhook.", user=ctx.author))
    elif result == "channel":
        await _prefix_reply(ctx, embed=rnk_warning(
            "Test posted as a normal message",
            "The webhook isn't available — 🪄 needs the **Manage Webhooks** permission in the log channel.",
            user=ctx.author))
    else:
        await _prefix_reply(ctx, embed=rnk_error("Test failed", "I couldn't post in the log channel.", user=ctx.author))


@logwebhook_prefix.command(name="refresh")
@_prefix_dm_admin()
async def logwebhook_refresh_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    channel_id = _dm_log_channel_id(state) or state.get("log_channel_id")
    if not channel_id:
        await _prefix_reply(ctx, embed=rnk_error(
            "No log channel",
            "Set a log channel first — `/icon logchannel #channel` or /dmsetup → 3) Settings.",
            user=ctx.author))
        return
    await _delete_log_webhook(ctx.guild, state, channel_id)
    save_state(ctx.guild.id, state)
    result = await send_log(ctx.guild, state, "Log webhook refreshed",
                            "🪄's log webhook was recreated.",
                            actor=ctx.author, channel_id=channel_id)
    if result == "webhook":
        await _prefix_reply(ctx, embed=rnk_success("Webhook refreshed", "A fresh webhook was created.", user=ctx.author))
    elif result == "channel":
        await _prefix_reply(ctx, embed=rnk_warning(
            "Refresh posted as a normal message",
            "I couldn't create a webhook — 🪄 needs the **Manage Webhooks** permission in the log channel.",
            user=ctx.author))
    else:
        await _prefix_reply(ctx, embed=rnk_error("Refresh failed", "I couldn't post in the log channel.", user=ctx.author))


async def sync_automod_rules(guild, state, *, include_instant=True) -> tuple:
    """Create the 4 content rules + the member-profile rule, or
    update them in place if they already exist (never duplicates).
    Returns (ok, message). Needs Manage Server on the bot — checked
    first, plain error if it's missing. A legacy single "🪄 Filter"
    rule from the old one-rule setup is deleted on the way, since
    the 4+1 rules supersede it. With include_instant=False (used
    after a language change) the Instant Term rule is left alone —
    its list does not depend on languages."""
    cfg = automod_state(state)
    if not cfg["languages"]:
        return False, "Turn on at least one language first — `/automod language add <language>`."
    me = getattr(guild, "me", None)
    perms = getattr(me, "guild_permissions", None)
    if perms is not None and not getattr(perms, "manage_guild", False):
        return False, "Give 🪄 the **Manage Server** permission first — AutoMod rules need it."
    try:
        rules = await guild.fetch_automod_rules()
    except discord.Forbidden:
        return False, "Give 🪄 the **Manage Server** permission first — AutoMod rules need it."
    except discord.DiscordException as e:
        return False, f"Couldn't read the server's AutoMod rules ({e}). Try again."
    found = find_automod_rules(rules)
    legacy = find_automod_rule(rules, AUTOMOD_RULE_NAME)
    if legacy is not None:
        try:
            await legacy.delete(reason="🪄 Filter replaced by the 4-rule set")
        except discord.DiscordException:
            pass
        cfg.pop("legacy_rule_id", None)
    created, updated = 0, 0
    counts = {}
    for key, rule_name in AUTOMOD_RULES.items():
        if key == "instant" and not include_instant and cfg["rule_ids"].get(key):
            counts[key] = len(automod_rule_keywords(key, cfg))
            continue
        keywords = automod_rule_keywords(key, cfg)
        counts[key] = len(keywords)
        if not keywords and key != "evasion":
            continue  # nothing to put in this rule yet
        trigger = automod_trigger_for(key, cfg)
        actions = (automod_profile_actions() if key == "profiles"
                   else automod_actions())
        event_type = automod_rule_event_type(key)
        rule = found.get(key)
        try:
            if rule is not None:
                await rule.edit(name=rule_name, event_type=event_type,
                                trigger=trigger, actions=actions,
                                enabled=True, reason="🪄 AutoMod sync")
                cfg["rule_ids"][key] = int(rule.id)
                updated += 1
            else:
                new_rule = await guild.create_automod_rule(
                    name=rule_name, event_type=event_type,
                    trigger=trigger, actions=actions, enabled=True,
                    reason="🪄 AutoMod setup")
                cfg["rule_ids"][key] = int(new_rule.id)
                created += 1
        except discord.Forbidden:
            return False, "Give 🪄 the **Manage Server** permission first — AutoMod rules need it."
        except discord.HTTPException as e:
            return False, (f"Discord refused the {rule_name} rule ({e}). The server may "
                           "already have the max number of AutoMod rules — delete an unused "
                           "one in Server Settings > Safety > AutoMod and try again.")
    save_state(guild.id, state)
    parts = ", ".join(f"{AUTOMOD_RULES[k]} ({counts[k]})" for k in AUTOMOD_RULES)
    return True, (f"AutoMod on — {created} created, {updated} updated: {parts}. "
                  f"Content rules block messages; 🪄 Profiles blocks member "
                  f"interactions when a profile is edited.")


async def sync_automod_rule(guild, state) -> tuple:
    """Back-compat wrapper: sync all 5 rules."""
    return await sync_automod_rules(guild, state)


async def delete_automod_rules(guild, state) -> tuple:
    """Delete all 🪄 AutoMod rules (the 4 content rules, the profile
    rule, and any legacy "🪄 Filter" rule). Languages + allowlist are
    kept, so /automod setup brings them straight back."""
    cfg = automod_state(state)
    try:
        rules = await guild.fetch_automod_rules()
    except discord.DiscordException:
        return False, "Couldn't read the server's AutoMod rules. Try again."
    found = find_automod_rules(rules)
    legacy = find_automod_rule(rules, AUTOMOD_RULE_NAME)
    if legacy is not None:
        found["legacy"] = legacy
    if not found:
        cfg["rule_ids"] = {key: None for key in AUTOMOD_RULES}
        save_state(guild.id, state)
        return False, "No 🪄 AutoMod rules to delete — AutoMod isn't set up in this server."
    deleted = 0
    for key, rule in found.items():
        try:
            await rule.delete(reason="🪄 AutoMod removed")
            deleted += 1
        except discord.Forbidden:
            return False, "Give 🪄 the **Manage Server** permission first."
        except discord.DiscordException as e:
            return False, f"Couldn't delete the rules ({e})."
        if key in cfg["rule_ids"]:
            cfg["rule_ids"][key] = None
    cfg.pop("legacy_rule_id", None)
    save_state(guild.id, state)
    return True, (f"{deleted} 🪄 AutoMod rule(s) deleted — AutoMod is off. "
                  "Your languages and allowlist are kept.")


async def delete_automod_rule(guild, state) -> tuple:
    """Back-compat wrapper: delete all 🪄 rules."""
    return await delete_automod_rules(guild, state)


async def _automod_resync_after_change(guild, state, *, include_instant=False) -> str:
    """After a language/allowlist change: if any rule exists, push the
    change to Discord now. Language changes skip the Instant Term
    rule (its list never changes); allowlist changes include it,
    since the allowlist is shared by every rule. Returns text to
    append to the reply."""
    cfg = automod_state(state)
    if not any(cfg["rule_ids"].values()):
        return " — run `/automod setup` to turn the filter on."
    ok, msg = await sync_automod_rules(guild, state, include_instant=include_instant)
    return " — rules updated." if ok else f" — couldn't update the rules: {msg}"


# ---------------------------------------------------------- /automod ------

automod_group = app_commands.Group(
    name="automod", description="Discord AutoMod setup — 🪄 creates 4 filter rules + a profile rule")


@automod_group.command(name="setup", description="Create (or update) the 🪄 AutoMod rules (4 content + profile)")
@_slash_dm_admin()
async def automod_setup_slash(interaction: discord.Interaction):
    state = load_state(interaction.guild_id)
    ok, msg = await sync_automod_rules(interaction.guild, state)
    embed = (rnk_success("AutoMod on", msg, user=interaction.user) if ok
             else rnk_error("AutoMod setup failed", msg, user=interaction.user))
    await interaction.response.send_message(embed=embed, ephemeral=True)


@automod_group.command(name="status", description="Show the AutoMod rules, languages and allowlist")
@_slash_dm_admin()
async def automod_status_slash(interaction: discord.Interaction):
    state = load_state(interaction.guild_id)
    await interaction.response.send_message(embed=rnk_status(
        "AutoMod", "\n".join(automod_status_lines(interaction.guild, state)),
        user=interaction.user), ephemeral=True)


@automod_group.command(name="disable", description="Delete the 🪄 AutoMod rules")
@_slash_dm_admin()
async def automod_disable_slash(interaction: discord.Interaction):
    state = load_state(interaction.guild_id)
    ok, msg = await delete_automod_rules(interaction.guild, state)
    embed = (rnk_success("AutoMod off", msg, user=interaction.user) if ok
             else rnk_error("AutoMod disable failed", msg, user=interaction.user))
    await interaction.response.send_message(embed=embed, ephemeral=True)


@automod_group.command(name="languages", description="Show which filter languages are on")
@_slash_dm_admin()
async def automod_languages_slash(interaction: discord.Interaction):
    state = load_state(interaction.guild_id)
    cfg = automod_state(state)
    on = [AUTOMOD_LANGUAGES[lang][0] for lang in cfg["languages"]]
    off = [label for key, (label, _s, _p) in AUTOMOD_LANGUAGES.items()
           if key not in cfg["languages"]]
    desc = "On: " + ", ".join(on)
    if off:
        desc += "\nOff: " + ", ".join(off)
    await interaction.response.send_message(embed=rnk_status(
        "Filter languages", desc, user=interaction.user), ephemeral=True)


@automod_group.command(name="language", description="Turn one filter language on or off")
@app_commands.describe(action="add or remove a language",
                        language="Which language")
@app_commands.choices(
    action=[app_commands.Choice(name="add", value="add"),
            app_commands.Choice(name="remove", value="remove")],
    language=[app_commands.Choice(name=label, value=key)
              for key, (label, _s, _p) in AUTOMOD_LANGUAGES.items()])
@_slash_dm_admin()
async def automod_language_slash(interaction: discord.Interaction, action: str, language: str):
    state = load_state(interaction.guild_id)
    cfg = automod_state(state)
    if action == "add":
        ok, msg = automod_add_language(cfg, language)
    else:
        ok, msg = automod_remove_language(cfg, language)
    if not ok:
        await interaction.response.send_message(embed=rnk_error(
            "Language not changed", msg, user=interaction.user), ephemeral=True)
        return
    save_state(interaction.guild_id, state)
    msg += await _automod_resync_after_change(interaction.guild, state)
    await interaction.response.send_message(embed=rnk_success(
        "Language updated", msg, user=interaction.user), ephemeral=True)


tree.add_command(automod_group)


@client.group(name="automod", invoke_without_command=True)
async def automod_prefix(ctx: commands.Context):
    await _prefix_reply(ctx, embed=rnk_info(
        "automod",
        "Usage: `,automod setup` • `,automod status` • `,automod disable` • "
        "`,automod languages` • `,automod language add|remove <language>`",
        user=ctx.author))


@automod_prefix.command(name="setup")
@_prefix_dm_admin()
async def automod_setup_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    ok, msg = await sync_automod_rules(ctx.guild, state)
    embed = (rnk_success("AutoMod on", msg, user=ctx.author) if ok
             else rnk_error("AutoMod setup failed", msg, user=ctx.author))
    await _prefix_reply(ctx, embed=embed)


@automod_prefix.command(name="status")
@_prefix_dm_admin()
async def automod_status_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    await _prefix_reply(ctx, embed=rnk_status(
        "AutoMod", "\n".join(automod_status_lines(ctx.guild, state)),
        user=ctx.author))


@automod_prefix.command(name="disable")
@_prefix_dm_admin()
async def automod_disable_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    ok, msg = await delete_automod_rules(ctx.guild, state)
    embed = (rnk_success("AutoMod off", msg, user=ctx.author) if ok
             else rnk_error("AutoMod disable failed", msg, user=ctx.author))
    await _prefix_reply(ctx, embed=embed)


@automod_prefix.command(name="languages")
@_prefix_dm_admin()
async def automod_languages_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    cfg = automod_state(state)
    on = [AUTOMOD_LANGUAGES[lang][0] for lang in cfg["languages"]]
    off = [label for key, (label, _s, _p) in AUTOMOD_LANGUAGES.items()
           if key not in cfg["languages"]]
    desc = "On: " + ", ".join(on)
    if off:
        desc += "\nOff: " + ", ".join(off)
    await _prefix_reply(ctx, embed=rnk_status(
        "Filter languages", desc, user=ctx.author))


@automod_prefix.command(name="language")
@_prefix_dm_admin()
async def automod_language_prefix(ctx: commands.Context, action: str = None, *, language: str = ""):
    state = load_state(ctx.guild.id)
    cfg = automod_state(state)
    if action is None or action.lower() not in ("add", "remove") or not language.strip():
        await _prefix_reply(ctx, embed=rnk_error(
            "Usage", "`,automod language add|remove <language>` — e.g. `,automod language remove French`.",
            user=ctx.author))
        return
    if action.lower() == "add":
        ok, msg = automod_add_language(cfg, language)
    else:
        ok, msg = automod_remove_language(cfg, language)
    if not ok:
        await _prefix_reply(ctx, embed=rnk_error(
            "Language not changed", msg, user=ctx.author))
        return
    save_state(ctx.guild.id, state)
    msg += await _automod_resync_after_change(ctx.guild, state)
    await _prefix_reply(ctx, embed=rnk_success("Language updated", msg, user=ctx.author))


# ----------------------------------------------------------- /filter ------

filter_group = app_commands.Group(
    name="filter", description="Allow certain words past the AutoMod filter")


@filter_group.command(name="allow", description="Allow a word past the filter, remove it, or list allowed words")
@app_commands.describe(action="add, remove or list",
                        word="Word to allow (not needed for list)")
@app_commands.choices(action=[app_commands.Choice(name="add", value="add"),
                              app_commands.Choice(name="remove", value="remove"),
                              app_commands.Choice(name="list", value="list")])
@_slash_dm_admin()
async def filter_allow_slash(interaction: discord.Interaction, action: str = "add", word: str = None):
    state = load_state(interaction.guild_id)
    cfg = automod_state(state)
    if action == "list":
        allow = cfg["allowlist"]
        await interaction.response.send_message(embed=rnk_status(
            "Allowed words",
            ", ".join(f"`{w}`" for w in allow) if allow else "None — nothing is allowed past the filter.",
            user=interaction.user), ephemeral=True)
        return
    if action == "remove":
        ok, msg = automod_allow_remove(cfg, word)
    else:
        ok, msg = automod_allow_add(cfg, word)
    if not ok:
        await interaction.response.send_message(embed=rnk_error(
            "Allowlist not changed", msg, user=interaction.user), ephemeral=True)
        return
    save_state(interaction.guild_id, state)
    msg += await _automod_resync_after_change(interaction.guild, state, include_instant=True)
    await interaction.response.send_message(embed=rnk_success(
        "Allowlist updated", msg, user=interaction.user), ephemeral=True)


tree.add_command(filter_group)


@client.group(name="filter", invoke_without_command=True)
async def filter_prefix(ctx: commands.Context):
    await _prefix_reply(ctx, embed=rnk_info(
        "filter",
        "Usage: `,filter allow <word>` • `,filter allow remove <word>` • `,filter allow list`",
        user=ctx.author))


@filter_prefix.command(name="allow")
@_prefix_dm_admin()
async def filter_allow_prefix(ctx: commands.Context, *, text: str = ""):
    state = load_state(ctx.guild.id)
    cfg = automod_state(state)
    parts = text.strip().split(None, 1)
    if not parts:
        await _prefix_reply(ctx, embed=rnk_error(
            "Usage", "`,filter allow <word>` • `,filter allow remove <word>` • `,filter allow list`",
            user=ctx.author))
        return
    first = parts[0].lower()
    if first == "list":
        allow = cfg["allowlist"]
        await _prefix_reply(ctx, embed=rnk_status(
            "Allowed words",
            ", ".join(f"`{w}`" for w in allow) if allow else "None — nothing is allowed past the filter.",
            user=ctx.author))
        return
    if first == "remove":
        ok, msg = automod_allow_remove(cfg, parts[1] if len(parts) > 1 else "")
    elif first == "add":
        ok, msg = automod_allow_add(cfg, parts[1] if len(parts) > 1 else "")
    else:
        ok, msg = automod_allow_add(cfg, text)
    if not ok:
        await _prefix_reply(ctx, embed=rnk_error(
            "Allowlist not changed", msg, user=ctx.author))
        return
    save_state(ctx.guild.id, state)
    msg += await _automod_resync_after_change(ctx.guild, state, include_instant=True)
    await _prefix_reply(ctx, embed=rnk_success("Allowlist updated", msg, user=ctx.author))


# ------------------------------------------------- prefix: roleguard ------
# Bot owner + server owner only (global prefix check + per-command
# check, same as ,automod /,filter). No slash commands.

def _parse_mention_id(text: str):
    """int id from a mention (<@&123>, <@123>, <@!123>) or a bare id, or None."""
    if not text:
        return None
    digits = re.sub(r"\D", "", str(text))
    return int(digits) if digits else None


def _whitelist_text_action(cfg, text, guild, group_name):
    """Parse `,roleguard whitelist ...` / `,stripstaff whitelist ...`
    text: 'role @role' | 'user @user' | 'remove role @role' |
    'remove user @user' | 'list'. Mutates cfg's whitelist_roles /
    whitelist_users. Returns (ok, message, listed)."""
    usage = (f"`,{group_name} whitelist role @role` • `,{group_name} whitelist user @user` • "
             f"`,{group_name} whitelist remove role @role` • "
             f"`,{group_name} whitelist remove user @user` • `,{group_name} whitelist list`")
    parts = (text or "").strip().split()
    if not parts:
        return False, f"Usage: {usage}", False
    if parts[0].lower() == "list":
        roles = [guild.get_role(rid) for rid in cfg.get("whitelist_roles", [])]
        role_names = [f"@{r.name}" for r in roles if r is not None]
        users = [guild.get_member(uid) for uid in cfg.get("whitelist_users", [])]
        user_names = [f"@{u.display_name}" for u in users if u is not None]
        lines = ["Roles: " + (", ".join(role_names) if role_names else "none"),
                 "Users: " + (", ".join(user_names) if user_names else "none")]
        return True, "\n".join(lines), True
    remove = parts[0].lower() == "remove"
    rest = parts[1:] if remove else parts
    if len(rest) != 2 or rest[0].lower() not in ("role", "user"):
        return False, f"Usage: {usage}", False
    kind, target = rest[0].lower(), rest[1]
    tid = _parse_mention_id(target)
    if tid is None:
        return False, "Couldn't read that — mention a role or a user.", False
    key = "whitelist_roles" if kind == "role" else "whitelist_users"
    current = [int(v) for v in cfg.get(key, [])]
    if remove:
        if tid not in current:
            return False, f"That {kind} isn't whitelisted.", False
        cfg[key] = [v for v in current if v != tid]
        return True, f"Removed that {kind} from the whitelist.", False
    if tid in current:
        return False, f"That {kind} is already whitelisted.", False
    current.append(tid)
    cfg[key] = current
    return True, f"Whitelisted that {kind}.", False


@client.group(name="roleguard", invoke_without_command=True)
async def roleguard_prefix(ctx: commands.Context):
    await _prefix_reply(ctx, embed=rnk_info(
        "roleguard",
        "Usage: `,roleguard status` • `,roleguard snapshot` • "
        "`,roleguard whitelist role @role` • `,roleguard whitelist user @user` • "
        "`,roleguard whitelist remove role @role` • "
        "`,roleguard whitelist remove user @user` • `,roleguard whitelist list`",
        user=ctx.author))


@roleguard_prefix.command(name="status")
@_prefix_dm_admin()
async def roleguard_status_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    cfg = roleguard_state(state)
    lines = [
        f"Enabled: {'yes' if cfg['enabled'] else 'no'}",
        f"Snapshot: {len(cfg['snapshot'])} role(s)",
        f"Whitelist: {len(cfg['whitelist_roles'])} role(s), "
        f"{len(cfg['whitelist_users'])} user(s)",
        f"Mass-change alert: {cfg['mass_threshold']} change(s) in "
        f"{cfg['mass_window_seconds']}s",
        f"Recent changes tracked: {len(cfg['recent'])}",
    ]
    await _prefix_reply(ctx, embed=rnk_status(
        "Role guard", "\n".join(lines), user=ctx.author))


@roleguard_prefix.command(name="snapshot")
@_prefix_dm_admin()
async def roleguard_snapshot_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    cfg = roleguard_state(state)
    cfg["snapshot"] = snapshot_role_permissions(ctx.guild.roles)
    save_state(ctx.guild.id, state)
    await _prefix_reply(ctx, embed=rnk_success(
        "Snapshot saved", f"{len(cfg['snapshot'])} role(s) snapshotted.",
        user=ctx.author))


@roleguard_prefix.command(name="whitelist")
@_prefix_dm_admin()
async def roleguard_whitelist_prefix(ctx: commands.Context, *, text: str = ""):
    state = load_state(ctx.guild.id)
    cfg = roleguard_state(state)
    ok, msg, listed = _whitelist_text_action(cfg, text, ctx.guild, "roleguard")
    if not ok:
        await _prefix_reply(ctx, embed=rnk_error(
            "Whitelist not changed", msg, user=ctx.author))
        return
    save_state(ctx.guild.id, state)
    title = "Whitelist" if listed else "Whitelist updated"
    await _prefix_reply(ctx, embed=rnk_success(title, msg, user=ctx.author))


# -------------------------------------------------- prefix: filterbot -----
# In-bot word filter — separate from Discord AutoMod (`,filter` is the
# AutoMod allowlist and is untouched). Bot owner + server owner only,
# prefix-only, no slash commands.

@client.group(name="filterbot", invoke_without_command=True)
async def filterbot_prefix(ctx: commands.Context):
    await _prefix_reply(ctx, embed=rnk_info(
        "filterbot",
        "Usage: `,filterbot status` • `,filterbot on|off` • `,filterbot dryrun on|off` • "
        "`,filterbot languages` • `,filterbot language add|remove <language>` • "
        "`,filterbot test <text>` • `,filterbot unfilter <word>` • "
        "`,filterbot unfilter confirm` • `,filterbot refilter <word>` • "
        "`,filterbot strikes [@user]`",
        user=ctx.author))


@filterbot_prefix.command(name="status")
@_prefix_dm_admin()
async def filterbot_status_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    cfg = filterbot_state(state)
    labels = [AUTOMOD_LANGUAGES[lang][0] for lang in cfg["languages"]]
    lines = [
        f"Enabled: {'yes' if cfg['enabled'] else 'no'}",
        f"Dry run: {'on — matches are logged only' if cfg['dry_run'] else 'off'}",
        f"Languages on ({len(labels)}/12): " + ", ".join(labels),
        f"Unfiltered words: {len(cfg['unfiltered'])}",
        f"Strikes recorded: {sum(int(v) for v in cfg['strikes'].values())} "
        f"across {len(cfg['strikes'])} user(s)",
    ]
    await _prefix_reply(ctx, embed=rnk_status(
        "Filterbot", "\n".join(lines), user=ctx.author))


@filterbot_prefix.command(name="on")
@_prefix_dm_admin()
async def filterbot_on_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    cfg = filterbot_state(state)
    cfg["enabled"] = True
    save_state(ctx.guild.id, state)
    await _prefix_reply(ctx, embed=rnk_success(
        "Filterbot on", "Messages matching the filter are deleted + struck.",
        user=ctx.author))


@filterbot_prefix.command(name="off")
@_prefix_dm_admin()
async def filterbot_off_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    cfg = filterbot_state(state)
    cfg["enabled"] = False
    save_state(ctx.guild.id, state)
    await _prefix_reply(ctx, embed=rnk_success(
        "Filterbot off", "Messages are no longer filtered in-bot.",
        user=ctx.author))


@filterbot_prefix.command(name="dryrun")
@_prefix_dm_admin()
async def filterbot_dryrun_prefix(ctx: commands.Context, mode: str = ""):
    if mode.lower() not in ("on", "off"):
        await _prefix_reply(ctx, embed=rnk_error(
            "Usage", "`,filterbot dryrun on|off` — on = log matches, never delete or strike.",
            user=ctx.author))
        return
    state = load_state(ctx.guild.id)
    cfg = filterbot_state(state)
    cfg["dry_run"] = mode.lower() == "on"
    save_state(ctx.guild.id, state)
    await _prefix_reply(ctx, embed=rnk_success(
        "Dry run " + mode.lower(),
        "Matches are logged only, nothing is deleted or struck."
        if cfg["dry_run"] else "Matches are deleted and struck again.",
        user=ctx.author))


@filterbot_prefix.command(name="languages")
@_prefix_dm_admin()
async def filterbot_languages_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    cfg = filterbot_state(state)
    on = [AUTOMOD_LANGUAGES[lang][0] for lang in cfg["languages"]]
    off = [label for key, (label, _s, _p) in AUTOMOD_LANGUAGES.items()
           if key not in cfg["languages"]]
    desc = "On: " + ", ".join(on)
    if off:
        desc += "\nOff: " + ", ".join(off)
    desc += "\nInstant pack: always on."
    await _prefix_reply(ctx, embed=rnk_status(
        "Filter languages", desc, user=ctx.author))


@filterbot_prefix.command(name="language")
@_prefix_dm_admin()
async def filterbot_language_prefix(ctx: commands.Context, action: str = None, *, language: str = ""):
    state = load_state(ctx.guild.id)
    cfg = filterbot_state(state)
    if action is None or action.lower() not in ("add", "remove") or not language.strip():
        await _prefix_reply(ctx, embed=rnk_error(
            "Usage", "`,filterbot language add|remove <language>` — e.g. `,filterbot language remove French`.",
            user=ctx.author))
        return
    if action.lower() == "add":
        ok, msg = filterbot_add_language(cfg, language)
    else:
        ok, msg = filterbot_remove_language(cfg, language)
    if not ok:
        await _prefix_reply(ctx, embed=rnk_error(
            "Language not changed", msg, user=ctx.author))
        return
    save_state(ctx.guild.id, state)
    await _prefix_reply(ctx, embed=rnk_success("Language updated", msg, user=ctx.author))


@filterbot_prefix.command(name="test")
@_prefix_dm_admin()
async def filterbot_test_prefix(ctx: commands.Context, *, text: str = ""):
    state = load_state(ctx.guild.id)
    cfg = filterbot_state(state)
    if not text.strip():
        await _prefix_reply(ctx, embed=rnk_error(
            "Usage", "`,filterbot test <text>` — reports what would match, takes no action.",
            user=ctx.author))
        return
    matches = filterbot_match(text, cfg)
    if not matches:
        await _prefix_reply(ctx, embed=rnk_status(
            "Filter test", "No match — nothing would happen.", user=ctx.author))
        return
    # Category labels only — the matched word itself is never echoed.
    lines = [f"matched: {m['pack']} pack, entry length {len(m['entry'])}, kind: {m['kind']}"
             for m in matches]
    await _prefix_reply(ctx, embed=rnk_status(
        "Filter test",
        f"{len(matches)} match(es) — no action taken:\n" + "\n".join(lines),
        user=ctx.author))


@filterbot_prefix.command(name="unfilter")
@_prefix_dm_admin()
async def filterbot_unfilter_prefix(ctx: commands.Context, *, text: str = ""):
    state = load_state(ctx.guild.id)
    cfg = filterbot_state(state)
    parts = (text or "").strip().split()
    word = parts[0].lower() if parts else ""
    if word == "confirm":
        pending = cfg.get("pending_unfilter") or {}
        pword = pending.get("word")
        if not pword:
            await _prefix_reply(ctx, embed=rnk_error(
                "Nothing to confirm",
                "Run `,filterbot unfilter <word>` first — it shows a preview to confirm.",
                user=ctx.author))
            return
        at = _parse_iso_timestamp(pending.get("at"))
        if at is None or (datetime.now(timezone.utc) - at) > timedelta(minutes=10):
            cfg["pending_unfilter"] = {}
            save_state(ctx.guild.id, state)
            await _prefix_reply(ctx, embed=rnk_error(
                "Confirmation expired",
                "That preview is over 10 minutes old — run `,filterbot unfilter <word>` again.",
                user=ctx.author))
            return
        removed, = filterbot_unfilter_apply(cfg, pword)
        cfg["pending_unfilter"] = {}
        save_state(ctx.guild.id, state)
        await send_log(ctx.guild, state, "Filter unfilter",
                       f"`{pword}` unfiltered — {len(removed)} entr"
                       f"{'y' if len(removed) == 1 else 'ies'} removed from matching.",
                       actor=ctx.author, channel_id=state.get("log_channel_id"))
        await _prefix_reply(ctx, embed=rnk_success(
            "Unfiltered",
            f"`{pword}` is unfiltered — {len(removed)} entries removed from matching. "
            f"Restore with `,filterbot refilter {pword}`.",
            user=ctx.author))
        return
    if not word:
        await _prefix_reply(ctx, embed=rnk_error(
            "Usage", "`,filterbot unfilter <word>` — then `,filterbot unfilter confirm` within 10 minutes.",
            user=ctx.author))
        return
    preview = filterbot_unfilter_preview(cfg, word)
    if not preview:
        await _prefix_reply(ctx, embed=rnk_status(
            "Unfilter", f"No filter entries for `{word}` — nothing to remove.",
            user=ctx.author))
        return
    cfg["pending_unfilter"] = {"word": word,
                               "at": datetime.now(timezone.utc).isoformat()}
    save_state(ctx.guild.id, state)
    await _prefix_reply(ctx, embed=rnk_warning(
        "Unfilter preview",
        f"Unfiltering `{word}` would remove {len(preview)} entries from matching. "
        "Run `,filterbot unfilter confirm` within 10 minutes to apply it.",
        user=ctx.author))


@filterbot_prefix.command(name="refilter")
@_prefix_dm_admin()
async def filterbot_refilter_prefix(ctx: commands.Context, *, text: str = ""):
    state = load_state(ctx.guild.id)
    cfg = filterbot_state(state)
    parts = (text or "").strip().split()
    word = parts[0].lower() if parts else ""
    if not word:
        await _prefix_reply(ctx, embed=rnk_error(
            "Usage", "`,filterbot refilter <word>` — restores exactly what unfilter removed.",
            user=ctx.author))
        return
    restored = filterbot_refilter(cfg, word)
    if not restored:
        await _prefix_reply(ctx, embed=rnk_error(
            "Nothing to restore", f"`{word}` has no stored unfilter.",
            user=ctx.author))
        return
    save_state(ctx.guild.id, state)
    await send_log(ctx.guild, state, "Filter refilter",
                   f"`{word}` is filtered again — {len(restored)} entr"
                   f"{'y' if len(restored) == 1 else 'ies'} restored.",
                   actor=ctx.author, channel_id=state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success(
        "Refiltered",
        f"`{word}` is filtered again — {len(restored)} entries restored.",
        user=ctx.author))


@filterbot_prefix.command(name="strikes")
@_prefix_dm_admin()
async def filterbot_strikes_prefix(ctx: commands.Context, user: discord.Member = None):
    state = load_state(ctx.guild.id)
    cfg = filterbot_state(state)
    if user is not None:
        count = filterbot_strike_count(cfg, user.id)
        nxt = STRIKE_ACTIONS[min(count, len(STRIKE_ACTIONS) - 1)]
        await _prefix_reply(ctx, embed=rnk_status(
            "Strikes",
            f"<@{user.id}>: {count} strike(s). Next strike: {nxt.replace('_', ' ')}.",
            user=ctx.author))
        return
    strikes = cfg.get("strikes") or {}
    if not strikes:
        await _prefix_reply(ctx, embed=rnk_status(
            "Strikes", "No strikes recorded.", user=ctx.author))
        return
    top = sorted(strikes.items(), key=lambda kv: -int(kv[1]))[:10]
    lines = [f"<@{uid}>: {count} strike(s)" for uid, count in top]
    await _prefix_reply(ctx, embed=rnk_status(
        "Strikes", "\n".join(lines), user=ctx.author))


# ------------------------------------------------ prefix: stripstaff -----
# Inactivity staff cleanup. Bot owner + server owner only, prefix-only,
# no slash commands.

@client.group(name="stripstaff", invoke_without_command=True)
async def stripstaff_prefix(ctx: commands.Context):
    await _prefix_reply(ctx, embed=rnk_info(
        "stripstaff",
        "Usage: `,stripstaff status` • `,stripstaff setstaff @role` • "
        "`,stripstaff removestaff @role` • `,stripstaff whitelist role @role` • "
        "`,stripstaff whitelist user @user` • `,stripstaff whitelist remove role @role` • "
        "`,stripstaff whitelist remove user @user` • `,stripstaff whitelist list` • "
        "`,stripstaff strip @user` • `,stripstaff restore @user` • `,stripstaff activity [@user]`",
        user=ctx.author))


@stripstaff_prefix.command(name="status")
@_prefix_dm_admin()
async def stripstaff_status_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    cfg = stripstaff_state(state)
    lines = [
        f"Enabled: {'yes' if cfg['enabled'] else 'no'}",
        f"Warn after: {cfg['inactive_days']} inactive days, "
        f"strip after {cfg['inactive_days'] + cfg['grace_days']} days",
        f"Staff roles: {len(cfg['staff_roles'])}",
        f"Whitelist: {len(cfg['whitelist_roles'])} role(s), "
        f"{len(cfg['whitelist_users'])} user(s)",
        f"Activity tracked: {len(cfg['activity'])} user(s), "
        f"warned: {len(cfg['warned'])}, saved role sets: {len(cfg['saved_roles'])}",
    ]
    await _prefix_reply(ctx, embed=rnk_status(
        "Stripstaff", "\n".join(lines), user=ctx.author))


@stripstaff_prefix.command(name="setstaff")
@_prefix_dm_admin()
async def stripstaff_setstaff_prefix(ctx: commands.Context, role: discord.Role):
    state = load_state(ctx.guild.id)
    cfg = stripstaff_state(state)
    if int(role.id) in [int(r) for r in cfg["staff_roles"]]:
        await _prefix_reply(ctx, embed=rnk_error(
            "Already a staff role", f"**{role.name}** is already a staff-tier role.",
            user=ctx.author))
        return
    cfg["staff_roles"].append(int(role.id))
    save_state(ctx.guild.id, state)
    await _prefix_reply(ctx, embed=rnk_success(
        "Staff role added",
        f"**{role.name}** is now a staff-tier role — holders inactive for "
        f"{cfg['inactive_days']} days get warned, then stripped after "
        f"{cfg['inactive_days'] + cfg['grace_days']} days.",
        user=ctx.author))


@stripstaff_prefix.command(name="removestaff")
@_prefix_dm_admin()
async def stripstaff_removestaff_prefix(ctx: commands.Context, role: discord.Role):
    state = load_state(ctx.guild.id)
    cfg = stripstaff_state(state)
    if int(role.id) not in [int(r) for r in cfg["staff_roles"]]:
        await _prefix_reply(ctx, embed=rnk_error(
            "Not a staff role", f"**{role.name}** isn't a staff-tier role.",
            user=ctx.author))
        return
    cfg["staff_roles"] = [r for r in cfg["staff_roles"] if int(r) != int(role.id)]
    save_state(ctx.guild.id, state)
    await _prefix_reply(ctx, embed=rnk_success(
        "Staff role removed", f"**{role.name}** is no longer a staff-tier role.",
        user=ctx.author))


@stripstaff_prefix.command(name="whitelist")
@_prefix_dm_admin()
async def stripstaff_whitelist_prefix(ctx: commands.Context, *, text: str = ""):
    state = load_state(ctx.guild.id)
    cfg = stripstaff_state(state)
    ok, msg, listed = _whitelist_text_action(cfg, text, ctx.guild, "stripstaff")
    if not ok:
        await _prefix_reply(ctx, embed=rnk_error(
            "Whitelist not changed", msg, user=ctx.author))
        return
    save_state(ctx.guild.id, state)
    title = "Whitelist" if listed else "Whitelist updated"
    await _prefix_reply(ctx, embed=rnk_success(title, msg, user=ctx.author))


@stripstaff_prefix.command(name="strip")
@_prefix_dm_admin()
async def stripstaff_strip_prefix(ctx: commands.Context, user: discord.Member):
    state = load_state(ctx.guild.id)
    cfg = stripstaff_state(state)
    to_remove = stripstaff_roles_to_remove(
        [r.id for r in user.roles], cfg["staff_roles"], cfg["whitelist_roles"])
    if not to_remove:
        await _prefix_reply(ctx, embed=rnk_status(
            "Stripstaff", f"<@{user.id}> has no removable staff roles.",
            user=ctx.author))
        return
    roles = [ctx.guild.get_role(rid) for rid in to_remove]
    roles = [r for r in roles if r is not None]
    try:
        if roles:
            await user.remove_roles(*roles, reason="Stripstaff: manual strip")
    except discord.DiscordException:
        await _prefix_reply(ctx, embed=rnk_error(
            "Couldn't remove roles",
            "Missing Manage Roles, or the roles sit above the bot.",
            user=ctx.author))
        return
    cfg.setdefault("saved_roles", {})[str(user.id)] = to_remove
    save_state(ctx.guild.id, state)
    names = ", ".join(f"**{r.name}**" for r in roles) or "staff roles"
    await send_log(ctx.guild, state, "Stripstaff: staff roles removed",
                   f"<@{user.id}> stripped now — removed {names} (saved, "
                   "restore with `,stripstaff restore`).",
                   actor=ctx.author, channel_id=state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success(
        "Staff roles removed",
        f"Removed {names} from <@{user.id}> (saved — restore with "
        "`,stripstaff restore`).",
        user=ctx.author))


@stripstaff_prefix.command(name="restore")
@_prefix_dm_admin()
async def stripstaff_restore_prefix(ctx: commands.Context, user: discord.Member):
    state = load_state(ctx.guild.id)
    cfg = stripstaff_state(state)
    saved = (cfg.get("saved_roles") or {}).get(str(user.id))
    if not saved:
        await _prefix_reply(ctx, embed=rnk_error(
            "Nothing to restore", f"No saved roles for <@{user.id}>.",
            user=ctx.author))
        return
    roles = [ctx.guild.get_role(rid) for rid in saved]
    roles = [r for r in roles if r is not None]
    try:
        if roles:
            await user.add_roles(*roles, reason="Stripstaff: restore")
    except discord.DiscordException:
        await _prefix_reply(ctx, embed=rnk_error(
            "Couldn't restore roles",
            "Missing Manage Roles, or the roles sit above the bot.",
            user=ctx.author))
        return
    cfg["saved_roles"].pop(str(user.id), None)
    save_state(ctx.guild.id, state)
    names = ", ".join(f"**{r.name}**" for r in roles) or "saved roles"
    await send_log(ctx.guild, state, "Stripstaff: staff roles restored",
                   f"<@{user.id}> got back {names}.",
                   actor=ctx.author, channel_id=state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success(
        "Staff roles restored", f"Gave <@{user.id}> back {names}.",
        user=ctx.author))


@stripstaff_prefix.command(name="activity")
@_prefix_dm_admin()
async def stripstaff_activity_prefix(ctx: commands.Context, user: discord.Member = None):
    state = load_state(ctx.guild.id)
    cfg = stripstaff_state(state)
    target = user or ctx.author
    last = last_activity(cfg, target.id)
    now = datetime.now(timezone.utc)
    if last is None:
        desc = f"<@{target.id}>: never tracked."
    else:
        dt = _parse_iso_timestamp(last)
        days = (now - dt).days if dt is not None else "?"
        desc = (f"<@{target.id}>: last active {last} ({days} day(s) ago) — "
                f"status: {stripstaff_due(cfg, target.id, now)}.")
    await _prefix_reply(ctx, embed=rnk_status(
        "Activity", desc, user=ctx.author))


# ------------------------------------------------- mass DM / broadcast ----
# Bot owner OR server owner only. Slow by design: batches of 10, 60s
# between batches, ~2s between sends inside a batch. Mass DMs are
# the fastest way to get a bot flagged by Discord — use sparingly,
# only to members who expect it, and keep batches slow.

BROADCAST_WARNING = ("Warning: mass DMs are the fastest way to get a bot flagged by Discord. "
                     "Use sparingly, only to members who expect it, and keep batches slow — "
                     "that's why the defaults are slow (10 per batch, 60s between batches).")


def _member_dicts(guild):
    return [{"id": int(m.id), "bot": bool(m.bot),
             "roles": [int(r.id) for r in getattr(m, "roles", [])]}
            for m in guild.members]


async def _run_broadcast(guild_id: int, broadcast_id: str):
    """Send one broadcast in batches. Persists sent/failed after every
    batch, so a cancel / restart / resume never re-DMs anyone."""
    guild = client.get_guild(guild_id)
    if guild is None:
        return
    state = load_state(guild_id)
    dm = dm_state(state)
    bc = (dm.get("broadcasts") or {}).get(broadcast_id)
    if bc is None:
        return
    batches = chunk_list(bc["targets"], bc["batch_size"])
    total_batches = len(batches)
    for batch_no, batch in enumerate(batches, start=1):
        state = load_state(guild_id)
        dm = dm_state(state)
        bc = (dm.get("broadcasts") or {}).get(broadcast_id)
        if bc is None or bc.get("status") in ("cancelled", "done"):
            return
        for uid in batch:
            if uid in (bc.get("sent") or []) or str(uid) in (bc.get("failed") or {}):
                continue
            member = guild.get_member(int(uid))
            if member is None:
                bc.setdefault("failed", {})[str(uid)] = "left"
                continue
            embed = rnk_embed(f"Message from {guild.name}", bc["message"], INVISIBLE,
                              thumbnail=guild.icon.url if getattr(guild, "icon", None) else None,
                              footer=f"🪄 • {guild.name}")
            status, detail = await _attempt_dm_send(member, embed)
            if status == "sent":
                bc.setdefault("sent", []).append(int(uid))
            elif status == "rate_limited":
                try:
                    await asyncio.sleep(float(detail or 5))
                except (TypeError, ValueError):
                    await asyncio.sleep(5)
                status2, _ = await _attempt_dm_send(member, embed)
                if status2 == "sent":
                    bc.setdefault("sent", []).append(int(uid))
                else:
                    bc.setdefault("failed", {})[str(uid)] = "DMs closed" if status2 == "closed" else "failed"
            elif status == "closed":
                bc.setdefault("failed", {})[str(uid)] = "DMs closed"
            else:
                bc.setdefault("failed", {})[str(uid)] = detail or "failed"
            save_state(guild_id, state)
            await asyncio.sleep(BROADCAST_SPACING_SECONDS)
        # Per-batch summary in the log channel (not one message per user).
        prog = broadcast_progress(bc)
        state = load_state(guild_id)
        await _log_dm(guild, state, f"Broadcast {broadcast_id} — batch {batch_no} of {total_batches}",
                      f"Sent {prog['sent']} • Failed {prog['failed']} • Remaining {prog['remaining']} of {prog['total']}.", INVISIBLE)
        if batch_no < total_batches:
            await asyncio.sleep(int(bc["delay_seconds"]))
            state = load_state(guild_id)
            dm = dm_state(state)
            bc = (dm.get("broadcasts") or {}).get(broadcast_id)
            if bc is None or bc.get("status") == "cancelled":
                return
    state = load_state(guild_id)
    dm = dm_state(state)
    bc = (dm.get("broadcasts") or {}).get(broadcast_id)
    if bc is not None and bc.get("status") != "cancelled":
        bc["status"] = "done"
        save_state(guild_id, state)
        prog = broadcast_progress(bc)
        await _log_dm(guild, state, f"Broadcast {broadcast_id} — done",
                      f"Sent {prog['sent']} • Failed {prog['failed']} (mostly DMs closed) • Total {prog['total']}.", INVISIBLE)
    _broadcast_tasks.pop(guild_id, None)


def _latest_broadcast(state):
    dm = dm_state(state)
    broadcasts = dm.get("broadcasts") or {}
    if not broadcasts:
        return None
    return broadcasts[max(broadcasts, key=lambda k: int(str(k).replace("bc", "") or 0))]


def build_approval_embed(kind: str, guild_name: str, initiator_id: int, payload: dict) -> discord.Embed:
    """The DM the other approver gets: who started it, which server,
    exactly what will go out, how many people it reaches."""
    if kind == "dmall":
        targets = payload.get("targets") or []
        batch = int(payload.get("batch_size") or BROADCAST_DEFAULT_BATCH)
        delay = int(payload.get("delay_seconds") or BROADCAST_DEFAULT_DELAY)
        batches = chunk_list(targets, batch)
        est_seconds = len(targets) * BROADCAST_SPACING_SECONDS + max(0, len(batches) - 1) * delay
        est = f"~{int(est_seconds // 60)}m {int(est_seconds % 60)}s" if est_seconds >= 60 else f"~{int(est_seconds)}s"
        role = payload.get("role_id")
        desc = (f"<@{int(initiator_id)}> wants to mass-DM **{len(targets)}** members in **{guild_name}**.\n\n"
                f"**Message:** {payload.get('message')}\n\n"
                f"Targeting {'role <@&' + str(role) + '>' if role else 'all non-bot members'} • "
                f"Batches: **{len(batches)}** × {batch} • Delay between batches: **{delay}s** • Estimated time: **{est}**\n\n"
                "Approve to send, Deny to stop. "
                f"This request expires in {APPROVAL_TIMEOUT_MINUTES} minutes.")
        return rnk_embed("Approval needed — mass DM", desc, INVISIBLE, footer=f"🪄 • {guild_name}")
    desc = (f"<@{int(initiator_id)}> wants to post this announcement in **{guild_name}** and its partner server — it mentions @everyone/@here.\n\n"
            f"**Message:** {payload.get('message')}\n\n"
            "Approve to post, Deny to stop. "
            f"This request expires in {APPROVAL_TIMEOUT_MINUTES} minutes.")
    return rnk_embed("Approval needed — announcement", desc, INVISIBLE, footer=f"🪄 • {guild_name}")


async def _resolve_user(guild, user_id):
    """A Member/User object for an approver/initiator ID, or None."""
    if guild is not None:
        member = guild.get_member(int(user_id))
        if member is not None:
            return member
    user = client.get_user(int(user_id))
    if user is not None:
        return user
    try:
        return await client.fetch_user(int(user_id))
    except discord.DiscordException:
        return None


async def _send_approval_dm(approver, embed, view) -> str:
    """Send the approval DM. Returns 'sent', 'closed' (DMs closed) or
    'failed'. The view's message is kept so a timeout can edit it."""
    if approver is None:
        return "failed"
    try:
        msg = await approver.send(embed=embed, view=view)
        view.message = msg
        return "sent"
    except discord.Forbidden:
        return "closed"
    except discord.DiscordException:
        return "failed"


async def _dm_user_best_effort(user, embed) -> str:
    """Best-effort DM (used to tell the initiator an outcome).
    Returns 'sent', 'closed' or 'failed'. Never raises."""
    if user is None:
        return "failed"
    try:
        await user.send(embed=embed)
        return "sent"
    except discord.Forbidden:
        return "closed"
    except discord.DiscordException:
        return "failed"


async def _request_approval(guild, state, kind, initiator, payload):
    """Create the pending record and DM the other approver.
    Returns (approval, send_status): send_status is 'sent', 'closed'
    (their DMs are closed), 'failed', or 'no_second_approver' (the
    initiator IS both approvers — the caller should run it directly).
    When the DM can't be delivered the record is 'cancelled', so the
    action can never run from it."""
    dm = dm_state(state)
    other = other_approver_id(guild, initiator.id)
    if other is None:
        return None, "no_second_approver"
    ap = create_approval(dm, kind, initiator.id, other, payload)
    save_state(guild.id, state)
    approver = await _resolve_user(guild, other)
    view = ApprovalView(guild.id, ap["id"], other)
    status = await _send_approval_dm(
        approver, build_approval_embed(kind, guild.name, initiator.id, payload), view)
    if status != "sent":
        ap["status"] = "cancelled"
        ap["decided_at"] = datetime.now(timezone.utc).isoformat()
        save_state(guild.id, state)
    return ap, status


async def _notify_approval_outcome(guild, state, ap, status):
    """Tell the initiator what happened: log channel + best-effort DM.
    Never sends the action itself."""
    kind_label = "mass DM" if ap.get("kind") == "dmall" else "announcement"
    verb = {"approved": "was approved — it is now sending",
            "denied": "was denied — nothing was sent",
            "expired": "expired with no answer — nothing was sent"}.get(status, status)
    await _log_dm(guild, state, f"Approval {status}",
                  f"The {kind_label} started by <@{ap['initiator_id']}> {verb}.")
    initiator = await _resolve_user(guild, ap["initiator_id"])
    if initiator is not None:
        await _dm_user_best_effort(
            initiator, rnk_embed(f"Approval {status}",
                                 f"Your {kind_label} in **{guild.name}** {verb}.",
                                 INVISIBLE, footer=f"🪄 • {guild.name}"))


def _create_broadcast_record(guild_id: int, author_id: int, payload: dict) -> str:
    """Persist a broadcast (from an approved payload) and return its ID."""
    state = load_state(guild_id)
    dm = dm_state(state)
    dm["broadcast_counter"] = int(dm.get("broadcast_counter") or 0) + 1
    bid = f"bc{dm['broadcast_counter']}"
    dm["broadcasts"][bid] = {
        "id": bid, "message": payload["message"],
        "role_id": payload.get("role_id"),
        "batch_size": int(payload.get("batch_size") or BROADCAST_DEFAULT_BATCH),
        "delay_seconds": int(payload.get("delay_seconds") or BROADCAST_DEFAULT_DELAY),
        "targets": [int(t) for t in payload.get("targets") or []], "sent": [], "failed": {},
        "status": "running", "created_at": datetime.now(timezone.utc).isoformat(),
        "created_by": int(author_id),
        "approved_by": payload.get("approved_by"),
    }
    save_state(guild_id, state)
    return bid


async def _execute_approved_action(guild_id: int, ap: dict):
    """Run an approved action — only ever called with an 'approved'
    record. Anything else is a no-op (see approved_action_payload)."""
    payload = approved_action_payload(ap)
    if payload is None:
        return
    guild = client.get_guild(guild_id)
    if guild is None:
        return
    if ap.get("kind") == "dmall":
        payload = dict(payload)
        payload["approved_by"] = ap.get("approver_id")
        bid = _create_broadcast_record(guild_id, ap["initiator_id"], payload)
        _broadcast_tasks[guild_id] = asyncio.create_task(_run_broadcast(guild_id, bid))
        state = load_state(guild_id)
        prog = broadcast_progress(((dm_state(state).get("broadcasts") or {}).get(bid) or {}))
        await _log_dm(guild, state, "Broadcast started",
                      f"Broadcast **{bid}** approved by <@{ap['approver_id']}> is sending to {prog['total']} members in {prog['batches_total']} batches.", INVISIBLE)
        return
    if ap.get("kind") == "announce":
        state = load_state(guild_id)
        here = None
        if payload.get("channel_id"):
            try:
                here = guild.get_channel(int(payload["channel_id"]))
            except (TypeError, ValueError):
                here = None
        if here is None:
            here = guild.system_channel
        if here is None:
            await _log_dm(guild, state, "Announcement failed",
                          "The approved announcement couldn't be posted — its channel is gone.", INVISIBLE)
            return
        where, error = await _post_announce(guild, state, payload.get("message") or "", here)
        if error:
            await _log_dm(guild, state, "Announcement partially posted",
                          "Posted " + (" and ".join(where) if where else "nowhere") + f", but {error}.", INVISIBLE)
        else:
            await _log_dm(guild, state, "Announcement posted",
                          f"Approved by <@{ap['approver_id']}>. Posted " + " and ".join(where) + ".", INVISIBLE)


class ApprovalView(discord.ui.View):
    """Approve/Deny buttons on the approval DM. ONLY the intended
    approver may tap them — not the initiator, not anyone else."""

    def __init__(self, guild_id: int, approval_id: str, approver_id: int):
        super().__init__(timeout=APPROVAL_TIMEOUT_SECONDS)
        self.guild_id, self.approval_id, self.approver_id = int(guild_id), approval_id, int(approver_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        # Only the intended approver may tap. Anyone else is totally
        # ignored — no reply, no log entry.
        return int(interaction.user.id) == self.approver_id

    async def _decide(self, interaction: discord.Interaction, decision: str):
        guild = client.get_guild(self.guild_id)
        if guild is None:
            try:
                await interaction.response.edit_message(
                    embed=rnk_error("Approval gone", "I can't find that server any more.",
                                    user=interaction.user), view=None)
            except discord.DiscordException:
                pass
            return
        state = load_state(self.guild_id)
        dm = dm_state(state)
        ap = (_approval_store(dm) or {}).get(self.approval_id)
        status = decide_approval(ap, decision) if ap is not None else None
        save_state(self.guild_id, state)
        if ap is None or status is None:
            try:
                await interaction.response.edit_message(
                    embed=rnk_info("Already decided", "This approval was already handled.",
                                   user=interaction.user), view=None)
            except discord.DiscordException:
                pass
            return
        if status == "approved":
            embed = rnk_success("Approved", "You approved it — it's sending now.",
                                user=interaction.user)
        elif status == "denied":
            embed = rnk_info("Denied", "You denied it — nothing was sent.",
                             user=interaction.user)
        else:
            embed = rnk_info("Expired", "This request already expired — nothing was sent.",
                             user=interaction.user)
        try:
            await interaction.response.edit_message(embed=embed, view=None)
        except discord.DiscordException:
            pass
        await _log_dm(guild, state, f"Approval {status}",
                      f"{'Mass DM' if ap.get('kind') == 'dmall' else 'Announcement'} started by "
                      f"<@{ap['initiator_id']}> was {status} by <@{interaction.user.id}>.")
        await _notify_approval_outcome(guild, state, ap, status)
        if status == "approved":
            await _execute_approved_action(self.guild_id, ap)

    @discord.ui.button(label="Approve", style=discord.ButtonStyle.success)
    async def approve(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._decide(interaction, "approved")

    @discord.ui.button(label="Deny", style=discord.ButtonStyle.danger)
    async def deny(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._decide(interaction, "denied")

    async def on_timeout(self):
        guild = client.get_guild(self.guild_id)
        if guild is None:
            return
        state = load_state(self.guild_id)
        dm = dm_state(state)
        ap = (_approval_store(dm) or {}).get(self.approval_id)
        if ap is None or ap.get("status") != "pending":
            return
        ap["status"] = "expired"
        ap["decided_at"] = datetime.now(timezone.utc).isoformat()
        save_state(self.guild_id, state)
        try:
            if getattr(self, "message", None) is not None:
                await self.message.edit(
                    embed=rnk_info("Approval expired",
                                   "No answer in 10 minutes — nothing was sent."), view=None)
        except discord.DiscordException:
            pass
        await _log_dm(guild, state, "Approval expired",
                      f"{'Mass DM' if ap.get('kind') == 'dmall' else 'Announcement'} started by "
                      f"<@{ap['initiator_id']}> expired with no answer — nothing was sent.")
        await _notify_approval_outcome(guild, state, ap, "expired")


class BroadcastConfirmView(_AuthorizedView):
    def __init__(self, guild, message, role, batch_size, delay_seconds, targets, skipped, author):
        super().__init__(timeout=300)
        self.guild, self.message, self.role = guild, message, role
        self.batch_size, self.delay_seconds = batch_size, delay_seconds
        self.targets, self.skipped, self.author = targets, skipped, author

    @discord.ui.button(label="Confirm — send broadcast", style=discord.ButtonStyle.primary)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author.id:
            await interaction.response.send_message("Only the person who started this broadcast can confirm it.", ephemeral=True)
            return
        payload = {"message": self.message,
                   "role_id": int(self.role.id) if self.role else None,
                   "batch_size": int(self.batch_size), "delay_seconds": int(self.delay_seconds),
                   "targets": [int(t) for t in self.targets]}
        if not needs_second_approval(self._guild(interaction), interaction.user.id):
            # No second approval needed: either Elijah bypasses the
            # two-person rule, or one person is both approvers
            # (Elijah owns the server) — the confirm step alone is
            # enough, no approval DM is sent.
            bid = _create_broadcast_record(self._guild_id(interaction), self.author.id, payload)
            _broadcast_tasks[self._guild_id(interaction)] = asyncio.create_task(_run_broadcast(self._guild_id(interaction), bid))
            state = load_state(self._guild_id(interaction))
            prog = broadcast_progress(((dm_state(state).get("broadcasts") or {}).get(bid) or {}))
            bypass_note = ("two-person approval bypassed (bot owner)"
                           if bypasses_approval(interaction.user.id)
                           else "no second approver — one person is both")
            await send_log(self._guild(interaction), state, "Broadcast started",
                           f"Broadcast **{bid}** is sending to {prog['total']} members in "
                           f"{prog['batches_total']} batches ({bypass_note}).",
                           actor=interaction.user,
                           channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
            await interaction.response.edit_message(embed=rnk_success(
                "Broadcast started", f"Broadcast **{bid}** is sending to {prog['total']} members in {prog['batches_total']} batches. Progress is posted to the log channel. Use /dmallstatus to check it.",
                user=interaction.user), view=None)
            return
        # Two-person approval: nothing sends until the other approver
        # taps Approve on the DM the bot just sent them.
        state = load_state(self._guild_id(interaction))
        ap, status = await _request_approval(self._guild(interaction), state, "dmall", interaction.user, payload)
        if status == "sent":
            await interaction.response.edit_message(embed=rnk_info(
                "Waiting for approval",
                f"Nothing sent yet — I DM'd <@{ap['approver_id']}> to approve this broadcast. "
                f"They have {APPROVAL_TIMEOUT_MINUTES} minutes; if they deny it or don't answer, nothing sends.",
                user=interaction.user), view=None)
            await _log_dm(self._guild(interaction), state, "Approval requested",
                          f"<@{interaction.user.id}> started a mass DM to {len(self.targets)} members — waiting on <@{ap['approver_id']}>.")
        else:
            reason = "their DMs are closed" if status == "closed" else "I couldn't reach them"
            await interaction.response.edit_message(embed=rnk_error(
                "Approval failed",
                f"I couldn't DM <@{ap['approver_id']}> for approval ({reason}) — the broadcast was cancelled. Nothing was sent.",
                user=interaction.user), view=None)
            await _log_dm(self._guild(interaction), state, "Approval failed",
                          f"Mass DM by <@{interaction.user.id}> cancelled — couldn't DM <@{ap['approver_id']}> for approval ({reason}).")

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        state = load_state(self._guild_id(interaction))
        await send_log(self._guild(interaction), state, "Broadcast cancelled",
                       "The broadcast was cancelled before sending — nothing was sent.",
                       actor=interaction.user,
                       channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
        await interaction.response.edit_message(embed=rnk_info(
            "Broadcast cancelled", "Nothing was sent.", user=interaction.user), view=None)


async def _start_dmall_flow(interaction_or_ctx, guild, author, message, role, batch_size, delay_seconds, respond):
    """Shared slash/prefix flow: validate, count, show confirm embed.
    respond(embed, view) sends the ephemeral confirm step."""
    try:
        batch, delay = validate_broadcast_settings(batch_size, delay_seconds)
    except ValueError as e:
        await respond(rnk_error("Invalid broadcast settings", str(e), user=author), None)
        return
    cleaned, had_ping = sanitize_dm_text(message or "")
    if not cleaned.strip():
        await respond(rnk_error("Empty message", "Write a message first.", user=author), None)
        return
    if len(cleaned) > MAX_WELCOME_DM_CHARS:
        await respond(rnk_error("Message too long", f"Max {MAX_WELCOME_DM_CHARS} characters.", user=author), None)
        return
    targets, skipped = filter_broadcast_targets(_member_dicts(guild), [], role.id if role else None)
    if len(targets) > BROADCAST_MAX_MEMBERS:
        await respond(rnk_error("Too many members", f"That would target {len(targets)} members — cap is {BROADCAST_MAX_MEMBERS} per broadcast. Split it by role and run it in smaller batches.", user=author), None)
        return
    if not targets:
        await respond(rnk_error("No targets", "Nobody matches that filter (bots are always skipped).", user=author), None)
        return
    batches = chunk_list(targets, batch)
    est_seconds = len(targets) * BROADCAST_SPACING_SECONDS + max(0, len(batches) - 1) * delay
    est = f"~{int(est_seconds // 60)}m {int(est_seconds % 60)}s" if est_seconds >= 60 else f"~{int(est_seconds)}s"
    warn = " (@everyone/@here became plain text.)" if had_ping else ""
    other = other_approver_id(guild, author.id)
    approval_note = (f"\n\nAfter you confirm, <@{other}> must approve in DM ({APPROVAL_TIMEOUT_MINUTES} min) — nothing sends until then."
                     if other is not None else "")
    embed = rnk_warning(
        "Confirm broadcast — nothing sent yet",
        f"**Message:** {cleaned}{warn}\n\n"
        f"Targeting **{len(targets)}** members"
        f" ({'role ' + role.mention if role else 'all non-bot members'}). "
        f"Bots skipped. Closed DMs count as failed.\n"
        f"Batches: **{len(batches)}** × {batch} • Delay between batches: **{delay}s** • Estimated time: **{est}**\n\n"
        + BROADCAST_WARNING + approval_note,
        user=author)
    _flow_state = load_state(guild.id)
    await send_log(guild, _flow_state, "Broadcast created — awaiting confirmation",
                   f"Mass DM to {len(targets)} members prepared by <@{author.id}> — waiting for confirmation.",
                   actor=author,
                   channel_id=_dm_log_channel_id(_flow_state) or _flow_state.get("log_channel_id"))
    await respond(embed, BroadcastConfirmView(guild, cleaned, role, batch, delay, targets, skipped, author))


@tree.command(name="dmall", description="Broadcast a DM to all members, or one role — confirm first (Elijah bypasses the second approval)")
@app_commands.describe(message="The DM text (max 1500 chars)",
                        role="Optional role — only members with this role get it",
                        batch_size="Members per batch, 1-25 (default 10)",
                        delay_seconds="Seconds between batches, 30-300 (default 60)")
@_slash_broadcast_admin()
async def dmall_slash(interaction: discord.Interaction, message: str, role: discord.Role = None,
                      batch_size: int = BROADCAST_DEFAULT_BATCH, delay_seconds: int = BROADCAST_DEFAULT_DELAY):
    await interaction.response.defer(ephemeral=True)

    async def respond(embed, view):
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    await _start_dmall_flow(interaction, interaction.guild, interaction.user, message, role, batch_size, delay_seconds, respond)


@client.command(name="dmall")
@_prefix_broadcast_admin()
async def dmall_prefix(ctx: commands.Context, *, args: str = ""):
    text = (args or "").strip()
    if text.lower() in ("status", "cancel", "resume"):
        if text.lower() == "status":
            await dmallstatus_prefix(ctx)
        elif text.lower() == "cancel":
            await dmallcancel_prefix(ctx)
        else:
            await dmallresume_prefix(ctx)
        return
    if not text:
        await _prefix_reply(ctx, embed=rnk_error("Empty message", "Usage: `,dmall <message>` — or `,dmall status` / `,dmall cancel` / `,dmall resume`.", user=ctx.author))
        return

    async def respond(embed, view):
        await _prefix_reply(ctx, embed=embed, view=view)

    await _start_dmall_flow(ctx, ctx.guild, ctx.author, text, None, BROADCAST_DEFAULT_BATCH, BROADCAST_DEFAULT_DELAY, respond)


# ------------------------------------------------------------ /dmrole -------
# Dedicated command for DMing one role a custom message. It is a thin
# wrapper around the /dmall broadcast flow — same confirm step, same
# two-person approval, same 500 cap, batches, 429 back-off, dedup and
# /dmallstatus / /dmallcancel / /dmallresume controls. No second
# mass-DM system: _start_dmall_flow does all the work with role set.

@tree.command(name="dmrole", description="DM everyone with one role a custom message — confirm first (Elijah bypasses the second approval)")
@app_commands.describe(role="The role — only members with this role get the DM",
                        message="The DM text (max 1500 chars)",
                        batch_size="Members per batch, 1-25 (default 10)",
                        delay_seconds="Seconds between batches, 30-300 (default 60)")
@_slash_broadcast_admin()
async def dmrole_slash(interaction: discord.Interaction, role: discord.Role, message: str,
                       batch_size: int = BROADCAST_DEFAULT_BATCH, delay_seconds: int = BROADCAST_DEFAULT_DELAY):
    await interaction.response.defer(ephemeral=True)

    async def respond(embed, view):
        await interaction.followup.send(embed=embed, view=view, ephemeral=True)

    await _start_dmall_flow(interaction, interaction.guild, interaction.user, message, role, batch_size, delay_seconds, respond)


@client.command(name="dmrole")
@_prefix_broadcast_admin()
async def dmrole_prefix(ctx: commands.Context, role: discord.Role, *, message: str = ""):
    if not (message or "").strip():
        await _prefix_reply(ctx, embed=rnk_error("Empty message", "Usage: `,dmrole @role <message>`.", user=ctx.author))
        return

    async def respond(embed, view):
        await _prefix_reply(ctx, embed=embed, view=view)

    await _start_dmall_flow(ctx, ctx.guild, ctx.author, message, role, BROADCAST_DEFAULT_BATCH, BROADCAST_DEFAULT_DELAY, respond)


@tree.command(name="dmallstatus", description="Show the running broadcast and its progress")
@_slash_broadcast_admin()
async def dmallstatus_slash(interaction: discord.Interaction):
    state = load_state(interaction.guild_id)
    bc = _latest_broadcast(state)
    if bc is None:
        await interaction.response.send_message(embed=rnk_info("No broadcasts", "No broadcast has been run in this server yet.", user=interaction.user), ephemeral=True)
        return
    prog = broadcast_progress(bc)
    await interaction.response.send_message(embed=rnk_status(
        f"Broadcast {bc['id']} — {bc.get('status', '?')}", "",
        user=interaction.user,
        fields=[("Sent", str(prog["sent"]), True), ("Failed", str(prog["failed"]), True),
                ("Remaining", str(prog["remaining"]), True), ("Total", str(prog["total"]), True),
                ("Batches", str(prog["batches_total"]), True),
                ("Role", f"<@&{bc['role_id']}>" if bc.get("role_id") else "all members", True)]), ephemeral=True)


@client.command(name="dmallstatus")
@_prefix_broadcast_admin()
async def dmallstatus_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    bc = _latest_broadcast(state)
    if bc is None:
        await _prefix_reply(ctx, embed=rnk_info("No broadcasts", "No broadcast has been run in this server yet.", user=ctx.author))
        return
    prog = broadcast_progress(bc)
    await _prefix_reply(ctx, embed=rnk_status(f"Broadcast {bc['id']} — {bc.get('status', '?')}", "", user=ctx.author,
        fields=[("Sent", str(prog["sent"]), True), ("Failed", str(prog["failed"]), True),
                ("Remaining", str(prog["remaining"]), True), ("Total", str(prog["total"]), True)]))


@tree.command(name="dmallcancel", description="Stop the running broadcast (sent records are kept)")
@_slash_broadcast_admin()
async def dmallcancel_slash(interaction: discord.Interaction):
    state = load_state(interaction.guild_id)
    bc = _latest_broadcast(state)
    if bc is None or bc.get("status") != "running":
        await interaction.response.send_message(embed=rnk_info("Nothing running", "No broadcast is running right now.", user=interaction.user), ephemeral=True)
        return
    bc["status"] = "cancelled"
    save_state(interaction.guild_id, state)
    task = _broadcast_tasks.pop(interaction.guild_id, None)
    if task:
        task.cancel()
    prog = broadcast_progress(bc)
    await send_log(interaction.guild, state, "Broadcast cancelled",
                   f"Stopped at sent {prog['sent']} / {prog['total']}. Sent records are kept.",
                   actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_info("Broadcast cancelled", f"Stopped at sent {prog['sent']} / {prog['total']}. Sent records are kept, so /dmallresume won't re-DM anyone.", user=interaction.user), ephemeral=True)


@client.command(name="dmallcancel")
@_prefix_broadcast_admin()
async def dmallcancel_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    bc = _latest_broadcast(state)
    if bc is None or bc.get("status") != "running":
        await _prefix_reply(ctx, embed=rnk_info("Nothing running", "No broadcast is running right now.", user=ctx.author))
        return
    bc["status"] = "cancelled"
    save_state(ctx.guild.id, state)
    task = _broadcast_tasks.pop(ctx.guild.id, None)
    if task:
        task.cancel()
    await send_log(ctx.guild, state, "Broadcast cancelled",
                   "Stopped. Sent records are kept.", actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_info("Broadcast cancelled", "Stopped. Sent records are kept, so resume won't re-DM anyone.", user=ctx.author))


@tree.command(name="dmallresume", description="Resume the latest broadcast from where it stopped")
@_slash_broadcast_admin()
async def dmallresume_slash(interaction: discord.Interaction):
    state = load_state(interaction.guild_id)
    bc = _latest_broadcast(state)
    if bc is None:
        await interaction.response.send_message(embed=rnk_error("No broadcast", "No broadcast to resume.", user=interaction.user), ephemeral=True)
        return
    prog = broadcast_progress(bc)
    if bc.get("status") == "done" or prog["remaining"] == 0:
        await interaction.response.send_message(embed=rnk_info("Already done", "That broadcast already finished — nothing left to send.", user=interaction.user), ephemeral=True)
        return
    bc["status"] = "running"
    save_state(interaction.guild_id, state)
    _broadcast_tasks[interaction.guild_id] = asyncio.create_task(_run_broadcast(interaction.guild_id, bc["id"]))
    await send_log(interaction.guild, state, "Broadcast resumed",
                   f"Resuming **{bc['id']}** — {prog['remaining']} member(s) left.",
                   actor=interaction.user,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await interaction.response.send_message(embed=rnk_success("Broadcast resumed", f"Resuming **{bc['id']}** — {prog['remaining']} member(s) left, already-sent members won't get it again.", user=interaction.user), ephemeral=True)


@client.command(name="dmallresume")
@_prefix_broadcast_admin()
async def dmallresume_prefix(ctx: commands.Context):
    state = load_state(ctx.guild.id)
    bc = _latest_broadcast(state)
    if bc is None:
        await _prefix_reply(ctx, embed=rnk_error("No broadcast", "No broadcast to resume.", user=ctx.author))
        return
    prog = broadcast_progress(bc)
    if bc.get("status") == "done" or prog["remaining"] == 0:
        await _prefix_reply(ctx, embed=rnk_info("Already done", "That broadcast already finished.", user=ctx.author))
        return
    bc["status"] = "running"
    save_state(ctx.guild.id, state)
    _broadcast_tasks[ctx.guild.id] = asyncio.create_task(_run_broadcast(ctx.guild.id, bc["id"]))
    await send_log(ctx.guild, state, "Broadcast resumed",
                   f"Resuming **{bc['id']}** — {prog['remaining']} member(s) left.",
                   actor=ctx.author,
                   channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
    await _prefix_reply(ctx, embed=rnk_success("Broadcast resumed", f"Resuming **{bc['id']}** — {prog['remaining']} member(s) left.", user=ctx.author))



# ------------------------------------------------------------ rotation ------

@tasks.loop(seconds=60)
async def rotation_loop():
    """Every minute, check each guild: if it's due, rotate to the next icon."""
    if not DATA_DIR.exists():
        return
    now = datetime.now(timezone.utc)
    for path in DATA_DIR.glob("*.json"):
        try:
            guild_id = int(path.stem)
        except ValueError:
            continue
        state = load_state(guild_id)
        if not state["running"] or not state["next_change"] or len(state["icons"]) < 2:
            continue
        try:
            due = datetime.fromisoformat(state["next_change"])
        except ValueError:
            continue
        if now < due:
            continue
        guild = client.get_guild(guild_id)
        if guild is None:
            continue
        try:
            idx = next_index(state["current_index"], len(state["icons"]), state["mode"])
            name = await _apply_icon(guild, state, idx)
        except FileNotFoundError:
            log.warning("Guild %s: icon file missing, skipping this cycle", guild_id)
            state["next_change"] = (now + timedelta(minutes=state["interval_minutes"])).isoformat()
            save_state(guild_id, state)
            await send_log(guild, state, "Icon rotation skipped",
                           "The icon file for this cycle is missing — re-add it with `/icon add`.",
                           channel_id=state.get("log_channel_id"))
            continue
        except discord.Forbidden:
            log.warning("Guild %s: missing Manage Server permission, pausing rotation", guild_id)
            state["running"] = False
            state["next_change"] = None
            save_state(guild_id, state)
            await send_log(guild, state, "Rotation paused",
                           "Missing Manage Server permission — rotation stopped.",
                           channel_id=state.get("log_channel_id"))
            continue
        except discord.HTTPException as e:
            # 429 rate limit (or other API error): back off, retry next cycle.
            log.warning("Guild %s: Discord blocked icon change (%s), retrying next cycle", guild_id, e)
            state["next_change"] = (now + timedelta(minutes=state["interval_minutes"])).isoformat()
            save_state(guild_id, state)
            await send_log(guild, state, "Icon change blocked",
                           f"Discord blocked the change ({e}) — retrying next cycle.",
                           channel_id=state.get("log_channel_id"))
            continue
        state["next_change"] = (now + timedelta(minutes=state["interval_minutes"])).isoformat()
        save_state(guild_id, state)
        log.info("Guild %s: icon changed to %s", guild_id, name)
        await _log_change(guild, state, f"Server icon changed to `{name}`.")


@rotation_loop.before_loop
async def _wait_until_ready():
    await client.wait_until_ready()


@tasks.loop(hours=24)
async def stripstaff_loop():
    """Daily: warn staff inactive for inactive_days, strip staff roles
    (saved for restore) after inactive_days + grace_days. Best-effort
    per guild/member — one failure never stops the loop."""
    now = datetime.now(timezone.utc)
    for guild in list(client.guilds):
        try:
            state = load_state(guild.id)
            cfg = stripstaff_state(state)
            if not cfg.get("enabled") or not cfg.get("staff_roles"):
                continue
            changed = False
            staff_ids = [int(s) for s in cfg["staff_roles"]]
            wl_users = [int(u) for u in cfg.get("whitelist_users", [])]
            for member in list(guild.members):
                if member.bot:
                    continue
                member_role_ids = [int(r.id) for r in getattr(member, "roles", [])]
                if not any(r in staff_ids for r in member_role_ids):
                    continue
                if int(member.id) in wl_users:
                    continue
                due = stripstaff_due(cfg, member.id, now)
                if due == "warn" and stripstaff_should_warn(cfg, member.id, now):
                    stripstaff_mark_warned(cfg, member.id, now)
                    changed = True
                    try:
                        await member.send(embed=rnk_warning(
                            "Still there?",
                            f"You haven't been active in **{guild.name}** for "
                            f"{cfg.get('inactive_days', 30)} days — your staff roles "
                            f"will be removed in {cfg.get('grace_days', 7)} days if "
                            "you stay inactive.",
                            user=member))
                    except Exception:
                        pass
                    await send_log(guild, state, "Stripstaff: inactivity warning",
                                   f"<@{member.id}> has been inactive for "
                                   f"{cfg.get('inactive_days', 30)} days — warned, "
                                   f"roles removed in {cfg.get('grace_days', 7)} days "
                                   "if they stay inactive.",
                                   actor=member, channel_id=state.get("log_channel_id"))
                elif due == "strip":
                    to_remove = stripstaff_roles_to_remove(
                        member_role_ids, cfg["staff_roles"], cfg["whitelist_roles"])
                    if to_remove:
                        roles = [guild.get_role(rid) for rid in to_remove]
                        roles = [r for r in roles if r is not None]
                        try:
                            if roles:
                                await member.remove_roles(*roles, reason="Stripstaff: inactive")
                        except discord.DiscordException:
                            pass
                        cfg.setdefault("saved_roles", {})[str(member.id)] = to_remove
                        cfg.get("warned", {}).pop(str(member.id), None)
                        changed = True
                        names = ", ".join(f"**{r.name}**" for r in roles) or "staff roles"
                        await send_log(guild, state, "Stripstaff: staff roles removed",
                                       f"<@{member.id}> was inactive for "
                                       f"{cfg.get('inactive_days', 30) + cfg.get('grace_days', 7)} days — "
                                       f"removed {names} (saved, restore with `,stripstaff restore`).",
                                       actor=member, channel_id=state.get("log_channel_id"))
            if changed:
                save_state(guild.id, state)
        except Exception as e:
            log.warning("Guild %s: stripstaff loop failed (%s)", guild.id, e)


@stripstaff_loop.before_loop
async def _wait_until_ready_stripstaff():
    await client.wait_until_ready()


@client.event
async def on_ready():
    log.info("Logged in as %s (%s)", client.user, client.user.id)
    try:
        hidden = hide_slash_commands_from_non_admins()
        log.info("Hid %d slash command(s) from non-admins (default_member_permissions)", hidden)
        synced = await tree.sync()
        log.info("Synced %d slash command(s)", len(synced))
    except discord.DiscordException as e:
        log.warning("Slash command sync failed: %s", e)
    for guild in list(client.guilds):
        try:
            applied, failed = await apply_slash_command_permissions(guild)
            if failed:
                log.warning("Guild %s: hid %d slash command(s), %d refused by Discord",
                            guild.id, applied, failed)
        except Exception as e:
            log.warning("Guild %s: hiding slash commands failed (%s)", guild.id, e)
    if not rotation_loop.is_running():
        rotation_loop.start()
    if not stripstaff_loop.is_running():
        stripstaff_loop.start()
    global _dm_worker_started
    if not _dm_worker_started:
        _dm_worker_started = True
        asyncio.create_task(_dm_queue_worker())
    for guild in list(client.guilds):
        try:
            state = load_state(guild.id)
            dm = dm_state(state)
            bc = _latest_broadcast(state)
            if bc is not None and bc.get("status") == "running":
                bc["status"] = "cancelled"
                save_state(guild.id, state)
                log.info("Guild %s: broadcast %s was running at restart, marked cancelled (resume with /dmallresume)", guild.id, bc["id"])
            # A restart never silently runs a pending approval: anything
            # still waiting is expired, so it can only be started again.
            expired_approvals = expire_pending_approvals(state)
            if expired_approvals:
                save_state(guild.id, state)
                log.info("Guild %s: %d pending approval(s) expired at restart: %s",
                         guild.id, len(expired_approvals), expired_approvals)
            await _resume_pending_for_guild(guild)
            await send_log(guild, state, "Bot started",
                           "rnk restarted — icon rotation and pending welcome DMs resumed.",
                           channel_id=_dm_log_channel_id(state) or state.get("log_channel_id"))
        except Exception as e:
            log.warning("Guild %s: startup DM resume failed (%s)", guild.id, e)


@client.event
async def on_guild_join(guild):
    # New server: the global commands are already synced, just hide
    # them here — only Elijah + this server's owner may see them.
    try:
        await apply_slash_command_permissions(guild)
    except Exception as e:
        log.warning("Guild %s: hiding slash commands on join failed (%s)", guild.id, e)


@client.event
async def on_guild_update(before, after):
    # Only an owner change needs the permissions re-applied (the
    # allow-list names a specific owner user ID). Other guild updates
    # are ignored so this never spams the API.
    if not guild_owner_changed(before, after):
        return
    try:
        await apply_slash_command_permissions(after)
    except Exception as e:
        log.warning("Guild %s: hiding slash commands after owner change failed (%s)",
                    after.id, e)


@tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    # Unauthorized users are totally ignored — no denial embed, no DM,
    # no followup, no log entry.
    if not is_authorized(interaction.user, interaction.guild):
        return
    title = "Something went wrong"
    if isinstance(error, app_commands.CheckFailure):
        title = "Not allowed"
        msg = NOT_AUTHORIZED_MSG
    elif isinstance(error, app_commands.CommandOnCooldown):
        msg = "Slow down — try again in a moment."
    else:
        log.exception("Command error: %s", error)
        msg = "Something went wrong. Try again."
    embed = rnk_error(title, msg, user=interaction.user)
    try:
        if interaction.guild is not None:
            _state = load_state(interaction.guild.id)
            is_denial = isinstance(error, app_commands.CheckFailure)
            if not is_denial or should_log_denial(interaction.guild.id, interaction.user.id):
                await send_log(interaction.guild, _state,
                               "Command denied" if is_denial else "Command error",
                               f"`/{getattr(interaction.command, 'qualified_name', '?')}` "
                               f"{'was denied.' if is_denial else 'failed: ' + type(error).__name__ + '.'}",
                               actor=interaction.user,
                               channel_id=_dm_log_channel_id(_state) or _state.get("log_channel_id"))
    except Exception:
        pass
    try:
        if interaction.response.is_done():
            await interaction.followup.send(embed=embed, ephemeral=True)
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)
    except discord.DiscordException:
        pass

@client.command(name="help", description="How to use 🪄")
async def help_prefix(ctx: commands.Context):
    """`,help` — the prefix version of `/icon help`. There was no prefix
    help command before, so `,help` fell through to the generic error
    handler. This lists the same cheat-sheet as the slash version."""
    await _prefix_reply(ctx, build_help_embed(ctx.author))


@client.event
async def on_command_error(ctx: commands.Context, error: commands.CommandError):
    # Unknown commands are a complete no-op for EVERYONE, including
    # Elijah: no DM, no channel reply, no log entry, no message
    # deletion — the bot does not respond or do anything at all when
    # someone types `,something` that isn't a real command. The
    # trigger message is left exactly as it is.
    if isinstance(error, commands.CommandNotFound):
        return
    # Total silence for unauthorized users: no DM, no channel reply,
    # no denial embed, no log entry — and their trigger message is
    # NOT deleted. Other users' messages are left alone entirely.
    # (CommandNotFound fires BEFORE the global auth check, so the bot
    # must check authorization itself here.) Authorized users keep
    # the old behaviour below.
    if not is_authorized(ctx.author, ctx.guild):
        return
    if isinstance(error, commands.CheckFailure):
        try:
            await ctx.message.delete()
        except Exception:
            pass
        try:
            await ctx.author.send(embed=rnk_error(
                "Not allowed", NOT_AUTHORIZED_MSG, user=ctx.author))
        except discord.DiscordException:
            pass
        if ctx.guild is not None:
            try:
                _state = load_state(ctx.guild.id)
                if should_log_denial(ctx.guild.id, ctx.author.id):
                    await send_log(ctx.guild, _state, "Command denied",
                                   f"<@{ctx.author.id}> tried to use `,{ctx.invoked_with}` but isn't "
                                   "the bot owner or the server owner.",
                                   actor=ctx.author,
                                   channel_id=_dm_log_channel_id(_state) or _state.get("log_channel_id"))
            except Exception:
                pass
        return
    if isinstance(error, commands.BadArgument):
        msg = "Couldn't read that — check the role/user."
    elif isinstance(error, commands.MissingRequiredArgument):
        msg = "Missing an argument — check the usage."
    else:
        log.exception("Prefix command error: %s", error)
        msg = "Something went wrong. Try again."
    if ctx.guild is not None:
        try:
            _state = load_state(ctx.guild.id)
            await send_log(ctx.guild, _state, "Command error",
                           f"`,{ctx.invoked_with}` failed: {type(error).__name__}.",
                           actor=ctx.author,
                           channel_id=_dm_log_channel_id(_state) or _state.get("log_channel_id"))
        except Exception:
            pass
    await _prefix_reply(ctx, rnk_error("Something went wrong", msg, user=ctx.author))


def main():
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass  # python-dotenv is optional; env vars work without it
    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise SystemExit("DISCORD_TOKEN is not set. Copy .env.example to .env and add your token.")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    client.run(token)


if __name__ == "__main__":
    main()
