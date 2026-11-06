"""Reading Dug annotate artifacts (elements.txt / expanded_concepts.txt).

The files are jsonpickle-encoded Dug objects, optionally gzip-compressed.
Rather than running jsonpickle (slow, and it needs the Dug classes or stubs),
``decode`` walks the parsed JSON once, resolves ``py/id`` back-references and
turns every pickled object into a plain dict of its fields, so a DugVariable
comes back as ``{"id": ..., "name": ..., "concepts": {...}, ...}``.
"""

import gzip
from pathlib import Path
from typing import Any

import orjson

GZIP_MAGIC = b"\x1f\x8b"

# The only jsonpickle tags Dug's output uses (py/object, py/state, py/id, py/set,
# py/newargs, py/tuple); any other reserved tag means the format changed.
UNSUPPORTED_TAGS = frozenset({
    "py/b64", "py/b85", "py/bytes", "py/function", "py/initargs", "py/iterator", "py/module",
    "py/newargsex", "py/newobj", "py/property", "py/reduce", "py/ref", "py/repr", "py/seq", "py/type",
})
_PENDING = object()


class DecodeError(ValueError):
    """The file is not jsonpickle output in the shape this decoder understands."""


def read_gzip_or_plain_text(path):
    """ Read a local .txt/.jsonl artifact, decompressing it if it was
    gzip-written by write_object; falls back to plain text for artifacts
    written before compression was added. """
    with open(path, 'rb') as stream:
        raw = stream.read()
    if raw[:2] == GZIP_MAGIC:
        return gzip.decompress(raw).decode('utf-8')
    return raw.decode('utf-8')


def decode(data: Any) -> Any:
    """Resolve jsonpickle tags in parsed JSON, reusing its dicts and lists in place.

    ``py/id`` indexes every container in the order jsonpickle's Unpickler
    registers them (each object, dict and list as it is entered; tuples and sets
    are not registered), so the walk must visit them in exactly that order.
    """
    refs: list = []
    register = refs.append

    def restore(x: Any) -> Any:
        if type(x) is list:
            register(x)
            for i, value in enumerate(x):
                if type(value) is dict or type(value) is list:
                    restored = restore(value)
                    if restored is not value:
                        x[i] = restored
            return x
        if "py/id" in x:
            index = x["py/id"]
            if not 0 <= index < len(refs) or refs[index] is _PENDING:
                raise DecodeError(f"py/id {index} has no restored target ({len(refs)} known)")
            return refs[index]
        if "py/object" in x:
            return restore_object(x)
        if "py/tuple" in x:
            return tuple(restore_value(v) for v in x["py/tuple"])
        if "py/set" in x:
            return [restore_value(v) for v in x["py/set"]]
        if not UNSUPPORTED_TAGS.isdisjoint(x):
            raise DecodeError(f"unsupported jsonpickle tag in {sorted(UNSUPPORTED_TAGS & x.keys())}")
        register(x)
        for key, value in x.items():
            if type(value) is dict or type(value) is list:
                restored = restore(value)
                if restored is not value:
                    x[key] = restored
        return x

    def restore_value(x: Any) -> Any:
        return restore(x) if type(x) is dict or type(x) is list else x

    def restore_object(x: dict) -> Any:
        index = len(refs)
        register(_PENDING)
        args = restore_value(x["py/newargs"]) if "py/newargs" in x else ()
        fields = {key: restore_value(value) for key, value in x.items() if not key.startswith("py/")}
        if "py/state" in x:
            # Pydantic models pickle their fields as {"__dict__": {...}, "__pydantic_*__": ...}.
            state = restore_value(x["py/state"])
            fields.update(state.get("__dict__", state) if type(state) is dict else {})
        if args:
            # A str subclass such as linkml's ClassDefinitionName: the value is its constructor argument.
            if len(args) != 1 or not isinstance(args[0], str):
                raise DecodeError(f"unexpected py/newargs for {x['py/object']}: {args!r}")
            obj = args[0]
        else:
            obj = fields
        refs[index] = obj
        return obj

    return restore_value(data)


def load_pickled(path: str | Path) -> Any:
    """Decode a jsonpickle artifact into plain dicts/lists; None if the file is empty."""
    text = read_gzip_or_plain_text(path).strip()
    if not text:
        return None
    return decode(orjson.loads(text))
