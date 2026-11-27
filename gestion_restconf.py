#!/usr/bin/env python3
"""
Gestión automatizada de routers Cisco IOS XE mediante RESTCONF (RFC 8040).

Subcomandos:
    consultar   Obtiene interfaces, direcciones IPv4, estados y estadísticas
                de todos los dispositivos del inventario.
    configurar  Modifica la descripción o el estado administrativo de una
                interfaz y verifica el cambio con una consulta posterior.
    respaldar   Guarda la configuración completa de cada dispositivo y la
                compara con su respaldo anterior.
    comparar    Compara dos archivos de respaldo.

Formato del inventario (JSON):
    [
      {"nombre": "R1", "host": "10.0.0.1", "puerto": 443,
       "usuario": "admin", "clave": "secreto",
       "verificar_tls": false, "interfaz_gestion": "GigabitEthernet1"}
    ]
Los campos usuario y clave son opcionales; si se omiten se usan los valores
de --usuario/--clave o se solicitan de forma interactiva.
"""

import argparse
import difflib
import getpass
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import requests
import urllib3

DISPOSITIVOS_POR_DEFECTO = [
    {
        "nombre": "Cat8000v",
        "host": "devnetsandboxiosxec8k.cisco.com",
        "puerto": 443,
        "verificar_tls": False,
        "interfaz_gestion": "GigabitEthernet1",
    }
]

CABECERAS = {
    "Accept": "application/yang-data+json",
    "Content-Type": "application/yang-data+json",
}
TIEMPO_ESPERA = 20
DIRECTORIO_RESPALDOS = Path("respaldos")

RUTA_INTERFACES = "ietf-interfaces:interfaces"
RUTA_ESTADO = "ietf-interfaces:interfaces-state"
RUTA_CONFIG_NATIVA = "Cisco-IOS-XE-native:native"


class ErrorRestconf(Exception):
    """Error de comunicación o respuesta no exitosa del servidor RESTCONF."""


class ClienteRestconf:
    """Cliente RESTCONF para un dispositivo, con sesión HTTP persistente."""

    def __init__(self, dispositivo):
        self.nombre = dispositivo["nombre"]
        self.base = f"https://{dispositivo['host']}:{dispositivo.get('puerto', 443)}/restconf/data"
        self.sesion = requests.Session()
        self.sesion.auth = (dispositivo["usuario"], dispositivo["clave"])
        self.sesion.headers.update(CABECERAS)
        self.verificar_tls = dispositivo.get("verificar_tls", False)

    def _solicitar(self, metodo, ruta, cuerpo=None):
        url = f"{self.base}/{ruta}"
        try:
            respuesta = self.sesion.request(metodo, url, json=cuerpo, timeout=TIEMPO_ESPERA,
                                            verify=self.verificar_tls)
        except requests.RequestException as error:
            raise ErrorRestconf(f"{self.nombre}: sin respuesta de {url} ({error})") from error
        return respuesta

    def obtener(self, ruta, permitir_ausente=False):
        """GET sobre un recurso. Con permitir_ausente, un 204 o 404 devuelve None en lugar de error."""
        respuesta = self._solicitar("GET", ruta)
        if respuesta.status_code in (204, 404):
            if permitir_ausente:
                return None
            servidor = respuesta.headers.get("Server", "desconocido")
            raise ErrorRestconf(
                f"{self.nombre}: GET {ruta} -> HTTP {respuesta.status_code}, el servidor no devolvió datos "
                f"(Server: {servidor}) {respuesta.text.strip()[:200]}"
            )
        if not respuesta.ok:
            raise ErrorRestconf(
                f"{self.nombre}: GET {ruta} -> HTTP {respuesta.status_code} {respuesta.text.strip()[:300]}"
            )
        try:
            return respuesta.json()
        except ValueError as error:
            tipo = respuesta.headers.get("Content-Type", "desconocido")
            raise ErrorRestconf(
                f"{self.nombre}: GET {ruta} -> HTTP {respuesta.status_code}, respuesta no JSON "
                f"({tipo}): {respuesta.text.strip()[:300]}"
            ) from error

    def modificar(self, ruta, cuerpo):
        """PATCH (merge) sobre un recurso. Devuelve el código de estado HTTP."""
        respuesta = self._solicitar("PATCH", ruta, cuerpo)
        if not respuesta.ok:
            raise ErrorRestconf(
                f"{self.nombre}: PATCH {ruta} -> {respuesta.status_code} {respuesta.text.strip()}"
            )
        return respuesta.status_code


