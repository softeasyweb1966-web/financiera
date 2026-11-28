from flask import Blueprint, render_template, request, redirect, url_for, flash, send_file, current_app, g
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from app import abonos_obligaciones as abonos_service
from app import intereses_obligaciones as intereses_service
from app import db
from app.models import (
    Obligacion, AmortizacionObligacion, PagoObligacion, HistorialPagoObligacion, Refinanciacion, AbonoCapitalObligacion, AjusteObligacion,
    Tercero, Concepto, Categoria, MedioPago
)
from app.conceptos_estado import cargar_historial_conceptos, concepto_activo_en_periodo
from calendar import monthrange
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO
from sqlalchemy import func
import json
import math
import re

obligaciones_bp = Blueprint('obligaciones', __name__, url_prefix='/obligaciones')

MESES = ['Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio',
         'Julio', 'Agosto', 'Septiembre', 'Octubre', 'Noviembre', 'Diciembre']
MAX_COMPROBANTE_SIZE = 5 * 1024 * 1024

# Corrección histórica del préstamo Mercedes: el cambio de cuota se hizo
# directamente sobre la obligación y no dejó una refinanciación registrada.
_MERCEDES_CAMBIO_CUOTA = date(2026, 8, 22)


def _es_cuota_historica_mercedes(obligacion, anio, mes):
    texto = ' '.join((
        getattr(getattr(obligacion, 'tercero', None), 'nombre', '') or '',
        getattr(getattr(obligacion, 'concepto', None), 'nombre', '') or '',
        obligacion.referencia or '',
    )).lower()
    return 'merced' in texto and date(anio, mes, 1) <= _MERCEDES_CAMBIO_CUOTA.replace(day=1)

MODALIDADES = [
    ('bancario_cuota_fija', 'Bancario cuota fija'),
    ('credito_con_amortizacion', 'Credito con amortizacion'),
    ('solo_interes', 'Solo interés mensual (capital al final)'),
    ('cadena', 'Cadena (cuota fija entre personas)'),
    ('pago_total_pactado', 'Pago total pactado'),
    ('prestamo_corto_plazo', 'Préstamo a días (corto plazo)'),
    ('capital_fijo_anticipado', 'Capital fijo e interés anticipado'),
]

MODALIDAD_LABELS = dict(MODALIDADES)


def _validar_tipo_interes_form():
    tipo = request.form.get('tipo_interes', '')
    if tipo not in ('', 'anticipado', 'vencido'):
        flash('Seleccione interés anticipado o vencido.', 'danger')
        return False
    if tipo and request.form.get('modalidad') == 'solo_interes':
        inicio = _date_or_none(request.form.get('fecha_inicio'))
        fin = _date_or_none(request.form.get('fecha_vencimiento'))
        if not inicio or (fin and fin <= inicio) or request.form.get('frecuencia_pago', 'mensual') != 'mensual':
            flash('El calendario de intereses requiere fecha de inicio, vencimiento posterior y frecuencia mensual.', 'danger')
            return False
    return True


@obligaciones_bp.before_request
def proteger_plan_abonos():
    if request.method != 'POST':
        return
    endpoint = request.endpoint.rsplit('.', 1)[-1]
    if endpoint in ('revertir_abono', 'nueva'):
        return
    args = request.view_args or {}
    pago = db.session.get(PagoObligacion, args['pago_id']) if args.get('pago_id') else None
    oid = pago.obligacion_id if pago else args.get('id') or request.form.get('obligacion_id', type=int)
    if not oid:
        return
    o = Obligacion.query.filter_by(id=oid).with_for_update().first()
    if not o:
        return
    if endpoint not in ('anular_deuda', 'revertir_deuda', 'pagar_capital_intereses'):
        periodo = (pago.anio, pago.mes) if pago else (request.form.get('anio', type=int), request.form.get('mes', type=int))
        if any(not a.revertido and (a.anio, a.mes) == periodo for a in o.ajustes_deuda):
            flash('Primero revierta la anulación de deuda de este período para modificar sus pagos.', 'warning')
            return redirect(url_for('obligaciones.gestionar_deuda', id=o.id))
    if o.fecha_pago_capital and endpoint in ('editar', 'refinanciar', 'abonar_capital'):
        flash('El capital ya está cancelado. Gestione las cuotas de intereses pendientes.', 'warning')
        return redirect(url_for('obligaciones.gestionar_deuda', id=o.id))
    if endpoint == 'abonar_capital':
        return
    if hasattr(o, '_abono_plan_cache'):
        del o._abono_plan_cache
    abono = abonos_service.activo(o)
    if not abono:
        return
    error = None
    if endpoint in ('editar', 'refinanciar'):
        error = 'La obligación tiene un calendario de abonos vigente. Registre un nuevo acuerdo para cambiar sus condiciones.'
    elif pago and not abonos_service.plan_periodo(o, pago.anio, pago.mes):
        error = 'Este pago es anterior al último abono o está cubierto por él. Revise o revierta el abono antes de modificarlo.'
    elif endpoint == 'registrar_pago':
        anio, mes = request.form.get('anio', type=int), request.form.get('mes', type=int)
        if not anio or not mes or not abonos_service.plan_periodo(o, anio, mes):
            error = 'Este período no tiene una cuota pendiente en el calendario vigente del abono.'
    if error:
        flash(error, 'warning')
        return redirect(url_for('obligaciones.refinanciaciones', id=o.id))


def _impacto_pago_acuerdo(obligacion, pago, revertir=False):
    if not obligacion:
        return False
    a = abonos_service.activo(obligacion)
    if not a or a.opcion_recalculo != 'acuerdo':
        return False
    if pago.estado not in ('pagado', 'parcial'):
        return True
    # En acuerdos el saldo es el total pactado, incluidos los intereses restantes.
    importe = (float(pago.valor_pagado or 0) - float(pago.componente_otros or 0)
               - float(pago.componente_anticipo or 0))
    importe = max(importe, 0)
    signo = 1 if revertir else -1
    obligacion.saldo_actual = float(obligacion.saldo_actual or 0) + signo * importe
    if pago.estado == 'pagado':
        obligacion.cuotas_pagadas = max((obligacion.cuotas_pagadas or 0) - signo, 0)
    return True


def _monto_pago_plan(obligacion, valor):
    if abonos_service.activo(obligacion):
        raw = _money_raw_or_none(valor, scale=2)
        return Decimal(raw) if raw is not None else None
    return _money_raw_or_none(valor)


def _es_modalidad_amortizacion(modalidad):
    return modalidad in ('credito_con_amortizacion', 'bancario_tabla_amortizacion')


def _tabla_amortizacion_map(obligacion):
    cache = getattr(obligacion, '_tabla_amortizacion_cache', None)
    if cache is None:
        cache = {}
        for fila in obligacion.amortizaciones.all():
            if fila.fecha_pago:
                cache[(fila.fecha_pago.year, fila.fecha_pago.month)] = fila
        setattr(obligacion, '_tabla_amortizacion_cache', cache)
    return cache


def _fila_amortizacion_periodo(obligacion, anio, mes):
    if not obligacion or not _es_modalidad_amortizacion(obligacion.modalidad):
        return None
    return _tabla_amortizacion_map(obligacion).get((anio, mes))


def _valor_total_amortizacion(fila):
    if not fila:
        return 0
    return (
        float(fila.capital or 0)
        + float(fila.intereses or 0)
        + float(fila.seguro_vida or 0)
        + float(fila.otros or 0)
    )


def _obligacion_usa_tabla_amortizacion_en_periodo(obligacion, anio, mes):
    if obligacion and abonos_service.plan_periodo(obligacion, anio, mes) is not None:
        return False
    if not obligacion or not _es_modalidad_amortizacion(obligacion.modalidad):
        return False

    periodo = date(anio, mes, 1)
    fecha_inicio_tabla = _coerce_date(obligacion.fecha_inicio_amortizacion)
    if fecha_inicio_tabla and periodo < fecha_inicio_tabla.replace(day=1):
        return False

    return _fila_amortizacion_periodo(obligacion, anio, mes) is not None


def _componentes_programados_periodo(obligacion, anio, mes):
    if obligacion.modalidad == 'capital_fijo_anticipado':
        inicio = _coerce_date(obligacion.fecha_inicio)
        periodo = date(anio, mes, 1)
        if not inicio or periodo < inicio.replace(day=1):
            return {'capital': 0, 'interes': 0, 'seguro_vida': 0, 'otros': 0, 'total': 0,
                    'tasa_namv': None, 'saldo_capital': float(obligacion.saldo_actual or obligacion.capital_inicial or 0),
                    'fecha_pago': None}
        numero = (periodo.year - inicio.year) * 12 + periodo.month - inicio.month
        capital_inicial = Decimal(str(obligacion.capital_inicial or obligacion.saldo_actual or 0))
        abono = Decimal(str(obligacion.valor_cuota_capital or 0))
        tasa = Decimal(str(obligacion.tasa_interes_mensual or 0)) / 100
        # Primera cuota: sólo interés anticipado. Desde la segunda, primero
        # se aplica el abono fijo y el interés se calcula sobre el saldo nuevo.
        if numero == 0:
            capital = Decimal('0')
            base_interes = capital_inicial
        else:
            capital = min(abono, max(capital_inicial - abono * numero, Decimal('0')))
            base_interes = max(capital_inicial - abono * numero, Decimal('0'))
        interes = (base_interes * tasa).quantize(Decimal('0.01'))
        saldo = max(capital_inicial - abono * (numero if numero == 0 else numero + 1), Decimal('0'))
        return {'capital': float(capital), 'interes': float(interes), 'seguro_vida': 0, 'otros': 0,
                'total': float(capital + interes), 'tasa_namv': None, 'saldo_capital': float(saldo),
                'fecha_pago': inicio.replace(day=min(obligacion.dia_limite_pago or inicio.day,
                                                     monthrange(anio, mes)[1]))}
    if intereses_service.aplica(obligacion) and not abonos_service.activo(obligacion):
        fechas = _fechas_programadas_obligacion(obligacion, anio, mes)
        total = _valor_programado_mes_obligacion(obligacion, anio, mes)
        return {'capital': 0, 'interes': total, 'seguro_vida': 0, 'otros': 0,
                'total': total, 'tasa_namv': None, 'saldo_capital': float(obligacion.saldo_actual or 0),
                'fecha_pago': fechas[0] if fechas else None}
    plan = abonos_service.plan_periodo(obligacion, anio, mes)
    if plan is not None:
        fila = plan[0] if plan else {}
        return {'capital': float(fila.get('capital', 0)), 'interes': float(fila.get('interes', 0)),
                'seguro_vida': 0, 'otros': 0, 'total': float(fila.get('total', 0)),
                'tasa_namv': None, 'saldo_capital': None,
                'fecha_pago': date.fromisoformat(fila['fecha']) if fila else None}
    fila = _fila_amortizacion_periodo(obligacion, anio, mes)
    if fila and _obligacion_usa_tabla_amortizacion_en_periodo(obligacion, anio, mes):
        return {
            'capital': float(fila.capital or 0),
            'interes': float(fila.intereses or 0),
            'seguro_vida': float(fila.seguro_vida or 0),
            'otros': float(fila.otros or 0),
            'total': _valor_total_amortizacion(fila),
            'tasa_namv': float(fila.tasa_namv or 0) if fila.tasa_namv is not None else None,
            'saldo_capital': float(fila.saldo_capital or 0) if fila.saldo_capital is not None else None,
            'fecha_pago': fila.fecha_pago,
        }

    total = 0
    if obligacion.valor_cuota_capital is not None or obligacion.valor_cuota_interes is not None:
        total = float(obligacion.valor_cuota_capital or 0) + float(obligacion.valor_cuota_interes or 0)
    elif obligacion.valor_cuota_fija is not None:
        total = float(obligacion.valor_cuota_fija or 0)

    return {
        'capital': float(obligacion.valor_cuota_capital or 0),
        'interes': float(obligacion.valor_cuota_interes or 0),
        'seguro_vida': 0,
        'otros': 0,
        'total': total,
        'tasa_namv': None,
        'saldo_capital': None,
        'fecha_pago': None,
    }


def _componentes_pago_total(
    componente_capital_num,
    componente_interes_num,
    componente_seguro_vida_num,
    componente_otros_num,
    componente_anticipo_num=None,
):
    return (
        float(componente_capital_num or 0)
        + float(componente_interes_num or 0)
        + float(componente_seguro_vida_num or 0)
        + float(componente_otros_num or 0)
        + float(componente_anticipo_num or 0)
    )


def _aplicar_excedente_pago(
    valor_causado_num,
    valor_pagado_num,
    componente_otros,
    componente_otros_num,
    componente_anticipo,
    componente_anticipo_num,
    destino_excedente,
    otros_incluye_excedente=False,
):
    excedente_num = 0
    if (
        valor_causado_num is not None
        and valor_pagado_num is not None
        and valor_pagado_num > valor_causado_num
    ):
        excedente_num = round(valor_pagado_num - valor_causado_num, 2)
        if (destino_excedente or 'mora') == 'anticipo':
            componente_anticipo_num = round(float(componente_anticipo_num or 0) + excedente_num, 2)
            componente_anticipo = _money_raw_or_none(componente_anticipo_num, scale=2)
        elif not otros_incluye_excedente:
            componente_otros_num = round(float(componente_otros_num or 0) + excedente_num, 2)
            componente_otros = _money_raw_or_none(componente_otros_num, scale=2)

    return (
        componente_otros,
        componente_otros_num,
        componente_anticipo,
        componente_anticipo_num,
        excedente_num,
    )


def _parsear_tabla_amortizacion(texto):
    filas = []
    periodos = set()

    for indice, linea_original in enumerate((texto or '').splitlines(), start=1):
        linea = ' '.join(linea_original.strip().split())
        if not linea:
            continue
        if 'FECHA' in linea.upper() and 'PAGO' in linea.upper():
            continue

        tokens = re.findall(r'\d{2}/\d{2}/\d{4}|\$?-?[\d,]+(?:\.\d+)?%?', linea)
        if len(tokens) not in (6, 7):
            return None, f'La linea {indice} no tiene el formato esperado para la tabla de amortizacion.'

        fecha_pago = _coerce_date(tokens[0])
        if not fecha_pago:
            return None, f'La fecha de la linea {indice} no es valida.'

        if len(tokens) == 6:
            capital_token, intereses_token, seguro_token, tasa_token, saldo_token = tokens[1:]
            otros_token = '0'
        else:
            capital_token, intereses_token, seguro_token, otros_token, tasa_token, saldo_token = tokens[1:]

        periodo = (fecha_pago.year, fecha_pago.month)
        if periodo in periodos:
            return None, f'La tabla tiene mas de una cuota para {fecha_pago.strftime("%m/%Y")}.'
        periodos.add(periodo)

        tasa_limpia = str(tasa_token).replace('%', '').strip()
        filas.append({
            'fecha_pago': fecha_pago,
            'capital': _money_raw_or_none(capital_token),
            'intereses': _money_raw_or_none(intereses_token),
            'seguro_vida': _money_raw_or_none(seguro_token) or '0',
            'otros': _money_raw_or_none(otros_token) or '0',
            'tasa_namv': _money_raw_or_none(tasa_limpia, scale=4),
            'saldo_capital': _money_raw_or_none(saldo_token),
        })

    filas.sort(key=lambda item: item['fecha_pago'])
    return filas, None


def _serializar_tabla_amortizacion(obligacion):
    if not obligacion:
        return ''

    filas = obligacion.amortizaciones.order_by(AmortizacionObligacion.fecha_pago.asc()).all()
    if not filas:
        return ''

    lineas = ['FECHA PAGO\tCAPITAL\tINTERESES\tSEGURO VIDA\tOTROS\tTASA NAMV\tSALDO CAPITAL']
    for fila in filas:
        lineas.append(
            '\t'.join([
                fila.fecha_pago.strftime('%d/%m/%Y'),
                f'${float(fila.capital or 0):,.2f}',
                f'${float(fila.intereses or 0):,.2f}',
                f'${float(fila.seguro_vida or 0):,.2f}',
                f'${float(fila.otros or 0):,.2f}',
                f'{float(fila.tasa_namv or 0):.4f}%',
                f'${float(fila.saldo_capital or 0):,.2f}',
            ])
        )
    return '\n'.join(lineas)


def _guardar_tabla_amortizacion(obligacion, filas):
    AmortizacionObligacion.query.filter_by(obligacion_id=obligacion.id).delete()
    for fila in filas:
        db.session.add(AmortizacionObligacion(obligacion_id=obligacion.id, **fila))
    setattr(obligacion, '_tabla_amortizacion_cache', None)


def _conceptos_activos_categoria(nombre_categoria, anio, mes):
    cat = Categoria.query.filter_by(nombre=nombre_categoria).first()
    conceptos = Concepto.query.filter_by(categoria_id=cat.id).order_by(Concepto.nombre).all() if cat else []
    historiales = cargar_historial_conceptos([c.id for c in conceptos])
    return [
        c for c in conceptos
        if concepto_activo_en_periodo(c, anio, mes, historiales.get(c.id, []))
    ]


def _valor_estimado_obligacion(obligacion, ultimo_pago=None):
    abono = abonos_service.activo(obligacion)
    if abono:
        pendientes = [f for f in abono.datos['plan'] if f['fecha'] >= date.today().isoformat()]
        return float(pendientes[0]['total']) if pendientes else 0
    if _es_modalidad_amortizacion(obligacion.modalidad):
        fecha_inicio_tabla = _coerce_date(obligacion.fecha_inicio_amortizacion)
        periodo_hoy = date.today().replace(day=1)
        if not fecha_inicio_tabla or periodo_hoy >= fecha_inicio_tabla.replace(day=1):
            tabla = _tabla_amortizacion_map(obligacion)
            fila = tabla.get((date.today().year, date.today().month))
            if not fila and tabla:
                fila = tabla.get(min(tabla.keys()))
            if fila:
                return _valor_total_amortizacion(fila)
    if obligacion.valor_cuota_fija:
        return float(obligacion.valor_cuota_fija)
    if obligacion.valor_cuota_capital is not None or obligacion.valor_cuota_interes is not None:
        return float(obligacion.valor_cuota_capital or 0) + float(obligacion.valor_cuota_interes or 0)
    if obligacion.interes_mensual_calculado:
        return obligacion.interes_mensual_calculado
    if obligacion.cuota_francesa_calculada:
        return obligacion.cuota_francesa_calculada
    if ultimo_pago and ultimo_pago.valor_causado:
        return float(ultimo_pago.valor_causado)
    if ultimo_pago and ultimo_pago.valor_pagado:
        return float(ultimo_pago.valor_pagado)
    return 0


def _fuente_valor_estimado_obligacion(obligacion, ultimo_pago=None):
    if (
        _es_modalidad_amortizacion(obligacion.modalidad)
        and obligacion.amortizaciones.count() > 0
        and (
            not _coerce_date(obligacion.fecha_inicio_amortizacion)
            or date.today().replace(day=1) >= _coerce_date(obligacion.fecha_inicio_amortizacion).replace(day=1)
        )
    ):
        return 'tabla_amortizacion'
    if obligacion.valor_cuota_fija:
        return 'cuota_fija'
    if obligacion.valor_cuota_capital is not None or obligacion.valor_cuota_interes is not None:
        return 'desglose'
    if obligacion.interes_mensual_calculado:
        return 'interes_mensual'
    if obligacion.cuota_francesa_calculada:
        return 'cuota_francesa'
    if ultimo_pago and ultimo_pago.valor_causado:
        return 'ultimo_causado'
    if ultimo_pago and ultimo_pago.valor_pagado:
        return 'ultimo_pago'
    return 'sin_dato'


