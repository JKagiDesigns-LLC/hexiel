#!/usr/bin/env python3
"""Calibrate image op=design's DeepInfra routing table (hexiel/imagedesign.py ROUTES) against real output.

For each kind (a text logo for a made-up brand "Lumo", a product hero photo, a flat illustration) it renders the same
prompt on 2-3 candidate DeepInfra models, has a vision model (DeepInfra Qwen3-VL) score every image with the design
rubric, and writes per kind: a labelled comparison sheet (<out>/<kind>-sheet.png) plus <out>/results.json with every
score and cost. A running cost tally stops it before --budget would be passed. At the end it prints what to change in
ROUTES (or the [image_routes.deepinfra] lines for config.toml).

    .venv/bin/python scripts/image_calibrate.py --budget 3            # live: spends at most $3 on DeepInfra
    .venv/bin/python scripts/image_calibrate.py --budget 3 --dry-run  # no network at all: placeholders, fake scores

Needs DEEPINFRA_API_KEY (env or `hexiel auth set DEEPINFRA_API_KEY`) for a live run."""

from __future__ import annotations

import argparse
import io
import json
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx  # noqa: E402

from hexiel import imagedesign as idz  # noqa: E402
from hexiel import imagegen as ig  # noqa: E402

BRIEFS = {
    "logo": 'a logo for a photo gallery app called "Lumo"',
    "photo": "product hero photo of a matte black insulated water bottle on a slate surface, soft morning light, "
             "for a shop landing page",
    "illustration": "flat illustration of a person reading a book under a big tree, for a blog header",
}
PROVIDER = "deepinfra"


class FakeBrain(idz.Brain):
    """--dry-run: deterministic scores, no model."""
    used, spent = "dry-run judge", 0.0

    def __init__(self, seed: int = 7):
        self.rng = random.Random(seed)

    def text(self, system, user, max_tokens=900):
        return ""

    def see(self, system, user, images, max_tokens=1200):
        rows = [{"id": i + 1, **{k: self.rng.randint(4, 10) for k in idz.RUBRIC}, "critique": "placeholder (dry run)"}
                for i in range(len(images))]
        return json.dumps({"candidates": rows})


