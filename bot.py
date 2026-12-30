"""PSX tracker: one private category per user, shared by all of that user's Roblox accounts."""
import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import tasks

TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()
GUILD_ID = os.environ.get("GUILD_ID", "").strip()
if not TOKEN or not GUILD_ID.isdigit():
    sys.exit("Set DISCORD_TOKEN and GUILD_ID (numbers only) before starting the bot.")
GUILD = discord.Object(id=int(GUILD_ID))
NOTIFIER_URL = os.environ.get("NOTIFIER_URL", "").strip()
DB_FILE = Path(__file__).with_name("accounts.json")
OFFLINE_AFTER = 200  # seconds; the script beats every 20
CHANNELS = ("huges", "merchant", "alerts", "status", "commands")
HOOKED = ("huges", "merchant", "alerts", "status")
FEATURES = {"huge": "Huge pets", "merchant": "Merchant", "inventory": "Inventory full",
            "disconnect": "Disconnect", "offline": "Offline alert", "ping": "Ping me"}

users: dict[str, dict] = json.loads(DB_FILE.read_text(encoding="utf-8")) if DB_FILE.exists() else {}
last_beat: dict[tuple[str, str], float] = {}  # (user id, account); memory only, so restarts raise no alerts
merchant_seen: dict[tuple, float] = {}
lock = asyncio.Lock()


def save() -> None:
    tmp = DB_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(users, indent=2), encoding="utf-8")
    tmp.replace(DB_FILE)


def owner_of(kind: str, webhook_id: int) -> str | None:
    return next((u for u, r in users.items() if r["hooks"].get(kind) == webhook_id), None)


def is_on(user_id: str, account: str, feature: str) -> bool:
    record = users[user_id]
    own = record["accounts"].get(account, {}).get("settings", {})
    return own.get(feature, record["settings"].get(feature, True))


def settings_text(user_id: str, account: str) -> str:
    # notifier.lua parses these "name: on/off" lines
    return "\n".join(f"{f}: {'on' if is_on(user_id, account, f) else 'off'}" for f in FEATURES)


def account_name(content: str) -> str | None:
    match = re.search(r"Online as (\w+)", content)
    return match.group(1) if match else None


def totals(contents: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for content in contents:
        for name, value in re.findall(r"^([^:\n]+): ([\d,]+)$", content, re.M):
            out[name] = out.get(name, 0) + int(value.replace(",", ""))
    return out


async def push_settings(user_id: str, account: str) -> None:
    record = users[user_id]
    message = record["accounts"].get(account, {}).get("message")
    channel = bot.get_channel(record["channels"]["status"])
    if not message or channel is None:
        return
    try:
        hook = next((h for h in await channel.webhooks() if h.id == record["hooks"]["status"]), None)
        if hook is not None:
            embed = discord.Embed(title="Alert settings", description=settings_text(user_id, account))
            await hook.edit_message(message, embed=embed)
    except discord.HTTPException as error:
        print(f"settings update failed for {account}: {error}")


class Bot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents(guilds=True, guild_messages=True, message_content=True)
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self) -> None:
        self.tree.copy_global_to(guild=GUILD)
        await self.tree.sync(guild=GUILD)
        watch_heartbeats.start()

    async def on_ready(self) -> None:
        print(f"Logged in as {self.user}. Type /setup in your server.")

    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        webhook_id = payload.data.get("webhook_id")
        content = payload.data.get("content") or ""
        account = account_name(content)
        user_id = owner_of("status", int(webhook_id)) if webhook_id else None
        if user_id is None or account is None:
            return
        entry = users[user_id]["accounts"].setdefault(account, {"settings": {}})
        # our own settings edit leaves the content unchanged and must not count as a heartbeat
        if entry.get("content") != content:
            entry["content"], entry["message"] = content, payload.message_id
            last_beat[(user_id, account)] = time.monotonic()
            save()
            embeds = payload.data.get("embeds") or [{}]
            if embeds[0].get("description") != settings_text(user_id, account):
                await push_settings(user_id, account)

    async def on_message(self, message: discord.Message) -> None:
        if not message.webhook_id or not message.embeds:
            return
        embed = message.embeds[0]
        footer = (embed.footer.text or "").split(" | ")
        user_id = owner_of("alerts", message.webhook_id)
        if user_id and "Disconnected" in (embed.title or ""):
            last_beat.pop((user_id, footer[0]), None)  # already reported by the script
        user_id = owner_of("merchant", message.webhook_id)
        if user_id is None or len(footer) < 2:
            return
        now = time.monotonic()
        key = (user_id, footer[1], embed.title, embed.description)  # footer[1] is the game server
        if now - merchant_seen.get(key, -1e9) < 600:
            try:
                hook = next((h for h in await message.channel.webhooks() if h.id == message.webhook_id), None)
                if hook is not None:
                    await hook.delete_message(message.id)
            except discord.HTTPException as error:
                print(f"could not remove duplicate merchant: {error}")
        else:
            merchant_seen[key] = now


