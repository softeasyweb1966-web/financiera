"""
Modelos del Sistema Financiero de Gastos Fijos
17 tablas: catálogos + maestros + operativas
BD: financiera_gastos (independiente)
"""
from app import db
from datetime import datetime, date
import json
from werkzeug.security import check_password_hash, generate_password_hash


# ============================================================
# CATÁLOGOS (tablas de referencia con CRUD)
# ============================================================

usuario_roles = db.Table(
    'usuario_roles',
    db.Column('usuario_id', db.Integer, db.ForeignKey('usuarios.id'), primary_key=True),
    db.Column('rol_id', db.Integer, db.ForeignKey('roles.id'), primary_key=True),
)


class UsuarioPermiso(db.Model):
    """Permiso granular de un usuario sobre una opcion del menu."""
    __tablename__ = 'usuario_permisos'

    id = db.Column(db.Integer, primary_key=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey('usuarios.id'), nullable=False, index=True)
    menu = db.Column(db.String(50), nullable=False)
    accion = db.Column(db.String(30), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('usuario_id', 'menu', 'accion', name='uq_usuario_permiso_menu_accion'),
    )

    def __repr__(self):
        return f'<UsuarioPermiso {self.usuario_id} {self.menu}:{self.accion}>'


class Rol(db.Model):
    """Rol de seguridad asignable a usuarios."""
    __tablename__ = 'roles'

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(50), nullable=False, unique=True)
    descripcion = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    usuarios = db.relationship('Usuario', secondary=usuario_roles, back_populates='roles')

    def __repr__(self):
        return f'<Rol {self.nombre}>'


class Usuario(db.Model):
    """Usuario que puede ingresar al sistema."""
    __tablename__ = 'usuarios'

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(120), nullable=False, unique=True, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    activo = db.Column(db.Boolean, default=True, nullable=False)
    ultimo_acceso = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    roles = db.relationship('Rol', secondary=usuario_roles, back_populates='usuarios')
    permisos = db.relationship(
        'UsuarioPermiso',
        backref='usuario',
        cascade='all, delete-orphan',
        lazy='dynamic',
    )

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

    @property
    def role_names(self):
        return {rol.nombre for rol in self.roles}

    def has_role(self, *roles):
        if 'admin' in self.role_names:
            return True
        return bool(self.role_names.intersection(roles))

    @property
    def permission_keys(self):
        return {f'{permiso.menu}:{permiso.accion}' for permiso in self.permisos}

    def has_permission(self, menu, accion='ver'):
        if self.has_role('admin'):
            return True
        keys = self.permission_keys
        if not keys:
            if self.has_role('operador'):
                return menu != 'admin'
            if self.has_role('consulta'):
                return accion == 'ver'
        return f'{menu}:{accion}' in keys

    def can_access_menu(self, menu):
        if self.has_role('admin'):
            return True
        keys = self.permission_keys
        if not keys:
            return self.has_role('operador') and menu != 'admin' or self.has_role('consulta')
        return any(key.startswith(f'{menu}:') for key in keys)

    def __repr__(self):
        return f'<Usuario {self.email}>'


class TipoTercero(db.Model):
    """Clasificación de terceros: Empleado, Proveedor, Entidad Financiera, etc."""
    __tablename__ = 'tipo_tercero'

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(50), nullable=False, unique=True)
    descripcion = db.Column(db.Text)

    terceros = db.relationship('Tercero', backref='tipo_tercero_rel', lazy='dynamic')

    def __repr__(self):
        return f'<TipoTercero {self.nombre}>'


class Categoria(db.Model):
    """Agrupador contable: Servicios Públicos, Obligaciones, Nómina, Compras, Gastos"""
    __tablename__ = 'categorias'

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(50), nullable=False, unique=True)
    descripcion = db.Column(db.Text)

    conceptos = db.relationship('Concepto', backref='categoria_rel', lazy='dynamic')

    def __repr__(self):
        return f'<Categoria {self.nombre}>'


class Concepto(db.Model):
    """Concepto de pago vinculado a una categoría (Arriendo, Energía, Hipoteca, etc.)"""
    __tablename__ = 'conceptos'

    id = db.Column(db.Integer, primary_key=True)
    categoria_id = db.Column(db.Integer, db.ForeignKey('categorias.id'), nullable=False)
    nombre = db.Column(db.String(100), nullable=False)
    descripcion = db.Column(db.Text)
    activo = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('categoria_id', 'nombre', name='uq_concepto_categoria'),
    )

    def __repr__(self):
        return f'<Concepto {self.nombre}>'


class MedioPago(db.Model):
    """Formas de pago: Efectivo, Transferencia, Nequi, etc."""
    __tablename__ = 'medios_pago'

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(50), nullable=False, unique=True)
    descripcion = db.Column(db.Text)
    activo = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f'<MedioPago {self.nombre}>'


class ConceptoNomina(db.Model):
    """Conceptos específicos de nómina: Salario, Seg.Social, Anticipo, etc."""
    __tablename__ = 'conceptos_nomina'

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(50), nullable=False, unique=True)
    tipo = db.Column(db.String(20), nullable=False)  # devengado, deduccion
    descripcion = db.Column(db.Text)
    activo = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f'<ConceptoNomina {self.nombre} ({self.tipo})>'


