"""Lógica da ferramenta hello_sap.

Esta é uma função Python comum: não sabe nada sobre MCP.
Isso facilita testar e reaproveitar (ex.: num script ou numa API REST).
"""


def build_hello_message(nome: str) -> str:
    """Monta a mensagem de boas-vindas para o nome informado."""
    nome_limpo = nome.strip()
    if not nome_limpo:
        raise ValueError("Informe um nome não vazio.")
    return (
        f"Olá, {nome_limpo}! Bem-vindo ao SAP ABAP Assistant MCP. "
        "(Ainda não há conexão com o SAP: isto é só um teste.)"
    )
