import asyncio
import json
import os
import io
import logging
from typing import List, Optional

import discord
from discord.ext import commands, tasks

# Import synchronous automation helpers from the merged main module
import main as core

# ------------------------------------------------------------------
# Config paths (prefer a/a/ as requested, but fall back to repo root)
# ------------------------------------------------------------------
CONFIG_PATHS = [os.path.join("a", "a", "config.json"), "config.json"]
AUTHDB_PATHS = [os.path.join("a", "a", "authdb.json"), "authdb.json"]

# Default owners (can be overridden via config.json OWNER_IDS)
DEFAULT_OWNERS = [1317504267237593099, 1383641747913183256]

# Embed styling
EMBED_COLOR = 0x00FFFF  # cyan
FOOTER_TEXT = "Spear Cloud Pass Changer | By SeriesV2"

# Global processing lock — initialised inside on_ready so it binds to the
# correct running event loop (avoids DeprecationWarning in Python 3.10+).
processing_lock: Optional[asyncio.Lock] = None

# Setup logger
logger = logging.getLogger("passchange_bot")
logger.setLevel(logging.INFO)

# ------------------------------------------------------------------
# Read / write helpers
# ------------------------------------------------------------------
def load_config() -> dict:
    for p in CONFIG_PATHS:
        if os.path.exists(p):
            with open(p, "r") as f:
                return json.load(f)
    return {}


def save_config(cfg: dict):
    written = False
    for p in CONFIG_PATHS:
        if os.path.exists(p):
            with open(p, "w") as f:
                json.dump(cfg, f, indent=2)
            written = True
    if not written:
        with open("config.json", "w") as f:
            json.dump(cfg, f, indent=2)


def load_authdb() -> dict:
    for p in AUTHDB_PATHS:
        if os.path.exists(p):
            with open(p, "r") as f:
                return json.load(f)
    return {"users": []}


def save_authdb(db: dict):
    written = False
    for p in AUTHDB_PATHS:
        if os.path.exists(p):
            with open(p, "w") as f:
                json.dump(db, f, indent=2)
            written = True
    if not written:
        with open("authdb.json", "w") as f:
            json.dump(db, f, indent=2)


# ------------------------------------------------------------------
# Utility embed sender
# ------------------------------------------------------------------
async def send_embed(
    channel: discord.abc.Messageable,
    title: str,
    description: str,
    mention: Optional[str] = None,
):
    embed = discord.Embed(title=title, description=description, color=EMBED_COLOR)
    embed.set_footer(text=FOOTER_TEXT)
    if mention:
        await channel.send(content=mention, embed=embed)
    else:
        await channel.send(embed=embed)


# ------------------------------------------------------------------
# Permission helpers
# ------------------------------------------------------------------
def is_owner_id(user_id: int) -> bool:
    cfg = load_config()
    cfg_ids = cfg.get("OWNER_IDS", [])
    try:
        cfg_ids_int = [int(x) for x in cfg_ids]
    except Exception:
        cfg_ids_int = [int(x) for x in cfg_ids if str(x).isdigit()]
    try:
        uid = int(user_id)
    except Exception:
        return False
    return uid in DEFAULT_OWNERS or uid in cfg_ids_int


def is_authed_id(user_id: int, authdb: dict) -> bool:
    return str(user_id) in [str(x) for x in authdb.get("users", [])]


def is_owner_check():
    async def _predicate(ctx: commands.Context) -> bool:
        return is_owner_id(ctx.author.id)
    return commands.check(_predicate)


# ------------------------------------------------------------------
# Event-loop watchdog
# ------------------------------------------------------------------
async def event_loop_watchdog_task(bot: commands.Bot):
    drift_threshold = 1.0
    last = asyncio.get_event_loop().time()
    while True:
        await asyncio.sleep(5)
        now = asyncio.get_event_loop().time()
        drift = now - last - 5
        last = now
        if abs(drift) > drift_threshold:
            logger.warning(f"Event loop drift detected: {drift:.2f}s")
            cfg = load_config()
            log_id = cfg.get("log_channel_id")
            if log_id:
                ch = bot.get_channel(int(log_id))
                if ch:
                    await send_embed(
                        ch,
                        "Event loop warning",
                        f"Watchdog detected event loop drift: {drift:.2f}s",
                    )