def _registrar_historial_pago_obligacion(pago, accion, motivo=None):
    historial = HistorialPagoObligacion(
        pago_obligacion_id=pago.id,
        obligacion_id=pago.obligacion_id,
        anio=pago.anio,
        mes=pago.mes,
        accion=accion,
        motivo=motivo,
        estado=pago.estado,
        valor_causado=pago.valor_causado,
        fecha_causacion=pago.fecha_causacion,
        valor_pagado=pago.valor_pagado,
        componente_capital=pago.componente_capital,
        componente_interes=pago.componente_interes,
        componente_seguro_vida=pago.componente_seguro_vida,
        componente_otros=pago.componente_otros,
        componente_anticipo=pago.componente_anticipo,
        numero_cuota=pago.numero_cuota,
        dia_pago_reportado=pago.dia_pago_reportado,
        fecha_pago=pago.fecha_pago,
        medio_pago_id=pago.medio_pago_id,
        comprobante_nombre=pago.comprobante_nombre,
        observaciones=pago.observaciones,
    )
    db.session.add(historial)


def _revertir_impacto_pago(obligacion, pago):
    if _impacto_pago_acuerdo(obligacion, pago, revertir=True):
        return
    if not obligacion or pago.estado not in ('pagado', 'parcial') or not pago.componente_capital:
        return

    if obligacion.saldo_actual is not None:
        obligacion.saldo_actual = float(obligacion.saldo_actual) + float(pago.componente_capital)
    if pago.estado == 'pagado':
        obligacion.cuotas_pagadas = max((obligacion.cuotas_pagadas or 0) - 1, 0)


def _aplicar_impacto_pago(obligacion, pago):
    if _impacto_pago_acuerdo(obligacion, pago):
        return
    if not obligacion or pago.estado not in ('pagado', 'parcial') or not pago.componente_capital:
        return

    if obligacion.saldo_actual is not None:
        obligacion.saldo_actual = float(obligacion.saldo_actual) - float(pago.componente_capital)
    if pago.estado == 'pagado':
        obligacion.cuotas_pagadas = (obligacion.cuotas_pagadas or 0) + 1


def _estado_visible_pago(pago, cuota_referencia=None):
    if not pago:
        return 'sin_causar'
    ajustes = sum(float(a.valor) for a in pago.obligacion.ajustes_deuda
                  if not a.revertido and (a.anio, a.mes) == (pago.anio, pago.mes))
    if ajustes and float(pago.valor_causado or cuota_referencia or 0) <= float(pago.valor_pagado or 0) + ajustes:
        return 'saldo_anulado'
    if pago.estado == 'anulado':
        return 'sin_causar'
    if pago.estado == 'acordado':
        return 'acordado'

    valor_pagado = _float_or_none(pago.valor_pagado) or 0
    valor_causado = _float_or_none(pago.valor_causado)
    base = valor_causado if valor_causado is not None and valor_causado > 0 else (_float_or_none(cuota_referencia) or 0)

    if _es_cuota_historica_mercedes(pago.obligacion, pago.anio, pago.mes):
        base = 450000

    # Una refinanciación cambia la cuota vigente, no la cuota histórica. Si
    # una cuota anterior fue registrada como pagada pero no tenía causación
    # guardada, no debemos compararla contra el nuevo importe (por ejemplo,
    # $450.000 pagados antes del cambio a $900.000).
    if valor_pagado > 0:
        fecha_periodo = date(pago.anio, pago.mes, 1)
        refi_historica = any(
            r.fecha_refinanciacion >= fecha_periodo
            and (r.nuevo_valor_cuota is not None
                 or r.nuevo_valor_cuota_capital is not None
                 or r.nuevo_valor_cuota_interes is not None)
            for r in pago.obligacion.refinanciaciones
        )
        fecha_pago = pago.fecha_pago or date(pago.anio, pago.mes, 1)
        cambio_posterior = any(
            r.fecha_refinanciacion >= fecha_pago
            and (r.nuevo_valor_cuota is not None
                 or r.nuevo_valor_cuota_capital is not None
                 or r.nuevo_valor_cuota_interes is not None)
            for r in pago.obligacion.refinanciaciones
        )
        if refi_historica and cambio_posterior:
            base = valor_pagado

    # Algunos pagos parciales históricos quedaron con estado "parcial" aun
    # cuando los abonos posteriores ya cubrieron toda la cuota. La vista debe
    # determinar el estado por el acumulado real pagado.
    if base > 0 and valor_pagado + 1 >= base:
        return 'pagado'

    # Corrige registros que quedaron como "pagado" aunque el valor no cubrio la cuota completa.
    if pago.estado == 'pagado' and base > 0 and valor_pagado > 0 and valor_pagado + 1 < base:
        return 'parcial'

    return pago.estado


def _resolver_dia_pago(dia_valor, fecha_pago_valor=None):
    valor_fuente = dia_valor
    if valor_fuente in (None, '') and fecha_pago_valor:
        try:
            valor_fuente = datetime.strptime(fecha_pago_valor, '%Y-%m-%d').day
        except ValueError:
            valor_fuente = None

    if valor_fuente in (None, ''):
        return None, None

    try:
        dia = int(valor_fuente)
    except (TypeError, ValueError):
        return None, 'El dia de pago debe ser un numero entre 1 y 31.'

    if dia < 1 or dia > 31:
        return None, 'El dia de pago debe estar entre 1 y 31.'

    return dia, None


def _leer_comprobante(archivo):
    if not archivo or not archivo.filename:
        return None, None, None, None

    contenido = archivo.read()
    if not contenido:
        return None, None, None, 'El comprobante adjunto esta vacio.'

    if len(contenido) > MAX_COMPROBANTE_SIZE:
        return None, None, None, 'El comprobante supera el limite de 5 MB.'

    return archivo.filename[:255], (archivo.mimetype or 'application/octet-stream')[:120], contenido, None


def _aplicar_dia_pago_obligacion(obligacion, nuevo_dia):
    if not nuevo_dia:
        return

    obligacion.dia_limite_pago = nuevo_dia

    if obligacion.modalidad == 'cadena' and obligacion.fecha_inicio and (obligacion.frecuencia_pago or 'mensual').lower() != 'quincenal':
        ultimo_dia = monthrange(obligacion.fecha_inicio.year, obligacion.fecha_inicio.month)[1]
        obligacion.fecha_inicio = obligacion.fecha_inicio.replace(day=min(nuevo_dia, ultimo_dia))

    if obligacion.modalidad == 'pago_total_pactado' and obligacion.fecha_vencimiento:
        ultimo_dia = monthrange(obligacion.fecha_vencimiento.year, obligacion.fecha_vencimiento.month)[1]
        obligacion.fecha_vencimiento = obligacion.fecha_vencimiento.replace(day=min(nuevo_dia, ultimo_dia))


def _rango_mes(anio, mes):
    ultimo_dia = monthrange(anio, mes)[1]
    return date(anio, mes, 1), date(anio, mes, ultimo_dia)


def _mes_intersecta_rango(fecha_inicio, fecha_final, anio, mes):
    inicio_mes, fin_mes = _rango_mes(anio, mes)
    if fecha_inicio and fecha_inicio > fin_mes:
        return False
    if fecha_final and fecha_final < inicio_mes:
        return False
    return True


def _ajustar_fecha_al_rango_mes(fecha_programada, fecha_inicio, fecha_final, anio, mes):
    if not fecha_programada:
        return None

    inicio_mes, fin_mes = _rango_mes(anio, mes)
    fecha_ajustada = fecha_programada

    if fecha_inicio and inicio_mes <= fecha_inicio <= fin_mes and fecha_ajustada < fecha_inicio:
        fecha_ajustada = fecha_inicio

    if fecha_final and inicio_mes <= fecha_final <= fin_mes and fecha_ajustada > fecha_final:
        fecha_ajustada = fecha_final

    if fecha_ajustada < inicio_mes or fecha_ajustada > fin_mes:
        return None

    return fecha_ajustada


def _coerce_date(valor):
    if not valor:
        return None
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    if isinstance(valor, str):
        for fmt in ('%Y-%m-%d', '%d/%m/%Y'):
            try:
                return datetime.strptime(valor, fmt).date()
            except ValueError:
                continue
    return None


def _coerce_day(valor):
    try:
        dia = int(valor)
    except (TypeError, ValueError):
        return None
    return dia if 1 <= dia <= 31 else None


def _dia_base_obligacion(obligacion, fecha_inicio=None):
    dia_limite_pago = _coerce_day(obligacion.dia_limite_pago)
    if dia_limite_pago:
        return dia_limite_pago

    fecha_inicio = fecha_inicio or _coerce_date(obligacion.fecha_inicio)
    if fecha_inicio:
        return fecha_inicio.day

    return None


def _obligacion_operativa_en_periodo(obligacion, anio, mes):
    fecha_finalizacion = _coerce_date(obligacion.fecha_finalizacion)
    if not fecha_finalizacion:
        return True

    inicio_periodo, _ = _rango_mes(anio, mes)
    inicio_finalizacion = fecha_finalizacion.replace(day=1)
    return inicio_periodo <= inicio_finalizacion


def _fechas_programadas_obligacion(obligacion, anio, mes):
    plan = abonos_service.plan_periodo(obligacion, anio, mes)
    if plan is not None:
        return [date.fromisoformat(f['fecha']) for f in plan]
    if abonos_service.cubierto_por_acuerdo(obligacion, anio, mes):
        return []
    if intereses_service.aplica(obligacion):
        return intereses_service.fechas(obligacion, anio, mes)
    inicio_mes, fin_mes = _rango_mes(anio, mes)
    if _obligacion_usa_tabla_amortizacion_en_periodo(obligacion, anio, mes):
        fila = _fila_amortizacion_periodo(obligacion, anio, mes)
        return [fila.fecha_pago] if fila and fila.fecha_pago else []

    fecha_inicio = _coerce_date(obligacion.fecha_inicio)
    fecha_final = _coerce_date(obligacion.fecha_vencimiento)
    dia_base_programado = _dia_base_obligacion(obligacion, fecha_inicio)

    if obligacion.modalidad == 'pago_total_pactado':
        if fecha_final and inicio_mes <= fecha_final <= fin_mes:
            return [fecha_final]
        return []

    if obligacion.modalidad == 'cadena' and fecha_inicio:
        if not _mes_intersecta_rango(fecha_inicio, fecha_final, anio, mes):
            return []

        frecuencia = (obligacion.frecuencia_pago or 'mensual').lower()
        if frecuencia == 'quincenal':
            fechas = []
            actual = fecha_inicio
            while actual < inicio_mes:
                actual += timedelta(days=15)
            while actual <= fin_mes and (not fecha_final or actual <= fecha_final):
                fechas.append(actual)
                actual += timedelta(days=15)
            return fechas

        dia = min(dia_base_programado or fecha_inicio.day, fin_mes.day)
        fecha_mes = _ajustar_fecha_al_rango_mes(
            date(anio, mes, dia), fecha_inicio, fecha_final, anio, mes
        )
        return [fecha_mes] if fecha_mes else []

    if dia_base_programado:
        if not _mes_intersecta_rango(fecha_inicio, fecha_final, anio, mes):
            return []
        try:
            fecha_mes = _ajustar_fecha_al_rango_mes(
                date(anio, mes, min(dia_base_programado, fin_mes.day)),
                fecha_inicio,
                fecha_final,
                anio,
                mes,
            )
        except ValueError:
            return []
        return [fecha_mes] if fecha_mes else []
    return []


def _siguiente_fecha_programada(obligacion, desde_fecha):
    if intereses_service.aplica(obligacion):
        for n in range(601):
            periodo = intereses_service.mes_desde(desde_fecha.replace(day=1), n)
            for fecha in _fechas_programadas_obligacion(obligacion, periodo.year, periodo.month):
                if fecha > desde_fecha:
                    return fecha
        return None
    abono = abonos_service.activo(obligacion)
    if abono:
        return next((date.fromisoformat(f['fecha']) for f in abono.datos['plan']
                     if f['fecha'] > desde_fecha.isoformat()), None)
    fecha_inicio_tabla = _coerce_date(obligacion.fecha_inicio_amortizacion)
    if (
        _es_modalidad_amortizacion(obligacion.modalidad)
        and (not fecha_inicio_tabla or desde_fecha >= fecha_inicio_tabla.replace(day=1))
    ):
        filas = obligacion.amortizaciones.order_by(AmortizacionObligacion.fecha_pago.asc()).all()
        for fila in filas:
            if fila.fecha_pago and fila.fecha_pago > desde_fecha:
                return fila.fecha_pago
        return None

    fecha_inicio = _coerce_date(obligacion.fecha_inicio)
    fecha_final = _coerce_date(obligacion.fecha_vencimiento)
    dia_base_programado = _dia_base_obligacion(obligacion, fecha_inicio)

    if obligacion.modalidad == 'pago_total_pactado':
        if fecha_final and fecha_final > desde_fecha:
            return fecha_final
        return None

    if obligacion.modalidad == 'cadena' and fecha_inicio:
        frecuencia = (obligacion.frecuencia_pago or 'mensual').lower()

        if frecuencia == 'quincenal':
            actual = fecha_inicio
            while actual <= desde_fecha:
                if actual.year == 9999:
                    return None
                actual += timedelta(days=15)
            if fecha_final and actual > fecha_final:
                return None
            return actual

        actual = fecha_inicio
        dia_base = dia_limite_pago or fecha_inicio.day
        while actual <= desde_fecha:
            if actual.year == 9999 and actual.month == 12:
                return None
            siguiente_mes = actual.month + 1
            siguiente_anio = actual.year
            if siguiente_mes > 12:
                siguiente_mes = 1
                siguiente_anio += 1
            actual = date(
                siguiente_anio,
                siguiente_mes,
                min(dia_base, monthrange(siguiente_anio, siguiente_mes)[1])
            )
            if fecha_final and actual > fecha_final:
                return None
            return actual

    if dia_base_programado:
        candidato = date(
            desde_fecha.year,
            desde_fecha.month,
            min(dia_base_programado, monthrange(desde_fecha.year, desde_fecha.month)[1])
        )
        while candidato <= desde_fecha or (fecha_inicio and candidato < fecha_inicio):
            if candidato.year == 9999 and candidato.month == 12:
                return None

            siguiente_mes = candidato.month + 1
            siguiente_anio = candidato.year
            if siguiente_mes > 12:
                siguiente_mes = 1
                siguiente_anio += 1
            candidato = date(
                siguiente_anio,
                siguiente_mes,
                min(dia_base_programado, monthrange(siguiente_anio, siguiente_mes)[1])
            )
        if fecha_final and candidato > fecha_final:
            return None
        return candidato
    return None


def _obligacion_aplica_mes(obligacion, anio, mes):
    return _obligacion_operativa_en_periodo(obligacion, anio, mes) and bool(
        _fechas_programadas_obligacion(obligacion, anio, mes)
    )


def _obligacion_visible_mes(obligacion, anio, mes):
    # La fecha de finalización bloquea todos los meses posteriores, incluso
    # si existen pagos históricos con saldo pendiente.
    fecha_finalizacion = _coerce_date(obligacion.fecha_finalizacion)
    if fecha_finalizacion and (anio, mes) > (fecha_finalizacion.year, fecha_finalizacion.month):
        return False
    # La ausencia de interés este mes no extingue el capital del préstamo.
    if (intereses_service.aplica(obligacion)
            and float(obligacion.saldo_actual or 0) > 0
            and not obligacion.fecha_finalizacion
            and not abonos_service.activo(obligacion)
            and (not obligacion.fecha_inicio
                 or (anio, mes) >= (obligacion.fecha_inicio.year, obligacion.fecha_inicio.month))):
        return True
    for pago_existente in obligacion.pagos.all():
        periodo = (pago_existente.anio, pago_existente.mes)
        if periodo == (anio, mes):
            return True
        if periodo < (anio, mes) and _valor_deuda_periodo_obligacion(
                obligacion, pago_existente, *periodo) > 0:
            return True
    if obligacion.fecha_pago_capital:
        if obligacion.pagos.filter(PagoObligacion.estado.in_(['causado', 'pendiente', 'parcial', 'vencido'])).first():
            return True
        if (obligacion.fecha_pago_capital.year, obligacion.fecha_pago_capital.month) == (anio, mes):
            return True
    abono = abonos_service.activo(obligacion)
    if abono and (anio, mes) == (abono.fecha_abono.year, abono.fecha_abono.month):
        return True
    if not _obligacion_operativa_en_periodo(obligacion, anio, mes):
        return False

    if obligacion.modalidad != 'pago_total_pactado':
        return _obligacion_aplica_mes(obligacion, anio, mes)

    fecha_pactada = _coerce_date(obligacion.fecha_vencimiento)
    if not fecha_pactada:
        return False

    fecha_inicio = _coerce_date(obligacion.fecha_inicio)
    inicio_visible = fecha_inicio.replace(day=1) if fecha_inicio else date(fecha_pactada.year, 1, 1)
    periodo = date(anio, mes, 1)
    fin_visible = fecha_pactada.replace(day=1)
    return inicio_visible <= periodo <= fin_visible


def _es_pactado_informativo_mes(obligacion, anio, mes):
    return (
        obligacion.modalidad == 'pago_total_pactado'
        and _obligacion_visible_mes(obligacion, anio, mes)
        and not _obligacion_aplica_mes(obligacion, anio, mes)
    )


def _valor_programado_mes_obligacion(obligacion, anio, mes, ultimo_pago=None):
    if _es_cuota_historica_mercedes(obligacion, anio, mes):
        return 450000
    base = _valor_programado_sin_ajuste(obligacion, anio, mes, ultimo_pago)
    ajustes = sum(float(a.valor) for a in obligacion.ajustes_deuda
                  if not a.revertido and (a.anio, a.mes) == (anio, mes))
    return max(0, base - ajustes)


def _valor_programado_sin_ajuste(obligacion, anio, mes, ultimo_pago=None):
    if obligacion.modalidad == 'capital_fijo_anticipado':
        return _componentes_programados_periodo(obligacion, anio, mes)['total']
    if intereses_service.aplica(obligacion):
        if not _fechas_programadas_obligacion(obligacion, anio, mes):
            return 0
        if obligacion.interes_cierre is not None:
            return float(obligacion.interes_cierre)
    plan = abonos_service.plan_periodo(obligacion, anio, mes)
    if plan is not None:
        return sum(float(f['total']) for f in plan)
    if abonos_service.cubierto_por_acuerdo(obligacion, anio, mes):
        return 0
    if _obligacion_usa_tabla_amortizacion_en_periodo(obligacion, anio, mes):
        fila = _fila_amortizacion_periodo(obligacion, anio, mes)
        return _valor_total_amortizacion(fila)

    base = _valor_estimado_obligacion(obligacion, ultimo_pago)
    if base <= 0:
        return 0

    if obligacion.modalidad == 'pago_total_pactado':
        return base if _fechas_programadas_obligacion(obligacion, anio, mes) else 0

    if obligacion.modalidad == 'cadena':
        cuotas_mes = len(_fechas_programadas_obligacion(obligacion, anio, mes))
        if cuotas_mes <= 0:
            return 0
        return base * cuotas_mes

    return base