bot = Bot()


def private(guild: discord.Guild, member: discord.Member, can_talk: bool) -> dict:
    return {guild.default_role: discord.PermissionOverwrite(view_channel=False),
            member: discord.PermissionOverwrite(view_channel=True, send_messages=can_talk,
                                                read_message_history=True),
            guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                  manage_webhooks=True)}


def instructions(user_id: str, urls: dict[str, str]) -> str:
    lines = ["getgenv().PSX_WEBHOOKS = {"]
    lines += [f'    {kind} = "{url}",' for kind, url in urls.items()]
    lines += ["}", f'getgenv().PSX_DISCORD_ID = "{user_id}"']
    lines.append(f'loadstring(game:HttpGet("{NOTIFIER_URL}"))()' if NOTIFIER_URL
                 else "-- paste the whole of notifier.lua below")
    return ("Run this on every account. Keep it secret.\n```lua\n" + "\n".join(lines) + "\n```")


async def build(guild: discord.Guild, member: discord.Member, fresh_hooks: bool) -> dict[str, str]:
    """Creates whatever is missing and returns the webhook links."""
    user_id = str(member.id)
    record = users.setdefault(user_id, {"channels": {}, "hooks": {}, "settings": {}, "accounts": {}})
    category = guild.get_channel(record.get("category", 0))
    if category is None:
        category = await guild.create_category(f"psx-{member.name}", overwrites=private(guild, member, False))
        record["category"] = category.id
        save()
    urls = {}
    for kind in CHANNELS:
        channel = guild.get_channel(record["channels"].get(kind, 0))
        if channel is None:
            channel = await guild.create_text_channel(
                kind, category=category, overwrites=private(guild, member, kind == "commands"))
            record["channels"][kind] = channel.id
            save()
        if kind not in HOOKED:
            continue
        hooks = [h for h in await channel.webhooks() if h.user and h.user.id == bot.user.id]
        if fresh_hooks:
            for old in hooks:
                await old.delete()
            hooks = []
        hook = hooks[0] if hooks else await channel.create_webhook(name="PSX Tracker")
        record["hooks"][kind] = hook.id
        urls[kind] = hook.url
        save()
    return urls


async def send_links(interaction: discord.Interaction, fresh_hooks: bool) -> None:
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        async with lock:
            urls = await build(interaction.guild, interaction.user, fresh_hooks)
    except discord.HTTPException as error:
        await interaction.followup.send(f"Discord refused: {error}. Check the bot's permissions.", ephemeral=True)
        return
    await interaction.followup.send(instructions(str(interaction.user.id), urls), ephemeral=True)


@bot.tree.command(description="Create your tracker category")
@app_commands.guild_only()
async def setup(interaction: discord.Interaction) -> None:
    await send_links(interaction, False)


@bot.tree.command(description="Replace your webhooks if they leaked")
@app_commands.guild_only()
async def newwebhook(interaction: discord.Interaction) -> None:
    await send_links(interaction, True)


