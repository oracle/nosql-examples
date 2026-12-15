# Copyright (c) 2026 Oracle and/or its affiliates.
# Licensed under the Universal Permissive License v 1.0 as shown at
# https://oss.oracle.com/licenses/upl/

import asyncio
from collections.abc import Iterable
from datetime import datetime, timezone
import re
import uuid
from typing import Any

from borneo import (
    DeleteRequest,
    GetRequest,
    PreparedStatement,
    PutRequest,
    QueryRequest,
    NoSQLHandleConfig,
    TableLimits,
    NoSQLHandle,
    PrepareRequest,
    TableRequest,
    GetTableRequest,
    TableNotFoundException
)
from borneo.kv import StoreAccessTokenProvider
from langgraph.store.base import (
    BaseStore,
    GetOp,
    Item,
    ListNamespacesOp,
    Op,
    PutOp,
    Result,
    SearchItem,
    SearchOp,
)

from OracleNoSqlDbConnectionString import OracleNoSqlDbConnectionString


class OracleNoSqlDbStore(BaseStore):
    """LangGraph store backed by an Oracle NoSQL Database table."""
    _pq1: PreparedStatement | None = None  # Prepared statement for _items
    _pq2: PreparedStatement | None = None  # Prepared statement for _get

    @staticmethod
    def create_from_db_connection_string(
        connection_string: str,
        table_name: str = "lc_store",
        debug: bool = False,
        drop_table: bool = False
    ) -> "OracleNoSqlDbStore":
        """Create a store from a NoSQL Database connection string."""
        db_config = OracleNoSqlDbConnectionString(connection_string).get_nosql_handle_config()
        return OracleNoSqlDbStore.create_from_db_config(db_config, table_name, debug, drop_table)

    @staticmethod
    def create_from_db_config(
        db_config: NoSQLHandleConfig,
        table_name: str = "lc_store",
        debug: bool = False,
        drop_table: bool = False
    ) -> "OracleNoSqlDbStore":
        """Create an instance of OracleNoSqlDbStore from a NoSQLHandleConfig."""
        db_handle = NoSQLHandle(db_config)
        return OracleNoSqlDbStore(db_handle, table_name, debug, drop_table)
    
    @staticmethod
    def create_from_db_endpoint(
        db_endpoint: str = "http://localhost:8080",
        table_name: str = "lc_store",
        debug: bool = False,
        drop_table: bool = False
    ) -> "OracleNoSqlDbStore":
        """Create an instance of OracleNoSqlDbStore from a database endpoint."""
        db_config = NoSQLHandleConfig(db_endpoint,  StoreAccessTokenProvider())
        return OracleNoSqlDbStore.create_from_db_config(db_config, table_name, debug, drop_table)

    def __init__(self,
                db_handle: NoSQLHandle,
                table_name: str = "lc_store",
                debug: bool = False,
                drop_table: bool = False,
                storeTableLimits: TableLimits = TableLimits(10, 10, 5)) -> None:
        """Initialize the database-backed store given a NoSQL handle."""
        self._table_name = table_name
        self._debug = debug
        self._drop_table = drop_table
        self._store_table_limits = storeTableLimits

        self._table_exists = False

        self._handle = db_handle
        if not self.create_tables(self._table_name, dropTables=self._drop_table):
            raise RuntimeError(
                f"Failed to initialize Oracle NoSQL tables for '{self._table_name}'."
            )

    def get_db_handle(self) -> NoSQLHandle:
        """Get the underlying NoSQL handle."""
        return self._handle

    def create_tables(self, table_name: str, dropTables: bool = False) -> bool:
        """Create the Oracle NoSQL Database table if it doesn't exist.
           Only first time at init, drop the table if dropTables is True.
        """
        table_name = self._validate_table_name(table_name)
        if self._table_exists:
            return False  # Table already created, no need to create again
        if not self._handle:
            raise ValueError("NoSQL DB handle is not initialized.")

        if dropTables:
            if self._debug:
                print(f"  S: Dropping table '{table_name}' if it exists...")
            ddl = f"""DROP TABLE IF EXISTS {table_name}"""
            result = self._handle.table_request(
                TableRequest()
                .set_statement(ddl)
            )
            result.wait_for_completion(self._handle, 40000, 3000)
            if self._debug:
                print(f"  S:   Table '{table_name}' dropped.")
            self._table_exists = False

        try:
            request = GetTableRequest().set_table_name(table_name)
            self._handle.get_table(request)
            if self._debug:
                print(f"  S: Table '{table_name}' already exists.")
            self._table_exists = True
        except TableNotFoundException:
            if self._debug:
                print(f"  S: Creating table '{table_name}'...")
            ddl = f"""CREATE TABLE IF NOT EXISTS {table_name} (
                        id    string,
                        ns array(string),
                        key   string,
                        val_   JSON,
                        PRIMARY KEY(id)
                )"""
            result = self._handle.table_request(
                TableRequest()
                .set_statement(ddl)
                .set_table_limits(self._store_table_limits)
            )
            result.wait_for_completion(self._handle, 40000, 3000)
            if self._debug:
                print(f"  S:   Table '{table_name}' created.")
            self._table_exists = True

            if self._debug:
                print(f"  S:   Creating indexes on '{table_name}' ...")

            ddl = f"""CREATE INDEX IF NOT EXISTS indx_{table_name}_ns ON {table_name} (ns[])"""
            result = self._handle.table_request(
                TableRequest()
                .set_statement(ddl)
                .set_table_limits(self._store_table_limits)
            )
            result.wait_for_completion(self._handle, 40000, 3000)

            ddl = f"""CREATE INDEX IF NOT EXISTS indx_{table_name}_ns_key ON {table_name} (ns[], key)"""
            result = self._handle.table_request(
                TableRequest()
                .set_statement(ddl)
                .set_table_limits(self._store_table_limits)
            )
            result.wait_for_completion(self._handle, 40000, 3000)
            if self._debug:
                print(f"  S:     Indexes on '{table_name}' created.")

        if not self._table_exists:
            raise RuntimeError(
                f"Failed to initialize Oracle NoSQL tables for '{table_name}'."
            )
        return self._table_exists


    @staticmethod
    def _validate_table_name(table_name: str) -> str:
        if not isinstance(table_name, str) or not re.fullmatch(
            r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*", table_name
        ):
            raise ValueError(
                "table name must contain only SQL identifier segments "
                "separated by dots."
            )
        return table_name


    @staticmethod
    def _get_new_id() -> str:
        # generate an uuid for the item key to ensure uniqueness and avoid collisions
        return str(uuid.uuid4())

    @staticmethod
    def _item_from_row(row: dict) -> Item:
        value = row["val_"]
        value["value"].id = row["id"]
        return Item(
            namespace=tuple(row["ns"]),
            key=row["key"],
            value=value["value"],
            created_at=datetime.fromisoformat(value["created_at"]),
            updated_at=datetime.fromisoformat(value["updated_at"]),
        )

    def _get_item(self, namespace: tuple[str, ...], key: str) -> tuple[str , Item] | tuple[None, None]:
        # request = (GetRequest().set_table_name(self._table_name)
        #            .set_key({"key": self._item_key(namespace, key)}))
        # row = self._handle.get(request).get_value()
        # exec a query to get the item by namespace and key

        # stmt = f"DECLARE $ns ARRAY<STRING>; \
        #          DECLARE $k STRING; \
        #          SELECT * FROM {self._table_name} $t WHERE $t.ns = $ns AND $t.key = $k"
        # request = PrepareRequest().set_statement(stmt)
        # preparedResult = self._handle.prepare(request)
        # prepared = preparedResult.get_prepared_statement()
        # request.set_variable("$ns", list(namespace))
        # request.set_variable("$k", key)


        stmt = f"SELECT * FROM {self._table_name} $t"
        bindings = {}
        predicates = []
        for part_no, part in enumerate(namespace or ()):
            if not isinstance(part, str):
                raise ValueError("namespace prefix must contain only strings.")
            variable = f"$ns{part_no}"
            bindings[variable] = part
            predicates.append(f"$t.ns[{part_no}] = {variable}")
        bindings["$k"] = key
        predicates.append(f"$t.key = $k")
        if predicates:
            declarations = " ".join(f"{variable} STRING;" for variable in bindings)
            stmt = "DECLARE " + declarations + " " + stmt + " WHERE " + " AND ".join(predicates)

        if self._pq2 is None:
            request = PrepareRequest().set_statement(stmt)
            preparedResult = self._handle.prepare(request)
            self._pq2 = preparedResult.get_prepared_statement()

        prepared = self._pq2.copy_statement()
        for variable, value in bindings.items():
            prepared.set_variable(variable, value)

        request = QueryRequest().set_prepared_statement(prepared)

        row = None
        for r in self._handle.query(request).get_results():
            row = r
            break  # only expect one result
        return [row["id"],  self._item_from_row(row)] if row is not None else [None, None]

    def _items(self, namespace_prefix: tuple[str, ...] | None, offset: int | None, limit: int | None) -> Iterable[Item]:
        stmt = f"SELECT * FROM {self._table_name} $t"
        bindings = {}
        predicates = []
        for part_no, part in enumerate(namespace_prefix or ()):
            if not isinstance(part, str):
                raise ValueError("namespace prefix must contain only strings.")
            variable = f"$ns{part_no}"
            bindings[variable] = part
            predicates.append(f"$t.ns[{part_no}] = {variable}")
        if predicates:
            declarations = " ".join(f"{variable} STRING;" for variable in bindings)
            stmt = "DECLARE " + declarations + " " + stmt + " WHERE " + " AND ".join(predicates)
        if limit is not None:
            stmt += f" LIMIT {limit}"
        if offset is not None:
            stmt += f" OFFSET {offset}"

        # if self._debug:
        #     print(f"S: Executing query: {stmt} with bindings: {bindings}")

        if bindings:
            if self._pq1 is None:
                self._pq1 = self._handle.prepare(
                    PrepareRequest().set_statement(stmt)
                ).get_prepared_statement()
            prepared = self._pq1.copy_statement()
            for variable, value in bindings.items():
                prepared.set_variable(variable, value)
            request = QueryRequest().set_prepared_statement(prepared)
        else:
            request = QueryRequest().set_statement(stmt)

        try:
            while True:
                for row in self._handle.query(request).get_results():
                    yield self._item_from_row(row)
                if request.is_done():
                    break
        finally:
            request.close()  # Ensure resources are released after query completion


    def _list_namespaces(self, limit: int | None, offset: int | None) -> Iterable[tuple[str, ...]]:
        stmt = f"SELECT DISTINCT [t.ns[0 : $i]] AS ns \
                 FROM {self._table_name} t, \
                      [0, 1, 2, 3, 4, 5, 6, 7, 8, 9] AS $digits, \
                      [seq_transform($digits[], \
                          seq_transform($digits[], 10 * $sq1 + $sq2)) \
                      ][0 : size(t.ns) - 1] AS $i \
                 ORDER BY concat(t.ns[0 : $i])"
        if limit is not None:
            stmt += f" LIMIT {limit}"
        if offset is not None:
            stmt += f" OFFSET {offset}"
        request = QueryRequest().set_statement(stmt)
        try:
            while True:
                for row in self._handle.query(request).get_results():
                    yield tuple(row["ns"])
                if request.is_done():
                    break
        finally:
            request.close()


    @staticmethod
    def _matches_namespace(namespace: tuple[str, ...], conditions) -> bool:
        for condition in conditions or ():
            path = condition.path
            if len(path) > len(namespace):
                return False
            if condition.match_type == "prefix":
                candidate = namespace[:len(path)]
            elif condition.match_type == "suffix":
                candidate = namespace[len(namespace) - len(path):]
            else:
                raise ValueError(f"Unsupported namespace match type: {condition.match_type}")
            if any(pattern != "*" and pattern != part
                   for pattern, part in zip(path, candidate)):
                return False
        return True

    @staticmethod
    def _matches_filter_value(value: Any, condition: Any) -> bool:
        """Match LangGraph filters, including nested values and comparisons."""
        if isinstance(condition, dict):
            if any(key.startswith("$") for key in condition):
                return all(
                    OracleNoSqlDbStore._compare_filter_value(value, op, expected)
                    for op, expected in condition.items()
                )
            return isinstance(value, dict) and all(
                OracleNoSqlDbStore._matches_filter_value(value.get(key), expected)
                for key, expected in condition.items()
            )
        if isinstance(condition, (list, tuple)):
            return (
                isinstance(value, (list, tuple))
                and len(value) == len(condition)
                and all(
                    OracleNoSqlDbStore._matches_filter_value(actual, expected)
                    for actual, expected in zip(value, condition)
                )
            )
        return value == condition


    @staticmethod
    def _compare_filter_value(value: Any, op: str, expected: Any) -> bool:
        if op == "$eq":
            return value == expected
        if op == "$ne":
            return value != expected
        if op == "$gt":
            return float(value) > float(expected)
        if op == "$gte":
            return float(value) >= float(expected)
        if op == "$lt":
            return float(value) < float(expected)
        if op == "$lte":
            return float(value) <= float(expected)
        raise ValueError(f"Unsupported operator: {op}")


    def batch(self, ops: Iterable[Op]) -> list[Result]:
        """Execute operations synchronously in order against the database."""
        results: list[Result] = []
        for op in ops:
            if isinstance(op, PutOp):
                id, item = self._get_item(op.namespace, op.key)
                if id and op.value is None:
                    if self._debug:
                        print(f"S: Deleting memory id: '{id}'...")
                    self._handle.delete(DeleteRequest().set_table_name(self._table_name)
                                        .set_key({"id": id}))
                else:
                    id = id if id else self._get_new_id()
                    now = datetime.now(timezone.utc)
                    row = {"id": id,
                           "key": op.key,
                           "ns": list(op.namespace),
                           "val_": {
                                "value": dict(op.value),
                                "created_at": item.created_at if item else now.isoformat(),
                                "updated_at": now.isoformat(),
                          }}
                    if self._debug:
                        print(f"S: Inserting/Updating memory with id:{id} ...")
                    self._handle.put(PutRequest().set_table_name(self._table_name)
                                     .set_value(row))
                results.append(None)

            elif isinstance(op, GetOp):
                id, item = self._get_item(op.namespace, op.key)
                if self._debug:
                    print(f"S: Getting item with ns:{op.namespace} key:'{op.key}'...")
                results.append(item)

            elif isinstance(op, SearchOp):
                if self._debug:
                    print(f"S: Searching items with namespace prefix '{op.namespace_prefix}'...")
                if op.query is not None:
                    raise NotImplementedError("Semanic search is not supported in OracleNoSqlDbStore.")
                matches = [
                    SearchItem(namespace=item.namespace, key=item.key, value=item.value,
                               created_at=item.created_at, updated_at=item.updated_at)
                    for item in self._items(op.namespace_prefix, None, None)
                        if item.namespace[:len(op.namespace_prefix)] == op.namespace_prefix
                            and (op.filter is None or
                                all(self._matches_filter_value(item.value.get(k), v)
                                    for k, v in op.filter.items()))
                ]
                results.append(matches[op.offset:op.offset + op.limit])
            elif isinstance(op, ListNamespacesOp):
                if self._debug:
                    print(f"S: Listing namespaces with match conditions '{op.match_conditions}'...")    
                namespaces = {namespace for namespace in self._list_namespaces(None, None)
                              if self._matches_namespace(namespace, op.match_conditions)}
                if op.max_depth is not None:
                    namespaces = {ns[:op.max_depth] for ns in namespaces}
                results.append(sorted(namespaces)[op.offset:op.offset + op.limit])

            else:
                raise ValueError(f"Unsupported operation type: {type(op)}")

        return results


    async def abatch(self, ops: Iterable[Op]) -> list[Result]:
        """Execute multiple operations asynchronously in a single batch."""
        return await asyncio.to_thread(self.batch, ops)
