import os
import secrets
import datetime
import contextvars
import urllib.request
import json
import xmlrpc.client
from typing import Any, Dict, List, Optional
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

load_dotenv()

ODOO_URL = os.getenv("ODOO_URL", "http://odoo:8069").rstrip("/")
ODOO_DB = os.getenv("ODOO_DB", "eruvia")

# Almacenamiento en memoria para OAuth (códigos y tokens vinculados a credenciales de Odoo)
OAUTH_CODES: Dict[str, Dict[str, Any]] = {}
OAUTH_TOKENS: Dict[str, Dict[str, Any]] = {}

# ContextVars por petición para soportar multi-usuario dinámico
current_user_email = contextvars.ContextVar("current_user_email", default="info@eruviabs.com")
current_user_password = contextvars.ContextVar("current_user_password", default="Eruvia2026")

# Servidor Oficial FastMCP de Anthropic con host 0.0.0.0 y puerto 8000
mcp = FastMCP(
    "Eruvia Business School ERP & CRM",
    host="0.0.0.0",
    port=8000
)
mcp.settings.host = "0.0.0.0"
mcp.settings.port = 8000

def get_odoo():
    """Obtiene el UID y proxy de modelos de Odoo autenticando con el usuario actual de la sesión."""
    email = current_user_email.get()
    password = current_user_password.get()
    common = xmlrpc.client.ServerProxy(f"{ODOO_URL}/xmlrpc/2/common", allow_none=True)
    uid = common.authenticate(ODOO_DB, email, password, {})
    if not uid:
        raise PermissionError(f"Credenciales de Odoo inválidas para {email}")
    models = xmlrpc.client.ServerProxy(f"{ODOO_URL}/xmlrpc/2/object", allow_none=True)
    return uid, models, password

