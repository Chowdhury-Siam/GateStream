from hydrogram import Client
import asyncio
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from hydrogram import filters
from hydrogram.errors import FloodWait
from hydrogram.types import Message
from bot.modules.decorators import verify_user, verify_admin
from bot import logger
from bot.config import PROJECT_ROOT
from bot.database import db
from bot.modules.backup import BackupError, MAX_ARCHIVE, export_backup, restore_backup
from bot.modules.lifecycle import request_restart

@Client.on_message(filters.command(['restart', 'reboot']) & filters.private)
@verify_user
@verify_admin
async def restart_command(_, msg: Message):
    """Restarts the bot process smoothly and notifies user upon coming back online."""
    import time
    restart_msg = await msg.reply("🔄 **Restarting GateStream...**\nPlease wait ~5-10 seconds.", quote=True)

    # Save state to edit message after reboot
    try:
        with open(PROJECT_ROOT / '.restart_state.txt', 'w') as f:
            f.write(f"{msg.chat.id} {restart_msg.id} {time.time()}")
    except Exception:
        pass

    request_restart()

@Client.on_message(filters.command(['purge', 'clear']) & (filters.private | filters.group))
@verify_user
@verify_admin
async def purge_command(client, msg: Message):
    """
    Ultimate Unified Purge Engine:
    - Dual Trigger: Reply to a message with /purge OR specify a count (e.g. /purge 20).
    - Bi-directional Safety: Uses min() and max() so range is never inverted.
    - Works in both Private chats and Groups.
    - Paced 100-chunk batching with 1s delay to prevent Telegram flood penalties.
    - FloodWait auto-pause and resume.
    - Telegram 48h limit fallback: if bulk delete fails, deletes bot's own messages individually.
    - 100% Self-Cleaning: Cleans up command message, status alert, and confirmation.
    """
    if msg.reply_to_message:
        start_id = msg.reply_to_message.id
        end_id = msg.id
        min_id = min(start_id, end_id)
        max_id = max(start_id, end_id)
        message_ids = list(range(min_id, max_id + 1))
    elif len(msg.command) > 1 and msg.command[1].isdigit():
        count = min(int(msg.command[1]), 1000)
        message_ids = list(range(msg.id - count, msg.id + 1))
    else:
        usage = await msg.reply(
            "🧹 **Purge Usage:**\n"
            "• Reply to a message with `/purge` to delete everything from that message downwards.\n"
            "• Send `/purge 20` to delete the last 20 messages.\n\n"
            "ℹ️ **Telegram Limitation:** Telegram API strictly forbids bots from deleting user messages older than 48 hours. To wipe older chat history completely, use Telegram's **Clear History** feature.",
            quote=True
        )
        await asyncio.sleep(6)
        try:
            await usage.delete()
            await msg.delete()
        except Exception:
            pass
        return

    status = await client.send_message(
        chat_id=msg.chat.id,
        text="🌪️ **Purging messages...**"
    )
    deleted_count = 0

    # Try batch delete in chunks of 100 (Telegram API maximum)
    chunks = [message_ids[i:i + 100] for i in range(0, len(message_ids), 100)]

    try:
        for chunk in chunks:
            try:
                await client.delete_messages(chat_id=msg.chat.id, message_ids=chunk)
                deleted_count += len(chunk)
                await asyncio.sleep(1)  # Rate-limit pacing between chunks
            except FloodWait as e:
                await asyncio.sleep(e.value + 1)
                try:
                    await client.delete_messages(chat_id=msg.chat.id, message_ids=chunk)
                    deleted_count += len(chunk)
                except Exception:
                    pass
            except Exception:
                # If batch delete fails (e.g. contains user messages > 48 hours old),
                # delete individually so bot's own messages still get deleted!
                for mid in chunk:
                    try:
                        await client.delete_messages(chat_id=msg.chat.id, message_ids=[mid])
                        deleted_count += 1
                    except FloodWait as fw:
                        await asyncio.sleep(fw.value + 1)
                        try:
                            await client.delete_messages(chat_id=msg.chat.id, message_ids=[mid])
                            deleted_count += 1
                        except Exception:
                            pass
                    except Exception:
                        pass

        confirm = await client.send_message(
            chat_id=msg.chat.id,
            text=(
                f"🧹 **Purge Complete!** Deleted `{deleted_count}` messages.\n\n"
                f"ℹ️ *Note: Telegram does not allow bots to delete user messages older than 48 hours. "
                f"To delete everything including old messages, use Telegram's **Clear History** option.*"
            )
        )
        try:
            await status.delete()
        except Exception:
            pass

        # Also clean up the original command message
        try:
            await msg.delete()
        except Exception:
            pass

        await asyncio.sleep(3)
        try:
            await confirm.delete()
        except Exception:
            pass

    except Exception as e:
        try:
            await status.edit_text(f"⚠️ **Error during purge:** `{e}`")
        except Exception:
            pass

