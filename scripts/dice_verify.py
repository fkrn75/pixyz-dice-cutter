# -*- coding: utf-8 -*-
# ==============================================================
#  dice_verify.py - 깍두기 절단 정확도 전수 검증
# --------------------------------------------------------------
#  씬의 모든 셀(<메쉬>_x?_y?_z?)에 대해, 셀 AABB가 자기 격자 구간을
#  몇 mm 벗어나는지(overshoot) 측정한다.
#   - 정확한 평면 절단이면 ~0mm
#   - saw가 절단점을 근처 버텍스에 스냅했다면 mm 단위로 측정됨
#  결과: dice_verify_report.txt (메쉬별 최대/평균 편차, 내림차순)
# ==============================================================

import re
import os
import json
import time

BASE = r"C:\pixyz_dice"
REPORT = os.path.join(BASE, "dice_verify_report.txt")
SIZE = (100.0, 100.0, 100.0)   # 캠페인에서 사용한 셀 크기(mm)
OFFSETS = [0.37, 0.73, 1.31]
PAD = 1.0

_lines = []


def out(s):
    print(s)
    _lines.append(s)


def axis_boundaries(lo, hi, size, offset, legacy=False):
    """격자 수식. legacy=True 는 v3(오프셋 0, 5% 슬리버 규칙 없음) - 첫 47개 메쉬용."""
    bs = []
    if size <= 0.0 or hi - lo <= 0.0:
        return bs
    shift = (offset % size) if offset else 0.0
    b = lo + shift
    if legacy:
        if b <= lo + 1e-6:
            b += size
        end = hi - 1e-6
    else:
        if b - lo < size * 0.05:
            b += size
        end = hi - size * 0.05
    guard = 0
    while b < end and guard < 100000:
        bs.append(b)
        b += size
        guard += 1
    return bs


def load_overrides():
    try:
        f = open(os.path.join(BASE, "dice_overrides.json"), "r", encoding="utf-8-sig")
        d = json.load(f)
        f.close()
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def collect_parts():
    try:
        return list(scene.getPartOccurrences())
    except Exception:
        return list(scene.getPartOccurrences(scene.getRoot()))


def main():
    t0 = time.time()
    parts = collect_parts()
    pat = re.compile(r"^(.+?)_x(\d+)_y(\d+)_z(\d+)")
    cells_by_base = {}
    plain = {}
    for p in parts:
        try:
            name = core.getProperty(p, "Name")
        except Exception:
            continue
        m = pat.match(name)
        if m:
            cells_by_base.setdefault(m.group(1), []).append((p, int(m.group(2)), int(m.group(3)), int(m.group(4))))
        else:
            if (not name.endswith("_diced")) and (re.search(r"_x\d+", name) is None):
                if name not in plain:
                    plain[name] = p

    ov = load_overrides()

    # 첫 47개(어젯밤 v3 배치)는 오프셋 0 + 구식 격자 공식으로 잘렸다
    legacy_set = set()
    try:
        import codecs
        f = codecs.open(os.path.join(BASE, "dice_done.txt"), "r", "utf-8-sig")
        done_lines = [l.strip() for l in f if l.strip()]
        f.close()
        legacy_set = set(done_lines[:47])
    except Exception:
        pass
    out(u"[검증] 셀 그룹 {0}개, 총 파트 {1}개 (v3 배치 {2}개는 오프셋0/구식 공식 적용)".format(
        len(cells_by_base), len(parts), len(legacy_set)))

    results = []
    for base in sorted(cells_by_base.keys()):
        cells = cells_by_base[base]
        src = plain.get(base)
        if src is None:
            out(u"[검증] '{0}': 원본 메쉬를 못 찾음 → 건너뜀 (셀 {1}개)".format(base, len(cells)))
            continue
        bb = scene.getAABB([src])
        lo3 = (bb.low.x, bb.low.y, bb.low.z)
        hi3 = (bb.high.x, bb.high.y, bb.high.z)
        legacy = base in legacy_set
        if legacy:
            idx = 0
            off = 0.0
        else:
            try:
                idx = min(max(int(ov.get(base, {}).get("offset_idx", 0)), 0), len(OFFSETS) - 1)
            except Exception:
                idx = 0
            off = OFFSETS[idx]
        edges = []
        for a in range(3):
            bs = axis_boundaries(lo3[a], hi3[a], SIZE[a], off, legacy)
            edges.append([lo3[a] - PAD] + bs + [hi3[a] + PAD])

        maxdev = 0.0
        sumdev = 0.0
        n = 0
        worst = ""
        mismatch = 0
        for (p, i, j, k) in cells:
            ids = (i, j, k)
            ok = True
            for a in range(3):
                if ids[a] >= len(edges[a]) - 1:
                    ok = False
            if not ok:
                mismatch += 1
                continue
            cb = scene.getAABB([p])
            clo = (cb.low.x, cb.low.y, cb.low.z)
            chi = (cb.high.x, cb.high.y, cb.high.z)
            dev = 0.0
            for a in range(3):
                lo_e = edges[a][ids[a]]
                hi_e = edges[a][ids[a] + 1]
                dev = max(dev, lo_e - clo[a], chi[a] - hi_e)
            dev = max(dev, 0.0)
            n += 1
            sumdev += dev
            if dev > maxdev:
                maxdev = dev
                worst = u"x{0}_y{1}_z{2}".format(i, j, k)
        avg = sumdev / max(n, 1)
        results.append((maxdev, avg, base, n, worst, idx, mismatch))

    results.sort(reverse=True)
    out(u"")
    out(u"[검증] ===== 메쉬별 절단 편차 (벗어남 mm, 내림차순) =====")
    out(u"{0:<32} {1:>8} {2:>9} {3:>9}  {4:>6} {5}".format(u"메쉬", u"셀수", u"최대mm", u"평균mm", u"오프셋", u"최악셀"))
    for (maxdev, avg, base, n, worst, idx, mismatch) in results:
        flag = u"  ◀◀ 부정확" if maxdev > 5.0 else (u"  ◀ 주의" if maxdev > 1.0 else u"")
        mm = u" (격자불일치 {0})".format(mismatch) if mismatch else u""
        out(u"{0:<32} {1:>8} {2:>9.3f} {3:>9.3f}  {4:>6} {5}{6}{7}".format(
            base, n, maxdev, avg, (0.0 if base in legacy_set else OFFSETS[idx]), worst, flag, mm))
    bad = [r for r in results if r[0] > 5.0]
    out(u"")
    out(u"[검증] 부정확(>5mm) 메쉬 {0}개 / 전체 {1}개, 소요 {2:.0f}s".format(len(bad), len(results), time.time() - t0))

    try:
        import codecs
        f = codecs.open(REPORT, "w", "utf-8")
        f.write(u"\n".join(_lines) + u"\n")
        f.close()
    except Exception:
        pass


main()
