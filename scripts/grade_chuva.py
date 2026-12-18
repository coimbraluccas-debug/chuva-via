# -*- coding: utf-8 -*-
"""
Grade de chuva em volta da ferrovia, para a mancha colorida do mapa do site.

- Pontos a cada PASSO_GRAUS graus, só os que ficam a até RAIO_KM do traçado (site/geo/sb_l1.json).
- A cada execução busca na previsão do Open-Meteo os últimos DIAS_PASSADOS dias + DIAS_PREVISAO dias
  (vários pontos por consulta) e substitui esses dias na base da grade.
- Histórico mais antigo: busca no arquivo histórico um bloco de DIAS_RETRO dias por execução,
  para trás, até DATA_INICIO. Assim o custo por dia fica baixo e a base completa em algumas semanas.
- Base guardada em site/dados/grade_diaria.csv.gz (baixada do site na execução seguinte).
- Saída para o site: site/dados/grade_chuva.json.

Se a API falhar, mantém a base anterior: a grade nunca interrompe a atualização principal.
"""

import io
import json
import math
import os
import time
from pathlib import Path

import numpy as np
import pandas as pd
import requests

PASSO_GRAUS = 0.25        # ~27 km entre pontos
RAIO_KM = 80              # pontos a até 80 km do traçado
DIAS_PASSADOS = 31        # dias recentes refeitos a cada execução (previsão com dias passados)
DIAS_PREVISAO = 16
DIAS_RETRO = 30           # histórico antigo buscado por execução
PONTOS_POR_CONSULTA = 100
PAUSA_ENTRE_CONSULTAS = 65  # segundos: respeita o limite por minuto do plano gratuito
TENTATIVAS = 4

NOME_BASE_GRADE = "grade_diaria.csv.gz"
NOME_GRADE_SITE = "grade_chuva.json"


def pontos_grade(arq_geo):
    """Pontos da grade (lat, lon) a até RAIO_KM do traçado, com índice (i, j) na grade regular."""
    g = json.load(open(arq_geo, encoding="utf-8"))
    e = g["escala"]
    xy = []
    for s in g["sb"]:
        for c in s["c"]:
            x = y = 0
            for k in range(0, len(c), 2):
                x += c[k]
                y += c[k + 1]
                xy.append((x / e, y / e))
    P = np.array(xy)
    lon0 = math.floor((P[:, 0].min() - 0.75) / PASSO_GRAUS) * PASSO_GRAUS
    lat0 = math.floor((P[:, 1].min() - 0.75) / PASSO_GRAUS) * PASSO_GRAUS
    nlon = int(math.ceil((P[:, 0].max() + 0.75 - lon0) / PASSO_GRAUS)) + 1
    nlat = int(math.ceil((P[:, 1].max() + 0.75 - lat0) / PASSO_GRAUS)) + 1
    pts = []
    for i in range(nlat):
        la = lat0 + i * PASSO_GRAUS
        for j in range(nlon):
            lo = lon0 + j * PASSO_GRAUS
            dx = (P[:, 0] - lo) * 111.32 * math.cos(math.radians(la))
            dy = (P[:, 1] - la) * 110.57
            if (dx * dx + dy * dy).min() <= RAIO_KM ** 2:
                pts.append((i, j, round(la, 4), round(lo, 4)))
    grade = {"lat0": round(lat0, 4), "lon0": round(lon0, 4), "passo": PASSO_GRAUS, "nlat": nlat, "nlon": nlon}
    return grade, pts


def _get(sessao, url, params, api_key):
    if api_key:
        params = {**params, "apikey": api_key}
    erro = None
    for t in range(TENTATIVAS):
        try:
            r = sessao.get(url, params=params, timeout=120)
        except requests.RequestException as ex:
            erro = f"conexão: {ex}"
            time.sleep(5 * (t + 1))
            continue
        if r.status_code == 200:
            js = r.json()
            return (js if isinstance(js, list) else [js]), None
        erro = f"HTTP {r.status_code}: {r.text[:200]}"
        if r.status_code in (429, 500, 502, 503, 504):
            time.sleep(PAUSA_ENTRE_CONSULTAS * (t + 1))
            continue
        return None, erro
    return None, erro


def _consultar(sessao, url, pts, extra, api_key, fuso, log):
    """Consulta em blocos de vários pontos; devolve DataFrame LAT, LON, DATA, P e se houve falha."""
    partes, falhou = [], False
    for b in range(0, len(pts), PONTOS_POR_CONSULTA):
        bloco = pts[b:b + PONTOS_POR_CONSULTA]
        if b:
            time.sleep(PAUSA_ENTRE_CONSULTAS)
        params = {"latitude": ",".join(f"{p[2]}" for p in bloco), "longitude": ",".join(f"{p[3]}" for p in bloco),
                  "daily": "precipitation_sum", "timezone": fuso, **extra}
        js, erro = _get(sessao, url, params, api_key)
        if js is None or len(js) != len(bloco):
            falhou = True
            log("GRADE", f"bloco {b // PONTOS_POR_CONSULTA + 1}", erro or f"resposta com {len(js)} pontos, esperado {len(bloco)}")
            continue
        for p, r in zip(bloco, js):
            d = r["daily"]
            partes.append(pd.DataFrame({"LAT": p[2], "LON": p[3], "DATA": pd.to_datetime(d["time"]),
                                        "P": pd.to_numeric(pd.Series(d["precipitation_sum"]), errors="coerce")}))
    df = pd.concat(partes, ignore_index=True) if partes else pd.DataFrame(columns=["LAT", "LON", "DATA", "P"])
    return df, falhou


