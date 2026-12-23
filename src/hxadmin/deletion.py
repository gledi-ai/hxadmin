"""Read-only impact analysis for the built-in deletion confirmation workflow."""

import json
from collections import defaultdict, deque
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from hashlib import sha256
from hmac import digest
from itertools import groupby
from typing import Any, Literal, cast

from sqlalchemy import Column, MetaData, Table, inspect, select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import (
    ArgumentError,
    NoReferencedColumnError,
    NoReferencedTableError,
    SQLAlchemyError,
)
from sqlalchemy.orm import Mapper, RelationshipDirection, RelationshipProperty, Session, with_parent
from sqlalchemy.orm.attributes import NO_VALUE
from sqlalchemy.orm.collections import collection_adapter
from sqlalchemy.orm.exc import UnmappedColumnError
from starlette.requests import Request

from hxadmin.fields import Field
from hxadmin.i18n import gettext as _
from hxadmin.tables import TableView
from hxadmin.views import ModelView

type Effect = Literal["target", "cascade", "unlink", "update", "block", "unknown"]
type TableKey = tuple[str, str]
type RowKey = tuple[str, str]


def _serialized(value: Any) -> str:
    # Keep bytes, decimals, dates and other driver values in the fingerprint,
    # including fields which are deliberately omitted from audit history.
    return json.dumps(value, sort_keys=True, default=repr, ensure_ascii=True)


@dataclass(slots=True)
class _Row:
    table: Table
    values: dict[str, Any]
    key: RowKey
    count: int = 1


@dataclass(frozen=True, slots=True)
class _Reference:
    child: TableKey
    parent: TableKey
    local: tuple[str, ...]
    remote: tuple[str, ...]
    action: str

    @property
    def relationship(self) -> tuple[TableKey, TableKey, tuple[tuple[str, str], ...]]:
        return self.child, self.parent, tuple(sorted(zip(self.local, self.remote, strict=False)))


@dataclass(slots=True)
class ImpactGroup:
    effect: Effect
    name: str
    records: list[str] = field(default_factory=list)
    notes: set[str] = field(default_factory=set)
    count: int = 0


@dataclass(slots=True)
class DeletionImpact:
    groups: list[ImpactGroup]
    blocked: bool
    restricted: bool
    uncertain: bool
    uninspectable: bool
    fingerprint: str
    order: list[str]

    def token(self, secret: bytes, selection: Any, revisions: Sequence[int]) -> str:
        payload = _serialized([selection, revisions, self.fingerprint])
        return digest(secret, payload.encode(), "sha256").hex()


def _label(view: ModelView[Any], request: Request, obj: Any) -> str:
    # Use a visible scalar field. Application display hooks can combine related
    # or restricted data, so they are unsuitable for this cross-view report.
    field = view.fields.get(view.link_name or "")
    password_fields = {
        control.name
        for control in view.writable_fields
        if isinstance(control, Field) and control.widget == "password"
    }
    key_visible = all(view._field_visible(request, "view", name, obj) for name in view.pk_names)
    if (
        isinstance(field, Field)
        and field.kind != "other"
        and field.name not in password_fields
        and view._field_visible(request, "view", field.name, obj)
    ):
        label = str(view._record_value(obj, field.name))
        return f"{label} ({view.pk_of(obj)})" if key_visible and not field.primary_key else label
    if key_visible:
        return f"{view.name} {view.pk_of(obj)}"
    return view.name


