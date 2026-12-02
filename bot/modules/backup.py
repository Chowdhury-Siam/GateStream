"""Stream GateStream backups without accumulating records in memory."""
import asyncio
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import datetime, timezone
import gzip
import json

from bson import BSON, ObjectId, json_util
from bson.errors import BSONError
import ijson
from ijson.common import ObjectBuilder
from pymongo import ReplaceOne

FILE_COLLECTIONS = ('movies', 'anime', 'webseries', 'direct_files')
COLLECTIONS = (*FILE_COLLECTIONS, 'bot_access', 'bot_settings')
FILTERS = {'bot_settings': {'_id': 'file_to_link'}}
FORMAT_VERSION = '2.0'
MAX_ARCHIVE = 64 * 1024 * 1024
MAX_EXPANDED = 128 * 1024 * 1024
BATCH_SIZE = 50
BATCH_BYTES = 8 * 1024 * 1024
MAX_BSON_DOCUMENT = 16 * 1024 * 1024


class BackupError(ValueError):
    pass


class LimitedReader:
    def __init__(self, source):
        self.source = source
        self.remaining = MAX_EXPANDED

    def read(self, size):
        data = self.source.read(min(size, self.remaining + 1))
        self.remaining -= len(data)
        if self.remaining < 0:
            raise BackupError('The expanded backup exceeds 128 MiB.')
        return data


async def _disk_call(function, *args):
    # A cancelled handler must not close a gzip file or parser while its thread uses it.
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


async def export_backup(database, path):
    counts = {}
    written = 0

    async def write(data):
        nonlocal written
        written += len(data)
        if written > MAX_EXPANDED:
            raise BackupError('The expanded backup exceeds 128 MiB.')
        await _disk_call(archive.write, data)

    meta = {'version': FORMAT_VERSION, 'generated_at': datetime.now(timezone.utc).isoformat()}
    with gzip.open(path, 'wb', compresslevel=3) as archive:
        await write(('{"meta":' + json.dumps(meta) + ',"collections":{').encode())
        for index, name in enumerate(COLLECTIONS):
            await write(((',' if index else '') + json.dumps(name) + ':[').encode())
            count = 0
            async with _collection_cursor(database[name], FILTERS.get(name, {})) as cursor:
                async for document in cursor:
                    record = await _disk_call(_encode, document)
                    await write(((',' if count else '') + record).encode())
                    count += 1
            counts[name] = count
            await write(b']')
        await write(b'}}')
    if path.stat().st_size > MAX_ARCHIVE:
        raise BackupError('The compressed backup exceeds 64 MiB.')
    return counts


@asynccontextmanager
async def _collection_cursor(collection, query):
    cursor = collection.find(query).batch_size(BATCH_SIZE)
    try:
        yield cursor
    finally:
        await cursor.close()


def _encode(document):
    return json_util.dumps(document, json_options=json_util.CANONICAL_JSON_OPTIONS)


def _validate_document(name, document, version):
    if version == FORMAT_VERSION:
        document = json_util.loads(json.dumps(document))
    else:
        # v1 serialized top-level dates as ordinary ISO strings.
        for key, value in document.items():
            if (isinstance(value, str) and 'T' in value
                    and (key in {'created_at', 'updated_at'} or value.endswith('Z') or '+' in value)):
                try:
                    document[key] = datetime.fromisoformat(value.replace('Z', '+00:00'))
                except ValueError:
                    pass

    if not isinstance(document, dict):
        raise BackupError(f'Expected a record object in {name}.')
    ident = document.get('_id')
    if not isinstance(ident, (str, int, ObjectId)) or isinstance(ident, bool) or ident == '':
        raise BackupError(f'A record in {name} lacks a valid _id.')

    if name == 'bot_access':
        if not isinstance(ident, int) or not ident or document.get('kind') != ('group' if ident < 0 else 'user'):
            raise BackupError('The backup contains an invalid access grant.')
    elif name == 'bot_settings':
        chat_id, topic_id = document.get('chat_id'), document.get('topic_id')
        if (ident != 'file_to_link' or not isinstance(chat_id, int) or chat_id >= 0
                or not isinstance(topic_id, int) or isinstance(topic_id, bool) or topic_id <= 1):
            raise BackupError('The backup contains an invalid File To Link topic.')
    size = len(BSON.encode(document))
    if size > MAX_BSON_DOCUMENT:
        raise BackupError(f'A record in {name} exceeds the MongoDB document size limit.')
    return document, size


@contextmanager
def _open_backup(path):
    if path.stat().st_size > MAX_ARCHIVE:
        raise BackupError('The backup file exceeds 64 MiB.')
    with path.open('rb') as source:
        compressed = source.peek(2)[:2] == b'\x1f\x8b'
        if compressed:
            with gzip.GzipFile(fileobj=source) as expanded:
                yield LimitedReader(expanded)
        else:
            yield LimitedReader(source)


def _records(path):
    """Parse and validate the entire backup while holding one record at a time."""
    with _open_backup(path) as source:
        events = iter(ijson.parse(source, use_float=True))
        if next(events, None) != ('', 'start_map', None):
            raise BackupError('Expected a GateStream backup object.')
        collections = set()
        found = False
        version = '1.0'
        collection = None
        builder = None
        for prefix, event, value in events:
            if builder is not None:
                builder.event(event, value)
                if prefix == f'collections.{collection}.item' and event == 'end_map':
                    document, size = _validate_document(collection, builder.value, version)
                    builder = None
                    yield collection, document, size
                continue

            if prefix == 'meta.version':
                if found or event != 'string' or value not in ('1.0', FORMAT_VERSION):
                    raise BackupError('The backup format version is unsupported.')
                version = value
            elif prefix == 'collections':
                if event == 'start_map' and not found:
                    found = True
                elif event == 'map_key':
                    if value not in COLLECTIONS or value in collections:
                        raise BackupError('The backup contains an unexpected or duplicate collection.')
                    collections.add(value)
                    collection = value
                elif event != 'end_map':
                    raise BackupError('Expected a collections object.')
            elif prefix == f'collections.{collection}':
                if event not in ('start_array', 'end_array'):
                    raise BackupError(f'Expected a record list for {collection}.')
            elif prefix == f'collections.{collection}.item':
                if event != 'start_map':
                    raise BackupError(f'Expected a record object in {collection}.')
                builder = ObjectBuilder()
                builder.event(event, value)
        if not collections:
            raise BackupError('No GateStream collections were found in the backup.')


def _batches(path):
    batch = []
    total_bytes = 0
    for name, document, size in _records(path):
        if batch and (name != batch[0][0] or len(batch) >= BATCH_SIZE or total_bytes + size > BATCH_BYTES):
            yield batch
            batch = []
            total_bytes = 0
        batch.append((name, document))
        total_bytes += size
    if batch:
        yield batch


def _verify(path):
    try:
        for _ in _records(path):
            pass
    except (ijson.JSONError, BSONError, OSError, EOFError, ValueError, TypeError) as error:
        if isinstance(error, BackupError):
            raise
        raise BackupError('The backup is corrupt or has unsupported record data.') from error


async def restore_backup(database, path):
    await _disk_call(_verify, path)
    counts = {}
    with closing(_batches(path)) as batches:
        while batch := await _disk_call(next, batches, None):
            name = batch[0][0]
            operations = [ReplaceOne({'_id': document['_id']}, document, upsert=True)
                          for _, document in batch]
            await database[name].bulk_write(operations, ordered=True)
            counts[name] = counts.get(name, 0) + len(batch)
    return counts
