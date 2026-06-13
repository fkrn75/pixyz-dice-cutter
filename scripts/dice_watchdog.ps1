# ==============================================================
#  dice_watchdog.ps1 - 깍두기 분할 무인 완주 워치독
# --------------------------------------------------------------
#  Pixyz Studio 밖에서 캠페인을 감시한다:
#   - 하트비트(dice_heartbeat.json) 정체 → 행(hang) 판정 → Pixyz 강제종료
#     → 메쉬별 재시도(오프셋 로테이션) → 3회 실패 시 poison 등록
#     → Pixyz 재시작 (DiceAutoResume 플러그인이 자동 이어하기)
#   - 크래시/메모리 자가중단도 같은 경로로 자동 복구
#   - 캠페인 패스 완료(dice_pass_complete.flag) 후 poison 메쉬가 있으면
#     trimesh 폴백 절단(trimesh_dice.py --dispatch) → Pixyz 재시작해 재임포트
#   - 전 메쉬 완료 시 phase=done, 마커 제거, 알림
#
#  실행:  powershell -ExecutionPolicy Bypass -File dice_watchdog.ps1
#  중지:  Ctrl+C (상태는 dice_state.json에 보존 - 재실행하면 이어감)
#
#  PowerShell 5.1 호환.
# ==============================================================

param(
    [int]$PollSec = 15,            # 감시 주기(초)
    [int]$AttemptsMax = 3,         # 메쉬별 행 재시도 한도 (도달 시 poison)
    [int]$RestartMax = 60,         # 캠페인 전체 Pixyz 재시작 한도
    [int]$CooldownSec = 45,        # kill 후 재기동 대기 (라이선스 토큰 반환 여유)
    [int]$StartupTimeoutSec = 300, # 기동 후 첫 하트비트 대기 한도
    [int]$DispatchRoundsMax = 3    # trimesh 디스패치 라운드 한도
)

$ErrorActionPreference = "Continue"

# ================= 설정: 본인 환경에 맞게 수정 =================
# $BASE: 모든 스크립트·상태·로그가 모이는 공유 폴더 (dice_split.py 등도 여기 둔다).
#        dice_split.py / trimesh_dice.py / dice_verify.py / 플러그인의 _BASE 와 반드시 동일해야 함.
$BASE       = "C:\pixyz_dice"
# $EXE: Pixyz Studio 2020.2 실행 파일 경로 (기본 설치 경로)
$EXE        = "C:\Program Files\PiXYZStudio\PiXYZStudio.exe"
$PXZ        = Join-Path $BASE "dice_progress.pxz"
$PXZ_BAK    = Join-Path $BASE "dice_progress.bak.pxz"
$HEARTBEAT  = Join-Path $BASE "dice_heartbeat.json"
$STATE      = Join-Path $BASE "dice_state.json"
$POISON     = Join-Path $BASE "dice_poison.txt"
$OVERRIDES  = Join-Path $BASE "dice_overrides.json"
$MARKER     = Join-Path $BASE "autorun_request.json"
$PASSFLAG   = Join-Path $BASE "dice_pass_complete.flag"
$DONE       = Join-Path $BASE "dice_done.txt"
$SKIPPED    = Join-Path $BASE "dice_skipped.txt"
$SPLITLOG   = Join-Path $BASE "dice_split.log"
$WDLOG      = Join-Path $BASE "dice_watchdog.log"
$CAMPAIGN   = Join-Path $BASE "dice_split.py"
$DISPATCHER = Join-Path $BASE "trimesh_dice.py"
$FB_OUT     = Join-Path $BASE "fallback\out"
# $PYTHON: trimesh/shapely/numpy 가 설치된 Python 실행 파일.
#   주의 - Windows에서 'python'이 Microsoft Store 별칭이면 동작하지 않는다.
#   그럴 땐 절대 경로로 지정: 예) "C:\Python312\python.exe"
#   (확인: PowerShell 에서  (Get-Command python).Source )
$PYTHON     = "python"