def _periodos_hasta_obligacion(obligacion, anio_hasta, mes_hasta):
    fecha_inicio = _coerce_date(obligacion.fecha_inicio)
    cursor_anio = fecha_inicio.year if fecha_inicio else anio_hasta
    cursor_mes = fecha_inicio.month if fecha_inicio else 1

    while (cursor_anio, cursor_mes) <= (anio_hasta, mes_hasta):
        yield cursor_anio, cursor_mes
        cursor_mes += 1
        if cursor_mes > 12:
            cursor_mes = 1
            cursor_anio += 1


def _valor_deuda_periodo_obligacion(obligacion, pago, anio, mes, ultimo_pago=None):
    if any(not a.revertido and (a.anio, a.mes) == (anio, mes) for a in obligacion.ajustes_deuda):
        return 0
    return _valor_deuda_periodo_sin_ajuste(obligacion, pago, anio, mes, ultimo_pago)


def _valor_deuda_periodo_sin_ajuste(obligacion, pago, anio, mes, ultimo_pago=None):
    if abonos_service.cubierto_por_acuerdo(obligacion, anio, mes):
        return 0
    cuota_base = _valor_programado_mes_obligacion(obligacion, anio, mes, ultimo_pago)
    estado_visible = _estado_visible_pago(pago, cuota_base)

    if not pago or pago.estado == 'anulado':
        return float(cuota_base or 0)

    if estado_visible == 'parcial':
        valor_causado = float(pago.valor_causado or cuota_base or 0)
        valor_pagado = float(pago.valor_pagado or 0)
        return max(valor_causado - valor_pagado, 0)

    if estado_visible in ['pendiente', 'causado', 'vencido', 'sin_causar']:
        return float(pago.valor_causado or cuota_base or 0)

    return 0


def _resumen_vencido_obligacion(obligacion, pagos_por_periodo, anio_hasta, mes_hasta, hoy, ultimo_pago=None):
    total_vencido = 0
    fecha_mora_mas_antigua = None
    cuotas_vencidas = 0

    for anio_periodo, mes_periodo in _periodos_hasta_obligacion(obligacion, anio_hasta, mes_hasta):
        pago = (pagos_por_periodo or {}).get((anio_periodo, mes_periodo))
        if not pago and not _obligacion_aplica_mes(obligacion, anio_periodo, mes_periodo):
            continue

        fechas_programadas = _fechas_programadas_obligacion(obligacion, anio_periodo, mes_periodo)
        fecha_limite = fechas_programadas[0] if fechas_programadas else None
        if not fecha_limite and pago:
            dia = pago.dia_pago_reportado or obligacion.dia_limite_pago or 1
            fecha_limite = date(anio_periodo, mes_periodo, min(dia, monthrange(anio_periodo, mes_periodo)[1]))
        if not fecha_limite or fecha_limite >= hoy:
            continue

        pago = (pagos_por_periodo or {}).get((anio_periodo, mes_periodo))
        valor_deuda = _valor_deuda_periodo_obligacion(
            obligacion, pago, anio_periodo, mes_periodo, ultimo_pago
        )
        if valor_deuda <= 0:
            continue

        total_vencido += valor_deuda
        cuotas_vencidas += 1
        if not fecha_mora_mas_antigua or fecha_limite < fecha_mora_mas_antigua:
            fecha_mora_mas_antigua = fecha_limite

    return {
        'total_vencido': total_vencido,
        'cuotas_vencidas': cuotas_vencidas,
        'fecha_mora_mas_antigua': fecha_mora_mas_antigua,
        'dias_mora_mas_antigua': (fecha_mora_mas_antigua - hoy).days if fecha_mora_mas_antigua else None,
    }


def _componentes_base_periodo(obligacion, anio, mes, pago=None):
    programado = _componentes_programados_periodo(obligacion, anio, mes)
    componentes = {
        'capital': float(programado.get('capital') or 0),
        'interes': float(programado.get('interes') or 0),
        'seguro_vida': float(programado.get('seguro_vida') or 0),
        'otros': float(programado.get('otros') or 0),
    }
    total = sum(componentes.values())
    if total > 0:
        return componentes, total

    if pago:
        componentes_pago = {
            'capital': float(pago.componente_capital or 0),
            'interes': float(pago.componente_interes or 0),
            'seguro_vida': float(pago.componente_seguro_vida or 0),
            'otros': float(pago.componente_otros or 0),
        }
        total_pago = sum(componentes_pago.values())
        if total_pago > 0:
            return componentes_pago, total_pago

    return componentes, float(programado.get('total') or 0)


def _componentes_prorrateados_periodo(obligacion, anio, mes, valor_objetivo, pago=None):
    valor_objetivo = float(valor_objetivo or 0)
    componentes_base, total_base = _componentes_base_periodo(obligacion, anio, mes, pago)
    if valor_objetivo <= 0 or total_base <= 0:
        return {
            'capital': 0,
            'interes': 0,
            'seguro_vida': 0,
            'otros': 0,
        }

    proporcion = min(max(valor_objetivo / total_base, 0), 1)
    componentes = {
        key: round(valor * proporcion, 2)
        for key, valor in componentes_base.items()
    }

    diferencia = round(valor_objetivo - sum(componentes.values()), 2)
    if abs(diferencia) >= 0.01:
        for key in ('otros', 'interes', 'capital', 'seguro_vida'):
            if componentes_base.get(key, 0) > 0 or key == 'otros':
                componentes[key] = round(componentes.get(key, 0) + diferencia, 2)
                break

    return componentes


def _payload_saldos_anteriores_por_obligacion(obligacion, pendientes):
    payload = []
    for item in sorted(pendientes, key=lambda row: (row['anio'], row['mes'])):
        payload.append({
            'anio': item['anio'],
            'mes': item['mes'],
            'periodo': f"{item['mes_nombre']} {item['anio']}",
            'descripcion': item.get('descripcion') or '',
            'valor_deuda': float(item.get('valor_deuda') or 0),
            'valor_cuota': float(item.get('valor_cuota') or 0),
            'valor_abonado': float(item.get('valor_abonado') or 0),
            'es_parcial': bool(item.get('es_parcial')),
            'modalidad': obligacion.modalidad,
        })
    return payload


def _ordenar_obligaciones_lista(obligaciones):
    def _esta_finalizada(o):
        return (
            (o.estado or '').lower() == 'finalizado'
            or _coerce_date(o.fecha_finalizacion) is not None
        )

    return sorted(
        obligaciones,
        key=lambda o: (
            1 if _esta_finalizada(o) else 0,
            o.dia_limite_pago if o.dia_limite_pago is not None else 99,
            (o.tercero.nombre.lower() if o.tercero and o.tercero.nombre else ''),
            o.id or 0,
        )
    )


def _saldo_pendiente_total_obligacion(obligacion, capital_pagado=0):
    if obligacion.saldo_actual is not None:
        return float(obligacion.saldo_actual)
    if obligacion.capital_inicial is not None:
        return max(float(obligacion.capital_inicial) - float(capital_pagado or 0), 0)
    if obligacion.valor_cuota_fija is not None and obligacion.cuotas_pendientes is not None:
        return max(float(obligacion.valor_cuota_fija) * max(obligacion.cuotas_pendientes, 0), 0)
    return 0


def _fecha_ultimo_pago_estimada(obligacion, fecha_base):
    if obligacion.fecha_vencimiento:
        return obligacion.fecha_vencimiento

    cuotas_pendientes = obligacion.cuotas_pendientes
    if not fecha_base or cuotas_pendientes is None or cuotas_pendientes <= 0:
        return None

    fecha_estimada = fecha_base
    for _ in range(max(cuotas_pendientes - 1, 0)):
        fecha_estimada = _siguiente_fecha_programada(obligacion, fecha_estimada)
        if not fecha_estimada:
            break
    return fecha_estimada


def _cuota_con_tasa(saldo, tasa_mensual, cuotas_pendientes):
    if saldo <= 0 or tasa_mensual <= 0 or cuotas_pendientes <= 0:
        return 0
    return saldo * tasa_mensual / (1 - (1 + tasa_mensual) ** (-cuotas_pendientes))


def _plazo_con_tasa(saldo, tasa_mensual, cuota_objetivo):
    if saldo <= 0:
        return 0
    if tasa_mensual <= 0:
        return max(1, math.ceil(saldo / cuota_objetivo)) if cuota_objetivo > 0 else 0
    interes_periodo = saldo * tasa_mensual
    if cuota_objetivo <= interes_periodo:
        return None
    plazo = math.log(cuota_objetivo / (cuota_objetivo - interes_periodo)) / math.log(1 + tasa_mensual)
    return max(1, math.ceil(plazo))


def _float_or_none(valor):
    try:
        normalizado = _money_raw_or_none(valor)
        if normalizado in (None, ''):
            return None
        return float(normalizado)
    except (TypeError, ValueError, InvalidOperation):
        return None


def _money_raw_or_none(valor, scale=0):
    if valor in (None, ''):
        return None

    if isinstance(valor, Decimal):
        return format(valor, 'f')
    if isinstance(valor, (int, float)):
        return format(Decimal(str(valor)), 'f')

    cleaned = str(valor).strip().replace(' ', '')
    if not cleaned:
        return None

    negative = cleaned.startswith('-')
    unsigned = re.sub(r'[^0-9.,]', '', cleaned)
    if not unsigned:
        return None

    if scale == 0:
        last_dot = unsigned.rfind('.')
        last_comma = unsigned.rfind(',')
        separator_index = max(last_dot, last_comma)
        separator_count = unsigned.count('.') + unsigned.count(',')

        integer_digits = re.sub(r'\D', '', unsigned)
        if separator_index >= 0:
            tail = re.sub(r'\D', '', unsigned[separator_index + 1:])
            head = re.sub(r'\D', '', unsigned[:separator_index])
            if tail and (
                len(tail) <= 2
                or (separator_count == 1 and len(head) > 3 and set(tail) == {'0'})
            ):
                integer_digits = head or '0'

        integer_digits = integer_digits.lstrip('0') or '0'
        return ('-' if negative else '') + integer_digits

    last_dot = unsigned.rfind('.')
    last_comma = unsigned.rfind(',')
    separator_index = max(last_dot, last_comma)
    integer_digits = re.sub(r'\D', '', unsigned)
    decimal_digits = ''

    if separator_index >= 0:
        tail = re.sub(r'\D', '', unsigned[separator_index + 1:])
        head = re.sub(r'\D', '', unsigned[:separator_index])
        if tail and len(tail) <= scale:
            integer_digits = head or '0'
            decimal_digits = tail[:scale]

    integer_digits = integer_digits.lstrip('0') or '0'
    raw = ('-' if negative else '') + integer_digits
    if decimal_digits:
        raw += '.' + decimal_digits
    return raw


def _date_or_none(valor):
    if not valor:
        return None
    try:
        return datetime.strptime(valor, '%Y-%m-%d').date()
    except ValueError:
        return None


def _validar_desglose_cuota_form(modalidad, requiere_desglose, valor_cuota_fija, valor_cuota_capital, valor_cuota_interes):
    if modalidad == 'capital_fijo_anticipado':
        if _float_or_none(valor_cuota_capital) in (None, 0):
            return 'Esta modalidad requiere definir el abono fijo a capital.'
        if _float_or_none(valor_cuota_interes) not in (None, 0):
            return 'En esta modalidad el interés se calcula automáticamente; no diligencie un interés fijo.'
        return None
    if _es_modalidad_amortizacion(modalidad):
        return None

    total = _float_or_none(valor_cuota_fija)
    capital = _float_or_none(valor_cuota_capital)
    interes = _float_or_none(valor_cuota_interes)

    if not requiere_desglose and capital is None and interes is None:
        return None

    if capital is None or interes is None:
        return 'Si discrimina la cuota, debe diligenciar tanto capital como interes.'

    suma_componentes = (capital or 0) + (interes or 0)
    if total is None:
        return 'Para discriminar la cuota, primero debe registrar el valor total de la cuota.'

    if abs(suma_componentes - total) > 1:
        return 'La suma de capital e interes debe coincidir con el valor de la cuota.'

    return None


@obligaciones_bp.route('/')
def lista():
    obligaciones = Obligacion.query.filter_by(activo=True).order_by(Obligacion.dia_limite_pago).all()
    obligaciones = _ordenar_obligaciones_lista(obligaciones)
    anio = request.args.get('anio', date.today().year, type=int)
    return render_template('obligaciones/lista.html',
                           obligaciones=obligaciones, anio=anio, meses=MESES)


@obligaciones_bp.route('/reporte-creditos')
def reporte_creditos():
    """Resumen de créditos seleccionados y de los pagos efectivamente registrados."""
    ids = request.args.getlist('obligacion_id', type=int)
    todas = Obligacion.query.filter(Obligacion.activo.is_(True)).order_by(Obligacion.id).all()
    consulta = Obligacion.query.filter(Obligacion.activo.is_(True))
    if ids:
        consulta = consulta.filter(Obligacion.id.in_(ids))
    obligaciones = consulta.order_by(Obligacion.id).all()
    filas = []
    for o in obligaciones:
        pagos = o.pagos.filter(PagoObligacion.estado.in_(['pagado', 'parcial'])).all()
        pagos = [p for p in pagos if p.estado != 'anulado']
        capital_pagos = 0.0
        intereses = 0.0
        total_pagado = 0.0
        for p in pagos:
            componentes = _componentes_programados_periodo(o, p.anio, p.mes)
            # Los pagos antiguos o registrados sin desglose conservan sólo el
            # total pagado; para el reporte usamos el reparto calculado del
            # crédito en ese período.
            capital_pagos += float(p.componente_capital if p.componente_capital is not None
                                   else componentes.get('capital', 0) or 0)
            intereses += float(p.componente_interes if p.componente_interes is not None
                                else componentes.get('interes', 0) or 0)
            total_pagado += float(p.valor_pagado or 0)
        abonos = AbonoCapitalObligacion.query.filter_by(obligacion_id=o.id).all()
        capital_abonos = sum(float(a.valor_abono or 0) for a in abonos if not a.revertido)
        capital = capital_pagos + capital_abonos
        fechas_capital = [p.fecha_pago for p in pagos if (p.componente_capital or 0) > 0 and p.fecha_pago]
        filas.append({
            'obligacion': o,
            'valor_credito': o.capital_inicial or 0,
            'fecha_inicio': o.fecha_inicio,
            'fecha_final': o.fecha_finalizacion or o.fecha_vencimiento,
            'fecha_pago_capital': o.fecha_pago_capital or (max(fechas_capital) if fechas_capital else None),
            'capital': capital,
            'intereses': intereses,
            # El costo real se basa en el dinero efectivamente pagado. Si un
            # pago antiguo no tiene desglose, no debe desaparecer del total.
            'total': total_pagado + capital_abonos,
        })
    return render_template('obligaciones/reporte_creditos.html', obligaciones=todas, filas=filas,
                           seleccionados=ids)


@obligaciones_bp.route('/verificar-valores')
def verificar_valores():
    anio = request.args.get('anio', date.today().year, type=int)
    obligaciones = Obligacion.query.filter_by(activo=True).order_by(Obligacion.dia_limite_pago, Obligacion.id).all()

    filas = []
    for obligacion in obligaciones:
        ultimo_pago = PagoObligacion.query.filter(
            PagoObligacion.obligacion_id == obligacion.id,
            PagoObligacion.estado.in_(['pagado', 'parcial']),
            PagoObligacion.valor_pagado.isnot(None),
            PagoObligacion.estado != 'anulado',
            db.or_(
                PagoObligacion.anio < anio,
                db.and_(PagoObligacion.anio == anio, PagoObligacion.mes <= date.today().month)
            )
        ).order_by(
            PagoObligacion.anio.desc(),
            PagoObligacion.mes.desc(),
            PagoObligacion.id.desc()
        ).first()

        cuota_guardada = None
        if obligacion.valor_cuota_fija is not None:
            cuota_guardada = float(obligacion.valor_cuota_fija)
        elif obligacion.valor_cuota_capital is not None or obligacion.valor_cuota_interes is not None:
            cuota_guardada = float(obligacion.valor_cuota_capital or 0) + float(obligacion.valor_cuota_interes or 0)

        ultimo_pagado = float(ultimo_pago.valor_pagado or 0) if ultimo_pago else 0
        estimado = _valor_estimado_obligacion(obligacion, ultimo_pago)
        fuente = _fuente_valor_estimado_obligacion(obligacion, ultimo_pago)
        ratio = (estimado / ultimo_pagado) if estimado and ultimo_pagado else None

        alerta = ''
        if ratio is not None:
            if abs(ratio - 10) < 0.2:
                alerta = 'Posible inflacion x10 frente al ultimo pago'
            elif abs(ratio - 100) < 2:
                alerta = 'Posible inflacion x100 frente al ultimo pago'
            elif ratio > 3:
                alerta = 'Estimado muy superior al ultimo pago'
        elif estimado and not ultimo_pagado and fuente in ('cuota_fija', 'desglose'):
            alerta = 'Verificar contra soporte, no hay pago historico para comparar'

        filas.append({
            'obligacion': obligacion,
            'cuota_guardada': cuota_guardada,
            'estimado': estimado,
            'fuente': fuente,
            'ultimo_pago': ultimo_pago,
            'ultimo_pagado': ultimo_pagado,
            'ratio': ratio,
            'alerta': alerta,
        })

    return render_template('obligaciones/verificar_valores.html',
                           filas=filas, anio=anio, meses=MESES)