# ------------------------------------------------------------------
# Bot setup
# FIX: help_command=None removes the built-in help so our custom one
#      can be registered without a CommandRegistrationError.
# ------------------------------------------------------------------
intents = discord.Intents.default()
intents.messages = True
intents.message_content = True
intents.guilds = True

bot = commands.Bot(
    command_prefix=commands.when_mentioned_or(".", "!", "$", "+"),
    intents=intents,
    help_command=None,   # ← FIX: disables built-in help command
)


@bot.event
async def on_ready():
    # FIX: create the lock here so it always belongs to the running loop.
    global processing_lock
    if processing_lock is None:
        processing_lock = asyncio.Lock()

    cfg = load_config()
    try:
        await bot.change_presence(
            status=discord.Status.do_not_disturb,
            activity=discord.Game("Spear Cloud Pass Changer"),
        )
    except Exception:
        logger.exception("Failed to set presence")

    logger.info(f"Logged in as {bot.user} ({bot.user.id})")

    # FIX: bot.loop.create_task() is deprecated in discord.py 2.x → use asyncio.create_task()
    asyncio.create_task(event_loop_watchdog_task(bot))

    # Wire the core's Discord logging hook
    try:
        core.set_discord_log_hook(
            lambda t, m, img=None, fname=None: asyncio.run_coroutine_threadsafe(
                post_log_embed(bot, t, m, img, fname), bot.loop
            )
        )
        logger.info("Discord log hook registered with core module")
    except Exception:
        logger.exception("Failed to register discord log hook")

    log_id = cfg.get("log_channel_id")
    if log_id:
        ch = bot.get_channel(int(log_id))
        if ch:
            proxy_info = core.get_proxy_pool_info()
            proxy_str = (
                f"{proxy_info['total']} proxies loaded "
                + " | ".join(
                    f"{k.upper()}: {v}" for k, v in proxy_info["by_type"].items()
                )
                if proxy_info["total"] > 0
                else "No proxies — using direct connection"
            )
            await send_embed(
                ch, "Bot Startup", f"Passchange bot is online as {bot.user}\n🌐 {proxy_str}"
            )


# ------------------------------------------------------------------
# Owner-only commands
# ------------------------------------------------------------------
@bot.command(name="auth")
@is_owner_check()
async def auth(ctx: commands.Context, member: discord.Member):
    db = load_authdb()
    users = [str(u) for u in db.get("users", [])]
    if str(member.id) in users:
        await send_embed(ctx, "Already authed", f"{member.mention} is already authorized")
        return
    users.append(str(member.id))
    db["users"] = users
    save_authdb(db)
    await send_embed(ctx, "Authorized", f"{member.mention} has been added to authorized users")


@bot.command(name="unauth")
@is_owner_check()
async def unauth(ctx: commands.Context, member: discord.Member):
    db = load_authdb()
    users = [str(u) for u in db.get("users", [])]
    if str(member.id) not in users:
        await send_embed(ctx, "Not authed", f"{member.mention} is not in the authorized list")
        return
    users.remove(str(member.id))
    db["users"] = users
    save_authdb(db)
    await send_embed(ctx, "Unauthorized", f"{member.mention} has been removed from authorized users")


# ------------------------------------------------------------------
# Helper to post a log embed
# ------------------------------------------------------------------
async def post_log_embed(
    bot: commands.Bot,
    title: str,
    description: str,
    file_bytes: bytes = None,
    filename: str = None,
):
    cfg = load_config()
    log_id = cfg.get("log_channel_id")
    if not log_id:
        return
    ch = bot.get_channel(int(log_id))
    if ch:
        embed = discord.Embed(title=title, description=description, color=EMBED_COLOR)
        embed.set_footer(text=FOOTER_TEXT)
        try:
            if file_bytes and filename:
                file = discord.File(io.BytesIO(file_bytes), filename=filename)
                await ch.send(embed=embed, file=file)
            else:
                await ch.send(embed=embed)
        except Exception:
            try:
                await ch.send(embed=embed)
            except Exception:
                pass


