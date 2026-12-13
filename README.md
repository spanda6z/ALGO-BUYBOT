# Algorand Community Bot

Telegram bot for Algorand projects: buy alerts for any ASA + group moderation
(captcha, anti-scam, anti-link, anti-flood, warnings). Standard library only.

## Run
1. Create a bot with @BotFather, then /setprivacy -> Disable
2. Add it to your group as admin
3. Set Railway variables:
   - TELEGRAM_BOT_TOKEN = your Telegram bot token
   - BUY_CHANNEL = @AlgoScopeAlerts
   - TRENDING_CHANNEL = your trending channel username (without @)
   - CHANNEL_MIN_USD = 50
   - PROMO_WALLET = your Algorand receiving address (promotion payments)
   - PROMO_PRICES = 24:500,72:1200,168:2400
4. Start with the repository Procfile (python promo.py). The bot posts channel alerts for buys worth at least $50.

Test the logic offline: python3 algo_modbot.py --selftest

## Commands
Mod (admins): /warn /unwarn /warns /mute /unmute /ban /unban /kick /del
/settings /toggle /warnlimit /warnaction /allow /unallow /badword /setwelcome /setrules
Buys (admins): /add <asset_id> /remove /list /setchart /setwebsite /setmin /setemoji
Anyone: /rules /help

Alerts and moderation only. The bot never trades. Not financial advice.
