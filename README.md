# MePhone Stories V3

## Final operating order
1. One authorized administrator sends product photos only to MePhone Poster. No further action is needed.
2. Poster recognizes the product, uses the approved price list and publishes the channel post on its existing schedule.
3. Stories independently receives each new photo channel_post from SOURCE_CHANNEL_ID, parses all five published price amounts and queues the same photo for every currently connected, authorized account.
4. Each story preserves the full-screen 10-second video format, 24-hour lifetime, lower-left pricing and small transparent link to its own publishing account's public username.
5. Dedupe by channel ID and message ID, then by photo and account. No stories for incomplete price posts, unrelated channels or edited posts. No backfill of historical posts. No direct photo submissions while channel mode is enabled.

## Configuration
Railway persistent volume at /data. Variables: TELEGRAM_BOT_TOKEN, ALLOWED_USER_IDS, STORY_ACCOUNT_IDS, SOURCE_CHANNEL_ID, DATABASE_PATH, STORY_ACTIVE_PERIOD, STORY_INTERVAL_SECONDS. OPENAI_API_KEY only needed in legacy direct mode. Never commit secrets or private account IDs. Add the Stories bot to the source channel as admin with minimal permissions, without permission to publish or delete channel posts. Each story account must explicitly connect the bot, grant Manage Stories, have a public username and be allowlisted. New accounts receive future posts only. Validate with a fresh successful Poster channel publication; Telegram delivery of posts from the other bot must be confirmed live. Failed or ambiguous uploads are not blindly retried. Stop cancels unsent jobs, not published stories.
