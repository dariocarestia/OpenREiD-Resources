"""Migra las redes .reid de examples/ al esquema vigente de un plugin OpenREiD.

Crea copias nuevas en examples/Ejemplos v<esquema>/; los originales no se modifican.
Cada red se carga sobre el template del plugin (capas, campos y proyecto vigentes):
- los campos se copian por nombre, sin distinguir mayúsculas, con los renombres
  históricos (interruptores -> seccionadores, solu_mode -> control_mo, line/terminal
  -> SwObj/MonObj y SwTerm/MonTerm);
- los campos nuevos del esquema quedan vacíos (OpenDSS aplica su valor por defecto);
- los campos que no pertenecen al esquema se conservan como atributos auxiliares y
  se describen en auxiliary_fields del manifiesto;
- los resultados de cálculo (CALC) se descartan y las capas externas van a INFO.
Luego cada copia se verifica con el código del plugin: capas válidas, mismos
elementos que el original y flujo de potencia convergente en AltDSS.

Uso (QGIS cerrado no es necesario):
  python-qgis-ltr.bat -B tools/migrar_ejemplos.py <carpeta del plugin openreid>
"""

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import types
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.dont_write_bytecode = True

from qgis.core import QgsApplication, QgsFeature, QgsField, QgsProject, QgsVectorLayer, QgsWkbTypes  # noqa: E402
import qgis.utils  # noqa: E402

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
EXCLUDED = {"errordepython-v5.reid"}  # Guardada para reproducir un error, no es un ejemplo.
LAYER_RENAMES = {"interruptores": "seccionadores"}
FIELD_RENAMES = {("settings", "solu_mode"): "control_mo"}
DROPPED_FIELDS = {("sistemas_fotovoltaicos", "modelo_cc")}  # Eliminado del esquema 9, sin funcionalidad.
RESULT_LAYERS = {"v_en_nodos", "flujo_en_lineas", "flujo_en_cargas", "cc_en_nodos",
                 "hc_en_cargas", "p_violacion_de_i", "p_violacion_de_v"}


def read_manifest(path):
    with zipfile.ZipFile(path) as archive:
        if "openreid.json" not in archive.namelist():
            return None
        return json.loads(archive.read("openreid.json"))


def base_name(path):
    """Nombre de la red sin el sufijo de versión: 13n-v2, 13n-v3 y 13n-SCHEMA_VERSION_3
    son la misma red."""
    return re.sub(r"[-_\s](?:v|schema_version_)\d+$", "", path.stem, flags=re.I)


def schema_number(path):
    try:
        return int((read_manifest(path) or {}).get("schema_version", -1))
    except (TypeError, ValueError):
        return -1


def source_layers(folder):
    """{capa destino: shp} de RED/LIB y lista de capas externas para INFO."""
    layers, info = {}, []
    for shp in folder.rglob("*.shp"):
        parts = shp.relative_to(folder).parts
        stem = shp.stem.lower()
        if parts[0].upper() == "CALC" or stem in RESULT_LAYERS:
            continue
        stem = LAYER_RENAMES.get(stem, stem)
        if parts[0].upper() in ("RED", "LIB"):
            layers[stem] = shp
        else:
            info.append(shp)
    return layers, info


def copy_layer(name, source_shp, target_shp, report):
    """Copia los elementos de source_shp a target_shp. Devuelve los campos auxiliares."""
    target = QgsVectorLayer(str(target_shp), name, "ogr")
    source = QgsVectorLayer(str(source_shp), name, "ogr")
    if not target.isValid() or not source.isValid():
        raise RuntimeError(f"capa '{name}' no válida")
    target_names = {field.name().lower(): field.name() for field in target.fields()}
    mapping, auxiliary, legacy = {}, [], {}
    for field in source.fields():
        lower = field.name().lower()
        renamed = FIELD_RENAMES.get((name, lower), lower)
        if (name, lower) in DROPPED_FIELDS:
            continue
        if name == "seccionadores" and lower in ("line", "terminal") and "swobj" in target_names:
            legacy[lower] = field.name()
        elif renamed in target_names:
            mapping[field.name()] = target_names[renamed]
        else:
            auxiliary.append(QgsField(field))
    if auxiliary:
        if not target.dataProvider().addAttributes(auxiliary):
            raise RuntimeError(f"no se pudieron agregar auxiliares a '{name}'")
        target.updateFields()
        mapping.update({field.name(): field.name() for field in auxiliary})
    spatial = target.wkbType() != QgsWkbTypes.NoGeometry
    features, lost = [], 0
    for source_feature in source.getFeatures():
        feature = QgsFeature(target.fields())
        if spatial and source_feature.hasGeometry():
            feature.setGeometry(source_feature.geometry())
        values = {target_name: source_feature[source_name] for source_name, target_name in mapping.items()}
        if legacy.get("line") and source_feature[legacy["line"]] not in (None, ""):
            line = str(source_feature[legacy["line"]])
            line = line if line.lower().startswith("line.") else f"Line.{line}"
            values.update({"SwObj": line, "MonObj": line})
        if legacy.get("terminal") and source_feature[legacy["terminal"]] not in (None, ""):
            values.update({"SwTerm": source_feature[legacy["terminal"]], "MonTerm": source_feature[legacy["terminal"]]})
        for target_name, value in values.items():
            if value is None or str(value) == "NULL":
                continue
            field = target.fields().field(target_name)
            try:
                feature[target_name] = field.convertCompatible(value)
            except (ValueError, TypeError):
                lost += 1
        features.append(feature)
    if features and not target.dataProvider().addFeatures(features):
        raise RuntimeError(f"no se pudieron copiar los elementos de '{name}'")
    if lost:
        report.append(f"{name}: {lost} valores incompatibles con el tipo vigente quedaron vacíos")
    count = target.featureCount()
    if count != source.featureCount():
        raise RuntimeError(f"'{name}' tiene {count} elementos y el original {source.featureCount()}")
    del target, source
    return [field.name() for field in auxiliary], count


