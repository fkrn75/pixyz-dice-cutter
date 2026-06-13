# -*- coding: utf-8 -*-
"""
trimesh_dice.py - 깍두기 분할 trimesh 폴백 절단기

Pixyz(sawWithAABB)가 행(hang)으로 처리하지 못한 'poison' 메쉬를
순수 수치 연산(trimesh.slice_mesh_plane)으로 격자 절단한다.
행이 원리적으로 없고, 메쉬별 자식 프로세스 + 타임아웃으로 격리된다.

흐름:
  Pixyz(dice_split.py v4)가 fallback/in/<메쉬>.glb + <메쉬>.meta.json 내보냄
  → 본 스크립트 --dispatch (워치독이 호출): 메쉬별 자식 프로세스로 --cut 실행
  → fallback/out/<메쉬>/<메쉬>_diced.glb (셀 이름 = <메쉬>_x?_y?_z?) + DONE.flag
  → Pixyz가 재기동되면 dice_split.py가 자동 재임포트

좌표 처리:
  Pixyz 내부는 mm (glTF는 m 규격이라 보통 1000배 차이).
  meta.json의 Pixyz AABB와 GLB AABB의 축별 비율로 스케일을 역산해
  격자(셀 크기/오프셋/패딩)를 GLB 공간으로 환산한다.
  (셀이 정육면체(100³ 등)면 축 매핑 차이는 지오메트리에 영향 없음)

사용:
  python trimesh_dice.py --dispatch            # in/ 전체 처리 (워치독용)
  python trimesh_dice.py --cut <메쉬이름>       # 한 메쉬만 (자식 프로세스)
  python trimesh_dice.py --selftest            # Pixyz 없이 합성 박스로 자가 검증
"""

import os
import sys
import json
import time
import argparse
import subprocess

BASE = r"C:\pixyz_dice"
FB_IN = os.path.join(BASE, "fallback", "in")
FB_OUT = os.path.join(BASE, "fallback", "out")
REPORT = os.path.join(BASE, "dispatch_report.json")
LOG = os.path.join(BASE, "dice_trimesh.log")


