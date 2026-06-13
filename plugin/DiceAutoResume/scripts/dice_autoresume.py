# -*- coding: utf-8 -*-
# ==============================================================
#  DiceAutoResume 플러그인 - 깍두기 분할 캠페인 자동 재개
# --------------------------------------------------------------
#  Pixyz Studio 시작 시 이 모듈이 자동 임포트되면서 아래
#  "모듈 임포트 시점 자동 실행" 블록이 동작한다.
#
#  동작 규칙:
#   - C:\pixyz_dice\autorun_request.json (마커)가
#     "없으면" 프로브 로그 한 줄만 남기고 아무것도 하지 않는다.
#     → 평상시 Pixyz 사용에 완전히 무해.
#   - 마커가 있으면: 체크포인트 .pxz 로드 → 캠페인 스크립트 exec.
#     (워치독이 Pixyz를 재시작하면 사람 없이 작업이 이어진다)
#
#  마커(autorun_request.json) 스키마:
#   { "pxz": "C:\\...\\dice_progress.pxz",      # 시작 시 로드할 체크포인트 (없으면 로드 생략)
#     "script": "C:\\...\\dice_split.py" }      # 실행할 캠페인 스크립트
#
#  프로브 로그: C:\pixyz_dice\autoresume_probe.log
#   - 임포트 시점에 core/scene API가 사용 가능한지 기록 (1단계 검증용)
# ==============================================================

import os
import time
import json
import traceback

_BASE = r"C:\pixyz_dice"
_MARKER = os.path.join(_BASE, "autorun_request.json")
_PROBE = os.path.join(_BASE, "autoresume_probe.log")
_HEARTBEAT = os.path.join(_BASE, "dice_heartbeat.json")


def _probe_log(msg):
    """프로브 로그 (실패해도 Pixyz 기동을 방해하지 않는다)."""
    try:
        with open(_PROBE, "a", encoding="utf-8") as f:
            f.write("[{0}] {1}\n".format(time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def _api_status():
    """임포트 시점에 Pixyz API 네임스페이스가 주입되어 있는지 검사."""
    out = []
    try:
        out.append("core.getVersion=" + str(core.getVersion()))
    except Exception as e:
        out.append("core FAIL: " + repr(e))
    try:
        out.append("scene.getRoot=" + str(scene.getRoot()))
    except Exception as e:
        out.append("scene FAIL: " + repr(e))
    return " | ".join(out)


def _read_marker():
    try:
        # utf-8-sig: PowerShell이 BOM을 붙여 써도 안전하게 읽는다
        with open(_MARKER, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return None


def _write_heartbeat(op):
    """워치독 기동 센티널용 최소 하트비트."""
    try:
        hb = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "unix": time.time(),
              "mesh": "", "op": op, "piece_polys": 0, "axis": -1, "idx": -1}
        with open(_HEARTBEAT, "w", encoding="utf-8") as f:
            f.write(json.dumps(hb))
    except Exception:
        pass


def _run_campaign(marker, source):
    """체크포인트 로드 후 캠페인 스크립트 실행."""
    pxz = marker.get("pxz") or ""
    script = marker.get("script") or os.path.join(_BASE, "dice_split.py")
    _probe_log("autorun({0}): pxz={1} script={2}".format(source, pxz, script))
    _write_heartbeat("startup")

    if pxz and os.path.isfile(pxz):
        core.load(pxz)
        _probe_log("core.load OK: " + pxz)

    if not os.path.isfile(script):
        _probe_log("script not found: " + script)
        return

    with open(script, "r", encoding="utf-8") as f:
        code = f.read()
    # 이 플러그인 모듈의 globals()를 그대로 사용해야
    # 주입된 core/scene/algo/io 네임스페이스가 캠페인 스크립트에 전달된다.
    exec(compile(code, script, "exec"), globals())
    _probe_log("campaign script finished ({0})".format(source))


def diceResume(force=True):
    """수동 재개 진입점 (리본/스크립트에서 호출 가능 - UIA 폴백 경로)."""
    marker = _read_marker()
    if marker is None:
        if not force:
            _probe_log("diceResume: no marker, force=False -> skip")
            return
        marker = {}
    _run_campaign(marker, "manual")


# ---- 모듈 임포트 시점 자동 실행 (프로브 + autorun) ----
# 어떤 예외도 Pixyz 기동을 깨뜨리지 않도록 전체를 가드한다.
try:
    _probe_log("plugin import: " + _api_status())
    _m = _read_marker()
    if _m is not None:
        _run_campaign(_m, "import")
    else:
        _probe_log("no marker -> no-op")
except Exception:
    _probe_log("AUTORUN ERROR:\n" + traceback.format_exc())
