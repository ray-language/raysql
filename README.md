# raysql

Una base de datos SQL escrita en [raylang](https://github.com/ray-language/raylang) que habla el
protocolo de PostgreSQL: `psql`, `pgbench`, libpq y el `db/postgres` de raylang se conectan a ella
como a un PostgreSQL. El motor es propio: un parser, un binder con tipos, un planificador que usa índices
y hash joins, transacciones con escrituras privadas que se validan al confirmar, y un log con
snapshots que sobrevive a un `kill -9`.

```
$ raysql serve
raysql 0.1.0: listening on 127.0.0.1:5544, data in data, 1 user(s), SCRAM-SHA-256

$ psql "host=127.0.0.1 port=5544 user=app dbname=app"
app=> create table users (id bigserial primary key, name text not null, email text unique);
CREATE TABLE
app=> insert into users (name, email) values ('ana', 'ana@x'), ('bob', null) returning id;
 id
----
  1
  2
(2 rows)

INSERT 0 2
app=> select u.name, count(o.id) from users u left join orders o on o.user_id = u.id group by 1;
```

```
raysql serve [--config raysql.toml]
raysql passwd NAME          lee una contraseña de stdin e imprime la línea para [users]
raysql version
```

## MCP

`raysql mcp [--host H] [--port 5544] [--user app] [--db app] [--tables a,b]` es un servidor
[MCP](https://modelcontextprotocol.io) por stdio para un asistente o un agente. Se conecta a un
raysql en marcha por el protocolo de PostgreSQL, como cualquier cliente, con la contraseña de
`RAYSQL_PASSWORD`, y **solo lee**: cada sentencia pasa antes por el parser de raysql y solo
siguen `SELECT`, `EXPLAIN` y `SHOW`; lo demás se rechaza sin llegar a la base de datos.

Con `--tables`, además, solo se leen esas tablas: el parser recorre la consulta entera (`FROM`,
joins, subconsultas en cualquier sitio, el otro lado de un `UNION`) y rechaza la que nombra otra;
`list_tables` solo enseña las permitidas y `SHOW tables` se rechaza. Los nombres sin comillas van en
minúsculas.

| Herramienta | Qué hace |
|---|---|
| `list_tables` | cada tabla con sus columnas (tipo, `not null`, `default`), sus índices y sus filas |
| `query` | una consulta con parámetros `$1…`; las filas como texto separado por tabuladores (100 por defecto) |

`list_tables` usa `SHOW tables`, que raysql entiende también desde `psql` (no es SQL estándar:
PostgreSQL lo pregunta a `pg_catalog`, que raysql no tiene).

```sh
claude mcp add raysql -e RAYSQL_PASSWORD=… -- /ruta/a/raysql mcp --port 5544
```

## Estado

| Qué | Estado |
|---|---|
| Protocolo v3 de PostgreSQL: consulta simple y extendida (Parse/Bind/Describe/Execute/Sync, portales con límite de filas), `$n` | ✅ |
| SCRAM-SHA-256 (verificadores como los de PostgreSQL, `raysql passwd`), `trust` para desarrollo | ✅ |
| TLS a petición del cliente (`sslmode=require`/`verify-full`) | ✅ |
| Tipos `bigint` (`int`, `integer`, `serial`…), `double precision` (`real`, `numeric`…), `text` (`varchar(n)`…), `boolean` | ✅ |
| `CREATE/DROP TABLE` con `PRIMARY KEY`, `UNIQUE`, `NOT NULL`, `DEFAULT`, `bigserial` / `GENERATED … AS IDENTITY`; `CREATE [UNIQUE] INDEX` de una o varias columnas | ✅ |
| `INSERT … VALUES / SELECT`, `ON CONFLICT DO NOTHING`, `UPDATE`, `DELETE`, con `RETURNING` | ✅ |
| `SELECT`: `JOIN` / `LEFT JOIN` / `CROSS`, `WHERE`, `GROUP BY` (por expresión, posición o alias), `HAVING`, `DISTINCT`, `ORDER BY … NULLS FIRST/LAST`, `LIMIT`/`OFFSET`/`FETCH`, `UNION/EXCEPT/INTERSECT [ALL]`, `VALUES` | ✅ |
| Subconsultas: escalares, `IN`, `EXISTS`, en `FROM`, correlacionadas o no | ✅ |
| `count sum avg min max string_agg bool_and bool_or` (con `DISTINCT`), `CASE`, `CAST`/`::`, `LIKE`/`ILIKE`, `BETWEEN`, `IS [NOT] DISTINCT FROM`, unas 40 funciones escalares | ✅ |
| Transacciones `BEGIN`/`COMMIT`/`ROLLBACK`; una sentencia que falla deja la transacción fallida (25P02), como en PostgreSQL | ✅ |
| Durabilidad: cada commit se contesta después de sincronizar el log (commit agrupado); snapshots cada 64 MiB de log; recuperación que corta una cola rota | ✅ |
| Códigos SQLSTATE y mensajes de error de PostgreSQL | ✅ |
| `EXPLAIN` (el plan de raysql: recorrido, índice, hash join) | ✅ |
| Fechas y horas, `numeric` exacto, `COPY`, claves foráneas, `CHECK`, `ALTER TABLE`, vistas, funciones de ventana, catálogo `pg_catalog` (los `\d` de psql) | ➖ v2 |

### En qué se aparta de PostgreSQL

- **Aislamiento.** Una transacción ve lo confirmado más sus propias escrituras. Si al confirmar alguna
  fila que escribió la ha cambiado otro antes, el `COMMIT` falla con `40001` (gana el primero que
  confirma). PostgreSQL bloquearía la fila y haría esperar al segundo. Con muchos clientes sobre la misma
  fila hay reintentos, no esperas: en el TPC-B de abajo se reintenta más de la mitad.
- **El esquema va fuera de las transacciones.** `CREATE`/`DROP` dentro de `BEGIN` dan `25001`.
- **Decimales.** No hay `numeric`: `1.5` es un `double precision`. `round(0.5)` da `0` (al par, como
  el `round(float8)` de PostgreSQL), no `1` como el `round(numeric)` de PostgreSQL. `avg` y `sum` de
  enteros salen en float8.
- **Un solo esquema** (`public.t` es `t`) y una sola base: el nombre de base de la conexión no importa.
- **Los serial** vuelven al máximo presente tras recuperar desde el log, no a su último valor gastado.

## Pruebas

12 tests (`make test`, `make test-native`), en VM y nativo: valores y formatos, el motor
(restricciones, transacciones concurrentes, conflictos, recuperación, checkpoints), y uno de punta a
punta por TCP con el cliente `db/postgres` de raylang (SCRAM, parámetros, `pool_tx`, ocho clientes a la
vez, reinicio), y tres de `raysql mcp` (lo que se rechaza, las tablas permitidas, y las dos herramientas contra un raysql de
verdad). Y cuatro comprobaciones contra el binario:

- **`make difftest`**: un PostgreSQL 18 de verdad en Docker (locale C) es el oráculo. Las mismas
  sentencias van por `psql` a los dos, y se comparan las filas (los números como números) y el SQLSTATE
  de cada error. Además de los casos fijos de `tests/sql/`, un generador escribe esquemas, datos y
  consultas al azar: expresiones anidadas con NULL, `CASE`, `LIKE`, `IN`, subconsultas correlacionadas,
  joins, agrupaciones, operaciones de conjuntos, `UPDATE`/`DELETE`/`INSERT … SELECT`. En la última
  pasada: **52 081 sentencias, 0 diferencias**. Por el camino encontró fallos reales de raysql: el orden
  en que salta una división por cero (PostgreSQL pliega constantes y un `AND` con un lado falso no
  evalúa el otro), `LIMIT 0`, `x IN (NULL)`, y `replace(s, '', x)`.
- **`make crash`**: un cliente de fuera (Python, sin nada de raysql) confirma transacciones de dos filas
  y un contador, y raysql muere con `kill -9` a mitad. Tras reiniciar, todo lo confirmado tiene que
  estar, nada a medias, y el contador igual al número de transacciones presentes. Tres rondas que cruzan
  checkpoints: 45 356 confirmadas, 0 perdidas, 0 a medias.
- **`make pgbench`**: `pgbench` de PostgreSQL, por SCRAM con contraseña, en los modos `simple`,
  `extended` y `prepared`. Al final las cuentas tienen que cuadrar: la suma de las sucursales y la de
  los cajeros igual a la del historial.
- **`make bench`**: un millón de filas (abajo).

## Cómo

```
src/main.ray     la línea de órdenes
src/config.ray   raysql.toml
src/mcpserver.ray el servidor MCP de solo lectura (`mcp/serve` + `db/postgres` + el parser)
src/server.ray   el bloqueo del directorio, y una fibra por conexión con el protocolo
src/pgwire.ray   los mensajes del protocolo v3 y SCRAM-SHA-256 del lado del servidor
src/engine.ray   el motor: una fibra dueña de la base, sesiones, commit, recuperación, snapshots
src/wal.ray      los registros en disco y la fibra que escribe el log
src/lexer.ray    SQL a tokens
src/parser.ray   descenso recursivo
src/ast.ray      el árbol
src/bind.ray     nombres a posiciones, tipos, plegado de constantes, el plan y su acceso
src/plan.ray     expresiones resueltas y planes
src/exec.ray     evaluar expresiones y ejecutar planes
src/dml.ray      INSERT, UPDATE, DELETE y el esquema
src/catalog.ray  tablas, índices, y las escrituras privadas de una transacción
src/value.ray    valores, tipos, entrada y salida en el formato de PostgreSQL
src/reply.ray    la respuesta de una sentencia
```

- **Una fibra posee la base** y ejecuta las sentencias en orden de llegada. Cada conexión es otra fibra:
  parsea, manda el árbol al motor y escribe la respuesta en el protocolo.
- **Una transacción no toca las tablas.** Sus filas escritas viven aparte, con la versión de la fila que
  reemplazan y un índice propio por clave. Leer es mezclar lo confirmado con lo suyo. Al confirmar se
  comprueba que nadie cambió esas filas ni tomó esas claves desde que empezó. Si nadie confirmó nada
  entretanto, ni eso.
- **El binder resuelve todo una vez**: columnas a posiciones de la fila, tipos (un `'5'` o un `$1` toman
  el tipo de lo que tocan, como en PostgreSQL), constantes plegadas. Una subconsulta que no lee la fila
  de fuera se ejecuta ahí y queda como constante (o como conjunto, para `IN`). Las correlacionadas se
  ejecutan por fila.
- **El acceso**: cada condición de `WHERE` va al primer paso del join que tiene sus columnas. Una
  igualdad entre una columna indexada y algo ya conocido (una constante, o una columna de una tabla
  anterior) se convierte en una búsqueda en el índice. Una igualdad entre dos lados, sin índice, en un
  hash join. Lo demás es recorrer la tabla.
- **El log**: un registro por commit (las filas puestas y quitadas) o por sentencia de esquema (su SQL),
  con longitud y CRC-32. La fibra del log toma lo que se acumuló mientras duraba la sincronización
  anterior, lo escribe de una vez, hace `fs.sync_data` y contesta a todos. Cada 64 MiB de log, el motor
  manda un snapshot (los mismos registros: esquema y filas). El escritor lo guarda (temporal, `fs.sync`,
  `fs.rename`), empieza un log nuevo y borra la generación anterior.
- **Recuperar** es leer el snapshot más nuevo y aplicar los logs que le siguen, registro a registro.
  Si la cola del último log está cortada, se corta y se avisa. Si es otro el que está mal, no arranca.

## Rendimiento

Binario nativo con raylang 1.27.85 en un MacBook (Apple Silicon), `fs.sync_data` en cada grupo de
commits.

`make pgbench`, 100 000 cuentas, 8 clientes, 10 s por prueba:

| prueba | simple | extended | prepared |
|---|---:|---:|---:|
| lectura por clave primaria | 89 306 tps | 67 663 | 65 581 |
| `UPDATE` por clave primaria (un commit sincronizado cada uno) | 64 633 | 52 817 | 54 318 |
| TPC-B (5 sentencias, una fila que tocan todos) | 4 717 | 3 174 | 3 598 |

En el TPC-B se reintenta el 63 % de las transacciones (`40001` en la fila de la sucursal, que tocan
todas). Aun así, al final las cuentas cuadran (114 872 transacciones en el historial). El extendido rinde
menos que el simple porque cada sentencia son cinco mensajes y dos viajes al motor (Describe y Execute).

`make bench`, un millón de filas de cuatro columnas:

| | |
|---|---:|
| cargarlas (1000 `INSERT` de 1000 filas, cada uno un commit) | 4,8 s |
| memoria residente después | 580 MiB |
| `count(*)` | 0,18 s |
| una fila por clave primaria (por `psql`) | 0,03 s |
| `GROUP BY` de 100 grupos con 3 agregados | 0,33 s |
| hash join con una tabla de 100 filas | 0,61 s |
| `ORDER BY price DESC LIMIT 10` (top-N, sin ordenar el millón) | 0,26 s |
| `UPDATE` del 10 % | 0,41 s |
| arrancar desde el log (75 MiB) / desde el snapshot (60 MiB) | 0,93 s / 0,64 s |

Unos 580 bytes por fila: cada celda es un valor de un enum dentro de un array.

## Hallazgos de dogfood

En `../findings/closed/2026-10/raysql-1.27.85.md`. Re-medido con 1.27.86 y db 0.7.0: #298, #299, #301 y #303 arreglados, y sus rodeos quitados (`fmt_float` es ahora `math.format_float`, el top-N usa `insert_at`, el test de NULL usa `query_opt`); #300 parcial con db 0.7.1 (`query_opt`/`exec_opt` y doc en inglés; falta la versión con pool); #302 documentado.

Lo que se encontró con 1.27.85:

- **#298 [B]**: la VM junta las constantes `0.0` y `-0.0`, y en un programa que tenga las dos, una sale
  con el signo de la otra. El nativo no lo hace. Salió al comparar el formato de float8 con PostgreSQL.
- **#299 [D/E]**: un float solo se imprime en posicional (`1e100` son 101 caracteres), y no hay nada para
  elegir exponente o precisión. raysql reconstruye el formato de PostgreSQL a partir de `to_string`.
- **#300 [E, db]**: `db/postgres.query` no distingue NULL de `''` (sqlite tiene `query_opt`), y su
  documentación mezcla español e inglés.
- **#301 [D/E]**: `net.tls_accept` toma el texto del PEM, no una ruta. La doc no lo dice, y con una ruta
  el error es «the PEM contains no certificate».
- **#302 [D/E]**: lo que captura `spawn` se copia entero al heap de la fibra nueva, y el original no se
  libera. Recuperar la base fuera de la fibra del motor doblaba la memoria tras un reinicio (1161 → 653
  MiB al moverlo dentro).
- **#303 [E]**: los arrays no tienen `remove(i)` ni `insert(i, x)`, y `xs.remove(0)` dice «expected
  Map<K, V>».
- **#280** (de rayblob) sigue: un `Result` literal enviado a un canal no compila en nativo (E0282).

Lo que salió bien: el motor compiló a la primera en la VM y en nativo, salvo el #280. El primer `psql`
contra el servidor dio la respuesta correcta a la primera. Los `@test` pasan igual en VM y en nativo.
`std/crypto` tenía todo lo de SCRAM (`pbkdf2_hmac_sha256`, `hmac_sha256`, `sha256`). `fs.sync_data`,
`fs.rename` y `fs.try_lock` dan un log que sobrevive al `kill -9`. `pgbench` de PostgreSQL funcionó en los
tres modos de protocolo sin tocar nada.