def ruta_interfaz(nombre_interfaz):
    """URI de una entrada de la lista interface, con la llave codificada (RFC 8040, 3.5.3)."""
    return f"{RUTA_INTERFACES}/interface={quote(nombre_interfaz, safe='')}"


def cargar_inventario(ruta_archivo, usuario, clave):
    if ruta_archivo:
        try:
            with open(ruta_archivo, encoding="utf-8") as archivo:
                dispositivos = json.load(archivo)
        except (OSError, json.JSONDecodeError) as error:
            raise SystemExit(f"No se pudo leer el inventario {ruta_archivo}: {error}")
    else:
        dispositivos = [dict(d) for d in DISPOSITIVOS_POR_DEFECTO]

    faltan_credenciales = any("usuario" not in d or "clave" not in d for d in dispositivos)
    if faltan_credenciales:
        usuario = usuario or input("Usuario: ")
        clave = clave or getpass.getpass("Clave: ")
    for dispositivo in dispositivos:
        dispositivo.setdefault("usuario", usuario)
        dispositivo.setdefault("clave", clave)
        dispositivo.setdefault("verificar_tls", False)

    if not all(d["verificar_tls"] for d in dispositivos):
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    return dispositivos


def buscar_dispositivos(dispositivos, nombres):
    encontrados = [d for d in dispositivos if d["nombre"] in nombres]
    desconocidos = set(nombres) - {d["nombre"] for d in encontrados}
    if desconocidos:
        raise SystemExit(f"Dispositivos no definidos en el inventario: {', '.join(sorted(desconocidos))}")
    return encontrados


def en_paralelo(funcion, dispositivos):
    """Ejecuta la función sobre cada dispositivo de forma concurrente, conservando el orden."""
    with ThreadPoolExecutor(max_workers=max(1, len(dispositivos))) as ejecutor:
        return list(ejecutor.map(funcion, dispositivos))


# ---------------------------------------------------------------------------
# Función 1: consulta y monitoreo
# ---------------------------------------------------------------------------

def direcciones_ipv4(entrada):
    direcciones = []
    for direccion in entrada.get("ietf-ip:ipv4", {}).get("address", []):
        if "prefix-length" in direccion:
            direcciones.append(f"{direccion['ip']}/{direccion['prefix-length']}")
        elif "netmask" in direccion:
            prefijo = sum(bin(int(octeto)).count("1") for octeto in direccion["netmask"].split("."))
            direcciones.append(f"{direccion['ip']}/{prefijo}")
        else:
            direcciones.append(direccion["ip"])
    return direcciones


