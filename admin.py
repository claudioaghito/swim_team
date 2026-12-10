import csv
import io
import json
import os
import uuid
import shutil
import zipfile
from datetime import datetime
from functools import wraps

from flask import (
    Blueprint, render_template, redirect, url_for, flash, request, abort,
    current_app, send_from_directory, send_file, Response, make_response,
)
from flask_login import login_required, current_user
from werkzeug.utils import secure_filename
from pywebpush import webpush, WebPushException

from extensions import db
from models import (
    User, Allenamento, Gara, MovimentoContabile, Messaggio, MessaggioAllegato, MessaggioArchiviato,
    Presenza, QuotaTorneo, Configurazione, FormazioneStaffetta, IscrizioneGara, RecordSocietario,
    PushSubscription, conta_messaggi_non_letti,
)
from piani_allenamento import FASI_TIPI, FASI_TIPI_CODICI
from piano_excel import genera_template_excel, leggi_piano_da_excel
from records import STILI_CODICI, STILI_NOMI, CATEGORIE_RECORD, griglia_record
from relay_master import (
    Nuotatore, RELAY_BRACKETS, categoria_per_somma_eta, tutte_le_formazioni_per_somma_eta,
    tutte_le_formazioni_possibili,
)
from utils import (
    secondi_a_tempo as _secondi_a_tempo,
    min_sec_a_secondi, tempo_stringa_a_min_sec_str,
)

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


def admin_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_admin:
            abort(403)
        return f(*args, **kwargs)
    return wrapper


def _estensione(filename):
    return filename.rsplit(".", 1)[1].lower() if "." in filename else ""


def _salva_upload(file_storage, sottocartella, nome_base, estensioni_ammesse):
    """Salva il file caricato come <nome_base>.<ext> in UPLOAD_FOLDER/<sottocartella>.
    Ritorna il nome file salvato, o None se non è stato fornito alcun file."""
    if not file_storage or not file_storage.filename:
        return None

    ext = _estensione(file_storage.filename)
    if ext not in estensioni_ammesse:
        raise ValueError(f"Formato file non ammesso: .{ext}")

    nome_file = secure_filename(f"{nome_base}.{ext}")
    cartella = os.path.join(current_app.config["UPLOAD_FOLDER"], sottocartella)
    file_storage.save(os.path.join(cartella, nome_file))
    return nome_file


def _elimina_file(sottocartella, nome_file):
    if not nome_file:
        return
    percorso = os.path.join(current_app.config["UPLOAD_FOLDER"], sottocartella, nome_file)
    if os.path.exists(percorso):
        os.remove(percorso)


def _parsa_data(valore):
    return datetime.strptime(valore, "%Y-%m-%d").date() if valore else None


def _intero_o_none(valore):
    try:
        return int(valore)
    except (TypeError, ValueError):
        return None


def _pulisci_piano(raw_json):
    """Valida e normalizza il piano JSON inviato dal form del builder; scarta blocchi/fasi
    vuoti e ignora l'input se non e' JSON valido. Ritorna None se non c'e' alcun piano da
    salvare. Ogni fase ha 'blocchi': [{ripetizioni, righe:[{serie,esercizio,recupero,
    ripartenza}]}] — un blocco raggruppa le serie che vanno ripetute insieme (es. "x2")."""
    if not raw_json:
        return None
    try:
        fasi = json.loads(raw_json)
    except ValueError:
        return None
    if not isinstance(fasi, list):
        return None

    pulite = []
    for fase in fasi:
        if not isinstance(fase, dict):
            continue

        blocchi_puliti = []
        for blocco in fase.get("blocchi") or []:
            if not isinstance(blocco, dict):
                continue
            righe_pulite = []
            for riga in blocco.get("righe") or []:
                if not isinstance(riga, dict):
                    continue
                riga_pulita = {
                    campo: (riga.get(campo) or "").strip()
                    for campo in ("serie", "esercizio", "recupero", "ripartenza")
                }
                if any(riga_pulita.values()):
                    righe_pulite.append(riga_pulita)
            if righe_pulite:
                blocchi_puliti.append({
                    "ripetizioni": (blocco.get("ripetizioni") or "").strip(),
                    "righe": righe_pulite,
                })

        nome = (fase.get("nome") or "").strip()
        if not nome and not blocchi_puliti:
            continue

        pulite.append({
            "tipo": fase.get("tipo") if fase.get("tipo") in FASI_TIPI_CODICI else "altro",
            "nome": nome,
            "durata_min": _intero_o_none(fase.get("durata_min")),
            "metri": _intero_o_none(fase.get("metri")),
            "sottotitolo": (fase.get("sottotitolo") or "").strip(),
            "nota": (fase.get("nota") or "").strip(),
            "blocchi": blocchi_puliti,
        })

    return json.dumps(pulite) if pulite else None


def _prove_staffetta(tipo):
    """Deduce le 4 prove/frazioni di una staffetta dal nome della tipologia."""
    if "misti" in tipo.lower():
        return ["DO", "RA", "FA", "SL"]
    return ["SL", "SL", "SL", "SL"]


def _tipo_squadra_da_tipo(tipo):
    """Deduce il vincolo di composizione (M / F / MISTA) dal nome della tipologia,
    che termina con "M", "F" o "M/F" (es. "STAFFETTA 4X100 SL M/F")."""
    t = tipo.strip().upper()
    if t.endswith("M/F"):
        return "MISTA"
    if t.endswith(" M"):
        return "M"
    if t.endswith(" F"):
        return "F"
    return None


TIPI_GARA_BASE = [
    "50 SL", "100 SL", "200 SL", "400 SL", "800 SL", "1500 SL",
    "50 DO", "100 DO", "200 DO",
    "50 RA", "100 RA", "200 RA",
    "50 FA", "100 FA", "200 FA",
    "100 MISTO", "200 MISTO", "400 MISTO",
    "STAFFETTA 4X50 SL M", "STAFFETTA 4X50 SL F", "STAFFETTA 4X50 SL M/F",
    "STAFFETTA 4X100 SL M", "STAFFETTA 4X100 SL F", "STAFFETTA 4X100 SL M/F",
    "STAFFETTA 4X200 SL M", "STAFFETTA 4X200 SL F", "STAFFETTA 4X200 SL M/F",
    "STAFFETTA 4X50 MISTI M", "STAFFETTA 4X50 MISTI F", "STAFFETTA 4X50 MISTI M/F",
    "STAFFETTA 4X100 MISTI M", "STAFFETTA 4X100 MISTI F", "STAFFETTA 4X100 MISTI M/F",
]


@admin_bp.route("/")
@login_required
@admin_required
def dashboard():
    atleti = User.query.filter_by(ruolo="atleta").order_by(User.cognome, User.nome).all()
    prossimi_allenamenti = Allenamento.query.filter(
        Allenamento.data >= datetime.utcnow().date()
    ).order_by(Allenamento.data).limit(5).all()
    prossime_gare = Gara.query.filter(
        Gara.data >= datetime.utcnow().date()
    ).order_by(Gara.data).limit(5).all()

    # Atleti con saldo negativo, utile a colpo d'occhio
    atleti_in_debito = [a for a in atleti if a.saldo_attuale() < 0]

    # Somma dei saldi di tutti gli atleti: rappresenta il fondo economico della squadra
    saldo_totale = sum(a.saldo_attuale() for a in atleti)

    # Certificati medici scaduti o in scadenza entro 30 giorni
    atleti_certificato_scaduto = [a for a in atleti if a.certificato_medico_valido is False]
    atleti_certificato_in_scadenza = [a for a in atleti if a.certificato_medico_in_scadenza]

    # Presenze agli ultimi allenamenti svolti, per il grafico in dashboard
    ultimi_allenamenti = Allenamento.query.filter(
        Allenamento.data <= datetime.utcnow().date()
    ).order_by(Allenamento.data.desc()).limit(8).all()
    ultimi_allenamenti.reverse()
    grafico_presenze = {
        "etichette": [al.data.strftime("%d/%m") for al in ultimi_allenamenti],
        "valori": [
            Presenza.query.filter_by(allenamento_id=al.id, presente=True).count()
            for al in ultimi_allenamenti
        ],
    }

    return render_template(
        "admin/dashboard.html",
        atleti=atleti,
        prossimi_allenamenti=prossimi_allenamenti,
        prossime_gare=prossime_gare,
        grafico_presenze=grafico_presenze,
        atleti_in_debito=atleti_in_debito,
        saldo_totale=saldo_totale,
        atleti_certificato_scaduto=atleti_certificato_scaduto,
        atleti_certificato_in_scadenza=atleti_certificato_in_scadenza,
    )


@admin_bp.route("/cerca")
@login_required
@admin_required
def ricerca():
    q = request.args.get("q", "").strip()
    risultati = {"atleti": [], "tornei": [], "allenamenti": [], "movimenti": []}

    if q:
        like = f"%{q}%"
        risultati["atleti"] = User.query.filter_by(ruolo="atleta").filter(
            (User.nome.ilike(like)) | (User.cognome.ilike(like)) | (User.username.ilike(like))
        ).order_by(User.cognome, User.nome).all()

        risultati["tornei"] = Gara.query.filter(
            (Gara.nome.ilike(like)) | (Gara.luogo.ilike(like))
        ).order_by(Gara.data.desc()).all()

        risultati["allenamenti"] = Allenamento.query.filter(
            Allenamento.descrizione.ilike(like)
        ).order_by(Allenamento.data.desc()).all()

        risultati["movimenti"] = MovimentoContabile.query.join(User, MovimentoContabile.atleta_id == User.id).filter(
            (MovimentoContabile.causale.ilike(like)) | (User.nome.ilike(like)) | (User.cognome.ilike(like))
        ).order_by(MovimentoContabile.data.desc()).all()

    totale = sum(len(v) for v in risultati.values())
    return render_template("admin/ricerca.html", q=q, risultati=risultati, totale=totale)


