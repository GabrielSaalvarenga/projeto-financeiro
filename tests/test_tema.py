"""Tema: as cores dos textos têm de combinar com o fundo já na primeira carga da página."""
from types import SimpleNamespace

import pytest

from financas.ui import theme


@pytest.mark.parametrize(("fixed", "computer", "expected"), [
    ("light", "dark", "light"),  # o caso relatado: app em Claro, computador no Escuro
    ("dark", "light", "dark"),
    (None, "dark", "dark"),      # "Seguir o sistema"
    (None, "light", "light"),
    (None, None, "light"),
])
def test_mode(monkeypatch, fixed, computer, expected):
    fake = SimpleNamespace(get_option=lambda name: fixed if name == "theme.base" else None,
                           context=SimpleNamespace(theme=SimpleNamespace(type=computer)))
    monkeypatch.setattr(theme, "st", fake)
    assert theme.mode() == expected