# ---------------- 유틸 ----------------

$script:Utf8NoBom = New-Object System.Text.UTF8Encoding $false

function Write-Log([string]$msg) {
    $line = "[{0}] {1}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $msg
    Write-Host $line
    # .NET 직접 쓰기 (BOM 없음) + 실패 시 Add-Content 폴백 + 최후엔 콘솔만
    try { [System.IO.File]::AppendAllText($WDLOG, $line + [Environment]::NewLine, $script:Utf8NoBom) }
    catch { try { Add-Content -Path $WDLOG -Value $line -Encoding UTF8 } catch {} }
}

function Append-Name([string]$path, [string]$name) {
    # 파이썬(utf-8-sig)이 읽는 목록 파일 - BOM 없이 append
    try { [System.IO.File]::AppendAllText($path, $name + [Environment]::NewLine, $script:Utf8NoBom) }
    catch { try { Add-Content -Path $path -Value $name -Encoding UTF8 } catch {} }
}

function Notify([string]$msg) {
    Write-Log ("ALERT: " + $msg)
    try { 1..3 | ForEach-Object { [console]::beep(1000, 400); Start-Sleep -Milliseconds 200 } } catch {}
    try { & msg.exe * ("[깍두기 워치독] " + $msg) 2>$null } catch {}
}

function Read-JsonFile([string]$path) {
    try {
        if (-not (Test-Path $path)) { return $null }
        $raw = Get-Content -Path $path -Raw -Encoding UTF8
        if ([string]::IsNullOrWhiteSpace($raw)) { return $null }
        return ($raw | ConvertFrom-Json)
    } catch { return $null }
}

function ConvertTo-Hash($obj) {
    # PSCustomObject(ConvertFrom-Json 결과) → 해시테이블 (PS5.1엔 -AsHashtable 없음)
    $h = @{}
    if ($null -ne $obj) {
        foreach ($p in $obj.PSObject.Properties) { $h[$p.Name] = $p.Value }
    }
    return $h
}

function Write-JsonAtomic([string]$path, $obj) {
    # BOM 없는 UTF-8 (파이썬 json.load 호환) + temp→rename 원자 교체
    $tmp = $path + ".tmp"
    $json = ($obj | ConvertTo-Json -Depth 8)
    [System.IO.File]::WriteAllText($tmp, $json, $script:Utf8NoBom)
    Move-Item -Force -Path $tmp -Destination $path
}

function Read-NameLines([string]$path) {
    $set = @{}
    try {
        if (Test-Path $path) {
            foreach ($l in (Get-Content -Path $path -Encoding UTF8)) {
                $t = $l.Trim(); if ($t) { $set[$t] = $true }
            }
        }
    } catch {}
    return $set
}

# ---------------- 상태 (dice_state.json, 워치독 소유) ----------------

function Load-State {
    $s = Read-JsonFile $STATE
    if ($null -eq $s) {
        return @{ schema = 1; phase = "pixyz_pass"; restart_total = 0
                  startup_failures = 0; stall_strikes = 0; dispatch_rounds = 0
                  last_done = -1; last_poison = -1; last_attempts = -1 }
    }
    return (ConvertTo-Hash $s)
}

function Save-State($st) { Write-JsonAtomic $STATE $st }

# ---------------- attempts/overrides (dice_overrides.json, 워치독 소유) ----------------

function Get-Attempts([string]$mesh) {
    $ov = Read-JsonFile $OVERRIDES
    if ($null -eq $ov) { return 0 }
    $h = ConvertTo-Hash $ov
    if ($h.ContainsKey($mesh)) {
        try { return [int](ConvertTo-Hash $h[$mesh])["offset_idx"] } catch { return 0 }
    }
    return 0
}