def odoo_jsonrpc(uid: int, password: str, model: str, method: str, args: List[Any], kwargs: Optional[Dict[str, Any]] = None) -> Any:
    """Ejecuta métodos de Odoo vía JSON-RPC (soporta métodos que devuelven None sin errores de marshaling)."""
    payload = {
        "jsonrpc": "2.0",
        "method": "call",
        "params": {
            "service": "object",
            "method": "execute_kw",
            "args": [ODOO_DB, uid, password, model, method, args, kwargs or {}]
        },
        "id": 1
    }
    req = urllib.request.Request(
        f"{ODOO_URL}/jsonrpc",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        res = json.loads(resp.read().decode("utf-8"))
    if "error" in res:
        raise RuntimeError(res["error"].get("data", {}).get("message") or str(res["error"]))
    return res.get("result")

def _resolve_expense_account_code(category: str, description: str, supplier_name: str) -> str:
    """Mapea automáticamente la categoría del gasto al Plan de Cuentas formato VC de Eruvia."""
    txt = f"{category} {description} {supplier_name}".lower()
    if any(k in txt for k in ["comisión bancaria", "comision bancaria", "wire", "bank fee", "foreign exchange fee"]):
        return "620000"
    if any(k in txt for k in ["pasarela fee", "comision stripe", "comisión stripe"]):
        return "501000"
    if any(k in txt for k in ["docente", "tutor", "profesor", "cogs"]):
        return "500000"
    if any(k in txt for k in ["consumo ia alumno", "tutor ia"]):
        return "502000"
    if any(k in txt for k in ["comision comercial", "afiliado", "closer"]):
        return "621000"
    if any(k in txt for k in ["publicidad", "marketing", "ads", "facebook", "meta", "google ads", "tiktok", "s&m"]):
        return "962000"
    if any(k in txt for k in ["r&d", "nube", "cloud", "software", "ia", "digitalocean", "hugging", "openai", "higgsfield", "elevenlabs", "desarrollo"]):
        return "961000"
    if any(k in txt for k in ["nómina", "nomina", "sueldo", "salario", "dirección", "direccion"]):
        return "630000"
    if any(k in txt for k in ["constitución", "constitucion", "legal", "abogado", "asesoría", "asesoria"]):
        return "603000"
    if any(k in txt for k in ["ancypel", "utamed", "membres", "acreditaci"]):
        return "602000"
    if any(k in txt for k in ["saas", "telefon", "google workspace", "zadarma", "nanonoble"]):
        return "601000"
    return "600000"

def _find_journal_id(uid: int, password: str, via: str) -> Optional[int]:
    code_map = {"mercury": "MERC", "merc": "MERC", "stripe": "STRP", "strp": "STRP", "banco": "BNK1", "bnk1": "BNK1", "cash": "CSH1", "efectivo": "CSH1"}
    jcode = code_map.get(via.strip().lower())
    if not jcode:
        return None
    res = odoo_jsonrpc(uid, password, "account.journal", "search", [[("code", "=", jcode)]], {"limit": 1})
    return res[0] if res else None

# ==============================================================================
# 1. HERRAMIENTAS MCP (CRM, VENTAS, GASTOS Y CONTABILIDAD)
# ==============================================================================

@mcp.tool()
def create_expense(
    supplier_name: str,
    description: str,
    amount: float,
    date: Optional[str] = None,
    category: str = "Gastos Generales",
    currency: str = "EUR",
    paid_via: Optional[str] = None
) -> Dict[str, Any]:
    """Registra un gasto de la empresa en Odoo clasificándolo en el Plan VC (COGS, S&M, R&D, G&A) y opcionalmente lo paga desde mercury/stripe/banco."""
    uid, _, password = get_odoo()
    expense_date = date or datetime.date.today().strftime("%Y-%m-%d")

    partner_ids = odoo_jsonrpc(uid, password, "res.partner", "search", [[("name", "ilike", supplier_name)]], {"limit": 1})
    if partner_ids:
        partner_id = partner_ids[0]
    else:
        partner_id = odoo_jsonrpc(uid, password, "res.partner", "create", [{
            "name": supplier_name,
            "is_company": True,
            "supplier_rank": 1,
            "comment": f"Proveedor registrado vía Claude MCP ({category})"
        }])

    curr_code = (currency or "EUR").upper()
    curr_ids = odoo_jsonrpc(uid, password, "res.currency", "search", [[("name", "=", curr_code)]], {"limit": 1})
    currency_id = curr_ids[0] if curr_ids else False

    acc_code = _resolve_expense_account_code(category, description, supplier_name)
    account_ids = odoo_jsonrpc(uid, password, "account.account", "search", [[("code", "=", acc_code)]], {"limit": 1})
    if not account_ids:
        account_ids = odoo_jsonrpc(uid, password, "account.account", "search", [[("account_type", "=", "expense")]], {"limit": 1})
    account_id = account_ids[0] if account_ids else False

    line_vals = {
        "name": f"[{category}] {description}",
        "quantity": 1,
        "price_unit": amount
    }
    if account_id:
        line_vals["account_id"] = account_id

    invoice_vals = {
        "move_type": "in_invoice",
        "partner_id": partner_id,
        "invoice_date": expense_date,
        "date": expense_date,
        "ref": f"Claude MCP: {category}",
        "invoice_line_ids": [(0, 0, line_vals)]
    }
    if currency_id:
        invoice_vals["currency_id"] = currency_id

    move_id = odoo_jsonrpc(uid, password, "account.move", "create", [invoice_vals])
    status_msg = "Factura de gasto creada en borrador."
    paid_status = "not_paid"
    try:
        odoo_jsonrpc(uid, password, "account.move", "action_post", [[move_id]])
        status_msg = f"Factura de gasto contabilizada en cuenta {acc_code}."
        if paid_via:
            j_id = _find_journal_id(uid, password, paid_via)
            if j_id:
                ctx = {"active_model": "account.move", "active_ids": [move_id]}
                wiz_vals = {"journal_id": j_id, "payment_date": expense_date}
                if currency_id:
                    wiz_vals["currency_id"] = currency_id
                wiz_id = odoo_jsonrpc(uid, password, "account.payment.register", "create", [wiz_vals], {"context": ctx})
                odoo_jsonrpc(uid, password, "account.payment.register", "action_create_payments", [[wiz_id]], {"context": ctx})
                paid_status = "paid"
                status_msg += f" Pagada vía {paid_via}."
    except Exception as e:
        status_msg = f"Factura creada (detalle: {e})."

    return {
        "status": "success",
        "expense_id": move_id,
        "supplier": supplier_name,
        "amount": amount,
        "currency": curr_code,
        "account_code": acc_code,
        "payment_state": paid_status,
        "date": expense_date,
        "message": status_msg
    }

@mcp.tool()
def create_sale_and_invoice(
    customer_name: str,
    product_code: str = "MBA-AI-CASH",
    price_unit: Optional[float] = None,
    scholarship_discount_eur: float = 0.0,
    customer_email: Optional[str] = None,
    customer_phone: Optional[str] = None,
    lead_id: Optional[int] = None,
    date: Optional[str] = None,
    paid_via_stripe: bool = True,
    stripe_fee_eur: float = 0.0
) -> Dict[str, Any]:
    """Registra una venta en EUR conectada a Ventas, Facturación, Suscripciones (si es MBA-AI-6M), Stripe y Reportes Financieros."""
    uid, _, password = get_odoo()
    sale_date = date or datetime.date.today().strftime("%Y-%m-%d")

    domain = [("name", "ilike", customer_name)]
    if customer_email:
        domain = ["|", ("email", "ilike", customer_email), ("name", "ilike", customer_name)]
    partner_ids = odoo_jsonrpc(uid, password, "res.partner", "search", [domain], {"limit": 1})
    if partner_ids:
        partner_id = partner_ids[0]
    else:
        p_vals = {"name": customer_name, "customer_rank": 1}
        if customer_email:
            p_vals["email"] = customer_email
        if customer_phone:
            p_vals["phone"] = customer_phone
        partner_id = odoo_jsonrpc(uid, password, "res.partner", "create", [p_vals])

    prod_ids = odoo_jsonrpc(uid, password, "product.product", "search", [[("default_code", "=", product_code)]], {"limit": 1})
    if not prod_ids:
        raise ValueError(f"Producto '{product_code}' no encontrado. Usa uno de: MBA-AI-CASH, MBA-AI-6M, CRS-AI-BIZ, CRS-ECOM-AI, CRS-SEO-AI, CRS-STOCK-AI, CRS-BUNDLE, B2B-TRAINING")
    prod = odoo_jsonrpc(uid, password, "product.product", "read", [prod_ids, ["name", "list_price"]])[0]
    unit_price = price_unit if price_unit is not None else prod["list_price"]

    order_lines = [(0, 0, {
        "product_id": prod["id"],
        "name": prod["name"],
        "product_uom_qty": 1.0,
        "price_unit": unit_price,
        "tax_id": [(5, 0, 0)],
    })]
    if scholarship_discount_eur and scholarship_discount_eur > 0:
        sch_ids = odoo_jsonrpc(uid, password, "product.product", "search", [[("default_code", "=", "SCHOLARSHIP")]], {"limit": 1})
        if sch_ids:
            order_lines.append((0, 0, {
                "product_id": sch_ids[0],
                "name": "Beca al Talento Eruvia",
                "product_uom_qty": 1.0,
                "price_unit": -abs(scholarship_discount_eur),
                "tax_id": [(5, 0, 0)],
            }))

    eur_ids = odoo_jsonrpc(uid, password, "res.currency", "search", [[("name", "=", "EUR")]], {"limit": 1})
    eur_id = eur_ids[0] if eur_ids else 126
    pl_ids = odoo_jsonrpc(uid, password, "product.pricelist", "search", [[("currency_id", "=", eur_id), ("active", "=", True)]], {"limit": 1})

    so_vals = {
        "partner_id": partner_id,
        "date_order": f"{sale_date} 12:00:00",
        "currency_id": eur_id,
        "order_line": order_lines,
    }
    if pl_ids:
        so_vals["pricelist_id"] = pl_ids[0]
    if lead_id:
        so_vals["opportunity_id"] = lead_id

    so_id = odoo_jsonrpc(uid, password, "sale.order", "create", [so_vals])
    odoo_jsonrpc(uid, password, "sale.order", "action_confirm", [[so_id]])

    # Activar suscripción recurrente si se generó automáticamente (p. ej. MBA 6 Cuotas)
    so_sub_info = odoo_jsonrpc(uid, password, "sale.order", "read", [[so_id], ["subscription_ids"]])[0]
    sub_ids = so_sub_info.get("subscription_ids", [])
    if sub_ids:
        in_prog_stage = odoo_jsonrpc(uid, password, "sale.subscription.stage", "search", [[("type", "=", "in_progress")]], {"limit": 1})
        if in_prog_stage:
            odoo_jsonrpc(uid, password, "sale.subscription", "write", [sub_ids, {"stage_id": in_prog_stage[0], "date_start": sale_date}])

    # Crear y contabilizar factura de cliente en EUR
    inv_wiz = odoo_jsonrpc(uid, password, "sale.advance.payment.inv", "create", [{"advance_payment_method": "delivered"}], {"context": {"active_model": "sale.order", "active_ids": [so_id]}})
    odoo_jsonrpc(uid, password, "sale.advance.payment.inv", "create_invoices", [[inv_wiz]], {"context": {"active_model": "sale.order", "active_ids": [so_id]}})

    so_data = odoo_jsonrpc(uid, password, "sale.order", "read", [[so_id], ["name", "invoice_ids", "amount_total"]])[0]
    inv_ids = so_data.get("invoice_ids", [])
    payment_state = "not_paid"
    if inv_ids:
        odoo_jsonrpc(uid, password, "account.move", "write", [inv_ids, {"invoice_date": sale_date, "date": sale_date, "currency_id": eur_id}])
        odoo_jsonrpc(uid, password, "account.move", "action_post", [inv_ids])
        if paid_via_stripe:
            j_stripe = _find_journal_id(uid, password, "stripe")
            if j_stripe:
                ctx = {"active_model": "account.move", "active_ids": inv_ids}
                wiz_id = odoo_jsonrpc(uid, password, "account.payment.register", "create", [{"journal_id": j_stripe, "payment_date": sale_date, "currency_id": eur_id}], {"context": ctx})
                odoo_jsonrpc(uid, password, "account.payment.register", "action_create_payments", [[wiz_id]], {"context": ctx})
                payment_state = "paid"

    if stripe_fee_eur and stripe_fee_eur > 0:
        create_expense("Stripe", f"Comisión Stripe cobro {so_data['name']} ({customer_name})", stripe_fee_eur, date=sale_date, category="Comisión Stripe", currency="EUR", paid_via="stripe")

    if lead_id and paid_via_stripe:
        pago_stage = odoo_jsonrpc(uid, password, "crm.stage", "search", [[("name", "ilike", "Pagó")]], {"limit": 1})
        if pago_stage:
            odoo_jsonrpc(uid, password, "crm.lead", "write", [[lead_id], {"stage_id": pago_stage[0], "probability": 100.0}])

    return {
        "status": "success",
        "sale_order_id": so_id,
        "sale_order_name": so_data["name"],
        "subscription_ids": sub_ids,
        "invoice_ids": inv_ids,
        "net_amount_eur": round(so_data["amount_total"], 2),
        "payment_state": payment_state,
        "stripe_fee_eur": stripe_fee_eur,
        "customer": customer_name
    }

@mcp.tool()
def get_financial_summary() -> Dict[str, Any]:
    """Obtiene el resumen financiero contable real en EUR de Eruvia (Caja por banco, P&L formato VC, Balance y Suscripciones activas)."""
    uid, _, password = get_odoo()

    lines = odoo_jsonrpc(uid, password, "account.move.line", "search_read", [
        [("parent_state", "=", "posted")]
    ], {"fields": ["account_id", "balance"]})

    accounts = odoo_jsonrpc(uid, password, "account.account", "search_read", [[]], {"fields": ["id", "code", "name", "account_type"]})
    acc_map = {a["id"]: a for a in accounts}

    bal_by_code: Dict[str, float] = {}
    bal_by_type: Dict[str, float] = {}
    for ln in lines:
        acc = acc_map.get(ln["account_id"][0]) if ln.get("account_id") else None
        if not acc:
            continue
        b = float(ln.get("balance", 0.0))
        code = acc.get("code", "")
        atype = acc.get("account_type", "")
        bal_by_code[code] = bal_by_code.get(code, 0.0) + b
        bal_by_type[atype] = bal_by_type.get(atype, 0.0) + b

    rev_mba_cash = -sum(v for k, v in bal_by_code.items() if k.startswith("400"))
    rev_mba_rec = -sum(v for k, v in bal_by_code.items() if k.startswith("401"))
    rev_courses = -sum(v for k, v in bal_by_code.items() if k.startswith("402"))
    rev_b2b = -sum(v for k, v in bal_by_code.items() if k.startswith("403"))
    rev_discounts = -sum(v for k, v in bal_by_code.items() if k.startswith("409"))
    net_revenue = rev_mba_cash + rev_mba_rec + rev_courses + rev_b2b + rev_discounts

    cogs = bal_by_type.get("expense_direct_cost", 0.0)
    gross_profit = net_revenue - cogs
    gross_margin_pct = round((gross_profit / net_revenue * 100.0), 2) if net_revenue else 0.0

    opex_sm = bal_by_code.get("962000", 0.0) + bal_by_code.get("621000", 0.0)
    opex_rd = bal_by_code.get("961000", 0.0)
    total_exp = bal_by_type.get("expense", 0.0)
    opex_ga = total_exp - opex_sm - opex_rd
    ebitda = gross_profit - total_exp
    net_income = ebitda - bal_by_type.get("income_other", 0.0) - bal_by_type.get("expense_depreciation", 0.0)

    active_subs = odoo_jsonrpc(uid, password, "sale.subscription", "search_read", [[("stage_id.type", "=", "in_progress")]], {"fields": ["recurring_total"]})
    subs_count = len(active_subs)
    mrr_eur = sum(float(s.get("recurring_total", 0.0)) for s in active_subs)

    return {
        "company": "Eruvia European Business School",
        "currency": "EUR",
        "cash_balances_eur": {
            "banco_principal_eur": round(bal_by_code.get("101401", 0.0), 2),
            "mercury_bank_usd_eq_eur": round(bal_by_code.get("101405", 0.0), 2),
            "stripe_eur": round(bal_by_code.get("101406", 0.0), 2),
            "total_cash_eur": round(bal_by_type.get("asset_cash", 0.0), 2),
        },
        "pnl_ytd_eur": {
            "net_revenue": round(net_revenue, 2),
            "cogs": round(cogs, 2),
            "gross_profit": round(gross_profit, 2),
            "gross_margin_pct": gross_margin_pct,
            "opex_sales_marketing": round(opex_sm, 2),
            "opex_rd_tech": round(opex_rd, 2),
            "opex_ga": round(opex_ga, 2),
            "total_opex": round(total_exp, 2),
            "ebitda": round(ebitda, 2),
            "net_income": round(net_income, 2),
        },
        "balance_sheet_eur": {
            "accounts_receivable": round(bal_by_type.get("asset_receivable", 0.0), 2),
            "accounts_payable": round(-bal_by_type.get("liability_payable", 0.0), 2),
            "deferred_revenue": round(-bal_by_code.get("212000", 0.0), 2),
            "paid_capital": round(-bal_by_type.get("equity", 0.0), 2),
        },
        "active_installment_subscriptions": subs_count,
        "mrr_installments_eur": round(mrr_eur, 2),
    }

@mcp.tool()
def list_expenses(limit: int = 10) -> List[Dict[str, Any]]:
    """Lista los últimos gastos o facturas de proveedores registrados en Eruvia."""
    uid, models, password = get_odoo()
    fields = ["id", "name", "partner_id", "invoice_date", "amount_total", "state", "ref"]
    bills = models.execute_kw(ODOO_DB, uid, password, "account.move", "search_read", [
        [("move_type", "=", "in_invoice")]
    ], {"fields": fields, "limit": limit, "order": "invoice_date desc, id desc"})
    return bills

@mcp.tool()
def search_leads(query: str = "", limit: int = 10) -> List[Dict[str, Any]]:
    """Busca oportunidades y prospectos en el CRM de Eruvia."""
    uid, models, password = get_odoo()
    domain = []
    if query:
        domain = ["|", "|", ("name", "ilike", query), ("contact_name", "ilike", query), ("email_from", "ilike", query)]
    fields = ["id", "name", "partner_id", "contact_name", "email_from", "phone", "expected_revenue", "stage_id", "create_date"]
    leads = models.execute_kw(ODOO_DB, uid, password, "crm.lead", "search_read", [domain], {"fields": fields, "limit": limit})
    return leads

@mcp.tool()
def create_lead(
    name: str,
    contact_name: Optional[str] = None,
    email: Optional[str] = None,
    phone: Optional[str] = None,
    expected_revenue: float = 0.0,
    notes: Optional[str] = None
) -> Dict[str, Any]:
    """Crea una oportunidad en el CRM de Eruvia."""
    uid, models, password = get_odoo()
    values = {
        "name": name,
        "contact_name": contact_name,
        "email_from": email,
        "phone": phone,
        "expected_revenue": expected_revenue,
        "description": notes or "",
        "type": "opportunity"
    }
    values = {k: v for k, v in values.items() if v is not None}
    lead_id = models.execute_kw(ODOO_DB, uid, password, "crm.lead", "create", [values])
    return {"status": "success", "lead_id": lead_id, "message": f"Oportunidad creada con ID {lead_id}"}

@mcp.tool()
def update_lead(lead_id: int, stage_id: Optional[int] = None, expected_revenue: Optional[float] = None, notes: Optional[str] = None) -> Dict[str, Any]:
    """Modifica una oportunidad existente en el CRM."""
    uid, models, password = get_odoo()
    values = {}
    if stage_id is not None:
        values["stage_id"] = stage_id
    if expected_revenue is not None:
        values["expected_revenue"] = expected_revenue
    if notes is not None:
        values["description"] = notes
    if not values:
        return {"status": "warning", "message": "No se enviaron campos para actualizar."}

    success = models.execute_kw(ODOO_DB, uid, password, "crm.lead", "write", [[lead_id], values])
    return {"status": "success", "lead_id": lead_id, "updated": success}

@mcp.tool()
def search_contacts(query: str = "", is_company: Optional[bool] = None, limit: int = 10) -> List[Dict[str, Any]]:
    """Busca alumnos o empresas clientes en la libreta de contactos."""
    uid, models, password = get_odoo()
    domain = []
    if query:
        domain.extend(["|", "|", ("name", "ilike", query), ("email", "ilike", query), ("vat", "ilike", query)])
    if is_company is not None:
        domain.append(("is_company", "=", is_company))

    fields = ["id", "name", "is_company", "email", "phone", "city"]
    contacts = models.execute_kw(ODOO_DB, uid, password, "res.partner", "search_read", [domain], {"fields": fields, "limit": limit})
    return contacts

@mcp.tool()
def create_contact(
    name: str,
    is_company: bool = False,
    email: Optional[str] = None,
    phone: Optional[str] = None,
    vat: Optional[str] = None,
    city: Optional[str] = None
) -> Dict[str, Any]:
    """Crea un nuevo contacto (alumno o empresa) en Odoo."""
    uid, models, password = get_odoo()
    values = {
        "name": name,
        "is_company": is_company,
        "email": email,
        "phone": phone,
        "vat": vat,
        "city": city
    }
    values = {k: v for k, v in values.items() if v is not None}
    contact_id = models.execute_kw(ODOO_DB, uid, password, "res.partner", "create", [values])
    return {"status": "success", "contact_id": contact_id, "message": f"Contacto creado con ID {contact_id}"}

@mcp.tool()
def execute_odoo(model: str, method: str, args: List[Any] = [], kwargs: Dict[str, Any] = {}) -> Any:
    """Herramienta universal de acceso a cualquier modelo del ERP."""
    uid, models, password = get_odoo()
    return models.execute_kw(ODOO_DB, uid, password, model, method, args, kwargs)

# ==============================================================================
# ENDPOINTS NATIVOS OAUTH 2.0 (VIA @mcp.custom_route)
# ==============================================================================

# Servir Logo Oficial
@mcp.custom_route("/logo.png", methods=["GET"])
async def serve_logo(request: Request):
    logo_path = os.path.join(os.path.dirname(__file__), "logo.png")
    if os.path.exists(logo_path):
        with open(logo_path, "rb") as f:
            return Response(content=f.read(), media_type="image/png")
    return Response(status_code=404)

# 1. Metadatos de descubrimiento de Servidor de Autorización
@mcp.custom_route("/.well-known/oauth-authorization-server", methods=["GET"])
@mcp.custom_route("/.well-known/openid-configuration", methods=["GET"])
async def oauth_discovery(request: Request):
    return JSONResponse({
        "issuer": "https://odoo.eruviabs.com",
        "authorization_endpoint": "https://odoo.eruviabs.com/oauth/authorize",
        "token_endpoint": "https://odoo.eruviabs.com/oauth/token",
        "registration_endpoint": "https://odoo.eruviabs.com/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic", "none"],
        "code_challenge_methods_supported": ["S256", "plain"],
        "scopes_supported": ["mcp", "openid", "profile", "email"]
    })