@admin_bp.route("/profilo", methods=["GET", "POST"])
@login_required
@admin_required
def profilo():
    if request.method == "POST":
        password_attuale = request.form.get("password_attuale", "")
        if not current_user.check_password(password_attuale):
            flash("Password attuale non corretta.", "danger")
            return redirect(url_for("admin.profilo"))

        username = request.form["username"].strip()
        esistente = User.query.filter_by(username=username).first()
        if esistente and esistente.id != current_user.id:
            flash("Nome utente già esistente.", "danger")
            return redirect(url_for("admin.profilo"))

        current_user.username = username
        current_user.nome = request.form["nome"].strip()
        current_user.cognome = request.form["cognome"].strip()

        nuova_password = request.form.get("nuova_password", "").strip()
        if nuova_password:
            current_user.set_password(nuova_password)

        db.session.commit()
        flash("Credenziali aggiornate.", "success")
        return redirect(url_for("admin.profilo"))

    return render_template("admin/profilo.html")


@admin_bp.route("/impostazioni", methods=["GET", "POST"])
@login_required
@admin_required
def impostazioni():
    config = Configurazione.ottieni()

    if request.method == "POST":
        try:
            anno = int(request.form["anno_stagione"])
        except (KeyError, ValueError):
            flash("Anno stagione non valido.", "danger")
            return redirect(url_for("admin.impostazioni"))

        config.anno_stagione = anno
        config.modalita_pagamento = request.form.get("modalita_pagamento", "").strip()
        try:
            config.tassa_fin = float(request.form.get("tassa_fin", "0").replace(",", ".") or 0)
        except ValueError:
            flash("Tassa FIN non valida.", "danger")
            return redirect(url_for("admin.impostazioni"))
        db.session.commit()
        flash("Impostazioni aggiornate.", "success")
        return redirect(url_for("admin.impostazioni"))

    return render_template("admin/impostazioni.html", config=config)


def _percorso_db():
    """Percorso assoluto del file .db, o None se non si tratta di SQLite."""
    uri = current_app.config["SQLALCHEMY_DATABASE_URI"]
    prefisso = "sqlite:///"
    if not uri.startswith(prefisso):
        return None
    percorso = uri[len(prefisso):]
    if not os.path.isabs(percorso):
        percorso = os.path.join(current_app.root_path, percorso)
    return percorso


def _crea_zip_backup():
    """Zip in memoria con database + cartella uploads (foto, certificati). None se non SQLite.

    Il file .db viene copiato per intero: include automaticamente ogni tabella (record
    personali compresi), senza bisogno di elencarle qui una per una."""
    percorso_db = _percorso_db()
    if not percorso_db or not os.path.exists(percorso_db):
        return None

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.write(percorso_db, "squadra.db")
        cartella_uploads = current_app.config["UPLOAD_FOLDER"]
        for radice, _dirs, nomi_file in os.walk(cartella_uploads):
            for nome in nomi_file:
                assoluto = os.path.join(radice, nome)
                relativo = os.path.join("uploads", os.path.relpath(assoluto, cartella_uploads))
                zf.write(assoluto, relativo)
    buffer.seek(0)
    return buffer


@admin_bp.route("/backup")
@login_required
@admin_required
def backup():
    """Scarica il solo file del database SQLite (senza foto/certificati)."""
    percorso_db = _percorso_db()
    if not percorso_db:
        abort(404)  # backup diretto disponibile solo per SQLite
    nome_file = f"backup_squadra_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.db"
    return send_file(percorso_db, as_attachment=True, download_name=nome_file)


@admin_bp.route("/backup/completo")
@login_required
@admin_required
def backup_completo():
    """Scarica un archivio zip con database + tutte le foto/certificati caricati."""
    buffer = _crea_zip_backup()
    if buffer is None:
        abort(404)
    nome_file = f"backup_completo_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.zip"
    return send_file(buffer, as_attachment=True, download_name=nome_file, mimetype="application/zip")


@admin_bp.route("/backup/ripristina", methods=["POST"])
@login_required
@admin_required
def ripristina_backup():
    """Sovrascrive database (e, se presenti nello zip, i file caricati) con un backup precedente."""
    password_attuale = request.form.get("password_attuale", "")
    if not current_user.check_password(password_attuale):
        flash("Password non corretta: ripristino annullato.", "danger")
        return redirect(url_for("admin.impostazioni"))

    file_caricato = request.files.get("file_backup")
    if not file_caricato or not file_caricato.filename:
        flash("Seleziona un file di backup da caricare.", "danger")
        return redirect(url_for("admin.impostazioni"))

    estensione = _estensione(file_caricato.filename)
    if estensione not in {"zip", "db"}:
        flash("Formato file non valido: carica un backup .zip o .db.", "danger")
        return redirect(url_for("admin.impostazioni"))

    percorso_db = _percorso_db()
    if not percorso_db:
        abort(404)

    if estensione == "zip":
        try:
            zf = zipfile.ZipFile(file_caricato.stream)
        except zipfile.BadZipFile:
            flash("Il file caricato non è un archivio zip valido.", "danger")
            return redirect(url_for("admin.impostazioni"))

        nomi = zf.namelist()
        if "squadra.db" not in nomi:
            flash("Lo zip non contiene 'squadra.db': ripristino annullato.", "danger")
            return redirect(url_for("admin.impostazioni"))

        for nome in nomi:
            normalizzato = os.path.normpath(nome)
            if normalizzato.startswith("..") or os.path.isabs(normalizzato):
                flash("Archivio non valido (percorso sospetto): ripristino annullato.", "danger")
                return redirect(url_for("admin.impostazioni"))

    # Copia di sicurezza dei dati attuali, prima di sovrascrivere qualsiasi cosa
    cartella_backups = os.path.join(current_app.instance_path, "backups")
    os.makedirs(cartella_backups, exist_ok=True)
    buffer_sicurezza = _crea_zip_backup()
    if buffer_sicurezza:
        nome_sicurezza = f"pre_ripristino_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.zip"
        with open(os.path.join(cartella_backups, nome_sicurezza), "wb") as f:
            f.write(buffer_sicurezza.getvalue())

    # Il file sta per essere sostituito sotto ai piedi delle connessioni aperte: le chiudiamo prima
    db.session.remove()
    db.engine.dispose()

    if estensione == "db":
        file_caricato.save(percorso_db)
    else:
        with zf.open("squadra.db") as origine, open(percorso_db, "wb") as destinazione:
            shutil.copyfileobj(origine, destinazione)

        cartella_uploads = current_app.config["UPLOAD_FOLDER"]
        voci_uploads = [n for n in nomi if n.startswith("uploads/") and not n.endswith("/")]
        if voci_uploads:
            shutil.rmtree(cartella_uploads, ignore_errors=True)
            os.makedirs(cartella_uploads, exist_ok=True)
            for nome in voci_uploads:
                destino = os.path.join(cartella_uploads, os.path.relpath(nome, "uploads"))
                os.makedirs(os.path.dirname(destino), exist_ok=True)
                with zf.open(nome) as origine, open(destino, "wb") as f_out:
                    shutil.copyfileobj(origine, f_out)
        zf.close()

    flash(
        "Ripristino completato. Se l'app non mostra subito i nuovi dati, ricarica la web app "
        "(su PythonAnywhere: pagina Web → Reload).",
        "success",
    )
    return redirect(url_for("admin.impostazioni"))


@admin_bp.route("/atleti")
@login_required
@admin_required
def lista_atleti():
    q = request.args.get("q", "").strip()
    query = User.query.filter_by(ruolo="atleta")
    if q:
        like = f"%{q}%"
        query = query.filter(
            (User.nome.ilike(like)) | (User.cognome.ilike(like)) | (User.username.ilike(like))
        )
    atleti = query.order_by(User.cognome, User.nome).all()
    anno_stagione = Configurazione.ottieni().anno_stagione
    return render_template("admin/lista_atleti.html", atleti=atleti, q=q, anno_stagione=anno_stagione)


@admin_bp.route("/atleti/esporta")
@login_required
@admin_required
def esporta_atleti():
    atleti = User.query.filter_by(ruolo="atleta").order_by(User.cognome, User.nome).all()
    anno_stagione = Configurazione.ottieni().anno_stagione

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow(["Nome", "Cognome", "Utente", "Sesso", "Email", "Data di nascita", "Categoria", "Saldo (€)"])
    for a in atleti:
        writer.writerow([
            a.nome,
            a.cognome,
            a.username,
            a.sesso or "",
            a.email or "",
            "'" + a.data_nascita.strftime("%d/%m/%Y") if a.data_nascita else "",
            a.categoria_master(anno_stagione) or "",
            f"{a.saldo_attuale():.2f}",
        ])

    resp = Response(output.getvalue().encode("cp1252", errors="replace"), mimetype="text/csv")
    resp.headers["Content-Type"] = "text/csv; charset=windows-1252"
    resp.headers["Content-Disposition"] = "attachment; filename=atleti.csv"
    return resp


@admin_bp.route("/atleti/nuovo", methods=["GET", "POST"])
@login_required
@admin_required
def nuovo_atleta():
    if request.method == "POST":
        username = request.form["username"].strip()
        if User.query.filter_by(username=username).first():
            flash("Nome utente già esistente.", "danger")
            return redirect(url_for("admin.nuovo_atleta"))

        nuovo = User(
            username=username,
            nome=request.form["nome"].strip(),
            cognome=request.form["cognome"].strip(),
            email=request.form.get("email", "").strip(),
            ruolo=request.form.get("ruolo", "atleta"),
            data_nascita=_parsa_data(request.form.get("data_nascita")),
            sesso=request.form.get("sesso") or None,
            certificato_medico_scadenza=_parsa_data(request.form.get("certificato_medico_scadenza")),
        )
        nuovo.set_password(request.form["password"])
        db.session.add(nuovo)
        db.session.flush()  # ottiene nuovo.id prima del commit, serve per i nomi file

        try:
            nuovo.cartellino_file = _salva_upload(
                request.files.get("cartellino"), "cartellini", f"cartellino_{nuovo.id}",
                current_app.config["ALLOWED_IMAGE_EXT"],
            )
            nuovo.certificato_medico_file = _salva_upload(
                request.files.get("certificato_medico"), "certificati", f"certificato_{nuovo.id}",
                current_app.config["ALLOWED_CERTIFICATO_EXT"],
            )
        except ValueError as e:
            db.session.rollback()
            flash(str(e), "danger")
            return redirect(url_for("admin.nuovo_atleta"))

        db.session.commit()
        flash(f"Utente {nuovo.username} creato correttamente.", "success")
        return redirect(url_for("admin.lista_atleti"))

    return render_template("admin/nuovo_atleta.html")


