# -*- coding: utf-8 -*-
"""
plcs_tia.py
===========
De los PDF que imprime TIA Portal con los DB de cada PLC a los PLC dados de
alta en el backend, en tres pasos:

1) generar  — lee los PDF de una carpeta y escribe, por cada PLC, en docs/planta/:
       <PLC>_planta.json        cuerpo de  PUT /planta/plcs/<PLC>   (s7_tags + mapa dbs)
       <PLC>_alta_s7comm.json   cuerpo de  POST /plcs               (alta suelta, sin modelo de planta)
   El nombre del PDF dice qué PLC es y su IP:  I2A-PLC_172.16.50.22.pdf
   (sin IP —un S7-300 por PROFIBUS— se deja el host pendiente).

       python tools/plcs_tia.py generar "D:\\Proyecto_psi\\plc_tops"

2) aplicar  — vuelca esos ficheros en el modelo de planta inicial
   (app/config/planta_psi_tops.json), el que carga una instalación nueva.

       python tools/plcs_tia.py aplicar

3) cargar   — lo mismo contra un backend en marcha, y opcionalmente da de alta los PLC.

       python tools/plcs_tia.py cargar --url http://172.16.50.2:8000 --api-key CLAVE --alta
       python tools/plcs_tia.py cargar --url http://172.16.50.2:8000 --solo I1A-PLC,I2A-PLC --alta

Cómo imprimir el PDF en TIA: seleccionar los DB del PLC en el árbol →
clic derecho → Imprimir → Microsoft Print to PDF.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RAIZ))

from app.core.planta_importador import (  # noqa: E402
    SUFIJO_PLC_TIA,
    aplicar_plcs_tia,
    leer_plcs_tia,
    sin_resolver,
    tags_del_modelo,
)

CARPETA = RAIZ / "docs" / "planta"
MODELO_INICIAL = RAIZ / "app" / "config" / "planta_psi_tops.json"
_RE_IP = re.compile(r"(\d{1,3}(?:\.\d{1,3}){3})")
HOST_PENDIENTE = "PON_AQUI_LA_IP"


def _texto_pdf(ruta: Path) -> str:
    from pypdf import PdfReader
    return "\n".join(p.extract_text(extraction_mode="layout") or "" for p in PdfReader(str(ruta)).pages)


def _nombre_plc(fichero: Path) -> str:
    """'I2A-PLC_172.16.50.22.pdf' → 'I2A-PLC' · 'R3A-PLC [CPU 313C-2 DP].pdf' → 'R3A-PLC'."""
    base = fichero.stem
    m = re.match(r"^([A-Za-z0-9]+-PLC)(?![A-Za-z0-9])", base)
    if m:
        return m.group(1)
    base = re.split(r"\s*\[", base, maxsplit=1)[0]
    base = _RE_IP.sub("", base)
    return base.strip(" _-") or fichero.stem


def generar(carpeta_pdf: Path, destino: Path, modelo: dict) -> int:
    from app.drivers.s7_fuentes import parsear_fuentes
    from app.drivers.s7comm_driver import parsear_tags

    pdfs = sorted(carpeta_pdf.rglob("*.pdf"))
    if not pdfs:
        print(f"No hay ningún PDF en {carpeta_pdf}")
        return 1
    logicos = {p["nombre"]: p for p in modelo.get("plcs", [])}
    por_host = {p.get("host"): p["nombre"] for p in modelo.get("plcs", []) if p.get("host")}
    destino.mkdir(parents=True, exist_ok=True)
    print(f"{'PLC':20} {'host':15} {'DB':>3} {'optim.':>6} {'variables':>9}  modelo")
    for pdf in pdfs:
        m = _RE_IP.search(pdf.name) or _RE_IP.search(pdf.parent.name)
        ip = m.group(1) if m else ""
        nombre = por_host.get(ip) or _nombre_plc(pdf)
        logico = logicos.get(nombre, {})
        bloques, avisos = parsear_fuentes([(pdf.name, _texto_pdf(pdf))])
        bloques = [b for b in bloques if b.numero]
        if not bloques:
            print(f"{nombre:20} {pdf.name}: no se ha encontrado ningún DB ({'; '.join(avisos)})")
            continue
        lineas = [t.linea(b.numero) for b in bloques for t in b.tags]
        dbs = {b.nombre: b.numero for b in bloques}
        # Lo que el modelo ya tenía con dirección y no sale de los DB (marcas: TAG_29;%MD202;REAL).
        ya = {(t.area, t.db, t.offset, t.bit) for t in parsear_tags("\n".join(lineas))}
        previas = [l for l in (logico.get("s7_tags") or "").splitlines() if l.strip() and not l.lstrip().startswith("#")]
        extra = []
        for l in previas:
            try:
                if not {(t.area, t.db, t.offset, t.bit) for t in parsear_tags(l)} <= ya:
                    extra.append(l)
            except ValueError:
                pass
        s7_tags = "\n".join(extra + lineas)
        parsear_tags(s7_tags)       # valida la lista entera
        es_300 = "31" in pdf.name and "CPU" in pdf.name.upper() or "300" in (logico.get("modelo") or "")
        rack = int(logico.get("rack") or 0)
        slot = int(logico.get("slot") or (2 if es_300 else 1))
        host = ip or logico.get("host") or ""
        optim = sum(1 for b in bloques if any("OPTIMIZADO" in a for a in b.avisos))
        cuerpo = {"transporte": "s7comm", "rack": rack, "slot": slot, "dbs": dbs, "s7_tags": s7_tags}
        if ip:
            cuerpo = {"host": ip, **cuerpo}
        if nombre in logicos:       # el PUT solo tiene sentido para un PLC del modelo de planta
            (destino / f"{nombre}{SUFIJO_PLC_TIA}").write_text(
                json.dumps(cuerpo, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        alta = {"host": host or HOST_PENDIENTE, "transporte": "s7comm", "rack": rack, "slot": slot,
                "nombre": nombre, "s7_tags": s7_tags}
        (destino / f"{nombre}_alta_s7comm.json").write_text(
            json.dumps(alta, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        if nombre in logicos:
            faltan = sin_resolver(modelo, nombre, s7_tags, dbs)
            n = len(tags_del_modelo(modelo, nombre))
            casan = f"{n - len(faltan)}/{n} tags del modelo" + (f" · FALTAN {faltan}" if faltan else "")
        else:
            casan = "no está en el modelo de planta (solo fichero de alta)"
        print(f"{nombre:20} {host or '(sin IP)':15} {len(bloques):>3} {optim:>6} {len(extra) + len(lineas):>9}  {casan}")
        for b in bloques:
            for a in b.avisos:
                if "OPTIMIZADO" not in a:
                    print(f"{'':20}   DB{b.numero}: {a}")
    print(f"\nEscritos en {destino}. Los DB «optim.» tienen acceso optimizado: S7comm no puede leerlos hasta "
          f"desmarcarlo en TIA; sus offsets son los que tendrán en acceso estándar.")
    return 0


def aplicar(ruta_modelo: Path, carpeta: Path) -> int:
    modelo = json.loads(ruta_modelo.read_text(encoding="utf-8"))
    hechos = aplicar_plcs_tia(modelo, carpeta)
    ruta_modelo.write_text(json.dumps(modelo, ensure_ascii=False, indent=1), encoding="utf-8")
    for p in modelo["plcs"]:
        if p["nombre"] in hechos:
            print(f"  {p['nombre']:10} host={p.get('host') or '(sin IP)':15} slot={p.get('slot')} "
                  f"con dirección={p.get('tags_con_direccion')} pendientes={p.get('tags_pendientes')}")
    print(f"{len(hechos)} PLC actualizados en {ruta_modelo}")
    return 0


def _http(metodo: str, url: str, cuerpo: dict, api_key: str) -> tuple:
    datos = json.dumps(cuerpo).encode("utf-8")
    cabeceras = {"Content-Type": "application/json"}
    if api_key:
        cabeceras["X-API-Key"] = api_key
    pet = urllib.request.Request(url, data=datos, method=metodo, headers=cabeceras)
    try:
        with urllib.request.urlopen(pet, timeout=30) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        texto = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(texto)
        except ValueError:
            return exc.code, {"detail": texto[:300]}
    except (urllib.error.URLError, OSError) as exc:
        return 0, {"detail": str(exc)}


def cargar(url: str, api_key: str, carpeta: Path, solo: list, alta: bool) -> int:
    url = url.rstrip("/")
    cuerpos = leer_plcs_tia(carpeta)
    if solo:
        cuerpos = {k: v for k, v in cuerpos.items() if k in solo}
    if not cuerpos:
        print(f"No hay ficheros *{SUFIJO_PLC_TIA} que cargar en {carpeta}")
        return 1
    errores = 0
    hechos = []
    for nombre, cuerpo in cuerpos.items():
        estado, resp = _http("PUT", f"{url}/planta/plcs/{urllib.parse.quote(nombre)}", cuerpo, api_key)
        if estado == 200:
            hechos.append(nombre)
            print(f"  {nombre:10} modelo actualizado ({len(cuerpo.get('s7_tags', '').splitlines())} variables, "
                  f"{len(cuerpo.get('dbs', {}))} DB)")
        else:
            errores += 1
            print(f"  {nombre:10} ERROR {estado}: {resp.get('detail', resp)}")
    if alta and hechos:
        estado, resp = _http("POST", f"{url}/planta/plcs/alta", {"solo": hechos}, api_key)
        if estado != 200:
            errores += 1
            print(f"  alta: ERROR {estado}: {resp.get('detail', resp)}")
        for it in resp.get("items", []) if isinstance(resp, dict) else []:
            mensaje = it.get("mensaje", "")
            # Ya estaba dado de alta (quizá con una lista vieja): se le pasa la lista nueva.
            if it.get("ok") and "ya estaba" in mensaje and it.get("plc_id"):
                tags = cuerpos.get(it.get("plc", ""), {}).get("s7_tags", "")
                e2, r2 = _http("PUT", f"{url}/plcs/{urllib.parse.quote(str(it['plc_id']), safe='')}",
                               {"s7_tags": tags}, api_key)
                mensaje += " · lista de tags actualizada" if e2 == 200 else f" · no se pudo actualizar su lista ({e2}: {r2.get('detail', r2)})"
                errores += 0 if e2 == 200 else 1
            print(f"  alta {it.get('plc', ''):10} {'OK' if it.get('ok') else 'NO'}  {mensaje}")
            errores += 0 if it.get("ok") else 1
    return 1 if errores else 0


def main(argv: list) -> int:
    ap = argparse.ArgumentParser(description="PDF de TIA → tags de cada PLC → backend",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sub = ap.add_subparsers(dest="orden", required=True)
    g = sub.add_parser("generar", help="leer los PDF y escribir docs/planta/<PLC>_planta.json")
    g.add_argument("carpeta", help="carpeta con los PDF (uno por PLC)")
    g.add_argument("--destino", default=str(CARPETA))
    g.add_argument("--modelo", default=str(MODELO_INICIAL), help="modelo de planta con el que cruzar los tags")
    a = sub.add_parser("aplicar", help="volcar docs/planta/*_planta.json en el modelo de planta inicial")
    a.add_argument("--modelo", default=str(MODELO_INICIAL))
    a.add_argument("--carpeta", default=str(CARPETA))
    c = sub.add_parser("cargar", help="enviarlos a un backend en marcha")
    c.add_argument("--url", required=True, help="http://IP:8000")
    c.add_argument("--api-key", default="")
    c.add_argument("--carpeta", default=str(CARPETA))
    c.add_argument("--solo", default="", help="PLC separados por comas (por defecto, todos)")
    c.add_argument("--alta", action="store_true", help="además, dar de alta los PLC (POST /planta/plcs/alta)")
    args = ap.parse_args(argv[1:])
    if args.orden == "generar":
        modelo = json.loads(Path(args.modelo).read_text(encoding="utf-8"))
        return generar(Path(args.carpeta), Path(args.destino), modelo)
    if args.orden == "aplicar":
        return aplicar(Path(args.modelo), Path(args.carpeta))
    return cargar(args.url, args.api_key, Path(args.carpeta),
                  [x.strip() for x in args.solo.split(",") if x.strip()], args.alta)


if __name__ == "__main__":
    sys.exit(main(sys.argv))
