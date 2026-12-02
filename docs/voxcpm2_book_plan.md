# VoxCPM2 book renderer — plan de implementación

Leyenda: ✅ ejecutado · ⬜ pendiente.

## Decisiones cerradas

- ✅ Salida única `.m4b` con marcadores de capítulo; los WAV por capítulo son caché interna.
- ✅ GPU gratuita T4, sin fallback automático a GPUs de pago.
- ✅ VoxCPM2 cargado directamente en GPU (`device="cuda:0"`).
- ✅ Cloudflare Quick Tunnel con token de API propio.
- ✅ `google-colab-cli` como orquestador principal; Playwright solo fallback documentado.
- ✅ Sin fallback silencioso a Edge, OmniVoice, Modal u otros motores.

## Fase 0 — Documentación y scaffold

- ✅ Crear este plan con estado por fase.
- ✅ Crear paquete `apps/news/src/voxcpm2_book/`.
- ✅ Añadir entry point `voxcpm2-book`.
- ✅ Implementar `doctor` (colab, ffmpeg/rubberband, pandoc, Calibre, LLM, espacio).

## Fase 1 — Contrato del servidor Colab

- ✅ FastAPI autocontenido para Colab.
- ✅ Modo fake determinista para tests sin GPU.
- ✅ Motor real VoxCPM2 con carga directa en `cuda:0`.
- ✅ Auth por `Authorization: Bearer` y `X-API-Key`.
- ✅ Endpoints `/health/live`, `/health`, `/voices/clone`, `/voices`, `/tts`.
- ✅ Clonación con fingerprint estable de audio + transcripción.
- ✅ Serialización de inferencia y límites de tamaño.
- ✅ `serve_colab.py` con uvicorn, Cloudflare y heartbeat.
- ✅ `colab_requirements.txt`.

## Fase 2 — Cliente y documentos

- ✅ Cliente HTTP async con auth, health, clone, list y tts.
- ✅ Reintentos acotados para 502/503/504/timeouts.
- ✅ Carga PDF/EPUB/TXT/MD reutilizando el extractor actual.
- ✅ DOCX con `pandoc` a Markdown.
- ✅ MOBI/AZW3 con Calibre a EPUB.
- ✅ Límite de caracteres configurable para libros largos.
- ✅ Portada y metadatos de título/autor.

## Fase 3 — Plan LLM y prosodia

- ✅ Modelos de plan por capítulo/bloque.
- ✅ Plan LLM con overrides de speaker/speed/pitch/pausa.
- ✅ Modo `--no-llm`.
- ✅ Caché de plan por hash en `<jobs-dir>/.plans`; `--replan` la ignora.
- ✅ Validación estricta de rangos y cast.
- ✅ `atempo` para velocidad y `rubberband` para pitch/formantes.
- ✅ Resample a WAV canónico 24 kHz mono.

## Fase 4 — Renderer, checkpoints y M4B

- ✅ Manifest, lock y escritura atómica.
- ✅ Chunks con clave de caché por texto/voz/prosodia/modelo.
- ✅ Capítulos completos solo tras todos sus chunks.
- ✅ Reanudación tras caída de Colab o del proceso local.
- ✅ Re-clonado de voces al cambiar de sesión sin invalidar chunks.
- ✅ M4B con capítulos, loudnorm y portada opcional.
- ✅ Validación con `ffprobe -show_chapters`.

## Fase 5 — Orquestación Colab

- ✅ `colab new --gpu T4`, instalación y upload de sesión.
- ✅ `colab exec` largo con heartbeat y `--timeout 0`.
- ✅ Descarga de `endpoint.json` y verificación de salud.
- ✅ Cloudflare Quick Tunnel + token.
- ✅ `colab stop` en finally salvo `--keep-session`.
- ✅ Relanzado único de sesión ante errores transitorios; no aplica con `--endpoint-file` ni `--keep-session`.

## Fase 6 — Tests y verificación

- ✅ Tests del servidor fake, auth y contrato.
- ✅ Tests del cliente HTTP.
- ✅ Tests de documentos y conversión.
- ✅ Tests de plan, prosodia y caché.
- ✅ Tests del renderer, resume y M4B.
- ✅ Tests del orquestador Colab con subprocess mockeado.
- ✅ Manual de ejecución en `docs/voxcpm2_book_manual.md`.
- ✅ `make check` verde (2030 tests news + 543 gateway).
- ⬜ Prueba manual E2E en T4 con un libro corto.

## Fase 7 — TUI de entrada y progreso

- ✅ TUI `curses` stdlib en `apps/news/src/voxcpm2_book/tui.py`, sin dependencias nuevas.
- ✅ Pantallas Libro/Voces/Opciones/Progreso/Resultado con navegación y ayuda.
- ✅ Explorador de archivos filtrado por extensión para libro, portada, audio/transcripción y directorios.
- ✅ Registro de voces desde la TUI y conversión de valores a `argparse.Namespace` del CLI.
- ✅ Progreso en páginas/capítulos y porcentaje desde mensajes del renderer con totales de chunks.
- ✅ Subcomando `voxcpm2-book tui` y test headless del controlador, browser y progreso.
- ✅ Manual actualizado en `docs/voxcpm2_book_manual.md`.

## Pendiente fuera del MVP

- ⬜ Playwright/colabsh como fallback real.
- ⬜ `colab ssh --proxy-mode` sin túnel público.
- ⬜ OCR para PDFs escaneados.
- ⬜ Exportación opcional de audio por capítulo.
- ⬜ Integración del servidor en el gateway de TTS.
- ⬜ Reanudación automática multi-sesión sin intervención.