# ------------------------------------------------------------------
# Core processing flow
# ------------------------------------------------------------------
async def process_account_flow(
    ctx: commands.Context,
    email: str,
    old_password: str,
    requester_id: int,
    custom_password: Optional[str] = None,
):
    # Ensure the lock exists (safety guard if called before on_ready somehow)
    global processing_lock
    if processing_lock is None:
        processing_lock = asyncio.Lock()

    async with processing_lock:
        await post_log_embed(
            bot,
            "Processing started",
            f"Processing account: {email} (requested by <@{requester_id}>)",
        )

        try:
            # 1) Scrape account info (blocking) — run in thread
            account_info = await asyncio.to_thread(core.scrape_account_info, email, old_password)
            if account_info.get("error"):
                await post_log_embed(bot, "Scrape failed", f"{email}: {account_info.get('error')}")
                return

            # 2) Determine new password
            new_password = custom_password if custom_password else core.generate_shulker_password()

            # 3) Submit ACSR form (blocking)
            captcha_image, driver, token, tempmail = await asyncio.to_thread(
                core.submit_acsr_form, account_info
            )
            if not captcha_image:
                await post_log_embed(bot, "ACSR failed", f"ACSR submission failed for {email}")
                if driver:
                    try:
                        driver.quit()
                    except Exception:
                        pass
                return

            cfg = load_config()
            captcha_ch_id = cfg.get("captcha_channel_id")
            if not captcha_ch_id:
                await post_log_embed(bot, "No captcha channel", "Captcha channel not configured")
                if driver:
                    try:
                        driver.quit()
                    except Exception:
                        pass
                return

            captcha_channel = bot.get_channel(int(captcha_ch_id))
            if not captcha_channel:
                await post_log_embed(
                    bot, "Captcha channel invalid", "Could not find the configured captcha channel"
                )
                if driver:
                    try:
                        driver.quit()
                    except Exception:
                        pass
                return

            attempts = 0
            max_attempts = 6
            reset_link = None

            while attempts < max_attempts and reset_link is None:
                attempts += 1

                def _read_bytes(img):
                    try:
                        return img.read() if hasattr(img, "read") else bytes(img)
                    except Exception:
                        return None

                captcha_bytes = await asyncio.to_thread(_read_bytes, captcha_image)
                if not captcha_bytes:
                    await post_log_embed(
                        bot, "Captcha read error", f"Failed to read captcha bytes for {email}"
                    )
                    break

                file = discord.File(io.BytesIO(captcha_bytes), filename="captcha.png")
                embed = discord.Embed(
                    title="Captcha Required",
                    description="Please reply with the captcha text for more Pass Change Restocks",
                    color=EMBED_COLOR,
                )
                embed.set_footer(text=FOOTER_TEXT)
                await captcha_channel.send(embed=embed, file=file)

                def check(m: discord.Message):
                    return m.channel.id == int(captcha_ch_id)

                try:
                    msg = await bot.wait_for("message", check=check, timeout=300)
                except asyncio.TimeoutError:
                    await post_log_embed(
                        bot,
                        "Captcha timeout",
                        f"No captcha response for {email} (attempt {attempts})",
                    )
                    break

                captcha_text = msg.content.strip()
                result = await asyncio.to_thread(
                    core.continue_acsr_flow, driver, account_info, token, captcha_text, requester_id
                )

                if result == "CAPTCHA_RETRY_NEEDED":
                    await post_log_embed(
                        bot,
                        "Captcha incorrect",
                        f"Captcha was incorrect for {email} (attempt {attempts})",
                    )
                    try:
                        if driver:
                            driver.quit()
                    except Exception:
                        pass
                    driver = None
                    try:
                        captcha_image, driver, token, tempmail = await asyncio.to_thread(
                            core.submit_acsr_form, account_info
                        )
                    except Exception as e:
                        await post_log_embed(
                            bot, "ACSR retry failed", f"Failed to retry ACSR for {email}: {e}"
                        )
                        break
                    continue
                else:
                    reset_link = result
                    break

            if not reset_link:
                await post_log_embed(
                    bot, "Reset link not obtained", f"Failed to obtain reset link for {email}"
                )
                try:
                    driver.quit()
                except Exception:
                    pass
                return

            # Perform password reset
            updated_password = await asyncio.to_thread(
                core.perform_password_reset, reset_link, email, new_password
            )

            if not updated_password:
                await post_log_embed(
                    bot,
                    "Password reset failed",
                    f"{email}: perform_password_reset returned no result",
                )
                return

            success_channel_id = cfg.get("success_channel_id")
            summary = (
                f"**Email:** {email}\n"
                f"**New Password:** {updated_password}\n"
                f"**Old Password:** {old_password}\n"
                f"**Name:** {account_info.get('name', 'N/A')}\n"
                f"**DOB:** {account_info.get('dob', 'N/A')}\n"
                f"**Region:** {account_info.get('region', 'N/A')}\n"
                f"**Skype:** {account_info.get('skype_id', 'N/A')}\n"
                f"**Gamertag:** {account_info.get('gamertag', 'N/A')}\n"
            )

            if success_channel_id:
                ch = bot.get_channel(int(success_channel_id))
                if ch:
                    await send_embed(ch, "Password Changed", summary)

            await post_log_embed(bot, "Password Changed", summary)

        except Exception as e:
            logger.exception("Processing failed")
            await post_log_embed(bot, "Processing error", f"Error while processing {email}: {e}")
        finally:
            try:
                if "driver" in locals() and driver:
                    driver.quit()
            except Exception:
                pass


