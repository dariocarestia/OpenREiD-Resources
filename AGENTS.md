# Instrucciones — OpenREiD-Resources

Repositorio de recursos asociados al plugin OpenREiD: redes de ejemplo `.reid`,
modelos `.dss`, proyectos QGZ, iconos, imágenes y estilos de referencia. El
código del plugin está en `C:\xampp\htdocs\OpenREiD-Equipo` (repositorio
OpenREiD-Equipo); sus reglas están en su `AGENTS.md` y en `ai/AGENT_RULES.md`.

## Estructura

- `examples/`: redes de ejemplo.
  - `Ejemplos vN/`: redes del esquema N. `Ejemplos v<vigente>/` contiene las
    redes migradas y verificadas con la versión vigente del plugin; su
    `LEEME.txt` registra la migración y las versiones no migradas.
  - `openreid/`, `COOPAL/`, `Capas-BT/`, `Capas-BT-WGS84/`, `dss/`: redes,
    capas y material de origen. No se modifican; las migraciones crean copias.
- `dss/`: modelos OpenDSS de prueba y de exportación.
- `ProyectosQGZ/`, `ProyectosQGZ-Shape/`, `ProyectoQGZ-Decsa-WGS84/`:
  proyectos QGIS y capas de origen.
- `iconos/`, `estilos/`: iconos e imágenes, y estilos `.qml` de referencia. Los
  que usa el plugin viven en `openreid/resources/` de OpenREiD-Equipo; aquí no
  se cargan.
- `PyQGIS/`, `EsquemasBD/`: scripts y diagramas históricos de desarrollo.
- `tools/migrar_ejemplos.py`: migra las redes de `examples/` al esquema vigente
  de un plugin y verifica cada copia (capas, elementos y flujo con AltDSS).

## Reglas

- No modificar ni borrar redes o capas originales; agregar copias nuevas.
- Al publicar un esquema nuevo en OpenREiD-Equipo, migrar los ejemplos con
  `python-qgis-ltr.bat -B tools/migrar_ejemplos.py <carpeta openreid>` a
  `examples/Ejemplos v<esquema>/` y revisar su `LEEME.txt`.
- No versionar `__pycache__` ni `*.pyc`.
- Commits y pushes de este repositorio son independientes de OpenREiD-Equipo;
  pushear solo con autorización del usuario.
