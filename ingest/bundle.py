"""Empaqueta los datos para la página de Claude (artefacto).

Lee la salida de run.py (catalog.json, snapshot.json, fund.json, series/*.json) y escribe:
  <out>/index.html            interfaz (copiada de artifact/index.html)
  <out>/data/catalog.json, snapshot.json, fund.json
  <out>/data/index.json       id → paquete
  <out>/data/b/<paquete>.json series agrupadas (m* monitor, p* precios de acciones/ETF, s* fichas)
La historia se resume: diaria el último año, semanal hasta 5 años y mensual antes.

Uso: python -m ingest.bundle --src site/data --ui artifact/index.html --out artifact-out
"""
import argparse
import json
import shutil
from pathlib import Path

import pandas as pd


def compact(d: list[str], v: list) -> tuple[list[str], list]:
    if not d:
        return d, v
    s = pd.Series(v, index=pd.to_datetime(d))
    last = s.index[-1]
    c1, c2 = last - pd.Timedelta(days=400), last - pd.Timedelta(days=5 * 365)
    out_d, out_v, key = [], [], None
    for t, x in s.items():
        if t >= c1:
            k = ("d", t)
        elif t >= c2:
            k = ("w", t.isocalendar().year, t.isocalendar().week)
        else:
            k = ("m", t.year, t.month)
        if k != key:
            out_d.append(t.strftime("%Y-%m-%d")); out_v.append(x); key = k
        else:
            out_d[-1] = t.strftime("%Y-%m-%d"); out_v[-1] = x
    out_v = [None if x is None or pd.isna(x) else float(f"{x:.5g}") for x in out_v]
    return out_d, out_v


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default="site/data")
    ap.add_argument("--ui", default="artifact/index.html")
    ap.add_argument("--out", default="artifact-out")
    a = ap.parse_args(argv)
    src, out = Path(a.src), Path(a.out)
    if out.exists():
        shutil.rmtree(out)
    (out / "data" / "b").mkdir(parents=True)
    shutil.copy(a.ui, out / "index.html")
    for f in ("catalog.json", "snapshot.json", "fund.json"):
        if (src / f).exists():
            shutil.copy(src / f, out / "data" / f)

    cat = json.loads((src / "catalog.json").read_text(encoding="utf-8"))["indicators"]
    ok = {i["id"]: i for i in cat if i.get("status") == "ok"}
    ser = {}
    for sid in ok:
        p = src / "series" / f"{sid}.json"
        if p.exists():
            j = json.loads(p.read_text())
            d, v = compact(j["d"], j["v"])
            ser[sid] = {"d": d, "v": v}

    idx, files = {}, []

    def dump(name, ids):
        obj = {i: ser[i] for i in ids if i in ser}
        if not obj:
            return
        (out / "data" / "b" / f"{name}.json").write_text(json.dumps(obj, separators=(",", ":")))
        files.append(name)
        for i in obj:
            idx[i] = name

    def chunks(ids, name, limit=900_000):
        cur, sz, k = [], 0, 0
        for i in ids:
            if i not in ser:
                continue
            s = len(json.dumps(ser[i]))
            if sz + s > limit and cur:
                dump(f"{name}{k}", cur); k += 1; cur, sz = [], 0
            cur.append(i); sz += s
        dump(f"{name}{k}", cur)

    main_ids = [i for i in ok if not ok[i].get("sub") and not ok[i].get("group")]
    price_ids = [i for i in ok if ok[i].get("group") == i]
    subs = [i for i in ok if ok[i].get("sub")]
    chunks(main_ids, "m")
    chunks(price_ids, "p")
    groups = sorted({ok[i]["group"] for i in subs})
    for g0 in range(0, len(groups), 15):
        gs = set(groups[g0:g0 + 15])
        dump(f"s{g0 // 15}", [i for i in subs if ok[i]["group"] in gs])
    (out / "data" / "index.json").write_text(json.dumps(idx, separators=(",", ":")))
    (out / "files.json").write_text(json.dumps(sorted(str(p.relative_to(out)) for p in out.rglob("*") if p.is_file())))
    print(f"paquetes: {len(files)} · series: {len(ser)}")


if __name__ == "__main__":
    main()