# ------------------------------------------------------------------
# recover command
# ------------------------------------------------------------------
@bot.command(name="recover")
async def recover(ctx: commands.Context, combo: str):
    db = load_authdb()
    if not is_authed_id(ctx.author.id, db):
        await send_embed(ctx, "Unauthorized", "You are not authorized to use this command.")
        return

    if ":" not in combo:
        await send_embed(ctx, "Invalid format", "Use: `.recover email:old_password`")
        return

    email, old_password = combo.split(":", 1)

    choice_embed = discord.Embed(
        title="Password Option",
        description="Reply with `generate` to auto-generate a password, or `custom` to set your own.",
        color=EMBED_COLOR,
    )
    choice_embed.set_footer(text=FOOTER_TEXT)
    await ctx.message.reply(embed=choice_embed)

    def _check_author(m: discord.Message):
        return m.author.id == ctx.author.id and m.channel.id == ctx.channel.id

    try:
        choice_msg = await bot.wait_for("message", check=_check_author, timeout=60)
        choice = choice_msg.content.strip().lower()
    except asyncio.TimeoutError:
        await send_embed(ctx, "Timed out", "No response received; defaulting to a generated password.")
        choice = "generate"

    custom_password = None
    if choice.startswith("custom"):
        prompt_embed = discord.Embed(
            title="Enter custom password",
            description="Reply with the password you want to set.",
            color=EMBED_COLOR,
        )
        prompt_embed.set_footer(text=FOOTER_TEXT)
        await ctx.message.reply(embed=prompt_embed)

        try:
            pwd_msg = await bot.wait_for("message", check=_check_author, timeout=120)
            custom_password = pwd_msg.content.strip()
        except asyncio.TimeoutError:
            await send_embed(ctx, "Timed out", "No custom password entered; defaulting to generated.")
            custom_password = None

    await send_embed(
        ctx,
        "Recovery started",
        f"Recovery for `{email}` has been queued. You'll be notified in the success channel when complete.",
    )
    asyncio.ensure_future(
        process_account_flow(ctx, email.strip(), old_password.strip(), ctx.author.id, custom_password)
    )


