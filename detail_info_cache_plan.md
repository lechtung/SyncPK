# Plan Integral: Ficha y Panel de Detalle Multimedia (SyncPK)

> **Estado de la arquitectura (Decisión final):**
> - **Implementado:** Panel de detalle cinematográfico (Película, Serie, Temporadas y Episodios) con llamadas **paralelizadas** en backend, **caché ligera en memoria RAM** (TTL 15 min TMDB / 30 min puntuaciones, sin tablas ni disco) y **carga progresiva de puntuaciones externas** opcionales (OMDb/MDBList) para abrir la ficha al instante con TMDB.
> - **Descartado:** La caché persistente en base de datos (`tmdb_meta`) y la caché local de *stills* en disco se han **descartado deliberadamente por ser innecesarias en un ámbito local / self-hosted de un único usuario** (ver Sección 3).

Este documento define la arquitectura, diseño de interfaz y modelo de datos para sustituir los enlaces externos a TMDB por un **Panel de Detalle Cinemático Integrado** dentro de SyncPK, abarcando **Películas**, **Series** y **Episodios**, con soporte multi-proveedor de puntuaciones (*TMDB, IMDb, Rotten Tomatoes, Metacritic*).

---

## 1. Estrategia de Puntuaciones Externas: OMDb y MDBList (Opcionales)

### 1.1. Diagnóstico de Proveedores
* **TMDB nativo:** Solo proporciona su propia nota (`vote_average` y `vote_count`) y el enlace/ID a IMDb (`external_ids.imdb_id`). No incluye notas de Rotten Tomatoes ni de IMDb.
* **OMDb API:**
  * *Cómo funciona:* Se consulta mediante el `imdb_id` (que TMDB nos da gratis en la llamada principal).
  * *Puntuaciones:* Devuelve **IMDb** (nota y votos), **Rotten Tomatoes** (Tomatometer y Audience) y **Metacritic**.
  * *Registro:* **Ultra-simple.** Solo requiere poner el email en su web y hacer clic en el enlace de activación que envían. Cero contraseñas.
  * *Límite gratuito:* 1.000 peticiones diarias por IP/clave (de sobra para una instalación self-hosted con caché permanente).
* **MDBList API:**
  * *Cómo funciona:* Se consulta directamente por `tmdb_id` (sin depender de IMDb).
  * *Puntuaciones:* Devuelve IMDb, TMDB, Rotten Tomatoes, Metacritic, Letterboxd y Trakt.
  * *Registro:* Requiere registrarse con cuenta y contraseña.
  * *Límite gratuito:* ~1.000 peticiones diarias.

### 1.2. Decisión de Producto: Claves Opcionales y Proveedor Híbrido
En la pantalla de Configuración y en el Asistente Inicial (Wizard), justo debajo de la API Key de TMDB:

1. Se añaden campos para **OMDb API Key** y/o **MDBList API Key**.
2. Están marcados explícitamente como **`OPCIONAL (Puntuaciones externas IMDb, RT y Metacritic)`**.
3. Se recomienda **OMDb** con un texto de ayuda de 1 línea: *«Recomendado OMDb por rapidez (registro en 10 segundos solo con email en omdbapi.com/apikey.aspx)»*.
4. **Regla de oro de diseño:** Si el usuario no introduce ninguna clave externa, la interfaz se adapta automáticamente y muestra **únicamente la puntuación oficial de TMDB**, sin dejar huecos vacíos, textos rotos ni avisos molestos.
5. Al guardar la clave en Ajustes, el backend hace un ping de validación rápido (como ya se hace con TMDB).

```mermaid
graph TD
    UserClick[Clic en Tarjeta] --> CheckRatingCache{¿Puntuaciones en caché?}
    CheckRatingCache -- Sí --> RenderScores[Pintar insignias de puntuación]
    CheckRatingCache -- No / Vencidas --> CheckKeys{¿Hay claves configuradas?}
    CheckKeys -- MDBList presente --> FetchMDB[Llamar MDBList con tmdb_id]
    CheckKeys -- Solo OMDb presente --> FetchOMDb[Llamar OMDb con imdb_id de TMDB]
    CheckKeys -- Ninguna --> TMDBOnly[Mostrar únicamente estrella TMDB]
    FetchMDB --> CacheRatings[Guardar en ratings_cache]
    FetchOMDb --> CacheRatings
    CacheRatings --> RenderScores
```

---

## 2. Qué Mostrar en Cada Entidad: Película, Serie y Episodio

La interfaz mantendrá una **jerarquía visual unificada** en los tres casos: Cabecera cinemática > Fila de Puntuaciones > Tu Historial SyncPK (arriba, valor diferencial) > Sinopsis > Reparto / Temporadas > Acciones y salida a TMDB.

