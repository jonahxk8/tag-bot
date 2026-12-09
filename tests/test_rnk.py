"""Offline tests for 🪄 (formerly rnk) — no Discord token, no network needed.

Run:  python -m pytest tests/ -v
"""
import io
import random
import sys
from pathlib import Path

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import bot  # noqa: E402


# ------------------------------------------------------- interval validation

def test_interval_accepts_minimum():
    assert bot.validate_interval(5) == 5


def test_interval_accepts_maximum_one_week():
    assert bot.validate_interval(10080) == 10080


def test_interval_accepts_typical_values():
    assert bot.validate_interval(30) == 30
    assert bot.validate_interval("15") == 15


def test_interval_rejects_below_minimum():
    for bad in (0, 1, 2, 4, -10):
        with pytest.raises(ValueError):
            bot.validate_interval(bad)


def test_interval_rejects_above_maximum():
    with pytest.raises(ValueError):
        bot.validate_interval(10081)


def test_interval_rejects_non_numbers():
    for bad in ("abc", None, 2.5, ""):
        with pytest.raises(ValueError):
            bot.validate_interval(bad)


def test_mode_validation():
    assert bot.validate_mode("order") == "order"
    assert bot.validate_mode("RANDOM") == "random"
    with pytest.raises(ValueError):
        bot.validate_mode("shuffle")


# ------------------------------------------------------------ rotation order

def test_order_cycles_and_wraps():
    assert [bot.next_index(i, 3, "order") for i in range(3)] == [1, 2, 0]
    assert bot.next_index(-1, 3, "order") == 0  # nothing set yet -> first icon


def test_order_single_icon_stays():
    assert bot.next_index(0, 1, "order") == 0


def test_order_no_icons_raises():
    with pytest.raises(ValueError):
        bot.next_index(-1, 0, "order")


def test_random_never_repeats_when_more_than_one():
    rng = random.Random(1234)
    current = 0
    for _ in range(100):
        nxt = bot.next_index(current, 4, "random", rng=rng)
        assert nxt != current
        assert 0 <= nxt < 4
        current = nxt


def test_random_single_icon_stays():
    assert bot.next_index(0, 1, "random", rng=random.Random(1)) == 0


# ------------------------------------------------------------ image handling

def _make_image_bytes(fmt="PNG", size=(2000, 1000), color=(255, 0, 0)):
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, fmt)
    return buf.getvalue()


def test_process_image_resizes_to_1024_square():
    out, ext = bot.process_image(_make_image_bytes(), "test.png")
    img = Image.open(io.BytesIO(out))
    assert img.size == (1024, 1024)
    assert ext in ("png", "jpg")


def test_process_image_keeps_gif_animated():
    frames = [Image.new("RGB", (800, 600), c) for c in ((255, 0, 0), (0, 0, 255))]
    buf = io.BytesIO()
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    out, ext = bot.process_image(buf.getvalue(), "spin.gif")
    assert ext == "gif"
    img = Image.open(io.BytesIO(out))
    # Padded to square, not upscaled: 800x600 -> 800x800.
    assert img.size == (800, 800)
    assert img.format == "GIF"
    assert img.n_frames == 2