@obligaciones_bp.route('/nueva', methods=['GET', 'POST'])
def nueva():
    if request.method == 'POST':
        if not _validar_tipo_interes_form():
            return redirect(request.url)
        modalidad = request.form['modalidad']
        tabla_amortizacion_texto = (request.form.get('tabla_amortizacion') or '').strip()
        fecha_inicio_amortizacion_valor = request.form.get('fecha_inicio_amortizacion') or None
        fecha_inicio_amortizacion = _date_or_none(fecha_inicio_amortizacion_valor)
        if fecha_inicio_amortizacion_valor and fecha_inicio_amortizacion is None:
            flash('La fecha desde la cual aplica la tabla de amortizacion no es valida.', 'danger')
            return redirect(request.url)

        filas_amortizacion = []
        if _es_modalidad_amortizacion(modalidad):
            if not tabla_amortizacion_texto:
                flash('Debe pegar la tabla de amortizacion para esta modalidad.', 'danger')
                return redirect(request.url)
            filas_amortizacion, error_tabla = _parsear_tabla_amortizacion(tabla_amortizacion_texto)
            if error_tabla:
                flash(error_tabla, 'danger')
                return redirect(request.url)
            if not fecha_inicio_amortizacion and filas_amortizacion:
                fecha_inicio_amortizacion = filas_amortizacion[0]['fecha_pago'].replace(day=1)

        tiene_desglose_cuota = any(
            _float_or_none(request.form.get(campo)) is not None
            for campo in ('valor_cuota_capital', 'valor_cuota_interes')
        )
        requiere_desglose_pago = (
            request.form.get('requiere_desglose_pago') == 'on'
            or tiene_desglose_cuota
            or _es_modalidad_amortizacion(modalidad)
        )
        error_desglose = _validar_desglose_cuota_form(
            modalidad,
            requiere_desglose_pago,
            request.form.get('valor_cuota_fija'),
            request.form.get('valor_cuota_capital'),
            request.form.get('valor_cuota_interes'),
        )
        if error_desglose:
            flash(error_desglose, 'danger')
            return redirect(request.url)

        soporte_nombre, soporte_mime, soporte_archivo, error_soporte = _leer_comprobante(
            request.files.get('soporte_amortizacion')
        )
        if error_soporte:
            flash(error_soporte, 'danger')
            return redirect(request.url)

        fecha_inicio = request.form.get('fecha_inicio') or (
            filas_amortizacion[0]['fecha_pago'].isoformat() if filas_amortizacion else None
        )
        fecha_vencimiento = request.form.get('fecha_vencimiento') or (
            filas_amortizacion[-1]['fecha_pago'].isoformat() if filas_amortizacion else None
        )
        cuotas_totales = request.form.get('cuotas_totales') or (
            len(filas_amortizacion) if filas_amortizacion else None
        )
        dia_limite_pago = request.form.get('dia_limite_pago') or (
            filas_amortizacion[0]['fecha_pago'].day if filas_amortizacion else None
        )

        obligacion = Obligacion(
            tercero_id=request.form['tercero_id'],
            concepto_id=request.form['concepto_id'],
            modalidad=modalidad,
            capital_inicial=_money_raw_or_none(request.form.get('capital_inicial')),
            saldo_actual=_money_raw_or_none(request.form.get('saldo_actual')) or _money_raw_or_none(request.form.get('capital_inicial')),
            tasa_interes_mensual=request.form.get('tasa_interes_mensual') or None,
            tipo_interes=request.form.get('tipo_interes') or None,
            plazo_meses=request.form.get('plazo_meses') or None,
            plazo_dias=request.form.get('plazo_dias') or None,
            cuotas_totales=cuotas_totales,
            valor_cuota_fija=_money_raw_or_none(request.form.get('valor_cuota_fija')),
            valor_cuota_capital=_money_raw_or_none(request.form.get('valor_cuota_capital')),
            valor_cuota_interes=_money_raw_or_none(request.form.get('valor_cuota_interes')),
            fecha_inicio=fecha_inicio,
            fecha_vencimiento=fecha_vencimiento,
            fecha_recibe=request.form.get('fecha_recibe') or None,
            fecha_inicio_amortizacion=fecha_inicio_amortizacion,
            titular=request.form.get('titular', '').strip(),
            referencia=request.form.get('referencia', '').strip(),
            soporte_amortizacion_nombre=soporte_nombre,
            soporte_amortizacion_mime=soporte_mime,
            soporte_amortizacion_archivo=soporte_archivo,
            frecuencia_pago=request.form.get('frecuencia_pago', 'mensual'),
            requiere_desglose_pago=requiere_desglose_pago,
            dia_limite_pago=dia_limite_pago,
            estado=request.form.get('estado', 'activo'),
            observaciones=request.form.get('observaciones', '').strip()
        )
        db.session.add(obligacion)
        db.session.flush()
        if _es_modalidad_amortizacion(modalidad):
            _guardar_tabla_amortizacion(obligacion, filas_amortizacion)
        db.session.commit()
        flash('Obligación creada correctamente.', 'success')
        return redirect(url_for('obligaciones.lista'))

    conceptos = _conceptos_activos_categoria('Obligaciones Bancarias', date.today().year, date.today().month)
    terceros = Tercero.query.filter_by(activo=True).order_by(Tercero.nombre).all()
    medios = MedioPago.query.filter_by(activo=True).all()
    return render_template('obligaciones/form.html', obligacion=None,
                           conceptos=conceptos, terceros=terceros,
                           modalidades=MODALIDADES, medios=medios, hoy=date.today(),
                           tabla_amortizacion_texto='')


@obligaciones_bp.route('/<int:id>/editar', methods=['GET', 'POST'])
def editar(id):
    obligacion = Obligacion.query.get_or_404(id)
    if request.method == 'POST':
        if not _validar_tipo_interes_form():
            return redirect(request.url)
        modalidad = request.form['modalidad']
        tabla_amortizacion_texto = (request.form.get('tabla_amortizacion') or '').strip()
        fecha_inicio_amortizacion_valor = request.form.get('fecha_inicio_amortizacion') or None
        fecha_inicio_amortizacion = _date_or_none(fecha_inicio_amortizacion_valor)
        if fecha_inicio_amortizacion_valor and fecha_inicio_amortizacion is None:
            flash('La fecha desde la cual aplica la tabla de amortizacion no es valida.', 'danger')
            return redirect(request.url)

        filas_amortizacion = None
        if _es_modalidad_amortizacion(modalidad) and tabla_amortizacion_texto:
            filas_amortizacion, error_tabla = _parsear_tabla_amortizacion(tabla_amortizacion_texto)
            if error_tabla:
                flash(error_tabla, 'danger')
                return redirect(request.url)
        elif _es_modalidad_amortizacion(modalidad) and obligacion.amortizaciones.count() == 0:
            flash('Debe cargar la tabla de amortizacion para esta modalidad.', 'danger')
            return redirect(request.url)

        tiene_desglose_cuota = any(
            _float_or_none(request.form.get(campo)) is not None
            for campo in ('valor_cuota_capital', 'valor_cuota_interes')
        )
        requiere_desglose_pago = (
            request.form.get('requiere_desglose_pago') == 'on'
            or tiene_desglose_cuota
            or _es_modalidad_amortizacion(modalidad)
        )
        error_desglose = _validar_desglose_cuota_form(
            modalidad,
            requiere_desglose_pago,
            request.form.get('valor_cuota_fija'),
            request.form.get('valor_cuota_capital'),
            request.form.get('valor_cuota_interes'),
        )
        if error_desglose:
            flash(error_desglose, 'danger')
            return redirect(request.url)

        estado_solicitado = request.form.get('estado', 'activo')
        finalizar_obligacion = (
            request.form.get('finalizar_obligacion') == 'on'
            or estado_solicitado == 'finalizado'
        )
        fecha_finalizacion_valor = request.form.get('fecha_finalizacion') or None
        fecha_finalizacion = _date_or_none(fecha_finalizacion_valor)
        if fecha_finalizacion_valor and fecha_finalizacion is None:
            flash('La fecha de finalizacion no es valida.', 'danger')
            return redirect(request.url)

        soporte_nombre, soporte_mime, soporte_archivo, error_soporte = _leer_comprobante(
            request.files.get('soporte_amortizacion')
        )
        if error_soporte:
            flash(error_soporte, 'danger')
            return redirect(request.url)

        if _es_modalidad_amortizacion(modalidad) and not fecha_inicio_amortizacion:
            if filas_amortizacion:
                fecha_inicio_amortizacion = filas_amortizacion[0]['fecha_pago'].replace(day=1)
            else:
                fecha_inicio_amortizacion = obligacion.fecha_inicio_amortizacion

        obligacion.tercero_id = request.form['tercero_id']
        obligacion.concepto_id = request.form['concepto_id']
        obligacion.modalidad = modalidad
        obligacion.capital_inicial = _money_raw_or_none(request.form.get('capital_inicial'))
        obligacion.saldo_actual = 0 if finalizar_obligacion else _money_raw_or_none(request.form.get('saldo_actual'))
        obligacion.tasa_interes_mensual = request.form.get('tasa_interes_mensual') or None
        obligacion.tipo_interes = request.form.get('tipo_interes') or None
        obligacion.plazo_meses = request.form.get('plazo_meses') or None
        obligacion.plazo_dias = request.form.get('plazo_dias') or None
        obligacion.cuotas_totales = request.form.get('cuotas_totales') or (
            len(filas_amortizacion) if filas_amortizacion else obligacion.cuotas_totales
        )
        obligacion.valor_cuota_fija = _money_raw_or_none(request.form.get('valor_cuota_fija'))
        obligacion.valor_cuota_capital = _money_raw_or_none(request.form.get('valor_cuota_capital'))
        obligacion.valor_cuota_interes = _money_raw_or_none(request.form.get('valor_cuota_interes'))
        obligacion.fecha_inicio = request.form.get('fecha_inicio') or None
        obligacion.fecha_vencimiento = request.form.get('fecha_vencimiento') or None
        obligacion.fecha_recibe = request.form.get('fecha_recibe') or None
        obligacion.fecha_inicio_amortizacion = fecha_inicio_amortizacion if _es_modalidad_amortizacion(modalidad) else None
        obligacion.titular = request.form.get('titular', '').strip()
        obligacion.referencia = request.form.get('referencia', '').strip()
        obligacion.frecuencia_pago = request.form.get('frecuencia_pago', 'mensual')
        obligacion.requiere_desglose_pago = requiere_desglose_pago
        obligacion.dia_limite_pago = request.form.get('dia_limite_pago') or None
        obligacion.estado = 'finalizado' if finalizar_obligacion else estado_solicitado
        obligacion.fecha_finalizacion = (fecha_finalizacion or date.today()) if finalizar_obligacion else None
        obligacion.observaciones = request.form.get('observaciones', '').strip()
        if soporte_archivo:
            obligacion.soporte_amortizacion_nombre = soporte_nombre
            obligacion.soporte_amortizacion_mime = soporte_mime
            obligacion.soporte_amortizacion_archivo = soporte_archivo
        if not _es_modalidad_amortizacion(modalidad):
            AmortizacionObligacion.query.filter_by(obligacion_id=obligacion.id).delete()
        elif filas_amortizacion:
            if not obligacion.fecha_vencimiento:
                obligacion.fecha_vencimiento = filas_amortizacion[-1]['fecha_pago']
            if not obligacion.dia_limite_pago:
                obligacion.dia_limite_pago = filas_amortizacion[0]['fecha_pago'].day
            _guardar_tabla_amortizacion(obligacion, filas_amortizacion)
        if finalizar_obligacion and obligacion.cuotas_totales is not None:
            obligacion.cuotas_totales = obligacion.cuotas_pagadas or 0
        db.session.commit()
        flash('Obligación actualizada.', 'success')
        return redirect(url_for('obligaciones.lista'))

    conceptos = _conceptos_activos_categoria('Obligaciones Bancarias', date.today().year, date.today().month)
    if obligacion.concepto and not any(c.id == obligacion.concepto_id for c in conceptos):
        conceptos = sorted(conceptos + [obligacion.concepto], key=lambda item: item.nombre.lower())
    terceros = Tercero.query.filter_by(activo=True).order_by(Tercero.nombre).all()
    medios = MedioPago.query.filter_by(activo=True).all()
    return render_template('obligaciones/form.html', obligacion=obligacion,
                           conceptos=conceptos, terceros=terceros,
                           modalidades=MODALIDADES, medios=medios, hoy=date.today(),
                           tabla_amortizacion_texto=_serializar_tabla_amortizacion(obligacion))


