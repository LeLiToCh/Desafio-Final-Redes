# Gestión de dispositivos de red con RESTCONF

`gestion_restconf.py` automatiza la administración de equipos Cisco IOS XE por medio de RESTCONF. Usa los modelos YANG del dispositivo para:

- **Consultar y monitorear** interfaces: dirección IP, estado administrativo, estado operativo, estadísticas de tráfico y errores, con alertas para interfaces habilitadas que no están operativas.
- **Configurar** la descripción o el estado (`up`/`down`) de una interfaz y verificar con una nueva consulta que el cambio se aplicó.
- **Respaldar** la configuración completa del equipo y compararla con el respaldo anterior para detectar diferencias.

## Equipo utilizado: Catalyst 9000v Always On

Las pruebas se realizan sobre el sandbox **Catalyst 9000v Always On** de Cisco DevNet. Es un switch virtual Catalyst 9000 con IOS XE, disponible en línea sin VPN, con RESTCONF habilitado en el puerto 443 (HTTPS).


### Reservar el sandbox y obtener credenciales

1. Entrar a **https://devnetsandbox.cisco.com** e iniciar sesión con una cuenta de Cisco.
2. Buscar **Catalyst 9000v Always On** y presionar **Launch**. Elegir la duración y confirmar.
3. Esperar a que el estado sea **Active** (1 a 2 minutos).
4. En **Access Details** están el host (`devnetsandboxiosxec9k.cisco.com`), el usuario y la contraseña.

## Requisitos

- Python 3.8 o superior y la biblioteca `requests`:

  ```powershell
  py -m pip install requests
  ```

- En la misma carpeta, el script y el archivo `dispositivos_cat9000.json`:

  ```json
  [
    {"nombre": "Cat9000", "host": "devnetsandboxiosxec9k.cisco.com", "puerto": 443, "interfaz_gestion": "GigabitEthernet0/0"}
  ]
  ```

Los comandos solicitan el usuario y la clave del sandbox al ejecutarse. La clave no se muestra en pantalla. En los comandos `curl.exe`, reemplazar `USUARIO` por el usuario de Access Details.

## Preparación

Si ya se hicieron pruebas anteriores, dejar el equipo y la carpeta en su estado inicial.

**Eliminar Loopback2336 del equipo:**

```powershell
curl.exe -k -i -u USUARIO -X DELETE https://devnetsandboxiosxec9k.cisco.com/restconf/data/ietf-interfaces:interfaces/interface=Loopback2336
```

**Esperado:** `HTTP/1.1 204 No Content`. Si la interfaz no existe, responde `404`, lo cual también es válido.

**Eliminar los respaldos locales:**

```powershell
Remove-Item -Recurse -Force respaldos
```

CUIDADO: Este comando borra la carpeta `respaldos` y todos sus archivos de forma permanente.

## Pruebas

### Prueba 1. Verificación de RESTCONF

```powershell
curl.exe -k -i -u USUARIO -H "Accept: application/yang-data+json" https://devnetsandboxiosxec9k.cisco.com/restconf/data/ietf-interfaces:interfaces
```

**Esperado:** `HTTP/1.1 200 OK`, `Content-Type: application/yang-data+json` y un JSON con `"ietf-interfaces:interfaces"` que lista las interfaces del equipo.

### Prueba 2. Consulta inicial

```powershell
py gestion_restconf.py -i dispositivos_cat9000.json consultar
```

**Esperado:** tabla con todas las interfaces.
- `GigabitEthernet0/0`: `up/up`, con la IP `10.10.20.66/24` y contadores de tráfico distintos de cero.
- `GigabitEthernet1/0/1` a `GigabitEthernet1/0/8`: `down/down`.
- VLAN: estado administrativo `up` y estado operativo `lower-layer-down`, porque no hay puertos físicos activos. El script muestra una línea `ALERTA` por cada una.
- Al final, `Resumen: N interfaces, X activas, Y inactivas` y el tiempo de consulta.

### Prueba 3. Primer respaldo

```powershell
py gestion_restconf.py -i dispositivos_cat9000.json respaldar
```

**Esperado:** `Respaldo guardado: respaldos\Cat9000\Cat9000_<fecha>_<hora>.json` y `Primer respaldo del dispositivo; no hay versión anterior para comparar.`

### Prueba 4. Cambio de descripción

```powershell
py gestion_restconf.py -i dispositivos_cat9000.json configurar -d Cat9000 --interfaz Loopback2336 --descripcion "Configurado por RESTCONF"
```

**Esperado:**

```
PATCH ietf-interfaces:interfaces -> HTTP 204 en ... ms
Descripción  antes: -   después: Configurado por RESTCONF   OK
Resultado: cambio verificado
```

Como `Loopback2336` no existía, el script la crea con esa descripción.

### Prueba 5. Cambio de estado administrativo

```powershell
py gestion_restconf.py -i dispositivos_cat9000.json configurar -d Cat9000 --interfaz Loopback2336 --estado down
```

**Esperado:** `HTTP 204`, `Habilitada  antes: True  después: False  OK` y `Resultado: cambio verificado`.

### Prueba 6. Segundo respaldo y comparación

```powershell
py gestion_restconf.py -i dispositivos_cat9000.json respaldar
```

**Esperado:** `Comparación con: <respaldo de la prueba 3>` y `Cambios detectados: 7 líneas agregadas, 0 líneas eliminadas`. Las líneas con `+` muestran la nueva Loopback 2336 con su descripción y `shutdown`. Si otro usuario del sandbox hizo cambios entre los dos respaldos, también aparecen.

### Prueba 7. Consulta final

```powershell
py gestion_restconf.py -i dispositivos_cat9000.json consultar
```

**Esperado:** `Loopback2336` aparece en la tabla con estado `down/down` y la descripción `Configurado por RESTCONF`. El total de interfaces aumenta en uno respecto a la prueba 2.

### Prueba 8. Protección de la interfaz de gestión

```powershell
py gestion_restconf.py -i dispositivos_cat9000.json configurar -d Cat9000 --interfaz GigabitEthernet0/0 --estado down
```

**Esperado:** `RECHAZADO: GigabitEthernet0/0 es la interfaz de gestión; deshabilitarla corta el acceso RESTCONF.` No se envía ningún cambio al equipo.

### Prueba 9. Credenciales incorrectas

```powershell
py gestion_restconf.py -i dispositivos_cat9000.json -u prueba -p incorrecta consultar
```

**Esperado:** `ERROR: Cat9000: GET ietf-interfaces:interfaces -> HTTP 401`.

## Errores comunes

| Mensaje | Causa |
|---|---|
| `HTTP 401` | Usuario o clave incorrectos, la reserva venció o las credenciales nuevas aún no están activas (esperar un minuto) |
| `HTTP 404 ... (Server: openresty)` o `nginx` con página HTML | El proxy del sandbox no deja pasar RESTCONF; usar el Catalyst 9000v |
| `sin respuesta de ...` | El equipo no es alcanzable o el puerto 443 está bloqueado en la red local |
| `la interfaz no existe en el dispositivo` | El nombre de la interfaz es incorrecto; solo las Loopback se crean automáticamente |