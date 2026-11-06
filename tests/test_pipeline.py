
import pytest

from dug_bot_kg import pipeline
from dug_bot_kg.build import KGBuilder


def build_both(crawl_dir, tmp_path, **kwargs):
    builder = KGBuilder()
    builder.build([crawl_dir])
    builder.write(tmp_path / "sequential")
    summary = pipeline.run([crawl_dir], tmp_path / "parallel", **kwargs)
    return builder, summary


@pytest.mark.parametrize("workers, chunk_bytes, buckets", [
    (2, 1, 3),         # every folder its own chunk: merges across chunks and buckets
    (1, 2**30, 1),     # one chunk, one bucket
])
def test_parallel_build_matches_sequential(crawl_dir, tmp_path, workers, chunk_bytes, buckets):
    builder, summary = build_both(crawl_dir, tmp_path, workers=workers, chunk_bytes=chunk_bytes, buckets=buckets)
    for name in ("nodes.jsonl", "edges.jsonl"):
        assert (tmp_path / "parallel" / name).read_bytes() == (tmp_path / "sequential" / name).read_bytes()
    expected = builder.summary()
    assert summary["counters"] == {**expected["counters"], "folders_failed": 0}
    for key in ("nodes", "edges", "nodes_by_category", "edges_by_predicate", "failed_folders"):
        assert summary[key] == expected[key], key
    assert not (tmp_path / "parallel" / pipeline.SHARDS_DIR).exists()


def test_truncated_file_is_recorded_not_fatal(crawl_dir, tmp_path):
    damaged = crawl_dir / "phs1.v1.dd_b.data_dict"
    data = (damaged / "elements.txt").read_bytes()
    (damaged / "elements.txt").write_bytes(data[: len(data) // 2])  # truncated gzip stream
    summary = pipeline.run([crawl_dir], tmp_path / "out", workers=2, chunk_bytes=1, buckets=2)
    assert summary["failed_folders"] == [str(damaged)]
    assert summary["counters"]["folders_failed"] == 1
    assert summary["counters"]["folders_processed"] == 1


def test_zeroed_file_is_recorded(crawl_dir, tmp_path):
    damaged = crawl_dir / "phs1.v1.dd_a.data_dict"
    size = (damaged / "expanded_concepts.txt").stat().st_size
    (damaged / "expanded_concepts.txt").write_bytes(b"\0" * size)  # right size, zeroed contents
    summary = pipeline.run([crawl_dir], tmp_path / "out", workers=1, chunk_bytes=1, buckets=2)
    assert summary["failed_folders"] == [str(damaged)]


def test_plan_chunks_keeps_folder_order(crawl_dir):
    folders = sorted(p for p in crawl_dir.iterdir())
    chunks = pipeline.plan_chunks(folders, chunk_bytes=1)
    assert [f for chunk, _ in chunks for f in chunk] == folders
    assert len(chunks) == len(folders)
