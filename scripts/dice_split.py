# -*- coding: utf-8 -*-
# ==============================================================
#  깍두기 분할 (Dice Split) v4  -  Pixyz Studio 2020.2 용 스크립트
# --------------------------------------------------------------
#  파트(메쉬)를 지정한 가로(X)/세로(Y)/높이(Z) 크기의 격자 셀로
#  "정확한 평면"으로 잘라, 셀마다 별도의 파트로 분리한다.
#
#  v4 - 무인 완주 보장 시스템의 Pixyz 쪽 러너:
#   - 하트비트(dice_heartbeat.json): saw 호출 1건 단위로 갱신.
#     외부 워치독(dice_watchdog.ps1)이 이걸로 행(hang)을 정밀 감지.
#   - 선택 불필요: 선택이 없으면 씬 전체 파트를 자동 수집.
#   - dice_poison.txt 소비: 워치독이 3회 실패로 판정한 메쉬는
#     GLB+meta로 내보내고(trimesh 폴백용) 숨긴 뒤 건너뜀.
#   - dice_overrides.json 소비: 워치독이 지시한 메쉬별 오프셋 로테이션.
#   - fallback/out/ 재임포트: trimesh가 절단한 결과를 자동으로 다시
#     들여와 <메쉬>_diced 그룹으로 편입 (멱등).
#   - 사전 정리: removeDegeneratedPolygons + repairMesh (행 확률 저감,
#     작업 사본에만 적용 - 원본 불변).
#   - 캠페인 종료 시 dice_pass_complete.flag 작성 (워치독 신호).
#   - DICE: TEST_HANG_MESH 로 행 시뮬레이션 (검증용).
#
#  v3.1: 자체 로그/이어하기(done)/SKIP_NAMES/오선택 방어/오프셋
#  v3  : KeepInside 단독 절단(행 유발 KeepOutside 미사용), 구간마다 새 복제
#  v2  : Undo 중지, 메모리 가드, 진행바, 오류 격리(_FAILED), 하위 그룹
#
#  실행 방법:
#   - 수동: Script Editor에서 실행 (선택이 있으면 선택만, 없으면 전체)
#   - 자동: DiceAutoResume 플러그인이 autorun_request.json 마커를 보고
#           Pixyz 시작 시 자동 실행 (워치독이 재시작해도 이어함)
# ==============================================================

import math
import time
import json
import os

# ------------------------- [사용자 설정] -------------------------
SIZE_X = 100.0            # 가로 셀 크기 (X축 방향, mm)
SIZE_Y = 100.0            # 세로 셀 크기 (Y축 방향, mm)
SIZE_Z = 100.0            # 높이 셀 크기 (Z축 방향, mm)

# 절단 평면 오프셋 로테이션(mm): 워치독이 메쉬별 재시도마다 다음 값으로 지시.
# (절단면이 메쉬 면과 거의 겹쳐 멈추는 케이스 회피)
OFFSETS = [0.37, 0.73, 1.31]

DELETE_ORIGINAL = False   # True: 분할 성공 후 원본 삭제(실패 조각 있으면 삭제 안 함)
MAX_CELLS       = 20000   # 안전장치: 격자 셀 수 초과 시 해당 메쉬 영구 스킵(skipped 기록)
PAD             = 1.0     # 바깥 경계 여유(mm) - 경계면 폴리곤 누락 방지

# --- 안정화 옵션 ---
DISABLE_UNDO        = True    # 실행 중 Undo 기록 중지 + 기존 기록 비우기
MIN_FREE_MEM_GB     = 1.0     # 여유 물리 메모리 미만 시 안전 중단(워치독이 재시작) 0=끔
SUBGROUP_THRESHOLD  = 200     # 총 셀 수 초과 시 X슬랩별 하위 그룹
PRE_CLEAN           = True    # 절단 전 퇴화 폴리곤 제거+수복 (작업 사본에만)

SAVE_AFTER_EACH_MESH = True
PROCESS_SMALL_FIRST  = True
SKIP_NAMES  = []              # 수동 제외 메쉬 이름

TEST_HANG_MESH = ""           # 검증용: 이 이름의 메쉬에서 행을 시뮬레이션
# -----------------------------------------------------------------

# ------------------------- [파일 계약] ---------------------------
# BASE_DIR: 모든 상태·로그·체크포인트가 모이는 공유 폴더. 이 .py 들도 여기 둔다.
#   ★ trimesh_dice.py / dice_verify.py / 플러그인(dice_autoresume.py) / 워치독($BASE)
#     의 경로와 반드시 동일하게 맞출 것. (자세한 셋업은 저장소 README 참고)
BASE_DIR          = r"C:\pixyz_dice"
PROJECT_SAVE_PATH = os.path.join(BASE_DIR, "dice_progress.pxz")
LOG_FILE          = os.path.join(BASE_DIR, "dice_split.log")
DONE_FILE         = os.path.join(BASE_DIR, "dice_done.txt")
SKIPPED_FILE      = os.path.join(BASE_DIR, "dice_skipped.txt")    # 영구 스킵(메쉬 없음/셀 초과/export 불가)
HEARTBEAT_FILE    = os.path.join(BASE_DIR, "dice_heartbeat.json")
POISON_FILE       = os.path.join(BASE_DIR, "dice_poison.txt")     # 워치독 작성, 여기선 읽기만
OVERRIDES_FILE    = os.path.join(BASE_DIR, "dice_overrides.json") # 워치독 작성, 여기선 읽기만
PASS_FLAG_FILE    = os.path.join(BASE_DIR, "dice_pass_complete.flag")
FALLBACK_IN_DIR   = os.path.join(BASE_DIR, "fallback", "in")      # poison 메쉬 GLB 내보내기
FALLBACK_OUT_DIR  = os.path.join(BASE_DIR, "fallback", "out")     # trimesh 절단 결과
RESUME_MODE = True
# -----------------------------------------------------------------


