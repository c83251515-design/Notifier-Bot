"""PSX tracker: one private category per user, shared by all of that user's Roblox accounts."""
import asyncio
import io
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

import extras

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
            "disconnect": "Disconnect", "offline": "Offline alert", "ping": "Ping me",
            "stuck": "Stuck alert", "summary": "Hourly summary", "daily": "Daily report",
            "antiafk": "Anti-AFK", "rejoin": "Auto rejoin", "update": "Game update",
            "hatch": "Hatching stopped", "online": "Back online", "lowcoins": "Low egg currency",
            "morning": "Morning summary"}
LOW_EGGS = 500  # warn when the currency buys fewer eggs than this
PERIODS = {"summary": ("Last hour", 3600), "daily": ("Daily report", 86400)}
STUCK_AFTER = 600
SAMPLE_EVERY, SAMPLES = 600, 1008  # one graph point per 10 minutes, 7 days

users: dict[str, dict] = json.loads(DB_FILE.read_text(encoding="utf-8")) if DB_FILE.exists() else {}
last_beat: dict[tuple[str, str], float] = {}  # (user id, account); memory only, so restarts raise no alerts
merchant_seen: dict[tuple, float] = {}
activity_seen: dict[tuple[str, str], list] = {}  # [signature, since, already alerted]
low_alerted: set[tuple[str, str]] = set()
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


def is_quiet(user_id: str) -> bool:
    quiet = users[user_id].get("quiet")
    if not quiet:
        return False
    hour = (datetime.now(timezone.utc) + timedelta(hours=quiet["offset"])).hour
    return extras.in_quiet(hour, quiet["start"], quiet["end"])


def may_ping(user_id: str, account: str) -> bool:
    return is_on(user_id, account, "ping") and not is_quiet(user_id)


def settings_text(user_id: str, account: str) -> str:
    # notifier.lua parses these "name: on/off" lines
    lines = [f"{f}: {'on' if is_on(user_id, account, f) else 'off'}" for f in FEATURES if f != "ping"]
    lines.append(f"ping: {'on' if may_ping(user_id, account) else 'off'}")
    if is_quiet(user_id) and users[user_id]["quiet"]["huges"] and is_on(user_id, account, "ping"):
        lines.append("hugeping: on")
    if users[user_id].get("watch"):
        lines.append("watch: " + "|".join(users[user_id]["watch"]))
    command = users[user_id]["accounts"].get(account, {}).get("cmd")
    if command:
        lines.append(f"cmd: {command}")
    return "\n".join(lines)


def account_name(content: str) -> str | None:
    match = re.search(r"Online as (\w+)", content)
    return match.group(1) if match else None


