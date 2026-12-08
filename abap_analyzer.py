"""Análise estática simples de código ABAP.

Não é um parser ABAP completo: é um analisador didático, baseado em regras
e expressões regulares, que funciona em três etapas:

1. Limpeza: remove comentários (* na coluna 1 e tudo após ") e "apaga" o
   conteúdo de literais ('...', `...`, |...|), para que um texto como
   WRITE 'SELECT * FROM' não gere alarme falso.
2. Separação em comandos: em ABAP um comando termina em "." e pode ocupar
   várias linhas. Guardamos a linha onde cada comando começa.
3. Regras: cada comando é verificado, acompanhando se estamos dentro de
   LOOP / DO / WHILE.

Assim como hello.py, este módulo não sabe nada sobre MCP.
"""

import re
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field

Severidade = Literal["erro", "aviso", "info"]

DELIMITADORES_LITERAL = "'`|"


# ---------------------------------------------------------------------------
# Modelos de saída (Pydantic): viram o "output schema" da ferramenta no MCP
# ---------------------------------------------------------------------------


class Achado(BaseModel):
    """Um problema encontrado no código."""

    regra: str = Field(description="Identificador da regra, ex.: SELECT_STAR")
    severidade: Severidade = Field(description="erro, aviso ou info")
    linha: int = Field(description="Linha (1 = primeira) onde o comando começa")
    mensagem: str = Field(description="O que foi encontrado")
    sugestao: str = Field(description="Como corrigir")
    trecho: str = Field(description="Linha de código onde o comando começa")


class ResultadoAnalise(BaseModel):
    """Resultado completo da análise."""

    total_linhas: int
    total_comandos: int
    resumo: dict[str, int] = Field(description="Quantidade de achados por severidade")
    achados: list[Achado]


# ---------------------------------------------------------------------------
# Etapa 1 e 2: limpeza e separação em comandos
# ---------------------------------------------------------------------------


@dataclass
class Comando:
    texto: str  # comando sem comentários, literais apagados, espaços normalizados, MAIÚSCULO
    linha: int  # linha onde começa (1-based)


def _limpar_linha(linha: str) -> str:
    """Remove comentários e apaga o conteúdo de literais (mantém os delimitadores)."""
    if linha.startswith("*"):  # comentário de linha inteira: * na coluna 1
        return ""

    saida: list[str] = []
    literal_aberto: str | None = None
    for c in linha:
        if literal_aberto:
            if c == literal_aberto:
                literal_aberto = None
                saida.append(c)
            else:
                saida.append(" ")  # apaga o conteúdo do literal
        elif c in DELIMITADORES_LITERAL:
            literal_aberto = c
            saida.append(c)
        elif c == '"':  # início de comentário no fim da linha
            break
        else:
            saida.append(c)
    return "".join(saida)


def _separar_comandos(linhas: list[str]) -> list[Comando]:
    """Junta as linhas limpas e quebra em comandos pelo '.'."""
    comandos: list[Comando] = []
    buffer: list[str] = []
    linha_inicio: int | None = None

    for numero, linha in enumerate(linhas, start=1):
        for c in _limpar_linha(linha):
            if c == ".":
                texto = " ".join("".join(buffer).split()).upper()
                if texto:
                    comandos.append(Comando(texto, linha_inicio or numero))
                buffer, linha_inicio = [], None
            else:
                if linha_inicio is None and not c.isspace():
                    linha_inicio = numero
                buffer.append(c)
        buffer.append(" ")  # quebra de linha vira espaço

    # Último comando sem "." (código incompleto): analisamos mesmo assim
    texto = " ".join("".join(buffer).split()).upper()
    if texto:
        comandos.append(Comando(texto, linha_inicio or len(linhas)))
    return comandos


# ---------------------------------------------------------------------------
# Etapa 3: regras
# ---------------------------------------------------------------------------

RE_INICIO_LOOP = re.compile(r"^(LOOP|DO|WHILE)\b")
RE_FIM_LOOP = re.compile(r"^(ENDLOOP|ENDDO|ENDWHILE)\b")
# (?![-\w]) evita casar SELECT-OPTIONS (\b sozinho casaria, pois "-" é fronteira)
RE_SELECT = re.compile(r"^SELECT(?![-\w])")
RE_SELECT_STAR = re.compile(r"^SELECT (SINGLE )?(FOR UPDATE )?\*")
RE_ENDSELECT = re.compile(r"^ENDSELECT\b")
RE_COMMIT = re.compile(r"^COMMIT WORK\b")
RE_BREAK = re.compile(r"^(BREAK-POINT\b|BREAK \S+)")
RE_VERIFICACAO_SUBRC = re.compile(r"\bSY-SUBRC\b")
RE_VERIFICACAO_ASSIGNED = re.compile(r"\bIS (NOT )?ASSIGNED\b")