@Client.on_message(filters.command(['clean', 'gc', 'flush']) & filters.private)
@verify_user
@verify_admin
async def clean_memory_command(_, msg: Message):
    """Manually cleans memory, runs cyclic garbage collection and releases freed heap back to OS."""
    from bot.modules.memory import flush_ram, get_current_ram_mb
    from bot.modules.cache import clear_media_cache
    from bot.modules.telegram import clear_message_caches

    before_ram_mb = get_current_ram_mb()
    clear_message_caches()
    removed = clear_media_cache()
    flush_ram()
    after_ram_mb = get_current_ram_mb()

    freed_mb = max(0.0, before_ram_mb - after_ram_mb)

    await msg.reply(
        f"🧹 **System Cleaned & Memory Compacted!**\n\n"
        f"📉 **Freed RAM:** `{freed_mb:.1f} MB`\n"
        f"🧠 **Current Process RAM:** `{after_ram_mb:.1f} MB`\n"
        f"💾 **Cached media chunks removed:** {removed}",
        quote=True
    )

@Client.on_message(filters.command(['sync_duration', 'backfill', 'sync_metadata']) & filters.private)
@verify_user
@verify_admin
async def sync_duration_command(_, msg: Message):
    """Automatically scans all existing files/batches in MongoDB and backfills exact duration."""
    from bot.database import db
    from bot.modules.telegram import get_message, get_file_properties

    status = await msg.reply("⏳ **Syncing duration for all existing database records...**\nPlease wait...", quote=True)
    synced_files = 0
    synced_batches = 0

    try:
        # 1. Sync movies and direct files
        for col in (db.movies, db.direct_files):
            if col is not None:
                async for doc in col.find({'duration': {'$in': [None, 0, '']}}):
                    chan_id = doc.get('channel_id')
                    msg_id = doc.get('message_id')
                    if chan_id and msg_id:
                        try:
                            t_msg = await get_message(chan_id, msg_id)
                            if t_msg:
                                _, _, _, dur, dur_fmt = get_file_properties(t_msg)
                                await col.update_one(
                                    {'_id': doc['_id']},
                                    {'$set': {'duration': dur, 'duration_formatted': dur_fmt}}
                                )
                                synced_files += 1
                        except Exception:
                            pass
                    await asyncio.sleep(0.1)

        # 2. Sync anime and webseries batches
        for col in (db.anime, db.webseries):
            if col is not None:
                async for batch_doc in col.find():
                    chan_id = batch_doc.get('channel_id')
                    episodes = batch_doc.get('episodes', [])
                    updated = False

                    for ep in episodes:
                        if not ep.get('duration'):
                            msg_id = ep.get('message_id')
                            if chan_id and msg_id:
                                try:
                                    t_msg = await get_message(chan_id, msg_id)
                                    if t_msg:
                                        _, _, _, dur, dur_fmt = get_file_properties(t_msg)
                                        ep['duration'] = dur
                                        ep['duration_formatted'] = dur_fmt
                                        updated = True
                                        synced_files += 1
                                except Exception:
                                    pass
                                await asyncio.sleep(0.1)

                    if updated:
                        await col.update_one(
                            {'_id': batch_doc['_id']},
                            {'$set': {'episodes': episodes}}
                        )
                        synced_batches += 1

        await status.edit_text(
            f"✅ **Duration Backfill Completed Successfully!**\n\n"
            f"🎬 **Total Episodes/Files Updated:** `{synced_files}`\n"
            f"📁 **Batches Updated:** `{synced_batches}`\n\n"
            f"All your existing MongoDB records and REST API endpoints now include exact durations! ⏱️"
        )
    except Exception as e:
        await status.edit_text(f"❌ Error during sync: `{e}`")

