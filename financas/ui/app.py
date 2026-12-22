"""Painel financeiro — streamlit run financas/ui/app.py

Porta de entrada: roda as telas (financas/ui/painel.py) com uma proteção geral. Se uma tela falhar
(por exemplo, no meio de uma sincronização, com a base ainda sendo gravada), em vez do erro técnico
em vermelho aparece um aviso simples; o que já carregou continua na tela. Tenta de novo sozinho uma vez;
o detalhe técnico vai para erros.log (Configurações) e fica a um clique, para quem quiser ver.
"""
from __future__ import annotations

import logging
import runpy
import time
import traceback
from pathlib import Path

import streamlit as st
try:  # st.stop() e st.rerun() são exceções de controle; o módulo mudou de lugar entre versões do Streamlit
    from streamlit.runtime.scriptrunner_utils.exceptions import ScriptControlException
except ImportError:  # pragma: no cover
    from streamlit.runtime.scriptrunner.script_runner import ScriptControlException

_TELAS = Path(__file__).with_name("painel.py")
_RETRY = "_erro_retry"  # já tentamos de novo sozinhos nesta sequência de erros?


def _aviso(exc: BaseException) -> None:
    detalhe = "".join(traceback.format_exception(exc))
    logging.getLogger("financas").error("Erro numa tela do painel:\n%s", detalhe)
    st.warning("**Esta tela não conseguiu carregar agora.** Isso costuma acontecer enquanto os dados estão sendo "
               "atualizados. Seus dados estão guardados e não foram alterados. Tente de novo em instantes.",
               icon=":material/sync_problem:")
    if st.button("Tentar de novo", icon=":material/refresh:", key="erro_tentar_de_novo"):
        st.session_state[_RETRY] = False
        st.rerun()
    with st.expander("Detalhe técnico (para quem for ajudar a resolver)"):
        st.code(detalhe, language="text")


try:
    runpy.run_path(str(_TELAS), run_name="__main__")
    st.session_state[_RETRY] = False
except ScriptControlException:  # st.stop() e st.rerun() são "exceções" de controle: seguem normalmente
    st.session_state[_RETRY] = False
    raise
except Exception as exc:  # noqa: BLE001 — é justamente a rede de segurança
    if not st.session_state.get(_RETRY):
        st.session_state[_RETRY] = True
        logging.getLogger("financas").warning("Tela falhou; tentando de novo sozinha: %r", exc)
        time.sleep(1.5)  # dá tempo de a atualização em andamento terminar
        st.rerun()
    _aviso(exc)