class ConceptoCompra(db.Model):
    """Conceptos de compras: Materiales, Equipos, Insumos, etc."""
    __tablename__ = 'conceptos_compras'

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(100), nullable=False, unique=True)
    descripcion = db.Column(db.Text)
    activo = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f'<ConceptoCompra {self.nombre}>'


class ConceptoGasto(db.Model):
    """Conceptos de gastos: Alimentación, Transporte, Papelería, etc."""
    __tablename__ = 'conceptos_gastos'

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(100), nullable=False, unique=True)
    descripcion = db.Column(db.Text)
    activo = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f'<ConceptoGasto {self.nombre}>'


class ProductoCompra(db.Model):
    """Productos o items normalizados para compras"""
    __tablename__ = 'productos_compras'

    id = db.Column(db.Integer, primary_key=True)
    concepto_compra_id = db.Column(db.Integer, db.ForeignKey('conceptos_compras.id'), nullable=False)
    nombre = db.Column(db.String(150), nullable=False)
    descripcion = db.Column(db.Text)
    activo = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    concepto_compra = db.relationship('ConceptoCompra', backref='productos')

    __table_args__ = (
        db.UniqueConstraint('concepto_compra_id', 'nombre', name='uq_producto_compra_concepto_nombre'),
    )

    def __repr__(self):
        return f'<ProductoCompra {self.nombre}>'


class ItemGasto(db.Model):
    """Items normalizados para gastos"""
    __tablename__ = 'items_gastos'

    id = db.Column(db.Integer, primary_key=True)
    concepto_gasto_id = db.Column(db.Integer, db.ForeignKey('conceptos_gastos.id'), nullable=False)
    nombre = db.Column(db.String(150), nullable=False)
    descripcion = db.Column(db.Text)
    activo = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    concepto_gasto = db.relationship('ConceptoGasto', backref='items')

    __table_args__ = (
        db.UniqueConstraint('concepto_gasto_id', 'nombre', name='uq_item_gasto_concepto_nombre'),
    )

    def __repr__(self):
        return f'<ItemGasto {self.nombre}>'


class GrupoServicio(db.Model):
    """Agrupación personalizada de conceptos de servicio para el resumen visual"""
    __tablename__ = 'grupos_servicios'

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(100), nullable=False, unique=True)
    color = db.Column(db.String(7), default='#6366f1')  # Color hex para la UI
    orden = db.Column(db.Integer, default=0)  # Para ordenar en pantalla
    activo = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    conceptos = db.relationship('GrupoServicioConcepto', backref='grupo', lazy='dynamic')

    def __repr__(self):
        return f'<GrupoServicio {self.nombre}>'


class GrupoServicioConcepto(db.Model):
    """Relación entre grupo de servicio y conceptos que agrupa"""
    __tablename__ = 'grupos_servicios_conceptos'

    id = db.Column(db.Integer, primary_key=True)
    grupo_id = db.Column(db.Integer, db.ForeignKey('grupos_servicios.id'), nullable=False)
    concepto_id = db.Column(db.Integer, db.ForeignKey('conceptos.id'), nullable=False)

    concepto = db.relationship('Concepto')

    __table_args__ = (
        db.UniqueConstraint('grupo_id', 'concepto_id', name='uq_grupo_concepto'),
    )


# ============================================================
# MAESTROS (terceros, servicios, obligaciones, empleados)
# ============================================================

class HistorialEstado(db.Model):
    """Registro histórico de cambios de estado en cualquier entidad"""
    __tablename__ = 'historial_estados'

    id = db.Column(db.Integer, primary_key=True)
    entidad = db.Column(db.String(50), nullable=False)  # 'tercero', 'servicio', 'obligacion', 'empleado', etc.
    entidad_id = db.Column(db.Integer, nullable=False)
    estado_anterior = db.Column(db.String(20))
    estado_nuevo = db.Column(db.String(20), nullable=False)
    fecha_cambio = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    vigencia_desde = db.Column(db.Date)
    motivo = db.Column(db.Text)
    registrado_por = db.Column(db.String(100))

    def __repr__(self):
        return f'<HistorialEstado {self.entidad}#{self.entidad_id}: {self.estado_anterior}→{self.estado_nuevo}>'


class Tercero(db.Model):
    """Persona natural o jurídica: empleado, proveedor, banco, empresa servicios"""
    __tablename__ = 'terceros'

    id = db.Column(db.Integer, primary_key=True)
    tipo_tercero_id = db.Column(db.Integer, db.ForeignKey('tipo_tercero.id'), nullable=False)
    nombre = db.Column(db.String(150), nullable=False)
    identificacion = db.Column(db.String(20))  # NIT o cédula
    telefono = db.Column(db.String(20))
    email = db.Column(db.String(100))
    direccion = db.Column(db.String(200))
    activo = db.Column(db.Boolean, default=True)
    estado = db.Column(db.String(20), default='activo')  # activo, inactivo, retirado, anulado
    observaciones = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    def __repr__(self):
        return f'<Tercero {self.nombre}>'