# ------------------------------------------------------------------
# bulk command
# ------------------------------------------------------------------
@bot.command(name="bulk")
async def bulk(ctx: commands.Context):
    db = load_authdb()
    if not is_authed_id(ctx.author.id, db):
        await send_embed(ctx, "Unauthorized", "You are not authorized to use this command.")
        return

    if not ctx.message.attachments:
        await send_embed(ctx, "No file", "Attach a .txt file where each line is `email:password`")
        return

    att = ctx.message.attachments[0]
    if not att.filename.lower().endswith(".txt"):
        await send_embed(ctx, "Invalid file", "Please attach a .txt file")
        return

    data = await att.read()
    text = data.decode("utf-8", errors="ignore")
    lines = [l.strip() for l in text.splitlines() if l.strip() and not l.strip().startswith("#")]

    await send_embed(ctx, "Bulk queued", f"Queued {len(lines)} accounts for processing.")

    for line in lines:
        if ":" not in line:
            await post_log_embed(bot, "Bulk skip", f"Skipping invalid line: {line}")
            continue
        email, password = line.split(":", 1)
        await process_account_flow(ctx, email.strip(), password.strip(), ctx.author.id)
        await asyncio.sleep(5)


# ------------------------------------------------------------------
# Owner-only channel setters
# ------------------------------------------------------------------
@bot.command(name="set-log")
@is_owner_check()
async def set_log(ctx: commands.Context, channel: discord.TextChannel):
    cfg = load_config()
    cfg["log_channel_id"] = str(channel.id)
    save_config(cfg)
    await send_embed(ctx, "Log channel set", f"Log channel set to {channel.mention}")


@bot.command(name="set-success")
@is_owner_check()
async def set_success(ctx: commands.Context, channel: discord.TextChannel):
    cfg = load_config()
    cfg["success_channel_id"] = str(channel.id)
    save_config(cfg)
    await send_embed(ctx, "Success channel set", f"Success channel set to {channel.mention}")


@bot.command(name="set-captcha")
@is_owner_check()
async def set_captcha(ctx: commands.Context, channel: discord.TextChannel):
    cfg = load_config()
    cfg["captcha_channel_id"] = str(channel.id)
    save_config(cfg)
    await send_embed(ctx, "Captcha channel set", f"Captcha channel set to {channel.mention}")


# ------------------------------------------------------------------
# Custom help command
# FIX: was crashing because discord.py registers a built-in "help"
#      command by default. Fixed above via help_command=None on Bot.
# ------------------------------------------------------------------
@bot.command(name="help")
async def help_cmd(ctx: commands.Context):
    embed = discord.Embed(
        title="📖 Spear Cloud Pass Changer — Commands",
        description="All available commands are listed below.",
        color=EMBED_COLOR,
    )
    embed.set_footer(text=FOOTER_TEXT)

    embed.add_field(
        name="🔑 Recovery",
        value=(
            "`.recover <email:password>` — Start the password recovery flow for a single account. "
            "You'll be asked whether to auto-generate or set a custom password.\n\n"
            "`.bulk` *(attach .txt)* — Queue multiple accounts from an `email:password` text file."
        ),
        inline=False,
    )

    embed.add_field(
        name="🌐 Proxy Management",
        value=(
            "`.addproxy <proxy>` — Add & validate a single proxy.\n"
            "`.addproxies` *(attach .txt)* — Bulk-add proxies from file (one per line).\n"
            "`.checkproxies` — Re-validate all stored proxies and remove dead ones.\n"
            "`.listproxies` — Show the current valid proxy pool.\n"
            "`.clearproxies` — Remove all proxies (will use direct connection).\n\n"
            "**Supported formats:** `host:port` · `host:port:user:pass` · "
            "`user:pass@host:port` · `socks5://host:port` · `socks4://host:port` · `http://host:port`"
        ),
        inline=False,
    )

    embed.add_field(
        name="⚙️ Channel Setup  *(owners only)*",
        value=(
            "`.set-log <#channel>` — Set the log channel.\n"
            "`.set-success <#channel>` — Set the success/results channel.\n"
            "`.set-captcha <#channel>` — Set the CAPTCHA solving channel."
        ),
        inline=False,
    )

    embed.add_field(
        name="👥 User Management  *(owners only)*",
        value=(
            "`.auth <@user>` — Authorise a user to use recovery commands.\n"
            "`.unauth <@user>` — Revoke a user's access."
        ),
        inline=False,
    )

    await ctx.send(embed=embed)