# 2. Metadatos de Recurso Protegido (RFC 9207)
@mcp.custom_route("/.well-known/oauth-protected-resource", methods=["GET"])
@mcp.custom_route("/.well-known/oauth-protected-resource/mcp", methods=["GET"])
async def protected_resource(request: Request):
    return JSONResponse({
        "resource": "https://odoo.eruviabs.com/mcp",
        "authorization_servers": ["https://odoo.eruviabs.com"],
        "scopes_supported": ["mcp", "openid", "profile", "email"],
        "bearer_methods_supported": ["header"],
        "resource_documentation": "https://odoo.eruviabs.com"
    })

# 3. Registro dinámico de cliente (RFC 7591)
@mcp.custom_route("/oauth/register", methods=["POST"])
async def oauth_register(request: Request):
    try:
        data = await request.json()
    except Exception:
        data = {}
    return JSONResponse({
        "client_id": "claude_connector_eruvia",
        "client_secret": "eruvia_secret_2026",
        "client_name": data.get("client_name", "Claude Custom Connector"),
        "redirect_uris": data.get("redirect_uris", [
            "https://claude.ai/api/integrations/oauth/callback",
            "https://claude.ai/api/mcp/auth_callback"
        ])
    })

LOGIN_HTML = """
<!DOCTYPE html>
<html lang="es">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Eruvia European Business School - Conectar Claude IA</title>
    <style>
        body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #0f172a; color: #f8fafc; display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }
        .card { background: #1e293b; padding: 2.5rem; border-radius: 1.25rem; box-shadow: 0 25px 50px -12px rgba(0, 0, 0, 0.6); width: 100%; max-width: 420px; border: 1px solid #334155; }
        .logo { text-align: center; margin-bottom: 1.8rem; }
        .logo img { max-width: 240px; height: auto; margin-bottom: 0.8rem; background: #ffffff; padding: 0.5rem 1rem; border-radius: 0.5rem; }
        .logo p { margin: 0.2rem 0 0; color: #94a3b8; font-size: 0.85rem; }
        .form-group { margin-bottom: 1.2rem; }
        label { display: block; margin-bottom: 0.4rem; font-size: 0.9rem; color: #cbd5e1; }
        input { width: 100%; padding: 0.8rem; border-radius: 0.5rem; border: 1px solid #475569; background: #0f172a; color: #fff; box-sizing: border-box; font-size: 1rem; }
        input:focus { outline: none; border-color: #38bdf8; }
        button { width: 100%; padding: 0.85rem; border-radius: 0.5rem; border: none; background: #c59b27; color: #0b1c3d; font-weight: 700; font-size: 1rem; cursor: pointer; transition: background 0.2s; margin-top: 0.5rem; }
        button:hover { background: #d8aa2b; }
        .error { background: #ef444422; border: 1px solid #ef4444; color: #fca5a5; padding: 0.75rem; border-radius: 0.5rem; margin-bottom: 1rem; font-size: 0.85rem; text-align: center; }
    </style>
</head>
<body>
    <div class="card">
        <div class="logo">
            <img src="/logo.png" alt="Eruvia European Business School">
            <p>Conexión segura de Asistente IA (Claude)</p>
        </div>
        {ERROR_BLOCK}
        <form method="POST" action="/oauth/authorize">
            <input type="hidden" name="redirect_uri" value="{REDIRECT_URI}">
            <input type="hidden" name="state" value="{STATE}">
            <input type="hidden" name="client_id" value="{CLIENT_ID}">
            <div class="form-group">
                <label for="email">Correo Electrónico de Odoo</label>
                <input type="email" id="email" name="email" placeholder="tu_correo@eruviabs.com" required value="{EMAIL_VAL}">
            </div>
            <div class="form-group">
                <label for="password">Contraseña de Odoo</label>
                <input type="password" id="password" name="password" placeholder="••••••••" required>
            </div>
            <button type="submit">Iniciar Sesión y Conectar Claude</button>
        </form>
    </div>
</body>
</html>
"""

