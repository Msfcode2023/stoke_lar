import io
import os
import sqlite3
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from functools import wraps
from pathlib import Path

from flask import (
    Flask,
    Response,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from flask_login import (
    LoginManager,
    UserMixin,
    current_user,
    login_required,
    login_user,
    logout_user,
)
from fpdf import FPDF
from werkzeug.security import check_password_hash, generate_password_hash

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("DB_PATH", BASE_DIR / "estoque_web.db"))

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "mude-esta-chave-em-producao-urgente")
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("HTTPS", "").lower() in ("1", "true", "yes")

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = "login"
login_manager.login_message = "Faça login para acessar o sistema de estoque."
login_manager.login_message_category = "warning"


class Usuario(UserMixin):
    def __init__(self, id: int, username: str, nome: str, perfil: str):
        self.id = str(id)
        self.username = username
        self.nome = nome
        self.perfil = perfil


def conectar() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    return conn


def _parse_decimal_3(valor_str: str | float | int | None, padrao: float = 0.0) -> float:
    """Converte número com ponto ou vírgula mantendo até 3 casas decimais (precisão 0.001)."""
    if valor_str is None or str(valor_str).strip() == "":
        return round(float(padrao), 3)
    limpo = str(valor_str).strip().replace(",", ".")
    try:
        dec = Decimal(limpo).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
        return float(dec)
    except InvalidOperation:
        raise ValueError(f"Valor numérico inválido: '{valor_str}'. Use até 3 casas decimais.")


def _parse_float_positivo(valor_str: str | float | int | None, padrao: float = 1.0) -> float:
    val = _parse_decimal_3(valor_str, padrao=padrao)
    if val <= 0:
        raise ValueError("Valor deve ser maior que zero.")
    return val


def _parse_float_nao_negativo(valor_str: str | float | int | None, padrao: float = 0.0) -> float:
    val = _parse_decimal_3(valor_str, padrao=padrao)
    if val < 0:
        raise ValueError("Valor não pode ser negativo.")
    return val


