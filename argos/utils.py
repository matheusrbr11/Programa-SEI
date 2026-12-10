"""Funções puras e utilitárias reutilizáveis (DRY)."""

from __future__ import annotations
from selenium.common.exceptions import WebDriverException, NoSuchElementException
from selenium.webdriver.common.by import By
from jupiter.seilibrary_xpaths import xpaths_pagina_inicial
from pathlib import Path
import pdfplumber
import automaweb
import time
import re

from .config import MESES, PASTA_GR
from .log import log

def navegador_perdido(exc: BaseException) -> bool:
    """Verifica se a exceção (ou alguma na sua cadeia de causas) indica que o
    navegador/sessão morreu."""
    vista = set()
    atual = exc
    while atual is not None and id(atual) not in vista:
        if isinstance(atual, WebDriverException) and not isinstance(atual, NoSuchElementException):
            return True
        vista.add(id(atual))
        atual = atual.__cause__ or atual.__context__
    return False


def sessao_siafe_viva(siafe) -> bool:
    """Confirma se a sessão do driver ainda responde, consultando ``window_handles``."""
    try:
        _ = siafe.driver.window_handles
        return True
    except Exception:
        return False


def sessao_sei_viva(sei) -> bool:
    """Confirma se a sessão do driver do SEI ainda responde, consultando ``window_handles``."""
    try:
        _ = sei.driver.window_handles
        return True
    except Exception:
        return False


def sei_fora_da_tela_de_trabalho(sei) -> bool:
    """Indica se a janela do SEI perdeu a barra superior com a pesquisa rápida, como
    quando a sessão cai e o SEI volta para a tela de login. Navegador que não responde
    retorna False: esse caso é tratado por ``navegador_perdido``/``sessao_sei_viva``."""
    try:
        sei.driver.switch_to.default_content()
        return not sei.driver.find_elements(By.XPATH, xpaths_pagina_inicial.pesquisa_rapida)
    except Exception:
        return False


def mensagem_curta(e: Exception) -> str:
    """Reduz uma exceção a uma única linha."""
    primeira_linha = str(e).strip().splitlines()[0] if str(e).strip() else type(e).__name__
    # o Selenium costuma gerar só "Message:" (sem texto): nesse caso mostra o tipo da exceção, em vez de uma mensagem vazia
    texto = re.sub(r"^Message:\s*", "", primeira_linha).rstrip()
    return texto or type(e).__name__


def buscar_regex(texto: str, padrao: str, grupo: int = 1, flags: int = re.IGNORECASE) -> str | None:
    """Busca regex seguro. Retorna o grupo especificado ou None."""
    if not texto:
        return None
    m = re.search(padrao, texto, flags)
    return m.group(grupo) if m else None


def formatar_moeda(valor: float) -> str:
    """Formata float para moeda brasileira (1.234,56)."""
    return f"{valor:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def normalizar_cnpj(cnpj_raw: str | None) -> str | None:
    """Normaliza CNPJ: remove não-dígitos, valida 14 dígitos, formata."""
    if not cnpj_raw:
        return None
    digitos = re.sub(r"\D", "", cnpj_raw)
    if len(digitos) != 14:
        return None
    return f"{digitos[:2]}.{digitos[2:5]}.{digitos[5:8]}/{digitos[8:12]}-{digitos[12:]}"


def normalizar_processo_judicial(valor: str | None) -> str | None:
    """Limpa e valida número CNJ (14 a 20 dígitos)."""
    if not valor:
        return None
    digitos = re.sub(r"\D", "", valor)
    if len(digitos) < 14:
        return None
    if len(digitos) == 20:
        return (
            f"{digitos[:7]}-{digitos[7:9]}.{digitos[9:13]}."
            f"{digitos[13]}.{digitos[14:16]}.{digitos[16:]}"
        )
    return digitos


def converter_data_por_extenso(data_str: str | None) -> str | None:
    """Converte '5 de agosto de 2024' -> '05/08/2024'."""
    if not data_str:
        return None
    m = re.match(r"(\d{1,2})\s*de\s+(\w+)\s+de\s+(\d{4})", data_str.strip(), re.IGNORECASE)
    if not m:
        return None
    dia, mes_nome, ano = m.groups()
    mes = MESES.get(mes_nome.lower())
    if not mes:
        return None
    return f"{int(dia):02d}/{mes}/{ano}"


