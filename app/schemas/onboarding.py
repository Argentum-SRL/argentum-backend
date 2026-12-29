from __future__ import annotations

from datetime import date
from typing import Any
from pydantic import BaseModel, Field, model_validator
from typing_extensions import Self
from app.models.usuario import CicloTipo, CicloRegla, Moneda, Sexo, CicloAjusteDireccion
from app.schemas.cobros import CobroDichoIn, OpcionMes

class DatosActuales(BaseModel):
    nombre: str | None = None
    apellido: str | None = None
    moneda_principal: str | None = None
    moneda_secundaria_activa: bool | None = None
    tipo_dolar: str | None = None
    ciclo_tipo: str | None = None
    ciclo_valor: str | None = None
    ciclo_ajuste_direccion: str | None = None
    fecha_nacimiento: date | None = None
    sexo: str | None = None

class EstadoOnboardingResponse(BaseModel):
    onboarding_completo: bool
    pasos_pendientes: list[str]
    datos_actuales: DatosActuales


class CotizacionDolar(BaseModel):
    tipo: str
    nombre: str
    compra: float | None = None
    venta: float | None = None
    promedio: float | None = None
    moneda: str
    fecha_actualizacion: str | None = None


class CotizacionesDolarResponse(BaseModel):
    fuente: str
    actualizado_en: str
    cotizaciones: dict[str, CotizacionDolar]

class DatosPersonalesRequest(BaseModel):
    nombre: str = Field(..., min_length=1, max_length=100)
    apellido: str = Field(..., min_length=1, max_length=100)
    fecha_nacimiento: date
    sexo: Sexo

    @model_validator(mode="after")
    def validar_datos_personales(self) -> Self:
        if not self.nombre.strip():
            raise ValueError("El nombre no puede estar vacío.")
        if not self.apellido.strip():
            raise ValueError("El apellido no puede estar vacío.")
        from app.utils.fecha import hoy_argentina
        hoy = hoy_argentina()
        if self.fecha_nacimiento > hoy:
            raise ValueError("La fecha de nacimiento no puede ser futura.")
        return self

class CicloFinancieroRequest(BaseModel):
    ciclo_tipo: CicloTipo
    ciclo_valor: str
    ciclo_ajuste_direccion: CicloAjusteDireccion | None = None
    cobros: list[CobroDichoIn] | None = Field(default=None, max_length=10)
    mes: OpcionMes | None = None
    saltear: bool = False

    @model_validator(mode="before")
    @classmethod
    def completar_ciclo_desde_cobros(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        if data.get("ciclo_tipo") is not None or data.get("ciclo_valor") is not None:
            return data
        saltear = bool(data.get("saltear", False))
        cobros = data.get("cobros")
        if not saltear and cobros is None:
            return data
        copia = dict(data)
        if saltear:
            copia["ciclo_tipo"] = CicloTipo.DIA_FIJO.value
            copia["ciclo_valor"] = "1"
            return copia

        from app.services.cobros_textos_service import dia_de_siempre

        lista = cobros if isinstance(cobros, list) else []
        mes = copia.get("mes")
        elegido: Any = None
        if mes == "cuando_cobro" and lista:
            marcados = [
                c
                for c in lista
                if (c.get("arranca_mes") if isinstance(c, dict) else getattr(c, "arranca_mes", False))
            ]
            if len(marcados) == 1:
                elegido = marcados[0]
            elif len(lista) == 1:
                elegido = lista[0]
        elif len(lista) == 1:
            unico = lista[0]
            forma_u = unico.get("forma") if isinstance(unico, dict) else getattr(unico, "forma", None)
            if forma_u == "mes":
                elegido = unico

        tipo_c, valor_c, ajuste_c = "dia_fijo", "1", None
        if elegido is not None:
            try:
                t_cand, v_cand, a_cand = dia_de_siempre(elegido)
                if t_cand == "dia_fijo":
                    dia_num = int(v_cand)
                    if 1 <= dia_num <= 31:
                        tipo_c, valor_c, ajuste_c = t_cand, str(dia_num), a_cand
                elif t_cand == "regla" and v_cand in {e.value for e in CicloRegla}:
                    tipo_c, valor_c, ajuste_c = t_cand, v_cand, a_cand
            except (ValueError, TypeError):
                # Se ignora: el servicio valida los días y devuelve 400 con texto claro.
                pass

        copia["ciclo_tipo"] = tipo_c
        copia["ciclo_valor"] = valor_c
        if copia.get("ciclo_ajuste_direccion") is None and ajuste_c is not None:
            copia["ciclo_ajuste_direccion"] = ajuste_c
        return copia

    @model_validator(mode="after")
    def validar_ciclo_polimorfico(self) -> Self:
        if self.ciclo_tipo == CicloTipo.DIA_FIJO:
            try:
                dia = int(self.ciclo_valor)
                if not (1 <= dia <= 31):
                    raise ValueError("El día fijo tiene que ser un número entero entre 1 y 31.")
            except ValueError:
                raise ValueError("El día fijo tiene que ser un número entero entre 1 y 31.")
        elif self.ciclo_tipo == CicloTipo.REGLA:
            reglas_validas = {e.value for e in CicloRegla}
            if self.ciclo_valor not in reglas_validas:
                opciones = ", ".join(sorted(reglas_validas))
                raise ValueError(f"Regla de ciclo desconocida. Opciones: {opciones}.")
        return self



class MonedaRequest(BaseModel):
    moneda_principal: Moneda
    moneda_secundaria_activa: bool
    tipo_dolar: str | None = None

    @model_validator(mode="after")
    def validar_moneda(self) -> Self:
        if self.moneda_principal == Moneda.USD or self.moneda_secundaria_activa:
            if not self.tipo_dolar:
                raise ValueError("El tipo de dólar de referencia es obligatorio.")
            tipo = self.tipo_dolar.lower().strip()
            if tipo == "bolsa":
                tipo = "mep"
            valid_dolares = {"oficial", "blue", "tarjeta", "mep"}
            if tipo not in valid_dolares:
                raise ValueError("Elegí un tipo de dólar de la lista.")
            self.tipo_dolar = tipo
        else:
            if self.tipo_dolar:
                tipo = self.tipo_dolar.lower().strip()
                if tipo == "bolsa":
                    tipo = "mep"
                self.tipo_dolar = tipo
        return self



class OnboardingStepResponse(BaseModel):
    completated: bool = Field(..., alias="completado")
    siguiente_paso: str | None = None

    class Config:
        populate_by_name = True