@obligaciones_bp.route('/pagos')
@obligaciones_bp.route('/pagos/<int:anio>')
@obligaciones_bp.route('/pagos/<int:anio>/<int:mes>')
def pagos(anio=None, mes=None):
    if anio is None:
        anio = date.today().year
    if mes is None:
        mes = date.today().month

    hoy = date.today()
    obligaciones = Obligacion.query.filter_by(activo=True).order_by(Obligacion.dia_limite_pago).all()
    historiales = cargar_historial_conceptos([o.concepto_id for o in obligaciones])
    obligaciones = [
        o for o in obligaciones
        if concepto_activo_en_periodo(o.concepto, anio, mes, historiales.get(o.concepto_id, []))
        and _obligacion_visible_mes(o, anio, mes)
    ]
    medios = MedioPago.query.filter_by(activo=True).order_by(MedioPago.nombre).all()
    obligacion_ids = [o.id for o in obligaciones]

    # Pagos del mes seleccionado
    pagos_mes = PagoObligacion.query.filter(
        PagoObligacion.anio == anio,
        PagoObligacion.mes == mes,
        PagoObligacion.obligacion_id.in_(obligacion_ids)
    ).all() if obligacion_ids else []
    pagos_dict = {p.obligacion_id: p for p in pagos_mes}

    pagos_hasta_mes_por_obligacion = {obligacion_id: {} for obligacion_id in obligacion_ids}
    if obligacion_ids:
        pagos_hasta_mes = PagoObligacion.query.filter(
            PagoObligacion.obligacion_id.in_(obligacion_ids),
            db.or_(
                PagoObligacion.anio < anio,
                db.and_(PagoObligacion.anio == anio, PagoObligacion.mes <= mes)
            )
        ).order_by(
            PagoObligacion.obligacion_id,
            PagoObligacion.anio,
            PagoObligacion.mes,
            PagoObligacion.id
        ).all()

        for pago_historico in pagos_hasta_mes:
            pagos_hasta_mes_por_obligacion.setdefault(pago_historico.obligacion_id, {})[
                (pago_historico.anio, pago_historico.mes)
            ] = pago_historico

    ultimos_pagos_dict = {}
    if obligacion_ids:
        pagos_historicos = PagoObligacion.query.filter(
            PagoObligacion.obligacion_id.in_(obligacion_ids),
            db.or_(
                PagoObligacion.valor_pagado.isnot(None),
                PagoObligacion.valor_causado.isnot(None),
            ),
            PagoObligacion.estado != 'anulado',
            db.or_(
                PagoObligacion.anio < anio,
                db.and_(PagoObligacion.anio == anio, PagoObligacion.mes <= mes)
            )
        ).order_by(
            PagoObligacion.obligacion_id,
            PagoObligacion.anio.desc(),
            PagoObligacion.mes.desc(),
            PagoObligacion.id.desc()
        ).all()

        for pago_historico in pagos_historicos:
            if pago_historico.obligacion_id not in ultimos_pagos_dict:
                ultimos_pagos_dict[pago_historico.obligacion_id] = pago_historico

    totales_pago_dict = {}
    if obligacion_ids:
        totales_pago_rows = db.session.query(
            PagoObligacion.obligacion_id,
            func.coalesce(func.sum(PagoObligacion.componente_capital), 0).label('capital_pagado'),
            func.coalesce(func.sum(PagoObligacion.componente_interes), 0).label('interes_pagado'),
            func.coalesce(func.sum(PagoObligacion.componente_seguro_vida), 0).label('seguro_pagado'),
            func.coalesce(func.sum(PagoObligacion.componente_otros), 0).label('otros_pagado'),
            func.coalesce(func.sum(PagoObligacion.componente_anticipo), 0).label('anticipo_pagado')
        ).filter(
            PagoObligacion.obligacion_id.in_(obligacion_ids),
            PagoObligacion.estado.in_(['pagado', 'parcial'])
        ).group_by(PagoObligacion.obligacion_id).all()

        totales_pago_dict = {
            obligacion_id: {
                'capital_pagado': float(capital_pagado or 0),
                'interes_pagado': float(interes_pagado or 0),
                'seguro_pagado': float(seguro_pagado or 0),
                'otros_pagado': float(otros_pagado or 0),
                'anticipo_pagado': float(anticipo_pagado or 0),
            }
            for obligacion_id, capital_pagado, interes_pagado, seguro_pagado, otros_pagado, anticipo_pagado in totales_pago_rows
        }

    # Pendientes de meses anteriores (pendiente, causado, vencido, parcial, sin_causar)
    pendientes_anteriores = []
    total_deuda_anterior = 0
    saldo_anterior_por_obligacion = {}
    saldo_anterior_parcial_por_obligacion = {}
    saldo_anterior_cuotas_por_obligacion = {}
    pendientes_anteriores_por_obligacion = {}
    for o in obligaciones:
        pagos_hasta_mes = pagos_hasta_mes_por_obligacion.get(o.id, {})
        pagos_anteriores = [
            p for (anio_pago, mes_pago), p in pagos_hasta_mes.items()
            if (anio_pago, mes_pago) < (anio, mes)
        ]
        pagos_anteriores_map = {(p.anio, p.mes): p for p in pagos_anteriores}

        for d in pagos_anteriores:
            cuota_periodo = _valor_programado_mes_obligacion(
                o, d.anio, d.mes, ultimos_pagos_dict.get(o.id)
            )
            estado_visible_anterior = _estado_visible_pago(d, cuota_periodo)
            if estado_visible_anterior not in ['pendiente', 'causado', 'vencido', 'parcial', 'sin_causar']:
                continue
            valor_deuda = _valor_deuda_periodo_obligacion(
                o, d, d.anio, d.mes, ultimos_pagos_dict.get(o.id)
            )
            valor_cuota_periodo = float(d.valor_causado or _valor_programado_mes_obligacion(
                o, d.anio, d.mes, ultimos_pagos_dict.get(o.id)
            ) or 0)
            valor_abonado_periodo = float(d.valor_pagado or 0)
            total_deuda_anterior += valor_deuda
            saldo_anterior_por_obligacion[o.id] = saldo_anterior_por_obligacion.get(o.id, 0) + valor_deuda
            if estado_visible_anterior == 'parcial':
                saldo_anterior_parcial_por_obligacion[o.id] = saldo_anterior_parcial_por_obligacion.get(o.id, 0) + valor_deuda
            else:
                saldo_anterior_cuotas_por_obligacion[o.id] = saldo_anterior_cuotas_por_obligacion.get(o.id, 0) + valor_deuda
            pendientes_anteriores.append({
                'obligacion': o,
                'pago': d,
                'mes': d.mes,
                'mes_nombre': MESES[d.mes - 1],
                'anio': d.anio,
                'valor_deuda': valor_deuda,
                'es_parcial': estado_visible_anterior == 'parcial',
                'valor_cuota': valor_cuota_periodo,
                'valor_abonado': valor_abonado_periodo,
                'descripcion': 'Saldo restante por abono parcial' if estado_visible_anterior == 'parcial' else 'Cuota pendiente',
            })
            pendientes_anteriores_por_obligacion.setdefault(o.id, []).append(pendientes_anteriores[-1])

        fecha_inicio = _coerce_date(o.fecha_inicio)
        if fecha_inicio and fecha_inicio.year > anio:
            continue

        mes_inicio_revision = fecha_inicio.month if fecha_inicio and fecha_inicio.year == anio else 1
        for mes_revision in range(mes_inicio_revision, mes):
            if not _obligacion_aplica_mes(o, anio, mes_revision):
                continue

            pago_existente = pagos_anteriores_map.get((anio, mes_revision))
            if pago_existente:
                continue

            cuota_base = _valor_deuda_periodo_obligacion(
                o, pago_existente, anio, mes_revision, ultimos_pagos_dict.get(o.id)
            )
            if cuota_base <= 0:
                continue

            total_deuda_anterior += cuota_base
            saldo_anterior_por_obligacion[o.id] = saldo_anterior_por_obligacion.get(o.id, 0) + cuota_base
            saldo_anterior_cuotas_por_obligacion[o.id] = saldo_anterior_cuotas_por_obligacion.get(o.id, 0) + cuota_base
            pendientes_anteriores.append({
                'obligacion': o,
                'pago': pago_existente,
                'mes': mes_revision,
                'mes_nombre': MESES[mes_revision - 1],
                'anio': anio,
                'valor_deuda': cuota_base,
                'es_parcial': False,
                'valor_cuota': cuota_base,
                'valor_abonado': 0,
                'descripcion': 'Cuota pendiente',
            })
            pendientes_anteriores_por_obligacion.setdefault(o.id, []).append(pendientes_anteriores[-1])

    # Acumulado pagado meses anteriores del año
    acum_pagado_anterior = db.session.query(
        func.coalesce(func.sum(PagoObligacion.valor_pagado), 0)
    ).filter(
        PagoObligacion.obligacion_id.in_(obligacion_ids),
        PagoObligacion.anio == anio,
        PagoObligacion.mes < mes,
        PagoObligacion.estado.in_(['pagado', 'parcial'])
    ).scalar() if obligacion_ids else 0

    acum_por_obligacion_rows = db.session.query(
        PagoObligacion.obligacion_id,
        func.coalesce(func.sum(PagoObligacion.valor_pagado), 0).label('total')
    ).filter(
        PagoObligacion.obligacion_id.in_(obligacion_ids),
        PagoObligacion.anio == anio,
        PagoObligacion.mes < mes,
        PagoObligacion.estado.in_(['pagado', 'parcial'])
    ).group_by(PagoObligacion.obligacion_id).all() if obligacion_ids else []

    acum_obligaciones_detalle = []
    for obligacion_id, total in acum_por_obligacion_rows:
        obligacion = next((o for o in obligaciones if o.id == obligacion_id), None)
        if obligacion and float(total or 0) > 0:
            acum_obligaciones_detalle.append({
                'obligacion': obligacion,
                'total': float(total)
            })

    acum_obligaciones_detalle.sort(key=lambda item: item['total'], reverse=True)

    # Pagado en el mes actual
    pagado_mes_actual = db.session.query(
        func.coalesce(func.sum(PagoObligacion.valor_pagado), 0)
    ).filter(
        PagoObligacion.obligacion_id.in_(obligacion_ids),
        PagoObligacion.anio == anio,
        PagoObligacion.mes == mes,
        PagoObligacion.estado.in_(['pagado', 'parcial'])
    ).scalar() if obligacion_ids else 0

    # Total causado del mes actual
    causado_mes_actual = db.session.query(
        func.coalesce(func.sum(PagoObligacion.valor_causado), 0)
    ).filter(
        PagoObligacion.obligacion_id.in_(obligacion_ids),
        PagoObligacion.anio == anio,
        PagoObligacion.mes == mes,
        PagoObligacion.estado != 'anulado'
    ).scalar() if obligacion_ids else 0

    # Totales del mes para el resumen detallado
    total_estimado_mes = 0
    total_estimado_items = 0
    total_causado_items = 0
    sin_causar_mes = 0
    sin_causar_items = 0
    total_pagado_items = 0
    total_pendiente_items = 0
    esperado_mes = 0
    items_mes_actual = []
    for o in obligaciones:
        es_pactado_informativo = _es_pactado_informativo_mes(o, anio, mes)
        componentes_programados = _componentes_programados_periodo(o, anio, mes)
        cuota_estimado = 0 if es_pactado_informativo else _valor_programado_mes_obligacion(o, anio, mes, ultimos_pagos_dict.get(o.id))
        total_estimado_mes += cuota_estimado
        if cuota_estimado > 0:
            total_estimado_items += 1
        pago = pagos_dict.get(o.id)
        estado_item = _estado_visible_pago(pago, cuota_estimado or _valor_estimado_obligacion(o, ultimos_pagos_dict.get(o.id)))
        if not pago and cuota_estimado == 0 and abonos_service.cubierto_por_acuerdo(o, anio, mes):
            estado_item = 'acordado'
        pago_anulado = bool(pago and pago.estado == 'anulado')
        valor_causado = 0 if pago_anulado else (float(pago.valor_causado or 0) if pago else 0)
        valor_pagado = 0 if pago_anulado else (float(pago.valor_pagado or 0) if pago else 0)

        if valor_causado > 0:
            total_causado_items += 1
        if valor_pagado > 0:
            total_pagado_items += 1
        if estado_item in ('sin_causar', 'pendiente'):
            sin_causar_mes += cuota_estimado
            if cuota_estimado > 0:
                sin_causar_items += 1
        if valor_causado > valor_pagado:
            total_pendiente_items += 1

        items_mes_actual.append({
            'id': o.id,
            'nombre': o.tercero.nombre,
            'modalidad': o.modalidad.replace('_', ' ').title(),
            'estado': estado_item,
            'valor_estimado': cuota_estimado,
            'es_informativo': es_pactado_informativo,
            'valor_causado': valor_causado,
            'cuota_esperada': cuota_estimado,
            'valor_pagado': valor_pagado,
            'usa_tabla_amortizacion': _obligacion_usa_tabla_amortizacion_en_periodo(o, anio, mes),
            'programado_capital': componentes_programados['capital'],
            'programado_interes': componentes_programados['interes'],
            'programado_seguro_vida': componentes_programados['seguro_vida'],
            'programado_otros': componentes_programados['otros'],
        })

    esperado_mes = float(causado_mes_actual) + sin_causar_mes
    total_esperado_items = len({
        item['id'] for item in items_mes_actual
        if item['valor_causado'] > 0 or (item['estado'] in ('sin_causar', 'pendiente') and item['valor_estimado'] > 0)
    })
    pendiente_mes = float(causado_mes_actual) - float(pagado_mes_actual)
    saldo_mes = esperado_mes - float(pagado_mes_actual)
    diferencia_estimado_mes = esperado_mes - total_estimado_mes
    por_pagar_mes = max(saldo_mes, 0)
    saldo_favor_mes = abs(saldo_mes) if saldo_mes < 0 else 0
    total_por_cubrir_hoy = total_deuda_anterior + por_pagar_mes
    items_por_cubrir_mes = total_pendiente_items + sin_causar_items

    # Resumen agrupado por modalidad
    resumen_modalidades = {}
    for o in obligaciones:
        mod = o.modalidad
        label = MODALIDAD_LABELS.get(mod, mod.replace('_', ' ').title())
        if mod not in resumen_modalidades:
            resumen_modalidades[mod] = {
                'nombre': label,
                'color': _color_modalidad(mod),
                'cantidad': 0,
                'pagado': 0,
                'esperado': 0,
                'saldo_total': 0
            }
        resumen_modalidades[mod]['cantidad'] += 1
        resumen_modalidades[mod]['saldo_total'] += float(o.saldo_actual or 0)

        pago = pagos_dict.get(o.id)
        if pago and pago.estado in ('pagado', 'parcial'):
            resumen_modalidades[mod]['pagado'] += float(pago.valor_pagado or 0)

        if not _es_pactado_informativo_mes(o, anio, mes):
            resumen_modalidades[mod]['esperado'] += _valor_programado_mes_obligacion(o, anio, mes, ultimos_pagos_dict.get(o.id))

    resumen_grupos = [v for v in resumen_modalidades.values() if v['cantidad'] > 0]

    # Tarjetas por obligación
    obligaciones_mes = []
    for o in obligaciones:
        es_informativo = _es_pactado_informativo_mes(o, anio, mes)
        cuota_esperada = _valor_programado_mes_obligacion(o, anio, mes, ultimos_pagos_dict.get(o.id))
        componentes_programados = _componentes_programados_periodo(o, anio, mes)
        valor_referencia_card = _valor_estimado_obligacion(o, ultimos_pagos_dict.get(o.id)) if es_informativo else cuota_esperada
        pago = pagos_dict.get(o.id)
        estado = _estado_visible_pago(pago, cuota_esperada or valor_referencia_card)
        if not pago and cuota_esperada == 0 and abonos_service.cubierto_por_acuerdo(o, anio, mes):
            estado = 'acordado'
        pago_anulado = bool(pago and pago.estado == 'anulado')
        resumen_vencido = _resumen_vencido_obligacion(
            o,
            pagos_hasta_mes_por_obligacion.get(o.id, {}),
            anio,
            mes,
            hoy,
            ultimos_pagos_dict.get(o.id)
        )

        # Valor cuota esperada
        if pago and not pago_anulado:
            if pago.valor_pagado:
                valor_mostrar = float(pago.valor_pagado)
            elif pago.valor_causado:
                valor_mostrar = float(pago.valor_causado)
            else:
                valor_mostrar = valor_referencia_card
        else:
            valor_mostrar = valor_referencia_card
        valor_causado = 0 if pago_anulado else (float(pago.valor_causado or 0) if pago else 0)
        saldo_cuota_pendiente = max((valor_causado or cuota_esperada or 0) - float(pago.valor_pagado or 0), 0) if pago and estado == 'parcial' else 0
        valor_abonado_cuota = float(pago.valor_pagado or 0) if pago and estado == 'parcial' else 0
        saldo_arrastrado_total = saldo_anterior_por_obligacion.get(o.id, 0) + saldo_cuota_pendiente
        saldo_anterior_parcial = saldo_anterior_parcial_por_obligacion.get(o.id, 0)
        saldo_anterior_cuotas = saldo_anterior_cuotas_por_obligacion.get(o.id, 0)

        valor_pago_sugerido = saldo_cuota_pendiente if estado == 'parcial' and saldo_cuota_pendiente > 0 else valor_mostrar

        # Días restantes
        dias_restantes = None
        fecha_proxima_cuota = None
        dias_proxima_cuota = None
        fechas_programadas_mes = _fechas_programadas_obligacion(o, anio, mes)
        fecha_limite_actual = fechas_programadas_mes[0] if fechas_programadas_mes else None
        esta_vencido = bool(estado != 'pagado' and resumen_vencido['total_vencido'] > 0)
        estado_visual = 'vencido' if esta_vencido else estado
        fecha_referencia = fecha_limite_actual
        etiqueta_fecha = 'Fecha pactada' if o.modalidad == 'pago_total_pactado' else 'Dia limite'

        if estado == 'pagado':
            base_referencia = fechas_programadas_mes[-1] if fechas_programadas_mes else (
                pago.fecha_pago if pago and pago.fecha_pago else hoy
            )
            fecha_referencia = _siguiente_fecha_programada(o, base_referencia)
            etiqueta_fecha = 'Proximo pago'
        elif not fecha_referencia:
            fecha_referencia = _siguiente_fecha_programada(o, hoy - timedelta(days=1))
            if fecha_referencia:
                etiqueta_fecha = 'Proximo pago'

        if es_informativo and not fecha_referencia:
            fecha_referencia = _coerce_date(o.fecha_vencimiento)
            etiqueta_fecha = 'Fecha pactada'

        dias_restantes = (fecha_referencia - hoy).days if fecha_referencia else None
        fecha_proxima_cuota = _siguiente_fecha_programada(o, hoy - timedelta(days=1))
        if fecha_proxima_cuota:
            dias_proxima_cuota = (fecha_proxima_cuota - hoy).days
            if dias_proxima_cuota < 0:
                fecha_proxima_cuota = None
                dias_proxima_cuota = None

        if esta_vencido and resumen_vencido['fecha_mora_mas_antigua']:
            fecha_referencia = resumen_vencido['fecha_mora_mas_antigua']
            dias_restantes = resumen_vencido['dias_mora_mas_antigua']
            etiqueta_fecha = 'Vencida desde'

        # Tipo de pago
        tipo_pago = None
        if pago and pago.estado == 'pagado' and pago.fecha_pago and fecha_limite_actual:
            diff = (pago.fecha_pago - fecha_limite_actual).days
            if diff < 0:
                tipo_pago = 'anticipado'
            elif diff == 0:
                tipo_pago = 'a_tiempo'
            else:
                tipo_pago = 'tarde'

        totales_pago = totales_pago_dict.get(o.id, {})
        capital_pagado_total = float(totales_pago.get('capital_pagado', 0))
        capital_pagado_total += sum(float(a.valor_abono) for a in o.abonos_capital.all()
                                   if a.opcion_recalculo == 'pago_capital' and not a.revertido
                                   and (a.fecha_abono.year, a.fecha_abono.month) <= (anio, mes))
        interes_pagado_total = float(totales_pago.get('interes_pagado', 0))
        seguro_pagado_total = float(totales_pago.get('seguro_pagado', 0))
        otros_pagado_total = float(totales_pago.get('otros_pagado', 0))
        anticipo_pagado_total = float(totales_pago.get('anticipo_pagado', 0))
        pendiente_total = _saldo_pendiente_total_obligacion(o, capital_pagado_total)
        # Capital e intereses totalmente cancelados: no debe quedar naranja
        # sólo porque el mes actual no tenga una nueva causación.
        if (
            o.fecha_pago_capital
            and float(o.saldo_actual or 0) <= 0
            and pendiente_total <= 0
            and not esta_vencido
        ):
            estado_visual = 'pagado'
        fecha_ultimo_pago = _fecha_ultimo_pago_estimada(o, fecha_referencia)
        dias_ultimo_pago = (fecha_ultimo_pago - hoy).days if fecha_ultimo_pago else None

        resumen_estado = 'Saldo anulado' if estado == 'saldo_anulado' else ('Cubierto por acuerdo' if estado == 'acordado' else 'Por causar')
        resumen_fecha_label = 'Fecha estimada'
        resumen_fecha = fecha_limite_actual or fecha_referencia
        resumen_valor_label = 'Valor estimado'
        resumen_valor = valor_referencia_card
        resumen_dias_texto = '-'
        resumen_dias_clase = 'text-muted'

        if es_informativo:
            resumen_estado = 'Informativo'
            resumen_fecha_label = 'Fecha pactada'
            resumen_fecha = fecha_referencia
            resumen_valor_label = 'Valor pactado'
            resumen_valor = valor_referencia_card
            if dias_restantes is not None:
                if dias_restantes < 0:
                    resumen_dias_texto = f'Vencido {abs(dias_restantes)}d'
                    resumen_dias_clase = 'text-danger'
                elif dias_restantes == 0:
                    resumen_dias_texto = 'Vence hoy'
                    resumen_dias_clase = 'text-warning'
                else:
                    resumen_dias_texto = f'Faltan {dias_restantes}d'
                    resumen_dias_clase = 'text-success'
        elif estado == 'pagado':
            resumen_estado = 'Pagado'
            resumen_fecha_label = 'Fecha pago'
            resumen_fecha = pago.fecha_pago if pago else None
            resumen_valor_label = 'Valor pagado'
            resumen_valor = float(pago.valor_pagado or 0) if pago else 0
            if dias_restantes is not None:
                resumen_dias_texto = f'Siguiente pago en {dias_restantes}d'
                resumen_dias_clase = 'text-success' if dias_restantes >= 0 else 'text-danger'
        elif estado == 'causado':
            resumen_estado = 'Causado'
            resumen_fecha_label = 'Fecha causacion'
            resumen_fecha = pago.fecha_causacion if pago else None
            resumen_valor_label = 'Valor causado'
            resumen_valor = float(pago.valor_causado or 0) if pago else 0
            if dias_restantes is not None:
                if dias_restantes < 0:
                    resumen_dias_texto = f'Vencido {abs(dias_restantes)}d'
                    resumen_dias_clase = 'text-danger'
                else:
                    resumen_dias_texto = f'Por vencer en {dias_restantes}d'
                    resumen_dias_clase = 'text-warning'
        elif esta_vencido:
            resumen_estado = 'Vencido'
            resumen_fecha_label = 'Mora mas antigua'
            resumen_fecha = resumen_vencido['fecha_mora_mas_antigua'] or fecha_referencia
            resumen_valor_label = 'Total vencido'
            resumen_valor = resumen_vencido['total_vencido']
            if dias_restantes is not None:
                resumen_dias_texto = f'Vencido {abs(dias_restantes)}d'
                resumen_dias_clase = 'text-danger'
        elif estado == 'parcial':
            resumen_estado = 'Parcial'
            resumen_fecha_label = 'Fecha pago'
            resumen_fecha = pago.fecha_pago if pago else None
            resumen_valor_label = 'Saldo pendiente'
            resumen_valor = saldo_cuota_pendiente if saldo_cuota_pendiente > 0 else float(pago.valor_pagado or 0) if pago else 0
            if dias_restantes is not None:
                if dias_restantes < 0:
                    resumen_dias_texto = f'Vencido {abs(dias_restantes)}d'
                    resumen_dias_clase = 'text-danger'
                else:
                    resumen_dias_texto = f'Por vencer en {dias_restantes}d'
                    resumen_dias_clase = 'text-warning'
        elif pago_anulado:
            resumen_estado = 'Anulado'
            resumen_fecha_label = 'Registro previo'
            resumen_fecha = (pago.fecha_pago or pago.fecha_causacion) if pago else None
            resumen_valor_label = 'Valor estimado'
            resumen_valor = cuota_esperada
            resumen_dias_texto = 'Registro anulado'
            resumen_dias_clase = 'text-muted'
        elif dias_restantes is not None:
            resumen_dias_texto = f'Por vencer en {dias_restantes}d' if dias_restantes >= 0 else f'Vencido {abs(dias_restantes)}d'
            resumen_dias_clase = 'text-warning' if dias_restantes >= 0 else 'text-danger'

        if intereses_service.aplica(o) and not pago and cuota_esperada == 0:
            resumen_estado = 'Capital pendiente' if float(o.saldo_actual or 0) > 0 else 'Sin nueva cuota de intereses'
            resumen_valor_label = 'Capital pendiente'
            resumen_valor = float(o.saldo_actual or 0)
            resumen_fecha_label = 'Vencimiento del capital'
            resumen_fecha = o.fecha_vencimiento
            if o.fecha_pago_capital and (o.fecha_pago_capital.year, o.fecha_pago_capital.month) <= (anio, mes):
                resumen_estado = 'Capital cancelado'
                resumen_fecha_label = 'Fecha de pago del capital'
                resumen_fecha = o.fecha_pago_capital

        obligaciones_mes.append({
            'obligacion': o,
            'pago': pago,
            'estado': estado,
            'estado_visual': estado_visual,
            'es_informativo': es_informativo,
            'valor_mostrar': valor_mostrar,
            'valor_pago_sugerido': valor_pago_sugerido,
            'valor_causado': valor_causado,
            'saldo_anterior': saldo_anterior_por_obligacion.get(o.id, 0),
            'saldo_cuota_pendiente': saldo_cuota_pendiente,
            'valor_abonado_cuota': valor_abonado_cuota,
            'saldo_arrastrado_total': saldo_arrastrado_total,
            'saldo_anterior_parcial': saldo_anterior_parcial,
            'saldo_anterior_cuotas': saldo_anterior_cuotas,
            'cuota_esperada': cuota_esperada,
            'dias_restantes': dias_restantes,
            'fecha_proxima_cuota': fecha_proxima_cuota,
            'dias_proxima_cuota': dias_proxima_cuota,
            'tipo_pago': tipo_pago,
            'fecha_referencia': fecha_referencia,
            'fecha_limite_actual': fecha_limite_actual,
            'etiqueta_fecha': etiqueta_fecha,
            'esta_vencido': esta_vencido,
            'total_vencido': resumen_vencido['total_vencido'],
            'cuotas_vencidas': resumen_vencido['cuotas_vencidas'],
            'fecha_mora_mas_antigua': resumen_vencido['fecha_mora_mas_antigua'],
            'es_estimado': (pago_anulado or not pago or not (pago.valor_causado or pago.valor_pagado)) and not esta_vencido,
            'capital_pagado_total': capital_pagado_total,
            'interes_pagado_total': interes_pagado_total,
            'seguro_pagado_total': seguro_pagado_total,
            'otros_pagado_total': otros_pagado_total,
            'anticipo_pagado_total': anticipo_pagado_total,
            'pendiente_total': pendiente_total,
            'saldo_anterior': saldo_anterior_por_obligacion.get(o.id, 0),
            'fecha_ultimo_pago': fecha_ultimo_pago,
            'dias_ultimo_pago': dias_ultimo_pago,
            'pago_anulado': pago_anulado,
            'usa_tabla_amortizacion': _obligacion_usa_tabla_amortizacion_en_periodo(o, anio, mes),
            'programado_capital': componentes_programados['capital'],
            'programado_interes': componentes_programados['interes'],
            'programado_seguro_vida': componentes_programados['seguro_vida'],
            'programado_otros': componentes_programados['otros'],
            'programado_tasa_namv': componentes_programados['tasa_namv'],
            'programado_saldo_capital': componentes_programados['saldo_capital'],
            'resumen_estado': resumen_estado,
            'resumen_fecha_label': resumen_fecha_label,
            'resumen_fecha': resumen_fecha,
            'resumen_valor_label': resumen_valor_label,
            'resumen_valor': resumen_valor,
            'resumen_dias_texto': resumen_dias_texto,
            'resumen_dias_clase': resumen_dias_clase,
            'saldos_anteriores_items': _payload_saldos_anteriores_por_obligacion(
                o,
                pendientes_anteriores_por_obligacion.get(o.id, [])
            ),
        })

    prioridad_estado = {
        'vencido': 0,
        'parcial': 1,
        'causado': 2,
        'pendiente': 3,
        'sin_causar': 4,
        'pagado': 5,
    }
    obligaciones_mes.sort(key=lambda item: (
        1 if item['estado'] == 'pagado' else 2 if item.get('es_informativo') else 0,
        prioridad_estado.get(item['estado_visual'], 9),
        item['fecha_referencia'] or date.max,
        item['obligacion'].dia_limite_pago or 99,
        item['obligacion'].tercero.nombre.lower(),
    ))

    total_items_mes = len(obligaciones_mes)
    total_saldo_actual = sum(float(o.saldo_actual or 0) for o in obligaciones)
    obligaciones_activas_total = len(obligaciones)
    saldo_vencido_mes = 0
    for item in obligaciones_mes:
        fecha_limite = item.get('fecha_limite_actual')
        if not fecha_limite or fecha_limite >= hoy:
            continue
        if item.get('estado') in ('pagado', 'acordado', 'saldo_anulado') or item.get('es_informativo'):
            continue
        saldo_pendiente_item = item.get('saldo_cuota_pendiente') or item.get('valor_pago_sugerido') or 0
        saldo_vencido_mes += float(saldo_pendiente_item or 0)
    saldo_vencido_mes = min(saldo_vencido_mes, por_pagar_mes)
    saldo_por_vencer_mes = max(por_pagar_mes - saldo_vencido_mes, 0)
    inicio_abonos, fin_abonos = _rango_mes(anio, mes)
    abonos_mes = [a for a in AbonoCapitalObligacion.query.filter(
        AbonoCapitalObligacion.obligacion_id.in_(obligacion_ids),
        AbonoCapitalObligacion.fecha_abono.between(inicio_abonos, fin_abonos)
    ).all() if not a.revertido] if obligacion_ids else []
    total_abonos_mes = sum(float(a.valor_abono) for a in abonos_mes)
    total_descuentos_mes = sum(a.descuento_intereses for a in abonos_mes)
    total_pagado_resumen_mes = float(pagado_mes_actual) + total_abonos_mes

    return render_template('obligaciones/pagos.html',
                           obligaciones_mes=obligaciones_mes,
                           total_abonos_mes=total_abonos_mes,
                           total_descuentos_mes=total_descuentos_mes,
                           obligaciones=obligaciones,
                           pendientes_anteriores=pendientes_anteriores,
                           anio=anio, mes=mes, meses=MESES,
                           medios=medios,
                           total_saldo_actual=total_saldo_actual,
                           obligaciones_activas_total=obligaciones_activas_total,
                           cuota_mensual_estimada=total_estimado_mes,
                           acum_pagado_anterior=float(acum_pagado_anterior),
                           acum_obligaciones_detalle=acum_obligaciones_detalle,
                           pagado_mes_actual=float(pagado_mes_actual),
                           causado_mes_actual=float(causado_mes_actual),
                           total_estimado_mes=total_estimado_mes,
                           total_estimado_items=total_estimado_items,
                           total_causado_items=total_causado_items,
                           sin_causar_mes=sin_causar_mes,
                           sin_causar_items=sin_causar_items,
                           esperado_mes=esperado_mes,
                           total_esperado_items=total_esperado_items,
                           total_deuda_anterior=total_deuda_anterior,
                           resumen_grupos=resumen_grupos,
                           pendiente_mes=pendiente_mes,
                           total_pagado_items=total_pagado_items,
                           total_pendiente_items=total_pendiente_items,
                           saldo_mes=saldo_mes,
                           diferencia_estimado_mes=diferencia_estimado_mes,
                           por_pagar_mes=por_pagar_mes,
                           saldo_favor_mes=saldo_favor_mes,
                           total_pagado_resumen_mes=total_pagado_resumen_mes,
                           saldo_vencido_mes=saldo_vencido_mes,
                           saldo_por_vencer_mes=saldo_por_vencer_mes,
                           total_por_cubrir_hoy=total_por_cubrir_hoy,
                           items_por_cubrir_mes=items_por_cubrir_mes,
                           total_items_mes=total_items_mes,
                           items_mes_actual=items_mes_actual)