def converter_valor_moeda(valor_str: str | None) -> float | None:
    """Converte string monetária brasileira para float."""
    if not valor_str:
        return None
    try:
        return float(valor_str.replace(".", "").replace(",", "."))
    except ValueError:
        log.error(f"Não foi possível converter o valor '{valor_str}' para float.", exc_info=True)
        return None


def extrair_texto_pdf(caminho_pdf: str) -> str:
    """Extrai texto de todas as páginas de um PDF."""
    texto = ""
    try:
        with pdfplumber.open(caminho_pdf) as pdf:
            for pagina in pdf.pages:
                texto += (pagina.dedupe_chars().extract_text() or "") + "\n"
    except Exception as e:
        log.error(f"Erro ao extrair texto do PDF {caminho_pdf}: {mensagem_curta(e)}", exc_info=True)
    return texto


def aguardar_novo_pdf(pasta: Path, arquivos_antes: set[Path], timeout: int = 30) -> Path | None:
    """Aguarda surgimento de novo PDF na pasta de downloads."""
    novo_pdf: Path | None = None
    tamanho_anterior = -1
    for _ in range(timeout):
        if novo_pdf is None:
            novos = set(pasta.glob("*.pdf")) - arquivos_antes
            if novos:
                novo_pdf = list(novos)[0]
                tamanho_anterior = novo_pdf.stat().st_size
                time.sleep(1)
                continue
        else:
            tamanho_atual = novo_pdf.stat().st_size
            if tamanho_atual == tamanho_anterior:
                return novo_pdf
            tamanho_anterior = tamanho_atual
        time.sleep(1)
    log.warning("Nenhum PDF novo detectado na pasta Downloads.")
    return None


_cache_pasta_gr: list[str] | None = None


def _listar_arquivos(diretorio: Path, extensao: str) -> list[str]:
    """Lista arquivos recursivamente. Para PASTA_GR, cacheia em memória
    pelo tempo de vida do processo."""
    global _cache_pasta_gr
    if diretorio == PASTA_GR:
        if _cache_pasta_gr is None:
            _cache_pasta_gr = automaweb.listar_recursivo(diretorio=str(diretorio), extensao=extensao)
        return _cache_pasta_gr
    return automaweb.listar_recursivo(diretorio=str(diretorio), extensao=extensao)


def _registrar_arquivo_pasta_gr(caminho: str) -> None:
    """Registra um arquivo recem-gravado em PASTA_GR, mantendo o cache coerente."""
    if _cache_pasta_gr is not None:
        _cache_pasta_gr.append(str(caminho))


def localizar_arquivo_em_disco(
    diretorio: Path,
    *,
    nome_igual: str | None = None,
    substring: str | None = None,
    extensao: str = ".pdf",
) -> str | None:
    """Busca recursiva de arquivo por critérios flexíveis."""
    lista = _listar_arquivos(diretorio, extensao)
    for arq in lista:
        path = Path(arq)
        if nome_igual and path.stem == nome_igual:
            return arq
        if substring and substring in path.name:
            return arq
    return None


def localizar_gr_em_disco(num_documento: str | None = None) -> str | None:
    """Wrapper específico para GRs. Só busca por número de documento."""
    if num_documento:
        return localizar_arquivo_em_disco(PASTA_GR, substring=num_documento)
    return None


def localizar_comprovante_em_disco(conta_judicial: str) -> str | None:
    """Wrapper específico para comprovantes BB."""
    return localizar_arquivo_em_disco(PASTA_GR, nome_igual=conta_judicial)


def mover_gr_para_destino(arquivo_baixado: Path, num_doc: str, valor: float) -> str:
    """Renomeia e move GR para a pasta definitiva."""
    valor_fmt = formatar_moeda(float(valor))
    caminho_final = PASTA_GR / f"{num_doc} - R$ {valor_fmt}.pdf"
    automaweb.mover_arquivo(str(arquivo_baixado), str(caminho_final))
    _registrar_arquivo_pasta_gr(str(caminho_final))
    return str(caminho_final)
