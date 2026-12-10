"""Integrações externas comuns aos dois fluxos: Banco do Brasil, SIAFE e helpers
de interação com o SEI.

O que depende do fluxo (contas processadas, ordem dos extratores, campos a
complementar) chega por parâmetro; os ``services.py`` de cada fluxo fixam esses
parâmetros e acrescentam o que é só deles (despacho, SharePoint)."""

from __future__ import annotations

from selenium.webdriver.common.print_page_options import PrintOptions
from datetime import datetime, timedelta
from contextlib import closing
from num2words import num2words
from typing import Callable, Iterable
from pathlib import Path
import tempfile
import sqlite3
import base64
import re

from jupiter import Siafe, SEI
import automaweb

from .config import (
    URL_BB, URL_SIAFE, CAMINHO_DRIVER_EDGE, CAMINHO_HERMES, PASTA_GR,
    NOME_PDF_PGE, CNPJ_PRINCIPAL, CNPJ_ALTERNATIVO, CODIGO_UG_SIAFE,
    NOME_TITULO_GR, NOME_TITULO_COMPROVANTE_BB, NOME_TITULO_COMPROVANTE_DJO,
)
from .extractors import ExtratorComprovante, ExtratorAgendamento
from .core import (
    ErroSEI, ErroSIAFE, ErroBB, ErroLoginSiafe, ErroExtracao, ErroValidacao,
    ErroDownload, ErroDadosNaoLocalizadosBB, ErroGRInvalida,
)
from .log import log
from .repositorio import conectar_somente_leitura
from .utils import (
    buscar_regex,
    extrair_texto_pdf,
    localizar_comprovante_em_disco,
    aguardar_novo_pdf,
    mover_gr_para_destino,
    mensagem_curta,
    navegador_perdido,
    formatar_moeda,
    _registrar_arquivo_pasta_gr,
)

# ---------------------------------------------------------------------------
# Banco do Brasil — download de comprovantes
# ---------------------------------------------------------------------------
XPATHS_MENSAGEM_ERRO_BB = (
    '//*[contains(@id,"mensagens")]',
    '//*[contains(@id,"mensagem")]',
    '//*[contains(@class,"mensagem-erro")]',
    '//*[contains(@class,"erro")]',
    '//*[contains(@class,"alert")]',
)

def _capturar_mensagem_erro_bb(nav) -> str | None:
    """Tenta ler a mensagem de validação exibida pelo BB (conta/CNPJ/data incorretos)."""
    for xpath in XPATHS_MENSAGEM_ERRO_BB:
        try:
            if nav.verifica_existe(xpath, timeout=1):
                texto = nav.obter_texto(xpath).strip()
                if texto:
                    return texto
        except Exception:
            continue
    return None


_cache_contabilizacoes: list[dict] | None = None


def _listar_contabilizacoes() -> list[dict]:
    """Lê a tabela contabilizacoes uma vez e cacheia em memória pelo tempo de vida do processo."""
    global _cache_contabilizacoes
    if _cache_contabilizacoes is None:
        if not CAMINHO_HERMES.exists():
            _cache_contabilizacoes = []
        else:
            try:
                with closing(conectar_somente_leitura(CAMINHO_HERMES)) as con:
                    con.row_factory = sqlite3.Row
                    cursor = con.execute(
                        "SELECT id, num_documento, valor, observacao, data FROM contabilizacoes"
                    )
                    _cache_contabilizacoes = [dict(r) for r in cursor.fetchall()]
            except sqlite3.Error as e:
                log.error(f"Erro de Banco de dados: {e}", exc_info=True)
                _cache_contabilizacoes = []
    return _cache_contabilizacoes


