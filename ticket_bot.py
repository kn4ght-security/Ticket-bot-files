"""
Discord Ticket Bot v2
Requires: pip install discord.py
Run:      DISCORD_TOKEN=your_token python ticket_bot.py

All settings (dev roles, support roles, category, log channel) are set
with slash commands and saved in config.json. See /config and /roleid.
"""
import io
import os
import json
import time
import traceback
import asyncio
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks

# ===================== CONFIG =====================
TOKEN = os.getenv("DISCORD_TOKEN", "YOUR_BOT_TOKEN")
CONFIG_FILE = "config.json"
MAX_TICKETS_PER_USER = 1
DEV_PING_COOLDOWN = 300  # seconds between dev pings per ticket
EMBED_COLOR = discord.Color.blurple()
# ==================================================

intents = discord.Intents.default()
intents.message_content = True  # needed for transcripts (enable in Dev Portal)
PRESENCE_TEXT = "tickets"  # shows as "Watching tickets" - change this text to whatever you want
bot = commands.Bot(
    command_prefix="!",
    intents=intents,
    status=discord.Status.dnd,
    activity=discord.Activity(type=discord.ActivityType.watching, name=PRESENCE_TEXT),
)

last_dev_ping: dict[int, float] = {}
last_staff_ping: dict[int, float] = {}
STAFF_PING_COOLDOWN = 300  # seconds between staff pings per ticket


# ---------- config storage ----------
def load_config() -> dict:
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


config = load_config()


def save_config():
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2)


def gcfg(guild_id: int) -> dict:
    g = config.setdefault(str(guild_id), {})
    g.setdefault("category", 0)
    g.setdefault("log_channel", 0)
    g.setdefault("support_roles", [])
    g.setdefault("dev_roles", [])
    g.setdefault("inactive_hours", 0)  # 0 = auto-close disabled
    g.setdefault("ticket_types", [])   # custom ticket categories named by the admin
    g.setdefault("blacklist", {})      # {user_id: reason} users blocked from opening tickets
    g.setdefault("warnings", {})       # {user_id: [{reason, by, time}]}
    g.setdefault("autodelete", {})     # {channel_id: delay_seconds}
    return g


# ---------- helpers ----------
def get_meta(channel: discord.TextChannel) -> dict:
    """Ticket data is stored in the channel topic: owner:ID|claimed:ID"""
    data = {"owner": 0, "claimed": 0}
    if channel.topic:
        for part in channel.topic.split("|"):
            if ":" in part:
                k, v = part.split(":", 1)
                if k in data and v.isdigit():
                    data[k] = int(v)
    return data


def set_topic(owner: int, claimed: int = 0) -> str:
    return f"owner:{owner}|claimed:{claimed}"


def is_staff(member: discord.Member) -> bool:
    cfg = gcfg(member.guild.id)
    staff_ids = set(cfg["support_roles"]) | set(cfg["dev_roles"])
    return member.guild_permissions.administrator or any(r.id in staff_ids for r in member.roles)


def is_ticket(channel) -> bool:
    return (
        isinstance(channel, discord.TextChannel)
        and channel.topic is not None
        and channel.topic.startswith("owner:")
    )


def role_mentions(guild: discord.Guild, ids: list[int]) -> str:
    return " ".join(r.mention for r in (guild.get_role(i) for i in ids) if r)


async def send_log(guild: discord.Guild, embed: discord.Embed, file: discord.File | None = None):
    cid = gcfg(guild.id)["log_channel"]
    channel = guild.get_channel(cid) if cid else None
    if channel:
        try:
            await channel.send(embed=embed, file=file)
        except discord.HTTPException:
            pass


def log_embed(title: str, color: discord.Color, **fields) -> discord.Embed:
    e = discord.Embed(title=title, color=color, timestamp=datetime.now(timezone.utc))
    for k, v in fields.items():
        e.add_field(name=k.replace("_", " ").title(), value=str(v), inline=True)
    return e


async def build_transcript(channel: discord.TextChannel) -> discord.File:
    lines = [f"Transcript for #{channel.name} - {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}", "=" * 60]
    async for m in channel.history(limit=None, oldest_first=True):
        ts = m.created_at.strftime("%Y-%m-%d %H:%M")
        content = m.content or ""
        if m.attachments:
            content += " " + " ".join(a.url for a in m.attachments)
        if m.embeds and not content:
            content = "[embed]"
        lines.append(f"[{ts}] {m.author} ({m.author.id}): {content}")
    data = io.BytesIO("\n".join(lines).encode("utf-8"))
    return discord.File(data, filename=f"transcript-{channel.name}.txt")


# ---------- permission / error messages ----------
BOT_PERM_MSG = "❌ I'm missing a channel permission. Give my role **Manage Channels**."
NO_PERM_MSG = "You do not have permission to use this command."


async def reply_error(interaction: discord.Interaction, message: str):
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        pass


def _perm_names(perms) -> str:
    return ", ".join(p.replace("_", " ").title() for p in perms)


CREATE_PERMS = ("view_channel", "manage_channels")