# ------------------------------------------------------------------
# Proxy commands
# ------------------------------------------------------------------
@bot.command(name="addproxy")
@is_owner_check()
async def addproxy(ctx: commands.Context, *, proxy_str: str):
    """Add and validate a single proxy."""
    await ctx.message.add_reaction("⏳")

    def _work():
        return core.add_raw_proxies([proxy_str])

    summary = await asyncio.to_thread(_work)

    await ctx.message.remove_reaction("⏳", bot.user)
    if summary["added"] > 0:
        parsed   = core.parse_proxy_string(proxy_str)
        added_p  = next(
            (x for x in core._proxy_pool if x["host"] == parsed["host"] and x["port"] == parsed["port"]),
            core._proxy_pool[-1],
        )
        score    = added_p.get("score", 0)
        latency  = added_p.get("latency_ms", "?")
        scheme   = added_p.get("scheme", "?").upper()
        bar      = core._score_bar(score)
        await send_embed(
            ctx,
            "✅ Proxy Added",
            f"`{added_p['host']}:{added_p['port']}` — **{scheme}** — {latency}ms\n"
            f"Quality: {bar}\n"
            f"Pool size: **{summary['total_valid']}** valid proxies",
        )
    else:
        reason = (
            "duplicate"
            if summary["duplicate"] > 0
            else "validation failed (proxy is dead or unreachable)"
        )
        await send_embed(ctx, "❌ Proxy Not Added", f"`{proxy_str}` — {reason}")


@bot.command(name="addproxies")
@is_owner_check()
async def addproxies(ctx: commands.Context):
    """Bulk-add proxies from an attached .txt file."""
    if not ctx.message.attachments:
        await send_embed(ctx, "No file", "Attach a `.txt` file with one proxy per line.")
        return

    data = await ctx.message.attachments[0].read()
    lines = [l.strip() for l in data.decode("utf-8", errors="ignore").splitlines() if l.strip()]

    if not lines:
        await send_embed(ctx, "Empty file", "The attached file contains no proxy entries.")
        return

    status_msg = await ctx.send(
        embed=discord.Embed(
            title="⏳ Validating Proxies…",
            description=f"Checking {len(lines)} proxies concurrently. Please wait…",
            color=EMBED_COLOR,
        ).set_footer(text=FOOTER_TEXT)
    )

    def _work():
        return core.add_raw_proxies(lines)

    summary = await asyncio.to_thread(_work)

    info       = core.get_proxy_pool_info()
    by_type_str = "  ".join(f"**{k.upper()}:** {v}" for k, v in info["by_type"].items()) or "none"

    pool      = core._proxy_pool
    excellent = sum(1 for p in pool if p.get("score", 0) >= 80)
    good      = sum(1 for p in pool if 50 <= p.get("score", 0) < 80)
    poor      = sum(1 for p in pool if p.get("score", 0) < 50)

    await status_msg.edit(
        embed=discord.Embed(
            title="✅ Proxy Import Complete",
            description=(
                f"**Added:** {summary['added']}\n"
                f"**Duplicate:** {summary['duplicate']}\n"
                f"**Invalid / Dead:** {summary['invalid']}\n"
                f"**Total in pool:** {summary['total_valid']}\n\n"
                f"**By type:** {by_type_str}\n\n"
                f"**Quality breakdown (pool):**\n"
                f"🟢 Excellent (80-100%): {excellent}\n"
                f"🟡 Good (50-79%): {good}\n"
                f"🔴 Poor (<50%): {poor}"
            ),
            color=EMBED_COLOR,
        ).set_footer(text=FOOTER_TEXT)
    )


