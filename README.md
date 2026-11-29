# MePhone Stories

Separate Telegram Stories worker. Publishes one photo story per connected, explicitly allowlisted account. No channel posts, AI, or account passwords.

## Railway configuration
Use one replica and a persistent volume mounted at `/data`. Set `TELEGRAM_BOT_TOKEN`, `ALLOWED_USER_IDS` (operator IDs), `STORY_ACCOUNT_IDS` (target account IDs), `DATABASE_PATH`, `STORY_ACTIVE_PERIOD` and `STORY_INTERVAL_SECONDS` as shown in `.env.example`. Never commit credentials or account IDs. The worker can start before target accounts are configured but will not publish stories until an allowlisted account grants permission.

Enable Secretary/Business Mode in BotFather. Each target account sends `/id` to the bot, then its numeric ID must be added to `STORY_ACCOUNT_IDS` in Railway. Connect the bot via Telegram account settings and grant story management permission. Reconnect after allowlisting if previously connected. Operators send `/start` and use Storylar navbati to inspect the queue. Test with one photo before submitting albums.

Default: 24-hour photo stories, consecutive uploads, padded 1080x1920 images, no caption. Pending jobs are persistent; stop cancels unsent jobs, not already published stories. Failed or ambiguous uploads are not blindly retried. Telegram account-specific limits apply.

API: https://core.telegram.org/bots/api#poststory