def missing_bot_perms(target, *names) -> list[str]:
    """Returns the permissions the bot lacks in a channel/category/guild."""
    if isinstance(target, discord.Guild):
        perms = target.me.guild_permissions
    else:
        perms = target.permissions_for(target.guild.me)
    return [n for n in names if not getattr(perms, n)]


def bot_missing_msg(missing: list[str]) -> str:
    return f"❌ I'm missing permission: **{_perm_names(missing)}**."


async def handle_interaction_error(interaction: discord.Interaction, error: Exception):
    err = getattr(error, "original", error)

    if isinstance(err, app_commands.MissingPermissions):
        return await reply_error(
            interaction,
            f"{NO_PERM_MSG}\n**Required:** {_perm_names(err.missing_permissions)}",
        )
    if isinstance(err, app_commands.BotMissingPermissions):
        return await reply_error(
            interaction, f"❌ I'm missing permission: **{_perm_names(err.missing_permissions)}**."
        )
    if isinstance(err, app_commands.CheckFailure):
        return await reply_error(interaction, NO_PERM_MSG)
    if isinstance(err, discord.Forbidden):
        return await reply_error(interaction, BOT_PERM_MSG)

    traceback.print_exception(type(err), err, err.__traceback__)
    await reply_error(interaction, "⚠️ Something went wrong. Please try again.")


@bot.tree.error
async def on_tree_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    await handle_interaction_error(interaction, error)


async def _view_on_error(self, interaction: discord.Interaction, error: Exception, item):
    await handle_interaction_error(interaction, error)


async def _modal_on_error(self, interaction: discord.Interaction, error: Exception):
    await handle_interaction_error(interaction, error)


# buttons, dropdowns and forms all use the same error handler
discord.ui.View.on_error = _view_on_error
discord.ui.Modal.on_error = _modal_on_error


# ---------- ticket views ----------
class TicketModal(discord.ui.Modal, title="Open a Ticket"):
    reason = discord.ui.TextInput(
        label="What do you need help with?",
        style=discord.TextStyle.paragraph,
        placeholder="Describe your issue...",
        max_length=1000,
    )

    def __init__(self, ticket_type: str | None = None):
        super().__init__()
        self.ticket_type = ticket_type

    async def on_submit(self, interaction: discord.Interaction):
        guild = interaction.guild
        user = interaction.user
        cfg = gcfg(guild.id)

        if str(user.id) in cfg["blacklist"]:
            return await interaction.response.send_message(
                "You are blacklisted from opening tickets.", ephemeral=True
            )

        open_count = sum(
            1 for c in guild.text_channels
            if is_ticket(c) and get_meta(c)["owner"] == user.id
        )
        if open_count >= MAX_TICKETS_PER_USER:
            return await interaction.response.send_message("You already have an open ticket.", ephemeral=True)

        missing = missing_bot_perms(guild.get_channel(cfg["category"]) or guild, *CREATE_PERMS)
        if missing:
            return await interaction.response.send_message(bot_missing_msg(missing), ephemeral=True)

        await interaction.response.defer(ephemeral=True)

        category = guild.get_channel(cfg["category"]) if cfg["category"] else None

        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            user: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, attach_files=True, read_message_history=True
            ),
            guild.me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, manage_channels=True, embed_links=True
            ),
        }
        for rid in set(cfg["support_roles"]) | set(cfg["dev_roles"]):
            role = guild.get_role(rid)
            if role:
                overwrites[role] = discord.PermissionOverwrite(
                    view_channel=True, send_messages=True, attach_files=True, read_message_history=True
                )

        channel = await guild.create_text_channel(
            name=f"{(self.ticket_type or 'ticket').lower().replace(' ', '-')}-{user.name}"[:90],
            category=category if isinstance(category, discord.CategoryChannel) else None,
            overwrites=overwrites,
            topic=set_topic(user.id),
        )

        embed = discord.Embed(
            title="🎫 Ticket Opened",
            description=f"Hello {user.mention}, staff will be with you shortly.",
            color=EMBED_COLOR,
            timestamp=datetime.now(timezone.utc),
        )
        if self.ticket_type:
            embed.add_field(name="Type", value=self.ticket_type, inline=True)
        embed.add_field(name="Reason", value=self.reason.value, inline=False)
        embed.add_field(name="Status", value="🟡 Unclaimed", inline=True)
        embed.set_footer(text=f"Opened by {user}", icon_url=user.display_avatar.url)

        ping = f"{user.mention} {role_mentions(guild, cfg['dev_roles'])}".strip()
        await channel.send(
            content=ping,
            embed=embed,
            view=TicketControls(),
            allowed_mentions=discord.AllowedMentions(users=True, roles=True),
        )
        await interaction.followup.send(f"Your ticket has been created: {channel.mention}", ephemeral=True)

        await send_log(guild, log_embed(
            "Ticket Opened", discord.Color.green(),
            ticket=channel.mention, user=user.mention,
            ticket_type=self.ticket_type or "None", reason=self.reason.value[:200],
        ))


class TypeSelect(discord.ui.Select):
    def __init__(self, types: list[str]):
        options = [discord.SelectOption(label=t, value=t) for t in types[:25]]
        super().__init__(placeholder="Choose a ticket type...", options=options)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.send_modal(TicketModal(self.values[0]))


