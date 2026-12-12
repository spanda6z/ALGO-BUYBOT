# Algorand Community Bot

Telegram bot for Algorand projects: buy alerts for any ASA + group moderation
(captcha, anti-scam, anti-link, anti-flood, warnings). Standard library only.

## Run
1. Create a bot with @BotFather, then /setprivacy -> Disable
2. Add it to your group as admin
3. export TELEGRAM_BOT_TOKEN="..."
4. python3 algo_modbot.py

Test the logic offline: python3 algo_modbot.py --selftest

## Commands
Mod (admins): /warn /unwarn /warns /mute /unmute /ban /unban /kick /del
/settings /toggle /warnlimit /warnaction /allow /unallow /badword /setwelcome /setrules
Buys (admins): /add <asset_id> /remove /list /setchart /setwebsite /setmin /setemoji
Anyone: /rules /help

Alerts and moderation only. The bot never trades. Not financial advice.