def totals(contents: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for content in contents:
        for name, value in re.findall(r"^([^:\n]+): ([\d,]+)$", content, re.M):
            if name == "Game":
                continue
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


async def alert(user_id: str, account: str, title: str, text: str, ping: bool) -> bool:
    channel = bot.get_channel(users[user_id]["channels"].get("alerts", 0))
    if channel is None:
        return False
    mention = ping and may_ping(user_id, account)
    try:
        await channel.send(f"<@{user_id}>" if mention else None,
                           embed=discord.Embed(title=title, description=text[:4000]),
                           allowed_mentions=discord.AllowedMentions(users=mention))
    except discord.HTTPException as error:
        print(f"alert failed for {account}: {error}")
        return False
    return True


def current_values(user_id: str) -> dict[str, dict[str, int]]:
    accounts = users.get(user_id, {}).get("accounts", {})
    return {n: extras.parse(e["content"]) for n, e in accounts.items() if e.get("content")}


async def check_beat(user_id: str, account: str, previous: str) -> None:
    key, now = (user_id, account), time.monotonic()
    entry = users[user_id]["accounts"][account]
    values = extras.parse(entry["content"])
    if values.get("Game"):
        users[user_id]["game"] = values["Game"]

    history = entry.setdefault("history", [])
    if not history or time.time() - history[-1][0] >= SAMPLE_EVERY:
        history.append([int(time.time()), extras.currencies(values)])
        del history[:-SAMPLES]

    date = datetime.now(timezone.utc).date().isoformat()
    entry["today"] = extras.add_today(entry.get("today", {}), date, extras.parse(previous), values)

    went = entry.pop("offline_since", None)
    if went and is_on(user_id, account, "online"):
        await alert(user_id, account, f"🟢 {account} is back online",
                    f"It was offline for about {max(1, int((time.time() - went) / 60))} minutes.", False)

    left = values.get("Egg left")
    if left is None or left >= LOW_EGGS * 2:
        entry.pop("low_coins", None)
    elif left < LOW_EGGS and not entry.get("low_coins") and is_on(user_id, account, "lowcoins"):
        entry["low_coins"] = await alert(user_id, account, f"🪙 {account}: egg currency running low",
                                         f"Enough for about {left:,} more eggs.", True)

    signature = extras.activity(values)
    state = activity_seen.get(key)
    if state is None or state[0] != signature:
        activity_seen[key] = [signature, now, False]
    elif not state[2] and now - state[1] >= STUCK_AFTER and is_on(user_id, account, "stuck"):
        state[2] = await alert(user_id, account, f"⚠️ {account} looks stuck",
                               "Pet and egg counts have not changed for 10 minutes.", True)

    if not extras.low_inventory(values):
        if values.get("Pets", 0) < values.get("Slots", 0) * 0.85:
            low_alerted.discard(key)
    elif key not in low_alerted and is_on(user_id, account, "inventory"):
        if await alert(user_id, account, f"📦 {account}: inventory almost full",
                       f"{values['Pets']:,}/{values['Slots']:,}", True):
            low_alerted.add(key)

    for goal in list(users[user_id].get("goals", [])):
        if goal["account"] not in (None, account):
            continue
        names = [goal["account"]] if goal["account"] else list(users[user_id]["accounts"])
        everyone = current_values(user_id)
        have = sum(everyone.get(n, {}).get(goal["currency"], 0) for n in names)
        if have >= goal["amount"] and await alert(
                user_id, account, "🎯 Goal reached",
                f"{goal['account'] or 'All accounts'}: {have:,} {goal['currency']}", True):
            users[user_id]["goals"].remove(goal)


class Bot(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents(guilds=True, guild_messages=True, message_content=True)
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self) -> None:
        self.tree.copy_global_to(guild=GUILD)
        await self.tree.sync(guild=GUILD)
        watch_heartbeats.start()
        watch_updates.start()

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
            previous = entry.get("content", "")
            entry["content"], entry["message"] = content, payload.message_id
            last_beat[(user_id, account)] = time.monotonic()
            await check_beat(user_id, account, previous)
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
            if footer[0] in users[user_id]["accounts"]:
                users[user_id]["accounts"][footer[0]]["offline_since"] = time.time()
                save()
        user_id = owner_of("huges", message.webhook_id)
        found = re.search(r"Eggs since last huge: ([\d,]+)", embed.description or "")
        if user_id and found and footer[0] in users[user_id]["accounts"]:
            counts = users[user_id]["accounts"][footer[0]].setdefault("luck", [])
            counts.append(int(found[1].replace(",", "")))
            del counts[:-500]
            save()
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


async def send_morning() -> None:
    """Remembers each account when quiet hours start and reports once when they end."""
    for user_id, record in users.items():
        if is_quiet(user_id):
            night = record.setdefault("night", {})
            for account, values in current_values(user_id).items():
                if (user_id, account) in last_beat and account not in night:
                    night[account] = values
                    save()
            continue
        night = record.pop("night", None)
        if not night:
            continue
        now = current_values(user_id)
        blocks = [f"**{a}**{'' if (user_id, a) in last_beat else ' (offline now)'}\n{extras.report(old, now[a])}"
                  for a, old in night.items() if a in now and is_on(user_id, a, "morning")]
        if blocks:
            await alert(user_id, "", "🌅 While you were away", "\n\n".join(blocks), False)
        save()


@bot.tree.command(description="No pings during these hours; leave both hours empty to turn off")
@app_commands.guild_only()
@app_commands.describe(start="Hour you go to sleep, 0-23", end="Hour you wake up, 0-23",
                       utc_offset="Italy is 1 in winter, 2 in summer", huges="Still ping for huge pets")
async def quiet(interaction: discord.Interaction, start: app_commands.Range[int, 0, 23] | None = None,
                end: app_commands.Range[int, 0, 23] | None = None,
                utc_offset: app_commands.Range[int, -12, 14] = 1, huges: bool = True) -> None:
    user_id = str(interaction.user.id)
    if user_id not in users:
        await interaction.response.send_message("Run /setup first.", ephemeral=True)
        return
    if start is None or end is None or start == end:
        users[user_id].pop("quiet", None)
        text = "Quiet hours off."
    else:
        users[user_id]["quiet"] = {"start": start, "end": end, "offset": utc_offset, "huges": huges}
        text = f"Quiet from {start}:00 to {end}:00. Huge pings: {'on' if huges else 'off'}."
    save()
    await interaction.response.send_message(text, ephemeral=True)


@bot.tree.command(description="How many eggs your huges took")
@app_commands.guild_only()
async def luck(interaction: discord.Interaction) -> None:
    accounts = users.get(str(interaction.user.id), {}).get("accounts", {})
    lines = [f"**{n}**: {extras.luck(e['luck'])}" for n, e in accounts.items() if e.get("luck")]
    everything = [c for e in accounts.values() for c in e.get("luck", [])]
    if len(lines) > 1:
        lines.append(f"**All**: {extras.luck(everything)}")
    await interaction.response.send_message(
        "\n".join(lines)[:2000] or "No huge has been counted yet.", ephemeral=True)


@bot.tree.command(description="Rank your accounts by today's hatching")
@app_commands.guild_only()
async def leaderboard(interaction: discord.Interaction) -> None:
    accounts = users.get(str(interaction.user.id), {}).get("accounts", {})
    date = datetime.now(timezone.utc).date().isoformat()
    rows = sorted(((e["today"]["huges"], e["today"]["eggs"], n) for n, e in accounts.items()
                   if e.get("today", {}).get("date") == date), reverse=True)
    text = "\n".join(f"{i}. **{n}**: {h} huges, {eggs:,} eggs" for i, (h, eggs, n) in enumerate(rows, 1))
    await interaction.response.send_message(
        f"Today (UTC)\n{text}"[:2000] if rows else "Nothing hatched today yet.", ephemeral=True)


async def send_reports() -> None:
    for user_id, account in list(last_beat):
        entry = users[user_id]["accounts"][account]
        for feature, (title, period) in PERIODS.items():
            base = entry.setdefault("base", {}).get(feature)
            values = extras.parse(entry["content"])
            if base and time.time() - base[0] < period:
                continue
            # a base much older than the period comes from a long break, so only restart from here
            silenced = feature == "summary" and is_quiet(user_id) and is_on(user_id, account, "morning")
            if base and time.time() - base[0] < period * 1.5 and is_on(user_id, account, feature) and not silenced:
                await alert(user_id, account, f"📊 {title}: {account}", extras.report(base[1], values), False)
            entry["base"][feature] = [time.time(), values]
            save()


@bot.tree.command(description="Ping me when a currency reaches an amount")
@app_commands.guild_only()
@app_commands.describe(currency="For example Diamonds", amount="For example 500m or 1b, 0 removes it",
                       account="Leave empty to add up all accounts")
@app_commands.autocomplete(account=account_choices)
async def goal(interaction: discord.Interaction, currency: str, amount: str, account: str | None = None) -> None:
    user_id = str(interaction.user.id)
    record, number = users.get(user_id), extras.parse_amount(amount)
    if record is None or number is None or (account and account not in record["accounts"]):
        await interaction.response.send_message("Check the amount and account, and run /setup first.", ephemeral=True)
        return
    goals = record.setdefault("goals", [])
    goals[:] = [g for g in goals if (g["currency"], g["account"]) != (currency, account)]
    if number:
        goals.append({"currency": currency, "amount": number, "account": account})
    save()
    listed = "\n".join(f"{g['currency']}: {g['amount']:,} ({g['account'] or 'all'})" for g in goals)
    await interaction.response.send_message(listed[:2000] or "No goals.", ephemeral=True)


@goal.autocomplete("currency")
async def currency_choices(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    names = {"Diamonds"}
    for values in current_values(str(interaction.user.id)).values():
        names |= extras.currencies(values).keys()
    return [app_commands.Choice(name=n, value=n) for n in sorted(names) if current.lower() in n.lower()][:25]


@bot.tree.command(description="All huge pets on your accounts")
@app_commands.guild_only()
async def huges(interaction: discord.Interaction) -> None:
    total, lines = 0, []
    for account, values in current_values(str(interaction.user.id)).items():
        found = extras.huges(values)
        if found:
            total += sum(found.values())
            lines.append(f"**{account}**")
            lines += [f"{name} x{count}" for name, count in found.items()]
    text = f"Total: {total}\n" + "\n".join(lines) if lines else "No huge pets found."
    await interaction.response.send_message(text[:2000], ephemeral=True)


@bot.tree.command(description="Chart of a currency over the last 7 days")
@app_commands.guild_only()
@app_commands.autocomplete(account=account_choices, currency=currency_choices)
async def graph(interaction: discord.Interaction, account: str, currency: str = "Diamonds") -> None:
    history = users.get(str(interaction.user.id), {}).get("accounts", {}).get(account, {}).get("history", [])
    points = [(t, values.get(currency, 0)) for t, values in history if t >= time.time() - 7 * 86400]
    if len(points) < 2:
        await interaction.response.send_message("Not enough data yet. Try again in 20 minutes.", ephemeral=True)
        return
    values = [v for _, v in points]
    text = (f"**{account}, {currency}**\n<t:{points[0][0]}:f> to <t:{points[-1][0]}:f>\n"
            f"Low {min(values):,} · High {max(values):,} · Now {values[-1]:,}")
    await interaction.response.send_message(
        text, file=discord.File(io.BytesIO(extras.chart(points)), "graph.png"), ephemeral=True)


async def send_command(interaction: discord.Interaction, account: str, name: str) -> None:
    user_id = str(interaction.user.id)
    if (user_id, account) not in last_beat:
        await interaction.response.send_message(f"{account} is not online.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    users[user_id]["accounts"][account]["cmd"] = f"{name} {time.time_ns()}"
    save()
    await push_settings(user_id, account)
    await interaction.followup.send(f"Sent **{name}** to {account}. It can take 30 seconds.", ephemeral=True)


@bot.tree.command(description="Make an account rejoin the game")
@app_commands.guild_only()
@app_commands.autocomplete(account=account_choices)
async def rejoin(interaction: discord.Interaction, account: str) -> None:
    await send_command(interaction, account, "rejoin")


@bot.tree.command(description="Make an account leave the game")
@app_commands.guild_only()
@app_commands.autocomplete(account=account_choices)
async def stop(interaction: discord.Interaction, account: str) -> None:
    await send_command(interaction, account, "stop")


@bot.tree.command(description="List an account's best pets")
@app_commands.guild_only()
@app_commands.autocomplete(account=account_choices)
async def inventory(interaction: discord.Interaction, account: str) -> None:
    await send_command(interaction, account, "inventory")


@bot.tree.command(description="Ping me for a pet by name")
@app_commands.guild_only()
@app_commands.describe(pet="Part of the name; empty shows the list", remove="Remove it instead")
async def watch(interaction: discord.Interaction, pet: str = "", remove: bool = False) -> None:
    user_id = str(interaction.user.id)
    if user_id not in users:
        await interaction.response.send_message("Run /setup first.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    names = users[user_id].setdefault("watch", [])
    pet = pet.strip().lower().replace("|", "")[:40]
    if pet and remove and pet in names:
        names.remove(pet)
    elif pet and not remove and pet not in names and len(names) < 20:
        names.append(pet)
    save()
    for account in list(users[user_id]["accounts"]):
        await push_settings(user_id, account)
    await interaction.followup.send("Watching: " + (", ".join(names) or "nothing"), ephemeral=True)


@bot.tree.command(description="Currency earned per hour by each account")
@app_commands.guild_only()
@app_commands.autocomplete(currency=currency_choices)
async def earnings(interaction: discord.Interaction, currency: str = "Diamonds",
                   hours: app_commands.Range[int, 1, 168] = 1) -> None:
    accounts = users.get(str(interaction.user.id), {}).get("accounts", {})
    rates = []
    for name, entry in accounts.items():
        rate = extras.per_hour(entry.get("history", []), currency, time.time() - hours * 3600 - SAMPLE_EVERY)
        if rate is not None:
            rates.append((rate, name))
    text = "\n".join(f"{name}: {rate:+,.0f}/h" for rate, name in sorted(rates, reverse=True))
    await interaction.response.send_message(
        f"**{currency} per hour**\n{text}"[:2000] if rates else "Not enough data yet.", ephemeral=True)


@tasks.loop(seconds=30)
async def watch_heartbeats() -> None:
    await send_reports()
    await send_morning()
    now = time.monotonic()
    for key, seen in list(last_beat.items()):
        if now - seen < OFFLINE_AFTER:
            continue
        del last_beat[key]
        activity_seen.pop(key, None)
        users[key[0]]["accounts"][key[1]]["offline_since"] = time.time()
        save()
        user_id, account = key
        channel = bot.get_channel(users[user_id]["channels"].get("alerts", 0))
        if channel is None or not is_on(user_id, account, "offline"):
            continue
        try:
            await channel.send(
                f"<@{user_id}> 🔴 **{account}**: no heartbeat. The game closed, crashed or lost connection.",
                allowed_mentions=discord.AllowedMentions(users=may_ping(user_id, account)))
        except discord.HTTPException as error:
            print(f"alert failed for {account}: {error}")


async def game_updated(universe: int) -> str | None:
    """Roblox's last-updated time for the game, or None if it could not be read."""
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
            async with session.get(f"https://games.roblox.com/v1/games?universeIds={universe}") as response:
                response.raise_for_status()
                return (await response.json())["data"][0]["updated"]
    except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, IndexError, ValueError) as error:
        print(f"update check failed: {error!r}")
        return None


@tasks.loop(minutes=5)
async def watch_updates() -> None:
    for user_id, record in list(users.items()):
        if not record.get("game"):
            continue
        updated = await game_updated(record["game"])
        if updated is None or updated == record.get("game_updated"):
            continue
        # the first reading is only remembered
        if record.get("game_updated") and is_on(user_id, "", "update"):
            if not await alert(user_id, "", "🆕 Game update released",
                               "Pet Simulator X was just updated. Rejoin your accounts to get it.", True):
                continue
        record["game_updated"] = updated
        save()


@watch_updates.before_loop
async def before_updates() -> None:
    await bot.wait_until_ready()


@watch_heartbeats.before_loop
async def before_watch() -> None:
    await bot.wait_until_ready()


if __name__ == "__main__":
    bot.run(TOKEN)