class _Collector:
    def __init__(
        self,
        db: Session | Connection,
        request: Request,
        views: Sequence[ModelView[Any]],
        *,
        lock: bool,
    ) -> None:
        self.db = db
        self.request = request
        self.lock = lock
        self.uncertain = False
        self.uninspectable = False
        self.connection = (
            db
            if isinstance(db, Connection)
            else db.connection(bind_arguments={"mapper": views[0]._source})
        )
        inspector = inspect(self.connection)
        self.default_schema = inspector.default_schema_name or ""
        self.fk_enforced = self.connection.dialect.name != "sqlite" or bool(
            self.connection.exec_driver_sql("PRAGMA foreign_keys").scalar()
        )
        self.uncertain |= not self.fk_enforced
        self.views: dict[TableKey, ModelView[Any]] = {}
        self.tables: dict[TableKey, Table] = {}
        self.inspected_schemas: set[str] = set()
        self.inspected_tables: set[TableKey] = set()
        tables: set[Table] = set()
        for view in views:
            source = view._source
            if isinstance(source, Table):
                mapped = [source]
            else:
                mapper = cast(Mapper[Any], inspect(source))
                mapped = [cast(Table, table) for table in mapper.tables if isinstance(table, Table)]
                self.uncertain |= len(mapped) != len(mapper.tables)
                for registered in mapper.registry.mappers:
                    for table in registered.tables:
                        if isinstance(table, Table):
                            tables.update(table.metadata.tables.values())
            for table in mapped:
                key = self._table_key(table)
                self.views.setdefault(key, view)
                self.tables.setdefault(key, table)
                tables.update(table.metadata.tables.values())
        for table in sorted(tables, key=lambda table: table.fullname):
            self.tables.setdefault(self._table_key(table), table)
        self.incoming: dict[TableKey, list[_Reference]] = defaultdict(list)
        self._collect_references(inspector)
        self.rows: dict[RowKey, _Row] = {}
        self.deleted: dict[RowKey, Effect] = {}
        self.pending: deque[RowKey] = deque()
        self.updated: dict[RowKey, set[str]] = defaultdict(set)
        self.unknown: set[RowKey] = set()
        self.blockers: list[tuple[RowKey, frozenset[str]]] = []
        self.orm_handled: set[tuple[RowKey, RowKey, frozenset[str]]] = set()
        self.orm_seen: set[Any] = set()
        self.orm_pending: deque[Any] = deque()
        self.mapped_rows: dict[Any, list[_Row]] = {}
        self.relationship_states: list[tuple[Any, RelationshipProperty[Any], Any]] = []
        self.dependencies: dict[RowKey, set[RowKey]] = defaultdict(set)
        self.roots: dict[RowKey, str] = {}
        self.root_objects: dict[RowKey, tuple[ModelView[Any], Any]] = {}
        self.targets: list[tuple[ModelView[Any], Any]] = []
        self.edges: dict[RowKey, set[tuple[RowKey, str, tuple[str, ...]]]] = defaultdict(set)

    def _table_key(self, table: Table) -> TableKey:
        return (table.schema or self.default_schema, table.name)

    def _collect_references(self, inspector: Any) -> None:
        declared = set()
        for key, table in self.tables.items():
            for fk in table.foreign_key_constraints:
                try:
                    declared.add(
                        _Reference(
                            key,
                            self._table_key(fk.referred_table),
                            tuple(element.parent.name for element in fk.elements),
                            tuple(element.column.name for element in fk.elements),
                            (fk.ondelete or "NO ACTION").upper(),
                        )
                    )
                except (NoReferencedTableError, NoReferencedColumnError):
                    self.uncertain = True

        # Inspect schemas represented by the application metadata. This also
        # discovers incoming foreign keys added by migrations or other clients.
        reflected: set[_Reference] = set()
        for schema in sorted({key[0] for key in self.tables}):
            try:
                with self.connection.begin_nested():
                    inspected, references = self._live_references(inspector, schema)
            except (SQLAlchemyError, NotImplementedError):
                self.uncertain = True
                continue
            self.inspected_schemas.add(schema)
            self.inspected_tables.update(inspected)
            reflected.update(references)
        reflected_relationships: dict[Any, set[str]] = defaultdict(set)
        for fk in reflected:
            reflected_relationships[fk.relationship].add(fk.action)
        for fk in declared:
            if fk.child not in self.inspected_tables:
                reflected.add(fk)
            elif fk.relationship not in reflected_relationships:
                # The declared reference lacks an enforced database constraint.
                # Protect extant references even if the database would allow
                # them to become dangling.
                self.uncertain = True
                reflected.add(replace(fk, action="UNENFORCED"))
            elif fk.action not in reflected_relationships[fk.relationship]:
                self.uncertain = True
        for reference in sorted(
            reflected, key=lambda fk: (fk.child, fk.parent, fk.local, fk.remote, fk.action)
        ):
            self.incoming[reference.parent].append(reference)

    def _live_references(
        self, inspector: Any, schema: str
    ) -> tuple[set[TableKey], set[_Reference]]:
        if self.connection.dialect.name == "sqlite":
            return self._sqlite_references(inspector, schema)
        options = (
            {"postgresql_ignore_search_path": True}
            if self.connection.dialect.name == "postgresql"
            else {}
        )
        constraints = inspector.get_multi_foreign_keys(
            schema=schema if options or schema != self.default_schema else None, **options
        )
        # PostgreSQL reflection with ignore_search_path maps references to
        # the default schema onto the reflected child schema. Resolve that
        # ambiguity for foreign keys in explicitly named non-default schemas.
        default_references = (
            {
                (key, fk["name"])
                for key, foreign_keys in inspector.get_multi_foreign_keys(schema=schema).items()
                for fk in foreign_keys
                if fk.get("referred_schema") is None
            }
            if options and schema != self.default_schema
            else set()
        )
        inspected, references = set(), set()
        for (child_schema, name), foreign_keys in constraints.items():
            child = (child_schema or schema, name)
            inspected.add(child)
            for fk in foreign_keys:
                parent_schema = fk.get("referred_schema") or schema
                if (
                    parent_schema == schema
                    and ((child_schema, name), fk["name"]) in default_references
                ):
                    parent_schema = self.default_schema
                references.add(
                    _Reference(
                        child,
                        (parent_schema, fk["referred_table"]),
                        tuple(fk["constrained_columns"]),
                        tuple(fk["referred_columns"]),
                        (fk.get("options", {}).get("ondelete") or "NO ACTION").upper(),
                    )
                )
        return inspected, references

    def _sqlite_references(
        self, inspector: Any, schema: str
    ) -> tuple[set[TableKey], set[_Reference]]:
        inspected = {(schema, name) for name in inspector.get_table_names(schema=schema)}
        references = set()
        for child in sorted(inspected):
            # SQLite's generic reflection can omit ON DELETE options on
            # inline REFERENCES declarations. The pragma reports the actual
            # actions, including composite and implicit-primary-key references.
            rows = (
                self.connection.exec_driver_sql(
                    "SELECT * FROM pragma_foreign_key_list(?, ?) ORDER BY id, seq",
                    (child[1], schema),
                )
                .mappings()
                .all()
            )
            for _id, values in groupby(rows, key=lambda row: row["id"]):
                parts = list(values)
                head = parts[0]
                parent = (schema, head["table"])
                remote = tuple(part["to"] for part in parts)
                if any(name is None for name in remote):
                    remote = tuple(
                        inspector.get_pk_constraint(parent[1], schema=schema)["constrained_columns"]
                    )
                references.add(
                    _Reference(
                        child,
                        parent,
                        tuple(part["from"] for part in parts),
                        remote,
                        head["on_delete"].upper(),
                    )
                )
        return inspected, references

    def _resolve_table(self, key: TableKey) -> Table | None:
        if key[0] in self.inspected_schemas and key not in self.inspected_tables:
            self.uncertain = self.uninspectable = True
            return None
        if key not in self.tables:
            schema, name = key
            try:
                with self.connection.begin_nested():
                    self.tables[key] = Table(
                        name,
                        MetaData(),
                        schema=schema if schema != self.default_schema else None,
                        autoload_with=self.connection,
                        resolve_fks=False,
                    )
            except (SQLAlchemyError, NotImplementedError):
                self.uncertain = self.uninspectable = True
                return None
        return self.tables[key]

    def _row(self, table: Table, values: dict[str, Any]) -> _Row:
        pk = [values[col.key] for col in table.primary_key]
        key = (_serialized(self._table_key(table)), _serialized(pk if pk else values))
        if not pk:
            self.uncertain = True
        if key not in self.rows:
            self.rows[key] = _Row(table, values, key)
        return self.rows[key]

    def _read(self, table: Table, clauses: Sequence[Any]) -> list[_Row]:
        stmt = select(table).where(*clauses)
        if self.lock:
            stmt = stmt.with_for_update()
        result = self.connection.execute(stmt).mappings().all()
        rows: dict[RowKey, _Row] = {}
        counts: dict[RowKey, int] = defaultdict(int)
        for mapping in result:
            row = self._row(table, {col.key: mapping[col] for col in table.c})
            counts[row.key] += 1
            rows[row.key] = row
        for key, row in rows.items():
            row.count = max(row.count, counts[key])
        return list(rows.values())

    def _mapped_rows(self, obj: Any) -> list[_Row]:
        state = inspect(obj)
        if state.identity_key in self.mapped_rows:
            return self.mapped_rows[state.identity_key]
        mapper = state.mapper
        rows = []
        for table in mapper.tables:
            if not isinstance(table, Table):
                self.uncertain = True
                continue
            columns = list(table.primary_key) or [
                col for col in mapper.primary_key if col.table is table
            ]
            if not columns:
                self.uncertain = True
                continue
            clauses = [
                col == getattr(obj, mapper.get_property_by_column(col).key) for col in columns
            ]
            rows.extend(self._read(table, clauses))
        if not rows:
            self.uncertain = True
        self.mapped_rows[state.identity_key] = rows
        return rows

    def _delete(self, row: _Row, effect: Effect) -> None:
        if row.key not in self.deleted:
            self.pending.append(row.key)
            self.deleted[row.key] = effect
        elif effect == "target":
            self.deleted[row.key] = effect

    def _relation_effect(
        self, parent: _Row, child: _Row, columns: Sequence[Column[Any]], effect: Effect
    ) -> None:
        names = frozenset(col.key for col in columns)
        self.orm_handled.add((parent.key, child.key, names))
        self.edges[child.key].add((parent.key, effect, tuple(sorted(names))))
        if effect in ("cascade", "unlink"):
            self._delete(child, effect)
            self.dependencies[parent.key].add(child.key)
        elif effect == "block":
            self.blockers.append((child.key, names))
        else:
            self.updated[child.key].update(names)

    @staticmethod
    def _loaded_members(state: Any, rel: RelationshipProperty[Any]) -> frozenset[Any] | None:
        loaded = state.attrs[rel.key].loaded_value
        if loaded is NO_VALUE:
            return None
        related = (
            list(collection_adapter(loaded))
            if rel.uselist
            else ([] if loaded is None else [loaded])
        )
        return frozenset(inspect(obj).identity_key for obj in related)

    def relationships_stable(self) -> bool:
        return all(
            self._loaded_members(state, rel) == members
            for state, rel, members in self.relationship_states
        )

    def _orm(self, obj: Any) -> None:
        state = inspect(obj)
        mapper = state.mapper
        key = state.identity_key
        if key in self.orm_seen:
            return
        self.orm_seen.add(key)
        parents = self._mapped_rows(obj)
        parent_by_table = {row.table: row for row in parents}
        for row in parents:
            self._delete(row, "cascade")

        db = cast(Session, self.db)
        for rel in mapper.relationships:
            self.uncertain |= rel.post_update
            if rel.viewonly or rel.passive_deletes == "all":
                continue
            if rel.direction == RelationshipDirection.MANYTOONE and not rel.cascade.delete:
                continue
            loaded = state.attrs[rel.key].loaded_value
            if rel.lazy not in ("dynamic", "write_only"):
                self.relationship_states.append((state, rel, self._loaded_members(state, rel)))
            if loaded is NO_VALUE and rel.passive_deletes:
                continue
            if rel.lazy in ("dynamic", "write_only"):
                self.uncertain = True
                loaded = NO_VALUE
            if loaded is NO_VALUE:
                try:
                    criterion = with_parent(obj, getattr(mapper.class_, rel.key))
                except ArgumentError:
                    self.uncertain = True
                    continue
                related = db.scalars(select(rel.mapper.class_).where(criterion)).unique().all()
            else:
                related = (
                    list(collection_adapter(loaded))
                    if rel.uselist
                    else ([] if loaded is None else [loaded])
                )
            if rel.secondary is not None and not isinstance(rel.secondary, Table):
                self.uncertain = True
            for other in related:
                children = self._mapped_rows(other)
                if isinstance(rel.secondary, Table):
                    # The ORM removes link rows even without a delete cascade.
                    pairs = [
                        (local, remote, mapper, obj) for local, remote in rel.synchronize_pairs
                    ] + [
                        (local, remote, rel.mapper, other)
                        for local, remote in rel.secondary_synchronize_pairs
                    ]
                    clauses = [
                        remote == getattr(record, owner.get_property_by_column(local).key)
                        for local, remote, owner, record in pairs
                    ]
                    if not rel.synchronize_pairs or not rel.secondary_synchronize_pairs:
                        self.uncertain = True
                        clauses = []
                    for link in self._read(rel.secondary, clauses) if clauses else ():
                        for parent in parents:
                            columns = [
                                remote
                                for local, remote in rel.synchronize_pairs
                                if local.table is parent.table
                            ]
                            if columns:
                                self._relation_effect(parent, link, columns, "unlink")
                if rel.cascade.delete:
                    for child in children:
                        self._delete(child, "cascade")
                        for parent in parents:
                            self.dependencies[parent.key].add(child.key)
                            self.edges[child.key].add((parent.key, "cascade", ()))
                    self.orm_pending.append(other)
                elif rel.direction == RelationshipDirection.ONETOMANY:
                    for child in children:
                        for parent_table, parent in parent_by_table.items():
                            columns = [
                                remote
                                for local, remote in rel.synchronize_pairs
                                if local.table is parent_table and remote.table is child.table
                            ]
                            if columns:
                                effect = (
                                    "block"
                                    if any(
                                        col.primary_key
                                        or not col.nullable
                                        or col in set(rel.mapper.primary_key)
                                        for col in columns
                                    )
                                    else "update"
                                )
                                self._relation_effect(parent, child, columns, effect)

    def add_target(self, view: ModelView[Any], obj: Any) -> None:
        self.targets.append((view, obj))
        if isinstance(view, TableView):
            values = {col.key: view._record_value(obj, col.key) for col in view.table.c}
            rows = [self._row(view.table, values)]
        else:
            rows = self._mapped_rows(obj)
        for row in rows:
            self._delete(row, "target")
            self.root_objects[row.key] = (view, obj)
            self.roots[row.key] = view.pk_of(obj)
        if not isinstance(view, TableView):
            self.orm_pending.append(obj)

    def _database_effects(self, parent: _Row) -> None:
        for fk in self.incoming.get(self._table_key(parent.table), ()):
            table = self._resolve_table(fk.child)
            if table is None:
                continue
            local = {col.name: col for col in table.c}
            remote = {col.name: col for col in parent.table.c}
            if (
                not fk.local
                or len(fk.local) != len(fk.remote)
                or any(name not in local for name in fk.local)
                or any(name not in remote for name in fk.remote)
            ):
                self.uncertain = self.uninspectable = True
                continue
            columns = [local[name] for name in fk.local]
            values = [parent.values[remote[name].key] for name in fk.remote]
            if any(value is None for value in values):
                continue
            children = self._read(
                table, [col == value for col, value in zip(columns, values, strict=True)]
            )
            names = frozenset(col.key for col in columns)
            action = fk.action if self.fk_enforced else "UNENFORCED"
            for child in children:
                self.dependencies[parent.key].add(child.key)
                if (parent.key, child.key, names) in self.orm_handled:
                    continue
                self.edges[child.key].add((parent.key, action, tuple(sorted(names))))
                if action == "CASCADE":
                    self._delete(child, "cascade")
                elif action == "SET NULL":
                    if any(not col.nullable or col.primary_key for col in columns):
                        self.blockers.append((child.key, names))
                    else:
                        self.updated[child.key].update(names)
                elif action == "SET DEFAULT":
                    self.updated[child.key].update(names)
                    self.uncertain = True
                elif action in ("RESTRICT", "NO ACTION", "UNENFORCED"):
                    self.blockers.append((child.key, names))
                else:
                    self.uncertain = True
                    self.unknown.add(child.key)

    def _field_name(self, view: ModelView[Any], row: _Row, column: str) -> str | None:
        if isinstance(view, TableView):
            return column
        try:
            return inspect(view.model).get_property_by_column(row.table.c[column]).key
        except UnmappedColumnError:
            self.uncertain = True
            return None

    def _notes(
        self, row: _Row, effect: Effect, view: ModelView[Any] | None, obj: Any
    ) -> tuple[str, ...]:
        reasons = {
            "cascade": ("cascade", _("ORM delete cascade")),
            "CASCADE": ("cascade", _("Database delete cascade")),
            "unlink": ("unlink", _("ORM relationship cleanup")),
            "update": ("update", _("Clear foreign key")),
            "SET NULL": ("update", _("Database sets foreign key to null")),
            "SET DEFAULT": ("update", _("Database sets foreign key to its default")),
            "block": ("block", _("Required relationship")),
            "RESTRICT": ("block", _("Database foreign key restriction")),
            "NO ACTION": ("block", _("Database foreign key restriction")),
            "UNENFORCED": ("block", _("Database foreign key is not enforced")),
        }
        notes = set()
        for _parent, action, columns in self.edges[row.key]:
            kind, reason = reasons.get(action, ("unknown", _("Uncertain relationship effect")))
            if effect == "block" and action == "SET NULL":
                kind, reason = "block", _("Foreign key cannot be cleared")
            if kind != effect:
                continue
            labels = []
            for column in columns:
                if view is None:
                    labels.append(row.table.c[column].name)
                    continue
                name = self._field_name(view, row, column)
                if name in view.fields and view._field_visible(self.request, "view", name, obj):
                    labels.append(view.fields[name].label)
            notes.add(f"{reason} ({', '.join(labels)})" if labels else reason)
        if effect == "block" and not notes:
            notes.add(_("Required relationship"))
        return tuple(sorted(notes))

    def _presentation(
        self, row: _Row, effect: Effect
    ) -> tuple[str, str, bool, tuple[str, ...]] | None:
        root = self.root_objects.get(row.key)
        view = root[0] if root else self.views.get(self._table_key(row.table))
        if view is None:
            # There is no permission or display hook for an unregistered table.
            return row.table.name, "", True, self._notes(row, effect, None, None)
        request = self.request
        if not view.is_accessible(request) or not view.allows_operation(request, "view"):
            return None
        if root:
            obj = root[1]
        else:
            source = view._source
            columns = list(row.table.primary_key)
            if not columns and not isinstance(source, Table):
                columns = list(inspect(source).primary_key)
            if not columns or any(col.key not in row.values for col in columns):
                self.uncertain = True
                return None
            stmt = (
                view.get_query(request)
                .where(*(col == row.values[col.key] for col in columns))
                .execution_options(populate_existing=True)
            )
            if isinstance(view, TableView):
                result = self.db.execute(stmt).mappings().first()
                obj = view._from_row(result) if result is not None else None
            else:
                obj = cast(Session, self.db).scalars(stmt).first()
            if obj is None:
                return None
        allowed = True
        if effect in ("target", "cascade", "unlink"):
            allowed = view.allows_record_operation(request, "delete", obj)
        elif effect == "update":
            allowed = view.allows_record_operation(request, "edit", obj)
            for column in self.updated[row.key]:
                name = self._field_name(view, row, column)
                allowed = (
                    allowed
                    and name is not None
                    and name in view.fields
                    and view._field_visible(request, "view", name, obj)
                    and view._field_editable(request, "edit", name, obj)
                )
        elif effect == "unknown":
            allowed = view.allows_record_operation(request, "delete", obj) and (
                view.allows_record_operation(request, "edit", obj)
            )
        return view.name, _label(view, request, obj), allowed, self._notes(row, effect, view, obj)

    def finish(self) -> DeletionImpact:
        while self.orm_pending:
            self._orm(self.orm_pending.popleft())
        while self.pending:
            self._database_effects(self.rows[self.pending.popleft()])
        effects = (
            dict.fromkeys(self.unknown, "unknown")
            | dict.fromkeys(self.updated, "update")
            | self.deleted
        )
        for key, columns in self.blockers:
            if key not in self.deleted and not columns.issubset(self.updated[key]):
                effects[key] = "block"
        groups: dict[tuple[Effect, str], ImpactGroup] = {}
        blocked, restricted = self.uninspectable, False
        fingerprint = []
        root_state = []
        for view, obj in self.targets:
            group = groups.setdefault(("target", view.name), ImpactGroup("target", view.name))
            group.count += 1
            group.records.append(_label(view, self.request, obj))
            root_state.append(
                (
                    view.pk_of(obj),
                    {
                        name: view._record_value(obj, name)
                        for name, field in view.fields.items()
                        if isinstance(field, Field)
                    },
                )
            )
        for key, kind in sorted(effects.items()):
            effect = cast(Effect, kind)
            row = self.rows[key]
            presented = self._presentation(row, effect)
            if presented is None:
                restricted = blocked = True
            else:
                name, label, allowed, notes = presented
                blocked |= effect == "block" or not allowed
                restricted |= not allowed
                if effect != "target":
                    group = groups.setdefault((effect, name), ImpactGroup(effect, name))
                    group.count += row.count
                    group.notes.update(notes)
                    if label:
                        group.records.append(label)
            fingerprint.append(
                (
                    key,
                    row.values,
                    row.count,
                    effect,
                    sorted(self.updated[key]),
                    sorted(self.edges[key]),
                    presented,
                )
            )
        # For Core self-references, delete selected dependent rows before their
        # selected parent (including when the FK has ON DELETE CASCADE).
        ordered: dict[str, None] = {}
        visited: set[RowKey] = set()
        for root in sorted(self.roots):
            stack = [(root, False)]
            while stack:
                key, expanded = stack.pop()
                if expanded:
                    if key in self.roots:
                        ordered[self.roots[key]] = None
                elif key not in visited:
                    visited.add(key)
                    stack.append((key, True))
                    stack.extend(
                        (child, False)
                        for child in sorted(self.dependencies[key], reverse=True)
                        if child in self.deleted
                    )
        payload = _serialized(
            [
                sorted(root_state, key=lambda entry: entry[0]),
                fingerprint,
                self.uncertain,
                self.uninspectable,
            ]
        )
        return DeletionImpact(
            list(groups.values()),
            blocked,
            restricted,
            self.uncertain,
            self.uninspectable,
            sha256(payload.encode()).hexdigest(),
            list(ordered),
        )


def deletion_impact(
    db: Session | Connection,
    request: Request,
    view: ModelView[Any],
    objects: Sequence[Any],
    views: Sequence[ModelView[Any]],
    *,
    lock: bool,
) -> DeletionImpact:
    ordered_views = (view, *(other for other in views if other is not view))
    # A related view's scoped query can eager-load a collection. SQLAlchemy
    # treats loaded and unloaded relationships differently under passive_deletes.
    # Recheck against the state that the delete operation will actually receive.
    for _attempt in range(3):
        collector = _Collector(db, request, ordered_views, lock=lock)
        for obj in objects:
            collector.add_target(view, obj)
        impact = collector.finish()
        if collector.relationships_stable():
            return impact
    impact.blocked = impact.uncertain = impact.uninspectable = True
    return impact