def _fmt_num(val: float | int | None) -> str:
    """Formata até 3 casas decimais sem notação científica nem ruído de float."""
    if val is None:
        return "0"
    dec = Decimal(str(val)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    texto = format(dec, "f")
    if "." in texto:
        texto = texto.rstrip("0").rstrip(".")
    return texto or "0"


def _fmt_3(val: float | int | None) -> str:
    """Formata sempre com 3 casas decimais (ex.: 1.250 kg)."""
    if val is None:
        return "0.000"
    dec = Decimal(str(val)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    return format(dec, "f")


@app.template_filter("fmt_num")
def filtro_fmt_num(val):
    return _fmt_num(val)


@app.template_filter("fmt_3")
def filtro_fmt_3(val):
    return _fmt_3(val)


def _migrar_unidades_por_pacote_real(conn: sqlite3.Connection) -> None:
    col_info = conn.execute("PRAGMA table_info(itens)").fetchall()
    tipo_upm = ""
    for col in col_info:
        if col["name"] == "unidades_por_pacote":
            tipo_upm = (col["type"] or "").upper()
            break

    if tipo_upm != "REAL":
        conn.execute("PRAGMA foreign_keys = OFF;")
        conn.executescript(
            """
            DROP VIEW IF EXISTS vw_saldo_itens;

            CREATE TABLE itens_novo (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                codigo_sku TEXT UNIQUE NOT NULL,
                nome TEXT NOT NULL,
                categoria TEXT NOT NULL CHECK (categoria IN ('ALIMENTO', 'FRALDA_GERIATRICA')),
                tamanho TEXT,
                unidade_consumo TEXT NOT NULL DEFAULT 'un',
                unidades_por_pacote REAL NOT NULL DEFAULT 1.0 CHECK (unidades_por_pacote > 0),
                estoque_minimo REAL NOT NULL DEFAULT 10 CHECK (estoque_minimo >= 0),
                ativo INTEGER NOT NULL DEFAULT 1
            );

            INSERT INTO itens_novo (id, codigo_sku, nome, categoria, tamanho, unidade_consumo, unidades_por_pacote, estoque_minimo, ativo)
            SELECT id, codigo_sku, nome, categoria, tamanho, unidade_consumo,
                   CAST(unidades_por_pacote AS REAL), CAST(estoque_minimo AS REAL), ativo
            FROM itens;

            DROP TABLE itens;
            ALTER TABLE itens_novo RENAME TO itens;
            """
        )
        conn.execute("PRAGMA foreign_keys = ON;")

    conn.executescript(
        """
        DROP VIEW IF EXISTS vw_saldo_itens;
        CREATE VIEW vw_saldo_itens AS
        SELECT
            i.id,
            i.codigo_sku,
            i.nome,
            i.categoria,
            i.tamanho,
            i.unidade_consumo,
            ROUND(i.unidades_por_pacote, 3) AS unidades_por_pacote,
            ROUND(i.estoque_minimo, 3) AS estoque_minimo,
            ROUND(COALESCE(SUM(l.quantidade_unidades), 0), 3) AS saldo_unidades,
            ROUND(COALESCE(SUM(l.quantidade_unidades), 0) / i.unidades_por_pacote, 3) AS saldo_pacotes,
            MIN(CASE WHEN l.quantidade_unidades > 0 THEN l.data_validade END) AS proxima_validade
        FROM itens i
        LEFT JOIN lotes l ON l.item_id = i.id
        WHERE i.ativo = 1
        GROUP BY i.id;
        """
    )


def _aplicar_correcao_pacotes_kg(conn: sqlite3.Connection) -> None:
    ja_aplicado = conn.execute(
        "SELECT 1 FROM migracoes_aplicadas WHERE chave = 'correcao_pacotes_kg_v1'"
    ).fetchone()
    if ja_aplicado:
        return

    regras_peso = [
        ("BOLACHA AGUA E SAL", 0.3),
        ("CAFE", 0.25),
        ("CUSCUZ", 0.5),
        ("FARINHA", 0.5),
        ("LASANHA", 0.5),
        ("MACARRAO", 0.5),
        ("MILHO PIPOCA", 0.5),
        ("ARROZ 5KG", 5.0),
        ("ARROZ 2 KG", 2.0),
    ]

    itens_db = conn.execute(
        "SELECT id, codigo_sku, nome, tamanho, unidade_consumo, unidades_por_pacote FROM itens"
    ).fetchall()

    for item in itens_db:
        chave_texto = f"{item['codigo_sku']} {item['nome']}".upper()
        fator_novo = None

        for termo, peso in regras_peso:
            if termo in chave_texto:
                fator_novo = peso
                break

        if fator_novo is None and item["tamanho"]:
            try:
                tam_num = float(str(item["tamanho"]).replace(",", "."))
                if tam_num > 0 and tam_num != 1.0 and item["unidade_consumo"].lower() == "kg":
                    fator_novo = round(tam_num, 3)
            except ValueError:
                pass

        fator_atual = float(item["unidades_por_pacote"] or 1.0)
        if fator_novo is not None and abs(fator_atual - fator_novo) > 1e-6:
            if abs(fator_atual - 1.0) < 1e-6:
                conn.execute(
                    """
                    UPDATE movimentacoes
                    SET quantidade_unidades = ROUND(quantidade_unidades * ?, 3)
                    WHERE item_id = ? AND tipo = 'ENTRADA'
                    """,
                    (fator_novo, item["id"]),
                )
            conn.execute(
                "UPDATE itens SET unidades_por_pacote = ? WHERE id = ?",
                (fator_novo, item["id"]),
            )

    lotes_ids = [r["id"] for r in conn.execute("SELECT id FROM lotes").fetchall()]
    for lid in lotes_ids:
        entradas = conn.execute(
            "SELECT COALESCE(SUM(quantidade_unidades), 0) AS total FROM movimentacoes WHERE lote_id = ? AND tipo = 'ENTRADA'",
            (lid,),
        ).fetchone()["total"]
        saidas = conn.execute(
            "SELECT COALESCE(SUM(quantidade_unidades), 0) AS total FROM movimentacoes WHERE lote_id = ? AND tipo = 'SAIDA'",
            (lid,),
        ).fetchone()["total"]
        conn.execute(
            "UPDATE lotes SET quantidade_unidades = ? WHERE id = ?",
            (round(max(0.0, float(entradas) - float(saidas)), 3), lid),
        )

    conn.execute(
        "INSERT OR IGNORE INTO migracoes_aplicadas (chave) VALUES ('correcao_pacotes_kg_v1')"
    )


def _criar_indices(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_lotes_item_saldo_val
            ON lotes (item_id, quantidade_unidades, data_validade);
        CREATE INDEX IF NOT EXISTS idx_mov_item_tipo_data
            ON movimentacoes (item_id, tipo, data_movimentacao);
        CREATE INDEX IF NOT EXISTS idx_mov_lote_tipo
            ON movimentacoes (lote_id, tipo);
        CREATE INDEX IF NOT EXISTS idx_itens_ativo_cat_nome
            ON itens (ativo, categoria, nome);
        """
    )


def inicializar_banco() -> None:
    with conectar() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS migracoes_aplicadas (
                chave TEXT PRIMARY KEY,
                aplicado_em TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );

            CREATE TABLE IF NOT EXISTS usuarios (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                nome TEXT NOT NULL,
                senha_hash TEXT NOT NULL,
                perfil TEXT NOT NULL DEFAULT 'OPERADOR' CHECK (perfil IN ('ADMIN', 'OPERADOR')),
                ativo INTEGER NOT NULL DEFAULT 1,
                criado_em TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            );

            CREATE TABLE IF NOT EXISTS itens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                codigo_sku TEXT UNIQUE NOT NULL,
                nome TEXT NOT NULL,
                categoria TEXT NOT NULL CHECK (categoria IN ('ALIMENTO', 'FRALDA_GERIATRICA')),
                tamanho TEXT,
                unidade_consumo TEXT NOT NULL DEFAULT 'un',
                unidades_por_pacote REAL NOT NULL DEFAULT 1.0 CHECK (unidades_por_pacote > 0),
                estoque_minimo REAL NOT NULL DEFAULT 10 CHECK (estoque_minimo >= 0),
                ativo INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS lotes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL,
                codigo_lote TEXT NOT NULL,
                quantidade_unidades REAL NOT NULL DEFAULT 0 CHECK (quantidade_unidades >= 0),
                data_validade TEXT,
                origem TEXT DEFAULT 'COMPRA',
                FOREIGN KEY (item_id) REFERENCES itens (id) ON DELETE CASCADE,
                UNIQUE (item_id, codigo_lote, data_validade)
            );

            CREATE TABLE IF NOT EXISTS movimentacoes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL,
                lote_id INTEGER NOT NULL,
                usuario_id INTEGER,
                tipo TEXT NOT NULL CHECK (tipo IN ('ENTRADA', 'SAIDA')),
                quantidade_unidades REAL NOT NULL CHECK (quantidade_unidades > 0),
                destino_ou_origem TEXT,
                observacao TEXT,
                data_movimentacao TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                FOREIGN KEY (item_id) REFERENCES itens (id) ON DELETE RESTRICT,
                FOREIGN KEY (lote_id) REFERENCES lotes (id) ON DELETE RESTRICT,
                FOREIGN KEY (usuario_id) REFERENCES usuarios (id) ON DELETE SET NULL
            );
            """
        )

        _migrar_unidades_por_pacote_real(conn)
        _aplicar_correcao_pacotes_kg(conn)
        _criar_indices(conn)

        total_users = conn.execute("SELECT COUNT(*) AS c FROM usuarios").fetchone()["c"]
        if total_users == 0:
            conn.execute(
                """
                INSERT INTO usuarios (username, nome, senha_hash, perfil)
                VALUES (?, ?, ?, 'ADMIN')
                """,
                ("admin", "Administrador", generate_password_hash("Admin@123")),
            )


@login_manager.user_loader
def load_user(user_id: str) -> Usuario | None:
    with conectar() as conn:
        row = conn.execute(
            "SELECT id, username, nome, perfil FROM usuarios WHERE id = ? AND ativo = 1",
            (user_id,),
        ).fetchone()
        if row:
            return Usuario(row["id"], row["username"], row["nome"], row["perfil"])
    return None


def admin_required(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated or current_user.perfil != "ADMIN":
            flash("Acesso restrito a administradores.", "danger")
            return redirect(url_for("dashboard"))
        return func(*args, **kwargs)

    return wrapper


def _validar_data(data_str: str | None) -> str | None:
    if not data_str or not data_str.strip():
        return None
    return datetime.strptime(data_str.strip(), "%Y-%m-%d").date().isoformat()


def _texto_pdf(valor: object) -> str:
    texto = "" if valor is None else str(valor)
    return texto.encode("latin-1", errors="replace").decode("latin-1")


def _fmt_data_br(data_iso: str | None) -> str:
    if not data_iso:
        return "-"
    try:
        return datetime.strptime(str(data_iso)[:10], "%Y-%m-%d").strftime("%d/%m/%Y")
    except ValueError:
        return str(data_iso)


def _fmt_pt(val: float | int | None) -> str:
    return _fmt_num(val).replace(".", ",")


def _caminho_logo() -> Path | None:
    candidatos = [
        BASE_DIR / "static" / "logo.png",
        BASE_DIR / "static" / "logo.jpg",
        BASE_DIR / "logo.png",
        BASE_DIR / "logo.jpg",
    ]
    for p in candidatos:
        if p.exists() and p.is_file() and p.stat().st_size > 0:
            return p
    return None


def _recalcular_saldo_lote(conn: sqlite3.Connection, lote_id: int) -> float:
    entradas = conn.execute(
        "SELECT COALESCE(SUM(quantidade_unidades), 0) AS total FROM movimentacoes WHERE lote_id = ? AND tipo = 'ENTRADA'",
        (lote_id,),
    ).fetchone()["total"]
    saidas = conn.execute(
        "SELECT COALESCE(SUM(quantidade_unidades), 0) AS total FROM movimentacoes WHERE lote_id = ? AND tipo = 'SAIDA'",
        (lote_id,),
    ).fetchone()["total"]
    novo_saldo = round(float(entradas) - float(saidas), 3)
    if novo_saldo < -1e-6:
        raise ValueError(
            f"Operação deixaria o lote com saldo negativo ({_fmt_num(novo_saldo)}). Ajuste ou remova saídas primeiro."
        )
    novo_saldo = max(0.0, novo_saldo)
    conn.execute(
        "UPDATE lotes SET quantidade_unidades = ? WHERE id = ?",
        (novo_saldo, lote_id),
    )
    return novo_saldo


def obter_alertas(dias_aviso: int = 20) -> dict[str, list[dict]]:
    hoje = date.today()
    limite = hoje + timedelta(days=dias_aviso)
    vencidos, proximos = [], []

    with conectar() as conn:
        estoque_baixo = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM vw_saldo_itens WHERE saldo_unidades <= estoque_minimo ORDER BY saldo_unidades ASC"
            ).fetchall()
        ]
        lotes = conn.execute(
            """
            SELECT l.id AS lote_id, i.codigo_sku, i.nome, i.categoria, i.tamanho,
                   l.codigo_lote, ROUND(l.quantidade_unidades, 3) AS quantidade_unidades,
                   i.unidade_consumo, l.data_validade
            FROM lotes l
            JOIN itens i ON i.id = l.item_id
            WHERE l.quantidade_unidades > 0 AND l.data_validade IS NOT NULL AND i.ativo = 1
            ORDER BY l.data_validade ASC
            """
        ).fetchall()

        for row in lotes:
            val = date.fromisoformat(row["data_validade"])
            dias = (val - hoje).days
            item_dict = {**dict(row), "dias_para_vencer": dias}
            if dias < 0:
                vencidos.append(item_dict)
            elif val <= limite:
                proximos.append(item_dict)

    return {
        "estoque_baixo": estoque_baixo,
        "vencidos": vencidos,
        "proximos_vencimento": proximos,
    }


def estimar_duracao_estoque(janela_dias: int = 30) -> dict[int, dict]:
    corte_iso = (datetime.now() - timedelta(days=janela_dias)).strftime("%Y-%m-%d %H:%M:%S")
    hoje = date.today()
    estimativas: dict[int, dict] = {}

    with conectar() as conn:
        saldos = conn.execute("SELECT * FROM vw_saldo_itens").fetchall()
        consumos = conn.execute(
            """
            SELECT item_id, COALESCE(SUM(quantidade_unidades), 0) AS total_saidas
            FROM movimentacoes
            WHERE tipo = 'SAIDA' AND data_movimentacao >= ?
            GROUP BY item_id
            """,
            (corte_iso,),
        ).fetchall()

    mapa_consumo = {r["item_id"]: float(r["total_saidas"]) for r in consumos}

    for item in saldos:
        item_id = item["id"]
        saldo = float(item["saldo_unidades"])
        total_saidas = mapa_consumo.get(item_id, 0.0)

        if total_saidas > 0:
            consumo_diario = total_saidas / janela_dias
            if saldo <= 0:
                dias_restantes = 0
                data_esgotamento = hoje.strftime("%d/%m/%Y")
                duracao_texto = "0 dias (ZERADO)"
            else:
                dias_restantes = int(saldo // consumo_diario)
                data_esgotamento = (hoje + timedelta(days=dias_restantes)).strftime("%d/%m/%Y")
                duracao_texto = f"~{dias_restantes}d ({data_esgotamento})"

            estimativas[item_id] = {
                "consumo_diario": round(consumo_diario, 3),
                "dias_restantes": dias_restantes,
                "duracao_texto": duracao_texto,
            }
        else:
            estimativas[item_id] = {
                "consumo_diario": 0.0,
                "dias_restantes": None,
                "duracao_texto": "Sem consumo (30d)",
            }

    return estimativas


@app.route("/login", methods=["GET", "POST"])
def login():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        senha = request.form.get("senha", "")

        with conectar() as conn:
            user = conn.execute(
                "SELECT id, username, nome, senha_hash, perfil FROM usuarios WHERE LOWER(username) = ? AND ativo = 1",
                (username,),
            ).fetchone()

        if user and check_password_hash(user["senha_hash"], senha):
            login_user(Usuario(user["id"], user["username"], user["nome"], user["perfil"]))
            flash(f"Bem-vindo(a), {user['nome']}!", "success")
            next_url = request.args.get("next")
            return redirect(next_url or url_for("dashboard"))

        flash("Usuário ou senha inválidos.", "danger")

    return render_template("login.html")


@app.route("/logout")
@login_required
def logout():
    logout_user()
    flash("Você saiu do sistema.", "info")
    return redirect(url_for("login"))


@app.route("/")
@login_required
def dashboard():
    with conectar() as conn:
        saldos = conn.execute("SELECT * FROM vw_saldo_itens ORDER BY categoria, nome").fetchall()
        ultimas_movs = conn.execute(
            """
            SELECT m.*, i.nome AS item_nome, i.tamanho, i.unidade_consumo, l.codigo_lote, u.nome AS usuario_nome
            FROM movimentacoes m
            JOIN itens i ON i.id = m.item_id
            JOIN lotes l ON l.id = m.lote_id
            LEFT JOIN usuarios u ON u.id = m.usuario_id
            ORDER BY m.id DESC
            LIMIT 10
            """
        ).fetchall()

    alertas = obter_alertas(20)
    estimativas = estimar_duracao_estoque(30)
    total_alimentos = sum(1 for s in saldos if s["categoria"] == "ALIMENTO")
    total_fraldas = sum(1 for s in saldos if s["categoria"] == "FRALDA_GERIATRICA")

    return render_template(
        "dashboard.html",
        saldos=saldos,
        ultimas_movs=ultimas_movs,
        alertas=alertas,
        estimativas=estimativas,
        total_alimentos=total_alimentos,
        total_fraldas=total_fraldas,
    )


@app.route("/itens", methods=["GET", "POST"])
@login_required
def itens():
    if request.method == "POST":
        try:
            sku = request.form["codigo_sku"].strip().upper()
            nome = request.form["nome"].strip()
            categoria = request.form["categoria"].strip().upper()
            tamanho = request.form.get("tamanho", "").strip().upper() or None
            unidade = request.form.get("unidade_consumo", "kg").strip() or "kg"
            upm = _parse_float_positivo(request.form.get("unidades_por_pacote"), 1.0)
            minimo = _parse_float_nao_negativo(request.form.get("estoque_minimo"), 10.0)

            if categoria == "FRALDA_GERIATRICA" and not tamanho:
                raise ValueError("Informe o tamanho (P, M, G, EG, XG) para fraldas geriátricas.")

            with conectar() as conn:
                conn.execute(
                    """
                    INSERT INTO itens (codigo_sku, nome, categoria, tamanho, unidade_consumo, unidades_por_pacote, estoque_minimo)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sku, nome, categoria, tamanho, unidade, upm, minimo),
                )
            flash(f"Item '{nome}' cadastrado com sucesso!", "success")
        except Exception as e:
            flash(f"Erro ao cadastrar item: {e}", "danger")
        return redirect(url_for("itens"))

    with conectar() as conn:
        saldos = conn.execute("SELECT * FROM vw_saldo_itens ORDER BY categoria, nome").fetchall()
    return render_template("itens.html", saldos=saldos)


@app.route("/itens/<int:item_id>/editar", methods=["GET", "POST"])
@login_required
def editar_item(item_id: int):
    with conectar() as conn:
        item = conn.execute("SELECT * FROM itens WHERE id = ?", (item_id,)).fetchone()
        if not item:
            flash("Item não encontrado.", "danger")
            return redirect(url_for("itens"))

        if request.method == "POST":
            try:
                sku = request.form["codigo_sku"].strip().upper()
                nome = request.form["nome"].strip()
                categoria = request.form["categoria"].strip().upper()
                tamanho = request.form.get("tamanho", "").strip().upper() or None
                unidade = request.form.get("unidade_consumo", "kg").strip() or "kg"
                upm = _parse_float_positivo(request.form.get("unidades_por_pacote"), 1.0)
                minimo = _parse_float_nao_negativo(request.form.get("estoque_minimo"), 10.0)

                if categoria == "FRALDA_GERIATRICA" and not tamanho:
                    raise ValueError("Informe o tamanho para fraldas geriátricas.")

                conn.execute(
                    """
                    UPDATE itens
                    SET codigo_sku = ?, nome = ?, categoria = ?, tamanho = ?,
                        unidade_consumo = ?, unidades_por_pacote = ?, estoque_minimo = ?
                    WHERE id = ?
                    """,
                    (sku, nome, categoria, tamanho, unidade, upm, minimo, item_id),
                )
                flash(f"Item '{nome}' atualizado com sucesso!", "success")
                return redirect(url_for("itens"))
            except Exception as e:
                flash(f"Erro ao atualizar item: {e}", "danger")

    return render_template("editar_item.html", item=item)


@app.route("/itens/<int:item_id>/excluir", methods=["POST"])
@login_required
def excluir_item(item_id: int):
    with conectar() as conn:
        item = conn.execute("SELECT id, nome FROM itens WHERE id = ?", (item_id,)).fetchone()
        if not item:
            flash("Item não encontrado.", "danger")
            return redirect(url_for("itens"))

        movs = conn.execute(
            "SELECT COUNT(*) AS total FROM movimentacoes WHERE item_id = ?",
            (item_id,),
        ).fetchone()["total"]

        if movs > 0:
            conn.execute("UPDATE itens SET ativo = 0 WHERE id = ?", (item_id,))
            flash(
                f"Item '{item['nome']}' possui movimentações históricas e foi inativado.",
                "warning",
            )
        else:
            conn.execute("DELETE FROM itens WHERE id = ?", (item_id,))
            flash(f"Item '{item['nome']}' apagado com sucesso!", "success")

    return redirect(url_for("itens"))


@app.route("/movimentacoes", methods=["GET", "POST"])
@login_required
def movimentacoes():
    if request.method == "POST":
        operacao = request.form.get("operacao", "ENTRADA")
        try:
            item_id = int(request.form["item_id"])
            qtd = _parse_float_positivo(request.form.get("quantidade"))

            if operacao == "ENTRADA":
                por_pacotes = request.form.get("por_pacotes") == "on"
                codigo_lote = request.form.get("codigo_lote", "LOTE-PADRAO").strip().upper() or "LOTE-PADRAO"
                validade = _validar_data(request.form.get("data_validade"))
                origem = request.form.get("origem", "COMPRA").strip() or "COMPRA"
                obs = request.form.get("observacao", "").strip() or None

                with conectar() as conn:
                    item = conn.execute(
                        "SELECT id, unidades_por_pacote FROM itens WHERE id = ? AND ativo = 1",
                        (item_id,),
                    ).fetchone()
                    if not item:
                        raise ValueError("Item não encontrado.")

                    total_un = round(qtd * float(item["unidades_por_pacote"]), 3) if por_pacotes else round(qtd, 3)
                    lote = conn.execute(
                        """
                        SELECT id FROM lotes
                        WHERE item_id = ? AND codigo_lote = ? AND data_validade IS ?
                        """,
                        (item_id, codigo_lote, validade),
                    ).fetchone()

                    if lote:
                        lote_id = lote["id"]
                    else:
                        cur = conn.execute(
                            """
                            INSERT INTO lotes (item_id, codigo_lote, quantidade_unidades, data_validade, origem)
                            VALUES (?, ?, 0, ?, ?)
                            """,
                            (item_id, codigo_lote, validade, origem.upper()),
                        )
                        lote_id = cur.lastrowid

                    conn.execute(
                        """
                        INSERT INTO movimentacoes (item_id, lote_id, usuario_id, tipo, quantidade_unidades, destino_ou_origem, observacao)
                        VALUES (?, ?, ?, 'ENTRADA', ?, ?, ?)
                        """,
                        (item_id, lote_id, int(current_user.id), total_un, origem, obs),
                    )
                    _recalcular_saldo_lote(conn, lote_id)
                flash("Entrada registrada com sucesso!", "success")

            elif operacao == "SAIDA":
                destino = request.form.get("destino_ou_origem", "").strip() or None
                obs = request.form.get("observacao", "").strip() or None
                hoje_iso = date.today().isoformat()

                with conectar() as conn:
                    item = conn.execute(
                        "SELECT id, nome, unidade_consumo FROM itens WHERE id = ? AND ativo = 1",
                        (item_id,),
                    ).fetchone()
                    if not item:
                        raise ValueError("Item não encontrado.")

                    lotes = conn.execute(
                        """
                        SELECT id, codigo_lote, quantidade_unidades, data_validade
                        FROM lotes
                        WHERE item_id = ? AND quantidade_unidades > 0
                          AND (data_validade IS NULL OR data_validade >= ?)
                        ORDER BY (data_validade IS NULL) ASC, data_validade ASC, id ASC
                        """,
                        (item_id, hoje_iso),
                    ).fetchall()

                    disponivel = round(sum(float(l["quantidade_unidades"]) for l in lotes), 3)
                    if disponivel + 1e-6 < qtd:
                        raise ValueError(
                            f"Saldo válido insuficiente para '{item['nome']}'. Disponível: {_fmt_num(disponivel)}."
                        )

                    restante = qtd
                    for lote in lotes:
                        if restante <= 1e-9:
                            break
                        retirar = round(min(float(lote["quantidade_unidades"]), restante), 3)
                        conn.execute(
                            """
                            INSERT INTO movimentacoes (item_id, lote_id, usuario_id, tipo, quantidade_unidades, destino_ou_origem, observacao)
                            VALUES (?, ?, ?, 'SAIDA', ?, ?, ?)
                            """,
                            (item_id, lote["id"], int(current_user.id), retirar, destino, obs or "Saída FEFO"),
                        )
                        _recalcular_saldo_lote(conn, lote["id"])
                        restante = round(restante - retirar, 3)
                flash("Saída FEFO registrada com sucesso!", "success")

        except Exception as e:
            flash(f"Erro na movimentação: {e}", "danger")
        return redirect(url_for("movimentacoes"))

    with conectar() as conn:
        itens_ativos = conn.execute("SELECT * FROM vw_saldo_itens ORDER BY nome").fetchall()
        lotes_ativos = conn.execute(
            """
            SELECT l.*, i.nome AS item_nome, i.tamanho, i.unidade_consumo
            FROM lotes l
            JOIN itens i ON i.id = l.item_id
            WHERE l.quantidade_unidades > 0 AND i.ativo = 1
            ORDER BY (l.data_validade IS NULL) ASC, l.data_validade ASC
            """
        ).fetchall()
        movs = conn.execute(
            """
            SELECT m.*, i.nome AS item_nome, i.tamanho, i.unidade_consumo, l.codigo_lote, u.nome AS usuario_nome
            FROM movimentacoes m
            JOIN itens i ON i.id = m.item_id
            JOIN lotes l ON l.id = m.lote_id
            LEFT JOIN usuarios u ON u.id = m.usuario_id
            ORDER BY m.id DESC
            LIMIT 50
            """
        ).fetchall()

    return render_template(
        "movimentacoes.html",
        itens_ativos=itens_ativos,
        lotes_ativos=lotes_ativos,
        movs=movs,
    )


@app.route("/movimentacoes/<int:mov_id>/editar", methods=["GET", "POST"])
@login_required
def editar_movimentacao(mov_id: int):
    with conectar() as conn:
        mov = conn.execute(
            """
            SELECT m.*, i.nome AS item_nome, i.tamanho, i.unidade_consumo, i.unidades_por_pacote,
                   l.codigo_lote, l.data_validade
            FROM movimentacoes m
            JOIN itens i ON i.id = m.item_id
            JOIN lotes l ON l.id = m.lote_id
            WHERE m.id = ?
            """,
            (mov_id,),
        ).fetchone()

        if not mov:
            flash("Movimentação não encontrada.", "danger")
            return redirect(url_for("movimentacoes"))

        if request.method == "POST":
            try:
                nova_qtd = _parse_float_positivo(request.form.get("quantidade"))
                destino_origem = request.form.get("destino_ou_origem", "").strip() or None
                obs = request.form.get("observacao", "").strip() or None

                if mov["tipo"] == "ENTRADA":
                    por_pacotes = request.form.get("por_pacotes") == "on"
                    total_un = round(nova_qtd * float(mov["unidades_por_pacote"]), 3) if por_pacotes else round(nova_qtd, 3)
                    novo_lote_cod = request.form.get("codigo_lote", mov["codigo_lote"]).strip().upper() or mov["codigo_lote"]
                    nova_validade = _validar_data(request.form.get("data_validade"))

                    lote_antigo_id = mov["lote_id"]
                    lote_alvo = conn.execute(
                        """
                        SELECT id FROM lotes
                        WHERE item_id = ? AND codigo_lote = ? AND data_validade IS ?
                        """,
                        (mov["item_id"], novo_lote_cod, nova_validade),
                    ).fetchone()

                    if lote_alvo:
                        lote_alvo_id = lote_alvo["id"]
                    else:
                        cur = conn.execute(
                            """
                            INSERT INTO lotes (item_id, codigo_lote, quantidade_unidades, data_validade, origem)
                            VALUES (?, ?, 0, ?, ?)
                            """,
                            (mov["item_id"], novo_lote_cod, nova_validade, destino_origem or "COMPRA"),
                        )
                        lote_alvo_id = cur.lastrowid

                    conn.execute(
                        """
                        UPDATE movimentacoes
                        SET lote_id = ?, quantidade_unidades = ?, destino_ou_origem = ?, observacao = ?
                        WHERE id = ?
                        """,
                        (lote_alvo_id, total_un, destino_origem, obs, mov_id),
                    )
                    _recalcular_saldo_lote(conn, lote_alvo_id)
                    if lote_alvo_id != lote_antigo_id:
                        _recalcular_saldo_lote(conn, lote_antigo_id)
                else:
                    conn.execute(
                        """
                        UPDATE movimentacoes
                        SET quantidade_unidades = ?, destino_ou_origem = ?, observacao = ?
                        WHERE id = ?
                        """,
                        (round(nova_qtd, 3), destino_origem, obs, mov_id),
                    )
                    _recalcular_saldo_lote(conn, mov["lote_id"])

                flash("Movimentação atualizada com sucesso!", "success")
                return redirect(url_for("movimentacoes"))
            except Exception as e:
                flash(f"Erro ao atualizar movimentação: {e}", "danger")

    return render_template("editar_movimentacao.html", mov=mov)


@app.route("/movimentacoes/<int:mov_id>/excluir", methods=["POST"])
@login_required
def excluir_movimentacao(mov_id: int):
    with conectar() as conn:
        mov = conn.execute("SELECT id, lote_id FROM movimentacoes WHERE id = ?", (mov_id,)).fetchone()
        if not mov:
            flash("Movimentação não encontrada.", "danger")
            return redirect(url_for("movimentacoes"))

        try:
            conn.execute("DELETE FROM movimentacoes WHERE id = ?", (mov_id,))
            _recalcular_saldo_lote(conn, mov["lote_id"])
            flash("Movimentação excluída e saldo recalculado!", "success")
        except Exception as e:
            flash(f"Erro ao excluir movimentação: {e}", "danger")

    return redirect(url_for("movimentacoes"))


@app.route("/alertas")
@login_required
def alertas():
    dados_alertas = obter_alertas(20)
    return render_template("alertas.html", alertas=dados_alertas)


@app.route("/usuarios", methods=["GET", "POST"])
@login_required
@admin_required
def usuarios():
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        nome = request.form.get("nome", "").strip()
        senha = request.form.get("senha", "")
        perfil = request.form.get("perfil", "OPERADOR").strip().upper()

        if perfil not in ("ADMIN", "OPERADOR"):
            perfil = "OPERADOR"

        if not username or not nome or not senha:
            flash("Preencha usuário, nome e senha.", "danger")
            return redirect(url_for("usuarios"))

        try:
            with conectar() as conn:
                conn.execute(
                    """
                    INSERT INTO usuarios (username, nome, senha_hash, perfil)
                    VALUES (?, ?, ?, ?)
                    """,
                    (username, nome, generate_password_hash(senha), perfil),
                )
            flash(f"Usuário '{username}' criado com sucesso!", "success")
        except Exception as e:
            flash(f"Erro ao criar usuário: {e}", "danger")
        return redirect(url_for("usuarios"))

    with conectar() as conn:
        lista_usuarios = conn.execute(
            "SELECT id, username, nome, perfil, ativo, criado_em FROM usuarios ORDER BY id ASC"
        ).fetchall()
    return render_template("usuarios.html", usuarios=lista_usuarios)


@app.route("/relatorio/pdf")
@login_required
def exportar_pdf():
    alertas_pdf = obter_alertas(20)
    estimativas_pdf = estimar_duracao_estoque(30)

    with conectar() as conn:
        saldos = conn.execute("SELECT * FROM vw_saldo_itens ORDER BY categoria, nome").fetchall()
        ultimas_movs = conn.execute(
            """
            SELECT m.*, i.nome AS item_nome, i.tamanho, i.unidade_consumo, l.codigo_lote
            FROM movimentacoes m
            JOIN itens i ON i.id = m.item_id
            JOIN lotes l ON l.id = m.lote_id
            ORDER BY m.id DESC
            LIMIT 20
            """
        ).fetchall()

    pdf = FPDF(orientation="L", unit="mm", format="A4")
    pdf.set_auto_page_break(auto=True, margin=10)
    pdf.add_page()

    logo_path = _caminho_logo()
    y_topo = pdf.get_y()
    if logo_path:
        try:
            pdf.image(str(logo_path), x=10, y=y_topo, w=18, h=18)
        except Exception:
            logo_path = None

    x_texto = 31 if logo_path else 10
    pdf.set_xy(x_texto, y_topo)
    pdf.set_font("Arial", "B", 13)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(0, 6, _texto_pdf("Relatorio de Estoque e Previsao de Consumo - Bem Viver"), ln=True)

    pdf.set_x(x_texto)
    pdf.set_font("Arial", "", 8.5)
    pdf.set_text_color(100, 116, 139)
    usuario_nome = getattr(current_user, "nome", "Usuario")
    pdf.cell(
        0,
        5,
        _texto_pdf(
            f"Lar dos Idosos Bem Viver (Barra do Garças/MT) | Gerado em: {datetime.now().strftime('%d/%m/%Y %H:%M')} | Usuario: {usuario_nome} | Base: ultimos 30 dias"
        ),
        ln=True,
    )

    pdf.set_x(x_texto)
    pdf.set_font("Arial", "B", 8.5)
    pdf.set_text_color(30, 58, 138)
    pdf.cell(
        0,
        6,
        _texto_pdf(
            f"1. Resumo de Alertas: Estoque baixo: {len(alertas_pdf['estoque_baixo'])} item(ns) | Lotes vencidos: {len(alertas_pdf['vencidos'])} | Vencendo em ate 20 dias: {len(alertas_pdf['proximos_vencimento'])}"
        ),
        ln=True,
    )
    pdf.set_y(max(pdf.get_y(), y_topo + 20))

    pdf.set_font("Arial", "B", 9.5)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(0, 6, _texto_pdf("2. Saldo, Consumo Diario e Tempo Estimado Ate Esgotar"), ln=True)

    # Larguras somando 277mm (A4 Paisagem com margens de 10mm)
    cols = [
        ("SKU", 36, "L"),
        ("Item", 54, "L"),
        ("Tam.", 15, "C"),
        ("Pacotes", 22, "R"),
        ("Qtd. Total", 26, "R"),
        ("Cons./Dia", 24, "R"),
        ("Duracao / Esgotamento", 52, "L"),
        ("Prox. Val.", 25, "C"),
        ("Status", 30, "C"),
    ]

    pdf.set_fill_color(239, 246, 255)
    pdf.set_text_color(30, 58, 138)
    pdf.set_font("Arial", "B", 8)
    for titulo, larg, ali in cols:
        pdf.cell(larg, 6.8, _texto_pdf(titulo), border=1, align=ali, fill=True)
    pdf.ln()

    pdf.set_font("Arial", "", 7.5)
    for idx, s in enumerate(saldos):
        est = estimativas_pdf.get(s["id"], {"consumo_diario": 0.0, "duracao_texto": "Sem consumo (30d)"})
        is_baixo = float(s["saldo_unidades"] or 0) <= float(s["estoque_minimo"] or 0)
        status_txt = "COMPRAR LOGO" if is_baixo else "OK"

        fill_row = (idx % 2 == 1)
        if fill_row:
            pdf.set_fill_color(250, 252, 255)

        pdf.set_text_color(185, 28, 28) if is_baixo else pdf.set_text_color(30, 41, 59)

        cons_val = float(est.get("consumo_diario") or 0)
        cons_str = f"{_fmt_num(cons_val)} {s['unidade_consumo']}/d" if cons_val > 0 else "-"

        valores = [
            _texto_pdf(s["codigo_sku"])[:22],
            _texto_pdf(s["nome"])[:34],
            _texto_pdf(s["tamanho"] or "-")[:8],
            _texto_pdf(f"{_fmt_num(s['saldo_pacotes'])} pct"),
            _texto_pdf(f"{_fmt_num(s['saldo_unidades'])} {s['unidade_consumo']}"),
            _texto_pdf(cons_str),
            _texto_pdf(est.get("duracao_texto") or "Sem consumo (30d)")[:34],
            _texto_pdf(_fmt_data_br(s["proxima_validade"])),
            _texto_pdf(status_txt),
        ]

        for (_, larg, ali), val in zip(cols, valores):
            pdf.cell(larg, 5.8, val, border=1, align=ali, fill=fill_row)
        pdf.ln()

    pdf.ln(3)
    pdf.set_font("Arial", "B", 9.5)
    pdf.set_text_color(15, 23, 42)
    pdf.cell(0, 6, _texto_pdf("3. Ultimas Movimentacoes (ate 20)"), ln=True)

    mov_cols = [
        ("Data/Hora", 38, "L"),
        ("Tipo", 22, "C"),
        ("Item", 68, "L"),
        ("Tam.", 18, "C"),
        ("Lote", 38, "L"),
        ("Qtd.", 32, "R"),
        ("Destino / Origem", 61, "L"),
    ]
    pdf.set_fill_color(239, 246, 255)
    pdf.set_text_color(30, 58, 138)
    pdf.set_font("Arial", "B", 8)
    for titulo, larg, ali in mov_cols:
        pdf.cell(larg, 6.5, _texto_pdf(titulo), border=1, align=ali, fill=True)
    pdf.ln()

    pdf.set_font("Arial", "", 7.5)
    pdf.set_text_color(30, 41, 59)
    for idx, m in enumerate(ultimas_movs):
        fill_row = (idx % 2 == 1)
        if fill_row:
            pdf.set_fill_color(250, 252, 255)

        m_vals = [
            _texto_pdf(m["data_movimentacao"])[:20],
            _texto_pdf(m["tipo"]),
            _texto_pdf(m["item_nome"])[:42],
            _texto_pdf(m["tamanho"] or "-")[:8],
            _texto_pdf(m["codigo_lote"])[:22],
            _texto_pdf(f"{_fmt_num(m['quantidade_unidades'])} {m['unidade_consumo']}"),
            _texto_pdf(m["destino_ou_origem"] or "-")[:38],
        ]
        for (_, larg, ali), val in zip(mov_cols, m_vals):
            pdf.cell(larg, 5.8, val, border=1, align=ali, fill=fill_row)
        pdf.ln()

    buf = io.BytesIO()
    pdf.output(buf)
    buf.seek(0)
    return Response(
        buf.getvalue(),
        mimetype="application/pdf",
        headers={"Content-Disposition": "attachment; filename=relatorio_estoque.pdf"},
    )


inicializar_banco()

if __name__ == "__main__":
    app.run(debug=True)