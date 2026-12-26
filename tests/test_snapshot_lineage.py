import json
import os
from pathlib import Path

import pytest

from clawbox.cube.snapshot_lineage import authoritative_ranges, page_lookup


def _lineage(snapshot: Path, layers: list[dict], logical: int) -> None:
    Path(str(snapshot) + ".lineage.json").write_text(json.dumps({
        "schema_version": 2,
        "logical_bytes": logical,
        "layers": layers,
    }), encoding="utf-8")


def test_newest_lineage_version_excludes_overlapped_ancestor_pages(tmp_path):
    page = 4096
    snapshot = tmp_path / "guest.mem"
    layers = tmp_path / "guest.mem.layers"
    layers.mkdir()
    base = tmp_path / "base.mem"
    base.write_bytes(b"A" * (4 * page))
    head = layers / "000001.mem"
    head.write_bytes(b"B" * (4 * page))
    os.link(head, snapshot)
    _lineage(snapshot, [
        {"name": "000000.mem", "external_path": str(base),
         "ranges": [{"gpa": 0, "offset": 0, "length": 4 * page}]},
        {"name": "000001.mem",
         "ranges": [{"gpa": page, "offset": page, "length": 2 * page}]},
    ], 4 * page)

    selected = authoritative_ranges(snapshot, json.loads(Path(str(snapshot) + ".lineage.json").read_text()))

    assert [(r.path, r.gpa, r.offset, r.length) for r in selected] == [
        (base, 0, 0, page),
        (head, page, page, 2 * page),
        (base, 3 * page, 3 * page, page),
    ]


def test_guest_physical_address_may_exceed_backing_file_length(tmp_path):
    page = 4096
    snapshot = tmp_path / "guest.mem"
    backing = tmp_path / "base.mem"
    backing.write_bytes(b"A" * (4 * page))
    guest_base = 1024 * 1024 * 1024
    _lineage(snapshot, [{
        "name": "000000.mem", "external_path": str(backing),
        "ranges": [{"gpa": guest_base, "offset": 0, "length": 4 * page}],
    }], 4 * page)

    selected = authoritative_ranges(snapshot, json.loads(Path(str(snapshot) + ".lineage.json").read_text()))

    assert [(r.gpa, r.offset, r.length) for r in selected] == [(guest_base, 0, 4 * page)]


def test_invalid_layer_range_is_rejected(tmp_path):
    backing = tmp_path / 'base'
    backing.write_bytes(b'A' * 4096)
    with pytest.raises(RuntimeError, match='invalid or unaligned'):
        authoritative_ranges(tmp_path / 'guest', dict(schema_version=2, logical_bytes=4096,
            layers=[dict(external_path=str(backing), ranges=[dict(gpa=0, offset=4096, length=4096)])]))


@pytest.mark.parametrize("unordered", [True, False])
def test_sparse_lookup_agrees_with_full_sweep(tmp_path, unordered):
    page = 4096
    logical = 64 * page
    layers = []
    for i in range(5):
        path = tmp_path / str(i)
        path.write_bytes(bytes(logical))
        runs = [dict(gpa=(128+j)*page, length=page, offset=(63-j)*page)
                for j in range(i, 64, i+2)]
        layers.append(dict(external_path=str(path), ranges=runs[::-1] if unordered else runs))
    doc = dict(schema_version=2, logical_bytes=logical, layers=layers)
    lookup = page_lookup(tmp_path / "vm", doc)
    expected = {r.gpa + delta: (r.layer_index, r.path, r.offset + delta)
                for r in authoritative_ranges(tmp_path / "vm", doc)
                for delta in range(0, r.length, page)}
    for gpa in range(0, 200*page, page):
        assert lookup(gpa) == expected.get(gpa)
