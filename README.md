# PSX tracker

One private Discord category per user (huges, merchant, alerts, status, commands), shared by all accounts.

1. Developer Portal, your app, Bot: turn on **Message Content Intent**.
2. Bot permissions: View Channels, Manage Channels, Manage Roles, Manage Webhooks, Send Messages,
   Read Message History, Embed Links.
3. `py -m venv .venv`, then `.\.venv\Scripts\pip install -r requirements.txt`
4. Set `$env:DISCORD_TOKEN`, `$env:GUILD_ID`, `$env:NOTIFIER_URL`, then `.\.venv\Scripts\python bot.py`
5. `/setup` in your server, then run the given lines on every account.

Commands: `/setup`, `/newwebhook`, `/toggle`, `/settings`, `/stats`.
