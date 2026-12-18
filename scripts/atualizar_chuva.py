# -*- coding: utf-8 -*-
"""
Atualização diária da chuva na via (Open-Meteo) - roda no GitHub Actions.

Fluxo:
  1. Lê os marcos (dados/entrada/marcos.csv) e o detalhamento de SBs (dados/entrada/sbs.csv).
  2. Baixa a base diária publicada no dia anterior (site/dados/base_diaria_marcos.csv.gz).
     Se não existir, faz a extração completa desde DATA_INICIO.
  3. Busca na API só os últimos JANELA_RECALCULO dias + a previsão, e junta com o histórico guardado.
  4. Recalcula marcos, subdivisões, gerências e SBs (média ponderada pela extensão).
  5. Grava em site/dados/:
       base_diaria_marcos.csv.gz  - base guardada para a próxima execução (e para download)
       PMENSAL_chuva.xlsx         - mesmas abas do script 02.3 (download)
       painel.json                - dados resumidos que o site lê
       sb_diario.json             - chuva diária por SB (mapa do site)
  6. Atualiza a grade de chuva em volta da via (scripts/grade_chuva.py) para a mancha do mapa:
       grade_diaria.csv.gz, grade_chuva.json

TIPO:  REAL (dias anteriores a hoje) | PROJEÇÃO (hoje em diante)
FONTE: HISTORICO | PREVISAO_MODELO | SEM_DADO

Variáveis de ambiente (todas opcionais):
  SITE_URL               endereço do site publicado, para baixar a base anterior
  BASE_ANTERIOR_ARQUIVO  caminho local de uma base anterior (testes)
  OPEN_METEO_API_KEY     chave do plano pago da Open-Meteo
  FORCAR_COMPLETO=1      ignora a base anterior e baixa tudo de novo

@author: luccascoimbra
"""

import io
import json
import os
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import requests

from grade_chuva import atualizar_grade

# 1. PARÂMETROS -------------------------------------------------------------------------------------------------------------------------------------------------

RAIZ = Path(__file__).resolve().parent.parent
ARQ_MARCOS = RAIZ / "dados" / "entrada" / "marcos.csv"
ARQ_SBS = RAIZ / "dados" / "entrada" / "sbs.csv"
PASTA_SAIDA = RAIZ / "site" / "dados"
NOME_BASE = "base_diaria_marcos.csv.gz"
NOME_EXCEL = "PMENSAL_chuva.xlsx"
NOME_PAINEL = "painel.json"
NOME_SB_DIARIO = "sb_diario.json"

FUSO = "America/Sao_Paulo"
DATA_INICIO = "2025-01-01"
HOJE = pd.Timestamp.now(tz=FUSO).normalize().tz_localize(None)
DIAS_PREVISAO = 16             # hoje + 15 dias
DIAS_PASSADOS_PREVISAO = 14    # cobre os dias recentes que o histórico ainda não publicou
JANELA_RECALCULO = 30          # dias do fim do histórico buscados de novo a cada execução
DIAS_DIARIO_SITE = 60          # dias passados mostrados no gráfico diário do site
PAUSA_ENTRE_MARCOS = 0.2
TENTATIVAS = 4

API_KEY = os.environ.get("OPEN_METEO_API_KEY", "").strip()
# Plano pago: a Open-Meteo usa endereços com prefixo "customer-" e o parâmetro apikey.
# Confira na sua conta da Open-Meteo se os endereços são estes.
URL_HISTORICO = ("https://customer-archive-api.open-meteo.com/v1/archive" if API_KEY
                 else "https://archive-api.open-meteo.com/v1/archive")
URL_PREVISAO = ("https://customer-api.open-meteo.com/v1/forecast" if API_KEY
                else "https://api.open-meteo.com/v1/forecast")

# Código da subdivisão nos marcos -> subdivisões do Detalhamento de SBs.
# Subdivisões paralelas (L1/L2) recebem a mesma chuva: SBs de mesmo nome são unidas.
MAPA_COD = {
    "3053": [30, 53],
    "4855": [48, 55],
    "4956": [49, 56],
    "5492": [54, 92],
    "70170": [70],
}

LOG = []


def log(etapa, item, detalhe):
    LOG.append({"ETAPA": etapa, "ITEM": item, "DETALHE": detalhe})
    print(f"[{etapa}] {item}: {detalhe}")


# 2. API ---------------------------------------------------------------------------------------------------------------------------------------------------------

