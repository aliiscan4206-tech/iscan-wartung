import streamlit as st
import sqlite3
from datetime import date, datetime, timedelta
import os, io, csv, zipfile, base64, hashlib

import qrcode
from PIL import Image
from streamlit_drawable_canvas import st_canvas
from streamlit_qrcode_scanner import qrcode_scanner

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas as pdfcanvas
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader

DB_PATH = "iscan_service.db"
OUT_DIR = "exports"
os.makedirs(OUT_DIR, exist_ok=True)

# ---------------------------
# Helpers
# ---------------------------
def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def today():
    return date.today()

def parse_iso(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s).date()
    except Exception:
        return None

def calc_due(last_date: date | None, interval_days: int = 365):
    if last_date is None:
        return None
    return last_date + timedelta(days=int(interval_days))

def sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()

def b64_png_from_pil(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("utf-8")

def pil_from_b64(b64s: str):
    if not b64s:
        return None
    try:
        data = base64.b64decode(b64s.encode("utf-8"))
        return Image.open(io.BytesIO(data)).convert("RGBA")
    except Exception:
        return None

def make_qr_b64(text: str) -> str:
    qr = qrcode.QRCode(box_size=6, border=2)
    qr.add_data(text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    return b64_png_from_pil(img)

def ok_text(v: int):
    return "OK" if int(v) == 1 else "NICHT OK"

# ---------------------------
# DB
# ---------------------------
def conn():
    return sqlite3.connect(DB_PATH, check_same_thread=False)

def fetch_all(q, p=()):
    c = conn()
    cur = c.cursor()
    cur.execute(q, p)
    rows = cur.fetchall()
    c.close()
    return rows

def fetch_one(q, p=()):
    r = fetch_all(q, p)
    return r[0] if r else None

def execq(q, p=()):
    c = conn()
    cur = c.cursor()
    cur.execute(q, p)
    c.commit()
    lid = cur.lastrowid
    c.close()
    return lid

def init_db():
    c = conn()
    cur = c.cursor()

    cur.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        role TEXT NOT NULL,            -- admin / office / tech
        pin_hash TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS objekte (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        adresse TEXT NOT NULL,
        ansprechpartner TEXT,
        telefon TEXT,
        email TEXT,
        notizen TEXT,
        created_at TEXT NOT NULL,
        created_by TEXT NOT NULL
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS wohnungen (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        objekt_id INTEGER NOT NULL,
        we_nummer TEXT,
        etage TEXT,
        tuer TEXT,
        nutzer_name TEXT,
        nutzer_tel TEXT,
        nutzer_email TEXT,
        notizen TEXT,
        created_at TEXT NOT NULL,
        created_by TEXT NOT NULL,
        FOREIGN KEY(objekt_id) REFERENCES objekte(id)
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS devices (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        wohnung_id INTEGER NOT NULL,
        device_type TEXT NOT NULL,            -- RAUCHMELDER / WASSERZAEHLER / WAERMEZAEHLER / HKV / SONSTIGES
        standort TEXT NOT NULL,
        hersteller TEXT,
        modell TEXT,
        seriennummer TEXT,
        montage_datum TEXT,
        austausch_datum TEXT,
        intervall_tage INTEGER NOT NULL DEFAULT 365,
        notizen TEXT,
        created_at TEXT NOT NULL,
        created_by TEXT NOT NULL,
        FOREIGN KEY(wohnung_id) REFERENCES wohnungen(id)
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS maint (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        device_id INTEGER NOT NULL,
        datum TEXT NOT NULL,
        techniker TEXT NOT NULL,

        -- universal checklist bits (mainly for smoke alarms, but usable for all):
        zugang_ok INTEGER NOT NULL,
        sicht_ok INTEGER NOT NULL,
        test_ok INTEGER NOT NULL,
        sauber_ok INTEGER NOT NULL,
        batterie_ok INTEGER NOT NULL,
        alarm_ok INTEGER NOT NULL,

        status TEXT NOT NULL,                  -- OK / MAENGEL / AUSTAUSCH / KEIN_ZUTRITT / NACHTERMIN
        grund TEXT,
        maengel TEXT,
        massnahmen TEXT,

        unterschrift_name TEXT,
        unterschrift_b64 TEXT,

        created_at TEXT NOT NULL,
        created_by TEXT NOT NULL,

        FOREIGN KEY(device_id) REFERENCES devices(id)
    )
    """)

    cur.execute("""
    CREATE TABLE IF NOT EXISTS visits (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        objekt_id INTEGER NOT NULL,
        wohnung_id INTEGER NOT NULL,
        datum TEXT NOT NULL,
        techniker TEXT NOT NULL,
        result TEXT NOT NULL,          -- ERLEDIGT / KEIN_ZUTRITT / NACHTERMIN
        grund TEXT,
        note TEXT,
        created_at TEXT NOT NULL,
        created_by TEXT NOT NULL,
        FOREIGN KEY(objekt_id) REFERENCES objekte(id),
        FOREIGN KEY(wohnung_id) REFERENCES wohnungen(id)
    )
    """)

    # seed admin if none
    if not fetch_one("SELECT id FROM users LIMIT 1"):
        execq("INSERT INTO users(username, role, pin_hash, active, created_at) VALUES(?,?,?,?,?)",
              ("admin", "admin", sha("1234"), 1, now_str()))

    c.commit()
    c.close()

# ---------------------------
# PDF
# ---------------------------
def pdf_maintenance(path, objekt, wohnung, device, maint_row, qr_b64=None):
    """
    objekt: row from objekte
    wohnung: row from wohnungen
    device: row from devices
    maint_row: row from maint
    """
    can = pdfcanvas.Canvas(path, pagesize=A4)
    W, H = A4

    def t(x, y, s, size=10):
        can.setFont("Helvetica", size)
        can.drawString(x*mm, H - y*mm, str(s))

    # header
    t(15, 18, "Wartungsprotokoll (Iscan Service)", 14)
    can.setLineWidth(0.5)
    can.line(15*mm, H-22*mm, 195*mm, H-22*mm)

    # QR
    if qr_b64:
        img = pil_from_b64(qr_b64)
        if img:
            tmp = io.BytesIO()
            img.save(tmp, format="PNG")
            tmp.seek(0)
            can.drawImage(ImageReader(tmp), 170*mm, H-50*mm, width=25*mm, height=25*mm, mask="auto")

    # Objekt/Wohnung
    t(15, 35, f"Objekt: {objekt[1]}")
    t(15, 42, f"Adresse: {objekt[2]}")
    t(15, 49, f"Ansprechpartner: {objekt[3] or '-'} | Tel: {objekt[4] or '-'} | E-Mail: {objekt[5] or '-'}")
    t(15, 62, f"Wohnung: ID {wohnung[0]} | WE {wohnung[2] or '-'} | {wohnung[3] or '-'} | {wohnung[4] or '-'}")
    t(15, 69, f"Nutzer: {wohnung[5] or '-'} | Tel: {wohnung[6] or '-'} | E-Mail: {wohnung[7] or '-'}")

    # Device
    t(15, 85, "Gerät", 12)
    can.line(15*mm, H-88*mm, 195*mm, H-88*mm)
    t(15, 98, f"Gerät-ID: {device[0]} | Typ: {device[2]} | Standort: {device[3]}")
    t(15, 105, f"Hersteller/Modell: {device[4] or '-'} / {device[5] or '-'}")
    t(15, 112, f"Seriennummer: {device[6] or '-'}")
    t(15, 119, f"Montage: {device[7] or '-'} | Austausch: {device[8] or '-'} | Intervall: {device[9]} Tage")

    # Maint
    t(15, 142, "Wartung", 12)
    can.line(15*mm, H-145*mm, 195*mm, H-145*mm)

    t(15, 156, f"Datum: {maint_row[2]} | Techniker: {maint_row[3]} | Status: {maint_row[10]}")
    if maint_row[11]:
        t(15, 163, f"Grund: {maint_row[11]}")
        y0 = 173
    else:
        y0 = 166

    t(15, y0,   f"Zugang: {ok_text(maint_row[4])}")
    t(15, y0+7, f"Sichtprüfung: {ok_text(maint_row[5])} | Funktionstest: {ok_text(maint_row[6])}")
    t(15, y0+14,f"Sauberkeit: {ok_text(maint_row[7])} | Batterie: {ok_text(maint_row[8])} | Alarm: {ok_text(maint_row[9])}")

    t(15, y0+29, "Mängel:")
    t(15, y0+36, (maint_row[12] or "-")[:120])
    t(15, y0+49, "Maßnahmen:")
    t(15, y0+56, (maint_row[13] or "-")[:120])

    # signature
    t(15, 248, f"Unterschrift (Name): {maint_row[14] or '-'}")
    t(15, 258, f"Erstellt am: {maint_row[16]} | Erstellt von: {maint_row[17]}")

    sign_b64 = maint_row[15]
    if sign_b64:
        img = pil_from_b64(sign_b64)
        if img:
            tmp = io.BytesIO()
            img.save(tmp, format="PNG")
            tmp.seek(0)
            can.drawImage(ImageReader(tmp), 130*mm, 20*mm, width=60*mm, height=25*mm, mask="auto")
            can.setFont("Helvetica", 8)
            can.drawString(130*mm, 47*mm, "Unterschrift (gezeichnet)")

    can.setFont("Helvetica", 8)
    can.drawRightString(195*mm, 12*mm, "Iscan Service – Dokumentation")
    can.showPage()
    can.save()

def pdf_no_access(path, objekt, wohnung, techniker, grund, note, ts):
    can = pdfcanvas.Canvas(path, pagesize=A4)
    W, H = A4

    def t(x, y, s, size=11):
        can.setFont("Helvetica", size)
        can.drawString(x*mm, H - y*mm, str(s))

    t(15, 20, "Protokoll – Zutritt nicht möglich (Iscan Service)", 14)
    can.setLineWidth(0.5)
    can.line(15*mm, H-24*mm, 195*mm, H-24*mm)

    t(15, 40, f"Zeitpunkt: {ts}")
    t(15, 50, f"Techniker: {techniker}")

    t(15, 70, f"Objekt: {objekt[1]}")
    t(15, 80, f"Adresse: {objekt[2]}")

    t(15, 100, f"Wohnung: ID {wohnung[0]} | WE {wohnung[2] or '-'} | {wohnung[3] or '-'} | {wohnung[4] or '-'}")
    t(15, 110, f"Nutzer: {wohnung[5] or '-'}")

    t(15, 140, "Grund:")
    t(15, 150, grund or "-")

    t(15, 175, "Notiz:")
    t(15, 185, (note or "-")[:120])

    can.setFont("Helvetica", 9)
    can.drawRightString(195*mm, 12*mm, "Iscan Service – Zutrittsdokumentation")
    can.showPage()
    can.save()

# ---------------------------
# Auth
# ---------------------------
def login_ui():
    st.sidebar.subheader("Login")
    u = st.sidebar.text_input("Benutzername", value="admin")
    pin = st.sidebar.text_input("PIN", type="password", value="1234")

    if st.sidebar.button("Einloggen", type="primary"):
        row = fetch_one("SELECT username, role, pin_hash, active FROM users WHERE username=?", (u,))
        if not row:
            st.sidebar.error("Unbekannter Benutzer.")
            return False
        if row[3] != 1:
            st.sidebar.error("Benutzer deaktiviert.")
            return False
        if sha(pin) != row[2]:
            st.sidebar.error("Falsche PIN.")
            return False

        st.session_state["user"] = row[0]
        st.session_state["role"] = row[1]
        st.sidebar.success(f"Eingeloggt als {row[0]} ({row[1]})")
        return True

    return "user" in st.session_state

def require_login():
    if "user" not in st.session_state:
        st.warning("Bitte einloggen (Sidebar).")
        st.stop()

def role():
    return st.session_state.get("role", "")

# ---------------------------
# App
# ---------------------------
st.set_page_config(page_title="Iscan Service – Wartungssystem", layout="wide")
init_db()

st.title("Iscan Service – Wartungssystem (All-in-One)")
st.caption("Objekte • Wohnungen • Geräte • 365-Tage Fälligkeit • Begehungsliste • QR-Scan • Unterschrift • PDF • CSV")

logged = login_ui()
require_login()

USER = st.session_state["user"]

with st.sidebar:
    st.divider()
    warn_days = st.number_input("Warnung (Tage vor Fälligkeit)", 0, 365, 30)
    st.caption("QR-Scan am Handy benötigt HTTPS (Tunnel).")
    if st.button("Logout"):
        st.session_state.clear()
        st.rerun()

tabs = st.tabs([
    "Dashboard",
    "Begehungsliste",
    "QR-Scan",
    "Objekte",
    "Wohnungen",
    "Geräte",
    "Wartung",
    "Export / Rechnung",
    "Admin"
])

# ---------------------------
# Dashboard
# ---------------------------
with tabs[0]:
    st.subheader("Dashboard – Fälligkeiten (365 Tage rollierend)")
    rows = fetch_all("""
        SELECT
            o.id, o.name,
            w.id, w.we_nummer, w.nutzer_name,
            d.id, d.device_type, d.standort, COALESCE(d.intervall_tage,365),
            (SELECT datum FROM maint m WHERE m.device_id=d.id ORDER BY m.datum DESC, m.id DESC LIMIT 1) AS last_datum,
            (SELECT status FROM maint m WHERE m.device_id=d.id ORDER BY m.datum DESC, m.id DESC LIMIT 1) AS last_status
        FROM devices d
        JOIN wohnungen w ON w.id=d.wohnung_id
        JOIN objekte o ON o.id=w.objekt_id
        ORDER BY o.name, w.id, d.id
    """)

    data = []
    tdy = today()
    for oid, oname, wid, we, nutzer, did, dtype, standort, interval_days, last_datum, last_status in rows:
        ld = parse_iso(last_datum)
        due = calc_due(ld, interval_days) if ld else None
        days_left = (due - tdy).days if due else None
        data.append({
            "Objekt": oname,
            "WE": we or "-",
            "Nutzer": nutzer or "-",
            "Gerät-ID": did,
            "Typ": dtype,
            "Standort": standort,
            "Intervall": int(interval_days),
            "Letzte Wartung": last_datum or "—",
            "Letzter Status": last_status or "—",
            "Nächste Fälligkeit": due.isoformat() if due else "—",
            "Tage": ("—" if days_left is None else days_left)
        })

    overdue = [d for d in data if isinstance(d["Tage"], int) and d["Tage"] < 0]
    warning = [d for d in data if isinstance(d["Tage"], int) and 0 <= d["Tage"] <= warn_days]
    never = [d for d in data if d["Letzte Wartung"] == "—"]

    c1, c2, c3 = st.columns(3)
    c1.metric("Überfällig", len(overdue))
    c2.metric(f"Fällig in ≤ {warn_days} Tagen", len(warning))
    c3.metric("Noch nie gewartet", len(never))

    def sk(d):
        if d["Letzte Wartung"] == "—":
            return (0, 999999)
        if isinstance(d["Tage"], int):
            return (1, d["Tage"])
        return (2, 999999)

    st.dataframe(sorted(data, key=sk), use_container_width=True)

# ---------------------------
# Begehungsliste
# ---------------------------
with tabs[1]:
    st.subheader("Begehungsliste pro Objekt")
    obj = fetch_all("SELECT id, name FROM objekte ORDER BY name")
    if not obj:
        st.info("Bitte zuerst ein Objekt anlegen.")
    else:
        obj_map = {f"{o[1]} (#{o[0]})": o[0] for o in obj}
        obj_label = st.selectbox("Objekt", list(obj_map.keys()))
        objekt_id = obj_map[obj_label]

        tech = st.text_input("Techniker", value=USER)

        wohns = fetch_all("""
            SELECT id, we_nummer, etage, tuer, nutzer_name
            FROM wohnungen
            WHERE objekt_id=?
            ORDER BY CAST(we_nummer AS INTEGER), we_nummer, id
        """, (objekt_id,))

        if not wohns:
            st.warning("Keine Wohnungen in diesem Objekt.")
        else:
            st.caption("Tip: Scanne Wohnung-QR → springt schneller zur richtigen Wohnung.")
            for wid, we, et, tu, nutz in wohns:
                # compute apartment status summary
                devs = fetch_all("SELECT id, device_type, standort, intervall_tage FROM devices WHERE wohnung_id=? ORDER BY id", (wid,))
                due_state = "OK"
                due_info = []
                for did, dtype, stnd, iv in devs:
                    last = fetch_one("SELECT datum FROM maint WHERE device_id=? ORDER BY datum DESC, id DESC LIMIT 1", (did,))
                    ld = parse_iso(last[0]) if last else None
                    due = calc_due(ld, iv or 365) if ld else None
                    if not ld:
                        due_state = "NIE"
                        due_info.append(f"{dtype}#{did}: nie")
                    else:
                        days_left = (due - today()).days if due else 999999
                        if days_left < 0:
                            due_state = "ÜBERFÄLLIG"
                        elif days_left <= warn_days and due_state not in ["ÜBERFÄLLIG"]:
                            due_state = "BALD"
                        due_info.append(f"{dtype}#{did}: {days_left}T")

                last_visit = fetch_one("""
                    SELECT datum, result, grund
                    FROM visits
                    WHERE wohnung_id=?
                    ORDER BY datum DESC, id DESC
                    LIMIT 1
                """, (wid,))

                with st.expander(f"Wohnung #{wid} | WE {we or '-'} | {et or '-'} | {tu or '-'} | {nutz or '-'}  —  Status: {due_state}", expanded=False):
                    st.caption("Geräte: " + (", ".join(due_info) if due_info else "keine Geräte"))

                    colA, colB, colC, colD = st.columns([1,1,1,2])
                    with colA:
                        if st.button("✅ erledigt", key=f"done_{wid}"):
                            execq("""
                                INSERT INTO visits(objekt_id, wohnung_id, datum, techniker, result, grund, note, created_at, created_by)
                                VALUES(?,?,?,?,?,?,?,?,?)
                            """, (objekt_id, wid, now_str(), tech, "ERLEDIGT", "", "", now_str(), USER))
                            st.success("Begehung als erledigt gespeichert.")
                            st.rerun()
                    with colB:
                        if st.button("🚪 kein Zutritt", key=f"noacc_{wid}"):
                            st.session_state["noacc_wid"] = wid
                            st.session_state["noacc_objid"] = objekt_id
                    with colC:
                        if st.button("🔁 Nachtermin", key=f"re_{wid}"):
                            execq("""
                                INSERT INTO visits(objekt_id, wohnung_id, datum, techniker, result, grund, note, created_at, created_by)
                                VALUES(?,?,?,?,?,?,?,?,?)
                            """, (objekt_id, wid, now_str(), tech, "NACHTERMIN", "Nachtermin erforderlich", "", now_str(), USER))
                            st.success("Nachtermin gespeichert.")
                            st.rerun()
                    with colD:
                        st.write("Letzter Besuch:", last_visit[0] if last_visit else "—", "|", last_visit[1] if last_visit else "—", "|", last_visit[2] if last_visit else "")

            # Kein Zutritt dialog
            if "noacc_wid" in st.session_state and st.session_state.get("noacc_objid") == objekt_id:
                wid = st.session_state["noacc_wid"]
                st.divider()
                st.subheader(f"🚪 Kein Zutritt – Wohnung #{wid}")
                grund = st.selectbox("Grund", [
                    "Mieter nicht angetroffen",
                    "Zutritt verweigert",
                    "Klingel/Telefon defekt",
                    "Wohnung nicht zugänglich",
                    "Sonstiges"
                ], key="noacc_reason")
                note = st.text_area("Notiz", key="noacc_note")
                if st.button("Speichern + PDF erstellen", type="primary"):
                    execq("""
                        INSERT INTO visits(objekt_id, wohnung_id, datum, techniker, result, grund, note, created_at, created_by)
                        VALUES(?,?,?,?,?,?,?,?,?)
                    """, (objektekt_id:=objekt_id, wid, now_str(), tech, "KEIN_ZUTRITT", grund, note, now_str(), USER))

                    objekt = fetch_one("SELECT * FROM objekte WHERE id=?", (objekt_id,))
                    wohnung = fetch_one("SELECT * FROM wohnungen WHERE id=?", (wid,))
                    pdf_path = os.path.join(OUT_DIR, f"kein_zutritt_obj{objekt_id}_whg{wid}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.pdf")
                    pdf_no_access(pdf_path, objekt, wohnung, tech, grund, note, now_str())

                    with open(pdf_path, "rb") as f:
                        st.download_button("PDF herunterladen", data=f, file_name=os.path.basename(pdf_path), mime="application/pdf")
                    st.success("Kein-Zutritt gespeichert + PDF erstellt.")
                    st.session_state.pop("noacc_wid", None)
                    st.session_state.pop("noacc_objid", None)
                    st.rerun()

# ---------------------------
# QR-Scan
# ---------------------------
with tabs[2]:
    st.subheader("QR-Scan (Handy-Kamera)")
    st.caption("QR-Inhalt: wohnung:<id> oder device:<id>")
    qr = qrcode_scanner(key="qrscan_allinone")

    if qr:
        raw = str(qr).strip()
        st.success(f"Gelesen: {raw}")

        target = None
        tid = None
        if raw.lower().startswith("wohnung:"):
            target = "wohnung"
            try:
                tid = int(raw.split(":",1)[1].strip())
            except:
                tid = None
        elif raw.lower().startswith("device:"):
            target = "device"
            try:
                tid = int(raw.split(":",1)[1].strip())
            except:
                tid = None

        if not target or tid is None:
            st.error("QR-Format falsch. Erwartet wohnung:<id> oder device:<id>")
        else:
            if target == "wohnung":
                w = fetch_one("""
                    SELECT w.id, w.objekt_id, o.name, w.we_nummer, w.etage, w.tuer, w.nutzer_name
                    FROM wohnungen w JOIN objekte o ON o.id=w.objekt_id
                    WHERE w.id=?
                """, (tid,))
                if not w:
                    st.error("Wohnung nicht gefunden.")
                else:
                    st.session_state["qr_wohnung_id"] = w[0]
                    st.session_state["qr_objekt_id"] = w[1]
                    st.info(f"Wohnung #{w[0]} gewählt (Objekt: {w[2]}). Öffne Tab „Wartung“ oder „Geräte“.")
            else:
                d = fetch_one("""
                    SELECT d.id, d.wohnung_id, w.objekt_id, o.name, d.device_type, d.standort
                    FROM devices d
                    JOIN wohnungen w ON w.id=d.wohnung_id
                    JOIN objekte o ON o.id=w.objekt_id
                    WHERE d.id=?
                """, (tid,))
                if not d:
                    st.error("Gerät nicht gefunden.")
                else:
                    st.session_state["qr_device_id"] = d[0]
                    st.session_state["qr_wohnung_id"] = d[1]
                    st.session_state["qr_objekt_id"] = d[2]
                    st.success(f"Gerät #{d[0]} gewählt ({d[4]} – {d[5]}). Öffne Tab „Wartung“.")

# ---------------------------
# Objekte
# ---------------------------
with tabs[3]:
    st.subheader("Objekte")
    col1, col2 = st.columns([1,1])

    with col1:
        st.markdown("### Neues Objekt")
        name = st.text_input("Objektname*", key="o_name")
        adr = st.text_area("Adresse*", key="o_adr")
        ap = st.text_input("Ansprechpartner", key="o_ap")
        tel = st.text_input("Telefon", key="o_tel")
        email = st.text_input("E-Mail", key="o_mail")
        notes = st.text_area("Notizen", key="o_notes")
        if st.button("Objekt speichern", type="primary"):
            if not name or not adr:
                st.error("Bitte Objektname und Adresse ausfüllen.")
            else:
                execq("""INSERT INTO objekte(name, adresse, ansprechpartner, telefon, email, notizen, created_at, created_by)
                         VALUES(?,?,?,?,?,?,?,?)""",
                      (name, adr, ap, tel, email, notes, now_str(), USER))
                st.success("Objekt gespeichert.")
                st.rerun()

    with col2:
        st.markdown("### Liste")
        lst = fetch_all("SELECT id, name, adresse FROM objekte ORDER BY id DESC")
        if not lst:
            st.info("Noch keine Objekte.")
        else:
            for oid, on, oa in lst:
                st.write(f"**#{oid} – {on}**")
                st.caption(oa)
                st.divider()

# ---------------------------
# Wohnungen
# ---------------------------
with tabs[4]:
    st.subheader("Wohnungen")
    obj = fetch_all("SELECT id, name FROM objekte ORDER BY name")
    if not obj:
        st.info("Bitte zuerst ein Objekt anlegen.")
    else:
        obj_map = {f"{o[1]} (#{o[0]})": o[0] for o in obj}
        pre_obj = st.session_state.get("qr_objekt_id")
        obj_keys = list(obj_map.keys())
        obj_idx = 0
        if pre_obj:
            for i,k in enumerate(obj_keys):
                if obj_map[k] == pre_obj:
                    obj_idx = i
                    break
        obj_label = st.selectbox("Objekt", obj_keys, index=obj_idx)
        objekt_id = obj_map[obj_label]

        col1, col2 = st.columns([1,1])
        with col1:
            st.markdown("### Neue Wohnung")
            we = st.text_input("WE-Nummer", key="w_we")
            et = st.text_input("Etage", key="w_et")
            tu = st.text_input("Tür/Lage", key="w_tu")
            nutz = st.text_input("Nutzer", key="w_n")
            nt = st.text_input("Nutzer Telefon", key="w_nt")
            ne = st.text_input("Nutzer E-Mail", key="w_ne")
            notes = st.text_area("Notizen", key="w_notes")
            if st.button("Wohnung speichern", type="primary"):
                execq("""INSERT INTO wohnungen(objekt_id, we_nummer, etage, tuer, nutzer_name, nutzer_tel, nutzer_email, notizen, created_at, created_by)
                         VALUES(?,?,?,?,?,?,?,?,?,?)""",
                      (objekt_id, we, et, tu, nutz, nt, ne, notes, now_str(), USER))
                st.success("Wohnung gespeichert.")
                st.rerun()

        with col2:
            st.markdown("### Wohnungen im Objekt")
            ws = fetch_all("""SELECT id, we_nummer, etage, tuer, nutzer_name FROM wohnungen WHERE objekt_id=? ORDER BY id DESC""", (objekt_id,))
            if not ws:
                st.info("Keine Wohnungen.")
            else:
                for wid, we, et, tu, nutz in ws:
                    st.write(f"**Wohnung #{wid} – WE {we or '-'} – {et or '-'} / {tu or '-'} – {nutz or '-'}**")
                    qr_b64 = make_qr_b64(f"wohnung:{wid}")
                    img = pil_from_b64(qr_b64)
                    if img:
                        st.image(img, width=140, caption=f"QR: wohnung:{wid}")
                    st.divider()

# ---------------------------
# Geräte
# ---------------------------
with tabs[5]:
    st.subheader("Geräte")
    obj = fetch_all("SELECT id, name FROM objekte ORDER BY name")
    if not obj:
        st.info("Bitte zuerst ein Objekt anlegen.")
    else:
        obj_map = {f"{o[1]} (#{o[0]})": o[0] for o in obj}
        pre_obj = st.session_state.get("qr_objekt_id")
        obj_keys = list(obj_map.keys())
        obj_idx = 0
        if pre_obj:
            for i,k in enumerate(obj_keys):
                if obj_map[k] == pre_obj:
                    obj_idx = i
                    break
        obj_label = st.selectbox("Objekt", obj_keys, index=obj_idx, key="dev_obj")
        objekt_id = obj_map[obj_label]

        ws = fetch_all("SELECT id, we_nummer, etage, tuer, nutzer_name FROM wohnungen WHERE objekt_id=? ORDER BY id DESC", (objekt_id,))
        if not ws:
            st.warning("Keine Wohnungen.")
        else:
            w_map = {f"Wohnung #{w[0]} – WE {w[1] or '-'} ({w[2] or '-'}/{w[3] or '-'}) – {w[4] or '-'}": w[0] for w in ws}
            pre_w = st.session_state.get("qr_wohnung_id")
            w_keys = list(w_map.keys())
            w_idx = 0
            if pre_w:
                for i,k in enumerate(w_keys):
                    if w_map[k] == pre_w:
                        w_idx = i
                        break
            w_label = st.selectbox("Wohnung", w_keys, index=w_idx, key="dev_w")
            wohn_id = w_map[w_label]

            col1, col2 = st.columns([1,1])
            with col1:
                st.markdown("### Neues Gerät")
                dtype = st.selectbox("Gerätetyp", ["RAUCHMELDER", "WASSERZAEHLER", "WAERMEZAEHLER", "HKV", "SONSTIGES"])
                standort = st.text_input("Standort*", placeholder="z.B. Flur Decke")
                hersteller = st.text_input("Hersteller")
                modell = st.text_input("Modell/Typ")
                sn = st.text_input("Seriennummer")
                mont = st.date_input("Montage-Datum", value=today())
                aust = st.text_input("Austausch-Datum (optional)", placeholder="YYYY-MM-DD")
                interval = st.number_input("Intervall (Tage)", 30, 730, 365)
                notes = st.text_area("Notizen")

                if st.button("Gerät speichern", type="primary"):
                    if not standort:
                        st.error("Standort ist Pflicht.")
                    else:
                        execq("""INSERT INTO devices(wohnung_id, device_type, standort, hersteller, modell, seriennummer,
                                 montage_datum, austausch_datum, intervall_tage, notizen, created_at, created_by)
                                 VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                              (wohn_id, dtype, standort, hersteller, modell, sn,
                               mont.isoformat(), aust, int(interval), notes, now_str(), USER))
                        st.success("Gerät gespeichert.")
                        st.rerun()

            with col2:
                st.markdown("### Geräte in der Wohnung (inkl. QR)")
                ds = fetch_all("""SELECT id, device_type, standort, hersteller, modell, seriennummer, intervall_tage
                                 FROM devices WHERE wohnung_id=? ORDER BY id DESC""", (wohn_id,))
                if not ds:
                    st.info("Keine Geräte.")
                else:
                    for did, dtype, stnd, he, mo, sn, iv in ds:
                        st.write(f"**Gerät #{did} – {dtype} – {stnd}**")
                        st.caption(f"{he or '-'} {mo or '-'} | SN: {sn or '-'} | Intervall: {iv} Tage")
                        qr_b64 = make_qr_b64(f"device:{did}")
                        img = pil_from_b64(qr_b64)
                        if img:
                            st.image(img, width=140, caption=f"QR: device:{did}")
                        st.divider()

# ---------------------------
# Wartung (auto from QR)
# ---------------------------
with tabs[6]:
    st.subheader("Wartung erfassen (mit Unterschrift)")

    pre_device = st.session_state.get("qr_device_id")
    pre_obj = st.session_state.get("qr_objekt_id")
    pre_w = st.session_state.get("qr_wohnung_id")

    obj = fetch_all("SELECT id, name FROM objekte ORDER BY name")
    if not obj:
        st.info("Bitte zuerst ein Objekt anlegen.")
    else:
        obj_map = {f"{o[1]} (#{o[0]})": o[0] for o in obj}
        obj_keys = list(obj_map.keys())
        obj_idx = 0
        if pre_obj:
            for i,k in enumerate(obj_keys):
                if obj_map[k] == pre_obj:
                    obj_idx = i
                    break
        obj_label = st.selectbox("Objekt", obj_keys, index=obj_idx, key="m_obj")
        objekt_id = obj_map[obj_label]

        ws = fetch_all("SELECT id, we_nummer, etage, tuer, nutzer_name FROM wohnungen WHERE objekt_id=? ORDER BY id DESC", (objekt_id,))
        if not ws:
            st.warning("Keine Wohnungen.")
        else:
            w_map = {f"Wohnung #{w[0]} – WE {w[1] or '-'} ({w[2] or '-'}/{w[3] or '-'}) – {w[4] or '-'}": w[0] for w in ws}
            w_keys = list(w_map.keys())
            w_idx = 0
            if pre_w:
                for i,k in enumerate(w_keys):
                    if w_map[k] == pre_w:
                        w_idx = i
                        break
            w_label = st.selectbox("Wohnung", w_keys, index=w_idx, key="m_w")
            wohn_id = w_map[w_label]

            ds = fetch_all("""SELECT id, device_type, standort, hersteller, modell, seriennummer
                             FROM devices WHERE wohnung_id=? ORDER BY id DESC""", (wohn_id,))
            if not ds:
                st.warning("Keine Geräte in dieser Wohnung.")
            else:
                d_map = {f"Gerät #{d[0]} – {d[1]} – {d[2]}": d[0] for d in ds}
                d_keys = list(d_map.keys())
                d_idx = 0
                if pre_device:
                    for i,k in enumerate(d_keys):
                        if d_map[k] == pre_device:
                            d_idx = i
                            break
                d_label = st.selectbox("Gerät", d_keys, index=d_idx, key="m_d")
                device_id = d_map[d_label]

                # show last maintenance
                last = fetch_one("""SELECT datum, status, techniker FROM maint WHERE device_id=? ORDER BY datum DESC, id DESC LIMIT 1""", (device_id,))
                if last:
                    st.info(f"Letzte Wartung: {last[0]} | Status: {last[1]} | Techniker: {last[2]}")
                else:
                    st.warning("Noch keine Wartung für dieses Gerät.")

                st.markdown("### Prüfpunkte (schnell am Handy)")
                c1, c2, c3 = st.columns(3)
                with c1:
                    d = st.date_input("Datum", value=today(), key="m_date")
                    tech = st.text_input("Techniker", value=USER, key="m_tech")
                    sign_name = st.text_input("Unterschrift (Name)", placeholder="Mieter oder Techniker", key="m_signname")
                with c2:
                    zugang = st.checkbox("Zugang/Termin ok", value=True, key="m_z")
                    sicht = st.checkbox("Sichtprüfung ok", value=True, key="m_si")
                    test = st.checkbox("Test ok", value=True, key="m_te")
                with c3:
                    sauber = st.checkbox("Sauberkeit ok", value=True, key="m_sa")
                    batt = st.checkbox("Batterie ok", value=True, key="m_ba")
                    alarm = st.checkbox("Alarm ok", value=True, key="m_al")

                maengel = st.text_area("Mängel", placeholder="z.B. defekt, verschmutzt, nicht erreichbar…", key="m_mg")
                mass = st.text_area("Maßnahmen", placeholder="z.B. gereinigt, getauscht, Nachtermin…", key="m_ms")

                st.markdown("### Status / Grund")
                status = st.selectbox("Status", ["OK", "MAENGEL", "AUSTAUSCH", "KEIN_ZUTRITT", "NACHTERMIN"], key="m_status")
                grund = st.text_input("Grund (optional)", placeholder="z.B. Mieter nicht angetroffen", key="m_gr")

                st.markdown("### Unterschrift zeichnen (optional)")
                canv = st_canvas(
                    fill_color="rgba(255,255,255,0)",
                    stroke_width=3,
                    stroke_color="#000000",
                    background_color="#FFFFFF",
                    height=180,
                    width=600,
                    drawing_mode="freedraw",
                    key="m_canvas"
                )
                sign_b64 = None
                if canv.image_data is not None:
                    img = Image.fromarray((canv.image_data).astype("uint8")).convert("RGBA")
                    if img.getbbox():
                        sign_b64 = b64_png_from_pil(img)

                if st.button("Wartung speichern + PDF", type="primary"):
                    # If status says no access, store visit too (begehungsliste)
                    if status in ["KEIN_ZUTRITT", "NACHTERMIN"]:
                        execq("""INSERT INTO visits(objekt_id, wohnung_id, datum, techniker, result, grund, note, created_at, created_by)
                                 VALUES(?,?,?,?,?,?,?,?,?)""",
                              (objekt_id, wohn_id, now_str(), tech,
                               "KEIN_ZUTRITT" if status=="KEIN_ZUTRITT" else "NACHTERMIN",
                               grund or status, maengel or mass, now_str(), USER))

                    mid = execq("""INSERT INTO maint(
                                device_id, datum, techniker,
                                zugang_ok, sicht_ok, test_ok, sauber_ok, batterie_ok, alarm_ok,
                                status, grund, maengel, massnahmen,
                                unterschrift_name, unterschrift_b64,
                                created_at, created_by
                             ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                             (device_id, d.isoformat(), tech,
                              int(zugang), int(sicht), int(test), int(sauber), int(batt), int(alarm),
                              status, grund, maengel, mass,
                              sign_name, sign_b64,
                              now_str(), USER))

                    objekt = fetch_one("SELECT * FROM objekte WHERE id=?", (objekt_id,))
                    wohnung = fetch_one("SELECT * FROM wohnungen WHERE id=?", (wohn_id,))
                    device = fetch_one("SELECT * FROM devices WHERE id=?", (device_id,))
                    maint_row = fetch_one("SELECT * FROM maint WHERE id=?", (mid,))

                    qr_b64 = make_qr_b64(f"device:{device_id}")
                    pdf_path = os.path.join(OUT_DIR, f"protokoll_obj{objekt_id}_whg{wohn_id}_dev{device_id}_m{mid}.pdf")
                    pdf_maintenance(pdf_path, objekt, wohnung, device, maint_row, qr_b64=qr_b64)

                    with open(pdf_path, "rb") as f:
                        st.download_button("PDF herunterladen", data=f, file_name=os.path.basename(pdf_path), mime="application/pdf")
                    st.success("Gespeichert + PDF erstellt.")

# ---------------------------
# Export / Rechnung
# ---------------------------
with tabs[7]:
    st.subheader("Export / Rechnungsvorbereitung (CSV)")
    st.caption("Exportiert Wartungen im Zeitraum. Du kannst das für Rechnung/Abrechnung weiterverarbeiten.")

    obj = fetch_all("SELECT id, name FROM objekte ORDER BY name")
    obj_map = {"(alle)": None}
    for o in obj:
        obj_map[f"{o[1]} (#{o[0]})"] = o[0]
    obj_label = st.selectbox("Filter Objekt", list(obj_map.keys()), index=0)
    obj_id = obj_map[obj_label]

    user_filter = st.text_input("Filter Techniker (leer = alle)")

    d_from = st.date_input("Von", value=today() - timedelta(days=30))
    d_to = st.date_input("Bis", value=today())

    if st.button("CSV erstellen", type="primary"):
        q = """
            SELECT
                m.id, m.datum, m.techniker, m.status,
                o.name, o.adresse,
                w.id as wohnung_id, w.we_nummer, w.nutzer_name,
                d.id as device_id, d.device_type, d.standort, d.seriennummer,
                m.maengel, m.massnahmen,
                m.created_at, m.created_by
            FROM maint m
            JOIN devices d ON d.id=m.device_id
            JOIN wohnungen w ON w.id=d.wohnung_id
            JOIN objekte o ON o.id=w.objekt_id
            WHERE date(m.datum) BETWEEN date(?) AND date(?)
        """
        params = [d_from.isoformat(), d_to.isoformat()]

        if obj_id is not None:
            q += " AND o.id=?"
            params.append(obj_id)
        if user_filter.strip():
            q += " AND m.techniker LIKE ?"
            params.append(f"%{user_filter.strip()}%")

        q += " ORDER BY m.datum DESC, m.id DESC"

        rows = fetch_all(q, tuple(params))
        if not rows:
            st.warning("Keine Daten gefunden.")
        else:
            fn = os.path.join(OUT_DIR, f"export_maint_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")
            headers = [
                "maint_id","datum","techniker","status",
                "objekt","adresse",
                "wohnung_id","we","nutzer",
                "device_id","device_type","standort","seriennummer",
                "maengel","massnahmen",
                "created_at","created_by"
            ]
            with open(fn, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(headers)
                for r in rows:
                    w.writerow(r)

            with open(fn, "rb") as f:
                st.download_button("CSV herunterladen", data=f, file_name=os.path.basename(fn), mime="text/csv")
            st.success(f"CSV erstellt: {os.path.basename(fn)}")

# ---------------------------
# Admin
# ---------------------------
with tabs[8]:
    st.subheader("Admin")
    if role() != "admin":
        st.info("Nur Admin kann Benutzer verwalten. (Default: admin / PIN 1234)")
    else:
        st.markdown("### Benutzer anlegen")
        nu = st.text_input("Username (neu)", key="adm_u")
        nr = st.selectbox("Rolle", ["tech","office","admin"], key="adm_r")
        npin = st.text_input("PIN", type="password", key="adm_p")
        if st.button("Benutzer speichern", type="primary"):
            if not nu or not npin:
                st.error("Username und PIN sind Pflicht.")
            else:
                try:
                    execq("INSERT INTO users(username, role, pin_hash, active, created_at) VALUES(?,?,?,?,?)",
                         (nu, nr, sha(npin), 1, now_str()))
                    st.success("Benutzer erstellt.")
                    st.rerun()
                except Exception as e:
                    st.error(f"Fehler: {e}")

        st.divider()
        st.markdown("### Benutzerliste")
        us = fetch_all("SELECT id, username, role, active, created_at FROM users ORDER BY id DESC")
        for uid, u, r, a, ca in us:
            cols = st.columns([2,1,1,2,2])
            cols[0].write(f"**{u}** (#{uid})")
            cols[1].write(r)
            cols[2].write("aktiv" if a==1 else "inaktiv")
            cols[3].caption(ca)
            if cols[4].button("Toggle aktiv", key=f"tog_{uid}"):
                execq("UPDATE users SET active=? WHERE id=?", (0 if a==1 else 1, uid))
                st.rerun()

st.caption("Tipp: QR-Scan am Handy nur über HTTPS (Tunnel). Default Admin: admin / 1234. Ändere den PIN direkt im Admin-Tab.")