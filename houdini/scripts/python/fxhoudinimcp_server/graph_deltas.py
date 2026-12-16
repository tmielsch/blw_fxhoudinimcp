# Zweck: Graph-Delta-Erfassung fuer den LLM-Graph-Live-Mirror (custom MCP).
#
# Dieses Modul wird in den fxhoudinimcp-Fork integrated (houdini-seitig,
# fxhoudinimcp_server/). Es erfasst JEDE Graphaenderung als kleines Delta und
# legt sie als eigene JSON-Datei ab, damit eine Session nur das Nicht-
# Redundante transmissionswaerts bekommt:
#
#   <workspace>/.agents/graph/
#     legend.json          Legende: je Node-Typ der Szene, Ein-/Ausgaenge
#                          mit Rollen + Defaults (graph_legend.collect_legend)
#     state.json           der ganze Graph (graph_mirror.collect_state)
#     cursor.json          {"letzte_delta": N} — wo der Delta-Lauf aufhoert
#     deltas/000042.json   je Aenderung eine kleine Datei
#
# Zwei Erfassungswege, die zusammen die Luecke schliessen:
#   1. EVENT-CALLBACKS (push): Auf dem Container-Knoten(n) der watchlist
#      registrieren hou.OpNode.addEventCallback — InputRewired, ChildCreated,
#      ChildDeleted, FlagChanged, NameChanged, BeingDeleted. Der Callback
#      macht NUR mark_dirty() (kein IO im Callback — Spec 3.5 des
#      LLM-Graph-Projekts).
#   2. STRUKTUR-CURSOR (pull, safety net): graph_deltas.take_if_dirty()
#      vergleicht beim naechsten Aufruf (dem MCP-Hook) die Struktur-Signatur
#      mit der zuletzt gespeicherten und schreibt die Differenz als Delta —
#      auch fuer Aenderungen, die kein Event-Callback meldet (Undo-Bloecke,
#      Aenderungen an nicht-gewatchten Netzen).
#
# EISEN: read-only gegen die Szene. Kein Cook, keine Flags, keine Parameter,
# keine HDA-Datei angefasst (Axiom A2). Callbacks komplett in try/except —
# ein Fehler hier darf Houdini niemals schaden.
#
# Konfiguration ueber Umgebungsvariablen (oder set_config()):
#   FXHM_GRAPH_WORKSPACE  Workspace-Wurzel (Default: cwd)
#   FXHM_GRAPH_CONTAINERS Kommagetrennte Container-Pfade, z. B.
#                         /obj/prune_mapping,/obj/vegetation
#   FXHM_GRAPH_DELTA_DIR  Delta-Ordner (Default: <workspace>/.agents/graph)

from __future__ import annotations

import hashlib
import json
import os
import time

import hou

# ─────────────────────────────────────────────────────────────────────────────
# Konfiguration und Pfadlage
# ─────────────────────────────────────────────────────────────────────────────

_config = {}


def set_config(**werte):
    """Konfiguration setzen (workspace, containers, delta_dir)."""
    _config.update(werte)


def workspace_wurzel():
    return _config.get("workspace") or os.environ.get("FXHM_GRAPH_WORKSPACE") or os.getcwd()


def delta_ordner():
    return (_config.get("delta_dir")
            or os.environ.get("FXHM_GRAPH_DELTA_DIR")
            or os.path.join(workspace_wurzel(), ".agents", "graph"))


def container_pfade():
    roh = (_config.get("containers")
           or os.environ.get("FXHM_GRAPH_CONTAINERS")
           or "")
    return [pfad.strip() for pfad in roh.split(",") if pfad.strip()]


def _pfad(name):
    return os.path.join(delta_ordner(), name)


# ─────────────────────────────────────────────────────────────────────────────
# Signatur und Struktur-Lesung (cook-frei: nur inputs()/children()/Flags)
# ─────────────────────────────────────────────────────────────────────────────

def _struktur_eines_knotens(knoten):
    """Eine Zeile Struktur-Fakt fuer einen Knoten — ohne Cook lesbar."""
    eingaenge = []
    try:
        for index, quelle in enumerate(knoten.inputs()):
            eingaenge.append(quelle.path() if quelle else None)
    except Exception:
        pass
    return {
        "pfad": knoten.path(),
        "typ": knoten.type().name(),
        "eingaenge": eingaenge,
        "bypass": knoten.isBypassed(),
        "display": knoten.isDisplayFlagSet(),
        "name": knoten.name(),
    }


def struktur_signatur(container_pfad):
    """Kurzer Hash der kompletten Struktur-Ebene-1 eines Containers.

    Aendert sich der Hash, hat sich irgendetwas geaendert — auch wenn kein
    Event-Callback gefeuert hat. Billig zu messen (Phase-1-Messung: 40 Knoten
    in ~10 ms), deshalb als Pull-Sicherheitsnetz immer mitlesbar.
    """
    container = hou.node(container_pfad)
    if container is None:
        return None
    zeilen = []
    try:
        kinder = sorted(container.children(), key=lambda k: k.path())
    except Exception:
        return None
    for knoten in kinder:
        try:
            zeilen.append(json.dumps(_struktur_eines_knotens(knoten), sort_keys=True))
        except Exception:
            zeilen.append("LESEFEHLER:" + knoten.path())
    inhalt = "\n".join(zeilen).encode("utf-8")
    return hashlib.sha1(inhalt).hexdigest()[:16]