def consultar_dispositivo(dispositivo):
    """Combina la configuración (ietf-interfaces) con el estado operativo (interfaces-state)."""
    resultado = {"dispositivo": dispositivo["nombre"], "interfaces": [], "error": None}
    cliente = ClienteRestconf(dispositivo)
    inicio = time.perf_counter()
    try:
        configuracion = cliente.obtener(RUTA_INTERFACES)
        estado = cliente.obtener(RUTA_ESTADO, permitir_ausente=True) or {}
    except ErrorRestconf as error:
        resultado["error"] = str(error)
        return resultado
    resultado["tiempo_ms"] = round((time.perf_counter() - inicio) * 1000)

    entradas_config = configuracion.get(RUTA_INTERFACES, {}).get("interface", [])
    if not entradas_config:
        resultado["error"] = (f"{dispositivo['nombre']}: la respuesta de {RUTA_INTERFACES} no contiene "
                              f"interfaces: {json.dumps(configuracion)[:300]}")
        return resultado
    entradas_estado = {
        e["name"]: e for e in estado.get(RUTA_ESTADO, {}).get("interface", [])
    }

    for entrada in entradas_config:
        # Servidores NMDA (RFC 8343) incluyen el estado operativo en la misma lista.
        oper = entradas_estado.get(entrada["name"], entrada)
        estadisticas = oper.get("statistics", {})
        resultado["interfaces"].append({
            "nombre": entrada["name"],
            "descripcion": entrada.get("description", ""),
            "habilitada": entrada.get("enabled", True),
            "ipv4": direcciones_ipv4(entrada),
            "estado_operativo": oper.get("oper-status", "desconocido"),
            "octetos_entrada": int(estadisticas.get("in-octets", 0)),
            "octetos_salida": int(estadisticas.get("out-octets", 0)),
            "errores_entrada": int(estadisticas.get("in-errors", 0)),
            "errores_salida": int(estadisticas.get("out-errors", 0)),
        })
    return resultado


def imprimir_consulta(resultado):
    print(f"\n=== {resultado['dispositivo']} ===")
    if resultado["error"]:
        print(f"  ERROR: {resultado['error']}")
        return

    formato = "  {:<22} {:<18} {:<7} {:<16} {:>14} {:>14} {:>8} {:>8}  {}"
    print(formato.format("Interfaz", "IPv4", "Admin", "Operativo",
                         "Octetos entr.", "Octetos sal.", "Err.ent", "Err.sal", "Descripción"))
    print("  " + "-" * 134)
    for interfaz in resultado["interfaces"]:
        print(formato.format(
            interfaz["nombre"],
            ", ".join(interfaz["ipv4"]) or "-",
            "up" if interfaz["habilitada"] else "down",
            interfaz["estado_operativo"],
            interfaz["octetos_entrada"],
            interfaz["octetos_salida"],
            interfaz["errores_entrada"],
            interfaz["errores_salida"],
            interfaz["descripcion"] or "-",
        ))

    activas = sum(1 for i in resultado["interfaces"] if i["estado_operativo"] == "up")
    inactivas = len(resultado["interfaces"]) - activas
    print(f"  Resumen: {len(resultado['interfaces'])} interfaces, {activas} activas, "
          f"{inactivas} inactivas. Tiempo de consulta: {resultado['tiempo_ms']} ms")
    for interfaz in resultado["interfaces"]:
        if interfaz["habilitada"] and interfaz["estado_operativo"] != "up":
            print(f"  ALERTA: {interfaz['nombre']} está habilitada pero su estado operativo "
                  f"es {interfaz['estado_operativo']}")


