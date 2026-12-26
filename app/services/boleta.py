"""Boleta de pago MINEDU: lectura por su QR (API read-boletas) y evaluación de liquidez.

Reglas tomadas de la app de asesores (proyecto_analisis_cb, BoletaPriorityEvaluator):

* Modo prioridad (el de siempre):
  1. Ingresos válidos = total de ingresos − ingresos no permanentes (aguinaldo, escolaridad, bonificaciones…).
  2. A eso se le restan los descuentos de ley que figuran ANTES del descuento de la cooperativa.
  3. Capacidad = 50 % de lo que queda.
  4. A la capacidad se le restan los demás descuentos que figuran ANTES del de la cooperativa (tienen prioridad).
     Los que figuran DESPUÉS también se restan (así viene marcado en la pantalla), salvo que se desmarque.
* Modo normal: capacidad = 50 % de los ingresos válidos − todos los descuentos salvo el de la cooperativa.

Lo que queda es la cuota máxima que la boleta soporta para la cooperativa («capacidad CB»). Menos el descuento CB
que ya tiene en la boleta, da la cuota adicional posible.
"""

import base64
import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from app.config import get_settings

CENT = Decimal("0.01")
ZERO = Decimal("0.00")

EXCLUDED_INCOME = ("aguinald", "escolari", "bonif", "reintegr", "devoluci", "reint", "subsidio", "luto", "sepelio")
LEGAL_DISCOUNT = ("afp", "onp", "d.l.", "dl", "ley", "renta", "judicial", "alimento", "derrama", "subfafa", "essalud",
                  "impuesto", "ipss", "fonavi", "caja", "quinta")
_CB = re.compile(r"\bMULTIPLES\s?CB\b|\bCOOPMULT\b")
MONTHS = {"ENERO": 1, "FEBRERO": 2, "MARZO": 3, "ABRIL": 4, "MAYO": 5, "JUNIO": 6, "JULIO": 7, "AGOSTO": 8,
          "SETIEMBRE": 9, "SEPTIEMBRE": 9, "OCTUBRE": 10, "NOVIEMBRE": 11, "DICIEMBRE": 12}

# Campos de la boleta que se conservan (el número de cuenta bancaria no se guarda ni se muestra)
KEEP = ("region", "ugel", "ruc", "periodo", "titulo", "codigo_boleta", "tipo_planilla", "apellidos", "nombres", "dni",
        "centro_trabajo", "cargo", "tipo_servidor", "entidad_bancaria", "regimen_ley", "situacion", "codigo_planilla",
        "total_ingresos", "total_descuentos", "neto_pagar", "afecto_cargas_sociales", "origen")  # origen: «manual» si se escribió a mano


def _dec(v) -> Decimal:
    try:
        return Decimal(str(v).replace(",", ".")).quantize(CENT, ROUND_HALF_UP) if v not in (None, "") else ZERO
    except Exception:  # noqa: BLE001
        return ZERO


def _text(v) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\(cid:\d+\)", "", str(v or ""))).strip()


def clean_boleta(datos: dict) -> dict:
    """Datos de la boleta normalizados y sin datos que no hacen falta (número de cuenta)."""
    out: dict = {k: _text(datos.get(k)) for k in KEEP if k not in ("total_ingresos", "total_descuentos", "neto_pagar",
                                                                    "afecto_cargas_sociales")}
    for k in ("total_ingresos", "total_descuentos", "neto_pagar", "afecto_cargas_sociales"):
        out[k] = str(_dec(datos.get(k)))
    for k in ("ingresos", "descuentos"):
        out[k] = [{"concepto": _text(i.get("concepto")), "monto": str(_dec(i.get("monto")))}
                  for i in (datos.get(k) or []) if isinstance(i, dict)]
    out["dni"] = re.sub(r"\D", "", out["dni"])[:8]
    return out


def period_age_months(periodo: str, today: date) -> int | None:
    """Meses desde el periodo de la boleta («NOVIEMBRE 2026», «NOVIEMBRE-2026»…) hasta hoy."""
    parts = re.split(r"[\s\-/]+", (periodo or "").strip().upper())
    if len(parts) < 2 or parts[0] not in MONTHS or not parts[1].isdigit():
        return None
    return (today.year - int(parts[1])) * 12 + (today.month - MONTHS[parts[0]])