def get_json(sessao, url, params):
    """GET com novas tentativas em erro de conexão, 429 e 5xx. Retorna (json, erro)."""
    if API_KEY:
        params = {**params, "apikey": API_KEY}
    erro = None
    for t in range(TENTATIVAS):
        try:
            r = sessao.get(url, params=params, timeout=60)
        except requests.RequestException as e:
            erro = f"conexão: {e}"
            time.sleep(2 ** t)
            continue
        if r.status_code == 200:
            return r.json(), None
        erro = f"HTTP {r.status_code}: {r.text[:200]}"
        if r.status_code in (429, 500, 502, 503, 504):
            time.sleep(10 * (t + 1))
            continue
        return None, erro
    return None, erro


def serie_diaria(js):
    d = js["daily"]
    return pd.Series(d["precipitation_sum"], index=pd.to_datetime(d["time"]), dtype=float)


def buscar_historico(sessao, lat, lon, inicio):
    """Histórico de `inicio` até ontem. Se a API recusar o fim do período
    (dias ainda não publicados), tenta terminar alguns dias antes."""
    erro = None
    for atraso in (0, 3, 7, 14):
        fim = HOJE - pd.Timedelta(days=1 + atraso)
        if fim < inicio:
            return None, "período vazio"
        js, erro = get_json(sessao, URL_HISTORICO, {
            "latitude": lat, "longitude": lon,
            "start_date": inicio.strftime("%Y-%m-%d"), "end_date": fim.strftime("%Y-%m-%d"),
            "daily": "precipitation_sum", "timezone": FUSO,
        })
        if js is not None:
            return serie_diaria(js), None
        if not (erro or "").startswith("HTTP 400"):
            break
    return None, erro


def buscar_previsao(sessao, lat, lon):
    """Previsão de hoje até DIAS_PREVISAO, mais DIAS_PASSADOS_PREVISAO dias para trás."""
    erro = None
    for dias in (DIAS_PREVISAO, 7):
        js, erro = get_json(sessao, URL_PREVISAO, {
            "latitude": lat, "longitude": lon,
            "past_days": DIAS_PASSADOS_PREVISAO, "forecast_days": dias,
            "daily": "precipitation_sum", "timezone": FUSO,
        })
        if js is not None:
            return serie_diaria(js), None
        if not (erro or "").startswith("HTTP 400"):
            break
    return None, erro


def montar_diario(hist, prev, inicio):
    """Junta histórico e previsão num diário com TIPO e FONTE, de `inicio` até o fim da previsão.
    Dias passados: histórico; se faltar, previsão. Hoje em diante: previsão."""
    fim = HOJE + pd.Timedelta(days=DIAS_PREVISAO - 1)
    idx = pd.date_range(inicio, fim, freq="D")
    h = hist.reindex(idx) if hist is not None else pd.Series(np.nan, index=idx)
    p = prev.reindex(idx) if prev is not None else pd.Series(np.nan, index=idx)

    passado = idx < HOJE
    usa_hist = passado & h.notna().values
    usa_prev = ~usa_hist & p.notna().values

    valor = np.where(usa_hist, h.values, np.where(usa_prev, p.values, np.nan))
    fonte = np.where(usa_hist, "HISTORICO", np.where(usa_prev, "PREVISAO_MODELO", "SEM_DADO"))
    tipo = np.where(passado, "REAL", "PROJEÇÃO")

    df = pd.DataFrame({"DATA": idx, "P_DIARIA_MM": valor, "TIPO": tipo, "FONTE": fonte})
    return df[passado | usa_prev].reset_index(drop=True)


# 3. ENTRADAS ----------------------------------------------------------------------------------------------------------------------------------------------------

def ler_marcos():
    m = pd.read_csv(ARQ_MARCOS, encoding="utf-8")
    m.columns = m.columns.str.strip()
    for col in ["LATITUDE", "LONGITUDE", "KM", "KMI", "KMF"]:
        if m[col].dtype == object:
            m[col] = m[col].astype(str).str.replace(",", ".").astype(float)
    if "ID_MARCO" not in m.columns:
        m["ID_MARCO"] = m["SUBDIVISÃO"].astype(str).str.split(" - ").str[0] + "_KM" + m["KM"].astype(str)
    m["GERÊNCIA"] = m["GERÊNCIA"].astype(str).str.strip().str.upper()
    m["COD_SUB"] = m["SUBDIVISÃO"].astype(str).str.split(" - ").str[0].str.strip()
    m["EXTENSAO_KM"] = (m["KMI"] - m["KMF"]).abs()
    m["KM_INI"] = m[["KMI", "KMF"]].min(axis=1)
    m["KM_FIM"] = m[["KMI", "KMF"]].max(axis=1)
    dup = m["ID_MARCO"].duplicated()
    if dup.any():
        log("MARCO", "ID repetido", f"{dup.sum()} marcos com ID_MARCO repetido foram descartados: {', '.join(m.loc[dup, 'ID_MARCO'])}")
        m = m[~dup]
    return m.reset_index(drop=True)