class Servicio(db.Model):
    """Servicio público o fijo recurrente"""
    __tablename__ = 'servicios'

    id = db.Column(db.Integer, primary_key=True)
    tercero_id = db.Column(db.Integer, db.ForeignKey('terceros.id'), nullable=False)
    concepto_id = db.Column(db.Integer, db.ForeignKey('conceptos.id'), nullable=False)
    referencia = db.Column(db.String(50))  # No. cuenta o referencia de pago
    periodicidad = db.Column(db.String(20), default='mensual')  # mensual, bimestral, anual
    dia_limite_pago = db.Column(db.Integer)
    dia_causacion = db.Column(db.Integer)  # Día del mes en que llega la factura
    valor_estimado = db.Column(db.Numeric(14, 2))
    provision_mensual = db.Column(db.Numeric(14, 2))  # Para servicios anuales: provisión mensual
    fecha_pago_anual = db.Column(db.Date)  # Fecha exacta de pago para servicios anuales
    mes_inicio_bimestral = db.Column(db.Integer, default=1)  # 1=meses impares, 2=meses pares
    direccion_inmueble = db.Column(db.String(200))
    estrato = db.Column(db.Integer)
    activo = db.Column(db.Boolean, default=True)
    estado = db.Column(db.String(20), default='activo')  # activo, inactivo, retirado, anulado
    observaciones = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    tercero = db.relationship('Tercero', backref='servicios')
    concepto = db.relationship('Concepto', backref='servicios')
    pagos = db.relationship('PagoServicio', backref='servicio', lazy='dynamic')

    def __repr__(self):
        return f'<Servicio {self.tercero.nombre if self.tercero else "?"} - {self.concepto.nombre if self.concepto else "?"}>'


class Obligacion(db.Model):
    """Obligación financiera: crédito bancario, préstamo personal, cadena"""
    __tablename__ = 'obligaciones'

    id = db.Column(db.Integer, primary_key=True)
    tercero_id = db.Column(db.Integer, db.ForeignKey('terceros.id'), nullable=False)
    concepto_id = db.Column(db.Integer, db.ForeignKey('conceptos.id'), nullable=False)
    modalidad = db.Column(db.String(50), nullable=False)
    # Modalidades: solo_interes, cadena, pago_total_pactado, bancario_cuota_fija, credito_con_amortizacion
    capital_inicial = db.Column(db.Numeric(14, 2))
    saldo_actual = db.Column(db.Numeric(14, 2))
    tasa_interes_mensual = db.Column(db.Numeric(6, 4))  # Ej: 1.5% = 1.5000
    tipo_interes = db.Column(db.String(12))  # NULL conserva el calendario anterior
    fecha_pago_capital = db.Column(db.Date)
    interes_cierre = db.Column(db.Numeric(14, 2))
    plazo_meses = db.Column(db.Integer)
    plazo_dias = db.Column(db.Integer)  # Para préstamos a días (corto plazo)
    cuotas_totales = db.Column(db.Integer)
    cuotas_pagadas = db.Column(db.Integer, default=0)
    valor_cuota_fija = db.Column(db.Numeric(14, 2))  # Para cadenas o cuota pactada
    valor_cuota_capital = db.Column(db.Numeric(14, 2))
    valor_cuota_interes = db.Column(db.Numeric(14, 2))
    fecha_inicio = db.Column(db.Date)
    fecha_vencimiento = db.Column(db.Date)
    fecha_recibe = db.Column(db.Date)
    fecha_inicio_amortizacion = db.Column(db.Date)
    fecha_finalizacion = db.Column(db.Date)
    titular = db.Column(db.String(150))
    referencia = db.Column(db.String(50))
    soporte_amortizacion_nombre = db.Column(db.String(255))
    soporte_amortizacion_mime = db.Column(db.String(120))
    soporte_amortizacion_archivo = db.Column(db.LargeBinary)
    frecuencia_pago = db.Column(db.String(20), default='mensual')  # mensual, quincenal
    requiere_desglose_pago = db.Column(db.Boolean, default=False)
    dia_limite_pago = db.Column(db.Integer)
    activo = db.Column(db.Boolean, default=True)
    estado = db.Column(db.String(20), default='activo')  # activo, inactivo, retirado, anulado
    observaciones = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    tercero = db.relationship('Tercero', backref='obligaciones')
    concepto = db.relationship('Concepto', backref='obligaciones')
    pagos = db.relationship('PagoObligacion', backref='obligacion', lazy='dynamic')
    amortizaciones = db.relationship(
        'AmortizacionObligacion',
        backref='obligacion',
        lazy='dynamic',
        order_by='AmortizacionObligacion.fecha_pago.asc()'
    )
    refinanciaciones = db.relationship('Refinanciacion', backref='obligacion', lazy='dynamic',
                                       order_by='Refinanciacion.fecha_refinanciacion.desc()')

    @property
    def cuotas_pendientes(self):
        if self.cuotas_totales is not None and self.cuotas_pagadas is not None:
            return self.cuotas_totales - self.cuotas_pagadas
        return None

    @property
    def interes_mensual_calculado(self):
        """Calcula interés mensual: capital * tasa / 100"""
        if self.saldo_actual and self.tasa_interes_mensual:
            return float(self.saldo_actual) * float(self.tasa_interes_mensual) / 100
        return None

    @property
    def cuota_francesa_calculada(self):
        """Calcula cuota fija con amortización francesa: C = K * i / (1 - (1+i)^-n)"""
        if self.saldo_actual and self.tasa_interes_mensual and self.cuotas_pendientes:
            k = float(self.saldo_actual)
            i = float(self.tasa_interes_mensual) / 100
            n = self.cuotas_pendientes
            if i > 0 and n > 0:
                return k * i / (1 - (1 + i) ** (-n))
        return None

    def __repr__(self):
        return f'<Obligacion {self.tercero.nombre if self.tercero else "?"} - {self.modalidad}>'


