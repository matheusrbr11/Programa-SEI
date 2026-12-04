"""Persistência — Repository Pattern, acesso à tabela ``processos`` no argos.db,
o banco próprio do programa. O hermes.db é só lido (``conectar_somente_leitura``).

Cada processo tem uma única modalidade ('cc' ou 'dj'). O processo só aparece
nos dois fluxos se alguém o colocou no marcador errado; ver ``upsert``."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
import sqlite3

from .config import CAMINHO_ARGOS
from .log import log
from .pendencias import CATEGORIA_POR_STATUS, STATUS_RESOLVIDO, categoria_da_pendencia

TABELA = "processos"
STATUS_IGNORADO = "ignorado"
# despacho incluído sem formatação confirmada: fora das Etapas 1 e 2 até revisão manual
STATUS_REVISAR_DESPACHO = "revisar_despacho"
FORMATO_DATA_HORA = "%Y-%m-%d %H:%M:%S"


def _agora() -> str:
    return datetime.now().strftime(FORMATO_DATA_HORA)

# Colunas comuns às duas modalidades (além de id, processo, modalidade e status), na ordem da tabela.
# Colunas "INTEGER DEFAULT 0" são flags: gravadas como 0 quando não informadas.
COLUNAS_BASE: tuple[tuple[str, str], ...] = (
    ("conta", "TEXT"),
    ("conta_judicial", "TEXT"),
    ("processo_judicial", "TEXT"),
    ("data_pagamento", "TEXT"),
    ("ano", "INTEGER"),
    ("valor_pesquisa", "REAL"),
    ("caminho_comprovante", "TEXT"),
    ("caminho_gr", "TEXT"),
    ("num_doc", "TEXT"),
    ("cnpj", "TEXT"),
    ("data_alvara", "TEXT"),
    ("tem_gr", "INTEGER DEFAULT 0"),
    ("tem_comprovante", "INTEGER DEFAULT 0"),
    ("tem_despacho_apos_gr", "INTEGER DEFAULT 0"),
    ("usuario_resposta", "TEXT"),
    ("data_hora_resposta", "TEXT"),
    ("tempo_resposta", "REAL"),
    ("motivo_pendencia", "TEXT"),
    ("data_pendencia", "TEXT"),
)

# Colunas que só uma modalidade preenche; nas outras ficam nulas (ou 0, se flag)
COLUNAS_POR_MODALIDADE: dict[str, tuple[tuple[str, str], ...]] = {
    "cc": (),
    "dj": (  # dados do despacho e do Comprovante DJO
        ("valor_resgate", "REAL"),
        ("valor_30", "REAL"),
        ("caminho_comprovante_djo", "TEXT"),
        ("reu", "TEXT"),
        ("titulo_documento", "TEXT"),
        ("numero_documento", "TEXT"),
        ("tem_comprovante_djo", "INTEGER DEFAULT 0"),
    ),
}

COLUNAS_TABELA = COLUNAS_BASE + tuple(c for extras in COLUNAS_POR_MODALIDADE.values() for c in extras)

_TIPO_FLAG = "INTEGER DEFAULT 0"


def _nova_data_pendencia(anterior: sqlite3.Row | None, status: str, motivo: str | None) -> str | None:
    """``data_pendencia`` depois de gravar ``status`` e ``motivo``. A data se
    mantém enquanto o status não muda (a Etapa 2 regrava 'dados_coletados' sem
    motivo a cada tentativa, antes de falhar de novo); com outro status, vale
    agora se o processo ficou pendente e é apagada se ele saiu das pendências."""
    data_anterior = anterior["data_pendencia"] if anterior is not None and anterior["status"] == status else None
    if categoria_da_pendencia(status, motivo):
        return data_anterior or _agora()
    return data_anterior


class ConflitoModalidade(Exception):
    """O processo já está registrado, e ativo, na outra modalidade."""


def conectar_somente_leitura(caminho: Path) -> sqlite3.Connection:
    """Abre o banco com mode=ro: o próprio SQLite recusa qualquer escrita.
    A URI leva o caminho nativo escapado, que vale para disco local e para rede (\\\\servidor\\...)."""
    return sqlite3.connect(f"file:{quote(str(caminho), safe=':')}?mode=ro", uri=True)


def comandos_ddl() -> list[str]:
    """CREATE da tabela ``processos`` e do índice (usados também pela migração)."""
    colunas_ddl = ",\n".join(f"        {nome:<25} {tipo}" for nome, tipo in COLUNAS_TABELA)
    modalidades = ", ".join(f"'{m}'" for m in COLUNAS_POR_MODALIDADE)
    return [
        f"""CREATE TABLE IF NOT EXISTS {TABELA} (
        id                        INTEGER PRIMARY KEY AUTOINCREMENT,
        processo                  TEXT    NOT NULL UNIQUE,
        modalidade                TEXT    NOT NULL CHECK (modalidade IN ({modalidades})),
        status                    TEXT    NOT NULL DEFAULT 'pendente',
{colunas_ddl}
    )""",
        f"CREATE INDEX IF NOT EXISTS idx_processos_modalidade_status ON {TABELA}(modalidade, status)",
    ]


class Repositorio:
    """Registros de uma modalidade na tabela ``processos``. As leituras só
    enxergam a própria modalidade; a escrita só aceita as colunas dela
    (``nomes``; ``flags`` são as colunas 'tem_*' gravadas como 0 quando ausentes)."""

    def __init__(self, modalidade: str):
        if modalidade not in COLUNAS_POR_MODALIDADE:
            raise ValueError(f"Modalidade inválida: {modalidade!r}")
        self.modalidade = modalidade
        self.colunas = COLUNAS_BASE + COLUNAS_POR_MODALIDADE[modalidade]
        self.nomes = tuple(nome for nome, _ in self.colunas)
        self.flags = frozenset(nome for nome, tipo in self.colunas if tipo == _TIPO_FLAG)

    def _conectar(self) -> sqlite3.Connection:
        con = sqlite3.connect(CAMINHO_ARGOS)
        con.row_factory = sqlite3.Row
        return con

    def inicializar(self) -> None:
        """Garante que a tabela, o índice e as colunas existam (a tabela pode
        ter sido criada por uma versão anterior do programa)."""
        CAMINHO_ARGOS.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._conectar()) as con:
            for comando in comandos_ddl():
                con.execute(comando)
            existentes = {r["name"] for r in con.execute(f"PRAGMA table_info({TABELA})")}
            for nome, tipo in COLUNAS_TABELA:
                if nome not in existentes:
                    try:
                        con.execute(f"ALTER TABLE {TABELA} ADD COLUMN {nome} {tipo}")
                    except sqlite3.OperationalError as e:
                        if "duplicate column" not in str(e):  # outra máquina acabou de incluir
                            raise
            con.commit()

    def upsert(self, processo: str, status: str, **campos: Any) -> int:
        """Insere ou atualiza o registro do processo. Campos não informados (None)
        são preservados, não sobrescritos; a exceção é ``motivo_pendencia``, que
        descreve a situação atual e é apagado por qualquer gravação sem ele.

        Se o processo estiver registrado na outra modalidade: com status
        'ignorado', esta modalidade assume o registro (marcador corrigido);
        senão levanta ``ConflitoModalidade`` e nada é gravado."""
        desconhecidos = set(campos) - set(self.nomes)
        if desconhecidos:
            raise TypeError(f"Colunas inexistentes na modalidade {self.modalidade}: {', '.join(sorted(desconhecidos))}")

        with closing(self._conectar()) as con:
            row = con.execute(
                f"SELECT id, modalidade, status, data_pendencia FROM {TABELA} WHERE processo = ?",
                (processo,),
            ).fetchone()

            if row and row["modalidade"] != self.modalidade:
                if row["status"] != STATUS_IGNORADO:
                    raise ConflitoModalidade(
                        f"{processo} já está registrado como '{row['modalidade']}' (status '{row['status']}')."
                    )
                log.info(f"{processo} estava ignorado como '{row['modalidade']}'; passa para '{self.modalidade}'.")
                con.execute(f"DELETE FROM {TABELA} WHERE id = ?", (row["id"],))  # recomeça sem os dados da outra modalidade
                row = None

            data_pendencia = _nova_data_pendencia(row, status, campos.get("motivo_pendencia"))
            if row:
                reg_id = row["id"]
                atualizar = {"status": status, **campos}
                pares = [
                    (k, v) for k, v in atualizar.items()
                    if v is not None and k not in ("motivo_pendencia", "data_pendencia")
                ]
                pares.append(("motivo_pendencia", campos.get("motivo_pendencia")))
                pares.append(("data_pendencia", data_pendencia))

                sql = f"UPDATE {TABELA} SET {', '.join(f'{k} = ?' for k, _ in pares)} WHERE id = ?"
                con.execute(sql, [v for _, v in pares] + [reg_id])
                con.commit()
                return reg_id

            # INSERT: grava todas as colunas da modalidade, com 0 nas flags não informadas
            campos = {**campos, "data_pendencia": data_pendencia}
            valores = [
                (campos.get(nome) or 0) if nome in self.flags else campos.get(nome)
                for nome in self.nomes
            ]
            cur = con.execute(
                f"""INSERT INTO {TABELA}
                    (processo, modalidade, status, {', '.join(self.nomes)})
                    VALUES ({', '.join('?' * (len(self.nomes) + 3))})""",
                [processo, self.modalidade, status, *valores],
            )
            con.commit()  # o DELETE da troca de modalidade vai junto, na mesma transação
            return cur.lastrowid

    def registrar_motivo(self, processo: str, motivo: str) -> None:
        """Grava o motivo da pendência sem mudar o status do processo (e a data
        da pendência, se ela ainda não tiver uma)."""
        with closing(self._conectar()) as con:
            con.execute(
                f"""UPDATE {TABELA} SET motivo_pendencia = ?, data_pendencia = COALESCE(data_pendencia, ?)
                    WHERE processo = ? AND modalidade = ?""",
                (motivo, _agora(), processo, self.modalidade),
            )
            con.commit()

    # condição SQL (e parâmetros) de um registro pendente; mesma regra de categoria_da_pendencia
    _SQL_PENDENTE = (
        f"""(status IN ({', '.join('?' * len(CATEGORIA_POR_STATUS))})
            OR (status = 'dados_coletados' AND motivo_pendencia IS NOT NULL))"""
    )
    _PARAMS_PENDENTE = tuple(CATEGORIA_POR_STATUS)

    def listar_pendencias(self) -> list[dict]:
        """Pendências abertas da modalidade: ``{"processo", "categoria", "motivo",
        "desde"}``; ``desde`` é a data em que o processo ficou pendente (None nos
        registros anteriores à coluna ``data_pendencia``)."""
        with closing(self._conectar()) as con:
            cur = con.execute(
                f"""SELECT processo, status, motivo_pendencia, data_pendencia FROM {TABELA}
                    WHERE modalidade = ? AND {self._SQL_PENDENTE}
                    ORDER BY id""",
                (self.modalidade, *self._PARAMS_PENDENTE),
            )
            return [
                {
                    "processo": r["processo"],
                    "categoria": categoria_da_pendencia(r["status"], r["motivo_pendencia"]),
                    "motivo": r["motivo_pendencia"],
                    "desde": r["data_pendencia"],
                }
                for r in cur.fetchall()
            ]

    def marcar_resolvidos(self, processos: list[str], usuario: str) -> int:
        """Grava 'resolvido_manual' nos processos que continuam pendentes: alguém
        os resolveu fora do programa, e as Etapas 1 e 2 não voltam a tratá-los.
        Devolve quantos foram alterados (um processo que deixou de estar
        pendente nesse meio-tempo, por outra execução, fica como está)."""
        if not processos:
            return 0
        with closing(self._conectar()) as con:
            cur = con.execute(
                f"""UPDATE {TABELA}
                    SET status = ?, motivo_pendencia = NULL, data_pendencia = NULL,
                        usuario_resposta = ?, data_hora_resposta = ?, tempo_resposta = NULL
                    WHERE modalidade = ? AND processo IN ({', '.join('?' * len(processos))})
                        AND {self._SQL_PENDENTE}""",
                (STATUS_RESOLVIDO, usuario or None, _agora(), self.modalidade, *processos, *self._PARAMS_PENDENTE),
            )
            con.commit()
            return cur.rowcount

    def devolver_ao_fluxo(self, processos: list[str]) -> int:
        """Volta para 'dados_coletados' os processos em 'revisar_despacho', depois
        que alguém revisou o despacho no SEI: a próxima Etapa 2 os finaliza.
        Devolve quantos foram alterados."""
        if not processos:
            return 0
        with closing(self._conectar()) as con:
            cur = con.execute(
                f"""UPDATE {TABELA}
                    SET status = 'dados_coletados', motivo_pendencia = NULL, data_pendencia = NULL
                    WHERE modalidade = ? AND status = ? AND processo IN ({', '.join('?' * len(processos))})""",
                (self.modalidade, STATUS_REVISAR_DESPACHO, *processos),
            )
            con.commit()
            return cur.rowcount

    def modalidade_em_conflito(self, processo: str) -> str | None:
        """A outra modalidade em que o processo está registrado e ativo (status
        diferente de 'ignorado'), ou None. Serve para pular, antes da coleta,
        um processo colocado no marcador errado."""
        with closing(self._conectar()) as con:
            row = con.execute(
                f"SELECT modalidade FROM {TABELA} WHERE processo = ? AND modalidade != ? AND status != ?",
                (processo, self.modalidade, STATUS_IGNORADO),
            ).fetchone()
            return row["modalidade"] if row else None

    def buscar_por_status(self, status: str) -> list[dict]:
        """Busca os registros da modalidade com o status informado."""
        with closing(self._conectar()) as con:
            cur = con.execute(
                f"SELECT * FROM {TABELA} WHERE modalidade = ? AND status = ? ORDER BY id",
                (self.modalidade, status),
            )
            return [dict(r) for r in cur.fetchall()]

    def buscar_por_numero(self, processo: str) -> dict | None:
        """Busca o registro do processo, se ele for desta modalidade."""
        with closing(self._conectar()) as con:
            cur = con.execute(
                f"SELECT * FROM {TABELA} WHERE processo = ? AND modalidade = ?",
                (processo, self.modalidade),
            )
            row = cur.fetchone()
            return dict(row) if row else None