def _buscar_data_pagamento_por_conta(conta_judicial: str) -> str | None:
    """Busca em contabilizacoes (somente leitura) a 'Data do Pagamento' de um
    resgate já contabilizado para a conta judicial informada."""
    if not conta_judicial:
        return None

    row = next(
        (r for r in _listar_contabilizacoes() if conta_judicial in (r["observacao"] or "")),
        None,
    )
    if not row:
        return None

    data_pagamento = buscar_regex(
        row["observacao"],
        r"Data\s+do\s+Pagamento[\s.]*:?\s*(\d{2}/\d{2}/\d{4})",
    )
    return data_pagamento


def _cnpj_alternativo_bb(cnpj: str) -> str | None:
    """Retorna o outro CNPJ do Estado usado na consulta BB (ver
    ``CNPJ_PRINCIPAL``/``CNPJ_ALTERNATIVO``), ou None se o CNPJ informado
    não for nenhum dos dois conhecidos (não há alternativa a tentar)."""
    cnpj_normalizado = re.sub(r"\D", "", cnpj or "")
    if cnpj_normalizado == re.sub(r"\D", "", CNPJ_PRINCIPAL):
        return CNPJ_ALTERNATIVO
    if cnpj_normalizado == re.sub(r"\D", "", CNPJ_ALTERNATIVO):
        return CNPJ_PRINCIPAL
    return None


def _resumo_erro_bb(erro: str | None) -> str:
    """Resume a mensagem do BB para o log: 'ERRO=0032-(C110/032) Dados não localizados p/ conta…' -> 'código 0032'."""
    m = re.search(r"ERRO=(\d+)", erro or "")
    return f"código {m.group(1)}" if m else (erro or "dados inválidos")


def _tentar_resgate_bb(nav, conta_judicial: str, cnpj: str, data_alvara: str) -> str | None:
    """Uma tentativa de consulta de resgate no BB. Retorna mensagem de erro, se houver."""
    data_inicio = datetime.strptime(data_alvara, "%d/%m/%Y")
    data_fim = (data_inicio + timedelta(days=30)).strftime("%d/%m/%Y")

    nav.verifica_clicavel('//*[@id="formulario:tipoPessoa:1"]', timeout=5)
    nav.clicar('//*[@id="formulario:tipoPessoa:1"]')
    nav.digitar('//*[@id="formulario:contaJudicial"]', conta_judicial)
    nav.digitar('//*[@id="formulario:cnpjPessoaAux"]', cnpj)
    nav.digitar('//*[@id="formulario:dtPagamento"]', data_alvara)
    nav.digitar('//*[@id="formulario:dtPagamento2"]', data_fim)
    nav.clicar('//*[@id="formulario:btnContinuar"]')

    if not nav.verifica_existe('//*[@id="tblResgate"]/tbody/tr/td[1]/input', timeout=8):
        mensagem = _capturar_mensagem_erro_bb(nav)
        return mensagem or "dados inválidos"
    return None


