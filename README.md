# pixyz-dice-cutter

**Unattended, crash-resilient grid ("dice") cutting for Pixyz Studio 2020.2** — a watchdog that detects native hangs, restarts Pixyz, retries with shifted cut planes, and falls back to a pure-Python (`trimesh`) cutter for meshes Pixyz can't handle. Designed to take an arbitrarily large model and *finish*, with no human babysitting.

> 🇰🇷 **요약**: Pixyz Studio 2020.2의 `algo.sawWithAABB`로 메쉬를 가로·세로·높이 격자(깍두기)로 자를 때, 특정 메쉬·절단 위치에서 네이티브 무한 행(hang)이 난다. Pixyz 안에서는 타임아웃을 걸 수 없고 CLI/배치 실행도 없다. 이 도구는 **외부 PowerShell 워치독**이 행을 감지해 Pixyz를 강제 종료·재시작하고, 재시작된 Pixyz는 **플러그인**으로 체크포인트를 자동 로드해 이어서 자른다. 3회까지 실패하면 그 메쉬만 **trimesh**로 잘라 다시 임포트한다. 결과적으로 "아무리 커도, 행이 나도, 사람 없이" 완주한다.

Real-world run: a 65-mesh car model finished unattended with **10 hangs auto-recovered** (most resolved by a sub-millimeter cut-plane offset; one mesh routed to the `trimesh` fallback).

---

## Why this exists

`algo.sawWithAABB` (the only plane/box cut in Studio 2020.2) **hangs indefinitely** on certain mesh + cut-position combinations. Because it's a blocking native call, you can't time it out from inside the Pixyz Python runtime. And Studio 2020.2 has **no CLI / batch mode** (`PiXYZBatch.exe` is a separate paid product), so you can't just script it headless and retry.

The workaround is to drive Pixyz from the *outside* and make every step resumable.

## Architecture

```
                 ┌──────────────────────────────────────────────┐
                 │  dice_watchdog.ps1   (external PowerShell)    │
                 │  • polls dice_heartbeat.json                  │
                 │  • hang? → kill Pixyz → bump offset → restart │
                 │  • 3 strikes → mark "poison" → trimesh        │
                 └───────────────┬──────────────────────────────┘
                                 │ starts / restarts
                                 ▼
   ┌─────────────────────────────────────────────┐     ┌────────────────────────┐
   │  PiXYZStudio.exe                             │     │ trimesh_dice.py        │
   │  + DiceAutoResume plugin (autorun on start)  │     │ (child process, has a  │
   │      → core.load(checkpoint.pxz)             │     │  real timeout — can't  │
   │      → runs dice_split.py campaign           │     │  hang the pipeline)    │
   │          • saw cells, write heartbeat/cell   │     │ • slices poison mesh   │
   │          • checkpoint after every mesh       │     │ • exports result GLB   │
   │          • export "poison" meshes as GLB ────┼────▶│ • re-imported by Pixyz │
   └─────────────────────────────────────────────┘     └────────────────────────┘
```

Four components share **one folder** (the "BASE" dir) and communicate through files (single-writer per file):

| Component | Role |
|---|---|
| `scripts/dice_split.py` | The cutting campaign that runs *inside* Pixyz. Writes a heartbeat before every saw call, checkpoints after every mesh, supports resume, exports unsolvable meshes for the fallback. |
| `scripts/dice_watchdog.ps1` | The brain. Detects hangs/crashes/OOM from the heartbeat, kills & restarts Pixyz, rotates the cut-plane offset, escalates to the `trimesh` fallback, and stops cleanly when done. |
| `plugin/DiceAutoResume/` | A Pixyz plugin that runs on Studio startup, loads the checkpoint, and re-launches the campaign — this is what makes "restart and continue" automatic. |
| `scripts/trimesh_dice.py` | A pure-Python grid cutter (`trimesh`). Runs as a child process with a real timeout, so it *cannot* hang the pipeline. Last-resort cutter for meshes Pixyz keeps choking on. |
| `scripts/dice_verify.py` | Measures, for every cell, how far its bounding box overshoots its grid slot (mm). Your "is it actually accurate?" check. |
| `scripts/dice_voxel.py` | Alternative one-shot cutter using `algo.explodeVoxel` (cube cells only). Faster and rarely hangs, but only supports a single cube size and may *approximate* rather than truly cut — verify before trusting it. |

## Resilience features

- **Per-saw heartbeat** — hang detection is per cut call, not per mesh. Timeout scales with polygon count and **doubles on each retry**, so genuinely slow cuts aren't mistaken for hangs.
- **Cut-plane offset rotation** — most hangs are caused by a cut plane landing (near-)coplanar with mesh faces. Nudging the whole grid by `0.37 → 0.73 → 1.31 mm` clears the vast majority.
- **trimesh fallback** — after 3 Pixyz attempts a mesh is "poisoned": exported to GLB, sliced by `trimesh` in a timeout-guarded child process, and re-imported. There is no hang mode left.
- **Checkpoint + resume** — every finished mesh is saved to a `.pxz`; a `dice_done.txt` lets a restart skip what's done. Crashes, OOM self-stops, and even Windows reboots resume on the same path.
- **Never-kill-during-save** — the watchdog refuses to kill Pixyz while a `save`/`export` is in flight, and keeps a `.bak` checkpoint.
- **Bounded termination** — per-mesh attempt cap, global restart cap, and stall detection guarantee the campaign always ends (done / fallback-done / reported-skipped), never an infinite wait.
- **Transform-mounted parts** — parts mounted with a rotation/scale would make `sawWithAABB` cut a skewed box; the cutter detects a non-identity world matrix and bakes it into the working copy's vertices before cutting.

