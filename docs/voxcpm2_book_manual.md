# Manual: audiolibro VoxCPM2 en Colab T4

Este manual describe cómo generar un `.m4b` desde el repo `newsvoice`, usando la GPU gratuita T4 de Colab.

## Modo interactivo (TUI)

La forma más cómoda de introducir los datos del audiolibro es el subcomando `tui`, que usa solo `curses` de la biblioteca estándar:

```bash
cd /home/jordi/aider_projects/newsvoice
export PATH="$PWD/.venv-colab/bin:$PATH"
export PYTHONPATH="$PWD/apps/news:$PWD/libs/tts_contract"

"$PWD/.venv/bin/python" -m src.voxcpm2_book.cli tui
```

La TUI tiene cinco pantallas: **Libro**, **Voces**, **Opciones**, **Progreso** y **Resultado**.

- En `Libro` se eligen el archivo de entrada, título, autor, idioma, portada opcional y directorio de trabajos.
- En `Voces` se registran voc nuevas con audio + transcripción y se fijan narrador/reparto.
- En `Opciones` se ajustan capítulos/chunks y se lanza el render en T4.
- En `Progreso` se muestra la página/capítulo actual, el chunk y un porcentaje calculado desde los eventos del renderer.
- En `Resultado` se ve la ruta del M4B, el número de capítulos y los chunks nuevos.

Teclas: `↑/↓` o `Tab` mover, `Enter` editar/activar, `o` abrir el explorador del campo, `Espacio` alternar booleanos, `PgUp/PgDn` cambiar de pantalla, `Esc` atrás, `F1`/`?` ayuda y `q`/`F10` salir.

Se necesita una terminal real con `TERM` válido; la TUI se niega a arrancar con entrada/salida redirigida.

## Estado de la instalación

- CLI de Colab: `google-colab-cli==0.8.0`, instalado en `.venv-colab/bin/colab` con Python 3.12.16.
- Aplicación: `.venv/bin/python` (Python 3.11). No mezclar dependencias entre ambos venv.
- `ffmpeg`: disponible.
- `pandoc`/Calibre: opcionales; solo necesarios para DOCX/MOBI/AZW3.
- LLM: configurado en `apps/news/.env` mediante `LLM_MODEL`, `LLM_API_BASE` y, si aplica, `LLM_API_KEY`.
- Prueba E2E real en T4: pendiente; este manual contiene el procedimiento.

## 1. Preparar el entorno

Ejecuta todo desde la raíz del repo:

```bash
cd /home/jordi/aider_projects/newsvoice

export PATH="$PWD/.venv-colab/bin:$PATH"
export PYTHONPATH="$PWD/apps/news:$PWD/libs/tts_contract"

PY="$PWD/.venv/bin/python"

colab version
"$PY" -m src.voxcpm2_book.cli --version
"$PY" -m src.voxcpm2_book.cli doctor
```

`doctor` debe mostrar `OK colab`, `OK ffmpeg` y `OK llm`. Los `MISS` de `pandoc` y `calibre` son opcionales.

La primera llamada a `colab` abre un flujo OAuth2 en el navegador. Para verificar la autenticación:

```bash
colab sessions
```

Si la sesión caduca, vuelve a ejecutar `colab sessions` y completa el consentimiento. No uses `colab auth` para esto: ese comando inyecta credenciales dentro de la VM, no autentica el CLI local.

## 2. Registrar voces de referencia

Necesitas un WAV limpio de 10–30 segundos por voz y su transcripción exacta en un archivo de texto.

```bash
VOICES="$PWD/data/voxcpm2_voices"

"$PY" -m src.voxcpm2_book.cli voices add narrator /ruta/ref-narrador.wav \
  --text-file /ruta/ref-narrador.txt \
  --kind narrator \
  --voices-dir "$VOICES"

"$PY" -m src.voxcpm2_book.cli voices add female /ruta/ref-mujer.wav \
  --text-file /ruta/ref-mujer.txt \
  --kind female \
  --voices-dir "$VOICES"
```

Lista las voces registradas:

```bash
"$PY" -m src.voxcpm2_book.cli voices list --voices-dir "$VOICES"
```

## 3. Renderizar un libro

Formatos admitidos: `epub`, `pdf`, `txt`, `md`, `docx` y `mobi`/`azw3` si están las herramientas opcionales.