def ler_sbs(marcos):
    """Lê o detalhamento e une as SBs de subdivisões paralelas (mesmo nome de SB)."""
    sb = pd.read_csv(ARQ_SBS, encoding="utf-8")
    sb.columns = sb.columns.str.strip()
    sb["SB"] = sb["SB"].astype(str).str.strip()
    sb["COD_SB"] = pd.to_numeric(sb["Subdivisão"], errors="coerce").astype("Int64")

    inverso = {}
    for cod_marco, lista in MAPA_COD.items():
        for i, c in enumerate(lista):
            inverso[c] = (cod_marco, f"L{i + 1}" if len(lista) > 1 else "ÚNICA")
    for cod in marcos["COD_SUB"].unique():
        if cod not in MAPA_COD and cod.isdigit():
            inverso.setdefault(int(cod), (cod, "ÚNICA"))

    sb["COD_SUB"] = sb["COD_SB"].map(lambda c: inverso.get(int(c), (None, None))[0] if pd.notna(c) else None)
    sb["LINHA"] = sb["COD_SB"].map(lambda c: inverso.get(int(c), (None, None))[1] if pd.notna(c) else None)

    for (cod, nome), g in sb[sb["COD_SUB"].isna()].groupby(["Subdivisão", "Nome Subdivisão"]):
        log("SB", f"Subdivisão {cod} - {nome}", f"sem marcos na base; {len(g)} SB(s) fora: {', '.join(g['SB'])}")
    sb = sb[sb["COD_SUB"].notna()].copy()

    sb["KM_INI"] = sb[["KMI", "KMF"]].min(axis=1)
    sb["KM_FIM"] = sb[["KMI", "KMF"]].max(axis=1)
    sb["EXT"] = sb["KM_FIM"] - sb["KM_INI"]
    sb = sb.sort_values(["COD_SUB", "SB", "LINHA"])

    u = sb.groupby(["COD_SUB", "SB"], as_index=False).agg(
        ORDEM_SB=("Ordem SB", "first"),
        TRECHO=("Trecho", "first"),
        PPT=("PPT", "first"),
        SUBDIVISOES_SB=("COD_SB", lambda s: "+".join(str(int(x)) for x in sorted(set(s)))),
        LINHAS=("LINHA", lambda s: "+".join(sorted(set(s)))),
        KM_INI=("KM_INI", "min"),
        KM_FIM=("KM_FIM", "max"),
    )
    ext_linha = sb.pivot_table(index=["COD_SUB", "SB"], columns="LINHA", values="EXT", aggfunc="sum")
    chave = u.set_index(["COD_SUB", "SB"]).index
    for lin in ("L1", "L2"):
        u[f"EXT_{lin}_KM"] = chave.map(ext_linha[lin]).values if lin in ext_linha else np.nan
    u["EXT_SB_KM"] = u["KM_FIM"] - u["KM_INI"]
    u["CHAVE_SB"] = u["COD_SUB"] + "|" + u["SB"]

    info_sub = marcos.groupby("COD_SUB").agg(GERÊNCIA=("GERÊNCIA", "first"), SUBDIVISÃO=("SUBDIVISÃO", "first"))
    return u.join(info_sub, on="COD_SUB")


def mapear_marcos_sb(marcos, sbs):
    """Sobreposição em km entre o trecho de cada marco e cada SB da mesma subdivisão."""
    j = marcos[["ID_MARCO", "COD_SUB", "KM", "KM_INI", "KM_FIM", "EXTENSAO_KM"]].merge(
        sbs[["CHAVE_SB", "COD_SUB", "SB", "KM_INI", "KM_FIM"]], on="COD_SUB", suffixes=("_MARCO", "_SB"))
    j["EXT_SOBREP_KM"] = (np.minimum(j["KM_FIM_MARCO"], j["KM_FIM_SB"])
                          - np.maximum(j["KM_INI_MARCO"], j["KM_INI_SB"])).clip(lower=0)
    j = j[j["EXT_SOBREP_KM"] > 0].copy()
    for chave in sorted(set(sbs["CHAVE_SB"]) - set(j["CHAVE_SB"])):
        log("SB", chave, "nenhum marco cobre esta SB")
    for idm in sorted(set(marcos["ID_MARCO"]) - set(j["ID_MARCO"])):
        log("MARCO", idm, "fora de todas as SBs (entra só em subdivisão/gerência)")
    return j