G = {}  # 런타임 정보 (절단 모드, 카운터, AABB 생성기, 현재 메쉬 등)


# ---------- 로그 (콘솔 + 파일 동시 기록, 즉시 flush) ----------

def _log(msg):
    try:
        line = u"[{0}] {1}".format(time.strftime("%H:%M:%S"), msg)
    except Exception:
        line = msg
    print(line)
    try:
        import codecs
        f = codecs.open(LOG_FILE, "a", "utf-8")
        f.write(line + u"\n")
        f.close()
    except Exception:
        pass


# ---------- 하트비트 (워치독 행 감지의 근거) ----------

def _hb(op, mesh=None, piece_polys=0, axis=-1, idx=-1):
    """모든 잠재적 블로킹 native 호출 직전에 갱신한다. mtime이 행 판정 기준."""
    try:
        d = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "unix": time.time(),
             "mesh": mesh if mesh is not None else G.get("cur_mesh", ""),
             "op": op, "piece_polys": int(piece_polys), "axis": int(axis), "idx": int(idx)}
        f = open(HEARTBEAT_FILE, "w")
        f.write(json.dumps(d))
        f.close()
    except Exception:
        pass


# ---------- 목록 파일 (done / skipped / poison) ----------

def _load_name_set(path):
    names = set()
    try:
        import codecs
        # utf-8-sig: PowerShell(워치독)이 BOM을 붙여 써도 안전
        f = codecs.open(path, "r", "utf-8-sig")
        for line in f:
            line = line.strip()
            if line:
                names.add(line)
        f.close()
    except Exception:
        pass
    return names


def _append_name(path, name):
    try:
        import codecs
        f = codecs.open(path, "a", "utf-8")
        f.write(name + u"\n")
        f.close()
    except Exception:
        pass


def _load_overrides():
    try:
        # utf-8-sig: 워치독(PowerShell)이 BOM을 붙여 써도 안전
        f = open(OVERRIDES_FILE, "r", encoding="utf-8-sig")
        d = json.load(f)
        f.close()
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


# ---------- 런타임 확정 (버전별 API 차이를 시작할 때 1회만 탐지) ----------

def _resolve_keep_inside():
    try:
        return algo.SawingMode.KeepInside
    except Exception:
        return 2  # SawOnly=0, SawAndSplit=1, KeepInside=2, KeepOutside=3


def _resolve_polycounter(sample):
    try:
        scene.getPolygonCount([sample], True, False, True)
        return lambda occ: scene.getPolygonCount([occ], True, False, True)
    except Exception:
        pass
    try:
        scene.getPolygonCount([sample], True)
        return lambda occ: scene.getPolygonCount([occ], True)
    except Exception:
        return lambda occ: scene.getPolygonCount([occ])


def _resolve_aabb_maker():
    try:
        a = geom.AABB()
        try:
            a.low.x = 0.0; a.low.y = 0.0; a.low.z = 0.0
            a.high.x = 1.0; a.high.y = 1.0; a.high.z = 1.0

            def make1(lox, loy, loz, hix, hiy, hiz):
                b = geom.AABB()
                b.low.x = lox; b.low.y = loy; b.low.z = loz
                b.high.x = hix; b.high.y = hiy; b.high.z = hiz
                return b
            return make1
        except Exception:
            geom.Point3(0.0, 0.0, 0.0)

            def make2(lox, loy, loz, hix, hiy, hiz):
                b = geom.AABB()
                b.low = geom.Point3(lox, loy, loz)
                b.high = geom.Point3(hix, hiy, hiz)
                return b
            return make2
    except Exception:
        return lambda lox, loy, loz, hix, hiy, hiz: [[lox, loy, loz], [hix, hiy, hiz]]


def _collect_all_parts():
    """씬 전체의 파트 오커런스를 수집 (버전별 인자 차이 흡수)."""
    try:
        return list(scene.getPartOccurrences())
    except Exception:
        try:
            return list(scene.getPartOccurrences(scene.getRoot()))
        except Exception:
            return []


# ---------- 기본 헬퍼 ----------

def _clone(occ, parent):
    c = core.cloneEntity(occ)
    if parent is not None:
        try:
            scene.setParent(c, parent)
        except Exception:
            pass
    return c


def _set_name(occ, name):
    try:
        core.setProperty(occ, "Name", name)
    except Exception:
        pass


def _get_parent(occ):
    try:
        return scene.getParent(occ)
    except Exception:
        return None


def _try_hide(occ):
    for v in ("False", "false", "0"):
        try:
            core.setProperty(occ, "Visible", v)
            return True
        except Exception:
            pass
    return False


def _try_show(occ):
    """숨긴 원본을 잠깐 표시 (숨겨진 지오메트리는 export가 비어 나오므로)."""
    for v in ("True", "true", "1"):
        try:
            core.setProperty(occ, "Visible", v)
            return True
        except Exception:
            pass
    return False


def _delete_many(occs):
    if occs:
        try:
            scene.deleteOccurrences(occs)
        except Exception:
            for o in occs:
                try:
                    scene.deleteOccurrences([o])
                except Exception:
                    pass


