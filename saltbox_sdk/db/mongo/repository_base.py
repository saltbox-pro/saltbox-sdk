import re
from collections.abc import AsyncIterator
from datetime import datetime
from enum import StrEnum
from inspect import isclass
from re import Match, Pattern
from typing import Any, ClassVar, Protocol, TypeVar, overload

from pydantic import BaseModel
from pymongo import AsyncMongoClient
from pymongo.asynchronous.client_session import (
    AsyncClientSession as MongoAsyncClientSession,
)
from pymongo.asynchronous.collection import AsyncCollection, ReturnDocument
from pymongo.asynchronous.command_cursor import AsyncCommandCursor
from pymongo.asynchronous.cursor import AsyncCursor
from pymongo.asynchronous.database import AsyncDatabase as MongoAsyncDatabase
from pymongo.errors import BulkWriteError, CollectionInvalid, ConfigurationError, InvalidName, OperationFailure
from pymongo.errors import DuplicateKeyError as MongoDuplicateKeyError
from pymongo.operations import _IndexKeyHint  # pyright: ignore[reportPrivateUsage]

from saltbox_sdk.config.logger_config import logger
from saltbox_sdk.config.mongo_config import MONGO_SETTINGS
from saltbox_sdk.db.abc_repository import AbstractRepository
from saltbox_sdk.db.mongo.aggregations import AggregationsStore
from saltbox_sdk.db.mongo.exceptions import PartialBulkCreateError
from saltbox_sdk.db.mongo.item_query import (
    ITEM_OPERATORS,
    item_conditions,
    map_item_fields,
    resolve_item_path,
    scalar_item_match,
)
from saltbox_sdk.db.mongo.schemas_base import EmptyModel, PyObjectId, SortOrder
from saltbox_sdk.exceptions import (
    DuplicateKeyException,
    MongoPipelineException,
    MultipleObjectsFoundException,
    ObjectCreateException,
    ObjectNotFoundException,
    ObjectUpdateException,
    SaltBoxValidationException,
)
from saltbox_sdk.utilities.helpers import recursive_replace_dates, utc_now

ProjectionModel = TypeVar('ProjectionModel', bound=BaseModel)
ModelType = TypeVar('ModelType', bound=BaseModel)


class QueryOverrideCallbackType(Protocol):
    async def __call__(self, field_name: str, field_match: Match, field_value: Any, full_raw_query: dict) -> dict: ...


class MongoUpdateOperator(StrEnum):
    set = '$set'
    unset = '$unset'
    inc = '$inc'
    min = '$min'
    max = '$max'
    mul = '$mul'
    rename = '$rename'
    set_on_insert = '$setOnInsert'
    current_date = '$currentDate'  # Example: { field_name: { $type: "timestamp|date" } } }
    bit = '$bit'  # For bitwise operations `and`, `or` and `xor`: { $bit: { field_name: { and|or|xor: value } } }
    rand = '$rand'
    # For lists:
    add_to_set = '$addToSet'  # Can be used with `$each` modificator
    pop = '$pop'
    pull = '$pull'
    pull_all = '$pullAll'
    push = '$push'  # Can be used with `$each`, `$position`, `$slice` and `$sort` modificators


class MultilanguageFieldRepositoryMixin:
    DEFAULT_LANGUAGES: ClassVar[list[str]] = ['ru', 'en']
    NEGATIVE_OPERATORS: ClassVar[frozenset[str]] = frozenset({'$ne', '$nin', '$not'})

    def get_languages_for_field(self, field_name: str) -> list[str]:
        languages_for_field: dict[str, list[str]] = getattr(self.Meta, 'languages_for_field', {})

        return languages_for_field.get(field_name, self.DEFAULT_LANGUAGES)

    async def multilanguage_field_query_override(
        self, field_name: str, field_match: re.Match, field_value: Any, full_raw_query: dict
    ) -> dict[str, Any]:
        if field_value is None or field_value == {'$eq': None} or field_value == {'$ne': None}:
            return {field_name: field_value}

        languages = self.get_languages_for_field(field_name)
        is_negative = isinstance(field_value, dict) and not self.NEGATIVE_OPERATORS.isdisjoint(field_value)
        group_operator = '$and' if is_negative else '$or'

        return {
            group_operator: [
                {field_name: field_value},
                *[{f'{field_name}.{language}': field_value} for language in languages],
            ]
        }

    class Meta:
        languages_for_field: ClassVar[dict[str, list[str]]] = {}