def _color_modalidad(mod):
    colores = {
        'bancario_cuota_fija': '#2563eb',
        'credito_con_amortizacion': '#0f766e',
        'bancario_tabla_amortizacion': '#0f766e',
        'solo_interes': '#f59e0b',
        'cadena': '#8b5cf6',
        'pago_total_pactado': '#059669',
    }
    return colores.get(mod, '#6366f1')


@obligaciones_bp.route('/pago', methods=['POST'])
def registrar_pago():
    obligacion_id = int(request.form['obligacion_id'])
    anio = int(request.form['anio'])
    mes = int(request.form['mes'])
    obligacion = Obligacion.query.get_or_404(obligacion_id)
    if intereses_service.aplica(obligacion) and not _fechas_programadas_obligacion(obligacion, anio, mes):
        existente = obligacion.pagos.filter_by(anio=anio, mes=mes).first()
        if not existente or _valor_deuda_periodo_obligacion(obligacion, existente, anio, mes) <= 0:
            flash('No hay una cuota de intereses por pagar en este período.', 'warning')
            return redirect(url_for('obligaciones.gestionar_deuda', id=obligacion_id))
    usa_tabla_amortizacion = _obligacion_usa_tabla_amortizacion_en_periodo(obligacion, anio, mes)
    fila_amortizacion = _fila_amortizacion_periodo(obligacion, anio, mes)
    accion = request.form.get('accion', 'pagar')  # causar o pagar
    valor_causado = _monto_pago_plan(obligacion, request.form.get('valor_causado'))
    valor_pagado = _monto_pago_plan(obligacion, request.form.get('valor_pagado'))
    componente_capital = _monto_pago_plan(obligacion, request.form.get('componente_capital'))
    componente_interes = _monto_pago_plan(obligacion, request.form.get('componente_interes'))
    componente_seguro_vida = _monto_pago_plan(obligacion, request.form.get('componente_seguro_vida'))
    componente_otros = _monto_pago_plan(obligacion, request.form.get('componente_otros'))
    componente_anticipo = _monto_pago_plan(obligacion, request.form.get('componente_anticipo'))
    destino_excedente = (request.form.get('destino_excedente') or 'mora').strip().lower()
    otros_incluye_excedente = request.form.get('componente_otros_incluye_excedente') == '1'
    estado = request.form.get('estado', 'pagado')
    medio_pago_id = request.form.get('medio_pago_id') or None
    fecha_pago = _date_or_none(request.form.get('fecha_pago'))
    fecha_causacion = _date_or_none(request.form.get('fecha_causacion'))
    dia_pago_reportado, error_dia = _resolver_dia_pago(
        request.form.get('dia_pago_reportado')
    )
    if usa_tabla_amortizacion and fila_amortizacion:
        valor_causado = _money_raw_or_none(_valor_total_amortizacion(fila_amortizacion))
        dia_pago_reportado = fila_amortizacion.fecha_pago.day
    plan_abono = abonos_service.plan_periodo(obligacion, anio, mes)
    if plan_abono:
        valor_causado = Decimal(plan_abono[0]['total'])
        dia_pago_reportado = date.fromisoformat(plan_abono[0]['fecha']).day
    if accion == 'causar' and error_dia:
        flash(error_dia, 'danger')
        return redirect(url_for('obligaciones.pagos', anio=anio, mes=mes))
    if accion == 'causar' and not fecha_causacion:
        flash('Al causar debe registrar una fecha de causacion valida.', 'danger')
        return redirect(url_for('obligaciones.pagos', anio=anio, mes=mes))
    if accion == 'causar' and dia_pago_reportado is None:
        flash('Al causar debe registrar el dia de pago.', 'danger')
        return redirect(url_for('obligaciones.pagos', anio=anio, mes=mes))

    comprobante_nombre, comprobante_mime, comprobante_archivo, error_comprobante = _leer_comprobante(
        request.files.get('comprobante')
    )
    if accion == 'pagar' and error_comprobante:
        flash(error_comprobante, 'danger')
        return redirect(url_for('obligaciones.pagos', anio=anio, mes=mes))

    observaciones = request.form.get('observaciones', '').strip()
    detalle_otros = (request.form.get('detalle_otros') or '').strip()
    valor_causado_num = _float_or_none(valor_causado)
    valor_pagado_num = _float_or_none(valor_pagado)
    componente_capital_num = _float_or_none(componente_capital)
    componente_interes_num = _float_or_none(componente_interes)
    componente_seguro_vida_num = _float_or_none(componente_seguro_vida)
    componente_otros_num = _float_or_none(componente_otros)
    componente_anticipo_num = _float_or_none(componente_anticipo)

    if intereses_service.aplica(obligacion) and accion == 'pagar':
        if componente_capital_num:
            flash('Esta cuota corresponde a intereses. Registre el capital en Gestionar capital y cuotas.', 'danger')
            return redirect(url_for('obligaciones.gestionar_deuda', id=obligacion.id))
        componente_capital = '0'
        componente_capital_num = 0
        if componente_interes_num is None and valor_pagado_num is not None:
            componente_interes_num = valor_pagado_num - sum(v or 0 for v in (
                componente_seguro_vida_num, componente_otros_num, componente_anticipo_num))
            if componente_interes_num < 0:
                flash('Los componentes superan el dinero pagado.', 'danger')
                return redirect(url_for('obligaciones.gestionar_deuda', id=obligacion.id))
            componente_interes = _money_raw_or_none(componente_interes_num, scale=2)

    if plan_abono and accion == 'pagar':
        importes = (valor_pagado_num, componente_capital_num, componente_interes_num,
                    componente_seguro_vida_num, componente_otros_num, componente_anticipo_num)
        if valor_pagado_num is None or valor_pagado_num <= 0 or any(v is not None and v < 0 for v in importes):
            flash('El pago debe ser positivo y sus componentes no pueden ser negativos.', 'danger')
            return redirect(url_for('obligaciones.pagos', anio=anio, mes=mes))

    if accion == 'pagar' and (estado in ('pagado', 'parcial') or (valor_pagado_num is not None and valor_pagado_num > 0)) and not fecha_pago:
        flash('Debe indicar una fecha de pago valida.', 'danger')
        return redirect(url_for('obligaciones.pagos', anio=anio, mes=mes))

    if usa_tabla_amortizacion and fila_amortizacion:
        if componente_capital_num is None:
            componente_capital = _money_raw_or_none(fila_amortizacion.capital)
            componente_capital_num = _float_or_none(componente_capital)
        if componente_interes_num is None:
            componente_interes = _money_raw_or_none(fila_amortizacion.intereses)
            componente_interes_num = _float_or_none(componente_interes)
        if componente_seguro_vida_num is None:
            componente_seguro_vida = _money_raw_or_none(fila_amortizacion.seguro_vida or 0)
            componente_seguro_vida_num = _float_or_none(componente_seguro_vida)
        if componente_otros_num is None:
            componente_otros = _money_raw_or_none(fila_amortizacion.otros or 0)
            componente_otros_num = _float_or_none(componente_otros)

    base_estado = valor_causado_num
    pago = PagoObligacion.query.filter_by(
        obligacion_id=obligacion_id, anio=anio, mes=mes
    ).first()
    if base_estado is None and pago and pago.valor_causado is not None:
        base_estado = float(pago.valor_causado or 0)
    if base_estado is None:
        base_estado = _valor_programado_mes_obligacion(obligacion, anio, mes)

    if accion == 'pagar':
        (
            componente_otros,
            componente_otros_num,
            componente_anticipo,
            componente_anticipo_num,
            excedente_num,
        ) = _aplicar_excedente_pago(
            base_estado,
            valor_pagado_num,
            componente_otros,
            componente_otros_num,
            componente_anticipo,
            componente_anticipo_num,
            destino_excedente,
            otros_incluye_excedente=otros_incluye_excedente,
        )
        if excedente_num > 0 and destino_excedente != 'anticipo' and not detalle_otros:
            flash('Si el excedente se aplica a mora / otros, debe registrar el detalle.', 'danger')
            return redirect(url_for('obligaciones.pagos', anio=anio, mes=mes))
        if excedente_num > 0:
            nota_excedente = (
                f'Excedente de ${excedente_num:,.0f} aplicado a '
                f'{"anticipo" if destino_excedente == "anticipo" else "mora / otros"}.'
            )
            observaciones = f'{observaciones}\n{nota_excedente}'.strip() if observaciones else nota_excedente
        if detalle_otros:
            if destino_excedente == 'anticipo' and componente_anticipo_num not in (None, 0):
                nota_otros = f'Anticipo: {detalle_otros}'
                observaciones = f'{observaciones}\n{nota_otros}'.strip() if observaciones else nota_otros
            elif componente_otros_num not in (None, 0):
                nota_otros = f'Mora/otros: {detalle_otros}'
                observaciones = f'{observaciones}\n{nota_otros}'.strip() if observaciones else nota_otros

    if not pago and not _obligacion_aplica_mes(obligacion, anio, mes):
        flash('Esta obligacion no aplica en ese mes porque aun no habia iniciado o ya no estaba vigente.', 'danger')
        return redirect(url_for('obligaciones.pagos', anio=anio, mes=mes))

    if accion == 'pagar':
        if obligacion.requiere_desglose_pago and estado in ('pagado', 'parcial'):
            if componente_capital_num is None or componente_interes_num is None:
                flash('Esta obligacion requiere registrar la cuota discriminada entre capital e interes.', 'danger')
                return redirect(url_for('obligaciones.pagos', anio=anio, mes=mes))

            base_comparacion = valor_pagado_num if valor_pagado_num is not None else valor_causado_num
            total_componentes = _componentes_pago_total(
                componente_capital_num,
                componente_interes_num,
                componente_seguro_vida_num,
                componente_otros_num,
                componente_anticipo_num,
            )
            if base_comparacion is not None and abs(total_componentes - base_comparacion) > 1:
                flash('La suma de capital, interes, seguro, mora/otros y anticipo debe coincidir con la cuota pagada.', 'danger')
                return redirect(url_for('obligaciones.pagos', anio=anio, mes=mes))
        elif ((componente_capital_num is None) ^ (componente_interes_num is None)):
            flash('Si registra capital o interes, debe diligenciar ambos valores.', 'danger')
            return redirect(url_for('obligaciones.pagos', anio=anio, mes=mes))

        if estado in ('pagado', 'parcial') and valor_pagado_num is not None and valor_pagado_num > 0:
            if base_estado and valor_pagado_num + 1 < base_estado:
                estado = 'parcial'
            elif estado == 'parcial' and (not base_estado or valor_pagado_num + 1 >= base_estado):
                estado = 'pagado'

    if pago:
        _registrar_historial_pago_obligacion(pago, 'ajuste', observaciones or None)
        _revertir_impacto_pago(obligacion, pago)
        if accion == 'causar':
            pago.valor_causado = valor_causado
            pago.dia_pago_reportado = dia_pago_reportado
            pago.fecha_causacion = fecha_causacion
            if pago.estado in ('sin_causar', 'anulado'):
                pago.estado = 'causado'
        else:
            # Un segundo abono en el mismo período debe acumularse sobre el
            # pago anterior. Antes se reemplazaba valor_pagado y la cuota
            # seguía apareciendo parcialmente pendiente.
            pago.valor_pagado = float(pago.valor_pagado or 0) + float(valor_pagado or 0)
            pago.componente_capital = float(pago.componente_capital or 0) + float(componente_capital or 0)
            pago.componente_interes = float(pago.componente_interes or 0) + float(componente_interes or 0)
            pago.componente_seguro_vida = float(pago.componente_seguro_vida or 0) + float(componente_seguro_vida or 0)
            pago.componente_otros = float(pago.componente_otros or 0) + float(componente_otros or 0)
            pago.componente_anticipo = float(pago.componente_anticipo or 0) + float(componente_anticipo or 0)
            if not pago.valor_causado or float(pago.valor_causado or 0) <= 0:
                pago.valor_causado = base_estado or _valor_programado_mes_obligacion(obligacion, anio, mes)
            if pago.valor_causado and pago.valor_pagado + 1 >= float(pago.valor_causado):
                pago.estado = 'pagado'
            pago.estado = estado
            pago.medio_pago_id = medio_pago_id
            pago.fecha_pago = fecha_pago
            if valor_causado:
                pago.valor_causado = valor_causado
            if comprobante_archivo:
                pago.comprobante_nombre = comprobante_nombre
                pago.comprobante_mime = comprobante_mime
                pago.comprobante_archivo = comprobante_archivo
        pago.observaciones = observaciones
    else:
        numero_cuota = (obligacion.cuotas_pagadas or 0) + 1 if obligacion else None
        if accion == 'causar':
            pago = PagoObligacion(
                obligacion_id=obligacion_id, anio=anio, mes=mes,
                valor_causado=valor_causado, estado='causado',
                dia_pago_reportado=dia_pago_reportado,
                fecha_causacion=fecha_causacion,
                numero_cuota=numero_cuota,
                observaciones=observaciones
            )
        else:
            pago = PagoObligacion(
                obligacion_id=obligacion_id, anio=anio, mes=mes,
                valor_causado=valor_causado, valor_pagado=valor_pagado,
                componente_capital=componente_capital,
                componente_interes=componente_interes,
                componente_seguro_vida=componente_seguro_vida,
                componente_otros=componente_otros,
                componente_anticipo=componente_anticipo,
                numero_cuota=numero_cuota,
                estado=estado, medio_pago_id=medio_pago_id,
                fecha_pago=fecha_pago, observaciones=observaciones,
                comprobante_nombre=comprobante_nombre,
                comprobante_mime=comprobante_mime,
                comprobante_archivo=comprobante_archivo
            )
        db.session.add(pago)

    if accion == 'causar' and dia_pago_reportado and not usa_tabla_amortizacion and not abonos_service.activo(obligacion):
        _aplicar_dia_pago_obligacion(obligacion, dia_pago_reportado)

    # Actualizar saldo y cuotas de la obligación si se pagó
    if accion == 'pagar':
        _aplicar_impacto_pago(obligacion, pago)

    db.session.commit()
    flash('Registro actualizado.', 'success')
    return redirect(url_for('obligaciones.pagos', anio=anio, mes=mes))