def baixar_comprovante_bb(dados_oficio: dict) -> Path:
    """Localiza o comprovante na PASTA_GR ou navega no site do BB para obtê-lo."""
    data_alvara = dados_oficio.get("data_alvara")
    conta_judicial = dados_oficio.get("conta_judicial")
    cnpj = dados_oficio.get("cnpj")

    if not all([data_alvara, conta_judicial, cnpj]):
        raise ErroValidacao("Dados insuficientes para consulta BB.")

    caminho_em_disco = localizar_comprovante_em_disco(conta_judicial)
    if caminho_em_disco:
        log.info(f"Comprovante já disponível para conta judicial '{conta_judicial}'.")
        return Path(caminho_em_disco)

    try:
        datetime.strptime(data_alvara, "%d/%m/%Y")
    except (ValueError, TypeError) as e:
        raise ErroValidacao(f"Data inválida para consulta BB: {data_alvara} — {e}") from e

    nav = automaweb.Navegador()
    try:
        nav.abrir_driver_undetected(caminho_driver=CAMINHO_DRIVER_EDGE)
        nav.abrir_url(URL_BB)

        erro = _tentar_resgate_bb(nav, conta_judicial, cnpj, data_alvara)
        if erro:
            log.warning(f"BB não retornou resgate para a conta judicial {conta_judicial} ({_resumo_erro_bb(erro)})")

            data_fallback = _buscar_data_pagamento_por_conta(conta_judicial)
            data_fallback = data_fallback if data_fallback != data_alvara else None
            cnpj_fallback = _cnpj_alternativo_bb(cnpj)

            tentativas = [
                (cnpj_fallback, data_alvara),
                (cnpj, data_fallback),
                (cnpj_fallback, data_fallback),
            ]
            for cnpj_tentativa, data_tentativa in tentativas:
                if not erro:
                    break
                if not cnpj_tentativa or not data_tentativa:
                    continue
                log.info(
                    f"Tentando novamente para conta {conta_judicial} com "
                    f"CNPJ {cnpj_tentativa} e data {data_tentativa}."
                )
                nav.abrir_url(URL_BB)
                erro = _tentar_resgate_bb(nav, conta_judicial, cnpj_tentativa, data_tentativa)

            if erro:
                raise ErroDadosNaoLocalizadosBB(
                    f"BB não localizou dados da conta judicial {conta_judicial} ({_resumo_erro_bb(erro)})"
                )

        nav.clicar('//*[@id="tblResgate"]/tbody/tr/td[1]/input')
        nav.clicar('//*[@id="formulario:btnContinuar"]')
        nav.clicar('//*[@id="tblFinalidade"]/tbody/tr[1]/td[1]/input')
        nav.clicar('//*[@id="formulario:btnContinuar"]')
        nav.clicar('//*[@id="formulario:botaoPdf"]')

        caminho_comprovante = PASTA_GR / f"{conta_judicial}.pdf"
        pdf_base64 = nav.driver.print_page(PrintOptions())
        with open(caminho_comprovante, "wb") as f:
            f.write(base64.b64decode(pdf_base64))
        _registrar_arquivo_pasta_gr(str(caminho_comprovante))

        return caminho_comprovante

    except ErroDownload:
        raise
    except Exception as e:
        raise ErroBB(f"Erro durante navegação no site do BB: {mensagem_curta(e)}") from e
    finally:
        if getattr(nav, "driver", None) is not None:
            try:
                nav.driver.quit()
            except Exception as e:
                log.warning(f"Erro ao fechar driver BB: {e}")


def consultar_conta_judicial(lista_dados: list[dict], contas: Iterable[str]) -> dict | None:
    """
    Para cada conjunto de dados (conta judicial, CNPJ, data), tenta obter
    o comprovante do BB (do disco ou baixando) e extrair seus dados. Prefere o
    comprovante cuja conta está em ``contas`` (as processadas pelo fluxo).
    """
    extratores_resgate_bb = (ExtratorComprovante, ExtratorAgendamento)

    ultimo_dado_valido = None

    for dados_oficio in lista_dados:
        conta_judicial = dados_oficio.get("conta_judicial")
        if not conta_judicial:
            continue

        try:
            caminho_comprovante = baixar_comprovante_bb(dados_oficio)
        except (ErroBB, ErroDownload, ErroValidacao) as e:
            if navegador_perdido(e):
                raise
            motivo = mensagem_curta(e)
            if str(conta_judicial) in motivo:
                log.warning(f"Comprovante não obtido: {motivo}")
            else:
                log.warning(f"Comprovante não obtido para a conta judicial {conta_judicial}: {motivo}")
            continue

        texto_comprovante = extrair_texto_pdf(str(caminho_comprovante))
        extrator = next(
            (e for e in extratores_resgate_bb if e.pode_extrair(texto_comprovante)), None
        )
        if not texto_comprovante.strip() or extrator is None:
            log.warning(f"Comprovante para {conta_judicial} não contém o título esperado.")
            continue

        dados = extrator.extrair(texto_comprovante, contas)
        if not dados:
            log.warning(f"Não foi possível extrair dados do comprovante de {conta_judicial}")
            continue

        dados["caminho_comprovante"] = str(caminho_comprovante)
        dados["conta_judicial"] = conta_judicial
        dados["cnpj"] = dados_oficio.get("cnpj")
        dados["data_alvara"] = dados_oficio.get("data_alvara")
        # dados do documento de origem (o despacho do DJ usa; o CC ignora)
        dados["reu"] = dados_oficio.get("reu")
        dados["titulo_documento"] = dados_oficio.get("titulo_documento")
        dados["numero_documento"] = dados_oficio.get("numero_documento") or dados.get("numero_documento")

        if not dados["titulo_documento"] and dados["numero_documento"] and dados["numero_documento"].upper().endswith("OF"):
            dados["titulo_documento"] = "Ofício"

        if dados.get("conta") in contas:
            return dados

        ultimo_dado_valido = dados

    return ultimo_dado_valido


