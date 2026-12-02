"""Fetch Biolink types for untyped KG nodes from the SRI Node Normalizer, into a cache file.

The kg_answers neighbours Dug stored carry only id, name and synonyms, so the build gives them
``biolink:NamedThing``. ``fetch-node-types`` asks NodeNorm for their types once and writes a JSON
cache; ``build-kg --node-types`` reads it, so builds stay offline and repeatable.
"""

import datetime
import json
import logging
import time
import urllib.request
from collections.abc import Iterable
from pathlib import Path

import orjson

from . import biolink

logger = logging.getLogger(__name__)

NODENORM_URL = "https://nodenormalization-sri.renci.org"
BATCH = 1000
RETRIES = 3


def _request(url: str, payload: dict | None = None, timeout: int = 120) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    for attempt in range(1, RETRIES + 1):
        try:
            # urllib picks up https_proxy from the environment.
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read())
        except OSError:
            if attempt == RETRIES:
                raise
            logger.warning("NodeNorm request failed (attempt %d), retrying", attempt, exc_info=True)
            time.sleep(5 * attempt)
    raise AssertionError("unreachable")


def fetch_types(curies: list[str], url: str = NODENORM_URL) -> dict[str, list[str]]:
    """CURIE -> NodeNorm types (most specific first); [] for CURIEs NodeNorm doesn't know."""
    types = {}
    for start in range(0, len(curies), BATCH):
        batch = curies[start:start + BATCH]
        result = _request(f"{url}/get_normalized_nodes",
                          {"curies": batch, "conflate": True, "drug_chemical_conflate": False, "description": False})
        for curie in batch:
            types[curie] = (result.get(curie) or {}).get("type") or []
        logger.info("NodeNorm %d/%d", min(start + BATCH, len(curies)), len(curies))
    return types


def untyped_ids(nodes_path: Path) -> list[str]:
    with open(nodes_path, "rb") as stream:
        return [node["id"] for node in map(orjson.loads, stream) if node["category"] == [biolink.NAMED_THING]]


def fetch_node_types(kg_dir: Path, out: Path, url: str = NODENORM_URL) -> dict:
    curies = untyped_ids(kg_dir / "nodes.jsonl")
    logger.info("%d untyped nodes in %s", len(curies), kg_dir)
    cache = {
        "source": url,
        "status": _request(f"{url}/status"),
        "fetched": datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds"),
        "from_kg": str(kg_dir),
        "types": fetch_types(curies, url),
    }
    out.write_bytes(orjson.dumps(cache, option=orjson.OPT_INDENT_2 | orjson.OPT_SORT_KEYS))
    return cache


def load_node_types(path: Path) -> dict[str, list[str]]:
    return orjson.loads(path.read_bytes())["types"]


def summarize(types: dict[str, Iterable[str]]) -> dict:
    known = sum(bool(t) for t in types.values())
    return {"curies": len(types), "with_types": known, "unknown_to_nodenorm": len(types) - known}