```
┌────────────────────────────────────────────────────────────────────────┐
│ [BACKDROP PANORÁMICO DIFUMINADO DE CABECERA]                           │
│                                                                        │
│ ┌──────────┐  TÍTULO OFICIAL (AÑO)                  [ ⭐ 8.4 TMDB ]    │
│ │          │  Título original · Clasificación edad  [ 🍅 92% RT   ]    │
│ │  PÓSTER  │  Género 1 · Género 2 · Duración        [ 🎬 8.6 IMDb ]    │
│ │          │                                                           │
│ └──────────┘  TU HISTORIAL EN SYNCPK:                                  │
│               Visto 2 veces · Última: 18 Oct 2026 (Plex)               │
│               [ 📅 Cambiar fecha ] [ 🔍 Corregir ] [ 🗑️ Borrar ]        │
├────────────────────────────────────────────────────────────────────────┤
│ SINOPSIS: Texto argumental localizado con fallback a inglés...         │
├────────────────────────────────────────────────────────────────────────┤
│ REPARTO PRINCIPAL (Cast horizontal con avatar TMDB + Personaje)        │
├────────────────────────────────────────────────────────────────────────┤
│ PIE: [ Refrescar metadatos ↻ ]                     [ Ver en TMDB ↗ ]  │
└────────────────────────────────────────────────────────────────────────┘
```

---

### 2.1. Ficha de PELÍCULA (`kind = 'movie'`)

* **Cabecera Cinemática:**
  * Backdrop en alta resolución con gradiente hacia el fondo oscuro de SyncPK.
  * Póster flotante con sombra suave.
  * Título en tu idioma + Título original (si es diferente).
  * Tagline / Eslogan promocional oficial en cursiva.
  * Año de estreno, duración total (`1h 54m`), clasificación por edad (`+16`, `PG-13`, etc.).
  * Píldoras de géneros (*Ciencia ficción*, *Suspense*, *Drama*).
* **Fila de Puntuaciones (Multi-insignia):**
  * `[ ⭐ 8.3 / 10 · TMDB ]`
  * `[ 🎬 8.6 / 10 · IMDb ]` (si hay OMDb/MDBList)
  * `[ 🍅 94% · Rotten Tomatoes ]` (si hay)
  * `[ Ⓜ️ 82 / 100 · Metacritic ]` (si hay)
* **Tu Historial en SyncPK (Bloque Exclusivo):**
  * Contador de reproducciones: *«Visto 3 veces en tu biblioteca»*.
  * Detalle de cada visionado: Fecha exacta, hora y cliente de entrada (*Plex Server* o *Kodi Salón*).
  * Botones de acción rápida en línea: `[ 📅 Cambiar fecha ]`, `[ 🔍 Corregir coincidencia ]`, `[ 🗑️ Borrar ]`.
* **Colección / Saga (si pertenece a una):**
  * Píldora elegante: *«Pertenece a: Colección El Caballero Oscuro»* (TMDB `belongs_to_collection`).
* **Sinopsis:** Argumento completo en tu idioma.
* **Equipo y Reparto:**
  * Director(es) y Guionista(s).
  * 6 a 8 actores principales con foto de avatar redonda (vía CDN de TMDB) + Nombre real + Personaje.
* **Pie:** Botón de refresco forzado y botón `Abrir en TMDB ↗` (con enlace a IMDb si está disponible).

---

### 2.2. Ficha de SERIE (`kind = 'tv'`)

* **Cabecera Cinemática:**
  * Backdrop de la serie, póster oficial, título y años de emisión (`2019 - 2023` o `2024 - Presente`).
  * Estado de emisión en píldora con color dinámico:
    * 🟢 *En emisión (Returning Series)*
    * ⚪ *Finalizada (Ended)*
    * 🔴 *Cancelada (Canceled)*
  * Cadena / Network de emisión (ej. *HBO*, *Apple TV+*, *AMC*).
  * Clasificación por edad y géneros.
* **Fila de Puntuaciones:** TMDB + IMDb (y RT/Metacritic si la serie cuenta con ellas).
* **Tu Progreso en SyncPK (Gamificación y Estadísticas Reales):**
  * Barra de progreso porcentual: *«Has visto 48 de 73 episodios (65%)»*.
  * Tiempo total invertido en la serie: *«36 horas y 40 minutos acumulados»*.
  * Fechas de tu primer y último visionado en la serie.
* **Próximo Episodio (si está en emisión):**
  * Píldora informativa: *«Próximo: T4 · E01 (24 de noviembre de 2026)»* (`next_episode_to_air`).
* **Navegador de Temporadas y Episodios:**
  * Selector por pestañas de temporadas: `[ T1 (12/12) ✓ ]`, `[ T2 (8/10) ]`, `[ T3 (0/12) ]`.
  * Al hacer clic en una temporada, despliega la lista compacta de episodios con:
    * Número y miniatura del episodio (still).
    * Título del capítulo.
    * Indicador visual de si está marcado como visto en SyncPK (con la fecha en que lo viste).
    * Clic en el episodio abre la ficha del Episodio.