# ---------------------------------------------------------------------------
# SIAFE — download de Guias de Recolhimento
# ---------------------------------------------------------------------------
def buscar_gr_no_banco(num_judicial: str, valor_pesquisa: float, data_pagamento: str) -> dict | None:
    """Consulta a tabela contabilizacoes (somente leitura, cacheada em memoria) no hermes.db.

    Um lançamento único do processo judicial só serve se o valor conferir (com 1 centavo
    de tolerância); havendo vários, exige valor e data. None leva à busca no SIAFE."""
    candidatas = [
        row for row in _listar_contabilizacoes()
        if row["num_documento"] is not None and num_judicial in (row["observacao"] or "")
    ]
    if not candidatas:
        return None

    if len(candidatas) == 1:
        unica = candidatas[0]
        if unica["valor"] is not None and round(abs(unica["valor"] - valor_pesquisa), 2) <= 0.01:
            return unica
        log.warning(
            f"GR {unica['num_documento']} da base de contabilizações ignorada: o valor não confere "
            f"com R$ {formatar_moeda(valor_pesquisa)}."
        )
        return None

    for row in candidatas:
        if row["valor"] == valor_pesquisa and row["data"] == data_pagamento:
            return row
    return None


def abrir_sessao_siafe(
    siafe: Siafe,
    versao_siafe: int,
    siafe_usuario: str,
    siafe_senha: str,
    ano_doc: int | str,
) -> None:
    """Navega e autentica uma sessão do SIAFE para a combinação (versao_siafe, ano_doc)."""
    if versao_siafe not in URL_SIAFE:
        raise ErroSIAFE(f"Versão SIAFE inválida: {versao_siafe}")

    # logar_siafe já navega pra URL de login internamente.
    if not siafe.logar_siafe(versao_siafe, siafe_usuario, siafe_senha, ano_doc):
        raise ErroLoginSiafe("Erro no login SIAFE.")


def motivo_gr_invalida(caminho_pdf: str | Path) -> str | None:
    """Confere no próprio PDF se a GR não serve ("está anulada" ou "é de estorno"; None se serve).
    Cobre GRs já baixadas e o caso de a tabela do SIAFE não permitir identificá-las."""
    texto = extrair_texto_pdf(str(caminho_pdf))
    if re.search(r"DOCUMENTO\s+ANULADO\s+EM", texto, re.IGNORECASE):
        return "está anulada"
    # rótulos numa linha e valores na seguinte: "<domicílio bancário> Sim <valor líquido>"
    if re.search(r"Estorno\s+Valor\s+L[íi]quido\s*\n[^\n]*\bSim\s+[\d.]+,\d{2}", texto, re.IGNORECASE):
        return "é de estorno"
    return None


