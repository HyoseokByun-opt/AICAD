"""Drawing-to-model benchmark: give drawings to a model, build what it
writes and score the solid against the reference solid.

    python tools/bench_drawings.py run specialist --gguf G.gguf --mmproj M.gguf [--engine cpu|cuda|vulkan]
    python tools/bench_drawings.py run aicad          the program's own pipeline, model from the settings
    python tools/bench_drawings.py score <run folder> score (again) a finished or interrupted run

Drawings (one of):
    --data <folder> --set <name> [--n 20]
        a test set in the layout of the public orthographic-drawing set:
        <set>.jsonl (image, prompt), test100_images_*/, test100_gt_steps_*/
    --examples
        the program's single-part drawing examples (reference: reference.py)

"specialist" is a model trained to answer one drawing image with CadQuery
code in a single reply (no reading stage, no repair). The image is reduced
to the pixel budget it was trained with (--max-pixels, default 50176 =
224 x 224) and the prompt is the one of the test set.

Scores per drawing:
    iou       both solids moved to their centre of mass, turned onto their
              principal axes of inertia and scaled to the same radius of
              gyration; best of four axis sign choices; boolean volumes.
              Size does not count (the published evaluation of these sets).
    iou_abs   the same without scaling: the real dimensions count.
    size_err  largest relative error of the sorted bounding-box extents.
    vol_err   relative volume error.
Averages are given over valid results (as published) and with failures
counted as zero. Everything goes to workspace/bench/<runner>_<set>_<time>/.
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import io
import json
import math
import multiprocessing as mp
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))

SETS = {  # test set -> (image folder, reference folder)
    "f360rec_test_data_subset100_mdim": ("test100_images_f360_mdim", "test100_gt_steps_f360"),
    "f360rec_test_data_subset100": ("test100_images_f360", "test100_gt_steps_f360"),
    "deepcad_test_data_subset100": ("test100_images_deepcad", "test100_gt_steps_deepcad"),
}
PROMPT = "Generate the CADQuery code needed to create the CAD for the provided image. Just the code, no other words."


# ------------------------------------------------------------------ drawings
def items_from_set(data: Path, name: str, n: int) -> list[dict]:
    img_dir, gt_dir = SETS[name]
    out = []
    for line in (data / f"{name}.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        out.append({"id": str(r["question_id"]), "image": str(data / img_dir / r["image"]),
                    "gt": str(data / gt_dir / (r.get("step") or Path(r["image"]).stem + ".step")),
                    "prompt": r["text"]})
    return out[:n] if n else out


def items_from_examples(run: Path) -> list[dict]:
    from aicad import paths
    from aicad.cadexec import worker
    from aicad.ingest import ingest
    out = []
    for e in json.loads((paths.EXAMPLES_DIR / "examples.json").read_text(encoding="utf-8")):
        if e.get("mode") == "assembly" or not e.get("drawing"):
            continue
        src = paths.EXAMPLES_DIR / e["drawing"]
        gdir = run / "_reference" / e["id"]
        if not (gdir / "model.step").exists():
            code = (paths.EXAMPLES_DIR / e["reference"]).read_text(encoding="utf-8")
            r = worker().build(code, str(gdir), timeout=300)
            if not r.get("ok"):
                print(f"reference of {e['id']} does not build: {r.get('error')}")
                continue
        pages = ingest(src, run / "_pages" / e["id"], src.stem[:40])   # PDF/DXF -> page image
        out.append({"id": e["id"], "drawing": str(src), "image": str(run / "_pages" / e["id"] / pages[0]["file"]),
                    "gt": str(gdir / "model.step"), "prompt": PROMPT})
    return out


# ---------------------------------------------------------------- specialist
def smart_resize(h: int, w: int, factor=32, min_pixels=784, max_pixels=50176):
    """The size the vision model's own preprocessing gives (multiples of
    patch x merge, pixel count within the budget)."""
    hb, wb = max(factor, round(h / factor) * factor), max(factor, round(w / factor) * factor)
    if hb * wb > max_pixels:
        beta = math.sqrt(h * w / max_pixels)
        hb, wb = max(factor, math.floor(h / beta / factor) * factor), max(factor, math.floor(w / beta / factor) * factor)
    elif hb * wb < min_pixels:
        beta = math.sqrt(min_pixels / (h * w))
        hb, wb = math.ceil(h * beta / factor) * factor, math.ceil(w * beta / factor) * factor
    return hb, wb


def image_url(path: str, max_pixels: int) -> tuple[str, tuple[int, int]]:
    from PIL import Image
    im = Image.open(path).convert("RGB")
    h, w = smart_resize(im.height, im.width, max_pixels=max_pixels)
    im = im.resize((w, h), Image.BICUBIC)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode(), (w, h)


class Server:
    def __init__(self, a):
        from aicad.paths import ENGINE_DIR
        exe = ENGINE_DIR / a.engine / "llama-server.exe"
        self.url = f"http://127.0.0.1:{a.port}"
        tokens = a.max_pixels // 1024           # 16 px patches merged 2 x 2
        cmd = [str(exe), "-m", a.gguf, "--mmproj", a.mmproj, "--host", "127.0.0.1", "--port", str(a.port),
               "-c", str(a.ctx), "--jinja", "-np", "1", "--no-webui", "-fa", "auto",
               "--image-max-tokens", str(tokens)]
        if a.engine != "cpu":
            cmd += ["-ngl", "999"]
        self.log = open(a.run / "server.log", "w", encoding="utf-8")
        self.p = subprocess.Popen(cmd, stdout=self.log, stderr=subprocess.STDOUT)
        t0 = time.time()
        while time.time() - t0 < 600:
            if self.p.poll() is not None:
                raise RuntimeError(f"llama-server stopped; see {a.run / 'server.log'}")
            try:
                with urllib.request.urlopen(self.url + "/health", timeout=5) as r:
                    if json.load(r).get("status") == "ok":
                        return
            except Exception:  # noqa: BLE001 - still loading
                pass
            time.sleep(2)
        raise RuntimeError("llama-server did not become ready")

    def ask(self, url: str, prompt: str, max_tokens: int) -> dict:
        from aicad.llm import _looping
        body = {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": url}},
                                                           {"type": "text", "text": prompt}]}],
                "temperature": 0.0, "max_tokens": max_tokens, "stream": True,
                "stream_options": {"include_usage": True}, "timings_per_token": False}
        req = urllib.request.Request(self.url + "/v1/chat/completions", json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        text, finish, timings, n = [], None, {}, 0
        with urllib.request.urlopen(req, timeout=3600) as r:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                ev = json.loads(line[6:])
                timings = ev.get("timings") or timings
                for c in ev.get("choices") or []:
                    d = (c.get("delta") or {}).get("content")
                    if d:
                        text.append(d)
                        n += 1
                    finish = c.get("finish_reason") or finish
                if n % 40 == 0 and n and _looping("".join(text)[-4000:]):
                    finish = "repetition"
                    break
        return {"text": "".join(text), "finish": finish, "timings": timings}

    def close(self):
        self.p.terminate()
        try:
            self.p.wait(30)
        except subprocess.TimeoutExpired:
            self.p.kill()
        self.log.close()


def code_of(answer: str) -> str:
    m = re.findall(r"```(?:python|py)?\s*\n(.*?)```", answer, re.S)
    code = max(m, key=len) if m else answer
    if re.search(r"^solid\s*=", code, re.M) and not re.search(r"^result\s*=", code, re.M):
        code += "\nresult = solid\n"
    return code


def run_specialist(a, items):
    from aicad.cadexec import worker
    srv = Server(a)
    try:
        for it in items:
            d = a.run / it["id"]
            if (d / "row.json").exists():
                continue
            d.mkdir(parents=True, exist_ok=True)
            url, size = image_url(it["image"], a.max_pixels)
            t0 = time.time()
            r = srv.ask(url, it["prompt"], a.max_tokens)
            secs = time.time() - t0
            (d / "answer.txt").write_text(r["text"], encoding="utf-8")
            code = code_of(r["text"])
            (d / "model.py").write_text(code, encoding="utf-8")
            b = worker().build(code, str(d / "build"), timeout=180)
            if b.get("ok"):
                shutil.copyfile(d / "build" / "model.step", d / "model.step")
            t = r["timings"]
            row = {"id": it["id"], "ok": bool(b.get("ok")), "error": (b.get("error") or "")[:300],
                   "seconds": round(secs, 1), "image_px": size, "finish": r["finish"],
                   "tokens": t.get("predicted_n"), "tok_s": round(t.get("predicted_per_second") or 0, 2)}
            (d / "row.json").write_text(json.dumps(row), encoding="utf-8")
            print(f"{it['id']:28s} {'ok ' if row['ok'] else 'NO '} {secs:6.0f} s  {row['tokens']} tokens  "
                  f"{row['finish']}  {row['error'][:70]}", flush=True)
    finally:
        srv.close()


# --------------------------------------------------------------- the program
class Job:
    def __init__(self, log):
        import threading
        self.stop, self.result, self.t0, self._log = threading.Event(), {}, time.time(), log

    def log(self, msg, level="info"):
        if level != "debug":
            self._log.write(f"[{time.time() - self.t0:7.1f}] {msg}\n")
            self._log.flush()

    def set(self, stage=None, progress=None):
        if stage:
            self.log(stage)

    def token(self, kind, text):
        pass

    def stream_mark(self, title):
        pass

    def check(self):
        pass


def run_aicad(a, items):
    from aicad import llm, pipeline
    from aicad.ingest import ingest
    from aicad.project import Project
    eng = llm.engine()
    try:
        for it in items:
            d = a.run / it["id"]
            if (d / "row.json").exists():
                continue
            d.mkdir(parents=True, exist_ok=True)
            src = Path(it.get("drawing") or it["image"])
            p = Project.create("bench " + it["id"])
            dst = p.dir / "input" / src.name
            shutil.copyfile(src, dst)
            p.add_pages(dst.name, ingest(dst, p.dir / "input", dst.stem[:40]))
            t0, err = time.time(), ""
            with open(d / "job.log", "w", encoding="utf-8") as log:
                try:
                    pipeline.job_generate(Job(log), p.id, "drawing", "")
                except Exception as x:  # noqa: BLE001
                    err = str(x)
            secs = time.time() - t0
            p = Project(p.id)
            v = p.version()
            ok = bool(v and v.get("ok"))
            if ok:
                vd = p.version_dir(v["id"])
                shutil.copyfile(vd / "model.step", d / "model.step")
                shutil.copyfile(vd / "model.py", d / "model.py")
            row = {"id": it["id"], "ok": ok, "error": err[:300], "seconds": round(secs, 1),
                   "builds": len(p.data.get("versions", [])), "model": (eng.status().get("model") or {}).get("id")}
            (d / "row.json").write_text(json.dumps(row), encoding="utf-8")
            if not a.keep_projects:
                p.delete()
            print(f"{it['id']:28s} {'ok ' if ok else 'NO '} {secs:6.0f} s  {row['builds']} builds  {err[:70]}",
                  flush=True)
    finally:
        eng.stop()


# ------------------------------------------------------------------- scoring
def _solid(path):
    import cadquery as cq
    wp = cq.importers.importStep(str(path))
    sol = [s for v in wp.vals() for s in v.Solids()]
    if not sol:
        raise ValueError("no solid")
    return sol[0] if len(sol) == 1 else cq.Compound.makeCompound(sol)


def _frame(shape):
    import cadquery as cq
    import numpy as np
    c = cq.Shape.centerOfMass(shape)
    vol = cq.Shape.computeMass(shape)
    w, v = np.linalg.eigh(np.array(cq.Shape.matrixOfInertia(shape)))
    return c, vol, math.sqrt(abs(w).sum() / vol) if vol > 0 else 0.0, v


def _best_iou(src, tgt, scale: bool):
    """Best IoU over the four sign choices of the principal axes."""
    import cadquery as cq
    import numpy as np
    cs, vs, ss, Vs = _frame(src)
    ct, vt, st, Vt = _frame(tgt)
    if vs <= 0 or vt <= 0:
        return 0.0
    a = src.translate(-cs)
    b = tgt.translate(-ct)
    if scale:
        a, b = a.scale(1 / ss), b.scale(1 / st)
    best = 0.0
    for sg in ((1, 1, 1), (1, -1, -1), (-1, 1, -1), (-1, -1, 1)):
        T = np.eye(4)
        T[:3, :3] = Vt @ (np.array(sg)[None, :] * Vs).T
        try:
            r = a.transformGeometry(cq.Matrix(T.tolist()))
            iou = r.intersect(b).Volume() / r.fuse(b).Volume()
        except Exception:  # noqa: BLE001 - boolean failure counts as no overlap
            iou = 0.0
        best = max(best, min(iou, 1.0))
    return best


def _score_one(gen, gt, q):
    try:
        g, t = _solid(gen), _solid(gt)
        bg, bt = g.BoundingBox(), t.BoundingBox()
        eg = sorted([bg.xlen, bg.ylen, bg.zlen])
        et = sorted([bt.xlen, bt.ylen, bt.zlen])
        q.put({"iou": round(_best_iou(g, t, True), 4), "iou_abs": round(_best_iou(g, t, False), 4),
               "size_err": round(max(abs(x / y - 1) for x, y in zip(eg, et) if y > 0), 4),
               "vol_err": round(g.Volume() / t.Volume() - 1, 4)})
    except Exception as e:  # noqa: BLE001
        q.put({"score_error": str(e)[:200]})


def score(run: Path, timeout=180):
    items = json.loads((run / "items.json").read_text(encoding="utf-8"))
    rows = []
    for it in items:
        f = run / it["id"] / "row.json"
        if not f.exists():
            continue
        row = json.loads(f.read_text(encoding="utf-8"))
        for k in ("iou", "iou_abs", "size_err", "vol_err", "score_error"):
            row.pop(k, None)
        if row["ok"]:
            q = mp.Queue()
            p = mp.Process(target=_score_one, args=(str(run / it["id"] / "model.step"), it["gt"], q))
            p.start()
            p.join(timeout)
            if p.is_alive():
                p.terminate()
                row["score_error"] = "scoring timed out"
            else:
                row.update(q.get() if not q.empty() else {"score_error": "scoring failed"})
        f.write_text(json.dumps(row), encoding="utf-8")
        rows.append(row)
    summarize(run, rows)


def summarize(run: Path, rows):
    import statistics as st
    n = len(rows)
    valid = [r for r in rows if r["ok"] and "iou" in r]

    def mean(k, rs, zero=False):
        xs = [r.get(k, 0.0) if r in valid else 0.0 for r in rows] if zero else [r[k] for r in rs]
        return round(sum(xs) / len(xs), 4) if xs else None

    s = {"drawings": n, "valid": len(valid), "valid_rate": round(len(valid) / n, 3) if n else None,
         "iou_valid": mean("iou", valid), "iou_all": mean("iou", valid, True),
         "iou_abs_valid": mean("iou_abs", valid), "iou_abs_all": mean("iou_abs", valid, True),
         "size_err_median": round(st.median([r["size_err"] for r in valid]), 4) if valid else None,
         "size_within_5pct": sum(1 for r in valid if r["size_err"] <= 0.05),
         "seconds_mean": round(sum(r["seconds"] for r in rows) / n, 1) if n else None}
    (run / "summary.json").write_text(json.dumps({"summary": s, "rows": rows}, indent=1), encoding="utf-8")
    print(f"\n{'drawing':28s} ok   iou  iou_abs  size_err  time")
    for r in rows:
        if "iou" in r:
            print(f"{r['id']:28s} yes {r['iou']:5.2f}  {r['iou_abs']:5.2f}   {r['size_err'] * 100:6.1f} %  {r['seconds']:5.0f} s")
        else:
            print(f"{r['id']:28s} NO  {(r.get('score_error') or r.get('error') or r.get('finish') or '')[:60]}")
    print("\n" + json.dumps(s, indent=1))


# ---------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("runner", choices=["specialist", "aicad"])
    r.add_argument("--data", type=Path)
    r.add_argument("--set", default="f360rec_test_data_subset100_mdim", choices=sorted(SETS))
    r.add_argument("--n", type=int, default=20)
    r.add_argument("--examples", action="store_true")
    r.add_argument("--gguf")
    r.add_argument("--mmproj")
    r.add_argument("--engine", default="cpu", choices=["cpu", "cuda", "vulkan"])
    r.add_argument("--port", type=int, default=8131)
    r.add_argument("--ctx", type=int, default=12288)
    r.add_argument("--max-pixels", type=int, default=50176)
    r.add_argument("--max-tokens", type=int, default=8192)
    r.add_argument("--keep-projects", action="store_true")
    r.add_argument("--resume", type=Path, help="continue an interrupted run folder")
    s = sub.add_parser("score")
    s.add_argument("run", type=Path)
    a = ap.parse_args()
    if a.cmd == "score":
        return score(a.run)

    from aicad import paths
    if a.resume:
        a.run = a.resume
        items = json.loads((a.run / "items.json").read_text(encoding="utf-8"))
    else:
        tag = "examples" if a.examples else a.set
        a.run = paths.workspace() / "bench" / f"{a.runner}_{tag}_{dt.datetime.now():%Y%m%d_%H%M}"
        a.run.mkdir(parents=True)
        if a.examples:
            items = items_from_examples(a.run)
        elif a.data:
            items = items_from_set(a.data, a.set, a.n)
        else:
            ap.error("give --data <folder> or --examples")
        (a.run / "items.json").write_text(json.dumps(items, indent=1), encoding="utf-8")
    if a.runner == "specialist":
        if not (a.gguf and a.mmproj):
            ap.error("the specialist runner needs --gguf and --mmproj")
        (a.run / "settings.json").write_text(json.dumps({k: str(v) for k, v in vars(a).items()}, indent=1))
        run_specialist(a, items)
    else:
        run_aicad(a, items)
    score(a.run)


if __name__ == "__main__":
    main()
