# Ejemplos de respuesta (v1.6.0)

Una respuesta **real** de cada endpoint nuevo o ampliado de la v1.6.0. Cada
fichero trae la petición, el código HTTP y el cuerpo tal cual lo devolvió el
backend:

```json
{"peticion": "GET /historico/paradas?maquina=I1A&…", "status": 200, "respuesta": [ … ]}
```

| Fichero | Endpoint |
|---|---|
| `historico_serie_promedio.json` · `_ultimo` · `_cambios` · `_cambios_con_huecos` | `GET /historico/serie` |
| `historico_resumen.json` | `GET /historico/resumen` |
| `historico_produccion_diaria.json` | `GET /historico/produccion-diaria` |
| `historico_horas_turno.json` | `GET /historico/horas-turno` |
| `historico_paradas.json` | `GET /historico/paradas` |
| `historico.json` | `GET /historico` (con `automatico`, `retencion`, `almacenamiento`) |
| `historico_automatico_put.json` · `historico_automatico_tags.json` | `PUT /historico/automatico` · `GET /historico/automatico/tags` |
| `historico_retencion_put.json` · `historico_purgar.json` · `historico_almacenamiento.json` | retención y almacenamiento |
| `planta_historizar.json` | `GET /planta/historizar` |
| `planta_estado_I1A.json` · `planta_estado_R1A.json` | `GET /planta/estado/{maquina}` (integrado y rompedora) |
| `usuarios_verificar.json` · `usuarios_yo.json` | sesión de usuario |

## De dónde salen

Los genera `python -m tests.generar_ejemplos`, que levanta el backend entero con:

* dos **PLC simulados** (servidor S7 de snap7) con las listas de tags reales de
  I1A y R1A;
* una base **DuckDB** que ejecuta el T-SQL de los repositorios, con tres días de
  lecturas **simuladas** de I1A y R1A: paradas a las 09:00 (20 min), 13:00
  (5 min) y 18:30 (45 min), y media hora sin comunicación a las 02:00.

Es decir: la **forma** de cada respuesta es exactamente la del backend, pero
los **números** no son de la planta, y la base no es SQL Server (las cifras de
`almacenamiento` son las de esa base de pruebas).