@obligaciones_bp.route('/pago-saldos-anteriores', methods=['POST'])
def pagar_saldos_anteriores():
    obligacion_id = request.form.get('obligacion_id', type=int)
    anio_retorno = request.form.get('anio_retorno', date.today().year, type=int)
    mes_retorno = request.form.get('mes_retorno', date.today().month, type=int)
    obligacion = Obligacion.query.get_or_404(obligacion_id)

    valor_total = _float_or_none(request.form.get('valor_total'))
    fecha_pago = _date_or_none(request.form.get('fecha_pago'))
    medio_pago_id = request.form.get('medio_pago_id') or None
    observaciones = (request.form.get('observaciones') or '').strip()

    if valor_total is None or valor_total <= 0:
        flash('Debe indicar el valor total a aplicar a saldos anteriores.', 'danger')
        return redirect(url_for('obligaciones.pagos', anio=anio_retorno, mes=mes_retorno))

    if not fecha_pago:
        flash('Debe indicar una fecha de pago valida para los saldos anteriores.', 'danger')
        return redirect(url_for('obligaciones.pagos', anio=anio_retorno, mes=mes_retorno))

    try:
        payload = json.loads(request.form.get('saldos_payload') or '[]')
    except json.JSONDecodeError:
        payload = []

    if not payload:
        flash('Seleccione al menos un saldo anterior para aplicar el pago.', 'danger')
        return redirect(url_for('obligaciones.pagos', anio=anio_retorno, mes=mes_retorno))

    items_aplicados = []
    total_aplicado = 0
    for item in payload:
        anio_item = int(item.get('anio', 0) or 0)
        mes_item = int(item.get('mes', 0) or 0)
        valor_aplicado = float(item.get('valor_aplicado', 0) or 0)
        if anio_item <= 0 or mes_item not in range(1, 13) or valor_aplicado <= 0:
            continue
        if (anio_item, mes_item) >= (anio_retorno, mes_retorno):
            continue
        if not _obligacion_aplica_mes(obligacion, anio_item, mes_item):
            continue
        items_aplicados.append({
            'anio': anio_item,
            'mes': mes_item,
            'valor_aplicado': valor_aplicado,
        })
        total_aplicado += valor_aplicado

    if not items_aplicados:
        flash('No se encontro ningun saldo anterior valido para aplicar.', 'danger')
        return redirect(url_for('obligaciones.pagos', anio=anio_retorno, mes=mes_retorno))

    if total_aplicado - valor_total > 1:
        flash('La suma aplicada a saldos anteriores supera el valor total ingresado.', 'danger')
        return redirect(url_for('obligaciones.pagos', anio=anio_retorno, mes=mes_retorno))

    if valor_total - total_aplicado > 1:
        flash('Hay valor sin aplicar. Ajuste el monto o marque mas cuotas anteriores.', 'danger')
        return redirect(url_for('obligaciones.pagos', anio=anio_retorno, mes=mes_retorno))

    items_aplicados.sort(key=lambda row: (row['anio'], row['mes']))
    pagos_por_periodo = {
        (p.anio, p.mes): p
        for p in PagoObligacion.query.filter(
            PagoObligacion.obligacion_id == obligacion.id,
            db.or_(
                PagoObligacion.anio < anio_retorno,
                db.and_(PagoObligacion.anio == anio_retorno, PagoObligacion.mes < mes_retorno)
            )
        ).all()
    }

    periodos_actualizados = 0
    for item in items_aplicados:
        anio_item = item['anio']
        mes_item = item['mes']
        valor_aplicado = float(item['valor_aplicado'] or 0)
        pago = pagos_por_periodo.get((anio_item, mes_item))
        valor_deuda_actual = _valor_deuda_periodo_obligacion(obligacion, pago, anio_item, mes_item)
        if valor_aplicado <= 0 or valor_deuda_actual <= 0:
            continue
        if valor_aplicado - valor_deuda_actual > 1:
            flash(f'El valor aplicado a {MESES[mes_item - 1]} {anio_item} supera la deuda pendiente.', 'danger')
            return redirect(url_for('obligaciones.pagos', anio=anio_retorno, mes=mes_retorno))

        valor_causado_base = float(
            (pago.valor_causado if pago and pago.valor_causado is not None else None)
            or _valor_programado_mes_obligacion(obligacion, anio_item, mes_item)
            or 0
        )
        valor_pagado_anterior = float(pago.valor_pagado or 0) if pago and pago.estado != 'anulado' else 0
        nuevo_valor_pagado = valor_pagado_anterior + valor_aplicado
        nuevo_estado = 'pagado' if (not valor_causado_base or nuevo_valor_pagado + 1 >= valor_causado_base) else 'parcial'
        componentes = _componentes_prorrateados_periodo(
            obligacion,
            anio_item,
            mes_item,
            nuevo_valor_pagado,
            pago=pago
        )
        observacion_pago = (
            f'{observaciones}\nPago aplicado a saldos anteriores'
            if observaciones else 'Pago aplicado a saldos anteriores'
        )

        if pago:
            _registrar_historial_pago_obligacion(
                pago,
                'ajuste',
                f'Pago de saldo anterior registrado el {fecha_pago.strftime("%d/%m/%Y")}'
            )
            _revertir_impacto_pago(obligacion, pago)
            pago.valor_causado = _money_raw_or_none(valor_causado_base, scale=2)
            pago.valor_pagado = _money_raw_or_none(nuevo_valor_pagado, scale=2)
            pago.componente_capital = _money_raw_or_none(componentes['capital'], scale=2)
            pago.componente_interes = _money_raw_or_none(componentes['interes'], scale=2)
            pago.componente_seguro_vida = _money_raw_or_none(componentes['seguro_vida'], scale=2)
            pago.componente_otros = _money_raw_or_none(componentes['otros'], scale=2)
            pago.componente_anticipo = None
            pago.estado = nuevo_estado
            pago.medio_pago_id = medio_pago_id
            pago.fecha_pago = fecha_pago
            pago.fecha_causacion = pago.fecha_causacion or date.today()
            pago.observaciones = observacion_pago
        else:
            pago = PagoObligacion(
                obligacion_id=obligacion.id,
                anio=anio_item,
                mes=mes_item,
                valor_causado=_money_raw_or_none(valor_causado_base, scale=2),
                valor_pagado=_money_raw_or_none(nuevo_valor_pagado, scale=2),
                componente_capital=_money_raw_or_none(componentes['capital'], scale=2),
                componente_interes=_money_raw_or_none(componentes['interes'], scale=2),
                componente_seguro_vida=_money_raw_or_none(componentes['seguro_vida'], scale=2),
                componente_otros=_money_raw_or_none(componentes['otros'], scale=2),
                componente_anticipo=None,
                estado=nuevo_estado,
                medio_pago_id=medio_pago_id,
                fecha_pago=fecha_pago,
                fecha_causacion=date.today(),
                observaciones=observacion_pago
            )
            db.session.add(pago)
            pagos_por_periodo[(anio_item, mes_item)] = pago

        _aplicar_impacto_pago(obligacion, pago)
        periodos_actualizados += 1

    db.session.commit()
    flash(f'Se aplico el pago a {periodos_actualizados} saldo(s) anterior(es).', 'success')
    return redirect(url_for('obligaciones.pagos', anio=anio_retorno, mes=mes_retorno))


@obligaciones_bp.route('/pago/<int:pago_id>/comprobante')
def descargar_comprobante(pago_id):
    pago = PagoObligacion.query.get_or_404(pago_id)
    if not pago.comprobante_archivo:
        flash('Este pago no tiene comprobante adjunto.', 'warning')
        return redirect(request.referrer or url_for('obligaciones.detalle', id=pago.obligacion_id, anio=pago.anio))

    return send_file(
        BytesIO(pago.comprobante_archivo),
        mimetype=pago.comprobante_mime or 'application/octet-stream',
        download_name=pago.comprobante_nombre or f'comprobante_obligacion_{pago.id}',
        as_attachment=False
    )


@obligaciones_bp.route('/pago/<int:pago_id>/comprobante', methods=['POST'])
def actualizar_comprobante(pago_id):
    pago = PagoObligacion.query.get_or_404(pago_id)
    comprobante_nombre, comprobante_mime, comprobante_archivo, error_comprobante = _leer_comprobante(
        request.files.get('comprobante')
    )
    if error_comprobante:
        flash(error_comprobante, 'danger')
        return redirect(url_for('obligaciones.pagos', anio=pago.anio, mes=pago.mes))
    if not comprobante_archivo:
        flash('Debe seleccionar un recibo para adjuntar.', 'danger')
        return redirect(url_for('obligaciones.pagos', anio=pago.anio, mes=pago.mes))

    pago.comprobante_nombre = comprobante_nombre
    pago.comprobante_mime = comprobante_mime
    pago.comprobante_archivo = comprobante_archivo
    db.session.commit()
    flash('Recibo adjuntado correctamente.', 'success')
    return redirect(url_for('obligaciones.pagos', anio=pago.anio, mes=pago.mes))


@obligaciones_bp.route('/<int:id>/soporte-amortizacion')
def descargar_soporte_amortizacion(id):
    obligacion = Obligacion.query.get_or_404(id)
    if not obligacion.soporte_amortizacion_archivo:
        flash('Esta obligacion no tiene soporte de amortizacion adjunto.', 'warning')
        return redirect(request.referrer or url_for('obligaciones.editar', id=id))

    return send_file(
        BytesIO(obligacion.soporte_amortizacion_archivo),
        mimetype=obligacion.soporte_amortizacion_mime or 'application/octet-stream',
        download_name=obligacion.soporte_amortizacion_nombre or f'amortizacion_obligacion_{id}.pdf',
        as_attachment=False
    )


@obligaciones_bp.route('/pago/<int:pago_id>/anular', methods=['POST'])
def anular_pago(pago_id):
    pago = PagoObligacion.query.get_or_404(pago_id)
    motivo = (request.form.get('motivo') or '').strip()
    if not motivo:
        flash('Debe indicar el motivo de la anulacion.', 'danger')
        return redirect(request.form.get('next') or url_for('obligaciones.pagos', anio=pago.anio, mes=pago.mes))

    if pago.estado == 'anulado':
        flash('Este pago ya estaba anulado.', 'warning')
        return redirect(request.form.get('next') or url_for('obligaciones.pagos', anio=pago.anio, mes=pago.mes))

    _registrar_historial_pago_obligacion(pago, 'anulacion', motivo)
    _revertir_impacto_pago(pago.obligacion, pago)
    pago.estado = 'causado' if pago.valor_causado else 'sin_causar'
    pago.valor_pagado = None
    pago.componente_capital = None
    pago.componente_interes = None
    pago.componente_seguro_vida = None
    pago.componente_otros = None
    pago.componente_anticipo = None
    pago.fecha_pago = None
    pago.medio_pago_id = None
    pago.comprobante_nombre = None
    pago.comprobante_mime = None
    pago.comprobante_archivo = None
    marca = f'ANULADO {date.today().strftime("%d/%m/%Y")}: {motivo}'
    pago.observaciones = f'{pago.observaciones}\n{marca}'.strip() if pago.observaciones else marca

    db.session.commit()
    flash('Pago anulado. La cuota volvio a estado pendiente y el historial se conservo.', 'success')
    return redirect(request.form.get('next') or url_for('obligaciones.pagos', anio=pago.anio, mes=pago.mes))


@obligaciones_bp.route('/pago/<int:pago_id>/anular-causacion', methods=['POST'])
def anular_causacion(pago_id):
    """Anula la causación de una cuota (deja de exigir el cobro) sin tocar pagos reales."""
    pago = PagoObligacion.query.get_or_404(pago_id)
    motivo = (request.form.get('motivo') or '').strip()
    destino = request.form.get('next') or url_for('obligaciones.pagos', anio=pago.anio, mes=pago.mes)

    if not motivo:
        flash('Debe indicar el motivo para anular la causacion.', 'danger')
        return redirect(destino)

    if pago.estado in ('pagado', 'parcial') or float(pago.valor_pagado or 0) > 0:
        flash('Esta cuota tiene un pago registrado. Primero anule el pago y luego la causacion.', 'warning')
        return redirect(destino)

    if pago.estado == 'saldo_anulado':
        flash('Esta cuota tiene un saldo anulado. Revierta la anulacion de deuda antes de tocar la causacion.', 'warning')
        return redirect(destino)

    if not pago.valor_causado and pago.estado not in ('causado', 'vencido', 'pendiente'):
        flash('Esta cuota no esta causada, no hay nada que anular.', 'warning')
        return redirect(destino)

    _registrar_historial_pago_obligacion(pago, 'anular_causacion', motivo)
    pago.estado = 'sin_causar'
    pago.valor_causado = None
    pago.fecha_causacion = None
    pago.dia_pago_reportado = None
    marca = f'CAUSACION ANULADA {date.today().strftime("%d/%m/%Y")}: {motivo}'
    pago.observaciones = f'{pago.observaciones}\n{marca}'.strip() if pago.observaciones else marca

    db.session.commit()
    flash('Causacion anulada. La cuota vuelve a estar sin causar y el historial se conservo.', 'success')
    return redirect(destino)


@obligaciones_bp.route('/pago/<int:pago_id>/ajustar', methods=['POST'])
def ajustar_pago_cancelado(pago_id):
    pago = PagoObligacion.query.get_or_404(pago_id)
    obligacion = pago.obligacion

    if pago.estado not in ('pagado', 'parcial'):
        flash('Solo se pueden ajustar cuotas que ya fueron registradas como pagadas o parciales.', 'warning')
        return redirect(request.form.get('next') or url_for('obligaciones.refinanciaciones', id=pago.obligacion_id))

    motivo = (request.form.get('motivo') or '').strip()
    if not motivo:
        flash('Debe indicar el motivo del ajuste para conservar el historial.', 'danger')
        return redirect(request.form.get('next') or url_for('obligaciones.refinanciaciones', id=pago.obligacion_id))

    valor_pagado = _monto_pago_plan(obligacion, request.form.get('valor_pagado'))
    valor_causado = _monto_pago_plan(obligacion, request.form.get('valor_causado'))
    componente_capital = _monto_pago_plan(obligacion, request.form.get('componente_capital'))
    componente_interes = _monto_pago_plan(obligacion, request.form.get('componente_interes'))
    componente_seguro_vida = _monto_pago_plan(obligacion, request.form.get('componente_seguro_vida'))
    componente_otros = _monto_pago_plan(obligacion, request.form.get('componente_otros'))
    componente_anticipo = _monto_pago_plan(obligacion, request.form.get('componente_anticipo'))
    destino_excedente = (request.form.get('destino_excedente') or 'mora').strip().lower()
    otros_incluye_excedente = request.form.get('componente_otros_incluye_excedente') == '1'
    medio_pago_id = request.form.get('medio_pago_id') or None
    fecha_pago = _date_or_none(request.form.get('fecha_pago'))
    observaciones = (request.form.get('observaciones') or '').strip()
    detalle_otros = (request.form.get('detalle_otros') or '').strip()

    valor_pagado_num = _float_or_none(valor_pagado)
    valor_causado_num = _float_or_none(valor_causado)
    componente_capital_num = _float_or_none(componente_capital)
    componente_interes_num = _float_or_none(componente_interes)
    componente_seguro_vida_num = _float_or_none(componente_seguro_vida)
    componente_otros_num = _float_or_none(componente_otros)
    componente_anticipo_num = _float_or_none(componente_anticipo)

    if valor_pagado_num is None or valor_pagado_num <= 0:
        flash('El valor pagado ajustado debe ser mayor que cero.', 'danger')
        return redirect(request.form.get('next') or url_for('obligaciones.refinanciaciones', id=pago.obligacion_id))

    if not fecha_pago:
        flash('Debe indicar una fecha de pago valida.', 'danger')
        return redirect(request.form.get('next') or url_for('obligaciones.refinanciaciones', id=pago.obligacion_id))

    requiere_capital_interes = bool(
        obligacion.requiere_desglose_pago
        or pago.componente_capital is not None
        or pago.componente_interes is not None
        or componente_capital_num is not None
        or componente_interes_num is not None
    )
    base_causado_ajuste = valor_causado_num if valor_causado_num is not None else float(pago.valor_causado or 0)
    (
        componente_otros,
        componente_otros_num,
        componente_anticipo,
        componente_anticipo_num,
        excedente_ajuste_num,
    ) = _aplicar_excedente_pago(
        base_causado_ajuste,
        valor_pagado_num,
        componente_otros,
        componente_otros_num,
        componente_anticipo,
        componente_anticipo_num,
        destino_excedente,
        otros_incluye_excedente=otros_incluye_excedente,
    )
    if excedente_ajuste_num > 0 and destino_excedente != 'anticipo' and not detalle_otros:
        flash('Si el excedente se aplica a mora / otros, debe registrar el detalle.', 'danger')
        return redirect(request.form.get('next') or url_for('obligaciones.refinanciaciones', id=pago.obligacion_id))
    if detalle_otros:
        if destino_excedente == 'anticipo' and componente_anticipo_num not in (None, 0):
            nota_otros = f'Anticipo: {detalle_otros}'
            observaciones = f'{observaciones}\n{nota_otros}'.strip() if observaciones else nota_otros
        elif componente_otros_num not in (None, 0):
            nota_otros = f'Mora/otros: {detalle_otros}'
            observaciones = f'{observaciones}\n{nota_otros}'.strip() if observaciones else nota_otros
    if requiere_capital_interes:
        if componente_capital_num is None or componente_interes_num is None:
            flash('Esta cuota requiere ajustar capital e interes junto con el valor pagado.', 'danger')
            return redirect(request.form.get('next') or url_for('obligaciones.refinanciaciones', id=pago.obligacion_id))
        if abs(_componentes_pago_total(
            componente_capital_num,
            componente_interes_num,
            componente_seguro_vida_num,
            componente_otros_num,
            componente_anticipo_num,
        ) - valor_pagado_num) > 1:
            flash('La suma de capital, interes, seguro, mora/otros y anticipo debe coincidir con el valor pagado ajustado.', 'danger')
            return redirect(request.form.get('next') or url_for('obligaciones.refinanciaciones', id=pago.obligacion_id))

    _registrar_historial_pago_obligacion(pago, 'ajuste', motivo)
    _revertir_impacto_pago(obligacion, pago)

    pago.valor_pagado = valor_pagado
    pago.fecha_pago = fecha_pago
    pago.medio_pago_id = medio_pago_id
    if excedente_ajuste_num > 0:
        nota_excedente = (
            f'Excedente de ${excedente_ajuste_num:,.0f} aplicado a '
            f'{"anticipo" if destino_excedente == "anticipo" else "mora / otros"}.'
        )
        observaciones = f'{observaciones}\n{nota_excedente}'.strip() if observaciones else nota_excedente
    pago.observaciones = observaciones
    if valor_causado_num is not None:
        pago.valor_causado = valor_causado
    if (
        requiere_capital_interes
        or componente_seguro_vida_num is not None
        or componente_otros_num is not None
        or componente_anticipo_num is not None
    ):
        pago.componente_capital = componente_capital
        pago.componente_interes = componente_interes
        pago.componente_seguro_vida = componente_seguro_vida
        pago.componente_otros = componente_otros
        pago.componente_anticipo = componente_anticipo

    _aplicar_impacto_pago(obligacion, pago)

    db.session.commit()
    flash('Cuota ajustada conservando el historial anterior.', 'success')
    return redirect(request.form.get('next') or url_for('obligaciones.refinanciaciones', id=pago.obligacion_id))