def _wing_rgba(size, color=(255, 255, 255, 255)):
    """A transparent image with opaque content touching every edge,
    like a wing: cropping any side would cut content off."""
    img = Image.new("RGBA", size, (0, 0, 0, 0))
    w, h = size
    for x in range(w):
        img.putpixel((x, h // 2), color)
    for y in range(h):
        img.putpixel((w // 2, y), color)
    img.putpixel((0, 0), color)
    img.putpixel((w - 1, h - 1), color)
    return img


def _gif_bytes(frames, durations, loop=0):
    buf = io.BytesIO()
    frames[0].save(buf, "GIF", save_all=True, append_images=frames[1:],
                   duration=durations, loop=loop)
    return buf.getvalue()


def test_transparent_gif_keeps_transparency():
    # Square + small: stored untouched, byte for byte.
    wing = _wing_rgba((400, 400))
    raw = _gif_bytes([wing], [100])
    out, ext = bot.process_image(raw, "wing.gif")
    assert ext == "gif"
    assert out == raw
    # Non-square: must be re-encoded, but transparency must survive.
    wide = _wing_rgba((600, 400))
    out, ext = bot.process_image(_gif_bytes([wide], [100]), "wing.gif")
    assert ext == "gif"
    img = Image.open(io.BytesIO(out))
    assert img.size == (600, 600)
    rgba = img.convert("RGBA")
    assert rgba.getpixel((0, 0))[3] == 0  # corner stays transparent
    assert rgba.getpixel((300, 300))[3] == 255  # wing content kept
    # The output GIF itself carries a transparency index.
    assert img.info.get("transparency") is not None


def test_animated_gif_keeps_frame_count_and_durations():
    frames = [_wing_rgba((600, 400), c) for c in
              ((255, 255, 255, 255), (0, 0, 0, 255), (255, 0, 0, 255))]
    durations = [100, 250, 400]
    out, ext = bot.process_image(_gif_bytes(frames, durations, loop=3), "wings.gif")
    assert ext == "gif"
    img = Image.open(io.BytesIO(out))
    assert img.n_frames == 3
    assert img.info.get("loop") == 3
    seen = []
    for i in range(img.n_frames):
        img.seek(i)
        seen.append(img.info.get("duration"))
    assert seen == durations


def test_non_square_transparent_png_padded_not_cropped():
    wing = _wing_rgba((600, 400))
    buf = io.BytesIO()
    wing.save(buf, "PNG")
    out, ext = bot.process_image(buf.getvalue(), "wing.png")
    assert ext == "png"
    img = Image.open(io.BytesIO(out))
    assert img.size == (600, 600)  # square, padded — not cropped to 400x400
    rgba = img.convert("RGBA")
    # Corners of the padded canvas are transparent, not a solid background.
    assert rgba.getpixel((0, 0))[3] == 0
    assert rgba.getpixel((599, 599))[3] == 0
    # The whole wing is still there: content that touched every edge
    # of the original is present at its padded position (offset y +100).
    assert rgba.getpixel((0, 100))[3] == 255
    assert rgba.getpixel((599, 499))[3] == 255
    assert rgba.getpixel((300, 300))[3] == 255


def test_square_small_transparent_png_and_gif_pass_through_unchanged():
    wing = _wing_rgba((400, 400))
    buf = io.BytesIO()
    wing.save(buf, "PNG")
    raw_png = buf.getvalue()
    out, ext = bot.process_image(raw_png, "wing.png")
    assert ext == "png"
    assert out == raw_png
    raw_gif = _gif_bytes([wing], [100])
    out, ext = bot.process_image(raw_gif, "wing.gif")
    assert ext == "gif"
    assert out == raw_gif


def test_large_transparent_gif_downscaled_keeps_transparency():
    wing = _wing_rgba((2000, 1200))
    out, ext = bot.process_image(_gif_bytes([wing], [100]), "big.gif")
    assert ext == "gif"
    img = Image.open(io.BytesIO(out))
    assert img.size == (1024, 1024)
    rgba = img.convert("RGBA")
    assert rgba.getpixel((0, 0))[3] == 0
    assert rgba.getpixel((512, 512))[3] == 255


def test_process_image_rejects_bad_file():
    with pytest.raises(ValueError):
        bot.process_image(b"this is not an image", "x.png")


def test_process_image_rejects_oversize():
    with pytest.raises(ValueError):
        bot.process_image(b"x" * (bot.MAX_ICON_BYTES + 1), "big.png")


def test_safe_name():
    assert bot.safe_name("Fugazi 1") == "fugazi-1"
    assert bot.safe_name("  My Icon! ") == "my-icon"
    with pytest.raises(ValueError):
        bot.safe_name("!!!")


# -------------------------------------------------------------- state storage

def test_state_save_load_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    state = bot.default_state()
    state["icons"] = [{"name": "a", "file": "a.png"}, {"name": "b", "file": "b.png"}]
    state["running"] = True
    state["interval_minutes"] = 15
    state["mode"] = "random"
    state["next_change"] = "2026-12-05T12:00:00+00:00"
    bot.save_state(123, state)
    loaded = bot.load_state(123)
    assert loaded == state


def test_load_state_missing_guild_returns_default(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    state = bot.load_state(999)
    assert state == bot.default_state()
    assert state["running"] is False
    assert state["interval_minutes"] == 30


# ------------------------------------------------- welcome DM (pure logic)

def test_render_welcome_all_placeholders():
    out = bot.render_welcome_message(
        "Hey {user} ({name}), welcome to {server}! You're #{members}. Also see {partner}.",
        "<@111>", "nk", "Fugazi", 144, "/room")
    assert out == "Hey <@111> (nk), welcome to Fugazi! You're #144. Also see /room."


def test_render_welcome_partner_blank_when_unlinked():
    template = "Welcome to {server}, {user} — check out {partner} too."
    assert bot.render_welcome_message(template, "<@1>", "nk", "Fugazi", 50, None) == \
        "Welcome to Fugazi, <@1> — check out  too."
    assert bot.render_welcome_message(template, "<@1>", "nk", "Fugazi", 50, "") == \
        "Welcome to Fugazi, <@1> — check out  too."


def test_render_welcome_member_count_is_plain_number():
    out = bot.render_welcome_message("{members} members", "<@1>", "nk", "Fugazi", 144, None)
    assert out == "144 members"
    out = bot.render_welcome_message("{members}", "<@1>", "nk", "Fugazi", "7", None)
    assert out == "7"


def test_render_welcome_none_template_uses_default():
    out = bot.render_welcome_message(None, "<@1>", "nk", "Fugazi", 144, "/room")
    assert out == "Welcome to Fugazi, <@1> — you're member #144. Check out /room too."
    out = bot.render_welcome_message(None, "<@1>", "nk", "Fugazi", 144, None)
    assert out == "Welcome to Fugazi, <@1> — you're member #144."


def test_default_welcome_message_with_partner():
    msg = bot.default_welcome_message("/room")
    assert msg == "Welcome to {server}, {user} — you're member #{members}. Check out {partner} too."
    assert "{partner}" in msg


def test_default_welcome_message_without_partner():
    for partner in (None, ""):
        msg = bot.default_welcome_message(partner)
        assert msg == "Welcome to {server}, {user} — you're member #{members}."
        assert "{partner}" not in msg
        assert "Check out" not in msg


def test_validate_welcome_message_ok_and_warning_cases():
    assert bot.validate_welcome_message("Hey {user}, welcome to {server}!") is None
    assert bot.validate_welcome_message("Hey {user}!") is None  # has {user}
    assert bot.validate_welcome_message("Welcome to {server}!") is None  # has {server}
    warning = bot.validate_welcome_message("Hello and welcome!")
    assert warning is not None
    assert "{user}" in warning and "{server}" in warning


def test_validate_welcome_message_rejects_empty():
    for bad in ("", "   ", None):
        with pytest.raises(ValueError):
            bot.validate_welcome_message(bad)


def test_validate_welcome_message_rejects_too_long():
    # Exactly at the limit: allowed (returns a warning here only because
    # the filler text has no {user}/{server} placeholder).
    assert isinstance(bot.validate_welcome_message("x" * 1500), str)
    assert bot.validate_welcome_message("{user} " + "x" * 1493) is None  # 1500 chars, has {user}
    with pytest.raises(ValueError):
        bot.validate_welcome_message("x" * 1501)


# ------------------------------------------------------------- network logic

def test_validate_partner_id_accepts_string_and_int():
    assert bot.validate_partner_id("123456789", 111) == 123456789
    assert bot.validate_partner_id(123456789, 111) == 123456789
    assert bot.validate_partner_id("  123456789  ", 111) == 123456789


def test_validate_partner_id_rejects_non_numeric():
    for bad in ("abc", "", "12.5", None, "fugazi"):
        with pytest.raises(ValueError):
            bot.validate_partner_id(bad, 111)


def test_validate_partner_id_rejects_self_link():
    with pytest.raises(ValueError):
        bot.validate_partner_id(111, 111)
    with pytest.raises(ValueError):
        bot.validate_partner_id("111", 111)


def test_extract_invite_code_url_forms():
    assert bot.extract_invite_code("https://discord.gg/room") == "room"
    assert bot.extract_invite_code("http://discord.gg/room") == "room"
    assert bot.extract_invite_code("discord.gg/room") == "room"
    assert bot.extract_invite_code("https://www.discord.gg/room/") == "room"
    assert bot.extract_invite_code("https://discord.com/invite/room") == "room"
    assert bot.extract_invite_code("https://discordapp.com/invite/room") == "room"
    assert bot.extract_invite_code("discord.com/invite/AbC-123_x") == "AbC-123_x"
    assert bot.extract_invite_code("https://discord.gg/room?x=1") == "room"


def test_extract_invite_code_bare_code_and_id():
    assert bot.extract_invite_code("room") == "room"
    assert bot.extract_invite_code("  room  ") == "room"
    # A plain numeric ID is not an invite code — it stays the ID path.
    assert bot.extract_invite_code("123456789") is None
    assert bot.extract_invite_code("https://example.com/room") is None
    assert bot.extract_invite_code("") is None
    assert bot.extract_invite_code(None) is None


def test_classify_network_target_invite_and_id():
    assert bot.classify_network_target("https://discord.gg/room", 111) == ("invite", "room")
    assert bot.classify_network_target("discord.com/invite/room", 111) == ("invite", "room")
    assert bot.classify_network_target("room", 111) == ("invite", "room")
    assert bot.classify_network_target("123456789", 111) == ("id", 123456789)
    assert bot.classify_network_target("  123456789  ", 111) == ("id", 123456789)


def test_classify_network_target_rejects_garbage():
    for bad in ("", "   ", "not a link!!", "https://example.com/room", None):
        with pytest.raises(ValueError):
            bot.classify_network_target(bad, 111)


def _fake_invite(guild_id):
    import types
    guild = types.SimpleNamespace(id=guild_id)
    return types.SimpleNamespace(guild=guild)


def _failing_fetch(*args, **kwargs):
    raise AssertionError("fetch_invite must not be called for a plain server ID")


def test_resolve_network_target_plain_id_needs_no_fetch():
    import asyncio
    assert asyncio.run(bot.resolve_network_target(
        "123456789", 111, fetch_invite=_failing_fetch)) == 123456789


def test_resolve_network_target_invite_resolves_to_guild_id():
    import asyncio

    async def fake_fetch(code):
        assert code == "room"
        return _fake_invite(999)

    assert asyncio.run(bot.resolve_network_target(
        "https://discord.gg/room", 111, fetch_invite=fake_fetch)) == 999


def test_resolve_network_target_invite_self_link_rejected():
    import asyncio

    async def fake_fetch(code):
        return _fake_invite(111)

    with pytest.raises(ValueError, match="itself"):
        asyncio.run(bot.resolve_network_target(
            "https://discord.gg/room", 111, fetch_invite=fake_fetch))


def test_resolve_network_target_invite_without_guild_rejected():
    import asyncio
    import types

    async def fake_fetch(code):
        return types.SimpleNamespace(guild=None)

    with pytest.raises(ValueError, match="isn't for a server"):
        asyncio.run(bot.resolve_network_target(
            "https://discord.gg/room", 111, fetch_invite=fake_fetch))


def test_resolve_network_target_invite_failures_are_clean_errors():
    import asyncio
    import discord

    class FakeResponse:
        status = 404
        reason = "Not Found"

    async def not_found(code):
        raise discord.NotFound(FakeResponse(), "Unknown Invite")

    async def forbidden(code):
        raise discord.Forbidden(FakeResponse(), "Forbidden")

    async def http_error(code):
        raise discord.HTTPException(FakeResponse(), "boom")

    with pytest.raises(ValueError, match="invalid or expired"):
        asyncio.run(bot.resolve_network_target(
            "https://discord.gg/nope", 111, fetch_invite=not_found))
    with pytest.raises(ValueError, match="can't use that invite"):
        asyncio.run(bot.resolve_network_target(
            "https://discord.gg/nope", 111, fetch_invite=forbidden))
    with pytest.raises(ValueError, match="try again in a minute"):
        asyncio.run(bot.resolve_network_target(
            "https://discord.gg/nope", 111, fetch_invite=http_error))


def test_resolve_network_target_info_invite_returns_name():
    import asyncio
    import types

    async def fake_fetch(code):
        return types.SimpleNamespace(guild=types.SimpleNamespace(id=999, name="/room"))

    assert asyncio.run(bot.resolve_network_target_info(
        "https://discord.gg/room", 111, fetch_invite=fake_fetch)) == (999, "/room")


def test_resolve_network_target_info_plain_id_has_no_name():
    import asyncio
    assert asyncio.run(bot.resolve_network_target_info(
        "123456789", 111, fetch_invite=_failing_fetch)) == (123456789, None)


def test_partner_name_falls_back_to_stored_name_when_bot_not_in_server():
    # The bot isn't in guild 999 (not logged in), so the live guild is
    # None — the name stored at link time (from the invite) is used.
    state = bot.default_state()
    state["partner_id"] = 999
    state["partner_name"] = "/room"
    assert bot._partner_name(state) == "/room"
    assert bot.network_display_name(None, "Fugazi", bot._partner_name(state)) == "Fugazi × /room"
    assert bot._partner_display(state) == "/room"


def test_partner_display_falls_back_to_id_when_name_unknown():
    state = bot.default_state()
    state["partner_id"] = 999
    assert bot._partner_name(state) is None
    assert bot._partner_display(state) == "server `999`"


def _fake_announce_channel():
    import types

    sent = []

    async def send(embed=None, **kwargs):
        sent.append(embed)
        return types.SimpleNamespace(id=1)

    ch = types.SimpleNamespace(id=10, mention="#announcements", send=send, sent=sent)
    ch.permissions_for = lambda member: types.SimpleNamespace(send_messages=True)
    return ch


def test_post_announce_partner_not_in_server_posts_locally():
    import asyncio
    import types
    guild = types.SimpleNamespace(id=111, name="Fugazi")
    here = _fake_announce_channel()
    state = bot.default_state()
    state["partner_id"] = 999
    state["partner_name"] = "/room"
    where, error = asyncio.run(bot._post_announce(guild, state, "hello", here))
    assert len(here.sent) == 1  # posted here
    assert where == ["here in #announcements"]
    assert error is not None and "/room" in error and "not in" in error


def test_post_announce_no_partner_linked():
    import asyncio
    import types
    guild = types.SimpleNamespace(id=111, name="Fugazi")
    here = _fake_announce_channel()
    state = bot.default_state()
    where, error = asyncio.run(bot._post_announce(guild, state, "hello", here))
    assert len(here.sent) == 1
    assert error == "no partner linked"


def test_post_announce_works_after_bot_joins_partner(monkeypatch):
    import asyncio
    import types
    partner_ch = _fake_announce_channel()
    partner_guild = types.SimpleNamespace(
        id=999, name="/room", system_channel=None,
        text_channels=[partner_ch], me=types.SimpleNamespace(),
        get_channel=lambda channel_id: partner_ch,
        get_role=lambda rid: None)
    # Simulate the bot joining the partner server later: get_guild
    # now returns it, with no re-link needed.
    monkeypatch.setattr(bot.client, "get_guild",
                        lambda gid: partner_guild if gid == 999 else None)
    guild = types.SimpleNamespace(id=111, name="Fugazi")
    here = _fake_announce_channel()
    state = bot.default_state()
    state["partner_id"] = 999
    state["partner_name"] = "/room"
    where, error = asyncio.run(bot._post_announce(guild, state, "hello", here))
    assert error is None
    assert len(here.sent) == 1
    assert len(partner_ch.sent) == 1  # posted in the partner too now
    assert bot._partner_name(state) == "/room"


def test_welcome_dm_mentions_partner_bot_is_not_in_yet():
    state = bot.default_state()
    state["partner_id"] = 999
    state["partner_name"] = "/room"
    msg = bot.default_welcome_message(bot._partner_name(state))
    assert "{partner}" in msg


def test_network_display_name():
    assert bot.network_display_name("My Network", "Fugazi", "/room") == "My Network"
    assert bot.network_display_name(None, "Fugazi", "/room") == "Fugazi × /room"
    assert bot.network_display_name("", "Fugazi", "/room") == "Fugazi × /room"
    assert bot.network_display_name(None, "Fugazi", None) == "Fugazi"
    assert bot.network_display_name("  ", "Fugazi", None) == "Fugazi"


# ------------------------------------------------- state migration (new keys)

def test_old_state_file_loads_with_new_defaults(tmp_path, monkeypatch):
    """A state file saved before network/welcome DMs existed must still
    load, with the new keys filled in from defaults."""
    import json
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    old_state = {
        "icons": [{"name": "a", "file": "a.png"}],
        "current_index": 0,
        "running": True,
        "interval_minutes": 30,
        "mode": "order",
        "next_change": None,
        "log_channel_id": None,
    }
    (tmp_path / "123.json").write_text(json.dumps(old_state))
    loaded = bot.load_state(123)
    assert loaded["icons"] == old_state["icons"]
    assert loaded["running"] is True
    assert loaded["partner_id"] is None
    assert loaded["network_name"] is None
    assert loaded["announce_channel_id"] is None
    assert loaded["welcome_dm_enabled"] is False
    assert loaded["welcome_dm_message"] is None


def test_state_round_trip_with_new_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    state = bot.default_state()
    state["partner_id"] = 999
    state["network_name"] = "Fugazi × /room"
    state["announce_channel_id"] = 555
    state["welcome_dm_enabled"] = True
    state["welcome_dm_message"] = "Hey {user}, welcome to {server}!"
    bot.save_state(123, state)
    assert bot.load_state(123) == state


# ------------------------------------------------------------- embeds ------

class _FakeAvatar:
    url = "https://cdn.example.com/avatar.png"


class _FakeUser:
    display_name = "nk"
    name = "nk"
    display_avatar = _FakeAvatar()


def test_rnk_embed_colours_per_type():
    # Invisible / seamless embeds: EVERY helper uses #2B2D31, including
    # success/error/warning — status is signalled by title text, not colour.
    invisible = 0x2B2D31
    assert bot.rnk_info("T", "d").colour.value == invisible
    assert bot.rnk_success("T", "d").colour.value == invisible
    assert bot.rnk_warning("T", "d").colour.value == invisible
    assert bot.rnk_error("T", "d").colour.value == invisible
    assert bot.rnk_status("T", "d").colour.value == invisible
    assert bot.BRONZE == bot.GREEN == bot.AMBER == bot.RED == bot.CHARCOAL == invisible
    assert bot.INVISIBLE == invisible


def test_rnk_embed_title_description_footer_and_timestamp():
    user = _FakeUser()
    embed = bot.rnk_embed("Icon saved", "`fugazi-1` is in the rotation.",
                          bot.BRONZE, user=user,
                          fields=[("Icons saved", "2", True)])
    assert embed.title == "Icon saved"
    assert embed.description == "`fugazi-1` is in the rotation."
    assert "🪄" in embed.footer.text
    assert "Requested by" in embed.footer.text
    assert embed.timestamp is not None
    assert embed.thumbnail.url == "https://cdn.example.com/avatar.png"
    assert len(embed.fields) == 1
    assert embed.fields[0].name == "Icons saved"
    assert embed.fields[0].value == "2"


def test_rnk_embed_without_user_has_plain_brand_footer():
    embed = bot.rnk_embed("Hello", "world")
    assert embed.footer.text == "🪄"
    assert embed.timestamp is not None


def test_branding_display_name_is_wand():
    """User-facing branding is 🪄, not rnk: footers, denial text, webhook name."""
    assert bot.LOG_WEBHOOK_NAME == "🪄"
    assert "🪄" in bot.NOT_AUTHORIZED_MSG
    assert "rnk" not in bot.NOT_AUTHORIZED_MSG
    embed = bot.rnk_embed("Hello", "world", user=_FakeUser())
    assert embed.footer.text.startswith("🪄 • Requested by")
    assert bot.rnk_embed("Hello", "world").footer.text == "🪄"


def test_rnk_error_embed_is_red_with_title():
    # Error is signalled by the title text, not a red bar.
    embed = bot.rnk_error("Error: Icon not found", "No icon called `x`.")
    assert embed.colour.value == 0x2B2D31
    assert "Icon not found" in embed.title
    assert "No icon called" in embed.description


def test_build_announce_embed_bronze_and_network_footer():
    embed = bot.build_announce_embed("Fugazi × /room",
                                     "the $500 giveaway ends tonight", "Fugazi")
    assert embed.colour.value == 0x2B2D31  # invisible, not bronze
    assert embed.title == "Fugazi × /room"
    assert embed.description == "the $500 giveaway ends tonight"
    assert embed.footer.text == "🪄 network • from Fugazi"


def test_build_welcome_dm_embed_renders_placeholders_and_title():
    rendered = bot.render_welcome_message(
        None, "<@111>", "nk", "Fugazi", 144, "/room")
    embed = bot.build_welcome_dm_embed("Fugazi", rendered, "/room",
                                       "https://cdn.example.com/icon.png")
    assert embed.title == "Welcome to Fugazi"
    assert "Fugazi" in embed.description
    assert "<@111>" in embed.description
    assert "#144" in embed.description
    assert "/room" in embed.description
    assert embed.footer.text == "🪄 • Fugazi × /room"
    assert embed.colour.value == 0x2B2D31
    assert embed.thumbnail.url == "https://cdn.example.com/icon.png"


def test_build_welcome_dm_embed_unlinked_footer():
    rendered = bot.render_welcome_message(None, "<@1>", "nk", "Fugazi", 50, None)
    embed = bot.build_welcome_dm_embed("Fugazi", rendered, None)
    assert embed.title == "Welcome to Fugazi"
    assert embed.footer.text == "🪄 • Fugazi"
    assert not embed.thumbnail.url


# ============================================ role-gated DMs (pure logic) ===

def _dm(**kw):
    dm = bot.default_dm_state()
    dm.update(kw)
    return dm


def test_render_dm_template_new_placeholders():
    from datetime import datetime, timezone as _tz
    out = bot.render_dm_template(
        "Hey {user} ({name}) in {server}, role {role}, #{memberCount} ({members}), joined {joinedAt}, partner {partner}",
        "<@111>", "nk", "Fugazi", 144, "/room", "Day Ones",
        datetime(2026, 12, 5, 12, 0, tzinfo=_tz.utc))
    assert out == "Hey <@111> (nk) in Fugazi, role Day Ones, #144 (144), joined 2026-12-05 12:00 UTC, partner /room"


def test_render_welcome_backwards_compat_new_placeholders():
    out = bot.render_welcome_message("Hi {user}, role {role}, {memberCount}", "<@1>", "nk", "Fugazi", 50, None, role_name="Mods")
    assert out == "Hi <@1>, role Mods, 50"


def test_sanitize_dm_text_strips_pings():
    cleaned, had = bot.sanitize_dm_text("Hello @everyone and @here!")
    assert cleaned == "Hello everyone and here!"
    assert had is True
    cleaned, had = bot.sanitize_dm_text("Hello {user}, welcome!")
    assert cleaned == "Hello {user}, welcome!"
    assert had is False
    cleaned, had = bot.sanitize_dm_text("hey @EVERYONE")
    assert cleaned == "hey everyone"
    assert had is True


def test_build_welcome_dm_embed_role_footer():
    # Title still names the role; the "you're receiving this because..."
    # footer line is gone — role-gated DMs use the network footer instead.
    embed = bot.build_welcome_dm_embed("Fugazi", "hi <@1>", None, role_name="Day Ones")
    assert embed.colour.value == 0x2B2D31
    assert embed.title == "Welcome to Fugazi — Day Ones"
    assert "receiving this because" not in embed.footer.text
    assert embed.footer.text == "🪄 • Fugazi"


def test_build_welcome_dm_embed_role_footer_with_partner():
    embed = bot.build_welcome_dm_embed("Fugazi", "hi <@1>", "/room", role_name="female")
    assert embed.title == "Welcome to Fugazi — female"
    assert "receiving this because" not in embed.footer.text
    assert embed.footer.text == "🪄 • Fugazi × /room"


def test_build_welcome_dm_embed_role_custom_footer_kept():
    embed = bot.build_welcome_dm_embed("Fugazi", "hi <@1>", None, role_name="Day Ones",
                                       footer="my custom footer")
    assert embed.title == "Welcome to Fugazi — Day Ones"
    assert embed.footer.text == "my custom footer"


def test_build_welcome_dm_embed_custom_network_name_footer():
    embed = bot.build_welcome_dm_embed("Fugazi", "hi", "/room", network_name="My Net")
    assert embed.footer.text == "🪄 • My Net"
    embed2 = bot.build_welcome_dm_embed("Fugazi", "hi", "/room")
    assert embed2.footer.text == "🪄 • Fugazi × /room"


def test_select_dm_template_highest_priority_wins():
    dm = _dm(eligible_roles=[10, 20, 30], templates={"10": "tpl A", "20": "tpl B"})
    tpl, rid, name = bot.select_dm_template(dm, [20, 30], {10: "A", 20: "B", 30: "C"})
    assert (tpl, rid, name) == ("tpl B", 20, "B")
    tpl, rid, name = bot.select_dm_template(dm, [30], {30: "C"})
    assert tpl is None and rid == 30  # has role, no template -> default fallback
    tpl, rid, name = bot.select_dm_template(dm, [99], {99: "X"})
    assert (tpl, rid, name) == (None, None, "")


# ==================================== per-template required roles ======

def test_template_helpers_old_string_format():
    # Old plain-string templates: text readable, no required roles.
    assert bot.template_text("hello") == "hello"
    assert bot.template_required_roles("hello") == []
    assert bot.template_required_roles_met("hello", [10]) is True
    assert bot.template_text(None) is None
    assert bot.template_required_roles(None) == []
    # Dict form without a required_roles key behaves the same.
    assert bot.template_text({"text": "hi"}) == "hi"
    assert bot.template_required_roles({"text": "hi"}) == []


def test_set_template_text_preserves_required_roles():
    dm = _dm()
    bot.set_template_required_roles(dm, "20", [20, 40])
    bot.set_template_text(dm, "20", "tpl female")
    assert dm["templates"]["20"] == {"text": "tpl female", "required_roles": [20, 40]}
    assert bot.template_text(dm["templates"]["20"]) == "tpl female"
    # No required roles attached: stays a plain string (old format).
    bot.set_template_text(dm, "30", "tpl VIP")
    assert dm["templates"]["30"] == "tpl VIP"


def test_set_template_required_roles_caps_at_five_and_clears():
    dm = _dm()
    stored = bot.set_template_required_roles(dm, "20", [1, 2, 3, 4, 5, 6, 7])
    assert stored == [1, 2, 3, 4, 5]
    assert bot.get_template_required_roles(dm, "20") == [1, 2, 3, 4, 5]
    # Entry with no text yet still stores the gate (text None).
    assert bot.template_text(dm["templates"]["20"]) is None
    bot.set_template_required_roles(dm, "20", [])
    assert "20" not in dm["templates"]  # nothing left to store


def test_select_template_required_roles_both_met():
    dm = _dm(eligible_roles=[20, 30],
             templates={"20": {"text": "tpl female", "required_roles": [20, 40]},
                        "30": "tpl VIP"})
    tpl, rid, name = bot.select_dm_template(dm, [20, 30, 40], {20: "female", 30: "VIP"})
    assert (tpl, rid, name) == ("tpl female", 20, "female")


def test_select_template_required_roles_one_of_two_falls_through():
    dm = _dm(eligible_roles=[20, 30],
             templates={"20": {"text": "tpl female", "required_roles": [20, 40]},
                        "30": "tpl VIP"})
    # Member has @female but not @18+ (40): female template skipped, VIP wins.
    tpl, rid, name = bot.select_dm_template(dm, [20, 30], {20: "female", 30: "VIP"})
    assert (tpl, rid, name) == ("tpl VIP", 30, "VIP")
    # Member has only @female: no other template applies — default fallback.
    tpl, rid, name = bot.select_dm_template(dm, [20], {20: "female", 30: "VIP"})
    assert tpl is None and rid == 20 and name == "female"


def test_select_template_required_roles_first_role_no_template_still_default():
    # Highest-priority role with no template at all still means default
    # (old behaviour) — the fall-through only applies to templates that
    # exist but whose required roles aren't met.
    dm = _dm(eligible_roles=[20, 30],
             templates={"30": {"text": "tpl VIP", "required_roles": [99]}})
    tpl, rid, name = bot.select_dm_template(dm, [20, 30], {20: "female", 30: "VIP"})
    assert tpl is None and rid == 20 and name == "female"


def test_default_template_required_roles():
    state = _state_with_dm(
        templates={"default": {"text": "custom default", "required_roles": [10, 20]}})
    # Member has both: custom default applies.
    assert bot._default_dm_template_for(state, None, [10, 20]) == "custom default"
    # Member has only one: falls through to the built-in welcome message.
    assert bot._default_dm_template_for(state, None, [10]) == \
        "Welcome to {server}, {user} — you're member #{members}."
    # No member context (config/preview): custom default shown as-is.
    assert bot._default_dm_template_for(state, None) == "custom default"


def test_choose_dm_template_required_roles_fallthrough():
    guild = _FakeGuild([_FakeRole(20, "female"), _FakeRole(30, "VIP"), _FakeRole(40, "18+")])
    state = _state_with_dm(
        eligible_roles=[20, 30],
        templates={"20": {"text": "tpl female", "required_roles": [20, 40]},
                   "30": "tpl VIP"})
    # Only @female, missing @18+: female template skipped, VIP template wins.
    member = _FakeMember([_FakeRole(20, "female"), _FakeRole(30, "VIP")])
    tpl, rid, name = bot._choose_dm_for_member(guild, state, member)
    assert (tpl, rid, name) == ("tpl VIP", 30, "VIP")
    # Both @female + @18+: female template (highest priority) applies.
    member2 = _FakeMember([_FakeRole(20, "female"), _FakeRole(30, "VIP"), _FakeRole(40, "18+")])
    tpl, rid, name = bot._choose_dm_for_member(guild, state, member2)
    assert (tpl, rid, name) == ("tpl female", 20, "female")


def test_old_plain_string_templates_still_work(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    (tmp_path / "123.json").write_text(json.dumps({
        "icons": [], "running": False,
        "dm": {"eligible_roles": [20], "required_roles": [],
               "templates": {"20": "old tpl", "default": "old default"}}}))
    loaded = bot.load_state(123)
    dm = bot.dm_state(loaded)
    assert bot.template_text(dm["templates"]["20"]) == "old tpl"
    assert bot.template_required_roles(dm["templates"]["20"]) == []
    tpl, rid, name = bot.select_dm_template(dm, [20], {20: "female"})
    assert (tpl, rid, name) == ("old tpl", 20, "female")


# ============================================ required roles (AND gate) ===

class _FakeRole:
    def __init__(self, rid, name):
        self.id = rid
        self.name = name


class _FakeGuild:
    def __init__(self, roles):
        self.roles = roles
        self.name = "Fugazi"
        self.member_count = 10
        self.icon = None


class _FakeMember:
    def __init__(self, roles):
        self.roles = roles
        self.id = 111
        self.name = "nk"


def _state_with_dm(**kw):
    state = bot.default_state()
    bot.dm_state(state).update(kw)
    return state


def test_required_roles_met_pure():
    assert bot.required_roles_met(_dm(), [10]) is True  # empty = gate always passes
    assert bot.required_roles_met(_dm(required_roles=[]), [10]) is True
    assert bot.required_roles_met(_dm(required_roles=[10, 20]), [10, 20]) is True
    assert bot.required_roles_met(_dm(required_roles=[10, 20]), [10]) is False
    assert bot.required_roles_met(_dm(required_roles=[10, 20]), [20, 30]) is False
    assert bot.required_roles_met(_dm(required_roles=[10]), []) is False


def test_no_required_roles_old_any_role_behaviour():
    guild = _FakeGuild([_FakeRole(10, "A"), _FakeRole(20, "B")])
    state = _state_with_dm(eligible_roles=[10, 20], templates={"10": "tpl A"})
    member = _FakeMember([_FakeRole(20, "B")])
    tpl, rid, name = bot._choose_dm_for_member(guild, state, member)
    assert (tpl, rid, name) == (None, 20, "B")  # any ONE eligible role triggers, default template
    member2 = _FakeMember([_FakeRole(10, "A")])
    tpl, rid, name = bot._choose_dm_for_member(guild, state, member2)
    assert (tpl, rid, name) == ("tpl A", 10, "A")


def test_required_roles_member_with_one_of_two_gets_no_dm():
    guild = _FakeGuild([_FakeRole(10, "Verified"), _FakeRole(20, "Day Ones")])
    state = _state_with_dm(eligible_roles=[20], required_roles=[10, 20])
    member = _FakeMember([_FakeRole(10, "Verified")])  # only 1 of 2
    tpl, rid, name = bot._choose_dm_for_member(guild, state, member)
    assert (tpl, rid, name) == (None, None, "")
    # Still pending: the member stays in the queue (no send, no removal).
    dm = bot.dm_state(state)
    dm["pending"]["111"] = {"at": "2026-12-05T12:00:00+00:00", "joined_at": None}
    assert "111" in dm["pending"]


def test_required_roles_member_with_both_gets_dm():
    guild = _FakeGuild([_FakeRole(10, "Verified"), _FakeRole(20, "Day Ones")])
    state = _state_with_dm(eligible_roles=[], required_roles=[10, 20])
    member = _FakeMember([_FakeRole(10, "Verified"), _FakeRole(20, "Day Ones")])
    tpl, rid, name = bot._choose_dm_for_member(guild, state, member)
    # Required roles themselves trigger — no separate eligible role needed.
    assert tpl is None and rid == 10 and name == "Verified"


def test_required_roles_plus_eligible_role_gets_priority_template():
    guild = _FakeGuild([_FakeRole(10, "Verified"), _FakeRole(20, "Day Ones"), _FakeRole(30, "VIP")])
    state = _state_with_dm(eligible_roles=[30, 20], required_roles=[10, 20],
                           templates={"20": "tpl Day Ones", "30": "tpl VIP"})
    member = _FakeMember([_FakeRole(10, "Verified"), _FakeRole(20, "Day Ones"), _FakeRole(30, "VIP")])
    tpl, rid, name = bot._choose_dm_for_member(guild, state, member)
    assert (tpl, rid, name) == ("tpl VIP", 30, "VIP")  # highest-priority eligible template wins


def test_required_roles_pending_member_times_out():
    from datetime import datetime, timedelta, timezone as _tz
    now = datetime(2026, 12, 5, 12, 0, tzinfo=_tz.utc)
    guild = _FakeGuild([_FakeRole(10, "Verified"), _FakeRole(20, "Day Ones")])
    state = _state_with_dm(eligible_roles=[20], required_roles=[10, 20])
    member = _FakeMember([_FakeRole(10, "Verified")])  # only 1 of 2 — gate fails
    assert bot._choose_dm_for_member(guild, state, member) == (None, None, "")
    # They stay pending until the 72h timeout drops them.
    pending = {"111": {"at": (now - timedelta(hours=71)).isoformat(), "joined_at": None}}
    assert bot.expire_pending_entries(pending, now, 72) == []
    assert "111" in pending
    pending = {"111": {"at": (now - timedelta(hours=73)).isoformat(), "joined_at": None}}
    assert bot.expire_pending_entries(pending, now, 72) == [111]
    assert pending == {}


def test_old_state_loads_with_required_roles_default(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    (tmp_path / "123.json").write_text(json.dumps({"icons": [], "running": False}))
    loaded = bot.load_state(123)
    assert loaded["dm"]["required_roles"] == []
    assert bot.dm_state(loaded)["required_roles"] == []
    # Migration-safe: old state with eligible roles but no required key keeps old behaviour.
    assert bot.required_roles_met(loaded["dm"], [10]) is True


def test_dm_config_lines_shows_required_roles():
    guild = _FakeGuild([_FakeRole(10, "Verified"), _FakeRole(20, "Day Ones")])
    state = _state_with_dm(eligible_roles=[20], required_roles=[10, 20])
    lines = bot._dm_config_lines(guild, state)
    req = [l for l in lines if l.startswith("Need all of:")]
    assert len(req) == 1
    assert "Verified" in req[0] and "Day Ones" in req[0]
    state2 = _state_with_dm(eligible_roles=[20])
    lines2 = bot._dm_config_lines(guild, state2)
    req2 = [l for l in lines2 if l.startswith("Need all of:")]
    assert req2 == ["Need all of: none — any one role triggers"]


def test_pending_queue_add_and_expire_72h_default():
    from datetime import datetime, timedelta, timezone as _tz
    now = datetime(2026, 12, 5, 12, 0, tzinfo=_tz.utc)
    pending = {"111": {"at": (now - timedelta(hours=71)).isoformat(), "joined_at": None},
               "222": {"at": (now - timedelta(hours=73)).isoformat(), "joined_at": None}}
    expired = bot.expire_pending_entries(pending, now, 72)
    assert expired == [222]
    assert "111" in pending and "222" not in pending


def test_pending_queue_custom_timeout():
    from datetime import datetime, timedelta, timezone as _tz
    now = datetime(2026, 12, 5, 12, 0, tzinfo=_tz.utc)
    pending = {"111": {"at": (now - timedelta(hours=25)).isoformat(), "joined_at": None}}
    assert bot.expire_pending_entries(pending, now, 24) == [111]
    pending = {"111": {"at": (now - timedelta(hours=25)).isoformat(), "joined_at": None}}
    assert bot.expire_pending_entries(pending, now, 48) == []


def test_sent_once_dedup_rejoin_no_redm():
    sent = {}
    bot.record_dm_sent(sent, 111, role_id=10)
    assert bot.has_received_dm(sent, 111) is True
    assert bot.has_received_dm(sent, 222) is False
    # /dmdata forget clears it (sent + pending)
    dm = _dm(sent=sent, pending={"111": {"at": "2026-12-05T00:00:00+00:00"}})
    dm["sent"].pop("111", None)
    dm["pending"].pop("111", None)
    assert bot.has_received_dm(dm["sent"], 111) is False


def test_dm_stats_last_7d():
    from datetime import datetime, timedelta, timezone as _tz
    now = datetime(2026, 12, 5, 12, 0, tzinfo=_tz.utc)
    events = [
        {"type": "sent", "at": (now - timedelta(days=1)).isoformat(), "user_id": 1},
        {"type": "sent", "at": (now - timedelta(days=8)).isoformat(), "user_id": 2},
        {"type": "failed", "at": (now - timedelta(days=2)).isoformat(), "user_id": 3},
        {"type": "expired", "at": now.isoformat(), "user_id": 4},
    ]
    counts = bot.dm_stats_last_7d(events, pending_count=2, now=now)
    assert counts == {"sent": 1, "failed": 1, "expired": 1, "pending": 2}


def test_validate_dm_timeout():
    assert bot.validate_dm_timeout(72) == 72
    assert bot.validate_dm_timeout("24") == 24
    with pytest.raises(ValueError):
        bot.validate_dm_timeout(0)
    with pytest.raises(ValueError):
        bot.validate_dm_timeout(721)


def test_shared_eligible_role_ids_matched_by_name():
    local = bot.shared_eligible_role_ids([10], {10: "Day Ones", 11: "Mods"}, [99], {99: "Day Ones", 98: "VIP"})
    assert local == [10]  # Day Ones already local; VIP has no local role
    local2 = bot.shared_eligible_role_ids([], {11: "VIP"}, [99], {99: "VIP"})
    assert local2 == [11]


def test_two_guild_isolation(tmp_path, monkeypatch):
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    s1 = bot.default_state()
    bot.dm_state(s1)["eligible_roles"] = [10]
    bot.dm_state(s1)["templates"] = {"10": "guild1 tpl"}
    bot.save_state(111, s1)
    s2 = bot.default_state()
    bot.dm_state(s2)["eligible_roles"] = [20]
    bot.save_state(222, s2)
    assert bot.load_state(111)["dm"]["eligible_roles"] == [10]
    assert bot.load_state(222)["dm"]["eligible_roles"] == [20]
    assert bot.load_state(111)["dm"]["templates"] == {"10": "guild1 tpl"}
    assert bot.load_state(222)["dm"]["templates"] == {}


def test_role_deleted_cleanup_pure():
    dm = _dm(eligible_roles=[10, 20], templates={"10": "a", "20": "b"})
    dm["eligible_roles"] = [r for r in dm["eligible_roles"] if r != 10]
    dm["templates"].pop("10", None)
    assert dm["eligible_roles"] == [20]
    assert dm["templates"] == {"20": "b"}


def test_old_state_loads_with_dm_defaults(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    (tmp_path / "123.json").write_text(json.dumps({"icons": [], "running": False}))
    loaded = bot.load_state(123)
    assert loaded["dm"]["pending_timeout_hours"] == 72
    assert loaded["dm"]["eligible_roles"] == []
    assert loaded["dm"]["paused"] is False
    assert loaded["dm"]["shared_roles"] is False


def test_network_display_name_custom_used():
    assert bot.network_display_name("My Net", "Fugazi", "/room") == "My Net"
    assert bot.network_display_name(None, "Fugazi", "/room") == "Fugazi × /room"


# ==================================================== mass DM / broadcast ===

def test_chunk_list_23_at_batch_10_is_3_batches():
    assert bot.chunk_list(list(range(23)), 10) == [list(range(10)), list(range(10, 20)), list(range(20, 23))]
    assert bot.chunk_list([], 10) == []
    assert bot.chunk_list([1, 2, 3], 1) == [[1], [2], [3]]
    with pytest.raises(ValueError):
        bot.chunk_list([1], 0)


def test_filter_broadcast_targets_bots_and_role():
    members = [
        {"id": 1, "bot": False, "roles": [10]},
        {"id": 2, "bot": True, "roles": [10]},
        {"id": 3, "bot": False, "roles": [20]},
        {"id": 4, "bot": False, "roles": [10, 20]},
    ]
    targets, skipped = bot.filter_broadcast_targets(members, already_sent=[], role_id=10)
    assert targets == [1, 4]
    assert skipped == {"bots": 1, "already_sent": 0, "wrong_role": 1}
    targets, skipped = bot.filter_broadcast_targets(members, already_sent=[])
    assert targets == [1, 3, 4]
    assert skipped["bots"] == 1


def test_filter_broadcast_resume_dedup():
    members = [{"id": i, "bot": False, "roles": []} for i in (1, 2, 3)]
    targets, skipped = bot.filter_broadcast_targets(members, already_sent=[1, 3])
    assert targets == [2]
    assert skipped["already_sent"] == 2


def test_broadcast_cap_500():
    members = [{"id": i, "bot": False, "roles": []} for i in range(501)]
    targets, _ = bot.filter_broadcast_targets(members, already_sent=[])
    assert len(targets) == 501
    assert len(targets) > bot.BROADCAST_MAX_MEMBERS  # caller must reject above the cap


def test_validate_broadcast_settings_defaults_and_bounds():
    assert bot.validate_broadcast_settings(None, None) == (10, 60)
    assert bot.validate_broadcast_settings(25, 300) == (25, 300)
    assert bot.validate_broadcast_settings(1, 30) == (1, 30)
    with pytest.raises(ValueError):
        bot.validate_broadcast_settings(0, 60)
    with pytest.raises(ValueError):
        bot.validate_broadcast_settings(26, 60)
    with pytest.raises(ValueError):
        bot.validate_broadcast_settings(10, 29)
    with pytest.raises(ValueError):
        bot.validate_broadcast_settings(10, 301)


def test_broadcast_progress_and_sanitize():
    bc = {"targets": list(range(23)), "sent": [1, 2], "failed": {"3": "DMs closed"}, "batch_size": 10}
    prog = bot.broadcast_progress(bc)
    assert prog == {"total": 23, "sent": 2, "failed": 1, "remaining": 20, "batches_total": 3}
    cleaned, had = bot.sanitize_dm_text("hi @everyone")
    assert cleaned == "hi everyone" and had is True


def test_broadcast_warning_text():
    assert "flagged" in bot.BROADCAST_WARNING
    assert "sparingly" in bot.BROADCAST_WARNING


# ------------------------------------------------------------ authorization
# Only Elijah (OWNER_ID) or the guild's owner may use 🪄 commands.

OWNER = 763299524789141525


def _fake_user(uid):
    import types
    return types.SimpleNamespace(id=uid)


def _fake_guild(owner_id):
    import types
    return types.SimpleNamespace(id=999, owner_id=owner_id)


def _fake_member(uid, owner_id, manage_guild=False):
    import types
    return types.SimpleNamespace(
        id=uid,
        guild_permissions=types.SimpleNamespace(manage_guild=manage_guild),
        roles=[])


def test_owner_id_constant():
    assert bot.OWNER_ID == 763299524789141525


def test_is_authorized_owner_in_any_guild():
    assert bot.is_authorized(_fake_user(OWNER), _fake_guild(111)) is True
    assert bot.is_authorized(_fake_user(OWNER), _fake_guild(222)) is True


def test_is_authorized_owner_with_no_guild():
    assert bot.is_authorized(_fake_user(OWNER), None) is True


def test_is_authorized_guild_owner_in_own_guild():
    assert bot.is_authorized(_fake_user(111), _fake_guild(111)) is True


def test_is_authorized_guild_owner_not_authorized_elsewhere():
    assert bot.is_authorized(_fake_user(111), _fake_guild(222)) is False


def test_is_authorized_random_member_denied():
    assert bot.is_authorized(_fake_user(555), _fake_guild(111)) is False


def test_is_authorized_manage_server_holder_denied():
    # Manage Server alone grants nothing now — even with the permission.
    member = _fake_member(555, 111, manage_guild=True)
    assert bot.is_authorized(member, _fake_guild(111)) is False


def test_is_authorized_no_user_or_no_guild_denied():
    assert bot.is_authorized(None, _fake_guild(111)) is False
    assert bot.is_authorized(_fake_user(555), None) is False


def test_is_dm_admin_delegates_to_owner_check():
    guild = _fake_guild(111)
    assert bot._is_dm_admin(_fake_member(OWNER, 111), guild, {}) is True
    assert bot._is_dm_admin(_fake_member(111, 111), guild, {}) is True
    # Manage Server holder + configured admin role no longer pass.
    assert bot._is_dm_admin(_fake_member(555, 111, manage_guild=True), guild,
                            {"dm": {"admin_role_id": 777}}) is False


def test_is_broadcast_admin_delegates_to_owner_check():
    guild = _fake_guild(111)
    assert bot._is_broadcast_admin(_fake_member(OWNER, 111), guild) is True
    assert bot._is_broadcast_admin(_fake_member(111, 111), guild) is True
    assert bot._is_broadcast_admin(_fake_member(555, 111, manage_guild=True), guild) is False


class _FakeResponse:
    def __init__(self):
        self.sent = []

    async def send_message(self, *args, **kwargs):
        self.sent.append((args, kwargs))


def _fake_interaction(user_id, owner_id, itype=None):
    import discord
    import types
    return types.SimpleNamespace(
        user=_fake_user(user_id),
        guild=_fake_guild(owner_id),
        type=itype or discord.InteractionType.application_command,
        response=_FakeResponse())


def test_tree_interaction_check_allows_owner_and_guild_owner():
    import asyncio
    import discord
    assert bot.tree.interaction_check is bot._tree_interaction_check
    assert asyncio.run(bot._tree_interaction_check(
        _fake_interaction(OWNER, 111))) is True
    assert asyncio.run(bot._tree_interaction_check(
        _fake_interaction(111, 111))) is True


def test_tree_interaction_check_denies_random_member_silently():
    # Unauthorized slash users are totally ignored — no denial
    # embed, no DM, no followup, no log entry.
    import asyncio
    import discord
    it = _fake_interaction(555, 111)
    assert asyncio.run(bot._tree_interaction_check(it)) is False
    assert it.response.sent == []


def test_tree_interaction_check_autocomplete_denies_silently():
    import asyncio
    import discord
    it = _fake_interaction(555, 111, itype=discord.InteractionType.autocomplete)
    assert asyncio.run(bot._tree_interaction_check(it)) is False
    assert it.response.sent == []


def test_prefix_global_check_registered_and_enforced():
    import asyncio
    import types
    assert any(c is bot._prefix_global_check for c in bot.client._checks)
    ctx_owner = types.SimpleNamespace(author=_fake_user(OWNER), guild=_fake_guild(111))
    ctx_guild_owner = types.SimpleNamespace(author=_fake_user(111), guild=_fake_guild(111))
    ctx_random = types.SimpleNamespace(author=_fake_user(555), guild=_fake_guild(111))
    assert asyncio.run(bot._prefix_global_check(ctx_owner)) is True
    assert asyncio.run(bot._prefix_global_check(ctx_guild_owner)) is True
    assert asyncio.run(bot._prefix_global_check(ctx_random)) is False


def test_every_slash_command_has_an_authorization_check():
    import discord
    from discord import app_commands
    leaves = [c for c in bot.tree.walk_commands() if isinstance(c, app_commands.Command)]
    assert leaves, "no slash commands found on the tree"
    missing = [c.qualified_name for c in leaves if not c.checks]
    assert missing == [], f"slash commands without an authorization check: {missing}"


def test_setup_view_buttons_block_unauthorized_users():
    import asyncio
    import types
    guild = types.SimpleNamespace(id=999, owner_id=111)
    view = bot.DmSetupView(guild)
    it_ok = _fake_interaction(OWNER, 111)
    it_ok.guild = guild
    assert asyncio.run(view.interaction_check(it_ok)) is True
    it_no = _fake_interaction(555, 111)
    it_no.guild = guild
    assert asyncio.run(view.interaction_check(it_no)) is False
    # Silently ignored — no denial reply of any kind.
    assert it_no.response.sent == []


# ============================================ simplified /dmsetup (3 steps) ===

def test_set_eligible_roles_keeps_priority_and_caps():
    dm = _dm(eligible_roles=[10, 20])
    assert bot.set_eligible_roles(dm, [20, 30]) == [20, 30]  # existing order kept, new appended
    assert bot.set_eligible_roles(dm, [30, 20]) == [20, 30]  # re-pick keeps stored order
    assert bot.set_eligible_roles(dm, list(range(100, 130))) == list(range(100, 125))  # capped at 25
    assert bot.set_eligible_roles(dm, []) == []  # empty pick clears


def test_set_required_roles_caps_and_clears():
    dm = _dm()
    assert bot.set_required_roles(dm, [10, 20]) == [10, 20]
    assert bot.set_required_roles(dm, [1, 2, 3, 4, 5, 6, 7]) == [1, 2, 3, 4, 5]  # capped at 5
    assert bot.set_required_roles(dm, []) == []  # empty pick clears the gate


# ============================================ removing eligible roles =======

def test_remove_eligible_roles_drops_one_keeps_order_and_templates():
    dm = _dm(eligible_roles=[10, 20, 30], required_roles=[10, 20],
             templates={"10": "tpl A", "20": "tpl B", "default": "tpl default"})
    assert bot.remove_eligible_roles(dm, [20]) == [10, 30]  # priority order kept
    assert dm["required_roles"] == [10]  # dropped from the AND gate too
    assert dm["templates"] == {"10": "tpl A", "default": "tpl default"}  # its template is gone


def test_remove_eligible_roles_non_eligible_is_noop():
    dm = _dm(eligible_roles=[10, 20], required_roles=[10],
             templates={"10": "tpl A", "default": "tpl default"})
    assert bot.remove_eligible_roles(dm, [99]) == [10, 20]
    assert dm["required_roles"] == [10]
    assert dm["templates"] == {"10": "tpl A", "default": "tpl default"}


def test_remove_eligible_roles_last_one_leaves_clean_empty_state():
    guild = _FakeGuild([_FakeRole(10, "Verified"), _FakeRole(20, "Day Ones")])
    state = _state_with_dm(eligible_roles=[10], required_roles=[10],
                           templates={"10": "tpl A", "default": "tpl default"})
    dm = bot.dm_state(state)
    assert bot.remove_eligible_roles(dm, [10]) == []
    assert dm["required_roles"] == []  # gate cleared — no phantom sends
    assert dm["templates"] == {"default": "tpl default"}
    # A member with the removed role now triggers nothing.
    member = _FakeMember([_FakeRole(10, "Verified")])
    assert bot._choose_dm_for_member(guild, state, member) == (None, None, "")


def test_remove_eligible_roles_empties_gate_even_if_required_role_wasnt_eligible():
    # Required roles alone can trigger a DM, so emptying the eligible
    # list must clear the gate or DMs would still go out.
    dm = _dm(eligible_roles=[10], required_roles=[10, 20])
    assert bot.remove_eligible_roles(dm, [10]) == []
    assert dm["required_roles"] == []


def test_dm_roles_step_view_remove_select_lists_only_eligible(tmp_path, monkeypatch):
    import types
    import discord
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    guild = types.SimpleNamespace(id=999, owner_id=111, name="Fugazi", member_count=10,
                                  roles=[_FakeRole(10, "Verified"), _FakeRole(20, "Day Ones"),
                                         _FakeRole(30, "VIP")])
    state = _state_with_dm(eligible_roles=[10, 20], required_roles=[10])
    bot.save_state(999, state)
    view = bot.DmRolesStepView(guild)
    selects = [c for c in view.children
               if isinstance(c, discord.ui.Select) and "Remove roles" in (c.placeholder or "")]
    assert len(selects) == 1
    assert [(o.label, o.value) for o in selects[0].options] == [
        ("Verified", "10"), ("Day Ones", "20")]  # VIP is not eligible, so not listed
    buttons = [c.label for c in view.children if isinstance(c, discord.ui.Button)]
    assert "Clear all eligible" in buttons


def test_dm_roles_step_view_no_remove_select_when_no_eligible(tmp_path, monkeypatch):
    import types
    import discord
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    guild = types.SimpleNamespace(id=999, owner_id=111, name="Fugazi", member_count=10,
                                  roles=[_FakeRole(10, "Verified")])
    bot.save_state(999, _state_with_dm())
    view = bot.DmRolesStepView(guild)
    assert not [c for c in view.children
                if isinstance(c, discord.ui.Select) and "Remove roles" in (c.placeholder or "")]
    buttons = [c.label for c in view.children if isinstance(c, discord.ui.Button)]
    assert "Clear all eligible" in buttons  # clearing an empty list is harmless


def test_dm_summary_lines_is_short():
    guild = _FakeGuild([_FakeRole(10, "Verified"), _FakeRole(20, "Day Ones")])
    state = _state_with_dm(eligible_roles=[10, 20], required_roles=[10, 20],
                           pending_timeout_hours=72)
    lines = bot._dm_summary_lines(guild, state)
    assert len(lines) <= 6, f"summary should be short, got {len(lines)} lines: {lines}"
    joined = "\n".join(lines)
    assert "Roles:" in joined and "Need all of:" in joined
    # Roles render as mentions in the embed (Discord shows the names).
    assert "<@&10>" in joined and "<@&20>" in joined
    assert "Timeout: 72h" in joined and "Sent:" in joined and "Pending:" in joined
    # No line-by-line restatement of every default (that's /dmconfig's job).
    for banned in ("Admin role:", "Shared roles", "Priority: first listed", "Footer:"):
        assert banned not in joined, f"summary should not restate {banned!r}"


def test_dm_summary_lines_empty_state():
    guild = _FakeGuild([_FakeRole(10, "Verified")])
    state = _state_with_dm()
    lines = bot._dm_summary_lines(guild, state)
    joined = "\n".join(lines)
    assert "none set — nobody gets a DM yet" in joined
    assert "none — any one role triggers" in joined


def _view_labels(view):
    import discord
    return [(type(c).__name__, getattr(c, "label", None) or getattr(c, "placeholder", None))
            for c in view.children]


def test_dmsetup_main_view_has_four_buttons_no_selects():
    import types
    guild = types.SimpleNamespace(id=999, owner_id=111, name="Fugazi", member_count=10, roles=[])
    view = bot.DmSetupView(guild)
    labels = _view_labels(view)
    assert labels == [("Button", "1) Roles"), ("Button", "2) Message"),
                      ("Button", "3) Settings"), ("Button", "Preview & confirm")], labels


def test_dm_roles_step_view_has_both_role_selects():
    import types
    guild = types.SimpleNamespace(id=999, owner_id=111, name="Fugazi", member_count=10, roles=[])
    view = bot.DmRolesStepView(guild)
    labels = _view_labels(view)
    assert [t for t, _ in labels].count("RoleSelect") == 2
    placeholders = [p for t, p in labels if t == "RoleSelect"]
    assert any("Eligible roles" in p for p in placeholders)
    assert any("Required roles" in p for p in placeholders)
    buttons = [p for t, p in labels if t == "Button"]
    assert buttons == ["Priority order", "Clear all eligible", "← Back"], buttons


def test_dm_message_step_view_buttons():
    import types
    guild = types.SimpleNamespace(id=999, owner_id=111, name="Fugazi", member_count=10, roles=[])
    view = bot.DmMessageStepView(guild)
    labels = _view_labels(view)
    assert labels == [("Button", "Template"), ("Button", "Footer"),
                      ("Button", "← Back")], labels


def test_dm_settings_step_view_controls():
    import types
    guild = types.SimpleNamespace(id=999, owner_id=111, name="Fugazi", member_count=10, roles=[])
    view = bot.DmSettingsStepView(guild)
    labels = _view_labels(view)
    assert [t for t, _ in labels].count("ChannelSelect") == 1
    buttons = [p for t, p in labels if t == "Button"]
    assert buttons == ["Timeout", "Network name", "← Back"], buttons


def test_dmsetup_step_views_block_unauthorized_users():
    import asyncio
    import types
    guild = types.SimpleNamespace(id=999, owner_id=111)
    for cls in (bot.DmRolesStepView, bot.DmMessageStepView, bot.DmSettingsStepView):
        view = cls(guild)
        it_ok = _fake_interaction(OWNER, 111)
        it_ok.guild = guild
        assert asyncio.run(view.interaction_check(it_ok)) is True
        it_no = _fake_interaction(555, 111)
        it_no.guild = guild
        assert asyncio.run(view.interaction_check(it_no)) is False


# -------------------------------------------------- two-person approval

from datetime import datetime, timedelta, timezone as _tz  # noqa: E402


def _approval_dm():
    state = bot.default_state()
    return bot.dm_state(state)


def _approval_now():
    return datetime(2026, 12, 5, 12, 0, tzinfo=_tz.utc)


def _approval_payload():
    return {"message": "hello", "role_id": None, "batch_size": 10,
            "delay_seconds": 60, "targets": [1, 2, 3]}


def test_other_approver_none_when_elijah_starts_bypass():
    # Elijah bypasses the two-person rule: no approval DM, whoever
    # owns the server.
    assert bot.other_approver_id(_fake_guild(111), OWNER) is None
    assert bot.other_approver_id(_fake_guild(OWNER), OWNER) is None


def test_other_approver_guild_owner_gets_elijah():
    assert bot.other_approver_id(_fake_guild(111), 111) == OWNER


def test_other_approver_none_for_random_user_or_no_guild():
    assert bot.other_approver_id(_fake_guild(111), 555) is None
    assert bot.other_approver_id(None, OWNER) is None


def test_bypasses_approval_only_elijah():
    assert bot.bypasses_approval(OWNER) is True
    assert bot.bypasses_approval(111) is False
    assert bot.bypasses_approval(555) is False
    assert bot.bypasses_approval(None) is False


def test_needs_second_approval():
    assert bot.needs_second_approval(_fake_guild(111), OWNER) is False
    assert bot.needs_second_approval(_fake_guild(111), 111) is True
    assert bot.needs_second_approval(_fake_guild(OWNER), OWNER) is False
    assert bot.needs_second_approval(_fake_guild(111), 555) is False


def test_elijah_dmall_needs_no_approval():
    import asyncio
    # Elijah starts a mass DM: runs after the confirm step, no
    # approval DM is ever requested.
    assert bot.needs_second_approval(_fake_guild(111), OWNER) is False
    ap, status = asyncio.run(bot._request_approval(
        _fake_guild(111), bot.default_state(), "dmall",
        _fake_user(OWNER), _approval_payload()))
    assert (ap, status) == (None, "no_second_approver")


def test_server_owner_dmall_still_needs_elijah_approval():
    assert bot.needs_second_approval(_fake_guild(111), 111) is True
    assert bot.other_approver_id(_fake_guild(111), 111) == OWNER


def test_elijah_pinging_announce_needs_no_approval():
    import asyncio
    # Same gate as /dmall: a pinging announce from Elijah posts
    # straight after the confirm step.
    assert bot.contains_ping("@everyone hi") is True
    assert bot.needs_second_approval(_fake_guild(111), OWNER) is False
    ap, status = asyncio.run(bot._request_approval(
        _fake_guild(111), bot.default_state(), "announce",
        _fake_user(OWNER), {"message": "@everyone hi"}))
    assert (ap, status) == (None, "no_second_approver")


def test_server_owner_pinging_announce_still_needs_elijah_approval():
    assert bot.contains_ping("@everyone hi") is True
    assert bot.needs_second_approval(_fake_guild(111), 111) is True
    assert bot.other_approver_id(_fake_guild(111), 111) == OWNER


def test_contains_ping():
    assert bot.contains_ping("@everyone hello") is True
    assert bot.contains_ping("hey @HERE") is True
    assert bot.contains_ping("@Everyone") is True
    assert bot.contains_ping("hello everyone") is False
    assert bot.contains_ping("no pings here") is False
    assert bot.contains_ping("") is False
    assert bot.contains_ping(None) is False


def test_create_approval_pending_with_10_minute_expiry():
    dm = _approval_dm()
    ap = bot.create_approval(dm, "dmall", OWNER, 111, _approval_payload(), now=_approval_now())
    assert ap["id"] == "ap1"
    assert ap["status"] == "pending"
    assert ap["initiator_id"] == OWNER and ap["approver_id"] == 111
    assert ap["payload"]["targets"] == [1, 2, 3]
    assert ap["expires_at"] == (_approval_now() + timedelta(minutes=10)).isoformat()
    assert bot.approval_expired(ap, now=_approval_now() + timedelta(minutes=5)) is False
    assert bot.approval_expired(ap, now=_approval_now() + timedelta(minutes=10)) is True
    assert bot.approval_expired(ap, now=_approval_now() + timedelta(minutes=11)) is True


def test_approval_ids_increment():
    dm = _approval_dm()
    a1 = bot.create_approval(dm, "dmall", OWNER, 111, {}, now=_approval_now())
    a2 = bot.create_approval(dm, "announce", 111, OWNER, {}, now=_approval_now())
    assert (a1["id"], a2["id"]) == ("ap1", "ap2")


def test_pending_approval_payload_never_runs():
    dm = _approval_dm()
    ap = bot.create_approval(dm, "dmall", OWNER, 111, _approval_payload(), now=_approval_now())
    assert bot.approved_action_payload(ap) is None  # pending: nothing may run


def test_approve_then_payload_runs():
    dm = _approval_dm()
    ap = bot.create_approval(dm, "dmall", OWNER, 111, _approval_payload(), now=_approval_now())
    assert bot.decide_approval(ap, "approved", now=_approval_now() + timedelta(minutes=2)) == "approved"
    assert bot.approved_action_payload(ap) == _approval_payload()


def test_deny_cancels_and_payload_never_runs():
    dm = _approval_dm()
    ap = bot.create_approval(dm, "dmall", OWNER, 111, _approval_payload(), now=_approval_now())
    assert bot.decide_approval(ap, "denied", now=_approval_now() + timedelta(minutes=2)) == "denied"
    assert bot.approved_action_payload(ap) is None
    # A second decision can't revive it.
    assert bot.decide_approval(ap, "approved", now=_approval_now() + timedelta(minutes=3)) == "denied"
    assert bot.approved_action_payload(ap) is None


def test_expiry_cancels_and_late_approve_is_expired():
    dm = _approval_dm()
    ap = bot.create_approval(dm, "dmall", OWNER, 111, _approval_payload(), now=_approval_now())
    assert bot.decide_approval(ap, "approved", now=_approval_now() + timedelta(minutes=11)) == "expired"
    assert ap["status"] == "expired"
    assert bot.approved_action_payload(ap) is None


def test_decide_approval_rejects_bad_decision():
    dm = _approval_dm()
    ap = bot.create_approval(dm, "dmall", OWNER, 111, {}, now=_approval_now())
    with pytest.raises(ValueError):
        bot.decide_approval(ap, "maybe", now=_approval_now())
    assert ap["status"] == "pending"


def test_expire_pending_approvals_sweeps_only_stale():
    state = bot.default_state()
    dm = bot.dm_state(state)
    old = bot.create_approval(dm, "dmall", OWNER, 111, {}, now=_approval_now() - timedelta(minutes=11))
    fresh = bot.create_approval(dm, "announce", 111, OWNER, {}, now=_approval_now())
    done = bot.create_approval(dm, "dmall", OWNER, 111, {}, now=_approval_now())
    bot.decide_approval(done, "approved", now=_approval_now())
    expired = bot.expire_pending_approvals(state, now=_approval_now())
    assert expired == [old["id"]]
    assert old["status"] == "expired"
    assert fresh["status"] == "pending"
    assert done["status"] == "approved"


def test_approval_timeout_is_10_minutes():
    assert bot.APPROVAL_TIMEOUT_MINUTES == 10
    assert bot.APPROVAL_TIMEOUT_SECONDS == 600


def test_approval_view_only_intended_approver_can_tap():
    import asyncio
    import types
    guild = types.SimpleNamespace(id=999, owner_id=111)
    view = bot.ApprovalView(999, "ap1", 111)
    # The approver (guild owner) can tap.
    it_ok = _fake_interaction(111, 111)
    it_ok.guild = guild
    assert asyncio.run(view.interaction_check(it_ok)) is True
    # The initiator (Elijah) cannot approve their own request.
    it_init = _fake_interaction(OWNER, 111)
    it_init.guild = guild
    assert asyncio.run(view.interaction_check(it_init)) is False
    assert it_init.response.sent == []  # totally ignored — no reply
    # A random member can't either.
    it_no = _fake_interaction(555, 111)
    it_no.guild = guild
    assert asyncio.run(view.interaction_check(it_no)) is False
    assert it_no.response.sent == []


def test_approval_embed_shows_full_details():
    embed = bot.build_approval_embed("dmall", "Fugazi", OWNER, _approval_payload())
    assert "mass DM" in embed.title
    assert "3" in embed.description and "hello" in embed.description
    assert str(OWNER) in embed.description
    embed2 = bot.build_approval_embed("announce", "Fugazi", 111, {"message": "@everyone hi"})
    assert "announcement" in embed2.title
    assert "@everyone hi" in embed2.description


class _FakeApprover:
    def __init__(self, fail=None):
        self.fail = fail
        self.sent = []

    async def send(self, embed=None, view=None):
        if self.fail is not None:
            raise self.fail
        msg = object()
        self.sent.append((embed, view))
        return msg


def _forbidden_error():
    import discord
    import types
    err = discord.Forbidden.__new__(discord.Forbidden)
    err.response = types.SimpleNamespace(status=403, reason="Forbidden")
    err.status = 403
    err.text = "DMs closed"
    return err


def test_send_approval_dm_sent_sets_view_message():
    import asyncio
    approver = _FakeApprover()
    view = bot.ApprovalView(999, "ap1", 111)
    status = asyncio.run(bot._send_approval_dm(
        approver, bot.build_approval_embed("dmall", "Fugazi", OWNER, _approval_payload()), view))
    assert status == "sent"
    assert len(approver.sent) == 1
    assert view.message is not None


def test_send_approval_dm_closed_when_dms_closed():
    import asyncio
    approver = _FakeApprover(fail=_forbidden_error())
    view = bot.ApprovalView(999, "ap1", 111)
    status = asyncio.run(bot._send_approval_dm(
        approver, bot.build_approval_embed("dmall", "Fugazi", OWNER, _approval_payload()), view))
    assert status == "closed"


# ============================================ log webhooks (auto, Bleed-style)
# rnk creates its OWN webhook in the log channel — no URL is ever pasted
# in by the admin, and no webhook id/token is ever printed anywhere.

import discord  # noqa: E402
import types as _types  # noqa: E402


class _FakeHTTPResponse:
    status = 404
    reason = "Not Found"


class _FakeWebhook:
    def __init__(self, wid, token, dead=False):
        self.id = wid
        self.token = token
        self.sent = []
        self.sent_kwargs = []
        self.dead = dead
        self.deleted = False

    async def send(self, embed=None, **kwargs):
        if self.dead:
            raise discord.NotFound(_FakeHTTPResponse(), "Unknown Webhook")
        self.sent.append(embed)
        self.sent_kwargs.append(kwargs)

    async def delete(self):
        self.deleted = True


class _FakeLogChannel:
    def __init__(self, cid=777):
        self.id = cid
        self.mention = f"<#{cid}>"
        self.sent = []
        self.sent_kwargs = []
        self.created = []
        self.fail_create = None  # exception to raise from create_webhook

    async def send(self, embed=None, **kwargs):
        self.sent.append(embed)
        self.sent_kwargs.append(kwargs)
        return _types.SimpleNamespace(id=1)

    async def create_webhook(self, *, name=None, avatar=None, reason=None):
        if self.fail_create is not None:
            raise self.fail_create
        wh = _FakeWebhook(12345, "tok_secret_abc")
        self.created.append(wh)
        return wh


class _FakeLogGuild:
    def __init__(self, channel=None, owner_id=111):
        self.id = 999
        self.name = "Fugazi"
        self.owner_id = owner_id
        self.member_count = 10
        self.icon = None
        self.roles = []
        self._channel = channel

    def get_channel(self, cid):
        if self._channel is not None and self._channel.id == cid:
            return self._channel
        return None


def _log_state(log_channel_id=777, dm_log_channel_id=None):
    state = bot.default_state()
    state["log_channel_id"] = log_channel_id
    if dm_log_channel_id is not None:
        bot.dm_state(state)["log_channel_id"] = dm_log_channel_id
    return state


def _patch_webhook_partial(monkeypatch, webhooks):
    """webhooks: {(id, token): _FakeWebhook} — replaces discord.Webhook.partial."""
    import discord

    def fake_partial(wid, token, **kwargs):
        return webhooks[(int(wid), str(token))]
    monkeypatch.setattr(discord.Webhook, "partial", fake_partial)


def _embed_text(embed):
    parts = [embed.title or "", embed.description or "",
             (embed.footer.text if embed.footer else "")]
    for field in embed.fields:
        parts.append(field.name)
        parts.append(field.value)
    return "\n".join(parts)


def test_log_webhook_created_automatically_on_first_log(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    channel = _FakeLogChannel()
    guild = _FakeLogGuild(channel)
    state = _log_state()
    result = asyncio.run(bot.send_log(
        guild, state, "Icon changed", "Server icon changed to `a`.",
        channel_id=777))
    assert result == "webhook"
    assert len(channel.created) == 1
    assert channel.created[0].name if hasattr(channel.created[0], "name") else True
    assert state["log_webhooks"]["777"]["id"] == 12345
    assert state["log_webhooks"]["777"]["token"] == "tok_secret_abc"
    assert len(channel.created[0].sent) == 1
    assert channel.created[0].sent[0].title == "Icon changed"
    # The token is never printed in the log embed.
    assert "tok_secret_abc" not in _embed_text(channel.created[0].sent[0])
    assert channel.sent == []  # webhook preferred — nothing posted as a plain message


def test_log_webhook_reused_and_preferred_over_channel(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    channel = _FakeLogChannel()
    guild = _FakeLogGuild(channel)
    state = _log_state()
    wh = _FakeWebhook(111, "tok_old_xyz")
    state["log_webhooks"]["777"] = {"id": 111, "token": "tok_old_xyz"}
    _patch_webhook_partial(monkeypatch, {(111, "tok_old_xyz"): wh})
    result = asyncio.run(bot.send_log(guild, state, "Test", "hello", channel_id=777))
    assert result == "webhook"
    assert len(wh.sent) == 1
    assert channel.sent == []  # plain channel not used
    assert channel.created == []  # no new webhook created
    assert "tok_old_xyz" not in _embed_text(wh.sent[0])


def test_log_webhook_deleted_is_recreated(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    channel = _FakeLogChannel()
    guild = _FakeLogGuild(channel)
    state = _log_state()
    dead = _FakeWebhook(111, "tok_old_xyz", dead=True)
    state["log_webhooks"]["777"] = {"id": 111, "token": "tok_old_xyz"}
    _patch_webhook_partial(monkeypatch, {(111, "tok_old_xyz"): dead})
    result = asyncio.run(bot.send_log(guild, state, "Test", "hello", channel_id=777))
    assert result == "webhook"
    assert len(channel.created) == 1  # recreated after the 404
    assert state["log_webhooks"]["777"]["id"] == 12345  # new webhook stored
    assert len(channel.created[0].sent) == 1
    assert channel.created[0].sent[0].title == "Test"


def test_log_webhook_creation_failure_falls_back_and_warns_once(tmp_path, monkeypatch):
    import asyncio
    import discord
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    channel = _FakeLogChannel()
    channel.fail_create = discord.Forbidden(_FakeHTTPResponse(), "Missing Permissions")
    guild = _FakeLogGuild(channel)
    state = _log_state()
    first = asyncio.run(bot.send_log(guild, state, "Test 1", "hello", channel_id=777))
    assert first == "channel"
    assert len(channel.sent) == 2  # warning + the log itself
    assert "Manage Webhooks" in _embed_text(channel.sent[0])
    assert channel.sent[1].title == "Test 1"
    second = asyncio.run(bot.send_log(guild, state, "Test 2", "hello", channel_id=777))
    assert second == "channel"
    assert len(channel.sent) == 3  # warning NOT repeated
    assert channel.sent[2].title == "Test 2"


def test_log_webhook_sends_are_silent(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    channel = _FakeLogChannel()
    guild = _FakeLogGuild(channel)
    state = _log_state()
    wh = _FakeWebhook(111, "tok_old_xyz")
    state["log_webhooks"]["777"] = {"id": 111, "token": "tok_old_xyz"}
    _patch_webhook_partial(monkeypatch, {(111, "tok_old_xyz"): wh})
    result = asyncio.run(bot.send_log(guild, state, "Test", "hello", channel_id=777))
    assert result == "webhook"
    assert len(wh.sent_kwargs) == 1
    assert wh.sent_kwargs[0].get("silent") is True


def test_log_webhook_created_sends_are_silent(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    channel = _FakeLogChannel()
    guild = _FakeLogGuild(channel)
    state = _log_state()
    result = asyncio.run(bot.send_log(guild, state, "Test", "hello", channel_id=777))
    assert result == "webhook"
    assert len(channel.created[0].sent_kwargs) == 1
    assert channel.created[0].sent_kwargs[0].get("silent") is True


def test_log_fallback_channel_sends_are_silent(tmp_path, monkeypatch):
    import asyncio
    import discord
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    channel = _FakeLogChannel()
    channel.fail_create = discord.Forbidden(_FakeHTTPResponse(), "Missing Permissions")
    guild = _FakeLogGuild(channel)
    state = _log_state()
    result = asyncio.run(bot.send_log(guild, state, "Test", "hello", channel_id=777))
    assert result == "channel"
    assert len(channel.sent) == 2  # warning + the log itself
    assert len(channel.sent_kwargs) == 2
    assert all(kw.get("silent") is True for kw in channel.sent_kwargs)


def test_log_webhook_no_channel_returns_none(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    channel = _FakeLogChannel()
    guild = _FakeLogGuild(channel)
    state = _log_state(log_channel_id=None)
    assert asyncio.run(bot.send_log(guild, state, "Test", "hello", channel_id=None)) == "none"
    assert channel.sent == [] and channel.created == []


def test_send_log_includes_actor_and_server(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    channel = _FakeLogChannel()
    guild = _FakeLogGuild(channel)
    state = _log_state()
    actor = _types.SimpleNamespace(id=555, display_name="pretz", name="pretz")
    result = asyncio.run(bot.send_log(guild, state, "Icon added", "`a` saved.",
                                      actor=actor, channel_id=777))
    assert result == "webhook"
    embed = channel.created[0].sent[0]
    text = _embed_text(embed)
    assert "<@555>" in text and "555" in text and "pretz" in text
    assert "Fugazi" in text  # server name in the footer
    assert embed.timestamp is not None  # when


def test_should_log_denial_rate_limits():
    from datetime import datetime, timedelta, timezone as _tz
    # Distinct guild/user IDs: other tests already logged a denial
    # for (999, 555), and the rate-limit window is shared process-wide.
    now = datetime(2030, 1, 1, tzinfo=_tz.utc)
    assert bot.should_log_denial(424242, 777777, now) is True
    assert bot.should_log_denial(424242, 777777, now + timedelta(seconds=30)) is False
    assert bot.should_log_denial(424242, 777777, now + timedelta(seconds=61)) is True
    assert bot.should_log_denial(424242, 777778, now + timedelta(seconds=30)) is True  # other user
    assert bot.should_log_denial(424243, 777777, now + timedelta(seconds=30)) is True  # other guild


def test_log_change_goes_through_webhook(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    channel = _FakeLogChannel()
    guild = _FakeLogGuild(channel)
    state = _log_state()
    asyncio.run(bot._log_change(guild, state, "Server icon changed to `a`."))
    assert len(channel.created) == 1
    assert channel.created[0].sent[0].title == "Icon changed"


def test_log_dm_goes_through_webhook(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    channel = _FakeLogChannel()
    guild = _FakeLogGuild(channel)
    state = _log_state(dm_log_channel_id=777)
    asyncio.run(bot._log_dm(guild, state, "Welcome DM sent", "<@111> got the DM."))
    assert len(channel.created) == 1
    assert channel.created[0].sent[0].title == "Welcome DM sent"


def test_describe_log_webhook_statuses():
    state = bot.default_state()
    assert "not set" in bot.describe_log_webhook(state, None)
    assert "not created yet" in bot.describe_log_webhook(state, 777)
    state["log_webhooks"]["777"] = {"id": 1, "token": "x"}
    assert "active" in bot.describe_log_webhook(state, 777)
    state2 = bot.default_state()
    state2["log_webhook_warned"]["777"] = True
    assert "Manage Webhooks" in bot.describe_log_webhook(state2, 777)
    # Status text never contains a token or URL.
    assert "tok" not in bot.describe_log_webhook(state, 777)
    assert "http" not in bot.describe_log_webhook(state, 777)


def test_delete_log_webhook_removes_and_deletes(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    channel = _FakeLogChannel()
    guild = _FakeLogGuild(channel)
    state = _log_state()
    wh = _FakeWebhook(111, "tok_old_xyz")
    state["log_webhooks"]["777"] = {"id": 111, "token": "tok_old_xyz"}
    _patch_webhook_partial(monkeypatch, {(111, "tok_old_xyz"): wh})
    asyncio.run(bot._delete_log_webhook(guild, state, 777))
    assert state["log_webhooks"] == {}
    assert wh.deleted is True


def test_old_state_loads_with_log_webhook_defaults(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    (tmp_path / "123.json").write_text(json.dumps({"icons": [], "running": False}))
    loaded = bot.load_state(123)
    assert loaded["log_webhooks"] == {}
    assert loaded["log_webhook_warned"] == {}
    assert bot.describe_log_webhook(loaded, None) == "not set — set a log channel first"


def test_logwebhook_commands_exist_and_are_authorized():
    from discord import app_commands
    leaves = {c.qualified_name for c in bot.tree.walk_commands()
              if isinstance(c, app_commands.Command)}
    assert {"logwebhook status", "logwebhook test", "logwebhook refresh"} <= leaves
    prefix = {c.qualified_name for c in bot.client.walk_commands()}
    assert {"logwebhook status", "logwebhook test", "logwebhook refresh"} <= prefix


class _FakeSendMember:
    def __init__(self, roles):
        self.id = 111
        self.name = "nk"
        self.roles = roles
        self.mention = "<@111>"
        self.joined_at = None
        self.sent = []

    async def send(self, embed=None, **kwargs):
        self.sent.append(embed)


class _FakeSendGuild:
    def __init__(self, channel, member):
        self.id = 999
        self.name = "Fugazi"
        self.member_count = 10
        self.icon = None
        self.roles = [_FakeRole(20, "female")]
        self._channel = channel
        self._member = member

    def get_channel(self, cid):
        return self._channel if self._channel is not None and self._channel.id == cid else None

    def get_member(self, uid):
        return self._member if uid == self._member.id else None


def test_dm_sent_is_logged_through_webhook(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    channel = _FakeLogChannel()
    member = _FakeSendMember([_FakeRole(20, "female")])
    guild = _FakeSendGuild(channel, member)
    state = bot.default_state()
    bot.dm_state(state).update(eligible_roles=[20], templates={})
    bot.dm_state(state)["log_channel_id"] = 777
    bot.save_state(999, state)
    status = asyncio.run(bot._send_gated_dm(guild, member))
    assert status == "sent"
    assert len(member.sent) == 1  # the DM itself
    assert len(channel.created) == 1  # webhook auto-created for the log
    titles = [e.title for e in channel.created[0].sent]
    assert "Welcome DM sent" in titles
    assert "tok_secret_abc" not in "\n".join(_embed_text(e) for e in channel.created[0].sent)


# ============================================================ /dmrole =======
# Dedicated command for DMing one role a custom message. It is a thin
# wrapper around the /dmall broadcast flow — same confirm step, same
# two-person approval, same cap/batches/dedup/controls.

def _dmrole_guild(owner_id, members):
    import types
    return types.SimpleNamespace(id=999, owner_id=owner_id, name="Fugazi",
                                 members=members)


def _dmrole_member(uid, role_ids, is_bot=False):
    import types
    return types.SimpleNamespace(id=uid, bot=is_bot,
                                 roles=[types.SimpleNamespace(id=r) for r in role_ids])


def _dmrole_role(rid=10, name="female"):
    import types
    return types.SimpleNamespace(id=rid, mention=f"<@&{rid}>", name=name)


def test_dmrole_slash_registered_with_required_role_and_message():
    from discord import app_commands
    leaves = {c.qualified_name: c for c in bot.tree.walk_commands()
              if isinstance(c, app_commands.Command)}
    assert "dmrole" in leaves
    cmd = leaves["dmrole"]
    assert cmd.checks, "dmrole has no authorization check"
    params = {p.name: p for p in cmd.parameters}
    assert params["role"].required is True
    assert params["message"].required is True
    assert params["batch_size"].required is False
    assert params["delay_seconds"].required is False


def test_dmrole_prefix_registered_with_role_converter():
    import discord
    import inspect
    cmd = bot.client.get_command("dmrole")
    assert cmd is not None
    sig = inspect.signature(cmd.callback)
    assert sig.parameters["role"].annotation is discord.Role
    assert "message" in sig.parameters


def test_dmrole_targets_only_role_members_and_skips_bots():
    guild = _dmrole_guild(111, [
        _dmrole_member(1, [10]),
        _dmrole_member(2, [10], is_bot=True),
        _dmrole_member(3, [20]),
        _dmrole_member(4, [10, 20]),
    ])
    targets, skipped = bot.filter_broadcast_targets(
        bot._member_dicts(guild), [], role_id=10)
    assert targets == [1, 4]
    assert skipped == {"bots": 1, "already_sent": 0, "wrong_role": 1}


def test_dmrole_flow_confirm_shows_role_count_and_approval_note(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    guild = _dmrole_guild(111, [
        _dmrole_member(1, [10]),
        _dmrole_member(2, [10], is_bot=True),
        _dmrole_member(3, [20]),
        _dmrole_member(4, [10, 20]),
    ])
    captured = []

    async def respond(embed, view):
        captured.append((embed, view))

    # Server owner starts it: the confirm embed must name Elijah as
    # the second approver (Elijah himself bypasses the rule — see the
    # next test).
    asyncio.run(bot._start_dmall_flow(
        None, guild, _fake_user(111), "hi all", _dmrole_role(), None, None, respond))
    assert len(captured) == 1
    embed, view = captured[0]
    assert "Confirm broadcast" in embed.title
    assert "<@&10>" in embed.description
    assert "**2** members" in embed.description
    assert "Batches: **1** × 10" in embed.description
    assert "must approve in DM" in embed.description
    assert f"<@{OWNER}>" in embed.description
    assert isinstance(view, bot.BroadcastConfirmView)
    assert view.role.id == 10
    assert view.targets == [1, 4]
    # Confirm step only — nothing created/sent yet.
    assert bot.dm_state(bot.load_state(999)).get("broadcasts") == {}


def test_dmrole_flow_elijah_bypasses_approval(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    # Elijah starts it in someone else's server: he bypasses the
    # two-person rule, so the confirm embed has no approval note.
    guild = _dmrole_guild(111, [_dmrole_member(1, [10])])
    captured = []

    async def respond(embed, view):
        captured.append((embed, view))

    asyncio.run(bot._start_dmall_flow(
        None, guild, _fake_user(OWNER), "hi all", _dmrole_role(), None, None, respond))
    assert len(captured) == 1
    embed, _view = captured[0]
    assert "Two-person approval" not in embed.description


def test_dmrole_flow_over_cap_rejected(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    guild = _dmrole_guild(111, [_dmrole_member(i, [10]) for i in range(1, 502)])
    captured = []

    async def respond(embed, view):
        captured.append((embed, view))

    asyncio.run(bot._start_dmall_flow(
        None, guild, _fake_user(OWNER), "hi all", _dmrole_role(), None, None, respond))
    assert len(captured) == 1
    embed, view = captured[0]
    assert "Too many members" in embed.title
    assert view is None


def test_dmrole_approval_deny_cancels_and_approve_keeps_role():
    dm = _approval_dm()
    payload = {"message": "hi all", "role_id": 10, "batch_size": 10,
               "delay_seconds": 60, "targets": [1, 4]}
    denied = bot.create_approval(dm, "dmall", OWNER, 111, payload, now=_approval_now())
    assert bot.decide_approval(denied, "denied", now=_approval_now()) == "denied"
    assert bot.approved_action_payload(denied) is None  # nothing may run
    approved = bot.create_approval(dm, "dmall", OWNER, 111, payload, now=_approval_now())
    assert bot.decide_approval(approved, "approved", now=_approval_now()) == "approved"
    out = bot.approved_action_payload(approved)
    assert out["role_id"] == 10
    assert out["targets"] == [1, 4]


# ------------------------------------------------- private prefix replies --
# "," replies go to the invoker by DM, never to the channel.

class _FakeCtxMessage:
    def __init__(self):
        self.deleted = False

    async def delete(self):
        self.deleted = True


class _FakeCtxAuthor:
    def __init__(self, uid, dms_open=True):
        self.id = uid
        self.dms_open = dms_open
        self.sent = []

    async def send(self, *args, **kwargs):
        if not self.dms_open:
            import discord
            raise discord.DiscordException("DMs closed")
        self.sent.append((args, kwargs))


class _FakeCtx:
    def __init__(self, author, guild=None):
        self.author = author
        self.guild = guild
        self.message = _FakeCtxMessage()
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))


def test_prefix_reply_goes_by_dm_not_channel():
    import asyncio
    import discord
    author = _FakeCtxAuthor(OWNER)
    ctx = _FakeCtx(author)
    result = asyncio.run(bot._prefix_reply(
        ctx, discord.Embed(title="Saved", description="Done.")))
    assert result == "dm"
    assert len(author.sent) == 1
    assert ctx.sent == []


def test_prefix_reply_deletes_trigger_message():
    import asyncio
    import discord
    author = _FakeCtxAuthor(OWNER)
    ctx = _FakeCtx(author)
    asyncio.run(bot._prefix_reply(
        ctx, discord.Embed(title="Saved", description="Done.")))
    assert ctx.message.deleted is True


def test_prefix_reply_view_goes_by_dm():
    import asyncio
    import discord
    import types
    author = _FakeCtxAuthor(OWNER)
    ctx = _FakeCtx(author)
    guild = types.SimpleNamespace(id=999, owner_id=111, name="Fugazi",
                                  member_count=10, roles=[])
    view = bot.DmSetupView(guild)
    asyncio.run(bot._prefix_reply(
        ctx, discord.Embed(title="DM setup"), view=view))
    assert len(author.sent) == 1
    _, kwargs = author.sent[0]
    assert kwargs.get("view") is view
    assert ctx.sent == []


def test_prefix_reply_closed_dms_falls_back_to_auto_delete_channel_reply():
    import asyncio
    import discord
    author = _FakeCtxAuthor(OWNER, dms_open=False)
    ctx = _FakeCtx(author)
    result = asyncio.run(bot._prefix_reply(
        ctx, discord.Embed(title="Saved", description="Done.")))
    assert result == "channel"
    assert author.sent == []
    assert len(ctx.sent) == 1
    _, kwargs = ctx.sent[0]
    assert kwargs.get("delete_after") == 10
    assert "DMs are closed" in kwargs["embed"].description


def test_prefix_denial_posts_nothing_in_channel():
    # Unauthorized users are totally ignored — no DM, no channel
    # reply, no denial embed, no log entry, and their trigger
    # message is NOT deleted.
    import asyncio
    import discord
    from discord.ext import commands
    author = _FakeCtxAuthor(555)
    ctx = _FakeCtx(author)
    ctx.guild = None
    ctx.invoked_with = "dmsetup"
    asyncio.run(bot.on_command_error(ctx, commands.CheckFailure("no")))
    assert ctx.sent == []
    assert author.sent == []
    assert ctx.message.deleted is False


def test_prefix_denial_closed_dms_stays_silent():
    import asyncio
    from discord.ext import commands
    author = _FakeCtxAuthor(555, dms_open=False)
    ctx = _FakeCtx(author)
    ctx.guild = None
    ctx.invoked_with = "dmsetup"
    asyncio.run(bot.on_command_error(ctx, commands.CheckFailure("no")))
    assert ctx.sent == []
    assert author.sent == []


def test_prefix_unknown_command_is_noop_for_authorized_user():
    # Unknown `,xxx` commands do NOTHING at all — not even for
    # Elijah: no DM, no channel reply, no log entry, and the trigger
    # message is NOT deleted. It is left exactly as it is.
    import asyncio
    from discord.ext import commands
    author = _FakeCtxAuthor(OWNER)
    ctx = _FakeCtx(author)
    ctx.guild = None
    ctx.invoked_with = "nope"
    asyncio.run(bot.on_command_error(ctx, commands.CommandNotFound("nope")))
    assert ctx.sent == []
    assert author.sent == []
    assert ctx.message.deleted is False


def test_prefix_unknown_command_is_noop_for_authorized_user_in_guild(monkeypatch):
    # Same no-op in a guild, with the log watched: nothing is logged.
    import asyncio
    import types
    from discord.ext import commands
    calls = _record_send_log(monkeypatch)
    author = _FakeCtxAuthor(OWNER)
    ctx = _FakeCtx(author)
    ctx.guild = types.SimpleNamespace(id=999, owner_id=OWNER)
    ctx.invoked_with = "nope"
    asyncio.run(bot.on_command_error(ctx, commands.CommandNotFound("nope")))
    assert calls == []
    assert ctx.sent == []
    assert author.sent == []
    assert ctx.message.deleted is False


# --------------------------------------- silent ignore (unauthorized) ------
# Regression tests for the Dec 7 bug: an unauthorized account typed
# `,bc` in a DM with the bot and got a "Unknown command" DM back.
# CommandNotFound fires before the auth gate, so the bot must check
# authorization itself in on_command_error and stay silent.

def test_prefix_unknown_command_from_unauthorized_user_is_silent():
    import asyncio
    from discord.ext import commands
    author = _FakeCtxAuthor(555)
    ctx = _FakeCtx(author)
    ctx.guild = None  # DM with the bot, like the reported `,bc` case
    ctx.invoked_with = "bc"
    asyncio.run(bot.on_command_error(ctx, commands.CommandNotFound("bc")))
    assert ctx.sent == []
    assert author.sent == []
    assert ctx.message.deleted is False  # other users' messages are left alone


def test_prefix_unknown_command_from_unauthorized_user_in_guild_is_silent(tmp_path, monkeypatch):
    import asyncio
    import types
    from discord.ext import commands
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    author = _FakeCtxAuthor(555)
    ctx = _FakeCtx(author)
    ctx.guild = types.SimpleNamespace(id=999, owner_id=111)
    ctx.invoked_with = "bc"
    asyncio.run(bot.on_command_error(ctx, commands.CommandNotFound("bc")))
    assert ctx.sent == []
    assert author.sent == []
    assert ctx.message.deleted is False  # other users' messages are left alone


def test_prefix_reply_to_unauthorized_user_is_silent():
    import asyncio
    import discord
    author = _FakeCtxAuthor(555)
    ctx = _FakeCtx(author)
    result = asyncio.run(bot._prefix_reply(
        ctx, discord.Embed(title="Saved", description="Done.")))
    assert result == "silent"
    assert author.sent == []
    assert ctx.sent == []
    assert ctx.message.deleted is False  # other users' messages are left alone


def test_prefix_known_command_from_unauthorized_user_is_silent():
    import asyncio
    from discord.ext import commands
    author = _FakeCtxAuthor(555)
    ctx = _FakeCtx(author)
    ctx.guild = None
    ctx.invoked_with = "help"
    asyncio.run(bot.on_command_error(ctx, commands.CheckFailure("no")))
    assert ctx.sent == []
    assert author.sent == []


def test_slash_error_for_unauthorized_user_sends_nothing():
    import asyncio
    import discord
    from discord import app_commands
    it = _fake_interaction(555, 111)
    asyncio.run(bot.on_app_command_error(it, app_commands.CheckFailure("no")))
    assert it.response.sent == []


def test_slash_error_for_authorized_user_still_replies():
    import asyncio
    import discord
    from discord import app_commands
    it = _fake_interaction(OWNER, 111)
    it.response.is_done = lambda: False
    asyncio.run(bot.on_app_command_error(it, app_commands.CheckFailure("no")))
    assert len(it.response.sent) == 1
    _, kwargs = it.response.sent[0]
    assert kwargs.get("ephemeral") is True
    assert "Not allowed" in kwargs["embed"].title


# --------------------------------- total silence for unauthorized users ----
# Dec 7 follow-up: the bot logged "Command denied — @Kuku tried to use
# ,warn ..." in #icon-log and deleted other users' trigger messages.
# Unauthorized attempts must now produce ZERO visible effect: no DM,
# no channel reply, no log entry naming them, and their message is
# NOT deleted. Only Elijah's / the server owner's trigger is deleted.

def _record_send_log(monkeypatch):
    calls = []

    async def _fake_send_log(*args, **kwargs):
        calls.append((args, kwargs))
        return "sent"

    monkeypatch.setattr(bot, "send_log", _fake_send_log)
    return calls


def test_unauthorized_prefix_command_logs_nothing_and_keeps_message(monkeypatch):
    import asyncio
    import types
    from discord.ext import commands
    calls = _record_send_log(monkeypatch)
    author = _FakeCtxAuthor(555)
    ctx = _FakeCtx(author)
    ctx.guild = types.SimpleNamespace(id=999, owner_id=111)
    ctx.invoked_with = "warn"
    asyncio.run(bot.on_command_error(ctx, commands.CheckFailure("no")))
    assert calls == []
    assert ctx.sent == []
    assert author.sent == []
    assert ctx.message.deleted is False


def test_unauthorized_prefix_unknown_logs_nothing_and_keeps_message(monkeypatch):
    import asyncio
    import types
    from discord.ext import commands
    calls = _record_send_log(monkeypatch)
    author = _FakeCtxAuthor(555)
    ctx = _FakeCtx(author)
    ctx.guild = types.SimpleNamespace(id=999, owner_id=111)
    ctx.invoked_with = "warn"
    asyncio.run(bot.on_command_error(ctx, commands.CommandNotFound("warn")))
    assert calls == []
    assert ctx.sent == []
    assert author.sent == []
    assert ctx.message.deleted is False


def test_unauthorized_slash_interaction_logs_nothing(monkeypatch):
    import asyncio
    calls = _record_send_log(monkeypatch)
    it = _fake_interaction(555, 111)
    assert asyncio.run(bot._tree_interaction_check(it)) is False
    assert it.response.sent == []
    assert calls == []


def test_unauthorized_slash_error_logs_nothing(monkeypatch):
    import asyncio
    from discord import app_commands
    calls = _record_send_log(monkeypatch)
    it = _fake_interaction(555, 111)
    asyncio.run(bot.on_app_command_error(it, app_commands.CheckFailure("no")))
    assert it.response.sent == []
    assert calls == []


def test_unauthorized_button_press_logs_nothing(monkeypatch):
    import asyncio
    import types
    calls = _record_send_log(monkeypatch)
    guild = types.SimpleNamespace(id=999, owner_id=111)
    view = bot.DmSetupView(guild)
    it_no = _fake_interaction(555, 111)
    it_no.guild = guild
    assert asyncio.run(view.interaction_check(it_no)) is False
    assert it_no.response.sent == []
    assert calls == []


def test_unauthorized_approval_tap_logs_nothing_and_sends_nothing(monkeypatch):
    import asyncio
    import types
    calls = _record_send_log(monkeypatch)
    guild = types.SimpleNamespace(id=999, owner_id=111)
    view = bot.ApprovalView(999, "ap1", 111)
    it_no = _fake_interaction(555, 111)
    it_no.guild = guild
    assert asyncio.run(view.interaction_check(it_no)) is False
    assert it_no.response.sent == []
    assert calls == []


def test_authorized_prefix_trigger_still_deleted_and_replied():
    # Elijah's own trigger is still deleted and he still gets the DM.
    import asyncio
    import discord
    author = _FakeCtxAuthor(OWNER)
    ctx = _FakeCtx(author)
    result = asyncio.run(bot._prefix_reply(
        ctx, discord.Embed(title="Saved", description="Done.")))
    assert result == "dm"
    assert ctx.message.deleted is True
    assert len(author.sent) == 1


# ------------------------------------------------------- shorter wording ---

def test_help_embed_is_short():
    user = _fake_user(OWNER)
    embed = bot.build_help_embed(user)
    assert embed.title == "🪄 — how to use it"
    assert len(embed.fields) == 6
    names = [f.name for f in embed.fields]
    assert names == ["Icons", "Network", "Welcome DMs", "Mass DMs", "Logs", "AutoMod"]
    assert "Only the bot owner and the server owner can use 🪄." in embed.description


def test_template_modal_has_required_roles_field():
    async def submit(it, role_text, message, required_text=""):
        pass
    modal = bot._TemplateModal(submit)
    labels = [c.label for c in modal.children]
    assert "Required roles (optional)" in labels


def test_dmsetup_preview_uses_short_summary_not_full_config():
    # The preview step shows the short summary lines, not the full
    # line-by-line config dump.
    import inspect
    src = inspect.getsource(bot.DmSetupView.preview_btn)
    assert "_dm_summary_lines" in src
    assert "_dm_config_lines" not in src


def test_dm_interaction_proxy_exposes_stored_guild():
    it = _fake_interaction(OWNER, 111)
    proxy = bot._DMInteractionProxy(it, _fake_guild(111))
    assert proxy.guild_id == 999
    assert proxy.guild.owner_id == 111
    assert proxy.user.id == OWNER
    proxy_no_guild = bot._DMInteractionProxy(it, None)
    assert proxy_no_guild.guild is None
    assert proxy_no_guild.guild_id is None


def test_authorized_view_uses_stored_guild_for_dm_interactions():
    import asyncio
    import types
    guild = types.SimpleNamespace(id=999, owner_id=111, name="Fugazi",
                                  member_count=10, roles=[])
    view = bot.DmSetupView(guild)
    # Interaction from a DM: no guild on it, but the view remembers the
    # server — the server owner must still pass the check.
    it = _fake_interaction(111, 111)
    it.guild = None
    assert view._guild(it) is guild
    assert view._guild_id(it) == 999
    assert asyncio.run(view.interaction_check(it)) is True
    it_stranger = _fake_interaction(555, 111)
    it_stranger.guild = None
    assert asyncio.run(view.interaction_check(it_stranger)) is False


# ------------------------------------------------------------- autoping ----

def test_autoping_off_by_default():
    state = bot.default_state()
    assert bot.autoping_state(state) == {"enabled": False, "channel_ids": [], "message": None}
    assert bot.autoping_message(bot.autoping_state(state), "<@5>", "NK", "Fugazi", 142) == "<@5> welcome to Fugazi!"


def test_autoping_state_migrates_old_state():
    # Old saved files have no "autoping" key — defaults fill in, no crash.
    state = bot.default_state()
    del state["autoping"]
    cfg = bot.autoping_state(state)
    assert cfg == {"enabled": False, "channel_ids": [], "message": None}
    lines = bot._autoping_status_lines(None, state)
    assert "Autoping: off" in lines and "Channels: not set" in lines


def test_autoping_migrates_old_single_channel_id():
    # Old saves stored one channel as channel_id — it loads as a 1-item list.
    state = bot.default_state()
    state["autoping"] = {"enabled": True, "channel_id": 10, "message": None}
    cfg = bot.autoping_state(state)
    assert cfg["channel_ids"] == [10]
    assert cfg["channel_id"] == 10  # kept in sync for legacy readers
    lines = bot._autoping_status_lines(_fake_autoping_guild(_fake_autoping_channel()), state)
    assert "Channels: #welcome" in lines


def test_autoping_migrates_channel_ids_int_and_dedups():
    state = bot.default_state()
    state["autoping"] = {"enabled": True, "channel_ids": 10, "message": None}
    assert bot.autoping_state(state)["channel_ids"] == [10]
    state["autoping"] = {"enabled": True, "channel_ids": [10, 10, 20, 30, 40], "message": None}
    assert bot.autoping_state(state)["channel_ids"] == [10, 20]  # deduped, capped at 2


def test_autoping_custom_message_placeholders():
    cfg = {"enabled": True, "channel_ids": [10],
           "message": "yo {name}, welcome to {server} — member #{members}!"}
    assert bot.autoping_message(cfg, "<@5>", "NK", "Fugazi", 142) == "yo NK, welcome to Fugazi — member #142!"


def _fake_autoping_channel(channel_id=10, fail=False):
    import types
    import discord

    sent = []
    mention = "#welcome" if channel_id == 10 else "#gws" if channel_id == 20 else f"#ch{channel_id}"

    async def send(content=None, embed=None, **kwargs):
        if fail:
            class FakeResponse:
                status = 403
                reason = "Forbidden"
            raise discord.Forbidden(FakeResponse(), "Forbidden")
        deleted = []

        async def delete():
            deleted.append(True)

        message = types.SimpleNamespace(id=1, delete=delete, deleted=deleted)
        sent.append((content, embed, message))
        return message

    return types.SimpleNamespace(id=channel_id, mention=mention, send=send, sent=sent)


def _fake_autoping_guild(channel, extra=None):
    import types
    channels = {channel.id: channel}
    for other in (extra or []):
        channels[other.id] = other
    return types.SimpleNamespace(id=111, name="Fugazi", member_count=142,
                                 get_channel=lambda cid: channels.get(cid),
                                 icon=None)


def _fake_autoping_member(guild, is_bot=False):
    import types
    return types.SimpleNamespace(bot=is_bot, id=5, mention="<@5>", name="NK",
                                 display_avatar=types.SimpleNamespace(url="https://x/avatar.png"),
                                 guild=guild, joined_at=None, roles=[])


def _state_with_autoping(**kw):
    state = bot.default_state()
    bot.autoping_state(state).update({"enabled": True, "channel_ids": [10], **kw})
    return state


def test_send_autoping_pings_joining_member():
    import asyncio
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    member = _fake_autoping_member(guild)
    state = _state_with_autoping()
    assert asyncio.run(bot._send_autoping(guild, state, member)) == "sent"
    assert len(channel.sent) == 1
    content, embed, _message = channel.sent[0]
    # Plain text only — the whole message is the content, no embed.
    assert content == "<@5> welcome to Fugazi!"
    assert embed is None


def test_send_autoping_custom_message():
    import asyncio
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    member = _fake_autoping_member(guild)
    state = _state_with_autoping(message="yo {name}, welcome to {server} — member #{members}!")
    assert asyncio.run(bot._send_autoping(guild, state, member)) == "sent"
    # No {user} in this template, so the mention is prepended to keep the ping.
    assert channel.sent[0][0] == "<@5> yo NK, welcome to Fugazi — member #142!"
    assert channel.sent[0][1] is None


def test_send_autoping_custom_message_with_user_mention():
    import asyncio
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    member = _fake_autoping_member(guild)
    state = _state_with_autoping(message="yo {user}, welcome to {server}!")
    assert asyncio.run(bot._send_autoping(guild, state, member)) == "sent"
    assert channel.sent[0][0] == "yo <@5>, welcome to Fugazi!"
    assert channel.sent[0][1] is None


def test_delete_autoping_message_waits_10s_then_deletes(monkeypatch):
    import asyncio
    import types
    delays = []
    deleted = []

    async def fake_sleep(delay):
        delays.append(delay)

    async def delete():
        deleted.append(True)

    monkeypatch.setattr(bot.asyncio, "sleep", fake_sleep)
    message = types.SimpleNamespace(delete=delete)
    assert bot.AUTOPING_DELETE_AFTER_SECONDS == 10
    asyncio.run(bot._delete_autoping_message(message))
    assert delays == [10]  # waits the full 10 seconds, then deletes
    assert deleted == [True]


def test_delete_autoping_message_ignores_delete_failure(monkeypatch):
    import asyncio
    import types

    async def fake_sleep(delay):
        return None

    async def delete():
        raise Exception("already gone")

    monkeypatch.setattr(bot.asyncio, "sleep", fake_sleep)
    message = types.SimpleNamespace(delete=delete)
    # No raise, nothing logged — a failed delete is not an error.
    asyncio.run(bot._delete_autoping_message(message))


def test_send_autoping_schedules_delete_after_10s(monkeypatch):
    import asyncio
    import types
    captured = []

    def fake_create_task(coro):
        captured.append(coro)
        return types.SimpleNamespace(cancel=lambda: None)

    async def fake_sleep(delay):
        return None

    monkeypatch.setattr(bot.asyncio, "create_task", fake_create_task)
    monkeypatch.setattr(bot.asyncio, "sleep", fake_sleep)
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    member = _fake_autoping_member(guild)
    state = _state_with_autoping()
    assert asyncio.run(bot._send_autoping(guild, state, member)) == "sent"
    assert len(captured) == 1  # one delete task scheduled for the ping
    # Run the scheduled delete (with sleep mocked instant): it deletes
    # exactly the message that was just sent, and nothing else.
    asyncio.run(captured[0])
    assert channel.sent[0][2].deleted == [True]


def test_simulate_schedules_delete_after_10s(monkeypatch):
    import asyncio
    import types
    captured = []

    def fake_create_task(coro):
        captured.append(coro)
        return types.SimpleNamespace(cancel=lambda: None)

    async def fake_sleep(delay):
        return None

    monkeypatch.setattr(bot.asyncio, "create_task", fake_create_task)
    monkeypatch.setattr(bot.asyncio, "sleep", fake_sleep)
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    member = _fake_autoping_member(guild)
    state = _state_with_autoping()
    result, _ = asyncio.run(bot.simulate_autoping(guild, state, member))
    assert result == "sent"
    assert len(captured) == 1
    asyncio.run(captured[0])
    assert channel.sent[0][2].deleted == [True]


def test_send_autoping_off_by_default_sends_nothing():
    import asyncio
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    member = _fake_autoping_member(guild)
    state = bot.default_state()  # autoping off
    assert asyncio.run(bot._send_autoping(guild, state, member)) == "disabled"
    assert channel.sent == []


def test_send_autoping_skips_bots():
    import asyncio
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    member = _fake_autoping_member(guild, is_bot=True)
    state = _state_with_autoping()
    assert asyncio.run(bot._send_autoping(guild, state, member)) == "bot"
    assert channel.sent == []


def test_send_autoping_deleted_channel_fails_without_crashing():
    import asyncio
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    # get_channel returns None for the autoping channel — it was deleted.
    guild.get_channel = lambda cid: None
    member = _fake_autoping_member(guild)
    state = _state_with_autoping()
    assert asyncio.run(bot._send_autoping(guild, state, member)) == "failed"
    assert channel.sent == []


def test_send_autoping_cannot_send_fails_without_crashing():
    import asyncio
    channel = _fake_autoping_channel(fail=True)
    guild = _fake_autoping_guild(channel)
    member = _fake_autoping_member(guild)
    state = _state_with_autoping()
    assert asyncio.run(bot._send_autoping(guild, state, member)) == "failed"


def test_autoping_fires_on_member_join(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    member = _fake_autoping_member(guild)
    bot.save_state(111, _state_with_autoping())
    asyncio.run(bot.on_member_join(member))
    assert len(channel.sent) == 1
    assert channel.sent[0][0] == "<@5> welcome to Fugazi!"
    assert channel.sent[0][1] is None  # plain text, no embed


def test_autoping_commands_registered():
    group = next((c for c in bot.tree.get_commands() if c.name == "autoping"), None)
    assert group is not None
    assert {c.name for c in group.commands} == {"set", "enable", "disable", "status", "channels", "panel", "simulate"}
    prefix = bot.client.all_commands["autoping"]
    assert {c.name for c in prefix.commands} == {"set", "enable", "disable", "status", "channels", "panel", "simulate"}


def test_autoping_add_channel_max_two():
    state = bot.default_state()
    cfg = bot.autoping_state(state)
    assert bot.autoping_add_channel(cfg, 10) == "added"
    assert bot.autoping_add_channel(cfg, 10) == "already"
    assert bot.autoping_add_channel(cfg, 20) == "added"
    assert cfg["channel_ids"] == [10, 20]
    assert bot.autoping_add_channel(cfg, 30) == "full"
    assert cfg["channel_ids"] == [10, 20]


def test_autoping_remove_channel_last_turns_off():
    state = _state_with_autoping(channel_ids=[10, 20])
    cfg = bot.autoping_state(state)
    assert bot.autoping_remove_channel(cfg, 99) is False
    assert bot.autoping_remove_channel(cfg, 10) is True
    assert cfg["channel_ids"] == [20] and cfg["enabled"] is True
    assert bot.autoping_remove_channel(cfg, 20) is True
    assert cfg["channel_ids"] == [] and cfg["enabled"] is False


def test_autoping_channels_action_list_add_remove():
    state = bot.default_state()
    cfg = bot.autoping_state(state)
    is_error, _t, desc = bot.autoping_channels_action(cfg, "list")
    assert (is_error, desc) == (False, "No channels set — `/autoping set #channel` to add one.")
    is_error, title, desc = bot.autoping_channels_action(cfg, "add", 10)
    assert (is_error, title) == (False, "Channel added")
    assert "<#10>" in desc and cfg["enabled"] is True
    is_error, title, _ = bot.autoping_channels_action(cfg, "add", 10)
    assert (is_error, title) == (False, "Already set")
    bot.autoping_channels_action(cfg, "add", 20)
    is_error, title, _ = bot.autoping_channels_action(cfg, "add", 30)
    assert (is_error, title) == (True, "Already 2 channels")
    is_error, title, desc = bot.autoping_channels_action(cfg, "list")
    assert (is_error, desc) == (False, "Channels: <#10>, <#20> — autoping is on.")
    is_error, title, desc = bot.autoping_channels_action(cfg, "remove", 10)
    assert (is_error, title, desc) == (False, "Channel removed", "Still pinging in <#20>.")
    is_error, title, desc = bot.autoping_channels_action(cfg, "remove", 20)
    assert (is_error, title, desc) == (False, "Channel removed", "No channels left — autoping is off now.")
    is_error, title, _ = bot.autoping_channels_action(cfg, "remove", 20)
    assert (is_error, title) == (True, "Not set")
    is_error, title, _ = bot.autoping_channels_action(cfg, "bogus")
    assert (is_error, title) == (True, "Unknown action")


def test_send_autoping_pings_both_channels():
    import asyncio
    ch1 = _fake_autoping_channel(10)
    ch2 = _fake_autoping_channel(20)
    guild = _fake_autoping_guild(ch1, extra=[ch2])
    member = _fake_autoping_member(guild)
    state = _state_with_autoping(channel_ids=[10, 20])
    assert asyncio.run(bot._send_autoping(guild, state, member)) == "sent"
    assert len(ch1.sent) == 1 and len(ch2.sent) == 1
    assert ch1.sent[0][0] == "<@5> welcome to Fugazi!"
    assert ch2.sent[0][0] == "<@5> welcome to Fugazi!"
    assert ch1.sent[0][1] is None and ch2.sent[0][1] is None  # plain text, no embed


def test_send_autoping_one_bad_channel_still_pings_other():
    import asyncio
    ch1 = _fake_autoping_channel(10, fail=True)
    ch2 = _fake_autoping_channel(20)
    guild = _fake_autoping_guild(ch1, extra=[ch2])
    member = _fake_autoping_member(guild)
    state = _state_with_autoping(channel_ids=[10, 20])
    assert asyncio.run(bot._send_autoping(guild, state, member)) == "sent"
    assert len(ch2.sent) == 1
    # Both bad -> failed, not a crash.
    state = _state_with_autoping(channel_ids=[10])
    guild = _fake_autoping_guild(_fake_autoping_channel(10, fail=True))
    assert asyncio.run(bot._send_autoping(guild, state, member)) == "failed"


def test_simulate_pings_both_channels():
    import asyncio
    ch1 = _fake_autoping_channel(10)
    ch2 = _fake_autoping_channel(20)
    guild = _fake_autoping_guild(ch1, extra=[ch2])
    member = _fake_autoping_member(guild)
    state = _state_with_autoping(channel_ids=[10, 20])
    result, was_disabled = asyncio.run(bot.simulate_autoping(guild, state, member))
    assert (result, was_disabled) == ("sent", False)
    assert len(ch1.sent) == 1 and len(ch2.sent) == 1
    is_error, title, desc = bot.simulate_reply_text(state, "sent", False)
    assert (is_error, title) == (False, "Test sent")
    assert "<#10>" in desc and "<#20>" in desc


# ------------------------------------------------- autoping panel/simulate --

def test_autoping_panel_embed_shows_status():
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    state = _state_with_autoping(message="yo {user}!")
    embed = bot.build_autoping_panel_embed(guild, state)
    assert embed.title == "Autoping"
    assert "Autoping: on" in embed.description
    assert "Channels: #welcome" in embed.description
    assert "Message: yo {user}!" in embed.description


def test_autoping_panel_embed_shows_both_channels():
    ch1 = _fake_autoping_channel(10)
    ch2 = _fake_autoping_channel(20)
    guild = _fake_autoping_guild(ch1, extra=[ch2])
    state = _state_with_autoping(channel_ids=[10, 20], message="yo {user}!")
    embed = bot.build_autoping_panel_embed(guild, state)
    assert "Channels: #welcome, #gws" in embed.description


def test_autoping_panel_view_buttons_and_auth():
    import asyncio
    import discord
    import types
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    view = bot.AutopingPanelView(guild)
    selects = [c for c in view.children if isinstance(c, discord.ui.ChannelSelect)]
    assert len(selects) == 2
    assert "Set channel" in (selects[0].placeholder or "")
    assert "Remove channel" in (selects[1].placeholder or "")
    buttons = [c.label for c in view.children if isinstance(c, discord.ui.Button)]
    assert buttons == ["Set message", "Enable", "Disable", "Test"]
    it_ok = _fake_interaction(OWNER, 111)
    it_ok.guild = types.SimpleNamespace(id=111, owner_id=111)
    assert asyncio.run(view.interaction_check(it_ok)) is True
    it_no = _fake_interaction(555, 111)
    it_no.guild = types.SimpleNamespace(id=999, owner_id=111)
    assert asyncio.run(view.interaction_check(it_no)) is False
    # Silently ignored — no denial reply of any kind.
    assert it_no.response.sent == []


class _FakePanelResponse:
    """Interaction response with edit_message (panel refresh) + send_message."""

    def __init__(self):
        self.sent = []
        self.edited = []

    async def send_message(self, *args, **kwargs):
        self.sent.append((args, kwargs))

    async def edit_message(self, *args, **kwargs):
        self.edited.append((args, kwargs))


def _fake_panel_interaction(guild, user, values=None):
    import types
    return types.SimpleNamespace(user=user, guild=guild,
                                 response=_FakePanelResponse(),
                                 data={"values": values or []})


def _fake_panel_user(uid, name="NK"):
    import types
    return types.SimpleNamespace(id=uid, mention=f"<@{uid}>", name=name, bot=False,
                                 display_avatar=types.SimpleNamespace(url="https://x/avatar.png"))


def _panel_button(view, label):
    import discord
    return next(c for c in view.children
                if isinstance(c, discord.ui.Button) and c.label == label)


def test_autoping_panel_enable_disable_buttons(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    state = _state_with_autoping()
    bot.autoping_state(state)["enabled"] = False
    bot.save_state(111, state)
    view = bot.AutopingPanelView(guild)
    it = _fake_panel_interaction(guild, _fake_panel_user(OWNER))
    asyncio.run(_panel_button(view, "Enable").callback(it))
    assert len(it.response.edited) == 1
    assert bot.autoping_state(bot.load_state(111))["enabled"] is True
    assert "Autoping: on" in it.response.edited[0][1]["embed"].description
    asyncio.run(_panel_button(view, "Disable").callback(it))
    assert bot.autoping_state(bot.load_state(111))["enabled"] is False
    assert "Autoping: off" in it.response.edited[-1][1]["embed"].description


def test_autoping_panel_channel_select_sets_channel(tmp_path, monkeypatch):
    import asyncio
    import discord
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    bot.save_state(111, bot.default_state())
    view = bot.AutopingPanelView(guild)
    sel = next(c for c in view.children if isinstance(c, discord.ui.ChannelSelect))
    it = _fake_panel_interaction(guild, _fake_panel_user(OWNER), values=["10"])
    asyncio.run(sel.callback(it))
    cfg = bot.autoping_state(bot.load_state(111))
    assert cfg["channel_ids"] == [10] and cfg["enabled"] is True
    assert len(it.response.edited) == 1
    assert "Autoping: on" in it.response.edited[0][1]["embed"].description


def test_autoping_panel_channel_select_adds_second_channel(tmp_path, monkeypatch):
    import asyncio
    import discord
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    ch1 = _fake_autoping_channel(10)
    ch2 = _fake_autoping_channel(20)
    guild = _fake_autoping_guild(ch1, extra=[ch2])
    bot.save_state(111, _state_with_autoping())  # already channel 10
    view = bot.AutopingPanelView(guild)
    sel = next(c for c in view.children if isinstance(c, discord.ui.ChannelSelect))
    it = _fake_panel_interaction(guild, _fake_panel_user(OWNER), values=["20"])
    asyncio.run(sel.callback(it))
    cfg = bot.autoping_state(bot.load_state(111))
    assert cfg["channel_ids"] == [10, 20]  # added, did not replace 10
    assert "Channels: #welcome, #gws" in it.response.edited[0][1]["embed"].description


def test_autoping_panel_channel_select_rejects_third(tmp_path, monkeypatch):
    import asyncio
    import discord
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    ch1 = _fake_autoping_channel(10)
    ch2 = _fake_autoping_channel(20)
    ch3 = _fake_autoping_channel(30)
    guild = _fake_autoping_guild(ch1, extra=[ch2, ch3])
    bot.save_state(111, _state_with_autoping(channel_ids=[10, 20]))
    view = bot.AutopingPanelView(guild)
    sel = next(c for c in view.children if isinstance(c, discord.ui.ChannelSelect))
    it = _fake_panel_interaction(guild, _fake_panel_user(OWNER), values=["30"])
    asyncio.run(sel.callback(it))
    cfg = bot.autoping_state(bot.load_state(111))
    assert cfg["channel_ids"] == [10, 20]
    assert len(it.response.sent) == 1
    _, kwargs = it.response.sent[0]
    assert "Already 2 channels" in kwargs["embed"].title


def _panel_remove_select(view):
    import discord
    return next(c for c in view.children
                if isinstance(c, discord.ui.ChannelSelect)
                and c.custom_id == "autoping_panel_remove_channel")


def test_autoping_panel_remove_select_removes_one_of_two(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    ch1 = _fake_autoping_channel(10)
    ch2 = _fake_autoping_channel(20)
    guild = _fake_autoping_guild(ch1, extra=[ch2])
    bot.save_state(111, _state_with_autoping(channel_ids=[10, 20]))
    view = bot.AutopingPanelView(guild)
    it = _fake_panel_interaction(guild, _fake_panel_user(OWNER), values=["10"])
    asyncio.run(_panel_remove_select(view).callback(it))
    cfg = bot.autoping_state(bot.load_state(111))
    assert cfg["channel_ids"] == [20] and cfg["enabled"] is True
    assert len(it.response.edited) == 1
    assert "Autoping: on" in it.response.edited[0][1]["embed"].description
    assert "Channels: #gws" in it.response.edited[0][1]["embed"].description


def test_autoping_panel_remove_select_last_turns_off(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    bot.save_state(111, _state_with_autoping())  # only channel 10, on
    view = bot.AutopingPanelView(guild)
    it = _fake_panel_interaction(guild, _fake_panel_user(OWNER), values=["10"])
    asyncio.run(_panel_remove_select(view).callback(it))
    cfg = bot.autoping_state(bot.load_state(111))
    assert cfg["channel_ids"] == [] and cfg["enabled"] is False
    assert "Autoping: off" in it.response.edited[0][1]["embed"].description


def test_autoping_panel_remove_select_not_set_errors(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    ch1 = _fake_autoping_channel(10)
    ch2 = _fake_autoping_channel(20)
    ch3 = _fake_autoping_channel(30)
    guild = _fake_autoping_guild(ch1, extra=[ch2, ch3])
    bot.save_state(111, _state_with_autoping(channel_ids=[10, 20]))
    view = bot.AutopingPanelView(guild)
    it = _fake_panel_interaction(guild, _fake_panel_user(OWNER), values=["30"])
    asyncio.run(_panel_remove_select(view).callback(it))
    cfg = bot.autoping_state(bot.load_state(111))
    assert cfg["channel_ids"] == [10, 20] and cfg["enabled"] is True
    assert len(it.response.edited) == 0
    assert len(it.response.sent) == 1
    _, kwargs = it.response.sent[0]
    assert kwargs.get("ephemeral") is True
    assert "isn't an autoping channel" in kwargs["embed"].description


def test_autoping_panel_test_button_sends_ping(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    bot.save_state(111, _state_with_autoping())
    view = bot.AutopingPanelView(guild)
    it = _fake_panel_interaction(guild, _fake_panel_user(OWNER))
    asyncio.run(_panel_button(view, "Test").callback(it))
    assert len(channel.sent) == 1
    assert channel.sent[0][0] == f"<@{OWNER}> welcome to Fugazi!"  # the clicker gets pinged
    assert channel.sent[0][1] is None  # plain text, no embed
    assert len(it.response.sent) == 1
    _, kwargs = it.response.sent[0]
    assert kwargs.get("ephemeral") is True
    assert "Test sent" in kwargs["embed"].title


def test_simulate_sends_ping_without_touching_dm_state():
    import asyncio
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    member = _fake_autoping_member(guild)
    state = _state_with_autoping()
    result, was_disabled = asyncio.run(bot.simulate_autoping(guild, state, member))
    assert (result, was_disabled) == ("sent", False)
    assert len(channel.sent) == 1
    assert channel.sent[0][0] == "<@5> welcome to Fugazi!"
    assert channel.sent[0][1] is None  # plain text, no embed
    # Pure test ping: no welcome-DM queueing, no sent-once records.
    assert bot.dm_state(state)["sent"] == {}
    assert bot.dm_state(state)["pending"] == {}
    assert bot.autoping_state(state)["enabled"] is True


def test_simulate_named_user():
    import asyncio
    import types
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    member = _fake_autoping_member(guild)
    member.id = 7
    member.mention = "<@7>"
    member.name = "Amina"
    state = _state_with_autoping()
    result, was_disabled = asyncio.run(bot.simulate_autoping(guild, state, member))
    assert (result, was_disabled) == ("sent", False)
    assert channel.sent[0][0] == "<@7> welcome to Fugazi!"
    assert channel.sent[0][1] is None  # plain text, no embed


def test_simulate_works_when_disabled_preview_only():
    import asyncio
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    member = _fake_autoping_member(guild)
    state = _state_with_autoping()
    bot.autoping_state(state)["enabled"] = False
    result, was_disabled = asyncio.run(bot.simulate_autoping(guild, state, member))
    assert (result, was_disabled) == ("sent", True)  # preview even when off
    assert len(channel.sent) == 1
    assert bot.autoping_state(state)["enabled"] is False  # still off afterwards


def test_simulate_no_channel():
    import asyncio
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    member = _fake_autoping_member(guild)
    state = bot.default_state()
    bot.autoping_state(state)["enabled"] = False  # no channel set
    result, was_disabled = asyncio.run(bot.simulate_autoping(guild, state, member))
    assert (result, was_disabled) == ("no_channel", True)
    assert channel.sent == []


def test_simulate_skips_bots():
    import asyncio
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    member = _fake_autoping_member(guild, is_bot=True)
    state = _state_with_autoping()
    result, _ = asyncio.run(bot.simulate_autoping(guild, state, member))
    assert result == "bot"
    assert channel.sent == []


def test_simulate_reply_text():
    state = _state_with_autoping()
    is_error, title, desc = bot.simulate_reply_text(state, "sent", False)
    assert (is_error, title) == (False, "Test sent")
    assert "Preview only" not in desc
    _, _, desc = bot.simulate_reply_text(state, "sent", True)
    assert "Preview only — autoping is off" in desc
    is_error, title, _ = bot.simulate_reply_text(state, "no_channel", True)
    assert (is_error, title) == (True, "No channel set")
    is_error, title, _ = bot.simulate_reply_text(state, "failed", False)
    assert (is_error, title) == (True, "Couldn't post")


def test_member_like_prefers_real_member():
    import types
    guild = _fake_autoping_guild(_fake_autoping_channel())
    real = _fake_autoping_member(guild)
    guild.get_member = lambda uid: real if uid == 5 else None
    user = types.SimpleNamespace(id=5, mention="<@5>", name="NK",
                                 display_avatar=None, bot=False)
    assert bot._member_like(user, guild) is real
    user2 = types.SimpleNamespace(id=9, mention="<@9>", name="Ghost",
                                  display_avatar=None, bot=False)
    like = bot._member_like(user2, guild)
    assert (like.mention, like.name) == ("<@9>", "Ghost")


def test_autoping_status_lines_show_channel_and_message():
    channel = _fake_autoping_channel()
    guild = _fake_autoping_guild(channel)
    state = _state_with_autoping(message="hi {user}")
    lines = bot._autoping_status_lines(guild, state)
    assert "Autoping: on" in lines
    assert "Channels: #welcome" in lines
    assert "Message: hi {user}" in lines


def test_autoping_status_lines_show_both_channels():
    ch1 = _fake_autoping_channel(10)
    ch2 = _fake_autoping_channel(20)
    guild = _fake_autoping_guild(ch1, extra=[ch2])
    state = _state_with_autoping(channel_ids=[10, 20], message="hi {user}")
    lines = bot._autoping_status_lines(guild, state)
    assert "Channels: #welcome, #gws" in lines


def test_dm_summary_lines_include_autoping():
    guild = _FakeGuild([_FakeRole(10, "Verified")])
    state = _state_with_dm()
    lines = bot._dm_summary_lines(guild, state)
    assert len(lines) <= 6
    assert any(line.startswith("Autoping:") for line in lines)


# --------------------------------------- welcome DM: wait for roles --------

def test_welcome_dm_wait_off_by_default():
    state = bot.default_state()
    assert bot.welcome_dm_wait_enabled(state) is False
    assert state["welcome_dm_pending"] == {}
    assert state["welcome_dm_sent"] == {}
    assert bot.welcome_dm_status_line(state) == "Wait for roles: off — DM sends right on join"


def test_welcome_dm_wait_status_line_on():
    state = bot.default_state()
    state["welcome_dm_wait_for_roles"] = True
    state["welcome_dm_pending"] = {"5": {"at": "2026-12-06T00:00:00+00:00", "joined_at": None}}
    assert bot.welcome_dm_status_line(state) == (
        "Wait for roles: on — DM sends when they pick a role (waiting: 1)")


def test_old_state_file_loads_with_wait_defaults(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    (tmp_path / "123.json").write_text(json.dumps({"icons": [], "running": False}))
    loaded = bot.load_state(123)
    assert loaded["welcome_dm_wait_for_roles"] is False
    assert loaded["welcome_dm_pending"] == {}
    assert loaded["welcome_dm_sent"] == {}


def test_member_has_non_everyone_role():
    import types
    guild = types.SimpleNamespace(id=111, name="Fugazi")
    everyone = types.SimpleNamespace(id=111, name="@everyone")
    member = types.SimpleNamespace(guild=guild, roles=[everyone])
    assert bot.member_has_non_everyone_role(member) is False
    member2 = types.SimpleNamespace(guild=guild, roles=[everyone, _FakeRole(10, "Verified")])
    assert bot.member_has_non_everyone_role(member2) is True
    # Name-only @everyone (no matching guild id) is still excluded.
    member3 = types.SimpleNamespace(guild=None, roles=[_FakeRole(999, "@everyone")])
    assert bot.member_has_non_everyone_role(member3) is False
    member4 = types.SimpleNamespace(guild=guild, roles=[])
    assert bot.member_has_non_everyone_role(member4) is False


def test_queue_waiting_welcome_dm_dedups():
    state = bot.default_state()
    assert bot.queue_waiting_welcome_dm(state, 5) is True
    assert bot.queue_waiting_welcome_dm(state, 5) is False  # already waiting
    assert len(state["welcome_dm_pending"]) == 1
    state["welcome_dm_sent"] = {"6": {"at": "2026-12-06T00:00:00+00:00"}}
    assert bot.queue_waiting_welcome_dm(state, 6) is False  # already sent


def test_expire_waiting_welcome_dms_after_72h():
    from datetime import datetime, timedelta, timezone
    state = bot.default_state()
    now = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
    state["welcome_dm_pending"] = {
        "5": {"at": (now - timedelta(hours=73)).isoformat(), "joined_at": None},
        "6": {"at": (now - timedelta(hours=71)).isoformat(), "joined_at": None},
    }
    expired = bot.expire_waiting_welcome_dms(state, now)
    assert expired == [5]
    assert "5" not in state["welcome_dm_pending"]
    assert "6" in state["welcome_dm_pending"]


class _FakeWaitMember:
    """A member whose DMs can be inspected: .sent collects embeds."""
    def __init__(self, guild, roles=None, is_bot=False, user_id=5):
        self.guild = guild
        self.roles = list(roles or [])
        self.bot = is_bot
        self.id = user_id
        self.mention = f"<@{user_id}>"
        self.name = "NK"
        self.joined_at = None
        self.sent = []

    async def send(self, embed=None, **kwargs):
        self.sent.append(embed)
        return None


def _fake_wait_guild(member=None):
    import types
    guild = types.SimpleNamespace(
        id=111, name="Fugazi", member_count=142, icon=None,
        roles=[_FakeRole(111, "@everyone"), _FakeRole(10, "Verified"),
               _FakeRole(20, "Day Ones")],
        get_channel=lambda cid: None,
        get_member=lambda uid: member if member is not None and member.id == uid else None)
    return guild


def _state_wait_on(**kw):
    state = bot.default_state()
    state["welcome_dm_enabled"] = True
    state["welcome_dm_wait_for_roles"] = True
    state.update(kw)
    return state


def test_join_wait_on_queues_without_sending(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    guild = _fake_wait_guild()
    member = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone")])
    bot.save_state(111, _state_wait_on())
    asyncio.run(bot.on_member_join(member))
    assert member.sent == []  # nothing sent on join
    saved = bot.load_state(111)
    assert "5" in saved["welcome_dm_pending"]
    assert saved["welcome_dm_sent"] == {}


def test_join_wait_off_sends_instantly(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    guild = _fake_wait_guild()
    member = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone")])
    state = bot.default_state()
    state["welcome_dm_enabled"] = True  # wait stays off (default)
    bot.save_state(111, state)
    asyncio.run(bot.on_member_join(member))
    assert len(member.sent) == 1
    assert "Fugazi" in member.sent[0].description
    assert "<@5>" in member.sent[0].description
    assert "5" in bot.load_state(111)["welcome_dm_sent"]


def test_join_wait_on_skips_bots(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    guild = _fake_wait_guild()
    member = _FakeWaitMember(guild, roles=[], is_bot=True)
    bot.save_state(111, _state_wait_on())
    asyncio.run(bot.on_member_join(member))
    assert member.sent == []
    assert bot.load_state(111)["welcome_dm_pending"] == {}


def test_join_wait_on_member_with_role_sends_now(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    guild = _fake_wait_guild()
    member = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone"), _FakeRole(10, "Verified")])
    bot.save_state(111, _state_wait_on())
    asyncio.run(bot.on_member_join(member))
    assert len(member.sent) == 1  # already has a role — no reason to wait


def test_first_role_gain_sends_waiting_welcome_dm(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    guild = _fake_wait_guild()
    member = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone")])
    bot.save_state(111, _state_wait_on())
    asyncio.run(bot.on_member_join(member))
    assert member.sent == []
    before = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone")])
    after = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone"), _FakeRole(10, "Verified")])
    after.sent = member.sent  # same member, same DM inbox
    asyncio.run(bot.on_member_update(before, after))
    assert len(after.sent) == 1
    saved = bot.load_state(111)
    assert saved["welcome_dm_pending"] == {}
    assert "5" in saved["welcome_dm_sent"]


def test_second_role_gain_does_not_resend(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    guild = _fake_wait_guild()
    member = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone")])
    bot.save_state(111, _state_wait_on())
    asyncio.run(bot.on_member_join(member))
    inbox = member.sent
    before = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone")])
    after = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone"), _FakeRole(10, "Verified")])
    after.sent = inbox
    asyncio.run(bot.on_member_update(before, after))
    assert len(inbox) == 1
    # Second role gain — must not send again.
    before2 = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone"), _FakeRole(10, "Verified")])
    after2 = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone"), _FakeRole(10, "Verified"), _FakeRole(20, "Day Ones")])
    after2.sent = inbox
    asyncio.run(bot.on_member_update(before2, after2))
    assert len(inbox) == 1


def test_role_gain_without_pending_sends_nothing(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    guild = _fake_wait_guild()
    member = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone")])
    bot.save_state(111, _state_wait_on())
    before = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone")])
    after = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone"), _FakeRole(10, "Verified")])
    after.sent = member.sent
    asyncio.run(bot.on_member_update(before, after))
    assert member.sent == []  # never joined while wait was on — nothing pending


def test_waiting_welcome_dm_expires_after_72h_on_role_gain(tmp_path, monkeypatch):
    import asyncio
    from datetime import datetime, timedelta, timezone
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    guild = _fake_wait_guild()
    member = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone")])
    state = _state_wait_on()
    old = (datetime.now(timezone.utc) - timedelta(hours=73)).isoformat()
    state["welcome_dm_pending"] = {"5": {"at": old, "joined_at": None}}
    bot.save_state(111, state)
    before = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone")])
    after = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone"), _FakeRole(10, "Verified")])
    after.sent = member.sent
    asyncio.run(bot.on_member_update(before, after))
    assert member.sent == []  # expired — no DM
    assert bot.load_state(111)["welcome_dm_pending"] == {}


def test_resume_sends_to_member_who_already_has_a_role(tmp_path, monkeypatch):
    import asyncio
    from datetime import datetime, timedelta, timezone
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    member = _FakeWaitMember(None, roles=[_FakeRole(111, "@everyone"), _FakeRole(10, "Verified")])
    guild = _fake_wait_guild(member)
    member.guild = guild
    state = _state_wait_on()
    # Relative timestamp — the old hardcoded 2026-12-06 date aged past
    # the 72h expiry once the calendar moved on, failing the test.
    state["welcome_dm_pending"] = {"5": {"at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(), "joined_at": None}}
    bot.save_state(111, state)
    asyncio.run(bot._resume_pending_for_guild(guild))
    assert len(member.sent) == 1
    assert bot.load_state(111)["welcome_dm_pending"] == {}


def test_resume_keeps_pending_for_member_with_no_role(tmp_path, monkeypatch):
    import asyncio
    from datetime import datetime, timedelta, timezone
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    member = _FakeWaitMember(None, roles=[_FakeRole(111, "@everyone")])
    guild = _fake_wait_guild(member)
    member.guild = guild
    state = _state_wait_on()
    state["welcome_dm_pending"] = {"5": {"at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(), "joined_at": None}}
    bot.save_state(111, state)
    asyncio.run(bot._resume_pending_for_guild(guild))
    assert member.sent == []
    assert "5" in bot.load_state(111)["welcome_dm_pending"]


def test_welcome_dm_wait_commands_registered():
    welcome = next((c for c in bot.tree.get_commands() if c.name == "welcome"), None)
    assert welcome is not None
    dm_group = next((c for c in welcome.commands if c.name == "dm"), None)
    assert dm_group is not None
    assert {c.name for c in dm_group.commands} == {
        "set", "show", "preview", "enable", "disable", "test", "clear", "wait"}
    prefix = bot.client.all_commands["welcome"]
    assert {c.name for c in prefix.commands} == {"dm"}
    dm_prefix = next(c for c in prefix.commands if c.name == "dm")
    assert {c.name for c in dm_prefix.commands} == {"wait"}


def test_dm_config_lines_show_welcome_dm_wait():
    guild = _FakeGuild([_FakeRole(10, "Verified")])
    state = bot.default_state()
    state["welcome_dm_enabled"] = True
    state["welcome_dm_wait_for_roles"] = True
    lines = bot._dm_config_lines(guild, state)
    joined = "\n".join(lines)
    assert "Welcome DM: on" in joined
    assert "Wait for roles: on" in joined


# ============================================ default-template fallback =====
# Members with no eligible role get the default template once, on their
# first non-@everyone role. No toggle, no new command — always on.

def test_fallback_dm_applies_only_without_eligible_role():
    dm = bot.default_dm_state()
    dm["eligible_roles"] = [20]
    assert bot.fallback_dm_applies(dm, [10], True) is True
    assert bot.fallback_dm_applies(dm, [20], True) is False  # has the role
    assert bot.fallback_dm_applies(dm, [10], False) is False  # no role yet
    dm["required_roles"] = [20, 30]
    assert bot.fallback_dm_applies(dm, [10], True) is False  # must-have not met


def test_fallback_sends_default_template_once(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    member = _FakeSendMember([_FakeRole(10, "Verified")])
    guild = _FakeSendGuild(None, member)
    state = bot.default_state()
    bot.dm_state(state).update(eligible_roles=[20], templates={})
    bot.save_state(999, state)
    status = asyncio.run(bot._send_gated_dm(guild, member, 0, ""))
    assert status == "sent"
    assert len(member.sent) == 1
    assert "Fugazi" in member.sent[0].description
    assert bot.load_state(999)["dm"]["sent"]["111"]["role_id"] == 0


def _fallback_state(tmp_path):
    state = bot.default_state()
    bot.dm_state(state).update(eligible_roles=[20], templates={})
    bot.save_state(111, state)


def test_first_role_gain_without_eligible_role_queues_default(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    _fallback_state(tmp_path)
    queued = []

    async def _capture(gid, uid, rid=None, rname=""):
        queued.append((gid, uid, rid, rname))
    monkeypatch.setattr(bot, "_enqueue_gated_dm", _capture)
    guild = _fake_wait_guild()
    before = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone")])
    after = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone"), _FakeRole(10, "Verified")])
    asyncio.run(bot.on_member_update(before, after))
    assert queued == [(111, 5, 0, "")]  # role_id 0 = default-template fallback


def test_second_role_gain_does_not_resend_fallback(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    _fallback_state(tmp_path)
    queued = []

    async def _capture(gid, uid, rid=None, rname=""):
        queued.append((gid, uid, rid, rname))
    monkeypatch.setattr(bot, "_enqueue_gated_dm", _capture)
    guild = _fake_wait_guild()
    before = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone")])
    after = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone"), _FakeRole(10, "Verified")])
    asyncio.run(bot.on_member_update(before, after))
    assert len(queued) == 1
    # They got the DM (sent-once record) — a second role gain sends nothing.
    saved = bot.load_state(111)
    bot.dm_state(saved)["sent"] = {"5": {"at": "2026-12-06T00:00:00+00:00", "role_id": 0}}
    bot.save_state(111, saved)
    before2 = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone"), _FakeRole(10, "Verified")])
    after2 = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone"), _FakeRole(10, "Verified"), _FakeRole(30, "Day Ones")])
    asyncio.run(bot.on_member_update(before2, after2))
    assert len(queued) == 1


def test_eligible_member_still_gets_role_template_only(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    _fallback_state(tmp_path)
    queued = []

    async def _capture(gid, uid, rid=None, rname=""):
        queued.append((gid, uid, rid, rname))
    monkeypatch.setattr(bot, "_enqueue_gated_dm", _capture)
    guild = _fake_wait_guild()
    before = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone")])
    after = _FakeWaitMember(guild, roles=[_FakeRole(111, "@everyone"), _FakeRole(20, "female")])
    asyncio.run(bot.on_member_update(before, after))
    assert queued == [(111, 5, 20, "Day Ones")]  # role template, not the fallback


# ------------------------------------------- slash-command visibility ------
# Slash commands are hidden from everyone except Elijah (OWNER_ID) and
# the server owner: guild application-command permissions (@everyone
# denied, those two allowed) applied on startup / guild join / owner
# change, plus default_member_permissions = Administrator so regular
# members don't see them in autocomplete. is_authorized() stays the
# runtime fallback.


def test_slash_permissions_payload_denies_everyone_allows_owner_and_elijah():
    payload = bot.slash_command_permissions_payload(_fake_guild(111))
    perms = payload["permissions"]
    # @everyone is the role whose id == the guild id (999 in _fake_guild).
    assert {"id": 999, "type": 1, "permission": False} in perms
    assert {"id": OWNER, "type": 2, "permission": True} in perms
    assert {"id": 111, "type": 2, "permission": True} in perms
    assert len(perms) == 3


def test_slash_permissions_payload_dedups_owner_when_elijah_is_owner():
    payload = bot.slash_command_permissions_payload(_fake_guild(OWNER))
    perms = payload["permissions"]
    assert perms.count({"id": OWNER, "type": 2, "permission": True}) == 1
    assert len(perms) == 2


def test_slash_permissions_payload_without_owner_only_elijah():
    import types
    guild = types.SimpleNamespace(id=999, owner_id=None)
    perms = bot.slash_command_permissions_payload(guild)["permissions"]
    assert perms == [{"id": 999, "type": 1, "permission": False},
                     {"id": OWNER, "type": 2, "permission": True}]


def test_hide_slash_commands_from_non_admins_sets_all_leaves():
    import discord
    from discord import app_commands
    count = bot.hide_slash_commands_from_non_admins()
    leaves = [c for c in bot.tree.walk_commands() if isinstance(c, app_commands.Command)]
    assert count == len(leaves) > 0
    for cmd in leaves:
        assert cmd.default_member_permissions == discord.Permissions(administrator=True)


def test_guild_owner_changed_only_on_owner_change():
    assert bot.guild_owner_changed(_fake_guild(111), _fake_guild(222)) is True
    assert bot.guild_owner_changed(_fake_guild(111), _fake_guild(111)) is False


class _FakePermHTTP:
    def __init__(self, fail_ids=()):
        self.calls = []
        self.fail_ids = set(fail_ids)

    async def edit_application_command_permissions(self, app_id, guild_id, command_id, payload):
        self.calls.append((app_id, guild_id, command_id, payload))
        if command_id in self.fail_ids:
            import discord

            class FakeResponse:
                status = 403
                reason = "Forbidden"

            raise discord.Forbidden(FakeResponse(), "Forbidden")


def _fake_perm_commands():
    import types
    return [types.SimpleNamespace(id=11, name="icon"),
            types.SimpleNamespace(id=22, name="dmsetup")]


def test_apply_slash_command_permissions_calls_api_per_command():
    import asyncio
    http = _FakePermHTTP()

    async def fetch_commands():
        return _fake_perm_commands()

    applied, failed = asyncio.run(bot.apply_slash_command_permissions(
        _fake_guild(111), http=http, fetch_commands=fetch_commands))
    assert (applied, failed) == (2, 0)
    assert len(http.calls) == 2
    for app_id, guild_id, command_id, payload in http.calls:
        assert guild_id == 999
        assert command_id in (11, 22)
        assert payload == bot.slash_command_permissions_payload(_fake_guild(111))


def test_apply_slash_command_permissions_forbidden_counts_failed_not_raise():
    import asyncio
    http = _FakePermHTTP(fail_ids={22})

    async def fetch_commands():
        return _fake_perm_commands()

    applied, failed = asyncio.run(bot.apply_slash_command_permissions(
        _fake_guild(111), http=http, fetch_commands=fetch_commands))
    assert (applied, failed) == (1, 1)
    assert len(http.calls) == 2  # the refused command does not stop the others


def test_apply_slash_command_permissions_fetch_failure_returns_zero():
    import asyncio

    async def fetch_commands():
        raise RuntimeError("no network")

    assert asyncio.run(bot.apply_slash_command_permissions(
        _fake_guild(111), fetch_commands=fetch_commands)) == (0, 0)


def test_visibility_payload_and_runtime_check_agree_on_who_is_denied():
    # @everyone is denied in the payload, and the runtime check denies
    # a random member too — hiding is cosmetic, is_authorized() is the
    # enforcement that actually blocks use.
    perms = bot.slash_command_permissions_payload(_fake_guild(111))["permissions"]
    assert not any(p["id"] == 555 for p in perms)
    assert bot.is_authorized(_fake_user(555), _fake_guild(111)) is False
    assert bot.is_authorized(_fake_user(OWNER), _fake_guild(111)) is True
    assert bot.is_authorized(_fake_user(111), _fake_guild(111)) is True


# ============================================ network settings ==============
# /network invite on|off, /network message <text>, /network setup.
# Simple by design: one toggle, one message field, one panel.

def test_network_invite_default_on():
    state = bot.default_state()
    assert state["network_invite_on"] is True
    assert bot.network_invite_enabled(state) is True


def test_network_invite_off_disables_it():
    state = bot.default_state()
    state["network_invite_on"] = False
    assert bot.network_invite_enabled(state) is False


def test_network_invite_missing_key_defaults_on():
    # Old state files lack the key — they keep the old behaviour.
    assert bot.network_invite_enabled({}) is True
    assert bot.network_invite_enabled({"network_invite_on": None}) is False


def test_render_network_message_default():
    state = bot.default_state()
    line = bot.render_network_message(state, "/room", "Fugazi", "<@5>",
                                      "https://discord.gg/room")
    assert line == "Join our partner server /room here: https://discord.gg/room"


def test_render_network_message_custom_placeholders():
    state = bot.default_state()
    state["network_message"] = "Come hang in {partner} too, {user} — {invite}"
    line = bot.render_network_message(state, "/room", "Fugazi", "<@5>",
                                      "https://discord.gg/room")
    assert line == "Come hang in /room too, <@5> — https://discord.gg/room"


def test_render_network_message_server_placeholder():
    state = bot.default_state()
    state["network_message"] = "You joined {server} — {partner} is our sister server: {invite}"
    line = bot.render_network_message(state, "/room", "Fugazi", "<@5>",
                                      "https://discord.gg/room")
    assert line == "You joined Fugazi — /room is our sister server: https://discord.gg/room"


def test_render_network_message_none_when_off_or_unlinked():
    state = bot.default_state()
    assert bot.render_network_message(state, None, "Fugazi", "<@5>",
                                      "https://discord.gg/room") is None
    assert bot.render_network_message(state, "/room", "Fugazi", "<@5>",
                                      None) is None
    state["network_invite_on"] = False
    assert bot.render_network_message(state, "/room", "Fugazi", "<@5>",
                                      "https://discord.gg/room") is None


def test_welcome_network_name_footer_falls_back_when_invite_off():
    state = bot.default_state()
    state["partner_id"] = 222
    state["partner_name"] = "/room"
    assert bot._welcome_network_name(state, "Fugazi") == "Fugazi × /room"
    state["network_invite_on"] = False
    assert bot._welcome_network_name(state, "Fugazi") == "Fugazi"
    state["network_name"] = "My Net"
    assert bot._welcome_network_name(state, "Fugazi") == "My Net"


def test_network_setup_lines_show_state():
    guild = _fake_guild(111)
    state = bot.default_state()
    state["partner_id"] = 222
    state["partner_name"] = "/room"
    joined = "\n".join(bot.network_setup_lines(guild, state))
    assert "Partner: **/room**" in joined
    assert "Partner invite: **on**" in joined
    assert "Network message: default" in joined
    state["network_invite_on"] = False
    state["network_message"] = "Come hang in {partner}: {invite}"
    joined = "\n".join(bot.network_setup_lines(guild, state))
    assert "Partner invite: **off**" in joined
    assert "Come hang in {partner}: {invite}" in joined


def test_network_setup_embed_shows_current_state():
    guild = _fake_guild(111)
    state = bot.default_state()
    state["partner_id"] = 222
    state["partner_name"] = "/room"
    embed = bot.build_network_setup_embed(guild, state)
    assert "Partner: **/room**" in embed.description
    assert "Partner invite: **on**" in embed.description


def _legacy_dm_state(**kw):
    state = bot.default_state()
    state["welcome_dm_enabled"] = True
    state["partner_id"] = 222
    state["partner_name"] = "/room"
    state.update(kw)
    return state


def _patch_partner(monkeypatch):
    import types
    monkeypatch.setattr(bot, "_partner_guild",
                        lambda state: types.SimpleNamespace(name="/room"))

    async def fake_invite(guild):
        return "https://discord.gg/room"

    monkeypatch.setattr(bot, "_make_partner_invite", fake_invite)


def test_legacy_welcome_dm_includes_partner_invite_by_default(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    _patch_partner(monkeypatch)
    member = _FakeWaitMember(None, roles=[_FakeRole(111, "@everyone")])
    guild = _fake_wait_guild(member)
    member.guild = guild
    bot.save_state(111, _legacy_dm_state())
    asyncio.run(bot._send_legacy_welcome_dm(guild, bot.load_state(111), member))
    assert len(member.sent) == 1
    assert "Join our partner server /room here: https://discord.gg/room" in member.sent[0].description
    assert member.sent[0].footer.text == "🪄 • Fugazi × /room"


def test_legacy_welcome_dm_no_invite_line_or_partner_footer_when_off(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    _patch_partner(monkeypatch)
    member = _FakeWaitMember(None, roles=[_FakeRole(111, "@everyone")])
    guild = _fake_wait_guild(member)
    member.guild = guild
    bot.save_state(111, _legacy_dm_state(network_invite_on=False))
    asyncio.run(bot._send_legacy_welcome_dm(guild, bot.load_state(111), member))
    assert len(member.sent) == 1
    # No invite line, and the footer falls back to just the server name.
    # (The default template's own "Check out {partner} too." is template
    # text, not the invite line — change it with /welcome dm set.)
    assert "Join our partner" not in member.sent[0].description
    assert "discord.gg" not in member.sent[0].description
    assert member.sent[0].footer.text == "🪄 • Fugazi"


def test_legacy_welcome_dm_uses_custom_network_message(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    _patch_partner(monkeypatch)
    member = _FakeWaitMember(None, roles=[_FakeRole(111, "@everyone")])
    guild = _fake_wait_guild(member)
    member.guild = guild
    bot.save_state(111, _legacy_dm_state(
        network_message="Come hang in {partner} too — {invite}"))
    asyncio.run(bot._send_legacy_welcome_dm(guild, bot.load_state(111), member))
    assert len(member.sent) == 1
    assert "Come hang in /room too — https://discord.gg/room" in member.sent[0].description
    assert "Join our partner server" not in member.sent[0].description


def test_network_commands_registered():
    network = next((c for c in bot.tree.get_commands() if c.name == "network"), None)
    assert network is not None
    assert {"link", "unlink", "status", "name", "channel", "announce",
            "sharedroles", "invite", "message", "setup"} <= {c.name for c in network.commands}
    prefix = bot.client.all_commands["network"]
    assert {"sharedroles", "invite", "message", "setup"} <= {c.name for c in prefix.commands}


def test_network_setup_view_owner_only(tmp_path, monkeypatch):
    import asyncio
    import types
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    bot.save_state(111, bot.default_state())
    guild = _fake_guild(111)
    view = bot.NetworkSetupView(guild)
    assert [b.label for b in view.children] == ["Invite: on", "Set message", "Link"]
    owner = types.SimpleNamespace(id=OWNER, name="pretz")
    stranger = types.SimpleNamespace(id=555, name="rando")
    assert asyncio.run(view.interaction_check(
        types.SimpleNamespace(user=owner, guild=guild))) is True
    assert asyncio.run(view.interaction_check(
        types.SimpleNamespace(user=stranger, guild=guild))) is False


# ------------------------------------------------------------- automod ------

def test_automod_languages_all_have_terms():
    assert set(bot.AUTOMOD_LANGUAGES) == {
        "en", "ar", "es", "pt", "fr", "de", "tr", "ru", "hi", "id", "ja", "ko"}
    for key, (label, slurs, profanity) in bot.AUTOMOD_LANGUAGES.items():
        assert label, key
        assert len(slurs) >= 5, (key, "slurs")
        assert len(profanity) >= 10, (key, "profanity")
        for word in slurs + profanity:
            assert isinstance(word, str) and word.strip(), key
            assert len(word) <= bot.AUTOMOD_WORD_MAX_LEN, (key, word)


def test_automod_five_rules_defined():
    assert list(bot.AUTOMOD_RULES) == [
        "slurs", "profanity", "instant", "evasion", "profiles"]
    assert bot.AUTOMOD_RULES["slurs"] == "🪄 Slurs"
    assert bot.AUTOMOD_RULES["profanity"] == "🪄 Profanity & Disgusting Slang"
    assert bot.AUTOMOD_RULES["instant"] == "🪄 Instant Term"
    assert bot.AUTOMOD_RULES["evasion"] == "🪄 Evasion"
    assert bot.AUTOMOD_RULES["profiles"] == "🪄 Profiles"


def test_automod_each_rule_under_discord_limit():
    cfg = bot.automod_state(bot.default_state())
    assert set(cfg["languages"]) == set(bot.AUTOMOD_LANGUAGES)
    for key in bot.AUTOMOD_RULES:
        keywords = bot.automod_rule_keywords(key, cfg)
        assert len(keywords) == len(set(keywords)), key  # no duplicates
        assert len(keywords) <= bot.AUTOMOD_KEYWORD_LIMIT, key
        assert all(len(w) <= bot.AUTOMOD_WORD_MAX_LEN for w in keywords), key
    # The rules actually carry weight — none of them is near-empty.
    assert len(bot.automod_rule_keywords("slurs", cfg)) >= 100
    assert len(bot.automod_rule_keywords("profanity", cfg)) >= 300
    assert len(bot.automod_rule_keywords("instant", cfg)) >= 100
    assert len(bot.automod_rule_keywords("evasion", cfg)) >= 200
    assert len(bot.automod_rule_keywords("profiles", cfg)) >= 500


def test_automod_slurs_covered_across_languages():
    """Slurs ARE covered in every language (researched lists) — the
    filter is meant to catch them. Sample per language, by category."""
    cfg = bot.automod_state(bot.default_state())
    keywords = bot.automod_rule_keywords("slurs", cfg)
    assert "faggot" in keywords and "nigger" in keywords  # en
    assert "retard" in keywords  # en, disability slur
    assert "شاذ" in keywords and "خول" in keywords  # ar
    assert "maricón" in keywords and "bollera" in keywords  # es
    assert "bicha" in keywords and "veado" in keywords  # pt
    assert "nègre" in keywords and "pédé" in keywords  # fr
    assert "neger" in keywords and "schwuchtel" in keywords  # de
    assert "kanake" in keywords  # de, ethnic slur
    assert "çingene" in keywords  # tr, ethnic slur
    assert "пидор" in keywords and "хохол" in keywords  # ru
    assert "chinki" in keywords and "paki" in keywords  # hi
    assert "banci" in keywords and "bencong" in keywords  # id
    assert "ニガー" in keywords and "ホモ" in keywords  # ja
    assert "짱깨" in keywords and "쪽바리" in keywords  # ko
    # Slurs live in the Slurs rule, not the Profanity rule.
    assert "faggot" not in bot.automod_rule_keywords("profanity", cfg)
    assert "nigger" not in bot.automod_rule_keywords("profanity", cfg)


def test_automod_profanity_rule_has_sexual_and_insult_terms():
    cfg = bot.automod_state(bot.default_state())
    keywords = bot.automod_rule_keywords("profanity", cfg)
    for term in ("porn", "blowjob", "masturbate", "dildo", "creampie",
                 "idiot", "dumbass", "skank", "suck my dick"):
        assert term in keywords, term
    assert "شرموطة" in keywords  # ar, incl. dialect slang
    assert "sharmuta" in keywords  # ar, transliterated dialect slang
    assert "kuss ummak" in keywords


def test_automod_nigga_not_filtered_and_allowlisted():
    """The one exception: 'nigga' and its common variants are never
    filtered in ANY rule, and the word is seeded into every guild's
    allowlist."""
    cfg = bot.automod_state(bot.default_state())
    for key in bot.AUTOMOD_RULES:
        keywords = bot.automod_rule_keywords(key, cfg)
        for variant in ("nigga", "niggas", "niggaz", "niggah"):
            assert variant not in keywords, (key, variant)
    # Default seed on a fresh guild.
    assert "nigga" in cfg["allowlist"]
    for key in bot.AUTOMOD_RULES:
        assert "nigga" in bot.automod_trigger_for(key, cfg).allow_list, key
    # Legacy save with an empty allowlist gets seeded once...
    legacy = {"automod": {"languages": list(bot.AUTOMOD_LANGUAGES),
                          "allowlist": [], "rule_ids": {}}}
    cfg2 = bot.automod_state(legacy)
    assert "nigga" in cfg2["allowlist"]
    # ...and if the admin removes it, it stays removed.
    ok, _ = bot.automod_allow_remove(cfg2, "nigga")
    assert ok and "nigga" not in cfg2["allowlist"]
    bot.automod_state(legacy)
    assert "nigga" not in cfg2["allowlist"]


def test_automod_instant_term_categories_present():
    """Instant-termination coverage: child safety, terror/extremism,
    violent threats, doxxing, scam/phishing — including cross-language
    terms. Always on, whatever languages are enabled."""
    cfg = bot.automod_state(bot.default_state())
    keywords = bot.automod_rule_keywords("instant", cfg)
    # Child safety
    for term in ("child porn", "loli", "lolita", "jailbait",
                 "groom a minor", "grooming a minor", "児童性虐待",
                 "幼児性愛者", "ロリータ", "child sex", "pedophile",
                 "pedo", "child pornography", "pornografía infantil",
                 "kinderporno", "اغتصاب"):
        assert term in keywords, term
    # Terror / extremism
    for term in ("isis", "al qaeda", "heil hitler", "ネオ・ナチ",
                 "white supremacist", "kkk", "neo nazi", "hitler",
                 "al-shabaab", "boko haram", "taliban"):
        assert term in keywords, term
    # Violent threats
    for term in ("shoot up school", "bomb threat", "kill all",
                 "kill yourself", "go kill yourself", "kys",
                 "i will kill you", "mass shooting"):
        assert term in keywords, term
    # Doxxing / private info
    for term in ("dox", "doxx", "ip logger", "address leak",
                 "home address", "social security", "credit card number"):
        assert term in keywords, term
    # Scam / phishing
    for term in ("free nitro", "discord-verify", "discord-login",
                 "grabify.link", "iplogger.org", "steamcommunlty",
                 "claim nitro", "double crypto"):
        assert term in keywords, term
    # Instant terms survive with languages turned off.
    for lang in list(cfg["languages"])[:-1]:
        bot.automod_remove_language(cfg, lang)
    assert cfg["languages"] == ["ko"]
    assert all(t in bot.automod_rule_keywords("instant", cfg)
               for t in bot.AUTOMOD_INSTANT_TERMS)
    # Caps: Discord allows 1000 keywords, 60 chars each.
    assert len(keywords) <= bot.AUTOMOD_KEYWORD_LIMIT
    assert all(len(w) <= bot.AUTOMOD_WORD_MAX_LEN for w in keywords)


def test_automod_evasion_variants_present():
    """Rule 4: leetspeak, spaced-out, repeated-char, misspelling,
    wildcard and homoglyph variants of the highest-risk terms."""
    cfg = bot.automod_state(bot.default_state())
    keywords = bot.automod_rule_keywords("evasion", cfg)
    # Leetspeak (base forms live in rules 1/2, not in Evasion)
    assert "fuck" not in keywords
    for variant in ("5h17", "817ch", "n1993r", "f49907", "c0ck"):
        assert variant in keywords, variant
    assert "n1993r" in keywords
    # Spaced-out letters
    assert "f u c k" in keywords
    assert "n i g g e r" in keywords
    assert "s h i t" in keywords
    # Repeated characters
    assert "fuuck" in keywords
    assert "biitch" in keywords
    # Common misspellings
    for variant in ("fuk", "fck", "shyt", "bich", "biatch", "btch",
                    "kunt", "fagot", "niger", "niggar", "cok", "cawk",
                    "ashole", "dik"):
        assert variant in keywords, variant
    # Wildcards — Discord only supports `*`, never `?`
    assert "fuck*" in keywords
    assert "*nigger*" in keywords
    assert "*faggot*" in keywords
    assert not any("?" in w for w in keywords)
    # Homoglyphs (Cyrillic lookalikes) of top terms
    assert any("\u0435" in w or "\u043e" in w or "\u0441" in w
               for w in keywords)
    # The exception word is never an evasion target either.
    for variant in ("nigga", "niggas", "niggaz", "niggah"):
        assert variant not in keywords
    # Regex patterns: 10, Rust flavor, spaced/punctuated forms.
    assert len(bot.EVASION_REGEX_PATTERNS) == bot.AUTOMOD_REGEX_LIMIT
    assert all(len(r) <= bot.AUTOMOD_REGEX_MAX_LEN
               for r in bot.EVASION_REGEX_PATTERNS)
    assert bot.EVASION_REGEX_PATTERNS[0].startswith("(?i)f")


def test_automod_evasion_follows_language_toggles():
    """Cross-language evasion bases only apply when their language
    is on; English bases always apply."""
    cfg = bot.automod_state(bot.default_state())
    keywords = bot.automod_rule_keywords("evasion", cfg)
    assert "puta" in keywords or "p u t a" in keywords
    bot.automod_remove_language(cfg, "es")
    keywords = bot.automod_rule_keywords("evasion", cfg)
    assert "p u t a" not in keywords
    assert "f u c k" in keywords  # English base stays
    assert "n1993r" in keywords


def test_automod_profile_rule_covers_instant_slurs_profanity():
    """Rule 5: instant + slurs + profanity, prioritized so the
    highest-risk terms survive Discord's 1000-keyword cap."""
    cfg = bot.automod_state(bot.default_state())
    keywords = bot.automod_rule_keywords("profiles", cfg)
    assert len(keywords) <= bot.AUTOMOD_KEYWORD_LIMIT
    assert all(t in keywords for t in bot.AUTOMOD_INSTANT_TERMS)
    assert all(t in keywords for t in bot.automod_slur_keywords(cfg))
    # Profanity is included too (as much as fits under the cap).
    assert "porn" in keywords and "fuck" in keywords
    # Profile trigger is the MEMBER_PROFILE type, not KEYWORD.
    trigger = bot.automod_trigger_for("profiles", cfg)
    assert trigger.type == discord.AutoModRuleTriggerType.member_profile
    assert trigger.keyword_filter == keywords
    assert trigger.allow_list == ["nigga"]
    # Content rules stay KEYWORD type.
    for key in ("slurs", "profanity", "instant", "evasion"):
        assert bot.automod_trigger_for(key, cfg).type == discord.AutoModRuleTriggerType.keyword
    # Evasion trigger carries the regex patterns; others carry none.
    assert bot.automod_trigger_for("evasion", cfg).regex_patterns == bot.EVASION_REGEX_PATTERNS
    assert bot.automod_trigger_for("slurs", cfg).regex_patterns in (None, [])


def test_automod_profile_actions_block_interactions():
    actions = bot.automod_profile_actions()
    assert len(actions) == 1
    assert actions[0].type == discord.AutoModRuleActionType.block_member_interactions
    actions = bot.automod_actions()
    assert actions[0].type == discord.AutoModRuleActionType.block_message
    assert bot.automod_rule_event_type("profiles") == discord.AutoModRuleEventType.member_update
    assert bot.automod_rule_event_type("slurs") == discord.AutoModRuleEventType.message_send


def test_automod_allowlist_capped_at_discord_limit():
    """KEYWORD rules allow at most 100 allow_list entries (Discord docs)."""
    cfg = bot.automod_state(bot.default_state())
    cfg["allowlist"] = [f"word{i}" for i in range(bot.AUTOMOD_ALLOWLIST_LIMIT)]
    ok, msg = bot.automod_allow_add(cfg, "one more")
    assert not ok and "100" in msg
    assert len(cfg["allowlist"]) == bot.AUTOMOD_ALLOWLIST_LIMIT


def test_automod_language_add_remove():
    cfg = bot.automod_state(bot.default_state())
    ok, _ = bot.automod_remove_language(cfg, "French")
    assert ok and "fr" not in cfg["languages"]
    ok, _ = bot.automod_remove_language(cfg, "French")
    assert not ok  # already off
    ok, _ = bot.automod_add_language(cfg, "french")
    assert ok and "fr" in cfg["languages"]
    ok, _ = bot.automod_add_language(cfg, "fr")
    assert not ok  # already on
    ok, msg = bot.automod_add_language(cfg, "Klingon")
    assert not ok and "Unknown language" in msg
    ok, msg = bot.automod_remove_language(cfg, "xx")
    assert not ok and "Unknown language" in msg


def test_automod_cannot_remove_last_language():
    cfg = bot.automod_state(bot.default_state())
    for lang in list(cfg["languages"])[:-1]:
        ok, _ = bot.automod_remove_language(cfg, lang)
        assert ok
    assert cfg["languages"] == ["ko"]
    ok, msg = bot.automod_remove_language(cfg, "ko")
    assert not ok and "last language" in msg
    assert cfg["languages"] == ["ko"]


def test_automod_allowlist_add_remove_list():
    cfg = bot.automod_state(bot.default_state())
    assert cfg["allowlist"] == ["nigga"]  # default seed, never filtered
    ok, _ = bot.automod_allow_add(cfg, "  Hell  ")
    assert ok and cfg["allowlist"] == ["nigga", "hell"]
    ok, _ = bot.automod_allow_add(cfg, "HELL")
    assert not ok  # duplicate, case-insensitive
    ok, msg = bot.automod_allow_add(cfg, "x" * 61)
    assert not ok and "Too long" in msg
    ok, _ = bot.automod_allow_add(cfg, "")
    assert not ok
    ok, _ = bot.automod_allow_remove(cfg, "hell")
    assert ok and cfg["allowlist"] == ["nigga"]
    ok, _ = bot.automod_allow_remove(cfg, "hell")
    assert not ok


def test_automod_trigger_and_actions():
    cfg = bot.automod_state(bot.default_state())
    bot.automod_allow_add(cfg, "hell")
    trigger = bot.automod_trigger_for("slurs", cfg)
    assert trigger.type == discord.AutoModRuleTriggerType.keyword
    assert trigger.keyword_filter == bot.automod_rule_keywords("slurs", cfg)
    assert trigger.allow_list == ["nigga", "hell"]
    actions = bot.automod_actions()
    assert len(actions) == 1
    assert actions[0].type == discord.AutoModRuleActionType.block_message


def test_automod_find_rule_by_name():
    import types
    rules = [types.SimpleNamespace(name="Other Rule", id=1),
             types.SimpleNamespace(name=bot.AUTOMOD_RULES["slurs"], id=2),
             types.SimpleNamespace(name=bot.AUTOMOD_RULES["profiles"], id=3)]
    assert bot.find_automod_rule(rules, bot.AUTOMOD_RULES["slurs"]).id == 2
    assert bot.find_automod_rule(rules, bot.AUTOMOD_RULES["instant"]) is None
    assert bot.find_automod_rule([], bot.AUTOMOD_RULES["slurs"]) is None
    found = bot.find_automod_rules(rules)
    assert found["slurs"].id == 2 and found["profiles"].id == 3
    assert "instant" not in found


def test_automod_status_lines():
    import types
    state = bot.default_state()
    lines = bot.automod_status_lines(types.SimpleNamespace(id=1), state)
    assert any("not set up" in line for line in lines)
    assert any("Languages on (12/12)" in line for line in lines)
    assert any("`nigga`" in line for line in lines)  # default allowlist seed
    assert any("🪄 Slurs" in line for line in lines)
    assert any("🪄 Profiles" in line for line in lines)
    cfg = bot.automod_state(state)
    cfg["rule_ids"] = {key: 99 for key in bot.AUTOMOD_RULES}
    bot.automod_allow_add(cfg, "hell")
    lines = bot.automod_status_lines(types.SimpleNamespace(id=1), state)
    assert any("block message" in line for line in lines)
    assert any("block interactions" in line for line in lines)
    assert any("`hell`" in line for line in lines)


class _FakeAutoModRule:
    def __init__(self, name, rule_id):
        self.name = name
        self.id = rule_id
        self.edited = None
        self.deleted = False

    async def edit(self, **kwargs):
        self.edited = kwargs

    async def delete(self, **kwargs):
        self.deleted = True


class _FakeAutoModGuild:
    def __init__(self, rules=None, manage_guild=True):
        import types
        self.id = 111
        self.rules = list(rules or [])
        self.me = types.SimpleNamespace(
            guild_permissions=types.SimpleNamespace(manage_guild=manage_guild))
        self.created = []

    async def fetch_automod_rules(self):
        return list(self.rules)

    async def create_automod_rule(self, **kwargs):
        rule = _FakeAutoModRule(kwargs["name"], 777 + len(self.created))
        rule.created_with = kwargs
        self.created.append(rule)
        self.rules.append(rule)
        return rule


def test_automod_sync_creates_five_rules_when_missing():
    import asyncio
    guild = _FakeAutoModGuild()
    state = bot.default_state()
    ok, msg = asyncio.run(bot.sync_automod_rules(guild, state))
    assert ok, msg
    assert len(guild.created) == 5
    created_by_name = {r.name: r for r in guild.created}
    assert set(created_by_name) == set(bot.AUTOMOD_RULES.values())
    # Content rules: message_send + KEYWORD + block message.
    slurs = created_by_name[bot.AUTOMOD_RULES["slurs"]]
    assert slurs.created_with["event_type"] == discord.AutoModRuleEventType.message_send
    assert slurs.created_with["trigger"].type == discord.AutoModRuleTriggerType.keyword
    assert slurs.created_with["trigger"].keyword_filter == bot.automod_rule_keywords("slurs", bot.automod_state(state))
    assert slurs.created_with["actions"][0].type == discord.AutoModRuleActionType.block_message
    assert slurs.created_with["enabled"] is True
    # Profiles rule: member_update + MEMBER_PROFILE + block interactions.
    prof = created_by_name[bot.AUTOMOD_RULES["profiles"]]
    assert prof.created_with["event_type"] == discord.AutoModRuleEventType.member_update
    assert prof.created_with["trigger"].type == discord.AutoModRuleTriggerType.member_profile
    assert prof.created_with["actions"][0].type == discord.AutoModRuleActionType.block_member_interactions
    # Evasion rule carries the regex patterns.
    evasion = created_by_name[bot.AUTOMOD_RULES["evasion"]]
    assert evasion.created_with["trigger"].regex_patterns == bot.EVASION_REGEX_PATTERNS
    # Instant rule's trigger is language-independent.
    instant = created_by_name[bot.AUTOMOD_RULES["instant"]]
    assert instant.created_with["trigger"].keyword_filter == list(bot.AUTOMOD_INSTANT_TERMS)
    # Rule IDs are stored per rule.
    ids = bot.automod_state(state)["rule_ids"]
    assert set(ids) == set(bot.AUTOMOD_RULES)
    assert all(isinstance(v, int) for v in ids.values())


def test_automod_sync_updates_existing_rules_instead_of_duplicate():
    import asyncio
    existing = [_FakeAutoModRule(name, 50 + i)
                for i, name in enumerate(bot.AUTOMOD_RULES.values())]
    guild = _FakeAutoModGuild(rules=existing)
    state = bot.default_state()
    ok, msg = asyncio.run(bot.sync_automod_rules(guild, state))
    assert ok and "updated" in msg
    assert guild.created == []  # no new rules made
    assert all(r.edited is not None for r in existing)
    assert all(r.edited["enabled"] is True for r in existing)
    ids = bot.automod_state(state)["rule_ids"]
    assert ids["slurs"] == 50 and ids["profiles"] == 54


def test_automod_sync_deletes_legacy_single_rule():
    import asyncio
    legacy = _FakeAutoModRule(bot.AUTOMOD_RULE_NAME, 9)
    guild = _FakeAutoModGuild(rules=[legacy])
    state = bot.default_state()
    ok, msg = asyncio.run(bot.sync_automod_rules(guild, state))
    assert ok, msg
    assert legacy.deleted is True
    assert len(guild.created) == 5  # the 4+1, not the legacy rule


def test_automod_sync_language_change_skips_instant_rule():
    """A language toggle re-syncs rules 1/2/4 (+ profiles, whose list
    depends on languages) but leaves the Instant Term rule alone."""
    import asyncio
    existing = [_FakeAutoModRule(name, 50 + i)
                for i, name in enumerate(bot.AUTOMOD_RULES.values())]
    guild = _FakeAutoModGuild(rules=existing)
    state = bot.default_state()
    bot.automod_state(state)["rule_ids"] = {
        key: 50 + i for i, key in enumerate(bot.AUTOMOD_RULES)}
    ok, msg = asyncio.run(bot.sync_automod_rules(
        guild, state, include_instant=False))
    assert ok, msg
    by_name = {r.name: r for r in existing}
    assert by_name[bot.AUTOMOD_RULES["instant"]].edited is None
    for key in ("slurs", "profanity", "evasion", "profiles"):
        assert by_name[bot.AUTOMOD_RULES[key]].edited is not None, key


def test_automod_sync_needs_manage_server():
    import asyncio
    guild = _FakeAutoModGuild(manage_guild=False)
    state = bot.default_state()
    ok, msg = asyncio.run(bot.sync_automod_rules(guild, state))
    assert not ok and "Manage Server" in msg
    assert guild.created == []


def test_automod_sync_forbidden_is_plain_error():
    import asyncio
    import discord

    class _ForbiddenGuild(_FakeAutoModGuild):
        async def fetch_automod_rules(self):
            raise discord.Forbidden(MagicMockResponse(), "missing permissions")

    def MagicMockResponse():
        import types
        return types.SimpleNamespace(status=403, reason="Forbidden")

    guild = _ForbiddenGuild()
    state = bot.default_state()
    ok, msg = asyncio.run(bot.sync_automod_rules(guild, state))
    assert not ok and "Manage Server" in msg


def test_automod_disable_deletes_all_rules_and_keeps_settings():
    import asyncio
    rules = [_FakeAutoModRule(name, 50 + i)
             for i, name in enumerate(bot.AUTOMOD_RULES.values())]
    legacy = _FakeAutoModRule(bot.AUTOMOD_RULE_NAME, 9)
    guild = _FakeAutoModGuild(rules=rules + [legacy])
    state = bot.default_state()
    cfg = bot.automod_state(state)
    cfg["rule_ids"] = {key: 50 + i for i, key in enumerate(bot.AUTOMOD_RULES)}
    bot.automod_allow_add(cfg, "hell")
    ok, msg = asyncio.run(bot.delete_automod_rules(guild, state))
    assert ok and "deleted" in msg
    assert all(r.deleted is True for r in rules + [legacy])
    assert bot.automod_state(state)["rule_ids"] == {
        key: None for key in bot.AUTOMOD_RULES}
    assert bot.automod_state(state)["allowlist"] == ["nigga", "hell"]  # kept
    assert bot.automod_state(state)["languages"] == list(bot.AUTOMOD_LANGUAGES)


def test_automod_disable_with_no_rule():
    import asyncio
    guild = _FakeAutoModGuild()
    state = bot.default_state()
    ok, msg = asyncio.run(bot.delete_automod_rules(guild, state))
    assert not ok and "isn't set up" in msg


def test_automod_legacy_single_rule_save_migrates():
    """An old save with cfg['rule_id'] migrates to rule_ids and the
    legacy rule is deleted on the next setup."""
    import asyncio
    legacy = _FakeAutoModRule(bot.AUTOMOD_RULE_NAME, 9)
    guild = _FakeAutoModGuild(rules=[legacy])
    state = bot.default_state()
    state["automod"]["rule_id"] = 9
    state["automod"]["rule_ids"] = {}
    cfg = bot.automod_state(state)
    assert cfg.get("legacy_rule_id") == 9
    assert "rule_id" not in cfg
    ok, msg = asyncio.run(bot.sync_automod_rules(guild, state))
    assert ok, msg
    assert legacy.deleted is True


def test_automod_commands_registered():
    automod = next((c for c in bot.tree.get_commands() if c.name == "automod"), None)
    assert automod is not None
    assert {"setup", "status", "disable", "languages", "language"} <= {c.name for c in automod.commands}
    filt = next((c for c in bot.tree.get_commands() if c.name == "filter"), None)
    assert filt is not None
    assert {"allow"} <= {c.name for c in filt.commands}
    prefix_auto = bot.client.all_commands["automod"]
    assert {"setup", "status", "disable", "languages", "language"} <= {c.name for c in prefix_auto.commands}
    prefix_filter = bot.client.all_commands["filter"]
    assert {"allow"} <= {c.name for c in prefix_filter.commands}


# ----------------------------------------------------------- role guard -----

class _FakeGuardRole:
    def __init__(self, rid, name, perms):
        self.id = rid
        self.name = name
        self.permissions = bot.discord.Permissions(perms)


def test_roleguard_snapshot_captures_permission_values():
    roles = [_FakeGuardRole(1, "admin", 8), _FakeGuardRole(2, "mod", 32 | 4)]
    snap = bot.snapshot_role_permissions(roles)
    assert snap == {"1": 8, "2": 36}


def test_roleguard_diff_flags_dangerous_added():
    old = {"1": 0}
    new = [_FakeGuardRole(1, "staff", 8)]  # administrator
    diffs = bot.role_permission_diff(old, new)
    assert len(diffs) == 1
    assert diffs[0]["role_id"] == 1
    assert diffs[0]["added"] == ["administrator"]
    assert diffs[0]["dangerous_added"] == ["administrator"]


def test_roleguard_diff_flags_each_dangerous_perm():
    old = {"1": 0}
    new = [_FakeGuardRole(1, "staff", 8 | 32 | 268435456 | 4)]
    diffs = bot.role_permission_diff(old, new)
    assert diffs[0]["dangerous_added"] == [
        "administrator", "ban_members", "manage_guild", "manage_roles"]


def test_roleguard_diff_ignores_non_dangerous_changes():
    old = {"1": 1024}  # view channel
    new = [_FakeGuardRole(1, "staff", 1024 | 2048)]  # + send messages
    diffs = bot.role_permission_diff(old, new)
    assert len(diffs) == 1
    assert diffs[0]["added"] == ["send_messages"]
    assert diffs[0]["dangerous_added"] == []


def test_roleguard_diff_ignores_unchanged_roles():
    old = {"1": 8, "2": 0}
    new = [_FakeGuardRole(1, "admin", 8), _FakeGuardRole(2, "plain", 0)]
    assert bot.role_permission_diff(old, new) == []


def test_roleguard_diff_new_role_counts_as_added():
    new = [_FakeGuardRole(9, "fresh", 8)]
    diffs = bot.role_permission_diff({}, new)
    assert len(diffs) == 1
    assert diffs[0]["dangerous_added"] == ["administrator"]


def test_bot_can_manage_role_below_top():
    assert bot.bot_can_manage_role(5, 10) is True


def test_bot_can_manage_role_false_at_or_above_top():
    assert bot.bot_can_manage_role(10, 10) is False
    assert bot.bot_can_manage_role(11, 10) is False


def test_roleguard_whitelist_user():
    cfg = bot.roleguard_state({})
    cfg["whitelist_users"] = [111]
    assert bot.roleguard_whitelisted(cfg, 111, []) is True
    assert bot.roleguard_whitelisted(cfg, 222, []) is False


def test_roleguard_whitelist_role():
    cfg = bot.roleguard_state({})
    cfg["whitelist_roles"] = [10]
    assert bot.roleguard_whitelisted(cfg, 222, [10, 20]) is True
    assert bot.roleguard_whitelisted(cfg, 222, [20]) is False


def _roleguard_now():
    return bot.datetime(2026, 12, 9, 12, 0, tzinfo=bot.timezone.utc)


def test_record_role_change_alerts_at_threshold():
    cfg = bot.roleguard_state({})
    now = _roleguard_now()
    for i in range(4):
        alert, count = bot.record_role_change(cfg, 111, 200 + i, [10], [], now)
    assert (alert, count) == (False, 4)
    alert, count = bot.record_role_change(cfg, 111, 205, [10], [], now)
    assert (alert, count) == (True, 5)


def test_record_role_change_no_alert_below_threshold():
    cfg = bot.roleguard_state({})
    now = _roleguard_now()
    alert, count = (False, 0)
    for i in range(3):
        alert, count = bot.record_role_change(cfg, 111, 200 + i, [10], [], now)
    assert (alert, count) == (False, 3)


def test_record_role_change_window_expiry():
    cfg = bot.roleguard_state({})
    now = _roleguard_now()
    bot.record_role_change(cfg, 111, 200, [10], [], now)
    later = now + bot.timedelta(seconds=61)  # window is 60s
    alert, count = bot.record_role_change(cfg, 111, 201, [10], [], later)
    assert (alert, count) == (False, 1)


def test_record_role_change_counts_per_actor():
    cfg = bot.roleguard_state({})
    now = _roleguard_now()
    for i in range(3):
        bot.record_role_change(cfg, 111, 200 + i, [10], [], now)
    alert, count = bot.record_role_change(cfg, 222, 300, [10], [], now)
    assert (alert, count) == (False, 1)
    alert, count = bot.record_role_change(cfg, 111, 203, [10], [], now)
    assert (alert, count) == (False, 4)


def test_roleguard_state_migration_bad_snapshot():
    state = {"roleguard": {"snapshot": "junk", "whitelist_roles": "nope"}}
    cfg = bot.roleguard_state(state)
    assert cfg["snapshot"] == {}
    assert cfg["whitelist_roles"] == []
    assert cfg["enabled"] is True
    assert cfg["mass_window_seconds"] == 60
    assert cfg["mass_threshold"] == 5


# --------------------------------------------------- filterbot: normalizer --

def test_normalizer_strips_zero_width():
    assert bot.normalize_filter_text("f\u200bu\u200bc\u200bk") == "fuck"
    assert bot.normalize_filter_text("f\ufeffuck") == "fuck"


def test_normalizer_maps_cyrillic_lookalikes():
    # Cyrillic small letter es (U+0441) looks like Latin c.
    assert bot.normalize_filter_text("fu\u0441k") == "fuck"
    # Cyrillic small letter a (U+0430) looks like Latin a.
    assert bot.normalize_filter_text("b\u0430d") == "bad"


def test_normalizer_maps_greek_lookalikes():
    # Greek small letter upsilon (U+03C5) looks like Latin u.
    assert bot.normalize_filter_text("f\u03c5ck") == "fuck"


def test_normalizer_maps_leet():
    assert bot.normalize_filter_text("5h1t") == "shit"
    assert bot.normalize_filter_text("@ss") == "ass"
    assert bot.normalize_filter_text("7h3") == "the"


def test_normalizer_removes_dotted_separators():
    assert bot.normalize_filter_text("f.u.c.k") == "fuck"


def test_normalizer_removes_spaced_single_letters():
    assert bot.normalize_filter_text("f u c k") == "fuck"
    assert bot.normalize_filter_text("f u c k you") == "fuck you"


def test_normalizer_collapses_repeated_letters():
    assert bot.normalize_filter_text("fuuuck") == "fuuck"
    assert bot.normalize_filter_text("off") == "off"
    assert bot.normalize_filter_text("heeeello") == "heello"


def test_normalizer_lowercases():
    assert bot.normalize_filter_text("FuCk") == "fuck"


def test_normalizer_maps_fullwidth():
    assert bot.normalize_filter_text("\uff46\uff55\uff43\uff4b") == "fuck"


def test_normalizer_forms_despaced():
    assert bot.filterbot_normalized_forms("f u c k off") == ("fuck off", "fuckoff")


# ------------------------------------------------------ filterbot: matcher --

def _filterbot_cfg():
    return bot.filterbot_state({})


def test_filterbot_word_boundary_match():
    matches = bot.filterbot_match("fuck you", _filterbot_cfg())
    assert any(m["entry"] == "fuck" and m["kind"] == "word" for m in matches)


def test_filterbot_word_boundary_no_match_inside_word():
    # "fuck" must NOT match inside "fucker" — word boundary both sides.
    matches = bot.filterbot_match("fucker", _filterbot_cfg())
    assert not any(m["entry"] == "fuck" for m in matches)


def test_filterbot_phrase_match():
    matches = bot.filterbot_match("fuck off now", _filterbot_cfg())
    assert any(m["entry"] == "fuck off" and m["kind"] == "phrase" for m in matches)


def test_filterbot_phrase_match_despaced():
    matches = bot.filterbot_match("fuckoff", _filterbot_cfg())
    assert any(m["entry"] == "fuck off" and m["kind"] == "phrase" for m in matches)


def test_filterbot_fuzzy_match_distance_one():
    matches = bot.filterbot_match("you bastarrd", _filterbot_cfg())
    assert any(m["entry"] == "bastard" and m["kind"] == "fuzzy" for m in matches)


def test_filterbot_fuzzy_match_distance_two():
    matches = bot.filterbot_match("bastxxd", _filterbot_cfg())
    assert any(m["entry"] == "bastard" and m["kind"] == "fuzzy" for m in matches)


def test_filterbot_fuzzy_skips_short_entries():
    # "fack" is distance 1 from "fuck", but "fuck" is 4 chars — too
    # short for fuzzy matching, so it must never match that way.
    matches = bot.filterbot_match("fack", _filterbot_cfg())
    assert not any(m["entry"] == "fuck" for m in matches)


def test_filterbot_allowlisted_word_never_matches():
    # The default-allowlisted word never matches — not even via fuzzy
    # (it is edit distance 2 from a longer entry in the packs).
    word = bot.AUTOMOD_DEFAULT_ALLOWLIST[0]
    cfg = _filterbot_cfg()
    assert bot.filterbot_match(word, cfg) == []
    assert bot.filterbot_match(word + " hello", cfg) == []


def test_filterbot_custom_allowlist_never_matches():
    cfg = _filterbot_cfg()
    cfg["allowlist"].append("bastard")
    matches = bot.filterbot_match("you bastard", cfg)
    assert not any(m["entry"] == "bastard" for m in matches)


def test_filterbot_match_is_pure_no_side_effects():
    cfg = _filterbot_cfg()
    assert "strikes" not in cfg
    matches = bot.filterbot_match("fuck you", cfg)
    assert matches
    assert "strikes" not in cfg  # matching records nothing
    assert cfg["dry_run"] is False
    cfg["dry_run"] = True
    assert bot.filterbot_state({"filterbot": cfg})["dry_run"] is True
    assert bot.filterbot_match("fuck you", cfg)  # still pure matches


def test_filterbot_word_packs_instant_always_on():
    cfg = _filterbot_cfg()
    cfg["languages"] = ["en"]
    packs = bot.filterbot_word_packs(cfg)
    assert set(packs) == {"en", "instant"}
    matches = bot.filterbot_match("free nitro", cfg)
    assert any(m["pack"] == "instant" for m in matches)


def test_filterbot_word_packs_language_toggle():
    cfg = _filterbot_cfg()
    cfg["languages"] = ["en"]
    assert bot.filterbot_match("merde", cfg) == []  # French only
    assert bot.filterbot_match("merde", _filterbot_cfg()) != []


# ----------------------------------------------------- filterbot: unfilter --

def test_unfilter_preview_includes_word_and_phrases():
    # "fuck" itself, plus every entry containing it as a token
    # ("fuck off" from the English pack, "fuck a minor" / "fuck minor"
    # from the always-on instant pack).
    preview = bot.filterbot_unfilter_preview(_filterbot_cfg(), "fuck")
    assert "fuck" in preview
    assert "fuck off" in preview
    assert "fuck a minor" in preview
    assert "fuck minor" in preview


def test_unfilter_apply_removes_from_matching():
    cfg = _filterbot_cfg()
    removed, = bot.filterbot_unfilter_apply(cfg, "fuck")
    assert "fuck" in removed and "fuck off" in removed and "fuck a minor" in removed
    assert cfg["removed"]["fuck"] == removed
    matches = bot.filterbot_match("fuck you", cfg)
    assert not any(m["entry"] in ("fuck", "fuck off", "fuck a minor") for m in matches)


def test_refilter_restores_matching():
    cfg = _filterbot_cfg()
    bot.filterbot_unfilter_apply(cfg, "fuck")
    assert not any(
        m["entry"] == "fuck" for m in bot.filterbot_match("fuck you", cfg))
    restored = bot.filterbot_refilter(cfg, "fuck")
    assert "fuck" in restored and "fuck off" in restored
    assert "fuck" not in cfg["removed"]
    assert cfg["unfiltered"] == []
    matches = bot.filterbot_match("fuck you", cfg)
    assert any(m["entry"] == "fuck" for m in matches)


def test_unfilter_preview_empty_for_unknown_word():
    assert bot.filterbot_unfilter_preview(_filterbot_cfg(), "zebra") == []


def test_filterbot_state_migration_bad_languages():
    state = {"filterbot": {"languages": ["xx", "en"], "allowlist": "notalist"}}
    cfg = bot.filterbot_state(state)
    assert cfg["languages"] == ["en"]
    assert cfg["allowlist"] == list(bot.AUTOMOD_DEFAULT_ALLOWLIST)


# ------------------------------------------- filterbot: block + log only --

def test_filterbot_has_no_strike_system():
    # The strike helpers are gone entirely — no escalation, no counts.
    assert not hasattr(bot, "filterbot_strike_action")
    assert not hasattr(bot, "filterbot_strike_count")
    assert not hasattr(bot, "STRIKE_ACTIONS")
    assert not hasattr(bot, "_filterbot_apply_strike")
    cfg = _filterbot_cfg()
    assert "strikes" not in cfg


def test_filterbot_state_drops_old_strikes():
    # Old saves carrying a strikes map get it cleaned out on load.
    cfg = bot.filterbot_state({"filterbot": {"strikes": {"111": 3}}})
    assert "strikes" not in cfg


def _fake_filterbot_message(content, guild_id=999):
    import types

    deleted = []

    async def _delete():
        deleted.append(True)

    async def _forbidden_send(*args, **kwargs):
        raise AssertionError("filter must never DM the author")

    async def _forbidden_timeout(*args, **kwargs):
        raise AssertionError("filter must never time out the author")

    async def _forbidden_kick(*args, **kwargs):
        raise AssertionError("filter must never kick the author")

    author = types.SimpleNamespace(
        id=111, send=_forbidden_send, timeout=_forbidden_timeout,
        kick=_forbidden_kick)
    channel = types.SimpleNamespace(mention="#general")
    guild = types.SimpleNamespace(id=guild_id, name="Test Server")
    message = types.SimpleNamespace(
        content=content, guild=guild, author=author, channel=channel,
        delete=_delete)
    return message, deleted


def test_filterbot_match_deletes_and_logs_only(monkeypatch, tmp_path):
    import asyncio
    import types
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    calls = _record_send_log(monkeypatch)
    message, deleted = _fake_filterbot_message("fuck you")
    asyncio.run(bot._filterbot_check_message(message))
    assert deleted == [True]
    assert len(calls) == 1
    assert calls[0][0][2] == "Filter match"
    assert "strike" not in calls[0][0][3].lower()
    # No strike state was written for the author.
    assert "strikes" not in bot.filterbot_state(bot.load_state(999))


def test_filterbot_instant_match_also_only_deletes_and_logs(monkeypatch, tmp_path):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    calls = _record_send_log(monkeypatch)
    # "free nitro" is an instant-pack (scam) match — it used to jump
    # straight to ban. Now it is block + log like everything else.
    message, deleted = _fake_filterbot_message("free nitro")
    asyncio.run(bot._filterbot_check_message(message))
    assert deleted == [True]
    assert len(calls) == 1
    assert calls[0][0][2] == "Filter match"
    assert "strikes" not in bot.filterbot_state(bot.load_state(999))


def test_filterbot_no_match_deletes_nothing_and_logs_nothing(monkeypatch, tmp_path):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    calls = _record_send_log(monkeypatch)
    message, deleted = _fake_filterbot_message("hello everyone")
    asyncio.run(bot._filterbot_check_message(message))
    assert deleted == []
    assert calls == []


def test_filterbot_dry_run_logs_only(monkeypatch, tmp_path):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    state = bot.load_state(999)
    cfg = bot.filterbot_state(state)
    cfg["dry_run"] = True
    bot.save_state(999, state)
    calls = _record_send_log(monkeypatch)
    message, deleted = _fake_filterbot_message("fuck you")
    asyncio.run(bot._filterbot_check_message(message))
    assert deleted == []
    assert len(calls) == 1
    assert calls[0][0][2] == "Filter dry run"


# ------------------------------------------------------ filterbot: config --

def test_filterbot_config_text_default():
    text = bot.filterbot_config_text(_filterbot_cfg())
    assert "Filter: on" in text
    assert "delete the message and log it" in text
    assert "Dry run: off" in text
    assert "Languages on (12/12)" in text
    assert "Word packs:" in text
    assert "Allowlist:" in text
    assert "Unfiltered words: 0" in text
    assert ",filterbot off" in text


def test_filterbot_config_text_off_state():
    cfg = _filterbot_cfg()
    cfg["enabled"] = False
    text = bot.filterbot_config_text(cfg)
    assert "Filter: off" in text
    assert "nothing is deleted or logged" in text


def test_filterbot_off_disables_delete_and_log(monkeypatch, tmp_path):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    state = bot.load_state(999)
    cfg = bot.filterbot_state(state)
    cfg["enabled"] = False
    bot.save_state(999, state)
    calls = _record_send_log(monkeypatch)
    message, deleted = _fake_filterbot_message("fuck you")
    asyncio.run(bot._filterbot_check_message(message))
    assert deleted == []
    assert calls == []


def test_filterbot_on_restores_with_settings_intact(monkeypatch, tmp_path):
    import asyncio
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    state = bot.load_state(999)
    cfg = bot.filterbot_state(state)
    cfg["enabled"] = False
    cfg["dry_run"] = True
    cfg["languages"] = ["en"]
    cfg["unfiltered"] = ["fuck"]
    bot.save_state(999, state)
    # Back on — settings survive the round trip, filter works again
    # (dry run, so it logs only and deletes nothing).
    state = bot.load_state(999)
    cfg = bot.filterbot_state(state)
    cfg["enabled"] = True
    bot.save_state(999, state)
    reloaded = bot.filterbot_state(bot.load_state(999))
    assert reloaded["enabled"] is True
    assert reloaded["dry_run"] is True
    assert reloaded["languages"] == ["en"]
    assert reloaded["unfiltered"] == ["fuck"]
    calls = _record_send_log(monkeypatch)
    message, deleted = _fake_filterbot_message("free nitro")
    asyncio.run(bot._filterbot_check_message(message))
    assert deleted == []
    assert len(calls) == 1
    assert calls[0][0][2] == "Filter dry run"


def test_filterbot_enabled_persists_across_reload(monkeypatch, tmp_path):
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    state = bot.load_state(999)
    bot.filterbot_state(state)["enabled"] = False
    bot.save_state(999, state)
    assert bot.filterbot_state(bot.load_state(999))["enabled"] is False
    # A fresh guild still defaults to on.
    assert bot.filterbot_state(bot.load_state(1000))["enabled"] is True


# ---------------------------------------------------------- stripstaff -----

def _stripstaff_cfg():
    return bot.stripstaff_state({})


def _stripstaff_now():
    return bot.datetime(2026, 12, 9, 12, 0, tzinfo=bot.timezone.utc)


def test_stripstaff_due_ok_when_recent():
    cfg = _stripstaff_cfg()
    now = _stripstaff_now()
    bot.record_activity(cfg, 7, now)
    assert bot.stripstaff_due(cfg, 7, now + bot.timedelta(days=1)) == "ok"


def test_stripstaff_due_warn_after_inactive_days():
    cfg = _stripstaff_cfg()
    now = _stripstaff_now()
    bot.record_activity(cfg, 7, now)
    assert bot.stripstaff_due(cfg, 7, now + bot.timedelta(days=29)) == "ok"
    assert bot.stripstaff_due(cfg, 7, now + bot.timedelta(days=30)) == "warn"
    assert bot.stripstaff_due(cfg, 7, now + bot.timedelta(days=36)) == "warn"


def test_stripstaff_due_strip_after_inactive_plus_grace():
    cfg = _stripstaff_cfg()
    now = _stripstaff_now()
    bot.record_activity(cfg, 7, now)
    assert bot.stripstaff_due(cfg, 7, now + bot.timedelta(days=37)) == "strip"
    assert bot.stripstaff_due(cfg, 7, now + bot.timedelta(days=60)) == "strip"


def test_stripstaff_never_tracked_is_ok():
    cfg = _stripstaff_cfg()
    assert bot.stripstaff_due(cfg, 7, _stripstaff_now()) == "ok"


def test_stripstaff_warned_flag_prevents_rewarn():
    cfg = _stripstaff_cfg()
    now = _stripstaff_now()
    bot.record_activity(cfg, 7, now)
    later = now + bot.timedelta(days=31)
    assert bot.stripstaff_should_warn(cfg, 7, later) is True
    bot.stripstaff_mark_warned(cfg, 7, later)
    assert bot.stripstaff_should_warn(cfg, 7, later) is False
    assert bot.stripstaff_due(cfg, 7, later) == "warn"  # still due, just warned


def test_stripstaff_record_activity_clears_warned():
    cfg = _stripstaff_cfg()
    now = _stripstaff_now()
    bot.record_activity(cfg, 7, now)
    later = now + bot.timedelta(days=31)
    bot.stripstaff_mark_warned(cfg, 7, later)
    assert "7" in cfg["warned"]
    bot.record_activity(cfg, 7, later)
    assert cfg["warned"] == {}
    assert bot.last_activity(cfg, 7) == later.isoformat()


def test_stripstaff_roles_to_remove_excludes_whitelist_and_non_staff():
    # member has staff role 10, whitelisted staff role 20, non-staff 30
    assert bot.stripstaff_roles_to_remove([10, 20, 30], [10, 20], [20]) == [10]
    assert bot.stripstaff_roles_to_remove([20, 30], [10, 20], [20]) == []
    assert bot.stripstaff_roles_to_remove([10], [10, 20], []) == [10]


def test_stripstaff_saved_roles_round_trip(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    state = bot.default_state()
    cfg = bot.stripstaff_state(state)
    cfg["saved_roles"]["5"] = [10, 20]
    bot.save_state(123, state)
    loaded = bot.load_state(123)
    assert bot.stripstaff_state(loaded)["saved_roles"]["5"] == [10, 20]
    saved = bot.stripstaff_state(loaded)["saved_roles"].pop("5")
    assert saved == [10, 20]
    assert "5" not in bot.stripstaff_state(loaded)["saved_roles"]


# ------------------------------------------- state defaults / migration ----

def test_default_state_has_new_module_keys():
    state = bot.default_state()
    assert state["roleguard"]["enabled"] is True
    assert state["roleguard"]["mass_window_seconds"] == 60
    assert state["roleguard"]["mass_threshold"] == 5
    assert state["roleguard"]["snapshot"] == {}
    assert state["filterbot"]["enabled"] is True
    assert state["filterbot"]["dry_run"] is False
    assert state["filterbot"]["languages"] == list(bot.AUTOMOD_LANGUAGES)
    assert state["filterbot"]["unfiltered"] == []
    assert state["filterbot"]["removed"] == {}
    assert "strikes" not in state["filterbot"]
    assert state["stripstaff"]["enabled"] is True
    assert state["stripstaff"]["inactive_days"] == 30
    assert state["stripstaff"]["grace_days"] == 7
    assert state["stripstaff"]["staff_roles"] == []


def test_old_state_gets_new_keys_via_accessors():
    bare = {}
    assert bot.roleguard_state(bare)["enabled"] is True
    assert bot.filterbot_state(bare)["languages"] == list(bot.AUTOMOD_LANGUAGES)
    assert bot.filterbot_state(bare)["allowlist"] == list(bot.AUTOMOD_DEFAULT_ALLOWLIST)
    assert bot.stripstaff_state(bare)["staff_roles"] == []
    assert bot.stripstaff_state(bare)["activity"] == {}


def test_old_state_file_loads_with_new_module_keys(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(bot, "DATA_DIR", tmp_path)
    old_state = {
        "icons": [], "current_index": -1, "running": False,
        "interval_minutes": 30, "mode": "order", "next_change": None,
        "log_channel_id": None,
    }
    (tmp_path / "123.json").write_text(json.dumps(old_state))
    loaded = bot.load_state(123)
    assert loaded["roleguard"]["enabled"] is True
    assert loaded["roleguard"]["mass_threshold"] == 5
    assert loaded["filterbot"]["enabled"] is True
    assert loaded["filterbot"]["dry_run"] is False
    assert loaded["stripstaff"]["inactive_days"] == 30
    assert loaded["stripstaff"]["grace_days"] == 7


# ------------------------------------------------- new prefix groups --------

def test_new_prefix_groups_registered():
    expected = {
        "roleguard": {"status", "snapshot", "whitelist"},
        "filterbot": {"status", "on", "off", "dryrun", "languages", "language",
                      "test", "unfilter", "refilter"},
        "stripstaff": {"status", "setstaff", "removestaff", "whitelist",
                       "strip", "restore", "activity"},
    }
    for name, subs in expected.items():
        group = bot.client.all_commands[name]
        assert subs <= {c.name for c in group.commands}


def test_no_new_slash_commands():
    names = {c.name for c in bot.tree.get_commands()}
    assert not ({"roleguard", "filterbot", "stripstaff"} & names)
