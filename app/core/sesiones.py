# -*- coding: utf-8 -*-
"""
sesiones.py
===========
Sesiones de usuario SIN estado: `POST /usuarios/verificar` entrega un token
y ese token, presentado después, dice quién es.

El token es el usuario (id, nombre, correo, rol) y su caducidad, cifrado y
firmado con la clave de la carpeta de datos (`datos/.clave`, Fernet). No se
guarda en ningún sitio: se valida descifrándolo. Por eso:

  * sobrevive a un reinicio del backend (mientras no se borre `.clave`);
  * no se puede revocar uno suelto: caduca solo (`PLC_TOKEN_HORAS`, 12 h). Si
    hay que echar a todo el mundo, se borra `.clave` (ojo: también cifra las
    contraseñas guardadas de la BD y de los PLC, que habría que volver a poner).

Cómo se presenta:
    REST        cabecera  Authorization: Bearer <token>
    WebSocket   /ws?token=<token>
"""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

from app.stores.base import cargar_o_crear_clave


class Sesiones:
    def __init__(self, carpeta: Path, horas: float = 12.0) -> None:
        self._fernet = Fernet(cargar_o_crear_clave(carpeta / ".clave"))
        self.horas = max(0.05, float(horas or 12.0))

    def emitir(self, usuario: dict) -> dict:
        """Usuario verificado → {token, token_tipo, expira (hora local), expira_en_s}."""
        dura = int(self.horas * 3600)
        caduca = int(time.time()) + dura
        carga = {"id": usuario.get("id"), "nombre": usuario.get("nombre"), "correo": usuario.get("correo"),
                 "rol": usuario.get("rol"), "exp": caduca}
        token = self._fernet.encrypt(json.dumps(carga, ensure_ascii=False).encode()).decode()
        return {"token": token, "token_tipo": "Bearer",
                "expira": datetime.fromtimestamp(caduca).isoformat(timespec="seconds"), "expira_en_s": dura}

    def validar(self, token: Optional[str]) -> Optional[dict]:
        """El usuario del token ({id, nombre, correo, rol, expira}) o None si no vale o caducó."""
        if not token:
            return None
        try:
            carga = json.loads(self._fernet.decrypt(token.strip().encode()).decode())
        except (InvalidToken, ValueError, TypeError):
            return None
        if not isinstance(carga, dict) or float(carga.get("exp") or 0) < time.time():
            return None
        return {"id": carga.get("id"), "nombre": carga.get("nombre"), "correo": carga.get("correo"),
                "rol": carga.get("rol"),
                "expira": datetime.fromtimestamp(int(carga["exp"])).isoformat(timespec="seconds")}


def token_de_cabecera(authorization: Optional[str]) -> Optional[str]:
    """`Bearer abc…` → `abc…` (None si la cabecera no es de ese tipo)."""
    if not authorization:
        return None
    partes = authorization.strip().split(None, 1)
    if len(partes) == 2 and partes[0].lower() == "bearer":
        return partes[1].strip() or None
    return None