```bash
JOBS="$PWD/data/voxcpm2_books"

"$PY" -m src.voxcpm2_book.cli render "/ruta/libro.epub" \
  --language es \
  --narrator narrator \
  --cast narrator,female \
  --voices-dir "$VOICES" \
  --jobs-dir "$JOBS" \
  --chapter-chars 8000 \
  --chunk-chars 1200 \
  --gpu T4 \
  --startup-timeout 900 \
  --wait-timeout 900
```

El comando:

1. Crea o reabre el job en `$JOBS/<titulo>-<hash>/`.
2. Genera el plan LLM de voces/prosodia y lo guarda en `plan.json`.
3. Crea una sesión T4, instala dependencias y levanta el servidor VoxCPM2.
4. Sintetiza chunks y capítulos con caché.
5. Ensambla el M4B con capítulos.
6. Detiene la sesión Colab, salvo que se use `--keep-session`.

Salida:

```text
job: data/voxcpm2_books/<titulo>-<hash>
m4b: data/voxcpm2_books/<titulo>-<hash>/output/<titulo>.m4b
chapters: N
new chunks: M
```

Parámetros útiles:

- `--no-llm`: usa plan neutro; no necesita LLM, pero todas las voces serán el narrador.
- `--replan`: ignora `plan.json` y la caché de planes en `$JOBS/.plans/`.
- `--fake`: prueba el flujo con audio determinista, sin cargar el modelo real.
- `--keep-session`: conserva la sesión Colab al terminar.
- `--cover /ruta/portada.jpg`: añade portada al M4B.
- `--candidates 1 --cfg 2.0 --timesteps 10`: ajustes por chunk.
- `--no-loudnorm`: desactiva normalización de loudness.

## 4. Reanudar un render interrumpido

Si Colab se cae o el proceso local se interrumpe, usa el `job:` impreso por el render:

```bash
"$PY" -m src.voxcpm2_book.cli resume \
  --job "$JOBS/<titulo>-<hash>" \
  --language es \
  --narrator narrator \
  --cast narrator,female \
  --voices-dir "$VOICES" \
  --jobs-dir "$JOBS" \
  --gpu T4
```

Los chunks y capítulos ya completados se reutilizan. Si el fallo fue transitorio, el comando relanza la sesión una vez automáticamente. Con `--endpoint-file` o `--keep-session` no hay relanzado automático.

## 5. Gestionar la sesión manualmente

El render crea y detiene la sesión por sí solo. Para inspeccionarla o reutilizarla:

```bash
colab new -s voxcpm2 --gpu T4
colab status -s voxcpm2
colab sessions
colab stop -s voxcpm2
```

Si quieres que el render use esa sesión, conserva el `endpoint.json` local y pásalo con:

```bash
"$PY" -m src.voxcpm2_book.cli render "/ruta/libro.epub" \
  --endpoint-file data/voxcpm2_colab/voxcpm2/endpoint.json \
  --narrator narrator \
  --voices-dir "$VOICES" \
  --jobs-dir "$JOBS"
```

No compartas `endpoint.json`: contiene el token de la API local expuesta por el túnel.

## 6. Verificar el M4B

```bash
ffprobe -v error -show_chapters -of json \
  "$JOBS/<titulo>-<hash>/output/<titulo>.m4b"
```

Debe devolver un número de capítulos igual al impreso por `chapters: N`.

## 7. Solución de problemas

- `doctor` muestra `MISS colab`: falta `export PATH="$PWD/.venv-colab/bin:$PATH"` en la shell actual.
- Error 401/403 de Colab: ejecuta `colab sessions` y completa OAuth2 de nuevo.
- `colab new --gpu T4` falla con 400: la cuenta no tiene T4 disponible; no hay fallback automático a GPUs de pago.
- `endpoint token does not match this local session`: borra `data/voxcpm2_colab/<sesion>/endpoint.json` y vuelve a renderizar.
- `model not ready before timeout`: revisa `data/voxcpm2_colab/<sesion>/colab-exec.log`; si el modelo cargó tarde, usa `resume`.
- Muchos `warnings` de plan LLM: revisa `LLM_*` en `apps/news/.env` o usa `--replan`; para omitir LLM usa `--no-llm`.
- Sesión muerta a mitad del libro: ejecuta `resume`; los chunks cacheados no se regeneran.
- Para un smoke test sin modelo real: añade `--fake` al render.
