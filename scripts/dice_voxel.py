# -*- coding: utf-8 -*-
# ==============================================================
#  깍두기 분할 (Voxel 방식)  -  Pixyz Studio 2020.2
# --------------------------------------------------------------
#  algo.explodeVoxel 을 써서 메쉬를 정육면체 격자로 한 번에 분리한다.
#  - saw 방식(dice_split.py)과 달리 Pixyz 네이티브 복셀 분할이라
#    퇴화 지오메트리에서 멈추는(hang) 문제가 거의 없고, 훨씬 빠르다.
#  - 단점: 한 변 크기 하나(정육면체)만 지정 가능. 가로/세로/높이를
#    서로 다르게 자르려면 dice_split.py(saw 방식)를 써야 한다.
#
#  ※ 사용자분은 지금까지 100mm 정육면체(SIZE_X=Y=Z=100)로 쓰고 계셔서
#     이 방식이 그대로 대체 가능합니다. 차체처럼 무거운 메쉬도 안전.
#
#  사용 전 반드시: 먼저 "작은 파트 1개만" 선택해 실행해서, explodeVoxel이
#  원본 메쉬를 깔끔히 '잘라' 나누는지(원하는 동작) 확인하세요.
#  만약 메쉬를 복셀 블록으로 '근사'해 버린다면(레고처럼) 이 방식은 쓰지 말고
#  dice_split.py(saw)를 쓰세요. (2020.2 문서에 동작이 명시돼 있지 않아 검증 필요)
# ==============================================================

import time

# ------------------------- [사용자 설정] -------------------------
VOXEL_SIZE           = 100.0   # 정육면체 한 변 크기 (mm)
SAVE_AFTER_EACH_MESH = True    # 메쉬 하나 끝낼 때마다 프로젝트 저장 (크래시 대비)
PROJECT_SAVE_PATH    = r"C:\pixyz_dice\dice_voxel_progress.pxz"
DISABLE_UNDO         = True    # 실행 중 Undo 기록 중지(메모리 절약). 끝나면 자동 복원
# -----------------------------------------------------------------


def _polycount(occ):
    try:
        return scene.getPolygonCount([occ], True, False, True)
    except Exception:
        try:
            return scene.getPolygonCount([occ], True)
        except Exception:
            return scene.getPolygonCount([occ])


def _save(path):
    try:
        core.save(path)
        print(u"    진행 저장: {0}".format(path))
    except Exception as e:
        print(u"    저장 실패(계속 진행): {0}".format(e))


def main():
    if VOXEL_SIZE <= 0:
        print(u"[복셀깍두기] VOXEL_SIZE 는 0보다 커야 합니다.")
        return

    sel = list(scene.getSelectedOccurrences())
    if len(sel) == 0:
        print(u"[복셀깍두기] 먼저 씬 트리에서 분할할 파트를 선택한 뒤 실행하세요.")
        return

    print(u"[복셀깍두기] 시작: 선택 {0}개, 셀 크기 {1:.1f}mm".format(len(sel), VOXEL_SIZE))

    # --- 안정화: Undo 중지 / 비대화형 모드 (finally 에서 반드시 복원) ---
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

    done = 0
    failed = 0
    try:
        for occ in sel:
            name = core.getProperty(occ, "Name")
            if _polycount(occ) == 0:
                print(u"[복셀깍두기] '{0}': 메쉬(테셀레이션) 없음 → 건너뜀".format(name))
                continue
            t0 = time.time()
            try:
                algo.explodeVoxel([occ], VOXEL_SIZE)
                print(u"[복셀깍두기] '{0}' 완료 (소요 {1:.1f}s)".format(name, time.time() - t0))
                done += 1
                if SAVE_AFTER_EACH_MESH:
                    _save(PROJECT_SAVE_PATH)
            except Exception as e:
                # 한 메쉬 실패해도 나머지는 계속
                failed += 1
                print(u"[복셀깍두기] '{0}' 실패(계속 진행): {1}".format(name, e))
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

    print(u"[복셀깍두기] 전체 완료: 처리 {0}개, 실패 {1}개".format(done, failed))


main()