def _base_anterior(pasta_saida, log):
    if os.environ.get("FORCAR_COMPLETO") == "1":
        return None
    local = os.environ.get("GRADE_ANTERIOR_ARQUIVO")
    try:
        if local and Path(local).exists():
            return pd.read_csv(local, compression="gzip", parse_dates=["DATA"])
        site = os.environ.get("SITE_URL", "").rstrip("/")
        if site:
            r = requests.get(f"{site}/dados/{NOME_BASE_GRADE}", timeout=120)
            if r.status_code == 200:
                return pd.read_csv(io.BytesIO(r.content), compression="gzip", parse_dates=["DATA"])
            log("GRADE", "base anterior", f"não encontrada no site (HTTP {r.status_code}); começa do zero")
    except Exception as ex:
        log("GRADE", "base anterior", f"falha ao ler ({ex}); começa do zero")
    return None


def atualizar_grade(raiz, pasta_saida, hoje, data_inicio, url_hist, url_prev, api_key, fuso, log):
    try:
        _atualizar(raiz, pasta_saida, hoje, data_inicio, url_hist, url_prev, api_key, fuso, log)
    except Exception as ex:  # a grade é opcional: nunca derruba a atualização principal
        log("GRADE", "erro", f"{type(ex).__name__}: {ex}")


def _atualizar(raiz, pasta_saida, hoje, data_inicio, url_hist, url_prev, api_key, fuso, log):
    grade, pts = pontos_grade(raiz / "site" / "geo" / "sb_l1.json")
    print(f"\nGrade: {len(pts)} pontos a cada {PASSO_GRAUS}° (até {RAIO_KM} km da via)")
    chaves = {(p[2], p[3]) for p in pts}
    sessao = requests.Session()

    base = _base_anterior(pasta_saida, log)
    if base is not None and len(base):
        base = base[np.array([(la, lo) in chaves for la, lo in zip(base["LAT"], base["LON"])], dtype=bool)]
    else:
        base = pd.DataFrame(columns=["LAT", "LON", "DATA", "P"])

    time.sleep(PAUSA_ENTRE_CONSULTAS)  # separa das consultas dos marcos
    recente, falhou = _consultar(sessao, url_prev, pts, {"past_days": DIAS_PASSADOS, "forecast_days": DIAS_PREVISAO},
                                 api_key, fuso, log)
    ini_recente = hoje - pd.Timedelta(days=DIAS_PASSADOS)
    if len(recente):
        # os pontos que vieram substituem a janela recente; os que falharam ficam com o que já havia
        vieram = set(zip(recente["LAT"], recente["LON"]))
        tira = (base["DATA"] >= ini_recente).to_numpy() & np.array([(la, lo) in vieram for la, lo in zip(base["LAT"], base["LON"])], dtype=bool)
        base = pd.concat([base[~tira], recente], ignore_index=True)

    # histórico antigo: um bloco por execução, para trás, até data_inicio
    inicio = pd.Timestamp(data_inicio)
    mais_antiga = base["DATA"].min() if len(base) else ini_recente
    if not falhou and mais_antiga > inicio:
        fim_r = mais_antiga - pd.Timedelta(days=1)
        ini_r = max(inicio, fim_r - pd.Timedelta(days=DIAS_RETRO - 1))
        time.sleep(PAUSA_ENTRE_CONSULTAS)
        antigo, _ = _consultar(sessao, url_hist, pts, {"start_date": ini_r.strftime("%Y-%m-%d"),
                                                        "end_date": fim_r.strftime("%Y-%m-%d")}, api_key, fuso, log)
        if len(antigo):
            # só guarda se todos os pontos vieram, para a base não ficar com buracos
            if len(set(zip(antigo["LAT"], antigo["LON"]))) == len(pts):
                base = pd.concat([base, antigo], ignore_index=True)
                log("GRADE", "histórico", f"{ini_r.date()} a {fim_r.date()} incluído")

    if base.empty:
        log("GRADE", "resultado", "sem dados; mapa fica sem a mancha")
        return
    base = (base.drop_duplicates(["LAT", "LON", "DATA"], keep="last")
                .sort_values(["LAT", "LON", "DATA"]).reset_index(drop=True))
    base.round({"P": 2}).to_csv(pasta_saida / NOME_BASE_GRADE, index=False, compression="gzip", date_format="%Y-%m-%d")

    # JSON do site: uma série diária por ponto, do primeiro dia com dados até o fim da previsão
    datas = pd.date_range(base["DATA"].min(), base["DATA"].max(), freq="D")
    mat = base.pivot_table(index=["LAT", "LON"], columns="DATA", values="P", aggfunc="first").reindex(columns=datas)
    idx = {(p[2], p[3]): p[0] * grade["nlon"] + p[1] for p in pts}
    linhas = [(idx[k], v) for k, v in zip(mat.index, mat.values) if k in idx]
    linhas.sort()
    saida = {**grade, "inicio": datas[0].strftime("%Y-%m-%d"), "hoje": hoje.strftime("%Y-%m-%d"), "n": len(datas),
             "pontos": [i for i, _ in linhas],
             "p": [[None if pd.isna(x) else round(float(x), 1) for x in v] for _, v in linhas]}
    with open(pasta_saida / NOME_GRADE_SITE, "w", encoding="utf-8") as f:
        json.dump(saida, f, ensure_ascii=False, separators=(",", ":"))
    log("GRADE", "resultado", f"{len(linhas)} pontos, {datas[0].date()} a {datas[-1].date()}")