def _consultar_e_baixar_gr(siafe: Siafe, valor: float, acao_consulta: Callable[[Siafe], str | None]) -> str | None:
    """Executa uma consulta (ja logada) e move o PDF baixado para PASTA_GR. Levanta
    ``ErroGRInvalida`` se só houver GR anulada ou de estorno; um PDF assim é descartado."""
    pasta_downloads = Path.home() / "Downloads"
    arquivos_antes = set(pasta_downloads.glob("*.pdf"))

    num_doc = acao_consulta(siafe)
    if not num_doc:
        if siafe.gr_ignoradas:
            raise ErroGRInvalida(f"Só há GR anulada ou de estorno no SIAFE: {', '.join(siafe.gr_ignoradas)}.")
        log.warning("Consulta SIAFE não retornou número de documento.")
        return None

    arquivo_baixado = aguardar_novo_pdf(pasta_downloads, arquivos_antes)
    if not arquivo_baixado:
        return None

    motivo = motivo_gr_invalida(arquivo_baixado)
    if motivo:
        arquivo_baixado.unlink(missing_ok=True)
        raise ErroGRInvalida(f"A GR {num_doc} {motivo} no SIAFE.")

    return mover_gr_para_destino(arquivo_baixado, num_doc, valor)


def baixar_gr_no_siafe(siafe: Siafe, registro: dict, *, primeira_consulta: bool = True) -> str | None:
    """Download de GR quando já se conhece o num_documento (a partir de 2025).

    Espera uma sessão ``siafe`` já aberta e autenticada (ver ``abrir_sessao_siafe``)
    para a versão/ano corretos.
    """
    try:
        num_doc = registro["num_documento"]

        def consulta_por_registro(siafe: Siafe) -> str | None:
            return num_doc if siafe.consultar_GR_numDoc(
                num_doc, CODIGO_UG_SIAFE, primeira_consulta=primeira_consulta,
            ) else None

        return _consultar_e_baixar_gr(siafe, registro["valor"], consulta_por_registro)
    except Exception as e:
        raise ErroSIAFE(f"Erro no download SIAFE: {mensagem_curta(e)}") from e


def baixar_gr_siafe_por_valor(
    siafe: Siafe,
    valor_pesquisa: float,
    versao_siafe: int,
    data_pagamento: str | None = None,
    *,
    primeira_consulta: bool = True,
) -> str | None:
    """Download de GR via consulta por valor (anos 2016-2024), tentando o
    valor exato e, se não achar, uma tentativa a mais com +R$ 0,01. GRs anuladas
    ou de estorno não contam como encontradas.

    Espera uma sessão ``siafe`` já aberta e autenticada (ver ``abrir_sessao_siafe``)
    para a versão/ano corretos.
    """
    try:
        def consulta(siafe: Siafe, *, valor: float, primeira: bool) -> str | None:
            return siafe.consultar_GR_valor(
                valor, versao_siafe, CODIGO_UG_SIAFE, data_pagamento=data_pagamento,
                primeira_consulta=primeira,
            )

        invalida_no_valor_exato = None
        try:
            resultado = _consultar_e_baixar_gr(
                siafe, valor_pesquisa, lambda s: consulta(s, valor=valor_pesquisa, primeira=primeira_consulta),
            )
        except ErroGRInvalida as e:
            log.warning(f"{e} Tentando com +R$ 0,01.")
            invalida_no_valor_exato = e
            resultado = None
        if resultado:
            return resultado

        erro_consulta = getattr(siafe, "erro_consulta_GR", None)
        if erro_consulta: # a consulta falhou (não é GR ausente): tentar +R$ 0,01 só repetiria o erro
            raise ErroSIAFE(f"a consulta de GR falhou no SIAFE ({erro_consulta})")

        valor_mais_um_centavo = round(valor_pesquisa + 0.01, 2)
        resultado = _consultar_e_baixar_gr(
            siafe, valor_mais_um_centavo, lambda s: consulta(s, valor=valor_mais_um_centavo, primeira=False),
        )
        if resultado:
            log.warning(
                f"GR encontrada com +R$ 0,01 (calculado: R$ {valor_pesquisa:,.2f}, "
                f"encontrado: R$ {valor_mais_um_centavo:,.2f})."
            )
            return resultado

        if invalida_no_valor_exato:
            raise invalida_no_valor_exato
        return None
    except Exception as e:
        raise ErroSIAFE(f"Erro no download SIAFE: {mensagem_curta(e)}") from e


