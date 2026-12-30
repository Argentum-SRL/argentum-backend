"""Esquemas Pydantic de pedidos y respuestas para /cobros (paso S2)."""
from __future__ import annotations

from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from app.models.usuario import CicloAjusteDireccion, CicloTipo

FormaCobro = Literal[
    "mes",
    "quincena",
    "semana",
    "cada_14",
    "dia_o_trabajo",
    "sin_fecha",
]
AjusteCobro = Literal["anterior", "posterior"]
MonedaCobro = Literal["ARS", "USD"]
EstadoCobro = Literal["activo", "terminado", "no_es_fijo"]
OrigenCobro = Literal["persona", "app"]
ModoMes = Literal["fijo", "cobro"]
OpcionMes = Literal["cuando_cobro", "el_que_mas_paga", "siempre"]
TipoPreguntaCobro = Literal["cobro", "cambio_monto", "cambio_fecha", "ofrecer_modo"]


def _limpiar_nombre(valor: object) -> object:
    if not isinstance(valor, str):
        return valor
    limpio = valor.strip()
    return limpio if limpio else None


class CobroDichoIn(BaseModel):
    """Un cobro declarado por la persona en el alta o en PUT /cobros/forma."""

    nombre: str | None = Field(default=None, max_length=40)
    forma: FormaCobro
    regla: str | None = None
    ajuste: AjusteCobro | None = None
    desde_dia: int | None = None
    hasta_dia: int | None = None
    dia_semana: int | None = None
    moneda: MonedaCobro = "ARS"
    arranca_mes: bool = False

    @field_validator("nombre", mode="before")
    @classmethod
    def recortar_nombre(cls, v: object) -> object:
        return _limpiar_nombre(v)


class CobrosFormaRequest(BaseModel):
    """Pedido de PUT /cobros/forma para reemplazar los cobros activos."""

    cobros: list[CobroDichoIn] = Field(default_factory=list, max_length=10)
    mes: OpcionMes | None = None


class CobrosVistaPreviaRequest(BaseModel):
    """Pedido de POST /cobros/vista-previa para previsualizar el mes."""

    cobros: list[CobroDichoIn] = Field(default_factory=list, max_length=10)
    mes: OpcionMes | None = None
    ciclo_tipo: CicloTipo | None = None
    ciclo_valor: str | None = None
    ciclo_ajuste_direccion: CicloAjusteDireccion | None = None


class CobrosVistaPreviaResponse(BaseModel):
    """Respuesta de POST /cobros/vista-previa."""

    texto: str


class CobroPatchRequest(BaseModel):
    """Pedido parcial de PATCH /cobros/{id}."""

    nombre: str | None = Field(default=None, max_length=40)
    forma: FormaCobro | None = None
    regla: str | None = None
    ajuste: AjusteCobro | None = None
    desde_dia: int | None = None
    hasta_dia: int | None = None
    dia_semana: int | None = None
    estado: EstadoCobro | None = None
    arranca_mes: bool | None = None
    mes_dia: int | None = Field(
        default=None,
        ge=1,
        le=31,
        description="Día en que arranca siempre el mes; solo con arranca_mes=False",
    )

    @field_validator("nombre", mode="before")
    @classmethod
    def recortar_nombre(cls, v: object) -> object:
        return _limpiar_nombre(v)


class CobrosJuntarRequest(BaseModel):
    """Pedido de POST /cobros/juntar con 2 a 10 ids."""

    ids: list[UUID] = Field(default_factory=list)


class OpcionCobro(BaseModel):
    """Una opción seleccionable en pantalla."""

    valor: str
    texto: str
    puede_arrancar: bool | None = None


class OpcionesCobros(BaseModel):
    """Listas cerradas de opciones para configurar cobros."""

    formas: list[OpcionCobro]
    dias_habiles: list[OpcionCobro]
    dias_semana: list[OpcionCobro]
    ajustes: list[OpcionCobro]
    mes: list[OpcionCobro]


class ParteCobroOut(BaseModel):
    """Cobro agrupado dentro de un cobro principal."""

    id: UUID
    nombre: str
    texto: str