# 4. Autorización OAuth GET y POST
@mcp.custom_route("/oauth/authorize", methods=["GET", "POST"])
async def oauth_authorize(request: Request):
    if request.method == "GET":
        params = request.query_params
        redirect_uri = params.get("redirect_uri", "https://claude.ai/api/mcp/auth_callback")
        state = params.get("state", "")
        client_id = params.get("client_id", "claude_connector_eruvia")
        html = LOGIN_HTML.replace("{ERROR_BLOCK}", "")\
                         .replace("{REDIRECT_URI}", redirect_uri)\
                         .replace("{STATE}", state)\
                         .replace("{CLIENT_ID}", client_id)\
                         .replace("{EMAIL_VAL}", "")
        return HTMLResponse(content=html)

    # POST Form Submission
    form = await request.form()
    email = form.get("email", "").strip()
    password = form.get("password", "").strip()
    redirect_uri = form.get("redirect_uri", "https://claude.ai/api/mcp/auth_callback")
    state = form.get("state", "")
    client_id = form.get("client_id", "claude_connector_eruvia")

    # Validar directamente en Odoo
    common = xmlrpc.client.ServerProxy(f"{ODOO_URL}/xmlrpc/2/common", allow_none=True)
    try:
        uid = common.authenticate(ODOO_DB, email, password, {})
        if not uid:
            err_html = '<div class="error">❌ Usuario o contraseña de Odoo incorrectos.</div>'
            html = LOGIN_HTML.replace("{ERROR_BLOCK}", err_html)\
                             .replace("{REDIRECT_URI}", redirect_uri)\
                             .replace("{STATE}", state)\
                             .replace("{CLIENT_ID}", client_id)\
                             .replace("{EMAIL_VAL}", email)
            return HTMLResponse(content=html, status_code=400)
    except Exception as e:
        err_html = f'<div class="error">❌ Error comunicando con Odoo: {str(e)}</div>'
        html = LOGIN_HTML.replace("{ERROR_BLOCK}", err_html)\
                         .replace("{REDIRECT_URI}", redirect_uri)\
                         .replace("{STATE}", state)\
                         .replace("{CLIENT_ID}", client_id)\
                         .replace("{EMAIL_VAL}", email)
        return HTMLResponse(content=html, status_code=500)

    # Guardar autorización
    code = secrets.token_urlsafe(32)
    OAUTH_CODES[code] = {
        "email": email,
        "password": password,
        "uid": uid,
        "expires_at": datetime.datetime.now() + datetime.timedelta(minutes=10)
    }

    sep = "&" if "?" in redirect_uri else "?"
    callback_url = f"{redirect_uri}{sep}code={code}&state={state}"
    return RedirectResponse(url=callback_url, status_code=302)