@Client.on_message(filters.command(['revoke', 'del', 'delete_link', 'rm']) & filters.private)
@verify_user
@verify_admin
async def revoke_command(_, msg: Message):
    """Revokes an existing file link or batch from MongoDB so it can be re-indexed cleanly."""
    from bot.config import Server
    from bot.database.files import get_file, delete_file

    if len(msg.command) < 2:
        return await msg.reply(
            "🗑️ **Revoke / Delete Link Command**\n\n"
            "**Usage for Single Files:**\n"
            "• `/revoke <file_code>`\n"
            f"• `/revoke {Server.BASE_URL}/dl/<file_code>`\n"
            f"• `/revoke {Server.BASE_URL}/stream/<file_code>`\n\n"
            "**Usage for Whole Batches (Anime / Series):**\n"
            "• `/revoke <batch_id>`\n"
            f"• `/revoke {Server.BASE_URL}/api/batch/<batch_id>`\n\n"
            "*(You can also simply click the `[🗑️ Revoke]` button under any link card)*",
            quote=True
        )

    raw_input = msg.command[1].strip()
    from bot.modules.parser import parse_telegram_link
    parsed_tg = parse_telegram_link(raw_input)

    doc = None
    code = None
    if parsed_tg:
        chan_id, msg_id = parsed_tg
        from bot.database import db
        for col in (db.movies, db.direct_files, db.anime, db.webseries):
            if col is not None:
                doc = await col.find_one({'channel_id': chan_id, 'message_id': msg_id})
                if doc:
                    break
        if not doc:
            return await msg.reply("❌ No database record found matching that channel message link.", quote=True)
        code = doc.get('code') or str(doc.get('_id'))
    else:
        # Extract code/id from URL if full URL is pasted
        code = raw_input.rstrip('/').split('/')[-1].strip()
        doc = await get_file(code)

    if not doc:
        return await msg.reply("❌ Record not found in database or was already revoked.", quote=True)

    file_title = doc.get('title') or doc.get('file_name', 'N/A')
    episodes = doc.get('episodes')
    await delete_file(code)

    # Invalidate in-memory Telegram message cache across all workers so replaced files don't stay cached
    chan_id = doc.get('channel_id')
    msg_id = doc.get('message_id')
    if chan_id and msg_id:
        from bot.modules.telegram import invalidate_message_cache
        invalidate_message_cache(chan_id, msg_id)
    for ep in doc.get('episodes', []):
        ep_msg_id = ep.get('message_id')
        if chan_id and ep_msg_id:
            from bot.modules.telegram import invalidate_message_cache
            invalidate_message_cache(chan_id, ep_msg_id)

    if episodes is not None:
        batch_info = f"📦 **Type:** `Entire Batch ({len(episodes)} episodes removed)`\n"
    elif doc.get('batch_id'):
        batch_info = "🎬 **Type:** `Single episode removed from batch`\n"
    else:
        batch_info = "🎬 **Type:** `Single Movie / Direct File`\n"

    await msg.reply(
        f"🗑️ **Revoked Successfully!**\n\n"
        f"🎬 **Title:** `{file_title}`\n"
        f"🔑 **Code / ID:** `{code}`\n"
        f"{batch_info}\n"
        f"✨ Database record has been cleared cleanly. You can now re-index anytime!",
        quote=True
    )

_backup_lock = asyncio.Lock()


@Client.on_message(filters.command(['backup', 'db_dump', 'dump_db']) & filters.private)
@verify_user
@verify_admin
async def backup_database_command(client, msg: Message):
    if _backup_lock.locked():
        return await msg.reply('A backup or restore is already running.', quote=True)
    async with _backup_lock:
        status = await msg.reply('📦 Exporting GateStream records and access settings…', quote=True)
        try:
            with TemporaryDirectory(prefix='gatestream-backup-') as directory:
                stamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')
                path = Path(directory) / f'GateStream_Backup_{stamp}.json.gz'
                counts = await export_backup(db.db, path)
                await client.send_document(
                    chat_id=msg.chat.id, document=str(path), file_name=path.name,
                    caption=f'GateStream backup · {sum(counts.values()):,} records',
                )
        except BackupError as error:
            return await status.edit_text(str(error))
        except Exception as error:
            logger.warning('GateStream backup failed (%s).', type(error).__name__)
            return await status.edit_text('Could not create or send the backup. Check /log and try again.')
        await status.edit_text('✅ Backup sent.')