# ---------------------------------------------------------------------------
# SEI — helpers reutilizáveis de interação
# ---------------------------------------------------------------------------
def baixar_e_extrair_texto(sei: SEI, nome_doc: str) -> str:
    """Baixa documento do SEI e extrai o texto do PDF.

    O arquivo vai para uma pasta temporária exclusiva, apagada em seguida: o programa
    roda de uma pasta de rede, e um nome fixo nela misturaria os documentos de
    usuários que estivessem executando ao mesmo tempo."""
    try:
        with tempfile.TemporaryDirectory(prefix="argos_", ignore_cleanup_errors=True) as pasta:
            caminho_baixado = sei.baixar_documento(nome_doc, pasta_destino=pasta)
            if not caminho_baixado:
                raise ErroSEI(f"[{nome_doc}] Download falhou.")

            texto_pdf = extrair_texto_pdf(str(caminho_baixado))

        if not texto_pdf.strip():
            raise ErroExtracao(f"[{nome_doc}] PDF sem texto extraível.")

        return texto_pdf
    except (ErroSEI, ErroExtracao):
        raise
    except Exception as e:
        raise ErroSEI(f"[{nome_doc}] Erro inesperado: {mensagem_curta(e)}") from e


def _extrair_reu_avulso(texto: str) -> str | None:
    """Fallback pra pegar o réu de documentos que não batem nenhum extrator
    (ex.: CDA da PGE), que trazem só 'Nome: ... CPF/CNPJ: ...'."""
    reu = buscar_regex(texto, r"Nome\s*:\s*([^\n]+?)\s+CPF/CNPJ\s*:")
    return reu.strip() if reu else None


def encontrar_dados_em_anexos(
    sei: SEI,
    candidatos: list[str],
    extrair_dados: Callable[[str], dict | None],
    contas: Iterable[str],
    campos_complementaveis: Iterable[str] = (),
) -> dict | None:
    """Itera pelos candidatos até encontrar dados do comprovante, extraídos com
    ``extrair_dados`` (a ordem de extratores do fluxo).

    Depois de encontrar o documento com uma conta de ``contas``, continua
    percorrendo os demais anexos só enquanto faltar algum dos
    ``campos_complementaveis`` (ex.: réu/título/número quando essas
    informações estão espalhadas em anexos diferentes do processo, como uma
    CDA separada do Ofício/Alvará). Sem campos a complementar, para no
    primeiro documento com a conta."""
    prioritarios = [n for n in candidatos if NOME_PDF_PGE in n]
    restantes = [n for n in candidatos if NOME_PDF_PGE not in n]
    dado_alternativo = None
    dado_principal = None
    reu_avulso_encontrado = None

    def faltantes() -> list[str]:
        return [c for c in campos_complementaveis if not dado_principal.get(c)]

    for nome_doc in prioritarios + restantes:
        log.info(f"Buscando dados em: '{nome_doc}'...")
        try:
            texto_pdf = baixar_e_extrair_texto(sei, nome_doc)
        except (ErroSEI, ErroExtracao) as e:
            if navegador_perdido(e):
                raise
            motivo = mensagem_curta(e)
            if f"[{nome_doc}]" in motivo:
                log.warning(f"  Pulando {motivo}")
            else:
                log.warning(f"  [{nome_doc}] Pulando ({motivo}).")
            continue

        dados = extrair_dados(texto_pdf)
        if not dados:
            reu_avulso = _extrair_reu_avulso(texto_pdf)
            if reu_avulso:
                if dado_principal is not None and not dado_principal.get("reu"):
                    dado_principal["reu"] = reu_avulso
                elif dado_principal is None and not reu_avulso_encontrado:
                    reu_avulso_encontrado = reu_avulso
            else:
                log.warning(f"  [{nome_doc}] Nenhum dado reconhecido.")
            continue

        if dado_principal is None and dados.get("conta") in contas:
            log.info(f"  [{nome_doc}] Dados encontrados.")
            dado_principal = dados
            if not dado_principal.get("reu") and reu_avulso_encontrado:
                dado_principal["reu"] = reu_avulso_encontrado
            if not faltantes():
                break
            continue

        if dado_principal is not None:
            for campo in faltantes():
                if dados.get(campo):
                    dado_principal[campo] = dados[campo]
            if not faltantes():
                break
            continue

        dado_alternativo = dados

    if dado_principal is not None and not dado_principal.get("reu") and reu_avulso_encontrado:
        dado_principal["reu"] = reu_avulso_encontrado

    return dado_principal or dado_alternativo