def comando_consultar(args, dispositivos):
    resultados = en_paralelo(consultar_dispositivo, dispositivos)
    for resultado in resultados:
        imprimir_consulta(resultado)
    if args.json:
        Path(args.json).write_text(json.dumps(resultados, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"\nResultados guardados en {args.json}")
    return 0 if all(r["error"] is None for r in resultados) else 1


# ---------------------------------------------------------------------------
# Función 2: configuración remota con verificación
# ---------------------------------------------------------------------------

def leer_interfaz(cliente, nombre_interfaz):
    datos = cliente.obtener(ruta_interfaz(nombre_interfaz), permitir_ausente=True)
    if not datos:
        return None
    entrada = datos.get("ietf-interfaces:interface")
    return entrada[0] if isinstance(entrada, list) else entrada


def configurar_dispositivo(dispositivo, args):
    cliente = ClienteRestconf(dispositivo)
    nombre = args.interfaz
    print(f"\n=== {dispositivo['nombre']} / {nombre} ===")

    if args.estado == "down" and nombre == dispositivo.get("interfaz_gestion"):
        print(f"  RECHAZADO: {nombre} es la interfaz de gestión; deshabilitarla corta el acceso RESTCONF.")
        return False

    antes = leer_interfaz(cliente, nombre)
    if antes is None and not nombre.lower().startswith("loopback"):
        print("  ERROR: la interfaz no existe en el dispositivo.")
        return False

    entrada = {"name": nombre}
    if antes is None:
        entrada["type"] = "iana-if-type:softwareLoopback"
    else:
        entrada["type"] = antes["type"]
    if args.descripcion is not None:
        entrada["description"] = args.descripcion
    if args.estado is not None:
        entrada["enabled"] = args.estado == "up"

    cuerpo = {RUTA_INTERFACES: {"interface": [entrada]}}
    inicio = time.perf_counter()
    codigo = cliente.modificar(RUTA_INTERFACES, cuerpo)
    duracion = round((time.perf_counter() - inicio) * 1000)

    despues = leer_interfaz(cliente, nombre) or {}
    print(f"  PATCH {RUTA_INTERFACES} -> HTTP {codigo} en {duracion} ms")

    verificado = True
    campos = [("description", "Descripción"), ("enabled", "Habilitada")]
    for campo, etiqueta in campos:
        if campo not in entrada:
            continue
        previo = (antes or {}).get(campo, "-")
        actual = despues.get(campo, "-")
        coincide = actual == entrada[campo]
        verificado &= coincide
        print(f"  {etiqueta:<12} antes: {previo!s:<35} después: {actual!s:<35} "
              f"{'OK' if coincide else 'NO COINCIDE'}")

    print(f"  Resultado: {'cambio verificado' if verificado else 'el cambio no se reflejó en la consulta posterior'}")
    return verificado


def comando_configurar(args, dispositivos):
    if args.descripcion is None and args.estado is None:
        raise SystemExit("Debe indicar --descripcion, --estado o ambos.")
    objetivos = buscar_dispositivos(dispositivos, args.dispositivo)
    exitos = []
    for dispositivo in objetivos:
        try:
            exitos.append(configurar_dispositivo(dispositivo, args))
        except ErrorRestconf as error:
            print(f"  ERROR: {error}")
            exitos.append(False)
    return 0 if all(exitos) else 1


# ---------------------------------------------------------------------------
# Función 3: respaldo de configuraciones y comparación de versiones
# ---------------------------------------------------------------------------

def serializar(configuracion):
    """Serialización determinista para que la comparación refleje solo cambios reales."""
    return json.dumps(configuracion, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def comparar_textos(texto_anterior, texto_nuevo, nombre_anterior, nombre_nuevo):
    diferencias = list(difflib.unified_diff(
        texto_anterior.splitlines(keepends=True),
        texto_nuevo.splitlines(keepends=True),
        fromfile=nombre_anterior,
        tofile=nombre_nuevo,
        n=2,
    ))
    agregadas = sum(1 for l in diferencias if l.startswith("+") and not l.startswith("+++"))
    eliminadas = sum(1 for l in diferencias if l.startswith("-") and not l.startswith("---"))
    return diferencias, agregadas, eliminadas


def respaldar_dispositivo(dispositivo):
    nombre = dispositivo["nombre"]
    cliente = ClienteRestconf(dispositivo)
    try:
        configuracion = cliente.obtener(RUTA_CONFIG_NATIVA)
    except ErrorRestconf as error:
        return {"dispositivo": nombre, "error": str(error)}

    carpeta = DIRECTORIO_RESPALDOS / nombre
    carpeta.mkdir(parents=True, exist_ok=True)
    anteriores = sorted(carpeta.glob(f"{nombre}_*.json"))
    marca = datetime.now().strftime("%Y%m%d_%H%M%S")
    archivo = carpeta / f"{nombre}_{marca}.json"
    archivo.write_text(serializar(configuracion), encoding="utf-8")
    return {"dispositivo": nombre, "error": None, "archivo": archivo,
            "anterior": anteriores[-1] if anteriores else None}


def imprimir_diferencias(anterior, nuevo):
    diferencias, agregadas, eliminadas = comparar_textos(
        anterior.read_text(encoding="utf-8"), nuevo.read_text(encoding="utf-8"),
        str(anterior), str(nuevo))
    if not diferencias:
        print("  Sin cambios respecto al respaldo anterior.")
        return
    print(f"  Cambios detectados: {agregadas} líneas agregadas, {eliminadas} líneas eliminadas")
    for linea in diferencias:
        print("    " + linea.rstrip("\n"))


def comando_respaldar(args, dispositivos):
    resultados = en_paralelo(respaldar_dispositivo, dispositivos)
    codigo_salida = 0
    for resultado in resultados:
        print(f"\n=== {resultado['dispositivo']} ===")
        if resultado["error"]:
            print(f"  ERROR: {resultado['error']}")
            codigo_salida = 1
            continue
        print(f"  Respaldo guardado: {resultado['archivo']}")
        if resultado["anterior"] is None:
            print("  Primer respaldo del dispositivo; no hay versión anterior para comparar.")
        else:
            print(f"  Comparación con: {resultado['anterior']}")
            imprimir_diferencias(resultado["anterior"], resultado["archivo"])
    return codigo_salida


def comando_comparar(args, _dispositivos):
    anterior, nuevo = Path(args.anterior), Path(args.nuevo)
    print(f"Comparación: {anterior} -> {nuevo}")
    imprimir_diferencias(anterior, nuevo)
    return 0


# ---------------------------------------------------------------------------
# Interfaz de línea de comandos
# ---------------------------------------------------------------------------

def construir_parser():
    parser = argparse.ArgumentParser(
        description="Gestión de routers Cisco IOS XE mediante RESTCONF.")
    parser.add_argument("-i", "--inventario", help="archivo JSON con los dispositivos")
    parser.add_argument("-u", "--usuario", help="usuario RESTCONF común a los dispositivos")
    parser.add_argument("-p", "--clave", help="clave RESTCONF común a los dispositivos")
    subparsers = parser.add_subparsers(dest="comando", required=True)

    consultar = subparsers.add_parser("consultar", help="interfaces, IPv4, estados y estadísticas")
    consultar.add_argument("--json", metavar="ARCHIVO", help="guarda los resultados en JSON")
    consultar.set_defaults(funcion=comando_consultar)

    configurar = subparsers.add_parser("configurar", help="modifica una interfaz y verifica el cambio")
    configurar.add_argument("-d", "--dispositivo", nargs="+", required=True,
                            help="nombre(s) de dispositivo según el inventario")
    configurar.add_argument("--interfaz", required=True, help="por ejemplo GigabitEthernet2 o Loopback100")
    configurar.add_argument("--descripcion", help="nueva descripción de la interfaz")
    configurar.add_argument("--estado", choices=["up", "down"], help="estado administrativo")
    configurar.set_defaults(funcion=comando_configurar)

    respaldar = subparsers.add_parser("respaldar", help="respalda la configuración y la compara con la anterior")
    respaldar.set_defaults(funcion=comando_respaldar)

    comparar = subparsers.add_parser("comparar", help="compara dos archivos de respaldo")
    comparar.add_argument("anterior")
    comparar.add_argument("nuevo")
    comparar.set_defaults(funcion=comando_comparar)
    return parser


def main():
    args = construir_parser().parse_args()
    dispositivos = [] if args.comando == "comparar" else cargar_inventario(
        args.inventario, args.usuario, args.clave)
    sys.exit(args.funcion(args, dispositivos))


if __name__ == "__main__":
    main()