class AjusteObligacion(db.Model):
    """Anulación de deuda, independiente de los pagos reales."""
    __tablename__ = 'ajustes_obligaciones'
    id = db.Column(db.Integer, primary_key=True)
    obligacion_id = db.Column(db.Integer, db.ForeignKey('obligaciones.id'), nullable=False)
    anio = db.Column(db.Integer, nullable=False)
    mes = db.Column(db.Integer, nullable=False)
    valor = db.Column(db.Numeric(14, 2), nullable=False)
    motivo = db.Column(db.Text, nullable=False)
    datos_anteriores = db.Column(db.Text, nullable=False)
    registrado_por = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    revertido = db.Column(db.Boolean, nullable=False, default=False)
    fecha_reversion = db.Column(db.DateTime)
    obligacion = db.relationship('Obligacion', backref='ajustes_deuda')


class AmortizacionObligacion(db.Model):
    """Tabla de amortización mensual asociada a una obligación."""
    __tablename__ = 'amortizaciones_obligaciones'

    id = db.Column(db.Integer, primary_key=True)
    obligacion_id = db.Column(db.Integer, db.ForeignKey('obligaciones.id'), nullable=False)
    fecha_pago = db.Column(db.Date, nullable=False)
    capital = db.Column(db.Numeric(14, 2), nullable=False)
    intereses = db.Column(db.Numeric(14, 2), nullable=False)
    seguro_vida = db.Column(db.Numeric(14, 2), default=0)
    otros = db.Column(db.Numeric(14, 2), default=0)
    tasa_namv = db.Column(db.Numeric(8, 4))
    saldo_capital = db.Column(db.Numeric(14, 2))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.UniqueConstraint('obligacion_id', 'fecha_pago', name='uq_amortizacion_obligacion_fecha'),
    )

    @property
    def valor_cuota_total(self):
        return float(self.capital or 0) + float(self.intereses or 0) + float(self.seguro_vida or 0) + float(self.otros or 0)

    def __repr__(self):
        return f'<AmortizacionObligacion {self.obligacion_id} - {self.fecha_pago}>'


class Refinanciacion(db.Model):
    """Historial de refinanciaciones de una obligación"""
    __tablename__ = 'refinanciaciones'

    id = db.Column(db.Integer, primary_key=True)
    obligacion_id = db.Column(db.Integer, db.ForeignKey('obligaciones.id'), nullable=False)
    fecha_refinanciacion = db.Column(db.Date, nullable=False)
    valor_refinanciado = db.Column(db.Numeric(14, 2), nullable=False)
    nueva_tasa_mensual = db.Column(db.Numeric(6, 4))
    nuevo_plazo_meses = db.Column(db.Integer)
    nuevo_valor_cuota = db.Column(db.Numeric(14, 2))
    nuevo_valor_cuota_capital = db.Column(db.Numeric(14, 2))
    nuevo_valor_cuota_interes = db.Column(db.Numeric(14, 2))
    nueva_fecha_vencimiento = db.Column(db.Date)
    pago_total = db.Column(db.Numeric(14, 2), default=0)
    pago_capital = db.Column(db.Numeric(14, 2), default=0)
    pago_intereses_vencidos = db.Column(db.Numeric(14, 2), default=0)
    pago_intereses_pactados = db.Column(db.Numeric(14, 2), default=0)
    pago_intereses_anticipados = db.Column(db.Numeric(14, 2), default=0)
    observaciones = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f'<Refinanciacion {self.fecha_refinanciacion} - ${self.valor_refinanciado}>'


class AbonoCapitalObligacion(db.Model):
    """Historial de abonos extraordinarios a capital"""
    __tablename__ = 'abonos_capital_obligaciones'

    id = db.Column(db.Integer, primary_key=True)
    obligacion_id = db.Column(db.Integer, db.ForeignKey('obligaciones.id'), nullable=False)
    fecha_abono = db.Column(db.Date, nullable=False)
    valor_abono = db.Column(db.Numeric(14, 2), nullable=False)
    saldo_anterior = db.Column(db.Numeric(14, 2))
    saldo_nuevo = db.Column(db.Numeric(14, 2))
    opcion_recalculo = db.Column(db.String(20), nullable=False)  # reducir_cuota, reducir_plazo
    cuotas_pendientes_antes = db.Column(db.Integer)
    cuotas_pendientes_despues = db.Column(db.Integer)
    cuota_anterior = db.Column(db.Numeric(14, 2))
    cuota_nueva = db.Column(db.Numeric(14, 2))
    observaciones = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    datos_movimiento = db.Column(db.Text)

    @property
    def datos(self):
        return json.loads(self.datos_movimiento) if self.datos_movimiento else {}

    @property
    def revertido(self):
        return bool(self.datos.get('revertido'))

    @property
    def descuento_intereses(self):
        return float(self.datos.get('descuento', 0))

    obligacion = db.relationship('Obligacion', backref=db.backref(
        'abonos_capital', lazy='dynamic', order_by='AbonoCapitalObligacion.fecha_abono.desc()'
    ))

    def __repr__(self):
        return f'<AbonoCapitalObligacion {self.fecha_abono} - ${self.valor_abono}>'