* **Creadores y Reparto Principal:** Creador de la serie + 6 actores fijos principales.

---

### 2.3. Ficha de EPISODIO (`kind = 'episode'`)

* **Cabecera Especial con Thumbnail Panorámico:**
  * Imagen representativa del capítulo (**Still 16:9**), en lugar del póster vertical, con el fanart general de la serie como fondo ambiental desenfocado.
  * **Ruta de migas navegable (Breadcrumb interactivo):**
    * `[ The Big Bang Theory ] > [ Temporada 3 ] > Episodio 23`
    * Hacer clic en el nombre de la serie navega directamente a la ficha de la serie sin cerrar el visor.
  * Título oficial del episodio y fecha de emisión original en televisión.
  * Duración exacta del episodio.
* **Navegación Fluida entre Episodios:**
  * Botones laterales directos: `[ ◀ Anterior (T3 · E22) ]` y `[ Siguiente (T3 · E24) ▶ ]`.
  * Como la temporada entera se descarga en bloque, cambiar de episodio es **inmediato (0 ms)** sin recargar el modal.
* **Puntuaciones del Episodio:** Nota específica del episodio en TMDB (y en IMDb si OMDb la proporciona).
* **Tu Historial en este Episodio:**
  * Fecha y hora en que lo viste, servidor de origen (*Plex* / *Kodi*).
  * Botones: `[ 📅 Cambiar fecha ]`, `[ 🔍 Corregir coincidencia ]`, `[ 🗑️ Borrar ]`.
* **Sinopsis del Episodio:** Argumento con fallback automático a inglés si en TMDB aún no está traducido.
* **Créditos del Capítulo:** Director del episodio, guionista y **estrellas invitadas (Guest Stars)** exclusivas de ese capítulo.

---

## 3. Arquitectura de Almacenamiento: Caché en BD (DESCARTADA)

> **Decisión arquitectónica:** Finalmente **se descarta implementar la tabla `tmdb_meta` y la caché persistente en SQLite** (así como la carpeta `data/cache/stills`), ya que resulta innecesaria y sobredimensionada para un entorno local / self-hosted de un único usuario:
> - **Cuotas sobradas:** TMDB no impone límite diario y OMDb/MDBList ofrecen ~1.000 peticiones/día, muy por encima del uso real al abrir fichas manualmente.
> - **Datos siempre frescos:** Consultando en directo (`/api/media/details_live`, `/api/media/episode_details`, `/api/media/season_details`, `/api/media/show_seasons`) se evitan problemas de datos caducados, TTLs diferenciados (24h vs 90d), invalidación por cambio de idioma y mantenimiento extra en SQLite/disco.
> - **Rol exclusivo de OMDb / MDBList:** Con TMDB se obtiene el 100 % de la ficha (títulos, sinopsis, reparto, créditos, edades, temporadas, episodios, imágenes y nota TMDB). OMDb y MDBList son completamente opcionales y **solo aportan las puntuaciones externas** (IMDb, Rotten Tomatoes y Metacritic).
>
> *(Se conserva a continuación el diseño original de caché únicamente como referencia histórica por si en el futuro el proyecto escalara a un entorno multiusuario.)*

### 3.0. Diseño original (no implementado)

Para resolver de forma brillante el debate entre coste de llamadas y granularidad:

1. **En la descarga a TMDB:**
   * Cuando se solicita un episodio de una serie por primera vez, el backend ejecuta **1 sola llamada a la temporada completa**:
     `https://api.themoviedb.org/3/tv/{show_id}/season/{season_number}?language={lang}&append_to_response=credits`
   * Esa respuesta trae los metadatos y créditos de los 24 episodios de una tacada.
2. **En la base de datos SQLite (`tmdb_meta`):**
   * El backend almacena:
     * 1 fila con `kind = 'season'` para los metadatos de la temporada.
     * N filas con `kind = 'episode'` (una por cada capítulo).
   * **Ventajas gigantescas:**
     * Cuando el usuario pulsa un episodio individual, la consulta SQL busca solo ese registro (JSON ultraligero de 1 KB).
     * No hay que parsear un JSON mastodóntico de 24 episodios en cada clic.
     * Los episodios futuros de esa temporada quedan cacheados para siempre con coste 0.

### 3.1. Esquema Definitivo de Base de Datos