function Set-Attempts([string]$mesh, [int]$n) {
    $ov = Read-JsonFile $OVERRIDES
    $h = ConvertTo-Hash $ov
    $entry = @{ offset_idx = $n }
    $h[$mesh] = $entry
    Write-JsonAtomic $OVERRIDES $h
}

function Sum-Attempts {
    $ov = Read-JsonFile $OVERRIDES
    $h = ConvertTo-Hash $ov
    $sum = 0
    foreach ($k in $h.Keys) {
        try { $sum += [int](ConvertTo-Hash $h[$k])["offset_idx"] } catch {}
    }
    return $sum
}

# ---------------- Pixyz 프로세스 제어 ----------------

$script:PixyzStartTime = $null

function Get-Pixyz { Get-Process -Name "PiXYZStudio" -ErrorAction SilentlyContinue }

function Stop-Pixyz {
    $p = Get-Pixyz
    if ($p) {
        Write-Log "PiXYZStudio 강제종료 (PID $($p.Id -join ','))"
        $p | Stop-Process -Force -Confirm:$false
        $deadline = (Get-Date).AddSeconds(30)
        while ((Get-Pixyz) -and ((Get-Date) -lt $deadline)) { Start-Sleep -Seconds 1 }
        if (Get-Pixyz) { Write-Log "경고: 30초 내 종료 안 됨"; return $false }
    }
    # 크래시 리포터 잔존 정리
    Get-Process -Name "WerFault" -ErrorAction SilentlyContinue | Stop-Process -Force -Confirm:$false -ErrorAction SilentlyContinue
    return $true
}

function Backup-Pxz {
    # 반드시 프로세스 사망 확인 후 호출할 것 (저장 중 복사 방지)
    try {
        if (Test-Path $PXZ) {
            Copy-Item -Force $PXZ $PXZ_BAK
            Write-Log "체크포인트 백업: dice_progress.bak.pxz"
        }
    } catch { Write-Log "백업 실패: $_" }
}

function Ensure-Marker {
    if (-not (Test-Path $MARKER)) {
        Write-JsonAtomic $MARKER @{ pxz = $PXZ; script = $CAMPAIGN; created = (Get-Date -Format "s") }
        Write-Log "autorun 마커 생성"
    }
}

function Start-Pixyz {
    Ensure-Marker
    Write-Log "PiXYZStudio 기동 (autorun 이어하기)"
    Start-Process -FilePath $EXE | Out-Null
    $script:PixyzStartTime = Get-Date
}

# ---------------- 하트비트/타임아웃 ----------------

function Get-Heartbeat {
    if (-not (Test-Path $HEARTBEAT)) { return $null }
    $item = Get-Item $HEARTBEAT
    $data = Read-JsonFile $HEARTBEAT
    return @{ mtime = $item.LastWriteTime; data = $data }
}

function Get-TimeoutSec([int]$polys, [int]$attempts) {
    # 폴리곤 비례 + 재시도마다 2배 (정상 장시간 작업 오판 방지)
    $t = 120 + [math]::Floor($polys / 1000) * 4
    if ($t -gt 1800) { $t = 1800 }
    if ($t -lt 120)  { $t = 120 }
    $a = $attempts; if ($a -gt 3) { $a = 3 }
    return [int]($t * [math]::Pow(2, $a))
}

function Get-HangMesh($hb) {
    # 하트비트의 mesh가 비어있으면 로그의 마지막 "▶ 시작" 줄에서 추출
    $m = ""
    if ($hb -and $hb.data -and $hb.data.mesh) { $m = [string]$hb.data.mesh }
    if (-not $m) {
        try {
            $lines = Get-Content -Path $SPLITLOG -Encoding UTF8 -Tail 200
            foreach ($l in $lines) {
                if ($l -match "▶ 시작 \(\d+/\d+\): (.+?) \(") { $m = $Matches[1] }
            }
        } catch {}
    }
    return $m
}

# ---------------- 진행도 측정 (무진행 감지) ----------------

