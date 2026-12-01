# -*- coding: utf-8 -*-
"""
importar_planta.py
==================
Convierte el Excel de equivalencias (TIA → PSI TOPS) en el modelo de planta
que carga el backend (`datos/planta.json`, o el inicial
`app/config/planta_psi_tops.json`).

Uso (con el venv activado, desde la raíz del proyecto):
    python tools/importar_planta.py docs/planta/Equivalencias_TIA_PSI_TOPS_Final.xlsx
    python tools/importar_planta.py <xlsx> app/config/planta_psi_tops.json     # regenerar el inicial
    python tools/importar_planta.py <xlsx> datos/planta.json                   # aplicar a esta instalación

El backend también lo hace en caliente: POST /planta/importar-excel (multipart).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RAIZ))

from app.core.planta import ModeloPlanta, Planta  # noqa: E402
from app.core.planta_importador import aplicar_plcs_tia, importar_excel, resumen_importacion  # noqa: E402


def main(argv: list) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    origen = Path(argv[1])
    destino = Path(argv[2]) if len(argv) > 2 else RAIZ / "datos" / "planta.json"
    modelo = importar_excel(origen, origen.name)
    # Los tags y el mapa de DB de cada PLC, sacados de TIA (tools/plcs_tia.py generar).
    enlazados = aplicar_plcs_tia(modelo, RAIZ / "docs" / "planta")
    Planta._validar_coherencia(ModeloPlanta.model_validate(modelo))
    destino.parent.mkdir(parents=True, exist_ok=True)
    destino.write_text(json.dumps(modelo, ensure_ascii=False, indent=1), encoding="utf-8")
    r = resumen_importacion(modelo)
    print(f"Modelo escrito en {destino}")
    print(f"  máquinas: {r['maquinas']} ({r['con_origen']} con PLC) · PLCs: {r['plcs']} · líneas: {r['lineas']}")
    print(f"  campos: {r['campos']} {r['campos_por_tipo']}")
    print(f"  variables: {r['variables']} · indicadores: {r['indicadores']} · tarjetas: {r['tarjetas']}")
    if enlazados:
        print(f"  PLC con sus tags de TIA (docs/planta/*_planta.json): {', '.join(enlazados)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
