"""
app.py — Flask-Backend für den FHNW Modulplaner.

Liefert das Dashboard (templates/dashboard.html) aus und stellt eine JSON-API bereit,
die die Modul-Daten live von der FHNW-API scrapt (alle Hochschulen + Details) und pro
Semester in cache/modules_<sem>.json zwischenspeichert.

Endpunkte:
  GET  /                       -> Dashboard-HTML
  GET  /api/semesters          -> [{value, label}]
  GET  /api/modules?semester=  -> Dashboard-JSON (200) oder {state:loading} (202)
  GET  /api/status?semester=   -> {state, phase, done, total, message, count}
  POST /api/refresh?semester=  -> erzwingt Neu-Scrape, startet Hintergrund-Job
"""

import os
import sys
import io
import json
import time
import socket
import threading
import webbrowser
from datetime import date

HOST = "127.0.0.1"
PORT = 8000
URL = f"http://{HOST}:{PORT}"

from flask import Flask, jsonify, request, send_from_directory, send_file

import scraper_core
import extra_modules

APP_DIR = os.path.dirname(os.path.abspath(__file__))


def _is_frozen():
    """True, wenn als PyInstaller-Bundle (.app/.exe) ausgeführt."""
    return getattr(sys, "frozen", False)


def _resource_dir():
    """Ordner mit mitgelieferten Dateien (templates/).

    Im PyInstaller-Bundle liegen Daten unter sys._MEIPASS, sonst neben app.py.
    """
    return getattr(sys, "_MEIPASS", APP_DIR)


def _cache_dir():
    """Schreibbarer, persistenter Cache-Ordner.

    Dev-Modus: cache/ neben app.py (unverändertes Verhalten). Gebündelt: ein
    benutzer-schreibbarer Ort, da das App-Bundle/Programmverzeichnis read-only sein kann.
    """
    if not _is_frozen():
        return os.path.join(APP_DIR, "cache")
    if sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    elif sys.platform.startswith("win"):
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    else:
        return os.path.expanduser("~/.modulplaner")
    return os.path.join(base, "Modulplaner")


CACHE_DIR = _cache_dir()
TEMPLATES_DIR = os.path.join(_resource_dir(), "templates")
os.makedirs(CACHE_DIR, exist_ok=True)

app = Flask(__name__)

# Ladezustand pro Semester: {sem: {state, phase, done, total, message, count, title}}
# state: idle | loading | ready | error; title: zuletzt geladener Modul-Titel
STATUS = {}
_LOCK = threading.Lock()


def _cache_path(semester):
    safe = "".join(c for c in semester if c.isalnum())
    return os.path.join(CACHE_DIR, f"modules_{safe}.json")


def _set_status(semester, **kwargs):
    with _LOCK:
        st = STATUS.setdefault(semester, {})
        st.update(kwargs)