# Comandos cujo resultado deve ser verificado em seguida
CHECA_SUBRC = [
    (re.compile(r"^SELECT SINGLE\b"), "SELECT SINGLE", "aviso"),
    (re.compile(r"^READ TABLE\b"), "READ TABLE", "aviso"),
    (re.compile(r"^AUTHORITY-CHECK\b"), "AUTHORITY-CHECK", "erro"),
]
JANELA_SUBRC = 2  # quantos comandos seguintes olhamos procurando a verificação

RE_OPEN_DATASET = re.compile(r"^OPEN DATASET\b")
RE_CALL_FUNCTION = re.compile(r"^CALL FUNCTION\b")
RE_EXCEPTIONS = re.compile(r"\bEXCEPTIONS\b")

# Estruturas de controle, usadas para seguir o fluxo após um ramo de IF/CASE
RE_RAMO_IF = re.compile(r"^(ELSE|ELSEIF)\b")
RE_RAMO_CASE = re.compile(r"^WHEN\b")
RE_ABRE_IF = re.compile(r"^IF\b")
RE_FECHA_IF = re.compile(r"^ENDIF\b")
RE_ABRE_CASE = re.compile(r"^CASE\b")
RE_FECHA_CASE = re.compile(r"^ENDCASE\b")


def _indice_do_fechamento(comandos: list[Comando], inicio: int, abre: re.Pattern, fecha: re.Pattern) -> int:
    """Devolve o índice do ENDIF/ENDCASE que fecha o bloco atual (respeitando aninhamento)."""
    profundidade = 0
    for k in range(inicio + 1, len(comandos)):
        t = comandos[k].texto
        if abre.match(t):
            profundidade += 1
        elif fecha.match(t):
            if profundidade == 0:
                return k
            profundidade -= 1
    return len(comandos)


def _proximos_executados(comandos: list[Comando], i: int, quantidade: int) -> list[Comando]:
    """Os próximos comandos que de fato executam depois de comandos[i].

    Se o comando está num ramo de IF/CASE, ao chegar no ELSE/ELSEIF/WHEN o fluxo
    pula para depois do ENDIF/ENDCASE. ENDIF/ENDCASE em si não contam na janela.

        IF tipo = 'A'.
          READ TABLE ... INDEX 2.   <- comando i
        ELSE.                       <- pula até o ENDIF
          READ TABLE ... INDEX 3.
        ENDIF.                      <- não conta
        IF sy-subrc = 0.            <- primeiro comando "executado" depois de i
    """
    resultado: list[Comando] = []
    j = i + 1
    while j < len(comandos) and len(resultado) < quantidade:
        t = comandos[j].texto
        if RE_RAMO_IF.match(t):
            j = _indice_do_fechamento(comandos, j, RE_ABRE_IF, RE_FECHA_IF)
        elif RE_RAMO_CASE.match(t):
            j = _indice_do_fechamento(comandos, j, RE_ABRE_CASE, RE_FECHA_CASE)
        elif RE_FECHA_IF.match(t) or RE_FECHA_CASE.match(t):
            j += 1
        else:
            resultado.append(comandos[j])
            j += 1
    return resultado


def _subrc_verificado(seguintes: list[Comando], aceita_assigned: bool = False) -> bool:
    return any(
        RE_VERIFICACAO_SUBRC.search(c.texto)
        or (aceita_assigned and RE_VERIFICACAO_ASSIGNED.search(c.texto))
        for c in seguintes
    )