def log(msg):
    line = "[{0}] {1}".format(time.strftime("%H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ---------------- 격자 수식 (dice_split.py v4 와 동일해야 함) ----------------

def axis_boundaries(lo, hi, size, offset):
    """절단 평면 위치 목록 (lo~hi 내부 경계만).

    ※ dice_split.py v4 의 _axis_boundaries 와 반드시 동일한 수식.
    경계가 양 끝에서 셀 크기의 5% 이내면 생략 (슬리버 셀 방지).
    """
    bs = []
    if size <= 0.0 or hi - lo <= 0.0:
        return bs
    shift = (offset % size) if offset else 0.0
    b = lo + shift
    if b - lo < size * 0.05:
        b += size
    guard = 0
    while b < hi - size * 0.05 and guard < 100000:
        bs.append(b)
        b += size
        guard += 1
    return bs


# ---------------- 절단 핵심 ----------------

def _slice(mesh, axis, origin_val, keep_negative):
    """평면으로 잘라 한쪽만 반환 (cap 없음 - Pixyz saw의 열린 단면과 동일)."""
    import numpy as np
    from trimesh.intersections import slice_mesh_plane
    normal = [0.0, 0.0, 0.0]
    normal[axis] = -1.0 if keep_negative else 1.0
    origin = [0.0, 0.0, 0.0]
    origin[axis] = origin_val
    try:
        out = slice_mesh_plane(mesh, plane_normal=np.array(normal), plane_origin=np.array(origin), cap=False)
    except TypeError:
        out = slice_mesh_plane(mesh, np.array(normal), np.array(origin))
    return out


def _nonempty(m):
    return (m is not None) and hasattr(m, "faces") and len(m.faces) > 0


def cut_axis(mesh, axis, boundaries):
    """한 축을 따라 진행형 절단. [(조각, 구간인덱스), ...] 반환 (빈 구간 제외)."""
    if len(boundaries) == 0:
        return [(mesh, 0)]
    pieces = []
    cur = mesh
    for i, b in enumerate(boundaries):
        left = _slice(cur, axis, b, keep_negative=True)   # 구간 i (경계 아래)
        cur = _slice(cur, axis, b, keep_negative=False)   # 나머지 (경계 위)
        if _nonempty(left):
            pieces.append((left, i))
        if not _nonempty(cur):
            cur = None
            break
    if cur is not None and _nonempty(cur):
        pieces.append((cur, len(boundaries)))
    return pieces


def dice_one_geometry(mesh, bounds_lo, bounds_hi, cell, offset):
    """단일 지오메트리를 격자 절단. {(i,j,k): mesh} 반환.
    격자 원점은 bounds_lo (Pixyz AABB를 GLB 공간으로 환산한 값) 기준."""
    cells = {}
    bx = axis_boundaries(bounds_lo[0], bounds_hi[0], cell[0], offset[0])
    by = axis_boundaries(bounds_lo[1], bounds_hi[1], cell[1], offset[1])
    bz = axis_boundaries(bounds_lo[2], bounds_hi[2], cell[2], offset[2])
    for slab, i in cut_axis(mesh, 0, bx):
        for bar, j in cut_axis(slab, 1, by):
            for piece, k in cut_axis(bar, 2, bz):
                # 퇴화 면 정리
                try:
                    piece.update_faces(piece.nondegenerate_faces())
                    piece.remove_unreferenced_vertices()
                except Exception:
                    pass
                if _nonempty(piece):
                    key = (i, j, k)
                    if key in cells:
                        cells[key].append(piece)
                    else:
                        cells[key] = [piece]
    return cells, (len(bx) + 1, len(by) + 1, len(bz) + 1)


# ---------------- --cut: 메쉬 하나 절단 (자식 프로세스에서 실행) ----------------

def do_cut(name):
    import numpy as np
    import trimesh

    meta_path = os.path.join(FB_IN, name + ".meta.json")
    out_dir = os.path.join(FB_OUT, name)
    if not os.path.isfile(meta_path):
        log("입력 없음(meta): {0}".format(name))
        return 2
    with open(meta_path, "r", encoding="utf-8") as f:
        meta = json.load(f)
    # 입력 파일: meta의 file 우선, 없으면 확장자 순서로 탐색
    glb = meta.get("file")
    if not (glb and os.path.isfile(glb)):
        glb = None
        for ext in (".glb", ".gltf", ".obj"):
            cand = os.path.join(FB_IN, name + ext)
            if os.path.isfile(cand):
                glb = cand
                break
    if glb is None:
        log("입력 없음(mesh 파일): {0}".format(name))
        return 2

    p_lo = np.array(meta["pixyz_aabb_low"], dtype=float)
    p_hi = np.array(meta["pixyz_aabb_high"], dtype=float)
    cell_mm = list(meta.get("cell_mm", [100.0, 100.0, 100.0]))
    offset_mm = float(meta.get("offset_mm", 0.37))
    pad_mm = float(meta.get("pad_mm", 1.0))

    log("절단 시작: {0} (pixyz 크기 {1:.1f} x {2:.1f} x {3:.1f} mm)".format(
        name, p_hi[0] - p_lo[0], p_hi[1] - p_lo[1], p_hi[2] - p_lo[2]))

    loaded = trimesh.load(glb, process=False)
    if isinstance(loaded, trimesh.Scene):
        # 노드 변환을 적용한 지오메트리 목록
        geoms = loaded.dump(concatenate=False)
        if not isinstance(geoms, (list, tuple)):
            geoms = [geoms]
        geoms = [g for g in geoms if _nonempty(g)]
    else:
        geoms = [loaded] if _nonempty(loaded) else []
    if len(geoms) == 0:
        log("GLB에 지오메트리 없음: {0}".format(name))
        return 2

    # ---- 경로 A: 월드 행렬 동봉 시 → 월드(mm) 공간에서 절단 (회전 장착 부품 대응) ----
    gm = meta.get("global_matrix")
    if gm is not None:
        try:
            M = np.array(gm, dtype=float).reshape(4, 4)
            # 단위 계수 u 탐색: world = M @ (v * u) 가 meta AABB와 맞는 u (이산 후보)
            raw_lo = np.min([g.bounds[0] for g in geoms], axis=0)
            raw_hi = np.max([g.bounds[1] for g in geoms], axis=0)
            corners = np.array([[x, y, z] for x in (raw_lo[0], raw_hi[0])
                                for y in (raw_lo[1], raw_hi[1]) for z in (raw_lo[2], raw_hi[2])])
            ext_ref = np.maximum(p_hi - p_lo, 1e-9)
            best_u, best_err = None, 1e18
            for u in (0.001, 0.01, 0.1, 1.0, 10.0, 100.0, 1000.0, 10000.0):
                pts = (M[:3, :3] @ (corners.T * u)).T + M[:3, 3]
                w_lo, w_hi = pts.min(axis=0), pts.max(axis=0)
                err = float(np.max(np.abs(np.concatenate([w_lo - p_lo, w_hi - p_hi])) / np.max(ext_ref)))
                if err < best_err:
                    best_err, best_u = err, u
            if best_err < 0.05:
                u = best_u
                log("월드행렬 경로: 단위 u={0}, AABB 정합 오차 {1:.2%}".format(u, best_err))
                # 정점을 월드(mm)로 변환
                T = np.eye(4)
                T[:3, :3] = M[:3, :3] * u
                T[:3, 3] = M[:3, 3]
                for g in geoms:
                    g.apply_transform(T)
                # 월드 격자에서 절단 (Pixyz 검증과 동일 좌표·수식)
                out_scene = trimesh.Scene()
                total_cells = 0
                grid = None
                cell = list(meta.get("cell_mm", [100.0, 100.0, 100.0]))
                off3 = [float(meta.get("offset_mm", 0.37))] * 3
                back = np.eye(4) * (1.0 / u)  # 방향은 월드 유지, 스케일만 원래 단위로
                back[3, 3] = 1.0
                for gi, g in enumerate(geoms):
                    cells, grid = dice_one_geometry(g, p_lo, p_hi, cell, off3)
                    for (i, j, k), plist in sorted(cells.items()):
                        for pi, piece in enumerate(plist):
                            piece.apply_transform(back)
                            node = "{0}_x{1}_y{2}_z{3}".format(name, i, j, k)
                            if len(geoms) > 1:
                                node += "_g{0}".format(gi)
                            if pi > 0:
                                node += "_p{0}".format(pi)
                            try:
                                out_scene.add_geometry(piece, node_name=node, geom_name=node)
                            except Exception:
                                out_scene.add_geometry(piece, geom_name=node)
                            total_cells += 1
                    del cells
                if total_cells == 0:
                    log("결과 셀이 0개: {0} - 중단".format(name))
                    return 3
                if not os.path.isdir(out_dir):
                    os.makedirs(out_dir)
                out_glb = os.path.join(out_dir, name + "_diced.glb")
                out_scene.export(out_glb)
                manifest = {"mesh": name, "cells": total_cells, "grid": list(grid) if grid else None,
                            "mode": "world_matrix", "unit": u,
                            "pixyz_aabb": [p_lo.tolist(), p_hi.tolist()],
                            "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
                with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as f:
                    json.dump(manifest, f, indent=1)
                with open(os.path.join(out_dir, "DONE.flag"), "w", encoding="utf-8") as f:
                    f.write(json.dumps({"ts": manifest["ts"], "cells": total_cells}))
                log("절단 완료(월드행렬): {0} → 셀 {1}개, 격자 {2} → {3}".format(name, total_cells, grid, out_glb))
                return 0
            log("월드행렬 단위 추정 실패 (오차 {0:.2%}) → AABB 비율 경로로 폴백".format(best_err))
        except Exception as e:
            log("월드행렬 경로 실패({0}) → AABB 비율 경로로 폴백".format(e))

    # ---- 경로 B: 좌표 캘리브레이션: GLB AABB vs Pixyz AABB 축별 비율 ----
    g_lo = np.min([g.bounds[0] for g in geoms], axis=0)
    g_hi = np.max([g.bounds[1] for g in geoms], axis=0)
    p_ext = np.maximum(p_hi - p_lo, 1e-12)
    g_ext = np.maximum(g_hi - g_lo, 1e-12)
    ratios = p_ext / g_ext  # pixyz_mm = glb 단위 * ratio
    r_min, r_max = float(np.min(ratios)), float(np.max(ratios))
    scale = float(np.mean(ratios))
    if r_max / max(r_min, 1e-12) > 1.05:
        # 축별 비율 불일치 = 축 스왑 또는 비균등 스케일 의심
        uniform_cell = (abs(cell_mm[0] - cell_mm[1]) < 1e-9 and abs(cell_mm[1] - cell_mm[2]) < 1e-9)
        if uniform_cell and r_max / max(r_min, 1e-12) < 2.0:
            log("경고: 축별 스케일 비율 차이 {0:.3f}~{1:.3f} - 평균값으로 진행 (정육면체 셀이라 영향 제한적)".format(r_min, r_max))
        else:
            log("오류: 좌표 변환을 신뢰할 수 없음 (비율 {0:.3f}~{1:.3f}, 셀 비정육면체) - 중단".format(r_min, r_max))
            return 3
    log("스케일 캘리브레이션: 1 GLB 단위 = {0:.3f} mm".format(scale))

    # 격자를 GLB 공간으로 환산 (원점 = GLB AABB lo, 이는 Pixyz AABB lo에 대응)
    cell_g = [c / scale for c in cell_mm]
    offset_g = [offset_mm / scale] * 3
    pad_g = pad_mm / scale  # (참고용 - 절단엔 내부 경계만 쓰므로 pad 불필요)

    # ---- 절단 ----
    out_scene = trimesh.Scene()
    total_cells = 0
    grid = None
    for gi, g in enumerate(geoms):
        cells, grid = dice_one_geometry(g, g_lo, g_hi, cell_g, offset_g)
        for (i, j, k), plist in sorted(cells.items()):
            for pi, piece in enumerate(plist):
                node = "{0}_x{1}_y{2}_z{3}".format(name, i, j, k)
                if len(geoms) > 1:
                    node += "_g{0}".format(gi)
                if pi > 0:
                    node += "_p{0}".format(pi)
                try:
                    out_scene.add_geometry(piece, node_name=node, geom_name=node)
                except Exception:
                    out_scene.add_geometry(piece, geom_name=node)
                total_cells += 1
        del cells

    if total_cells == 0:
        log("결과 셀이 0개: {0} - 중단".format(name))
        return 3

    # ---- 내보내기 ----
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir)
    out_glb = os.path.join(out_dir, name + "_diced.glb")
    out_scene.export(out_glb)

    manifest = {"mesh": name, "cells": total_cells, "grid": list(grid) if grid else None,
                "scale_glb_to_mm": scale, "glb_aabb": [g_lo.tolist(), g_hi.tolist()],
                "pixyz_aabb": [p_lo.tolist(), p_hi.tolist()],
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S")}
    with open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=1)
    with open(os.path.join(out_dir, "DONE.flag"), "w", encoding="utf-8") as f:
        f.write(json.dumps({"ts": manifest["ts"], "cells": total_cells}))
    log("절단 완료: {0} → 셀 {1}개, 격자 {2} → {3}".format(name, total_cells, grid, out_glb))
    return 0


# ---------------- --dispatch: in/ 전체를 자식 프로세스로 처리 ----------------

def child_timeout_s(polys, round_n):
    """순수 수치 절단용 넉넉한 타임아웃 (폴리곤 비례)."""
    t = 300 + (polys // 1000) * 2
    t = max(300, min(t, 3600))
    return int(t * (1 + round_n))


def do_dispatch():
    if not os.path.isdir(FB_IN):
        log("fallback/in 폴더 없음 - 처리할 것 없음")
        return 0
    report = {}
    targets = []
    for fn in sorted(os.listdir(FB_IN)):
        if fn.endswith(".meta.json"):
            name = fn[:-len(".meta.json")]
            if os.path.isfile(os.path.join(FB_OUT, name, "DONE.flag")):
                report[name] = "already_done"
                continue
            targets.append(name)
    log("디스패치 대상 {0}건: {1}".format(len(targets), ", ".join(targets) if targets else "-"))

    for name in targets:
        polys = 0
        try:
            with open(os.path.join(FB_IN, name + ".meta.json"), "r", encoding="utf-8") as f:
                polys = int(json.load(f).get("polys", 0))
        except Exception:
            pass
        ok = False
        for round_n in range(2):  # 1회 재시도
            to = child_timeout_s(polys, round_n)
            log("자식 절단 실행: {0} (폴리곤 {1:,}, 타임아웃 {2}s, 라운드 {3})".format(name, polys, to, round_n + 1))
            try:
                r = subprocess.run([sys.executable, os.path.abspath(__file__), "--cut", name],
                                   timeout=to, capture_output=True, text=True)
                if r.stdout:
                    for line in r.stdout.strip().splitlines()[-5:]:
                        log("  [child] " + line)
                if r.returncode == 0 and os.path.isfile(os.path.join(FB_OUT, name, "DONE.flag")):
                    ok = True
                    break
                log("자식 실패 (exit={0}): {1}".format(r.returncode, (r.stderr or "")[-500:]))
            except subprocess.TimeoutExpired:
                log("자식 타임아웃 {0}s 초과 - 강제종료 후 재시도".format(to))
            except Exception as e:
                log("자식 실행 오류: {0}".format(e))
        report[name] = "done" if ok else "failed"

    with open(REPORT, "w", encoding="utf-8") as f:
        json.dump({"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "results": report}, f, indent=1)
    n_fail = sum(1 for v in report.values() if v == "failed")
    log("디스패치 종료: {0}건 중 실패 {1}건 (dispatch_report.json)".format(len(report), n_fail))
    return 0  # 성공/실패는 DONE.flag 로 판단 (워치독)


# ---------------- --selftest: Pixyz 없이 자가 검증 ----------------

def do_selftest():
    """합성 박스(GLB 왕복 포함)로 절단 파이프라인을 검증한다."""
    import numpy as np
    import trimesh

    name = "_selftest_box"
    if not os.path.isdir(FB_IN):
        os.makedirs(FB_IN)
    # 350 x 220 x 150 "mm" 박스를 GLB(m 단위 흉내: /1000)로 저장
    box_mm = trimesh.creation.box(extents=[350.0, 220.0, 150.0])
    box_m = box_mm.copy()
    box_m.apply_scale(0.001)
    glb = os.path.join(FB_IN, name + ".glb")
    box_m.export(glb)
    lo = box_mm.bounds[0]
    hi = box_mm.bounds[1]
    meta = {"mesh": name, "pixyz_aabb_low": lo.tolist(), "pixyz_aabb_high": hi.tolist(),
            "polys": len(box_mm.faces), "cell_mm": [100.0, 100.0, 100.0],
            "offset_mm": 0.37, "pad_mm": 1.0, "max_cells": 20000}
    with open(os.path.join(FB_IN, name + ".meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f)

    rc = do_cut(name)
    if rc != 0:
        log("SELFTEST 실패: do_cut rc={0}".format(rc))
        return 1

    # 검증: 셀 수 = 4 x 3 x 2 (350/100→경계3+offset, 220/100→경계2, 150/100→경계1)
    out_glb = os.path.join(FB_OUT, name, name + "_diced.glb")
    re = trimesh.load(out_glb, process=False)
    n_nodes = len(re.geometry) if isinstance(re, trimesh.Scene) else 1
    with open(os.path.join(FB_OUT, name, "manifest.json"), "r", encoding="utf-8") as f:
        mani = json.load(f)
    grid = mani["grid"]
    scale_ok = abs(mani["scale_glb_to_mm"] - 1000.0) < 1.0
    # AABB 보존 확인 (GLB 공간)
    re_lo, re_hi = (re.bounds[0], re.bounds[1]) if not isinstance(re, trimesh.Scene) else (re.bounds[0], re.bounds[1])
    src_ext = (np.array(hi) - np.array(lo)) / 1000.0
    re_ext = np.array(re_hi) - np.array(re_lo)
    aabb_ok = bool(np.all(np.abs(src_ext - re_ext) < 1e-3))

    log("SELFTEST: grid={0}, cells={1}, scale1000={2}, aabb_ok={3}".format(grid, n_nodes, scale_ok, aabb_ok))
    expected = [4, 3, 2]
    ok = (grid == expected and scale_ok and aabb_ok and n_nodes == mani["cells"])

    # 산출물 정리 (남겨두면 dice_split.py가 진짜 씬으로 재임포트해버림)
    import shutil
    for p in (os.path.join(FB_IN, name + ".glb"), os.path.join(FB_IN, name + ".meta.json")):
        try:
            os.remove(p)
        except Exception:
            pass
    try:
        shutil.rmtree(os.path.join(FB_OUT, name))
    except Exception:
        pass

    if ok:
        log("SELFTEST PASS  (격자 4x3x2, 스케일 1000, AABB 보존, 산출물 정리됨)")
        return 0
    log("SELFTEST FAIL  (기대 격자 {0})".format(expected))
    return 1


# ---------------- main ----------------

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dispatch", action="store_true")
    ap.add_argument("--cut", type=str, default=None)
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        sys.exit(do_selftest())
    elif args.cut:
        sys.exit(do_cut(args.cut))
    elif args.dispatch:
        sys.exit(do_dispatch())
    else:
        ap.print_help()
        sys.exit(1)