def add_info_layers(folder, info_shps):
    """Copia capas externas a INFO y las agrega al grupo INFO del proyecto."""
    project = QgsProject()
    qgz = next(folder.glob("*.qgz"))
    if not project.read(str(qgz)):
        raise RuntimeError("no se pudo leer el proyecto para agregar INFO")
    root = project.layerTreeRoot()
    info_group = root.findGroup("INFO")
    if info_group is None:
        lib = root.findGroup("LIB")
        index = root.children().index(lib) + 1 if lib else len(root.children())
        info_group = root.insertGroup(index, "INFO")
    (folder / "INFO").mkdir(exist_ok=True)
    for shp in info_shps:
        for sibling in shp.parent.glob(shp.stem + ".*"):
            shutil.copy2(sibling, folder / "INFO" / sibling.name)
        layer = QgsVectorLayer(str(folder / "INFO" / shp.name), shp.stem, "ogr")
        if not layer.isValid():
            raise RuntimeError(f"capa INFO '{shp.stem}' no válida")
        project.addMapLayer(layer, False)
        info_group.addLayer(layer)
    if not project.write(str(qgz)):
        raise RuntimeError("no se pudo guardar el proyecto con INFO")
    project.clear()


def migrate(source_path, template, schema, plugin_version, target_path, work):
    report = []
    source_schema = str((read_manifest(source_path) or {}).get("schema_version", "sin manifiesto"))
    src, out = work / "src", work / "out"
    with zipfile.ZipFile(source_path) as archive:
        archive.extractall(src)
    with zipfile.ZipFile(template) as archive:
        archive.extractall(out)
    layers, info = source_layers(src)
    auxiliary_fields, counts = {}, {}
    for target_shp in sorted(list((out / "RED").glob("*.shp")) + list((out / "LIB").glob("*.shp"))):
        name = target_shp.stem
        if name.lower() not in layers:
            report.append(f"{name}: no existía en el original, queda vacía")
            continue
        auxiliary, count = copy_layer(name, layers[name.lower()], target_shp, report)
        counts[name] = count
        if auxiliary:
            auxiliary_fields[name] = {
                field: {"origen": f"Esquema {source_schema} de OpenREiD",
                        "descripcion": "Campo conservado al migrar; no pertenece al esquema vigente."}
                for field in auxiliary
            }
            report.append(f"{name}: auxiliares conservados {', '.join(auxiliary)}")
    if info:
        add_info_layers(out, info)
        report.append("INFO: " + ", ".join(shp.stem for shp in info))
    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    manifest = {
        "schema_version": schema,
        "created_with": f"OpenREiD {plugin_version} (tools/migrar_ejemplos.py)",
        "created_at": now,
        "migrations": [{"from": source_schema, "to": schema, "at": now, "with": "tools/migrar_ejemplos.py"}],
    }
    if auxiliary_fields:
        manifest["auxiliary_fields"] = auxiliary_fields
    (out / "openreid.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(out.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(out))
    return source_schema, counts, report


def load_editor(plugin):
    """Editor del plugin con las capas del proyecto activo, sin crear la interfaz."""
    path = plugin / "openreid_editor.py"
    source = path.read_text(encoding="utf-8").split("custom_map_tool = CustomMapTool(", 1)[0]
    module = types.ModuleType("openreid_editor_migracion")
    module.__file__ = str(path)
    with patch.dict(sys.modules, {"processing": MagicMock()}):
        exec(compile(source, str(path), "exec"), module.__dict__)
    return module


def verify(target_path, plugin, counts, work):
    """Abre la copia, compara elementos y resuelve el flujo de potencia con AltDSS."""
    from altdss import altdss

    folder = work / "verify"
    with zipfile.ZipFile(target_path) as archive:
        archive.extractall(folder)
    project = QgsProject.instance()
    cwd = os.getcwd()
    try:
        if not project.read(str(next(folder.glob("*.qgz")))):
            raise RuntimeError("el proyecto no abre")
        for layer in project.mapLayers().values():
            if isinstance(layer, QgsVectorLayer) and not layer.isValid():
                raise RuntimeError(f"capa no válida: {layer.name()}")
            if layer.name() in counts and layer.featureCount() != counts[layer.name()]:
                raise RuntimeError(f"'{layer.name()}' perdió elementos")
        editor = load_editor(plugin)
        export = folder / "dss"
        export.mkdir()
        editor.export_dss_location(
            str(export), editor.node_layer, editor.line_layer, editor.transformer_layer,
            editor.generator_layer, editor.pv_system_layer, editor.et_layer, editor.load_layer,
            editor.seccionador_layer, editor.capacitor_layer, show_progress=False, include_solve=True)
        context = altdss.NewContext()
        context(f'compile "{export / "Master.dss"}"')
        if not context.Solution.Converged:
            raise RuntimeError("el flujo de potencia no converge")
        return f"flujo OK: {context.NumBuses} barras, {len(list(context.Line))} líneas"
    finally:
        os.chdir(cwd)
        for layer in project.mapLayers().values():
            if layer.providerType() == "ogr":
                layer.dataProvider().reloadData()
        project.clear()


def main():
    plugin = Path(sys.argv[1]).resolve()
    template = plugin / "templates" / "template.reid"
    manager = (plugin / "network_manager.py").read_text(encoding="utf-8")
    schema = re.search(r'CURRENT_SCHEMA_VERSION\s*=\s*"(\d+)"', manager).group(1)
    plugin_version = re.search(r"^version=(.+)$", (plugin / "metadata.txt").read_text(encoding="utf-8"), re.M).group(1).strip()
    destination = EXAMPLES / f"Ejemplos v{schema}"
    if destination.exists():
        raise SystemExit(f"Ya existe {destination}: bórrela o renómbrela antes de volver a migrar.")
    qgis.utils.iface = MagicMock()
    seen, rows, candidates = {}, [], {}
    sources = sorted(path for path in EXAMPLES.rglob("*.reid")
                     if "templates" not in path.parts and destination not in path.parents)
    for path in sources:
        relative = path.relative_to(EXAMPLES)
        digest = hashlib.sha1(path.read_bytes()).hexdigest()
        if path.name.lower() in EXCLUDED:
            rows.append((str(relative), "-", "-", "excluida (no es un ejemplo)", []))
            continue
        if digest in seen:
            rows.append((str(relative), "-", "-", f"idéntica a {seen[digest]}, no se repite", []))
            continue
        seen[digest] = str(relative)
        candidates.setdefault(base_name(path).lower(), []).append(path)
    # Cada red se migra una sola vez, desde su versión de esquema más alta.
    selected = []
    for versions in candidates.values():
        versions.sort(key=lambda p: (schema_number(p), str(p)), reverse=True)
        selected.append(versions[0])
        for older in versions[1:]:
            rows.append((str(older.relative_to(EXAMPLES)), str(schema_number(older)), "-",
                         f"versión anterior de {versions[0].relative_to(EXAMPLES)}, no se migra", []))
    for path in sorted(selected):
        relative = path.relative_to(EXAMPLES)
        target = destination / f"{base_name(path)}-v{schema}.reid"
        with tempfile.TemporaryDirectory(prefix="openreid-migracion-", ignore_cleanup_errors=True) as temporary:
            work = Path(temporary)
            try:
                source_schema, counts, report = migrate(path, template, schema, plugin_version, target, work)
                status = verify(target, plugin, counts, work)
            except Exception as error:  # Se informa y la copia no se conserva.
                source_schema = str((read_manifest(path) or {}).get("schema_version", "?"))
                status, report = f"NO MIGRADA: {error}", []
                target.unlink(missing_ok=True)
        rows.append((str(relative), source_schema, target.name if target.exists() else "-", status, report))
        print(f"[{source_schema:>3}] {relative} -> {target.name if target.exists() else '-'} | {status}")
    lines = [
        f"Ejemplos migrados al esquema {schema} (OpenREiD {plugin_version}) con tools/migrar_ejemplos.py",
        f"Fecha: {datetime.now().strftime('%Y-%m-%d %H:%M')}. Los originales no se modificaron.",
        "Cada red se cargó sobre el template vigente; los campos nuevos quedan vacíos (valor por",
        "defecto de OpenDSS), los campos ajenos al esquema se conservan como atributos auxiliares,",
        "los resultados de cálculo se descartaron (se recalculan) y se verificó el flujo de potencia.",
        "",
    ]
    for relative, source_schema, name, status, report in rows:
        lines.append(f"- {relative} (esquema {source_schema}) -> {name}: {status}")
        lines.extend(f"    {item}" for item in report)
    if destination.exists():
        (destination / "LEEME.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    application = QgsApplication([], False)
    application.initQgis()
    try:
        main()
    finally:
        application.exitQgis()