@dataclass
class Line:
    concepto: str
    monto: Decimal
    motivo: str


@dataclass
class Evaluation:
    priority_mode: bool
    subtract_ignored: bool
    total_income: Decimal
    excluded_income: Decimal
    valid_income: Decimal
    legal_discounts: Decimal
    net_after_legal: Decimal
    base_capacity: Decimal  # 50 %
    prior_discounts: Decimal  # no de ley, antes del descuento CB
    ignored_discounts: Decimal  # después del descuento CB
    total_discounts: Decimal
    cb_discount: Decimal
    capacity: Decimal  # cuota CB máxima
    available: Decimal  # capacidad − descuento CB
    excluded_lines: list[Line] = field(default_factory=list)
    legal_lines: list[Line] = field(default_factory=list)
    prior_lines: list[Line] = field(default_factory=list)
    ignored_lines: list[Line] = field(default_factory=list)
    cb_lines: list[Line] = field(default_factory=list)


def evaluate(datos: dict, priority_mode: bool = True, subtract_ignored: bool = False) -> Evaluation:
    total_income = _dec(datos.get("total_ingresos"))
    total_disc = _dec(datos.get("total_descuentos"))
    ingresos = [i for i in datos.get("ingresos") or [] if isinstance(i, dict)]
    descuentos = [d for d in datos.get("descuentos") or [] if isinstance(d, dict)]

    excluded: list[Line] = []
    if priority_mode:
        for i in ingresos:
            kw = next((k for k in EXCLUDED_INCOME if k in _text(i.get("concepto")).lower()), None)
            if kw:
                excluded.append(Line(_text(i.get("concepto")), _dec(i.get("monto")), f"No permanente («{kw}»)"))
    excluded_sum = sum((x.monto for x in excluded), ZERO)
    valid = max(total_income - excluded_sum, ZERO)

    cb_idx = [n for n, d in enumerate(descuentos) if _CB.search(_text(d.get("concepto")).upper())]
    first_cb = cb_idx[0] if cb_idx else None
    cb_lines = [Line(_text(descuentos[n].get("concepto")), _dec(descuentos[n].get("monto")), "Cooperativa CB") for n in cb_idx]
    cb = sum((x.monto for x in cb_lines), ZERO)

    legal: list[Line] = []
    prior: list[Line] = []
    ignored: list[Line] = []
    for n, d in enumerate(descuentos):
        if n in cb_idx:
            continue
        concepto, monto = _text(d.get("concepto")), _dec(d.get("monto"))
        if not priority_mode:
            legal.append(Line(concepto, monto, "Descuento"))
        elif first_cb is None or n < first_cb:
            if any(k in concepto.lower() for k in LEGAL_DISCOUNT):
                legal.append(Line(concepto, monto, "De ley / obligatorio"))
            else:
                prior.append(Line(concepto, monto, "Antes del descuento CB: tiene prioridad"))
        else:
            ignored.append(Line(concepto, monto, "Después del descuento CB: " + ("se resta" if subtract_ignored else "se ignora")))

    s = lambda ls: sum((x.monto for x in ls), ZERO)  # noqa: E731
    legal_sum, prior_sum, ignored_sum = s(legal), s(prior), s(ignored)
    if not priority_mode:
        # Sin detalle, el total de descuentos manda (menos el de la cooperativa)
        legal_sum = max(total_disc - cb, ZERO) if not descuentos else legal_sum
        net = valid
        base = (valid * Decimal("0.5")).quantize(CENT, ROUND_HALF_UP)
        capacity = base - legal_sum
    else:
        net = max(valid - legal_sum, ZERO)
        base = (net * Decimal("0.5")).quantize(CENT, ROUND_HALF_UP)
        capacity = base - prior_sum - (ignored_sum if subtract_ignored else ZERO)
    return Evaluation(priority_mode, subtract_ignored, total_income, excluded_sum, valid, legal_sum, net, base,
                      prior_sum, ignored_sum, total_disc, cb, capacity, capacity - cb,
                      excluded, legal, prior, ignored, cb_lines)


