# -*- coding: utf-8 -*-
"""Tests del filtro de ruido de scripts/temas_interes.py (puro, sin BD)."""
import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "temas_interes",
    Path(__file__).resolve().parent.parent / "scripts" / "temas_interes.py",
)
ti = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ti)


# ------------------ descartes ------------------

@pytest.mark.parametrize("texto", [
    "SN", "-", ".", "a", "no", "x", "N/A", "n/a",
])
def test_ruido_corta(texto):
    assert ti._es_ruido(texto) == "corta"


def test_ruido_solo_puntuacion_larga():
    # Más de 3 chars pero puro relleno: cae a 'corta' al quedar vacía sin puntuación.
    assert ti._es_ruido(".....") == "corta"
    assert ti._es_ruido("-----") == "corta"


@pytest.mark.parametrize("texto", [
    "Ninguno", "Ninguna", "ningunos", "Ninguno por ahora", "Ningún otro",
    "Nada", "Nada más", "nada por el momento",
    "No tengo", "No tengo ninguno", "no tengo en mente",
    "Por ahora no", "Por ahora no, gracias", "Por ahora ningun otro",
    "Por ahora estoy bien", "Por ahora todo ok.", "Por ahora está bien",
    "Por el momento no", "De momento no", "de momento ninguno",
    "Aún no", "Todavía no", "No sé", "No lo sé aún", "Ahora no", "ahora ninguno",
    "Todo bien", "todo excelente", "Ya estoy bien", "Bueno",
    "Sin comentarios.", "No lo he pensado", "Pensaré en alguno",
    "Muchas gracias", "gracias!", "No aplica", "aplica",
    "prueba", "test", "asdasd", "xxxx", "Aun pendiente",
])
def test_ruido_sin_interes(texto):
    assert ti._es_ruido(texto) == "sin-interes"


# ------------------ señal (nunca descartar) ------------------

@pytest.mark.parametrize("texto", [
    "Inteligencia artificial para las finanzas",
    "Todos los de marketing y ventas",
    "Power BI",
    "Python",
    "finanzas",
    "Excel avanzado",
    "Por el momento Python",       # prefijo de desinterés + tema real = señal
    "Por ahora ingles",
    "Auditoría forense",
    "Me gustaría aprender finanzas en lenguaje de programación en R",
])
def test_senal_se_conserva(texto):
    assert ti._es_ruido(texto) is None


def test_respuestas_largas_nunca_se_descartan():
    # >= 40 chars: aunque empiece como desinterés, se conserva.
    largo = "No sé, quizá algo de finanzas corporativas aplicadas a minería"
    assert len(ti._norm(largo)) >= 40
    assert ti._es_ruido(largo) is None


# ------------------ normalización ------------------

def test_norm_acentos_y_espacios():
    assert ti._norm("  Auditoría   Forense ") == "auditoria forense"
    assert ti._norm("N/A") == "n a"
