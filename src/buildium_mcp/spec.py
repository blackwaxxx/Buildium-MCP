"""OpenAPI spec loading, endpoint indexing, and bounded $ref resolution.

The Buildium spec is ~2.7MB: 298 paths, 462 operations, 519 schemas. Generating
one MCP tool per operation would swamp the model's context before it did any
work, so instead we index the spec and expose search/describe/call. Schemas are
resolved lazily and depth-capped — describe_endpoint returns something a model
can actually read, not a 40-level inlined object graph.
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from .guards import NAME_FIELDS
from .hints import notes_for

HTTP_METHODS = ("get", "post", "put", "patch", "delete")

# Depth at which we stop inlining nested schemas and emit a pointer instead.
MAX_SCHEMA_DEPTH = 6

_TOKEN_RE = re.compile(r"[a-z0-9]+")

# What may stand for a path parameter. ASCII only: \d also matches other
# scripts' digits, which int() on the far side reads as the same number.
_ID_RE = re.compile(r"[0-9]{1,19}")
_WORD_RE = re.compile(r"[A-Za-z0-9_-]+")
_PLACEHOLDER_RE = re.compile(r"\{[A-Za-z0-9_]+\}")

_STOPWORDS = frozenset(
    "a all an and are at by do does for from has have how i in is it list me my of on "
    "or our show that the their they this to what when where which who with write".split()
)

# Words people use for things Buildium calls something else. Keys are stemmed;
# each value is one or more words that must all describe the endpoint.
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "activity": ("transaction",),
    "arrear": ("outstanding balance",),
    "chart": ("gl account",),
    "debt": ("outstanding balance",),
    "delinquency": ("outstanding balance",),
    "delinquent": ("outstanding balance",),
    "document": ("file",),
    "fee": ("charge",),
    "gl": ("general ledger",),
    "invoice": ("bill",),
    "landlord": ("owner",),
    "ledger": ("transaction",),
    "maintenance": ("work order",),
    "overdue": ("outstanding balance", "bill"),
    "owe": ("outstanding balance",),
    "owed": ("outstanding balance",),
    "pay": ("payment",),
    "photo": ("image",),
    "property": ("rental",),
    "repair": ("work order",),
    "rent": ("lease",),
    "renter": ("tenant",),
    "resident": ("tenant",),
    "unpaid": ("outstanding balance", "bill"),
}


def _tokenize(text: str) -> list[str]:
    """Split into lowercase tokens, also breaking camelCase and snake_case."""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", text or "")
    return _TOKEN_RE.findall(spaced.lower())


def _stem(token: str) -> str:
    """Fold a plural onto its singular. Crude, but both sides are folded alike."""
    if len(token) > 4 and token.endswith("ies"):
        return token[:-3] + "y"
    if len(token) > 3 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


def _flatten_all_of(node: dict[str, Any]) -> dict[str, Any]:
    """Collapse `allOf` composition into the object it describes.

    Every request body in this spec is wrapped as
    `{"allOf": [{"$ref": "...PostMessage"}]}`. Left alone, `describe_endpoint`
    hands a model a schema whose top level has no `properties` and no
    `required` — the fields it needs are one level down, inside a single-member
    list. Models read that as "no required fields" and send empty bodies.

    Merging is only attempted when every member is a plain object schema.
    `oneOf` and `anyOf` are genuine alternatives and are never touched.
    """
    members = node.get("allOf")
    if not isinstance(members, list) or not members:
        return node
    if not all(isinstance(m, dict) for m in members):
        return node
    # A member carrying its own composition keyword is not safely mergeable.
    if any(k in m for m in members for k in ("oneOf", "anyOf", "not")):
        return node

    merged: dict[str, Any] = {k: v for k, v in node.items() if k != "allOf"}
    properties: dict[str, Any] = dict(merged.get("properties") or {})
    required: list[str] = list(merged.get("required") or [])

    for member in members:
        for key, value in member.items():
            if key == "properties" and isinstance(value, dict):
                properties.update(value)
            elif key == "required" and isinstance(value, list):
                required.extend(r for r in value if r not in required)
            elif key not in merged:
                merged[key] = value

    if properties:
        merged["properties"] = properties
        merged.setdefault("type", "object")
    if required:
        merged["required"] = required
    return merged


@dataclass(frozen=True)
class QueryParam:
    """One query parameter, as the spec declares it."""

    kind: str | None = None         # integer, number, boolean, date, date-time, string
    many: bool = False              # several values, separated by commas
    values: tuple[str, ...] = ()    # the only ones accepted, if listed

    @property
    def expects(self) -> str:
        if self.values:
            return f"one of {', '.join(self.values)}"
        return {
            "integer": "a whole number up to 2147483647", "number": "a number", "boolean": "true or false",
            "date": "a date like 2026-01-31",
            "date-time": "a date or time like 2026-01-31 or 2026-01-31T00:00:00Z",
        }.get(self.kind or "", "a value")

    def read(self, value: Any) -> str | None:
        """`value` as text Buildium will understand, or None if there is none."""
        if isinstance(value, float) and value.is_integer():
            value = int(value)  # some JSON clients write 50 as 50.0
        text = str(value).strip()
        if self.values:
            return {v.lower(): v for v in self.values}.get(text.lower())
        if self.kind == "boolean":
            return text.lower() if text.lower() in ("true", "false") else None
        if self.kind in ("integer", "number"):
            digits = r"-?[0-9]{1,18}" + (r"(\.[0-9]+)?" if self.kind == "number" else "")
            if not re.fullmatch(digits, text):
                return None
            # Buildium's integers are 32 bits, and it ignores a larger one:
            # offset=5000000000 returned the first page.
            too_big = self.kind == "integer" and abs(int(text)) >= 2**31
            return None if too_big else text
        if self.kind in ("date", "date-time"):
            # A time needs its minutes: Buildium ignores 2026-06-01T00.
            if not re.fullmatch(r"\d{4}-\d\d-\d\d([T ]\d\d:\d\d[0-9:.]*(Z|[+-]\d\d:?\d\d)?)?",
                                text):
                return None
            try:
                datetime.fromisoformat(text)
            except ValueError:
                return None
            return text
        return str(value)


_PAGING = QueryParam(kind="integer")


@dataclass(frozen=True)
class Endpoint:
    method: str
    path: str
    operation_id: str
    tags: tuple[str, ...]
    summary: str
    description: str
    deprecated: bool = False
    # Path parameters that are words rather than numeric IDs.
    text_params: frozenset[str] = frozenset()
    query_params: dict[str, QueryParam] = field(
        repr=False, compare=False, default_factory=dict)
    _path_tokens: frozenset[str] = field(repr=False, default=frozenset())
    _search_tokens: frozenset[str] = field(repr=False, default=frozenset())
    _field_tokens: frozenset[str] = field(repr=False, default=frozenset())

    @property
    def key(self) -> str:
        return f"{self.method.upper()} {self.path}"

    def brief(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "method": self.method.upper(),
            "path": self.path,
            "operationId": self.operation_id,
            "tags": list(self.tags),
            "summary": self.summary,
        }
        if self.deprecated:
            # Surfaced structurally, not left buried in prose. 16 operations
            # return 410 Gone from 2026-10-19, and a caller picking
            # one out of search results needs to see that at the point of
            # choosing rather than after building a call around it.
            out["deprecated"] = True
            out["deprecation_notice"] = self.deprecation_notice()
        return out

    def deprecation_notice(self, today: date | None = None) -> str:
        """The replacement and retirement date, lifted out of the description."""
        match = re.search(
            r"deprecated and will start returning \*\*(\d+ Gone)\*\* on (\d{4}-\d{2}-\d{2})\."
            r"\s*Use `([^`]+)` instead",
            self.description,
        )
        if match and date.fromisoformat(match.group(2)) <= (today or date.today()):
            return (
                f"Retired: returns {match.group(1)} since {match.group(2)}. "
                f"Use {match.group(3)} instead."
            )
        if match:
            return (
                f"Starts returning {match.group(1)} on {match.group(2)}; "
                f"replacement is {match.group(3)}. Until then this endpoint is "
                "still live, and existing records are not necessarily migrated "
                "— if the replacement comes back empty, this one is still where "
                "the data is. Do not abandon it on the strength of this notice "
                "alone."
            )
        return "Deprecated; see the endpoint description."


class SpecIndex:
    """Searchable index over the Buildium OpenAPI document."""

    def __init__(self, spec_path: Path):
        self.spec_path = spec_path
        with spec_path.open("r", encoding="utf-8") as fh:
            self.spec: dict[str, Any] = json.load(fh)
        self._schemas: dict[str, Any] = self.spec.get("components", {}).get("schemas", {})
        self.endpoints: list[Endpoint] = []
        self._by_key: dict[str, Endpoint] = {}
        self._name_fields: dict[str, frozenset[str]] = {}
        self._path_words: frozenset[str] = frozenset()
        self._build()

    # -- construction ------------------------------------------------------

    def _build(self) -> None:
        for path, path_item in self.spec.get("paths", {}).items():
            if not isinstance(path_item, dict):
                continue
            for method in HTTP_METHODS:
                op = path_item.get(method)
                if not isinstance(op, dict):
                    continue
                tags = tuple(op.get("tags") or ())
                summary = (op.get("summary") or "").strip()
                description = (op.get("description") or "").strip()
                operation_id = op.get("operationId") or ""
                deprecated = bool(op.get("deprecated"))
                tokens = frozenset(map(_stem, (
                    _tokenize(path)
                    + _tokenize(summary)
                    + _tokenize(operation_id)
                    + [t for tag in tags for t in _tokenize(tag)]
                    + [method]
                )))
                params = [self._follow(p) for p in
                          [*path_item.get("parameters", []), *op.get("parameters", [])]]
                ep = Endpoint(
                    method=method,
                    path=path,
                    operation_id=operation_id,
                    tags=tags,
                    summary=summary,
                    description=description,
                    deprecated=deprecated,
                    text_params=frozenset(
                        p["name"] for p in params if p.get("in") == "path"
                        and self._follow(p.get("schema") or {}).get("type") == "string"
                    ),
                    query_params={
                        p["name"]: self._query_param(p.get("schema") or {})
                        for p in params if p.get("in") == "query"
                    },
                    _path_tokens=frozenset(map(_stem, _tokenize(path))),
                    _search_tokens=tokens,
                    _field_tokens=frozenset(self._property_tokens(
                        [op.get("requestBody"), op.get("responses")], set())),
                )
                self.endpoints.append(ep)
                self._by_key[ep.key] = ep
        self._path_words = frozenset().union(*(ep._path_tokens for ep in self.endpoints))

    # -- lookup ------------------------------------------------------------

    @property
    def tags(self) -> list[str]:
        seen: dict[str, int] = {}
        for ep in self.endpoints:
            for tag in ep.tags:
                seen[tag] = seen.get(tag, 0) + 1
        return [f"{name} ({count})" for name, count in sorted(seen.items())]

    def get(self, method: str, path: str) -> Endpoint | None:
        return self._by_key.get(f"{method.upper()} {path}")

    def methods_at(self, path: str) -> list[str]:
        """The methods this path does have."""
        return [m.upper() for m in HTTP_METHODS if self.resolve_path(m, path)]

    def resolve_path(self, method: str, path: str) -> tuple[Endpoint, str] | None:
        """Resolve a caller-supplied path to (spec endpoint, concrete request path).

        The endpoint is the templated spec entry used for validation and schema
        lookup; the second element is the path to send, spelled as the spec
        does with the caller's IDs filled in. Tolerates a missing /v1 prefix, a
        trailing slash, and any case.

        An ID must be plain digits. Buildium decodes the path it receives, so
        /v1/leases/%31%32%33 is lease 123 there while looking like no record
        at all to the write guard, which reads the string returned here. An
        unfilled {placeholder} also matches, so that a template can be
        described; it is the caller's job not to send one.
        """
        segments = path.strip("/").split("/")
        if segments[0].lower() != "v1":
            segments.insert(0, "v1")
        for ep in self.endpoints:
            if ep.method != method.lower():
                continue
            template = ep.path.strip("/").split("/")
            if len(template) == len(segments) and all(
                self._segment_matches(ep, t, s) for t, s in zip(template, segments)
            ):
                # Literal segments beat placeholders: /images/order is not the
                # image whose ID is "order". Digits settle every case but an
                # unfilled placeholder, which only ever matches its own kind.
                return ep, "/" + "/".join(
                    s if t.startswith("{") else t for t, s in zip(template, segments)
                )
        return None

    @staticmethod
    def _segment_matches(ep: Endpoint, template: str, segment: str) -> bool:
        if not template.startswith("{"):
            return template.lower() == segment.lower()
        if _PLACEHOLDER_RE.fullmatch(segment):
            return True
        pattern = _WORD_RE if template[1:-1] in ep.text_params else _ID_RE
        return pattern.fullmatch(segment) is not None

    # -- query parameters --------------------------------------------------

    def _query_param(self, schema: dict[str, Any]) -> QueryParam:
        schema = self._follow(schema)
        many = schema.get("type") == "array"
        item = self._follow(schema.get("items") or {}) if many else schema
        kind = item.get("format") if item.get("format") in ("date", "date-time") \
            else item.get("type")
        return QueryParam(kind=kind, many=many,
                          values=tuple(str(v) for v in item.get("enum") or ()))

    @staticmethod
    def check_query(
        ep: Endpoint, query: dict[str, Any] | None
    ) -> tuple[dict[str, Any], str | None]:
        """(the query as Buildium will read it, what is wrong with it or None).

        Buildium ignores a parameter it does not know, and returns everything:
        asked for leaseids=5 it sent all 240 leases, and for LeaseStatuses, in
        that case, the same. It ignores most values it cannot read too, such as
        leasedateto=soon. None of that is visible in the reply.
        """
        # Paging is harmless where it is not declared: such an endpoint returns
        # everything, and is reported as doing so.
        params = {"limit": _PAGING, "offset": _PAGING, **ep.query_params}
        names = {name.lower(): name for name in params}
        clean: dict[str, Any] = {}
        for given, value in (query or {}).items():
            if value is None:
                continue
            name = names.get(str(given).lower())
            if name is None:
                valid = ", ".join(sorted(ep.query_params)) or "none"
                ignores = ("ignores one it does not know and returns unfiltered results"
                           if ep.method == "get" else "ignores one it does not know")
                return {}, (f"{given!r} is not a query parameter of {ep.key}. Buildium "
                            f"{ignores}. Parameters: {valid}.")
            if name in clean:
                return {}, f"{name!r} is given more than once, in different cases."

            param = params[name]
            is_list = isinstance(value, (list, tuple))
            items = list(value) if is_list else (
                # A comma in a tenant's name is part of the name.
                str(value).split(",") if isinstance(value, str)
                and (param.many or param.values) else [value])
            if not items or any(v is None or not str(v).strip() for v in items):
                return {}, (f"{name!r} is empty, or has an empty item. Buildium treats "
                            "that as no filter and returns everything. If a lookup found "
                            "nothing to filter by, the answer is none; otherwise leave "
                            "it out.")
            if len(items) > 1 and not param.many:
                return {}, (f"{name!r} takes one value on {ep.key}, not {len(items)}. "
                            "Make one call for each.")
            read = [param.read(item) for item in items]
            if None in read:
                bad = items[read.index(None)]
                return {}, (f"{bad!r} is not {param.expects}, which {name!r} needs on "
                            f"{ep.key}. Buildium would ignore it or match nothing, "
                            "without saying so.")
            if name == "limit" and int(read[0]) < 1 or name == "offset" and int(read[0]) < 0:
                return {}, (f"{name!r} must be {'1' if name == 'limit' else '0'} or more, "
                            f"not {value!r}.")
            clean[name] = read if is_list and param.many else ",".join(read)
        return clean, None

    # -- body fields -------------------------------------------------------

    def unknown_field(self, ep: Endpoint, body: Any) -> str | None:
        """The first thing in `body` this endpoint's schema does not have, as a
        path like 'Tenants[0].Nickname', or None. Case matters."""
        pending: list[tuple[str, Any, Any]] = [("", body, self.body_schema(ep))]
        while pending:
            where, value, schema = pending.pop()
            properties, items, is_open = self.shape(schema)
            if isinstance(value, dict):
                for key, child in value.items():
                    path = f"{where}.{key}" if where else str(key)
                    if key in properties:
                        pending.append((path, child, properties[key]))
                    elif not is_open:
                        return path
            elif isinstance(value, list):
                if items is None:
                    return f"{where or 'the body'}, given as a list,"
                pending.extend((f"{where}[{i}]", v, items) for i, v in enumerate(value))
        return None

    def body_schema(self, ep: Endpoint) -> Any:
        """The schema of this endpoint's request body, unresolved."""
        op = self.spec["paths"][ep.path][ep.method]
        content = self._follow(op.get("requestBody") or {}).get("content") or {}
        media = content.get("application/json") or next(iter(content.values()), {})
        return media.get("schema") or {}

    def reply_schema(self, ep: Endpoint) -> Any:
        """The schema of what this endpoint answers with, unresolved."""
        replies = self.spec["paths"][ep.path][ep.method].get("responses") or {}
        for status, reply in replies.items():
            if str(status).startswith("2"):
                content = self._follow(reply).get("content") or {}
                media = content.get("application/json") or next(iter(content.values()), {})
                return media.get("schema") or {}
        return {}

    def kind(self, schema: Any) -> str | None:
        """The JSON type of a schema node: "integer", "string" and so on."""
        node = self._follow(schema) if isinstance(schema, dict) else {}
        for part in (node, *(node.get("allOf") or [])):
            found = self._follow(part).get("type")
            if found:
                return found
        return None

    def values(self, schema: Any) -> list[Any]:
        """The values a schema node lists, if it does."""
        node = self._follow(schema) if isinstance(schema, dict) else {}
        for part in (node, *(node.get("allOf") or [])):
            found = self._follow(part).get("enum")
            if found:
                return found
        return []

    def requires(self, schema: Any, field: str) -> bool:
        """Whether a body must have this field, given as 'Lines[0].Amount'."""
        required = False
        for part in re.findall(r"[^.\[\]]+", field):
            properties, items, _open = self.shape(schema)
            if part.isdigit():
                schema, required = items, False
                continue
            names, pending = set(), [schema]
            while pending:
                node = pending.pop()
                node = self._follow(node) if isinstance(node, dict) else {}
                names.update(node.get("required") or [])
                pending.extend(node.get("allOf") or [])
            required = part in names
            schema = properties.get(part)
        return required

    def shape(self, schema: Any) -> tuple[dict[str, Any], Any, bool]:
        """(properties, item schema, whether undescribed keys are expected)."""
        properties: dict[str, Any] = {}
        items = None
        is_open = False
        pending, seen = [schema], set()
        while pending:
            node = pending.pop()
            if not isinstance(node, dict):
                continue
            ref = node.get("$ref")
            if isinstance(ref, str):
                if ref not in seen:
                    seen.add(ref)
                    pending.append(self._deref(ref))
                continue
            properties.update(node.get("properties") or {})
            items = node.get("items", items)
            is_open = is_open or bool(node.get("additionalProperties")) or (
                node.get("type") == "object" and "properties" not in node
                and node.get("additionalProperties") is None)
            for keyword in ("allOf", "oneOf", "anyOf"):
                pending.extend(node.get(keyword) or [])
        return properties, items, is_open

    def name_fields(self, ep: Endpoint) -> frozenset[str]:
        """Where this endpoint's request body has a human-readable name.

        Lowercase, with list positions blank: 'tenants[].firstname'.
        """
        if ep.key not in self._name_fields:
            op = self.spec["paths"][ep.path][ep.method]
            found: set[str] = set()
            body = self._follow(op.get("requestBody") or {})
            for media in (body.get("content") or {}).values():
                self._walk_names(media.get("schema"), "", frozenset(), found)
            self._name_fields[ep.key] = frozenset(found)
        return self._name_fields[ep.key]

    def _follow(self, node: dict[str, Any]) -> dict[str, Any]:
        ref = node.get("$ref")
        return self._deref(ref) if isinstance(ref, str) else node

    def _walk_names(
        self, node: Any, prefix: str, seen: frozenset[str], found: set[str]
    ) -> None:
        if not isinstance(node, dict):
            return
        ref = node.get("$ref")
        if isinstance(ref, str):
            if ref not in seen:
                self._walk_names(self._deref(ref), prefix, seen | {ref}, found)
            return
        for name, child in (node.get("properties") or {}).items():
            where = f"{prefix}{name.lower()}"
            if name in NAME_FIELDS:
                found.add(where)
            self._walk_names(child, where + ".", seen, found)
        self._walk_names(node.get("items"), prefix.removesuffix(".") + "[].", seen, found)
        for keyword in ("allOf", "oneOf", "anyOf"):
            for member in node.get(keyword) or []:
                self._walk_names(member, prefix, seen, found)

    # -- search ------------------------------------------------------------

    def _property_tokens(self, node: Any, seen: set[str]) -> set[str]:
        """Words in the names of every field below a schema node."""
        if isinstance(node, list):
            return set().union(*(self._property_tokens(item, seen) for item in node))
        if not isinstance(node, dict):
            return set()
        ref = node.get("$ref")
        if isinstance(ref, str):
            if ref in seen:
                return set()
            seen.add(ref)
            return self._property_tokens(self._deref(ref), seen)
        words: set[str] = set()
        for key, value in node.items():
            if key == "properties" and isinstance(value, dict):
                for name, child in value.items():
                    words.update(map(_stem, _tokenize(name)))
                    words |= self._property_tokens(child, seen)
            elif isinstance(value, (dict, list)):
                words |= self._property_tokens(value, seen)
        return words

    def search(self, query: str, limit: int = 25, method: str | None = None) -> list[Endpoint]:
        """Rank endpoints by how much of the query they match.

        A word counts most in the path, slightly less in the summary, tag or
        operation ID, less again through a synonym, and very little where it only
        names a field the endpoint returns or accepts. Rare words outweigh common
        ones: in "tenant balance", half the API is about tenants. Exact substring
        hits on the path are boosted, since callers usually know roughly what
        resource they want ("lease transactions", "work orders").
        """
        tokens = _tokenize(query)
        words = [_stem(t) for t in tokens if t not in _STOPWORDS] or [_stem(t) for t in tokens]
        candidates = [ep for ep in self.endpoints
                      if not method or ep.method == method.lower()]
        if not words or not candidates:
            return []

        # Buildium runs words together: "gl accounts" is /v1/glaccounts.
        joined = {word: a + b for a, b in zip(words, words[1:]) for word in (a, b)
                  if a + b in self._path_words}
        rows = {word: [self._word_score(ep, word, joined.get(word)) for ep in candidates]
                for word in dict.fromkeys(words)}
        weights = {word: math.log(1 + len(candidates) / (sum(s >= 0.5 for s in row)
                                                         or len(candidates)))
                   for word, row in rows.items()}
        q_lower = query.lower().strip()
        scored: list[tuple[float, Endpoint]] = []

        for position, ep in enumerate(candidates):
            matched = sum(row[position] * weights[word] for word, row in rows.items())
            if not matched:
                continue
            score = matched / sum(weights.values())
            if q_lower in ep.path.lower():
                score += 1.5
            if q_lower in ep.summary.lower():
                score += 0.75
            # Prefer shallower paths: /v1/leases beats /v1/leases/{id}/notes/{nid}
            score -= ep.path.count("/") * 0.02
            # A deprecated endpoint still ranks, since its notice names the
            # replacement, but never above an equally good live one.
            if ep.deprecated:
                score -= 0.3
            scored.append((score, ep))

        # Reads before writes where nothing else separates them.
        scored.sort(key=lambda pair: (-pair[0], pair[1].method != "get",
                                      pair[1].path, pair[1].method))
        return [ep for _, ep in scored[:limit]]

    @staticmethod
    def _word_score(ep: Endpoint, word: str, joined: str | None) -> float:
        if word in ep._path_tokens or joined in ep._path_tokens:
            return 1.0
        named = word in ep._search_tokens
        best = 0.9 if named else 0.3 if word in ep._field_tokens else 0.0
        for synonym in _SYNONYMS.get(word, ()):
            parts = synonym.split()
            if "".join(parts) in ep._path_tokens or all(p in ep._path_tokens for p in parts):
                return 0.95 if named else 0.85
            if all(p in ep._search_tokens for p in parts):
                best = max(best, 0.7)
        return best

    # -- schema resolution -------------------------------------------------

    def _deref(self, ref: str) -> dict[str, Any]:
        if not ref.startswith("#/"):
            return {"unresolved$ref": ref}
        node: Any = self.spec
        for part in ref[2:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            if not isinstance(node, dict) or part not in node:
                return {"unresolved$ref": ref}
            node = node[part]
        return node if isinstance(node, dict) else {"unresolved$ref": ref}

    def resolve(
        self,
        node: Any,
        depth: int = 0,
        seen: frozenset[str] = frozenset(),
    ) -> Any:
        """Inline $refs up to MAX_SCHEMA_DEPTH, breaking cycles."""
        if isinstance(node, list):
            return [self.resolve(item, depth, seen) for item in node]
        if not isinstance(node, dict):
            return node

        if "$ref" in node and isinstance(node["$ref"], str):
            ref = node["$ref"]
            name = ref.rsplit("/", 1)[-1]
            if ref in seen:
                return {"$ref": name, "note": "circular reference, not expanded"}
            if depth >= MAX_SCHEMA_DEPTH:
                return {"$ref": name, "note": "depth limit; call describe_schema for detail"}
            return self.resolve(self._deref(ref), depth + 1, seen | {ref})

        out: dict[str, Any] = {}
        for key, value in node.items():
            # Descriptions in this spec are long marketing prose; keep them short.
            if key == "description" and isinstance(value, str) and len(value) > 300:
                out[key] = value[:300] + "…"
            else:
                out[key] = self.resolve(value, depth, seen)
        return _flatten_all_of(out)

    def schema(self, name: str) -> dict[str, Any] | None:
        raw = self._schemas.get(name)
        if raw is None:
            return None
        return self.resolve(raw)

    def schema_names(self, query: str = "", limit: int = 50) -> list[str]:
        names = sorted(self._schemas)
        if query:
            q = query.lower()
            names = [n for n in names if q in n.lower()]
        return names[:limit]

    # -- describe ----------------------------------------------------------

    def describe(self, method: str, path: str) -> dict[str, Any] | None:
        resolved = self.resolve_path(method, path)
        if resolved is None:
            return None
        ep, _concrete = resolved

        path_item = self.spec["paths"][ep.path]
        op = path_item[ep.method]

        params: list[dict[str, Any]] = []
        # Path-level params apply to every operation on that path.
        for raw in list(path_item.get("parameters", [])) + list(op.get("parameters", [])):
            p = self.resolve(raw)
            params.append(
                {
                    "name": p.get("name"),
                    "in": p.get("in"),
                    "required": bool(p.get("required")),
                    "schema": p.get("schema"),
                    "description": p.get("description"),
                }
            )

        body = None
        rb = op.get("requestBody")
        if rb:
            rb = self.resolve(rb)
            content = rb.get("content", {})
            media = content.get("application/json") or next(iter(content.values()), {})
            body = {
                "required": bool(rb.get("required")),
                "schema": media.get("schema"),
            }

        responses: dict[str, Any] = {}
        for code, resp in (op.get("responses") or {}).items():
            if not str(code).startswith("2"):
                continue
            resp = self.resolve(resp)
            content = resp.get("content", {})
            media = content.get("application/json") or next(iter(content.values()), {})
            responses[str(code)] = {
                "description": resp.get("description"),
                "schema": media.get("schema"),
            }

        return {
            "method": ep.method.upper(),
            "path": ep.path,
            "operationId": ep.operation_id,
            "tags": list(ep.tags),
            "deprecated": ep.deprecated,
            **({"deprecation_notice": ep.deprecation_notice()} if ep.deprecated else {}),
            "summary": ep.summary,
            "description": ep.description[:1000] if ep.description else "",
            "parameters": params,
            "requestBody": body,
            "responses": responses,
            **({"notes": notes} if (notes := notes_for(ep.method, ep.path)) else {}),
        }


@lru_cache(maxsize=4)
def load_index(spec_path: Path) -> SpecIndex:
    return SpecIndex(spec_path)