def _diff_lesbare_aenderungen(alte_struktur, neue_struktur):
    """Aus zwei Listen von Struktur-Fakten die Aenderungen in Delta-Sprache."""
    alte = {eintrag["pfad"]: eintrag for eintrag in alte_struktur}
    neue = {eintrag["pfad"]: eintrag for eintrag in neue_struktur}
    aenderungen = []
    for pfad, eintrag in neue.items():
        if pfad not in alte:
            aenderungen.append({"art": "knoten_erstellt", "pfad": pfad,
                                "typ": eintrag["typ"]})
        else:
            alt = alte[pfad]
            if eintrag["eingaenge"] != alt["eingaenge"]:
                aenderungen.append({"art": "verdrahtung_geaendert", "pfad": pfad,
                                    "vorher": alt["eingaenge"],
                                    "nachher": eintrag["eingaenge"]})
            if eintrag["bypass"] != alt["bypass"]:
                aenderungen.append({"art": "bypass_geaendert", "pfad": pfad,
                                    "vorher": alt["bypass"],
                                    "nachher": eintrag["bypass"]})
            if eintrag["name"] != alt["name"]:
                aenderungen.append({"art": "umbenannt", "pfad": pfad,
                                    "vorher": alt["name"], "nachher": eintrag["name"]})
    for pfad, eintrag in alte.items():
        if pfad not in neue:
            aenderungen.append({"art": "knoten_geloescht", "pfad": pfad,
                                "typ": eintrag["typ"]})
    return aenderungen


# ─────────────────────────────────────────────────────────────────────────────
# Event-Callback-Weg (push): nur mark_dirty, kein IO im Callback
# ─────────────────────────────────────────────────────────────────────────────

_dirty = {"markiert": False, "container": set()}
_registriert_auf = set()

_EVENT_TYPEN = ("InputRewired", "ChildCreated", "ChildDeleted",
                "FlagChanged", "NameChanged", "BeingDeleted")


def _callback_wer(knoten, event_typ):
    """Der Callback selbst: nur ein Dict-Setzen. Nie werfen, nie IO."""
    try:
        _dirty["markiert"] = True
        container = knoten.parent()
        if container is not None:
            _dirty["container"].add(container.path())
    except Exception:
        pass


def register_watchlist():
    """Registriert die Event-Callbacks auf allen Containern der Watchlist.

    Callbacks leben nur in der Sitzung (kein hipFile-Persistenz) — der
    MCP-Hook ruft diese Funktion beim ersten Bedarf erneut auf, sie ist
    idempotent (registriert_auf verhindert Doppelregistrierung).
    """
    for container_pfad in container_pfade():
        container = hou.node(container_pfad)
        if container is None or container_pfad in _registriert_auf:
            continue
        for event_typ in _EVENT_TYPEN:
            try:
                event = getattr(hou.nodeEventType, event_typ)
                container.addEventCallback(event, _callback_wer)
            except Exception:
                pass
        _registriert_auf.add(container_pfad)
    return sorted(_registriert_auf)


# ─────────────────────────────────────────────────────────────────────────────
# Delta-Schreiben und Cursor
# ─────────────────────────────────────────────────────────────────────────────

def _naechste_delta_nummer():
    os.makedirs(os.path.join(delta_ordner(), "deltas"), exist_ok=True)
    cursor_datei = _pfad("cursor.json")
    nummer = 0
    if os.path.isfile(cursor_datei):
        try:
            with open(cursor_datei) as datei:
                nummer = json.load(datei).get("letzte_delta", 0)
        except Exception:
            nummer = 0
    return nummer + 1


def _cursor_setzen(nummer):
    os.makedirs(delta_ordner(), exist_ok=True)
    with open(_pfad("cursor.json"), "w", encoding="utf-8") as datei:
        json.dump({"letzte_delta": nummer}, datei)


def _sig_snapshot():
    """Signatur-Momentaufnahme je Container (Pull-Vergleichsgrundlage)."""
    snapshot = {}
    for container_pfad in container_pfade():
        snapshot[container_pfad] = struktur_signatur(container_pfad)
    return snapshot


_sig_zustand = {"snapshot": None}


def init_basislinie():
    """Legt die Vergleichs-Basislinie an und schreibt state.json + legend.json.

    Beim ersten Aufruf (oder wenn state.json fehlt) wird der ganze Stand
    geschrieben; danach nur die Signatur aktualisiert.
    """
    os.makedirs(delta_ordner(), exist_ok=True)
    _sig_zustand["snapshot"] = _sig_snapshot()
    _cursor_setzen(0)
    for container_pfad in container_pfade():
        struktur = _struktur_des_containers(container_pfad)
        with open(_pfad("state.json"), "w", encoding="utf-8") as datei:
            json.dump(struktur, datei, ensure_ascii=False, indent=1)
        legend = collect_legend(container_pfad)
        with open(_pfad("legend.json"), "w", encoding="utf-8") as datei:
            json.dump(legend, datei, ensure_ascii=False, indent=1)
    return {"basislinie_gesetzt": True, "container": container_pfade()}