class TypeSelectView(discord.ui.View):
    def __init__(self, types: list[str]):
        super().__init__(timeout=60)
        self.add_item(TypeSelect(types))


class OpenTicketView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Open Ticket", emoji="🎫", style=discord.ButtonStyle.green, custom_id="ticket:open")
    async def open_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        cfg = gcfg(interaction.guild.id)
        if str(interaction.user.id) in cfg["blacklist"]:
            return await interaction.response.send_message(
                "You are blacklisted from opening tickets.", ephemeral=True
            )
        types = cfg["ticket_types"]
        if not types:
            return await interaction.response.send_modal(TicketModal())
        await interaction.response.send_message(
            "What do you need help with?", view=TypeSelectView(types), ephemeral=True
        )


class ConfirmClose(discord.ui.View):
    def __init__(self, closer: discord.Member):
        super().__init__(timeout=30)
        self.closer = closer

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.closer.id:
            return await interaction.response.send_message("Not for you.", ephemeral=True)

        channel = interaction.channel
        guild = interaction.guild
        meta = get_meta(channel)
        await interaction.response.edit_message(content="🔒 Closing ticket in 5 seconds...", view=None)

        await send_log(
            guild,
            log_embed(
                "Ticket Closed", discord.Color.red(),
                ticket=channel.name,
                owner=f"<@{meta['owner']}>",
                claimed_by=f"<@{meta['claimed']}>" if meta["claimed"] else "Nobody",
                closed_by=self.closer.mention,
            ),
            file=await build_transcript(channel),
        )

        owner = guild.get_member(meta["owner"])
        if owner:
            try:
                await owner.send("Your ticket was closed. Here's the transcript:", file=await build_transcript(channel))
            except discord.Forbidden:
                pass

        await asyncio.sleep(5)
        await channel.delete(reason=f"Ticket closed by {self.closer}")

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="Close cancelled.", view=None)