@obligaciones_bp.route('/detalle/<int:id>')
def detalle(id):
    """Vista detalle de una obligación: historial de todos los meses del año"""
    obligacion = Obligacion.query.get_or_404(id)
    anio = request.args.get('anio', date.today().year, type=int)
    medios = MedioPago.query.filter_by(activo=True).order_by(MedioPago.nombre).all()
    pagos = PagoObligacion.query.filter_by(obligacion_id=id, anio=anio).order_by(PagoObligacion.mes).all()
    historial_pagos = HistorialPagoObligacion.query.filter_by(obligacion_id=id, anio=anio).order_by(
        HistorialPagoObligacion.created_at.desc(),
        HistorialPagoObligacion.id.desc()
    ).all()
    pagos_dict = {p.mes: p for p in pagos}
    meses_aplicables = {mes: _obligacion_aplica_mes(obligacion, anio, mes) for mes in range(1, 13)}
    usa_tabla_por_mes = {
        mes: _obligacion_usa_tabla_amortizacion_en_periodo(obligacion, anio, mes)
        for mes in range(1, 13)
    }
    programacion_mensual = {
        mes: _componentes_programados_periodo(obligacion, anio, mes)
        for mes in range(1, 13)
    }
    amortizaciones = obligacion.amortizaciones.order_by(AmortizacionObligacion.fecha_pago.asc()).all()
    return render_template('obligaciones/detalle.html',
                           obligacion=obligacion, anio=anio,
                           meses=MESES, pagos=pagos_dict, medios=medios,
                           meses_aplicables=meses_aplicables,
                           usa_tabla_por_mes=usa_tabla_por_mes,
                           programacion_mensual=programacion_mensual,
                           historial_pagos=historial_pagos,
                           amortizaciones=amortizaciones)


# ==================== REFINANCIACIONES ====================

def _filas_deuda(o):
    hoy = date.today()
    fin = max(hoy, o.fecha_pago_capital or o.fecha_vencimiento or hoy)
    periodos = set(_periodos_hasta_obligacion(o, fin.year, fin.month))
    pagos = {(p.anio, p.mes): p for p in o.pagos.all()}
    periodos.update(pagos)
    filas = []
    for anio, mes in sorted(periodos):
        if not 1 <= anio <= 9999 or not 1 <= mes <= 12:
            continue
        p = pagos.get((anio, mes))
        if not p and not _obligacion_aplica_mes(o, anio, mes):
            continue
        deuda = _valor_deuda_periodo_obligacion(o, p, anio, mes)
        if deuda > 0:
            filas.append({'anio': anio, 'mes': mes, 'saldo': deuda})
    return filas


@obligaciones_bp.route('/<int:id>/gestionar-deuda')
def gestionar_deuda(id):
    o = Obligacion.query.get_or_404(id)
    return render_template('obligaciones/gestionar_deuda.html', obligacion=o,
                           filas=_filas_deuda(o), hoy=date.today(),
                           permite_capital=intereses_service.aplica(o) and not abonos_service.activo(o))


@obligaciones_bp.route('/<int:id>/anular-deuda', methods=['POST'])
def anular_deuda(id):
    o = Obligacion.query.filter_by(id=id).with_for_update().first_or_404()
    try:
        anio, mes = int(request.form.get('anio', '')), int(request.form.get('mes', ''))
        if not 1 <= anio <= 9999 or not 1 <= mes <= 12:
            raise ValueError('Período inválido.')
        motivo = request.form.get('motivo', '').strip()
        if not motivo:
            raise ValueError('Indique el motivo de la anulación.')
        if abonos_service.activo(o):
            raise ValueError('Esta obligación tiene un acuerdo vigente. Ajuste su calendario mediante un nuevo acuerdo.')
        p = o.pagos.filter_by(anio=anio, mes=mes).first()
        saldo = abonos_service.dinero(_valor_deuda_periodo_obligacion(o, p, anio, mes))
        if saldo <= 0 or saldo != abonos_service.dinero(request.form.get('saldo_confirmado')):
            raise ValueError('El saldo cambió o ya está anulado. Actualice y revise el importe.')
        anterior = {'existe': p is not None, 'estado': p.estado if p else None,
                    'valor_causado': str(p.valor_causado) if p and p.valor_causado is not None else None}
        if p:
            _registrar_historial_pago_obligacion(p, 'anular_deuda', motivo)
        else:
            p = PagoObligacion(obligacion_id=id, anio=anio, mes=mes, valor_pagado=0)
            db.session.add(p)
        # Conserva el dinero y sus componentes. Sólo elimina la obligación de pagar el residual.
        p.valor_causado = p.valor_pagado or 0
        p.estado = 'pagado' if p.valor_pagado else 'saldo_anulado'
        user = g.get('user')
        db.session.add(AjusteObligacion(obligacion_id=id, anio=anio, mes=mes,
            valor=saldo, motivo=motivo, datos_anteriores=json.dumps(anterior),
            registrado_por=str(user.id) if user else None))
        db.session.commit()
        flash('Saldo de la cuota anulado. No se registró ningún pago.', 'success')
    except (ValueError, InvalidOperation) as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    return redirect(url_for('obligaciones.gestionar_deuda', id=id))


@obligaciones_bp.route('/<int:id>/revertir-deuda/<int:ajuste_id>', methods=['POST'])
def revertir_deuda(id, ajuste_id):
    o = Obligacion.query.filter_by(id=id).with_for_update().first_or_404()
    a = AjusteObligacion.query.filter_by(id=ajuste_id, obligacion_id=id).first_or_404()
    if not a.revertido:
        if abonos_service.activo(o):
            flash('Revise el acuerdo vigente antes de revertir la anulación.', 'warning')
            return redirect(url_for('obligaciones.gestionar_deuda', id=id))
        anterior = json.loads(a.datos_anteriores)
        p = o.pagos.filter_by(anio=a.anio, mes=a.mes).first()
        if p:
            _registrar_historial_pago_obligacion(p, 'revertir_deuda', a.motivo)
            p.estado = anterior['estado'] if anterior['existe'] else 'sin_causar'
            p.valor_causado = anterior['valor_causado']
        a.revertido, a.fecha_reversion = True, datetime.utcnow()
        db.session.commit()
        flash('Anulación revertida; el saldo vuelve a estar pendiente.', 'success')
    return redirect(url_for('obligaciones.gestionar_deuda', id=id))


@obligaciones_bp.route('/<int:id>/pagar-capital-intereses', methods=['POST'])
def pagar_capital_intereses(id):
    o = Obligacion.query.filter_by(id=id).with_for_update().first_or_404()
    try:
        if not intereses_service.aplica(o) or abonos_service.activo(o):
            raise ValueError('Seleccione la modalidad Solo interés y su tipo de interés, sin acuerdo vigente.')
        fecha = _date_or_none(request.form.get('fecha_pago'))
        if not fecha or fecha > date.today() or not o.fecha_inicio or fecha <= o.fecha_inicio:
            raise ValueError('Ingrese una fecha de pago posterior al inicio y no futura.')
        if o.fecha_pago_capital or not o.saldo_actual or o.saldo_actual <= 0:
            raise ValueError('El capital ya está cancelado.')
        capital = abonos_service.dinero(o.saldo_actual)
        if capital != abonos_service.dinero(request.form.get('capital_confirmado')):
            raise ValueError('El capital cambió. Actualice y revise el valor.')
        motivo = request.form.get('motivo', '').strip()
        if not motivo:
            raise ValueError('Indique una observación o referencia del pago.')
        if any(p.fecha_pago and p.fecha_pago > fecha and p.estado in ('pagado', 'parcial') for p in o.pagos.all()):
            raise ValueError('Existen pagos posteriores; revise la fecha de cancelación.')
        if o.fecha_vencimiento and fecha > o.fecha_vencimiento:
            raise ValueError('El pago es posterior al vencimiento. Revise primero las condiciones del préstamo.')
        # Fija el importe histórico antes de reducir el capital a cero.
        interes = _valor_estimado_obligacion(o)
        o.interes_cierre = interes
        o.fecha_pago_capital = fecha
        for anio, mes in _periodos_hasta_obligacion(o, fecha.year, fecha.month):
            if not _fechas_programadas_obligacion(o, anio, mes):
                continue
            p = o.pagos.filter_by(anio=anio, mes=mes).first()
            if not p:
                db.session.add(PagoObligacion(obligacion_id=id, anio=anio, mes=mes,
                    valor_causado=interes, valor_pagado=0, estado='causado'))
        db.session.add(AbonoCapitalObligacion(obligacion_id=id, fecha_abono=fecha,
            valor_abono=capital, saldo_anterior=capital, saldo_nuevo=0,
            opcion_recalculo='pago_capital', observaciones=motivo))
        o.saldo_actual = 0
        db.session.commit()
        flash('Capital pagado. Las cuotas de intereses pendientes se conservan.', 'success')
    except (ValueError, InvalidOperation) as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    return redirect(url_for('obligaciones.gestionar_deuda', id=id))


@obligaciones_bp.route('/<int:id>/refinanciaciones')
def refinanciaciones(id):
    obligacion = Obligacion.query.get_or_404(id)
    refis = Refinanciacion.query.filter_by(obligacion_id=id).order_by(
        Refinanciacion.fecha_refinanciacion.desc()).all()
    abonos = AbonoCapitalObligacion.query.filter_by(obligacion_id=id).order_by(
        AbonoCapitalObligacion.fecha_abono.desc(),
        AbonoCapitalObligacion.id.desc()
    ).all()
    pagos = PagoObligacion.query.filter_by(obligacion_id=id).all()
    pagos_cancelados = PagoObligacion.query.filter(
        PagoObligacion.obligacion_id == id,
        PagoObligacion.estado.in_(['pagado', 'parcial'])
    ).order_by(
        PagoObligacion.anio.desc(),
        PagoObligacion.mes.desc(),
        PagoObligacion.fecha_pago.desc(),
        PagoObligacion.id.desc()
    ).all()
    historial_pagos = HistorialPagoObligacion.query.filter_by(obligacion_id=id).order_by(
        HistorialPagoObligacion.created_at.desc(),
        HistorialPagoObligacion.id.desc()
    ).all()
    medios = MedioPago.query.filter_by(activo=True).order_by(MedioPago.nombre).all()

    total_pagado = sum(float(p.valor_pagado or 0) for p in pagos)
    total_capital_pagado = sum(float(p.componente_capital or 0) for p in pagos)
    total_interes_pagado = sum(float(p.componente_interes or 0) for p in pagos)
    total_abonos_capital = sum(float(a.valor_abono or 0) for a in abonos if not a.revertido)
    total_amortizado = total_capital_pagado + total_abonos_capital
    salida_total = total_pagado + total_abonos_capital

    return render_template('obligaciones/refinanciaciones.html',
                           obligacion=obligacion,
                           tiene_plan_abono=bool(abonos_service.activo(obligacion)),
                           refinanciaciones=refis,
                           abonos=abonos,
                           pagos_cancelados=pagos_cancelados,
                           historial_pagos=historial_pagos,
                           medios=medios,
                           meses=MESES,
                           hoy=date.today(),
                           resumen_costos={
                               'capital_inicial': float(obligacion.capital_inicial or 0),
                               'saldo_actual': float(obligacion.saldo_actual or 0),
                               'total_pagado': total_pagado,
                               'total_capital_pagado': total_capital_pagado,
                               'total_interes_pagado': total_interes_pagado,
                               'total_abonos_capital': total_abonos_capital,
                               'total_amortizado': total_amortizado,
                               'salida_total': salida_total,
                           })


@obligaciones_bp.route('/<int:id>/abonar-capital', methods=['POST'])
@obligaciones_bp.route('/<int:id>/abonos', methods=['GET', 'POST'])
def abonar_capital(id):
    obligacion = Obligacion.query.filter_by(id=id).with_for_update().first_or_404()
    serializer = URLSafeTimedSerializer(current_app.secret_key, salt='abono-obligacion-v1')
    datos = None
    token = None
    if request.method == 'POST':
        try:
            if request.form.get('confirmacion'):
                payload = serializer.loads(request.form['confirmacion'], max_age=1800)
                if payload['obligacion_id'] != id:
                    raise ValueError('La confirmación pertenece a otra obligación.')
                abonos_service.aplicar(obligacion, payload['datos'])
                db.session.commit()
                flash('Abono registrado. Saldo y calendario actualizados; el descuento no se contabiliza como dinero pagado.', 'success')
                return redirect(url_for('obligaciones.refinanciaciones', id=id))
            datos = abonos_service.preparar(obligacion, request.form)
            token = serializer.dumps({'obligacion_id': id, 'datos': datos})
        except (BadSignature, SignatureExpired):
            db.session.rollback()
            flash('La vista previa venció o no es válida. Revise el abono nuevamente.', 'warning')
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), 'danger')
    return render_template('obligaciones/abono.html', obligacion=obligacion,
                           datos=datos, token=token, opciones=abonos_service.ETIQUETAS,
                           hoy=date.today(), form=request.form)


@obligaciones_bp.route('/<int:id>/abonos/<int:abono_id>/revertir', methods=['POST'])
def revertir_abono(id, abono_id):
    obligacion = Obligacion.query.filter_by(id=id).with_for_update().first_or_404()
    abono = AbonoCapitalObligacion.query.filter_by(id=abono_id, obligacion_id=id).first_or_404()
    try:
        abonos_service.revertir(obligacion, abono, request.form.get('motivo', ''))
        db.session.commit()
        flash('Abono revertido. Se restauraron el saldo y las cuotas anteriores; el historial se conserva.', 'success')
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
    return redirect(url_for('obligaciones.refinanciaciones', id=id))


@obligaciones_bp.route('/<int:id>/refinanciar', methods=['POST'])
def refinanciar(id):
    obligacion = Obligacion.query.get_or_404(id)
    nuevo_valor_cuota = request.form.get('nuevo_valor_cuota')
    nuevo_valor_cuota_capital = request.form.get('nuevo_valor_cuota_capital')
    nuevo_valor_cuota_interes = request.form.get('nuevo_valor_cuota_interes')
    error_desglose = _validar_desglose_cuota_form(
        obligacion.modalidad,
        bool(_float_or_none(nuevo_valor_cuota_capital) is not None or _float_or_none(nuevo_valor_cuota_interes) is not None),
        nuevo_valor_cuota,
        nuevo_valor_cuota_capital,
        nuevo_valor_cuota_interes,
    )
    if error_desglose:
        flash(error_desglose, 'danger')
        return redirect(url_for('obligaciones.refinanciaciones', id=id))

    def dinero_refi(nombre):
        return Decimal(str(_money_raw_or_none(request.form.get(nombre)) or 0))

    pago_total = dinero_refi('pago_total')
    pago_capital = dinero_refi('pago_capital')
    pago_vencidos = dinero_refi('pago_intereses_vencidos')
    pago_pactados = dinero_refi('pago_intereses_pactados')
    pago_anticipados = dinero_refi('pago_intereses_anticipados')
    if any(v < 0 for v in (pago_total, pago_capital, pago_vencidos, pago_pactados, pago_anticipados)):
        flash('Los valores pagados no pueden ser negativos.', 'danger')
        return redirect(url_for('obligaciones.refinanciaciones', id=id))
    if pago_total != sum((pago_capital, pago_vencidos, pago_pactados, pago_anticipados), Decimal('0')):
        flash('El pago total debe coincidir con la suma discriminada.', 'danger')
        return redirect(url_for('obligaciones.refinanciaciones', id=id))

    refi = Refinanciacion(
        obligacion_id=id,
        fecha_refinanciacion=datetime.strptime(request.form['fecha_refinanciacion'], '%Y-%m-%d').date(),
        valor_refinanciado=_money_raw_or_none(request.form.get('valor_refinanciado')),
        nueva_tasa_mensual=request.form.get('nueva_tasa_mensual') or None,
        nuevo_plazo_meses=request.form.get('nuevo_plazo_meses') or None,
        nuevo_valor_cuota=_money_raw_or_none(nuevo_valor_cuota),
        nuevo_valor_cuota_capital=_money_raw_or_none(nuevo_valor_cuota_capital),
        nuevo_valor_cuota_interes=_money_raw_or_none(nuevo_valor_cuota_interes),
        nueva_fecha_vencimiento=request.form.get('nueva_fecha_vencimiento') or None,
        pago_total=pago_total, pago_capital=pago_capital,
        pago_intereses_vencidos=pago_vencidos,
        pago_intereses_pactados=pago_pactados,
        pago_intereses_anticipados=pago_anticipados,
        observaciones=request.form.get('observaciones', '').strip()
    )
    db.session.add(refi)

    # Actualizar la obligación con las nuevas condiciones
    if refi.nueva_tasa_mensual:
        obligacion.tasa_interes_mensual = refi.nueva_tasa_mensual
    if refi.nuevo_plazo_meses:
        obligacion.plazo_meses = refi.nuevo_plazo_meses
        obligacion.cuotas_totales = refi.nuevo_plazo_meses
    if refi.nuevo_valor_cuota:
        obligacion.valor_cuota_fija = refi.nuevo_valor_cuota
    if refi.nuevo_valor_cuota_capital is not None or refi.nuevo_valor_cuota_interes is not None:
        obligacion.valor_cuota_capital = refi.nuevo_valor_cuota_capital
        obligacion.valor_cuota_interes = refi.nuevo_valor_cuota_interes
        obligacion.requiere_desglose_pago = True
    if refi.nueva_fecha_vencimiento:
        obligacion.fecha_vencimiento = refi.nueva_fecha_vencimiento
    obligacion.saldo_actual = refi.valor_refinanciado

    db.session.commit()
    flash('Refinanciación registrada. Condiciones de la obligación actualizadas.', 'success')
    return redirect(url_for('obligaciones.refinanciaciones', id=id))