def _axis_boundaries(lo, hi, size, offset):
    """절단 평면 위치 목록 (lo와 hi 사이의 내부 경계만). offset=격자 밀기(행 회피).

    경계가 양 끝(lo/hi)에서 셀 크기의 5% 이내면 생략한다
    → 슬리버(파편) 셀 방지, 끝 셀이 살짝 커지는 쪽을 택함.
    ※ trimesh_dice.py 의 axis_boundaries 와 반드시 동일해야 함.
    """
    bs = []
    if size <= 0.0 or hi - lo <= 0.0:
        return bs
    shift = (offset % size) if offset else 0.0
    b = lo + shift
    if b - lo < size * 0.05:
        b += size
    n_guard = 0
    while b < hi - size * 0.05 and n_guard < 100000:
        bs.append(b)
        b += size
        n_guard += 1
    return bs


def _fmt_dur(sec):
    sec = int(sec)
    if sec >= 3600:
        return "{0}:{1:02d}:{2:02d}".format(sec // 3600, (sec % 3600) // 60, sec % 60)
    return "{0:02d}:{1:02d}".format(sec // 60, sec % 60)


def _free_phys_gb():
    try:
        m = core.availableMemory()
        return m[2] / (1024.0 ** 3)
    except Exception:
        return None


def _interrupted():
    try:
        return bool(core.interruptionRequested())
    except Exception:
        return False


def _prog_push(count, label):
    try:
        core.pushProgression(int(count), label)
        return True
    except Exception:
        try:
            core.pushProgression(int(count))
            return True
        except Exception:
            return False


def _prog_step(n):
    if G.get("prog") and n > 0:
        try:
            core.stepProgression(int(n))
        except Exception:
            pass


def _prog_pop():
    if G.get("prog"):
        try:
            core.popProgression()
        except Exception:
            pass
        G["prog"] = False


def _save_project(path):
    """진행 저장. 하트비트 op=save 동안은 워치독이 절대 kill 하지 않는다."""
    try:
        _hb("save")
        core.save(path)
        _log(u"[깍두기] 진행 저장 완료: {0}".format(path))
        return True
    except Exception as e:
        _log(u"[깍두기] 진행 저장 실패(계속 진행): {0}".format(e))
        return False


# ---------- 사전 정리 (작업 사본에만 적용 - 원본 불변) ----------

def _pre_clean(occ, name, aggressive):
    """퇴화 폴리곤 제거 + 메쉬 수복으로 saw 행 확률을 낮춘다."""
    if not PRE_CLEAN:
        return
    _hb("clean", name)
    # 라인(커브)·프리버텍스 제거: AABB를 부풀리고 셀 안에 통째로 남아
    # 절단 정확도를 해치는 비폴리곤 지오메트리 (steering_wheel 사례)
    try:
        algo.deleteLines([occ])
    except Exception:
        pass
    try:
        algo.deleteFreeVertices([occ])
    except Exception:
        pass
    _hb("clean", name)
    try:
        algo.removeDegeneratedPolygons([occ], 0.01)
    except Exception as e:
        _log(u"[깍두기] removeDegeneratedPolygons 생략: {0}".format(e))
    _hb("clean", name)
    try:
        # 내장 플러그인(decimate-target-bake)과 동일한 사용례: orient=False
        algo.repairMesh([occ], 0.1, True, False)
    except Exception:
        try:
            algo.repairMesh([occ], 0.1)
        except Exception as e:
            _log(u"[깍두기] repairMesh 생략: {0}".format(e))
    if aggressive:
        _hb("clean", name)
        try:
            algo.triangularize([occ])
            _log(u"[깍두기] (재시도 모드) triangularize 적용")
        except Exception as e:
            _log(u"[깍두기] triangularize 생략: {0}".format(e))


# ---------- 핵심: 한 축 방향 절단 (KeepInside 단독) ----------

def _split_axis(piece, axis, boundaries, bounds, holder):
    """piece를 axis(0=X,1=Y,2=Z) 방향으로 구간 절단. 구간마다 새 복제 + KeepInside 1회.
    (KeepOutside 미사용 - 행 유발 이력) 마지막 구간은 piece 재사용. piece는 소비됨."""
    n = len(boundaries) + 1
    if n <= 1:
        return [(piece, 0)]

    lox, loy, loz, hix, hiy, hiz = bounds
    lo3 = [lox - PAD, loy - PAD, loz - PAD]
    hi3 = [hix + PAD, hiy + PAD, hiz + PAD]
    edges = [lo3[axis]] + list(boundaries) + [hi3[axis]]

    polycount = G["polycount"]
    keep_in = G["keep_in"]
    make_aabb = G["make_aabb"]

    out = []
    empties = []
    for i in range(n):
        part = _clone(piece, holder) if i < n - 1 else piece
        a_lo = list(lo3)
        a_hi = list(hi3)
        a_lo[axis] = edges[i]
        a_hi[axis] = edges[i + 1]
        box = make_aabb(a_lo[0], a_lo[1], a_lo[2], a_hi[0], a_hi[1], a_hi[2])
        # 행 감지의 핵심: saw 직전 하트비트 (워치독이 폴리곤 수 비례 타임아웃 적용)
        try:
            pp = polycount(part)
        except Exception:
            pp = 0
        _hb("saw", piece_polys=pp, axis=axis, idx=i)
        algo.sawWithAABB([part], box, keep_in)
        if polycount(part) == 0:
            empties.append(part)
        else:
            out.append((part, i))
    _delete_many(empties)
    return out


# ---------- 오커런스 하나 분할 ----------

def _gm_if_not_identity(src):
    """원본의 월드 행렬이 identity가 아니면 4x4 리스트로 반환, 아니면 None."""
    try:
        gml = _matrix_to_list(scene.getGlobalMatrix(src))
        if gml is None:
            return None
        for i in range(4):
            for j in range(4):
                e = 1.0 if i == j else 0.0
                if abs(gml[i][j] - e) > 1e-6:
                    return gml
        return None
    except Exception:
        return None


def dice_split(src, offset):
    """분할 수행. (생성 조각 수, 중단 여부, 영구스킵 여부)를 반환."""
    name = core.getProperty(src, "Name")
    G["cur_mesh"] = name
    polycount = G["polycount"]

    tri = polycount(src)
    if tri == 0:
        _log(u"[깍두기] '{0}': 메쉬(테셀레이션)가 없습니다 → 영구 스킵 (BRep이면 Tessellate 후 dice_skipped.txt에서 제거)".format(name))
        return (0, False, True)

    bb = scene.getAABB([src])
    bounds = (bb.low.x, bb.low.y, bb.low.z, bb.high.x, bb.high.y, bb.high.z)
    lox, loy, loz, hix, hiy, hiz = bounds

    bx = _axis_boundaries(lox, hix, SIZE_X, offset)
    by = _axis_boundaries(loy, hiy, SIZE_Y, offset)
    bz = _axis_boundaries(loz, hiz, SIZE_Z, offset)
    nx, ny, nz = len(bx) + 1, len(by) + 1, len(bz) + 1
    total = nx * ny * nz

    _log(u"[깍두기] '{0}': {1:,}폴리곤, 크기 {2:.1f} x {3:.1f} x {4:.1f} mm → 격자 {5} x {6} x {7} = 셀 {8:,}개 (오프셋 {9}mm)".format(
        name, tri, hix - lox, hiy - loy, hiz - loz, nx, ny, nz, total, offset))

    if total > MAX_CELLS:
        _log(u"[깍두기] 셀 수 {0:,} > MAX_CELLS({1:,}) → 영구 스킵. 셀 크기를 키워 재시도하려면 dice_skipped.txt에서 제거하세요.".format(total, MAX_CELLS))
        return (0, False, True)

    # 재절단 대비: 같은 이름의 기존 _diced 그룹(중복 포함) 제거
    for _ in range(4):
        if not _delete_existing_diced(name):
            break

    # 변환(회전/스케일) 장착 부품 감지: sawWithAABB가 월드 박스를 로컬 프레임으로
    # 보수적으로 부풀려 자르는 문제가 있어, 작업 사본 정점에 변환을 베이크하고
    # 조각들은 identity 체인(루트) 아래에 배치한다.
    gm_bake = _gm_if_not_identity(src)
    parent = _get_parent(src)
    group = None
    group_parent = scene.getRoot() if gm_bake is not None else parent
    if group_parent is not None:
        try:
            group = scene.createOccurrence(name + "_diced", group_parent)
        except Exception:
            group = None
    holder = group if group is not None else group_parent
    use_subgroups = (total > SUBGROUP_THRESHOLD) and nx > 1

    kept = 0
    failed = []
    aborted = False
    t0 = time.time()

    G["prog"] = _prog_push(total, "Dice Split: " + name)
    try:
        # ---- 0단계: 작업 사본 + 사전 정리 (원본 불변) ----
        work = _clone(src, holder)
        if gm_bake is not None:
            # 월드 행렬을 사본의 로컬로 설정 후 정점에 베이크 (로컬==월드)
            _hb("clean", name)
            try:
                scene.setLocalMatrix(work, gm_bake)
                scene.resetTransform(work, True, False, False)
                _log(u"[깍두기] '{0}': 변환 장착 부품 → 정점 베이크 후 절단 (조각은 루트의 {0}_diced 그룹)".format(name))
            except Exception as e:
                _log(u"[깍두기] 변환 베이크 실패(그대로 진행): {0}".format(e))
        _pre_clean(work, name, aggressive=G.get("cur_aggressive", False))

        # ---- 1단계: X축 슬랩 분할 ----
        slabs = _split_axis(work, 0, bx, bounds, holder)
        _prog_step((nx - len(slabs)) * ny * nz)
        _log(u"[깍두기] X축 슬랩 {0}/{1}개에 지오메트리 존재".format(len(slabs), nx))

        # ---- 2~3단계: 슬랩별 Y/Z 분할 ----
        for done, (slab, i) in enumerate(slabs):
            if _interrupted():
                _log(u"[깍두기] 사용자 중단 요청 감지 → 보존 후 중단")
                aborted = True
                break
            mem = _free_phys_gb()
            if MIN_FREE_MEM_GB > 0 and mem is not None and mem < MIN_FREE_MEM_GB:
                _log(u"[깍두기] 여유 메모리 {0:.1f}GB < {1:.1f}GB → 안전 중단 (워치독이 재시작 후 이어함)".format(mem, MIN_FREE_MEM_GB))
                _hb("self_stop_lowmem")
                aborted = True
                break

            _set_name(slab, u"{0}_x{1}".format(name, i))
            slab_kept = 0
            slab_failed = 0
            try:
                sub = holder
                if use_subgroups:
                    try:
                        sub = scene.createOccurrence(u"{0}_x{1}".format(name, i), holder)
                        scene.setParent(slab, sub)
                    except Exception:
                        sub = holder

                bars = _split_axis(slab, 1, by, bounds, sub)
                _prog_step((ny - len(bars)) * nz)

                for (bar, j) in bars:
                    if _interrupted():
                        aborted = True
                        break
                    _set_name(bar, u"{0}_x{1}_y{2}".format(name, i, j))
                    try:
                        cells = _split_axis(bar, 2, bz, bounds, sub)
                        for (cell, k) in cells:
                            _set_name(cell, u"{0}_x{1}_y{2}_z{3}".format(name, i, j, k))
                        kept += len(cells)
                        slab_kept += len(cells)
                    except Exception as e:
                        failed.append((u"x{0}_y{1}".format(i, j), str(e)))
                        slab_failed += 1
                        _set_name(bar, u"{0}_x{1}_y{2}_FAILED".format(name, i, j))
                    _prog_step(nz)

                if use_subgroups and sub is not holder and slab_kept == 0 and slab_failed == 0:
                    _delete_many([sub])
            except Exception as e:
                failed.append((u"x{0}".format(i), str(e)))
                _set_name(slab, u"{0}_x{1}_FAILED".format(name, i))

            if aborted:
                break

            elapsed = time.time() - t0
            rate = elapsed / float(done + 1)
            eta = rate * (len(slabs) - done - 1)
            mem_txt = u", 여유메모리 {0:.1f}GB".format(mem) if mem is not None else u""
            _log(u"[깍두기] 슬랩 {0}/{1} 완료 | 누적 조각 {2:,}개 | 경과 {3} | 예상 잔여 {4}{5}".format(
                done + 1, len(slabs), kept, _fmt_dur(elapsed), _fmt_dur(eta), mem_txt))
    finally:
        _prog_pop()

    if kept > 0 and not aborted:
        if DELETE_ORIGINAL and len(failed) == 0:
            _delete_many([src])
        else:
            _try_hide(src)
    elif kept == 0:
        if group is not None and len(failed) == 0:
            _delete_many([group])
        if not aborted:
            _log(u"[깍두기] '{0}': 조각이 생성되지 않았습니다.".format(name))
            return (0, False, False)

    _log(u"[깍두기] '{0}' {1}: 조각 {2:,}개, 실패 {3}건, 소요 {4} → 그룹 '{5}_diced'".format(
        name, u"중단됨" if aborted else u"완료", kept, len(failed), _fmt_dur(time.time() - t0), name))
    if failed:
        for loc, msg in failed[:10]:
            _log(u"    - 실패 {0}: {1}".format(loc, msg))
        if len(failed) > 10:
            _log(u"    - ...외 {0}건".format(len(failed) - 10))
    return (kept, aborted, False)


# ---------- poison 메쉬: GLB + meta 내보내기 (trimesh 폴백용) ----------

def _delete_existing_diced(base):
    """기존 '<base>_diced' 그룹이 있으면 삭제한다 (재절단 시 결과 중복 방지).

    셀 파트 하나에서 부모를 거슬러 올라가 그룹을 찾는다 (이름 검색 API 불요).
    """
    import re
    pat = re.compile(u"^" + re.escape(base) + u"_x\\d+")
    target = base + u"_diced"
    try:
        for p in _collect_all_parts():
            try:
                nm = core.getProperty(p, "Name")
            except Exception:
                continue
            if not pat.match(nm):
                continue
            node = p
            for _ in range(4):  # 셀 → (서브그룹) → 그룹
                node = _get_parent(node)
                if node is None:
                    break
                try:
                    if core.getProperty(node, "Name") == target:
                        _delete_many([node])
                        _log(u"[깍두기] 기존 '{0}' 그룹 삭제 (재절단 준비)".format(target))
                        return True
                except Exception:
                    break
            break  # 첫 셀에서만 시도
    except Exception:
        pass
    return False


def _matrix_to_list(m):
    """Matrix4 → 4x4 중첩 리스트 (직렬화용). 실패 시 None."""
    try:
        out = []
        for i in range(4):
            row = []
            for j in range(4):
                row.append(float(m[i][j]))
            out.append(row)
        return out
    except Exception:
        return None


def _make_world_baked_clone(occ):
    """월드 변환을 베이크한 임시 사본을 루트 아래에 만든다 (회전 장착 부품 대응).

    exportScene은 로컬 지오메트리 기준이라, 회전/이동이 있는 부품은 그대로
    내보내면 월드 격자와 어긋난다. 실패 시 None (원본 그대로 내보냄).
    """
    try:
        gm = scene.getGlobalMatrix(occ)
    except Exception:
        return None
    try:
        c = core.cloneEntity(occ)
        try:
            scene.makeInstanceUnique([c])  # 프로토타입 공유 차단 (원본 오염 방지)
        except Exception:
            pass
        try:
            # 핵심: Part 컴포넌트에 숨은 변환(회전 장착 등)을 셰이프에 베이크.
            # exportScene/getGlobalMatrix 가 모두 놓치는 변환이 여기 살고 있다.
            scene.resetPartTransform(c)
        except Exception:
            pass
        try:
            scene.setParent(c, scene.getRoot())
        except Exception:
            pass
        ident = [[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0], [0.0, 0.0, 1.0, 0.0], [0.0, 0.0, 0.0, 1.0]]
        try:
            scene.setLocalMatrix(c, ident)
        except Exception:
            try:
                scene.resetTransform(c)
            except Exception:
                pass
        scene.applyTransformation(c, gm)
        _try_show(c)  # 숨긴 원본을 복제했으면 숨김도 복제되므로 표시
        return c
    except Exception:
        return None


def _export_poison(occ, name, offset):
    """poison 메쉬를 fallback/in/<이름>.(glb|gltf|obj) + .meta.json 으로 내보낸다."""
    meta = os.path.join(FALLBACK_IN_DIR, name + ".meta.json")
    # 멱등: meta에 기록된 파일이 이미 있으면 재내보내기 생략
    try:
        if os.path.isfile(meta):
            f = open(meta, "r")
            old = json.load(f)
            f.close()
            if old.get("file") and os.path.isfile(old["file"]):
                _try_hide(occ)
                return True
    except Exception:
        pass
    temp = None
    try:
        _delete_existing_diced(name)  # 재절단인 경우 이전 결과 제거
        # 원본의 라인/프리버텍스 제거 후 AABB 산출:
        # 라인이 AABB를 부풀리면 격자 기준(meta)과 GLB(삼각형만)가 어긋난다.
        _hb("clean", name)
        try:
            algo.deleteLines([occ])
        except Exception:
            pass
        try:
            algo.deleteFreeVertices([occ])
        except Exception:
            pass
        bb = scene.getAABB([occ])
        polys = G["polycount"](occ)
        exported = None
        last_err = None
        # 월드 변환 베이크 사본 (회전 장착 부품도 월드 공간 그대로 내보내기)
        # 주의: exportScene은 export 루트 노드 자신의 변환을 무시하므로,
        # 빈 래퍼 그룹 밑에 사본을 넣고 래퍼를 내보낸다 (변환이 하위 노드가 되도록).
        temp = _make_world_baked_clone(occ)
        if temp is not None:
            try:
                wrapper = scene.createOccurrence(name + "_export_tmp", scene.getRoot())
                scene.setParent(temp, wrapper)
                temp = wrapper  # 이후 정리/export 는 래퍼 기준
            except Exception:
                pass
        export_occ = temp if temp is not None else occ
        _try_show(export_occ)  # 숨김 상태면 export가 빈 파일로 나옴

        # 베이크 검증: 사본의 월드 AABB가 원본과 일치해야 함
        if temp is not None:
            try:
                tb = scene.getAABB([temp])
                d = max(abs(tb.low.x - bb.low.x), abs(tb.low.y - bb.low.y), abs(tb.low.z - bb.low.z),
                        abs(tb.high.x - bb.high.x), abs(tb.high.y - bb.high.y), abs(tb.high.z - bb.high.z))
                if d > 1.0:
                    _log(u"[깍두기] 경고: '{0}' 월드 베이크 AABB 편차 {1:.2f}mm → 원본으로 내보냄".format(name, d))
                    _delete_many([temp])
                    temp = None
                    export_occ = occ
                    _try_show(export_occ)
            except Exception:
                pass
        # 2020.2의 glb 지원 여부가 불확실하므로 포맷 폴백 체인
        for ext in (".glb", ".gltf", ".obj"):
            path = os.path.join(FALLBACK_IN_DIR, name + ext)
            try:
                _hb("export", name, polys)
                io.exportScene(path, export_occ)
                # 빈 파일(지오메트리 없음) 감지: 1KB 미만이면 실패로 간주
                if os.path.isfile(path) and os.path.getsize(path) > 1024:
                    exported = path
                    break
                last_err = Exception("export 결과가 비어 있음 ({0} bytes)".format(
                    os.path.getsize(path) if os.path.isfile(path) else -1))
            except Exception as e:
                last_err = e
        if exported is None:
            raise Exception("모든 포맷 실패: {0}".format(last_err))
        m = {"mesh": name, "file": exported,
             "pixyz_aabb_low": [bb.low.x, bb.low.y, bb.low.z],
             "pixyz_aabb_high": [bb.high.x, bb.high.y, bb.high.z],
             "polys": int(polys),
             "cell_mm": [SIZE_X, SIZE_Y, SIZE_Z],
             "offset_mm": offset, "pad_mm": PAD,
             "max_cells": MAX_CELLS}
        # 회전 장착 부품 대응: 월드 행렬을 숫자로 동봉 (trimesh가 월드 공간에서 절단)
        try:
            gml = _matrix_to_list(scene.getGlobalMatrix(occ))
            if gml is not None:
                m["global_matrix"] = gml
        except Exception:
            pass
        f = open(meta, "w")
        f.write(json.dumps(m, indent=1))
        f.close()
        if temp is not None:
            _delete_many([temp])
        _try_hide(occ)
        _log(u"[깍두기] poison 메쉬 '{0}' 내보내기 완료({1}{2}) → trimesh 폴백 대기".format(
            name, os.path.basename(exported), u", 월드베이크" if temp is not None else u""))
        return True
    except Exception as e:
        if temp is not None:
            _delete_many([temp])
        _log(u"[깍두기] poison 메쉬 '{0}' 내보내기 실패: {1}".format(name, e))
        return False


# ---------- trimesh 폴백 결과 재임포트 (멱등) ----------

def _import_fallback_results(done_names):
    """fallback/out/<메쉬>/<메쉬>_diced.glb (DONE.flag 있는 것)를 들여온다."""
    imported = 0
    try:
        if not os.path.isdir(FALLBACK_OUT_DIR):
            return 0
        for d in sorted(os.listdir(FALLBACK_OUT_DIR)):
            mesh_dir = os.path.join(FALLBACK_OUT_DIR, d)
            if not os.path.isdir(mesh_dir):
                continue
            if d in done_names:
                continue
            flag = os.path.join(mesh_dir, "DONE.flag")
            glb = os.path.join(mesh_dir, d + "_diced.glb")
            if not (os.path.isfile(flag) and os.path.isfile(glb)):
                continue
            _log(u"[깍두기] 폴백 결과 재임포트: {0}".format(d))
            _hb("import", d)
            try:
                dest = io.importScene(glb)
            except Exception as e:
                _log(u"[깍두기] 재임포트 실패 '{0}': {1}".format(d, e))
                continue
            # 주의: 원본 부모 아래로 옮기지 않는다 - GLB는 월드 공간이라
            # 변환 있는 부모 밑에 넣으면 이중 변환된다. 루트에 둔다.
            orig = G.get("by_name", {}).get(d)
            try:
                if orig is not None:
                    # AABB 대조(스케일/위치 사고 감지용)
                    bb_o = scene.getAABB([orig])
                    bb_n = scene.getAABB([dest])
                    ext_o = max(bb_o.high.x - bb_o.low.x, bb_o.high.y - bb_o.low.y, bb_o.high.z - bb_o.low.z)
                    ext_n = max(bb_n.high.x - bb_n.low.x, bb_n.high.y - bb_n.low.y, bb_n.high.z - bb_n.low.z)
                    # 중심 위치 편차(회전/이동 사고 감지) - 10mm 또는 크기의 10% 초과 시 보류
                    cdiff = max(abs((bb_o.low.x + bb_o.high.x) - (bb_n.low.x + bb_n.high.x)),
                                abs((bb_o.low.y + bb_o.high.y) - (bb_n.low.y + bb_n.high.y)),
                                abs((bb_o.low.z + bb_o.high.z) - (bb_n.low.z + bb_n.high.z))) / 2.0
                    if ext_o > 0 and (ext_n < ext_o * 0.5 or ext_n > ext_o * 2.0 or cdiff > max(10.0, ext_o * 0.1)):
                        _log(u"[깍두기] 경고: '{0}' 재임포트 불일치 (크기 {1:.1f}→{2:.1f}, 중심편차 {3:.1f}mm) - done 처리 보류".format(d, ext_o, ext_n, cdiff))
                        _set_name(dest, d + "_diced_CHECK_SCALE")
                        continue
            except Exception:
                pass
            _set_name(dest, d + "_diced")
            _append_name(DONE_FILE, d)
            done_names.add(d)
            imported += 1
            _save_project(PROJECT_SAVE_PATH)
    except Exception as e:
        _log(u"[깍두기] 폴백 재임포트 단계 오류: {0}".format(e))
    return imported


# ---------- 대상 수집 ----------

def _is_piece_or_group(name):
    """이미 잘린 조각/그룹 이름 판별 (오선택·전체수집 방어)."""
    import re
    if name.endswith(u"_diced") or name.endswith(u"_diced_CHECK_SCALE"):
        return True
    return re.search(r"_x\d+(_y\d+(_z\d+)?)?(_FAILED)?$", name) is not None


def _collect_targets(done_names, skipped_names):
    """선택이 있으면 선택만, 없으면 씬 전체 파트. 필터링 후 (대상, by_name) 반환."""
    try:
        sel = list(scene.getSelectedOccurrences())
    except Exception:
        sel = []
    candidates = sel if len(sel) > 0 else _collect_all_parts()
    mode = u"선택 {0}개".format(len(sel)) if len(sel) > 0 else u"씬 전체 파트 {0}개".format(len(candidates))

    targets = []
    by_name = {}
    n_done, n_skip, n_piece = 0, 0, 0
    seen = set()
    for occ in candidates:
        try:
            name = core.getProperty(occ, "Name")
        except Exception:
            continue
        if name in seen:
            continue
        seen.add(name)
        by_name[name] = occ
        if _is_piece_or_group(name):
            n_piece += 1
            continue
        if name in SKIP_NAMES:
            n_skip += 1
            continue
        if name in done_names or name in skipped_names:
            n_done += 1
            continue
        targets.append((occ, name))
    _log(u"[깍두기] 대상 수집({0}): 처리 {1}개 / 완료·스킵 {2} / 수동제외 {3} / 조각·그룹 {4}".format(
        mode, len(targets), n_done, n_skip, n_piece))
    return targets, by_name


# ---------- 캠페인 (전체 패스) ----------

def run_campaign():
    if SIZE_X <= 0 or SIZE_Y <= 0 or SIZE_Z <= 0:
        _log(u"[깍두기] 셀 크기는 0보다 커야 합니다.")
        return

    # 폴더 준비 + 이전 pass flag 제거 (이 파일의 작성자는 Pixyz)
    try:
        if not os.path.isdir(FALLBACK_IN_DIR):
            os.makedirs(FALLBACK_IN_DIR)
        if not os.path.isdir(FALLBACK_OUT_DIR):
            os.makedirs(FALLBACK_OUT_DIR)
    except Exception:
        pass
    try:
        if os.path.isfile(PASS_FLAG_FILE):
            os.remove(PASS_FLAG_FILE)
    except Exception:
        pass

    _hb("campaign_start")
    done_names = _load_name_set(DONE_FILE) if RESUME_MODE else set()
    skipped_names = _load_name_set(SKIPPED_FILE)
    poison_names = _load_name_set(POISON_FILE)
    overrides = _load_overrides()

    # 런타임 탐지용 샘플 확보
    sample_parts = _collect_all_parts()
    if len(sample_parts) == 0:
        _log(u"[깍두기] 씬에 파트가 없습니다. (pxz 로드 확인)")
        return
    G["keep_in"] = _resolve_keep_inside()
    G["polycount"] = _resolve_polycounter(sample_parts[0])
    G["make_aabb"] = _resolve_aabb_maker()
    G["prog"] = False

    _log(u"[깍두기] ===== 캠페인 시작 (done {0} / skipped {1} / poison {2}) =====".format(
        len(done_names), len(skipped_names), len(poison_names)))
    mem = _free_phys_gb()
    if mem is not None:
        _log(u"[깍두기] 여유 물리 메모리 {0:.1f}GB".format(mem))

    targets, by_name = _collect_targets(done_names, skipped_names)
    G["by_name"] = by_name

    # 1) trimesh 폴백 결과 먼저 재임포트 (멱등)
    imported = _import_fallback_results(done_names)
    if imported:
        _log(u"[깍두기] 폴백 결과 {0}건 재임포트 완료".format(imported))
        targets = [(o, n) for (o, n) in targets if n not in done_names]

    # 2) poison 메쉬: GLB 내보내고 스킵
    normal_targets = []
    poison_exported, poison_failed = [], []
    for occ, name in targets:
        if name in poison_names:
            idx = 0
            try:
                idx = int(overrides.get(name, {}).get("offset_idx", 0))
            except Exception:
                pass
            if _export_poison(occ, name, OFFSETS[min(max(idx, 0), len(OFFSETS) - 1)]):
                poison_exported.append(name)
            else:
                poison_failed.append(name)
                _append_name(SKIPPED_FILE, name)  # export 불가 → 영구 스킵(수동 처리)
        else:
            normal_targets.append((occ, name))
    if poison_exported or poison_failed:
        _save_project(PROJECT_SAVE_PATH)

    # 3) 가벼운 메쉬부터
    if PROCESS_SMALL_FIRST and len(normal_targets) > 1:
        try:
            normal_targets = sorted(normal_targets, key=lambda t: G["polycount"](t[0]))
        except Exception:
            pass

    # --- 안정화 가드 (finally 에서 복원) ---
    undo_toggled = False
    prev_interactive = None
    if DISABLE_UNDO:
        try:
            core.clearUndoRedo()
        except Exception:
            pass
        try:
            core.toggleUndoRedo()
            undo_toggled = True
        except Exception:
            pass
    try:
        prev_interactive = core.isInteractiveMode()
        core.setInteractiveMode(False)
    except Exception:
        prev_interactive = None

    total = 0
    aborted = False
    try:
        for n_i, (occ, name) in enumerate(normal_targets):
            # 행이 걸려도 남는 시작 마커 (워치독/사람이 범인 특정)
            ov = overrides.get(name, {})
            try:
                idx = int(ov.get("offset_idx", 0))
            except Exception:
                idx = 0
            idx = min(max(idx, 0), len(OFFSETS) - 1)
            G["cur_aggressive"] = idx >= 1
            _log(u"[깍두기] ▶ 시작 ({0}/{1}): {2} (시도 오프셋 idx={3})".format(
                n_i + 1, len(normal_targets), name, idx))
            _hb("mesh_start", name)

            # 검증용 행 시뮬레이션
            if TEST_HANG_MESH and name == TEST_HANG_MESH:
                _log(u"[깍두기] DICE_TEST_HANG: '{0}' 행 시뮬레이션 (하트비트 정지)".format(name))
                _hb("saw", name, 999999)
                while True:
                    time.sleep(5)

            kept, mesh_aborted, perm_skip = dice_split(occ, OFFSETS[idx])
            total += kept
            if perm_skip:
                _append_name(SKIPPED_FILE, name)
                skipped_names.add(name)
                continue
            if kept > 0 and not mesh_aborted:
                if SAVE_AFTER_EACH_MESH:
                    if _save_project(PROJECT_SAVE_PATH):
                        _append_name(DONE_FILE, name)
                        done_names.add(name)
                else:
                    _append_name(DONE_FILE, name)
                    done_names.add(name)
            if mesh_aborted:
                aborted = True
                break
    except Exception as e:
        _log(u"[깍두기] 오류 발생: {0}".format(e))
        raise
    finally:
        if undo_toggled:
            try:
                core.toggleUndoRedo()
            except Exception:
                pass
        if prev_interactive:
            try:
                core.setInteractiveMode(True)
            except Exception:
                pass

    # --- 패스 종료 보고 (워치독 신호) ---
    pending = [n for (_, n) in normal_targets if n not in done_names and n not in skipped_names]
    pending_fallback = []
    for n in sorted(poison_names):
        if n in done_names or n in skipped_names:
            continue
        flag = os.path.join(FALLBACK_OUT_DIR, n, "DONE.flag")
        if not os.path.isfile(flag):
            pending_fallback.append(n)
    summary = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "unix": time.time(),
               "aborted": bool(aborted),
               "done_count": len(done_names), "skipped_count": len(skipped_names),
               "pending_normal": pending, "pending_fallback": pending_fallback,
               "poison_export_failed": poison_failed,
               "pieces_created_this_pass": total,
               "all_done": (not aborted) and len(pending) == 0 and len(pending_fallback) == 0}
    try:
        f = open(PASS_FLAG_FILE, "w")
        f.write(json.dumps(summary, indent=1))
        f.close()
    except Exception:
        pass
    _hb("campaign_end")
    _log(u"[깍두기] ===== 패스 종료: 이번에 {0:,}개 조각 | done {1} | 잔여 normal {2} / fallback {3} | all_done={4} =====".format(
        total, len(done_names), len(pending), len(pending_fallback), summary["all_done"]))


run_campaign()
