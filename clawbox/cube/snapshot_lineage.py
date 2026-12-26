"""Resolve native guest addresses to their newest incremental snapshot layer."""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
import heapq
from pathlib import Path
from typing import Any, Mapping

PAGE = 4096


@dataclass(frozen=True, slots=True)
class FileRange:
    path: Path
    offset: int
    length: int
    layer_index: int
    gpa: int = 0


def layer_path(snapshot: Path, layer: Mapping[str, Any]) -> Path:
    external = layer.get("external_path")
    if isinstance(external, str) and external:
        return Path(external)
    return Path(str(snapshot) + ".layers") / str(layer["name"])


def _validated_intervals(snapshot: Path, document: dict):
    sidecar = Path(str(snapshot) + ".lineage.json")
    logical = document.get("logical_bytes")
    layers = document.get("layers")
    if (document.get("schema_version") not in {1, 2}
            or type(logical) is not int or logical <= 0
            or not isinstance(layers, list) or not layers):
        raise RuntimeError(f"invalid native RAM lineage for page preparation: {sidecar}")

    validated = set()
    for layer_index in range(len(layers) - 1, -1, -1):
        layer = layers[layer_index]
        if not isinstance(layer, Mapping):
            raise RuntimeError(f"invalid lineage layer in {sidecar}")
        path = layer_path(snapshot, layer)
        if path not in validated:
            stat = path.stat()
            if path.is_symlink() or stat.st_size != logical:
                raise RuntimeError(f"missing or truncated lineage layer for page preparation: {path}")
            validated.add(path)
        for item in layer.get("ranges") or []:
            if type(item) is not dict and not isinstance(item, Mapping):
                raise RuntimeError(f"invalid lineage range in {sidecar}")
            gpa, offset, length = item.get("gpa"), item.get("offset"), item.get("length")
            if (type(gpa) is not int or type(offset) is not int or type(length) is not int
                    or gpa < 0 or offset < 0 or length <= 0
                    or gpa % PAGE or offset % PAGE or length % PAGE
                    # GPA is a guest-physical address, not an offset into the
                    # sparse backing file.  Real Cube snapshots commonly map
                    # a 3 GiB file into guest addresses from 1 GiB through
                    # beyond 4 GiB.  Only the file range is bounded by the
                    # backing file's logical length.
                    or offset + length > logical):
                raise RuntimeError(f"invalid or unaligned lineage range in {sidecar}")
            yield gpa, gpa + length, layer_index, path, offset


def page_lookup(snapshot: Path, document: dict):
    """Index native runs newest first without flattening every dirty page."""
    layers = []
    current = None
    for start, end, index, path, offset in _validated_intervals(snapshot, document):
        if index != current:
            # Keep one integer index per span. The validated document already
            # contains offsets and lengths, shared with fault-window setup.
            current = index
            starts = []
            layers.append((index, path, starts, document['layers'][index]['ranges']))
        elif start < previous_end:
            # Unordered or overlapping runs in the same layer need the
            # general sweep's tie breaking. Native ordered runs skip it.
            ranges = authoritative_ranges(snapshot, document)
            boundaries = [r.gpa for r in ranges]

            def swept(gpa):
                position = bisect_right(boundaries, gpa) - 1
                if position >= 0:
                    r = ranges[position]
                    if gpa < r.gpa + r.length:
                        return r.layer_index, r.path, r.offset + gpa - r.gpa
                return None

            return swept
        starts.append(start)
        previous_end = end

    def lookup(gpa):
        for index, path, starts, runs in layers:
            position = bisect_right(starts, gpa) - 1
            if position >= 0:
                distance = gpa - starts[position]
                run = runs[position]
                if distance < run['length']:
                    return index, path, run['offset'] + distance
        return None

    return lookup


def authoritative_ranges(snapshot: Path, document: dict) -> list[FileRange]:
    """Resolve overlapping layers once before looking up candidate GPAs."""
    intervals = list(_validated_intervals(snapshot, document))
    boundaries = {edge for item in intervals for edge in item[:2]}

    # Sweep ownership once, O(ranges log ranges). Repeatedly rebuilding an
    # interval union is quadratic for the fragmented dirty layers seen at scale.
    intervals.sort(key=lambda r: r[0])
    points = sorted(boundaries)
    active = []
    cursor = 0
    authoritative: list[FileRange] = []
    for left, right in zip(points, points[1:]):
        while cursor < len(intervals) and intervals[cursor][0] <= left:
            start, end, layer_index, path, offset = intervals[cursor]
            heapq.heappush(active, (-layer_index, start, cursor, end))
            cursor += 1
        while active and active[0][3] <= left:
            heapq.heappop(active)
        if not active:
            continue
        start, end, layer_index, path, offset = intervals[active[0][2]]
        physical_offset = offset + left - start
        if (authoritative and authoritative[-1].path == path
                and authoritative[-1].gpa + authoritative[-1].length == left
                and authoritative[-1].offset + authoritative[-1].length == physical_offset
                and authoritative[-1].layer_index == layer_index):
            previous = authoritative[-1]
            authoritative[-1] = FileRange(path, previous.offset,
                previous.length + right - left, layer_index, previous.gpa)
        else:
            authoritative.append(FileRange(path, physical_offset, right-left,
                layer_index, left))

    return authoritative
