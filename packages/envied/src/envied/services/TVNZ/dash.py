"""
Repair ad-break boundary mismatches in a DASH MPD.

Targets renditions whose real segment grid does not match the SegmentTimeline
declared in the MPD (e.g. longer GOPs or different IDR/frame boundaries around
SCTE-35 ad splices). Gives mismatched renditions their own AdaptationSet with
a corrected timeline discovered via Range box reads (sidx/moof) and HEAD probes.

Credit to the robots.
"""

from __future__ import annotations

import contextlib
import copy
import logging
import re
import struct
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any
from urllib.parse import urljoin

from lxml import etree

_ISO_DUR = re.compile(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?")
_TEMPLATE_TOKEN = re.compile(r"\$(?:(\$)|([A-Za-z]+)(?:%([^$]+))?)\$")
_INHERIT_ATTRS = (
    "media",
    "timescale",
    "initialization",
    "startNumber",
    "presentationTimeOffset",
    "availabilityTimeOffset",
)
_MIN_MAX_ATTRS = ("minBandwidth", "maxBandwidth", "minWidth", "maxWidth", "minHeight", "maxHeight")
_GRID_DIVISORS = (2, 3, 4)
_COMMON_GOP_SECONDS = (1, 2, 3, 4, 5, 6, 8, 10, 12)
_STEP_FRACTIONS = ((1, 4), (1, 3), (1, 2), (2, 3), (3, 4), (1, 1), (4, 3), (2, 1))
_BOX_READ_BYTES = 4096
_INIT_READ_BYTES = 16384

ExistsFn = Callable[[str], bool]
FetchFn = Callable[[str, int], bytes | None]
Timeline = list[tuple[int, int]]


def _strip_ns(tag: Any) -> str:
    return tag.split("}", 1)[1] if isinstance(tag, str) and "}" in tag else (tag if isinstance(tag, str) else "")


def _child(parent: etree._Element, name: str) -> etree._Element | None:
    return next((n for n in parent if _strip_ns(n.tag) == name), None)


def _children(parent: etree._Element, name: str) -> list[etree._Element]:
    return [n for n in parent if _strip_ns(n.tag) == name]


def _mk(parent: etree._Element, name: str) -> etree._Element:
    ns = parent.tag[: parent.tag.index("}") + 1] if isinstance(parent.tag, str) and parent.tag.startswith("{") else ""
    return etree.SubElement(parent, ns + name)


def _iso_to_ticks(value: str | None, timescale: int) -> int | None:
    if not value or timescale <= 0 or not (m := _ISO_DUR.search(value)):
        return None
    h, mn, s = m.groups()
    secs = int(h or 0) * 3600 + int(mn or 0) * 60 + float(s or 0)
    return round(secs * timescale) if secs > 0 else None


def _is_video_adaptation(adaptation: etree._Element) -> bool:
    if (ct := adaptation.get("contentType")) is not None:
        return ct.lower() == "video"
    if (mt := adaptation.get("mimeType")) is not None:
        return mt.lower().startswith("video/")
    for cc in _children(adaptation, "ContentComponent"):
        if (cc_ct := cc.get("contentType")) is not None:
            return cc_ct.lower() == "video"
    return any((r.get("mimeType") or "").lower().startswith("video/") for r in _children(adaptation, "Representation"))


def _parse_frame_ticks(adaptation: etree._Element, rep: etree._Element, timescale: int) -> int | None:
    raw = rep.get("frameRate") or adaptation.get("frameRate")
    if not raw or timescale <= 0:
        return None
    try:
        fps = Fraction(raw)
        return max(1, round(Fraction(timescale) / fps)) if fps > 0 else None
    except (ValueError, ZeroDivisionError):
        return None


def _collect_event_ticks(period: etree._Element, video_timescale: int) -> list[int]:
    if video_timescale <= 0:
        return []
    ticks: set[int] = set()
    for es in _children(period, "EventStream"):
        try:
            es_ts = int(es.get("timescale", "1") or 1)
        except ValueError:
            continue
        if es_ts <= 0:
            continue
        for ev in _children(es, "Event"):
            if (raw_pt := ev.get("presentationTime")) is not None:
                try:
                    ticks.add(round(int(raw_pt) * video_timescale / es_ts))
                except ValueError:
                    pass
    return sorted(ticks)


def _iter_boxes(data: bytes, start: int = 0, end: int | None = None) -> Iterable[tuple[bytes, int, int]]:
    limit = len(data) if end is None else min(end, len(data))
    pos = start
    while pos + 8 <= limit:
        size, btype = struct.unpack(">I4s", data[pos : pos + 8])
        if size == 1:
            if pos + 16 > limit:
                return
            size, hdr = struct.unpack(">Q", data[pos + 8 : pos + 16])[0], 16
        else:
            hdr = 8
            if size == 0:
                size = limit - pos
        if size < hdr:
            return
        box_end = pos + size
        yield btype, pos + hdr, box_end
        if box_end > limit:
            return
        pos = box_end


def _parse_sidx(data: bytes) -> tuple[int, int] | None:
    limit = len(data)
    for btype, p, box_end in _iter_boxes(data):
        if btype != b"sidx" or p + 12 > limit or box_end > limit:
            continue
        ts = struct.unpack(">I", data[p + 8 : p + 12])[0]
        p += 12 + (8 if data[p] == 0 else 16) + 2
        if p + 2 > limit:
            return None
        count = struct.unpack(">H", data[p : p + 2])[0]
        if p + 2 + count * 12 > limit:
            return None
        dur = sum(struct.unpack(">I", data[p + 2 + i * 12 + 4 : p + 2 + i * 12 + 8])[0] for i in range(count))
        return (ts, dur) if ts > 0 and dur > 0 else None
    return None


def _parse_init_timing(data: bytes) -> tuple[int, int] | None:
    mdhd_ts, trex_dur = 0, 0
    for btype, p, box_end in _iter_boxes(data):
        if btype != b"moov" or box_end > len(data):
            continue
        for mtype, mp, mend in _iter_boxes(data, p, box_end):
            if mtype == b"trak":
                for ttype, tp, tend in _iter_boxes(data, mp, mend):
                    if ttype == b"mdia":
                        for dtype, dp, dend in _iter_boxes(data, tp, tend):
                            if dtype == b"mdhd" and dp + 16 <= dend:
                                off = dp + (12 if data[dp] == 0 else 20)
                                if off + 4 <= dend:
                                    mdhd_ts = struct.unpack(">I", data[off : off + 4])[0]
            elif mtype == b"mvex":
                for xtype, xp, xend in _iter_boxes(data, mp, mend):
                    if xtype == b"trex" and xp + 16 <= xend:
                        trex_dur = struct.unpack(">I", data[xp + 12 : xp + 16])[0]
    return (mdhd_ts, trex_dur) if mdhd_ts > 0 else None


def _parse_moof_duration(data: bytes, default_dur: int = 0) -> int | None:
    limit = len(data)
    for btype, p, box_end in _iter_boxes(data):
        if btype != b"moof":
            continue
        total = 0
        for mtype, mp, mend in _iter_boxes(data, p, min(box_end, limit)):
            if mtype != b"traf":
                continue
            tfhd_dur = default_dur
            for ttype, tp, tr_end in _iter_boxes(data, mp, min(mend, limit)):
                end = min(tr_end, limit)
                if ttype == b"tfhd" and tr_end <= limit and tp + 8 <= end:
                    flags = int.from_bytes(data[tp + 1 : tp + 4], "big")
                    off = tp + 8 + (8 if flags & 1 else 0) + (4 if flags & 2 else 0)
                    if (flags & 8) and off + 4 <= end:
                        tfhd_dur = struct.unpack(">I", data[off : off + 4])[0]
                elif ttype == b"trun" and tp + 8 <= end:
                    flags = int.from_bytes(data[tp + 1 : tp + 4], "big")
                    count = struct.unpack(">I", data[tp + 4 : tp + 8])[0]
                    off = tp + 8 + (4 if flags & 1 else 0) + (4 if flags & 4 else 0)
                    if not (flags & 0x100):
                        if tfhd_dur <= 0:
                            return None
                        total += count * tfhd_dur
                    else:
                        stride = 4 + sum(4 for bit in (0x200, 0x400, 0x800) if flags & bit)
                        if off + count * stride > end:
                            return None
                        total += sum(
                            struct.unpack(">I", data[off + i * stride : off + i * stride + 4])[0] for i in range(count)
                        )
        if total > 0:
            return total
    return None


def _resolve_base_url(current_base: str, el: etree._Element) -> str:
    bu = _child(el, "BaseURL")
    return urljoin(current_base, bu.text.strip()) if bu is not None and bu.text and bu.text.strip() else current_base


def _seg_url(base_url: str, template: str, rep: etree._Element, tick: int) -> str:
    rep_id, bw = rep.get("id", ""), rep.get("bandwidth", "")

    def _sub(m: re.Match[str]) -> str:
        if m.group(1):
            return "$"
        name, fmt = m.group(2), m.group(3)
        val: str | int
        if name == "RepresentationID":
            val = rep_id
        elif name == "Bandwidth":
            val = int(bw or 0) if fmt and bw.isdigit() else bw
        elif name == "Time":
            val = tick
        else:
            return m.group(0)
        if fmt:
            try:
                return ("%" + fmt) % val
            except (TypeError, ValueError):
                return str(val)
        return str(val)

    return urljoin(base_url, _TEMPLATE_TOKEN.sub(_sub, template))


def _parse_timeline(tl: etree._Element) -> Timeline:
    out: Timeline = []
    tick = 0
    for s in _children(tl, "S"):
        if "t" in s.attrib:
            tick = int(s.attrib["t"])
        if (d := int(s.attrib["d"])) <= 0:
            continue
        for _ in range(max(0, int(s.get("r", "0") or 0)) + 1):
            out.append((tick, d))
            tick += d
    return out


def _replace_timeline(st: etree._Element, segments: Timeline) -> None:
    for old_tl in _children(st, "SegmentTimeline"):
        st.remove(old_tl)
    tl = _mk(st, "SegmentTimeline")
    if not segments:
        return

    def _emit(t: int, d: int, r: int) -> None:
        s = _mk(tl, "S")
        s.set("t", str(t))
        s.set("d", str(d))
        if r > 0:
            s.set("r", str(r))

    run_t, run_d = segments[0]
    count, expected = 1, run_t + run_d
    for t, d in segments[1:]:
        if t == expected and d == run_d:
            count += 1
            expected += d
        else:
            _emit(run_t, run_d, count - 1)
            run_t, run_d, count, expected = t, d, 1, t + d
    _emit(run_t, run_d, count - 1)


def _attach_template(parent: etree._Element, segments: Timeline, attrs: dict[str, str]) -> None:
    for old in _children(parent, "SegmentTemplate"):
        parent.remove(old)
    st = _mk(parent, "SegmentTemplate")
    for k, v in attrs.items():
        st.set(k, v)
    _replace_timeline(st, segments)


def _update_as_attribs(adaptation: etree._Element) -> None:
    for attr in _MIN_MAX_ATTRS:
        adaptation.attrib.pop(attr, None)
    if not (reps := _children(adaptation, "Representation")):
        return
    if bws := [int(r.get("bandwidth", "0") or 0) for r in reps if "bandwidth" in r.attrib]:
        adaptation.set("minBandwidth", str(min(bws)))
        adaptation.set("maxBandwidth", str(max(bws)))
    for dim, suffix in (("width", "Width"), ("height", "Height")):
        if vals := [int(r.get(dim, "0") or 0) for r in reps if dim in r.attrib]:
            adaptation.set("min" + suffix, str(min(vals)))
            adaptation.set("max" + suffix, str(max(vals)))


def _split_rep(adaptation: etree._Element, rep: etree._Element, segments: Timeline, attrs: dict[str, str]) -> None:
    if len(_children(adaptation, "Representation")) <= 1:
        for stale in _children(rep, "SegmentTemplate"):
            rep.remove(stale)
        if (as_st := _child(adaptation, "SegmentTemplate")) is not None and not attrs:
            _replace_timeline(as_st, segments)
        else:
            _attach_template(adaptation, segments, attrs)
        return

    if (parent := adaptation.getparent() if hasattr(adaptation, "getparent") else None) is None:
        return

    new_as = etree.Element(adaptation.tag, attrib=dict(adaptation.attrib))
    for attr in _MIN_MAX_ATTRS:
        new_as.attrib.pop(attr, None)
    if old_id := new_as.attrib.pop("id", None):
        used = {a.get("id") for a in _children(parent, "AdaptationSet") if a.get("id")}
        n = 0
        while (new_id := f"{old_id}{chr(97 + n) if n < 26 else f'_{n - 25}'}") in used:
            n += 1
        new_as.attrib["id"] = new_id

    for child in adaptation:
        if isinstance(child.tag, str) and _strip_ns(child.tag) not in ("SegmentTemplate", "Representation"):
            new_as.append(copy.deepcopy(child))

    _attach_template(new_as, segments, attrs)
    for stale in _children(rep, "SegmentTemplate"):
        rep.remove(stale)
    adaptation.remove(rep)
    new_as.append(rep)
    _update_as_attribs(new_as)
    _update_as_attribs(adaptation)
    parent.insert(list(parent).index(adaptation) + 1, new_as)


@dataclass
class _Budget:
    remaining: int
    hits: int = 0
    misses: int = 0
    box_reads: int = 0


def _batch_probe(
    items: list[tuple[_Prober, str]],
    budget: _Budget,
    executor: ThreadPoolExecutor | None,
) -> None:
    if not (allowed := min(len(items), max(0, budget.remaining))):
        return
    budget.remaining -= allowed
    to_run = items[:allowed]
    outcomes = (
        list(executor.map(lambda pair: pair[0].safe_exists(pair[1]), to_run))
        if executor is not None and len(to_run) > 1
        else [p.safe_exists(u) for p, u in to_run]
    )
    for (p, url), ok in zip(to_run, outcomes):
        p.record(url, ok)


@dataclass
class _Prober:
    base_url: str
    media: str
    rep: etree._Element
    exists: ExistsFn
    budget: _Budget
    log: Any
    init_template: str = ""
    fetch: FetchFn | None = None
    executor: ThreadPoolExecutor | None = None
    max_workers: int = 8
    cache: dict[str, bool] = field(default_factory=dict)
    _init_timing: tuple[int, int] | None = field(default=None, init=False)
    _init_loaded: bool = field(default=False, init=False)
    _box_logged: bool = field(default=False, init=False)

    def url(self, tick: int) -> str:
        return _seg_url(self.base_url, self.media, self.rep, tick)

    def record(self, url: str, ok: bool) -> None:
        self.cache[url] = ok
        if ok:
            self.budget.hits += 1
        else:
            self.budget.misses += 1

    def safe_exists(self, url: str) -> bool:
        try:
            return bool(self.exists(url))
        except Exception:
            return False

    def probe(self, tick: int) -> bool:
        url = self.url(tick)
        if (cached := self.cache.get(url)) is not None:
            return cached
        if self.budget.remaining <= 0:
            return False
        self.budget.remaining -= 1
        ok = self.safe_exists(url)
        self.record(url, ok)
        return ok

    def segment_duration(self, tick: int, target_timescale: int) -> int | None:
        if self.fetch is None or self.budget.remaining <= 0:
            return None
        url = self.url(tick)
        self.budget.remaining -= 1
        self.budget.box_reads += 1
        try:
            data = self.fetch(url, _BOX_READ_BYTES)
        except Exception:
            data = None

        scaled: int | None = None
        kind = "none"
        if data:
            self.cache[url] = True
            if (sidx := _parse_sidx(data)) is not None:
                scaled, kind = max(1, round(sidx[1] * target_timescale / sidx[0])), "sidx"
            else:
                if not self._init_loaded and self.init_template and self.budget.remaining > 0:
                    self._init_loaded = True
                    self.budget.remaining -= 1
                    self.budget.box_reads += 1
                    try:
                        init_data = self.fetch(
                            _seg_url(self.base_url, self.init_template, self.rep, 0), _INIT_READ_BYTES
                        )
                    except Exception:
                        init_data = None
                    if init_data:
                        self._init_timing = _parse_init_timing(init_data)
                if (
                    self._init_timing is not None
                    and (moof_dur := _parse_moof_duration(data, self._init_timing[1])) is not None
                ):
                    scaled, kind = max(1, round(moof_dur * target_timescale / self._init_timing[0])), "moof"

        if not self._box_logged:
            self._box_logged = True
            if scaled is not None:
                self.log.debug(f"box-probe: {kind} tick={tick} dur={scaled}")
            else:
                boxes = [b.decode("ascii", "replace") for b, _, _ in _iter_boxes(data or b"")]
                self.log.debug(
                    f"box-probe: failed tick={tick} bytes={len(data) if data is not None else None} boxes={boxes[:6]}"
                )

        return scaled

    def probe_many(self, ticks: Iterable[int]) -> dict[int, bool]:
        pending: list[tuple[_Prober, str]] = []
        seen_urls: set[str] = set()
        for t in ticks:
            if (url := self.url(t)) not in self.cache and url not in seen_urls:
                seen_urls.add(url)
                pending.append((self, url))
        if pending:
            _batch_probe(pending, self.budget, self.executor)
        return {t: self.cache.get(self.url(t), False) for t in ticks}

    def find_first(self, ticks: Sequence[int]) -> int | None:
        if not ticks:
            return None
        if self.executor is None or self.max_workers <= 1:
            return next((t for t in ticks if self.probe(t)), None)

        for i in range(0, len(ticks), self.max_workers):
            chunk = ticks[i : i + self.max_workers]
            results: dict[int, bool] = {}
            to_submit: list[tuple[int, str]] = []
            seen_urls: set[str] = set()
            for idx, t in enumerate(chunk):
                url = self.url(t)
                if (cached := self.cache.get(url)) is not None:
                    results[idx] = cached
                elif url not in seen_urls:
                    seen_urls.add(url)
                    to_submit.append((idx, url))
                else:
                    results[idx] = False

            def _earliest_ready() -> int | None:
                for idx in range(len(chunk)):
                    if idx not in results:
                        return None
                    if results[idx]:
                        return chunk[idx]
                return None

            if (hit := _earliest_ready()) is not None:
                return hit
            if not to_submit or self.budget.remaining <= 0:
                continue

            allowed = min(len(to_submit), self.budget.remaining)
            self.budget.remaining -= allowed
            fut_map: dict[Future[bool], tuple[int, str]] = {
                self.executor.submit(self.safe_exists, url): (idx, url) for idx, url in to_submit[:allowed]
            }
            for fut in as_completed(fut_map):
                idx, url = fut_map[fut]
                try:
                    ok = fut.result()
                except Exception:
                    ok = False
                self.record(url, ok)
                results[idx] = ok
                if (hit := _earliest_ready()) is not None:
                    for f in fut_map:
                        if not f.done() and f.cancel():
                            self.budget.remaining += 1
                    return hit
        return None


def _collect_boundary_ticks(declared: Timeline, modal: int) -> list[int]:
    if len(declared) <= 1:
        return []
    seen: set[int] = set()
    out: list[int] = []
    t_start = declared[0][0]
    for i, (t, d) in enumerate(declared):
        if d != modal:
            for cand in (t, declared[i + 1][0] if i + 1 < len(declared) else t):
                if cand > t_start and cand not in seen:
                    seen.add(cand)
                    out.append(cand)
    return out


def _pick_sentinels(declared: Timeline, modal: int, count: int = 3) -> list[int]:
    if len(declared) <= 1:
        return []
    t_start = declared[0][0]
    boundaries = _collect_boundary_ticks(declared, modal)
    cands = [t for t in boundaries if (t - t_start) % modal != 0] or boundaries
    if not cands:
        cands = [declared[i][0] for i in range(1, len(declared), 2)]
    picked = list(cands) if len(cands) <= count else [cands[int(i * len(cands) / count)] for i in range(count)]
    if declared[1][0] not in picked and len(picked) < count:
        picked.append(declared[1][0])
    return picked


def _verify_uniform_grid(
    t_start: int,
    t_end: int,
    step: int,
    prober: _Prober,
    *,
    boundaries: Sequence[int] = (),
    allow_merged_tail: bool = False,
    check_subgrid: bool = False,
    thorough: bool = True,
    extra_checks: Iterable[int] = (),
) -> Timeline | None:
    span = t_end - t_start
    if span <= 0 or step <= 0:
        return None
    n_full, rem = divmod(span, step)
    if rem == 0:
        if n_full == 0:
            return None
        n_full, rem = n_full - 1, step

    required = [t_start + step] if n_full >= 1 else []
    if n_full >= 2:
        required.append(t_start + (n_full // 2) * step)
    required.extend(extra_checks)

    tail_tick = t_start + n_full * step if thorough and n_full >= 2 else None
    to_probe = list(required)
    if tail_tick is not None:
        to_probe.append(tail_tick)
        if allow_merged_tail and rem <= step // 2:
            to_probe.append(t_start + (n_full - 1) * step)

    outcomes = prober.probe_many(to_probe) if to_probe else {}
    if not all(outcomes.get(t, False) for t in required):
        return None

    merge_tail = False
    if tail_tick is not None and not outcomes.get(tail_tick, False):
        if allow_merged_tail and rem <= step // 2 and outcomes.get(t_start + (n_full - 1) * step, False):
            merge_tail = True
        else:
            return None

    if thorough:
        extra: list[int] = []
        if n_full >= 3:
            extra.append(t_start + (n_full - 1) * step)
        if n_full >= 4:
            extra.extend(t_start + (n_full * q // 4) * step for q in (1, 3))
        if boundaries and n_full >= 2:
            b_step = max(1, len(boundaries) // 5)
            extra.extend(
                t_start + k * step
                for t_b in boundaries[::b_step][:5]
                if 1 <= (k := (t_b - t_start) // step + 1) < n_full
            )
        if extra and not all(prober.probe_many(extra).values()):
            return None

    if check_subgrid:
        for div in _GRID_DIVISORS:
            if step % div == 0 and (sub := step // div) >= 1 and prober.probe(t_start + sub):
                odd = t_start + (div + 1) * sub
                if (odd >= t_end or prober.probe(odd)) and (
                    sub_tl := _verify_uniform_grid(
                        t_start,
                        t_end,
                        sub,
                        prober,
                        boundaries=boundaries,
                        allow_merged_tail=allow_merged_tail,
                        check_subgrid=False,
                        thorough=thorough,
                    )
                ) is not None:
                    return sub_tl

    if merge_tail and n_full >= 1:
        n_full, rem = n_full - 1, rem + step
    return [(t_start + i * step, step) for i in range(n_full)] + [(t_start + n_full * step, rem)]


def _try_uniform_grids(
    declared: Timeline,
    modal: int,
    timescale: int,
    boundaries: Sequence[int],
    prober: _Prober,
    max_multiple: int,
    log: Any,
) -> Timeline | None:
    t_start, t_end = declared[0][0], declared[-1][0] + declared[-1][1]
    span = t_end - t_start

    def _finish(tl: Timeline | None) -> Timeline | None:
        if tl is not None:
            log.debug(f"uniform: built {len(tl)} segments (step={tl[0][1]}, tail={tl[-1][1]})")
        return tl

    if t_start + modal < t_end and prober.probe(t_start + modal):
        return _finish(
            _verify_uniform_grid(t_start, t_end, modal, prober, boundaries=boundaries, allow_merged_tail=True)
        )

    if (
        prober.fetch is not None
        and (first_dur := prober.segment_duration(t_start, timescale)) is not None
        and 0 < first_dur < span
    ):
        return _finish(
            _verify_uniform_grid(t_start, t_end, first_dur, prober, boundaries=boundaries, allow_merged_tail=True)
        )

    candidates: list[int] = []
    seen = {modal}
    for s in (
        *(k * modal for k in range(2, max_multiple + 1)),
        *(modal // d for d in _GRID_DIVISORS if modal % d == 0),
        *(sec * timescale for sec in _COMMON_GOP_SECONDS),
    ):
        if 0 < s < span and s not in seen:
            seen.add(s)
            candidates.append(s)

    first_hits = prober.probe_many([t_start + s for s in candidates])
    for step in candidates:
        if first_hits.get(t_start + step, False) and (
            tl := _verify_uniform_grid(
                t_start, t_end, step, prober, boundaries=boundaries, allow_merged_tail=True, check_subgrid=True
            )
        ) is not None:
            return _finish(tl)
    return None


def _try_modal_run(
    cur_t: int, run_end_t: int, modal: int, run_len: int, prober: _Prober, max_multiple: int
) -> Timeline | None:
    if run_end_t <= cur_t:
        return None
    for k in range(1, min(max_multiple, run_len) + 1):
        if (run_end_t - cur_t) % (step := k * modal) == 0 and (
            tl := _verify_uniform_grid(cur_t, run_end_t, step, prober, thorough=False, extra_checks=(run_end_t,))
        ) is not None:
            return tl
    return None


def _speculate_shifted_blocks(
    declared: Timeline, modal_run: Sequence[int], start_idx: int, delta: int, modal: int, t_end: int, prober: _Prober
) -> None:
    n = len(declared)
    ticks: list[int] = []
    seen: set[int] = set()

    def _add(t: int) -> None:
        if 0 < t < t_end and t not in seen:
            seen.add(t)
            ticks.append(t)

    i = start_idx
    while i < n and len(ticks) < 32:
        if (m := modal_run[i]) >= 4:
            b_start = declared[i][0] + delta
            b_end = (declared[i + m][0] + delta) if i + m < n else t_end
            _add(b_start)
            _add(b_start + modal)
            _add(b_start + (m // 2) * modal)
            if b_end < t_end:
                _add(b_end)
            i += m
        else:
            _add(declared[i][0] + delta)
            i += 1

    if ticks and prober.budget.remaining > len(ticks):
        prober.probe_many(ticks)


def _search_splice_point(
    cur_t: int,
    t_end: int,
    splice_max_dur: int,
    expected_next: int | None,
    declared_next: int | None,
    last_delta: int,
    modal: int,
    frame_ticks: int | None,
    event_ticks: Sequence[int],
    prober: _Prober,
) -> int | None:
    if (hi := min(t_end - 1, cur_t + splice_max_dur)) <= cur_t:
        return None

    nearby_events = [ev for ev in event_ticks if cur_t - modal <= ev <= hi]
    probed: set[int] = set()

    def _fresh(ticks: Iterable[int]) -> list[int]:
        return [t for t in ticks if cur_t < t <= hi and t not in probed and not probed.add(t)]

    anchors = [
        a
        for a in dict.fromkeys(
            (
                expected_next,
                declared_next,
                (declared_next + last_delta if declared_next and last_delta else None),
                *nearby_events,
            )
        )
        if a is not None and cur_t < a <= hi
    ]

    if frame_ticks and (primary := expected_next or declared_next) is not None and cur_t < primary <= hi:
        ring = [0] + [v for k in range(1, 26) for v in (-k, k)]
        if (hit := prober.find_first(_fresh(primary + k * frame_ticks for k in ring))) is not None:
            return hit

    if anchors:
        if (hit := prober.find_first(_fresh(sorted(a + d for a in anchors[:2] for d in range(-12, 13))))) is not None:
            return hit

    if frame_ticks:
        grid = [cur_t + k * frame_ticks for k in range(1, (hi - cur_t) // frame_ticks + 1)]
        for ev in nearby_events:
            grid.extend(ev + k * frame_ticks for k in range((hi - ev) // frame_ticks + 1))
        if (hit := prober.find_first(_fresh(sorted(grid)))) is not None:
            return hit

    if anchors:
        if (hit := prober.find_first(_fresh(sorted(a + d for a in anchors for d in range(-72, 73))))) is not None:
            return hit

    return None


def _repair_piecewise(
    declared: Timeline,
    t_start: int,
    modal: int,
    timescale: int,
    mpd_max_seg_ticks: int | None,
    frame_ticks: int | None,
    event_ticks: Sequence[int],
    prober: _Prober,
    max_multiple: int,
    log: Any,
) -> Timeline | None:
    n = len(declared)
    t_end = declared[-1][0] + declared[-1][1]
    max_declared_d = max(d for _, d in declared)
    max_seg_dur = max(modal * max_multiple, max_declared_d * 2)
    max_tail_dur = max(modal, max_declared_d)
    eof_tol = max(modal // 4, (frame_ticks or 0) * 6, 120)
    splice_max_dur = min(
        max_seg_dur,
        max(modal * 2, (mpd_max_seg_ticks + modal // 2) if mpd_max_seg_ticks else 0, max_declared_d * 2),
    )

    step_variants = sorted(
        {
            (modal * num) // den
            for num, den in _STEP_FRACTIONS
            if (modal * num) % den == 0 and 0 < (modal * num) // den <= splice_max_dur
        }
    )

    modal_run = [0] * n
    for i in range(n - 1, -1, -1):
        if declared[i][1] == modal:
            modal_run[i] = 1 + (modal_run[i + 1] if i + 1 < n else 0)

    result: Timeline = []
    cur_t, idx, last_delta = t_start, 0, 0
    speculated: set[int] = set()

    while cur_t < t_end and prober.budget.remaining > 0:
        while idx + 1 < n and abs(declared[idx + 1][0] - cur_t) < abs(declared[idx][0] - cur_t):
            idx += 1

        delta = cur_t - declared[idx][0]
        if abs(delta) <= modal // 4 and delta != 0:
            last_delta = delta
            if delta not in speculated:
                speculated.add(delta)
                _speculate_shifted_blocks(declared, modal_run, idx, delta, modal, t_end, prober)

        if (m := modal_run[idx]) >= 4 and abs(delta) <= modal:
            raw_end = declared[idx + m][0] if idx + m < n else t_end
            run_end_t = min(t_end, raw_end + delta) if raw_end < t_end else t_end
            if (run_tl := _try_modal_run(cur_t, run_end_t, modal, m, prober, max_multiple)) is not None:
                result.extend(run_tl)
                cur_t = run_end_t
                idx += m
                continue
            if m >= 5:
                penult_t = declared[idx + m - 1][0] + delta
                if (run_tl := _try_modal_run(cur_t, penult_t, modal, m - 1, prober, max_multiple)) is not None:
                    result.extend(run_tl)
                    cur_t = penult_t
                    idx += m - 1
                    continue

        expected_next: int | None = None
        if idx + 1 < n:
            if abs(delta) <= modal // 4 or not last_delta:
                cand_next = declared[idx + 1][0] + delta
            else:
                ns = idx
                while ns < n and declared[ns][0] + last_delta <= cur_t:
                    ns += 1
                cand_next = declared[ns][0] + last_delta if ns < n else t_end

            if cur_t < cand_next < t_end and cand_next - cur_t <= max_seg_dur:
                expected_next = cand_next
                if prober.probe(expected_next):
                    result.append((cur_t, expected_next - cur_t))
                    cur_t = expected_next
                    continue

        next_idx = idx
        while next_idx < n and declared[next_idx][0] <= cur_t:
            next_idx += 1
        declared_next = declared[next_idx][0] if next_idx < n else None
        tail_d = t_end - cur_t

        if (
            declared_next is None or (next_idx == n - 1 and abs(cur_t - declared[-1][0]) <= modal // 2)
        ) and 0 < tail_d <= max_tail_dur:
            box_dur = prober.segment_duration(cur_t, timescale)
            final_d = box_dur if (box_dur is not None and abs(t_end - (cur_t + box_dur)) <= eof_tol) else tail_d
            result.append((cur_t, final_d))
            log.debug(f"piecewise: rebuilt {len(result)} segments")
            return result

        if (box_dur := prober.segment_duration(cur_t, timescale)) is not None and 0 < box_dur <= max_seg_dur:
            cand_t = cur_t + box_dur
            if cand_t >= t_end or (abs(t_end - cand_t) <= eof_tol and not prober.probe(cand_t)):
                result.append((cur_t, min(box_dur, t_end - cur_t) if cand_t >= t_end else box_dur))
                log.debug(f"piecewise: rebuilt {len(result)} segments")
                return result
            result.append((cur_t, box_dur))
            cur_t = cand_t
            continue

        upper = min(t_end - 1, cur_t + splice_max_dur)
        cand_set: set[int] = {
            t_cand
            for t_cand in (
                declared_next,
                (declared_next + last_delta if declared_next and last_delta else None),
                *(cur_t + s for s in step_variants),
                (cur_t + declared[next_idx - 1][1] if next_idx > 0 else None),
                *(declared[next_idx + j][0] for j in range(1, 4) if next_idx + j < n),
                *(declared[next_idx + j][0] + last_delta for j in range(1, 4) if last_delta and next_idx + j < n),
            )
            if t_cand is not None and cur_t < t_cand <= upper
        }

        if (anchor := expected_next or declared_next) is not None and anchor - cur_t <= modal + (frame_ticks or 0) * 4:
            cand_set.update(
                t_cand
                for t_cand in (
                    *event_ticks,
                    *((anchor + k * frame_ticks for k in (1, -1, 2, -2, 3, -3, 4, -4)) if frame_ticks else ()),
                )
                if cur_t < t_cand <= upper
            )

        next_t = prober.find_first(sorted(cand_set)) if cand_set else None
        if next_t is None:
            log.debug(
                f"piecewise: searching splice at tick {cur_t} (expected={expected_next or declared_next}, budget={prober.budget.remaining})"
            )
            next_t = _search_splice_point(
                cur_t,
                t_end,
                splice_max_dur,
                expected_next,
                declared_next,
                last_delta,
                modal,
                frame_ticks,
                event_ticks,
                prober,
            )

        if next_t is not None:
            result.append((cur_t, next_t - cur_t))
            cur_t = next_t
            continue

        if 0 < tail_d <= max_seg_dur:
            result.append((cur_t, tail_d))
            log.debug(f"piecewise: rebuilt {len(result)} segments")
            return result

        log.warning(
            f"piecewise: stuck at tick {cur_t} (next_declared={declared_next}, end={t_end}, budget={prober.budget.remaining})"
        )
        return None

    return None


def _reconstruct_timeline(
    declared: Timeline,
    modal: int,
    timescale: int,
    mpd_max_seg_ticks: int | None,
    frame_ticks: int | None,
    event_ticks: Sequence[int],
    boundaries: Sequence[int],
    prober: _Prober,
    max_multiple: int,
    log: Any,
) -> Timeline | None:
    if not declared or modal <= 0:
        return None
    t_start = declared[0][0]
    if not prober.probe(t_start):
        resolved = prober.find_first([t_start + k * frame_ticks for k in range(1, 11)]) if frame_ticks else None
        if resolved is None:
            log.warning(f"reconstruct: start tick {t_start} missing")
            return None
        t_start = resolved

    uniform_declared = (
        declared
        if t_start == declared[0][0]
        else [(t_start, declared[0][1] - (t_start - declared[0][0]))] + declared[1:]
    )
    if (
        tl := _try_uniform_grids(uniform_declared, modal, timescale, boundaries, prober, max_multiple, log)
    ) is not None:
        return tl

    log.debug(f"reconstruct: no uniform grid matched; trying piecewise repair (budget={prober.budget.remaining})")
    return _repair_piecewise(
        declared, t_start, modal, timescale, mpd_max_seg_ticks, frame_ticks, event_ticks, prober, max_multiple, log
    )


@dataclass
class _RepairJob:
    as_id: str
    adaptation: etree._Element
    as_st: etree._Element | None
    rep: etree._Element
    prober: _Prober
    declared: Timeline
    modal: int
    timescale: int
    checks: list[int]
    initial_ticks: list[int]
    event_ticks: list[int]


def _make_session_callbacks(session: Any) -> tuple[ExistsFn, FetchFn]:
    range_unsupported = [False]

    def _call(method: Any, url: str, **kw: Any) -> Any:
        try:
            return method(url, allow_redirects=True, timeout=10, **kw)
        except TypeError:
            return method(url, timeout=10, **kw)

    def exists(url: str) -> bool:
        try:
            return _call(session.head, url).status_code in (200, 206)
        except Exception:
            return False

    def fetch(url: str, size: int = _BOX_READ_BYTES) -> bytes | None:
        if range_unsupported[0]:
            return None
        try:
            r = _call(session.get, url, headers={"Range": f"bytes=0-{size - 1}"})
            if r.status_code not in (200, 206):
                return None
            content = r.content
            if r.status_code == 200 and len(content) > size * 4:
                range_unsupported[0] = True
                return None
            return content[:size] or None
        except Exception:
            return None

    return exists, fetch


def repair_timeline(
    manifest: etree._Element,
    manifest_url: str,
    exists: ExistsFn | Any = None,
    *,
    fetch: FetchFn | None = None,
    session: Any = None,
    log: Any = None,
    max_probes: int = 4000,
    drop_unrecoverable: bool = True,
    split_fixed: bool = True,
    known_ok: Iterable[str] | None = None,
    sentinels: Sequence[int] | None = None,
    probe_top_only: bool = True,
    all_modal_max_multiple: int = 8,
    max_workers: int = 8,
) -> bool:
    if not (hasattr(manifest, "tag") and hasattr(manifest, "findall")):
        raise TypeError("manifest must be an Element (pass dash.manifest)")
    if not isinstance(manifest.tag, str):
        raise TypeError("manifest root must be an Element, not a Comment/PI")

    log = log or logging.getLogger(__name__)

    if exists is not None and not callable(exists) and hasattr(exists, "get") and hasattr(exists, "head"):
        session = session or exists
        exists = None

    if session is not None:
        sess_exists, sess_fetch = _make_session_callbacks(session)
        exists = exists or sess_exists
        fetch = fetch or sess_fetch

    if exists is None:
        raise TypeError("provide `session` or `exists`")

    t0 = time.monotonic()
    log.debug(f"DASH: inspecting <{_strip_ns(manifest.tag)}>")

    if not (periods := _children(manifest, "Period")):
        log.warning("DASH: no <Period> in MPD")
        return False

    known_ok_set = set(known_ok or ())
    initial_budget = max(0, int(max_probes))
    budget = _Budget(remaining=initial_budget)
    workers = max(1, int(max_workers))
    mpd_base = _resolve_base_url(manifest_url, manifest)
    raw_max_seg = manifest.get("maxSegmentDuration")
    modified = False

    pool_cm = ThreadPoolExecutor(max_workers=workers) if workers > 1 else contextlib.nullcontext(None)
    with pool_cm as executor:
        candidates: list[_RepairJob] = []
        for period in periods:
            period_base = _resolve_base_url(mpd_base, period)
            event_cache: dict[int, list[int]] = {}

            for adaptation in _children(period, "AdaptationSet"):
                as_id = adaptation.get("id", "?")
                if not _is_video_adaptation(adaptation):
                    continue

                as_st = _child(adaptation, "SegmentTemplate")
                as_base = _resolve_base_url(period_base, adaptation)
                if not (reps := _children(adaptation, "Representation")):
                    continue
                reps.sort(key=lambda r: int(r.get("bandwidth", "0") or 0), reverse=True)

                as_tl = _child(as_st, "SegmentTimeline") if as_st is not None else None
                as_declared = _parse_timeline(as_tl) if as_tl is not None else None

                for rep in reps[:1] if probe_top_only else reps:
                    rep_id = rep.get("id", "?")
                    if rep_id in known_ok_set:
                        log.debug(f"DASH: AS{as_id} {rep_id} skipped (known_ok)")
                        continue

                    rep_st = _child(rep, "SegmentTemplate")
                    attrs = {
                        attr: val
                        for src in (as_st, rep_st)
                        if src is not None
                        for attr in _INHERIT_ATTRS
                        if (val := src.get(attr)) is not None
                    }
                    if "$Time$" not in (media := attrs.get("media", "")):
                        continue

                    timescale = int(attrs.get("timescale", "1") or 1)
                    rep_tl = _child(rep_st, "SegmentTimeline") if rep_st is not None else None
                    declared = _parse_timeline(rep_tl) if rep_tl is not None else as_declared
                    if not declared or len(declared) <= 1:
                        continue

                    modal = Counter(d for _, d in declared).most_common(1)[0][0]
                    if not (checks := list(sentinels) if sentinels else _pick_sentinels(declared, modal)):
                        continue

                    if timescale not in event_cache:
                        event_cache[timescale] = _collect_event_ticks(period, timescale)

                    prober = _Prober(
                        base_url=_resolve_base_url(as_base, rep),
                        media=media,
                        rep=rep,
                        exists=exists,
                        budget=budget,
                        log=log,
                        init_template=attrs.get("initialization", ""),
                        fetch=fetch,
                        executor=executor,
                        max_workers=workers,
                    )

                    initial_ticks = list(checks)
                    if sentinels is None:
                        t_first = declared[0][0]
                        if t_first not in initial_ticks:
                            initial_ticks.append(t_first)
                        if t_first + modal < declared[-1][0] + declared[-1][1] and t_first + modal not in initial_ticks:
                            initial_ticks.append(t_first + modal)

                    candidates.append(
                        _RepairJob(
                            as_id=as_id,
                            adaptation=adaptation,
                            as_st=as_st,
                            rep=rep,
                            prober=prober,
                            declared=declared,
                            modal=modal,
                            timescale=timescale,
                            checks=checks,
                            initial_ticks=initial_ticks,
                            event_ticks=event_cache[timescale],
                        )
                    )

        pending: list[tuple[_Prober, str]] = []
        seen_urls: set[str] = set()
        for job in candidates:
            for t in job.initial_ticks:
                if (url := job.prober.url(t)) not in job.prober.cache and url not in seen_urls:
                    seen_urls.add(url)
                    pending.append((job.prober, url))
        _batch_probe(pending, budget, executor)

        broken: list[_RepairJob] = []
        for job in candidates:
            rep_id = job.rep.get("id", "?")
            log.debug(
                f"DASH: AS{job.as_id} {rep_id} span={job.declared[0][0]}..{job.declared[-1][0] + job.declared[-1][1]} "
                f"modal={job.modal} sentinels={job.checks}"
            )
            if fails := [t for t in job.checks if not job.prober.cache.get(job.prober.url(t), False)]:
                log.debug(f"DASH: AS{job.as_id} {rep_id} fails {len(fails)}/{len(job.checks)} sentinels ({fails})")
                broken.append(job)
            else:
                log.debug(f"DASH: AS{job.as_id} {rep_id} passes sentinels")

        if not broken:
            log.debug(f"DASH manifest repair not needed ({time.monotonic() - t0:.2f}s)")
            return False

        log.info(" + DASH manifest repair needed, attempting to repair now...")

        for job in broken:
            rep_id = job.rep.get("id", "?")
            fixed = _reconstruct_timeline(
                job.declared,
                job.modal,
                job.timescale,
                _iso_to_ticks(raw_max_seg, job.timescale),
                _parse_frame_ticks(job.adaptation, job.rep, job.timescale),
                job.event_ticks,
                _collect_boundary_ticks(job.declared, job.modal),
                job.prober,
                all_modal_max_multiple,
                log,
            )
            if fixed is None:
                if drop_unrecoverable and budget.remaining > 0 and len(_children(job.adaptation, "Representation")) > 1:
                    log.debug(f"DASH: dropping unrecoverable {rep_id}")
                    job.adaptation.remove(job.rep)
                    _update_as_attribs(job.adaptation)
                    modified = True
                else:
                    log.warning(
                        f"DASH: cannot fix {rep_id} ({'budget exhausted' if budget.remaining <= 0 else 'kept'})"
                    )
                continue

            if fixed == job.declared:
                log.debug(f"DASH: {rep_id} matched declared on re-probe")
                continue

            attrs = {
                attr: val
                for src in (job.as_st, _child(job.rep, "SegmentTemplate"))
                if src is not None
                for attr in _INHERIT_ATTRS
                if (val := src.get(attr)) is not None
            }
            used = initial_budget - budget.remaining
            log.debug(
                f"DASH: rebuilding {rep_id} ({len(fixed)} segments, {used} probes "
                f"[hits={budget.hits} misses={budget.misses} box={budget.box_reads}])"
            )
            if split_fixed and (_child(job.rep, "SegmentTemplate") is None or job.as_st is not None):
                _split_rep(job.adaptation, job.rep, fixed, attrs)
            else:
                _attach_template(job.rep, fixed, attrs)
            modified = True

    elapsed = time.monotonic() - t0
    if modified:
        log.info(f" + DASH manifest repaired in {elapsed:.2f}s")
    else:
        log.warning(f" - DASH manifest repair failed ({elapsed:.2f}s)")

    return modified