@bot.command(name="checkproxies")
@is_owner_check()
async def checkproxies(ctx: commands.Context):
    """Re-validate all stored proxies and remove dead ones."""
    pool = core.load_proxies()
    if not pool:
        await send_embed(ctx, "No Proxies", "The proxy pool is empty.")
        return

    status_msg = await ctx.send(
        embed=discord.Embed(
            title="⏳ Checking Proxies…",
            description=f"Re-validating **{len(pool)}** stored proxies. This may take a moment…",
            color=EMBED_COLOR,
        ).set_footer(text=FOOTER_TEXT)
    )

    def _work():
        valid = core.validate_all_proxies(pool)
        core.save_proxies(valid)
        core.reload_proxy_pool()
        return valid

    valid   = await asyncio.to_thread(_work)
    removed = len(pool) - len(valid)
    info    = core.get_proxy_pool_info()
    by_type_str = "  ".join(f"**{k.upper()}:** {v}" for k, v in info["by_type"].items()) or "none"

    excellent = sum(1 for p in valid if p.get("score", 0) >= 80)
    good      = sum(1 for p in valid if 50 <= p.get("score", 0) < 80)
    poor      = sum(1 for p in valid if p.get("score", 0) < 50)

    await status_msg.edit(
        embed=discord.Embed(
            title="✅ Proxy Check Complete",
            description=(
                f"**Valid:** {len(valid)}\n"
                f"**Removed (dead):** {removed}\n\n"
                f"**By type:** {by_type_str}\n\n"
                f"**Quality breakdown:**\n"
                f"🟢 Excellent (80-100%): {excellent}\n"
                f"🟡 Good (50-79%): {good}\n"
                f"🔴 Poor (<50%): {poor}"
            ),
            color=EMBED_COLOR,
        ).set_footer(text=FOOTER_TEXT)
    )


@bot.command(name="listproxies")
@is_owner_check()
async def listproxies(ctx: commands.Context):
    """Display the current proxy pool."""
    core.reload_proxy_pool()
    info = core.get_proxy_pool_info()

    if info["total"] == 0:
        await send_embed(ctx, "Proxy Pool", "No proxies loaded. Use `.addproxies` to add some.")
        return

    lines = []
    for i, p in enumerate(core._proxy_pool, 1):
        auth    = " 🔐" if p.get("user") else ""
        latency = f"{p.get('latency_ms', '?')}ms"
        score   = p.get("score", 0)
        bar     = core._score_bar(score)
        lines.append(
            f"`{i}.` **{p['scheme'].upper()}** `{p['host']}:{p['port']}`{auth} — {latency}\n"
            f"　　{bar}"
        )

    chunks      = [lines[i : i + 20] for i in range(0, len(lines), 20)]
    by_type_str = "  ".join(f"**{k.upper()}:** {v}" for k, v in info["by_type"].items())

    for idx, chunk in enumerate(chunks):
        page = f"Page {idx+1}/{len(chunks)}" if len(chunks) > 1 else ""
        await ctx.send(
            embed=discord.Embed(
                title=f"🌐 Proxy Pool — {info['total']} proxies  {page}",
                description="\n".join(chunk) + f"\n\n**By type:** {by_type_str}",
                color=EMBED_COLOR,
            ).set_footer(text=FOOTER_TEXT)
        )


@bot.command(name="clearproxies")
@is_owner_check()
async def clearproxies(ctx: commands.Context):
    """Remove all proxies from the pool (direct connection will be used)."""
    count = len(core._proxy_pool)
    if count == 0:
        await send_embed(ctx, "Proxy Pool", "Pool is already empty.")
        return

    core.save_proxies([])
    core.reload_proxy_pool()
    await send_embed(
        ctx, "🗑️ Proxies Cleared", f"Removed **{count}** proxies. Bot will now use a direct connection."
    )


# ------------------------------------------------------------------
# Error handler
# ------------------------------------------------------------------
@bot.event
async def on_command_error(ctx: commands.Context, error: Exception):
    from discord.ext.commands import CheckFailure, CommandNotFound

    if isinstance(error, CheckFailure):
        try:
            await send_embed(ctx, "Permission denied", "Only configured owners may run this command.")
        except Exception:
            pass
        return

    if isinstance(error, CommandNotFound):
        # Silently ignore unknown commands instead of logging noise
        return

    logger.exception(f"Unhandled command error: {error}")


# ------------------------------------------------------------------
# Entry point
# ------------------------------------------------------------------
def run_bot():
    cfg = load_config()
    token = cfg.get("TOKEN")

    if not token:
        logger.error("TOKEN not found in config.json")
        raise RuntimeError("TOKEN not found in config.json")

    # Prevent duplicate logging handlers
    for h in logging.getLogger().handlers[:]:
        logging.getLogger().removeHandler(h)

    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(handler)

    bot.run(token)


if __name__ == "__main__":
    run_bot()
