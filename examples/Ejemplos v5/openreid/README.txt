OpenREiD - QGIS Plugin
==============================
OpenREiD es una herramienta open-source para la gestión y optimización de redes eléctricas de distribución, desarrollada por el Instituto de Energía Eléctrica (IEE), UNSJ-CONICET. Basada en QGIS + Python e integrada con OpenDSS mediante AltDSS-Python (DSS-Extensions), combina visualización georreferenciada, edición topológicamente consistente y motores de simulación avanzados.

Funcionalidades clave:
----------
- Interfaz GIS sobre QGIS con barra de herramientas personalizada.
- Conectividad eléctrica automática y consistente.
- Importación / exportación de redes en formato OpenDSS.
- Cálculo de flujo de potencia instantáneo y 24 hs.
- Resultados persistidos como capas QGIS y estilizados en el mapa.
- Selector horario para resultados de flujo de potencia 24 hs.
- Modelado de aparatos de maniobra y protección: interruptores, fusibles, reconectadores y relés.
- Gestión de librerías DSS: LineCode, LineGeometry, LineSpacing, WireData, CNData, TSData, LoadShape, TShape, XYCurve, TCC_Curve y XfmrCode.
- Arquitectura modular.

Estructura del plugin: 
----------
openreid/
 ├─ README.txt
 ├─ LICENSE.md
 ├─ metadata.txt
 ├─ __init__.py
 ├─ plugin.py              # inicialización y ciclo de vida del plugin
 ├─ network_manager.py     # apertura, guardado y gestión de documentos .reid
 ├─ openreid_editor.py     # edición de red, importación/exportación DSS, cálculos y resultados
 ├─ path_utils.py          # utilidades de rutas del plugin/proyecto
 ├─ templates/
 │   └─ template.reid
 ├─ docs/
 │   ├─ about.txt
 │   └─ help.txt
 └─ resources/
     ├─ estilos/           # estilos QML para capas de red y resultados
     └─ iconos/            # iconos y cursores de herramientas

El plugin crea archivos temporales en:
  Windows: %APPDATA%\QGIS\QGIS3\OpenREiD
  Linux:   ~/.local/share/QGIS/QGIS3/OpenREiD

Requisitos:
  - QGIS 3.40 o superior
  - Paquete AltDSS-Python (motor OpenDSS/DSS-Extensions), instalado una sola vez:

  Windows: menú Inicio → OSGeo4W Shell (no la consola Python de QGIS)
           python -m pip install altdss

  Linux:   terminal del sistema
           python3 -m pip install altdss

  Luego cerrar y volver a abrir QGIS.
  Comprobar: python -c "from altdss import altdss; print('OK')"  (debe mostrar OK)

Licencia:
-----------
CC BY-NC-SA 4.0. Consulta LICENSE.md para detalles y exención de responsabilidad.

Créditos:
* Desarrollador: Dario R. Carestia.
* Director: Mauricio E. Samper
* Co-Director: Gustavo D. Baron.
