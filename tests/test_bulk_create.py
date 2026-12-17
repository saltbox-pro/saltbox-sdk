from copy import deepcopy
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pymongo import AsyncMongoClient
from pymongo.errors import BulkWriteError, ConfigurationError

from saltbox_sdk.db.mongo.exceptions import PartialBulkCreateError
from saltbox_sdk.db.mongo.repository_base import BaseMongoRepository
from saltbox_sdk.db.mongo.schemas_base import EmptyModel, PyObjectId
from saltbox_sdk.serivces.mongo_base_with_notify_service import MongoBaseWithNotifyService


class ItemRepository(BaseMongoRepository[EmptyModel]):
    class Meta:
        collection_name = 'items'


class ItemService(MongoBaseWithNotifyService[ItemRepository, EmptyModel, EmptyModel, EmptyModel]):
    service_name = 'item'
    notify_taskiq_task = Mock()


@pytest.mark.asyncio
async def test_bulk_create_waits_for_acknowledgement():
    async with AsyncMongoClient(connect=False) as client:
        repo = ItemRepository(client.test_db)
        with patch('pymongo.asynchronous.bulk._AsyncBulk.execute', new_callable=AsyncMock) as execute:
            assert await repo.bulk_create([]) == []
            execute.assert_not_awaited()
            assert len(await repo.bulk_create([{}, {}])) == 2
            assert execute.await_args.args[0].acknowledged


@pytest.mark.asyncio
@pytest.mark.parametrize(('notify', 'uncertain'), [(True, False), (False, False), (True, True)])
async def test_partial_bulk_create_notifies_only_confirmed_ids(notify, uncertain):
    ids = [PyObjectId() for _ in range(3)]
    details = {
        'writeErrors': [{'index': 1, 'code': 121}],
        'nInserted': 2,
        'writeConcernErrors': [{'code': 64}] if uncertain else [],
    }
    async with AsyncMongoClient(connect=False) as client:
        service = ItemService(ItemRepository(client.test_db), Mock())
        with (
            patch('pymongo.asynchronous.bulk._AsyncBulk.execute', side_effect=BulkWriteError(details)),
            patch.object(service, '_notify') as send,
        ):
            with pytest.raises(BulkWriteError) as error:
                await service.bulk_create([{'_id': key} for key in ids], notify=notify)
            assert deepcopy(error.value).details == details
            assert isinstance(error.value, PartialBulkCreateError) is not uncertain
            if not uncertain:
                assert deepcopy(error.value).inserted_ids == [ids[0], ids[2]]
            expected = [ids[0], ids[2]] if notify and not uncertain else []
            assert [call.kwargs['obj_id'] for call in send.await_args_list] == expected


@pytest.mark.asyncio
async def test_unacknowledged_collection_is_rejected_before_writing():
    async with AsyncMongoClient(connect=False, w=0) as client:
        repo = ItemRepository(client.test_db)
        with patch('pymongo.asynchronous.collection.AsyncCollection.insert_many') as insert:
            with pytest.raises(ConfigurationError, match='acknowledged'):
                await repo.bulk_create([{}])
            insert.assert_not_awaited()


@pytest.mark.asyncio
async def test_rollback_does_not_report_partial_inserts():
    async with AsyncMongoClient(connect=False) as client, client.start_session() as session:
        service = ItemService(ItemRepository(client.test_db), Mock())
        failure = BulkWriteError({'nInserted': 1, 'writeErrors': [{'index': 1, 'code': 11000}]})
        with patch('pymongo.asynchronous.bulk._AsyncBulk.execute', side_effect=failure):
            async with await session.start_transaction():
                with pytest.raises(BulkWriteError) as error:
                    await service.bulk_create([{}, {}], session=session, notify=False)
                assert error.value is failure