async def account_choices(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    names = users.get(str(interaction.user.id), {}).get("accounts", {})
    return [app_commands.Choice(name=n, value=n) for n in names if current.lower() in n.lower()][:25]


@bot.tree.command(description="Turn an alert on or off")
@app_commands.guild_only()
@app_commands.describe(account="Leave empty for all accounts")
@app_commands.autocomplete(account=account_choices)
@app_commands.choices(
    feature=[app_commands.Choice(name="Everything", value="all")]
    + [app_commands.Choice(name=label, value=name) for name, label in FEATURES.items()],
    state=[app_commands.Choice(name="on", value="on"), app_commands.Choice(name="off", value="off")])
async def toggle(interaction: discord.Interaction, feature: app_commands.Choice[str],
                 state: app_commands.Choice[str], account: str | None = None) -> None:
    await interaction.response.defer(ephemeral=True, thinking=True)
    user_id = str(interaction.user.id)
    record = users.get(user_id)
    if record is None or (account and account not in record["accounts"]):
        await interaction.followup.send("Unknown account, or run /setup first.", ephemeral=True)
        return
    async with lock:
        for name in FEATURES if feature.value == "all" else [feature.value]:
            if account:
                record["accounts"][account]["settings"][name] = state.value == "on"
            else:
                record["settings"][name] = state.value == "on"
                for entry in record["accounts"].values():
                    entry["settings"].pop(name, None)
        save()
    for name in [account] if account else list(record["accounts"]):
        await push_settings(user_id, name)
    await interaction.followup.send(
        f"{feature.name}: **{state.value}** for {account or 'all accounts'}.", ephemeral=True)


@bot.tree.command(name="settings", description="Show which alerts are on")
@app_commands.guild_only()
async def show_settings(interaction: discord.Interaction) -> None:
    user_id = str(interaction.user.id)
    if user_id not in users:
        await interaction.response.send_message("Run /setup first.", ephemeral=True)
        return
    blocks = []
    for account in list(users[user_id]["accounts"]) or [""]:
        marks = " · ".join(f"{'✅' if is_on(user_id, account, f) else '❌'} {label}"
                           for f, label in FEATURES.items())
        blocks.append(f"**{account or 'All accounts'}**\n{marks}")
    await interaction.response.send_message("\n".join(blocks)[:2000], ephemeral=True)


@bot.tree.command(description="Show what your accounts have")
@app_commands.guild_only()
@app_commands.describe(account="Leave empty for all accounts plus totals")
@app_commands.autocomplete(account=account_choices)
async def stats(interaction: discord.Interaction, account: str | None = None) -> None:
    accounts = users.get(str(interaction.user.id), {}).get("accounts", {})
    chosen = {n: e for n, e in accounts.items() if account in (None, n) and e.get("content")}
    if not chosen:
        await interaction.response.send_message("No stats yet. Run the script and wait a minute.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    for entry in chosen.values():
        await interaction.followup.send(entry["content"][:2000], ephemeral=True)
    if len(chosen) > 1:
        summed = totals([e["content"] for e in chosen.values()])
        text = "\n".join(f"{name}: {value:,}" for name, value in summed.items())
        await interaction.followup.send(f"**Totals, {len(chosen)} accounts**\n{text}"[:2000], ephemeral=True)


@tasks.loop(seconds=30)
async def watch_heartbeats() -> None:
    now = time.monotonic()
    for key, seen in list(last_beat.items()):
        if now - seen < OFFLINE_AFTER:
            continue
        del last_beat[key]
        user_id, account = key
        channel = bot.get_channel(users[user_id]["channels"].get("alerts", 0))
        if channel is None or not is_on(user_id, account, "offline"):
            continue
        try:
            await channel.send(
                f"<@{user_id}> 🔴 **{account}**: no heartbeat. The game closed, crashed or lost connection.",
                allowed_mentions=discord.AllowedMentions(users=is_on(user_id, account, "ping")))
        except discord.HTTPException as error:
            print(f"alert failed for {account}: {error}")


@watch_heartbeats.before_loop
async def before_watch() -> None:
    await bot.wait_until_ready()


if __name__ == "__main__":
    bot.run(TOKEN)