def ler_base_anterior():
    """Base diária publicada na execução anterior (arquivo local ou site)."""
    if os.environ.get("FORCAR_COMPLETO") == "1":
        log("BASE", "anterior", "FORCAR_COMPLETO=1: extração completa")
        return None
    local = os.environ.get("BASE_ANTERIOR_ARQUIVO")
    try:
        if local and Path(local).exists():
            df = pd.read_csv(local, compression="gzip", parse_dates=["DATA"])
            log("BASE", "anterior", f"lida do arquivo {local}")
            return df
        site = os.environ.get("SITE_URL", "").rstrip("/")
        if site:
            r = requests.get(f"{site}/dados/{NOME_BASE}", timeout=120)
            if r.status_code == 200:
                df = pd.read_csv(io.BytesIO(r.content), compression="gzip", parse_dates=["DATA"])
                log("BASE", "anterior", f"baixada de {site} ({len(df)} linhas)")
                return df
            log("BASE", "anterior", f"não encontrada no site (HTTP {r.status_code}); extração completa")
            return None
    except Exception as e:  # base corrompida ou rede: refaz do zero
        log("BASE", "anterior", f"falha ao ler ({e}); extração completa")
        return None
    log("BASE", "anterior", "nenhuma base anterior; extração completa")
    return None


# 4. EXTRAÇÃO INCREMENTAL ----------------------------------------------------------------------------------------------------------------------------------------

def extrair(marcos, anterior):
    corte = HOJE - pd.Timedelta(days=JANELA_RECALCULO)
    guardado = {}
    if anterior is not None and len(anterior):
        a = anterior[(anterior["TIPO"] == "REAL") & (anterior["DATA"] < corte)
                     & (anterior["DATA"] >= pd.Timestamp(DATA_INICIO))]
        for idm, g in a.groupby("ID_MARCO"):
            # só reaproveita se o histórico guardado chega até o corte
            if g["DATA"].max() >= corte - pd.Timedelta(days=1):
                guardado[idm] = g[["DATA", "P_DIARIA_MM", "TIPO", "FONTE"]]

    sessao = requests.Session()
    partes = []
    total = len(marcos)
    n_completo = sum(idm not in guardado for idm in marcos["ID_MARCO"])
    print(f"\nConsultando API para {total} marcos ({total - n_completo} incrementais, {n_completo} completos)...")
    for i, row in enumerate(marcos.itertuples(index=False), start=1):
        idm = row.ID_MARCO
        inicio = corte if idm in guardado else pd.Timestamp(DATA_INICIO)
        print(f"[{i}/{total}] {idm} desde {inicio.date()}")
        hist, erro_h = buscar_historico(sessao, row.LATITUDE, row.LONGITUDE, inicio)
        prev, erro_p = buscar_previsao(sessao, row.LATITUDE, row.LONGITUDE)
        if erro_h:
            log("API", idm, f"histórico: {erro_h}")
        if erro_p:
            log("API", idm, f"previsão: {erro_p}")

        if hist is None and prev is None:
            if idm in guardado:  # mantém o que já tinha
                d = guardado[idm].copy()
                d["ID_MARCO"] = idm
                partes.append(d)
            continue
        novo = montar_diario(hist, prev, inicio)
        if idm in guardado:
            novo = pd.concat([guardado[idm], novo], ignore_index=True)
        novo["ID_MARCO"] = idm
        partes.append(novo)
        time.sleep(PAUSA_ENTRE_MARCOS)
    return pd.concat(partes, ignore_index=True) if partes else pd.DataFrame()


# 5. AGREGAÇÕES --------------------------------------------------------------------------------------------------------------------------------------------------

def soma_ou_vazio(s):
    return s.sum(min_count=1)


def media_ponderada(df, chaves, valor, peso):
    """Média de `valor` ponderada por `peso`, ignorando valores vazios."""
    d = df[df[valor].notna()].copy()
    d["_vp"] = d[valor] * d[peso]
    g = d.groupby(chaves, as_index=False).agg(_vp=("_vp", "sum"), _w=(peso, "sum"))
    g[valor] = g["_vp"] / g["_w"]
    return g.drop(columns=["_vp", "_w"])


def mensal_por_tipo(df, chaves, valor="P_DIARIA_MM"):
    return df.groupby(chaves + ["ANO_MES", "TIPO"], as_index=False).agg(
        P_MM=(valor, soma_ou_vazio),
        DIAS_COM_DADO=(valor, "count"),
        DIAS_SEM_DADO=(valor, lambda s: int(s.isna().sum())),
    )