def status_of(ev: Evaluation) -> str:
    if ev.capacity <= 0:
        return "SIN_LIQUIDEZ"
    if ev.available > 0:
        return "APROBADO"
    return "REDUCIR"


# ---------------------------------------------------------------- API read-boletas (flujo con captcha manual)


class BoletaApiError(Exception):
    pass


def _call(method: str, path: str, body: dict | None = None, timeout: int = 60) -> tuple[bytes, str]:
    """Llama a la API. Si el servidor corta la conexión sin responder (le pasa a menudo), reintenta hasta 3 veces."""
    for attempt in range(3):
        try:
            return _call_once(method, path, body, timeout)
        except _Dropped as e:
            if attempt == 2:
                raise BoletaApiError(f"No se pudo conectar con el servidor de boletas ({e}). Vuelve a intentar.") from None
            time.sleep(1 + attempt)
    raise AssertionError  # no se llega


class _Dropped(Exception):
    pass


def _call_once(method: str, path: str, body: dict | None, timeout: int) -> tuple[bytes, str]:
    s = get_settings()
    if not s.boleta_api_token:
        raise BoletaApiError("Falta configurar BOLETA_API_TOKEN en el servidor para leer boletas.")
    req = urllib.request.Request(
        f"{s.boleta_api_url.rstrip('/')}/{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Accept": "application/json", "Content-Type": "application/json",
                 "Authorization": f"Bearer {s.boleta_api_token}", "User-Agent": "GrupoCB/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (URL fija de configuración)
            return r.read(), r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            j = json.loads(raw)
            msg = j.get("error") or j.get("detail") or j.get("message") if isinstance(j, dict) else None
        except ValueError:
            msg = None
        if isinstance(msg, dict | list):
            msg = None
        raise BoletaApiError(str(msg) if msg else f"El servidor de boletas respondió con error ({e.code}).") from None
    except (urllib.error.URLError, OSError) as e:  # conexión cortada, sin respuesta, tiempo agotado
        raise _Dropped(str(getattr(e, "reason", e))) from None


def _json(raw: bytes) -> dict:
    try:
        j = json.loads(raw)
    except ValueError:
        raise BoletaApiError("El servidor de boletas devolvió una respuesta no válida.") from None
    if not isinstance(j, dict):
        raise BoletaApiError("El servidor de boletas devolvió una respuesta no válida.")
    return j


def start(qr_url: str) -> dict:
    """Abre una sesión con el QR; devuelve {session_id, captcha (base64), expires_in}."""
    j = _json(_call("POST", "iniciar", {"url": qr_url.strip()}, timeout=45)[0])
    sid = str(j.get("sesion_id") or "")
    if not sid:
        raise BoletaApiError(str(j.get("error") or "El servidor de boletas no abrió la sesión."))
    img = j.get("captcha_img_base64") or captcha(sid)
    return {"session_id": sid, "captcha": img, "expires_in": int(j.get("expira_en_seg") or 600)}


def captcha(session_id: str) -> str:
    raw, ctype = _call("GET", f"captcha/{urllib.request.quote(session_id, safe='')}", timeout=30)
    if "application/json" in ctype:
        img = _json(raw).get("captcha_img_base64")
        if not img:
            raise BoletaApiError("El servidor de boletas no devolvió la imagen del captcha.")
        return str(img)
    return base64.b64encode(raw).decode()


def validate(session_id: str, text: str) -> dict:
    """Envía el captcha que escribió el usuario. Devuelve {ok, datos, pdf} o {ok: False, error, captcha}."""
    code = "".join(text.split()).upper()  # el MINEDU lo pide en mayúsculas
    j = _json(_call("POST", "validar", {"sesion_id": session_id, "captcha": code})[0])
    if j.get("success") and isinstance(j.get("datos"), dict):
        return {"ok": True, "datos": clean_boleta(j["datos"]), "pdf": j.get("pdf")}
    detail = j.get("detail")
    return {"ok": False, "error": str(j.get("error") or j.get("message") or (detail if isinstance(detail, str) else "")
                                     or "No se pudo leer la boleta."),
            "captcha": j.get("nuevo_captcha_img_base64")}