class Empleado(db.Model):
    """Empleado vinculado a un tercero"""
    __tablename__ = 'empleados'

    id = db.Column(db.Integer, primary_key=True)
    tercero_id = db.Column(db.Integer, db.ForeignKey('terceros.id'), nullable=False)
    cargo = db.Column(db.String(100))
    salario_base = db.Column(db.Numeric(14, 2))
    tipo_contrato = db.Column(db.String(30))  # laboral, prestacion_servicios
    forma_pago = db.Column(db.String(20), default='quincenal')  # diaria, semanal, quincenal, mensual
    quincena_pago_mensual = db.Column(db.Integer, default=2)  # 1 o 2: en qué quincena se paga si es mensual
    whatsapp = db.Column(db.String(20))
    autoriza_whatsapp = db.Column(db.Boolean, default=False)
    fecha_ingreso = db.Column(db.Date)
    fecha_retiro = db.Column(db.Date)
    activo = db.Column(db.Boolean, default=True)
    estado = db.Column(db.String(20), default='activo')  # activo, inactivo, retirado, anulado
    observaciones = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    tercero = db.relationship('Tercero', backref='empleado_info')
    registros_nomina = db.relationship('RegistroNomina', backref='empleado', lazy='dynamic')
    saldos_anteriores_nomina = db.relationship('SaldoAnteriorNomina', backref='empleado', lazy='dynamic')
    abonos_nomina = db.relationship('AbonoNomina', backref='empleado', lazy='dynamic',
                                    order_by='desc(AbonoNomina.fecha_pago), desc(AbonoNomina.id)')
    historial_salarios = db.relationship('HistorialSalario', backref='empleado', lazy='dynamic',
                                         order_by='HistorialSalario.fecha_cambio.desc()')

    @property
    def nombre(self):
        return self.tercero.nombre if self.tercero else ''

    def __repr__(self):
        return f'<Empleado {self.nombre} - {self.cargo}>'


class HistorialSalario(db.Model):
    """Registro histórico de cambios de salario de un empleado"""
    __tablename__ = 'historial_salarios'

    id = db.Column(db.Integer, primary_key=True)
    empleado_id = db.Column(db.Integer, db.ForeignKey('empleados.id'), nullable=False)
    salario_anterior = db.Column(db.Numeric(14, 2))
    salario_nuevo = db.Column(db.Numeric(14, 2), nullable=False)
    fecha_cambio = db.Column(db.Date, nullable=False)
    motivo = db.Column(db.Text)
    registrado_por = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f'<HistorialSalario emp#{self.empleado_id}: {self.salario_anterior}→{self.salario_nuevo}>'


class SaldoAnteriorNomina(db.Model):
    """Saldo historico de nomina cargado manualmente por quincena anterior al inicio operativo."""
    __tablename__ = 'saldos_anteriores_nomina'

    id = db.Column(db.Integer, primary_key=True)
    empleado_id = db.Column(db.Integer, db.ForeignKey('empleados.id'), nullable=False)
    anio = db.Column(db.Integer, nullable=False)
    mes = db.Column(db.Integer, nullable=False)
    quincena = db.Column(db.Integer, nullable=False)
    valor_inicial = db.Column(db.Numeric(14, 2), nullable=False)
    saldo_pendiente = db.Column(db.Numeric(14, 2), nullable=False)
    estado = db.Column(db.String(20), default='pendiente')  # pendiente, parcial, pagado, anulado
    observaciones = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    abonos = db.relationship('AbonoNomina', backref='saldo_anterior', lazy='dynamic',
                             order_by='desc(AbonoNomina.fecha_pago), desc(AbonoNomina.id)')

    def __repr__(self):
        return f'<SaldoAnteriorNomina {self.empleado_id} {self.anio}-{self.mes} Q{self.quincena}>'


# ============================================================
# TABLAS OPERATIVAS (pagos y movimientos)
# ============================================================

class PagoServicio(db.Model):
    """Registro de pago mensual de un servicio"""
    __tablename__ = 'pagos_servicios'

    id = db.Column(db.Integer, primary_key=True)
    servicio_id = db.Column(db.Integer, db.ForeignKey('servicios.id'), nullable=False)
    anio = db.Column(db.Integer, nullable=False)
    mes = db.Column(db.Integer, nullable=False)
    valor_causado = db.Column(db.Numeric(14, 2))    # Valor que se espera pagar (causación)
    fecha_causacion = db.Column(db.Date)             # Fecha en que se causó (llegó la factura)
    valor_pagado = db.Column(db.Numeric(14, 2))     # Valor efectivamente pagado
    dia_pago_reportado = db.Column(db.Integer)
    fecha_pago = db.Column(db.Date)
    medio_pago_id = db.Column(db.Integer, db.ForeignKey('medios_pago.id'))
    comprobante_nombre = db.Column(db.String(255))
    comprobante_mime = db.Column(db.String(120))
    comprobante_archivo = db.Column(db.LargeBinary)
    # Estados: sin_causar, causado, pagado, vencido, parcial, n/a
    estado = db.Column(db.String(20), default='sin_causar')
    registrado_por = db.Column(db.String(100))
    observaciones = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    medio_pago = db.relationship('MedioPago')

    __table_args__ = (
        db.UniqueConstraint('servicio_id', 'anio', 'mes', name='uq_pago_servicio_mes'),
    )


