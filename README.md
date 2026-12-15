# running-deals

Detector personal de ofertas **reales** de zapatillas de running en tiendas argentinas, **en mi talle**. Sigue precios y stock por talle de unos pocos modelos (Nike Alphafly / Vaporfly / Vomero Premium, adidas Adios Pro / Evo SL) en Newsport, Dexter, moov, stockcenter y nike.com.ar, y guarda el historial para detectar descuentos de verdad.

Es un proyecto de uso personal y de baja frecuencia:
- como mucho un request cada pocos segundos por dominio, sin concurrencia contra el mismo sitio;
- respeta robots.txt;
- ante un bloqueo o un desafío, la corrida queda `blocked`. No se resuelven CAPTCHAs, no se rotan proxies y no se usan plugins stealth.

## Cómo corre

| Componente | Dónde |
|---|---|
| Newsport, Dexter, moov, stockcenter | GitHub Actions (`.github/workflows/tick.yml`, cada 15 min decide qué toca) |
| nike.com.ar | Solo en una Mac (LaunchAgent; necesita Chrome visible) |
| Base de datos | Supabase Postgres (plan Free) |
| Aviso diario | Telegram |

Puesta en marcha paso a paso: [`docs/cloud-setup.md`](docs/cloud-setup.md).

## Desarrollo

```bash
uv sync
uv run pytest                 # sin red, contra tests/fixtures/
uv run ruff check . && uv run ruff format --check . && uv run mypy
scripts/test_pg.sh up         # opcional: tests de storage también contra Postgres (docker)
```

Más detalle:
- decisiones y estado: [`CLAUDE.md`](CLAUDE.md);
- discovery de cada tienda: [`docs/discovery.md`](docs/discovery.md);
- talles: [`docs/sizing.md`](docs/sizing.md).
