# Talles (2026-12-15)

Clave canónica: **`size_us`** (US de hombre). Cada snapshot guarda además `size_raw` (la etiqueta tal cual) y `size_system` (AR/US/UK/EU/CM). Si un talle no se puede convertir con certeza, queda `size_us = NULL` y **no participa de las alertas**. Las tablas (solo Nike) están como datos en `config/size_charts.yaml`, con fuente y fecha. Para ver el mapeo vigente: `running-deals sizes`.

## Tu talle de referencia

adidas Terrex Agravic Speed 2: etiqueta **AR 43 / UK 10 / US 10.5**.

| Marca | Talle(s) US | Estado |
|---|---|---|
| adidas | **AR 43 / UK 10 / US 10.5** (etiqueta) | exacto: match directo de etiqueta, sin conversión |
| Nike | **10.5 y 11** | ✅ confirmado el 2026-12-15 (`nike_confirmed: true`) |

## adidas: match directo de etiqueta (decisión del 2026-12-15)

Tu talle de adidas está definido por la **etiqueta** de una zapatilla que usás, y las tiendas publican esa misma etiqueta de la marca. Por eso **no hay tabla de conversión ni heurística para adidas**:

- `config/tracked.yaml`: `target_sizes.adidas = { match: label, ar: ["43"], uk: ["10"], us: ["10.5"] }`.
- Un snapshot de adidas es "mi talle" si su `size_raw`, en el sistema que usa la tienda (AR en Newsport, lo que corresponda en Dexter/moov/stockcenter), **coincide con tu etiqueta en ese sistema**. En ese caso se guarda `size_us = 10.5`.
- Los demás talles numéricos simples quedan en `NULL`: no hace falta convertirlos.
- Formatos que no se pueden comparar directo (fracciones como `43 1/3`, etiquetas combinadas o ambiguas, talles de mujer, texto) → `NULL` y **se reportan** en el informe de la corrida (`size_issues`, visible en `run-once` y guardado en `runs.report`). No se adivina.
- Con esto, los adidas de Newsport ya cuentan para las alertas (AR 43).

## Cálculo para Nike

1. **Largo de pie de adidas US 10.5 / UK 10 = 27.6 cm** (solo se usó para derivar el talle de Nike; adidas no usa esta tabla).
   - Fuente: tabla de talles que muestra Dexter en cada producto adidas (tooltip US/UK/EU/CM; fixture `tests/fixtures/dexter/product_adki4780.html.gz`). Dice `US 10.5 / UK 10 / EU 44 / CM 27.6`.
   - No es una tabla oficial: adidas.com, adidas.com.ar, adidas.co.uk y adidas.com.au devuelven 403 (Akamai), y no intenté saltar ese bloqueo.
   - Validación cruzada: The Iconic (guía adidas) da 27.6 cm para US 10.5 / UK 10, y Hibbett da 10.9 in = 27.7 cm. Una tercera tabla (evo.com) da 28.5 cm, que coincide con el talle **JP/caja** de adidas (285) y no con el largo de pie.
2. **Tabla oficial de Nike, hombre (nike.com/size-fit/mens-footwear)**, campo `foot_length_cm` del JSON embebido. La página aclara: *"the CM size displayed on shoe boxes and labels is different than Foot Length (cm)"*.

   | US Nike | UK | EU | Largo de pie (cm) | CM de caja |
   |---|---|---|---|---|
   | 9.5 | 8.5 | 43 | 26.7 | 27.5 |
   | 10 | 9 | 44 | 27.1 | 28 |
   | **10.5** | 9.5 | 44.5 | **27.5** | 28.5 |
   | **11** | 10 | 45 | **27.9** | 29 |
   | 11.5 | 10.5 | 45.5 | 28.3 | 29.5 |

3. **27.6 cm cae entre US 10.5 (27.5) y US 11 (27.9)**, así que se siguen los dos, como pediste. Nike recomienda el más grande cuando el largo queda entre dos talles. La diferencia con 10.5 es de 1 mm, menos que el error típico de medición.

> Para confirmar: poné `target_sizes.nike.us: ["10.5", "11"]` (o solo uno) y `nike_confirmed: true` en `config/tracked.yaml`.

Respuesta al comentario del config ("equivalente de 43 AR adidas en AR Nike"): según la tabla AR de nike.com.ar, US 10.5 = **AR 43.5** y US 11 = **AR 44**. Ojo: la etiqueta AR no sirve para comparar entre marcas.

## Trampa encontrada en la guía de nike.com.ar

La guía oficial de nike.com.ar ("calzado-hombre") es una imagen. No se versiona porque es material de Nike; hay una copia local en `data/reference/`, fuera del repo. Su columna **"LARGO DEL PIE (CM)" coincide con el CM de caja** de nike.com (US 10 → 28) y no con el largo de pie (US 10 → 27.1). Además, su columna UK está corrida medio número respecto de nike.com. Por eso **esa tabla solo se usa para AR ↔ US** y nunca para el largo de pie.

## Conversión por tienda

| Tienda | `size_system` | Cómo se obtiene `size_us` |
|---|---|---|
| nike.com.ar | US | Directo (`"9.5"`). Unisex `"H 9 / M 10.5"` → se toma **H** |
| newsport (Nike) | AR | Heurística **sufijo del RefId / 10** (`HF7357900 - 100` → US 10), **solo en productos de hombre/unisex** y con doble chequeo contra la tabla AR oficial de Nike. Si no coinciden, `NULL` |
| newsport (adidas) | AR | Match directo: AR **43** → US 10.5; resto `NULL`; formatos no comparables → `NULL` + reporte |
| dexter / moov / stockcenter | AR (`data-attr-value`) | adidas: match directo de etiqueta AR 43 → US 10.5. Si el tooltip de ese talle contradice la etiqueta (otro US/UK), queda `NULL` + reporte. Nike: el US del tooltip de cada talle (el AR puede venir combinado, como `38-38.5`); sin tooltip o con un US no numérico, `NULL` + reporte |
| adidas (captura manual) | según la página | Fase 3 |

### Validación de la heurística de Newsport (`tests/test_sizing.py`)

- **Nike, hombre/unisex:** los 61 items distintos de los fixtures (4 productos: HF7357900, DB0129001, HM6803005, HV8150002) coinciden con la tabla AR oficial de nike.com.ar (por ejemplo AR 43 → 100 → US 10; AR 42 → 95 → US 9.5, celda "42/42.5"). ✅ Habilitada.
- **Nike, mujer:** el sufijo es el **US de mujer** (AR 35,5 → 60 = US mujer 6 según la misma tabla). Como no es US de hombre, en mujer la heurística no aplica y `size_us = NULL`. Además no seguimos modelos de mujer.
- **adidas:** no aplica. Para adidas no se usa la heurística (match directo de etiqueta, ver arriba).