@admin_bp.route("/atleti/<int:atleta_id>")
@login_required
@admin_required
def dettaglio_atleta(atleta_id):
    atleta = User.query.filter_by(id=atleta_id, ruolo="atleta").first_or_404()
    movimenti = MovimentoContabile.query.filter_by(atleta_id=atleta.id).order_by(
        MovimentoContabile.data
    ).all()
    anno_stagione = Configurazione.ottieni().anno_stagione
    return render_template(
        "admin/dettaglio_atleta.html", atleta=atleta, movimenti=movimenti, anno_stagione=anno_stagione
    )


@admin_bp.route("/atleti/<int:atleta_id>/modifica", methods=["GET", "POST"])
@login_required
@admin_required
def modifica_atleta(atleta_id):
    atleta = User.query.filter_by(id=atleta_id, ruolo="atleta").first_or_404()

    if request.method == "POST":
        username = request.form["username"].strip()
        esistente = User.query.filter_by(username=username).first()
        if esistente and esistente.id != atleta.id:
            flash("Nome utente già esistente.", "danger")
            return redirect(url_for("admin.modifica_atleta", atleta_id=atleta.id))

        atleta.username = username
        atleta.nome = request.form["nome"].strip()
        atleta.cognome = request.form["cognome"].strip()
        atleta.email = request.form.get("email", "").strip()
        atleta.data_nascita = _parsa_data(request.form.get("data_nascita"))
        atleta.sesso = request.form.get("sesso") or None
        atleta.certificato_medico_scadenza = _parsa_data(request.form.get("certificato_medico_scadenza"))

        nuova_password = request.form.get("password", "").strip()
        if nuova_password:
            atleta.set_password(nuova_password)

        try:
            nuovo_cartellino = _salva_upload(
                request.files.get("cartellino"), "cartellini", f"cartellino_{atleta.id}",
                current_app.config["ALLOWED_IMAGE_EXT"],
            )
            if nuovo_cartellino:
                atleta.cartellino_file = nuovo_cartellino

            nuovo_certificato = _salva_upload(
                request.files.get("certificato_medico"), "certificati", f"certificato_{atleta.id}",
                current_app.config["ALLOWED_CERTIFICATO_EXT"],
            )
            if nuovo_certificato:
                atleta.certificato_medico_file = nuovo_certificato
        except ValueError as e:
            db.session.rollback()
            flash(str(e), "danger")
            return redirect(url_for("admin.modifica_atleta", atleta_id=atleta.id))

        db.session.commit()
        flash("Dati atleta aggiornati.", "success")
        return redirect(url_for("admin.dettaglio_atleta", atleta_id=atleta.id))

    return render_template("admin/modifica_atleta.html", atleta=atleta)


@admin_bp.route("/atleti/<int:atleta_id>/elimina", methods=["POST"])
@login_required
@admin_required
def elimina_atleta(atleta_id):
    atleta = User.query.filter_by(id=atleta_id, ruolo="atleta").first_or_404()

    _elimina_file("cartellini", atleta.cartellino_file)
    _elimina_file("certificati", atleta.certificato_medico_file)

    nome = atleta.nome_completo
    db.session.delete(atleta)
    db.session.commit()
    flash(f"Atleta {nome} eliminato.", "success")
    return redirect(url_for("admin.lista_atleti"))


@admin_bp.route("/atleti/<int:atleta_id>/cartellino")
@login_required
@admin_required
def cartellino_atleta(atleta_id):
    atleta = User.query.filter_by(id=atleta_id, ruolo="atleta").first_or_404()
    if not atleta.cartellino_file:
        abort(404)
    cartella = os.path.join(current_app.config["UPLOAD_FOLDER"], "cartellini")
    return send_from_directory(cartella, atleta.cartellino_file)


@admin_bp.route("/atleti/<int:atleta_id>/cartellino/vedi")
@login_required
@admin_required
def vedi_cartellino_atleta(atleta_id):
    """Mostra il cartellino dentro una pagina dell'app (con un pulsante per tornare
    indietro), invece di aprire direttamente il file: altrimenti su telefono, specialmente
    da app installata, non c'e' alcun modo per tornare alla pagina dell'atleta."""
    atleta = User.query.filter_by(id=atleta_id, ruolo="atleta").first_or_404()
    if not atleta.cartellino_file:
        abort(404)
    torna_url = request.args.get("next") or url_for("admin.dettaglio_atleta", atleta_id=atleta.id)
    return render_template(
        "admin/vedi_documento.html", titolo="Cartellino — " + atleta.nome_completo,
        view_url=url_for("admin.cartellino_atleta", atleta_id=atleta.id),
        download_url=url_for("admin.cartellino_atleta", atleta_id=atleta.id),
        is_immagine=True, torna_url=torna_url,
    )


@admin_bp.route("/atleti/<int:atleta_id>/certificato")
@login_required
@admin_required
def certificato_atleta(atleta_id):
    atleta = User.query.filter_by(id=atleta_id, ruolo="atleta").first_or_404()
    if not atleta.certificato_medico_file:
        abort(404)
    cartella = os.path.join(current_app.config["UPLOAD_FOLDER"], "certificati")
    return send_from_directory(cartella, atleta.certificato_medico_file)


@admin_bp.route("/atleti/<int:atleta_id>/certificato/vedi")
@login_required
@admin_required
def vedi_certificato_atleta(atleta_id):
    """Mostra il certificato medico dentro una pagina dell'app (con un pulsante per tornare
    indietro), invece di aprire direttamente il file: altrimenti su telefono, specialmente
    da app installata, non c'e' alcun modo per tornare alla pagina dell'atleta."""
    atleta = User.query.filter_by(id=atleta_id, ruolo="atleta").first_or_404()
    if not atleta.certificato_medico_file:
        abort(404)
    ext = atleta.certificato_medico_file.rsplit(".", 1)[-1].lower() if "." in atleta.certificato_medico_file else ""
    is_immagine = ext in current_app.config["ALLOWED_IMAGE_EXT"]
    torna_url = request.args.get("next") or url_for("admin.dettaglio_atleta", atleta_id=atleta.id)
    return render_template(
        "admin/vedi_documento.html", titolo="Certificato medico — " + atleta.nome_completo,
        view_url=url_for("admin.certificato_atleta", atleta_id=atleta.id),
        download_url=url_for("admin.certificato_atleta", atleta_id=atleta.id),
        is_immagine=is_immagine, torna_url=torna_url,
    )


@admin_bp.route("/allenamenti/nuovo", methods=["GET", "POST"])
@login_required
@admin_required
def nuovo_allenamento():
    if request.method == "POST":
        descrizione = request.form.get("descrizione", "").strip()
        if not descrizione:
            flash("Inserisci una descrizione per poter salvare l'allenamento.", "danger")
            return redirect(url_for("admin.nuovo_allenamento"))

        allenamento = Allenamento(
            data=datetime.strptime(request.form["data"], "%Y-%m-%d").date(),
            descrizione=descrizione,
            piano_json=_pulisci_piano(request.form.get("piano_json")),
        )
        db.session.add(allenamento)
        db.session.commit()
        flash("Allenamento creato.", "success")
        return redirect(url_for("admin.dashboard"))

    return render_template("admin/nuovo_allenamento.html", fasi_tipi=FASI_TIPI)