def abrir_por_tipo(m, chaves):
    w = m.pivot_table(index=chaves + ["ANO_MES"], columns="TIPO",
                      values=["P_MM", "DIAS_COM_DADO"], aggfunc="first")
    w.columns = [f"{a}_{b}" for a, b in w.columns]
    w = w.reset_index()
    for c in ["P_MM_REAL", "P_MM_PROJEÇÃO", "DIAS_COM_DADO_REAL", "DIAS_COM_DADO_PROJEÇÃO"]:
        if c not in w:
            w[c] = np.nan
    w["P_TOTAL_MM"] = w[["P_MM_REAL", "P_MM_PROJEÇÃO"]].sum(axis=1, min_count=1)
    return w.rename(columns={
        "P_MM_REAL": "P_REAL_MM", "P_MM_PROJEÇÃO": "P_PROJECAO_MM",
        "DIAS_COM_DADO_REAL": "DIAS_REAIS", "DIAS_COM_DADO_PROJEÇÃO": "DIAS_PROJECAO",
    })


def calcular(marcos, sbs, mapa, diario, data_extracao):
    cols_marco = ["GERÊNCIA", "COD_SUB", "SUBDIVISÃO", "ID_MARCO", "KM", "KMI", "KMF", "LATITUDE", "LONGITUDE", "EXTENSAO_KM"]
    base = diario.merge(marcos[cols_marco], on="ID_MARCO", how="inner")
    base["ANO"] = base["DATA"].dt.year
    base["MES"] = base["DATA"].dt.month
    base["ANO_MES"] = base["DATA"].dt.strftime("%Y-%m")
    base["DATA_EXTRACAO"] = data_extracao
    base = base[cols_marco + ["DATA", "ANO", "MES", "ANO_MES", "P_DIARIA_MM", "TIPO", "FONTE", "DATA_EXTRACAO"]]
    base = base.sort_values(["GERÊNCIA", "COD_SUB", "ID_MARCO", "DATA"]).reset_index(drop=True)

    # Marcos, subdivisão e gerência (mesmas abas de antes)
    info = ["GERÊNCIA", "ID_MARCO", "SUBDIVISÃO", "KM", "KMI", "KMF", "LATITUDE", "LONGITUDE", "EXTENSAO_KM"]
    marcos_mensal = abrir_por_tipo(mensal_por_tipo(base, info), info)

    ext_sub = marcos.groupby(["GERÊNCIA", "SUBDIVISÃO"], as_index=False)["EXTENSAO_KM"].sum().rename(columns={"EXTENSAO_KM": "EXTENSAO_TOTAL"})
    ext_ger = marcos.groupby(["GERÊNCIA"], as_index=False)["EXTENSAO_KM"].sum().rename(columns={"EXTENSAO_KM": "EXTENSAO_TOTAL"})

    def agregar(df, chaves, ext):
        out = None
        for col, nome in (("P_REAL_MM", "P_MENSAL_MM"), ("P_PROJECAO_MM", "P_PROJECAO_MM"), ("P_TOTAL_MM", "P_TOTAL_MM")):
            g = media_ponderada(df, chaves + ["ANO_MES"], col, "EXTENSAO_KM").rename(columns={col: nome})
            out = g if out is None else out.merge(g, on=chaves + ["ANO_MES"], how="outer")
        out = out.merge(ext, on=chaves, how="left")
        return out[chaves + ["ANO_MES", "EXTENSAO_TOTAL", "P_MENSAL_MM", "P_PROJECAO_MM", "P_TOTAL_MM"]].sort_values(chaves + ["ANO_MES"]).reset_index(drop=True)

    df_subdivisao = agregar(marcos_mensal, ["GERÊNCIA", "SUBDIVISÃO"], ext_sub)
    df_gerencia = agregar(marcos_mensal, ["GERÊNCIA"], ext_ger)
    mc = marcos_mensal.assign(GERÊNCIA="CORREDOR")
    df_corredor = agregar(mc, ["GERÊNCIA"], pd.DataFrame({"GERÊNCIA": ["CORREDOR"], "EXTENSAO_TOTAL": [marcos["EXTENSAO_KM"].sum()]}))

    marcos_mensal_out = marcos_mensal.rename(columns={"P_REAL_MM": "P_ACUM_MENSAL_MM"})[
        ["GERÊNCIA", "ID_MARCO", "SUBDIVISÃO", "KM", "KMI", "KMF", "LATITUDE", "LONGITUDE", "ANO_MES",
         "P_ACUM_MENSAL_MM", "P_PROJECAO_MM", "P_TOTAL_MM", "DIAS_REAIS", "DIAS_PROJECAO"]]

    # SB diário e mensal (ponderado pelos km de sobreposição)
    d = base[["ID_MARCO", "DATA", "ANO_MES", "P_DIARIA_MM", "TIPO", "FONTE"]].merge(
        mapa[["ID_MARCO", "CHAVE_SB", "EXT_SOBREP_KM"]], on="ID_MARCO")
    chaves_dia = ["CHAVE_SB", "DATA", "ANO_MES", "TIPO"]
    sb_dia = media_ponderada(d, chaves_dia, "P_DIARIA_MM", "EXT_SOBREP_KM")
    fontes = d.groupby(chaves_dia)["FONTE"].agg(lambda s: "+".join(sorted(set(s)))).reset_index()
    sb_dia = fontes.merge(sb_dia, on=chaves_dia, how="left")

    cobertura = mapa.groupby("CHAVE_SB").agg(EXT_COBERTA_KM=("EXT_SOBREP_KM", "sum"), N_MARCOS=("ID_MARCO", "nunique")).reset_index()
    attrs = sbs.merge(cobertura, on="CHAVE_SB", how="left")
    cols_sb = ["GERÊNCIA", "COD_SUB", "SUBDIVISÃO", "SUBDIVISOES_SB", "SB", "ORDEM_SB", "TRECHO", "PPT", "LINHAS",
               "KM_INI", "KM_FIM", "EXT_SB_KM", "EXT_L1_KM", "EXT_L2_KM", "EXT_COBERTA_KM", "N_MARCOS", "CHAVE_SB"]
    sb_diario = attrs[cols_sb].merge(sb_dia, on="CHAVE_SB", how="inner")
    sb_diario["ANO"] = sb_diario["DATA"].dt.year
    sb_diario["MES"] = sb_diario["DATA"].dt.month
    sb_diario = sb_diario[cols_sb + ["DATA", "ANO", "MES", "ANO_MES", "P_DIARIA_MM", "TIPO", "FONTE"]]
    sb_diario = sb_diario.sort_values(["GERÊNCIA", "COD_SUB", "ORDEM_SB", "SB", "DATA"]).reset_index(drop=True)

    sb_mensal = mensal_por_tipo(sb_diario, ["CHAVE_SB"]).rename(columns={"P_MM": "P_MENSAL_MM"})
    sb_mensal = attrs[cols_sb].merge(sb_mensal, on="CHAVE_SB", how="inner")
    sb_mensal = sb_mensal.sort_values(["GERÊNCIA", "COD_SUB", "ORDEM_SB", "SB", "ANO_MES", "TIPO"]).reset_index(drop=True)

    mapa_out = mapa.merge(marcos[["ID_MARCO", "GERÊNCIA", "SUBDIVISÃO", "KMI", "KMF"]], on="ID_MARCO")[
        ["GERÊNCIA", "COD_SUB", "SUBDIVISÃO", "SB", "CHAVE_SB", "ID_MARCO", "KM", "KMI", "KMF",
         "EXTENSAO_KM", "KM_INI_SB", "KM_FIM_SB", "EXT_SOBREP_KM"]]

    # Diário por gerência e corredor (para o site)
    dia_ger = media_ponderada(base, ["GERÊNCIA", "DATA", "TIPO"], "P_DIARIA_MM", "EXTENSAO_KM")
    dia_cor = media_ponderada(base.assign(GERÊNCIA="CORREDOR"), ["GERÊNCIA", "DATA", "TIPO"], "P_DIARIA_MM", "EXTENSAO_KM")

    # Acumulado do ano até ontem x mesmo período do ano anterior
    ontem = HOJE - pd.Timedelta(days=1)
    def acumulado(ini, fim, nome):
        s = base[(base["TIPO"] == "REAL") & (base["DATA"] >= ini) & (base["DATA"] <= fim)]
        s = s.groupby(["GERÊNCIA", "ID_MARCO", "EXTENSAO_KM"], as_index=False)["P_DIARIA_MM"].agg(soma_ou_vazio)
        g = media_ponderada(s, ["GERÊNCIA"], "P_DIARIA_MM", "EXTENSAO_KM")
        c = media_ponderada(s.assign(GERÊNCIA="CORREDOR"), ["GERÊNCIA"], "P_DIARIA_MM", "EXTENSAO_KM")
        return pd.concat([c, g], ignore_index=True).rename(columns={"P_DIARIA_MM": nome})
    ini_atual = pd.Timestamp(year=ontem.year, month=1, day=1)
    ini_ant, fim_ant = ini_atual - pd.DateOffset(years=1), ontem - pd.DateOffset(years=1)
    acum = acumulado(ini_atual, ontem, "ano_atual")
    if ini_ant >= pd.Timestamp(DATA_INICIO):
        acum = acum.merge(acumulado(ini_ant, fim_ant, "ano_anterior"), on="GERÊNCIA", how="left")
    else:
        acum["ano_anterior"] = np.nan

    return {
        "acumulado": acum, "acum_periodo": [ini_atual, ontem, ini_ant, fim_ant],
        "base": base, "mapa": mapa_out, "sb_diario": sb_diario, "sb_mensal": sb_mensal,
        "marcos_mensal": marcos_mensal_out, "subdivisao": df_subdivisao, "gerencia": df_gerencia,
        "corredor": df_corredor, "dia_ger": pd.concat([dia_cor, dia_ger], ignore_index=True),
    }