@Client.on_message(filters.command(['restore', 'db_restore', 'import_db']) & filters.private)
@verify_user
@verify_admin
async def restore_database_command(client, msg: Message):
    document = getattr(msg.reply_to_message, 'document', None)
    if not document or not (document.file_name or '').lower().endswith(('.json', '.gz')):
        return await msg.reply(
            'Reply to a GateStream .json or .json.gz backup with /restore. '
            'Records with matching IDs will be updated.',
            quote=True,
        )
    if document.file_size and document.file_size > MAX_ARCHIVE:
        return await msg.reply('The backup file exceeds 64 MiB.', quote=True)
    if _backup_lock.locked():
        return await msg.reply('A backup or restore is already running.', quote=True)

    async with _backup_lock:
        status = await msg.reply('📥 Downloading and validating the entire backup…', quote=True)
        try:
            with TemporaryDirectory(prefix='gatestream-restore-') as directory:
                path = Path(directory) / 'backup'
                downloaded = await client.download_media(document, file_name=str(path))
                if not downloaded:
                    return await status.edit_text('Could not download the backup from Telegram.')
                counts = await restore_backup(db.db, Path(downloaded))
        except BackupError as error:
            return await status.edit_text(str(error))
        except Exception as error:
            logger.warning('GateStream restore failed (%s).', type(error).__name__)
            return await status.edit_text(
                'Restore did not finish. Some batches may have been saved. '
                'Check /log and retry with the same backup.',
            )

        details = '\n'.join(f'• {name}: {count:,}' for name, count in counts.items())
        await status.edit_text(f'✅ Restored {sum(counts.values()):,} records.\n{details}')


@Client.on_message(filters.command(['set_title', 'rename', 'name']) & filters.private)
@verify_admin
async def set_title_command(_, msg: Message):
    """Updates or sets the title for an existing anime/series batch or movie in MongoDB."""
    from bot.database import db
    from bot.config import Server

    if len(msg.command) < 3:
        return await msg.reply(
            "🏷️ **Set / Rename Title Usage:**\n"
            "• `/set_title <batch_id_or_keyword> <New Title Name>`\n\n"
            "**Examples:**\n"
            "• `/set_title 9af0276c 86: Eighty Six (Season 1)`\n"
            "• `/set_title undertaker 86: Eighty Six`\n"
            "• `/set_title first love First Love (Season 1)`",
            quote=True
        )

    target_key = msg.command[1].strip()
    new_title = msg.text.split(maxsplit=2)[2].strip()

    status_msg = await msg.reply(f"⏳ *Searching and renaming to* **{new_title}**...", quote=True)

    for col, cat_name in ((db.anime, 'ANIME'), (db.webseries, 'WEB SERIES'), (db.movies, 'MOVIE')):
        if col is not None:
            batch_doc = await col.find_one({
                '$or': [
                    {'_id': target_key},
                    {'_id': {'$regex': f"^{target_key}", '$options': 'i'}},
                    {'title': {'$regex': target_key, '$options': 'i'}},
                    {'episodes.file_name': {'$regex': target_key, '$options': 'i'}},
                    {'file_name': {'$regex': target_key, '$options': 'i'}}
                ]
            })

            if batch_doc:
                doc_id = batch_doc['_id']
                await col.update_one({'_id': doc_id}, {'$set': {'title': new_title}})
                
                if cat_name in ('ANIME', 'WEB SERIES'):
                    api_url = f"{Server.BASE_URL}/api/batch/{doc_id}"
                else:
                    api_url = f"{Server.BASE_URL}/api/file/{doc_id}"

                return await status_msg.edit_text(
                    f"✅ **Title Updated Successfully!**\n"
                    f"━━━━━━━━━━━━━━━━━━━━━━━\n"
                    f"🏷️ **New Title:** **{new_title}**\n"
                    f"📁 **Category:** `{cat_name}`\n"
                    f"⚡ **API Endpoint:** `{api_url}`\n\n"
                )

    await status_msg.edit_text(f"❌ Could not find any batch or movie matching `{target_key}` in database.")