class CobroOut(BaseModel):
    """Un cobro visible en la pantalla (dicho o aprendido)."""

    id: UUID
    nombre: str
    texto: str
    detalle: str
    origen: OrigenCobro
    forma: FormaCobro
    regla: str | None
    ajuste: AjusteCobro | None
    desde_dia: int | None
    hasta_dia: int | None
    dia_semana: int | None
    moneda: MonedaCobro
    arranca_mes: bool
    puede_arrancar: bool
    estado: EstadoCobro
    monto_texto: str | None
    partes: list[ParteCobroOut]


class DiaSiempreOut(BaseModel):
    """Con qué día abre "Siempre el mismo día": el guardado o, si el mes sigue al cobro, el de antes."""

    ciclo_tipo: CicloTipo
    ciclo_valor: str
    ciclo_ajuste_direccion: CicloAjusteDireccion | None
    texto: str


class CobrosResponse(BaseModel):
    """Respuesta completa de /cobros."""

    mes_modo: ModoMes
    mes_texto: str
    aviso_deja_de_arrancar: str
    dia_siempre: DiaSiempreOut
    cobros: list[CobroOut]
    terminados: list[CobroOut]
    opciones: OpcionesCobros


class PreguntaOut(BaseModel):
    """Pregunta única sobre un cobro para mostrar al usuario."""

    id: UUID
    tipo: TipoPreguntaCobro
    texto: str
    detalle: str | None = None
    botones: list[OpcionCobro]
    varias: bool = False
    opciones: list[OpcionCobro] = Field(default_factory=list)


class RespuestaPreguntaIn(BaseModel):
    """Respuesta del usuario a una pregunta de cobro."""

    respuesta: str
    marcados: list[str] = Field(default_factory=list)


class AltaCobroOut(BaseModel):
    """Datos precargados para abrir el alta de ingreso sin crear movimientos."""

    categoria_id: UUID | None = None
    subcategoria_id: UUID | None = None
    moneda: MonedaCobro
    billetera_id: UUID | None = None
    fecha: date
    nombre: str
    ultima_vez: str | None = None


class RespuestaPreguntaOut(BaseModel):
    """Resultado de contestar una pregunta de cobro."""

    alta: AltaCobroOut | None = None
    terminado: UUID | None = None


def opciones_cobros(reglas_nombre: dict[str, str]) -> OpcionesCobros:
    """Devuelve el catálogo fijo de opciones que muestra la pantalla de cobros."""
    return OpcionesCobros(
        formas=[
            OpcionCobro(valor="mes", texto="Una vez por mes", puede_arrancar=True),
            OpcionCobro(valor="quincena", texto="Por quincena", puede_arrancar=True),
            OpcionCobro(valor="semana", texto="Por semana", puede_arrancar=False),
            OpcionCobro(valor="cada_14", texto="Cada 14 días", puede_arrancar=False),
            OpcionCobro(
                valor="dia_o_trabajo",
                texto="Por día o por trabajo",
                puede_arrancar=False,
            ),
            OpcionCobro(valor="sin_fecha", texto="Sin fecha fija", puede_arrancar=False),
        ],
        dias_habiles=[
            OpcionCobro(valor=clave, texto=texto)
            for clave, texto in reglas_nombre.items()
        ],
        dias_semana=[
            OpcionCobro(valor="0", texto="Lunes"),
            OpcionCobro(valor="1", texto="Martes"),
            OpcionCobro(valor="2", texto="Miércoles"),
            OpcionCobro(valor="3", texto="Jueves"),
            OpcionCobro(valor="4", texto="Viernes"),
            OpcionCobro(valor="5", texto="Sábado"),
            OpcionCobro(valor="6", texto="Domingo"),
        ],
        ajustes=[
            OpcionCobro(valor="anterior", texto="El día hábil anterior"),
            OpcionCobro(valor="posterior", texto="El día hábil siguiente"),
        ],
        mes=[
            OpcionCobro(valor="cuando_cobro", texto="Cuando cobro"),
            OpcionCobro(valor="el_que_mas_paga", texto="Con el que más me paga"),
            OpcionCobro(valor="siempre", texto="Siempre el mismo día"),
        ],
    )
