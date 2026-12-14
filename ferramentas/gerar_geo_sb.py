# -*- coding: utf-8 -*-
"""
Gera site/geo/sb_l1.json: traçado da linha principal (TRACK_ID 1) cortado por SB.

Roda só quando o traçado ou o detalhamento de SBs mudar (não faz parte da atualização diária).
Uso:  python ferramentas/gerar_geo_sb.py CAMINHO_DO_SHAPEFILE.shp

O shapefile (RUMO_Working_TRACK_FEATURE) tem o km gravado em cada vértice (valor M),
então cada SB é recortada exatamente entre KMI e KMF da sua subdivisão.
Saída: coordenadas lat/lon (WGS84) arredondadas a 5 casas, simplificadas a ~TOL_M metros.
"""
import json
import sys
from pathlib import Path

import pandas as pd
import shapefile  # pyshp
from pyproj import CRS, Transformer
from shapely.geometry import LineString, MultiLineString
from shapely.ops import linemerge

RAIZ = Path(__file__).resolve().parent.parent
ARQ_SBS = RAIZ / "dados" / "entrada" / "sbs.csv"
SAIDA = RAIZ / "site" / "geo" / "sb_l1.json"
TRACK_PRINCIPAL = 1
TOL_M = 15  # simplificação em metros

# Mesmo agrupamento do script diário (subdivisões paralelas unidas pelo código dos marcos)
MAPA_COD = {"3053": [30, 53], "4855": [48, 55], "4956": [49, 56], "5492": [54, 92], "70170": [70]}


def cod_marco(cod_sb):
    for k, lista in MAPA_COD.items():
        if cod_sb in lista:
            return k
    return str(cod_sb)


def recortar(partes, ki, kf):
    """partes: lista de [(x, y, m), ...]. Devolve trechos com m entre ki e kf."""
    trechos = []
    for pts in partes:
        atual = []
        for (x1, y1, m1), (x2, y2, m2) in zip(pts[:-1], pts[1:]):
            if m1 is None or m2 is None:
                continue
            lo, hi = min(m1, m2), max(m1, m2)
            a, b = max(lo, ki), min(hi, kf)
            if a > b or hi == lo and not (ki <= lo <= kf):
                if len(atual) > 1:
                    trechos.append(atual)
                atual = []
                continue
            def ponto(m):
                t = 0.0 if m2 == m1 else (m - m1) / (m2 - m1)
                return (x1 + t * (x2 - x1), y1 + t * (y2 - y1))
            p1 = ponto(a if m1 <= m2 else b)
            p2 = ponto(b if m1 <= m2 else a)
            if not atual or atual[-1] != p1:
                if len(atual) > 1:
                    trechos.append(atual)
                atual = [p1]
            atual.append(p2)
        if len(atual) > 1:
            trechos.append(atual)
    return trechos


def main(caminho_shp):
    r = shapefile.Reader(caminho_shp, encoding="utf-8")
    prj = Path(caminho_shp).with_suffix(".prj").read_text()
    para_wgs = Transformer.from_crs(CRS.from_wkt(prj), CRS.from_epsg(4326), always_xy=True)
    campos = [f[0] for f in r.fields[1:]]

    # linhas principais por subdivisão
    por_sub = {}
    for sr in r.iterShapeRecords():
        d = dict(zip(campos, sr.record))
        if int(d["TRACK_ID"]) != TRACK_PRINCIPAL:
            continue
        s = sr.shape
        ms = s.m if hasattr(s, "m") else [None] * len(s.points)
        idx = list(s.parts) + [len(s.points)]
        partes = [[(s.points[i][0], s.points[i][1], ms[i] if ms[i] is not None and ms[i] > -1e30 else None)
                   for i in range(idx[k], idx[k + 1])] for k in range(len(idx) - 1)]
        por_sub.setdefault(str(int(d["RR_SUBDIV_"])), []).extend(partes)

    sb = pd.read_csv(ARQ_SBS, encoding="utf-8")
    sb["COD_SB"] = sb["Subdivisão"].astype(int)
    sb["COD_SUB"] = sb["COD_SB"].map(cod_marco)
    sb["KI"] = sb[["KMI", "KMF"]].min(axis=1)
    sb["KF"] = sb[["KMI", "KMF"]].max(axis=1)
    sb["SB"] = sb["SB"].astype(str).str.strip()
    u = sb.groupby(["COD_SUB", "SB"], as_index=False).agg(
        KI=("KI", "min"), KF=("KF", "max"), G=("Gerência", "first"), NOME=("Nome Subdivisão", "first"), ORDEM=("Ordem SB", "first"))

    feats, sem_linha = [], []
    for row in u.itertuples(index=False):
        trechos = recortar(por_sub.get(row.COD_SUB, []), row.KI, row.KF)
        if trechos:
            junto = linemerge(MultiLineString(trechos))
            trechos = [list(junto.coords)] if junto.geom_type == "LineString" else [list(l.coords) for l in junto.geoms]
        linhas = []
        for t in trechos:
            ls = LineString(t).simplify(TOL_M)
            xs, ys = ls.xy
            lon, lat = para_wgs.transform(list(xs), list(ys))
            linhas.append([[round(a, 5), round(b, 5)] for a, b in zip(lon, lat)])
        if not linhas:
            sem_linha.append(f"{row.COD_SUB}|{row.SB}")
            continue
        feats.append({
            "type": "Feature",
            "properties": {"k": f"{row.COD_SUB}|{row.SB}", "sb": row.SB, "cod": row.COD_SUB,
                           "g": str(row.G).upper(), "sub": row.NOME, "ki": round(row.KI, 3), "kf": round(row.KF, 3),
                           "o": int(row.ORDEM)},
            "geometry": {"type": "MultiLineString", "coordinates": linhas},
        })

    # Formato compacto: coordenadas em inteiros (grau x 1e5) com diferença para o ponto anterior.
    # O site reconstrói o GeoJSON ao carregar.
    # Escala 1e4 (~11 m), abaixo da simplificação de TOL_M. Nomes de subdivisão ficam numa tabela à parte.
    ESCALA = 10000
    nomes = {}
    compacto = []
    for f in feats:
        linhas = []
        for line in f["geometry"]["coordinates"]:
            plano, px, py = [], 0, 0
            for lon, lat in line:
                x, y = round(lon * ESCALA), round(lat * ESCALA)
                if plano and x == px and y == py:
                    continue
                plano += [x - px, y - py]
                px, py = x, y
            if len(plano) >= 4:
                linhas.append(plano)
        p = dict(f["properties"])
        nomes[p["cod"]] = p.pop("sub")
        p.pop("o", None)
        compacto.append({**p, "c": linhas})
    SAIDA.parent.mkdir(parents=True, exist_ok=True)
    with open(SAIDA, "w", encoding="utf-8") as f:
        json.dump({"escala": ESCALA, "nomes": nomes, "sb": compacto}, f, ensure_ascii=False, separators=(",", ":"))
    print(f"{len(feats)} SBs com traçado -> {SAIDA} ({SAIDA.stat().st_size / 1024:.0f} KB)")
    if sem_linha:
        print("SBs sem traçado da linha principal:", ", ".join(sem_linha))


if __name__ == "__main__":
    main(sys.argv[1])
