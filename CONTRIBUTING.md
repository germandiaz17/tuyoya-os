# Contribuir a TuyOS

Gracias por mirar el código. Esta guía resume cómo preparar el entorno y las reglas que el repositorio comprueba solo.

## Entorno

- Backend: Python 3.12 o superior. Desde `backend/`: `python -m venv .venv && . .venv/bin/activate && pip install -e ".[dev]"`.
- Frontend: Node con npm 10 (ver `packageManager` en `frontend/package.json`). Desde `frontend/`: `npm ci`.
- Demo sin cuentas externas: `make demo` (Docker Compose 2.24.4 o superior). Se niega si ya existe un `.env`; usa un clon aparte.
- Para trabajar con servicios reales, copia `.env.example` a `.env` y nunca lo subas al repositorio.

## Comandos

```bash
make test           # pruebas del backend (no usa red ni secretos)
make lint           # ruff check app tests
make build          # npm ci y ng build del frontend (NPM_CI=0 salta npm ci)
make verify         # documentos: rutas, símbolos, ids de test, métricas
make check-comments # cambios solo de comentarios y docstrings frente a un snapshot (BASE=...)
make ci             # test, lint, build y verify
```

Si tus carpetas se llaman distinto, pasa `BACKEND=`, `FRONTEND=` y `PY=` (por ejemplo `make test BACKEND=be PY=/ruta/al/python`).

## Convenciones

- **Idioma:** el código, los identificadores y los docstrings van en inglés. La interfaz y los mensajes al cliente van en español de Colombia.
- **Estilo:** ruff con línea de 100 columnas (reglas `E`, `F`, `I`, `B` y `UP`, ver `backend/pyproject.toml`).
- **Docstrings (módulo):** una línea que diga qué es en términos de TuyOS, luego `Why:`, `Invariants:`, `On failure:` y `Tests:` cuando aporten. Solo se citan archivos de test que existan.
- **Docstrings (función):** solo las que no son obvias; una frase imperativa y el porqué o el invariante. No repetir el código y no afirmar nada que no se vea en él.
- **No añadir docstrings a las funciones `@mcp.tool` de `backend/app/agent_mcp.py`:** su `description=` ya es el texto que leen los agentes. Tampoco se tocan las descripciones de `TOOLS` del asistente: se envían tal cual al modelo.
- **TypeScript:** una cabecera `/** ... */` antes de los imports y JSDoc corto en lo exportado. No se editan los literales `template:` ni `styles:` al documentar.
- **Cambios de solo comentarios:** `make check-comments` compara contra una copia previa y falla si cambió algo que no sea un comentario, un docstring o los metadatos de OpenAPI.
- **Tests:** todo cambio de comportamiento lleva su test. Los tests no llaman a la red; usan los dobles de [docs/TESTING.md](docs/TESTING.md).

## Documentación

- Cada cifra de los documentos va entre marcadores de métrica (un comentario HTML que empieza por `metric:` y el nombre de la métrica, ver cualquier tabla de [EVALUATION.md](EVALUATION.md)); `scripts/verify_claims.sh --fix` actualiza los valores.
- Cada ruta, símbolo o test citado se escribe así y se comprueba con `make verify`: `` `backend/app/services/dropi_mcp.py:McpDropi.find_orders` `` y `` `tests/test_x.py::test_y` ``.
- Sin cifras de impacto que no tengan una medición con fuente, y sin comentarios HTML distintos de los marcadores.
- Tras cambiar rutas o archivos, regenera el mapa del código con `make codemap` y la especificación con `make openapi`.

## Pull requests

Describe qué cambia y por qué, y deja `make ci` en verde. Los problemas de seguridad no van en un issue público: mira [SECURITY.md](SECURITY.md).