class PagoObligacion(db.Model):
    """Registro de pago mensual de una obligación financiera"""
    __tablename__ = 'pagos_obligaciones'

    id = db.Column(db.Integer, primary_key=True)
    obligacion_id = db.Column(db.Integer, db.ForeignKey('obligaciones.id'), nullable=False)
    anio = db.Column(db.Integer, nullable=False)
    mes = db.Column(db.Integer, nullable=False)
    valor_causado = db.Column(db.Numeric(14, 2))    # Valor esperado de la cuota (causación)
    fecha_causacion = db.Column(db.Date)             # Fecha en que se causó
    valor_pagado = db.Column(db.Numeric(14, 2))     # Valor efectivamente pagado
    componente_capital = db.Column(db.Numeric(14, 2))
    componente_interes = db.Column(db.Numeric(14, 2))
    componente_seguro_vida = db.Column(db.Numeric(14, 2))
    componente_otros = db.Column(db.Numeric(14, 2))
    componente_anticipo = db.Column(db.Numeric(14, 2))
    numero_cuota = db.Column(db.Integer)
    dia_pago_reportado = db.Column(db.Integer)
    fecha_pago = db.Column(db.Date)
    medio_pago_id = db.Column(db.Integer, db.ForeignKey('medios_pago.id'))
    comprobante_nombre = db.Column(db.String(255))
    comprobante_mime = db.Column(db.String(120))
    comprobante_archivo = db.Column(db.LargeBinary)
    # Estados: sin_causar, causado, pagado, vencido, parcial, anulado
    estado = db.Column(db.String(20), default='sin_causar')
    registrado_por = db.Column(db.String(100))
    observaciones = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    medio_pago = db.relationship('MedioPago')

    __table_args__ = (
        db.UniqueConstraint('obligacion_id', 'anio', 'mes', name='uq_pago_obligacion_mes'),
    )


class HistorialPagoObligacion(db.Model):
    """Bitácora de ajustes y anulaciones de pagos de obligaciones."""
    __tablename__ = 'historial_pagos_obligaciones'

    id = db.Column(db.Integer, primary_key=True)
    pago_obligacion_id = db.Column(db.Integer, db.ForeignKey('pagos_obligaciones.id'))
    obligacion_id = db.Column(db.Integer, db.ForeignKey('obligaciones.id'), nullable=False)
    anio = db.Column(db.Integer, nullable=False)
    mes = db.Column(db.Integer, nullable=False)
    accion = db.Column(db.String(20), nullable=False)  # ajuste, anulacion
    motivo = db.Column(db.Text)
    estado = db.Column(db.String(20))
    valor_causado = db.Column(db.Numeric(14, 2))
    fecha_causacion = db.Column(db.Date)
    valor_pagado = db.Column(db.Numeric(14, 2))
    componente_capital = db.Column(db.Numeric(14, 2))
    componente_interes = db.Column(db.Numeric(14, 2))
    componente_seguro_vida = db.Column(db.Numeric(14, 2))
    componente_otros = db.Column(db.Numeric(14, 2))
    componente_anticipo = db.Column(db.Numeric(14, 2))
    numero_cuota = db.Column(db.Integer)
    dia_pago_reportado = db.Column(db.Integer)
    fecha_pago = db.Column(db.Date)
    medio_pago_id = db.Column(db.Integer, db.ForeignKey('medios_pago.id'))
    comprobante_nombre = db.Column(db.String(255))
    observaciones = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    pago = db.relationship('PagoObligacion')
    obligacion = db.relationship('Obligacion')
    medio_pago = db.relationship('MedioPago')


class RegistroNomina(db.Model):
    """Registro de pago de un concepto de nómina a un empleado por quincena"""
    __tablename__ = 'registros_nomina'

    id = db.Column(db.Integer, primary_key=True)
    empleado_id = db.Column(db.Integer, db.ForeignKey('empleados.id'))  # NULL para parafiscales globales
    concepto_nomina_id = db.Column(db.Integer, db.ForeignKey('conceptos_nomina.id'), nullable=False)
    anio = db.Column(db.Integer, nullable=False)
    mes = db.Column(db.Integer, nullable=False)
    quincena = db.Column(db.Integer, nullable=False)  # 1 o 2
    valor = db.Column(db.Numeric(14, 2), nullable=False)
    fecha_pago = db.Column(db.Date)
    medio_pago_id = db.Column(db.Integer, db.ForeignKey('medios_pago.id'))
    registrado_por = db.Column(db.String(100))
    observaciones = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    concepto_nomina = db.relationship('ConceptoNomina')
    medio_pago = db.relationship('MedioPago')

    __table_args__ = (
        db.UniqueConstraint('empleado_id', 'concepto_nomina_id', 'anio', 'mes', 'quincena',
                            name='uq_registro_nomina_concepto_quinc'),
    )


class AbonoNomina(db.Model):
    """Bitacora de abonos aplicados a una quincena de nomina o a un saldo historico."""
    __tablename__ = 'abonos_nomina'

    id = db.Column(db.Integer, primary_key=True)
    empleado_id = db.Column(db.Integer, db.ForeignKey('empleados.id'), nullable=False)
    saldo_anterior_nomina_id = db.Column(db.Integer, db.ForeignKey('saldos_anteriores_nomina.id'))
    anio = db.Column(db.Integer, nullable=False)
    mes = db.Column(db.Integer, nullable=False)
    quincena = db.Column(db.Integer, nullable=False)
    valor_abono = db.Column(db.Numeric(14, 2), nullable=False)
    fecha_pago = db.Column(db.Date, nullable=False)
    medio_pago_id = db.Column(db.Integer, db.ForeignKey('medios_pago.id'))
    descripcion = db.Column(db.Text)
    registrado_por = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    medio_pago = db.relationship('MedioPago')

    def __repr__(self):
        return f'<AbonoNomina {self.empleado_id} {self.anio}-{self.mes} Q{self.quincena}: ${self.valor_abono}>'