function Get-Progress {
    $d = (Read-NameLines $DONE).Count + (Read-NameLines $SKIPPED).Count
    $p = (Read-NameLines $POISON).Count
    $a = Sum-Attempts
    return @{ done = $d; poison = $p; attempts = $a }
}

# ---------------- 행 처리 ----------------

function Handle-Hang($st, [string]$mesh, [string]$reason) {
    Write-Log ("행 판정: mesh='{0}' ({1})" -f $mesh, $reason)
    if ($mesh) {
        $n = (Get-Attempts $mesh) + 1
        if ($n -ge $AttemptsMax) {
            if (-not (Read-NameLines $POISON).ContainsKey($mesh)) {
                Append-Name $POISON $mesh
            }
            Write-Log ("'{0}' {1}회 실패 → poison 등록 (trimesh 폴백 대상)" -f $mesh, $n)
        } else {
            Set-Attempts $mesh $n
            Write-Log ("'{0}' 재시도 {1}회차: 오프셋 로테이션 idx={1}" -f $mesh, $n)
        }
    } else {
        Write-Log "행 메쉬를 특정하지 못함 - 재시작만 수행"
    }
    Stop-Pixyz | Out-Null
    Backup-Pxz
    $st.restart_total = [int]$st.restart_total + 1
    Save-State $st
    if ([int]$st.restart_total -gt $RestartMax) {
        $st.phase = "halted"; Save-State $st
        Notify "재시작 한도($RestartMax) 초과 - 중단. dice_watchdog.log 확인 필요"
        return $false
    }
    Write-Log "쿨다운 ${CooldownSec}s 후 재기동"
    Start-Sleep -Seconds $CooldownSec
    Start-Pixyz
    return $true
}

# ---------------- trimesh 폴백 디스패치 ----------------