def _background_load(semester):
    """Scrapt alle Hochschulen + Details für ein Semester und schreibt den Cache."""
    _set_status(semester, state="loading", phase="search", done=0, total=0,
                message="Starte Laden …", count=0, title="")

    def progress_cb(phase, done, total, message, title=""):
        # title = zuletzt fertig geladenes Modul; das Frontend sammelt daraus
        # eine kurze Live-Liste (nur als Gefühl, nicht vollständig).
        _set_status(semester, state="loading", phase=phase, done=done,
                    total=total, message=message, title=title)

    try:
        records = scraper_core.fetch_all_universities(semester, progress_cb=progress_cb)
        with open(_cache_path(semester), "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False)
        _set_status(semester, state="ready", phase="done",
                    message=f"{len(records)} Module geladen", count=len(records))
    except Exception as exc:  # noqa: BLE001
        _set_status(semester, state="error", message=f"Fehler: {exc}")


def _start_load_if_needed(semester):
    """Startet einen Hintergrund-Scrape, falls nicht bereits einer läuft."""
    with _LOCK:
        st = STATUS.get(semester)
        if st and st.get("state") == "loading":
            return
        STATUS[semester] = {"state": "loading", "phase": "search",
                            "done": 0, "total": 0, "message": "Starte …", "count": 0}
    threading.Thread(target=_background_load, args=(semester,), daemon=True).start()


# ---------------------------------------------------------------------------
# Routen
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    return send_from_directory(TEMPLATES_DIR, "dashboard.html")


@app.route("/api/semesters")
def api_semesters():
    _, semesters, _ = scraper_core.load_available_facets()
    out = [{"value": data["value"], "label": label,
            "cached": os.path.exists(_cache_path(data["value"]))}
           for label, data in semesters.items()]
    return jsonify(out)


@app.route("/api/modules")
def api_modules():
    semester = request.args.get("semester", "").strip()
    if not semester:
        return jsonify({"error": "semester fehlt"}), 400

    path = _cache_path(semester)
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            base = json.load(f)
        # Zusatzmodule (nicht-API-Studiengänge) ergänzend anhängen. Dedup per
        # planSemesterModulId — API-Module gewinnen bei Kollision.
        extra = extra_modules.load_extra_modules(semester)
        if extra:
            seen = {m.get("planSemesterModulId") for m in base if m.get("planSemesterModulId")}
            base.extend(m for m in extra if m.get("planSemesterModulId") not in seen)
        return jsonify(base)

    # Noch kein Cache -> Hintergrund-Scrape anstossen, 202 zurück
    _start_load_if_needed(semester)
    return jsonify({"state": "loading", "message": "Daten werden geladen …"}), 202


@app.route("/api/status")
def api_status():
    semester = request.args.get("semester", "").strip()
    st = STATUS.get(semester)
    if not st:
        # Kein laufender Job: ready, falls Cache existiert, sonst idle
        if os.path.exists(_cache_path(semester)):
            return jsonify({"state": "ready", "message": "Aus Cache"})
        return jsonify({"state": "idle", "message": "Noch nicht geladen"})
    return jsonify(st)


@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    semester = request.args.get("semester", "").strip()
    if not semester:
        return jsonify({"error": "semester fehlt"}), 400
    # Cache löschen, damit /api/modules neu scrapt
    path = _cache_path(semester)
    if os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            pass
    _start_load_if_needed(semester)
    return jsonify({"state": "loading", "message": "Neu-Laden gestartet"}), 202


def _build_export_xlsx(payload):
    """Baut aus einem generischen Spalten/Zeilen-Payload eine gestylte .xlsx.

    Das Frontend liefert die fertig formatierten Werte (es kennt alle berechneten
    Felder) — hier wird nur das Layout/Styling gesetzt, keine FHNW-Feldlogik.
    Payload: {filenameBase, sheetName, columns:[{label,width,wrap}], rows:[[...]]}.
    Rückgabe: (bytes, download_name).
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    columns = payload.get("columns") or []
    rows = payload.get("rows") or []

    sheet_name = (payload.get("sheetName") or "Module")[:31]  # Excel-Limit: 31 Zeichen
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="2F4858")
    header_align = Alignment(vertical="center", wrap_text=True)
    wrap_align = Alignment(vertical="top", wrap_text=True)
    top_align = Alignment(vertical="top")

    # Kopfzeile
    for col_idx, col in enumerate(columns, start=1):
        cell = ws.cell(row=1, column=col_idx, value=col.get("label", ""))
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = header_align
        letter = get_column_letter(col_idx)
        ws.column_dimensions[letter].width = col.get("width", 18)

    # Datenzeilen
    for row_idx, row in enumerate(rows, start=2):
        for col_idx, col in enumerate(columns, start=1):
            value = row[col_idx - 1] if col_idx - 1 < len(row) else ""
            value = "" if value is None else str(value)
            cell = ws.cell(row=row_idx, column=col_idx, value=value)
            cell.alignment = wrap_align if col.get("wrap") else top_align
            if value.startswith("http://") or value.startswith("https://"):
                cell.hyperlink = value
                cell.font = Font(color="0563C1", underline="single")

    # Fixierte Kopfzeile + Autofilter über die gesamte Datenfläche
    ws.freeze_panes = "A2"
    last_col = get_column_letter(len(columns))
    ws.auto_filter.ref = f"A1:{last_col}{max(len(rows) + 1, 1)}"
    ws.row_dimensions[1].height = 28

    buf = io.BytesIO()
    wb.save(buf)

    base = "".join(c for c in str(payload.get("filenameBase") or "Modulplaner")
                   if c.isalnum() or c in ("_", "-"))
    download_name = f"{base}_{date.today().isoformat()}.xlsx"
    return buf.getvalue(), download_name


@app.route("/api/export", methods=["POST"])
def api_export():
    """Erzeugt die .xlsx und liefert sie als Download (Browser-Fallback).

    Im nativen Fenster läuft der Export stattdessen über die pywebview-Bridge
    (`_NativeApi.save_xlsx`) mit einem echten „Speichern unter…"-Dialog.
    """
    payload = request.get_json(silent=True) or {}
    if not payload.get("columns"):
        return jsonify({"error": "keine Spalten"}), 400

    data, download_name = _build_export_xlsx(payload)
    return send_file(
        io.BytesIO(data),
        as_attachment=True,
        download_name=download_name,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def _open_browser():
    try:
        webbrowser.open(URL)
    except Exception:
        pass


def _run_server():
    """Flask im Hintergrund-Thread. Reloader aus (sonst zweiter Prozess)."""
    app.run(host=HOST, port=PORT, debug=False, use_reloader=False)


def _wait_for_server(timeout=20.0):
    """Wartet, bis der Server Verbindungen annimmt (bevor das Fenster lädt)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((HOST, PORT), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


class _NativeApi:
    """JS-Brücke fürs native Fenster. `window.open` öffnet im WKWebView keinen
    Systembrowser; das Frontend ruft stattdessen `pywebview.api.open_external`."""

    def open_external(self, url):
        if url:
            webbrowser.open(url)
        return True

    def save_xlsx(self, payload_json):
        """Öffnet einen nativen „Speichern unter…"-Dialog und schreibt die .xlsx
        an den gewählten Ort. Rückgabe an JS: {saved, path} | {cancelled} | {error}.

        Nötig, weil der Browser-Download (`<a download>`) im WKWebView/WebView2 des
        nativen Fensters keine Datei speichert. So wählt der/die Nutzer:in Ort und
        Namen selbst und legt die Datei manuell ab."""
        import webview

        try:
            payload = json.loads(payload_json) if isinstance(payload_json, str) else payload_json
        except (ValueError, TypeError):
            return {"error": "Ungültige Export-Daten"}
        if not payload or not payload.get("columns"):
            return {"error": "Keine Spalten zum Exportieren"}

        try:
            data, download_name = _build_export_xlsx(payload)
        except Exception as exc:  # noqa: BLE001
            return {"error": f"Erzeugung fehlgeschlagen: {exc}"}

        window = webview.windows[0] if webview.windows else None
        if window is None:
            return {"error": "Kein Fenster verfügbar"}

        # pywebview prüft den Filter-String streng (parse_file_type): Beschreibung nur
        # [Wortzeichen/Leerzeichen] (kein Bindestrich!), gefolgt von '(*.ext)'.
        result = window.create_file_dialog(
            webview.SAVE_DIALOG,
            save_filename=download_name,
            file_types=("Excel Datei (*.xlsx)", "Alle Dateien (*.*)"),
        )
        if not result:
            return {"cancelled": True}

        # create_file_dialog liefert je nach Plattform/Version einen String oder ein Tupel.
        path = result if isinstance(result, str) else result[0]
        if not path.lower().endswith(".xlsx"):
            path += ".xlsx"
        try:
            with open(path, "wb") as f:
                f.write(data)
        except OSError as exc:
            return {"error": f"Speichern fehlgeschlagen: {exc}"}
        return {"saved": True, "path": path}


def _install_macos_edit_menu():
    """Setzt ein Standard-„Bearbeiten"-Menü, damit Cmd+A/C/V/X im WKWebView wirken.

    Das via PyInstaller gebündelte pywebview-Fenster hat sonst kein Menü, sodass
    macOS die Shortcuts nicht an den First Responder (die WebView) weiterleitet.
    Die Einträge nutzen die Standard-Responder-Selektoren mit Target `nil`, sodass
    macOS sie automatisch an das fokussierte Element zustellt.

    pywebview ruft diese Funktion in einem Hintergrund-Thread auf; AppKit-Menü-
    Operationen müssen aber auf dem Main-Thread laufen -> via callAfter dispatchen.
    """
    try:
        from PyObjCTools.AppHelper import callAfter
    except Exception:
        return  # kein pyobjc -> still überspringen
    callAfter(_build_macos_edit_menu)


def _build_macos_edit_menu():
    """Baut das Edit-Menü (läuft auf dem Main-Thread, nachdem NSApplication steht)."""
    try:
        from AppKit import NSApp, NSMenu, NSMenuItem
    except Exception:
        return  # kein AppKit -> still überspringen

    def _add(submenu, title, selector, key):
        item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
            title, selector, key
        )
        submenu.addItem_(item)

    main_menu = NSApp.mainMenu()
    if main_menu is None:
        main_menu = NSMenu.alloc().init()
        NSApp.setMainMenu_(main_menu)

    edit_item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
        "Bearbeiten", None, ""
    )
    edit_menu = NSMenu.alloc().initWithTitle_("Bearbeiten")
    _add(edit_menu, "Rückgängig", "undo:", "z")
    _add(edit_menu, "Wiederholen", "redo:", "Z")
    edit_menu.addItem_(NSMenuItem.separatorItem())
    _add(edit_menu, "Ausschneiden", "cut:", "x")
    _add(edit_menu, "Kopieren", "copy:", "c")
    _add(edit_menu, "Einfügen", "paste:", "v")
    _add(edit_menu, "Alles auswählen", "selectAll:", "a")
    edit_item.setSubmenu_(edit_menu)
    main_menu.addItem_(edit_item)


def main():
    """Startet den Server und zeigt das Dashboard in einem nativen Fenster.

    Das Fenster verhält sich wie eine normale Mac-/Windows-App: Schliessen des
    Fensters (rotes X / Cmd-Q) beendet den Prozess und damit den Server. Ist
    pywebview nicht verfügbar, wird als Fallback der Standardbrowser geöffnet.
    """
    server = threading.Thread(target=_run_server, daemon=True)
    server.start()
    _wait_for_server()

    try:
        import webview  # pywebview: natives Fenster

        webview.create_window(
            "FHNW Modulplaner", URL, width=1400, height=900, js_api=_NativeApi()
        )
        # macOS: Edit-Menü erst setzen, wenn die GUI/NSApplication bereit ist.
        start_func = _install_macos_edit_menu if sys.platform == "darwin" else None
        webview.start(start_func)  # blockiert bis das Fenster geschlossen wird
        # Fenster zu -> Funktion kehrt zurück, daemon-Server endet mit dem Prozess
    except Exception:
        # Fallback ohne pywebview: Browser öffnen, Server am Leben halten
        threading.Timer(1.0, _open_browser).start()
        server.join()


if __name__ == "__main__":
    main()