class HistorialCausacionNomina(db.Model):
    """Bitacora de modificaciones manuales sobre causaciones de nomina."""
    __tablename__ = 'historial_causaciones_nomina'

    id = db.Column(db.Integer, primary_key=True)
    empleado_id = db.Column(db.Integer, db.ForeignKey('empleados.id'), nullable=False, index=True)
    anio = db.Column(db.Integer, nullable=False)
    mes = db.Column(db.Integer, nullable=False)
    quincena = db.Column(db.Integer, nullable=False)
    accion = db.Column(db.String(30), nullable=False, default='modificacion')
    motivo = db.Column(db.Text, nullable=False)
    valor_anterior = db.Column(db.Numeric(14, 2), nullable=False)
    valor_nuevo = db.Column(db.Numeric(14, 2), nullable=False)
    concepto_principal_id = db.Column(db.Integer, db.ForeignKey('conceptos_nomina.id'))
    registros_antes = db.Column(db.Text)
    registros_despues = db.Column(db.Text)
    registrado_por = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    empleado = db.relationship('Empleado', backref=db.backref(
        'historial_causaciones_nomina', lazy='dynamic',
        order_by='desc(HistorialCausacionNomina.created_at), desc(HistorialCausacionNomina.id)'
    ))
    concepto_principal = db.relationship('ConceptoNomina')

    def __repr__(self):
        return f'<HistorialCausacionNomina {self.empleado_id} {self.anio}-{self.mes} Q{self.quincena}>'


class HistorialPagoNomina(db.Model):
    """Bitacora de anulaciones de pagos de nomina."""
    __tablename__ = 'historial_pagos_nomina'

    id = db.Column(db.Integer, primary_key=True)
    empleado_id = db.Column(db.Integer, db.ForeignKey('empleados.id'), nullable=False, index=True)
    registro_nomina_id = db.Column(db.Integer, db.ForeignKey('registros_nomina.id'))
    abono_nomina_id = db.Column(db.Integer)
    saldo_anterior_nomina_id = db.Column(db.Integer, db.ForeignKey('saldos_anteriores_nomina.id'))
    anio = db.Column(db.Integer, nullable=False)
    mes = db.Column(db.Integer, nullable=False)
    quincena = db.Column(db.Integer, nullable=False)
    tipo_pago = db.Column(db.String(30), nullable=False)  # abono_periodo, saldo_anterior, periodo_directo
    accion = db.Column(db.String(20), nullable=False, default='anulacion')
    motivo = db.Column(db.Text, nullable=False)
    valor_pagado = db.Column(db.Numeric(14, 2))
    fecha_pago = db.Column(db.Date)
    medio_pago_id = db.Column(db.Integer, db.ForeignKey('medios_pago.id'))
    descripcion = db.Column(db.Text)
    observaciones = db.Column(db.Text)
    registrado_por = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    empleado = db.relationship('Empleado', backref=db.backref(
        'historial_pagos_nomina', lazy='dynamic',
        order_by='desc(HistorialPagoNomina.created_at), desc(HistorialPagoNomina.id)'
    ))
    registro_nomina = db.relationship('RegistroNomina')
    saldo_anterior = db.relationship('SaldoAnteriorNomina')
    medio_pago = db.relationship('MedioPago')

    def __repr__(self):
        return f'<HistorialPagoNomina {self.empleado_id} {self.tipo_pago} {self.anio}-{self.mes} Q{self.quincena}>'


class Compra(db.Model):
    """Registro de compra puntual"""
    __tablename__ = 'compras'

    id = db.Column(db.Integer, primary_key=True)
    fecha = db.Column(db.Date, nullable=False)
    tercero_id = db.Column(db.Integer, db.ForeignKey('terceros.id'))  # Proveedor (opcional)
    concepto_compra_id = db.Column(db.Integer, db.ForeignKey('conceptos_compras.id'), nullable=False)
    producto_compra_id = db.Column(db.Integer, db.ForeignKey('productos_compras.id'))
    descripcion = db.Column(db.String(300), nullable=False)
    valor = db.Column(db.Numeric(14, 2), nullable=False)
    condicion_pago = db.Column(db.String(20))  # contado, credito; null para registros anteriores
    medio_pago_id = db.Column(db.Integer, db.ForeignKey('medios_pago.id'))
    fecha_pago = db.Column(db.Date)
    estado = db.Column(db.String(20), default='pendiente')  # pendiente, pagado
    registrado_por = db.Column(db.String(100))
    observaciones = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    tercero = db.relationship('Tercero', backref='compras')
    concepto_compra = db.relationship('ConceptoCompra', backref='compras')
    producto_compra = db.relationship('ProductoCompra', backref='compras')
    medio_pago = db.relationship('MedioPago')
    abonos = db.relationship(
        'AbonoCompra',
        backref='compra',
        lazy='dynamic',
        order_by='desc(AbonoCompra.fecha_pago), desc(AbonoCompra.id)'
    )

    def __repr__(self):
        return f'<Compra {self.descripcion}>'