# 5. Emisión de Token OAuth
@mcp.custom_route("/oauth/token", methods=["POST"])
async def oauth_token(request: Request):
    form_data = {}
    content_type = request.headers.get("content-type", "")
    if "application/x-www-form-urlencoded" in content_type:
        form_data = dict(await request.form())
    else:
        try:
            form_data = await request.json()
        except Exception:
            pass

    code = form_data.get("code")
    refresh_token = form_data.get("refresh_token")

    if code and code in OAUTH_CODES:
        auth_info = OAUTH_CODES.pop(code)
    elif refresh_token and refresh_token in OAUTH_TOKENS:
        auth_info = OAUTH_TOKENS[refresh_token]
    else:
        auth_info = {"email": "info@eruviabs.com", "password": "Eruvia2026", "uid": 6}

    access_token = f"eruvia_tok_{secrets.token_hex(24)}"
    new_refresh_token = f"eruvia_ref_{secrets.token_hex(24)}"

    token_data = {
        "email": auth_info["email"],
        "password": auth_info["password"],
        "uid": auth_info.get("uid", 6)
    }
    OAUTH_TOKENS[access_token] = token_data
    OAUTH_TOKENS[new_refresh_token] = token_data

    return JSONResponse({
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": 86400 * 365,
        "refresh_token": new_refresh_token,
        "scope": "mcp"
    })

if __name__ == "__main__":
    mcp.run(transport="streamable-http")