function Run-Dispatch($st) {
    if (-not (Test-Path $DISPATCHER)) {
        Write-Log "trimesh_dice.py 없음 - 폴백 불가"
        return $false
    }
    $st.dispatch_rounds = [int]$st.dispatch_rounds + 1
    Save-State $st
    if ([int]$st.dispatch_rounds -gt $DispatchRoundsMax) {
        Write-Log "디스패치 라운드 한도 초과"
        return $false
    }
    Write-Log ("trimesh 폴백 디스패치 시작 (라운드 {0})" -f $st.dispatch_rounds)
    $out = Join-Path $BASE "dispatch_stdout.log"
    $err = Join-Path $BASE "dispatch_stderr.log"
    $p = Start-Process -FilePath $PYTHON -ArgumentList @("`"$DISPATCHER`"", "--dispatch") `
         -PassThru -NoNewWindow -RedirectStandardOutput $out -RedirectStandardError $err
    # 디스패처 자체에 메쉬별 타임아웃이 있다. 워치독 측 전체 한도: 6시간
    if (-not $p.WaitForExit(6 * 3600 * 1000)) {
        Write-Log "디스패처 6시간 초과 - 강제종료"
        try { $p.Kill() } catch {}
        return $false
    }
    Write-Log ("디스패처 종료 (exit={0})" -f $p.ExitCode)
    return $true
}

# ==================== 메인 ====================

Write-Log "===== 깍두기 워치독 시작 (poll=${PollSec}s, attempts_max=$AttemptsMax, restart_max=$RestartMax) ====="
if (-not (Test-Path $EXE)) { Notify "PiXYZStudio.exe 를 찾을 수 없음: $EXE"; exit 1 }

$st = Load-State
Save-State $st
Ensure-Marker

# Pixyz가 안 떠 있으면 기동
if (-not (Get-Pixyz)) {
    Start-Pixyz
} else {
    Write-Log "기존 PiXYZStudio 프로세스 발견 - 그대로 감시 (autorun은 다음 재시작부터)"
    $script:PixyzStartTime = Get-Date
}

while ($true) {
    Start-Sleep -Seconds $PollSec
    $st = Load-State

    if ($st.phase -eq "done")   { Write-Log "phase=done - 종료"; break }
    if ($st.phase -eq "halted") { Write-Log "phase=halted - 종료 (원인 해결 후 phase를 pixyz_pass로 바꿔 재실행)"; break }

    $proc = Get-Pixyz
    $hb   = Get-Heartbeat
    $flag = Read-JsonFile $PASSFLAG

    # ---------- 1) 캠페인 패스 종료 신호 처리 ----------
    $flagFresh = $false
    if ($null -ne $flag -and $script:PixyzStartTime) {
        try {
            $flagTime = (Get-Item $PASSFLAG).LastWriteTime
            if ($flagTime -gt $script:PixyzStartTime) { $flagFresh = $true }
        } catch {}
    }
    if ($flagFresh) {
        if ($flag.all_done) {
            Write-Log "패스 보고: all_done=True → 캠페인 완료!"
            $st.phase = "done"; Save-State $st
            try { Remove-Item -Force $MARKER -ErrorAction SilentlyContinue } catch {}
            Notify ("깍두기 캠페인 완료! done={0}, 조각 생성 후 dice_progress.pxz 확인" -f $flag.done_count)
            break
        }
        $pendingFb = @()
        if ($flag.pending_fallback) { $pendingFb = @($flag.pending_fallback) }
        if ($pendingFb.Count -gt 0) {
            Write-Log ("패스 보고: trimesh 폴백 대기 {0}건 → 디스패치 단계" -f $pendingFb.Count)
            Stop-Pixyz | Out-Null
            Backup-Pxz
            $st.phase = "fallback_pass"; Save-State $st
            $ok = Run-Dispatch $st
            # 결과 확인: DONE.flag 가 생긴 메쉬가 있는가
            $doneCnt = 0
            foreach ($m in $pendingFb) {
                if (Test-Path (Join-Path $FB_OUT "$m\DONE.flag")) { $doneCnt++ }
                else {
                    # 디스패치로도 실패 → 영구 스킵 처리해서 무한 루프 차단 (수동 처리 대상)
                    if ($ok) {
                        Append-Name $SKIPPED $m
                        Write-Log ("'{0}' trimesh 폴백도 실패 → dice_skipped.txt 기록 (수동 처리 필요)" -f $m)
                    }
                }
            }
            if (-not $ok -and $doneCnt -eq 0) {
                $st.phase = "halted"; Save-State $st
                Notify "trimesh 폴백 실패 - 중단. dispatch_stderr.log 확인"
                break
            }
            Write-Log ("폴백 절단 성공 {0}/{1} → Pixyz 재기동해 재임포트" -f $doneCnt, $pendingFb.Count)
            $st.phase = "pixyz_pass"; Save-State $st
            Start-Sleep -Seconds $CooldownSec
            Start-Pixyz
            continue
        }
        if ($flag.aborted) {
            # 메모리 자가중단 등 → 프로세스 리셋으로 메모리 회수 후 이어하기
            Write-Log "패스 보고: aborted(자가중단) → 재시작으로 이어하기"
            # 무진행 감지
            $pg = Get-Progress
            if (($pg.done -eq [int]$st.last_done) -and ($pg.poison -eq [int]$st.last_poison) -and ($pg.attempts -eq [int]$st.last_attempts)) {
                $st.stall_strikes = [int]$st.stall_strikes + 1
            } else { $st.stall_strikes = 0 }
            $st.last_done = $pg.done; $st.last_poison = $pg.poison; $st.last_attempts = $pg.attempts
            if ([int]$st.stall_strikes -ge 2) {
                $st.phase = "halted"; Save-State $st
                Notify "재시작해도 진행이 없음(2회 연속) - 중단. 로그 확인 필요"
                break
            }
            Save-State $st
            Stop-Pixyz | Out-Null
            Backup-Pxz
            $st.restart_total = [int]$st.restart_total + 1; Save-State $st
            Start-Sleep -Seconds $CooldownSec
            Start-Pixyz
            continue
        }
        # all_done 아님 + fallback 없음 + aborted 아님 = 이상 상태
        Write-Log "패스 보고가 모호함(미완료인데 사유 없음) - 재시작 1회 시도"
        if (-not (Handle-Hang $st "" "모호한 패스 종료")) { break }
        continue
    }

    # ---------- 2) 프로세스 사망 (크래시/재부팅 후) ----------
    if (-not $proc) {
        Write-Log "PiXYZStudio 프로세스 없음 (크래시?) → 재기동"
        Backup-Pxz
        $st.restart_total = [int]$st.restart_total + 1
        Save-State $st
        if ([int]$st.restart_total -gt $RestartMax) {
            $st.phase = "halted"; Save-State $st
            Notify "재시작 한도 초과 - 중단"
            break
        }
        Start-Sleep -Seconds $CooldownSec
        Start-Pixyz
        continue
    }

    # ---------- 3) 기동 센티널 ----------
    $hbFresh = $false
    if ($hb -and $script:PixyzStartTime -and ($hb.mtime -gt $script:PixyzStartTime)) { $hbFresh = $true }
    if ($script:PixyzStartTime -and -not $hbFresh) {
        $bootAge = ((Get-Date) - $script:PixyzStartTime).TotalSeconds
        if ($bootAge -gt $StartupTimeoutSec) {
            $st.startup_failures = [int]$st.startup_failures + 1
            Save-State $st
            Write-Log ("기동 후 {0:n0}s 동안 하트비트 없음 (연속 {1}회)" -f $bootAge, $st.startup_failures)
            if ([int]$st.startup_failures -ge 3) {
                $st.phase = "halted"; Save-State $st
                Notify "Pixyz 기동 후 autorun이 3회 연속 동작 안 함 - 플러그인/마커 확인 필요"
                break
            }
            Stop-Pixyz | Out-Null
            Start-Sleep -Seconds $CooldownSec
            Start-Pixyz
        }
        continue
    }
    if ($hbFresh -and [int]$st.startup_failures -ne 0) { $st.startup_failures = 0; Save-State $st }

    # ---------- 4) 행 판정 ----------
    if ($hb) {
        $stale = ((Get-Date) - $hb.mtime).TotalSeconds
        $op = ""
        $polys = 0
        if ($hb.data) {
            $op = [string]$hb.data.op
            try { $polys = [int]$hb.data.piece_polys } catch { $polys = 0 }
        }
        switch ($op) {
            "campaign_end" {
                # 플래그를 못 썼는데 campaign_end로 30분 이상 idle → 재시작으로 회복
                if ($stale -gt 1800) {
                    if (-not (Handle-Hang $st "" "campaign_end 후 flag 없이 정체")) { break }
                }
            }
            { $_ -in "save", "export", "import" } {
                if ($stale -gt 1800) {
                    $mesh = Get-HangMesh $hb
                    if (-not (Handle-Hang $st $mesh "op=$op 30분 초과")) { break }
                }
            }
            "self_stop_lowmem" {
                # 캠페인이 곧 flag(aborted)를 쓴다 - flag 경로가 처리. 15분 넘게 flag가 없으면 직접 재시작
                if ($stale -gt 900) {
                    if (-not (Handle-Hang $st "" "self_stop 후 flag 없이 정체")) { break }
                }
            }
            default {
                $mesh = Get-HangMesh $hb
                $att = 0
                if ($mesh) { $att = Get-Attempts $mesh }
                $limit = Get-TimeoutSec $polys $att
                if ($stale -gt $limit) {
                    Write-Log ("정체 감지: op={0} mesh={1} polys={2} stale={3:n0}s > limit={4}s" -f $op, $mesh, $polys, $stale, $limit)
                    if (-not (Handle-Hang $st $mesh "saw 정체")) { break }
                }
            }
        }
    }
}

Write-Log "===== 워치독 종료 ====="