def placeholder(label: str, size=(768, 768), hue: int = 0) -> bytes:
    from PIL import Image, ImageDraw
    from hexiel import imagetools as it
    img = Image.new("RGB", size, ((60 + hue * 50) % 255, (120 + hue * 30) % 255, 170))
    d = ImageDraw.Draw(img)
    d.ellipse([size[0] // 4, size[1] // 4, size[0] * 3 // 4, size[1] * 3 // 4], fill=(245, 245, 240))
    d.text((24, 24), label, font=it._font(30), fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def refuse(request):                                    # --dry-run: any request at all is a bug
    raise AssertionError(f"dry run made a network request: {request.url}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--budget", type=float, required=True, help="hard cap in US dollars for the whole run")
    ap.add_argument("--out", default="image-calibration", help="folder for sheets and results.json")
    ap.add_argument("--per-model", type=int, default=2, help="images per model per kind (default 2)")
    ap.add_argument("--kinds", default=",".join(BRIEFS), help="comma list of: " + ", ".join(BRIEFS))
    ap.add_argument("--dry-run", action="store_true", help="no network: placeholder images and fake scores")
    a = ap.parse_args(argv)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    kinds = [k.strip() for k in a.kinds.split(",") if k.strip() in BRIEFS]
    if a.dry_run:
        ig.TRANSPORT = httpx.MockTransport(refuse)
        brain: idz.Brain = FakeBrain()
    else:
        if not ig._key(PROVIDER)[1]:
            print("DEEPINFRA_API_KEY is not set (env or `hexiel auth set DEEPINFRA_API_KEY`)", file=sys.stderr)
            return 2
        brain = idz.DeepInfraBrain()
    spent, results, advice = 0.0, {}, []
    estimate = sum(idz.price(m, PROVIDER) * a.per_model for k in kinds for m in idz.ROUTES[PROVIDER][k][:3]) \
        + idz.JUDGE_COST * len(kinds)
    print(f"plan: {len(kinds)} kind(s) × up to 3 models × {a.per_model} image(s) — a full live run costs about "
          f"${estimate:.2f}" + ("" if estimate <= a.budget else f" (over the budget: it stops at ${a.budget:.2f})"))
    print(f"{'DRY RUN — ' if a.dry_run else ''}budget ${a.budget:.2f}, {a.per_model} image(s) per model, "
          f"judge {idz.DI_CHAT_MODEL}")
    for kind in kinds:
        models = idz.ROUTES[PROVIDER][kind][:3]
        p = idz.plan({"prompt": BRIEFS[kind], "kind": kind, "provider": PROVIDER, "n": a.per_model}, None) \
            if not a.dry_run else {"brief": BRIEFS[kind], "kind": kind, "text": idz.detect_text(BRIEFS[kind]),
                                   "aspect": idz.detect_aspect(BRIEFS[kind], kind), "raw": False}
        written = idz.write_prompts({**p, "raw": False}, None)        # the same recipe prompt for every model: fair
        prompt = written["prompts"][0]
        want = idz._size(p["aspect"], None, None)
        cands, per_model = [], {}
        print(f"\n== {kind}: {BRIEFS[kind]}\n   aspect {p['aspect']}, prompt: {prompt[:140]}…")
        for mi, model in enumerate(models):
            cost = idz.price(model, PROVIDER)
            per_model[model] = {"price": cost, "images": [], "spent": 0.0}
            for j in range(a.per_model):
                if spent + cost + idz.JUDGE_COST > a.budget:
                    print(f"   stop: {model} #{j + 1} would pass the budget (${spent:.3f} spent)")
                    break
                began = time.monotonic()
                try:
                    if a.dry_run:
                        data = placeholder(f"{model.split('/')[-1]} #{j + 1}", hue=mi)
                    else:
                        data = idz.render(PROVIDER, model, prompt, "", want, None)[0]
                except (ig.GenError, IndexError) as exc:
                    print(f"   {model} #{j + 1}: failed — {str(exc)[:160]}")
                    per_model[model]["images"].append({"error": str(exc)[:300]})
                    continue
                spent += 0.0 if a.dry_run else cost
                per_model[model]["spent"] += 0.0 if a.dry_run else cost
                path = out / f"{kind}-{model.replace('/', '_')}-{j + 1}.png"
                path.write_bytes(data)
                c = {"index": len(cands) + 1, "data": data, "prompt": prompt, "model": model, "path": str(path),
                     "label": model.split("/")[-1], "seconds": round(time.monotonic() - began, 1)}
                cands.append(c)
                print(f"   {model} #{j + 1}: {path.name} ({c['seconds']}s) — running total ${spent:.3f}")
        judged = ""
        if len(cands) >= 2 and spent + idz.JUDGE_COST <= a.budget:
            before = brain.spent
            judged = idz.judge({"brief": BRIEFS[kind], "kind": kind}, cands, brain, p["text"])
            spent += brain.spent - before
        winner = max((c for c in cands if c.get("score") is not None), key=lambda c: c["score"], default=None)
        idz.contact_sheet(cands, f"{kind} · {BRIEFS[kind]}", out / f"{kind}-sheet.png",
                          winner["index"] if winner else None)
        for c in cands:
            per_model[c["model"]]["images"].append({k: c.get(k) for k in ("path", "score", "scores", "critique",
                                                                          "seconds")})
        means = {}
        for model, row in per_model.items():
            scores = [im["score"] for im in row["images"] if im.get("score") is not None]
            row["mean_score"] = round(sum(scores) / len(scores), 2) if scores else None
            if scores:
                means[model] = row["mean_score"]
        results[kind] = {"brief": BRIEFS[kind], "prompt": prompt, "judge": judged, "models": per_model,
                         "sheet": str(out / f"{kind}-sheet.png")}
        if means:
            # value: score first; a model within 0.3 of the best but cheaper wins
            top = max(means.values())
            close = [m for m, s in means.items() if s >= top - 0.3]
            pick = min(close, key=lambda m: idz.price(m, PROVIDER))
            current = idz.ROUTES[PROVIDER][kind][0]
            ranked = sorted(means, key=lambda m: -means[m])
            line = (f"{kind}: " + ", ".join(f"{m} {means[m]:.1f}" for m in ranked))
            if pick != current:
                advice.append(f"{line}\n  → change ROUTES['deepinfra']['{kind}'] to start with \"{pick}\" "
                              f"(config: [image_routes.deepinfra] {kind} = \"{pick}\")")
            else:
                advice.append(f"{line}\n  → keep \"{current}\"")
        if spent >= a.budget - idz.JUDGE_COST:
            print("budget reached — stopping")
            break
    report = {"dry_run": a.dry_run, "budget": a.budget, "spent": round(spent, 4), "judge_model": idz.DI_CHAT_MODEL,
              "rubric": idz.RUBRIC, "kinds": results}
    (out / "results.json").write_text(json.dumps(report, indent=1))
    print(f"\nspent ${spent:.3f} of ${a.budget:.2f} · sheets and results.json in {out}")
    print("\nrouting advice" + (" (dry run: placeholder scores, ignore)" if a.dry_run else "") + ":")
    for line in advice or ["(nothing judged)"]:
        print("  " + line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