class TicketControls(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Claim", emoji="🙋", style=discord.ButtonStyle.primary, custom_id="ticket:claim")
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not is_staff(interaction.user):
            return await interaction.response.send_message(NO_PERM_MSG, ephemeral=True)

        meta = get_meta(interaction.channel)
        if meta["claimed"]:
            return await interaction.response.send_message(f"Already claimed by <@{meta['claimed']}>.", ephemeral=True)

        await interaction.channel.edit(topic=set_topic(meta["owner"], interaction.user.id))

        button.disabled = True
        button.label = f"Claimed by {interaction.user.display_name}"

        embed = interaction.message.embeds[0]
        for i, f in enumerate(embed.fields):
            if f.name == "Status":
                embed.set_field_at(i, name="Status", value=f"🟢 Claimed by {interaction.user.mention}", inline=True)

        await interaction.response.edit_message(embed=embed, view=self)
        await interaction.channel.send(f"✅ {interaction.user.mention} has claimed this ticket.")
        await send_log(interaction.guild, log_embed(
            "Ticket Claimed", discord.Color.gold(),
            ticket=interaction.channel.mention, staff=interaction.user.mention,
        ))

    @discord.ui.button(label="Ping Dev", emoji="🛠️", style=discord.ButtonStyle.secondary, custom_id="ticket:pingdev")
    async def ping_dev(self, interaction: discord.Interaction, button: discord.ui.Button):
        meta = get_meta(interaction.channel)
        if not (is_staff(interaction.user) or interaction.user.id == meta["owner"]):
            return await interaction.response.send_message(NO_PERM_MSG, ephemeral=True)

        mentions = role_mentions(interaction.guild, gcfg(interaction.guild.id)["dev_roles"])
        if not mentions:
            return await interaction.response.send_message(
                "No dev roles configured. An admin can use `/config devrole_add`.", ephemeral=True
            )

        remaining = DEV_PING_COOLDOWN - (time.time() - last_dev_ping.get(interaction.channel.id, 0))
        if remaining > 0:
            return await interaction.response.send_message(
                f"Dev was pinged recently. Try again in {int(remaining)}s.", ephemeral=True
            )

        last_dev_ping[interaction.channel.id] = time.time()
        await interaction.response.send_message(
            f"{mentions} — {interaction.user.mention} needs a developer here.",
            allowed_mentions=discord.AllowedMentions(roles=True),
        )
        await send_log(interaction.guild, log_embed(
            "Dev Pinged", discord.Color.orange(),
            ticket=interaction.channel.mention, by=interaction.user.mention,
        ))

    @discord.ui.button(label="Ping Staff", emoji="🔔", style=discord.ButtonStyle.secondary, custom_id="ticket:pingstaff")
    async def ping_staff(self, interaction: discord.Interaction, button: discord.ui.Button):
        meta = get_meta(interaction.channel)
        if not (is_staff(interaction.user) or interaction.user.id == meta["owner"]):
            return await interaction.response.send_message(NO_PERM_MSG, ephemeral=True)

        # if someone claimed the ticket, ping only them; otherwise ping all support roles
        if meta["claimed"]:
            mentions = f"<@{meta['claimed']}>"
        else:
            mentions = role_mentions(interaction.guild, gcfg(interaction.guild.id)["support_roles"])

        if not mentions:
            return await interaction.response.send_message(
                "No support roles configured. An admin can use `/config supportrole_add`.", ephemeral=True
            )

        remaining = STAFF_PING_COOLDOWN - (time.time() - last_staff_ping.get(interaction.channel.id, 0))
        if remaining > 0:
            return await interaction.response.send_message(
                f"Staff was pinged recently. Try again in {int(remaining)}s.", ephemeral=True
            )

        last_staff_ping[interaction.channel.id] = time.time()
        await interaction.response.send_message(
            f"{mentions} — {interaction.user.mention} is waiting for assistance.",
            allowed_mentions=discord.AllowedMentions(roles=True, users=True),
        )
        await send_log(interaction.guild, log_embed(
            "Staff Pinged", discord.Color.orange(),
            ticket=interaction.channel.mention, by=interaction.user.mention,
        ))

    @discord.ui.button(label="Close", emoji="🔒", style=discord.ButtonStyle.danger, custom_id="ticket:close")
    async def close(self, interaction: discord.Interaction, button: discord.ui.Button):
        meta = get_meta(interaction.channel)
        if not (is_staff(interaction.user) or interaction.user.id == meta["owner"]):
            return await interaction.response.send_message(NO_PERM_MSG, ephemeral=True)

        missing = missing_bot_perms(interaction.channel, "manage_channels")
        if missing:
            return await interaction.response.send_message(bot_missing_msg(missing), ephemeral=True)

        await interaction.response.send_message(
            "Are you sure you want to close this ticket?",
            view=ConfirmClose(interaction.user),
        )


# ---------- inactivity auto-close ----------
warned_tickets: set[int] = set()


async def last_activity(channel: discord.TextChannel) -> datetime:
    """Time of the last message from a real person (bots are ignored)."""
    async for m in channel.history(limit=50):
        if not m.author.bot:
            return m.created_at
    return channel.created_at


async def auto_close(channel: discord.TextChannel, reason: str):
    guild = channel.guild
    meta = get_meta(channel)
    await send_log(
        guild,
        log_embed(
            "Ticket Auto-Closed", discord.Color.red(),
            ticket=channel.name,
            owner=f"<@{meta['owner']}>",
            claimed_by=f"<@{meta['claimed']}>" if meta["claimed"] else "Nobody",
            reason=reason,
        ),
        file=await build_transcript(channel),
    )
    owner = guild.get_member(meta["owner"])
    if owner:
        try:
            await owner.send(
                f"Your ticket in **{guild.name}** was closed ({reason}). Transcript attached:",
                file=await build_transcript(channel),
            )
        except discord.HTTPException:
            pass
    warned_tickets.discard(channel.id)
    await channel.delete(reason=reason)


@tasks.loop(minutes=10)
async def inactivity_check():
    now = datetime.now(timezone.utc)
    for guild in bot.guilds:
        hours = gcfg(guild.id)["inactive_hours"]
        if hours <= 0:
            continue
        limit = hours * 3600
        warn_window = min(3600, limit // 2)

        for channel in guild.text_channels:
            if not is_ticket(channel):
                continue
            try:
                idle = (now - await last_activity(channel)).total_seconds()
                if idle >= limit:
                    await channel.send("🔒 This ticket is being closed due to inactivity.")
                    await asyncio.sleep(3)
                    await auto_close(channel, f"Inactive for {hours}h")
                elif idle >= limit - warn_window:
                    if channel.id not in warned_tickets:
                        warned_tickets.add(channel.id)
                        owner_id = get_meta(channel)["owner"]
                        await channel.send(
                            f"⚠️ <@{owner_id}>, this ticket will close soon due to inactivity. "
                            "Send a message to keep it open."
                        )
                else:
                    warned_tickets.discard(channel.id)
            except discord.HTTPException:
                continue


@inactivity_check.before_loop
async def before_inactivity_check():
    await bot.wait_until_ready()


@bot.tree.command(name="closeinactive", description="Close all tickets with no replies for X hours, right now")
@app_commands.describe(hours="Close tickets idle for at least this many hours")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def closeinactive(interaction: discord.Interaction, hours: app_commands.Range[int, 1, 720]):
    await interaction.response.defer(ephemeral=True)
    now = datetime.now(timezone.utc)
    closed = 0
    for channel in list(interaction.guild.text_channels):
        if not is_ticket(channel):
            continue
        try:
            idle = (now - await last_activity(channel)).total_seconds()
            if idle >= hours * 3600:
                await auto_close(channel, f"Inactive for {hours}h (closed by {interaction.user})")
                closed += 1
        except discord.HTTPException:
            continue
    await interaction.followup.send(f"Closed **{closed}** inactive ticket(s).", ephemeral=True)


# ---------- events ----------
@bot.event
async def setup_hook():
    bot.add_view(OpenTicketView())
    bot.add_view(TicketControls())
    await bot.tree.sync()
    inactivity_check.start()


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} ({bot.user.id})")
    global swept_autodelete
    if not swept_autodelete:
        swept_autodelete = True
        await sweep_autodelete()


@bot.event
async def on_app_command_completion(interaction: discord.Interaction, command):
    """Log every slash command that gets used."""
    if not interaction.guild:
        return
    await send_log(interaction.guild, log_embed(
        "Slash Command Used", discord.Color.light_grey(),
        command=f"/{command.qualified_name}",
        user=interaction.user.mention,
        channel=interaction.channel.mention if interaction.channel else "unknown",
    ))


# ---------- /config commands ----------
config_group = app_commands.Group(
    name="config",
    description="Configure the ticket bot",
    default_permissions=discord.Permissions(administrator=True),
    guild_only=True,
)


@config_group.command(name="view", description="Show the current settings")
async def config_view(interaction: discord.Interaction):
    cfg = gcfg(interaction.guild.id)
    g = interaction.guild

    def roles(ids):
        return role_mentions(g, ids) or "None"

    cat = g.get_channel(cfg["category"])
    log = g.get_channel(cfg["log_channel"])
    embed = discord.Embed(title="⚙️ Ticket Bot Settings", color=EMBED_COLOR)
    embed.add_field(name="Dev roles", value=roles(cfg["dev_roles"]), inline=False)
    embed.add_field(name="Support roles", value=roles(cfg["support_roles"]), inline=False)
    embed.add_field(name="Ticket category", value=cat.name if cat else "None", inline=True)
    embed.add_field(name="Log channel", value=log.mention if log else "None", inline=True)
    embed.add_field(name="Ticket types", value=", ".join(cfg["ticket_types"]) or "None", inline=False)
    hrs = cfg["inactive_hours"]
    embed.add_field(name="Auto-close inactive", value=f"{hrs} hours" if hrs else "Off", inline=True)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@config_group.command(name="devrole_add", description="Add a role that gets pinged for dev help")
async def devrole_add(interaction: discord.Interaction, role: discord.Role):
    cfg = gcfg(interaction.guild.id)
    if role.id in cfg["dev_roles"]:
        return await interaction.response.send_message("That role is already a dev role.", ephemeral=True)
    cfg["dev_roles"].append(role.id)
    save_config()
    await interaction.response.send_message(f"Added {role.mention} as a dev role.", ephemeral=True)


@config_group.command(name="devrole_remove", description="Remove a dev role")
async def devrole_remove(interaction: discord.Interaction, role: discord.Role):
    cfg = gcfg(interaction.guild.id)
    if role.id not in cfg["dev_roles"]:
        return await interaction.response.send_message("That role isn't a dev role.", ephemeral=True)
    cfg["dev_roles"].remove(role.id)
    save_config()
    await interaction.response.send_message(f"Removed {role.mention} from dev roles.", ephemeral=True)


@config_group.command(name="supportrole_add", description="Add a staff role that can claim and close tickets")
async def supportrole_add(interaction: discord.Interaction, role: discord.Role):
    cfg = gcfg(interaction.guild.id)
    if role.id in cfg["support_roles"]:
        return await interaction.response.send_message("That role is already a support role.", ephemeral=True)
    cfg["support_roles"].append(role.id)
    save_config()
    await interaction.response.send_message(f"Added {role.mention} as a support role.", ephemeral=True)


@config_group.command(name="supportrole_remove", description="Remove a support role")
async def supportrole_remove(interaction: discord.Interaction, role: discord.Role):
    cfg = gcfg(interaction.guild.id)
    if role.id not in cfg["support_roles"]:
        return await interaction.response.send_message("That role isn't a support role.", ephemeral=True)
    cfg["support_roles"].remove(role.id)
    save_config()
    await interaction.response.send_message(f"Removed {role.mention} from support roles.", ephemeral=True)


@config_group.command(name="logchannel", description="Set the channel for ticket and command logs")
async def set_logchannel(interaction: discord.Interaction, channel: discord.TextChannel):
    gcfg(interaction.guild.id)["log_channel"] = channel.id
    save_config()
    await interaction.response.send_message(f"Log channel set to {channel.mention}.", ephemeral=True)


@config_group.command(name="category", description="Set the category new tickets are created in")
async def set_category(interaction: discord.Interaction, category: discord.CategoryChannel):
    gcfg(interaction.guild.id)["category"] = category.id
    save_config()
    await interaction.response.send_message(f"Ticket category set to **{category.name}**.", ephemeral=True)


@config_group.command(name="inactive", description="Auto-close tickets after this many hours of inactivity (0 = off)")
@app_commands.describe(hours="Hours of no replies before a ticket closes. Use 0 to turn off.")
async def set_inactive(interaction: discord.Interaction, hours: app_commands.Range[int, 0, 720]):
    gcfg(interaction.guild.id)["inactive_hours"] = hours
    save_config()
    if hours == 0:
        msg = "Auto-close for inactive tickets is now **off**."
    else:
        msg = f"Tickets with no replies for **{hours} hours** will now be closed automatically."
    await interaction.response.send_message(msg, ephemeral=True)


@config_group.command(name="type_add", description="Add a ticket type you name yourself (e.g. Bug, Purchase)")
@app_commands.describe(name="Name of the ticket type (max 20 characters)")
async def type_add(interaction: discord.Interaction, name: app_commands.Range[str, 1, 20]):
    types = gcfg(interaction.guild.id)["ticket_types"]
    if len(types) >= 25:
        return await interaction.response.send_message("You can have at most 25 ticket types.", ephemeral=True)
    if name.lower() in (t.lower() for t in types):
        return await interaction.response.send_message("That type already exists.", ephemeral=True)
    types.append(name)
    save_config()
    await interaction.response.send_message(f"Added ticket type **{name}**.", ephemeral=True)


@config_group.command(name="type_remove", description="Remove a ticket type")
@app_commands.describe(name="Ticket type to remove")
async def type_remove(interaction: discord.Interaction, name: str):
    types = gcfg(interaction.guild.id)["ticket_types"]
    match = next((t for t in types if t.lower() == name.lower()), None)
    if not match:
        return await interaction.response.send_message("That type doesn't exist.", ephemeral=True)
    types.remove(match)
    save_config()
    await interaction.response.send_message(f"Removed ticket type **{match}**.", ephemeral=True)


@type_remove.autocomplete("name")
async def type_remove_autocomplete(interaction: discord.Interaction, current: str):
    types = gcfg(interaction.guild.id)["ticket_types"]
    return [
        app_commands.Choice(name=t, value=t) for t in types if current.lower() in t.lower()
    ][:25]


# ---------- auto delete ----------
swept_autodelete = False


async def delete_later(message: discord.Message, delay: float):
    """Waits, then deletes the message (skips pinned messages)."""
    await asyncio.sleep(max(delay, 0))
    try:
        fresh = await message.channel.fetch_message(message.id)
        if fresh.pinned:
            return
        await fresh.delete()
    except discord.HTTPException:
        pass  # already deleted or no permission


async def sweep_autodelete():
    """On startup: delete or reschedule messages that were posted while the bot was offline."""
    now = datetime.now(timezone.utc)
    for guild in bot.guilds:
        for cid, delay in gcfg(guild.id)["autodelete"].items():
            channel = guild.get_channel(int(cid))
            if not channel:
                continue
            try:
                async for m in channel.history(limit=100):
                    if m.author.id == bot.user.id or m.pinned:
                        continue
                    age = (now - m.created_at).total_seconds()
                    asyncio.create_task(delete_later(m, delay - age))
            except discord.HTTPException:
                continue


@bot.event
async def on_message(message: discord.Message):
    if message.guild and message.author.id != bot.user.id:
        delay = gcfg(message.guild.id)["autodelete"].get(str(message.channel.id))
        if delay:
            asyncio.create_task(delete_later(message, delay))
    await bot.process_commands(message)


autodelete_group = app_commands.Group(
    name="autodelete",
    description="Automatically delete messages in a channel",
    default_permissions=discord.Permissions(administrator=True),
    guild_only=True,
)


@autodelete_group.command(name="set", description="Delete every message in a channel after a delay")
@app_commands.describe(channel="Channel to clean up", delay="Seconds before messages are deleted (3 to 86000)")
async def autodelete_set(
    interaction: discord.Interaction,
    channel: discord.TextChannel,
    delay: app_commands.Range[int, 3, 86000],
):
    missing = missing_bot_perms(channel, "view_channel", "manage_messages")
    if missing:
        return await interaction.response.send_message(bot_missing_msg(missing), ephemeral=True)

    gcfg(interaction.guild.id)["autodelete"][str(channel.id)] = delay
    save_config()
    await interaction.response.send_message(
        f"🗑️ Messages in {channel.mention} will be deleted after **{delay} seconds**.", ephemeral=True
    )
    await send_log(interaction.guild, log_embed(
        "Auto-Delete Enabled", discord.Color.orange(),
        channel=channel.mention, delay=f"{delay}s", by=interaction.user.mention,
    ))


@autodelete_group.command(name="remove", description="Stop auto-deleting messages in a channel")
@app_commands.describe(channel="Channel to stop cleaning")
async def autodelete_remove(interaction: discord.Interaction, channel: discord.TextChannel):
    ad = gcfg(interaction.guild.id)["autodelete"]
    if str(channel.id) not in ad:
        return await interaction.response.send_message("That channel isn't set to auto-delete.", ephemeral=True)
    del ad[str(channel.id)]
    save_config()
    await interaction.response.send_message(f"✅ Auto-delete turned off for {channel.mention}.", ephemeral=True)
    await send_log(interaction.guild, log_embed(
        "Auto-Delete Disabled", discord.Color.green(),
        channel=channel.mention, by=interaction.user.mention,
    ))


@autodelete_group.command(name="list", description="Show channels with auto-delete enabled")
async def autodelete_list(interaction: discord.Interaction):
    ad = gcfg(interaction.guild.id)["autodelete"]
    if not ad:
        return await interaction.response.send_message("No channels have auto-delete enabled.", ephemeral=True)
    text = "\n".join(f"<#{cid}> — {delay}s" for cid, delay in ad.items())
    await interaction.response.send_message(
        embed=discord.Embed(title="🗑️ Auto-Delete Channels", description=text[:4000], color=EMBED_COLOR),
        ephemeral=True,
    )


bot.tree.add_command(autodelete_group)


# ---------- warnings ----------
@bot.tree.command(name="warn", description="Warn a user and send them the warning in DMs")
@app_commands.describe(user="User to warn", reason="Reason for the warning")
@app_commands.guild_only()
async def warn(interaction: discord.Interaction, user: discord.Member, reason: app_commands.Range[str, 1, 500]):
    if not is_staff(interaction.user):
        return await interaction.response.send_message(NO_PERM_MSG, ephemeral=True)
    if user.bot or is_staff(user):
        return await interaction.response.send_message("You can't warn staff or bots.", ephemeral=True)

    warns = gcfg(interaction.guild.id)["warnings"].setdefault(str(user.id), [])
    warns.append({"reason": reason, "by": interaction.user.id, "time": int(time.time())})
    save_config()

    dm = discord.Embed(
        title="⚠️ You have been warned",
        description=reason,
        color=discord.Color.orange(),
        timestamp=datetime.now(timezone.utc),
    )
    dm.add_field(name="Server", value=interaction.guild.name, inline=True)
    dm.add_field(name="Total warnings", value=str(len(warns)), inline=True)
    dm.set_footer(text="Please follow the server rules.")

    try:
        await user.send(embed=dm)
        dm_status = "DM sent ✅"
    except discord.HTTPException:
        dm_status = "Couldn't DM them (their DMs are closed) ❌"

    await interaction.response.send_message(
        f"⚠️ Warned {user.mention} ({len(warns)} total). {dm_status}", ephemeral=True
    )
    await send_log(interaction.guild, log_embed(
        "User Warned", discord.Color.orange(),
        user=user.mention, by=interaction.user.mention,
        total=len(warns), dm=dm_status, reason=reason[:200],
    ))


@bot.tree.command(name="warnings", description="Show a user's warnings")
@app_commands.describe(user="User to check")
@app_commands.guild_only()
async def warnings(interaction: discord.Interaction, user: discord.User):
    if not is_staff(interaction.user):
        return await interaction.response.send_message(NO_PERM_MSG, ephemeral=True)

    warns = gcfg(interaction.guild.id)["warnings"].get(str(user.id), [])
    if not warns:
        return await interaction.response.send_message(f"{user.mention} has no warnings.", ephemeral=True)

    lines = [
        f"**{i}.** {w['reason']} — by <@{w['by']}> <t:{w['time']}:R>"
        for i, w in enumerate(warns, start=1)
    ]
    embed = discord.Embed(
        title=f"Warnings for {user}",
        description="\n".join(lines)[:4000],
        color=discord.Color.orange(),
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="clearwarnings", description="Clear all warnings for a user")
@app_commands.describe(user="User to clear")
@app_commands.guild_only()
async def clearwarnings(interaction: discord.Interaction, user: discord.User):
    if not is_staff(interaction.user):
        return await interaction.response.send_message(NO_PERM_MSG, ephemeral=True)

    all_warns = gcfg(interaction.guild.id)["warnings"]
    if str(user.id) not in all_warns:
        return await interaction.response.send_message(f"{user.mention} has no warnings.", ephemeral=True)

    del all_warns[str(user.id)]
    save_config()
    await interaction.response.send_message(f"✅ Cleared all warnings for {user.mention}.", ephemeral=True)
    await send_log(interaction.guild, log_embed(
        "Warnings Cleared", discord.Color.green(),
        user=user.mention, by=interaction.user.mention,
    ))


# ---------- blacklist ----------
blacklist_group = app_commands.Group(
    name="blacklist",
    description="Block users from opening tickets",
    guild_only=True,
)


@blacklist_group.command(name="add", description="Blacklist a user from opening tickets")
@app_commands.describe(user="User to blacklist", reason="Why they are being blacklisted")
async def blacklist_add(interaction: discord.Interaction, user: discord.Member, reason: str = "No reason given"):
    if not is_staff(interaction.user):
        return await interaction.response.send_message(NO_PERM_MSG, ephemeral=True)
    if user.bot or is_staff(user):
        return await interaction.response.send_message("You can't blacklist staff or bots.", ephemeral=True)

    bl = gcfg(interaction.guild.id)["blacklist"]
    if str(user.id) in bl:
        return await interaction.response.send_message(f"{user.mention} is already blacklisted.", ephemeral=True)

    bl[str(user.id)] = reason[:200]
    save_config()
    await interaction.response.send_message(f"🚫 Blacklisted {user.mention}.\nReason: {reason[:200]}", ephemeral=True)
    await send_log(interaction.guild, log_embed(
        "User Blacklisted", discord.Color.dark_red(),
        user=user.mention, by=interaction.user.mention, reason=reason[:200],
    ))


@blacklist_group.command(name="remove", description="Remove a user from the blacklist")
@app_commands.describe(user="User to unblacklist")
async def blacklist_remove(interaction: discord.Interaction, user: discord.User):
    if not is_staff(interaction.user):
        return await interaction.response.send_message(NO_PERM_MSG, ephemeral=True)

    bl = gcfg(interaction.guild.id)["blacklist"]
    if str(user.id) not in bl:
        return await interaction.response.send_message(f"{user.mention} isn't blacklisted.", ephemeral=True)

    del bl[str(user.id)]
    save_config()
    await interaction.response.send_message(f"✅ Removed {user.mention} from the blacklist.", ephemeral=True)
    await send_log(interaction.guild, log_embed(
        "User Unblacklisted", discord.Color.green(),
        user=user.mention, by=interaction.user.mention,
    ))


@blacklist_group.command(name="list", description="Show all blacklisted users")
async def blacklist_list(interaction: discord.Interaction):
    if not is_staff(interaction.user):
        return await interaction.response.send_message(NO_PERM_MSG, ephemeral=True)

    bl = gcfg(interaction.guild.id)["blacklist"]
    if not bl:
        return await interaction.response.send_message("Nobody is blacklisted.", ephemeral=True)

    text = "\n".join(f"<@{uid}> — {reason}" for uid, reason in bl.items())
    embed = discord.Embed(title="🚫 Blacklisted Users", description=text[:4000], color=discord.Color.dark_red())
    await interaction.response.send_message(embed=embed, ephemeral=True)


bot.tree.add_command(blacklist_group)
bot.tree.add_command(config_group)


# ---------- other commands ----------
@bot.tree.command(name="roleid", description="Get role IDs (one role, or list all roles)")
@app_commands.describe(role="Leave empty to list every role in the server")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def roleid(interaction: discord.Interaction, role: discord.Role | None = None):
    if role:
        return await interaction.response.send_message(f"{role.mention}\n`{role.id}`", ephemeral=True)

    roles = [r for r in reversed(interaction.guild.roles) if not r.is_default()]
    lines = [f"{r.mention} — `{r.id}`" for r in roles]

    pages, current = [], ""
    for line in lines:
        if len(current) + len(line) + 1 > 3800:
            pages.append(current)
            current = ""
        current += line + "\n"
    if current:
        pages.append(current)

    if not pages:
        return await interaction.response.send_message("No roles found.", ephemeral=True)

    first = discord.Embed(title="Role IDs", description=pages[0], color=EMBED_COLOR)
    await interaction.response.send_message(embed=first, ephemeral=True)
    for p in pages[1:]:
        await interaction.followup.send(embed=discord.Embed(description=p, color=EMBED_COLOR), ephemeral=True)


@bot.tree.command(name="panel", description="Send the ticket panel to this channel")
@app_commands.default_permissions(administrator=True)
@app_commands.guild_only()
async def panel(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🎫 Support Tickets",
        description="Need help? Click the button below to open a ticket and our team will assist you.",
        color=EMBED_COLOR,
    )
    embed.set_footer(text="Please don't open duplicate tickets.")
    await interaction.response.defer(ephemeral=True)

    me = interaction.guild.me or interaction.guild.get_member(bot.user.id)
    perms = interaction.channel.permissions_for(me)
    missing = [
        label for label, ok in (
            ("View Channel", perms.view_channel),
            ("Send Messages", perms.send_messages),
            ("Embed Links", perms.embed_links),
        ) if not ok
    ]
    if missing:
        return await interaction.followup.send(
            f"I can't post the panel in {interaction.channel.mention} — I'm missing: "
            + ", ".join(missing)
            + f". Give {me.mention} those permissions here (or re-invite me with them), then run /panel again.",
            ephemeral=True,
        )

    if perms.manage_messages:
        try:
            async for msg in interaction.channel.history(limit=50):
                if msg.author.id == bot.user.id and msg.embeds and msg.embeds[0].title == "🎫 Support Tickets":
                    await msg.delete()
        except discord.Forbidden:
            pass

    try:
        await interaction.channel.send(embed=embed, view=OpenTicketView())
    except discord.Forbidden as exc:
        return await interaction.followup.send(
            f"Discord refused the panel post (403, missing permissions): {exc.text or exc}. "
            "Check my role's permissions in this channel, then run /panel again.",
            ephemeral=True,
        )
    await interaction.followup.send("Panel sent ✅", ephemeral=True)


@bot.tree.command(name="add", description="Add a user to this ticket")
@app_commands.describe(user="User to add")
@app_commands.guild_only()
async def add_user(interaction: discord.Interaction, user: discord.Member):
    if not is_ticket(interaction.channel) or not is_staff(interaction.user):
        return await interaction.response.send_message(NO_PERM_MSG, ephemeral=True)
    await interaction.channel.set_permissions(user, view_channel=True, send_messages=True, read_message_history=True)
    await interaction.response.send_message(f"Added {user.mention} to the ticket.")


@bot.tree.command(name="remove", description="Remove a user from this ticket")
@app_commands.describe(user="User to remove")
@app_commands.guild_only()
async def remove_user(interaction: discord.Interaction, user: discord.Member):
    if not is_ticket(interaction.channel) or not is_staff(interaction.user):
        return await interaction.response.send_message(NO_PERM_MSG, ephemeral=True)
    await interaction.channel.set_permissions(user, overwrite=None)
    await interaction.response.send_message(f"Removed {user.mention} from the ticket.")


if __name__ == "__main__":
    bot.run(TOKEN)