## Requirements

- **Pixyz Studio 2020.2** (Windows). Other 20xx versions may work but the API was checked against 2020.2.
- **Windows PowerShell 5.1+** (the watchdog).
- **Python 3** with `trimesh`, `shapely`, `numpy` (only needed for the `trimesh` fallback and offline verification):
  ```
  pip install trimesh shapely numpy
  ```

## Setup

1. **Pick a BASE folder**, e.g. `C:\pixyz_dice`. Copy the contents of `scripts/` into it (the `.py` and `.ps1` files must live together in BASE).

2. **Point every component at that BASE folder** — they share state through it, so the paths must match exactly:
   | File | Setting |
   |---|---|
   | `dice_split.py` | `BASE_DIR` |
   | `trimesh_dice.py` | `BASE` |
   | `dice_verify.py` | `BASE` |
   | `plugin/.../dice_autoresume.py` | `_BASE` |
   | `dice_watchdog.ps1` | `$BASE`, plus `$EXE` (Pixyz exe) and `$PYTHON` (see note) |

   > **`$PYTHON` note:** on Windows, a bare `python` is often a Microsoft Store *alias* that won't run. If `(Get-Command python).Source` points to `WindowsApps`, set `$PYTHON` to a real interpreter, e.g. `C:\Python312\python.exe`.

3. **Install the plugin.** Copy `plugin/DiceAutoResume/` into your Pixyz plugins folder. The per-user folder works without admin rights:
   ```
   %APPDATA%\PiXYZStudio\plugins\DiceAutoResume\
   ```
   (or the system folder `C:\Program Files\PiXYZStudio\plugins\` with admin rights). Edit `_BASE` inside `scripts/dice_autoresume.py` to your BASE folder. Restart Pixyz once; a line should appear in `<BASE>\autoresume_probe.log` confirming the plugin loaded.

4. **Set your cell size** in `dice_split.py` (`SIZE_X/Y/Z`, in mm) — and the same values in `dice_verify.py`.

## Usage

Open your model in Pixyz and **Save it as `<BASE>\dice_progress.pxz`** (this is the checkpoint the system reloads). Then just start the watchdog:

```powershell
powershell -ExecutionPolicy Bypass -File C:\pixyz_dice\dice_watchdog.ps1
```

It creates the autorun marker, launches Pixyz, and the plugin takes over: load → cut → checkpoint, with the watchdog recovering any hang/crash automatically. When everything is done it beeps and exits, leaving the result in `dice_progress.pxz`.

**Manual (no watchdog):** open `dice_split.py` in the Pixyz Script Editor and run it. With a selection it cuts the selection; with none it cuts every part in the scene. (Manual mode has no hang recovery — that only happens through the watchdog.)

**Starting a new model:** clear the state files (`dice_done.txt`, `dice_state.json`, etc.) and the `fallback/` folder, save the new model as `dice_progress.pxz`, and run the watchdog. See comments at the top of `dice_split.py`.

## Verifying accuracy

Run `dice_verify.py` inside Pixyz (or via the autorun marker). It writes `dice_verify_report.txt` listing, per mesh, the max/avg distance each cell's AABB exceeds its grid slot. Clean planar cuts read **0.0–0.3 mm**.

## Limitations & honest notes

- **Thin shells don't become solid cubes.** Car-body panels etc. are *hollow* surface meshes. Grid-cutting them yields **open shell fragments**, not filled cubes — in wireframe the inner/outer skins' cut edges overlap and look busy. The cuts are plane-accurate (verified ~0.3 mm); they just won't *look* like solid 깍두기. If you want closed cells you'd need to cap the cut faces or solidify the shell first (not implemented here).
- **`explodeVoxel` (dice_voxel.py)** may voxel-approximate a mesh instead of truly cutting it, depending on the build — always test on one small part first.
- **Encoding gotcha (Windows).** PowerShell ↔ Python file exchange is BOM-sensitive: Python reads the shared JSON/text files as `utf-8-sig`, and the watchdog writes them as BOM-less UTF-8. The `.ps1` itself is saved **with** a BOM so PowerShell 5.1 parses its Korean comments correctly. Keep these conventions if you edit.
- Code comments are in **Korean**.
- This was built and tested for one workflow (Pixyz → Unity) on Studio 2020.2. It's shared as-is in case it's useful; it is not an official Pixyz product.

## License

MIT — see [LICENSE](LICENSE).