# 6. SAÍDAS ------------------------------------------------------------------------------------------------------------------------------------------------------

def registros(df, colunas):
    """DataFrame -> lista de dicts com nomes curtos, números arredondados e vazio como null."""
    out = df[list(colunas)].rename(columns=colunas).copy()
    for c in out.columns:
        if pd.api.types.is_float_dtype(out[c]):
            out[c] = out[c].round(1)
        elif pd.api.types.is_datetime64_any_dtype(out[c]):
            out[c] = out[c].dt.strftime("%Y-%m-%d")
    out = out.astype(object).where(out.notna(), None)
    return out.to_dict("records")


def salvar(r, marcos, data_extracao):
    PASTA_SAIDA.mkdir(parents=True, exist_ok=True)
    base = r["base"]

    # 6.1 Base guardada para a próxima execução
    base[["ID_MARCO", "DATA", "P_DIARIA_MM", "TIPO", "FONTE"]].round({"P_DIARIA_MM": 2}).to_csv(
        PASTA_SAIDA / NOME_BASE, index=False, compression="gzip", date_format="%Y-%m-%d")

    # 6.2 Excel com as mesmas abas do script 02.3
    df_log = pd.DataFrame(LOG, columns=["ETAPA", "ITEM", "DETALHE"])
    abas = {
        "BASE_BRUTA": base, "MAPA_MARCO_SB": r["mapa"], "SB_DIARIO": r["sb_diario"], "SB_MENSAL": r["sb_mensal"],
        "MARCOS_MENSAL": r["marcos_mensal"], "SUBDIVISAO": r["subdivisao"], "GERENCIA": r["gerencia"], "LOG": df_log,
    }
    try:
        import xlsxwriter  # noqa: F401
        engine = "xlsxwriter"
    except ImportError:
        engine = "openpyxl"
    with pd.ExcelWriter(PASTA_SAIDA / NOME_EXCEL, engine=engine) as w:
        for nome, df in abas.items():
            df.to_excel(w, sheet_name=nome, index=False)

    # 6.3 painel.json para o site
    corte_dia = HOJE - pd.Timedelta(days=DIAS_DIARIO_SITE)
    ger_mensal = pd.concat([r["corredor"], r["gerencia"]], ignore_index=True)
    sbm = r["sb_mensal"].pivot_table(index=["GERÊNCIA", "SUBDIVISÃO", "SB", "ORDEM_SB", "LINHAS", "EXT_SB_KM", "ANO_MES"],
                                     columns="TIPO", values="P_MENSAL_MM", aggfunc="first").reset_index()
    for c in ("REAL", "PROJEÇÃO"):
        if c not in sbm:
            sbm[c] = np.nan
    proj = base[base["TIPO"] == "PROJEÇÃO"]["DATA"]
    painel = {
        "atualizado_em": data_extracao,
        "hoje": HOJE.strftime("%Y-%m-%d"),
        "real_ate": (HOJE - pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
        "projecao_ate": proj.max().strftime("%Y-%m-%d") if len(proj) else None,
        "inicio": DATA_INICIO,
        "gerencias": registros(marcos.groupby("GERÊNCIA", as_index=False)["EXTENSAO_KM"].sum(),
                               {"GERÊNCIA": "g", "EXTENSAO_KM": "ext"}),
        "mensal": registros(ger_mensal, {"GERÊNCIA": "g", "ANO_MES": "mes", "P_MENSAL_MM": "real", "P_PROJECAO_MM": "proj"}),
        "diario": registros(r["dia_ger"][r["dia_ger"]["DATA"] >= corte_dia],
                            {"GERÊNCIA": "g", "DATA": "data", "TIPO": "tipo", "P_DIARIA_MM": "p"}),
        "subdivisao": registros(r["subdivisao"], {"GERÊNCIA": "g", "SUBDIVISÃO": "sub", "ANO_MES": "mes",
                                                  "EXTENSAO_TOTAL": "ext", "P_MENSAL_MM": "real", "P_PROJECAO_MM": "proj"}),
        "sb": registros(sbm, {"GERÊNCIA": "g", "SUBDIVISÃO": "sub", "SB": "sb", "ORDEM_SB": "ordem", "LINHAS": "linhas",
                              "EXT_SB_KM": "ext", "ANO_MES": "mes", "REAL": "real", "PROJEÇÃO": "proj"}),
        "acumulado": registros(r["acumulado"], {"GERÊNCIA": "g", "ano_atual": "atual", "ano_anterior": "anterior"}),
        "acumulado_periodo": [d.strftime("%Y-%m-%d") for d in r["acum_periodo"]],
        "log": df_log[df_log["ETAPA"].isin(["API", "SB", "MARCO", "DADOS"])].to_dict("records"),
    }
    with open(PASTA_SAIDA / NOME_PAINEL, "w", encoding="utf-8") as f:
        json.dump(painel, f, ensure_ascii=False, separators=(",", ":"))

    # 6.4 sb_diario.json para o mapa: uma série diária por SB, do início até o fim da previsão
    sd = r["sb_diario"]
    datas = pd.date_range(DATA_INICIO, sd["DATA"].max(), freq="D")
    mat = sd.pivot_table(index="CHAVE_SB", columns="DATA", values="P_DIARIA_MM", aggfunc="first").reindex(columns=datas)
    series = {k: [None if pd.isna(v) else round(float(v), 1) for v in linha] for k, linha in zip(mat.index, mat.values)}
    with open(PASTA_SAIDA / NOME_SB_DIARIO, "w", encoding="utf-8") as f:
        json.dump({"inicio": DATA_INICIO, "hoje": HOJE.strftime("%Y-%m-%d"), "n": len(datas), "sb": series},
                  f, ensure_ascii=False, separators=(",", ":"))


# 7. EXECUÇÃO ----------------------------------------------------------------------------------------------------------------------------------------------------

def main():
    data_extracao = pd.Timestamp.now(tz=FUSO).strftime("%Y-%m-%d %H:%M")
    marcos = ler_marcos()
    sbs = ler_sbs(marcos)
    mapa = mapear_marcos_sb(marcos, sbs)
    print(f"Marcos: {len(marcos)} | SBs (L1/L2 unidas): {len(sbs)} | ligações marco-SB: {len(mapa)}")

    anterior = ler_base_anterior()
    diario = extrair(marcos, anterior)
    if diario.empty:
        raise SystemExit("Nenhum dado foi extraído. Verifique a conexão com a API.")

    n_sem = int(diario["P_DIARIA_MM"].isna().sum())
    if n_sem:
        log("DADOS", "dias sem valor", f"{n_sem} linhas marco x dia vazias (SEM_DADO); não tratadas como zero")
    rec = (diario["TIPO"] == "REAL") & (diario["FONTE"] == "PREVISAO_MODELO")
    if rec.any():
        log("DADOS", "dias REAIS vindos da previsão",
            f"{diario.loc[rec, 'DATA'].min().date()} a {diario.loc[rec, 'DATA'].max().date()}: o histórico ainda não tinha esses dias")
    log("RESUMO", "marcos", f"{len(marcos)} na base, {diario['ID_MARCO'].nunique()} com dado")
    log("PARÂMETROS", "data da extração", data_extracao)

    r = calcular(marcos, sbs, mapa, diario, data_extracao)
    salvar(r, marcos, data_extracao)
    atualizar_grade(RAIZ, PASTA_SAIDA, HOJE, DATA_INICIO, URL_HISTORICO, URL_PREVISAO, API_KEY, FUSO, log)

    falhas = sum(1 for x in LOG if x["ETAPA"] == "API")
    print(f"\nConcluído: {len(r['base'])} linhas marco x dia, {falhas} falhas de API.")
    # Se mais da metade dos marcos falhou, encerra com erro para o GitHub avisar
    # e não publicar uma base pela metade.
    if diario["ID_MARCO"].nunique() < len(marcos) / 2:
        raise SystemExit("Mais da metade dos marcos ficou sem dado; publicação cancelada.")


if __name__ == "__main__":
    main()