def analisar_codigo(codigo: str) -> ResultadoAnalise:
    """Analisa um trecho de código ABAP e devolve os achados."""
    if not codigo.strip():
        raise ValueError("Informe um código ABAP não vazio.")

    linhas_originais = codigo.splitlines()
    comandos = _separar_comandos(linhas_originais)
    achados: list[Achado] = []

    def registrar(regra: str, sev: Severidade, cmd: Comando, msg: str, sugestao: str) -> None:
        achados.append(
            Achado(
                regra=regra,
                severidade=sev,
                linha=cmd.linha,
                mensagem=msg,
                sugestao=sugestao,
                trecho=linhas_originais[cmd.linha - 1].strip(),
            )
        )

    profundidade_loop = 0

    for i, cmd in enumerate(comandos):
        t = cmd.texto

        # --- SELECT * -------------------------------------------------------
        if RE_SELECT_STAR.match(t):
            registrar(
                "SELECT_STAR", "aviso", cmd,
                "SELECT * lê todas as colunas da tabela.",
                "Liste só os campos necessários (SELECT campo1, campo2 ...).",
            )

        # --- SELECT dentro de LOOP/DO/WHILE ---------------------------------
        if RE_SELECT.match(t) and profundidade_loop > 0:
            registrar(
                "SELECT_EM_LOOP", "erro", cmd,
                "SELECT dentro de laço: um acesso ao banco por iteração (problema N+1).",
                "Leia os dados antes do laço (FOR ALL ENTRIES ou JOIN) e use READ TABLE "
                "numa tabela interna SORTED/HASHED dentro do laço.",
            )

        # --- SELECT ... ENDSELECT -------------------------------------------
        if RE_ENDSELECT.match(t):
            registrar(
                "ENDSELECT", "aviso", cmd,
                "SELECT ... ENDSELECT processa linha a linha, com várias idas ao banco.",
                "Prefira SELECT ... INTO TABLE e depois LOOP AT na tabela interna.",
            )

        # --- COMMIT WORK dentro de laço -------------------------------------
        if RE_COMMIT.match(t) and profundidade_loop > 0:
            registrar(
                "COMMIT_EM_LOOP", "aviso", cmd,
                "COMMIT WORK dentro de laço quebra a LUW e prejudica a performance.",
                "Faça um único COMMIT WORK após o processamento (ou em pacotes controlados).",
            )

        # --- BREAK-POINT esquecido ------------------------------------------
        if RE_BREAK.match(t):
            registrar(
                "BREAK_POINT", "erro", cmd,
                "Ponto de parada fixo no código.",
                "Remova BREAK-POINT / BREAK <usuário> antes de transportar.",
            )

        # --- sy-subrc não verificado ----------------------------------------
        for regex, nome, sev in CHECA_SUBRC:
            if regex.match(t):
                seguintes = _proximos_executados(comandos, i, JANELA_SUBRC)
                if not _subrc_verificado(seguintes, aceita_assigned=(nome == "READ TABLE")):
                    registrar(
                        "SY_SUBRC_NAO_VERIFICADO", sev, cmd,
                        f"Resultado de {nome} não é verificado logo em seguida.",
                        "Verifique sy-subrc logo após o comando (IF sy-subrc = 0 / <> 0).",
                    )
                break

        # --- CALL FUNCTION com EXCEPTIONS sem checar sy-subrc ---------------
        # Ao declarar EXCEPTIONS, o erro deixa de gerar dump e vira só um valor
        # em sy-subrc. Se ninguém olha, a falha passa em silêncio.
        if RE_CALL_FUNCTION.match(t) and RE_EXCEPTIONS.search(t):
            if not _subrc_verificado(_proximos_executados(comandos, i, JANELA_SUBRC)):
                registrar(
                    "CALL_FUNCTION_SEM_SUBRC", "aviso", cmd,
                    "CALL FUNCTION trata EXCEPTIONS, mas sy-subrc não é verificado em seguida: "
                    "erros passam em silêncio.",
                    "Verifique sy-subrc logo após a chamada e trate o erro "
                    "(ex.: MESSAGE ID sy-msgid TYPE sy-msgty NUMBER sy-msgno ...).",
                )

        # --- OPEN DATASET em UTF-8 sem tratar erro de conversão -------------
        # Ler em UTF-8 um arquivo gravado em outra code page (ex.: Latin-1,
        # byte E9 = 'é') gera o dump CONVT_CODEPAGE.
        if (
            RE_OPEN_DATASET.match(t)
            and " IN TEXT MODE " in f" {t} "
            and re.search(r"\bENCODING (DEFAULT|UTF-8)\b", t)
            and not re.search(r"\bFOR (OUTPUT|APPENDING|UPDATE)\b", t)
            and "IGNORING CONVERSION ERRORS" not in t
        ):
            registrar(
                "OPEN_DATASET_ENCODING", "aviso", cmd,
                "Leitura em UTF-8 sem tratar erro de conversão: se o arquivo vier em outra "
                "code page (ex.: Latin-1), o programa cai em dump CONVT_CODEPAGE.",
                "Se a code page do arquivo é conhecida, use IN LEGACY TEXT MODE CODE PAGE '...'. "
                "Caso contrário, adicione IGNORING CONVERSION ERRORS (opcionalmente "
                "REPLACEMENT CHARACTER) ou trate CX_SY_CONVERSION_CODEPAGE com TRY/CATCH.",
            )

        # Atualiza a profundidade de laços DEPOIS de checar o comando atual
        if RE_INICIO_LOOP.match(t):
            profundidade_loop += 1
        elif RE_FIM_LOOP.match(t):
            profundidade_loop = max(0, profundidade_loop - 1)

    achados.sort(key=lambda a: a.linha)
    resumo = {sev: sum(a.severidade == sev for a in achados) for sev in ("erro", "aviso", "info")}

    return ResultadoAnalise(
        total_linhas=len(linhas_originais),
        total_comandos=len(comandos),
        resumo=resumo,
        achados=achados,
    )