@admin_bp.route("/allenamenti/template-excel")
@login_required
@admin_required
def template_excel_allenamento():
    buffer = genera_template_excel()
    return send_file(
        buffer, as_attachment=True, download_name="modello_allenamento.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@admin_bp.route("/allenamenti/importa-excel", methods=["POST"])
@login_required
@admin_required
def importa_excel_allenamento():
    file = request.files.get("file_excel")
    if not file or not file.filename:
        flash("Seleziona un file Excel da importare.", "danger")
        return redirect(url_for("admin.nuovo_allenamento"))

    if _estensione(file.filename) != "xlsx":
        flash("Il file deve essere in formato .xlsx (usa il modello scaricabile).", "danger")
        return redirect(url_for("admin.nuovo_allenamento"))

    fasi, errori = leggi_piano_da_excel(file.stream)
    for errore in errori:
        flash(errore, "warning")

    if not fasi:
        flash("Nessuna fase importata: correggi il file e riprova.", "danger")
        return redirect(url_for("admin.nuovo_allenamento"))

    flash(f"Importate {len(fasi)} fasi dal file. Controlla il piano prima di salvare l'allenamento.", "success")
    return render_template("admin/nuovo_allenamento.html", fasi_tipi=FASI_TIPI, piano_importato=fasi)


@admin_bp.route("/allenamenti")
@login_required
@admin_required
def lista_allenamenti():
    q = request.args.get("q", "").strip()
    vista = request.args.get("vista", "prossimi")
    oggi = datetime.utcnow().date()

    query = Allenamento.query
    if vista == "archivio":
        query = query.filter(Allenamento.data < oggi)
    elif vista == "prossimi":
        query = query.filter(Allenamento.data >= oggi)
    # vista == "tutti": nessun filtro sulla data

    if q:
        like = f"%{q}%"
        query = query.filter(Allenamento.descrizione.ilike(like))
    allenamenti = query.order_by(Allenamento.data.desc()).all()
    return render_template("admin/lista_allenamenti.html", allenamenti=allenamenti, q=q, vista=vista)


@admin_bp.route("/allenamenti/statistiche")
@login_required
@admin_required
def statistiche_presenze():
    oggi = datetime.utcnow().date()
    totale_allenamenti = Allenamento.query.filter(Allenamento.data <= oggi).count()

    atleti = User.query.filter_by(ruolo="atleta").order_by(User.cognome, User.nome).all()
    statistiche = []
    for atleta in atleti:
        presenze = Presenza.query.filter_by(atleta_id=atleta.id, presente=True).join(
            Allenamento, Presenza.allenamento_id == Allenamento.id
        ).filter(Allenamento.data <= oggi).count()
        percentuale = (presenze / totale_allenamenti * 100) if totale_allenamenti else 0
        statistiche.append({"atleta": atleta, "presenze": presenze, "percentuale": percentuale})

    return render_template(
        "admin/statistiche_presenze.html",
        statistiche=statistiche,
        totale_allenamenti=totale_allenamenti,
    )


@admin_bp.route("/allenamenti/<int:allenamento_id>")
@login_required
@admin_required
def dettaglio_allenamento(allenamento_id):
    allenamento = Allenamento.query.get_or_404(allenamento_id)
    atleti = User.query.filter_by(ruolo="atleta").order_by(User.cognome, User.nome).all()
    presenze_per_atleta = {
        p.atleta_id: p for p in Presenza.query.filter_by(allenamento_id=allenamento.id).all()
    }
    return render_template(
        "admin/dettaglio_allenamento.html",
        allenamento=allenamento,
        atleti=atleti,
        presenze_per_atleta=presenze_per_atleta,
    )


@admin_bp.route("/allenamenti/<int:allenamento_id>/presenze", methods=["POST"])
@login_required
@admin_required
def salva_presenze(allenamento_id):
    allenamento = Allenamento.query.get_or_404(allenamento_id)
    atleti = User.query.filter_by(ruolo="atleta").all()
    presenti_ids = set(request.form.getlist("presenti"))

    for atleta in atleti:
        presenza = Presenza.query.filter_by(atleta_id=atleta.id, allenamento_id=allenamento.id).first()
        presente = str(atleta.id) in presenti_ids
        if not presenza:
            if not presente:
                continue
            presenza = Presenza(atleta_id=atleta.id, allenamento_id=allenamento.id)
            db.session.add(presenza)
        presenza.presente = presente

    db.session.commit()
    flash("Presenze salvate.", "success")
    return redirect(url_for("admin.dettaglio_allenamento", allenamento_id=allenamento.id))


@admin_bp.route("/allenamenti/<int:allenamento_id>/modifica", methods=["GET", "POST"])
@login_required
@admin_required
def modifica_allenamento(allenamento_id):
    allenamento = Allenamento.query.get_or_404(allenamento_id)

    if request.method == "POST":
        descrizione = request.form.get("descrizione", "").strip()
        if not descrizione:
            flash(
                "Inserisci una descrizione per poter salvare le modifiche: puoi solo "
                "eliminare l'allenamento o annullare senza salvare.",
                "danger",
            )
            return redirect(url_for("admin.modifica_allenamento", allenamento_id=allenamento.id))

        allenamento.data = datetime.strptime(request.form["data"], "%Y-%m-%d").date()
        allenamento.descrizione = descrizione
        allenamento.piano_json = _pulisci_piano(request.form.get("piano_json"))
        db.session.commit()
        flash("Allenamento aggiornato.", "success")
        return redirect(url_for("admin.dettaglio_allenamento", allenamento_id=allenamento.id))

    return render_template("admin/modifica_allenamento.html", allenamento=allenamento, fasi_tipi=FASI_TIPI)


@admin_bp.route("/allenamenti/<int:allenamento_id>/elimina", methods=["POST"])
@login_required
@admin_required
def elimina_allenamento(allenamento_id):
    allenamento = Allenamento.query.get_or_404(allenamento_id)
    db.session.delete(allenamento)
    db.session.commit()
    flash("Allenamento eliminato.", "success")
    return redirect(url_for("admin.lista_allenamenti"))


def _esaurite_valide(tipologie, sesso):
    """Tipologie con posti terminati segnate nel form per il sesso indicato ("m" o "f"),
    limitate a quelle effettivamente offerte dal trofeo (senza duplicati, nello stesso
    ordine delle tipologie)."""
    segnate = set(request.form.getlist(f"esaurite_{sesso}"))
    return [t for t in dict.fromkeys(tipologie) if t in segnate]


@admin_bp.route("/gare/nuova", methods=["GET", "POST"])
@login_required
@admin_required
def nuova_gara():
    if request.method == "POST":
        tipologie = request.form.getlist("tipologie")
        altre = request.form.get("altre_tipologie", "").strip()
        if altre:
            tipologie += [t.strip() for t in altre.split(",") if t.strip()]

        if not tipologie:
            flash("Seleziona almeno una tipologia di gara per poter salvare il trofeo.", "danger")
            return redirect(url_for("admin.nuova_gara"))

        gara = Gara(
            nome=request.form["nome"].strip(),
            data=datetime.strptime(request.form["data"], "%Y-%m-%d").date(),
            luogo=request.form.get("luogo", ""),
            quota_gara=request.form.get("quota_gara", 0) or 0,
            quota_staffetta=request.form.get("quota_staffetta", 0) or 0,
            inizio_iscrizione=(
                datetime.strptime(request.form["inizio_iscrizione"], "%Y-%m-%d").date()
                if request.form.get("inizio_iscrizione") else None
            ),
            scadenza_iscrizione=(
                datetime.strptime(request.form["scadenza_iscrizione"], "%Y-%m-%d").date()
                if request.form.get("scadenza_iscrizione") else None
            ),
            tipologie_gara=",".join(tipologie),
            tipologie_esaurite_m=",".join(_esaurite_valide(tipologie, "m")),
            tipologie_esaurite_f=",".join(_esaurite_valide(tipologie, "f")),
            note=request.form.get("note", "").strip(),
        )
        db.session.add(gara)
        db.session.flush()

        try:
            gara.programma_gare_file = _salva_upload(
                request.files.get("programma_gare"), "programmi_gare", f"programma_{gara.id}_{uuid.uuid4().hex[:10]}",
                current_app.config["ALLOWED_PDF_EXT"],
            )
        except ValueError as e:
            db.session.rollback()
            flash(str(e), "danger")
            return redirect(url_for("admin.nuova_gara"))

        db.session.commit()
        flash("Trofeo creato.", "success")
        return redirect(url_for("admin.dashboard"))

    return render_template("admin/nuova_gara.html", tipi_gara_base=TIPI_GARA_BASE)


@admin_bp.route("/gare")
@login_required
@admin_required
def lista_gare():
    q = request.args.get("q", "").strip()
    query = Gara.query
    if q:
        like = f"%{q}%"
        query = query.filter((Gara.nome.ilike(like)) | (Gara.luogo.ilike(like)))
    gare = query.order_by(Gara.data.desc()).all()
    return render_template("admin/lista_gare.html", gare=gare, q=q)


@admin_bp.route("/gare/<int:gara_id>/iscritti")
@login_required
@admin_required
def iscritti_gara(gara_id):
    gara = Gara.query.get_or_404(gara_id)
    return render_template(
        "iscritti_gara.html",
        gara=gara,
        scelte_per_atleta=gara.iscrizioni_per_atleta(),
        indietro_url=url_for("admin.dashboard"),
    )


@admin_bp.route("/gare/<int:gara_id>")
@login_required
@admin_required
def dettaglio_gara(gara_id):
    gara = Gara.query.get_or_404(gara_id)
    scelte_per_atleta = gara.iscrizioni_per_atleta()

    quote_per_atleta = {
        q.atleta_id: q
        for q in QuotaTorneo.query.filter_by(gara_id=gara.id).all()
    }

    tipi_staffetta = [t for t in gara.lista_tipologie if "staffetta" in t.lower()]

    # Le staffette hanno una sezione dedicata (formazioni salvate): non vanno duplicate
    # nell'elenco/PDF delle gare individuali, che pero' continua a usare tutte le
    # iscrizioni (staffette incluse) per il calcolo corretto della quota.
    scelte_gare_individuali = {
        atleta: [i for i in iscrizioni if "staffetta" not in (i.stile or "").lower()]
        for atleta, iscrizioni in scelte_per_atleta.items()
    }

    config = Configurazione.ottieni()
    anno_stagione = config.anno_stagione

    # Totale costo trofeo: per ogni atleta usa la quota gia' addebitata (comprese le
    # modifiche manuali fatte dall'admin in fase di conferma), altrimenti quella
    # calcolata di default (gara + staffetta secondo il tipo di iscrizione).
    totale_calcolato = sum(
        float(quote_per_atleta[atleta.id].importo)
        if atleta.id in quote_per_atleta and quote_per_atleta[atleta.id].movimento_id
        else gara.calcola_quota(iscrizioni, atleta.id)
        for atleta, iscrizioni in scelte_per_atleta.items()
    )
    totale_addebitato = sum(
        float(q.importo) for q in quote_per_atleta.values() if q.movimento_id and q.importo
    )

    # Quota FIN da versare alla Derthona Nuoto: tassa fissa per ogni gara individuale
    # iscritta e per ogni atleta di ogni staffetta effettivamente formata (4 per staffetta).
    # Il resto del totale calcolato va versato alla societa' che organizza il trofeo.
    tassa_fin = float(config.tassa_fin or 0)
    numero_gare_individuali = sum(len(iscrizioni) for iscrizioni in scelte_gare_individuali.values())
    numero_staffette = sum(1 for f in gara.formazioni_staffetta if f.confermata)
    totale_derthona = numero_gare_individuali * tassa_fin + numero_staffette * 4 * tassa_fin
    totale_societa = totale_calcolato - totale_derthona

    return render_template(
        "admin/dettaglio_gara.html",
        gara=gara,
        modalita_pagamento=config.modalita_pagamento,
        scelte_per_atleta=scelte_per_atleta,
        scelte_gare_individuali=scelte_gare_individuali,
        quote_per_atleta=quote_per_atleta,
        tipi_staffetta=tipi_staffetta,
        anno_stagione=anno_stagione,
        totale_calcolato=totale_calcolato,
        totale_addebitato=totale_addebitato,
        numero_gare_individuali=numero_gare_individuali,
        numero_staffette=numero_staffette,
        totale_derthona=totale_derthona,
        totale_societa=totale_societa,
    )


@admin_bp.route("/gare/<int:gara_id>/esporta")
@login_required
@admin_required
def esporta_iscritti_gara(gara_id):
    gara = Gara.query.get_or_404(gara_id)
    scelte_per_atleta = gara.iscrizioni_per_atleta()

    quote_per_atleta = {
        q.atleta_id: q
        for q in QuotaTorneo.query.filter_by(gara_id=gara.id).all()
    }
    config = Configurazione.ottieni()
    anno_stagione = config.anno_stagione

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow(["Nome", "Cognome", "Categoria", "Gara", "Tempo", "Quota (€)", "Quota addebitata"])
    for atleta, iscrizioni in scelte_per_atleta.items():
        quota = quote_per_atleta.get(atleta.id)
        quota_addebitata = bool(quota and quota.movimento_id)
        importo = (
            float(quota.importo) if quota_addebitata and quota.importo
            else gara.calcola_quota(iscrizioni, atleta.id)
        )
        for iscrizione in iscrizioni:
            writer.writerow([
                atleta.nome,
                atleta.cognome,
                atleta.categoria_master(anno_stagione) or "",
                iscrizione.stile or "",
                iscrizione.tempo_ottenuto or "",
                f"{importo:.2f}",
                "Si" if quota_addebitata else "No",
            ])

    resp = Response(output.getvalue().encode("cp1252", errors="replace"), mimetype="text/csv")
    resp.headers["Content-Type"] = "text/csv; charset=windows-1252"
    resp.headers["Content-Disposition"] = f"attachment; filename=iscritti_{secure_filename(gara.nome)}.csv"
    return resp


@admin_bp.route("/gare/<int:gara_id>/staffetta/<path:tipo>", methods=["GET", "POST"])
@login_required
@admin_required
def formazione_staffetta(gara_id, tipo):
    """Strumento admin per scegliere la formazione migliore di una staffetta,
    a partire dagli atleti che si sono iscritti a quella tipologia di gara."""
    gara = Gara.query.get_or_404(gara_id)
    if tipo not in gara.lista_tipologie or "staffetta" not in tipo.lower():
        abort(404)

    iscritti = sorted(
        {i.atleta for i in gara.iscrizioni if i.stile == tipo},
        key=lambda a: (a.cognome, a.nome),
    )
    tempo_registrato = {
        i.atleta_id: i.tempo_ottenuto
        for i in gara.iscrizioni if i.stile == tipo
    }
    tempo_registrato_min_sec = {
        atleta_id: tempo_stringa_a_min_sec_str(tempo) for atleta_id, tempo in tempo_registrato.items()
    }
    prove = _prove_staffetta(tipo)
    prove_uniche = list(dict.fromkeys(prove))  # per la staffetta SL basta un campo tempo per atleta
    anno_stagione = Configurazione.ottieni().anno_stagione
    tipo_squadra = _tipo_squadra_da_tipo(tipo)
    senza_sesso = [a.nome_completo for a in iscritti if not a.sesso] if tipo_squadra else []

    id_iscritti = {a.id for a in iscritti}
    # atleti iscritti al torneo (a una qualsiasi altra gara): proposti per default tra i convocabili
    id_iscritti_torneo = {i.atleta_id for i in gara.iscrizioni if not i.convocata}
    # tutti gli atleti della squadra; spuntati quelli gia' iscritti/convocati alla staffetta
    # (se non c'e' ancora nessuno, si parte dai partecipanti al torneo)
    atleti_convocabili = sorted(
        User.query.filter_by(ruolo="atleta").all(),
        key=lambda a: (a.cognome, a.nome),
    )
    id_selezionati = id_iscritti if id_iscritti else id_iscritti_torneo

    risultati = None
    errore = None
    valori_form = {}
    strategia = "tempo_minimo"

    if request.method == "POST":
        strategia = request.form.get("strategia", "tempo_minimo")
        valori_form = request.form

        candidati = []
        id_per_nome = {a.nome_completo: a.id for a in iscritti}
        for atleta in iscritti:
            if not atleta.data_nascita:
                continue
            if tipo_squadra and not atleta.sesso:
                continue
            eta = anno_stagione - atleta.data_nascita.year
            tempi = {}
            for prova in prove_uniche:
                secondi = min_sec_a_secondi(
                    request.form.get(f"tempo_{atleta.id}_{prova}_min"),
                    request.form.get(f"tempo_{atleta.id}_{prova}_sec"),
                )
                if secondi is not None:
                    tempi[prova] = secondi
            candidati.append(Nuotatore(nome=atleta.nome_completo, eta=eta, sesso=atleta.sesso, tempi=tempi))

        if len(candidati) < 4:
            errore = (
                "Servono almeno 4 atleti con eta' inserita (e sesso, se richiesto dalla composizione) "
                "per calcolare una formazione. Il tempo e' obbligatorio solo con la strategia 'tempo minimo'."
            )
        else:
            if strategia == "eta_minima_fascia":
                # una formazione per ogni somma d'eta' distinta ottenibile (non solo una per categoria)
                per_somma = tutte_le_formazioni_per_somma_eta(candidati, prove, tipo_squadra=tipo_squadra)
                voci = []
                for somma, formazione in per_somma.items():
                    categoria_base = categoria_per_somma_eta(somma)
                    eta_min, eta_max = RELAY_BRACKETS[categoria_base]
                    fascia = f"{eta_min}+" if eta_max is None else f"{eta_min}-{eta_max}"
                    voci.append((f"{categoria_base}-{somma}", categoria_base, fascia, formazione))
            else:
                formazioni_per_categoria = tutte_le_formazioni_possibili(
                    candidati, prove, tipo_squadra=tipo_squadra, strategia=strategia
                )
                voci = []
                for categoria, (eta_min, eta_max) in RELAY_BRACKETS.items():
                    fascia = f"{eta_min}+" if eta_max is None else f"{eta_min}-{eta_max}"
                    formazione = formazioni_per_categoria.get(categoria)
                    if formazione:
                        voci.append((categoria, categoria, fascia, formazione))

            risultati = []
            chiavi_generate = set()
            for chiave, categoria, fascia, formazione in voci:
                righe = [
                    {
                        "nome": n.nome, "atleta_id": id_per_nome.get(n.nome), "prova": p, "sesso": n.sesso,
                        "tempo": _secondi_a_tempo(n.tempi[p]) if p in n.tempi else "n/d",
                    }
                    for n, p in formazione.frazioni
                ]
                tempo_totale_fmt = (
                    _secondi_a_tempo(formazione.tempo_totale)
                    if formazione.tempo_totale is not None else "n/d"
                )
                risultati.append({
                    "categoria": categoria,
                    "fascia": fascia,
                    "righe": righe,
                    "tempo_totale": tempo_totale_fmt,
                    "somma_eta": formazione.somma_eta,
                })

                chiavi_generate.add(chiave)
                salvata = FormazioneStaffetta.query.filter_by(
                    gara_id=gara.id, tipo=tipo, categoria=chiave
                ).first()
                if not salvata:
                    salvata = FormazioneStaffetta(gara_id=gara.id, tipo=tipo, categoria=chiave)
                    db.session.add(salvata)
                elif salvata.confermata:
                    # la formazione cambia: la conferma (e i costi) va rifatta sulla nuova
                    _annulla_conferma_formazione(salvata)
                salvata.fascia_eta = fascia
                salvata.strategia = strategia
                salvata.somma_eta = formazione.somma_eta
                salvata.tempo_totale = tempo_totale_fmt
                salvata.frazioni_json = json.dumps(righe)
                salvata.creata_il = datetime.utcnow()

            if strategia == "eta_minima_fascia":
                # rimuove le combinazioni d'eta' salvate in precedenza e non piu' ottenibili
                # (quelle gia' confermate si conservano)
                for vecchia in FormazioneStaffetta.query.filter_by(
                    gara_id=gara.id, tipo=tipo, strategia="eta_minima_fascia"
                ).all():
                    if vecchia.categoria not in chiavi_generate and not vecchia.confermata:
                        db.session.delete(vecchia)

            if not voci:
                db.session.rollback()
                errore = (
                    "Nessuna combinazione di 4 atleti tra quelli inseriti rispetta la composizione "
                    "richiesta (" + (tipo_squadra or "libera") + ") in nessuna categoria."
                )
            else:
                db.session.commit()
                flash(f"{len(voci)} formazione/i salvata/e nell'elenco staffette.", "success")

    return render_template(
        "admin/formazione_staffetta.html",
        gara=gara,
        tipo=tipo,
        iscritti=iscritti,
        atleti_convocabili=atleti_convocabili,
        id_iscritti_torneo=id_iscritti_torneo,
        id_selezionati=id_selezionati,
        tempo_registrato_min_sec=tempo_registrato_min_sec,
        prove_uniche=prove_uniche,
        anno_stagione=anno_stagione,
        tipo_squadra=tipo_squadra,
        senza_sesso=senza_sesso,
        strategia=strategia,
        valori_form=valori_form,
        risultati=risultati,
        errore=errore,
    )


@admin_bp.route("/gare/<int:gara_id>/staffetta/<path:tipo>/convoca", methods=["POST"])
@login_required
@admin_required
def convoca_atleti_staffetta(gara_id, tipo):
    """Salva la lista dei convocati di una staffetta: gli atleti spuntati vengono
    convocati (iscrizione senza tempo), quelli deselezionati vengono tolti."""
    gara = Gara.query.get_or_404(gara_id)
    if tipo not in gara.lista_tipologie or "staffetta" not in tipo.lower():
        abort(404)

    selezionati = {int(x) for x in request.form.getlist("atleta_ids") if x.isdigit()}
    esistenti = {i.atleta_id: i for i in gara.iscrizioni if i.stile == tipo}
    schierati = set()
    for f in FormazioneStaffetta.query.filter_by(gara_id=gara.id, tipo=tipo, confermata=True).all():
        schierati.update(f.atleta_ids)

    convocati = rimossi = 0
    bloccati = []
    for atleta_id in selezionati - set(esistenti):
        db.session.add(IscrizioneGara(atleta_id=atleta_id, gara_id=gara.id, stile=tipo, convocata=True))
        convocati += 1
    for atleta_id, iscrizione in esistenti.items():
        if atleta_id in selezionati:
            continue
        if atleta_id in schierati:
            bloccati.append(iscrizione.atleta.nome_completo)
            continue
        db.session.delete(iscrizione)
        rimossi += 1

    db.session.commit()
    flash(f"Convocazioni aggiornate per \"{tipo}\": {convocati} aggiunti, {rimossi} rimossi. "
          "L'iscrizione e i costi dei convocati diventano effettivi solo quando confermi la staffetta.",
          "success")
    if bloccati:
        flash("Non rimossi perche' schierati in una formazione confermata: " + ", ".join(bloccati), "warning")
    return redirect(url_for("admin.formazione_staffetta", gara_id=gara.id, tipo=tipo))


@admin_bp.route("/staffette")
@login_required
@admin_required
def elenco_formazioni_staffetta():
    formazioni = (
        FormazioneStaffetta.query.join(Gara)
        .order_by(Gara.data.desc(), FormazioneStaffetta.tipo, FormazioneStaffetta.categoria)
        .all()
    )
    gara_id_provenienza = request.args.get("gara_id", type=int)
    gara_provenienza = Gara.query.get(gara_id_provenienza) if gara_id_provenienza else None
    return render_template(
        "admin/elenco_formazioni_staffetta.html", formazioni=formazioni, gara_provenienza=gara_provenienza
    )


@admin_bp.route("/staffette/<int:formazione_id>/ordine", methods=["GET", "POST"])
@login_required
@admin_required
def ordina_formazione_staffetta(formazione_id):
    formazione = FormazioneStaffetta.query.get_or_404(formazione_id)
    frazioni = formazione.frazioni

    if request.method == "POST":
        posizioni = [request.form.get(f"posizione_{i}", type=int) for i in range(len(frazioni))]
        if None in posizioni or sorted(posizioni) != list(range(1, len(frazioni) + 1)):
            flash("Ordine non valido: assegna a ciascun atleta una posizione diversa da 1 a 4.", "danger")
            return redirect(url_for("admin.ordina_formazione_staffetta", formazione_id=formazione.id))

        riordinate = [fr for _, fr in sorted(zip(posizioni, frazioni), key=lambda x: x[0])]
        formazione.frazioni_json = json.dumps(riordinate)
        db.session.commit()
        flash("Ordine di partenza aggiornato.", "success")
        return redirect(url_for("admin.elenco_formazioni_staffetta", gara_id=formazione.gara_id))

    return render_template(
        "admin/ordina_formazione_staffetta.html", formazione=formazione, frazioni=frazioni
    )


def _aggiusta_quota_staffetta(formazione, segno):
    """Se l'atleta ha gia' la quota del trofeo addebitata, aggiunge (segno=1) o toglie
    (segno=-1) la quota di una staffetta, aggiornando il movimento contabile. Se la quota
    non e' ancora stata addebitata non serve: il calcolo la includera' da solo."""
    gara = formazione.gara
    quota_staffetta = float(gara.quota_staffetta or 0)
    if not quota_staffetta:
        return
    for atleta_id in formazione.atleta_ids:
        quota = QuotaTorneo.query.filter_by(atleta_id=atleta_id, gara_id=gara.id).first()
        if not quota or not quota.movimento_id:
            continue
        movimento = MovimentoContabile.query.get(quota.movimento_id)
        nuovo = max(0.0, float(quota.importo or 0) + segno * quota_staffetta)
        quota.importo = nuovo
        if movimento:
            movimento.importo = -nuovo


def _annulla_conferma_formazione(formazione):
    """Toglie la conferma e il costo di una formazione (gli atleti restano iscritti)."""
    if not formazione.confermata:
        return
    formazione.confermata = False
    db.session.flush()
    _aggiusta_quota_staffetta(formazione, -1)

    # I convocati resi iscritti dalla conferma tornano convocati (quindi di nuovo selezionabili
    # e senza costi), a meno che siano schierati in un'altra formazione ancora confermata.
    ancora_schierati = set()
    for altra in FormazioneStaffetta.query.filter_by(
        gara_id=formazione.gara_id, tipo=formazione.tipo, confermata=True
    ).all():
        ancora_schierati.update(altra.atleta_ids)
    for atleta_id in formazione.atleta_ids:
        if atleta_id in ancora_schierati:
            continue
        iscrizione = IscrizioneGara.query.filter_by(
            atleta_id=atleta_id, gara_id=formazione.gara_id, stile=formazione.tipo
        ).first()
        if iscrizione and iscrizione.da_convocazione and not iscrizione.convocata:
            iscrizione.convocata = True
            iscrizione.da_convocazione = False


@admin_bp.route("/staffette/conferma", methods=["POST"])
@login_required
@admin_required
def conferma_formazioni_staffetta():
    """Conferma una o piu' formazioni: abilita la staffetta agli atleti schierati (i
    convocati diventano iscritti a tutti gli effetti) e ne addebita la quota. Chi e'
    schierato in piu' staffette paga la quota staffetta per ciascuna."""
    ids = request.form.getlist("formazione_ids")
    next_url = request.form.get("next") or url_for("admin.elenco_formazioni_staffetta")
    if not ids:
        flash("Nessuna formazione selezionata.", "warning")
        return redirect(next_url)

    confermate = 0
    for f in FormazioneStaffetta.query.filter(FormazioneStaffetta.id.in_(ids)).all():
        if f.confermata:
            continue
        for atleta_id in f.atleta_ids:
            iscrizione = IscrizioneGara.query.filter_by(
                atleta_id=atleta_id, gara_id=f.gara_id, stile=f.tipo
            ).first()
            if not iscrizione:
                db.session.add(IscrizioneGara(atleta_id=atleta_id, gara_id=f.gara_id, stile=f.tipo))
            elif iscrizione.convocata:
                iscrizione.convocata = False
                iscrizione.da_convocazione = True
        f.confermata = True
        db.session.flush()
        _aggiusta_quota_staffetta(f, 1)
        confermate += 1

    db.session.commit()
    if confermate:
        flash(
            f"{confermate} formazione/i confermata/e: staffetta e costi abilitati per gli atleti schierati. "
            "Le quote non ancora addebitate le includono, quelle gia' addebitate sono state aggiornate.",
            "success",
        )
    else:
        flash("Le formazioni selezionate erano gia' confermate.", "info")
    return redirect(next_url)


@admin_bp.route("/staffette/annulla-conferma", methods=["POST"])
@login_required
@admin_required
def annulla_conferma_formazioni_staffetta():
    ids = request.form.getlist("formazione_ids")
    next_url = request.form.get("next") or url_for("admin.elenco_formazioni_staffetta")
    if not ids:
        flash("Nessuna formazione selezionata.", "warning")
        return redirect(next_url)

    annullate = 0
    for f in FormazioneStaffetta.query.filter(FormazioneStaffetta.id.in_(ids)).all():
        if f.confermata:
            _annulla_conferma_formazione(f)
            annullate += 1
    db.session.commit()
    flash(f"{annullate} conferma/e annullata/e: i costi della staffetta sono stati tolti.", "success")
    return redirect(next_url)


@admin_bp.route("/staffette/elimina", methods=["POST"])
@login_required
@admin_required
def elimina_formazioni_staffetta():
    ids = request.form.getlist("formazione_ids")
    next_url = request.form.get("next") or url_for("admin.elenco_formazioni_staffetta")
    if not ids:
        flash("Nessuna formazione selezionata.", "warning")
        return redirect(next_url)

    daeliminare = FormazioneStaffetta.query.filter(FormazioneStaffetta.id.in_(ids)).all()
    for f in daeliminare:
        if f.confermata:
            _annulla_conferma_formazione(f)
        db.session.delete(f)
    eliminate = len(daeliminare)
    db.session.commit()
    flash(f"{eliminate} formazione/i eliminata/e.", "success")
    return redirect(next_url)


@admin_bp.route("/staffette/elimina-tutte", methods=["POST"])
@login_required
@admin_required
def elimina_tutte_formazioni_staffetta():
    next_url = request.form.get("next") or url_for("admin.elenco_formazioni_staffetta")
    daeliminare = FormazioneStaffetta.query.all()
    for f in daeliminare:
        if f.confermata:
            _annulla_conferma_formazione(f)
        db.session.delete(f)
    eliminate = len(daeliminare)
    db.session.commit()
    flash(f"{eliminate} formazione/i eliminata/e.", "success")
    return redirect(next_url)


@admin_bp.route("/gare/<int:gara_id>/quota/<int:atleta_id>", methods=["POST"])
@login_required
@admin_required
def conferma_quota_gara(gara_id, atleta_id):
    gara = Gara.query.get_or_404(gara_id)
    atleta = User.query.filter_by(id=atleta_id, ruolo="atleta").first_or_404()

    importo_str = request.form.get("importo", "").strip()
    if not importo_str:
        flash("Inserisci un importo per confermare la quota.", "warning")
        return redirect(url_for("admin.dettaglio_gara", gara_id=gara.id))

    try:
        importo = float(importo_str)
    except ValueError:
        flash("Importo non valido.", "danger")
        return redirect(url_for("admin.dettaglio_gara", gara_id=gara.id))

    quota = QuotaTorneo.query.filter_by(atleta_id=atleta.id, gara_id=gara.id).first()
    if not quota:
        quota = QuotaTorneo(atleta_id=atleta.id, gara_id=gara.id)
        db.session.add(quota)

    if quota.movimento_id:
        movimento = MovimentoContabile.query.get(quota.movimento_id)
        movimento.importo = -importo
        movimento.causale = f"Quota gara: {gara.nome}"
    else:
        movimento = MovimentoContabile(
            atleta_id=atleta.id,
            importo=-importo,
            causale=f"Quota gara: {gara.nome}",
            registrato_da_id=current_user.id,
        )
        db.session.add(movimento)
        db.session.flush()
        quota.movimento_id = movimento.id

    quota.importo = importo
    db.session.commit()
    flash(f"Quota di {importo:.2f} € addebitata a {atleta.nome_completo}.", "success")
    return redirect(url_for("admin.dettaglio_gara", gara_id=gara.id))


@admin_bp.route("/gare/<int:gara_id>/quota/<int:atleta_id>/annulla", methods=["POST"])
@login_required
@admin_required
def annulla_quota_gara(gara_id, atleta_id):
    gara = Gara.query.get_or_404(gara_id)
    quota = QuotaTorneo.query.filter_by(atleta_id=atleta_id, gara_id=gara.id).first_or_404()

    if quota.movimento_id:
        movimento = MovimentoContabile.query.get(quota.movimento_id)
        if movimento:
            db.session.delete(movimento)

    db.session.delete(quota)
    db.session.commit()
    flash("Quota gara annullata: il movimento contabile è stato rimosso.", "success")
    return redirect(url_for("admin.dettaglio_gara", gara_id=gara.id))


@admin_bp.route("/gare/<int:gara_id>/quota/conferma-tutte", methods=["POST"])
@login_required
@admin_required
def conferma_tutte_quote(gara_id):
    gara = Gara.query.get_or_404(gara_id)

    scelte_per_atleta = gara.iscrizioni_per_atleta()
    quote_esistenti = {
        q.atleta_id: q for q in QuotaTorneo.query.filter_by(gara_id=gara.id).all()
    }

    contatore = 0
    for atleta, iscrizioni in scelte_per_atleta.items():
        quota = quote_esistenti.get(atleta.id)
        if quota and quota.movimento_id:
            continue  # già addebitata, non toccarla

        importo = gara.calcola_quota(iscrizioni, atleta.id)

        if not quota:
            quota = QuotaTorneo(atleta_id=atleta.id, gara_id=gara.id)
            db.session.add(quota)

        movimento = MovimentoContabile(
            atleta_id=atleta.id,
            importo=-importo,
            causale=f"Quota gara: {gara.nome}",
            registrato_da_id=current_user.id,
        )
        db.session.add(movimento)
        db.session.flush()
        quota.movimento_id = movimento.id
        quota.importo = importo
        contatore += 1

    db.session.commit()
    if contatore:
        flash(f"{contatore} quota/e addebitata/e in base alle gare scelte da ciascun atleta.", "success")
    else:
        flash("Nessuna quota da addebitare: tutti gli atleti hanno già una quota confermata.", "info")
    return redirect(url_for("admin.dettaglio_gara", gara_id=gara.id))


@admin_bp.route("/gare/<int:gara_id>/modifica", methods=["GET", "POST"])
@login_required
@admin_required
def modifica_gara(gara_id):
    gara = Gara.query.get_or_404(gara_id)

    if request.method == "POST":
        tipologie = request.form.getlist("tipologie")
        altre = request.form.get("altre_tipologie", "").strip()
        if altre:
            tipologie += [t.strip() for t in altre.split(",") if t.strip()]

        if not tipologie:
            flash("Seleziona almeno una tipologia di gara per poter salvare il trofeo.", "danger")
            return redirect(url_for("admin.modifica_gara", gara_id=gara.id))

        gara.nome = request.form["nome"].strip()
        gara.data = datetime.strptime(request.form["data"], "%Y-%m-%d").date()
        gara.luogo = request.form.get("luogo", "")
        gara.quota_gara = request.form.get("quota_gara", 0) or 0
        gara.quota_staffetta = request.form.get("quota_staffetta", 0) or 0
        gara.inizio_iscrizione = (
            datetime.strptime(request.form["inizio_iscrizione"], "%Y-%m-%d").date()
            if request.form.get("inizio_iscrizione") else None
        )
        gara.scadenza_iscrizione = (
            datetime.strptime(request.form["scadenza_iscrizione"], "%Y-%m-%d").date()
            if request.form.get("scadenza_iscrizione") else None
        )
        gara.tipologie_gara = ",".join(tipologie)
        gara.tipologie_esaurite_m = ",".join(_esaurite_valide(tipologie, "m"))
        gara.tipologie_esaurite_f = ",".join(_esaurite_valide(tipologie, "f"))
        gara.note = request.form.get("note", "").strip()

        try:
            nuovo_programma = _salva_upload(
                request.files.get("programma_gare"), "programmi_gare", f"programma_{gara.id}_{uuid.uuid4().hex[:10]}",
                current_app.config["ALLOWED_PDF_EXT"],
            )
            if nuovo_programma:
                # Nome file nuovo a ogni caricamento: cosi' il telefono non riusa
                # una copia vecchia in cache. Il vecchio file viene eliminato.
                vecchio_programma = gara.programma_gare_file
                gara.programma_gare_file = nuovo_programma
                if vecchio_programma and vecchio_programma != nuovo_programma:
                    _elimina_file("programmi_gare", vecchio_programma)
        except ValueError as e:
            db.session.rollback()
            flash(str(e), "danger")
            return redirect(url_for("admin.modifica_gara", gara_id=gara.id))

        db.session.commit()
        flash("Trofeo aggiornato.", "success")
        return redirect(url_for("admin.dettaglio_gara", gara_id=gara.id))

    tipi_extra_lista = [t for t in gara.lista_tipologie if t not in TIPI_GARA_BASE]
    return render_template(
        "admin/modifica_gara.html", gara=gara, tipi_gara_base=TIPI_GARA_BASE,
        tipi_extra=", ".join(tipi_extra_lista), tipi_extra_lista=tipi_extra_lista,
    )


@admin_bp.route("/gare/<int:gara_id>/elimina", methods=["POST"])
@login_required
@admin_required
def elimina_gara(gara_id):
    gara = Gara.query.get_or_404(gara_id)

    _elimina_file("programmi_gare", gara.programma_gare_file)
    QuotaTorneo.query.filter_by(gara_id=gara.id).delete()

    nome = gara.nome
    db.session.delete(gara)
    db.session.commit()
    flash(f"Trofeo {nome} eliminato.", "success")
    return redirect(url_for("admin.lista_gare"))


@admin_bp.route("/gare/<int:gara_id>/programma")
@login_required
def programma_gara(gara_id):
    gara = Gara.query.get_or_404(gara_id)
    if not gara.programma_gare_file:
        abort(404)
    cartella = os.path.join(current_app.config["UPLOAD_FOLDER"], "programmi_gare")
    scarica = request.args.get("scarica") == "1"
    nome_download = None
    if scarica:
        # Nome del file scaricato = nome e data del trofeo: sul telefono due trofei
        # diversi non finiscono piu' con lo stesso nome (e non si apre quello vecchio).
        base = secure_filename(f"programma_{gara.nome}_{gara.data.isoformat()}") or f"programma_{gara.id}"
        nome_download = f"{base}.pdf"
    risposta = make_response(send_from_directory(
        cartella, gara.programma_gare_file, as_attachment=scarica, download_name=nome_download,
    ))
    # Il PDF puo' cambiare (nuovo caricamento, trofeo eliminato e id riusato): mai in cache.
    risposta.headers["Cache-Control"] = "no-store"
    return risposta


@admin_bp.route("/gare/<int:gara_id>/programma/vedi")
@login_required
def vedi_programma_gara(gara_id):
    """Mostra il programma gare dentro una pagina dell'app (con un pulsante per tornare
    indietro), invece di aprire direttamente il PDF: altrimenti su telefono, specialmente
    da app installata, non c'e' alcun modo per tornare alla pagina della gara."""
    gara = Gara.query.get_or_404(gara_id)
    if not gara.programma_gare_file:
        abort(404)
    torna_url = request.args.get("next") or (
        url_for("admin.lista_gare") if current_user.is_admin else url_for("athlete.lista_gare")
    )
    return render_template("admin/vedi_programma_gara.html", gara=gara, torna_url=torna_url)


@admin_bp.route("/movimenti")
@login_required
@admin_required
def lista_movimenti():
    q = request.args.get("q", "").strip()
    query = MovimentoContabile.query.join(User, MovimentoContabile.atleta_id == User.id)
    if q:
        like = f"%{q}%"
        query = query.filter(
            (MovimentoContabile.causale.ilike(like))
            | (User.nome.ilike(like))
            | (User.cognome.ilike(like))
        )
    movimenti = query.order_by(MovimentoContabile.data).all()
    return render_template("admin/lista_movimenti.html", movimenti=movimenti, q=q)


@admin_bp.route("/movimenti/esporta")
@login_required
@admin_required
def esporta_movimenti():
    movimenti = MovimentoContabile.query.order_by(MovimentoContabile.data).all()

    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")
    writer.writerow(["Data", "Atleta", "Causale", "Importo (€)"])
    for m in movimenti:
        writer.writerow([
            "'" + m.data.strftime("%d/%m/%Y"),
            m.atleta.nome_completo,
            m.causale,
            f"{m.importo:.2f}",
        ])

    resp = Response(output.getvalue().encode("cp1252", errors="replace"), mimetype="text/csv")
    resp.headers["Content-Type"] = "text/csv; charset=windows-1252"
    resp.headers["Content-Disposition"] = "attachment; filename=movimenti.csv"
    return resp


@admin_bp.route("/movimenti/nuovo", methods=["GET", "POST"])
@login_required
@admin_required
def nuovo_movimento():
    atleti = User.query.filter_by(ruolo="atleta").order_by(User.cognome, User.nome).all()

    if request.method == "POST":
        movimento = MovimentoContabile(
            atleta_id=request.form["atleta_id"],
            importo=request.form["importo"],
            causale=request.form["causale"].strip(),
            registrato_da_id=current_user.id,
        )
        db.session.add(movimento)
        db.session.commit()
        flash("Movimento contabile registrato.", "success")
        return redirect(url_for("admin.lista_movimenti"))

    return render_template("admin/nuovo_movimento.html", atleti=atleti)


@admin_bp.route("/movimenti/elimina", methods=["POST"])
@login_required
@admin_required
def elimina_movimenti():
    ids = request.form.getlist("movimento_ids")
    next_url = request.form.get("next") or url_for("admin.lista_movimenti")

    if not ids:
        flash("Nessun movimento selezionato.", "warning")
        return redirect(next_url)

    eliminati = MovimentoContabile.query.filter(MovimentoContabile.id.in_(ids)).delete(
        synchronize_session=False
    )
    db.session.commit()
    flash(f"{eliminati} movimento/i eliminato/i.", "success")
    return redirect(next_url)


def _notifica_push_nuovo_messaggio(messaggio):
    """Invia una notifica push agli atleti destinatari del messaggio appena creato
    (uno solo, o tutti se e' una comunicazione generale). Non blocca l'invio del
    messaggio se le notifiche push non sono configurate o se una iscrizione e'
    scaduta/invalida: in quel caso la riga di iscrizione viene semplicemente rimossa."""
    if not current_app.config.get("VAPID_PRIVATE_KEY"):
        return  # notifiche push non configurate (manca .env): il messaggio resta salvato comunque

    if messaggio.destinatario_id:
        atleti_target = [messaggio.destinatario_id]
    else:
        atleti_target = [a.id for a in User.query.filter_by(ruolo="atleta").all()]

    iscrizioni_per_atleta = {}
    for sub in PushSubscription.query.filter(PushSubscription.atleta_id.in_(atleti_target)).all():
        iscrizioni_per_atleta.setdefault(sub.atleta_id, []).append(sub)

    anteprima = messaggio.testo if len(messaggio.testo) <= 120 else messaggio.testo[:119] + "…"

    for atleta_id, iscrizioni in iscrizioni_per_atleta.items():
        payload = json.dumps({
            "title": "Derthona Nuoto Master",
            "body": anteprima,
            "url": "/atleta/messaggi",
            "count": conta_messaggi_non_letti(atleta_id),
        })
        for sub in iscrizioni:
            try:
                webpush(
                    subscription_info={
                        "endpoint": sub.endpoint,
                        "keys": {"p256dh": sub.p256dh, "auth": sub.auth},
                    },
                    data=payload,
                    vapid_private_key=current_app.config["VAPID_PRIVATE_KEY"],
                    vapid_claims={"sub": current_app.config["VAPID_CLAIM_EMAIL"]},
                )
            except WebPushException as e:
                stato = e.response.status_code if e.response is not None else None
                if stato in (404, 410):
                    db.session.delete(sub)  # iscrizione scaduta/revocata: rimuovila
            except Exception:
                pass  # errore di rete o simili: non deve bloccare l'invio del messaggio
    db.session.commit()


@admin_bp.route("/messaggi/nuovo", methods=["GET", "POST"])
@login_required
@admin_required
def nuovo_messaggio():
    atleti = User.query.filter_by(ruolo="atleta").order_by(User.cognome, User.nome).all()

    if request.method == "POST":
        destinatario_id = request.form.get("destinatario_id") or None
        messaggio = Messaggio(
            mittente_id=current_user.id,
            destinatario_id=destinatario_id,
            testo=request.form["testo"].strip(),
        )
        db.session.add(messaggio)
        db.session.flush()

        try:
            for i, file_storage in enumerate(request.files.getlist("allegati")):
                nome_file = _salva_upload(
                    file_storage, "messaggi", f"allegato_{messaggio.id}_{i}",
                    current_app.config["ALLOWED_ALLEGATO_EXT"],
                )
                if nome_file:
                    db.session.add(MessaggioAllegato(
                        messaggio_id=messaggio.id, file_name=nome_file,
                        nome_originale=secure_filename(file_storage.filename) or file_storage.filename,
                    ))
        except ValueError as e:
            db.session.rollback()
            flash(str(e), "danger")
            return redirect(url_for("admin.nuovo_messaggio"))

        db.session.commit()
        _notifica_push_nuovo_messaggio(messaggio)
        flash("Messaggio inviato.", "success")
        return redirect(url_for("admin.dashboard"))

    return render_template("admin/nuovo_messaggio.html", atleti=atleti)


@admin_bp.route("/messaggi")
@login_required
@admin_required
def lista_messaggi():
    q = request.args.get("q", "").strip()
    vista = request.args.get("vista", "attivi")
    archiviati = db.session.query(MessaggioArchiviato.messaggio_id).filter_by(utente_id=current_user.id)

    query = Messaggio.query
    if vista == "archivio":
        query = query.filter(Messaggio.id.in_(archiviati))
    else:
        vista = "attivi"
        query = query.filter(~Messaggio.id.in_(archiviati))

    if q:
        like = f"%{q}%"
        query = query.filter(Messaggio.testo.ilike(like))
    messaggi = query.order_by(Messaggio.data.desc()).all()
    return render_template("admin/lista_messaggi.html", messaggi=messaggi, q=q, vista=vista)


@admin_bp.route("/messaggi/<int:messaggio_id>/archivia", methods=["POST"])
@login_required
@admin_required
def archivia_messaggio(messaggio_id):
    """Sposta un messaggio nel proprio archivio personale, togliendolo dalla lista
    principale: resta recuperabile e non ha alcun effetto per destinatari o altri admin."""
    messaggio = Messaggio.query.get_or_404(messaggio_id)
    if not MessaggioArchiviato.query.filter_by(
        messaggio_id=messaggio.id, utente_id=current_user.id
    ).first():
        db.session.add(MessaggioArchiviato(messaggio_id=messaggio.id, utente_id=current_user.id))
        db.session.commit()
    flash("Messaggio archiviato.", "success")
    return redirect(url_for("admin.lista_messaggi"))


@admin_bp.route("/messaggi/<int:messaggio_id>/ripristina", methods=["POST"])
@login_required
@admin_required
def ripristina_messaggio(messaggio_id):
    """Rimuove un messaggio dal proprio archivio, riportandolo nella lista principale."""
    messaggio = Messaggio.query.get_or_404(messaggio_id)
    MessaggioArchiviato.query.filter_by(
        messaggio_id=messaggio.id, utente_id=current_user.id
    ).delete()
    db.session.commit()
    flash("Messaggio ripristinato.", "success")
    return redirect(url_for("admin.lista_messaggi", vista="archivio"))


@admin_bp.route("/messaggi/<int:messaggio_id>/elimina", methods=["POST"])
@login_required
@admin_required
def elimina_messaggio(messaggio_id):
    messaggio = Messaggio.query.get_or_404(messaggio_id)
    for allegato in messaggio.allegati:
        _elimina_file("messaggi", allegato.file_name)
    db.session.delete(messaggio)
    db.session.commit()
    flash("Messaggio eliminato.", "success")
    return redirect(url_for("admin.lista_messaggi"))


@admin_bp.route("/messaggi/<int:messaggio_id>/allegato/<int:allegato_id>/vedi")
@login_required
def vedi_allegato(messaggio_id, allegato_id):
    """Mostra l'allegato dentro una pagina dell'app (con un pulsante per tornare indietro),
    invece di aprire direttamente il file: altrimenti su telefono, specialmente da app
    installata, non c'e' alcun modo per tornare alla lista messaggi."""
    messaggio = Messaggio.query.get_or_404(messaggio_id)
    allegato = MessaggioAllegato.query.filter_by(id=allegato_id, messaggio_id=messaggio_id).first_or_404()
    if not current_user.is_admin and messaggio.destinatario_id not in (None, current_user.id):
        abort(403)
    ext = allegato.file_name.rsplit(".", 1)[-1].lower() if "." in allegato.file_name else ""
    is_immagine = ext in current_app.config["ALLOWED_IMAGE_EXT"]
    torna_url = request.args.get("next") or (
        url_for("admin.lista_messaggi") if current_user.is_admin else url_for("athlete.lista_messaggi")
    )
    return render_template(
        "admin/vedi_allegato.html", messaggio=messaggio, allegato=allegato,
        is_immagine=is_immagine, torna_url=torna_url,
    )


@admin_bp.route("/messaggi/<int:messaggio_id>/allegato/<int:allegato_id>")
@login_required
def allegato_messaggio(messaggio_id, allegato_id):
    messaggio = Messaggio.query.get_or_404(messaggio_id)
    allegato = MessaggioAllegato.query.filter_by(id=allegato_id, messaggio_id=messaggio_id).first_or_404()
    if not current_user.is_admin and messaggio.destinatario_id not in (None, current_user.id):
        abort(403)
    cartella = os.path.join(current_app.config["UPLOAD_FOLDER"], "messaggi")
    as_attachment = request.args.get("download") == "1"
    return send_from_directory(cartella, allegato.file_name, as_attachment=as_attachment)


@admin_bp.route("/record")
@login_required
@admin_required
def lista_record():
    sesso = request.args.get("sesso", "M")
    if sesso not in ("M", "F"):
        sesso = "M"
    vasca = request.args.get("vasca", 25, type=int)
    if vasca not in (25, 50):
        vasca = 25
    records = RecordSocietario.query.filter_by(sesso=sesso, vasca=vasca).all()
    griglia = griglia_record(records)
    risposta = make_response(render_template("admin/record.html", griglia=griglia, sesso=sesso, vasca=vasca))
    # Alcuni browser mobile mettono in cache la pagina ignorando la query string
    # (?sesso=&vasca=), mostrando sempre la prima vista aperta anche cambiando scheda:
    # niente cache per essere sicuri che il passaggio uomini/donne e 25m/50m sia sempre visibile.
    risposta.headers["Cache-Control"] = "no-store"
    return risposta


@admin_bp.route("/record/<sesso>/<int:vasca>/<stile>/<int:distanza>/<categoria>/modifica", methods=["GET", "POST"])
@login_required
@admin_required
def modifica_record(sesso, vasca, stile, distanza, categoria):
    if sesso not in ("M", "F") or stile not in STILI_CODICI or categoria not in CATEGORIE_RECORD:
        abort(404)

    record = RecordSocietario.query.filter_by(
        sesso=sesso, vasca=vasca, stile=stile, distanza=distanza, categoria=categoria
    ).first()

    if request.method == "POST":
        tempo = (request.form.get("tempo") or "").strip()
        nome = (request.form.get("nome") or "").strip()
        data_valore = _parsa_data(request.form.get("data"))
        evento = (request.form.get("evento") or "").strip() or None

        if not tempo or not nome:
            flash("Inserisci sia il tempo che il nome per salvare il record.", "danger")
            return redirect(url_for(
                "admin.modifica_record", sesso=sesso, vasca=vasca, stile=stile,
                distanza=distanza, categoria=categoria,
            ))

        if record:
            record.tempo = tempo
            record.nome = nome
            record.data = data_valore
            record.evento = evento
        else:
            db.session.add(RecordSocietario(
                sesso=sesso, vasca=vasca, stile=stile, distanza=distanza, categoria=categoria,
                tempo=tempo, nome=nome, data=data_valore, evento=evento,
            ))
        db.session.commit()
        flash("Record salvato.", "success")
        return redirect(url_for("admin.lista_record", sesso=sesso, vasca=vasca))

    return render_template(
        "admin/modifica_record.html", record=record, sesso=sesso, vasca=vasca,
        stile=stile, stile_nome=STILI_NOMI[stile], distanza=distanza, categoria=categoria,
    )


@admin_bp.route("/record/<sesso>/<int:vasca>/<stile>/<int:distanza>/<categoria>/elimina", methods=["POST"])
@login_required
@admin_required
def elimina_record(sesso, vasca, stile, distanza, categoria):
    record = RecordSocietario.query.filter_by(
        sesso=sesso, vasca=vasca, stile=stile, distanza=distanza, categoria=categoria
    ).first_or_404()
    db.session.delete(record)
    db.session.commit()
    flash("Record eliminato.", "success")
    return redirect(url_for("admin.lista_record", sesso=sesso, vasca=vasca))