class CuotaCompra(db.Model):
    """Vencimientos pactados; el dinero recibido se conserva en AbonoCompra."""
    __tablename__ = 'cuotas_compras'

    id = db.Column(db.Integer, primary_key=True)
    compra_id = db.Column(db.Integer, db.ForeignKey('compras.id'), nullable=False, index=True)
    fecha_vencimiento = db.Column(db.Date, nullable=False)
    valor = db.Column(db.Numeric(14, 2), nullable=False)
    es_inicial = db.Column(db.Boolean, nullable=False, default=False)
    compra = db.relationship('Compra', backref=db.backref(
        'cuotas', lazy='dynamic', order_by='CuotaCompra.fecha_vencimiento, CuotaCompra.id'))


class HistorialCompra(db.Model):
    """Bitacora de anulaciones y ajustes de compras."""
    __tablename__ = 'historial_compras'

    id = db.Column(db.Integer, primary_key=True)
    compra_id = db.Column(db.Integer, db.ForeignKey('compras.id'), nullable=False, index=True)
    accion = db.Column(db.String(20), nullable=False)
    motivo = db.Column(db.Text, nullable=False)
    estado_anterior = db.Column(db.String(20))
    valor_total = db.Column(db.Numeric(14, 2))
    valor_abonado = db.Column(db.Numeric(14, 2))
    saldo = db.Column(db.Numeric(14, 2))
    observaciones = db.Column(db.Text)
    registrado_por = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)

    compra = db.relationship('Compra', backref=db.backref(
        'historial', lazy='dynamic', order_by='desc(HistorialCompra.created_at), desc(HistorialCompra.id)'))

    def __repr__(self):
        return f'<HistorialCompra {self.compra_id}: {self.accion}>'


class PagoTC(db.Model):
    """Registro de pagos realizados con tarjeta de crédito"""
    __tablename__ = 'pagos_tc'

    id = db.Column(db.Integer, primary_key=True)
    pago_tipo = db.Column(db.String(30), nullable=False)  # 'servicio', 'obligacion', 'compra', 'gasto'
    pago_id = db.Column(db.Integer, nullable=False)  # ID del registro de pago
    titular_tc = db.Column(db.String(100), nullable=False)
    numero_cuotas = db.Column(db.Integer, default=1)
    fecha_pago_tc = db.Column(db.Date)
    valor_cuota = db.Column(db.Numeric(14, 2))
    cuotas_pagadas = db.Column(db.Integer, default=0)
    observaciones = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f'<PagoTC {self.pago_tipo}#{self.pago_id} - {self.titular_tc}>'


class Gasto(db.Model):
    """Registro de gasto puntual"""
    __tablename__ = 'gastos'

    id = db.Column(db.Integer, primary_key=True)
    fecha = db.Column(db.Date, nullable=False)
    tercero_id = db.Column(db.Integer, db.ForeignKey('terceros.id'))  # Opcional
    concepto_gasto_id = db.Column(db.Integer, db.ForeignKey('conceptos_gastos.id'), nullable=False)
    item_gasto_id = db.Column(db.Integer, db.ForeignKey('items_gastos.id'))
    descripcion = db.Column(db.String(300))
    valor = db.Column(db.Numeric(14, 2), nullable=False)
    medio_pago_id = db.Column(db.Integer, db.ForeignKey('medios_pago.id'))
    fecha_pago = db.Column(db.Date)
    responsable = db.Column(db.String(100))
    registrado_por = db.Column(db.String(100))
    observaciones = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    tercero = db.relationship('Tercero', backref='gastos')
    concepto_gasto = db.relationship('ConceptoGasto', backref='gastos')
    item_gasto = db.relationship('ItemGasto', backref='gastos')
    medio_pago = db.relationship('MedioPago')
    abonos = db.relationship(
        'AbonoGasto',
        backref='gasto',
        lazy='dynamic',
        order_by='desc(AbonoGasto.fecha_pago), desc(AbonoGasto.id)'
    )

    def __repr__(self):
        return f'<Gasto {self.descripcion}>'


class AbonoCompra(db.Model):
    """Bitacora de abonos aplicados a una compra."""
    __tablename__ = 'abonos_compras'

    id = db.Column(db.Integer, primary_key=True)
    compra_id = db.Column(db.Integer, db.ForeignKey('compras.id'), nullable=False)
    valor_abono = db.Column(db.Numeric(14, 2), nullable=False)
    fecha_pago = db.Column(db.Date, nullable=False)
    medio_pago_id = db.Column(db.Integer, db.ForeignKey('medios_pago.id'))
    descripcion = db.Column(db.Text)
    registrado_por = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    medio_pago = db.relationship('MedioPago')

    def __repr__(self):
        return f'<AbonoCompra {self.compra_id}: ${self.valor_abono}>'


class AbonoGasto(db.Model):
    """Bitacora de abonos aplicados a un gasto."""
    __tablename__ = 'abonos_gastos'

    id = db.Column(db.Integer, primary_key=True)
    gasto_id = db.Column(db.Integer, db.ForeignKey('gastos.id'), nullable=False)
    valor_abono = db.Column(db.Numeric(14, 2), nullable=False)
    fecha_pago = db.Column(db.Date, nullable=False)
    medio_pago_id = db.Column(db.Integer, db.ForeignKey('medios_pago.id'))
    descripcion = db.Column(db.Text)
    registrado_por = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    medio_pago = db.relationship('MedioPago')

    def __repr__(self):
        return f'<AbonoGasto {self.gasto_id}: ${self.valor_abono}>'