```sql
CREATE TABLE IF NOT EXISTS tmdb_meta (
    tmdb_id         INTEGER NOT NULL,
    kind            TEXT NOT NULL,        -- 'movie' | 'tv' | 'season' | 'episode'
    season_number   INTEGER DEFAULT 0,    -- 0 para películas y fichas generales de serie
    episode_number  INTEGER DEFAULT 0,    -- 0 para fichas de serie o temporada
    lang            TEXT NOT NULL,        -- 'es', 'en', 'de', 'fr', etc.
    
    -- DATOS ARTÍSTICOS ESTABLES (JSON estructurado)
    -- overview, genres, tagline, cast (top 8), crew (directores/guionistas), collection, still_path
    data            TEXT NOT NULL,        
    
    -- DATOS VOLÁTILES (Columnas directas para refresco selectivo)
    vote_average    REAL DEFAULT 0.0,
    vote_count      INTEGER DEFAULT 0,
    status          TEXT DEFAULT NULL,    -- 'Returning Series', 'Ended', 'Released'
    season_count    INTEGER DEFAULT 0,
    episode_count   INTEGER DEFAULT 0,
    
    -- IDENTIFICADORES EXTERNOS
    imdb_id         TEXT DEFAULT NULL,
    
    -- PUNTUACIONES EXTERNAS (OMDb / MDBList)
    imdb_score      REAL DEFAULT NULL,
    imdb_votes      INTEGER DEFAULT NULL,
    rt_score        INTEGER DEFAULT NULL,  -- Tomatometer (ej. 92)
    metacritic_score INTEGER DEFAULT NULL, -- Metascore (ej. 84)
    ratings_provider TEXT DEFAULT NULL,   -- 'omdb' | 'mdblist'
    ratings_updated_at INTEGER DEFAULT 0, -- Timestamp de última consulta de notas
    
    -- CONTROL DE TIEMPOS Y CACHÉ
    fetched_at      INTEGER NOT NULL,     -- Timestamp de primera descarga
    refreshed_at    INTEGER NOT NULL,     -- Timestamp del último chequeo
    not_found       INTEGER DEFAULT 0,    -- 1 si TMDB dio 404 (evita reintentos)
    schema_version  INTEGER DEFAULT 1,
    
    PRIMARY KEY (tmdb_id, kind, season_number, episode_number, lang)
);

CREATE INDEX IF NOT EXISTS idx_tmdb_meta_lookup 
ON tmdb_meta (tmdb_id, kind, lang);

CREATE INDEX IF NOT EXISTS idx_tmdb_meta_episode
ON tmdb_meta (tmdb_id, season_number, episode_number);
```

---

## 4. Política de Caché de Imágenes (Implementación Final)

* **Pósteres y Fanarts:** Se almacenan localmente en el disco del servidor dentro de `DATA_DIR/cache/posters` y `DATA_DIR/cache/fanarts` (en LXC `/var/lib/syncpk/cache/...`).
* **Miniaturas de Episodios (Stills 16:9) y Fotos del Reparto:** Se cargan **directamente desde el CDN de TMDB** (`https://image.tmdb.org/t/p/...`) sin crear ninguna carpeta `data/cache/stills` en disco (la caché local de *stills* se descartó junto con la tabla `tmdb_meta` en la Sección 3).
  * *Razón:* Ocupan 0 bytes en disco, no penalizan SQLite y el navegador las cachea localmente.

---

## 5. Endpoints Backend en FastAPI (Implementación Final)

> *(Nota: los endpoints `GET /api/media/details`, `POST /api/media/refresh_details` y `POST /api/config/test_ratings_key` del borrador inicial de caché en SQLite fueron sustituidos por los siguientes endpoints en directo con caché en memoria RAM TTL 15/30 min):*

1. `GET /api/media/details_live` — Ficha completa de película o serie en directo (`include_ratings=false` para apertura instantánea).
2. `GET /api/media/episode_details` — Ficha completa de episodio (paraleliza episodio + serie).
3. `GET /api/media/season_details` y `GET /api/media/show_seasons` — Navegación de temporadas y episodios.
4. `GET /api/media/ratings` — Carga progresiva en segundo plano de puntuaciones externas (OMDb / MDBList).
5. `POST /api/setup/test-tmdb`, `POST /api/setup/test-omdb`, `POST /api/setup/test-mdblist` — Validación de claves desde el Wizard y Ajustes.

---

## 6. Plan de Implementación Ordenado

```
Paso 1: Backend - Tabla tmdb_meta y cliente OMDb/MDBList en server/main.py
Paso 2: Ajustes - Campos opcionales de OMDb y MDBList en Wizard y Ajustes (dashboard.html + app.js)
Paso 3: Frontend - Maquetación y estilos del modal cinematográfico para Película, Serie y Episodio
Paso 4: Interactividad - Conexión de clics en tarjetas, navegación anterior/siguiente y datos propios
Paso 5: Localización - Traducción de todos los nuevos textos a los 8 idiomas oficiales
Paso 6: Verificación en vivo y actualización de changes.diff
```
