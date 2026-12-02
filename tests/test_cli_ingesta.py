"""La orden `rastro ingesta` cuando algo sale mal, probada sin red y sin nube.

El cliente de ESIOS es el de verdad con un transporte falso, y la marca de agua,
el almacen de medidas y el de auditoria se cambian por dobles en memoria. Lo que
se comprueba es el recorrido del plan: que un fallo no se lleve por delante la
auditoria ni los indicadores que van detras, y que no deje huecos en la marca.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

import rastro.ingesta.bigquery
from rastro import cli
from rastro.ingesta import ClienteESIOS, MarcaDeAguaMemoria

AHORA = datetime(2026, 9, 25, 0, 0, tzinfo=UTC)

#: Dos indicadores, una ventana de un dia para cada uno, destino BigQuery.
ORDEN = [
    "ingesta",
    "--indicador", "551",
    "--indicador", "552",
    "--desde", "2026-09-24",
    "--destino", "bigquery",
    "--proyecto", "proyecto-de-prueba",
]


class TransporteFalso:
    """Contesta segun el indicador de la url y apunta a quien se llamo.

    Sin respuesta preparada para un indicador, contesta 200 con un punto.
    """

    def __init__(self, codigos: dict[int, list[int]] | None = None) -> None:
        self.codigos = {k: list(v) for k, v in (codigos or {}).items()}
        self.llamadas: list[int] = []

    def __call__(self, url, cabeceras, espera):
        indicador = int(url.split("/indicators/")[1].split("?")[0])
        self.llamadas.append(indicador)
        cola = self.codigos.get(indicador) or []
        codigo = cola.pop(0) if cola else 200
        if codigo != 200:
            return codigo, b"fallo simulado", {}
        cuerpo = {
            "indicator": {
                "id": indicador,
                "values": [
                    {
                        "value": 1000.0,
                        "datetime_utc": "2026-09-24T00:00:00Z",
                        "geo_id": 8741,
                        "geo_name": "Península",
                    }
                ],
            }
        }
        return 200, json.dumps(cuerpo).encode(), {}


@pytest.fixture
def entorno(monkeypatch):
    """Todo lo que la orden tocaria fuera, cambiado por dobles que apuntan."""
    estado = SimpleNamespace(
        marca=MarcaDeAguaMemoria(),
        guardadas=[],
        auditorias=[],
        transporte=TransporteFalso(),
    )

    class AlmacenPeticionesFalso:
        def __init__(self, proyecto: str) -> None:
            self.proyecto = proyecto

        def guardar(self, registro) -> int:
            estado.auditorias.append(registro)
            return len(registro.anotaciones)

    def cliente(**ajustes) -> ClienteESIOS:
        return ClienteESIOS(**ajustes, transporte=estado.transporte, dormir=lambda _: None)

    monkeypatch.setenv(cli.VARIABLE_TOKEN, "testigo")
    monkeypatch.setattr(cli, "ahora_utc", lambda: AHORA)
    monkeypatch.setattr(cli, "ClienteESIOS", cliente)
    monkeypatch.setattr(cli, "_marca_de_agua", lambda args: estado.marca)
    monkeypatch.setattr(cli, "_almacen", lambda args: (estado.guardadas.extend, "memoria"))
    monkeypatch.setattr(rastro.ingesta.bigquery, "AlmacenPeticiones", AlmacenPeticionesFalso)
    return estado


# --- un fallo no se lleva nada por delante ---------------------------


def test_si_una_peticion_falla_se_guarda_la_auditoria_y_se_sigue_con_el_resto(entorno):
    """El fallo del primero no deja sin datos al segundo, y queda en la auditoria.

    Antes, el error salia del bucle sin guardar `control.peticiones`, asi que la
    tabla solo veia ejecuciones sin fallos y "peticiones fallidas" valia siempre 0.
    """
    entorno.transporte = TransporteFalso({551: [404]})

    codigo = cli.main(ORDEN)

    assert codigo == 4  # la ejecucion acaba en error, pero al final
    assert entorno.transporte.llamadas == [551, 552]
    assert [m.indicador_id for m in entorno.guardadas] == [552]

    assert len(entorno.auditorias) == 1
    registro = entorno.auditorias[0]
    assert registro.fallidas == 1
    assert registro.correctas == 1
    assert [a.codigo for a in registro.anotaciones] == [404, 200]

    # La marca del que fallo no se mueve: la proxima ejecucion lo vuelve a pedir.
    assert entorno.marca.leer(551) is None
    assert entorno.marca.leer(552) == AHORA


def test_tras_un_fallo_no_se_piden_las_ventanas_siguientes_de_ese_indicador(entorno):
    """Avanzar la marca con la ventana siguiente dejaria la que fallo como hueco.

    La marca no retrocede, asi que si el segundo dia se cargara despues de fallar el
    primero, nadie volveria a pedir el primero.
    """
    entorno.transporte = TransporteFalso({551: [404]})
    desde = ORDEN.index("--desde") + 1
    orden = [*ORDEN[:desde], "2026-09-23", *ORDEN[desde + 1 :], "--dias-por-tramo", "1"]

    codigo = cli.main(orden)

    assert codigo == 4
    # 551 dia 23 falla; 552 dia 23 y 552 dia 24 salen; 551 dia 24 ni se pide.
    assert entorno.transporte.llamadas == [551, 552, 552]
    assert entorno.marca.leer(551) is None
    assert entorno.marca.leer(552) == AHORA
    assert entorno.auditorias[0].fallidas == 1


def test_al_agotarse_el_presupuesto_tambien_se_guarda_la_auditoria(entorno):
    """El tope es el diseno, no un fallo: termina bien, pero audita lo que hubo."""
    # Un 503 y un 200 gastan las dos peticiones; al 552 ya no le queda presupuesto.
    entorno.transporte = TransporteFalso({551: [503, 200]})
    orden = [*ORDEN, "--max-peticiones", "2"]

    codigo = cli.main(orden)

    assert codigo == 0
    assert entorno.transporte.llamadas == [551, 551]
    assert len(entorno.auditorias) == 1
    assert entorno.auditorias[0].correctas == 1
    assert entorno.marca.leer(551) == AHORA
    assert entorno.marca.leer(552) is None


def test_un_fallo_inesperado_al_guardar_sale_pero_deja_la_auditoria(entorno, monkeypatch):
    """Si revienta algo que no es ESIOS, la traza sale igual, con la auditoria hecha."""

    def guardar_que_revienta(medidas):
        raise RuntimeError("BigQuery no contesta")

    monkeypatch.setattr(cli, "_almacen", lambda args: (guardar_que_revienta, "memoria"))

    with pytest.raises(RuntimeError, match="BigQuery no contesta"):
        cli.main(ORDEN)

    assert len(entorno.auditorias) == 1
    assert entorno.auditorias[0].correctas == 1
    assert entorno.marca.leer(551) is None  # no se guardo, asi que no avanza


# --- la politica que sale de la linea de ordenes ---------------------


def test_sin_desde_el_inicio_es_movil_y_con_desde_es_un_suelo(monkeypatch):
    """Sin `--desde` el inicio sigue al reloj y no debe hacer de suelo con marca."""
    monkeypatch.setattr(cli, "ahora_utc", lambda: AHORA)
    analizador = cli._analizador()

    sin_desde = cli._politica(analizador.parse_args(["plan", "--indicador", "551"]))
    con_desde = cli._politica(
        analizador.parse_args(["plan", "--indicador", "551", "--desde", "2026-01-01"])
    )

    assert sin_desde.inicio_movil
    assert not con_desde.inicio_movil
    assert con_desde.inicio_historico == datetime(2026, 1, 1, tzinfo=UTC)
