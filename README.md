# Chuva na via

Site que se atualiza sozinho todo dia com a chuva por gerência, subdivisão e SB (Open-Meteo), ponderada pela extensão dos marcos. Real desde 01/01/2025 e previsão de 16 dias.

- **Onde roda:** GitHub Actions, todo dia às ~06:17 (horário de Brasília). Não precisa de computador ligado.
- **Onde fica:** GitHub Pages, no endereço `https://<seu-usuario>.github.io/<nome-do-repositorio>/`.
- **O que publica:** a página do painel e, para baixar, o Excel completo (mesmas abas do script 02.3), a base diária em CSV e o JSON do painel.

## Estrutura

```
.github/workflows/atualizar.yml   agendamento diário e publicação
scripts/atualizar_chuva.py        busca na API, recalcula e grava os arquivos
dados/entrada/marcos.csv          marcos (GERÊNCIA, ID_MARCO, SUBDIVISÃO, KM, KMI, KMF, LATITUDE, LONGITUDE)
dados/entrada/sbs.csv             detalhamento de SBs
site/index.html                   página do painel
requirements.txt                  pacotes Python
```

## Passo a passo (uma vez só)

1. **Crie o repositório.** No GitHub, clique em **New repository**, dê um nome (ex.: `chuva-via`) e marque **Public**. O GitHub Pages gratuito publica a partir de repositório público.
2. **Envie os arquivos.** No repositório, use **Add file → Upload files** e arraste o conteúdo desta pasta, incluindo a pasta `.github`. No Windows, se a pasta `.github` não aparecer, ative "Itens ocultos" no Explorador. Depois clique em **Commit changes**.
3. **Ligue o GitHub Pages.** Vá em **Settings → Pages** e, em **Source**, escolha **GitHub Actions**.
4. **Rode pela primeira vez.** Vá em **Actions → Atualizar chuva → Run workflow**. A primeira execução baixa tudo desde jan/25 e leva alguns minutos. As seguintes buscam só os últimos 30 dias e a previsão.
5. **Abra o site.** O endereço aparece em **Settings → Pages** e no resumo da execução, no passo `deploy`.

Depois disso, o site se atualiza sozinho todo dia.

## Uso no dia a dia

- **Mudou marcos ou SBs?** Edite `dados/entrada/marcos.csv` ou `sbs.csv` no próprio GitHub (ícone de lápis) e salve. Depois rode **Run workflow** com a opção **"Baixar tudo de novo"** marcada.
- **Mudou o agrupamento de subdivisões paralelas?** Ajuste `MAPA_COD` no começo de `scripts/atualizar_chuva.py`.
- **Rodar fora do horário:** **Actions → Atualizar chuva → Run workflow**.
- **Mapa:** o traçado das SBs fica em `site/geo/sb_l1.json` (linha principal, TRACK_ID 1, cortada por KMI–KMF). Se o traçado ou o detalhamento de SBs mudar, gere de novo com `python ferramentas/gerar_geo_sb.py CAMINHO/RUMO_Working_TRACK_FEATURE.shp` (precisa de `pyshp`, `pyproj` e `shapely`) e suba o arquivo. O site passa a usar o traçado novo na próxima atualização.
- **Uma execução falhou:** o GitHub manda e-mail ao dono do repositório. O site continua com os dados do dia anterior. Se mais da metade dos marcos ficar sem dado, a publicação do dia é cancelada para não substituir a base boa por uma incompleta.

## Plano pago da Open-Meteo

O plano gratuito da Open-Meteo é para uso não comercial. Se a empresa assinar o plano pago:

1. Vá em **Settings → Secrets and variables → Actions → New repository secret**.
2. Nome `OPEN_METEO_API_KEY`, valor = a chave da sua conta.

O script passa a usar os endereços `customer-…open-meteo.com` com a chave. Confira na conta da Open-Meteo se os endereços são esses; se forem outros, ajuste `URL_HISTORICO` e `URL_PREVISAO` no script.

## Cuidados

- **Dados públicos.** O repositório e o site ficam abertos na internet, incluindo coordenadas dos marcos e nomes de SB.
- **Pausa automática.** Em repositório público, o GitHub pode desativar o agendamento depois de um período sem nenhuma alteração no repositório. Se isso acontecer, ele avisa por e-mail; basta reativar em **Actions**.
- **Limites da API gratuita.** Os servidores do GitHub são compartilhados, então a Open-Meteo pode responder "muitas requisições" (HTTP 429). O script tenta de novo algumas vezes e registra o que falhar na aba LOG do Excel.
- **Dono da conta.** Prefira criar o repositório numa conta ou organização da equipe, para o processo não depender de uma pessoa.

## Método

- Chuva diária por marco = `precipitation_sum` da Open-Meteo no ponto do marco.
- Dias passados vêm do histórico (`archive-api`). Os dias recentes que o histórico ainda não publicou vêm da previsão do modelo e ficam marcados com FONTE = PREVISAO_MODELO. Hoje em diante, TIPO = PROJEÇÃO.
- Dia sem valor fica vazio, nunca zero.
- Subdivisão, gerência e corredor = média dos marcos ponderada pela extensão `|KMI − KMF|`.
- SB = média dos marcos ponderada pelos km de sobreposição entre o trecho do marco e a SB. SBs de mesmo nome nas linhas paralelas (L1/L2) são unidas.

Dados meteorológicos: [Open-Meteo.com](https://open-meteo.com/), licença CC BY 4.0.
- **Mancha de chuva do mapa:** o script também busca uma grade de pontos a cada 0,25° (~27 km) até 80 km da via (`scripts/grade_chuva.py`). A cada dia refaz os últimos 31 dias e a previsão, e busca mais 30 dias de histórico antigo, até chegar em jan/25. Se a grade falhar, o resto do site atualiza normalmente.