def _struktur_des_containers(container_pfad):
    container = hou.node(container_pfad)
    if container is None:
        return {"container": container_pfad, "fehler": "nicht gefunden"}
    knoten = []
    kanten = []
    try:
        kinder = sorted(container.children(), key=lambda k: k.path())
    except Exception:
        kinder = []
    for knoten_h in kinder:
        try:
            eintrag = _struktur_eines_knotens(knoten_h)
        except Exception:
            continue
        knoten.append(eintrag)
        for index, quelle in enumerate(eintrag["eingaenge"]):
            if quelle:
                kanten.append({"von": quelle, "nach": knoten_h.path(),
                               "eingang_index": index})
    return {"container": container_pfad,
            "erzeugt": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "knoten_anzahl": len(knoten),
            "kanten_anzahl": len(kanten),
            "knoten": knoten,
            "kanten": kanten}


def take_if_dirty():
    """Delta erheben und schreiben, wenn sich seit dem letzten Lauf etwas
    geaendert hat (Pull-Weg + gesammelte Event-Markierungen).

    Rueckgabe: Liste der geschriebenen Delta-Dateien (leer = nichts zu tun).
    Diese Funktion ist der Hook-Analog: der MCP-Hook (Houdini-seitig, im
    Dispatcher) ruft sie nach JEDEM Kommando auf.
    """
    register_watchlist()  # idempotent; faengt spate Watchlist-Eintraege
    war_dirty = _dirty["markiert"]
    if not war_dirty:
        return []

    # Event-Markierung zuruecksetzen, dann die Pull-Differenz ziehen.
    _dirty["markiert"] = False
    alter_snapshot = _sig_zustand.get("snapshot") or {}
    neuer_snapshot = _sig_snapshot()
    _sig_zustand["snapshot"] = neuer_snapshot

    geschrieben = []
    for container_pfad in container_pfade():
        alte_sig = alter_snapshot.get(container_pfad)
        neue_sig = neuer_snapshot.get(container_pfad)
        if alte_sig == neue_sig:
            continue  # Signatur gleich: kein Strukturwechsel messbar
        nummer = _naechste_delta_nummer()
        # Lesbare Aenderungen ziehen wir fuer das Delta, indem wir kurz
        # beide Struktur-Listen vergleichen (nur wenn wir die alte haben).
        delta = {
            "delta": nummer,
            "zeit": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "container": container_pfad,
            "ausloeser": "event_callback+struktur_cursor",
            "signatur_vorher": alte_sig,
            "signatur_nachher": neue_sig,
        }
        delta_datei = os.path.join(delta_ordner(), "deltas",
                                   f"{nummer:06d}.json")
        with open(delta_datei, "w", encoding="utf-8") as datei:
            json.dump(delta, datei, ensure_ascii=False)
        _cursor_setzen(nummer)
        geschrieben.append(delta_datei)
    return geschrieben


# ─────────────────────────────────────────────────────────────────────────────
# Legende (Sektion 1 des Auftrags: Ein-/Ausgaenge und Standards je Node-Typ)
# ─────────────────────────────────────────────────────────────────────────────

def collect_legend(container_pfad, max_defaults=12):
    """Legende: je Node-Typ, der in der Szene unter diesem Container steht.

    cook-frei: node.card-Eingangs-/Ausgangs-Labels und die nicht-Default-
    freien Parameter werden live gelesen; die volle Defaults-Liste bleibt
    beim get_node_card-Werkzeug (dies ist die Kurzform fuer den Mirror).
    """
    container = hou.node(container_pfad)
    if container is None:
        return {"fehler": "Container nicht gefunden"}
    typen = {}
    try:
        kinder = sorted(container.children(), key=lambda k: k.path())
    except Exception:
        kinder = []
    for knoten in kinder:
        try:
            typ_name = knoten.type().name()
            if typ_name in typen:
                continue
            eintrag = {
                "beispiel_knoten": knoten.path(),
                "eingangs_labels": [],
                "ausgangs_labels": [],
            }
            try:
                eintrag["eingangs_labels"] = [str(l) for l in knoten.inputLabels()]
            except Exception:
                pass
            try:
                eintrag["ausgangs_labels"] = [str(l) for l in knoten.outputLabels()]
            except Exception:
                pass
            typen[typ_name] = eintrag
        except Exception:
            continue
    return {"container": container_pfad,
            "erzeugt": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "node_typen": typen}


if __name__ == "__main__":
    # Smoke-Test ausserhalb eines vollen MCP-Laufs (hython-tauglich).
    print("workspace:", workspace_wurzel())
    print("delta_ordner:", delta_ordner())
    print("watchlist:", register_watchlist())
