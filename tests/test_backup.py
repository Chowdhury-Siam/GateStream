import gzip
import json
import os
from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from bson import Binary, Decimal128, Int64, ObjectId

with patch.dict(os.environ, {
    'TELEGRAM_API_ID': '12345', 'TELEGRAM_API_HASH': 'test_hash',
    'TELEGRAM_BOT_TOKEN': '12345:test_token', 'OWNER_ID': '12345',
    'DATABASE_URL': 'mongodb://localhost:27017',
}, clear=True):
    from bot.modules import backup


class Cursor:
    def __init__(self, records):
        self.records = records
        self.closed = False

    def batch_size(self, size):
        self.size = size
        return self

    async def __aiter__(self):
        for record in self.records:
            yield record

    async def close(self):
        self.closed = True


class Collection:
    def __init__(self, records=()):
        self.records = list(records)
        self.bulk_write = AsyncMock()

    def find(self, query):
        records = [row for row in self.records if all(row.get(key) == value for key, value in query.items())]
        self.cursor = Cursor(records)
        return self.cursor


class BackupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'backup'
        self.destination = {name: Collection() for name in backup.COLLECTIONS}

    def write_legacy(self, value):
        self.path.write_bytes(gzip.compress(json.dumps({
            'meta': {'version': '1.0'}, 'collections': value,
        }).encode()))

    async def test_export_and_restore_preserve_nested_bson_and_access_settings(self):
        source = {name: Collection() for name in backup.COLLECTIONS}
        data = {'_id': ObjectId(), 'nested': {'date': datetime(2026, 12, 2),
                'decimal': Decimal128('1.25'), 'long': Int64(123), 'bytes': Binary(b'data', 128)}}
        topic = {'_id': 'file_to_link', 'chat_id': Int64(-1000000000012), 'topic_id': 42}
        grant = {'_id': Int64(-1000000000012), 'kind': 'group'}
        source['direct_files'].records = [data]
        source['bot_access'].records = [grant]
        source['bot_settings'].records = [topic, {'_id': 'live_stats:123', 'message_id': 11}]
        counts = await backup.export_backup(source, self.path)
        self.assertEqual(sum(counts.values()), 3)
        self.assertTrue(all(collection.cursor.closed for collection in source.values()))

        counts = await backup.restore_backup(self.destination, self.path)
        self.assertEqual(counts, {'direct_files': 1, 'bot_access': 1, 'bot_settings': 1})
        for name, expected in [('direct_files', data), ('bot_access', grant), ('bot_settings', topic)]:
            operation, = self.destination[name].bulk_write.await_args.args[0]
            self.assertEqual(operation._doc, expected)
            self.assertTrue(operation._upsert)
        record = self.destination['direct_files'].bulk_write.await_args.args[0][0]._doc
        self.assertIs(type(record['nested']['long']), Int64)

    async def test_legacy_restore_batches_records_and_restores_known_dates(self):
        rows = [{'_id': str(index), 'created_at': '2026-12-02T11:10:00'} for index in range(57)]
        self.write_legacy({'direct_files': rows})
        result = await backup.restore_backup(self.destination, self.path)
        self.assertEqual(result, {'direct_files': 57})
        calls = self.destination['direct_files'].bulk_write.await_args_list
        self.assertEqual([len(call.args[0]) for call in calls], [50, 7])
        self.assertEqual(calls[0].args[0][0]._doc['created_at'], datetime(2026, 12, 2, 11, 10))

    async def test_invalid_last_collection_is_rejected_before_any_writes(self):
        self.write_legacy({'direct_files': [{'_id': 'valid'}],
                           'bot_access': [{'_id': 'bad', 'kind': 'user'}]})
        with self.assertRaisesRegex(backup.BackupError, 'access grant'):
            await backup.restore_backup(self.destination, self.path)
        for collection in self.destination.values():
            collection.bulk_write.assert_not_awaited()

    async def test_truncated_gzip_and_expansion_limit_are_rejected(self):
        self.write_legacy({'direct_files': [{'_id': 'valid', 'title': 'x' * 200}]})
        with patch.object(backup, 'MAX_EXPANDED', 160):
            with self.assertRaisesRegex(backup.BackupError, 'expanded backup'):
                await backup.restore_backup(self.destination, self.path)
        self.path.write_bytes(self.path.read_bytes()[:-4])
        with self.assertRaisesRegex(backup.BackupError, 'corrupt'):
            await backup.restore_backup(self.destination, self.path)
        self.destination['direct_files'].bulk_write.assert_not_awaited()