class BaseMongoRepository[T: BaseModel](AbstractRepository[T]):
    class Meta:
        collection_name: ClassVar[str]
        auto_now_add_fields: ClassVar[list[str]]
        auto_now_fields: ClassVar[list[str]]
        item_paths: ClassVar[tuple[str, ...]] = ()
        query_overrides: ClassVar[dict[Pattern, str]]
        aggregations: ClassVar[AggregationsStore] = AggregationsStore()
        collection_index_to_keys: ClassVar[dict[str, _IndexKeyHint]]
        collection_index_options: ClassVar[dict[str, dict[str, Any]]] = {}

    def __init__(self, database: MongoAsyncDatabase[Any], **kwargs: Any) -> None:
        super().__init__()
        self._database: MongoAsyncDatabase[Any] = database
        self.__validate()

    @property
    def client(self) -> AsyncMongoClient[Any]:
        return self._database.client

    @property
    def collection(self) -> AsyncCollection[Any]:
        try:
            return self._database[self.Meta.collection_name]
        except InvalidName:
            logger.error(f'Collection `{self.Meta.collection_name}` does not exist.')
            raise

    @property
    def aggregations(self) -> AggregationsStore:
        if hasattr(self.Meta, 'aggregations') and self.Meta.aggregations:
            return self.Meta.aggregations

        return AggregationsStore()

    @property
    def __query_overrides__(self) -> dict[Pattern, QueryOverrideCallbackType]:
        query_overrides = {}

        if hasattr(self.Meta, 'query_overrides') and self.Meta.query_overrides:
            for (
                override_name,
                override_callback_name,
            ) in self.Meta.query_overrides.items():
                query_overrides[override_name] = getattr(self, override_callback_name)

        return query_overrides

    async def prepare_item_group(self, query: dict, fields: list[str]) -> dict:
        path = resolve_item_path(fields, self.default_model, getattr(self.Meta, 'item_paths', ()))

        if all(field == path for field in fields):
            predicate = scalar_item_match(query)
        elif path in fields:
            msg = f'Cannot mix item values and item attributes for {path}'
            raise SaltBoxValidationException(msg)
        else:

            def relative_field(key: str, value: Any) -> dict:
                if isinstance(value, str) and PyObjectId.is_valid(value):
                    value = {'$in': [value, PyObjectId(value)]}
                return {key[len(path) + 1 :]: value}

            predicate = map_item_fields(query, relative_field)

        return {path: {'$elemMatch': predicate}}

    async def __prepare_query__(self, query: PyObjectId | dict[str, Any] | None) -> dict[str, Any]:  # noqa: C901
        if isinstance(query, PyObjectId):
            return {'_id': query}

        if query is None:
            return {}

        query_overrides = self.__query_overrides__

        async def recursive_override(data: dict[str, Any]) -> dict[str, Any]:  # noqa: C901
            _query: dict[str, Any] = {}

            def merge_condition(condition: dict[str, Any]) -> None:
                for condition_key, condition_value in condition.items():
                    if condition_key in _query:
                        previous_condition_value = _query.pop(condition_key)
                        _query.setdefault('$and', []).append({condition_key: previous_condition_value})
                        _query['$and'].append({condition_key: condition_value})
                    else:
                        _query[condition_key] = condition_value

            for data_key, data_value in data.items():
                if data_key in ITEM_OPERATORS:
                    group = {ITEM_OPERATORS[data_key]: data_value}
                    fields = [field for field, _ in item_conditions(group)]
                    merge_condition(await self.prepare_item_group(group, fields))
                    continue

                is_override = False

                for field_re, field_callback in query_overrides.items():
                    field_match = field_re.match(data_key)
                    if field_match:
                        merge_condition(
                            await field_callback(
                                field_name=data_key,
                                field_match=field_match,
                                field_value=data_value,
                                full_raw_query=query,  # type: ignore[arg-type]
                            )
                        )
                        is_override = True
                        break

                if is_override:
                    continue

                if data_value is None:
                    merge_condition({data_key: data_value})
                elif isinstance(data_value, dict):
                    merge_condition({data_key: await recursive_override(data_value)})
                elif isinstance(data_value, list) and data_key not in ['$in', '$nin']:
                    merge_condition({data_key: [await recursive_override(item_value) for item_value in data_value]})
                elif isinstance(data_value, PyObjectId):
                    merge_condition({data_key: data_value})
                else:
                    try:
                        merge_condition({'$or': [{data_key: data_value}, {data_key: PyObjectId(data_value)}]})
                    except Exception:
                        merge_condition({data_key: data_value})
            return _query

        query = await recursive_override(query)

        return recursive_replace_dates(query, mongo_query=True)

    @classmethod
    def _extract_fields_from_query(cls, query: dict[str, Any]) -> list[tuple[str, Any]]:
        res = []

        for field_name, field_value in query.items():
            if field_name.startswith('$') and isinstance(field_value, dict):
                res.extend(cls._extract_fields_from_query(field_value))
            elif field_name.startswith('$') and isinstance(field_value, list):
                for item in field_value:
                    if isinstance(item, dict):
                        res.extend(cls._extract_fields_from_query(item))
            elif not field_name.startswith('$'):
                res.append((field_name, field_value))

        return res

    async def prepare_aggregation_pipeline(
        self,
        projection: dict[str, Any],
        query: dict[str, Any] | None = None,
        limit: int | None = None,
        skip: int | None = None,
        sort: dict[str, SortOrder] | None = None,
    ) -> list[dict]:
        fields_names = list(projection.keys())

        if query:
            fields_names.extend([field[0] for field in self._extract_fields_from_query(query)])

        return self.aggregations.build_pipeline(fields_names=fields_names)

    async def prepare_pipeline(
        self,
        projection: dict[str, Any],
        query: dict[str, Any] | None = None,
        limit: int | None = None,
        skip: int | None = None,
        sort: dict[str, SortOrder] | None = None,
    ) -> list[dict[str, Any]]:
        pipeline: list[dict] = []
        query_fields = [field[0] for field in self._extract_fields_from_query(query or {})] + list(sort or {})
        query_pipline: list[dict] = self.aggregations.build_pipeline(fields_names=query_fields)

        project_pipline: list[dict] = self.aggregations.build_pipeline(
            fields_names=list(projection.keys()), stages_to_exclude=query_pipline
        )

        if query_pipline or project_pipline:
            if query_pipline:
                pipeline.extend(query_pipline)
            if query:
                pipeline.append({'$match': query})
            if sort:
                pipeline.append({'$sort': dict(sort)})
            if skip:
                pipeline.append({'$skip': skip})
            if limit:
                pipeline.append({'$limit': limit})
            if project_pipline:
                pipeline.extend(project_pipline)

            pipeline.append({'$project': projection})

        return pipeline

    async def prepare_object_data(
        self,
        data: dict[str, Any],
        projection_model: type[ProjectionModel] | None = None,
        *,
        session: MongoAsyncClientSession | None = None,
    ) -> dict[str, Any]:
        return data

    async def prepare_creation_data(
        self,
        data: ModelType | dict[str, Any],
        *,
        session: MongoAsyncClientSession | None = None,
    ) -> dict[str, Any]:
        try:
            data = await self.validate_object_data(data, session=session)
        except ValueError as e:
            raise ObjectCreateException(str(e)) from e

        if isinstance(data, BaseModel):
            data_dict: dict[str, Any] = data.model_dump(exclude={'id'})
        else:
            data_dict = dict(data)

        now = utc_now()
        if hasattr(self.Meta, 'auto_now_add_fields') and self.Meta.auto_now_add_fields:
            for field in self.Meta.auto_now_add_fields:
                data_dict[field] = now
        if hasattr(self.Meta, 'auto_now_fields') and self.Meta.auto_now_fields:
            for field in self.Meta.auto_now_fields:
                data_dict[field] = now

        return data_dict

    @overload
    async def validate_object_data(
        self,
        data: ModelType,
        *,
        query: dict[str, Any] | None = None,
        session: MongoAsyncClientSession | None = None,
    ) -> ModelType: ...

    @overload
    async def validate_object_data(
        self,
        data: dict[str, Any],
        *,
        query: dict[str, Any] | None = None,
        session: MongoAsyncClientSession | None = None,
    ) -> dict[str, Any]: ...

    async def validate_object_data(
        self,
        data: ModelType | dict[str, Any],
        *,
        query: dict[str, Any] | None = None,
        session: MongoAsyncClientSession | None = None,
    ) -> ModelType | dict[str, Any]:
        return data

    def __validate(self) -> None:
        if 'id' not in self.default_model.model_fields:
            msg = 'Document class should have `id` field'
            raise SaltBoxValidationException(msg)

        if not hasattr(self.Meta, 'collection_name') or not self.Meta.collection_name:
            msg = 'Meta should contain `collection_name`'
            raise SaltBoxValidationException(msg)

        if hasattr(self.Meta, 'auto_now_add_fields') and self.Meta.auto_now_add_fields:
            for field in self.Meta.auto_now_add_fields:
                if field not in self.default_model.model_fields:
                    msg = f'Meta `auto_now_add_fields` `{field}` should be in model fields'
                    pretty_msg = msg.format(field, self.Meta.collection_name)
                    raise SaltBoxValidationException(pretty_msg)

        if hasattr(self.Meta, 'auto_now_fields') and self.Meta.auto_now_fields:
            for field in self.Meta.auto_now_fields:
                if field not in self.default_model.model_fields:
                    msg = f'Meta `auto_now_fields` `{field}` should be in model fields'
                    pretty_msg = msg.format(field, self.Meta.collection_name)
                    raise SaltBoxValidationException(pretty_msg)

    @classmethod
    def _get_projection_from_model(cls, model: type[BaseModel], path: list | None = None) -> dict[str, Any]:
        projection = {}
        if not path:
            path = []

        for field_name, field in model.model_fields.items():
            if field.alias:
                computed_field_name = field.alias
            else:
                computed_field_name = field_name

            if field.annotation and isclass(field.annotation) and issubclass(field.annotation, BaseModel):
                sub_model = field.annotation

                if sub_model.model_config.get('extra') == 'allow':
                    projection['.'.join([*path, computed_field_name])] = 1
                    continue

                projection.update(cls._get_projection_from_model(sub_model, [*path, field_name]))
            else:
                projection['.'.join([*path, computed_field_name])] = 1

        return projection

    @overload
    async def get(
        self,
        query: PyObjectId | dict[str, Any],
        *,
        session: MongoAsyncClientSession | None = None,
    ) -> T: ...

    @overload
    async def get(
        self,
        query: PyObjectId | dict[str, Any],
        *,
        session: MongoAsyncClientSession | None = None,
        projection_model: type[ProjectionModel],
    ) -> ProjectionModel: ...

    async def get(
        self,
        query: PyObjectId | dict[str, Any],
        *,
        session: MongoAsyncClientSession | None = None,
        projection_model: type[ProjectionModel] | None = None,
    ) -> ProjectionModel | T:
        if projection_model:
            projection = self._get_projection_from_model(projection_model)
        else:
            projection = self._get_projection_from_model(self.default_model)
        query = await self.__prepare_query__(query)
        pipeline = await self.prepare_pipeline(projection, query)

        if pipeline:
            if MONGO_SETTINGS.mongo_explain:
                explanation = await self._database.command(
                    'aggregate', self.Meta.collection_name, pipeline=pipeline, explain=True
                )
                logger.debug(explanation)

            result = await (await self.collection.aggregate(pipeline=pipeline, session=session)).to_list()
        else:
            cursor = self.collection.find(filter=query, projection=projection, session=session)

            if MONGO_SETTINGS.mongo_explain:
                logger.debug(await cursor.explain())

            result = await cursor.to_list()

        if len(result) == 0:
            raise ObjectNotFoundException(obj_type=self.Meta.collection_name, query=query)
        elif len(result) > 1:
            raise MultipleObjectsFoundException()

        data = await self.prepare_object_data(data=result[0], projection_model=projection_model, session=session)

        if projection_model is not None:
            return projection_model.model_validate(data)
        else:
            return self.default_model.model_validate(data)

    @overload
    async def get_list(
        self,
        query: dict[str, Any] | None,
        limit: int = 0,
        skip: int = 0,
        *,
        session: MongoAsyncClientSession | None = None,
        sort: dict[str, SortOrder] | None = None,
    ) -> list[T]: ...

    @overload
    async def get_list(
        self,
        query: dict[str, Any] | None,
        limit: int = 0,
        skip: int = 0,
        *,
        session: MongoAsyncClientSession | None = None,
        projection_model: type[ProjectionModel],
        sort: dict[str, SortOrder] | None = None,
    ) -> list[ProjectionModel]: ...

    async def get_list(
        self,
        query: dict[str, Any] | None = None,
        limit: int = 0,
        skip: int = 0,
        *,
        session: MongoAsyncClientSession | None = None,
        projection_model: type[ProjectionModel] | None = None,
        sort: dict[str, SortOrder] | None = None,
    ) -> list[T] | list[ProjectionModel]:
        if projection_model:
            return [
                item
                async for item in self.iter_list(
                    query, limit, skip, session=session, projection_model=projection_model, sort=sort
                )
            ]

        return [item async for item in self.iter_list(query, limit, skip, session=session, sort=sort)]

    @overload
    def iter_list(
        self,
        query: dict[str, Any] | None,
        limit: int = 0,
        skip: int = 0,
        *,
        session: MongoAsyncClientSession | None = None,
        sort: dict[str, SortOrder] | None = None,
    ) -> AsyncIterator[T]: ...

    @overload
    def iter_list(
        self,
        query: dict[str, Any] | None,
        limit: int = 0,
        skip: int = 0,
        *,
        session: MongoAsyncClientSession | None = None,
        projection_model: type[ProjectionModel],
        sort: dict[str, SortOrder] | None = None,
    ) -> AsyncIterator[ProjectionModel]: ...

    async def iter_list(
        self,
        query: dict[str, Any] | None = None,
        limit: int = 0,
        skip: int = 0,
        *,
        session: MongoAsyncClientSession | None = None,
        projection_model: type[ProjectionModel] | None = None,
        sort: dict[str, SortOrder] | None = None,
    ) -> AsyncIterator[T] | AsyncIterator[ProjectionModel]:
        if projection_model:
            projection = self._get_projection_from_model(projection_model)
        else:
            projection = self._get_projection_from_model(self.default_model)
        query = await self.__prepare_query__(query)
        pipeline = await self.prepare_pipeline(projection, query, limit, skip, sort)

        cursor: AsyncCursor[Any] | AsyncCommandCursor[Any]
        if pipeline:
            if MONGO_SETTINGS.mongo_explain:
                explanation = await self._database.command(
                    'aggregate', self.Meta.collection_name, pipeline=pipeline, explain=True
                )
                logger.debug(explanation)

            cursor = await self.collection.aggregate(pipeline=pipeline, session=session)
        else:
            mongo_sort = [(field, order.value) for field, order in sort.items()] if sort else None
            cursor = self.collection.find(
                filter=query,
                projection=projection,
                limit=limit,
                skip=skip,
                sort=mongo_sort,
                session=session,
            )

            if MONGO_SETTINGS.mongo_explain:
                explanation = await cursor.explain()
                logger.debug(explanation)

        async for doc in cursor:
            if projection_model:
                yield projection_model.model_validate(
                    await self.prepare_object_data(data=doc, projection_model=projection_model, session=session)
                )
            else:
                yield self.default_model.model_validate(
                    await self.prepare_object_data(data=doc, projection_model=self.default_model, session=session)
                )

    async def count(
        self,
        query: dict[str, Any] | None = None,
        *,
        session: MongoAsyncClientSession | None = None,
        limit: int | None = None,
    ) -> int:
        query = await self.__prepare_query__(query)
        projection = self._get_projection_from_model(EmptyModel)
        pipeline = await self.prepare_pipeline(projection, query)

        if pipeline:
            pipeline.append({'$count': 'count'})

            if limit is not None:
                pipeline.append({'$limit': limit})

            result = await (await self.collection.aggregate(pipeline=pipeline, session=session)).to_list()

            if not result:
                return 0

            return int(result[0]['count'])
        else:
            return await self.collection.count_documents(
                filter=query,
                session=session,
                **({'limit': limit} if limit else {}),
            )

    async def exists(
        self,
        query: dict[str, Any],
        *,
        session: MongoAsyncClientSession | None = None,
    ) -> bool:
        return await self.count(query=query, session=session, limit=1) >= 1

    async def create(
        self,
        data: ModelType | dict[str, Any],
        *,
        session: MongoAsyncClientSession | None = None,
    ) -> PyObjectId:
        prepared_data = await self.prepare_creation_data(data, session=session)

        try:
            result = await self.collection.insert_one(document=prepared_data, session=session)
        except MongoDuplicateKeyError as e:
            if e.details and 'keyValue' in e.details:
                raise DuplicateKeyException(key_value=e.details['keyValue']) from None
            raise DuplicateKeyException(str(e)) from None

        if not result.inserted_id:
            raise ObjectCreateException()

        return PyObjectId(result.inserted_id)

    async def bulk_create(
        self,
        data: list[ModelType] | list[dict[str, Any]],
        *,
        session: MongoAsyncClientSession | None = None,
    ) -> list[PyObjectId]:
        if not data:
            return []

        transactional = session is not None and session.in_transaction
        if not transactional and not self.collection.write_concern.acknowledged:
            msg = 'bulk_create requires acknowledged writes'
            raise ConfigurationError(msg)

        documents = [await self.prepare_creation_data(item, session=session) for item in data]
        try:
            return await self._insert_many(documents, session=session)
        except BulkWriteError as exc:
            if transactional or exc.details.get('writeConcernErrors'):
                raise
            details = dict(exc.details)
            created = self._partial_insert_ids(documents, details)
            if not created:
                raise
            raise PartialBulkCreateError(details, created) from exc

    async def _insert_many(
        self, documents: list[dict[str, Any]], *, session: MongoAsyncClientSession | None
    ) -> list[PyObjectId]:
        result = await self.collection.insert_many(documents, session=session, ordered=False)
        return result.inserted_ids

    @staticmethod
    def _partial_insert_ids(documents: list[dict[str, Any]], details: dict[str, Any]) -> list[PyObjectId]:
        # PyMongo assigns ids before sending an unordered insert. Only trust a complete accounting.
        failed = {error['index'] for error in details.get('writeErrors', [])}
        if len(documents) - len(failed) != details.get('nInserted'):
            return []
        return [doc['_id'] for index, doc in enumerate(documents) if index not in failed]

    def _prepare_update_document(
        self, data: dict[str, Any], operator: MongoUpdateOperator, now: datetime
    ) -> tuple[dict[str, dict[str, Any]], dict[str, datetime]]:
        auto_now_data = dict.fromkeys(getattr(self.Meta, 'auto_now_fields', ()) or (), now)

        if operator == MongoUpdateOperator.set:
            data.update(auto_now_data)
            return {operator: data}, {}

        if not auto_now_data:
            return {operator: data}, {}

        update_paths = set(data)
        if operator == MongoUpdateOperator.rename:
            update_paths.update(path for path in data.values() if isinstance(path, str))

        # MongoDB rejects overlapping paths even when they use different operators.
        if any(
            path == field or path.startswith(f'{field}.') or field.startswith(f'{path}.')
            for path in update_paths
            for field in auto_now_data
        ):
            return {operator: data}, auto_now_data

        return {operator: data, '$set': auto_now_data}, {}

    async def update(
        self,
        query: PyObjectId | dict[str, Any],
        data: ModelType | dict[str, Any],
        exclude_unset: bool = True,
        *,
        upsert: bool = False,
        operator: MongoUpdateOperator = MongoUpdateOperator.set,
        session: MongoAsyncClientSession | None = None,
    ) -> PyObjectId:
        prepared_query = await self.__prepare_query__(query)
        try:
            data = await self.validate_object_data(data, query=prepared_query, session=session)
        except ValueError as e:
            raise ObjectUpdateException(str(e)) from e

        if isinstance(data, BaseModel):
            data = data.model_dump(exclude={'id'}, exclude_unset=exclude_unset)

        now = utc_now()
        update_document, after_update_data = self._prepare_update_document(data, operator, now)

        document_count_to_update = await self.count(prepared_query, session=session)

        if document_count_to_update == 0 and not upsert:
            raise ObjectNotFoundException(obj_type=self.Meta.collection_name, query=prepared_query)
        elif document_count_to_update > 1:
            raise MultipleObjectsFoundException(obj_type=self.Meta.collection_name, query=prepared_query)

        auto_now_add_fields = (getattr(self.Meta, 'auto_now_add_fields', ()) or ()) if upsert else ()
        pre_result_projection = {'_id': 1, **dict.fromkeys(auto_now_add_fields, 1)}

        result = await self.collection.find_one_and_update(
            filter=prepared_query,
            update=update_document,
            upsert=upsert,
            return_document=ReturnDocument.AFTER,
            session=session,
            projection=pre_result_projection,
        )
        if result is None:
            raise ObjectUpdateException()

        result_id = PyObjectId(result['_id'])
        for field in auto_now_add_fields:
            if result.get(field) is None:
                after_update_data[field] = now

        if after_update_data:
            await self.collection.update_one(
                filter={'_id': result_id}, update={'$set': after_update_data}, session=session
            )

        return result_id

    async def bulk_update(
        self,
        query: PyObjectId | dict[str, Any],
        data: ModelType | dict[str, Any],
        exclude_unset: bool = True,
        *,
        operator: MongoUpdateOperator = MongoUpdateOperator.set,
        session: MongoAsyncClientSession | None = None,
    ) -> list[PyObjectId]:
        prepared_query = {'_id': query} if isinstance(query, PyObjectId) else query
        try:
            data = await self.validate_object_data(data, query=prepared_query, session=session)
        except ValueError as e:
            raise ObjectUpdateException(str(e)) from e

        if isinstance(data, BaseModel):
            data = data.model_dump(exclude={'id'}, exclude_unset=exclude_unset)

        update_document, after_update_data = self._prepare_update_document(data, operator, utc_now())

        documents_to_update = await self.get_list(query=prepared_query, session=session, projection_model=EmptyModel)
        documents_ids_to_update = [doc.id for doc in documents_to_update]
        update_filter = {'_id': {'$in': documents_ids_to_update}}

        await self.collection.update_many(
            filter=update_filter,
            update=update_document,
            upsert=False,
            session=session,
        )

        if after_update_data:
            await self.collection.update_many(filter=update_filter, update={'$set': after_update_data}, session=session)

        return documents_ids_to_update

    async def delete(
        self,
        query: PyObjectId | dict[str, Any],
        *,
        session: MongoAsyncClientSession | None = None,
    ) -> int:
        query = await self.__prepare_query__(query)
        count = await self.count(query=query, session=session)

        if count == 0:
            raise ObjectNotFoundException(obj_type=self.Meta.collection_name, query=query)
        elif count > 1:
            raise MultipleObjectsFoundException()

        result = await self.collection.delete_one(filter=query, session=session)
        return result.deleted_count

    async def delete_many(
        self,
        query: dict[str, Any],
        *,
        session: MongoAsyncClientSession | None = None,
    ) -> int:
        query = await self.__prepare_query__(query)
        result = await self.collection.delete_many(filter=query, session=session)
        return result.deleted_count

    async def aggregate(
        self,
        pipeline: list[dict],
        *,
        session: MongoAsyncClientSession | None = None,
    ) -> list:
        try:
            cursor = await self.collection.aggregate(pipeline=pipeline, session=session)
            return await cursor.to_list()
        except OperationFailure as e:
            msg = f'Error during pipeline execution in aggregate: {e}'
            raise MongoPipelineException(msg) from None

    async def aggregate_paginated(
        self,
        pipeline: list[dict],
        skip: int = 0,
        limit: int = 0,
        *,
        session: MongoAsyncClientSession | None = None,
    ) -> tuple[int, list[dict[str, Any]]]:
        page: list[dict[str, Any]] = [{'$skip': skip}]
        if limit:
            page.append({'$limit': limit})

        try:
            cursor = await self.collection.aggregate(
                pipeline=[*pipeline, {'$facet': {'total': [{'$count': 'total'}], 'data': page}}],
                session=session,
                allowDiskUse=True,
            )
            result = await cursor.to_list()
        except OperationFailure as e:
            msg = f'Error during pipeline execution in aggregate_paginated: {e}'
            raise MongoPipelineException(msg) from None

        facet = result[0] if result else {'total': [], 'data': []}
        total = facet['total'][0]['total'] if facet['total'] else 0

        return total, facet['data']

    async def aggregate_iter(
        self,
        pipeline: list[dict],
        *,
        session: MongoAsyncClientSession | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        try:
            cursor = await self.collection.aggregate(pipeline=pipeline, session=session, allowDiskUse=True)
            async for document in cursor:
                yield document
        except OperationFailure as e:
            msg = f'Error during pipeline execution in aggregate_iter: {e}'
            raise MongoPipelineException(msg) from None

    async def _update_indexes(self) -> None:
        expected = dict(getattr(self.Meta, 'collection_index_to_keys', {}) or {})
        options = dict(getattr(self.Meta, 'collection_index_options', {}) or {})
        existing = await self.collection.index_information()
        existing_names = set(existing.keys())

        for idx_name in expected:
            idx_opts = dict(options.get(idx_name, {}))
            # Backward compatibility: legacy repositories encode uniqueness in the name.
            if 'unique' in idx_name.lower():
                idx_opts['unique'] = True
            options[idx_name] = idx_opts

        for idx_name in existing_names - {'_id_'}:
            if idx_name not in expected:
                await self.collection.drop_index(idx_name)
                logger.debug(f'Dropped unexpected index `{idx_name}`')

        for idx_name, keys in expected.items():
            try:
                # Matching indexes are left intact; MongoDB checks the normalized definition.
                await self.collection.create_index(keys, name=idx_name, **options[idx_name])
            except OperationFailure as error:
                if idx_name not in existing_names or idx_name == '_id_' or error.code not in (85, 86):
                    raise
                await self.collection.drop_index(idx_name)
                await self.collection.create_index(keys, name=idx_name, **options[idx_name])
                logger.info(f'Rebuilt changed index `{idx_name}`')
            else:
                if idx_name not in existing_names:
                    logger.debug(f'Created index `{idx_name}`')

    async def create_collection(self) -> None:
        try:
            await self._database.create_collection(self.Meta.collection_name)
            logger.debug(f'Collection `{self.Meta.collection_name}` has been created')
        except CollectionInvalid:
            pass  # Collection already exists
        await self._update_indexes()
        await self._post_create_collection()

    async def _post_create_collection(self) -> None: ...