def extrair_dados_comprovante_do_processo(sei: SEI, nome_comprovante: str, contas: Iterable[str]) -> dict | None:
    """Quando o comprovante já existe no processo, extrai diretamente."""
    log.info(f"Comprovante já presente no processo ('{nome_comprovante}'). Extraindo...")
    texto_pdf = baixar_e_extrair_texto(sei, nome_comprovante)
    return ExtratorComprovante.extrair(texto_pdf, contas)


def valor_por_extenso(valor_float: float) -> str:
    try:
        valor_por_extenso = num2words(valor_float, lang="pt_BR", to="currency")
        return valor_por_extenso.replace("catorze", "quatorze")
    except Exception:
        return "valor por extenso não calculado"


def mapear_estado_documentos(sei: SEI, processo: str) -> dict:
    """Mapeia a árvore de documentos do SEI e retorna flags de estado.

    Inclui a flag ``acessivel``: False quando o processo não está mais na
    caixa da coordenadoria (botão 'Incluir Documento' ausente), indicando
    que não é possível interagir com ele (anexar, despachar etc)."""
    try:
        try:
            sei.sair_iframe()
        except Exception:
            pass
        if not sei.pesquisar_processo(processo):
            raise ErroSEI(f"Processo {processo} não foi aberto pela pesquisa do SEI.")
        if not sei.expandir_pastas(): # árvore incompleta faria um documento existente parecer ausente
            raise ErroSEI("Nem todas as pastas da árvore abriram; a árvore pode estar incompleta.")

        try:
            acessivel = sei.processo_acessivel()
        except Exception as e:
            if navegador_perdido(e):
                raise
            acessivel = False

        if not acessivel:
            return {
                "lista_nomes": [],
                "tem_gr": False,
                "tem_comprovante": False,
                "tem_comprovante_djo": False,
                "tem_despacho_apos_gr": False,
                "acessivel": False,
            }

        lista_nomes = sei.listar_documentos() # só os nomes: não precisa abrir cada documento

        tem_gr = any(NOME_TITULO_GR in nome for nome in lista_nomes)
        tem_comprovante = any(NOME_TITULO_COMPROVANTE_BB in nome for nome in lista_nomes)
        tem_comprovante_djo = any(NOME_TITULO_COMPROVANTE_DJO in nome for nome in lista_nomes)

        idx_gr = next(
            (i for i, n in enumerate(lista_nomes) if NOME_TITULO_GR in n), None
        )
        tem_despacho_apos_gr = idx_gr is not None and any(
            "Despacho" in n for n in lista_nomes[idx_gr + 1 :]
        )

        return {
            "lista_nomes": lista_nomes,
            "tem_gr": tem_gr,
            "tem_comprovante": tem_comprovante,
            "tem_comprovante_djo": tem_comprovante_djo,
            "tem_despacho_apos_gr": tem_despacho_apos_gr,
            "acessivel": True,
        }
    except Exception as e:
        raise ErroSEI(f"Não foi possível mapear os documentos da árvore: {e}") from e
